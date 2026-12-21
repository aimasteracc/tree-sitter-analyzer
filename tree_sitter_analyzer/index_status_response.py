"""Build the read-existing CodeGraph status response from one snapshot."""

from __future__ import annotations

import sqlite3
from typing import Any

from tree_sitter_analyzer.cache.generation_routing import resolve_index_path

from . import index_lag, index_snapshot
from .index_completeness import UNINDEXED_SOURCE_FILES, snapshot_completeness_fields
from .index_grammar_exclusions import explain_incomplete
from .index_snapshot import ACTION_VERSION
from .index_snapshot_limits import CAPACITY_REASONS, capacity_hint
from .mcp.tools._response_builder import build_response
from .mcp.utils.format_helper import apply_output_format_to_response
from .read_existing_access import classify_index_access

_DB_STORAGE_KEYS = (
    "db_size_bytes",
    "db_page_size",
    "db_page_count",
    "db_free_pages",
    "db_free_bytes",
    "db_auto_vacuum_mode",
)


def build_index_status_response(
    project_root: str | None,
    output_format: str,
    *,
    include_lag: bool,
    include_access_evidence: bool = False,
) -> dict[str, Any]:
    """Serve status solely from one owner-issued SQLite read transaction."""
    if not project_root:
        result = build_response(
            verdict="NOT_FOUND",
            project_root=None,
            indexed=False,
            total_files=0,
            total_symbols=0,
            fts5_available=False,
            lag_seconds=None,
            cache_path=None,
            snapshot_id=None,
            source_fingerprint=None,
            index_fingerprint=None,
            source_generation=None,
            **snapshot_completeness_fields("unknown", "MISSING_PROJECT_ROOT"),
            snapshot_completeness="unknown",
            oracle_reason="MISSING_PROJECT_ROOT",
            action_version=ACTION_VERSION,
            access_mode="read_existing",
            hint="project_root not set. Call set_project_path first.",
        )
        if include_access_evidence:
            result.update(
                classify_index_access(
                    snapshot_id=None,
                    source_generation=None,
                    completeness="unknown",
                    reason="MISSING_PROJECT_ROOT",
                )
            )
        return apply_output_format_to_response(result, output_format)

    # #1562：状态与 search/pulse/resolve 共用 #1561 的认证期限。10 s 捕获期限下，
    # Windows 上 2,412 个文件的源码捕获实测已耗 9.6 s，共用该期限的统计读取随即
    # 超时，状态答复 total_files=0；捕获仍有上界，只是与其他认证读取一致。
    deadline = index_snapshot._clock() + index_snapshot._CERTIFICATION_DEADLINE_SECONDS
    with index_snapshot.lease_existing_snapshot(
        project_root, deadline=deadline
    ) as snapshot:
        access_snapshot_id = snapshot.snapshot_id
        access_source_generation = snapshot.source_generation
        stats: dict[str, Any] = {}
        if snapshot.snapshot_id is not None:
            try:
                stats = index_snapshot.read_snapshot_stats(
                    snapshot.snapshot_id,
                    project_root,
                    snapshot.source_generation,
                )
                expected_tokens = {
                    "snapshot_id": snapshot.snapshot_id,
                    "source_generation": snapshot.source_generation,
                    "source_fingerprint": snapshot.source_fingerprint,
                    "index_fingerprint": snapshot.index_fingerprint,
                }
                if any(
                    stats.get(key) != value for key, value in expected_tokens.items()
                ):
                    raise ValueError("SNAPSHOT_TOKEN_MISMATCH")
            except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError) as exc:
                reason = (
                    "INDEX_SNAPSHOT_DEADLINE"
                    if str(exc) == "INDEX_SNAPSHOT_DEADLINE"
                    else "SNAPSHOT_READ_FAILED"
                )
                snapshot = type(snapshot)(
                    None, None, None, None, "unknown", reason, None, 0
                )
                stats = {}
    total_files = int(stats.get("total_files", 0))
    total_symbols = int(stats.get("total_symbols", 0))
    total_edges = int(stats.get("total_edges", 0))
    complete = snapshot.completeness == "complete"
    indexed = complete or total_files > 0
    verdict = "INFO" if indexed and complete else "WARN"
    cache_path = (
        snapshot.database_path or str(resolve_index_path(snapshot.canonical_root))
        if snapshot.canonical_root and snapshot.snapshot_id
        else None
    )
    # #1581：缺少可选语法的文件是稳定失败，重跑索引不会改变结果；下一步改为
    # 安装对应 extra。完整性如实保持非 complete，不对未入索引的文件宣称完整。
    exclusions = (
        None
        if complete
        else explain_incomplete(
            snapshot.canonical_root or project_root, snapshot.reason
        )
    )
    if complete:
        hint = (
            "Index is complete. Use nav/search normally; snapshot IDs are "
            "process-local audit tokens owned internally for future reader "
            "composition, not caller inputs."
        )
    elif exclusions is not None:
        hint = exclusions.next_step()
    elif snapshot.completeness == "partial":
        # Phase B-3: partial = some files certified (certified_at IS NOT NULL)
        # but no full manifest.  Useful for incremental reads; not authoritative
        # for project-wide graph queries.  RFC-0022 complete|partial|unknown.
        hint = (
            "Index is partially certified. Some files have been indexed and "
            "certified but the full-index manifest is absent or incomplete. "
            "Nav/search works for certified files; project-wide graph queries "
            "require a complete index. Re-run full indexing to certify all files."
        )
    elif snapshot.reason in CAPACITY_REASONS:
        hint = capacity_hint(snapshot.reason)
    elif snapshot.reason == "CONCURRENT_WRITER":
        hint = (
            "A full-index rebuild is in progress. Retry status after it finishes. "
            "Do NOT start another index operation."
        )
    else:
        hint = (
            "Index snapshot is unavailable or not certified by an exact "
            "full-index manifest."
        )
    lag_seconds = None
    if include_lag and cache_path is not None and snapshot.canonical_root is not None:
        lag_seconds = index_lag.compute_qualitative_lag(
            snapshot.canonical_root, cache_path
        )

    result = build_response(
        verdict=verdict,
        project_root=snapshot.canonical_root or project_root,
        indexed=indexed,
        total_files=total_files,
        total_symbols=total_symbols,
        total_edges=total_edges,
        symbols_by_kind=dict(stats.get("symbols_by_kind") or {}),
        symbols_by_language=dict(stats.get("symbols_by_language") or {}),
        edges_by_kind=dict(stats.get("edges_by_kind") or {}),
        fts5_available=bool(stats.get("fts5_available", False)),
        lag_seconds=lag_seconds,
        cache_path=cache_path,
        snapshot_id=snapshot.snapshot_id,
        source_fingerprint=snapshot.source_fingerprint,
        index_fingerprint=snapshot.index_fingerprint,
        source_generation=snapshot.source_generation,
        # #1811: ``completeness`` speaks the RFC-0040 response vocabulary
        # (``partial`` -> ``incomplete``) with reason codes; the registry's own
        # value stays in ``snapshot_completeness``.
        **_completeness(snapshot.completeness, snapshot.reason, exclusions),
        snapshot_completeness=snapshot.completeness,
        oracle_reason=snapshot.reason,
        action_version=ACTION_VERSION,
        access_mode="read_existing",
        hint=hint,
        agent_summary={
            "summary_line": (
                "codegraph_status: index missing or empty"
                if snapshot.reason == "MISSING_INDEX"
                else (
                    f"codegraph_status: {snapshot.completeness} snapshot, "
                    f"{total_files} files, {total_symbols} symbols"
                )
            ),
            "next_step": hint,
            "verdict": verdict,
        },
    )
    if snapshot.reason in CAPACITY_REASONS:
        # 容量拒绝发生在发现数据库之后，无法从中推断索引为空或已过期。
        result.update(
            indexed=None,
            index_state="snapshot_capacity_exceeded",
            total_files=None,
            total_symbols=None,
            total_edges=None,
        )
        result["agent_summary"][
            "summary_line"
        ] = "codegraph_status: index file detected, snapshot counts unavailable"
    result.update(_storage_fields(stats))
    if exclusions is not None:
        result["excluded_files"] = exclusions.payload()
        result["excluded_file_count"] = len(exclusions.files)
    if stats.get("schema_version") is not None:
        result["schema_version"] = stats["schema_version"]
    if include_access_evidence:
        result.update(
            classify_index_access(
                snapshot_id=access_snapshot_id,
                source_generation=access_source_generation,
                completeness=snapshot.completeness,
                reason=snapshot.reason,
            )
        )
    return apply_output_format_to_response(result, output_format)


def _completeness(
    snapshot_completeness: str | None, reason: str | None, exclusions: Any
) -> dict[str, Any]:
    """Response completeness; files left out for a missing grammar lead."""
    fields = snapshot_completeness_fields(snapshot_completeness, reason)
    if exclusions is None or fields["completeness"] == "complete":
        return fields
    reasons = [UNINDEXED_SOURCE_FILES] + [
        code
        for code in fields["completeness_reasons"]
        if code != UNINDEXED_SOURCE_FILES
    ]
    return {
        **fields,
        "completeness_reason": reasons[0],
        "completeness_reasons": reasons,
    }


def _storage_fields(stats: dict[str, Any] | None) -> dict[str, int]:
    if not stats:
        return {}
    fields: dict[str, int] = {}
    for key in _DB_STORAGE_KEYS:
        if key in stats and stats[key] is not None:
            fields[key] = int(stats[key])
    return fields
