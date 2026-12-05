"""调用点的分支上下文：自顶向下携带状态的结果必须与逐点向上走的一致。

#2077 把按节点的递归改成显式栈之后，每个调用点仍然从父节点一路走到根去找最近的分支，
嵌套深时是“调用点数 × 深度”：600 层嵌套调用的生成文件要 73 万次 ``getattr``，本机 3.3 秒，
CI 的 macOS runner 上越过单测预算。现在状态随遍历自顶向下推出，每个节点只算一次；
:func:`extract_branch_context` 保留作对照实现，这里逐个调用点核对两者相同。
"""

from __future__ import annotations

import pytest

from tree_sitter_analyzer import function_extraction as fe
from tree_sitter_analyzer.core.parser import Parser

_PYTHON = (
    "def run(items):\n"
    "    for item in items:\n"
    "        if item:\n"
    "            while item:\n"
    "                return helper(other())\n"
    "        elif not item:\n"
    "            pass\n"
    "        else:\n"
    "            with open('x') as handle:\n"
    "                handle.read()\n"
    "    try:\n"
    "        risky()\n"
    "    except ValueError:\n"
    "        recover()\n"
    "    return plain()\n"
)

_SOURCES = {
    "python": _PYTHON,
    "java": (
        "class T {\n"
        "  void m(int n) {\n"
        "    for (int i = 0; i < n; i++) {\n"
        "      if (i > 1) {\n"
        "        try { use(make()); } catch (Exception e) { fallback(); }\n"
        "      }\n"
        "    }\n"
        "    while (n > 0) { n = step(n); }\n"
        "    plain();\n"
        "  }\n"
        "}\n"
    ),
    "javascript": (
        "function run(items) {\n"
        "  for (const item of items) {\n"
        "    if (item) {\n"
        "      if (items.length) { handle(load(item)); }\n"
        "    }\n"
        "  }\n"
        "  try { risky(); } catch (e) { recover(); }\n"
        "  return plain();\n"
        "}\n"
    ),
    "go": (
        "package main\n"
        "func run(n int) int {\n"
        "\tif n > 1 {\n"
        "\t\tfor i := 0; i < n; i++ {\n"
        "\t\t\tn = step(n)\n"
        "\t\t}\n"
        "\t}\n"
        "\treturn plain(n)\n"
        "}\n"
    ),
}


#: 每组源码里的（调用点数, 其中位于分支之内的个数）；数出来后钉住，源码或语法变了会在这里暴露。
_EXPECTED = {"go": (2, 1), "java": (6, 3), "javascript": (5, 2), "python": (7, 4)}


def _parse(source: str, language: str):
    result = Parser().parse_code(source, language)
    assert result.success and result.tree is not None, result.error_message
    return result.tree


@pytest.mark.parametrize("language", sorted(_SOURCES))
def test_top_down_state_matches_the_upward_walk(language: str) -> None:
    tree = _parse(_SOURCES[language], language)
    call_types = fe._CALL_NODE_TYPES[language]
    seen = nested = 0
    stack = [
        (tree.root_node, fe._branch_state_for((None, 0), tree.root_node, language))
    ]
    while stack:
        node, state = stack.pop()
        if node.type in call_types:
            seen += 1
            expected = fe.extract_branch_context(node, language)
            assert fe._branch_context(state) == expected, (
                language,
                node.start_point,
                node.type,
            )
            nested += expected["nesting_depth"] > 0
        for child in node.children:
            stack.append((child, fe._branch_state_for(state, child, language)))
    assert (seen, nested) == _EXPECTED[language]


def test_walk_tree_reports_branch_context_without_walking_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """构图不再逐调用点向上走；嵌套层数与原来逐点向上走的结果相同。"""

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("构图不应再对每个调用点向上走到根")

    monkeypatch.setattr(fe, "extract_branch_context", forbidden)
    tree = _parse(_PYTHON, "python")
    _, calls = fe.walk_tree(tree.root_node, _PYTHON, "python")
    by_line = {call["line"]: call["branch"] for call in calls}
    # while 里的两个调用：最近的是 while，上面还有 if 与 for。
    assert by_line[5] == {"kind": "loop", "condition_text": "item", "nesting_depth": 2}
    # with 语句头上的调用：with 本身就是最近的分支；它在 else 子句里，上面还有 if 与 for。
    assert by_line[9] == {"kind": "with", "condition_text": None, "nesting_depth": 2}
    # else 分支里 with 块内的调用：with 之上有 if 与 for。
    assert by_line[10] == {"kind": "with", "condition_text": None, "nesting_depth": 2}
    assert by_line[12]["kind"] == "try"
    assert by_line[14]["kind"] == "try"
    assert by_line[15] == {
        "kind": "unconditional",
        "condition_text": None,
        "nesting_depth": 0,
    }


def test_deeply_nested_calls_get_the_same_branch_context() -> None:
    """600 层嵌套调用：每个调用点的分支上下文都与对照实现相同。"""
    depth = 600
    expr = "x"
    for _ in range(depth):
        expr = f"a({expr})"
    source = f"class T {{\n  void m(int n) {{\n    if (n > 0) {{\n      {expr};\n    }}\n  }}\n}}\n"
    tree = _parse(source, "java")
    _, calls = fe.walk_tree(tree.root_node, source, "java")
    assert len(calls) == depth
    root = tree.root_node
    stack = [(root, fe._branch_state_for((None, 0), root, "java"))]
    checked = 0
    while stack:
        node, state = stack.pop()
        if node.type == "method_invocation":
            assert fe._branch_context(state) == fe.extract_branch_context(node, "java")
            assert fe._branch_context(state) == {
                "kind": "if_true",
                "condition_text": "(n > 0)",
                "nesting_depth": 0,
            }
            checked += 1
        for child in node.children:
            stack.append((child, fe._branch_state_for(state, child, "java")))
    assert checked == depth
