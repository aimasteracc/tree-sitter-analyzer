"""Pure module-level helpers for ASTCache.

Extracted from ast_cache.py to reduce its line count.
These functions have no dependency on ASTCache instance state.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any


def _canonical_project_path(file_path: str, project_root: str) -> str:
    """统一项目根目录别名，保留根目录内逻辑路径及冻结源码的身份。"""
    absolute = os.path.abspath(file_path)
    root_key = os.path.normcase(project_root)
    absolute_key = os.path.normcase(absolute)
    if absolute_key == root_key or absolute_key.startswith(
        root_key.rstrip(os.sep) + os.sep
    ):
        return absolute
    parent = os.path.dirname(absolute)
    mapped = absolute
    while True:
        if os.path.normcase(os.path.realpath(parent)) == root_key:
            # 子链接也可能指回根目录；必须以最外层根别名保留完整逻辑后缀。
            mapped = os.path.join(project_root, os.path.relpath(absolute, parent))
        ancestor = os.path.dirname(parent)
        if ancestor == parent:
            return mapped
        parent = ancestor


def _build_function_entry(
    sym: dict[str, Any], file_path: str, language: str
) -> dict[str, Any]:
    """Build one function-entry dict from a symbol row."""
    entry: dict[str, Any] = {
        "name": sym["name"],
        "file": file_path,
        "line": sym.get("line", 0),
        "end_line": sym.get("end_line", 0),
        "language": language,
        "params": sym.get("params", ""),
    }
    if sym.get("class"):
        entry["class"] = sym["class"]
    if sym.get("overload"):
        # #1773：``@overload`` 存根（构图时由唯一的实现代表）。
        entry["overload"] = True
    return entry


def _project_index_activation_enabled(include_activation: bool | None) -> bool:
    """Return whether project-wide indexing should compute git activation."""
    if include_activation is not None:
        return bool(include_activation)
    value = os.environ.get("TSA_INDEX_ACTIVATION", "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _process_one_index_result(
    r: dict[str, Any],
    stats: dict[str, Any],
    insert_fn: Any,
    indexed_at: str,
    activation_enabled: bool,
) -> None:
    """Apply one worker result dict to stats and DB (in-place)."""
    if r["status"] in ("io_error", "parse_failed"):
        stats["errors"] += 1
        if r["status"] == "parse_failed":
            # 工作进程解析失败同样绑定已捕获字节，属稳定失败（#1554）。
            from .publication_policy import stable_failure

            stats["files"].append(
                stable_failure(r["rel_path"], r["reason"], r.get("content_hash"))
            )
        else:
            stats["files"].append(
                {"file": r["rel_path"], "status": "error", "reason": r["reason"]}
            )
        return
    insert_fn(r, indexed_at, include_activation=activation_enabled)
    stats["indexed"] += 1
    stats["extracted_call_sites"] = int(stats.get("extracted_call_sites") or 0) + int(
        r.get("call_edge_count") or 0
    )
    stats["files"].append(
        {
            "file": r["rel_path"],
            "status": "indexed",
            "symbols": r["symbols_count"],
            "content_hash": r["content_hash"][:16],
        }
    )


def _make_error_entry(rel_path: str, reason: str) -> dict[str, Any]:
    return {"file": rel_path, "status": "error", "reason": reason}


# A4: write the index in bounded transactions instead of one giant BEGIN…COMMIT.
# On large repos (e.g. 7.9k Java files / 884k edges) accumulating every insert in
# a single transaction pushed RSS high enough to trigger OOM/swap and the apparent
# "stall". Committing every _COMMIT_BATCH_SIZE files caps the dirty-page set.
_COMMIT_BATCH_SIZE = 500
# 一批 JSON 的字节上限。大文件的符号 JSON 远比“500 个文件”更占父进程堆（#1993）。
_COMMIT_BATCH_BYTES = 8 * 1024 * 1024

# #1993：完整索引的缓存仍写在项目内的 .ast-cache/。这里只控制 stderr 进度。
_INDEX_PROGRESS: ContextVar[bool] = ContextVar("tsa_full_index_progress", default=False)
#: 每这么多个已完成文件打一行。30k 文件约 300 行，而不是每文件一行。
INDEX_PROGRESS_STRIDE = 100
#: #1993：估算本阶段剩余时间所需的最少已用秒数。
_ESTIMATE_MIN_SECONDS = 1.0


def index_progress_enabled() -> bool:
    """当前完整索引是否应把进度写到 stderr。"""
    return _INDEX_PROGRESS.get()


@contextmanager
def report_index_progress() -> Iterator[None]:
    """打开完整索引的 stderr 进度，离开时恢复原值。"""
    token = _INDEX_PROGRESS.set(True)
    try:
        yield
    finally:
        _INDEX_PROGRESS.reset(token)


def progress_mark(
    files_done: int, files_total: int, stride: int, last_mark: int
) -> int | None:
    """跨过步长或到达最后一文件时，返回本次应报告的已完成数。"""
    if stride <= 0 or files_total <= 0 or files_done <= 0 or files_done > files_total:
        return None
    if files_done <= last_mark:
        return None
    crossed = (files_done // stride) * stride
    if files_done == files_total or crossed > last_mark:
        return files_done
    return None


class IndexProgress:
    """按固定步长把「已索引文件数 / 已用时间」写到 stderr。"""

    def __init__(
        self,
        phase: str,
        files_total: int,
        *,
        stride: int = INDEX_PROGRESS_STRIDE,
        stream: Any | None = None,
        started: float | None = None,
    ) -> None:
        self.phase = phase
        self.files_total = files_total
        self.stride = stride
        self.stream = sys.stderr if stream is None else stream
        self.started = time.monotonic() if started is None else started
        self.last_mark = 0
        self.writes = 0
        # #1993：阶段一开始就报告规模，不用等到第一个刻度。
        self.stream.write(f"full-index: {phase} 0/{files_total} files\n")
        self.stream.flush()

    @classmethod
    def if_enabled(cls, phase: str, files_total: int) -> IndexProgress | None:
        """未打开进度或没有文件时不创建记录器。"""
        if files_total <= 0 or not index_progress_enabled():
            return None
        return cls(phase, files_total)

    def _left_in_phase(self, mark: int, elapsed: float) -> str:
        """按当前速率估算本阶段剩余时间；样本不够或已到最后一刻时不给。

        #1993：至少要有一个先前的刻度（两次观测）且已用时不少于 1 秒，
        否则速率还没有意义。
        """
        if self.writes < 1 or elapsed < _ESTIMATE_MIN_SECONDS:
            return ""
        if mark >= self.files_total:
            return ""
        left = elapsed / mark * (self.files_total - mark)
        return f", about {left:.0f}s left in this phase at this rate"

    def finish(self, files_done: int) -> bool:
        """收尾：不论是否跨过步长，都报告最终完成数；已报过同一数时不重复。"""
        return self.update(files_done, final=True)

    def update(self, files_done: int, *, final: bool = False) -> bool:
        """在步长边界或最后一文件写一行。返回是否写了。"""
        mark: int
        if final:
            if files_done <= self.last_mark:
                return False
            mark = files_done
        else:
            on_stride = progress_mark(
                files_done, self.files_total, self.stride, self.last_mark
            )
            if on_stride is None:
                return False
            mark = on_stride
        self.last_mark = mark
        elapsed = time.monotonic() - self.started
        self.stream.write(
            f"full-index: {self.phase} {mark}/{self.files_total} files, "
            f"elapsed {elapsed:.1f}s"
            f"{'' if final else self._left_in_phase(mark, elapsed)}\n"
        )
        self.stream.flush()
        self.writes += 1
        return True


class IndexCommitSession:
    """按批提交解析结果，批与批之间不保留载荷。

    冷建原先把全部文件的 JSON 留到提取结束才写（#1993）。这里每凑满
    ``batch_size`` 就提交并丢掉这批字典，父进程的峰值跟批大小走，不跟文件总数走。
    """

    def __init__(
        self,
        conn: Any,
        stats: dict[str, Any],
        insert_fn: Any,
        indexed_at: str,
        activation_enabled: bool,
        *,
        files_total: int,
        batch_size: int | None = None,
        result_guard: Any | None = None,
        batch_guard: Any | None = None,
        progress: IndexProgress | None = None,
        done_before: int = 0,
    ) -> None:
        self.conn = conn
        self.stats = stats
        self.insert_fn = insert_fn
        self.indexed_at = indexed_at
        self.activation_enabled = activation_enabled
        self.batch_size = batch_size or _COMMIT_BATCH_SIZE
        self.result_guard = result_guard
        self.batch_guard = batch_guard
        self.pending = 0
        self.pending_results: list[dict[str, Any]] = []
        self.done = 0
        self._open = False
        # 写入阶段是单核长尾；按步长报告，不改变提交批次。
        # 分批提交时由调用方传入同一个进度和此前已提交的文件数：整轮一条 0/N 的线，
        # 而不是每批各报一次（#2071）。
        self.done_before = done_before
        self.progress = (
            progress
            if progress is not None
            else IndexProgress.if_enabled("write", files_total)
        )

    def add(self, results: Any) -> None:
        """写入一块结果。失败只回滚当前未提交的批。"""
        self._begin()
        try:
            for result in results:
                self.done += 1
                if self.result_guard is None or self.result_guard(result):
                    _process_one_index_result(
                        result,
                        self.stats,
                        self.insert_fn,
                        self.indexed_at,
                        self.activation_enabled,
                    )
                    self.pending += 1
                    self.pending_results.append(result)
                if self.progress is not None:
                    self.progress.update(self.done_before + self.done)
                if self.pending >= self.batch_size:
                    self._flush_full_batch()
        except Exception:
            self.abort()
            raise

    def finish(self) -> None:
        """提交最后不足一批的结果。"""
        self._begin()
        try:
            if self.batch_guard is not None and self.pending_results:
                self.batch_guard(self.pending_results)
            # ``commit()`` 而非裸 COMMIT：原地库的提交须经修订号 CAS（RFC-0032）。
            self.conn.commit()
            self._open = False
            self.pending = 0
            self.pending_results.clear()
        except Exception:
            self.abort()
            raise

    def abort(self) -> None:
        """回滚当前事务。没有事务时是空操作。"""
        self.conn.rollback()
        self._open = False

    def _begin(self) -> None:
        if not self._open:
            self.conn.execute("BEGIN")
            self._open = True

    def _flush_full_batch(self) -> None:
        if self.batch_guard is not None:
            self.batch_guard(self.pending_results)
        self.conn.commit()
        self._open = False
        self.pending = 0
        self.pending_results.clear()
        self._begin()


def _commit_index_results(
    conn: Any,
    results: list[dict[str, Any]],
    stats: dict[str, Any],
    insert_fn: Any,
    indexed_at: str,
    activation_enabled: bool,
    batch_size: int | None = None,
    result_guard: Any | None = None,
    batch_guard: Any | None = None,
    progress: IndexProgress | None = None,
    done_before: int = 0,
) -> None:
    """按有界事务提交 worker 结果。

    每 ``batch_size`` 个文件提交一次，脏页和这批载荷随之释放。失败只回滚当前批。
    """
    session = IndexCommitSession(
        conn,
        stats,
        insert_fn,
        indexed_at,
        activation_enabled,
        files_total=len(results),
        batch_size=batch_size,
        result_guard=result_guard,
        batch_guard=batch_guard,
        progress=progress,
        done_before=done_before,
    )
    session.add(results)
    session.finish()
