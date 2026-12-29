#!/usr/bin/env python3
"""
CodeGraph Callees MCP Tool

Dedicated tool for finding all functions called by a given function.
CodeGraph parity: equivalent to codegraph_callees.

Simpler and more discoverable than the monolithic codegraph_call_graph tool.
"""

import os
import sqlite3
from typing import Any

from ...utils import setup_logger
from ._response_builder import build_response
from .base_tool import BaseMCPTool
from .callers_target_set import is_qualified_name
from .codegraph_relation_tool import (
    _STALE_CACHE_WARNING,
    CodeGraphRelationToolMixin,
    _is_stale_resolution,
    classify_callee_resolution,
    label_graph_relations,
)
from .index_rebuild_signal import (
    is_index_rebuilding,
    rebuild_in_progress_next_step,
)
from .relation_freshness import (
    UNKNOWN_REASON,
    apply_source_evidence,
    not_in_index_hint,
    relation_files,
    relation_source_evidence,
)

logger = setup_logger(__name__)


def answer_etag(result: dict[str, Any]) -> str:
    """callees 答案的内容指纹（agent 的 If-None-Match 原语）。

    与 ``callers`` 同一套规则：覆盖问题、答案条目与证据状态，忽略耗时、
    绝对路径等易变字段；``stale``/``freshness`` 变化会改变它。
    """
    import hashlib
    import json

    def _body_sha(entry: dict[str, Any]) -> str | None:
        body = entry.get("body")
        if not isinstance(body, str):
            return None
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    payload = {
        "function": result.get("function"),
        "file_path": result.get("file_path"),
        "callees": [
            {
                **{
                    key: entry.get(key)
                    for key in ("name", "file", "line", "call_site_line")
                },
                "body_sha": _body_sha(entry),
            }
            for entry in (result.get("callees") or [])
            if isinstance(entry, dict)
        ],
        "callee_count": result.get("callee_count"),
        "completeness": result.get("completeness"),
        "completeness_reasons": result.get("completeness_reasons") or [],
        "freshness": (result.get("source_evidence") or {}).get("freshness"),
        "stale": bool(result.get("stale", False)),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class CodeGraphCalleesTool(CodeGraphRelationToolMixin, BaseMCPTool):
    """MCP Tool for finding callees of a function (CodeGraph parity)."""

    def __init__(self, project_root: str | None = None) -> None:
        self._init_relation_state()
        super().__init__(project_root)

    def _on_project_root_changed(self, project_root: str | None) -> None:
        self._reset_relation_state()

    def get_tool_definition(self) -> dict[str, Any]:
        return {
            "name": "codegraph_callees",
            "description": (
                "PRIMARY for 'what does FUNCTION X call' — try this FIRST "
                "instead of reading X's body to enumerate its callees. "
                "Forward call lookup over the indexed call graph (CodeGraph parity). "
                "Returns callee function name, file, line, and language."
            ),
            "inputSchema": self.get_tool_schema(),
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        }

    def get_tool_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "if_none_match": {
                    "type": "string",
                    "description": (
                        "Prior answer_etag. When it still matches and the source is "
                        "not stale, respond with a minimal {unchanged: true} payload."
                    ),
                },
                "function_name": {
                    "type": "string",
                    "description": "Source function name to find callees for",
                },
                "file_path": {
                    "type": "string",
                    "description": "Optional file path to disambiguate overloaded functions",
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "Maximum number of callees to list in the response "
                        "(default 50). Raise for more, or qualify with "
                        "ClassName.method to narrow high-fan-out symbols."
                    ),
                    "default": 50,
                    "minimum": 1,
                },
                "output_format": {
                    "type": "string",
                    "enum": ["json"],
                    "description": "Output format: JSON",
                    "default": "json",
                },
                "include_activation": {
                    "type": "boolean",
                    "description": (
                        "When true, embed per-callee git modification "
                        "frequency under the 'activation' key. Off by "
                        "default to preserve token budget."
                    ),
                    "default": False,
                },
                "include_bodies": {
                    "type": "boolean",
                    "description": (
                        "When false, omit callee source bodies and return only "
                        "call-graph coordinates and metadata."
                    ),
                    "default": True,
                },
            },
            "required": ["function_name"],
            "additionalProperties": False,
        }

    def validate_arguments(self, arguments: dict[str, Any]) -> bool:
        if "function_name" not in arguments:
            raise ValueError("function_name is required")
        return True

    async def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.validate_arguments(arguments)
        if is_index_rebuilding(self.project_root):
            return await self._execute_bound(arguments, None, None)
        if self.project_root:
            from ...index_snapshot import certified_index_read

            try:
                with certified_index_read(self.project_root) as owner:
                    if owner is not None:
                        return await self._execute_bound(
                            arguments, owner.query_cache(), owner.read_source
                        )
            except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError):
                pass
        return await self._execute_bound(arguments, None, None)

    async def _execute_bound(
        self, arguments: dict[str, Any], bound_cache: Any, source_reader: Any
    ) -> dict[str, Any]:
        func_name = arguments["function_name"]
        file_path = self._file_path_for_index(arguments.get("file_path"))
        output_format = arguments.get("output_format", "json")
        include_activation = bool(arguments.get("include_activation", False))
        include_bodies = bool(arguments.get("include_bodies", True))
        listed_cap = int(arguments.get("limit", 50))

        if is_index_rebuilding(self.project_root):
            rebuild_next_step = rebuild_in_progress_next_step()
            result = build_response(
                verdict="WARN",
                data_source="cache_rebuilding",
                function=func_name,
                index_rebuilding=True,
                next_step=rebuild_next_step,
                agent_summary={
                    "summary_line": f"callees: {func_name!r} unavailable during full rebuild",
                    "verdict": "WARN",
                    "next_step": rebuild_next_step,
                },
            )
            from ..utils.format_helper import apply_output_format_to_response

            return apply_output_format_to_response(result, output_format)

        cache = bound_cache if bound_cache is not None else self._try_get_cache()
        refusal = self._parse_fallback_refusal(cache, "callees", function=func_name)
        if refusal is not None:
            from ..utils.format_helper import apply_output_format_to_response

            return apply_output_format_to_response(refusal, output_format)
        call_graph_built = (
            self._cache_call_graph_built(cache) if cache is not None else False
        )
        # SQL 按裸名查询调用方。查询 A.run 时不能混入 B.run 的调用。
        call_graph_indexed = (
            not is_qualified_name(func_name)
            and cache is not None
            and call_graph_built
            and cache.has_call_edges()
        )
        if call_graph_indexed:
            callees = self._sql_native_callees(
                cache, func_name, file_path, include_activation
            )
            data_source = "sql"
            has_any_call_edges = True  # SQL path only runs when edges exist
        else:
            from ...navigation_graph import relation_graph

            graph: Any = relation_graph(self.project_root, cache, func_name)
            if graph is not None:
                data_source = "cache"
            elif bound_cache is not None:
                from ...call_graph import CachedCallGraph

                # #1675：边解析结果落盘，冷进程的首个 callees 不再重新解析。
                graph = CachedCallGraph(
                    self.project_root or ".",
                    cache=bound_cache,
                    fallback=False,
                    persist=True,
                )
                data_source = "cache"
            else:
                graph = self._get_call_graph()
                data_source = self._data_source
            callees = graph.callees_of(func_name, file_path)
            if include_activation:
                self._enrich_graph_callees_with_activation(callees)
            callees = label_graph_relations(
                graph, func_name, file_path, callees, inbound=False
            )
            # #981 defense-in-depth: the built marker can be a false-negative
            # (e.g. cleared while the index actually holds 125K call edges).
            # Trust an actual edge probe in addition to the marker so a missing
            # symbol in a populated index is never mislabelled "index empty".
            has_any_call_edges = call_graph_built or (
                cache is not None and cache.has_call_edges()
            )

        # dogfood 2026-10-14：答案必须声明它所依据的索引是否已落后于源码。
        # #2183：与 callers 相同，同长改写且恢复 mtime 时只有内容摘要能发现差异。
        evidence, stale_files = relation_source_evidence(
            cache,
            self.project_root,
            relation_files(cache, func_name, callees),
            absence=not callees,
            verify_content=True,
        )

        warnings_list: list[str] = []
        if _is_stale_resolution(callees, cache):
            warnings_list.append(_STALE_CACHE_WARNING)

        # Honest-truncation cap: record total before slicing so agents know
        # what was omitted (same pattern as dead_code_tool / hyphae_select_tool).
        total_callees = len(callees)
        truncated = total_callees > listed_cap
        callees = callees[:listed_cap]

        # 默认内联有上限的被调用方源码；调用者可只请求坐标和元数据。
        next_step = None
        if include_bodies:
            body_reader = source_reader if call_graph_indexed else None
            next_step = self._inline_callee_bodies(cache, callees, body_reader)

        result = build_response(
            verdict="INFO" if callees or total_callees else "NOT_FOUND",
            warnings=warnings_list or None,
            data_source=data_source,
            function=func_name,
            callee_count=total_callees,
            callees_listed=len(callees),
            listed_cap=listed_cap,
            truncated=truncated,
            callees=callees,
        )
        if truncated:
            trunc_note = (
                f"showing {len(callees)} of {total_callees} callees — raise limit, "
                "or qualify with ClassName.method to narrow "
                "(dynamic-dispatch names like 'execute' have huge fan-out)"
            )
            # Combine truncation note with any body-inlining deterrent.
            next_step = f"{trunc_note}. {next_step}" if next_step else trunc_note
        # #548 / #981: split the NOT_FOUND hint by whether the index actually
        # holds call edges.
        #   - truly empty (no edges)  → --full-index hint (build the graph).
        #   - populated (has edges)   → the symbol is just missing; port the
        #     navigate phrasing (check spelling / browse) instead of the
        #     misleading "index empty" message.
        if result.get("verdict") == "NOT_FOUND":
            if not has_any_call_edges:
                index_hint = (
                    "Call-graph index is empty or has not been built yet. "
                    "Build it with MCP `index action=full` (CLI: "
                    "`tree-sitter-analyzer --full-index`), then retry."
                )
            else:
                index_hint = not_in_index_hint(func_name, evidence)
            next_step = f"{index_hint} {next_step}" if next_step else index_hint
        if next_step:
            result["next_step"] = next_step

        # #546 seam 3 / #577 leftover: uniform agent_summary across all nav actions.
        verdict = result.get("verdict", "NOT_FOUND")
        if verdict == "NOT_FOUND":
            as_summary_line = f"callees: {func_name!r} calls 0 function(s)"
            as_next_step = result.get("next_step") or (
                f"No callees found for '{func_name}'. "
                "Check spelling, or build the call graph with MCP "
                "`index action=full` (CLI: --full-index)."
            )
        else:
            as_summary_line = (
                f"callees: {func_name!r} calls {total_callees} function(s)"
            )
            as_next_step = result.get("next_step") or (
                "Review callees above, run tests for dependencies, "
                "or use nav action=callee_tree for the full call tree."
            )
        result["agent_summary"] = {
            "summary_line": as_summary_line,
            "verdict": verdict,
            "next_step": as_next_step,
        }
        apply_source_evidence(result, evidence, stale_files)
        result["answer_etag"] = answer_etag(result)
        requested_etag = str(arguments.get("if_none_match") or "").strip()
        # #2183：未能复核内容时 freshness 仍是 unknown，标签不变，但不能当作未变。
        unverified = (result.get("source_evidence") or {}).get(
            "reason"
        ) == UNKNOWN_REASON
        if (
            requested_etag
            and requested_etag == result["answer_etag"]
            and not result.get("stale")
            and not unverified
        ):
            from ..utils.format_helper import apply_output_format_to_response

            return apply_output_format_to_response(
                {
                    "success": True,
                    "verdict": "INFO",
                    "unchanged": True,
                    "answer_etag": requested_etag,
                    "function": func_name,
                    "callee_count": result.get("callee_count"),
                    "agent_summary": {
                        "summary_line": f"callees: {func_name!r} unchanged (etag match)",
                        "verdict": "INFO",
                        "next_step": (
                            "Reuse the previous answer: no callee, completeness or "
                            "source-freshness change since that etag."
                        ),
                    },
                },
                output_format,
            )

        from ..utils.format_helper import apply_output_format_to_response

        return apply_output_format_to_response(result, output_format)

    def _inline_callee_bodies(
        self,
        cache: Any,
        callees: list[dict[str, Any]],
        source_reader: Any = None,
    ) -> str | None:
        """P2: attach a body to the top-N callees (in place). Returns deterrent.

        Best-effort: any failure leaves the bare-coordinate list intact and
        returns ``None`` (no deterrent).
        """
        if not callees or not self.project_root:
            return None
        try:
            from . import symbol_body_inline as sbi

            # cache may be None (graph-parse path with no index yet); the
            # helper only needs it for the end_line fallback, and records on
            # the graph path already carry end_line, so it degrades cleanly.
            enriched = sbi.inline_neighbor_bodies(
                self.project_root, cache, callees, source_reader=source_reader
            )
            if not any("body" in c for c in enriched):
                return None
            callees[:] = enriched
            return sbi.NEIGHBORS_DETERRENT
        except Exception as exc:  # best-effort enrichment
            logger.debug(f"Callee body inlining failed: {exc}")
            return None

    def _sql_native_callees(
        self,
        cache: Any,
        func_name: str,
        file_path: str | None,
        include_activation: bool = False,
    ) -> list[dict[str, Any]]:
        """Use SQL-native callees query — O(k) instead of full graph build.

        When ``include_activation`` is True, each entry gets an
        ``activation`` sub-dict carrying ``mod_count_30d`` and
        ``last_modified_at`` read from ``ast_symbol_activation``. The
        lookup is keyed by ``(callee_file, callee_line)`` and falls back
        to zero counts when no row is found.
        """
        raw = cache.query_callees(func_name, caller_file=file_path)
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        activation_map: dict[tuple[str, int], dict[str, Any]] = {}
        if include_activation:
            activation_map = self._fetch_activation_map(cache)
        for edge in raw:
            key = f"{edge['callee_name']}:{edge.get('callee_file', '')}"
            if key in seen:
                continue
            seen.add(key)
            callee_resolved = edge.get("callee_resolved_file", "")
            callee_file_val = edge.get("callee_file", callee_resolved)
            caller_file_val = edge.get("caller_file", "")
            resolution, resolved_file = classify_callee_resolution(
                edge["callee_name"], callee_resolved, caller_file_val
            )
            entry: dict[str, Any] = {
                "name": edge["callee_name"],
                "file": resolved_file or callee_file_val,
                "line": edge["callee_line"],
                "language": "",
                "callee_resolution": resolution,
                "callee_resolved_file": resolved_file,
            }
            row_data = cache.lookup(
                os.path.join(cache.project_root, resolved_file or callee_file_val)
            )
            if row_data:
                entry["language"] = row_data.get("language", "")
            if include_activation:
                entry["activation"] = self._activation_for(
                    activation_map,
                    resolved_file or callee_file_val,
                    edge["callee_line"],
                )
            results.append(entry)
        if not raw:
            results = self._resolve_via_enhanced(
                cache,
                func_name,
                file_path,
                activation_map if include_activation else {},
            )
        return results

    def _resolve_via_enhanced(
        self,
        cache: Any,
        func_name: str,
        file_path: str | None,
        activation_map: dict[tuple[str, int], dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Fallback to query_callees_enhanced for cross-file resolution."""
        try:
            enhanced = cache.query_callees_enhanced(func_name, caller_file=file_path)
        except Exception:
            return []
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for edge in enhanced:
            callee_resolved = edge.get("callee_resolved_file", "")
            key = f"{edge['callee_name']}:{callee_resolved}"
            if key in seen:
                continue
            seen.add(key)
            caller_file_val = edge.get("caller_file", "")
            resolution, resolved_file = classify_callee_resolution(
                edge["callee_name"], callee_resolved, caller_file_val
            )
            entry: dict[str, Any] = {
                "name": edge["callee_name"],
                "file": resolved_file or edge.get("callee_file", ""),
                "line": edge["callee_line"],
                "language": "",
                "callee_resolution": resolution,
                "callee_resolved_file": resolved_file,
            }
            if activation_map:
                entry["activation"] = self._activation_for(
                    activation_map,
                    resolved_file or edge.get("callee_file", ""),
                    edge["callee_line"],
                )
            results.append(entry)
        return results

    def _enrich_graph_callees_with_activation(
        self, callees: list[dict[str, Any]]
    ) -> None:
        """Decorate graph-walk results with activation when SQL path missed.

        Used when the cache is unavailable / has no call edges so the tool
        falls back to a fresh CallGraph parse. We still try to attach
        activation if the cache table happens to exist.
        """
        try:
            from ...ast_cache import ASTCache
        except Exception:
            return
        if not self.project_root:
            return
        try:
            cache = ASTCache(self.project_root)
        except Exception:
            return
        try:
            activation_map = self._fetch_activation_map(cache)
            for entry in callees:
                entry.setdefault(
                    "activation",
                    self._activation_for(
                        activation_map,
                        entry.get("file", ""),
                        int(entry.get("line", 0) or 0),
                    ),
                )
        finally:
            try:
                cache.close()
            except Exception:
                pass
