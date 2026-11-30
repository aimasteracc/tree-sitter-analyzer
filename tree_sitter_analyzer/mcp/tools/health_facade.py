#!/usr/bin/env python3
"""``health`` facade — Wave B facade for the FacadeTool framework (P0 geode layer).

通过 action 参数提供 16 个健康检查动作，包括语句级不可达检查与中间件检测。
The ``uml`` / ``graph`` / ``similarity`` trio have been split into the
separate ``viz`` facade (see ``viz_facade.py``).

==========  ===========================================  ===================================================
action      inner / route                                engine / purpose
==========  ===========================================  ===================================================
project     ``project_health``  (ProjectHealthTool)      overall project code-quality grade
file        ``file_health``     (FileHealthTool)         per-file health metrics
scale       ``analyze_scale``   (AnalyzeScaleTool)       LOC / complexity / size metrics
patterns    ``code_patterns``   (CodePatternsTool)       anti-pattern detection by category
heatmap     ``codegraph_complexity_heatmap``             complexity ranked by file / function
imports     ``codegraph_import_graph``                   module import dependency graph
matrix      ``codegraph_dependency_matrix``              coupling matrix, coupling ranks
dead        ``codegraph_dead_code``                      unreferenced functions / imports / vars
routes      ``route_detector``  (RouteDetectorTool)      HTTP route discovery
overview    ``codegraph_overview``                       entry-points / hubs / dead summary
deps        ``analyze_dependencies`` (R5)                dependency analysis — mode sub-param:
                                                         summary|cycles|blast|file_deps
test_gap    ``codegraph_test_gap`` (CodeGraphTestGapTool) untested symbol discovery, complexity-ranked
self        ``self_health``     (SelfHealthTool)         RFC-0025 Layer 5 self-proprioception: per-route
                                                         p50/p95 latency by tier + analysis-cache hit rate + AST-index state
refactor_queue ``refactor_queue`` (RefactorQueueTool)     RFC-0027 §L8 top-N prioritized refactor queue
==========  ===========================================  ===================================================

R5 (PRD §3): ``deps`` maps to the single ``DependencyAnalysisTool`` whose
``mode`` param (``summary`` / ``cycles`` / ``blast`` / ``file_deps``) is
declared in the inner schema. The framework's arg-projection filter KEEPS
``mode`` because the inner declares it — no bespoke closure needed.

Annotation honesty: every action in this facade is read-only, so
``readOnlyHint=True`` is valid (unlike the ``edit`` / ``project`` facades
that span mutating actions).
"""

from __future__ import annotations

from typing import Any

from .facade_tool import FacadeTool

# #1994：无索引时 project / overview / dead 的默认扫描文件上限。
# elasticsearch 约 3 万文件的 health project 实测约 78s（约 2.6ms/文件）。
# 500 与 unreachable 的 max_files 默认相同；按该速率约 1s 量级，
# 即使单文件贵一个数量级也仍低于 60s 客户端超时。提高上限后扫描重新变长。
DEFAULT_HEALTH_SCAN_FILES = 500


def coerce_health_scan_budget(
    value: Any, *, default: int = DEFAULT_HEALTH_SCAN_FILES
) -> int:
    """把调用方给出的扫描上限收成非负整数；非法值用默认上限。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed < 0:
        return default
    return parsed


def health_scan_stop_message(files_checked: int, *, kind: str, param: str) -> str:
    """扫描因文件预算停止时的下一步，明确这不是完整结论（#1994）。"""
    wider = max(files_checked * 2, files_checked + 1)
    return (
        f"Scan stopped at {param}={files_checked}; files beyond it were not "
        f"checked. This is not a complete {kind}. "
        f"Re-run with {param}={wider} or build the index: "
        "index action=full / --full-index."
    )


# All health actions are read-only — a single honest ``readOnlyHint=True``
# is valid here (same rationale as the ``search`` facade).
# #2005：overview 的上限不在公共 schema 里时，模型会把它们发成字符串。
_HEALTH_INTEGER_CAPS: dict[str, dict[str, Any]] = {
    "max_entry_points": {
        "type": "integer",
        "description": "action=overview: max entry points (default 30).",
    },
    "max_hubs": {
        "type": "integer",
        "description": "action=overview: max hub functions (default 20).",
    },
    "max_dead": {
        "type": "integer",
        "description": "action=overview or action=dead: max dead-code rows.",
    },
    "max_coupled_files": {
        "type": "integer",
        "description": "action=overview: max coupled files (default 15).",
    },
}

_HEALTH_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_HEALTH_DESCRIPTION = (
    "Code-intelligence (codegraph-compatible) health and analysis facade. "
    "Covers codegraph_complexity_heatmap, codegraph_import_graph, "
    "codegraph_dependency_matrix, codegraph_dead_code, codegraph_overview, "
    "and project/file health metrics in one tool. "
    "Pick a capability via `action`:\n"
    "- action=project — overall project code-quality grade + per-file grade "
    "breakdown. Default scan_max_files=500 stops a larger tree "
    "(truncated; not a project grade). "
    "Params: min_grade, max_files, scan_max_files.\n"
    "- action=file — per-file health: complexity, duplication, style. "
    "Params: file_path (required), language.\n"
    "- action=scale — lines-of-code / complexity / size metrics. "
    "Params: file_path, file_paths, language, metrics_only, include_complexity, "
    "include_details, include_guidance.\n"
    "- action=patterns — anti-pattern detection by category and severity. "
    "Params: file_path (required), categories, severity_threshold.\n"
    "- action=heatmap — complexity heatmap ranked by file or function "
    "(codegraph_complexity_heatmap equivalent). "
    "Params: mode, file_path, function_name, language, directory, max_files.\n"
    "- action=imports — module import dependency graph (who imports whom, "
    "codegraph_import_graph equivalent). Params: mode, file_path, max_depth.\n"
    "- action=matrix — coupling matrix and top-k coupling ranks "
    "(codegraph_dependency_matrix equivalent). "
    "Params: mode, file_path, top_k, threshold.\n"
    "- action=dead — unreferenced functions / unused imports / unused variables "
    "(codegraph_dead_code equivalent). "
    "Default max_files=500 stops the scan "
    "(truncated; not a complete dead-code result). "
    "Params: mode, include_test_files, max_dead, max_imports, max_variables, "
    "max_files.\n"
    "- action=unreachable — statement-level unreachable code inside live functions. "
    "Params: mode (file|project), file_path, include_test_files, max_files.\n"
    "- action=middleware — framework middleware/interceptor chains. "
    "Params: mode (all|summary|lookup), url_prefix, framework.\n"
    "- action=routes — HTTP route discovery across framework conventions. "
    "Params: mode, url_pattern, file_path, framework.\n"
    "- action=overview — entry-points / hub files / dead-code summary "
    "(codegraph_overview equivalent). "
    "Default max_files=500 stops the scan "
    "(truncated; not a complete overview). "
    "Params: max_entry_points, max_hubs, max_dead, max_coupled_files, "
    "max_files.\n"
    "- action=deps — dependency analysis (R5 multi-mode). "
    "Params: mode (summary|cycles|blast|file_deps), file_path.\n"
    "  mode=summary: project-level dependency overview.\n"
    "  mode=cycles: detect circular dependencies.\n"
    "  mode=blast: blast-radius for a given file_path.\n"
    "  mode=file_deps: file-level dependency details.\n"
    "- action=test_gap — untested symbol discovery ranked by cyclomatic complexity. "
    "Params: mode (summary|gaps|file), file_path, language, max_files, max_gaps, "
    "include_covered, output_format.\n"
    "- action=self — self-proprioception (RFC-0025 Layer 5): per-(tool, action) "
    "p50/p95 latency split by tier (cold/warm/cached), exact invocation counts, "
    "the in-process analysis-cache hit rate, and the on-disk AST-index state "
    "(.ast-cache/index.db) for THIS process. No params. Unmeasured values "
    "are `null` with status NO_OBSERVATIONS — never a fabricated 0.0.\n"
    "- action=refactor_queue — top-N prioritized refactor queue (RFC-0027 §L8): "
    "files ranked by (1 - health/100) * log(1 + churn_30d) * (dead_ratio + 0.1), "
    "each row carrying grade, weakest dimension, 30-day churn, dead-symbol "
    "count and a concrete action (split / delete dead / extract). Returns "
    "CHURN_UNAVAILABLE rather than a queue of zeros when the AST index has no "
    "churn to read. Params: top_n.\n"
    "Project-wide defaults (overview, heatmap, dead, unreachable, test_gap) "
    "stay within 20480 bytes (truncated=true, omitted_sections names the cut); "
    "raise max_entry_points, max_hubs, max_dead, max_coupled_files, max_files, "
    "max_imports, max_variables, or max_gaps to keep a longer list, and a body "
    "over 20480 bytes then sets output_budget.exceeded.\n"
    "For UML diagrams, call/dependency graph visualizations, and similarity "
    "analysis, use the ``viz`` facade instead."
)


def build_health_facade(project_root: str | None = None) -> FacadeTool:
    """Construct the ``health`` facade wired to live inner tool instances.

    Imports are inlined to keep cold-start cost off the import path for callers
    that don't build the facade (matches the lazy-import convention in
    ``_tool_registry.py``).

    The ``uml`` / ``graph`` / ``similarity`` trio have been moved to the
    ``viz`` facade (``build_viz_facade``). This facade now has 11 actions.
    """
    from .analyze_scale_tool import AnalyzeScaleTool
    from .code_patterns_tool import CodePatternsTool
    from .codegraph_overview_tool import CodeGraphOverviewTool
    from .complexity_heatmap_tool import CodeGraphComplexityHeatmapTool
    from .dead_code_tool import CodeGraphDeadCodeTool
    from .dependency_analysis_tool import DependencyAnalysisTool
    from .dependency_matrix_tool import CodeGraphDependencyMatrixTool
    from .file_health_tool import FileHealthTool
    from .import_graph_tool import CodeGraphImportGraphTool
    from .middleware_detector_tool import MiddlewareDetectorTool
    from .project_health_tool import ProjectHealthTool
    from .refactor_queue_tool import RefactorQueueTool
    from .route_detector_tool import RouteDetectorTool
    from .self_health_tool import SelfHealthTool
    from .test_gap_tool import CodeGraphTestGapTool
    from .unreachable_code_tool import UnreachableCodeTool

    facade = FacadeTool(
        facade_name="health",
        action_map={
            # Core quality gates
            "project": ProjectHealthTool(project_root),
            "file": FileHealthTool(project_root),
            "scale": AnalyzeScaleTool(project_root),
            "patterns": CodePatternsTool(project_root),
            # Codegraph-backed structural analysis (all keep ``mode`` via R5)
            "heatmap": CodeGraphComplexityHeatmapTool(project_root),
            "imports": CodeGraphImportGraphTool(project_root),
            "matrix": CodeGraphDependencyMatrixTool(project_root),
            "dead": CodeGraphDeadCodeTool(project_root),
            "routes": RouteDetectorTool(project_root),
            "unreachable": UnreachableCodeTool(project_root),
            "middleware": MiddlewareDetectorTool(project_root),
            "overview": CodeGraphOverviewTool(project_root),
            # R5: deps — multi-mode, ``mode`` kept by projection filter automatically
            "deps": DependencyAnalysisTool(project_root),
            # RFC-0003 pre-requisite: wire orphaned test-gap tool into the facade
            "test_gap": CodeGraphTestGapTool(project_root),
            # RFC-0025 Layer 5: self-proprioception (latency p50/p95 by tier)
            "self": SelfHealthTool(project_root),
            # RFC-0027 §L8: the refactor-priority formula, now in code.
            # Read-only (three signal reads, zero writes) so the facade-wide
            # readOnlyHint=True above stays honest.
            "refactor_queue": RefactorQueueTool(project_root),
        },
        bespoke_map={},  # no F5 bespoke routes needed for health
        description=_HEALTH_DESCRIPTION,
        annotations=_HEALTH_ANNOTATIONS,
        project_root=project_root,
        extra_public_params=_HEALTH_INTEGER_CAPS,
    )
    return facade
