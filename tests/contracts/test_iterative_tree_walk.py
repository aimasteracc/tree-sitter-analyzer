"""语法树和图遍历不得随输入深度递归。#2075"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from tree_sitter_analyzer.core.analysis_engine import AnalysisRequest
from tree_sitter_analyzer.plugins.manager import PluginManager

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = PROJECT_ROOT / "tree_sitter_analyzer"

# 调用深度有硬顶，或者根本不是沿树/图下降。每条一行理由。
_ALLOWLIST = {
    ("tree_sitter_analyzer/class_mro.py", "Hierarchy._linearize"): "C3 继承链硬顶 _MAX_CLASSES=64",
    ("tree_sitter_analyzer/class_hierarchy.py", "ClassHierarchy._build_tree"): "唯一调用传入 max_depth=15",
    ("tree_sitter_analyzer/ast_diff.py", "_extract_node_info"): "节点抽取深度硬顶 30",
    ("tree_sitter_analyzer/verification_plan.py", "compile_stages.low"): "pytest 目标对半切分，深度是个数的对数",
    ("tree_sitter_analyzer/registry/route_cache.py", "RouteCache._conn"): "连接代际过期时重开，不沿树下降",
    ("tree_sitter_analyzer/resident/parse_facts.py", "estimate_bytes"): "容器深度硬顶 8",
    ("tree_sitter_analyzer/cache/_symbol_syntax.py", "_c_declarator_name"): "声明符链硬顶 16",
    (
        "tree_sitter_analyzer/synapse_resolver/_javascript_object_exports.py",
        "ObjectExportResolver._default_member",
    ): "导入跳数硬顶 MAX_HOPS=4",
    ("tree_sitter_analyzer/synapse_resolver/_annotated.py", "resolve_class"): "再导出跳数硬顶 4",
    ("tree_sitter_analyzer/synapse_resolver/_annotated.py", "linearize"): "基类深度硬顶 6",
    (
        "tree_sitter_analyzer/synapse_resolver/_annotated.py",
        "_method_candidates",
    ): "基类深度硬顶 6",
    ("tree_sitter_analyzer/synapse_resolver/_java_typed.py", "resolve_type"): "只再解析点号前一段，多一次调用",
    ("tree_sitter_analyzer/synapse_resolver/_java_typed.py", "find_method"): "继承深度硬顶 8",
    (
        "tree_sitter_analyzer/synapse_resolver/_java_typed.py",
        "_declares_anywhere",
    ): "继承深度硬顶 8",
    ("tree_sitter_analyzer/mcp/tools/callers_supertypes.py", "_imported_class"): "再导出链硬顶 _CHAIN_MAX=32",
    ("tree_sitter_analyzer/mcp/tools/_call_tree.py", "build_call_tree._dfs"): "调用树深度硬顶 MAX_DEPTH_CAP=10",
    (
        "tree_sitter_analyzer/mcp/tools/codegraph_overview_tool.py",
        "_compute_depth_distribution._chain_depth",
    ): "调用链深度硬顶 10",
}


def _calls_itself(fn: ast.AST, *, is_method: bool) -> bool:
    name = fn.name  # type: ignore[attr-defined]

    def walk(node: ast.AST) -> bool:
        for child in ast.iter_child_nodes(node):
            if isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
            ):
                continue
            if isinstance(child, ast.Call):
                func = child.func
                if (
                    not is_method
                    and isinstance(func, ast.Name)
                    and func.id == name
                ):
                    return True
                if (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id in {"self", "cls"}
                    and func.attr == name
                ):
                    return True
            if walk(child):
                return True
        return False

    return walk(fn)


def _nested_functions(node: ast.AST) -> list[ast.AST]:
    found: list[ast.AST] = []

    def walk(current: ast.AST) -> None:
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.append(child)
                continue
            if isinstance(child, ast.ClassDef):
                continue
            walk(child)

    walk(node)
    return found


def _self_calls() -> dict[tuple[str, str], str]:
    found: dict[tuple[str, str], str] = {}

    def handle(path: str, fn: ast.AST, qual: str, *, is_method: bool) -> None:
        if _calls_itself(fn, is_method=is_method):
            found[(path, qual)] = fn.name  # type: ignore[attr-defined]
        for nested in _nested_functions(fn):
            handle(path, nested, f"{qual}.{nested.name}", is_method=False)  # type: ignore[attr-defined]

    for file_path in PACKAGE.rglob("*.py"):
        relative = file_path.relative_to(PROJECT_ROOT).as_posix()
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                handle(relative, node, node.name, is_method=False)
            elif isinstance(node, ast.ClassDef):
                _walk_class(relative, node, node.name, handle)
    return found


def _walk_class(path: str, cls: ast.ClassDef, qual: str, handle) -> None:
    for statement in cls.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            handle(path, statement, f"{qual}.{statement.name}", is_method=True)
        elif isinstance(statement, ast.ClassDef):
            _walk_class(path, statement, f"{qual}.{statement.name}", handle)
        else:
            for nested in _nested_functions(statement):
                handle(path, nested, f"{qual}.{nested.name}", is_method=False)


def test_tree_walks_do_not_call_themselves() -> None:
    # #2075：深语法树不能靠提高递归上限。自调用只留给有硬顶的情况。
    assert sys.getrecursionlimit() == 1000
    found = _self_calls()
    unexpected = sorted(set(found) - set(_ALLOWLIST))
    missing = sorted(set(_ALLOWLIST) - set(found))
    assert unexpected == []
    assert missing == []
    for key, reason in _ALLOWLIST.items():
        assert reason
        assert key in found


_DEPTH = 5000


def _nest(seed: str, wrapper: str, depth: int) -> str:
    expr = seed
    for _ in range(depth):
        expr = wrapper.replace("INNER", expr, 1)
    return expr


def _deep_sources() -> list[tuple[str, str, str, str]]:
    call = _nest("x", "a(INNER)", _DEPTH)
    return [
        ("java", ".java", f"class T {{\n  void m() {{\n    {call};\n  }}\n}}\n", "m"),
        ("python", ".py", f"def m():\n    {call}\n", "m"),
        ("javascript", ".js", f"function m() {{\n  {call};\n}}\n", "m"),
        ("typescript", ".ts", f"function m() {{\n  {call};\n}}\n", "m"),
        ("go", ".go", f"package p\nfunc m() {{\n  {call}\n}}\n", "m"),
        ("rust", ".rs", f"fn m() {{\n  {call};\n}}\n", "m"),
        ("c", ".c", f"void m(void) {{\n  {call};\n}}\n", "m"),
        ("cpp", ".cpp", f"void m() {{\n  {call};\n}}\n", "m"),
        ("kotlin", ".kt", f"fun m() {{\n  {call}\n}}\n", "m"),
        ("scala", ".scala", f"object O {{\n  def m() = {call}\n}}\n", "m"),
        ("ruby", ".rb", f"def m\n  {call}\nend\n", "m"),
        ("php", ".php", f"<?php\nfunction m() {{\n  {call};\n}}\n", "m"),
        ("csharp", ".cs", f"class T {{\n  void M() {{\n    {call};\n  }}\n}}\n", "M"),
        ("swift", ".swift", f"func m() {{\n  {call}\n}}\n", "m"),
        ("lua", ".lua", f"function m()\n  {call}\nend\n", "m"),
        ("bash", ".sh", f"m() {{\n  {call}\n}}\n", "m"),
        ("sql", ".sql", f"SELECT {_nest('1', '(SELECT INNER)', _DEPTH)};\n", ""),
        ("html", ".html", f"{_nest('x', '<div>INNER</div>', _DEPTH)}\n", "div"),
        ("css", ".css", f"{_nest('color: red;', 'div {{ INNER }}', _DEPTH)}\n", ""),
        ("json", ".json", f"{_nest('1', '[INNER]', _DEPTH)}\n", ""),
        ("yaml", ".yaml", f"{_nest('1', '[INNER]', _DEPTH)}\n", ""),
        (
            "markdown",
            ".md",
            # tree-sitter-markdown 大约 280 层列表、300 层单行引用会段错误。
            # 250 层列表的语法树深度是 503，已是这份语法能解析的最深安全样本。
            "\n".join(("  " * i) + "- item" for i in range(250)) + "\n",
            "Unordered List (1 items)",
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "suffix", "source", "expected_name"),
    _deep_sources(),
    ids=[row[0] for row in _deep_sources()],
)
async def test_plugin_analyzes_5000_deep_nesting(
    language: str, suffix: str, source: str, expected_name: str, tmp_path: Path
) -> None:
    # #2075：EsqlBaseLexer 的树深超过默认递归上限。这里用 5000 层，且不改递归上限。
    assert sys.getrecursionlimit() == 1000
    plugin = PluginManager().get_plugin(language)
    assert plugin is not None
    path = tmp_path / f"deep{suffix}"
    path.write_text(source, encoding="utf-8")
    result = await plugin.analyze_file(
        str(path), AnalysisRequest(file_path=str(path), language=language)
    )
    assert result.success is True
    assert result.language == language
    if expected_name:
        assert expected_name in {element.name for element in result.elements}


def test_unreachable_5000_nested_if_stays_under_recursion_limit(tmp_path: Path) -> None:
    # #2075：if、try 和块互相调用，自调用守卫看不到。5000 层 if 不能撞上递归上限。
    # Python 语法大约 63 层缩进就解析失败，所以用 Java 的 if (true) { ... }。
    from tree_sitter_analyzer.unreachable_code import analyze_file_unreachable

    assert sys.getrecursionlimit() == 1000
    body = "return;"
    for _ in range(_DEPTH):
        body = f"if (true) {{ {body} }}"
    source = f"class T {{ void m() {{ {body} }} }}\n"
    path = tmp_path / "DeepIf.java"
    path.write_text(source, encoding="utf-8")
    result = analyze_file_unreachable(str(path), language="java")
    assert result.errors == 0
    assert result.functions_analyzed == 1
    assert result.unreachable_blocks == []
