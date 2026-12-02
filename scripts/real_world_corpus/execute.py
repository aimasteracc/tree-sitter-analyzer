"""执行 TSA CLI 与一次真实的 stdio MCP 会话。"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from scripts.real_world_corpus.evaluate import CommandResult, parse_payload


def analyzer_argv(
    python: str, args: list[str], *, json_output: bool = True
) -> list[str]:
    """拼出分析器命令。显式 ``--table`` 时不注入 ``--format json``，否则表格会被盖掉。"""
    prefix = [python, "-m", "tree_sitter_analyzer"]
    if json_output:
        prefix.extend(["--format", "json"])
    return [*prefix, *args]


def index_args(exclude: list[str]) -> list[str]:
    """全量索引参数，排除模式原样重复传入。"""
    argv = ["--full-index", "--full-index-mode", "full"]
    for pattern in exclude:
        argv.extend(["--full-index-exclude-pattern", pattern])
    return argv


def run_command(argv: list[str], cwd: Path, budget: float) -> CommandResult:
    """跑一条子进程。超时记为 timed_out，不抛出。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["TREE_SITTER_PROJECT_ROOT"] = str(cwd)
    start = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=budget,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = _as_text(exc.stdout)
        stderr = _as_text(exc.stderr)
        return CommandResult(
            exit_code=None,
            stdout=stdout,
            stderr=stderr,
            elapsed_seconds=time.monotonic() - start,
            timed_out=True,
            payload=parse_payload(stdout),
            budget_seconds=budget,
        )
    stdout = _as_text(proc.stdout)
    stderr = _as_text(proc.stderr)
    return CommandResult(
        exit_code=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        elapsed_seconds=time.monotonic() - start,
        timed_out=False,
        payload=parse_payload(stdout),
        budget_seconds=budget,
    )


class McpClient:
    """一个项目根上的 stdio MCP 服务器。"""

    def __init__(self, python: str, root: Path) -> None:
        self.root = root
        self.handshake_error: str | None = None
        self._next = 1
        self._stderr = bytearray()
        self._stderr_lock = threading.Lock()
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self.proc = subprocess.Popen(
            [
                python,
                "-m",
                "tree_sitter_analyzer.mcp.server",
                "--project-root",
                str(root),
            ],
            cwd=root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_mcp_env(root),
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        try:
            self._initialize()
        except (OSError, RuntimeError, TimeoutError, json.JSONDecodeError) as exc:
            self.handshake_error = str(exc)
            self.close()

    def call(
        self, tool: str, arguments: dict[str, Any], budget: float
    ) -> CommandResult:
        """调用 tools/call，并读出 isError。"""
        start = time.monotonic()
        stderr = self.stderr_text()
        if self.handshake_error:
            return CommandResult(
                exit_code=1,
                stdout="",
                stderr=self.handshake_error,
                elapsed_seconds=0.0,
                timed_out=False,
                payload=None,
                budget_seconds=budget,
                is_error=None,
            )
        try:
            message = self._request(
                "tools/call",
                {"name": tool, "arguments": arguments},
                budget,
            )
        except (OSError, RuntimeError, TimeoutError, json.JSONDecodeError) as exc:
            return CommandResult(
                exit_code=1,
                stdout="",
                stderr=f"{stderr}\n{exc}",
                elapsed_seconds=time.monotonic() - start,
                timed_out=isinstance(exc, TimeoutError),
                payload=None,
                budget_seconds=budget,
                is_error=None,
            )
        return _mcp_result(
            message, self.stderr_text(), time.monotonic() - start, budget
        )

    def stderr_text(self) -> str:
        """到目前为止的 stderr。"""
        with self._stderr_lock:
            return self._stderr.decode("utf-8", errors="replace")

    def close(self) -> None:
        """结束服务器进程。"""
        if self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def _initialize(self) -> None:
        response = self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "tsa-real-world-corpus", "version": "0"},
            },
            60,
        )
        if "error" in response:
            raise RuntimeError(str(response["error"]))
        self._send(
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        )

    def _request(
        self, method: str, params: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        request_id = self._next
        self._next += 1
        self._send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        return self._recv(request_id, timeout)

    def _send(self, payload: dict[str, Any]) -> None:
        stdin = self.proc.stdin
        if stdin is None:
            raise RuntimeError("mcp stdin is closed")
        stdin.write(json.dumps(payload).encode("utf-8") + b"\n")
        stdin.flush()

    def _recv(self, request_id: int, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("mcp response timeout")
            try:
                line = self._queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError("mcp response timeout") from exc
            if line is None:
                raise RuntimeError("mcp server closed stdout")
            message = json.loads(line.decode("utf-8"))
            if isinstance(message, dict) and message.get("id") == request_id:
                return message

    def _read_stdout(self) -> None:
        stdout = self.proc.stdout
        if stdout is None:
            self._queue.put(None)
            return
        for line in iter(stdout.readline, b""):
            self._queue.put(line)
        self._queue.put(None)

    def _read_stderr(self) -> None:
        stderr = self.proc.stderr
        if stderr is None:
            return
        while True:
            chunk = stderr.read(4096)
            if not chunk:
                return
            with self._stderr_lock:
                self._stderr.extend(chunk)


class McpPool:
    """按项目根复用 MCP 进程。"""

    def __init__(self, python: str) -> None:
        self.python = python
        self._clients: dict[str, McpClient] = {}

    def client(self, key: str, root: Path) -> McpClient:
        """返回该根目录上的客户端，没有则启动。"""
        existing = self._clients.get(key)
        if existing is None:
            existing = McpClient(self.python, root)
            self._clients[key] = existing
        return existing

    def close(self) -> None:
        """关掉全部服务器。"""
        for client in self._clients.values():
            client.close()
        self._clients.clear()


def _mcp_env(root: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["TREE_SITTER_PROJECT_ROOT"] = str(root)
    return env


def _mcp_result(
    message: dict[str, Any], stderr: str, elapsed: float, budget: float
) -> CommandResult:
    if "error" in message:
        text = json.dumps(message["error"])
        return CommandResult(
            exit_code=1,
            stdout=text,
            stderr=stderr,
            elapsed_seconds=elapsed,
            timed_out=False,
            payload=parse_payload(text),
            budget_seconds=budget,
            is_error=None,
            protocol_error=True,
        )
    result = message.get("result")
    if not isinstance(result, dict):
        return CommandResult(
            exit_code=1,
            stdout="",
            stderr=stderr,
            elapsed_seconds=elapsed,
            timed_out=False,
            payload=None,
            budget_seconds=budget,
            is_error=None,
        )
    content = result.get("content") or []
    text = ""
    if content and isinstance(content[0], dict):
        text = str(content[0].get("text") or "")
    return CommandResult(
        exit_code=0,
        stdout=text,
        stderr=stderr,
        elapsed_seconds=elapsed,
        timed_out=False,
        payload=parse_payload(text),
        budget_seconds=budget,
        is_error=bool(result.get("isError")),
    )


def _as_text(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw
