"""冷索引与一次常驻的 MCP 会话。计时包含进程内的分析，不含夹具生成。"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import psutil


def _env(root: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["TREE_SITTER_PROJECT_ROOT"] = str(root)
    return env


def run_index(
    python: str, root: Path, *, timeout: float, exclude: list[str] | None = None
) -> dict[str, Any]:
    """跑一次 ``--full-index``，记下墙钟与采样到的 RSS 峰值。"""
    argv = [
        python,
        "-m",
        "tree_sitter_analyzer",
        "--project-root",
        str(root),
        "--format",
        "json",
        "--full-index",
        "--full-index-mode",
        "full",
    ]
    for pattern in exclude or []:
        argv.extend(["--full-index-exclude-pattern", pattern])
    return _capture(argv, cwd=root, env=_env(root), timeout=timeout)


def _capture(
    argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float
) -> dict[str, Any]:
    """采样 RSS，同时把标准输出写到临时文件。

    管道满了子进程会停住，父进程若等到退出才读，超时会误杀还在写的索引。
    """
    start = time.monotonic()
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdout=stdout_file,
            stderr=stderr_file,
        )
        peak = 0
        timed_out = False
        try:
            ps = psutil.Process(proc.pid)
        except psutil.Error:
            ps = None
        while proc.poll() is None:
            if ps is not None:
                try:
                    peak = max(peak, int(ps.memory_info().rss))
                except psutil.Error:
                    pass
            if time.monotonic() - start > timeout:
                timed_out = True
                proc.kill()
                break
            time.sleep(0.02)
        proc.wait(timeout=5)
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout = stdout_file.read()
        stderr = stderr_file.read()
    return {
        "seconds": time.monotonic() - start,
        "rss_bytes": peak,
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "stderr_tail": stderr.decode("utf-8", "replace")[-800:],
        "stdout_tail": stdout.decode("utf-8", "replace")[-800:],
        "stdout_bytes": len(stdout),
    }


class McpSession:
    """一个项目根上的 stdio MCP。查询耗时从发出请求到收齐该 id 的响应。"""

    def __init__(self, python: str, root: Path) -> None:
        self.root = root
        self.handshake_error: str | None = None
        self._next = 1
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
            env=_env(root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._ps = psutil.Process(self.proc.pid)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()
        try:
            self._request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "tsa-multilang-eval", "version": "1"},
                },
                60,
            )
            self._send(
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
            )
        except (OSError, RuntimeError, TimeoutError, json.JSONDecodeError) as exc:
            self.handshake_error = str(exc)
            self.close()

    def rss_bytes(self) -> int:
        try:
            return int(self._ps.memory_info().rss)
        except psutil.Error:
            return 0

    def call(self, tool: str, arguments: dict[str, Any], budget: float) -> dict[str, Any]:
        start = time.monotonic()
        if self.handshake_error:
            return {
                "seconds": 0.0,
                "timed_out": False,
                "text": "",
                "payload": None,
                "is_error": True,
                "error": self.handshake_error,
            }
        try:
            message = self._request(
                "tools/call",
                {"name": tool, "arguments": arguments},
                budget,
            )
        except TimeoutError:
            return {
                "seconds": time.monotonic() - start,
                "timed_out": True,
                "text": "",
                "payload": None,
                "is_error": True,
                "error": "timeout",
            }
        except (OSError, RuntimeError, json.JSONDecodeError) as exc:
            return {
                "seconds": time.monotonic() - start,
                "timed_out": False,
                "text": "",
                "payload": None,
                "is_error": True,
                "error": str(exc),
            }
        text, is_error, payload = _decode(message)
        return {
            "seconds": time.monotonic() - start,
            "timed_out": False,
            "text": text,
            "bytes": len(text.encode("utf-8")),
            "payload": payload,
            "is_error": is_error,
            "error": None,
        }

    def close(self) -> None:
        if self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def _request(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        request_id = self._next
        self._next += 1
        self._send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(method)
            try:
                line = self._queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(method) from exc
            if line is None:
                raise RuntimeError("mcp stdout closed")
            message = json.loads(line.decode("utf-8"))
            if isinstance(message, dict) and message.get("id") == request_id:
                if "error" in message:
                    raise RuntimeError(json.dumps(message["error"])[:500])
                return message

    def _send(self, payload: dict[str, Any]) -> None:
        stdin = self.proc.stdin
        if stdin is None:
            raise RuntimeError("mcp stdin closed")
        stdin.write(json.dumps(payload).encode("utf-8") + b"\n")
        stdin.flush()

    def _read_stdout(self) -> None:
        stdout = self.proc.stdout
        if stdout is None:
            self._queue.put(None)
            return
        for line in iter(stdout.readline, b""):
            self._queue.put(line)
        self._queue.put(None)

    def _drain_stderr(self) -> None:
        stderr = self.proc.stderr
        if stderr is None:
            return
        while stderr.read(4096):
            pass


def _decode(message: dict[str, Any]) -> tuple[str, bool, dict[str, Any] | None]:
    result = message.get("result")
    if not isinstance(result, dict):
        return "", True, None
    content = result.get("content") or []
    text = ""
    if content and isinstance(content[0], dict):
        text = str(content[0].get("text") or "")
    return text, bool(result.get("isError")), _payload(text)


def _payload(text: str) -> dict[str, Any] | None:
    raw = text.strip()
    if not raw:
        return None
    try:
        value: Any = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end < start:
            return None
        try:
            value = json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    return value if isinstance(value, dict) else {"_value": value}
