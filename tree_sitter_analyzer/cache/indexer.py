"""Indexing helpers for ASTCache."""
# ruff: noqa: E402, F401, I001

from __future__ import annotations

import fnmatch
import json
import logging
import os
import sqlite3
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from functools import partial
from typing import Any, cast


from ..constants import EXCLUDE_DIRS as _EXCLUDE_DIRS
from ..source_directories import prune_child, prune_directory
from ..ignore_rules import IgnoreRules
from ..ignore_rules import is_gitignored as _is_gitignored
from ..ignore_rules import load_ignore_rules as _load_ignore_rules
from ..index_candidate_walker import (
    CandidateDiscoveryBudgetExceeded,
    CandidateDiscoveryError,
)
from ..index_source_scope import default_exclude_patterns as _default_exclude_patterns
from ..index_source_snapshot import (
    SourceScopeDescriptor,
    canonical_source_scope_descriptor,
    make_source_scope_descriptor,
    parse_source_scope_descriptor,
    validate_full_index_source_scope,
)
from ..index_symbol_projection import (
    converge_symbol_projection,
    symbol_projection_is_exact,
)
from ..indexing_limits import normalize_index_max_files
from ..indexing_snapshot import (
    IndexCandidateSnapshot,
    IndexFileFingerprint,
    IndexSnapshotEntry,
    build_index_candidate_snapshot,
    changed_since_snapshot,
    validate_index_candidate_snapshot,
    walk_index_candidate_entries,
)
from ..languages.lang_extension_map import EXT_TO_LANG as _EXT_TO_LANG
from ..project_graph import _language_from_ext
from .build_state import (
    clear_build_in_progress as _clear_build_in_progress,
)
from .build_state import (
    mark_build_in_progress as _mark_build_in_progress,
)
from .callgraph_state import (
    clear_call_graph_built as _clear_call_graph_built,
)
from .callgraph_state import (
    clear_call_graph_built_strict as _clear_call_graph_built_strict,
)
from .callgraph_state import (
    mark_call_graph_built as _mark_call_graph_built,
)
from .callgraph_state import (
    mark_call_graph_built_strict as _mark_call_graph_built_strict,
)
from .helpers import (
    _make_error_entry,
    _project_index_activation_enabled,
)
from .schema import (
    clear_activation_for_file as _clear_activation_for_file_fn,
)

logger = logging.getLogger(__name__)


def _normalize_relative_path(value: str) -> str:
    """Treat backslash as a separator only on Windows."""
    return value.replace("\\", "/") if os.name == "nt" else value


def _remove_ladybug_from_pinned_cache(cache_fd: int) -> bool:
    """Remove the optional mirror relative to its identity-bound directory."""
    try:
        os.stat("knowledge-graph.lbug", dir_fd=cache_fd, follow_symlinks=False)
        os.unlink("knowledge-graph.lbug", dir_fd=cache_fd)
        return True
    except FileNotFoundError:
        return False


def _invalidate_ladybug(cache: Any, root_fd: int | None) -> bool:
    """Invalidate the mirror without leaving a pinned-cache mutation boundary."""
    if root_fd is not None:
        if not getattr(cache, "_uses_project_mirror", True):
            return False
        cache_fd = getattr(cache, "_cache_dir_fd", None)
        if cache_fd is None:
            raise OSError("AST_CACHE_DIRECTORY_UNBOUND")
        return _remove_ladybug_from_pinned_cache(cache_fd)
    from ..knowledge_graph.stores import LadybugKnowledgeGraphStore

    return LadybugKnowledgeGraphStore(cache.project_root).remove_if_exists()


# Corpus-directory patterns excluded from full-index (REQ-E-016).
# Uses fnmatch syntax relative to the project root (forward-slash normalised).
# #1697：与同步路由共用 ``index_source_scope`` 的唯一来源。
_DEFAULT_EXCLUDE_PATTERNS: frozenset[str] = _default_exclude_patterns()

# Extensions that have a plugin but are NOT wired for full-index
# (REQ-E-020).  When a file with one of these extensions is encountered and
# language_fn returns None, a one-time WARNING is emitted so callers know why
# the file was silently skipped.
_PLUGIN_EXTS: frozenset[str] = frozenset(
    {
        ".css",
        ".html",
        ".md",
        ".sql",
        ".yaml",
        ".yml",
    }
)

# De-duplication set: only warn once per extension per process lifetime.
_warned_extensions: set[str] = set()

# 提取版本与 ast_cache.py 保持一致，同时保留依赖加载投影的失效契约。
# v39：按语言分类驱动提取，修复成员作用域与 C++ 函数名称恢复。
# v40：Python 调用边携带接收者类型线索（RFC-0038 receiver_hint）。
# v41：接收者未被证明的调用不再按项目唯一方法名绑定为 project（#1669）。
# v42：改名导入的调用解析到真实目标，并在 metadata 中记录 import_alias（#1670）。
# v43：继承方法的 self.m() 调用按 MRO 解析到最近的定义（#1677）。
# v44：继承方法经单例 / 构造 / 注解 / super() 接收者按 C3 MRO 解析，闭包继承外层构造类型（#1699）。
# v45：经模块属性调用的再导出名（`owner._f()`）解析到真实定义（#1705）。
# v46：symbols_json 记录 `global` / 模块级 `del` 重新绑定的名字，进入范围回填的解析面（#1721）。
# v47：JS 经默认导出对象 / 命名空间导入的 `obj.m()` 解析到定义，symbols_json 记录 JS 导出形状（#1741）。
# v48：lambda / 非方法函数参数 `self` 的调用写作 `(self).m`，不按方法接收者解析（#1739）。
# v50：JS/TS 字符串字面量成员名去掉引号记录，`obj["m"]()` 按成员 `m` 记为调用（#1762）。
# v51：JS/TS 以常量定义的箭头函数 / 函数表达式按常量名索引为函数，函数体内调用归属于它（#1763）。
# v52：TS 调用经 ES 模块导入 / 再导出 / 项目包说明符解析到定义，symbols_json 记录 TS 导出形状与再导出（#1764 / #1768）。
# v53：TS 类的 `extends` 基类写入 parents；`const X = class extends B {...}` 以常量名索引为类（#1765）。
# v54：Python `@overload` 存根在 symbols_json 中标记 overload，构图时由唯一的实现代表（#1773）。
# v55：Kotlin 裸调用 / this 调用在边 metadata 中记录隐式接收者范围 kotlin_scope（#1926）。
# v57：同一文件的 Go 函数返回值绑定接收者，旧索引必须重抽（#2009）。
# v58：同包其他文件的 Go 函数返回值，以及函数字面量参数上的方法调用（#2029）。
# v58：C# new 记下类型路径和实参个数，用来选择构造函数（#2030）。
# v59：上面两条 v58 来自不同分支。合并后的索引同时包含两边，58 号缓存必须重抽。
# v60：Java 类型引用、对象创建、类字面量写入 references 边（#2002）。v59 已用于 Go/C#，两边同时进索引时必须再升一版。
# v61：Kotlin 调用点记录形参与 when 类型证据。
# v62：Java 静态重载按声明形参与调用实参个数绑定，重抽旧索引中的按名称首选结果。
# v63：Java 同行同名调用按方法名的字节列区分。
# v64：Java 声明类型是作用域内的类型参数时，不再写入 receiver_hint（#2217）。
# v65：Java 声明类型按调用点的作用域解析（#2218）。解析结果存在边里，旧索引的边要重算。
_AST_CACHE_EXTRACTOR_VERSION = 65
# #1673：写入方核验符号投影的期限（秒）。未核完会被当作不精确并重写全部投影，
# 因此写入方不使用读者的 5 秒期限；与认证盖戳的期限（120 秒）一致。
_WRITER_PROJECTION_SECONDS = 120.0


def _walk_source_files(project_root: str) -> Iterator[str]:
    ignore_rules: dict[str, IgnoreRules] = {
        "": _load_ignore_rules(project_root, "", [])
    }
    for dirpath, dirnames, filenames in os.walk(project_root):
        rel_dir = os.path.relpath(dirpath, project_root)
        if rel_dir == os.curdir:
            rel_dir = ""
        inherited = ignore_rules[rel_dir]
        retained: list[str] = []
        for dirname in dirnames:
            child_rel = os.path.join(rel_dir, dirname) if rel_dir else dirname
            if prune_directory(dirname, child_rel, _EXCLUDE_DIRS):
                continue
            candidate = os.path.join(dirpath, dirname)
            if os.path.islink(candidate):
                if not _is_gitignored(child_rel, inherited, directory=False):
                    if os.path.splitext(dirname)[1].lower() in _EXT_TO_LANG:
                        yield candidate
                continue
            if _is_gitignored(child_rel, inherited, directory=True):
                continue
            ignore_rules[child_rel] = _load_ignore_rules(
                project_root, child_rel, inherited
            )
            retained.append(dirname)
        dirnames[:] = retained
        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext in _EXT_TO_LANG:
                file_rel = os.path.join(rel_dir, fname) if rel_dir else fname
                if _is_gitignored(file_rel, inherited, directory=False):
                    continue
                yield os.path.join(dirpath, fname)


def _bounded_selected_supported_paths(
    project_root: str,
    max_files: int,
    language_filter: str | None,
    exclude_patterns: frozenset[str] | None,
) -> set[str] | None:
    """Rediscover the candidate-less run's exact bounded persisted path scope."""
    selected: set[str] = set()
    count = 0

    def legacy_candidates() -> Iterator[str]:
        # This fallback restores the pre-P0.1 operational marker on Windows.
        # It is never used by the authoritative manifest path, which remains
        # POSIX descriptor-bound and reports unsupported on this platform.
        def raise_walk_error(exc: OSError) -> None:
            raise exc

        for dirpath, dirnames, filenames in os.walk(
            project_root, onerror=raise_walk_error
        ):
            retained: list[str] = []
            for dirname in dirnames:
                candidate = os.path.join(dirpath, dirname)
                if prune_child(project_root, candidate, dirname, _EXCLUDE_DIRS):
                    continue
                if os.path.islink(candidate):
                    if os.path.splitext(dirname)[1].lower() in _EXT_TO_LANG:
                        yield candidate
                    continue
                retained.append(dirname)
            dirnames[:] = retained
            for filename in filenames:
                yield os.path.join(dirpath, filename)

    try:
        candidates = (
            walk_index_candidate_entries(
                project_root, excluded_dir_names=frozenset(_EXCLUDE_DIRS)
            )
            if os.name == "posix"
            else legacy_candidates()
        )
        for abs_path in candidates:
            # Match the legacy walk's supported-extension window: unsupported
            # entries are still charged by the authoritative walker, but do not
            # consume max_files.
            if os.path.splitext(abs_path)[1].lower() not in _EXT_TO_LANG:
                continue
            if count >= max_files:
                return None
            count += 1
            rel_path = _normalize_relative_path(os.path.relpath(abs_path, project_root))
            if exclude_patterns and any(
                fnmatch.fnmatch(rel_path, pattern) for pattern in exclude_patterns
            ):
                continue
            language = _language_from_ext(abs_path)
            if language is None or (
                language_filter is not None and language != language_filter
            ):
                continue
            try:
                os.stat(abs_path, follow_symlinks=False)
            except OSError:
                return None
            selected.add(rel_path)
    except (CandidateDiscoveryBudgetExceeded, CandidateDiscoveryError, OSError):
        return None
    return selected


def _warn_unwired_plugin_extension(abs_path: str) -> None:
    """Emit the existing one-time warning for unsupported plugin extensions."""
    ext = os.path.splitext(abs_path)[1].lower()
    if ext and ext not in _warned_extensions and ext in _PLUGIN_EXTS:
        logger.warning(
            "Extension %s is registered in a plugin but not wired for "
            "full-index; use single-file mode for this language. File: %s",
            ext,
            abs_path,
        )
        _warned_extensions.add(ext)


from .indexer_io import (
    _clear_full_rebuild_rows,
    _delete_all_rows_if_present,
    check_cache_or_read,
    index_parallel,
    insert_index_row,
    parse_and_write,
    walk_and_partition,
)
from .indexer_snapshot import (
    _discard_snapshot_generation,
    _record_frozen_replay_mismatches,
    _snapshot_result_change_reason,
    _revalidate_committed_snapshot,
    _revalidate_snapshot_batch,
    _snapshot_result_is_stable,
    _unsafe_force_snapshot_result,
)


def _discard_with_root_lease(
    cache: Any, conn: sqlite3.Connection, rel_path: str, root_fd: int | None
) -> None:
    kwargs = {} if root_fd is None else {"root_fd": root_fd}
    _discard_snapshot_generation(cache, conn, rel_path, **kwargs)


def run_index_project(
    cache: Any,
    max_files: int = 20_000,
    force: bool = False,
    *,
    workers: int | None = None,
    resolve_only: bool = False,
    include_activation: bool | None = None,
    language_filter: str | None = None,
    exclude_patterns: frozenset[str] | None = None,
    candidate_snapshot: IndexCandidateSnapshot | None = None,
    source_scope: SourceScopeDescriptor | None = None,
    certify_manifest: bool = True,
) -> dict[str, Any]:
    import types
    from .index_project_runner import run_index_project as implementation

    bound = types.FunctionType(
        implementation.__code__,
        globals(),
        implementation.__name__,
        implementation.__defaults__,
        implementation.__closure__,
    )
    bound.__kwdefaults__ = implementation.__kwdefaults__
    return cast(
        dict[str, Any],
        bound(
            cache,
            max_files,
            force,
            workers=workers,
            resolve_only=resolve_only,
            include_activation=include_activation,
            language_filter=language_filter,
            exclude_patterns=exclude_patterns,
            candidate_snapshot=candidate_snapshot,
            source_scope=source_scope,
            certify_manifest=certify_manifest,
        ),
    )


def _call_graph_marker_is_built(conn: sqlite3.Connection) -> bool:
    """Require the shared exact current-pipeline marker predicate.

    Writer-side deadline (#1684): a timed-out check is not "not built".
    """
    from .callgraph_state import writer_marker_is_current

    return writer_marker_is_current(conn)


def _prune_to_selected_scope(
    cache: Any,
    conn: sqlite3.Connection,
    candidate: IndexCandidateSnapshot,
    *,
    root_fd: int | None = None,
) -> list[str]:
    """在事务内移除范围外（含已从磁盘删除，#1625）文件的主行与图行，返回其路径。"""
    selected = {entry.rel_path for entry in candidate.selected_entries}
    stale = {
        _normalize_relative_path(str(row[0]))
        for row in conn.execute("SELECT file_path FROM ast_index")
        if _normalize_relative_path(str(row[0])) not in selected
    }
    if not stale:
        return []
    try:
        for rel_path in stale:
            _discard_with_root_lease(cache, conn, rel_path, root_fd)
        _clear_call_graph_built_strict(conn)
    except Exception:
        conn.rollback()
        raise
    return sorted(stale)


def _candidate_paths_are_exact(
    cache: Any,
    conn: sqlite3.Connection,
    candidate: IndexCandidateSnapshot | None,
    stats: Mapping[str, Any],
    max_files: int,
    language_filter: str | None,
    exclude_patterns: frozenset[str] | None,
) -> bool:
    paths = {
        _normalize_relative_path(str(row[0]))
        for row in conn.execute("SELECT file_path FROM ast_index")
    }
    run_is_complete = bool(
        not stats.get("truncated_by_max_files", False)
        and stats.get("errors", 0) == 0
        and stats.get("backfill_errors", 0) == 0
        and stats.get("incomplete_skips", 0) == 0
        and stats.get("changed_during_run", 0) == 0
    )
    if candidate is None:
        # A cached legacy run may still contain rows for sources deleted since
        # its previous marker.  Reapply the same bounded max/exclude/language
        # selection semantics and certify only exact persisted path equality.
        discovered = _bounded_selected_supported_paths(
            cache.project_root,
            max_files,
            language_filter,
            exclude_patterns,
        )
        return bool(run_is_complete and discovered is not None and paths == discovered)
    selected = {entry.rel_path for entry in candidate.selected_entries}
    return bool(
        run_is_complete
        and not candidate.truncated_by_max_files
        and candidate.errors == 0
        and paths == selected
    )


def _update_authoritative_manifest(
    cache: Any,
    candidate_snapshot: IndexCandidateSnapshot | None,
    stats: dict[str, Any],
    source_scope: SourceScopeDescriptor,
) -> bool:
    """Certify only an exact, successful full-index inventory.

    Returns whether this call stamped a manifest (#1671: only a run that stamped
    may issue the converged-refresh record for a failure-free index).
    """
    conn = cache._get_conn()
    selected_paths = (
        {entry.rel_path for entry in candidate_snapshot.selected_entries}
        if candidate_snapshot is not None
        else set()
    )
    exact_paths = bool(
        candidate_snapshot is not None
        and candidate_snapshot.limited == 0
        and candidate_snapshot.errors == 0
        and stats.get("errors", 0) == 0
        and stats.get("changed_during_run", 0) == 0
        and stats.get("backfill_errors", 0) == 0
        and {
            _normalize_relative_path(str(row["file_path"]))
            for row in conn.execute("SELECT file_path FROM ast_index")
        }
        == selected_paths
    )
    from . import certification_tracking

    if not (exact_paths and _call_graph_marker_is_built(conn)):
        # 不盖章：撤销本轮的增量认证武装（TEMP 触发器不留到之后的写入）。
        certification_tracking.disarm(conn)
    if exact_paths and _call_graph_marker_is_built(conn):
        from ..index_snapshot_schema import stamp_full_index_manifest

        try:
            from ..incremental_sync_support import publication_candidate_rows

            stamp_full_index_manifest(
                conn,
                cache.project_root,
                source_scope,
                candidate_rows=publication_candidate_rows(cache, candidate_snapshot),
            )
            # RFC-0039：这次盖章是增量还是完整重算，以及原因。
            stats["certification"] = certification_tracking.last_decision(conn)
            return True
        except Exception as exc:
            # The stamper rolls back its transaction, preserving the prior
            # manifest. Revoke the prerequisite marker in a separate committed
            # transaction so direct ASTCache readers cannot trust this run.
            from .callgraph_state import clear_call_graph_built_strict

            clear_call_graph_built_strict(conn)
            conn.commit()
            logger.warning(
                "index snapshot manifest certification failed", exc_info=True
            )
            stats["manifest_warning"] = "INDEX_MANIFEST_CERTIFICATION_FAILED"
            # #1992：异常类型和消息是失败的检查，计数本身说明不了原因。
            stats["certification_error"] = f"{type(exc).__name__}: {exc}".replace(
                "\n", " "
            )[:300]
            from .publication_policy import certification_failure_detail

            stats["certification_error_details"] = [
                certification_failure_detail(
                    str(exc).replace("\n", " "), type(exc).__name__
                )
            ]
            stats["manifest_certification_failed"] = True
            stats["certification_errors"] = stats.get("certification_errors", 0) + 1
            stats["scope_complete"] = False
            stats["verdict"] = "WARN"
            return False
    if exact_paths and not _call_graph_marker_is_built(conn):
        stats["manifest_warning"] = "CALL_GRAPH_INCOMPLETE"
    # Do not delete a manifest epoch this operation did not publish. Status
    # compares source/index/marker fingerprints and classifies it as stale.
    return False


def _record_backfill_result(stats: dict[str, Any], key: str, result: Any) -> None:
    """Keep a helper diagnostic and fail closed unless it reports zero errors."""
    stats[key] = result
    if not isinstance(result, Mapping) or result.get("errors", 0) != 0:
        stats["backfill_errors"] += 1


def post_index_backfill(
    cache: Any,
    stats: dict[str, Any],
    *,
    root_fd: int | None = None,
) -> None:
    """Run backfills, recording suppressed failures for certification gates.

    #1696：能界定依赖时只重新解析受影响的边，否则全量；决定写入 ``stats``。
    """
    from . import backfill_scope

    conn = cache._get_conn()
    changed = None
    if not stats.get("changed_during_run"):
        changed = int(stats.get("indexed", 0) or 0) + int(stats.get("pruned", 0) or 0)
    decision = backfill_scope.decide(cache, conn, changed)
    stats["backfill_scope"] = decision.to_dict()
    # #1723：发布后内存调用图按同一范围增量更新。
    from .. import call_graph_incremental

    call_graph_incremental.note_scope(cache, decision)
    if changed == 0:
        skip_reason = _noop_skip_reason(cache, conn)
        if skip_reason is not None:
            # 输入没变且上一轮已在同一内容上收敛：回填只会重算同样的边。
            # 缺 marker / 缺收敛记录时一律照旧回填——那是 #1253 的自愈路径。
            stats["backfill_skipped"] = skip_reason
            stats.setdefault("backfill_errors", 0)
            return
    with backfill_scope.active(conn, decision.scope):
        _post_index_backfill(cache, stats, root_fd=root_fd)


def _noop_skip_reason(cache: Any, conn: Any) -> str | None:
    """无变化时是否有证据表明「上一轮已在同一内容上收敛」。None = 照旧回填。

    两条互不替代的证据：

    1. ``CERTIFIED_CONVERGED``：调用图已认证且解析已收敛；
    2. ``CONVERGED_STABLE_FAILURES``：只差已记录的稳定失败（#1671 的收敛记录，
       只在全部错误都是稳定失败、回填零错误的完整运行结束时签发，#1735 复用）。
       缺可选语法的仓库永远走这条：标记按设计保持撤销，但内容确实收敛过。
    """
    if _resolution_is_certified(cache, conn):
        return "CERTIFIED_CONVERGED"
    try:
        from .backfill_scope import published_parent
        from .stable_failures import converged_except_stable_failures

        if converged_except_stable_failures(conn, published_parent(cache)):
            return "CONVERGED_STABLE_FAILURES"
    except Exception:  # noqa: BLE001 — 判断不了就回填
        return None
    return None


def _resolution_is_certified(cache: Any, conn: Any) -> bool:
    """调用图已认证 **且** 解析已对当前索引状态收敛时返回 True。

    ``call_graph_built`` 包含认证语义（缺 optional grammar 时为 False），
    ``resolution_converged`` 读 ``ast_resolve_state`` 指纹。两者缺一律返回
    False：判断不了就照旧回填，保持 #1253 的自愈语义。
    """
    try:
        from .unresolved import resolution_converged

        return bool(cache.call_graph_built()) and resolution_converged(conn)
    except Exception:  # noqa: BLE001 — 判断不了就回填
        return False


def _post_index_backfill(
    cache: Any,
    stats: dict[str, Any],
    *,
    root_fd: int | None = None,
) -> None:
    stats.setdefault("backfill_errors", 0)
    try:
        # #1746：相对导入说明符按最终文件集合解析（与索引顺序无关），先于其他回填。
        # 不单列统计（响应体积不变）；失败照常计入 ``backfill_errors``。
        from .import_specifier_edges import resolve_import_specifier_edges

        resolve_import_specifier_edges(cache.get_conn())
    except Exception:
        stats["backfill_errors"] += 1
        logger.debug("import specifier backfill failed", exc_info=True)
    try:
        _record_backfill_result(
            stats, "cross_file_backfill", cache.backfill_cross_file_edges()
        )
    except Exception:
        stats["backfill_errors"] += 1
        logger.debug("cross-file backfill failed", exc_info=True)
    try:
        _record_backfill_result(
            stats, "synapse_backfill", cache._run_synapse_backfill()
        )
    except Exception:
        stats["backfill_errors"] += 1
        logger.debug("synapse backfill failed", exc_info=True)
    # ``insert_index_row`` already writes every file's graph edges during
    # commit on every SQLite backend. Re-deriving them here is pure duplicate
    # work: ~85 s on django (47 % of total index time) for an identical edge
    # set (244,590 rows either way, verified).
    try:
        _record_backfill_result(
            stats,
            "unresolved_refs_backfill",
            cache._run_unresolved_refs_backfill(),
        )
    except Exception:
        stats["backfill_errors"] += 1
        logger.debug("unresolved refs backfill failed", exc_info=True)
    if stats["backfill_errors"] == 0:
        try:
            from .unresolved import mark_resolution_converged

            mark_resolution_converged(cache._get_conn())
        except Exception:
            logger.debug("could not mark resolution converged", exc_info=True)
    try:
        # SQLite is the canonical graph index. LadybugDB is a derived projection
        # and must never survive an SQLite update as an implicitly fresh mirror.
        ladybug_removed = _invalidate_ladybug(cache, root_fd)
        if ladybug_removed:
            stats["knowledge_graph"] = {"ladybug_stale_removed": True}
    except Exception:
        logger.debug("auto knowledge graph build failed", exc_info=True)
