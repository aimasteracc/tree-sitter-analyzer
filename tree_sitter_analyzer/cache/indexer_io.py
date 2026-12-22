"""Focused cache I/O and partition helpers for project indexing."""

from __future__ import annotations

import fnmatch
import json
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    pass

from .._bounded_read import read_at_most
from ..indexing_limits import normalize_index_max_files
from ..indexing_snapshot import (
    _INDEX_SOURCE_BYTE_LIMIT,
    IndexCandidateSnapshot,
    IndexFileFingerprint,
    changed_since_snapshot,
    decode_index_source,
    validate_index_candidate_snapshot,
)
from .indexer import (
    _normalize_relative_path,
    _warn_unwired_plugin_extension,
)
from .schema import (
    clear_activation_for_file as _clear_activation_for_file_fn,
)


def check_cache_or_read(
    conn: sqlite3.Connection,
    rel_path: str,
    abs_path: str,
    stat: Any,
    content_hash_fn: Any,
    extractor_version: int,
    *,
    source_code: str | None = None,
) -> dict[str, Any] | tuple[str, str]:
    """核验当前源码摘要后复用缓存；元数据相同不意味着内容相同。"""
    row = conn.execute(
        "SELECT content_hash, mtime_ns, file_size, extractor_version "
        "FROM ast_index WHERE file_path = ?",
        (rel_path,),
    ).fetchone()
    if source_code is None:
        try:
            if stat.st_size > _INDEX_SOURCE_BYTE_LIMIT:
                raise OSError("source exceeds indexing byte limit")
            with open(abs_path, "rb") as f:
                # #1592：按文件大小读取，避免每个文件都预分配 64 MiB 缓冲。
                data = read_at_most(f, _INDEX_SOURCE_BYTE_LIMIT)
            if len(data) > _INDEX_SOURCE_BYTE_LIMIT:
                raise OSError("source exceeds indexing byte limit")
            source_code = decode_index_source(data)
        except OSError as e:
            return {"file": rel_path, "status": "error", "reason": str(e)}
    content_hash = content_hash_fn(source_code)
    if (
        row is not None
        and row["content_hash"] == content_hash
        and row["extractor_version"] >= extractor_version
    ):
        if (
            row["mtime_ns"] == int(stat.st_mtime_ns)
            and row["file_size"] == stat.st_size
        ):
            return {"file": rel_path, "status": "cached", "reason": "unchanged"}
        conn.execute(
            "UPDATE ast_index SET mtime_ns = ?, file_size = ? WHERE file_path = ?",
            (int(stat.st_mtime_ns), stat.st_size, rel_path),
        )
        conn.commit()
        return {"file": rel_path, "status": "cached", "reason": "content unchanged"}
    return source_code, content_hash


def parse_and_write(
    cache: Any,
    conn: sqlite3.Connection,
    abs_path: str,
    rel_path: str,
    language: str,
    stat: Any,
    source_code: str,
    content_hash: str,
    extractor_version: int,
    *,
    source_is_frozen: bool = False,
) -> dict[str, Any]:
    """解析与内容摘要绑定的同一份源码，再写入缓存行。"""
    from .extraction import (
        _extract_call_edges,
        _extract_imports,
        _extract_structure,
        _extract_symbols,
    )

    # 即使不是冻结文件，也不能重新走路径/mtime 缓存，取回与当前摘要不符的旧树。
    from .publication_policy import stable_failure

    try:
        result = cache.parser.parse_code(source_code, language, filename=abs_path)
    except RecursionError:
        # #1991：单文件递归溢出是稳定失败，其余文件仍可发布。
        return stable_failure(rel_path, "RecursionError while parsing", content_hash)
    if not result.success:
        # 解析器拒绝这份字节（如缺语法）属稳定失败，不冻结其余文件的发布（#1554）。
        return stable_failure(
            rel_path, result.error_message or "parse failed", content_hash
        )
    try:
        symbols = _extract_symbols(result.tree, source_code, language)
        imports = _extract_imports(symbols)
        structure = _extract_structure(symbols)
        call_edges = _extract_call_edges(result.tree, source_code, language, symbols)
    except RecursionError:
        return stable_failure(rel_path, "RecursionError while extracting", content_hash)
    indexed_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT OR REPLACE INTO ast_index "
        "(file_path, content_hash, language, mtime_ns, file_size, "
        "extractor_version, symbols_json, imports_json, structure_json, indexed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            rel_path,
            content_hash,
            language,
            int(stat.st_mtime_ns),
            stat.st_size,
            extractor_version,
            json.dumps(symbols, ensure_ascii=False),
            json.dumps(imports, ensure_ascii=False),
            json.dumps(structure, ensure_ascii=False),
            indexed_at,
        ),
    )
    # schema 已在初始化时验证；认证写失败必须回滚并上抛，不能提交未认证的新行。
    try:
        conn.execute(
            "UPDATE ast_index SET certified_at = ? WHERE file_path = ?",
            (int(time.time()), rel_path),
        )
    except sqlite3.DatabaseError:
        conn.rollback()
        raise
    from . import write as _write

    inserted = _write.write_fts5_symbols(
        conn, rel_path, language, symbols, cache.fts5_available
    )
    cache._write_imports_for_file(conn, rel_path, language, imports)  # noqa: SLF001
    if getattr(cache, "_project_activation_enabled", None) is False:
        # #1697：项目范围的同步遵循项目索引的 activation 策略（默认关闭）：
        # 只清除旧行，不排入单文件路径的 pending 队列行。
        _clear_activation_for_file_fn(conn, rel_path)
    else:
        cache._write_activation_for_file(conn, rel_path, inserted)  # noqa: SLF001
    # CALLS rows live in the unified ``edges`` table (B1.3 — no ast_call_edges).
    # Write the edges first so synapse resolution can UPDATE them in place.
    if not _write.write_graph_edges_for_file(
        conn, rel_path, language, symbols, imports, call_edges
    ):
        conn.rollback()
        return {
            "file": rel_path,
            "status": "error",
            "reason": "graph edge write failed",
            "certification_errors": 1,
        }
    # Cross-file resolution is deferred to the call-graph pipeline: the
    # per-file index pass sees only the files indexed so far, so import
    # targets for later files are unresolvable and same-named symbols in
    # other files win by sort order (dogfood F3, #1275). The pipeline runs
    # with the complete index and resolves every edge correctly.
    conn.commit()
    return {
        "file": rel_path,
        "status": "indexed",
        "symbols": len(symbols.get("symbols", [])),
        "call_edges": len(call_edges),
        "content_hash": content_hash[:16],
    }


def _unreadable_reason(entry: Any) -> str | None:
    """Reason a selected entry could not be read when its source was bound (#1654)."""
    from ..index_source_stream import unreadable_source_reason

    fingerprint = entry.fingerprint
    if fingerprint is None:
        return None
    return unreadable_source_reason(fingerprint.content_hash)


def walk_and_partition(
    cache: Any,
    conn: sqlite3.Connection,
    max_files: int,
    force: bool,
    activation_enabled: bool,
    walk_fn: Any,
    language_fn: Any,
    extractor_version: int,
    make_error_entry: Any,
    language_filter: str | None = None,
    exclude_patterns: frozenset[str] | None = None,
    candidate_snapshot: IndexCandidateSnapshot | None = None,
    *,
    snapshot_validated: bool = False,
) -> tuple[dict[str, Any], list[tuple[str, str]], int]:
    """Walk source files and partition into (stats, candidates, count).

    ``language_filter`` (#1018): when set, only files whose detected language
    equals it are considered; non-matching files are skipped BEFORE any parse
    attempt, so a Python-scoped run never tries to load an optional grammar
    (e.g. Swift) and never surfaces a "grammar not installed" error.

    ``snapshot_validated`` (#1673): the caller already ran
    ``validate_index_candidate_snapshot`` on this very snapshot at the start of
    the same operation, so the per-entry ``realpath`` / ``stat`` pass is not
    repeated (on Windows each ``realpath`` opens a handle; 2.5k files cost 2–4 s).
    Per-entry change detection (``changed_since_snapshot``) still runs.
    """
    max_files = normalize_index_max_files(max_files)
    candidates: list[tuple[str, str]] = []
    already_cached: list[dict[str, Any]] = []
    stats: dict[str, Any] = {
        "mode_used": "full" if force else "incremental",
        "indexed": 0,
        "cached": 0,
        "errors": 0,
        "skipped": 0,
        "incomplete_skips": 0,
        "processed": 0,
        "changed_during_run": 0,
        "changed_during_run_files": [],
        "files": [],
        "activation_enabled": activation_enabled,
        "truncated_by_max_files": False,
    }
    if force:
        indexed_map: dict[str, tuple[Any, ...]] = {}
    elif candidate_snapshot is not None:
        rows = conn.execute(
            "SELECT file_path, mtime_ns, file_size, extractor_version, content_hash "
            "FROM ast_index"
        ).fetchall()
        indexed_map = {
            r["file_path"]: (
                r["mtime_ns"],
                r["file_size"],
                r["extractor_version"],
                r["content_hash"],
            )
            for r in rows
        }
    else:
        rows = conn.execute(
            "SELECT file_path, mtime_ns, file_size, extractor_version FROM ast_index"
        ).fetchall()
        indexed_map = {
            r["file_path"]: (r["mtime_ns"], r["file_size"], r["extractor_version"])
            for r in rows
        }

    if candidate_snapshot is not None:
        restamped = 0
        supplied = getattr(cache, "_bound_source_digests", None)
        bound_digests: dict[str, str] = supplied if isinstance(supplied, dict) else {}
        if not snapshot_validated:
            validate_index_candidate_snapshot(
                cache.project_root, max_files, candidate_snapshot
            )
        stats["truncated_by_max_files"] = candidate_snapshot.truncated_by_max_files
        stats["snapshot_metrics"] = candidate_snapshot.metrics()
        count = len(candidate_snapshot.entries)
        for entry in candidate_snapshot.entries:
            if entry.decision == "excluded":
                stats["skipped"] += 1
                continue
            if entry.decision == "skipped":
                if entry.language is None:
                    _warn_unwired_plugin_extension(entry.abs_path)
                elif language_filter is not None:
                    # A language-scoped run cannot certify the process-global
                    # call-graph marker: skipped languages and their edges are
                    # still part of the persisted global source inventory.
                    stats["incomplete_skips"] += 1
                stats["skipped"] += 1
                continue
            if entry.decision == "error":
                stats["errors"] += 1
                stats["files"].append(
                    make_error_entry(entry.rel_path, entry.reason or "stat failed")
                )
                continue
            unreadable = _unreadable_reason(entry)
            if unreadable is not None:
                # #1654：发布绑定时读不到（如被锁定）：非稳定的单文件失败，不复用旧行。
                stats["errors"] += 1
                stats["files"].append(make_error_entry(entry.rel_path, unreadable))
                continue

            change_reason = (
                None if entry.frozen_path is not None else changed_since_snapshot(entry)
            )
            if change_reason is not None:
                stats["skipped"] += 1
                stats["incomplete_skips"] += 1
                stats["changed_during_run"] += 1
                stats["changed_during_run_files"].append(entry.rel_path)
                stats["files"].append(
                    {
                        "file": entry.rel_path,
                        "status": "skipped",
                        "reason": change_reason,
                    }
                )
                continue

            fingerprint = cast(IndexFileFingerprint, entry.fingerprint)
            language = cast(str, entry.language)
            row = indexed_map.get(entry.rel_path)
            # #1673：路径平台的候选快照不带摘要（只带不可读标记）；发布侧捕获时
            # 绑定的摘要随私有构建传入，缓存行必须与它相同（RFC-0030：内容证据，
            # 不只看 mtime 与大小）。
            digest = bound_digests.get(entry.rel_path) or fingerprint.content_hash
            if (
                row is not None
                and row[0] == fingerprint.mtime_ns
                and row[1] == fingerprint.file_size
                and row[2] >= extractor_version
                and (not digest or row[3] == digest)
            ):
                already_cached.append(
                    {
                        "file": entry.rel_path,
                        "status": "cached",
                        "reason": "unchanged",
                    }
                )
                continue
            if _content_unchanged(row, fingerprint, digest, extractor_version):
                # #1707：只有 mtime 不同、当前字节的摘要与行相同：只刷新戳记，不重新
                # 提取（重新提取会让回填与发布都以为内容变了）。
                conn.execute(
                    "UPDATE ast_index SET mtime_ns = ? WHERE file_path = ?",
                    (fingerprint.mtime_ns, entry.rel_path),
                )
                restamped += 1
                already_cached.append(
                    {
                        "file": entry.rel_path,
                        "status": "cached",
                        "reason": "content unchanged",
                    }
                )
                continue
            candidates.append((entry.abs_path, language))

        if restamped:
            conn.commit()
            stats["stat_refreshed"] = restamped
        stats["cached"] += len(already_cached)
        stats["files"].extend(already_cached)
        stats["processed"] = len(candidates) + len(already_cached)
        return stats, candidates, count

    count = 0
    for abs_path in walk_fn(cache.project_root):
        if count >= max_files:
            stats["truncated_by_max_files"] = True
            break
        count += 1
        rel_path = _normalize_relative_path(
            os.path.relpath(abs_path, cache.project_root)
        )
        # REQ-E-016: skip files matching corpus-exclusion patterns.
        if exclude_patterns:
            if any(fnmatch.fnmatch(rel_path, pat) for pat in exclude_patterns):
                stats["skipped"] += 1
                continue
        lang = language_fn(abs_path)
        if lang is None:
            # REQ-E-020: emit a one-time WARNING for plugin-registered extensions
            # that are not wired into the full-index path.
            _warn_unwired_plugin_extension(abs_path)
            stats["skipped"] += 1
            continue
        if language_filter is not None and lang != language_filter:
            stats["skipped"] += 1
            stats["incomplete_skips"] += 1
            continue
        try:
            stat = os.stat(abs_path)
        except OSError as e:
            stats["errors"] += 1
            stats["files"].append(make_error_entry(rel_path, str(e)))
            continue
        row = indexed_map.get(rel_path)
        if (
            row is not None
            and row[0] == int(stat.st_mtime_ns)
            and row[1] == stat.st_size
            and row[2] >= extractor_version
        ):
            already_cached.append(
                {"file": rel_path, "status": "cached", "reason": "unchanged"}
            )
            continue
        candidates.append((abs_path, lang))
    stats["cached"] += len(already_cached)
    stats["files"].extend(already_cached)
    stats["processed"] = len(candidates) + len(already_cached)
    return stats, candidates, count


def _content_unchanged(
    row: tuple[Any, ...] | None,
    fingerprint: IndexFileFingerprint,
    digest: str | None,
    extractor_version: int,
) -> bool:
    """行与本次捕获的当前字节摘要、大小都相同，只有 mtime 不同（#1707）。

    摘要必须来自本次读取（捕获绑定的摘要或快照摘要，RFC-0030）；没有摘要时
    不能证明内容未变，照常重新提取。大小不同（归一化摘要相同的换行符变化）
    也照常重新提取，读者以大小不同判定为变更。
    """
    return bool(
        row is not None
        and digest
        and len(row) >= 4
        and row[3] == digest
        and row[1] == fingerprint.file_size
        and row[2] >= extractor_version
    )


def _clear_full_rebuild_rows(cache: Any, conn: sqlite3.Connection) -> None:
    """Clear primary and derived index rows before a forced rebuild."""
    from .write import _clear_symbol_resolver_context

    _clear_symbol_resolver_context()
    conn.execute("DELETE FROM ast_index")
    if cache.fts5_available:
        conn.execute(
            "INSERT INTO ast_symbols_fts(ast_symbols_fts) VALUES('delete-all')"
        )
    _delete_all_rows_if_present(conn, "ast_symbol_rows")
    for table in (
        "ast_symbol_projection_state",
        "ast_imports",
        "ast_symbol_activation",
        "edges",
    ):
        _delete_all_rows_if_present(conn, table)


def _delete_all_rows_if_present(conn: sqlite3.Connection, table: str) -> None:
    """Delete a legacy-optional table, propagating every real database failure."""
    try:
        conn.execute(f"DELETE FROM {table}")  # nosec B608 - fixed table names
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise


def insert_index_row(
    cache: Any,
    conn: sqlite3.Connection,
    r: dict[str, Any],
    indexed_at: str,
    extractor_version: int,
    include_activation: bool = True,
    invalidate_affected_resolutions: bool = True,
    skip_incoming_reset: bool = False,
    skip_edge_deletes: bool = False,
) -> None:
    """Write one worker result to SQLite (main table + optional FTS5)."""
    rel_path = r["rel_path"]
    conn.execute(
        """INSERT OR REPLACE INTO ast_index
           (file_path, content_hash, language, mtime_ns, file_size,
            extractor_version, symbols_json, imports_json, structure_json,
            indexed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            rel_path,
            r["content_hash"],
            r["language"],
            r["mtime_ns"],
            r["file_size"],
            extractor_version,
            r["symbols_json"],
            r["imports_json"],
            r["structure_json"],
            indexed_at,
        ),
    )
    from . import write as _write

    inserted_symbol_rows = _write.write_fts5_symbols_from_tuples(
        conn,
        rel_path,
        r["language"],
        r["symbol_rows"],
        cache.fts5_available,
        invalidate_affected_resolutions=invalidate_affected_resolutions,
        skip_incoming=skip_incoming_reset,
    )
    call_edges = json.loads(r.get("call_edges_json", "[]"))
    imports_list = json.loads(r.get("imports_json", "[]"))
    cache._write_imports_for_file(conn, rel_path, r["language"], imports_list)  # noqa: SLF001
    symbols = json.loads(r.get("symbols_json", "{}"))
    # CALLS rows live in the unified ``edges`` table (B1.3 — no ast_call_edges).
    # Cross-file / synapse resolution UPDATEs these rows in the post-index pass.
    if not _write.write_graph_edges_for_file(
        conn,
        rel_path,
        r["language"],
        symbols,
        imports_list,
        call_edges,
        skip_deletes=skip_edge_deletes,
    ):
        raise sqlite3.OperationalError("GRAPH_EDGE_WRITE_FAILED")
    # 批量写入的调用方负责回滚整个批次；不得吞掉认证更新错误。
    conn.execute(
        "UPDATE ast_index SET certified_at = ? WHERE file_path = ?",
        (int(time.time()), rel_path),
    )
    if include_activation:
        cache._write_activation_for_file(conn, rel_path, inserted_symbol_rows)  # noqa: SLF001
    else:
        _clear_activation_for_file_fn(conn, rel_path)


def index_parallel(
    cache: Any,
    candidates: list[tuple[str, str]],
    workers: int,
    fingerprints: Mapping[str, IndexFileFingerprint] | None = None,
    frozen_paths: Mapping[str, str] | None = None,
    frozen_identities: Mapping[str, tuple[int, int, int]] | None = None,
    frozen_deadline: float | None = None,
    on_chunk: Callable[[list[dict[str, Any]]], None] | None = None,
) -> list[dict[str, Any]]:
    """把解析派到 spawn 进程池（macOS/Linux 安全）。

    ``on_chunk`` 给定时按完成顺序把每块结果交出去，返回空列表。
    """
    from multiprocessing import get_context

    from .extraction import _init_worker_parser, _worker_index_file

    ctx = get_context("spawn")
    args_iter = [
        (
            path,
            cache.project_root,
            language,
            fingerprints.get(path) if fingerprints is not None else None,
            frozen_paths.get(path) if frozen_paths is not None else None,
            frozen_identities.get(path) if frozen_identities is not None else None,
            frozen_deadline,
        )
        for path, language in candidates
    ]
    # #1724：工作进程不继承 MCP 的 stdin 管道（否则在解释器初始化时死锁）；
    # 结果等待有上限，停滞时终止进程池并抛出类型化错误，而不是永远挂起。
    from .helpers import IndexProgress
    from .worker_pool import run_pool

    progress = IndexProgress.if_enabled("extract", len(candidates))

    def _on_completed(done: int, _total: int) -> None:
        if progress is not None:
            progress.update(done)

    return run_pool(
        ctx,
        workers,
        _init_worker_parser,
        _worker_index_file,
        args_iter,
        chunksize=8,
        on_completed=_on_completed if progress is not None else None,
        on_chunk=on_chunk,
    )
