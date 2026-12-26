#!/usr/bin/env python3
"""nav 调用关系答案的索引身份与源码新鲜度证据。

dogfood 2026-10-14：同一 MCP 服务器内，nav 一直使用首次构建的内存调用图；
重建索引后不刷新，源码编辑后也没有任何过期标记，新函数还被归咎为拼写错误。

本模块提供两层廉价检查，词汇沿用 RFC-0030 Pulse 的 ``source_evidence``
（freshness / snapshot_id / source_generation / reason），不另起一套：

1. ``index_identity``：廉价的索引内容身份（解析后的库路径、发布 generation、
   ``ast_index`` 行数与最新 ``indexed_at``、``edges`` 最大 rowid）。
   内存调用图绑定该身份，身份变化即重建。
2. ``relation_source_evidence``：只复核答案涉及的文件（O(k)）。答案为空
   （绝对否定）时，额外在限时预算内复核全部已索引文件的戳记，因为“确定的
   不存在”是最有害的错误答案；该路径不遍历目录树发现新文件。

两层都不能证明全仓源码与索引一致，因此通过时报告 ``unknown`` /
``SOURCE_REVALIDATION_SCOPED``，从不报告 ``fresh``；检测到差异时报告
``stale`` / ``SOURCE_INDEX_MISMATCH`` 并给出真正会刷新的 next_step。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from collections.abc import Iterable, Sequence
from time import perf_counter_ns
from typing import Any, NamedTuple

#: 与 Pulse 相同的稳定过期原因（api/pulse_evidence.py 的 _STALE_REASONS）。
STALE_REASON = "SOURCE_INDEX_MISMATCH"
#: 范围内文件均与索引一致，但范围外文件未复核，所以只能是 unknown。
SCOPED_REASON = "SOURCE_REVALIDATION_SCOPED"
#: 复核超出预算或索引不可读，沿用既有的范围未知原因。
UNKNOWN_REASON = "SOURCE_SCOPE_UNKNOWN"
#: 没有可用索引，沿用 Pulse 的缺失原因。
MISSING_REASON = "MISSING_INDEX"

#: 会真正刷新索引的命令（MCP 与 CLI 两个入口）。
REFRESH_COMMAND = (
    "`index action=cache mode=index` (CLI: `--ast-cache --ast-cache-mode index`)"
)

#: 绝对否定路径的整体复核期限；超出即为 unknown，不以部分结果冒充一致。
#: #1594：callers 的 complete 现在取决于此复核；实测 2,432 个文件的仓库在
#: Windows 上需 0.40–0.51 s，0.5 s 期限会让同一答案随机降级，故放宽到 2 s。
_ABSENCE_SCAN_DEADLINE_SECONDS = 2.0
#: next_step 中最多点名的变更文件数；找到这么多后即可停止复核。
_NAMED_FILES = 3
#: 单条 SQL IN 子句的参数上限，低于 SQLite 默认变量上限。
_SQL_CHUNK = 500


def index_identity(project_root: str) -> tuple[Any, ...]:
    """返回廉价且稳定的索引内容身份；重建索引或 generation 切换都会改变它。

    不能使用主库/WAL 的物理戳记：实测每次打开 ASTCache 都会向 WAL 写入
    （约 57 KB），物理戳记每次调用都变，内存图将每次重建。这里改用内容身份：
    发布 generation、``ast_index`` 的行数与最新 ``indexed_at``，以及
    ``edges`` 的最大 rowid。任何文件重新索引都会刷新 ``indexed_at``，
    增删文件会改变行数或最新时间，新写入的调用边会推高 rowid。
    三条查询都走聚合或主键，开销与一次 SQL 查询相当，不遍历源码树。

    dogfood 第 7 轮：``MAX(indexed_at)`` 位于大 JSON 列之后、无索引，取值要遍历
    溢出页，356 MB 的库每次约 140 ms。结果因此按库文件与 WAL 的 stat 证据记忆
    （:func:`_database_stamps`）：任何提交都会改变其中之一的大小或 mtime，证据
    相同即返回同一身份；证据处于时间戳竞争窗口内时不记忆。
    """
    from ...cache.generation_routing import resolve_index_location

    try:
        location = resolve_index_location(project_root)
    except (OSError, ValueError) as exc:
        return ("unresolvable", type(exc).__name__, str(exc))
    generation = getattr(location.selector, "generation_id", None)
    database = location.path
    if not database.is_file():
        return (str(database), generation, "absent")
    stamps = _database_stamps(str(database))
    memo_key = (str(database), generation, stamps)
    if stamps is not None:
        cached = _IDENTITY_MEMO.get(str(database))
        if cached is not None and cached[0] == memo_key:
            return cached[1]
    identity = _read_index_identity(database, generation)
    if (
        stamps is not None
        and identity[2:3] != ("unreadable",)
        and _database_stamps(str(database)) == stamps
    ):
        if len(_IDENTITY_MEMO) >= _IDENTITY_MEMO_MAX:
            _IDENTITY_MEMO.pop(next(iter(_IDENTITY_MEMO)))
        _IDENTITY_MEMO[str(database)] = (memo_key, identity)
    return identity


#: ``index_identity`` 的记忆：库路径 -> ((库, generation, stat 证据), 身份)。
_IDENTITY_MEMO: dict[str, tuple[tuple[Any, ...], tuple[Any, ...]]] = {}
_IDENTITY_MEMO_MAX = 32
#: mtime 距当前不足此值的库文件不记忆（同一时间戳刻度内的第二次写入不改元数据）。
_IDENTITY_RACY_WINDOW_NS = 5_000_000_000
#: 与库内容相关的旁路文件：WAL 承载已提交但未检查点的页。
_DATABASE_SIDECARS = ("", "-wal", "-journal")


def _database_stamps(database: str) -> tuple[Any, ...] | None:
    """库文件及其 WAL / 回滚日志的 stat 证据；竞争窗口内或不可读为 None。"""
    stamps: list[Any] = []
    now = time.time_ns()
    for suffix in _DATABASE_SIDECARS:
        try:
            info = os.stat(database + suffix)
        except FileNotFoundError:
            stamps.append(None)
            continue
        except OSError:
            return None
        if now - info.st_mtime_ns < _IDENTITY_RACY_WINDOW_NS:
            return None
        stamps.append(
            (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev)
        )
    return tuple(stamps)


def _read_index_identity(database: Any, generation: Any) -> tuple[Any, ...]:
    """不经记忆、直接从库读取的内容身份。"""
    try:
        # 与 is_ast_index_stale 相同：rw 打开拒绝创建空库，query_only 保证只读。
        conn = sqlite3.connect(
            database.absolute().as_uri() + "?mode=rw",
            uri=True,
            timeout=10,
            check_same_thread=False,
        )
        try:
            conn.execute("PRAGMA query_only=ON")
            files = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(indexed_at), '') FROM ast_index"
            ).fetchone()
            edges = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM edges").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return (str(database), generation, "unreadable", type(exc).__name__)
    return (str(database), generation, tuple(files), tuple(edges))


def _stamp(path: str) -> tuple[int, int] | None:
    """单个文件的 (mtime_ns, size)；文件不存在时为 None。"""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


#: 文件数达到此值才并行 stat；更少时线程开销大于收益。
_PARALLEL_STAT_MIN = 64
#: 并行 stat 的线程数（``os.stat`` 释放 GIL）。
_STAT_WORKERS = 8
_LINUX = sys.platform == "linux"
_LARGE_SCAN = 4096
_STAT_BATCH = 32
# Elasticsearch 热目录短时可达 16 微秒，过早切到八线程反而放大尾延迟。
_FAST_STAT_NS = 24_000


def _prefetch_stamps(
    paths: Sequence[str], expected: Sequence[tuple[int, int]] | None = None
) -> list[tuple[int, int] | None] | None:
    """按顺序取得每个路径的 ``_stamp``；文件少时返回 None（调用方逐个 stat）。

    dogfood 第 7 轮：Windows 上逐个 ``os.stat`` 约 2,450 个已索引文件占单次
    ``nav callers`` 约 0.2–0.4 s。复核逻辑不变：每个文件仍在本次调用中重新
    stat，只是由线程分块并发完成。
    """
    if len(paths) < _PARALLEL_STAT_MIN:
        return None
    prefix: list[tuple[int, int] | None] = []
    if _LINUX and len(paths) >= _LARGE_SCAN:
        # 热目录中的 stat 很快，多线程争用反而昂贵。按批测量本次实际读取，
        # 遇到慢盘则只把尚未检查的路径交给线程池，绝不跨请求复用戳记。
        # 连续慢批次才切换，避免单次调度停顿改变整个查询的读取方式。
        slow_batches = elapsed = 0
        for start in range(0, len(paths), _STAT_BATCH):
            batch = paths[start : start + _STAT_BATCH]
            begin = perf_counter_ns()
            if expected is None:
                prefix.extend(_stamp(path) for path in batch)
            else:
                # 逐项读取后只为实际变化分配新元组，减轻大仓热查询的垃圾回收负担。
                for path, prior in zip(
                    batch, expected[start : start + len(batch)], strict=True
                ):
                    try:
                        info = os.stat(path)
                    except OSError:
                        prefix.append(None)
                        continue
                    if info.st_mtime_ns == prior[0] and info.st_size == prior[1]:
                        prefix.append(prior)
                    else:
                        prefix.append((info.st_mtime_ns, info.st_size))
            duration = perf_counter_ns() - begin
            elapsed += duration
            slow = duration > len(batch) * _FAST_STAT_NS
            slow_batches = slow_batches + 1 if slow else 0
            # 短暂抖动不能推翻本次已经测得的大量快速读取。
            if slow_batches >= 3 and elapsed > len(prefix) * _FAST_STAT_NS:
                break
        paths = paths[len(prefix) :]
        if not paths:
            return prefix

    from concurrent.futures import ThreadPoolExecutor

    chunk = -(-len(paths) // _STAT_WORKERS)
    parts = [paths[start : start + chunk] for start in range(0, len(paths), chunk)]
    with ThreadPoolExecutor(max_workers=len(parts)) as executor:
        results = list(executor.map(lambda part: [_stamp(p) for p in part], parts))
    return prefix + [stamp for part in results for stamp in part]


def _scoped_stamps(
    paths: Sequence[str], expected: Sequence[tuple[int, int]] | None = None
) -> list[tuple[int, int] | None] | None:
    """``_prefetch_stamps``；RFC-0041 查询作用域内每个路径只 stat 一次。

    一次统一查询对许多 0 调用方的名字各做一次全量复核，同一批已索引文件被逐一
    重复 stat（TSA 自身约 2.6k 个文件 × 每个名字）。作用域内一个答案只对应一个
    源码时刻，因此复用首次 stat 的结果（``query_scope.scoped_stats``，与
    ``reference_vocab`` 共用）；作用域外照旧每次实时 stat。
    """
    from ...query_scope import in_scope, scoped_stats

    if not in_scope():
        return _prefetch_stamps(paths, expected)
    return [
        None if info is None else (info.st_mtime_ns, info.st_size)
        for info in scoped_stats(paths)
    ]


def _evidence(freshness: str, reason: str) -> dict[str, Any]:
    """与 Pulse 相同的证据结构；nav 未经快照认证，因此身份字段为 None。"""
    return {
        "freshness": freshness,
        "snapshot_id": None,
        "source_generation": None,
        "reason": reason,
    }


def relation_source_evidence(
    cache: Any,
    project_root: str | None,
    files: Iterable[str],
    *,
    absence: bool,
    verify_content: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """复核答案所依据的索引戳记与磁盘源码，返回 (证据, 已变更文件)。"""
    if cache is None or not project_root:
        return _evidence("missing", MISSING_REASON), []
    deadline = time.monotonic() + _ABSENCE_SCAN_DEADLINE_SECONDS
    try:
        conn = cache.get_conn()
        scoped = _scoped_rows(conn, files)
        rows = _scan_inputs(cache, conn, project_root) if absence else scoped
    except (sqlite3.Error, AttributeError, OSError):
        return _evidence("unknown", UNKNOWN_REASON), []
    changed = _changed_files(project_root, rows, deadline if absence else None)
    if verify_content and changed == []:
        changed = _changed_contents(project_root, scoped, deadline)
    if changed is None:
        return _evidence("unknown", UNKNOWN_REASON), []
    if changed:
        return _evidence("stale", STALE_REASON), changed
    return _evidence("unknown", SCOPED_REASON), []


def _changed_contents(
    root: str, rows: list[tuple[str, int, int, str]], deadline: float
) -> list[str] | None:
    """#2183：仅复核声明和调用方的内容。全仓戳记匹配也不能代替这一项。"""
    from ...indexing_snapshot import (
        _INDEX_SOURCE_BYTE_LIMIT,
        decode_index_source,
        index_source_content_hash,
    )
    from ...source_oracle import SourceOracleError, safe_index_source_path

    changed: list[str] = []
    try:
        for path, _, _, expected in sorted(rows):
            current = safe_index_source_path(
                root, path, deadline=deadline, limit=_INDEX_SOURCE_BYTE_LIMIT
            )
            if current.kind != "file" or current.data is None:
                return changed or None
            if index_source_content_hash(decode_index_source(current.data)) != expected:
                changed.append(path)
                if len(changed) == _NAMED_FILES:
                    break
    except (OSError, ValueError, SourceOracleError):
        return changed or None
    return changed


def _scoped_rows(conn: Any, files: Iterable[str]) -> list[tuple[str, int, int, str]]:
    """读取答案涉及文件的索引戳记；未入索引的文件不在复核范围内。"""
    wanted = sorted({path for path in files if path})
    rows: list[tuple[str, int, int, str]] = []
    for start in range(0, len(wanted), _SQL_CHUNK):
        chunk = wanted[start : start + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        rows.extend(
            (str(row[0]), int(row[1]), int(row[2]), str(row[3]))
            for row in conn.execute(
                "SELECT file_path, mtime_ns, file_size, content_hash "  # nosec B608
                f"FROM ast_index WHERE file_path IN ({marks})",
                chunk,
            )
        )
    return rows


def _all_rows(conn: Any) -> list[tuple[str, int, int, str]]:
    """读取全部已索引文件的戳记，供绝对否定路径的限时复核。"""
    return [
        (str(row[0]), int(row[1]), int(row[2]), str(row[3]))
        for row in conn.execute(
            "SELECT file_path, mtime_ns, file_size, content_hash FROM ast_index"
        )
    ]


_Row = tuple[str, int, int, str]


class _ScanInputs(NamedTuple):
    """只保存索引内的基线以及路径，绝不保存实际源码的 stat 结果。"""

    rows: tuple[_Row, ...]
    paths: tuple[str, ...]
    indexed: frozenset[str]
    expected: tuple[tuple[int, int], ...]


# 只保留最近的一份。并发未命中可以重复准备，键与完整不可变值一起替换。
_last_inputs: tuple[tuple[Any, ...], _ScanInputs] | None = None
_MAX_ROWS = 50_000
_MAX_PATH_CHARS = 8_000_000


def _scan_inputs(cache: Any, conn: Any, root: str) -> _ScanInputs | list[_Row]:
    """只对已发布的只读库复用静态数据。换代、旁路文件变化或证据缺失都重读。"""
    global _last_inputs
    from ...cache import index_file_facts as facts

    if getattr(cache, "_read_only", False) is not True:
        return _all_rows(conn)
    database = facts.database_of(conn)
    stamp = facts.evidence(database)
    if stamp is None:
        return _all_rows(conn)
    key = (root, stamp)
    prior = _last_inputs
    if prior is not None and prior[0] == key:
        return prior[1]
    rows = _all_rows(conn)
    if len(rows) > _MAX_ROWS or facts.evidence(database) != stamp:
        return rows
    rows.sort()
    paths = tuple(os.path.join(root, row[0]) for row in rows)
    result = _ScanInputs(
        tuple(rows),
        paths,
        frozenset(row[0] for row in rows),
        tuple((mtime, size) for _, mtime, size, _ in rows),
    )
    if sum(map(len, paths)) <= _MAX_PATH_CHARS:
        _last_inputs = (key, result)
    return result


def cached_index_paths(cache: Any, conn: Any, root: str) -> frozenset[str] | None:
    """从已核验的只读输入提取路径。未命中时由调用方只读路径列。"""
    from ...cache import index_file_facts as facts

    prior = _last_inputs
    if prior is None or getattr(cache, "_read_only", False) is not True:
        return None
    database = facts.database_of(conn)
    stamp = facts.evidence(database)
    if stamp is None or prior[0] != (root, stamp):
        return None
    paths = prior[1].indexed
    return paths if facts.evidence(database) == stamp else None


def _changed_files(
    project_root: str,
    rows: list[_Row] | _ScanInputs,
    deadline: float | None,
) -> list[str] | None:
    """返回与索引不一致的文件（最多点名数个）；超出期限返回 None。

    大小不同即为变更；大小相同且 mtime 相同视为未变；仅 mtime 不同时比较
    内容摘要，与增量同步 ``file_changed`` 使用同一归一化摘要，避免 touch 误报。
    """
    from ...cache import stat_evidence
    from ...incremental_sync_support import file_content_hash

    ordered: Sequence[_Row]
    paths: Sequence[str]
    if isinstance(rows, _ScanInputs):
        ordered, paths = rows.rows, rows.paths
    else:
        ordered = sorted(rows)
        paths = [os.path.join(project_root, row[0]) for row in ordered]
    stamps = _scoped_stamps(
        paths, rows.expected if isinstance(rows, _ScanInputs) else None
    )
    # 每次仍逐文件取新戳记。全部等于索引基线时无需载入旁证或逐项读取时钟。
    if (
        isinstance(rows, _ScanInputs)
        and stamps is not None
        and tuple(stamps) == rows.expected
    ):
        if deadline is not None and time.monotonic() > deadline:
            return None
        return []
    # #1707：只有 mtime 变化、已在刷新时核对过内容的文件，由 stat 证据作证。
    evidence = stat_evidence.load(project_root)
    changed: list[str] = []
    for index, (rel_path, mtime_ns, size, content_hash) in enumerate(ordered):
        if deadline is not None and time.monotonic() > deadline:
            return None
        abs_path = paths[index]
        disk = stamps[index] if stamps is not None else _stamp(abs_path)
        if disk is None or disk[1] != size:
            changed.append(rel_path)
        elif disk[0] != mtime_ns and not stat_evidence.vouches(
            evidence, rel_path, disk, (size, content_hash)
        ):
            try:
                if file_content_hash(abs_path) != content_hash:
                    changed.append(rel_path)
            except OSError:
                changed.append(rel_path)
        if len(changed) >= _NAMED_FILES:
            break
    return changed


def stale_next_step(changed: list[str]) -> str:
    """过期答案的可执行下一步：点名变更文件并给出真正刷新索引的命令。"""
    return (
        f"Source changed since the index was built: {', '.join(changed)}. "
        "This answer reflects the index, not the edited files. "
        f"Run {REFRESH_COMMAND} to refresh, then retry."
    )


def not_in_index_hint(
    func_name: str, evidence: dict[str, Any], *, indexed: bool = False
) -> str:
    """符号不在索引中时的提示；索引可能过期时不得归咎于拼写。

    ``indexed`` 为真表示符号有定义行（#1578）：此时零结果是关于调用边的事实，
    不得说成"不在索引中"并建议重建索引。索引过期的提示由 ``apply_source_evidence``
    统一前置，这里不重复。
    """
    if indexed:
        return (
            f"{func_name!r} is defined in the index and no resolved call edge "
            "reaches it."
        )
    if evidence.get("freshness") == "stale":
        return (
            f"Symbol {func_name!r} is not in the index, but the index is stale, "
            "so this is not evidence of absence."
        )
    return (
        f"Symbol {func_name!r} not in the index. If it was added or renamed "
        f"since the last index, run {REFRESH_COMMAND} and retry; otherwise "
        "check spelling or run --codegraph-navigate to browse."
    )


def relation_files(cache: Any, func_name: str, entries: list[dict]) -> list[str]:
    """答案涉及的文件：目标符号的声明文件加上每条关系所在的文件。

    路径统一为索引使用的 POSIX 形式；与索引行不匹配的路径不在复核范围内，
    结果只会更保守（unknown），不会因此宣称一致。
    """
    files = [str(entry.get("file") or "") for entry in entries]
    if cache is not None:
        files.extend(cache.symbol_declaring_files(func_name.rpartition(".")[2]) or ())
    return [path.replace("\\", "/") for path in files]


#: ``source_evidence.reason`` when the project has no index at all.
MISSING_INDEX_REASON = "MISSING_INDEX"
#: #1943: without an index the answer is parsed on every call and cannot be
#: certified; the one command that changes that must come first.
INDEX_BUILD_STEP = (
    "No index for this project: build it once with "
    "`index action=auto mode=warm` (CLI: `--autoindex --autoindex-mode warm`), "
    "then ask again for a certified, warm answer."
)


def _prepend_index_build_step(result: dict[str, Any]) -> None:
    """Put :data:`INDEX_BUILD_STEP` first in ``next_step`` and ``agent_summary``.

    Verdict and completeness are untouched: this only adds the next step.
    A ``complete`` answer needs no build step to be trusted, so it is left as is.
    """
    if result.get("completeness") == "complete":
        return
    previous = result.get("next_step")
    if previous and INDEX_BUILD_STEP not in previous:
        result["next_step"] = f"{INDEX_BUILD_STEP} {previous}"
    elif not previous:
        result["next_step"] = INDEX_BUILD_STEP
    summary = result.get("agent_summary")
    if isinstance(summary, dict):
        step = summary.get("next_step")
        if not step:
            summary["next_step"] = INDEX_BUILD_STEP
        elif INDEX_BUILD_STEP not in step:
            summary["next_step"] = f"{INDEX_BUILD_STEP} {step}"


def apply_source_evidence(
    result: dict[str, Any], evidence: dict[str, Any], changed: list[str]
) -> None:
    """把证据写入响应；过期时把刷新步骤置于 next_step 与 agent_summary 之首。

    过期索引下的答案不是普通答案：信封契约把 stale cache 归为 ``WARN``，且
    源码已变的文件让 ``complete`` 的证明不再成立（dogfood 2026-11-09 P1-1：
    此前改一行代码后 ``--callers`` 仍是 ``INFO`` + 旧计数，只有嵌套的
    ``source_evidence.freshness`` 和散文 next_step 透露过期）。
    """
    result["source_evidence"] = evidence
    if evidence.get("reason") == MISSING_INDEX_REASON:
        _prepend_index_build_step(result)
        return
    if evidence.get("freshness") != "stale":
        return
    # NOT_FOUND 已经是「没有答案」：它自带 source_evidence 与
    # "not evidence of absence" 的 next_step，再降级只会让平台差异把
    # 同一个答案判成不同档位（Windows 的 mtime 粒度实测）。WARN 留给那些
    # 看起来是确定结论的答案。
    if result.get("verdict") not in (None, "ERROR", "NOT_FOUND"):
        result["verdict"] = "WARN"
    # 完整性由认证层负责：源码不一致时它已经给出 incomplete/unknown 并带
    # SOURCE_INDEX_MISMATCH，这里只把该原因提到首位并把 verdict 降为 WARN。
    reasons = list(result.get("completeness_reasons") or [])
    if STALE_REASON not in reasons:
        reasons.insert(0, STALE_REASON)
    result["completeness_reasons"] = reasons
    result["completeness_reason"] = reasons[0]
    result["stale"] = True
    step = stale_next_step(changed)
    previous = result.get("next_step")
    result["next_step"] = f"{step} {previous}" if previous else step
    summary = result["agent_summary"]
    summary["next_step"] = result["next_step"]
    summary["verdict"] = result["verdict"]
    summary["summary_line"] = f"{summary['summary_line']} (index stale)"
