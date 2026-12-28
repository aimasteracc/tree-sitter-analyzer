#!/usr/bin/env python3
"""
CodeGraph Full Index MCP Tool — One-shot complete project intelligence.

Runs the entire indexing pipeline in a single call:
  1. AST cache: parse all source files, extract symbols/imports/structure
  2. Call edges: extract function calls and build call graph edges
  3. FTS5: build full-text search index over all symbols
  4. Incremental sync: detect changed/new/deleted files, re-index only changed
  5. Synapse resolution: resolve cross-file callee targets

Returns a unified report with file counts, symbol counts, call edges, and
timing per phase. Agents call this ONCE at session start instead of making
5+ separate tool calls.

CodeGraph parity: equivalent to CodeGraph's "index everything" single command.
"""

from __future__ import annotations

import os
import sqlite3
import time
from typing import Any

from ...index_source_snapshot import (
    SourceScopeDescriptor,
    make_source_scope_descriptor,
)
from ...indexing_limits import normalize_index_max_files
from ...indexing_snapshot import (
    IndexCandidateSnapshot,
    build_index_candidate_snapshot,
    walk_index_candidate_entries,
)
from ...utils import setup_logger
from ..utils.auto_index_guard import mark_dirty
from ..utils.error_sanitizer import (
    bounded_safe_error_message,
    sanitize_error_detail,
)
from ..utils.format_helper import apply_output_format_to_response
from .base_tool import BaseMCPTool
from .full_index_grammar import missing_grammar_next_step
from .full_index_outcome import (
    CERTIFICATION_DEADLINE,
    certification_timed_out,
    stable_indexed_failures_only,
    truncated_full_index_result,
)

logger = setup_logger(__name__)

_ERROR_DETAILS_CAP = 20
_INCREMENTAL_DETAILS_NEXT_STEP = (
    "Run --incremental-sync --format json for uncapped per-file details."
)


def _safe_close_cache(cache: Any | None) -> None:
    """Close an owned cache without masking the primary phase result."""
    if cache is None:
        return
    try:
        cache.close()
    except Exception as exc:
        logger.debug("AST cache close failed (%s)", type(exc).__name__)


def _phase_error(
    exc: BaseException,
    project_root: str | None,
    *,
    elapsed_seconds: float | None = None,
) -> dict[str, Any]:
    error, truncated = bounded_safe_error_message(exc, project_root)
    result: dict[str, Any] = {
        "status": "error",
        "error": error,
        "error_truncated": truncated,
    }
    if elapsed_seconds is not None:
        result["elapsed_seconds"] = elapsed_seconds
    return result


def _bounded_error_details(
    details: Any,
    errors: int,
    project_root: str | None,
    *,
    next_step: str,
) -> dict[str, Any]:
    """Build a deterministic, response-safe summary of per-file errors."""
    detail_items = details if isinstance(details, list) else []
    candidates = [
        sanitize_error_detail(detail, project_root)
        for detail in detail_items
        if isinstance(detail, dict) and detail.get("status") == "error"
    ]
    candidates.sort(
        key=lambda detail: (
            str(detail.get("file", "")),
            str(detail.get("error_type", "")),
            str(
                detail.get(
                    "reason",
                    detail.get("error_message", detail.get("error", "")),
                )
            ),
        )
    )
    total = len(candidates)
    listed = min(total, _ERROR_DETAILS_CAP)
    truncated = total > listed
    summary: dict[str, Any] = {
        "error_details": candidates[:listed],
        "error_details_total": total,
        "error_details_listed": listed,
        "error_details_cap": _ERROR_DETAILS_CAP,
        "error_details_truncated": truncated,
        "unattributed_errors": max(0, errors - total),
    }
    if truncated:
        summary["error_details_next_step"] = next_step
    return summary


def _resolve_exclude_patterns(
    extra_patterns: list[str],
    no_default_excludes: bool,
) -> frozenset[str]:
    """Resolve the one effective scope shared by both indexing phases."""
    from ...cache.indexer import _DEFAULT_EXCLUDE_PATTERNS

    extra = frozenset(pattern.replace("\\", "/") for pattern in extra_patterns)
    if no_default_excludes:
        return extra
    return _DEFAULT_EXCLUDE_PATTERNS | extra


def _candidate_snapshot_report(
    snapshot: IndexCandidateSnapshot,
    ast_phase: dict[str, Any],
    incremental_phase: dict[str, Any],
) -> dict[str, Any]:
    """Reconcile immutable scope metrics with both phase outcomes."""
    ast_changed = set(ast_phase.get("changed_during_run_files", []))
    incremental_changed = set(incremental_phase.get("changed_during_run_files", []))
    changed_files = sorted(ast_changed | incremental_changed)
    detail_by_file = {
        str(detail.get("file", "")): detail
        for detail in (
            list(ast_phase.get("changed_during_run_details", []))
            + list(incremental_phase.get("changed_during_run_details", []))
        )
        if isinstance(detail, dict) and detail.get("file")
    }
    changed_details = [
        detail_by_file[path] for path in changed_files if path in detail_by_file
    ]
    ast_processed = int(ast_phase.get("processed", 0))
    incremental_processed = int(incremental_phase.get("processed", 0))
    selected_paths = {entry.rel_path for entry in snapshot.selected_entries}
    changed_paths = set(changed_files)
    frozen_epoch = all(
        entry.frozen_path is not None for entry in snapshot.selected_entries
    )
    processed = (
        len(selected_paths) if frozen_epoch else len(selected_paths - changed_paths)
    )
    report: dict[str, Any] = {
        **snapshot.metrics(),
        "max_files": snapshot.max_files,
        "processed": processed,
        "changed_during_run": len(changed_files),
        "changed_during_run_files": changed_files,
        "changed_during_run_details": changed_details[:_ERROR_DETAILS_CAP],
        "changed_during_run_details_total": len(changed_details),
        "changed_during_run_details_truncated": (
            len(changed_details) > _ERROR_DETAILS_CAP
        ),
    }
    report["selection_reconciled"] = changed_paths <= selected_paths and (
        snapshot.selected == processed
        if frozen_epoch
        else snapshot.selected == processed + len(changed_paths)
    )
    report["phase_totals_reconciled"] = (
        snapshot.selected == ast_processed
        and snapshot.selected == incremental_processed
        if frozen_epoch
        else snapshot.selected
        == ast_processed + int(ast_phase.get("changed_during_run", 0))
        and snapshot.selected
        == incremental_processed + int(incremental_phase.get("changed_during_run", 0))
    )
    return report


def _grammar_errors_only(phases: dict) -> bool:
    """Return True when every file error in every phase is a missing optional grammar.

    Missing optional grammars are configuration gaps (extras not installed),
    not index failures. When all errors are of this type, the index is fully
    functional for all installed languages and success should not be False.
    Returns False if any error_details list is truncated (cannot verify all errors).
    """
    found_any_error = False
    for phase_data in phases.values():
        if not isinstance(phase_data, dict):
            continue
        total = int(phase_data.get("error_details_total", 0))
        if total == 0:
            continue
        found_any_error = True
        details = phase_data.get("error_details", [])
        # If truncated we cannot confirm all errors are grammar-only.
        if len(details) < total:
            return False
        for detail in details:
            if "grammar not installed" not in str(detail.get("reason", "")):
                return False
    return found_any_error


_MANIFEST_WARNING_NEXT_STEPS: dict[str, str] = {
    "INDEX_MANIFEST_CERTIFICATION_FAILED": (
        "This index run is not certified: the snapshot manifest could not "
        "be stamped, so the call-graph marker was revoked. Do NOT trust "
        "--callers, --callees, --change-impact or any graph query from this "
        "run. Re-index (--full-index) and confirm verdict is INFO before "
        "relying on graph answers."
    ),
    "CALL_GRAPH_INCOMPLETE": (
        "The call graph is incomplete for this run, so graph answers may be "
        "missing edges and are not certified. Do NOT trust --callers or "
        "--callees from it. Re-index (--full-index) and confirm verdict is "
        "INFO."
    ),
    "INDEX_RUN_INCOMPLETE": (
        "The index run did not complete, so its rows are not certified. Do "
        "NOT trust --callers or --callees from it. Re-index (--full-index) "
        "and confirm verdict is INFO."
    ),
    "CALL_GRAPH_MARKER_CERTIFICATION_FAILED": (
        "The call-graph marker is not certified for this run. Do NOT trust "
        "--callers or --callees from it. Re-index (--full-index) and "
        "confirm verdict is INFO."
    ),
    "INDEX_CANDIDATE_SNAPSHOT_CHANGED": (
        "The source tree changed while indexing, so this run is not "
        "certified against a stable snapshot. Do NOT trust --callers from "
        "it. Re-index (--full-index) with the tree quiescent."
    ),
    "INDEX_CERTIFICATION_DEADLINE": (
        "The index was built and published, but certifying it (the source "
        "rescan and index fingerprint) ran past its deadline, usually on a "
        "loaded machine. The index is usable and marked incomplete, not "
        "certified: do not read --callers completeness as certified. Run "
        "index action=cache mode=index to certify it; that refresh reuses this "
        "index instead of rebuilding it."
    ),
    "SOURCE_SCOPE_UNSUPPORTED": (
        "The source-generation oracle is unsupported on this platform, so "
        "this run carries no certified source scope. Index rows are usable; "
        "treat the scope as unknown rather than complete, and do not read "
        "--callers completeness as certified."
    ),
}


def manifest_warning_next_step(manifest_warning: str | None) -> str | None:
    """Return the remedial action for a manifest warning, or ``None``.

    ``None`` in, ``None`` out: a certified run has nothing to remedy and must
    not carry a remedial instruction. An unrecognised code still returns a
    step naming the code, because a new warning falling back to silence is
    exactly how the gap this function closes was created.
    """
    if manifest_warning is None:
        return None
    known = _MANIFEST_WARNING_NEXT_STEPS.get(manifest_warning)
    if known is not None:
        return known
    return (
        f"This index run reported {manifest_warning} and is not certified. "
        "Do NOT trust --callers, --callees or --change-impact from it. "
        "Re-index (--full-index) and confirm verdict is INFO."
    )


class CodeGraphFullIndexTool(BaseMCPTool):
    """MCP Tool for one-shot complete project intelligence indexing."""

    def get_tool_definition(self) -> dict[str, Any]:
        return {
            "name": "codegraph_full_index",
            "description": (
                "One-shot complete project intelligence index (CodeGraph parity). "
                "Runs AST parse + call edges + FTS5 + incremental sync + "
                "cross-file resolution in a single call. "
                "Agents call this once at session start — all codegraph tools "
                "become instant afterward. "
                "Mode 'full' forces re-index; 'incremental' only processes changes. "
                "No other tool runs the complete indexing pipeline."
            ),
            "inputSchema": self.get_tool_schema(),
            # destructive depending on mode (rebuild/warm/sync write the cache)
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        }

    def get_tool_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["full", "incremental"],
                    "description": (
                        "'full' forces re-index of all files (slow, thorough); "
                        "'incremental' only processes changed files (fast, default)"
                    ),
                    "default": "incremental",
                },
                "max_files": {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        "Positive maximum files to index; zero is invalid "
                        "(default: 20000)"
                    ),
                    "default": 20000,
                },
                "resolve_synapse": {
                    "type": "boolean",
                    "description": "Run cross-file callee resolution after indexing (default: true)",
                    "default": True,
                },
                "include_activation": {
                    "type": "boolean",
                    "description": (
                        "Compute temporal git activation during AST cache indexing. "
                        "Default false keeps large-repo warm-up fast."
                    ),
                    "default": False,
                },
                "output_format": {
                    "type": "string",
                    "enum": ["json"],
                    "description": "Output format: JSON.",
                    "default": "json",
                },
                "exclude_patterns": {
                    "type": "array",
                    "maxItems": 1024,
                    "items": {"type": "string", "maxLength": 65_000},
                    "description": (
                        "Additional fnmatch glob patterns (relative to project root) "
                        'to exclude from indexing. Example: ["tests/golden/corpus_*"]. '
                        "Combined with built-in defaults unless no_default_excludes=true."
                    ),
                    "default": [],
                },
                "no_default_excludes": {
                    "type": "boolean",
                    "description": (
                        "When true, disable the built-in default exclude patterns "
                        "(e.g. tests/golden/corpus_*) and use only the patterns "
                        "supplied in exclude_patterns. Default: false."
                    ),
                    "default": False,
                },
            },
            "additionalProperties": False,
        }

    def validate_arguments(self, arguments: dict[str, Any]) -> bool:
        mode = arguments.get("mode", "incremental")
        if mode not in ("full", "incremental"):
            raise ValueError(f"Invalid mode: {mode}. Must be 'full' or 'incremental'")
        arguments["max_files"] = normalize_index_max_files(arguments.get("max_files"))
        extra_patterns = arguments.get("exclude_patterns", [])
        if not isinstance(extra_patterns, list) or any(
            not isinstance(pattern, str) for pattern in extra_patterns
        ):
            raise ValueError("exclude_patterns must be an array of strings")
        no_default_excludes = arguments.get("no_default_excludes", False)
        if not isinstance(no_default_excludes, bool):
            raise ValueError("no_default_excludes must be a boolean")
        normalized_patterns = sorted(
            {pattern.replace("\\", "/") for pattern in extra_patterns}
        )
        make_source_scope_descriptor(
            no_default_excludes=no_default_excludes,
            exclude_patterns=tuple(normalized_patterns),
            certification_max_files=arguments["max_files"],
        )
        arguments["exclude_patterns"] = normalized_patterns
        return True

    async def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from ...cache.generation_indexing import run_full_index
        from ...cache.helpers import report_index_progress

        # #1993：长时间索引把进度写到 stderr。缓存仍在项目内的 .ast-cache/。
        with report_index_progress():
            return await run_full_index(self, arguments)

    async def _execute_in_place(
        self,
        arguments: dict[str, Any],
        candidate_snapshot: IndexCandidateSnapshot | None = None,
        *,
        started_at: float | None = None,
        source_digests: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self.validate_arguments(arguments)

        if not self.project_root:
            return apply_output_format_to_response(
                {
                    "success": False,
                    "verdict": "ERROR",
                    "error": "project_root not set. Call set_project_path first.",
                },
                arguments.get("output_format", "json"),
            )

        # Resolve a configured symlink exactly once at the operation boundary.
        # Every later walk/open/status phase uses this canonical descriptor root.
        self.project_root = os.path.realpath(os.path.abspath(self.project_root))
        mode = arguments.get("mode", "incremental")
        max_files = arguments["max_files"]
        resolve_synapse = arguments.get("resolve_synapse", True)
        include_activation = bool(arguments.get("include_activation", False))
        output_format = arguments.get("output_format", "json")
        extra_patterns: list[str] = list(arguments.get("exclude_patterns", None) or [])
        no_default_excludes: bool = bool(arguments.get("no_default_excludes", False))
        exclude_patterns = _resolve_exclude_patterns(
            extra_patterns,
            no_default_excludes,
        )
        source_scope = make_source_scope_descriptor(
            no_default_excludes=no_default_excludes,
            exclude_patterns=tuple(extra_patterns),
            certification_max_files=max_files,
        )
        t_start = time.monotonic() if started_at is None else started_at
        try:
            candidate_snapshot = candidate_snapshot or (
                self._build_candidate_snapshot(
                    max_files,
                    exclude_patterns,
                    materialize=True,
                )
                if mode == "full"
                else self._build_candidate_snapshot(max_files, exclude_patterns)
            )
        except Exception as exc:
            error, truncated = bounded_safe_error_message(
                exc,
                str(self.project_root),
                prefix="Candidate discovery failed: ",
            )
            return apply_output_format_to_response(
                {
                    "success": False,
                    "verdict": "ERROR",
                    "error": error,
                    "error_truncated": truncated,
                    "mode": mode,
                    "phase": "candidate_discovery",
                },
                output_format,
            )
        if candidate_snapshot.truncated_by_max_files:
            # #1990：直接调用时同样在写入前失败；公开入口已在建库前返回。
            from ...indexing_candidate_materialization import (
                release_index_candidate_snapshot,
            )

            refused = truncated_full_index_result(candidate_snapshot)
            refused["mode"] = mode
            release_index_candidate_snapshot(candidate_snapshot, refused)
            return apply_output_format_to_response(refused, output_format)
        candidate_released = False
        shared_cache: Any | None = None
        shared_cache_error: Exception | None = None

        try:
            phases: dict[str, Any] = {}

            if mode == "full":
                mark_dirty(self.project_root)
            try:
                from ...ast_cache import ASTCache

                # #1993：增量模式也让各阶段共用一个缓存（同一写者连接）：第一阶段
                # 武装时记下的脏组留到最后的盖章，认证才能只重算被改动的组。
                shared_cache = ASTCache(self.project_root or ".")
            except Exception as exc:
                if mode == "full":
                    shared_cache_error = exc
                # 增量模式建不成共用缓存时，照旧由各阶段自建（原行为）。

            if shared_cache_error is not None:
                ast_phase = _phase_error(
                    shared_cache_error,
                    str(self.project_root) if self.project_root else None,
                    elapsed_seconds=round(time.monotonic() - t_start, 3),
                )
                ast_phase["abort_remaining_phases"] = True
            else:
                ast_phase = self._phase_ast_cache(
                    mode == "full",
                    max_files,
                    include_activation=include_activation,
                    exclude_patterns=exclude_patterns,
                    candidate_snapshot=candidate_snapshot,
                    source_scope=source_scope,
                    source_digests=source_digests,
                    _cache=shared_cache,
                )
            phases["ast_cache"] = ast_phase
            if (
                mode == "full"
                and candidate_snapshot.frozen_root is not None
                and ast_phase.get("abort_remaining_phases") is not True
            ):
                from ...indexing_candidate_materialization import (
                    _FROZEN_READ_SECONDS,
                    index_candidate_cache_hierarchy_is_current,
                    index_candidate_snapshot_is_materialized,
                )

                handoff_deadline = time.monotonic() + _FROZEN_READ_SECONDS
                frozen_current = index_candidate_snapshot_is_materialized(
                    candidate_snapshot, deadline=handoff_deadline
                )
                hierarchy_current = index_candidate_cache_hierarchy_is_current(
                    candidate_snapshot, shared_cache
                )
                if not frozen_current or not hierarchy_current:
                    ast_phase["abort_remaining_phases"] = True
                    ast_phase["snapshot_handoff_error"] = (
                        "INDEX_CANDIDATE_FROZEN_EVIDENCE_INVALID"
                        if not frozen_current
                        else "INDEX_CACHE_HIERARCHY_CHANGED"
                    )
            if ast_phase.get("abort_remaining_phases") is True:
                # The force authorization or phase-handoff validation failed. Do not
                # construct another cache owner: incremental sync, backfills, stats
                # helpers, and final manifest stamping are forbidden opportunities.
                phases["remaining_phases"] = {
                    "status": "skipped",
                    "reason": (
                        "unsafe force snapshot; no later write phases were run"
                        if "snapshot_handoff_error" in ast_phase
                        else "unsafe force snapshot; no write phases were run"
                    ),
                }
                elapsed = round(time.monotonic() - t_start, 3)
                summary_line = (
                    "codegraph_full_index: unsafe force snapshot; phases aborted"
                )
                result = {
                    "success": False,
                    "verdict": "WARN",
                    "summary_line": summary_line,
                    "agent_summary": {
                        "verdict": "WARN",
                        "summary_line": summary_line,
                    },
                    "mode": mode,
                    "elapsed_seconds": elapsed,
                    "phases": phases,
                    "candidate_snapshot": {
                        **candidate_snapshot.metrics(),
                        "processed": 0,
                        "changed_during_run": int(
                            ast_phase.get("changed_during_run", 0)
                        ),
                        "changed_during_run_files": list(
                            ast_phase.get("changed_during_run_files", [])
                        )[:_ERROR_DETAILS_CAP],
                    },
                }
                from ...indexing_candidate_materialization import (
                    release_index_candidate_snapshot,
                )

                release_index_candidate_snapshot(candidate_snapshot, result)
                candidate_released = True
                return apply_output_format_to_response(result, output_format)

            incremental_phase = self._phase_incremental_sync(
                max_files,
                exclude_patterns,
                candidate_snapshot=candidate_snapshot,
                source_scope=source_scope,
                _cache=shared_cache,
            )
            phases["incremental_sync"] = incremental_phase
            if mode == "full":
                from ...indexing_candidate_materialization import (
                    index_candidate_cache_hierarchy_is_current,
                    secure_candidate_materialization_supported,
                )

                if (
                    secure_candidate_materialization_supported()
                    and not index_candidate_cache_hierarchy_is_current(
                        candidate_snapshot, shared_cache
                    )
                ):
                    ast_phase["abort_remaining_phases"] = True
                    ast_phase["snapshot_handoff_error"] = (
                        "INDEX_CACHE_HIERARCHY_CHANGED"
                    )
                    phases["remaining_phases"] = {
                        "status": "skipped",
                        "reason": "unsafe force snapshot; no later write phases were run",
                    }
                    elapsed = round(time.monotonic() - t_start, 3)
                    summary_line = (
                        "codegraph_full_index: cache hierarchy changed; phases aborted"
                    )
                    result = {
                        "success": False,
                        "verdict": "WARN",
                        "summary_line": summary_line,
                        "agent_summary": {
                            "verdict": "WARN",
                            "summary_line": summary_line,
                        },
                        "mode": mode,
                        "elapsed_seconds": elapsed,
                        "phases": phases,
                        "candidate_snapshot": {
                            **candidate_snapshot.metrics(),
                            "processed": int(incremental_phase.get("processed", 0)),
                            "changed_during_run": int(
                                incremental_phase.get("changed_during_run", 0)
                            ),
                            "changed_during_run_files": list(
                                incremental_phase.get("changed_during_run_files", [])
                            )[:_ERROR_DETAILS_CAP],
                        },
                    }
                    from ...indexing_candidate_materialization import (
                        release_index_candidate_snapshot,
                    )

                    release_index_candidate_snapshot(candidate_snapshot, result)
                    candidate_released = True
                    return apply_output_format_to_response(result, output_format)
            phases["fts5"] = self._phase_fts5_stats(_cache=shared_cache)

            if resolve_synapse:
                # A1: the ast_cache phase already ran the complete backfill chain
                # (cross-file + synapse + edge-store refresh + unresolved_refs) via
                # _post_index_backfill. Re-running index_project(resolve_only=True)
                # here repeated the whole O(edges) chain a second time — on large
                # Java repos that doubled backfill time and was a primary stall/OOM
                # cause. Report from the already-computed stats instead of re-running.
                phases["synapse_resolution"] = self._phase_synapse(ast_phase)

            phases["call_edges"] = self._phase_call_edge_stats(_cache=shared_cache)

            elapsed = round(time.monotonic() - t_start, 3)

            # #860: propagate phase-level errors to top-level verdict so callers
            # don't receive "success: True / verdict: INFO" when a DB flush failed.
            any_phase_error = any(
                p.get("status") == "error"
                for p in phases.values()
                if isinstance(p, dict)
            )
            # Grammar-only errors: optional language extras not installed.
            # The index is fully functional for all installed languages; do not
            # report success=False for a missing pip extra.
            grammar_only_errors = any_phase_error and _grammar_errors_only(phases)
            snapshot_report = _candidate_snapshot_report(
                candidate_snapshot,
                ast_phase,
                incremental_phase,
            )
            snapshot_warning = (
                snapshot_report["changed_during_run"] > 0
                or int(ast_phase.get("backfill_errors", 0)) > 0
                or not snapshot_report["selection_reconciled"]
                or not snapshot_report["phase_totals_reconciled"]
            )
            top_verdict = "WARN" if any_phase_error or snapshot_warning else "INFO"
            stats = self._collect_final_stats(
                _cache=shared_cache,
                stamp_manifest=(
                    top_verdict == "INFO"
                    and not candidate_snapshot.truncated_by_max_files
                ),
                source_scope=source_scope,
                candidate_snapshot=candidate_snapshot,
            )
            manifest_certified = bool(stats.pop("_manifest_certified", False))
            manifest_warning = stats.get("manifest_warning")
            if not manifest_certified or manifest_warning is not None:
                top_verdict = "WARN"
            operational_manifest_only = (
                mode == "incremental"
                and manifest_warning == "SOURCE_SCOPE_UNSUPPORTED"
                and not stats.get("manifest_certification_failed", False)
                and int(stats.get("certification_errors", 0)) == 0
            )
            summary_line = f"codegraph_full_index: completed with {top_verdict.lower()}"

            result = {
                "success": (not any_phase_error or grammar_only_errors)
                and not snapshot_warning
                and (
                    incremental_phase.get("completeness") != "incomplete"
                    or grammar_only_errors
                )
                and (manifest_certified or operational_manifest_only),
                "verdict": top_verdict,
                "summary_line": summary_line,
                "agent_summary": {
                    "verdict": top_verdict,
                    "summary_line": summary_line,
                    # A WARN that names no action is a WARN an agent reads past.
                    # Every other route carries next_step, so that is the field
                    # a caller is trained to read; leaving it empty made the one
                    # signal meaning "do not trust graph queries from this run"
                    # the only one with nothing in it. Dogfood 2026-08-20.
                    "next_step": manifest_warning_next_step(manifest_warning),
                },
                "mode": mode,
                "elapsed_seconds": elapsed,
                "phases": phases,
                "candidate_snapshot": snapshot_report,
                **stats,
            }
            result["scope_complete"] = manifest_certified
            # #1562：缺少可选语法属稳定失败，允许发布，但不认证完整性。
            # 独立的清单认证失败仍阻止发布（PR #1350）；success 仍只表示已认证。
            result["stable_failures_only"] = bool(
                (grammar_only_errors or stable_indexed_failures_only(phases))
                and not snapshot_warning
                and manifest_warning is None
                and not stats.get("manifest_certification_failed", False)
                and int(stats.get("certification_errors", 0)) == 0
            )
            if grammar_only_errors and result["stable_failures_only"]:
                result["agent_summary"]["next_step"] = missing_grammar_next_step(phases)
            # #1684：盖戳只在其余一切都干净时才尝试；它因期限中断（负载高的机器
            # 上源码复扫与索引指纹超时）时，索引本身完整可用，如实发布为未认证，
            # 而不是丢弃整个版本让调用方重建。
            result["certification_deadline_only"] = (
                manifest_warning == CERTIFICATION_DEADLINE
            )

            from ...indexing_candidate_materialization import (
                release_index_candidate_snapshot,
            )

            release_index_candidate_snapshot(candidate_snapshot, result)
            candidate_released = True
            return apply_output_format_to_response(result, output_format)
        finally:
            _safe_close_cache(shared_cache)
            if not candidate_released:
                from ...indexing_candidate_materialization import (
                    release_index_candidate_snapshot,
                )

                release_index_candidate_snapshot(candidate_snapshot)
                candidate_released = True

    def _build_candidate_snapshot(
        self,
        max_files: int,
        exclude_patterns: frozenset[str],
        *,
        materialize: bool = False,
    ) -> IndexCandidateSnapshot:
        from ...constants import EXCLUDE_DIRS
        from ...project_graph import _language_from_ext

        return build_index_candidate_snapshot(
            self.project_root or ".",
            max_files=max_files,
            exclude_patterns=exclude_patterns,
            walk_fn=lambda root: walk_index_candidate_entries(
                root, excluded_dir_names=frozenset(EXCLUDE_DIRS)
            ),
            language_fn=_language_from_ext,
            materialize=materialize,
        )

    def _phase_ast_cache(
        self,
        force: bool,
        max_files: int,
        *,
        include_activation: bool = False,
        exclude_patterns: frozenset[str] | None = None,
        candidate_snapshot: IndexCandidateSnapshot | None = None,
        source_scope: SourceScopeDescriptor | None = None,
        source_digests: dict[str, str] | None = None,
        _cache: Any | None = None,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        cache: Any | None = _cache
        owns_cache = cache is None
        try:
            if cache is None:
                from ...ast_cache import ASTCache

                cache = ASTCache(self.project_root or ".")
            if exclude_patterns is None:
                exclude_patterns = _resolve_exclude_patterns([], False)

            index_kwargs: dict[str, Any] = {
                "max_files": max_files,
                "force": force,
                "include_activation": include_activation,
                "exclude_patterns": exclude_patterns,
                "certify_manifest": False,
            }
            if source_scope is not None:
                index_kwargs["source_scope"] = source_scope
            if candidate_snapshot is not None:
                index_kwargs["candidate_snapshot"] = candidate_snapshot
            if source_digests:
                # #1993：只在本次 AST 提取判定中复用捕获时的摘要。
                cache._bound_source_digests = source_digests
            result = cache.index_project(**index_kwargs)
            elapsed = round(time.monotonic() - t0, 3)
            indexed = result.get("indexed", 0)
            cached = result.get("cached", 0)
            errors = result.get("errors", 0)
            error_summary = _bounded_error_details(
                result.get("files", []),
                errors,
                str(self.project_root) if self.project_root else None,
                next_step=_INCREMENTAL_DETAILS_NEXT_STEP,
            )
            changed_details = [
                {
                    "file": detail.get("file"),
                    "status": detail.get("status", "skipped"),
                    "reason": detail.get("reason"),
                }
                for detail in result.get("files", [])
                if isinstance(detail, dict)
                and detail.get("status") in ("skipped", "warning")
                and "candidate snapshot" in str(detail.get("reason", ""))
            ]
            # 重建完成后回收空闲页：maintenance 模块此前已实现并有测试，
            # 但从未被任何调用方接线，导致长期增量的缓存库只增长不收缩。
            # 回收自带阈值守卫（空闲页不足时跳过），失败不阻断索引结果。
            maintenance_report: dict[str, Any] = {"action": "skipped"}
            try:
                from ...cache.maintenance import reclaim_storage_after_full_rebuild

                reclaim = reclaim_storage_after_full_rebuild(
                    cache.get_conn(), cache.db_path
                )
                # 用回收前后空闲页差值报告实际释放量；键缺失时按 0 处理
                before_pages = int(reclaim.get("before", {}).get("db_free_pages", 0))
                after_pages = int(reclaim.get("after", {}).get("db_free_pages", 0))
                maintenance_report = {
                    "action": reclaim.get("action"),
                    "freed_pages": max(0, before_pages - after_pages),
                }
            except Exception:
                # 空间回收失败不影响索引本身，只在结果里如实报告
                maintenance_report = {"action": "error"}
            # 注意：这里不能无条件 cache.close()——cache 可能是 execute()
            # 通过 _cache= 注入的共享实例，后续阶段（增量同步、FTS 统计、
            # 调用边统计）还要复用同一连接。生命周期统一由函数末尾的
            # `if owns_cache: _safe_close_cache(cache)` 管理。
            return {
                "status": (
                    "error"
                    if errors > 0
                    or int(result.get("backfill_errors", 0)) > 0
                    or error_summary["error_details_total"] > 0
                    else "ok"
                ),
                "abort_remaining_phases": bool(
                    result.get("abort_remaining_phases", False)
                ),
                "elapsed_seconds": elapsed,
                "files_indexed": indexed,
                "files_cached": cached,
                "errors": errors,
                "backfill_errors": int(result.get("backfill_errors", 0)),
                "processed": int(result.get("processed", indexed + cached)),
                "changed_during_run": int(result.get("changed_during_run", 0)),
                "changed_during_run_files": sorted(
                    result.get("changed_during_run_files", [])
                ),
                "changed_during_run_details": changed_details,
                "mode_used": result.get("mode_used", "unknown"),
                "activation_enabled": result.get("activation_enabled", False),
                "truncated_by_max_files": bool(
                    result.get("truncated_by_max_files", False)
                ),
                "maintenance": maintenance_report,
                # Surface the backfill counts produced by _post_index_backfill so
                # the synapse_resolution phase can report without re-running (A1).
                "cross_file_backfill": result.get("cross_file_backfill"),
                "synapse_backfill": result.get("synapse_backfill"),
                "unresolved_refs_backfill": result.get("unresolved_refs_backfill"),
                **error_summary,
            }
        except Exception as exc:
            return _phase_error(
                exc,
                str(self.project_root) if self.project_root else None,
                elapsed_seconds=round(time.monotonic() - t0, 3),
            )
        finally:
            if source_digests and cache is not None:
                # 共享缓存交给同步阶段前清除绑定，保留同步原有的独立读取。
                cache._bound_source_digests = {}
            if owns_cache:
                _safe_close_cache(cache)

    def _phase_incremental_sync(
        self,
        max_files: int = 20_000,
        exclude_patterns: frozenset[str] | None = None,
        *,
        candidate_snapshot: IndexCandidateSnapshot | None = None,
        source_scope: SourceScopeDescriptor | None = None,
        _cache: Any | None = None,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        cache: Any | None = _cache
        owns_cache = cache is None
        try:
            from ...incremental_sync import IncrementalSync

            if exclude_patterns is None:
                exclude_patterns = _resolve_exclude_patterns([], False)
            if cache is None:
                from ...ast_cache import ASTCache

                cache = ASTCache(self.project_root or ".")
            sync = IncrementalSync(cache)
            sync_kwargs: dict[str, Any] = {
                "max_files": max_files,
                "exclude_patterns": exclude_patterns,
                "certify_manifest": False,
            }
            if source_scope is not None:
                sync_kwargs["source_scope"] = source_scope
            if candidate_snapshot is not None:
                sync_kwargs["candidate_snapshot"] = candidate_snapshot
            result = sync.sync(**sync_kwargs)
            elapsed = round(time.monotonic() - t0, 3)
            error_summary = _bounded_error_details(
                result.details,
                result.errors,
                str(self.project_root) if self.project_root else None,
                next_step=_INCREMENTAL_DETAILS_NEXT_STEP,
            )
            changed_details = [
                {
                    "file": detail.get("file"),
                    "status": detail.get("status", "skipped"),
                    "reason": detail.get("reason"),
                }
                for detail in result.details
                if isinstance(detail, dict)
                and detail.get("status") in ("skipped", "warning")
                and "candidate snapshot" in str(detail.get("reason", ""))
            ]
            # #860: surface DB flush failures — sync catches them into result.errors
            # so they never raise but also must NOT be silently reported as "ok".
            status = (
                "error"
                if result.errors > 0
                or result.backfill_errors > 0
                or not result.scope_complete
                or error_summary["error_details_total"] > 0
                else "ok"
            )
            return {
                "status": status,
                "elapsed_seconds": elapsed,
                "scanned": result.scanned,
                "new_files": result.new_files,
                "updated_files": result.updated_files,
                "deleted_files": result.deleted_files,
                "unchanged_files": result.unchanged_files,
                "errors": result.errors,
                "backfill_errors": result.backfill_errors,
                "completeness": "complete" if result.scope_complete else "incomplete",
                "manifest_certification_failed": result.manifest_certification_failed,
                "processed": result.processed,
                "changed_during_run": result.changed_during_run,
                "changed_during_run_files": result.changed_during_run_files,
                "changed_during_run_details": changed_details,
                "truncated_by_max_files": result.truncated_by_max_files,
                **error_summary,
            }
        except Exception as exc:
            return _phase_error(
                exc,
                str(self.project_root) if self.project_root else None,
                elapsed_seconds=round(time.monotonic() - t0, 3),
            )
        finally:
            if owns_cache:
                _safe_close_cache(cache)

    def _phase_fts5_stats(self, *, _cache: Any | None = None) -> dict[str, Any]:
        cache: Any | None = _cache
        owns_cache = cache is None
        try:
            if cache is None:
                from ...ast_cache import ASTCache

                cache = ASTCache(self.project_root or ".")
            stats = cache.get_stats()
            return {
                "status": "ok",
                "fts5_available": stats.get("fts5_available", False),
                "fts_indexed_symbols": stats.get("fts_indexed_symbols", 0),
            }
        except Exception as exc:
            return _phase_error(
                exc, str(self.project_root) if self.project_root else None
            )
        finally:
            if owns_cache:
                _safe_close_cache(cache)

    def _phase_synapse(self, ast_phase: dict[str, Any]) -> dict[str, Any]:
        """Report cross-file resolution results.

        A1: cross-file resolution is performed once inside the ast_cache phase
        (``index_project`` -> ``_post_index_backfill``). This phase no longer
        re-runs the backfill chain; it summarizes the counts the ast_cache phase
        already produced. This halves backfill time on large repos and removes
        the duplicate full EdgeStore rewrite that caused the stall/OOM.
        """
        synapse = ast_phase.get("synapse_backfill") or {}
        unresolved = ast_phase.get("unresolved_refs_backfill") or {}
        resolved_edges = 0
        if isinstance(synapse, dict):
            resolved_edges += int(synapse.get("resolved", 0))
        if isinstance(unresolved, dict):
            resolved_edges += int(unresolved.get("resolved", 0))
        backfill_errors = int(ast_phase.get("backfill_errors", 0))
        phase_failed = ast_phase.get("status") == "error" or backfill_errors > 0
        return {
            "status": "error" if phase_failed else "ok",
            "elapsed_seconds": 0.0,
            "resolved_edges": resolved_edges,
            "backfill_errors": backfill_errors,
            "note": "resolved during ast_cache phase (single-pass backfill)",
        }

    def _phase_call_edge_stats(self, *, _cache: Any | None = None) -> dict[str, Any]:
        cache: Any | None = _cache
        owns_cache = cache is None
        try:
            if cache is None:
                from ...ast_cache import ASTCache

                cache = ASTCache(self.project_root or ".")
            has_edges = cache.has_call_edges()
            stats = cache.get_stats()
            return {
                "status": "ok",
                "has_call_edges": has_edges,
                "total_files": stats.get("total_files", 0),
                "total_symbols": stats.get("total_symbols", 0),
            }
        except Exception as exc:
            return _phase_error(
                exc, str(self.project_root) if self.project_root else None
            )
        finally:
            if owns_cache:
                _safe_close_cache(cache)

    def _collect_final_stats(
        self,
        *,
        stamp_manifest: bool = False,
        source_scope: SourceScopeDescriptor | None = None,
        candidate_snapshot: IndexCandidateSnapshot | None = None,
        _cache: Any | None = None,
    ) -> dict[str, Any]:
        cache: Any | None = _cache
        owns_cache = cache is None
        try:
            if cache is None:
                from ...ast_cache import ASTCache

                cache = ASTCache(self.project_root or ".")
            manifest_warning: str | None = None
            certification_error: str | None = None
            certification_detail: dict[str, Any] | None = None
            if stamp_manifest:
                from ... import navigation_index
                from ...index_snapshot_schema import stamp_full_index_manifest

                try:
                    conn = cache.get_conn()
                    navigation_index.prepare_private(self.project_root or ".", conn)
                    stamp_full_index_manifest(
                        conn, self.project_root or ".", source_scope
                    )
                except Exception as exc:
                    logger.warning(
                        "index snapshot manifest certification failed", exc_info=True
                    )
                    # #1992：保留失败的检查名，不能只留 certification_errors 计数。
                    raw_message = str(exc).replace("\n", " ")
                    certification_error = f"{type(exc).__name__}: {raw_message}"[:300]
                    manifest_warning = (
                        "SOURCE_SCOPE_UNSUPPORTED"
                        if isinstance(exc, sqlite3.OperationalError)
                        and str(exc) == "SOURCE_SCOPE_UNSUPPORTED"
                        else (
                            CERTIFICATION_DEADLINE
                            if certification_timed_out(exc)
                            else "INDEX_MANIFEST_CERTIFICATION_FAILED"
                        )
                    )
                    if manifest_warning == "INDEX_MANIFEST_CERTIFICATION_FAILED":
                        from ...cache.publication_policy import (
                            certification_failure_detail,
                        )

                        certification_detail = certification_failure_detail(
                            raw_message, type(exc).__name__
                        )
                else:
                    # #1671：本次运行盖出清单（无失败）后签发收敛刷新记录，
                    # 其后的零变化刷新据此免复制、免发布。
                    from ...cache.stable_failures import issue_after_stamp

                    issue_after_stamp(
                        cache.get_conn(),
                        self.project_root or ".",
                        candidate_snapshot,
                        source_scope,
                    )
            stats = cache.get_stats()
            operational_unsupported = manifest_warning == "SOURCE_SCOPE_UNSUPPORTED"
            result = {
                "_manifest_certified": stamp_manifest and manifest_warning is None,
                "manifest_certification_failed": (
                    manifest_warning is not None and not operational_unsupported
                ),
                "certification_errors": (
                    1
                    if manifest_warning is not None and not operational_unsupported
                    else 0
                ),
                "scope_complete": stamp_manifest and manifest_warning is None,
                "total_files": stats.get("total_files", 0),
                "total_symbols": stats.get("total_symbols", 0),
                "by_language": stats.get("by_language", {}),
                "fts5_available": stats.get("fts5_available", False),
                "fts_indexed_symbols": stats.get("fts_indexed_symbols", 0),
            }
            if manifest_warning is not None:
                result["manifest_warning"] = manifest_warning
            if certification_error is not None:
                result["certification_error"] = certification_error
            if certification_detail is not None:
                result["certification_error_details"] = [certification_detail]
            return result
        except Exception:
            return {}
        finally:
            if owns_cache:
                _safe_close_cache(cache)
