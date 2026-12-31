#!/usr/bin/env python3
"""
CodeGraph Callers MCP Tool

Dedicated tool for finding all functions that call a given function.
CodeGraph parity: equivalent to codegraph_callers.

Simpler and more discoverable than the monolithic codegraph_call_graph tool.
"""

import contextvars
import os
import sqlite3
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from ...call_graph_binding import caller_file_key
from ...graph.edge_store import direct_callers_memo
from ...member_names import unquote_member_name
from ...module_scope_caller import is_module_caller, module_caller_entry
from ...receiver_proof import has_unproven_receiver
from ...resident import handle as resident_handle
from ...utils import setup_logger
from . import certification_timeouts
from ._response_builder import build_response
from .base_tool import BaseMCPTool
from .callers_absence import assess_completeness, redirected_call_files
from .callers_agent_fields import (  # noqa: F401 -- re-exported for callers/tests
    _callers_delta,
    _console_script_evidence,
    absence_certificate,
    answer_etag,
    callers_delta_response,
    callers_unchanged_response,
    expires_when,
)
from .callers_annotated import (
    alias_provenance,
    annotated_provenance,
    drop_bound_sites,
    graph_bound_targets,
    name_bound_targets,
)
from .callers_call_lines import call_edge_lines
from .callers_checks import (
    Ledger,
    NotChecked,
    edge_outcome,
    not_checked_hint,
    prove,
    prove_edges,
)
from .callers_class_subscript import drop_class_constructions
from .callers_confidence import (
    ORDER_CONFIDENCE,
    ORDER_INDEX,
    ORDER_PROPERTY,
    invalid_order,
    order_by_confidence,
    with_confidence,
)
from .callers_cross_file import cross_file_unresolved_sites
from .callers_dispatch import narrow_to_target
from .callers_external_producers import drop_external_producers
from .callers_graph_bindings import drop_graph_bound, graph_bindings
from .callers_java_dispatch import attach_dispatch, dispatch_sites
from .callers_java_overloads import merge_group_callers, overload_group_callers
from .callers_name_only import (
    name_only_fields,
    name_only_lines_exact,
    name_only_sites,
    name_only_step,
)
from .callers_open_sites import FIELD as OPEN_SITES_FIELD
from .callers_open_sites import open_sites, open_sites_step
from .callers_outcomes import CheckOutcome, Scope
from .callers_reason_steps import (
    read_unresolved_inbound,
    reason_step,
    unresolved_inbound_fields,
    unresolved_sites_clause,
)
from .callers_reasons import (
    DECLARING_FILE_REASON,
    EMPTY_EVIDENCE_REASON,
    NAME_ONLY_REASON,
    NAME_ONLY_UNCHECKED_REASON,
    UNATTRIBUTED_REASON,
    UNATTRIBUTED_UNCHECKED_REASON,
    UNCHECKED_REASON,
    UNRESOLVED_INBOUND_REASON,
)
from .callers_scip import UNLISTED_REASON as SCIP_UNLISTED_REASON
from .callers_scip import (
    open_layer,
    restrict_open_sites,
    scip_check,
    unlisted_step,
)
from .callers_site_rank import rank_sites
from .callers_target_set import (
    is_qualified_name,
    sole_definition_file,
    target_set,
    unattributed_sites,
)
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
    MISSING_REASON,
    SCOPED_REASON,
    STALE_REASON,
    UNKNOWN_REASON,
    apply_source_evidence,
    not_in_index_hint,
    relation_files,
    relation_source_evidence,
)

logger = setup_logger(__name__)

#: How many unresolved sites the response carries. The total is reported beside
#: it, so a capped list is never mistaken for the whole set — the same
#: honest-truncation pattern the caller list itself uses.
_UNRESOLVED_SITES_CAP = 20

#: RFC-0038 caller-entry fields of an edge bound only through an annotation.
_PROVENANCE_FIELDS = ("resolution_kind", "receiver_type", "type_source", "confidence")

#: RFC-0040 not-checked codes that no other next_step explains: with callers
#: listed, the step names the check that did not run.
_UNCHECKED_STEP_REASONS = frozenset(
    {NAME_ONLY_UNCHECKED_REASON, UNATTRIBUTED_UNCHECKED_REASON}
)

#: How many sites the next_step names inline. Small on purpose: the hint is there
#: to make the work bounded, not to duplicate the payload.
_UNRESOLVED_SITES_NAMED = 3


def _same_name_definitions(graph: Any, func_name: str, file_path: str) -> list[Any]:
    """Every definition named ``func_name`` in ``file_path`` (functions and methods).

    #1759: ``CallGraph.resolve_targets`` answers a bare ``name`` + ``file_path``
    with the exact ``file:name`` function when there is one, which hides a
    same-named method in that file (``fastapi/applications.py`` defines the
    method ``FastAPI.openapi`` and a nested ``openapi`` closure).
    """
    return [
        ref
        for ref in graph.function_refs_in_file(file_path)
        if getattr(ref, "name", None) == func_name
    ]


def _sibling_methods(
    graph: Any, func_name: str, file_path: str | None
) -> list[str] | None:
    """``Class.name`` for each method named ``func_name`` in ``file_path`` (bare queries).

    RFC-0040: ``None`` when the graph cannot be read. An unreadable graph is not
    "no sibling methods": the bare union would silently skip their callers and
    name-only edges, so the name-only check reports that it did not run.
    """
    if not file_path or any(ch in func_name for ch in ".:/\\"):
        return []
    try:
        refs = _same_name_definitions(graph, func_name, file_path)
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 — 证据不可读时保留原有回退逻辑
        return None
    return sorted(
        {
            f"{ref.receiver}.{func_name}"
            for ref in refs
            if getattr(ref, "receiver", None)
        }
    )


def _declaring_file_unresolved(
    cache: Any,
    func_name: str,
    file_path: str | None,
    limit: int | None = None,
) -> list[dict[str, Any]] | None:
    """Unresolved CALLS sites inside the files that declare ``func_name``.

    The RFC-0028 §1.2 scope guard: a computed dispatch site records its own
    source text as the callee, so no per-symbol lookup can see it, and the only
    place it can be counted from is the file it sits in.  A symbol this project
    does not declare contributes ``[]`` — there is no file scope to check, which
    is different from a scope that could not be read.

    ``file_path`` narrows the scope when the caller named one.  Without it, a
    symbol declared in several files inherits every sibling's unresolved calls:
    measured, `run` declared in a clean file and a noisy one answered `unknown`
    for a query that named the clean file, contradicting §1.2's guard that a
    symbol in a fully-resolved file answers ``complete``.

    ``None`` means the question could not be answered — including a failed read of
    the declaring files, which must never degrade to "nothing unresolved here".

    This reads the cache directly and is therefore answerable on every data
    source, not only the SQL one.  Gating it on ``data_source == "sql"`` returned
    ``None`` for a query that took the in-memory graph path, which the caller then
    reported as "its inbound edges could not be read" — a claim of ignorance where
    the answer was available, and measured to mislabel a genuinely absent symbol
    as an unreadable one.

    RFC-0028 §1.3: this returns the sites, not a count of them.  The count is
    ``len(...)`` at the call site, so the number the response reports and the
    sites it names come from one derivation and cannot drift apart.
    """
    if cache is None:
        return None
    declaring = _declaring_files(cache, func_name, file_path)
    if declaring is None:
        return None
    return _collect_sites(cache, declaring, "unresolved_call_sites_in_file", limit)


def _declaring_file_excluded(
    cache: Any,
    func_name: str,
    file_path: str | None,
    limit: int | None = None,
) -> list[dict[str, Any]] | None:
    """Sites in the declaring files that were ruled out, and on what grounds.

    The complement of :func:`_declaring_file_unresolved`, over the same scope.
    RFC-0028 §1.3: a caller told only "this file is not a census" cannot tell a
    file gated by one genuine dispatch site from one gated by three hundred
    builtin attribute calls. Reporting the exclusions makes that checkable, and
    the reasons are the raw material for widening the exclusion set with proofs
    rather than with a bound.
    """
    if cache is None:
        return None
    declaring = _declaring_files(cache, func_name, file_path)
    if declaring is None:
        return None
    return _collect_sites(cache, declaring, "excluded_call_sites_in_file", limit)


def _declaring_site_pair(
    cache: Any, name: str, file_path: str | None, graph: Any = None
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
    """两种分类在同一个查询作用域内读取同一份调用点。"""
    from contextlib import nullcontext

    from ...query_scope import in_scope, query_scope

    with nullcontext() if in_scope() else query_scope():
        manifest = getattr(graph, "_navigation_calls", None)
        if isinstance(manifest, dict) and manifest:
            from ...graph.edge_store import call_site_reader
            from ...navigation_call_inputs import read

            conn = cache.get_conn()
            call_site_reader(conn, lambda path: read(conn, path, manifest.get(path)))
        return (
            _declaring_file_unresolved(cache, name, file_path),
            _declaring_file_excluded(cache, name, file_path),
        )


def _declaring_files(
    cache: Any,
    func_name: str,
    file_path: str | None,
) -> tuple[str, ...] | None:
    """The files declaring ``func_name``, narrowed to the one the caller named.

    ``None`` when the read fails: a failed read is not an empty scope.  Computed
    once and shared by the unresolved and excluded accessors, so the two lists a
    response reports side by side always describe the same files.
    """
    declaring = cache.symbol_declaring_files(func_name)
    if declaring is None:
        return None
    if file_path:
        normalized = file_path.replace("\\", "/")
        narrowed = tuple(
            path for path in declaring if path.replace("\\", "/") == normalized
        )
        declaring = narrowed or declaring
    return tuple(declaring)


def _collect_sites(
    cache: Any,
    declaring: tuple[str, ...],
    accessor: str,
    limit: int | None,
) -> list[dict[str, Any]] | None:
    """Gather one kind of site across ``declaring``, ordered and optionally capped.

    ``None`` from any file means the whole answer is unknown rather than partial:
    a readable sibling must not stand in for an unreadable one.
    """
    sites: list[dict[str, Any]] = []
    for path in declaring:
        found = getattr(cache, accessor)(path)
        if found is None:
            return None
        sites.extend(found)
    sites.sort(key=lambda site: (site["file"], site["line"]))
    return sites[:limit] if limit is not None else sites


def _unbound_receiver_call(edge: dict[str, Any]) -> bool:
    """边未绑定到任何文件，且接收者未被证明（#1669）：只是同名匹配。"""
    return not edge.get("callee_resolved_file") and has_unproven_receiver(
        str(edge.get("callee_full") or "")
    )


def _certification_ruled_out(project_root: str) -> bool:
    """Whether a certified read of the live index is certain to yield no owner.

    A certified snapshot is ``complete`` only when its private copy of the
    index carries the exact call-graph marker; a copy of an index whose marker
    is not exact always publishes ``CALL_GRAPH_INCOMPLETE`` and the read falls
    back to the uncertified cache.  dogfood round 7 measured that capture —
    copying the database and WAL, an in-memory ``backup`` and a projection
    check — at 1.5-3.5 s on every call, only to be discarded.

    The marker is read from the same database in one read-only transaction; the
    answer then reflects the index as of that read, exactly as if the capture
    had run at that instant.  An unreadable probe never rules certification out
    (the full capture still runs).
    """
    from ...cache.live_index_probe import probe_live_index

    probe = probe_live_index(project_root)
    return probe is not None and not probe.call_graph_exact


def _symbol_indexed(cache: Any, func_name: str) -> bool:
    """#1578：目标符号是否在索引中有定义行（读取失败按"未知"处理为 False）。"""
    if cache is None:
        return False
    declaring = cache.symbol_declaring_files(func_name.rpartition(".")[2])
    return bool(declaring)


def _describe_sites(sites: list[dict[str, Any]] | None) -> str:
    """Name the first few unresolved sites so the hint is actionable.

    "3 unresolved calls sit in a file that declares X" leaves the caller to
    re-read the file to find them.  Naming the sites, their lines and their
    mechanisms makes the remaining work bounded — which is why the evidence is
    carried at all (RFC-0028 §1.3).
    """
    if not sites:
        return "none"
    named = sites[:_UNRESOLVED_SITES_NAMED]
    parts = [
        f"{site['file']}:{site['line']} ({site['mechanism']} `{site['callee']}`)"
        for site in named
    ]
    remaining = len(sites) - len(named)
    if remaining > 0:
        parts.append(f"and {remaining} more")
    return "; ".join(parts)


def _view_fact(
    graph: Any,
    slot: str,
    key: tuple[Any, ...],
    read: Callable[[], Any],
    *,
    copy_hit: Callable[[Any], Any] = deepcopy,
) -> Any:
    """每个一跳视图按证据种类只留一组索引结果。读取失败和源码判断不进缓存。"""
    memo = getattr(graph, "_navigation_evidence", None)
    if not isinstance(memo, dict):
        return read()
    saved = memo.get(slot)
    if saved is not None and saved[0] == key:
        return copy_hit(saved[1])
    value = read()
    if value is not None and not (isinstance(value, tuple) and None in value):
        memo[slot] = (key, deepcopy(value))
    return value


class CodeGraphCallersTool(CodeGraphRelationToolMixin, BaseMCPTool):
    """MCP Tool for finding callers of a function (CodeGraph parity)."""

    def __init__(self, project_root: str | None = None) -> None:
        self._init_relation_state()
        super().__init__(project_root)

    def _on_project_root_changed(self, project_root: str | None) -> None:
        self._reset_relation_state()

    def get_tool_definition(self) -> dict[str, Any]:
        return {
            "name": "codegraph_callers",
            "description": (
                "PRIMARY for 'who calls FUNCTION X' — try this FIRST instead "
                "of grepping for the function name. "
                "Reverse call lookup over the indexed call graph (CodeGraph parity). "
                "Returns caller function name, file, line, and language."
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
                "function_name": {
                    "type": "string",
                    "description": "Target function name to find callers for",
                },
                "previous_entries": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "The caller entries from a previous answer. When given, "
                        "respond with {delta: {added, removed, unchanged_count}} "
                        "instead of the full list (agent incremental re-ask)."
                    ),
                },
                "if_none_match": {
                    "type": "string",
                    "description": (
                        "Prior answer_etag. When it still matches, respond with "
                        "a minimal {unchanged: true} payload instead of the full "
                        "caller list (agent cross-turn dedupe)."
                    ),
                },
                "file_path": {
                    "type": "string",
                    "description": "Optional file path to disambiguate overloaded functions",
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "Maximum number of callers to list in the response "
                        "(default 50). Raise for more, or qualify with "
                        "ClassName.method to narrow high-fan-in symbols."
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
                        "When true, embed per-caller git modification "
                        "frequency under the 'activation' key. Off by "
                        "default to preserve token budget."
                    ),
                    "default": False,
                },
                "include_bodies": {
                    "type": "boolean",
                    "description": (
                        "When false, omit caller source bodies and return only "
                        "call-graph coordinates and metadata."
                    ),
                    "default": True,
                },
                "order": ORDER_PROPERTY,
            },
            "required": ["function_name"],
            "additionalProperties": False,
        }

    def validate_arguments(self, arguments: dict[str, Any]) -> bool:
        if "function_name" not in arguments:
            raise ValueError("function_name is required")
        order_error = invalid_order(arguments.get("order", ORDER_INDEX))
        if order_error is not None:
            raise ValueError(order_error["error"])
        return True

    async def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.validate_arguments(arguments)
        return (await self.execute_batch([arguments]))[0]

    async def execute_batch(
        self, requests: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """逐个回答 ``requests``，共享一次认证读与一张调用图（RFC-0041 跟进）。

        每个输入照旧走完整的 RFC-0040 检查，答复与逐次 ``execute`` 逐字节相同：
        批量只共享与输入无关的部分——同一次认证索引读取（同一快照）与据此构建的
        调用图。单输入的 ``execute`` 就是一元素的批量。
        """
        for arguments in requests:
            self.validate_arguments(arguments)
        # RFC-0042 P2a：本请求的探针（重建标记、活动索引探测、认证超时记录、
        # 成本档位）经一次核验的常驻句柄读取；没有句柄时照常逐个探测。
        with resident_handle.request(self.project_root):
            return await self._execute_batch(requests)

    async def _execute_batch(
        self, requests: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if is_index_rebuilding(self.project_root):
            rebuilding = await self._answer_all(requests, None, None)
            return [r for r in rebuilding if r is not None]
        if self.project_root and not _certification_ruled_out(self.project_root):
            # #1710：同一索引与源码状态下捕获已在期限内完成不了时，直接走与捕获
            # 超时相同的未认证回退，不再每次白付约 10 s。
            if not certification_timeouts.should_skip(self.project_root):
                from ...index_snapshot import (
                    _certified_index_read_reason,
                    certified_index_read,
                )

                bound: list[dict[str, Any] | None] = []
                try:
                    with certified_index_read(self.project_root) as owner:
                        certification_timeouts.record(
                            self.project_root,
                            (
                                None
                                if owner is not None
                                else _certified_index_read_reason()
                            ),
                        )
                        if owner is not None:
                            bound = await self._answer_all(
                                requests,
                                owner.query_cache(),
                                owner.read_source,
                                fallible=True,
                            )
                    if owner is not None:
                        # 与逐次 execute 相同：绑定读取失败的输入单独走未认证回退。
                        missing = [i for i, r in enumerate(bound) if r is None]
                        fallback = await self._answer_all(
                            [requests[i] for i in missing], None, None
                        )
                        for index, answer in zip(missing, fallback, strict=True):
                            bound[index] = answer
                        return [r for r in bound if r is not None]
                except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError):
                    pass
        return [
            r for r in await self._answer_all(requests, None, None) if r is not None
        ]

    async def _answer_all(
        self,
        requests: list[dict[str, Any]],
        bound_cache: Any,
        source_reader: Any,
        *,
        fallible: bool = False,
    ) -> list[dict[str, Any] | None]:
        """同一绑定下依次回答；调用图在首次使用时构建一次，所有输入共用。

        ``fallible``：认证绑定下单个输入的读取失败记为 ``None``，由调用方按单次
        ``execute`` 的规则改走未认证回退，其余输入不受影响。
        """
        token = _BATCH_GRAPH.set(
            _QueryGraph(lambda: self._graph_for(bound_cache))
            if len(requests) > 1
            else None
        )
        answers: list[dict[str, Any] | None] = []
        try:
            for arguments in requests:
                if not fallible:
                    answers.append(
                        await self._execute_one(arguments, bound_cache, source_reader)
                    )
                    continue
                try:
                    answers.append(
                        await self._execute_one(arguments, bound_cache, source_reader)
                    )
                except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError):
                    answers.append(None)
        finally:
            _BATCH_GRAPH.reset(token)
        return answers

    async def _execute_one(
        self, arguments: dict[str, Any], bound_cache: Any, source_reader: Any
    ) -> dict[str, Any]:
        """One answer; its identical direct-inbound reads are shared (#1840)."""
        with direct_callers_memo():
            return await self._execute_bound(arguments, bound_cache, source_reader)

    def _graph_for(self, bound_cache: Any) -> tuple[Any, str]:
        """限定名与裸名共用的调用图（及其数据来源标签）。"""
        if bound_cache is not None:
            from ...call_graph import CachedCallGraph

            # #1675：边解析结果落盘，冷进程的首个 callers 不再重新解析。
            graph = CachedCallGraph(
                self.project_root or ".",
                cache=bound_cache,
                fallback=False,
                persist=True,
            )
            return graph, "cache"
        return self._get_call_graph(), self._data_source

    def _single_method_name(
        self,
        bound_cache: Any,
        func_name: str,
        file_path: str | None,
        query_graph: "_QueryGraph | None" = None,
    ) -> str:
        """``Class.method`` when the bare ``func_name`` names one method in ``file_path``.

        Anything else — a dotted or path-like name, no ``file_path``, a module
        function, several definitions, or a graph that cannot be read — returns
        ``func_name`` unchanged.  ``query_graph`` is the query's shared graph
        (#1774); without it the graph is obtained directly.
        """
        if not file_path or not func_name or any(ch in func_name for ch in ".:/\\"):
            return func_name
        try:
            graph = (
                query_graph.get()
                if query_graph is not None
                else self._graph_for(bound_cache)
            )[0]
            refs = _same_name_definitions(graph, func_name, file_path)
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 — 证据不可读时保留原有回退逻辑
            return func_name
        if len(refs) != 1:
            return func_name
        ref = refs[0]
        receiver = getattr(ref, "receiver", None)
        if not receiver or ref.file_path != file_path or ref.name != func_name:
            return func_name
        rewritten = f"{receiver}.{func_name}"
        # #1936：``Minitest::Spec`` 这类接收者使改写名不再是限定名，按名计数的各项检查
        # 会以整串为名而一无所获；保留裸名。
        return rewritten if is_qualified_name(rewritten) else func_name

    @staticmethod
    def _sole_definition_file(
        cache: Any, func_name: str, query_graph: "_QueryGraph"
    ) -> str | None:
        """The declaring file of ``func_name``'s only definition, else ``None``."""
        try:
            graph = query_graph.get()[0]
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 — 证据不可读时保留原有回退逻辑
            return None
        return sole_definition_file(graph, cache, func_name)

    async def _execute_bound(
        self, arguments: dict[str, Any], bound_cache: Any, source_reader: Any
    ) -> dict[str, Any]:
        # #1762：`ZodType."~validate"` 与 `"~validate"` 按去掉引号的成员名查询。
        func_name = unquote_member_name(arguments["function_name"])
        file_path = arguments.get("file_path")
        output_format = arguments.get("output_format", "json")
        include_activation = bool(arguments.get("include_activation", False))
        include_bodies = bool(arguments.get("include_bodies", True))
        listed_cap = int(arguments.get("limit", 50))
        if isinstance(arguments.get("previous_entries"), str):
            from ..utils.format_helper import apply_output_format_to_response

            return apply_output_format_to_response(
                {
                    "success": False,
                    "verdict": "ERROR",
                    "error_code": "INVALID_ARGUMENT",
                    "error": "previous_entries must be a JSON array of caller entries",
                    "next_step": "Pass the callers[] array from a previous answer.",
                },
                output_format,
            )

        if is_index_rebuilding(self.project_root):
            rebuild_next_step = rebuild_in_progress_next_step()
            result = build_response(
                verdict="WARN",
                data_source="cache_rebuilding",
                function=func_name,
                index_rebuilding=True,
                # #1644 / RFC-0040：没有可用索引的答复同样声明 completeness。
                completeness="unknown",
                completeness_reason=MISSING_REASON,
                completeness_reasons=[MISSING_REASON],
                next_step=rebuild_next_step,
                agent_summary={
                    "summary_line": f"callers: {func_name!r} unavailable during full rebuild",
                    "verdict": "WARN",
                    "next_step": rebuild_next_step,
                },
            )
            from ..utils.format_helper import apply_output_format_to_response

            return apply_output_format_to_response(result, output_format)

        # #1759: a bare name that resolves to exactly one method definition in
        # the named file is answered as that `Class.method`, so the bare and the
        # qualified question get the same answer by construction — same callers,
        # same evidence, same completeness. A bare name with several definitions
        # keeps the union path below (#1740), never more confident than any one.
        # #1774：本次查询只取一次调用图，裸名改写与下方两条路径共用它。
        # 批量回答时同一绑定下的输入共用一张图（见 ``_answer_all``）。
        cache = bound_cache if bound_cache is not None else self._try_get_cache()

        def for_name(name: str = func_name) -> tuple[Any, str]:
            from ...navigation_graph import relation_graph

            scoped = relation_graph(self.project_root, cache, name)
            return (
                (scoped, "cache")
                if scoped is not None
                else self._graph_for(bound_cache)
            )

        query_graph = _BATCH_GRAPH.get() or _QueryGraph(for_name)
        # #1798: a name with one definition in the project, asked without
        # `file_path`, is the same question as asked with its declaring file —
        # scope it so both go through the same rewrite and the same target set.
        if not file_path and cache is not None:
            file_path = self._sole_definition_file(cache, func_name, query_graph)
        func_name = self._single_method_name(
            bound_cache, func_name, file_path, query_graph
        )

        # RFC-0040: one target set, resolved before any check runs; every check
        # below reads it and reports its outcome over `target.scope`.
        # Detect "ClassName.method_name" qualified lookup.  The SQL fast-path
        # stores bare callee names and can't filter by receiver class, so we
        # fall through to the in-memory CallGraph which does handle qualified
        # names via the FunctionRef.receiver field.
        target = target_set(func_name, file_path)
        is_qualified = target.qualified
        scope = target.scope

        unattributed_call_sites: int | None = 0
        # RFC-0040: the name-only check did not run when the sibling methods of a
        # bare union could not be read.
        name_only_check: CheckOutcome | None = None
        name_only_inbound = 0
        possible_callers: list[dict[str, Any]] = []
        # RFC-0038：本次查询涉及的定义；经注解绑定到它们的边对本查询已解析。
        bound_targets: frozenset[tuple[str, int]] = frozenset()
        refusal = self._parse_fallback_refusal(cache, "callers", function=func_name)
        if refusal is not None:
            from ..utils.format_helper import apply_output_format_to_response

            return apply_output_format_to_response(refusal, output_format)
        # #2081：限定名一定走图。仅裸名选择 SQL 路径时需要预先复核构图标记。
        call_graph_built = (
            cache is not None
            and not is_qualified
            and self._cache_call_graph_built(cache)
        )
        use_sql = call_graph_built and cache.has_call_edges()
        if use_sql:
            callers, unattributed_call_sites = self._sql_native_callers(
                cache, func_name, file_path, include_activation
            )
            bound_targets = name_bound_targets(cache, func_name, file_path)
            data_source = "sql"
            has_any_call_edges = True  # SQL path only runs when edges exist
            # #1740：裸名与限定名必须经过同一道 NAME_ONLY 门。SQL 路径只列出已解析
            # 的边；接收者无法绑定的同名调用点只有调用图知道——不查它们，裸名查询会对
            # 限定名会判为 unknown 的方法给出 complete（dogfood r10：gson 7/40）。
            # 裸名对应多个定义时，并集使答案不比其中最不确定者更确定。
            graph = query_graph.get()[0]
            # 调用图绑定、但未落到 SQL 边上的确定调用方（如经混入类 MRO 绑定的实例调用）
            # 同样列出：裸名答案不得比限定名少列确定的调用方。
            callers = callers + label_graph_relations(
                graph,
                func_name,
                file_path,
                [
                    c
                    for c in _unlisted(graph.callers_of(func_name, file_path), callers)
                    # 模块作用域调用点已由 SQL 边列出或计入 unattributed，不再重复。
                    if not is_module_caller(str(c.get("name") or ""))
                ],
                inbound=True,
            )
            possible_callers = _unlisted(
                graph.possible_callers_of(func_name, file_path), callers
            )
            # #1759: several same-named definitions in the file — the union must
            # also cover each *method* among them; the bare lookup above resolves
            # to the module-level function only.
            siblings = _sibling_methods(graph, func_name, file_path)
            if siblings is None:
                name_only_check = NotChecked(NAME_ONLY_UNCHECKED_REASON)
            for method in siblings or ():
                callers = callers + label_graph_relations(
                    graph,
                    method,
                    file_path,
                    _unlisted(graph.callers_of(method, file_path), callers),
                    inbound=True,
                )
                possible_callers = possible_callers + _unlisted(
                    graph.possible_callers_of(method, file_path),
                    callers + possible_callers,
                )
            # 裸名会合并 SQL 与调用图的结果，两者的写入顺序都不能决定首页。
            callers.sort(key=caller_file_key)
            name_only_inbound = len(possible_callers)
        else:
            graph, data_source = query_graph.get()
            callers = graph.callers_of(func_name, file_path)
            bound_targets = graph_bound_targets(graph, func_name, file_path)
            # #1578：仅同名匹配、无法绑定到目标的入边——它们存在时不能宣称 complete。
            possible_callers = graph.possible_callers_of(func_name, file_path)
            # #2193：Java 限定名覆盖本类的同名重载组，有独立证据的同名匹配列为调用方。
            group_callers, possible_callers = overload_group_callers(
                graph, cache, func_name, file_path, possible_callers, self.project_root
            )
            name_only_inbound = len(possible_callers)
            callers = label_graph_relations(
                graph, func_name, file_path, callers, inbound=True
            )
            callers = merge_group_callers(callers, group_callers)
            # RFC-0040: the cache-built graph drops module-level edges without a
            # call line, so this path used to fix the count at 0 without looking.
            unattributed_call_sites = _view_fact(
                graph,
                "unattributed",
                (target.count_name, target.file_path),
                lambda: unattributed_sites(cache, target),
            )
            # #981 defense-in-depth: the built marker can be a false-negative
            # (e.g. cleared while the index actually holds 125K call edges).
            # Trust an actual edge probe in addition to the marker so a missing
            # symbol in a populated index is never mislabelled "index empty".
            # 限定名仅在未探测到边时才需要标记来区分已建空图与未建图。
            has_any_call_edges = call_graph_built or (
                cache is not None
                and (
                    cache.has_call_edges()
                    or (is_qualified and self._cache_call_graph_built(cache))
                )
            )

        # A graph that holds no CALLS edges at all cannot support an absence
        # claim: a zero read from it is indistinguishable from a graph that was
        # never populated.  This is the counterpart of `has_any_call_edges`
        # above, which trusts the marker; here the marker may be set over an
        # empty table, so the edge probe itself is the evidence.
        empty_evidence_base = cache is not None and not cache.has_call_edges()
        # dogfood 2026-10-14：答案必须声明它所依据的索引是否已落后于源码。
        inputs = relation_files(cache, func_name, callers + possible_callers)
        evidence, stale_files = relation_source_evidence(
            cache,
            self.project_root,
            inputs,
            absence=not callers,
            verify_content=True,
        )

        warnings_list: list[str] = []
        if _is_stale_resolution(callers, cache):
            warnings_list.append(_STALE_CACHE_WARNING)

        # Honest-truncation cap: record total before slicing so agents know
        # what was omitted (same pattern as dead_code_tool / hyphae_select_tool).
        total_callers = len(callers)
        # PR-3：守卫比对的是全部已列出的调用方，不只是截断后展示的那些。
        all_listed = list(callers)
        truncated = total_callers > listed_cap
        # dogfood 2026-11-09 P1-3：调用图路径只给出「调用方函数」（定义行），
        # 调用点坐标在边上。补齐 ``call_site_line``，让 agent 跳到的是调用行
        # 而不是 ``def``；``line`` 语义保持不变。
        # 优先用已构建调用图的边（零额外读，#1873：中断的读不能被吞掉）。
        callers = self._attach_call_site_lines(
            cache,
            callers,
            func_name,
            file_path,
            graph=locals().get("graph"),
        )
        # #1854：每个调用方带置信层级；order=confidence 在截断前把 proven 排在前面。
        # 只改呈现：总数、各项检查与完整性判定都在别处由同一份证据得出。
        callers = with_confidence(callers)
        if arguments.get("order", ORDER_INDEX) == ORDER_CONFIDENCE:
            callers = order_by_confidence(callers)
        callers = callers[:listed_cap]

        # 默认内联有上限的调用方源码；调用者可只请求坐标和元数据。
        next_step = None
        if include_bodies:
            body_reader = source_reader if use_sql else None
            next_step = self._inline_caller_bodies(cache, callers, body_reader)

        # RFC-0028 §1.1: declare the epistemic status of this list.  It is
        # assembled from resolved CALLS edges, so an unresolved inbound edge
        # makes it a lower bound rather than a census.  An unreadable count is
        # unknown, never complete — a failed read is not evidence of absence.
        # #1559：限定名 `Class.method` 的未解析入边按裸方法名计数——
        # `target.publish` 这类接收者未知的调用可能指向任何同名方法。
        count_name = target.count_name
        # #1706：计数由调用点得出，答复同时点名它们（按接近程度排序后截断）。
        scope_key = (count_name, file_path, bound_targets)
        unresolved_inbound, unresolved_list = _view_fact(
            graph,
            "inbound",
            scope_key,
            lambda: read_unresolved_inbound(
                cache, count_name, file_path, bound_targets
            ),
        )
        if unresolved_list is not None:
            # #1936：其他文件里的未解析同名调用（占位目标在调用方文件中）同样是入边。
            cross_file = cross_file_unresolved_sites(
                cache,
                count_name,
                file_path,
                listed=all_listed,
                known=unresolved_list,
                bound_targets=bound_targets,
            )
            if cross_file is None:
                unresolved_inbound, unresolved_list = None, None
            elif cross_file:
                unresolved_list = unresolved_list + cross_file
                unresolved_inbound = len(unresolved_list)
        if unresolved_list:
            unresolved_list = rank_sites(
                cache, unresolved_list, func_name, file_path, graph=graph
            )

        # RFC-0028 §1.2 scope guard.  A computed dispatch site is recorded under
        # its source text (`HANDLERS[name]`, `getattr(self, name)`), so it names
        # no symbol and the per-symbol count above cannot see it.  An unresolved
        # call inside a file that declares this symbol could target it, so the
        # claim is gated on the declaring files as well.  A symbol in a
        # fully-resolved file still answers complete.
        #
        # RFC-0028 §1.3: the sites are carried into the response, not just their
        # number.  A caller told only "3 unresolved calls sit in a file that
        # declares this symbol" has to re-read the file to act; a caller given the
        # sites and their mechanisms can go straight to them.
        #
        # #1759: the scope is the files declaring the *bare* method name, for the
        # qualified form too. Looking up `Class.method` found no declaring file, so
        # a qualified query skipped the guard entirely: `self.handlers[e](data)`
        # over `{e: getattr(self, "handle_" + e)}` reaches `Handler.handle_open`
        # without naming it, yet the qualified answer was `complete, 0` while the
        # bare one was (correctly) `unknown`.
        def declaring_evidence() -> tuple[
            list[dict[str, Any]] | None, list[dict[str, Any]] | None
        ]:
            unresolved, excluded = _declaring_site_pair(
                cache, count_name, file_path, graph
            )
            remaining = drop_bound_sites(unresolved, bound_targets)
            if self.project_root:
                return narrow_to_target(remaining, excluded, count_name)
            return remaining, excluded

        declaring_sites, excluded_sites = _view_fact(
            graph,
            "declaring",
            scope_key,
            declaring_evidence,
            # 后续筛选与 SCIP 只读已排除的行，合并时另建列表。
            # 未决行仍深拷贝，排除行仅在公开样本时深拷贝。
            copy_hit=lambda pair: (deepcopy(pair[0]), pair[1].copy()),
        )
        graph_bound_inbound: list[dict[str, Any]] = []
        if self.project_root:
            declaring_sites, excluded_sites = drop_external_producers(
                cache, self.project_root, declaring_sites, excluded_sites
            )
            # PR-1：调用被下标的项目类（`Cls[T](...)`）只构造实例，到达不了任意方法。
            declaring_sites, excluded_sites = drop_class_constructions(
                cache, self.project_root, declaring_sites, excluded_sites, count_name
            )
            # PR-3：调用图已确定绑定的 JS/TS 调用点——已列出调用方自己的边，或绑定到
            # 外围类自身方法、且源码证明到达不了目标的 `this.m()`——不是未解析的入口。
            bindings = graph_bindings(
                query_graph.get,
                cache,
                self.project_root,
                func_name if is_qualified else count_name,
                file_path,
                qualified=is_qualified,
                declaring=(
                    None
                    if is_qualified or cache is None
                    else _declaring_files(cache, count_name, file_path)
                ),
                listed=all_listed,
            )
            declaring_sites, excluded_sites, _moved = drop_graph_bound(
                bindings, declaring_sites, excluded_sites
            )
            if bindings is not None and unresolved_list is not None:
                unresolved_list, inbound_bound = bindings.partition(unresolved_list)
                if inbound_bound:
                    unresolved_inbound = len(unresolved_list or [])
                    graph_bound_inbound = inbound_bound
        unresolved_in_declaring_files = (
            None if declaring_sites is None else len(declaring_sites)
        )
        # #1672：同名入边的证据——调用点取自调用边的行号，按调用方范围归属。
        name_only_lines = (
            _view_fact(
                graph,
                "call_lines",
                (count_name,),
                lambda: call_edge_lines(cache, count_name),
                # 文件路径和行号集合均不可变，只需隔离外层字典。
                copy_hit=dict.copy,
            )
            if possible_callers and cache is not None
            else None
        )
        name_only_list = name_only_sites(possible_callers, name_only_lines)
        # #1706：截断前先把声明文件与导入了目标的文件排在前面。
        name_only_list = rank_sites(
            cache, name_only_list, func_name, file_path, graph=graph
        )
        # 可选的 SCIP 证据层（仅 TS/JS，需显式开启）：只为上面已列出的调用点分类。
        scip = (
            open_layer(
                self.project_root,
                file_path,
                func_name,
                qualified=is_qualified,
                graph=lambda: query_graph.get()[0],
            )
            if self.project_root
            else None
        )
        scip_inbound_excluded: list[dict[str, Any]] = []
        if scip is not None and scip.active:
            applied = scip.apply(
                query_graph.get()[0],
                declaring=declaring_sites,
                excluded=excluded_sites,
                unresolved=unresolved_list,
                possible=possible_callers,
                call_lines=name_only_lines,
                listed=all_listed,
                target_file=str(file_path).replace("\\", "/"),
            )
            declaring_sites, excluded_sites = applied.declaring, applied.excluded
            unresolved_in_declaring_files = (
                None if declaring_sites is None else len(declaring_sites)
            )
            if unresolved_list is not None:
                unresolved_list = applied.unresolved
                unresolved_inbound = len(unresolved_list or [])
            scip_inbound_excluded = applied.unresolved_excluded
            possible_callers = applied.possible
            name_only_inbound = len(possible_callers)
            name_only_list = rank_sites(
                cache,
                name_only_sites(possible_callers, name_only_lines),
                func_name,
                file_path,
                graph=graph,
            )
            scip_callers = with_confidence(applied.callers)
            all_listed = all_listed + scip_callers
            total_callers += len(scip_callers)
            truncated = total_callers > listed_cap
            callers = (callers + scip_callers)[:listed_cap]

        # #1632 / RFC-0040：每道调用边检查报告 Checked 或 NotChecked；complete 只能
        # 由 prove() 在全部必需检查都通过时构成——漏记的检查按未运行处理。
        ledger = _edge_ledger(
            scope,
            unresolved_inbound=unresolved_inbound,
            unresolved_in_declaring_files=unresolved_in_declaring_files,
            name_only_inbound=name_only_inbound,
            name_only_check=name_only_check,
            unattributed_call_sites=unattributed_call_sites,
            empty_evidence_base=None if cache is None else empty_evidence_base,
        )
        edges = prove_edges(ledger, total_callers)
        bindings_only = False
        # #2183：边层提前结束时，下面的缺席复核不会扫描新出现的引用。
        if (
            edges.completeness != "complete"
            and possible_callers
            and evidence.get("reason") == SCOPED_REASON
            and self.project_root
        ):
            additional = redirected_call_files(
                cache,
                self.project_root,
                func_name,
                file_path,
                checked_paths=set(inputs),
                conditional=bool(
                    arguments.get("if_none_match") or arguments.get("previous_entries")
                ),
            )
            if additional is None:
                evidence = {**evidence, "reason": UNKNOWN_REASON}
            elif additional.changed:
                evidence = {**evidence, "freshness": "stale", "reason": STALE_REASON}
                stale_files = additional.changed
            else:
                bindings_only = additional.bindings_only
        # #1593 / #1594：调用边通过后，还须通过新鲜度与非调用引用等复核门。
        absence = assess_completeness(
            cache,
            self.project_root,
            func_name,
            file_path,
            edges.completeness,
            total_callers,
            evidence,
        )
        # PR-4：目标自身定义上的登记型装饰器是已知的使用，列为 registration 条目；
        # 登记门的问题码不变，因此答案至多为 incomplete，从不为 complete。
        registrations = with_confidence(absence.registrations)
        callers = callers + registrations
        total_callers += len(registrations)
        review_ledger = ledger.record_all(absence.checks)
        if scip is not None:
            review_ledger = scip_check(
                scip,
                review_ledger,
                scope,
                callers=all_listed + registrations,
                open_lists=(
                    unresolved_list,
                    declaring_sites,
                    name_only_list,
                    absence.fields.get("non_call_reference_sites"),
                ),
                excluded=excluded_sites,
            )
        proof = prove(review_ledger, total_callers)
        completeness = proof.completeness
        reasons = list(proof.reasons)
        if absence.stale_files:
            # #1672：引用扫描在已与索引不一致的文件里命中——源码与索引不一致，
            # 不是非调用引用；与 0 调用方路径给出同一诊断与刷新步骤。
            evidence = {**evidence, "freshness": "stale", "reason": STALE_REASON}
            stale_files = list(absence.stale_files)

        defined = absence.fields.get("target_defined")
        if defined is None and cache is not None and not (callers or total_callers):
            # #1969：边层已经是 unknown 时，缺席复核不会再问符号在不在。
            from .callers_target import resolve_target

            defined = resolve_target(
                cache, self.project_root or "", func_name, file_path
            ).defined
        result = build_response(
            verdict=(
                "INFO"
                if callers or total_callers
                else (
                    "REVIEW"
                    # #1969 / #2015：符号已定义，但证据只剩未解析、仅同名或未归属的调用点。
                    # 这不是「符号不存在」。没有任何这类证据时仍是 NOT_FOUND。
                    if (
                        defined is True
                        and completeness != "complete"
                        and (
                            unattributed_call_sites
                            or unresolved_inbound
                            or name_only_inbound
                        )
                    )
                    else "NOT_FOUND"
                )
            ),
            warnings=warnings_list or None,
            data_source=data_source,
            function=func_name,
            caller_count=total_callers,
            callers_listed=len(callers),
            listed_cap=listed_cap,
            truncated=truncated,
            completeness=completeness,
            completeness_reason=reasons[0] if reasons else None,
            completeness_reasons=reasons,
            completeness_checks=proof.checks,
            **absence.fields,
            **(
                {"target_defined": defined}
                if defined is not None and "target_defined" not in absence.fields
                else {}
            ),
            unresolved_inbound=unresolved_inbound,
            **unresolved_inbound_fields(unresolved_list),
            unresolved_in_declaring_files=unresolved_in_declaring_files,
            **name_only_fields(name_only_inbound, name_only_list),
            callers=callers,
        )
        if declaring_sites is not None:
            # The evidence behind `unresolved_in_declaring_files`: which sites,
            # and what kind. Capped so the field stays bounded, with the total
            # kept beside it so a capped list is never mistaken for the whole set.
            result["unresolved_sites"] = declaring_sites[:_UNRESOLVED_SITES_CAP]
            result["unresolved_sites_total"] = len(declaring_sites)
            result["unresolved_sites_truncated"] = (
                len(declaring_sites) > _UNRESOLVED_SITES_CAP
            )
        else:
            result["unresolved_sites"] = None
            result["unresolved_sites_total"] = None
        if scip is not None:
            result["scip"] = scip.report()
        inbound_excluded = graph_bound_inbound + scip_inbound_excluded
        if inbound_excluded:
            # PR-3：不再计入 `unresolved_inbound` 的调用点及其理由，可复核。
            result["unresolved_inbound_excluded"] = inbound_excluded[
                :_UNRESOLVED_SITES_CAP
            ]
            result["unresolved_inbound_excluded_total"] = len(inbound_excluded)
        if excluded_sites is not None:
            # The negative space, auditable. `excluded_by_reason` is the summary a
            # caller reads to decide whether "not a census" is alarming; the list
            # is the detail behind it.
            result["excluded_sites"] = deepcopy(excluded_sites[:_UNRESOLVED_SITES_CAP])
            result["excluded_sites_total"] = len(excluded_sites)
            by_reason: dict[str, int] = {}
            for site in excluded_sites:
                reason = str(site.get("reason_code") or "unspecified")
                by_reason[reason] = by_reason.get(reason, 0) + 1
            result["excluded_by_reason"] = by_reason
        else:
            result["excluded_sites"] = None
            result["excluded_sites_total"] = None
            result["excluded_by_reason"] = None
        java_sites = (
            dispatch_sites(graph, cache, func_name, file_path, name_only_list)
            if name_only_list and is_qualified
            else []
        )
        if completeness == "unknown":
            # PR-4：列出的调用点是否就是阻止 complete 的全部证据。调用边层先判定时
            # 复核门没有运行，界限只在它们也补跑过之后才算穷尽。
            bound, bound_fields = open_sites(
                result,
                reasons,
                name_only_exact=name_only_lines_exact(
                    possible_callers, name_only_lines
                ),
                review=lambda: (
                    absence
                    if edges.completeness == "complete"
                    else assess_completeness(
                        cache,
                        self.project_root,
                        func_name,
                        file_path,
                        "complete",
                        0,
                        evidence,
                        dispatch_bound_only=bool(java_sites),
                    )
                ),
            )
            result.update(bound_fields)
            result[OPEN_SITES_FIELD] = restrict_open_sites(bound, scip)
        if unattributed_call_sites:
            # #638: module-level call sites have no enclosing function — they
            # are counted here instead of being emitted as un-navigable ghost
            # rows ({name: '', line: 0}).
            result["unattributed_call_sites"] = unattributed_call_sites
        if name_only_list and (callers or total_callers):
            # #1672：已列出调用方时同样点名同名入边，而不是通用的“Review callers”。
            name_step = name_only_step(func_name, name_only_list)
            next_step = f"{name_step} {next_step}" if next_step else name_step
        if completeness != "complete" and (callers or total_callers):
            # #1706：已列出调用方时同样点名主因的证据，而不是通用的“Review callers”。
            evidence_step = (
                reason_step(
                    reasons[0] if reasons else None,
                    func_name,
                    result,
                    unresolved_sites=unresolved_list,
                    declaring_sites=declaring_sites,
                    absence_hint=absence.hint,
                )
                or (
                    unlisted_step(func_name, scip)
                    if scip is not None and proof.primary == SCIP_UNLISTED_REASON
                    else None
                )
                or (
                    not_checked_hint(func_name, proof, listed=total_callers)
                    if proof.primary in _UNCHECKED_STEP_REASONS
                    else None
                )
            )
            if evidence_step:
                next_step = (
                    f"{evidence_step} {next_step}" if next_step else evidence_step
                )
        if truncated:
            trunc_note = (
                f"showing {len(callers)} of {total_callers} callers — raise limit, "
                "or qualify with ClassName.method to narrow "
                "(dynamic-dispatch names like 'execute' have huge fan-in)"
            )
            # Combine truncation note with any body-inlining deterrent.
            next_step = f"{trunc_note}. {next_step}" if next_step else trunc_note
        # #548 / #981: split the NOT_FOUND hint by whether the index actually
        # holds call edges.
        #   - truly empty (no edges)  → --full-index hint (build the graph).
        #   - populated (has edges)   → the symbol is just missing; port the
        #     navigate phrasing (check spelling / browse) instead of the
        #     misleading "index empty" message.
        if result.get("verdict") in {"NOT_FOUND", "REVIEW"} and not (
            callers or total_callers
        ):
            if not has_any_call_edges:
                index_hint = (
                    "Call-graph index is empty or has not been built yet. "
                    "Build it with MCP `index action=full` (CLI: "
                    "`tree-sitter-analyzer --full-index`), then retry."
                )
            elif completeness != "complete":
                # "Not in the index" may only describe a genuine absence.  Name
                # the reason the list is not a census instead (RFC-0028 §1.1,
                # §1.2).  A successfully-read 0 is not a failure to read, so the
                # branches test `is None` rather than truthiness.
                if absence.hint:
                    index_hint = absence.hint
                elif unresolved_inbound:
                    index_hint = (
                        f"No resolved caller for {func_name!r}, and "
                        f"{unresolved_inbound} call edge(s) into it are "
                        "unresolved, so it may still be called. Read those call "
                        "sites directly rather than treating this as absence."
                    )
                    # #1706：点名这些未解析的入边，而不只是给出数目。
                    index_hint += unresolved_sites_clause(unresolved_list)
                    if name_only_list:
                        # #1672：同一调用点常常既未解析又按同名匹配——点名它们。
                        index_hint += " " + name_only_step(func_name, name_only_list)
                elif unattributed_call_sites:
                    index_hint = (
                        f"{unattributed_call_sites} module-level call site(s) "
                        f"reach {func_name!r}. They have no enclosing function "
                        "and are counted rather than listed, so this is not an "
                        "empty result; read them directly."
                    )
                elif name_only_list:
                    index_hint = name_only_step(func_name, name_only_list)
                elif unresolved_in_declaring_files:
                    index_hint = (
                        f"{unresolved_in_declaring_files} unresolved call(s) sit "
                        f"in a file that declares {func_name!r} and could target "
                        f"it: {_describe_sites(declaring_sites)}. Read those "
                        "sites directly rather than treating this as absence."
                    )
                elif empty_evidence_base:
                    # #705: an index that was built over a project with no calls
                    # must not be told to --full-index again.  The user already
                    # indexed; the graph is simply empty.  What must not happen
                    # is a confident absence, so the hint disclaims rather than
                    # instructs.
                    index_hint = (
                        f"No resolved caller for {func_name!r}, and the call graph "
                        "holds no call edges at all. An empty graph cannot "
                        "distinguish 'nothing calls it' from 'never populated', "
                        "so do not treat this as absence."
                    )
                elif proof.primary == SCIP_UNLISTED_REASON and scip is not None:
                    index_hint = unlisted_step(func_name, scip) or not_checked_hint(
                        func_name, proof
                    )
                elif proof.primary == UNCHECKED_REASON:
                    index_hint = (
                        f"No resolved caller for {func_name!r} and its inbound "
                        "edges could not be read. Do not treat this as absence."
                    )
                else:
                    index_hint = not_checked_hint(func_name, proof)
            else:
                index_hint = not_in_index_hint(
                    func_name, evidence, indexed=_symbol_indexed(cache, func_name)
                )
            next_step = f"{index_hint} {next_step}" if next_step else index_hint
        open_step = open_sites_step(func_name, result)
        if open_step:
            next_step = f"{open_step} {next_step}" if next_step else open_step
        if bindings_only and evidence.get("reason") == SCOPED_REASON:
            previous_step = next_step
            next_step = (
                "Only previously bound calls were checked for redirects. "
                "New callers may be missing. Recheck with if_none_match "
                "(CLI --if-none-match) using answer_etag or refresh the index."
            )
            if previous_step:
                next_step += f" {previous_step}"
        if next_step:
            result["next_step"] = next_step

        # #546 seam 3 / #577 leftover: uniform agent_summary across all nav actions.
        verdict = result.get("verdict", "NOT_FOUND")
        if verdict in {"NOT_FOUND", "REVIEW"} and not (callers or total_callers):
            # A zero is a fact only when every inbound edge resolved *and* every
            # caller could be listed; otherwise the summary must not restate the
            # absence the verdict already implies (RFC-0028 §1.1, §1.2).
            if completeness == "complete":
                as_summary_line = f"callers: {func_name!r} has 0 caller(s)"
            elif unattributed_call_sites:
                as_summary_line = (
                    f"callers: {func_name!r} has 0 listed caller(s) but "
                    f"{unattributed_call_sites} module-level call site(s)"
                )
            else:
                as_summary_line = (
                    f"callers: {func_name!r} has 0 resolved caller(s); "
                    "this is not evidence of absence"
                )
            as_next_step = result.get("next_step") or (
                f"No callers found for '{func_name}'. "
                "Check spelling, or build the call graph with MCP "
                "`index action=full` (CLI: --full-index)."
            )
        else:
            as_summary_line = f"callers: {func_name!r} has {total_callers} caller(s)"
            if registrations:
                as_summary_line += f" ({len(registrations)} registration)"
            as_next_step = result.get("next_step") or (
                "Review callers above, run tests for affected paths, "
                "or use nav action=caller_tree for the full blast-radius."
            )
        result["agent_summary"] = {
            "summary_line": as_summary_line,
            "verdict": verdict,
            "next_step": as_next_step,
        }
        apply_source_evidence(result, evidence, stale_files)
        attach_dispatch(result, java_sites)
        # RFC-0044: certify only after freshness is known — a stale answer
        # never carries a proven certificate.
        certificate = absence_certificate(
            result,
            project_root=self.project_root or "",
            function_name=func_name,
            file_path=file_path,
        )
        if certificate is not None:
            result["absence"] = certificate
        result["expires_when"] = expires_when(result)
        # dogfood §12.1: same content -> same etag (cross-turn cache key).
        result["answer_etag"] = answer_etag(result)
        # §12.1 If-None-Match / §12.2 delta: a minimal payload only when it is
        # sound (fresh; for deltas also untruncated), else the full answer.
        shortcut = callers_unchanged_response(
            result, str(arguments.get("if_none_match") or "").strip(), func_name
        ) or callers_delta_response(
            result, arguments.get("previous_entries"), func_name
        )
        if shortcut is not None:
            from ..utils.format_helper import apply_output_format_to_response

            return apply_output_format_to_response(shortcut, output_format)

        # RFC-0027 L6.2: this route's cold/warm cliff (24.8 s -> 16 ms in the
        # L5 baseline) is the largest in the product, so a caller choosing
        # between nav actions must see which tier it is about to pay for.
        from ...cache.query_cost import cost_fields, query_cost
        from ..utils.format_helper import apply_output_format_to_response

        result.update(
            cost_fields(query_cost("nav", "callers", self.project_root, arguments))
        )

        return apply_output_format_to_response(result, output_format)

    def _inline_caller_bodies(
        self,
        cache: Any,
        callers: list[dict[str, Any]],
        source_reader: Any = None,
    ) -> str | None:
        """P2: attach a body to the top-N callers (in place). Returns deterrent.

        Best-effort: any failure leaves the bare-coordinate list intact and
        returns ``None`` (no deterrent).
        """
        if not callers or not self.project_root:
            return None
        try:
            from . import symbol_body_inline as sbi

            # cache may be None (graph-parse path with no index yet); the
            # helper only needs it for the end_line fallback, and records on
            # the graph path already carry end_line, so it degrades cleanly.
            enriched = sbi.inline_neighbor_bodies(
                self.project_root, cache, callers, source_reader=source_reader
            )
            if not any("body" in c for c in enriched):
                return None
            callers[:] = enriched
            return sbi.NEIGHBORS_DETERRENT
        except Exception as exc:  # best-effort enrichment
            logger.debug(f"Caller body inlining failed: {exc}")
            return None

    @staticmethod
    def _attach_call_site_lines(
        cache: Any,
        callers: list[dict[str, Any]],
        func_name: str,
        file_path: str | None,
        graph: Any = None,
    ) -> list[dict[str, Any]]:
        """给缺少 ``call_site_line`` 的调用方条目补上调用点行号。

        调用图路径的条目来自 ``FunctionRef``（只有调用方的定义行）；调用点是
        ``CallGraph.call_edges()`` 的第三元。优先用已构建的图（零额外读）。
        没有图时才退回一次索引查询；``ReadInterrupted`` 必须继续传播——被中断
        的读不是「没有行」（#1873）。
        """
        if not callers:
            return callers
        if all(
            "call_site_line" in entry for entry in callers if isinstance(entry, dict)
        ):
            return callers
        sites: dict[tuple[str, str, int], int] = {}
        edges = graph.call_edges() if graph is not None else ()
        owner, _, member = func_name.rpartition(".")
        for caller, callee, line in edges:
            # Java 限定名的类与方法分别存放。同一调用方可能还调用了别处的同名方法。
            if callee.name != func_name and not (
                owner
                and callee.name == member
                and callee.language == "java"
                and callee.receiver == owner
                and (not file_path or callee.file_path == file_path)
            ):
                continue
            # Codex P2：同文件同名方法（A.run / B.run）是不同调用方，
            # 定义行必须进入键，否则两者会共享同一个 call_site_line。
            sites.setdefault(
                (str(caller.file_path), str(caller.name), int(caller.start_line)),
                int(line),
            )
        if not sites and graph is None and cache is not None:
            from ...index_snapshot_query import ReadInterrupted

            try:
                rows = cache.query_callers(func_name, callee_file=file_path)
            except ReadInterrupted:
                raise
            except Exception:  # noqa: BLE001 — 补注失败不影响答案主体
                return callers
            for row in rows:
                name = str(row.get("caller_name") or "")
                line = int(row.get("callee_line") or 0)
                if name and line > 0:
                    sites.setdefault(
                        (
                            str(row.get("caller_file") or ""),
                            name,
                            int(row.get("caller_line") or 0),
                        ),
                        line,
                    )
        for entry in callers:
            if not isinstance(entry, dict) or "call_site_line" in entry:
                continue
            if is_module_caller(str(entry.get("name") or "")):
                # 模块级调用点的 ``line`` 本来就是调用行，不再重复标注。
                continue
            key = (
                str(entry.get("file") or ""),
                str(entry.get("name") or ""),
                int(entry.get("line") or 0),
            )
            site = sites.get(key)
            if site:
                entry["call_site_line"] = site
        return callers

    def _sql_native_callers(
        self,
        cache: Any,
        func_name: str,
        file_path: str | None,
        include_activation: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        """Use SQL-native callers query — O(k) instead of full graph build.

        Returns ``(callers, unattributed_call_sites)``.  Edges without an
        enclosing function (module-level call sites store
        ``caller_name='' / caller_line=0``) are listed under the ``<module>``
        pseudo-caller at their call line (#1622); only a site without a call
        line is counted instead, never emitted as a ghost row (#638).

        When ``include_activation`` is True, each entry gets an
        ``activation`` sub-dict carrying ``mod_count_30d`` and
        ``last_modified_at`` read from ``ast_symbol_activation``.
        """
        raw = cache.query_callers(func_name, callee_file=file_path)
        results: list[dict[str, Any]] = []
        unattributed = 0
        seen: set[str] = set()
        annotated_entries: dict[str, dict[str, Any]] = {}
        activation_map: dict[tuple[str, int], dict[str, Any]] = {}
        if include_activation:
            activation_map = self._fetch_activation_map(cache)
        for edge in raw:
            # #1622：模块作用域调用点列为 ``<module>`` 伪调用方；缺坐标的才计数。
            base: dict[str, Any] | None
            if edge.get("caller_name"):
                base = {
                    "name": edge["caller_name"],
                    "file": edge["caller_file"],
                    # ``line``/``end_line`` 描述调用方函数的定义范围（既有契约）。
                    "line": edge["caller_line"],
                }
                # dogfood 2026-11-09 P1-3：调用点坐标本来就在边上
                # （``callee_line``；``module_caller_entry`` 也用它当 ``line``），
                # 但命名调用方此前只输出定义行，agent 跳过去看到的是 ``def``。
                # 追加而不改变 ``line`` 语义，既有消费者零破坏。
                call_site_line = int(edge.get("callee_line") or 0)
                if call_site_line > 0:
                    base["call_site_line"] = call_site_line
            else:
                base = module_caller_entry(edge)
            if base is None:
                unattributed += 1
                continue
            if file_path and _unbound_receiver_call(edge):
                # #1669：限定到定义文件的查询只列出绑定到该文件的调用；同文件里
                # 接收者未知的 `self._entries.append()` 仅按名字匹配，留给未解析计数。
                continue
            key = f"{base['file']}:{base['name']}:{base['line']}"
            provenance = annotated_provenance(edge.get("receiver_binding"))
            if key in seen:
                if not provenance and key in annotated_entries:
                    # 同一调用方另有普通边：不再标注为仅经注解绑定。
                    for field_name in _PROVENANCE_FIELDS:
                        annotated_entries[key].pop(field_name, None)
                    del annotated_entries[key]
                continue
            seen.add(key)
            callee_resolved = edge.get("callee_resolved_file", "")
            caller_file_val = edge["caller_file"]
            resolution, resolved_file = classify_callee_resolution(
                func_name, callee_resolved, caller_file_val
            )
            entry: dict[str, Any] = {
                **base,
                "language": "",
                "callee_resolution": resolution,
                "callee_resolved_file": resolved_file,
                **provenance,
                # #1670：经改名导入（`from m import f as g; g()`）解析的调用点。
                **alias_provenance(edge.get("import_alias")),
            }
            if provenance:
                annotated_entries[key] = entry
            row_data = cache.lookup(
                os.path.join(cache.project_root, edge["caller_file"])
            )
            if row_data:
                entry["language"] = row_data.get("language", "")
            if include_activation:
                entry["activation"] = activation_map.get(
                    (edge["caller_file"], edge["caller_line"]),
                    {"mod_count_30d": 0, "last_modified_at": None},
                )
            results.append(entry)
        return results, unattributed


#: 批量回答期间共享的调用图（按任务隔离；单次 execute 时为一元素批量）。
_BATCH_GRAPH: contextvars.ContextVar["_QueryGraph | None"] = contextvars.ContextVar(
    "callers_batch_graph", default=None
)


class _QueryGraph:
    """#1774：一次 callers 查询内共用的调用图（及其数据来源标签）。

    裸名查询先用调用图判断是否唯一的方法定义（#1759），再在 SQL 路径上做并集
    （#1740），限定名改写后又走调用图路径；每处各取一次会在认证快照上构图两次。
    取图失败不记住：之后的取用照常重试并原样抛出，与各处单独取图时相同。
    """

    __slots__ = ("_factory", "_value")

    def __init__(self, factory: Callable[[], tuple[Any, str]]) -> None:
        self._factory = factory
        self._value: tuple[Any, str] | None = None

    def get(self) -> tuple[Any, str]:
        if self._value is None:
            self._value = self._factory()
        return self._value


def _unlisted(
    possible: list[dict[str, Any]], listed: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """#1740：去掉已作为确定调用方列出的同名候选（同文件、同名、同起始行）。"""
    seen = {
        (str(c.get("file") or "").replace("\\", "/"), c.get("name"), c.get("line"))
        for c in listed
    }
    return [
        c
        for c in possible
        if (str(c.get("file") or "").replace("\\", "/"), c.get("name"), c.get("line"))
        not in seen
    ]


def _edge_ledger(
    scope: Scope,
    *,
    unresolved_inbound: int | None,
    unresolved_in_declaring_files: int | None,
    name_only_inbound: int,
    name_only_check: CheckOutcome | None,
    unattributed_call_sites: int | None,
    empty_evidence_base: bool | None,
) -> Ledger:
    """RFC-0040：调用边层五道检查的结果（``None`` 计数即该检查未能运行）。"""
    return Ledger(scope).record_all(
        (
            (
                "unresolved_inbound",
                edge_outcome(
                    scope,
                    unresolved_inbound,
                    UNRESOLVED_INBOUND_REASON,
                    UNCHECKED_REASON,
                ),
            ),
            (
                "declaring_file",
                edge_outcome(
                    scope,
                    unresolved_in_declaring_files,
                    DECLARING_FILE_REASON,
                    UNCHECKED_REASON,
                ),
            ),
            (
                "name_only",
                name_only_check
                or edge_outcome(
                    scope,
                    name_only_inbound,
                    NAME_ONLY_REASON,
                    NAME_ONLY_UNCHECKED_REASON,
                ),
            ),
            (
                "unattributed",
                edge_outcome(
                    scope,
                    unattributed_call_sites,
                    UNATTRIBUTED_REASON,
                    UNATTRIBUTED_UNCHECKED_REASON,
                ),
            ),
            (
                "evidence_base",
                edge_outcome(
                    scope,
                    None if empty_evidence_base is None else int(empty_evidence_base),
                    EMPTY_EVIDENCE_REASON,
                    UNCHECKED_REASON,
                ),
            ),
        )
    )
