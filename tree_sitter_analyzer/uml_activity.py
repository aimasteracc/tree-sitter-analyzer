#!/usr/bin/env python3
"""Activity diagram (control-flow graph) walker for P2-A of RFC-0015.

Builds a structural CFG from a single Python function body using tree-sitter.
One public entry point: build_activity_cfg(function_name, file_path, max_nodes).

Design decisions:
- Python only for this phase; the node-type map (_PY_CFG_NODE_TYPES) is language-
  keyed so other languages can register mappings later without touching the walker.
- Requires a disk read + one tree-sitter parse per call (AST bodies are NOT
  cache-resident). Cost: typically < 50ms for a single file.
- Empty/unparseable functions return verdict="NOT_FOUND" — never garbage nodes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class CFGNode:
    """A single node in the control-flow graph."""

    node_id: str
    label: str
    kind: (
        str  # "entry", "condition", "loop", "return", "raise", "try", "except", "exit"
    )


@dataclass
class CFGEdge:
    """A directed edge between two CFG nodes."""

    source_id: str
    target_id: str
    label: str = ""


@dataclass
class ActivityCFG:
    """Result of an activity-diagram walk."""

    nodes: list[CFGNode] = field(default_factory=list)
    edges: list[CFGEdge] = field(default_factory=list)
    truncated: bool = False
    error: str = ""


# ---------------------------------------------------------------------------
# Language-keyed node-type maps
# future languages register here: _CFG_NODE_TYPES["go"] = {...}
# ---------------------------------------------------------------------------

_CFG_NODE_TYPES: dict[str, set[str]] = {
    "python": {
        "if_statement",
        "for_statement",
        "while_statement",
        "try_statement",
        "return_statement",
        "raise_statement",
    },
}


def _node_text(node: Any, max_len: int = 40) -> str:
    """Decode a tree-sitter node's text, capped at max_len chars."""
    try:
        raw = node.text
        if raw is None:
            return ""
        text: str = raw.decode("utf-8", errors="replace").strip()
        if len(text) > max_len:
            text = text[:max_len] + "…"
        return text
    except Exception:
        return ""


def _condition_text(node: Any) -> str:
    """Extract condition text from an if/while/for node.

    For ``for_statement`` both sides of the ``in`` keyword are captured so the
    label reads ``item in items`` rather than just the left-hand binding.
    For ``if`` / ``while`` the first non-keyword, non-body child is returned.
    """
    if node.type == "for_statement":
        # Tree-sitter structure: for <left> in <right> : <body>
        parts_left: list[str] = []
        parts_right: list[str] = []
        seen_in = False
        for child in node.children:
            if child.type in ("for", ":", "block", "body"):
                continue
            if child.type == "in":
                seen_in = True
                continue
            text = _node_text(child, 40)
            if not text:
                continue
            if seen_in:
                parts_right.append(text)
            else:
                parts_left.append(text)
        left = " ".join(parts_left)
        right = " ".join(parts_right)
        if left and right:
            return f"{left} in {right}"
        return left or right or _node_text(node, 40)

    for child in node.children:
        if child.type not in (":", "body", "block", "else_clause", "elif_clause"):
            text = _node_text(child, 40)
            if text and text not in ("if", "elif", "while", "for", "in"):
                return text
    return _node_text(node, 40)


# ---------------------------------------------------------------------------
# Public entry point: _parse_file_for_activity
# (function name deliberately importable so tests can monkeypatch it)
# ---------------------------------------------------------------------------


def _parse_file_for_activity(
    file_path: str, language: str = "python"
) -> tuple[Any, bytes] | None:
    """Parse *file_path* with tree-sitter and return (tree_root, source_bytes).

    Returns None when the file does not exist, the language is unsupported,
    or the parser fails. ONE parse per call — callers MUST NOT call this in a
    loop for the same file (rule-11 invariant).
    """
    from .core.parser import Parser

    parser = Parser()
    result = parser.parse_file(file_path, language)
    if not result.success or result.tree is None:
        return None
    raw_source = result.source_code
    source_bytes: bytes = (
        raw_source.encode("utf-8", errors="replace")
        if isinstance(raw_source, str)
        else raw_source
    )
    return result.tree.root_node, source_bytes


def _find_function_node(root: Any, function_name: str) -> Any | None:
    """DFS preorder search for a function_definition node named *function_name*.

    Traversal is preorder (parent checked before children), so the first
    match encountered wins.  For bare names (e.g. ``"helper"``) this picks
    the outermost definition; for qualified names (e.g. ``"outer.inner"``)
    the call is delegated to :func:`_find_nested_function_node` which walks
    each scope component in sequence.

    Supports qualified lookup: ``"outer.inner"`` splits into ``["outer",
    "inner"]`` and searches for ``inner`` only inside the body of ``outer``.
    """
    if root is None or not function_name:
        return None
    func_kinds = {"function_definition", "async_function_definition"}
    for part in function_name.split("."):
        found = None
        stack = [root]
        while stack:
            current = stack.pop()
            if getattr(current, "type", None) in func_kinds:
                for child in current.children:
                    if child.type != "identifier":
                        continue
                    try:
                        name = child.text.decode("utf-8", errors="replace")
                    except Exception:
                        name = ""
                    if name == part:
                        found = current
                    break
            if found is not None:
                break
            for child in reversed(getattr(current, "children", ())):
                stack.append(child)
        if found is None:
            return None
        root = found
    return root


# ---------------------------------------------------------------------------
# CFG walker
# ---------------------------------------------------------------------------


# 遍历类在定义完节点类型之后再导入，避免两个模块互相在顶层加载。
from .uml_activity_walk import _CFGWalker  # noqa: E402

# ---------------------------------------------------------------------------
# Top-level function called by UMLExporter.activity_diagram
# ---------------------------------------------------------------------------


def build_activity_cfg(
    function_name: str,
    file_path: str,
    max_nodes: int = 50,
    language: str = "python",
) -> ActivityCFG:
    """Parse *file_path* and build a CFG for *function_name*.

    Cost: ONE disk read + ONE tree-sitter parse (rule-11 invariant).

    Returns ActivityCFG with error="" on success, or error="NOT_FOUND" /
    error="PARSE_FAILED" on failure — never raises.
    """
    if not Path(file_path).exists():
        return ActivityCFG(error="NOT_FOUND:file_missing")

    parse_result = _parse_file_for_activity(file_path, language)
    if parse_result is None:
        return ActivityCFG(error="PARSE_FAILED")

    root, _source = parse_result
    func_node = _find_function_node(root, function_name)
    if func_node is None:
        return ActivityCFG(error="NOT_FOUND:function_missing")

    walker = _CFGWalker(function_name, max_nodes)
    cfg = walker.build(func_node)

    # "Empty body" detection: only entry + exit nodes (no CFG-meaningful nodes).
    # An entry+exit pair with no condition/loop/return/raise/try/except nodes
    # means the function body was all pass/docstring/assignments with no
    # control-flow. Return NOT_FOUND so callers get a useful "stub" message.
    meaningful_kinds = {"condition", "loop", "return", "raise", "try", "except"}
    has_meaningful = any(n.kind in meaningful_kinds for n in cfg.nodes)
    if not has_meaningful and not cfg.truncated:
        return ActivityCFG(error="NOT_FOUND:empty_body")

    return cfg
