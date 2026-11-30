#!/usr/bin/env python3
"""
CodeGraph Overview MCP Tool — API surface analysis.

Provides project-wide call graph intelligence:
- Entry points: functions with zero callers (public API surface)
- Dead code: functions that nobody calls and that call nobody
- Hub functions: functions called by many others (high fan-in)
- Call depth distribution: how deep call chains go
- Module coupling: which files have the most cross-file calls

CodeGraph parity: equivalent to CodeGraph's code intelligence overview.
"""

from collections import Counter
from typing import Any, cast

from ...call_graph import CachedCallGraph, CallGraph, FunctionRef
from ...call_graph_binding import RefIdentity, ref_identity
from ...dead_code_analyzer import filter_value_referenced, is_entry_point
from ...utils import setup_logger
from ._validators import coerce_integer_argument
from .base_tool import BaseMCPTool
from .dead_code_answer import (
    NO_FUNCTIONS,
    CertCounts,
    mark_unknown,
    overview_dead_answer,
    scope_evidence,
)
from .dead_code_certify import (
    STATUS_CERTIFIED,
    Certification,
    certify,
    query_name,
    resolve_dead,
    uncertified_entry,
)
from .health_facade import (
    DEFAULT_HEALTH_SCAN_FILES,
    coerce_health_scan_budget,
    health_scan_stop_message,
)
from .index_bound_graph import index_bound_graph, reset_index_bound_graph

logger = setup_logger(__name__)

_HUB_CALLER_FILE_SAMPLE_LIMIT = 25


class CodeGraphOverviewTool(BaseMCPTool):
    """MCP Tool for project-wide call graph intelligence (CodeGraph parity)."""

    def __init__(self, project_root: str | None = None) -> None:
        self._call_graph: CallGraph | None = None
        super().__init__(project_root)

    def _on_project_root_changed(self, project_root: str | None) -> None:
        reset_index_bound_graph(self)

    def _try_get_cache(self) -> Any:
        try:
            from ...ast_cache import ASTCache

            if self.project_root is None:
                return None
            cache = ASTCache(self.project_root)
            stats = cache.get_stats()
            if stats.get("total_files", 0) > 0:
                return cache
            cache.close()
        except Exception:  # nosec B110
            pass
        return None

    def _get_call_graph(self) -> CallGraph:
        # #1611：调用图绑定索引身份，同一服务器内刷新索引后即重建。
        return index_bound_graph(self, self.project_root, self._build_call_graph)

    def _build_call_graph(self) -> CallGraph:
        if not self.project_root:
            raise ValueError("Project root not set. Call set_project_path first.")
        cache = self._try_get_cache()
        if cache is not None:
            return CachedCallGraph(self.project_root, cache=cache)
        return CallGraph(self.project_root)

    def get_call_graph(self) -> CallGraph:
        """Public alias for _get_call_graph() — use this instead of accessing _call_graph."""
        return self._get_call_graph()

    @property
    def call_graph_initialized(self) -> bool:
        """True if the call graph has been lazily initialized (i.e. cached)."""
        return self._call_graph is not None

    def get_tool_definition(self) -> dict[str, Any]:
        return {
            "name": "codegraph_overview",
            "description": (
                "Project-wide call graph intelligence (CodeGraph parity). "
                "Identifies entry points (public API), dead code, hub functions, "
                "call depth distribution, and module coupling. "
                "Without an index, max_files (default 500) stops the scan and "
                "sets truncated=true; that answer is not a complete overview. "
                "Raising max_files widens the scan and is not time-bounded."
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
                "max_entry_points": {
                    "type": "integer",
                    "description": "Max entry points to list (default: 30)",
                    "default": 30,
                },
                "max_hubs": {
                    "type": "integer",
                    "description": "Max hub functions to list (default: 20)",
                    "default": 20,
                },
                "max_dead": {
                    "type": "integer",
                    "description": "Max dead code candidates to list (default: 20)",
                    "default": 20,
                },
                "max_coupled_files": {
                    "type": "integer",
                    "description": "Max coupled files to list (default: 15)",
                    "default": 15,
                },
                "max_files": {
                    "type": "integer",
                    "description": (
                        "Max source files to scan when no AST index exists "
                        "(default: 500). A larger tree stops and sets "
                        "truncated=true. Raising it is not time-bounded."
                    ),
                    "default": DEFAULT_HEALTH_SCAN_FILES,
                },
                "output_format": {
                    "type": "string",
                    "enum": ["json"],
                    "description": "Output format: JSON",
                    "default": "json",
                },
            },
            "additionalProperties": False,
        }

    def validate_arguments(self, arguments: dict[str, Any]) -> bool:
        return True

    async def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.validate_arguments(arguments)

        # #2005：门面把未声明的上限以字符串传入，直接切片会抛 TypeError。
        try:
            max_entry_points = coerce_integer_argument(
                arguments, "max_entry_points", 30
            )
            max_hubs = coerce_integer_argument(arguments, "max_hubs", 20)
            max_dead = coerce_integer_argument(arguments, "max_dead", 20)
            max_coupled_files = coerce_integer_argument(
                arguments, "max_coupled_files", 15
            )
        except ValueError as exc:
            return {
                "success": False,
                "error": str(exc),
                "error_type": "validation",
                "verdict": "ERROR",
            }
        scan_budget = coerce_health_scan_budget(
            arguments.get("max_files", DEFAULT_HEALTH_SCAN_FILES)
        )
        output_format = arguments.get("output_format", "json")

        # #1994：预算变化时丢掉上次的部分图，避免提高上限仍返回旧截断。
        if getattr(self, "_bound_scan_budget", None) != scan_budget:
            reset_index_bound_graph(self)
            self._bound_scan_budget = scan_budget
        graph = self.get_call_graph()
        graph.build(max_files=scan_budget)
        truncated = bool(getattr(graph, "scan_truncated", False))
        files_checked = int(getattr(graph, "files_checked", 0))

        entry_points = _find_entry_points(graph, max_entry_points)
        hubs = _find_hub_functions(graph, max_hubs)
        # 截断后再认证会让 callers 无上限重扫整棵树。
        if truncated:
            dead_section = _partial_dead_section(graph, max_dead)
        else:
            dead_section = await _certified_dead_code(
                self.project_root, graph, max_dead
            )
        dead_code = dead_section["dead_code"]
        evidence = dead_section["dead_code_evidence"]
        depth_dist = _compute_depth_distribution(graph)
        coupling = _compute_module_coupling(graph, max_coupled_files)

        summary = graph.summary()

        # #1958：死代码段写明覆盖了多少；什么都分析不了或认证不了时为 unknown。
        scope = scope_evidence(
            Counter(func.file_path for func in graph.function_refs()),
            path=None,
            include_tests=False,
            indexed=isinstance(graph, CachedCallGraph),
        )
        counts = CertCounts(
            evidence["candidates"], evidence["certified"], evidence["unchecked"]
        )
        dead_status, dead_next_step, cause = overview_dead_answer(
            scope, counts, self.project_root or ".", STATUS_CERTIFIED
        )
        evidence.update(
            functions_analyzed=scope.functions_in_scope,
            files_analyzed=scope.files_in_scope,
            index_used=scope.indexed,
        )
        if cause is not None:
            evidence["insufficient_evidence_reason"] = cause

        # Pain #18 (dogfood pass 3): codegraph_overview emitted no verdict.
        # 有明显死代码时为 REVIEW（项目负债），空图原先是 NOT_FOUND
        # （#1958 在下方改成 INSUFFICIENT_EVIDENCE），其余为 INFO。
        # #1941：只统计认证过的条目。
        fn_count = summary.get("function_count", 0)
        dead_count = len(dead_code)
        if truncated:
            verdict = "INFO"
        elif fn_count == 0:
            verdict = "NOT_FOUND"
        elif dead_count > 10:
            verdict = "REVIEW"
        else:
            verdict = "INFO"

        # Codex P2: label capped counts with "+" so agents can tell a cap was hit.
        ep_count = len(entry_points)
        dead_suffix = "+" if dead_count >= max_dead or evidence["unchecked"] else ""
        ep_suffix = "+" if ep_count >= max_entry_points else ""
        if truncated:
            agent_summary_line = (
                f"codegraph_overview truncated=true files_checked={files_checked} "
                f"max_files={scan_budget} partial scan; not a complete overview"
            )
            next_step = health_scan_stop_message(
                files_checked, kind="overview", param="max_files"
            )
        else:
            agent_summary_line = (
                f"{fn_count} functions, {dead_count}{dead_suffix} certified dead code "
                f"entries ({evidence['not_certified']} candidates not certified) — "
                f"{ep_count}{ep_suffix} entry points, "
                f"max call depth {depth_dist.get('max_depth', 0)}"
            )
            next_step = (
                "dead_code lists only functions that --callers certifies as "
                "having no caller (complete, 0 callers, no outside supertype). "
                "possibly_dead lists the other candidates with the reason and "
                "open sites that block the claim; read those sites before "
                "deleting anything."
            )
        result: dict[str, Any] = {
            "success": True,
            "verdict": verdict,
            "summary_line": agent_summary_line,
            # Codex P2: agent_summary must be a dict so direct execute() callers
            # (CLI, tests) can read agent_summary["verdict"] without the MCP
            # server normalizer running first.
            "agent_summary": {
                "summary_line": agent_summary_line,
                "next_step": (
                    (f"{dead_next_step} " if cause is not None else "") + next_step
                ),
                "verdict": verdict,
            },
            "project_root": self.project_root,
            "truncated": truncated,
            "files_checked": files_checked,
            "summary": {
                "function_count": summary.get("function_count", 0),
                "call_edge_count": summary.get("call_edge_count", 0),
                "file_count": summary.get("file_count", 0),
                "entry_point_count": len(entry_points),
                "dead_code_count": len(dead_code),
                "max_call_depth": depth_dist.get("max_depth", 0),
            },
            "entry_points": entry_points,
            "hub_functions": hubs,
            "dead_code": dead_code,
            "dead_code_status": dead_status,
            "dead_code_next_step": dead_next_step,
            "possibly_dead": dead_section["possibly_dead"],
            "dead_code_evidence": evidence,
            "call_depth_distribution": depth_dist,
            "module_coupling": coupling,
        }
        if cause == NO_FUNCTIONS:
            # 没有函数时，整份概览都没有证据（#1958）。
            mark_unknown(result, cause, dead_next_step)
            result["agent_summary"]["verdict"] = result["verdict"]
            result["agent_summary"]["next_step"] = dead_next_step

        from ..utils.format_helper import apply_output_format_to_response

        # #2007：只在序列化边界限制默认体积，不改调用图统计。
        return apply_output_format_to_response(
            result,
            output_format,
            response_budget="overview",
            arguments=arguments,
        )


def _find_entry_points(graph: CallGraph, limit: int) -> list[dict[str, Any]]:
    """Functions with zero callers = public API surface."""
    entry_points = []
    for func in graph.function_refs():
        callers = graph.caller_refs_of(func)
        if not callers:
            entry_points.append(
                {
                    "name": func.name,
                    "file": func.file_path,
                    "line": func.start_line,
                    "language": func.language,
                    "callee_count": len(graph.callee_refs_of(func)),
                }
            )
    entry_points.sort(
        key=lambda x: (-cast(int, x["callee_count"]), cast(str, x["name"]))
    )
    return entry_points[:limit]


def _find_hub_functions(graph: CallGraph, limit: int) -> list[dict[str, Any]]:
    """Functions called by many others (high fan-in)."""
    candidates: list[tuple[int, str, Any]] = []
    for func in graph.function_refs():
        callers = graph.caller_refs_of(func)
        if len(callers) >= 3:
            candidates.append((len(callers), func.name, func))

    candidates.sort(key=lambda x: (-x[0], x[1]))
    hubs = []
    for caller_count, _name, func in candidates[:limit]:
        caller_files = sorted({c.file_path for c in graph.caller_refs_of(func)})
        hubs.append(
            {
                "name": func.name,
                "file": func.file_path,
                "line": func.start_line,
                "caller_count": caller_count,
                "caller_file_count": len(caller_files),
                "caller_files": caller_files[:_HUB_CALLER_FILE_SAMPLE_LIMIT],
                "caller_files_truncated": len(caller_files)
                > _HUB_CALLER_FILE_SAMPLE_LIMIT,
            }
        )
    return hubs


def _dead_code_candidates(graph: CallGraph) -> list[FunctionRef]:
    """Functions with zero callers AND zero callees: candidates, not yet dead.

    #1790：运行时隐式调用、或作为值使用（分发表、实参、装饰器）的孤立函数
    不是死代码，按 ``dead_code_analyzer`` 的同一规则剔除。#1941：测试函数与
    入口名同样由运行时调用。只有经 callers 证据认证的候选才是死代码
    （:func:`_certified_dead_code`）。
    """
    orphans = [
        func
        for func in graph.function_refs()
        if not graph.caller_refs_of(func)
        and not graph.callee_refs_of(func)
        and not is_entry_point(func)
    ]
    found = filter_value_referenced(graph, orphans)
    return sorted(found, key=lambda f: (f.file_path, f.name, f.start_line))


def _find_dead_code(graph: CallGraph, limit: int) -> list[dict[str, Any]]:
    """Uncertified orphan candidates (see :func:`_dead_code_candidates`)."""
    return [_entry(func) for func in _dead_code_candidates(graph)[:limit]]


def _entry(func: FunctionRef) -> dict[str, Any]:
    return {
        "name": func.name,
        "qualified_name": query_name(func),
        "file": func.file_path,
        "line": func.start_line,
        "language": func.language,
    }


def _partial_dead_section(graph: CallGraph, limit: int) -> dict[str, Any]:
    """文件预算截断后的死代码段：不调用 callers，避免再扫整棵树（#1994）。"""
    candidates = _dead_code_candidates(graph)
    possibly = []
    for func in candidates[:limit]:
        entry = _entry(func)
        entry["reasons"] = ["SCAN_TRUNCATED"]
        possibly.append(entry)
    return {
        "dead_code": [],
        "possibly_dead": possibly,
        "dead_code_evidence": {
            "candidates": len(candidates),
            "certified": 0,
            "not_certified": len(candidates),
            "unchecked": 0,
            "possibly_dead_truncated": len(candidates) > limit,
            "elapsed_seconds": 0.0,
        },
    }


async def _certified_dead_code(
    project_root: str | None, graph: CallGraph, limit: int
) -> dict[str, Any]:
    """#1941: the orphan candidates that ``nav action=callers`` certifies.

    Candidates are asked in listing order until ``limit`` are certified; the
    rest is counted as unchecked, never listed as dead.
    """
    candidates = _dead_code_candidates(graph)
    if not project_root or not candidates:
        cert = Certification(unchecked=list(candidates))
    else:
        cert = await certify(project_root, candidates, stop_after=limit)
    dead = resolve_dead(candidates, cert)
    certified = [_entry(func) for func in candidates if func in dead]
    not_certified = [
        uncertified_entry(func, cert, dead)
        for func in candidates
        if func in cert.verdicts and func not in dead
    ]
    return {
        "dead_code": certified[:limit],
        "possibly_dead": not_certified[:limit],
        "dead_code_evidence": {
            "candidates": len(candidates),
            "certified": len(certified),
            "not_certified": len(not_certified),
            "unchecked": len(cert.unchecked),
            "possibly_dead_truncated": len(not_certified) > limit,
            "elapsed_seconds": cert.elapsed_seconds,
        },
    }


def _compute_depth_distribution(graph: CallGraph) -> dict[str, Any]:
    """Compute a bounded call depth distribution across all functions.

    Large monorepos can contain hundreds of thousands of call edges. Keep this
    pass linear by memoizing per function reference and by capping at the
    public distribution bucket limit.
    """
    func_depths: dict[RefIdentity, int] = {}  # #1619：按身份，同名不覆盖
    memo: dict[Any, int] = {}
    visiting: set[Any] = set()
    depth_cap = 10
    capped = False

    def _chain_depth(func: Any) -> int:
        nonlocal capped
        if func in memo:
            return memo[func]
        if func in visiting:
            return 0

        visiting.add(func)
        max_child = 0
        for callee in graph.callee_refs_of(func):
            child_depth = 1 + _chain_depth(callee)
            if child_depth > max_child:
                max_child = child_depth
            if max_child >= depth_cap:
                max_child = depth_cap
                capped = True
                break
        visiting.remove(func)
        memo[func] = max_child
        return max_child

    for func in graph.function_refs():
        d = _chain_depth(func)
        func_depths[ref_identity(func)] = d

    if not func_depths:
        return {
            "max_depth": 0,
            "distribution": {},
            "avg_depth": 0.0,
            "depth_cap": depth_cap,
            "capped": False,
        }

    max_depth = max(func_depths.values())
    dist: dict[str, int] = {}
    for d in func_depths.values():
        level = min(d, 10)
        label = f"depth_{level}" if level < 10 else "depth_10+"
        dist[label] = dist.get(label, 0) + 1

    return {
        "max_depth": max_depth,
        "avg_depth": round(sum(func_depths.values()) / len(func_depths), 2),
        "distribution": dict(sorted(dist.items())),
        "depth_cap": depth_cap,
        "capped": capped,
    }


def _compute_module_coupling(graph: CallGraph, limit: int) -> list[dict[str, Any]]:
    """Files with the most cross-file calls (high coupling)."""
    file_coupling: dict[str, dict[str, int]] = {}
    for caller in graph.function_refs():
        caller_file = caller.file_path
        for callee in graph.callee_refs_of(caller):
            callee_file = callee.file_path
            if caller_file == callee_file:
                continue
            if caller_file not in file_coupling:
                file_coupling[caller_file] = {}
            file_coupling[caller_file][callee_file] = (
                file_coupling[caller_file].get(callee_file, 0) + 1
            )

    result = []
    for src, targets in file_coupling.items():
        total_calls = sum(targets.values())
        result.append(
            {
                "file": src,
                "outgoing_calls": total_calls,
                "target_files": len(targets),
                "top_targets": sorted(targets.items(), key=lambda x: -x[1])[:5],
            }
        )
    result.sort(key=lambda x: -cast(int, x["outgoing_calls"]))
    return result[:limit]
