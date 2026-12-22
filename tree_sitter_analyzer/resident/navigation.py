"""将本机 CLI 的只读调用关系查询交给同项目的 MCP 进程。

独占锁随进程退出自动释放。每次启动使用新目录，每个请求独立发布，
不通过仓库发现服务，不传递可执行对象，也不缓存查询答案。
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import selectors
import shutil
import stat
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..source_fingerprint import source_fingerprint
from .settings import mode

if TYPE_CHECKING:
    import asyncio

_LIVENESS_INTERVAL = 0.25
_TIMEOUT = 1800.0
_MAX_REQUEST = 1024 * 1024
_ACTIONS = {"callers", "callees"}
_FIELDS = {
    "function_name",
    "file_path",
    "limit",
    "include_bodies",
    "if_none_match",
    "previous_entries",
    "output_format",
}


def _directory(root: str) -> Path:
    # 显式选择 SCIP 和自动发现同名文件的缺失语义不同，保留选择方式。
    scip = os.environ.get("TSA_SCIP_INDEX", "").strip()
    key = b"\0".join(
        (
            os.fsencode(os.path.realpath(root)),
            source_fingerprint().encode(),
            os.fsencode(scip),
        )
    )
    parent = Path(tempfile.gettempdir())
    info = parent.stat()
    # 共享临时目录必须有粘滞位，避免其他用户替换已校验的目录。
    if info.st_uid not in {0, os.getuid()} or (
        info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
    ):
        raise PermissionError("RESIDENT_UNSAFE_DIRECTORY")
    return parent / f"tsa-nav-v1-{os.getuid()}-{hashlib.sha256(key).hexdigest()}"


def _private(path: Path) -> bool:
    info = path.lstat()
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077
    )


def _acquire(fd: int, *, exclusive: bool) -> bool:
    import fcntl

    try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _live(path: Path) -> bool:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return not _acquire(fd, exclusive=False)
    finally:
        os.close(fd)


def _publish(path: Path, data: bytes) -> None:
    partial = path.with_suffix(".partial")
    partial.write_bytes(data)
    partial.replace(path)


def query(root: str, action: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
    """仅在提交前可回退到本地工具。服务繁忙时不能另起一份构建。"""
    if os.name != "posix" or action not in _ACTIONS or mode() == "off":
        return None
    try:
        directory = _directory(root)
        if not _private(directory) or not _live(directory):
            return None
        session = next(directory.glob("session-*"))
        data = json.dumps([action, arguments]).encode()
        if len(data) > _MAX_REQUEST:
            raise ValueError("RESIDENT_REQUEST_TOO_LARGE")
        ticket = Path(tempfile.mkdtemp(dir=session, prefix="job-"))
    except (OSError, StopIteration):
        return None
    try:
        with contextlib.ExitStack() as channel:
            try:
                # 先订阅本请求的答复，避免快速请求在客户端开始等待前就完成。
                done = ticket / "done"
                os.mkfifo(done, 0o600)
                signal = os.open(done, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
                channel.callback(os.close, signal)
                selector = channel.enter_context(selectors.DefaultSelector())
                selector.register(signal, selectors.EVENT_READ)
                fd = os.open(
                    session / "notify", os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW
                )
                channel.callback(os.close, fd)
                _publish(ticket / "request", data)
            except OSError:
                return None
            # 原子发布后，其他请求也可能已经唤醒消费者。此时不能再本地重试。
            with contextlib.suppress(BlockingIOError):
                os.write(fd, b".")
            deadline = time.monotonic() + _TIMEOUT
            response = ticket / "response"
            while not response.exists():
                if not session.is_dir() or not _live(directory):
                    raise RuntimeError("RESIDENT_DISCONNECTED")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("RESIDENT_TIMEOUT")
                # 通知只负责唤醒。通知丢失时仍能看到答复，或发现服务已退出。
                if selector.select(min(_LIVENESS_INTERVAL, remaining)):
                    os.read(signal, 1)
        result = json.loads(response.read_bytes())
        if not isinstance(result, dict):
            raise RuntimeError("RESIDENT_QUERY_FAILED")
        return result
    finally:
        shutil.rmtree(ticket, ignore_errors=True)


async def _execute(root: str, request: Path) -> bytes:
    """只允许 CLI 已有的两种工具及其参数，项目根只能由服务提供。"""
    from ..mcp.tools.callees_tool import CodeGraphCalleesTool
    from ..mcp.tools.callers_tool import CodeGraphCallersTool

    with request.open("rb") as stream:
        data = stream.read(_MAX_REQUEST + 1)
    if len(data) > _MAX_REQUEST:
        raise ValueError("RESIDENT_REQUEST_TOO_LARGE")
    action, args = json.loads(data)
    if action not in _ACTIONS or not isinstance(args, dict) or args.keys() - _FIELDS:
        raise ValueError("RESIDENT_INVALID_REQUEST")
    from . import loader

    loader.touch(root)
    cls = CodeGraphCallersTool if action == "callers" else CodeGraphCalleesTool
    result = await cls(project_root=root).execute(args)
    return json.dumps(result).encode()


def _respond(ticket: Path, answer: bytes) -> None:
    """先发布答复，再唤醒此请求的客户端。客户端可能已经退出。"""
    _publish(ticket / "response", answer)
    fd = os.open(ticket / "done", os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if stat.S_ISFIFO(os.fstat(fd).st_mode):
            os.write(fd, b".")
    finally:
        os.close(fd)


async def _serve(root: str, session: Path, ready: asyncio.Event) -> None:
    """与 MCP 在同一事件循环串行消费队列，共用现有图和索引新鲜度检查。"""
    import asyncio

    from . import loader

    while True:
        await ready.wait()
        ready.clear()
        # 预热可能仍在取快照或计算摘要，在其完成前不要同时扫描全部输入。
        while not loader.wait(root, 0):
            await asyncio.sleep(0.05)
        for request in session.glob("job-*/request"):
            try:
                running = request.rename(request.parent / "running")
                answer = await _execute(root, running)
            except Exception:
                answer = b"null"
            with contextlib.suppress(OSError):
                _respond(request.parent, answer)


class Host:
    """每个 MCP 进程只服务当前的项目根。"""

    def __init__(self) -> None:
        self._root: str | None = None
        self._resources = contextlib.ExitStack()

    def bind(self, root: str | None) -> None:
        if root == self._root:
            return
        self.close()
        if not root or os.name != "posix" or mode() == "off":
            return
        # 文件系统不支持锁或命名管道时，MCP 的普通请求和预热仍正常进行。
        with contextlib.suppress(OSError, NotImplementedError):
            self._listen(root)

    def _listen(self, root: str) -> None:
        import asyncio

        loop = asyncio.get_running_loop()
        directory = _directory(root)
        directory.mkdir(mode=0o700, exist_ok=True)
        if not _private(directory):
            return
        with contextlib.ExitStack() as resources:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            resources.callback(os.close, fd)
            if not _acquire(fd, exclusive=True):
                return
            for stale in directory.glob("session-*"):
                shutil.rmtree(stale, ignore_errors=True)
            session = Path(tempfile.mkdtemp(dir=directory, prefix="session-"))
            resources.callback(shutil.rmtree, session, ignore_errors=True)
            fifo = session / "notify"
            os.mkfifo(fifo, 0o600)
            signal = os.open(fifo, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
            resources.callback(os.close, signal)
            ready = asyncio.Event()

            def wake() -> None:
                os.read(signal, 65536)
                ready.set()

            loop.add_reader(signal, wake)
            resources.callback(loop.remove_reader, signal)
            # 不继承触发服务启动的请求所绑定的索引版本。
            task = contextvars.Context().run(
                loop.create_task, _serve(root, session, ready)
            )
            resources.callback(task.cancel)
            self._resources = resources.pop_all()
            self._root = root

    def close(self) -> None:
        self._resources.close()
        self._root = None
