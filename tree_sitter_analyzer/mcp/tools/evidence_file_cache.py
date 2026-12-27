"""nav callers 完整性门的进程内文件字节缓存：只按能证明“未变”的元数据复用。

dogfood 第 7 轮：同一 MCP 进程中每次 ``nav callers`` 都重新打开并读取约 1,700 个
同语言源码文件（非调用引用扫描，#1598）以及声明文件（访问器 / 装饰器门），
在 Windows 上占单次调用的大头。这些门不能跳过，但同一字节无需每次从磁盘重读。

复用条件（RFC-0030：绝不以“仅路径”判定为未变）：

* 每次取用都重新 ``os.stat``，缓存键为 ``(size, mtime_ns, 变更时间, ino, dev)``；
  任一不同即重读。文件消失或不可 stat 返回 ``None``，与 ``open`` 失败相同。
* 读取前后各 stat 一次，二者不同（读取期间被改写）则只返回本次字节、不入缓存。
* “时间戳竞争”（racy-git）：mtime 距读取时刻不足 :data:`RACY_WINDOW_NS` 的文件
  不入缓存——同一时间戳刻度内的第二次写入不会改变元数据，必须每次重读。
* 总字节数有上限（LRU 淘汰），超过单文件上限的文件从不缓存，内存有界。
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

#: mtime 与读取时刻相差不足此值的文件不缓存（覆盖 FAT 的 2 s 粒度并留余量）。
RACY_WINDOW_NS = 5_000_000_000
#: 零调用方复核可能扫描整个仓库，为常驻图和词表保留空间。
MAX_TOTAL_BYTES = 32 * 1024 * 1024
#: 单文件字节上限；更大的文件每次都直接读取。
MAX_FILE_BYTES = 8 * 1024 * 1024

#: stat 证据 ``(size, mtime_ns, 变更时间, ino, dev)``。
StatKey = tuple[int, int, int, int, int]
_Key = StatKey


def _stat_key(path: str, info: os.stat_result) -> _Key | None:
    """#2183：Windows 的路径 ctime 是创建时间。取不到变更时间时不复用。"""
    from ... import file_change_time

    change = file_change_time.change_time_ns(path, info)
    if change is None:
        return None
    return (
        int(info.st_size),
        int(info.st_mtime_ns),
        change,
        int(info.st_ino),
        int(info.st_dev),
    )


class SourceReads:
    """一次推导中实际读取的文件。读不全、同一文件变化或超限都不复用。"""

    def __init__(self) -> None:
        self.inputs: dict[str, StatKey] = {}
        self.complete = True

    def record(self, path: str, stamp: StatKey | None) -> None:
        if (
            stamp is None
            or len(self.inputs) >= 128
            or self.inputs.setdefault(path, stamp) != stamp
        ):
            self.complete = False

    def unchanged(self) -> bool:
        if not self.complete or not self.inputs:
            return False
        try:
            for path, stamp in self.inputs.items():
                info = os.stat(path)
                if _stat_key(path, info) != stamp or FILE_CACHE._racy(info):
                    return False
        except OSError:
            return False
        return True


_READS: ContextVar[SourceReads | None] = ContextVar("source_reads", default=None)


@contextmanager
def trace_sources() -> Iterator[SourceReads]:
    """嵌套调用也属于外层推导。异常退出时恢复原作用域。"""
    current = SourceReads()
    outer = _READS.get()
    token = _READS.set(current)
    try:
        yield current
    finally:
        _READS.reset(token)
        if outer is not None:
            outer.complete &= current.complete
            for path, stamp in current.inputs.items():
                outer.record(path, stamp)


class EvidenceFileCache:
    """按 stat 证据复用文件字节的有界 LRU 缓存（线程安全）。"""

    def __init__(
        self,
        *,
        max_total_bytes: int = MAX_TOTAL_BYTES,
        max_file_bytes: int = MAX_FILE_BYTES,
    ) -> None:
        self._max_total = max_total_bytes
        self._max_file = max_file_bytes
        self._entries: OrderedDict[str, tuple[_Key, bytes]] = OrderedDict()
        self._total = 0
        self._lock = threading.Lock()

    @property
    def total_bytes(self) -> int:
        return self._total

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total = 0

    def read_bytes(self, path: str) -> bytes | None:
        """``path`` 的当前字节；不可 stat 或不可读为 ``None``（不抛异常）。"""
        found = self.read_stamped(path)
        return None if found is None else found[0]

    def read_stamped(self, path: str) -> tuple[bytes, StatKey | None] | None:
        """当前字节及其 stat 证据 ``(size, mtime_ns, 变更时间, ino, dev)``。

        #1672：引用扫描用这份证据与索引戳记比对，判断命中文件是否已与索引不一致，
        无需再 stat 一次。读取期间被改写时证据为 ``None``（字节不对应任何一次 stat）。
        """
        try:
            before = os.stat(path)
        except OSError:
            return None
        key = _stat_key(path, before)
        with self._lock:
            cached = self._entries.get(path)
            if cached is not None and cached[0] == key:
                self._entries.move_to_end(path)
                return cached[1], key
        try:
            with open(path, "rb") as handle:
                data = handle.read()
            after = os.stat(path)
        except OSError:
            self._forget(path)
            return None
        if key is None or _stat_key(path, after) != key:
            self._forget(path)
            return data, None
        if self._racy(after):
            self._forget(path)
            return data, key
        self._store(path, key, data)
        return data, key

    def read_text(self, path: str) -> str | None:
        """与 ``open(path, encoding="utf-8", errors="replace").read()`` 相同的文本。

        文本模式的通用换行：``\\r\\n`` 与单独的 ``\\r`` 都转换为 ``\\n``。
        """
        found = self.read_stamped(path)
        reads = _READS.get()
        if reads is not None:
            reads.record(path, found[1] if found else None)
        if found is None:
            return None
        data, key = found
        from ...query_scope import in_scope, scoped

        if key is not None and in_scope():
            # RFC-0041 跨名批量：同一声明文件在一次回答里被多个名字的访问器 / 装饰器门
            # 读取；同一份 stat 证据下的字节只解码一次（每次取用仍重新 stat）。
            return scoped(
                ("evidence_file_cache.text", path, key), lambda: _decode(data)
            )
        return _decode(data)

    def _racy(self, info: os.stat_result) -> bool:
        return time.time_ns() - int(info.st_mtime_ns) < RACY_WINDOW_NS

    def _forget(self, path: str) -> None:
        with self._lock:
            old = self._entries.pop(path, None)
            if old is not None:
                self._total -= len(old[1])

    def _store(self, path: str, key: _Key, data: bytes) -> None:
        if len(data) > self._max_file:
            self._forget(path)
            return
        with self._lock:
            old = self._entries.pop(path, None)
            if old is not None:
                self._total -= len(old[1])
            self._entries[path] = (key, data)
            self._total += len(data)
            while self._total > self._max_total and self._entries:
                _evicted, (_key, payload) = self._entries.popitem(last=False)
                self._total -= len(payload)


def _decode(data: bytes) -> str:
    text = data.decode("utf-8", "replace")
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


#: 进程级共享实例（nav callers 的各道完整性门共用）。
FILE_CACHE = EvidenceFileCache()
