"""RED-first tests for issue #452: nested functions must get correct call edges.

Root cause: _extract_call_edges used dict-iteration + break to attribute calls
to the first function whose line range contained the call site.  For nested
defs the outer function always won (its range is wider and dict insertion order
is outer-first from the walk), so the inner function ended up with no edges.

Fix: pick the *innermost* (smallest line-range) containing function.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit._ast_cache_helpers import legacy_cache
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.cache.extraction import _extract_call_edges
from tree_sitter_analyzer.core.parser import Parser
from tree_sitter_analyzer.mcp.tools.callees_tool import CodeGraphCalleesTool
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse(source: str, language: str = "python"):
    result = Parser().parse_code(source, language)
    assert result.success and result.tree is not None, (
        f"parse failed: {result.error_message}"
    )
    return result.tree


def test_unsupported_language_does_not_invent_comments_or_branch_metadata():
    """PR #1352：真实 JSON 语法树没有本模块支持的注释和控制流，结果应明确为空及无条件。"""
    from tree_sitter_analyzer.function_extraction import (
        extract_branch_context,
        extract_comments_from_body,
    )

    root = _parse('{"value": 1}', "json").root_node
    assert extract_comments_from_body(root, "json") == []
    assert extract_branch_context(root, "json") == {
        "kind": "unconditional",
        "nesting_depth": 0,
        "condition_text": None,
    }


def test_branch_context_reaches_persisted_edges(tmp_path):
    # PR #1352：真实单文件索引必须保留提取器提供的分支上下文。
    source = tmp_path / "branch.py"
    source.write_text(
        "def run(flag):\n    if flag:\n        work()\n", encoding="utf-8"
    )
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_file(str(source))
        rows = (
            cache.get_conn()
            .execute(
                "SELECT metadata FROM edges WHERE kind='calls' AND callee_name='work'"
            )
            .fetchall()
        )
        assert [json.loads(row[0]).get("branch", {}).get("kind") for row in rows] == [
            "if_true"
        ]
    finally:
        cache.close()


def test_comments_follow_symbol_replacement_and_deletion(tmp_path):
    # PR #1352：真实索引关联最内层定义，替换和删除均不得留下旧注释。
    from tree_sitter_analyzer.cache.write import invalidate_file_rows

    source = tmp_path / "comments.py"
    source.write_text(
        "def outer():\n    # outer note\n    def inner():\n        # inner note\n        pass\n",
        encoding="utf-8",
    )
    cache = legacy_cache(str(tmp_path))
    try:
        cache.index_file(str(source))
        conn = cache.get_conn()
        query = (
            "SELECT s.name, c.line, c.text FROM ast_symbol_comments c "
            "JOIN ast_symbol_rows s ON s.id=c.symbol_id ORDER BY c.line"
        )
        assert [tuple(r) for r in conn.execute(query)] == [
            ("outer", 2, "outer note"),
            ("inner", 4, "inner note"),
        ]
        source.write_text(
            "def outer():\n    # replacement\n    pass\n", encoding="utf-8"
        )
        cache.index_file(str(source))
        assert [tuple(r) for r in conn.execute(query)] == [("outer", 2, "replacement")]
        invalidate_file_rows(conn, "comments.py", cache.fts5_available)
        assert (
            conn.execute("SELECT count(*) FROM ast_symbol_comments").fetchone()[0] == 0
        )
    finally:
        cache.close()


def test_worker_payload_persists_comments_without_reparsing_source(tmp_path):
    # PR #1352：直接运行 worker 函数，不启动进程池，验证主进程写入其注释证据。
    from tree_sitter_analyzer.cache.extraction import _worker_index_file
    from tree_sitter_analyzer.cache.indexer_io import insert_index_row

    source = tmp_path / "worker.py"
    source.write_text("def run():\n    # worker note\n    pass\n", encoding="utf-8")
    payload = _worker_index_file((str(source), str(tmp_path), "python"))
    cache = legacy_cache(str(tmp_path))
    try:
        conn = cache.get_conn()
        insert_index_row(
            cache, conn, payload, "2026-09-07", 0, include_activation=False
        )
        rows = conn.execute(
            "SELECT s.name,c.line,c.text FROM ast_symbol_comments c "
            "JOIN ast_symbol_rows s ON s.id=c.symbol_id"
        ).fetchall()
        assert [tuple(row) for row in rows] == [("run", 2, "worker note")]
    finally:
        cache.close()


# ---------------------------------------------------------------------------
# Unit: _extract_call_edges — innermost-function attribution
# ---------------------------------------------------------------------------


class TestNestedFunctionCallEdgeAttribution:
    """The call inside inner() must be attributed to inner, not outer."""

    _SOURCE = """\
def helper():
    return 1

def outer():
    def inner():
        helper()
"""

    def _edges(self) -> list[dict]:
        tree = _parse(self._SOURCE)
        return _extract_call_edges(tree, self._SOURCE, "python", {"symbols": []})

    def test_inner_is_caller_for_helper(self):
        """helper() call at line 6 lives inside inner() → caller must be inner."""
        edges = self._edges()
        helper_edges = [e for e in edges if e["callee_name"] == "helper"]
        assert len(helper_edges) == 1, (
            f"expected exactly 1 edge to helper, got {helper_edges}"
        )
        assert helper_edges[0]["caller_name"] == "inner", (
            f"expected caller=inner, got caller={helper_edges[0]['caller_name']!r}. "
            "The call was misattributed to the outer/enclosing function."
        )

    def test_outer_has_no_helper_edge(self):
        """outer() itself never calls helper() — only inner() does."""
        edges = self._edges()
        outer_helper = [
            e
            for e in edges
            if e["caller_name"] == "outer" and e["callee_name"] == "helper"
        ]
        assert len(outer_helper) == 0, (
            f"outer should have 0 edges to helper, got {outer_helper}"
        )


class TestDeeplyNestedCallEdgeAttribution:
    """Three levels of nesting: calls in innermost must reach innermost."""

    _SOURCE = """\
def helper():
    pass

def outer():
    def middle():
        def deep():
            helper()
"""

    def test_deep_is_caller(self):
        tree = _parse(self._SOURCE)
        edges = _extract_call_edges(tree, self._SOURCE, "python", {"symbols": []})
        helper_edges = [e for e in edges if e["callee_name"] == "helper"]
        assert len(helper_edges) == 1
        assert helper_edges[0]["caller_name"] == "deep", (
            f"expected caller=deep, got {helper_edges[0]['caller_name']!r}"
        )


class TestMultipleCallsInNested:
    """inner() calls two helpers; both edges should be attributed to inner."""

    _SOURCE = """\
def alpha():
    pass

def beta():
    pass

def outer():
    def inner():
        alpha()
        beta()
"""

    def test_both_callees_attributed_to_inner(self):
        tree = _parse(self._SOURCE)
        edges = _extract_call_edges(tree, self._SOURCE, "python", {"symbols": []})
        inner_callees = {e["callee_name"] for e in edges if e["caller_name"] == "inner"}
        assert "alpha" in inner_callees, (
            f"alpha not attributed to inner. All edges: {edges}"
        )
        assert "beta" in inner_callees, (
            f"beta not attributed to inner. All edges: {edges}"
        )


# ---------------------------------------------------------------------------
# Unit: same-line sibling calls — column-aware attribution (Codex P2 / #484)
# ---------------------------------------------------------------------------


class TestSameLineSiblingCallAttribution:
    """Compact brace-style code: a call that sits on the same line as a nested
    function definition but *after* its closing brace must be attributed to the
    outer enclosing function, not the inner one.

    JS example:
        function outer() {
          function inner() {} helper();
        }

    ``helper()`` is on line 2 (same as inner's start/end) but column 22 >
    inner's end column 21, so it is outside inner's body.  A line-only
    containment check would incorrectly attribute it to inner (the narrower
    span); column-aware check correctly attributes it to outer.
    """

    _JS_SOURCE = "function outer() {\n  function inner() {} helper();\n}\n"

    def _js_edges(self) -> list[dict]:
        result = Parser().parse_code(self._JS_SOURCE, "javascript")
        assert result.success and result.tree is not None, (
            f"JS parse failed: {result.error_message}"
        )
        return _extract_call_edges(
            result.tree, self._JS_SOURCE, "javascript", {"symbols": []}
        )

    def test_helper_attributed_to_outer_not_inner(self):
        """helper() is OUTSIDE inner's body column-wise → caller must be outer."""
        edges = self._js_edges()
        helper_edges = [e for e in edges if e["callee_name"] == "helper"]
        assert len(helper_edges) == 1, (
            f"expected exactly 1 edge to helper, got {helper_edges}"
        )
        assert helper_edges[0]["caller_name"] == "outer", (
            f"expected caller=outer (column-aware attribution), "
            f"got caller={helper_edges[0]['caller_name']!r}. "
            "helper() sits past inner's end column on the same line; "
            "line-only containment incorrectly steals it for inner."
        )

    def test_inner_has_no_helper_edge(self):
        """inner() has an empty body — it must not appear as caller of helper."""
        edges = self._js_edges()
        inner_helper = [
            e
            for e in edges
            if e["caller_name"] == "inner" and e["callee_name"] == "helper"
        ]
        assert len(inner_helper) == 0, (
            f"inner should have 0 edges to helper (empty body), got {inner_helper}"
        )


# ---------------------------------------------------------------------------
# Integration: ASTCache index + callees/callers tools
# ---------------------------------------------------------------------------


@pytest.fixture
def nested_indexed_project(tmp_path: Path) -> str:
    """Index a file containing outer() { def inner(): calls helper() }."""
    (tmp_path / "sample.py").write_text(
        "def helper():\n"
        "    return 1\n"
        "\n"
        "def outer():\n"
        "    def inner():\n"
        "        return helper()\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_project()
    finally:
        cache.close()
    return str(tmp_path)


class TestNestedFunctionCalleesTool:
    """nav action=callees on a nested function should return edges, not NOT_FOUND."""

    @pytest.mark.asyncio
    async def test_inner_callees_returns_info_verdict(
        self, nested_indexed_project: str
    ) -> None:
        """inner() calls helper() → verdict INFO, callee_count==1."""
        tool = CodeGraphCalleesTool(nested_indexed_project)
        result = await tool.execute({"function_name": "inner", "output_format": "json"})
        assert result.get("success") is True, f"tool errored: {result}"
        assert result.get("verdict") == "INFO", (
            f"Expected verdict=INFO (edges found) but got {result.get('verdict')!r}. "
            "Nested function call edges were not extracted — "
            "calls inside inner() were misattributed to outer()."
        )
        assert result.get("callee_count") == 1, (
            f"Expected callee_count=1, got {result.get('callee_count')}"
        )
        callees = result.get("callees", [])
        callee_names = [c.get("name") for c in callees]
        assert "helper" in callee_names, (
            f"Expected helper in callees but got {callee_names}"
        )

    @pytest.mark.asyncio
    async def test_inner_not_not_found(self, nested_indexed_project: str) -> None:
        """The NOT_FOUND-for-indexed-symbol contradiction must be gone.

        inner IS in the index (it's a named function def); callees must not
        return NOT_FOUND just because edges were previously misattributed.
        """
        tool = CodeGraphCalleesTool(nested_indexed_project)
        result = await tool.execute({"function_name": "inner", "output_format": "json"})
        assert result.get("verdict") != "NOT_FOUND", (
            "inner is indexed but callees returned NOT_FOUND — "
            "the indexed-symbol / no-edges contradiction is still present."
        )


class TestNestedFunctionCallersTool:
    """nav action=callers on helper should include inner as a caller."""

    @pytest.mark.asyncio
    async def test_helper_callers_includes_inner(
        self, nested_indexed_project: str
    ) -> None:
        """helper() is called by inner() → inner appears in callers of helper."""
        tool = CodeGraphCallersTool(nested_indexed_project)
        result = await tool.execute(
            {"function_name": "helper", "output_format": "json"}
        )
        assert result.get("success") is True, f"tool errored: {result}"
        callers = result.get("callers", [])
        caller_names = [c.get("name") for c in callers]
        assert "inner" in caller_names, (
            f"Expected inner in callers of helper, got {caller_names}. "
            "The inner nested function should appear as a caller once "
            "call-edge attribution is fixed."
        )
        # outer() does NOT directly call helper() — it defines inner() which does.
        assert "outer" not in caller_names, (
            f"outer should NOT be in callers of helper (outer only defines inner), "
            f"but got {caller_names}"
        )


def test_deeply_nested_generated_java_extracts_every_call() -> None:
    # #2075（#1993）：EsqlBaseLexer.java 的语法树深过递归上限，注释遍历
    # RecursionError，整份索引因此无法认证。600 层调用的树深 1207，超过默认递归上限。
    import sys

    depth = 600
    expr = "x"
    for _ in range(depth):
        expr = f"a({expr})"
    source = f"class T {{\n  void m() {{\n    {expr};\n  }}\n}}\n"
    tree = _parse(source, "java")
    stack = [(tree.root_node, 1)]
    max_depth = 0
    while stack:
        node, level = stack.pop()
        if level > max_depth:
            max_depth = level
        stack.extend((child, level + 1) for child in node.children)
    assert max_depth == 1207
    assert max_depth > sys.getrecursionlimit()
    edges = _extract_call_edges(tree, source, "java", {})
    assert len(edges) == 600
    assert {edge.get("callee_name") for edge in edges} == {"a"}
