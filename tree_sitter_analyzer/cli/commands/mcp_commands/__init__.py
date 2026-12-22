#!/usr/bin/env python3
"""MCP-equivalent CLI command handlers.

This package is the authoritative namespace for all MCP-bridged CLI commands.
Importers should use:

    from tree_sitter_analyzer.cli.commands import mcp_commands
    from tree_sitter_analyzer.cli.commands.mcp_commands import handle_mcp_commands

Public API (unchanged from the former single-file module):
    handle_mcp_commands  — main entry point used by special_commands.py
    MCP_COMMAND_SPECS    — the full command registry
    _TOOL_CLASS_NAMES    — allowlist used by _get_tool_class / contract tests
    _build_error_envelope — envelope builder used by cli_envelope_contract tests
    _get_tool_class       — resolves a tool class by name; uses globals() so
                            monkeypatch.setattr(mcp_commands, "FooTool", ...) works
"""

from __future__ import annotations

import os
from collections.abc import Callable
from importlib import import_module
from typing import Any

from tree_sitter_analyzer.cli.commands.mcp_command_helpers import (
    McpCommandSpec,
    build_mcp_tool_args,
    find_selected_mcp_command,
    validate_mcp_command_args,
)

from . import _watch_hold
from ._helpers import _build_error_envelope, _classify_error_type, _run_tool
from ._specs import MCP_COMMAND_SPECS

# 同一份映射限定可选类并指向实现模块，避免白名单与实际绑定漂移。
_TOOL_MODULES = {
    "ASTCacheTool": "ast_cache_tool",
    "ASTDiffTool": "ast_diff_tool",
    "BuildProjectIndexTool": "build_project_index_tool",
    "ChangeImpactTool": "change_impact_tool",
    "ClassHierarchyTool": "class_hierarchy_tool",
    "ClassInspectTool": "class_inspect_tool",
    "CodeGraphASTPathTool": "ast_path_tool",
    "CodeGraphCallPathTool": "call_path_tool",
    "CodeGraphCallTool": "call_graph_tool",
    "CodeGraphCalleeTreeTool": "_call_tree_tool",
    "CodeGraphCalleesTool": "callees_tool",
    "CodeGraphCallerTreeTool": "_call_tree_tool",
    "CodeGraphCallersTool": "callers_tool",
    "CodeGraphComplexityHeatmapTool": "complexity_heatmap_tool",
    "CodeGraphContextTool": "codegraph_context_tool",
    "CodeGraphDeadCodeTool": "dead_code_tool",
    "CodeGraphDependencyMatrixTool": "dependency_matrix_tool",
    "CodeGraphExploreTool": "codegraph_explore_tool",
    "CodeGraphImpactTool": "codegraph_impact_tool",
    "CodeGraphImportGraphTool": "import_graph_tool",
    "CodeGraphKnowledgeGraphTool": "knowledge_graph_tool",
    "CodeGraphNavigateTool": "codegraph_navigate_tool",
    "CodeGraphOverviewTool": "codegraph_overview_tool",
    "CodeGraphPRReviewTool": "codegraph_pr_review_tool",
    "CodeGraphQueryTool": "codegraph_query_tool",
    "CodeGraphRefactorTool": "codegraph_refactor_tool",
    "CodeGraphSimilarityTool": "code_similarity_tool",
    "CodeGraphSitemapTool": "codegraph_sitemap_tool",
    "CodeGraphStatusTool": "codegraph_status_tool",
    "CodeGraphSymbolResolveTool": "symbol_resolve_tool",
    "CodeGraphSymbolSearchTool": "symbol_search_tool",
    "CodeGraphTestGapTool": "test_gap_tool",
    "CodeGraphUMLTool": "uml_tool",
    "CodeGraphVisualizeTool": "codegraph_visualize_tool",
    "CodeGraphXRefTool": "codegraph_xref_tool",
    "CodePatternsTool": "code_patterns_tool",
    "ConstraintCheckTool": "constraint_check_tool",
    "DecisionJournalTool": "decision_journal_tool",
    "DependencyAnalysisTool": "dependency_analysis_tool",
    "DocSyncTool": "doc_sync_tool",
    "FileHealthTool": "file_health_tool",
    "GetCodeOutlineTool": "get_code_outline_tool",
    "GetProjectSchemaTool": "pulse_tool",
    "MiddlewareDetectorTool": "middleware_detector_tool",
    "ModificationGuardTool": "modification_guard_tool",
    "ParserReadinessTool": "parser_readiness_tool",
    "ProjectHealthTool": "project_health_tool",
    "ProjectOverviewTool": "project_overview_tool",
    "PulseBatchTool": "pulse_tool",
    "PulseTool": "pulse_tool",
    "RefactoringSuggestionsTool": "refactoring_suggestions_tool",
    "RouteDetectorTool": "route_detector_tool",
    "SafeToEditTool": "safe_to_edit_tool",
    "SemanticClassifyTool": "semantic_classify_tool",
    "SemanticNeighborsTool": "semantic_tool",
    "SmartContextTool": "smart_context_tool",
    "SymbolLineageTool": "symbol_lineage_tool",
    "TextSearchTool": "text_search_tool",
    "TqlExecuteTool": "tql_tool",
    "TqlSchemaTool": "tql_tool",
    "TraceImpactTool": "trace_impact_tool",
    "UnreachableCodeTool": "unreachable_code_tool",
    "UqlTool": "uql_tool",
    "VerificationTool": "verification_tool",
}
_TOOL_CLASS_NAMES = frozenset(_TOOL_MODULES)


def __getattr__(name: str) -> Any:
    """保留模块属性导入方式，在首次访问时才加载工具类。"""
    module = _TOOL_MODULES.get(name)
    if module is None:
        raise AttributeError(name)
    tool = getattr(import_module(f"tree_sitter_analyzer.mcp.tools.{module}"), name)
    globals()[name] = tool
    return tool


def _get_tool_class(tool_attr: str) -> Callable[..., Any]:
    """先校验名称，再经模块属性解析，保留调用方替换的类。"""
    if tool_attr not in _TOOL_CLASS_NAMES:
        raise KeyError(f"Unknown MCP tool: {tool_attr}")
    if tool_attr in globals():
        return globals()[tool_attr]  # type: ignore[no-any-return]
    return __getattr__(tool_attr)  # type: ignore[no-any-return]


def handle_mcp_commands(
    args: Any,
    output_json_fn: Callable[[dict[str, Any]], None],
    output_error_fn: Callable[[str], None],
    output_format_fn: Callable[[], str],
) -> int | None:
    """Handle MCP-equivalent CLI commands. Returns exit code or None if not handled."""
    spec = find_selected_mcp_command(args, MCP_COMMAND_SPECS)
    if spec is None:
        return None

    if not validate_mcp_command_args(args, spec, output_error_fn):
        return 1

    output_format = output_format_fn()
    fail_on_verdict = getattr(args, "change_impact_fail_on_risk", None)
    # #1003: build_tool_args runs BEFORE _run_tool's try/except. Builders
    # 参数构造阶段可能读取文件、解析 JSON 或验证路径（例如
    # --partial-read），这里同样需要捕获异常，避免泄漏原始
    # Python traceback instead of a structured envelope. Wrap it so input
    # errors surface the same {success: False, verdict: "ERROR"} shape and a
    # non-zero exit code as runtime errors from execute().
    try:
        tool_args = build_mcp_tool_args(args, spec, output_format)
        if spec.flag_name in {"callers", "callees"}:
            from ....resident.navigation import query
            from ._helpers import _verdict_exit_code

            root = getattr(args, "project_root", None) or os.getcwd()
            result = query(root, spec.flag_name, dict(tool_args))
            if result is not None:
                output_json_fn(result)
                if not result.get("success", False):
                    return 1
                return (
                    _verdict_exit_code(result, fail_on_verdict)
                    if fail_on_verdict
                    else 0
                )
    except Exception as exc:  # noqa: BLE001 — any builder error → envelope
        return _emit_builder_error(
            spec, exc, output_format, output_json_fn, output_error_fn
        )
    # #1685：一次性 CLI 进程中的 watch_start 必须驻留并在退出前停止 watcher。
    holds_watcher = (
        spec.flag_name == "ast_cache" and tool_args.get("mode") == "watch_start"
    )
    return _run_tool(
        args,
        _get_tool_class(spec.tool_attr),
        tool_args,
        spec.label,
        output_json_fn,
        output_error_fn,
        output_format_fn,
        fail_on_verdict_worse_than=fail_on_verdict,
        after_run=_watch_hold.hold_cli_watcher if holds_watcher else None,
    )


def _emit_builder_error(
    spec: McpCommandSpec,
    exc: Exception,
    output_format: str,
    output_json_fn: Callable[[dict[str, Any]], None],
    output_error_fn: Callable[[str], None],
) -> int:
    """Emit a structured error envelope for a build_tool_args failure (#1003).

    Emits the canonical JSON error envelope on stdout. Always exit 1 — never
    a raw traceback.
    """
    if output_format == "json":
        envelope = _build_error_envelope(spec.flag_name, spec.label, exc)
        output_json_fn(envelope)
    else:
        output_error_fn(f"{spec.label}: {exc}")
    return 1


__all__ = [
    "McpCommandSpec",
    "MCP_COMMAND_SPECS",
    "_TOOL_CLASS_NAMES",
    "_build_error_envelope",
    "_classify_error_type",
    "_get_tool_class",
    "_run_tool",
    "handle_mcp_commands",
]
