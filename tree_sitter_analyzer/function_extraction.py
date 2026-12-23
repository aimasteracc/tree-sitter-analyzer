"""Shared function-definition and call-site extraction helpers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from .java_receiver_hints import JavaReceiverHintScope
from .jsts_function_names import FUNCTION_VALUE_TYPES, function_value_name
from .kotlin_call_scope import KOTLIN_SCOPE_KEY, kotlin_call_scope
from .overload_stubs import OVERLOAD_KEY, is_overload_stub
from .python_own_receiver import mark_unbound_own_receiver
from .receiver_hints import (
    Hint,
    call_receiver_hint,
    class_attribute_hints,
    function_scope_hints,
)
from .receiver_module_hints import ModuleHints, module_call_hint, module_hints

_COMMENT_NODE_TYPES: dict[str, frozenset[str]] = {
    "python": frozenset(["comment"]),
    "javascript": frozenset(["comment", "block_comment"]),
    "typescript": frozenset(["comment", "block_comment"]),
    "java": frozenset(["line_comment", "block_comment"]),
    "go": frozenset(["comment"]),
    "c": frozenset(["comment"]),
    "cpp": frozenset(["comment"]),
    "rust": frozenset(["line_comment", "block_comment"]),
    "csharp": frozenset(["comment", "multiline_comment"]),
    "kotlin": frozenset(["multiline_comment", "line_comment"]),
    "ruby": frozenset(["comment"]),
    "php": frozenset(["comment", "shell_comment"]),
    "lua": frozenset(["comment", "long_comment"]),
    "swift": frozenset(["comment", "multiline_comment"]),
}

_BRANCH_NODE_TYPES: dict[str, dict[str, tuple[str, ...]]] = {
    "python": {
        "if_statement": ("if_true", "if_false"),
        "try_statement": ("try", "except", "finally"),
        "for_statement": ("loop",),
        "while_statement": ("loop",),
        "with_statement": ("with",),
    },
    "javascript": {
        "if_statement": ("if_true", "if_false"),
        "try_statement": ("try", "catch", "finally"),
        "for_statement": ("loop",),
        "while_statement": ("loop",),
    },
    "typescript": {
        "if_statement": ("if_true", "if_false"),
        "try_statement": ("try", "catch", "finally"),
        "for_statement": ("loop",),
        "while_statement": ("loop",),
    },
    "java": {
        "if_statement": ("if_true", "if_false"),
        "try_statement": ("try", "catch", "finally"),
        "enhanced_for_statement": ("loop",),
        "while_statement": ("loop",),
    },
    "go": {
        "if_statement": ("if_true", "if_false"),
        "for_statement": ("loop",),
    },
    "rust": {
        "if_expression": ("if_true", "if_false"),
        "loop_expression": ("loop",),
        "for_expression": ("loop",),
        "while_expression": ("loop",),
    },
    "c": {
        "if_statement": ("if_true", "if_false"),
        "for_statement": ("loop",),
        "while_statement": ("loop",),
        "try_statement": ("try",),
    },
    "cpp": {
        "if_statement": ("if_true", "if_false"),
        "for_statement": ("loop",),
        "while_statement": ("loop",),
        "try_statement": ("try", "catch"),
    },
    "csharp": {
        "if_statement": ("if_true", "if_false"),
        "try_statement": ("try", "catch", "finally"),
        "for_statement": ("loop",),
        "while_statement": ("loop",),
    },
    "kotlin": {
        "if_expression": ("if_true", "if_false"),
        "try_expression": ("try", "catch", "finally"),
        "for_statement": ("loop",),
        "while_statement": ("loop",),
    },
    "ruby": {
        "if": ("if_true",),
        "unless": ("if_false",),
        "while": ("loop",),
        "for": ("loop",),
        "begin": ("try",),
        "rescue": ("except",),
    },
    "php": {
        "if_statement": ("if_true", "if_false"),
        "try_statement": ("try", "catch", "finally"),
        "for_statement": ("loop",),
        "while_statement": ("loop",),
    },
    "lua": {
        "if_statement": ("if_true", "if_false"),
        "for_statement": ("loop",),
        "while_statement": ("loop",),
    },
    "swift": {
        "if_statement": ("if_true", "if_false"),
        "do_statement": ("try",),
        "catch_clause": ("except",),
        "for_in_statement": ("loop",),
        "while_statement": ("loop",),
    },
}

_CALL_NODE_TYPES = {
    "python": {"call"},
    "javascript": {"call_expression", "new_expression"},
    "typescript": {"call_expression", "new_expression"},
    "java": {"method_invocation", "class_body", "object_creation_expression"},
    "go": {"call_expression"},
    "c": {"call_expression"},
    "cpp": {"call_expression"},
    # RFC-0010 activation (node types verified empirically against each grammar).
    "rust": {"call_expression", "macro_invocation"},
    "csharp": {"invocation_expression", "object_creation_expression"},
    "kotlin": {"call_expression", "constructor_invocation"},
    "ruby": {"call"},
    "php": {
        "function_call_expression",
        "member_call_expression",
        "scoped_call_expression",
        "object_creation_expression",
    },
    "lua": {"function_call"},
    "swift": {"call_expression"},
}

_FUNC_DEF_TYPES = {
    "python": {"function_definition"},
    "javascript": {
        "function_declaration",
        "method_definition",
        "arrow_function",
        "function_expression",
    },
    "typescript": {
        "function_declaration",
        "method_definition",
        "arrow_function",
        "function_expression",
    },
    "java": {"method_declaration", "constructor_declaration"},
    "go": {"function_declaration", "method_declaration"},
    "c": {"function_definition"},
    "cpp": {"function_definition"},
    "rust": {"function_item"},
    "csharp": {"method_declaration", "constructor_declaration"},
    "kotlin": {"function_declaration"},
    "ruby": {"method", "singleton_method"},
    "php": {"function_definition", "method_declaration"},
    "lua": {"function_declaration"},
    # protocol stubs have no body + duplicate the impl name -> last-writer-wins
    # in file_funcs would steal caller attribution; keep only concrete defs.
    "swift": {"function_declaration"},
}

# Languages this module can extract function definitions and call sites
# for. Single source of truth for callers (e.g. CallGraph.build()) that
# need to know which files are worth walking — do NOT re-derive this list
# independently; a hardcoded copy is exactly what let call_graph.py's file
# scanner silently exclude rust/csharp/kotlin/ruby/php/swift/lua for
# months even after their dispatch entries above were added.
SUPPORTED_LANGUAGES = frozenset(_FUNC_DEF_TYPES) | frozenset(_CALL_NODE_TYPES)

# ---------------------------------------------------------------------------
# Per-language function-name extractors
# ---------------------------------------------------------------------------

_IDENT_TYPES_JS = ("identifier", "property_identifier")
_IDENT_TYPES_GO = ("identifier", "field_identifier")
_IDENT_TYPES_C = ("identifier", "field_identifier", "destructor_name")


def _func_name_identifier(node: Any) -> str | None:
    """Python / Java: first ``identifier`` child."""
    for child in node.children:
        if child.type == "identifier":
            return _node_text_value(child)
    return None


def _func_name_js(node: Any) -> str | None:
    """JavaScript / TypeScript: identifier or property_identifier child.

    #1762：方法名是字符串字面量（``"~validate"(data) {...}``）时取引号内的名字。
    只看 ``method_definition`` 的 ``name`` 字段：箭头函数的函数体可以是字符串。

    #1763：箭头函数 / 函数表达式按自身名字或所属常量声明命名
    （``const f = () => {}``）；匿名回调没有名字。
    """
    if node.type in FUNCTION_VALUE_TYPES:
        return function_value_name(node)
    if node.type == "method_definition":
        name_node = node.child_by_field_name("name")
        literal = _js_string_literal(name_node)
        if literal is not None:
            return literal
    for child in node.children:
        if child.type in _IDENT_TYPES_JS:
            return _node_text_value(child)
    return None


def _func_name_go(node: Any) -> str | None:
    """Go: prefer named field, fall back to identifier/field_identifier child."""
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return _node_text_value(name_node)
    for child in node.children:
        if child.type in _IDENT_TYPES_GO:
            return _node_text_value(child)
    return None


# 指针 / 引用返回值把 function_declarator 再包一层。名字在内层。
_C_DECLARATOR_NEST = (
    "pointer_declarator",
    "reference_declarator",
    "abstract_pointer_declarator",
    "parenthesized_declarator",
    "function_declarator",
)


def _declarator_name(declarator_node: Any) -> str | None:
    """函数声明符里的名字。指针返回值要穿过包装节点，用显式栈。"""
    frames = [(declarator_node, 0)]
    while frames:
        current, index = frames[-1]
        children = current.children
        if index >= len(children):
            frames.pop()
            continue
        frames[-1] = (current, index + 1)
        sub = children[index]
        if sub.type in ("identifier", "field_identifier", "destructor_name"):
            return _node_text_value(sub)
        if sub.type in _C_DECLARATOR_NEST:
            frames.append((sub, 0))
    return None


def _func_name_c(node: Any) -> str | None:
    """C / C++：名字在 function_declarator 里，指针返回值时再套一层。"""
    for child in node.children:
        if child.type in _IDENT_TYPES_C:
            return _node_text_value(child)
        if child.type in _C_DECLARATOR_NEST:
            result = _declarator_name(child)
            if result:
                return result
    return None


def _func_name_field(node: Any) -> str | None:
    """Rust / Kotlin / Ruby / C# / PHP: name lives in the ``name`` field."""
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return _node_text_value(name_node)
    # Fallback: first identifier-ish child (grammars vary).
    for child in node.children:
        if child.type in ("identifier", "simple_identifier", "name", "constant"):
            return _node_text_value(child)
    return None


_FUNC_NAME_DISPATCH: dict[str, Callable] = {
    "python": _func_name_identifier,
    "javascript": _func_name_js,
    "typescript": _func_name_js,
    "java": _func_name_identifier,
    "go": _func_name_go,
    "c": _func_name_c,
    "cpp": _func_name_c,
    # RFC-0010 activation: wire call-edge extraction for the resolver-ready langs.
    # All five expose the definition name in the ``name`` field.
    "rust": _func_name_field,
    "csharp": _func_name_field,
    "kotlin": _func_name_field,
    "ruby": _func_name_field,
    "php": _func_name_field,
    "swift": _func_name_field,
}

# ---------------------------------------------------------------------------
# Per-language call-info extractors
# ---------------------------------------------------------------------------


def _call_info_field(node: Any, source: str) -> dict[str, Any] | None:
    """从 ``function`` 字段取调用目标；``new Foo()`` 的目标在 ``constructor`` 字段。"""
    field_name = (
        "constructor" if getattr(node, "type", None) == "new_expression" else "function"
    )
    func_node = node.child_by_field_name(field_name)
    if func_node is None:
        return None
    if func_node.type == "subscript_expression":
        member = _literal_subscript_member(func_node, source)
        if member is not None:
            return member | {
                "line": node.start_point[0] + 1,
                "col": node.start_point[1],
            }
    return _call_from_text(_node_text(func_node, source), node)


def _js_string_literal(node: Any) -> str | None:
    """JS/TS 字符串字面量节点（``"x"`` / ``'x'``，无插值）的内容；其余为 None。"""
    if node is None or node.type != "string":
        return None
    text = _node_text_value(node)
    if text is None or len(text) < 2 or text[0] not in "'\"" or text[-1] != text[0]:
        return None
    inner = text[1:-1]
    return inner if inner and "\\" not in inner and text[0] not in inner else None


def _literal_subscript_member(func_node: Any, source: str) -> dict[str, Any] | None:
    """#1762：``obj["m"](...)`` 与 ``obj.m(...)`` 同义：接收者 ``obj``，被调名 ``m``。

    下标不是字符串字面量（``obj[name]()``）时返回 None：调用点保留原文，作为计算式
    分发由声明文件门计入（RFC-0028 §1.2，与 Python 的 ``getattr`` 相同）。
    """
    obj = func_node.child_by_field_name("object")
    member = _js_string_literal(func_node.child_by_field_name("index"))
    if obj is None or member is None:
        return None
    receiver = _node_text(obj, source)
    return {"name": member, "full_name": f"{receiver}.{member}", "receiver": receiver}


def _call_info_java(node: Any, source: str) -> dict[str, Any] | None:
    """Java method_invocation: method name from the ``name`` field, receiver
    from the ``object`` field.

    ``list.add("x")`` must extract ``name='add'`` with ``receiver='list'`` (so
    RFC-0008 stdlib/external method tiers can match the method name), NOT the
    receiver identifier ``list``. tree-sitter-java exposes the method as the
    ``name`` field and the receiver as the ``object`` field; a bare call
    ``verify(s)`` has no ``object`` field (receiver is ``None``).
    """
    if node.type == "method_invocation":
        name_node = node.child_by_field_name("name")
        if name_node is not None:
            name = _node_text(name_node, source)
            obj_node = node.child_by_field_name("object")
            receiver = _node_text(obj_node, source) if obj_node is not None else None
            full_name = f"{receiver}.{name}" if receiver else name
            return {
                "name": name,
                "full_name": full_name,
                # 换行的接收者可能在方法名之前。引用核对和跳转都使用方法名所在位置。
                "line": name_node.start_point[0] + 1,
                "col": name_node.start_point[1],
                "receiver": receiver,
            }
    for child in node.children:
        if child.type == "identifier":
            return _call_from_text(_node_text(child, source), node)
        if child.type in ("field_access", "method_reference"):
            return _call_from_text(_node_text(child, source), node)
    return None


def _call_info_c(node: Any, source: str) -> dict[str, Any] | None:
    """C / C++: prefer function field, fall back to first identifier child."""
    func_node = node.child_by_field_name("function")
    if func_node is not None:
        name = _node_text(func_node, source)
        return {
            "name": name,
            "full_name": name,
            "line": node.start_point[0] + 1,
            "col": node.start_point[1],
            "receiver": None,
        }
    for child in node.children:
        if child.type == "identifier":
            return _call_from_text(_node_text(child, source), node)
    return None


def _call_info_rust(node: Any, source: str) -> dict[str, Any] | None:
    """Rust: ``call_expression`` exposes the callee in the ``function`` field
    (an identifier like ``foo`` or a ``field_expression`` like ``x.to_string``);
    ``macro_invocation`` (``println!``, ``format!``) exposes it in the ``macro``
    field. Never cross-language binds — the resolver gates by language family.
    """
    if node.type == "macro_invocation":
        macro_node = node.child_by_field_name("macro")
        if macro_node is not None:
            name = _node_text(macro_node, source)
            return {
                "name": name,
                "full_name": name,
                "line": node.start_point[0] + 1,
                "col": node.start_point[1],
                "receiver": None,
            }
        return None
    func_node = node.child_by_field_name("function")
    if func_node is not None:
        return _call_from_text(_node_text(func_node, source), node)
    return None


def _call_info_kotlin(
    node: Any, source: str, *, swift: bool = False
) -> dict[str, Any] | None:
    """Kotlin: ``call_expression`` / ``constructor_invocation`` carry the callee
    (or constructed type) as the first child — an ``identifier`` (``foo()``), a
    ``navigation_expression`` (``x.foo()`` → ``x.foo``), or a ``user_type``
    (``Thing()``). Parse it into name + receiver."""
    if node.children:
        first = node.children[0]
        # Kotlin 的 f(x) { ... } 外层只包装尾随 lambda。内层与 lambda 体仍由遍历器处理。
        if (
            not swift
            and first.type == "call_expression"
            and node.children[-1].type == "annotated_lambda"
            and first.children[-1].type == "value_arguments"
        ):
            return None
        text = _node_text(first, source)
        # A generic ``user_type`` (``Result<Nothing>()``) carries type params the
        # callee name must not include — strip from the first ``<``.
        if (swift or first.type == "user_type") and "<" in text:
            text = text.split("<", 1)[0]
        return _call_from_text(text, node)
    return None


def _call_info_ruby(node: Any, source: str) -> dict[str, Any] | None:
    """Ruby ``call``: method name in the ``method`` field, optional ``receiver``
    field (``obj.foo`` → name=foo, receiver=obj; bare ``puts`` → receiver=None)."""
    method_node = node.child_by_field_name("method")
    if method_node is None:
        return None
    name = _node_text(method_node, source)
    recv_node = node.child_by_field_name("receiver")
    receiver = _node_text(recv_node, source) if recv_node is not None else None
    full_name = f"{receiver}.{name}" if receiver else name
    return {
        "name": name,
        "full_name": full_name,
        "line": node.start_point[0] + 1,
        "col": node.start_point[1],
        "receiver": receiver,
    }


def _call_info_php(node: Any, source: str) -> dict[str, Any] | None:
    """PHP: ``member_call_expression`` / ``scoped_call_expression`` expose the
    method in the ``name`` field (+ ``object`` receiver); plain
    ``function_call_expression`` exposes the callee in the ``function`` field."""
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        name = _node_text(name_node, source)
        # member_call uses the ``object`` field; scoped_call_expression
        # (``Class::method()``, ``parent::__construct()``) uses ``scope``. Without
        # it, ``Class::method`` collapses to bare ``method`` and the resolver
        # mis-binds it as a local free function (RFC-0008 receiver-vs-name class).
        obj_node = node.child_by_field_name("object")
        if obj_node is None:
            obj_node = node.child_by_field_name("scope")
        receiver = _node_text(obj_node, source) if obj_node is not None else None
        full_name = f"{receiver}.{name}" if receiver else name
        return {
            "name": name,
            "full_name": full_name,
            "line": node.start_point[0] + 1,
            "col": node.start_point[1],
            "receiver": receiver,
        }
    func_node = node.child_by_field_name("function")
    if func_node is not None:
        return _call_from_text(_node_text(func_node, source), node)
    return None


def _call_info_lua(node: Any, source: str) -> dict[str, Any] | None:
    """Lua ``function_call``: callee is in the ``name`` field."""
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return None
    return _call_from_text(_node_text(name_node, source), node)


_CALL_DISPATCH: dict[str, Callable] = {
    "python": _call_info_field,
    "javascript": _call_info_field,
    "typescript": _call_info_field,
    "go": _call_info_field,
    "java": _call_info_java,
    "c": _call_info_c,
    "cpp": _call_info_c,
    "rust": _call_info_rust,
    # C# invocation_expression exposes the callee in the ``function`` field
    # (identifier or member_access_expression) — same shape as _call_info_field.
    "csharp": _call_info_field,
    "kotlin": _call_info_kotlin,
    "ruby": _call_info_ruby,
    "php": _call_info_php,
    "lua": _call_info_lua,
    # Swift call_expression: callee is the first child (simple_identifier or
    # navigation_expression) — same shape as Kotlin.
    "swift": lambda node, source: _call_info_kotlin(node, source, swift=True),
}


def _func_name_lua(node: Any) -> str | None:
    """Lua ``function_declaration`` exposes the function name in ``name``."""
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return _node_text_value(name_node)
    return None


_FUNC_NAME_DISPATCH["lua"] = _func_name_lua

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def extract_comments_from_body(root_node: Any, language: str) -> list[dict[str, Any]]:
    """Walk ``root_node`` and collect comment nodes for the given language.

    Returns a list of ``{"line": int, "text": str, "kind": str}`` dicts where
    ``text`` has leading comment markers stripped and is capped at 80 chars.
    ``kind`` is ``"block"`` when the node type contains "block", else ``"inline"``.
    """
    comment_types = _COMMENT_NODE_TYPES.get(language, frozenset())
    if not comment_types:
        return []

    results: list[dict[str, Any]] = []
    # 生成的语法文件（#1993 的 EsqlBaseLexer）嵌套深过递归上限。用显式栈，
    # 注释节点仍不进入子节点，子节点从左到右，和原来的递归顺序一致。
    stack: list[Any] = [root_node]
    while stack:
        node = stack.pop()
        if node.type in comment_types:
            raw = _node_text_value(node)
            cleaned = raw.strip()
            for prefix in ("/**", "/*", "//", "#", "*", "///", "--"):
                if cleaned.startswith(prefix):
                    cleaned = cleaned[len(prefix) :].strip()
                    break
            cleaned = cleaned.rstrip("*/").strip()
            kind = "block" if "block" in node.type else "inline"
            results.append(
                {
                    "line": node.start_point[0] + 1,
                    "text": cleaned[:80],
                    "kind": kind,
                }
            )
            continue
        children = getattr(node, "children", None) or []
        if children:
            stack.extend(reversed(children))
    return results


#: (最近的分支节点信息, 其上方的分支层数)；``None`` 表示上面没有分支节点。
_BranchState = tuple[dict[str, Any] | None, int]


def _branch_state_for(
    parent_state: _BranchState, node: Any, language: str
) -> _BranchState:
    """从父节点的分支状态推出 ``node`` 自己的，与 :func:`extract_branch_context` 等价。

    原先每个调用点都从父节点一路走到根：嵌套深时是“调用点数 × 深度”。600 层嵌套调用的
    生成文件（#2075 的 EsqlBaseLexer 这种形状）要 73 万次 ``getattr``，本机 3.3 秒，
    CI 的 macOS runner 上越过单测预算。自顶向下携带状态后每个节点只算一次。
    """
    branch_types = _BRANCH_NODE_TYPES.get(language, {})
    node_type = getattr(node, "type", "")
    if not branch_types or node_type not in branch_types:
        return parent_state
    nearest, above = parent_state
    condition_node = (
        node.child_by_field_name("condition")
        if hasattr(node, "child_by_field_name")
        else None
    )
    condition_text: str | None = None
    if condition_node is not None:
        condition_text = _node_text_value(condition_node)[:80]
    return (
        {
            "kind": branch_types[node_type][0],
            "condition_text": condition_text,
            "nesting_depth": 0,
        },
        0 if nearest is None else 1 + above,
    )


def _branch_context(state: _BranchState) -> dict[str, Any]:
    """调用点的分支上下文：它所在位置之上最近的分支，以及再往上还有几层分支。"""
    nearest, above = state
    if nearest is None:
        return {"kind": "unconditional", "nesting_depth": 0, "condition_text": None}
    return {**nearest, "nesting_depth": above}


def extract_branch_context(call_node: Any, language: str) -> dict[str, Any]:
    """Walk up from ``call_node`` to find the nearest enclosing branch node.

    保留作对照实现：构图走的是自顶向下的 :func:`_branch_state_for`，
    :func:`test_function_extraction` 用本函数逐个调用点核对两者一致。

    Returns a dict suitable for embedding in edge metadata:
    ``{"kind": str, "condition_text": str|None, "nesting_depth": int}``.
    When no branch is found, ``kind`` is ``"unconditional"``.
    """
    branch_types = _BRANCH_NODE_TYPES.get(language, {})
    if not branch_types:
        return {"kind": "unconditional", "nesting_depth": 0, "condition_text": None}

    node = getattr(call_node, "parent", None)
    nesting_depth = 0
    first_match: dict[str, Any] | None = None

    while node is not None:
        node_type = getattr(node, "type", "")
        if node_type in branch_types:
            if first_match is None:
                kind = branch_types[node_type][0]
                condition_node = (
                    node.child_by_field_name("condition")
                    if hasattr(node, "child_by_field_name")
                    else None
                )
                condition_text: str | None = None
                if condition_node is not None:
                    condition_text = _node_text_value(condition_node)[:80]
                first_match = {
                    "kind": kind,
                    "condition_text": condition_text,
                    "nesting_depth": 0,
                }
            else:
                nesting_depth += 1
        node = getattr(node, "parent", None)

    if first_match is None:
        return {"kind": "unconditional", "nesting_depth": 0, "condition_text": None}

    first_match["nesting_depth"] = nesting_depth
    return first_match


def walk_tree(node: Any, source: str, language: str) -> tuple[list[dict], list[dict]]:
    """Walk an AST and return function definitions plus call sites."""
    definitions: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    fixture_types = _collect_fixture_types(node, source, language)
    hint_scope: _HintScope | None = None
    if language == "python":
        hint_scope = _ReceiverHintScope(
            attributes=class_attribute_hints(node), module=module_hints(node)
        )
    elif language == "java":
        # #1743：Java 的接收者声明类型（形参 / 局部 / 字段）。
        hint_scope = JavaReceiverHintScope.for_program(node)
    go_signatures = _go_file_result_types(node) if language == "go" else None
    _extract_recursive(
        node,
        source,
        language,
        definitions,
        calls,
        None,
        None,
        fixture_types,
        hint_scope,
        None,
        go_signatures,
    )
    return definitions, calls


class _HintScope(Protocol):
    """接收者线索作用域：Python（RFC-0038）与 Java（#1743）各有实现。"""

    def for_function(self, func_node: Any) -> _HintScope: ...

    def hint_for(
        self, receiver: str | None, enclosing_class: str | None
    ) -> dict[str, Any] | None: ...


@dataclass(frozen=True)
class _ReceiverHintScope:
    """RFC-0038: receiver hints visible to the calls of one Python function."""

    attributes: dict[str, dict[str, Hint]]
    module: ModuleHints | None = None
    function: dict[str, Hint] = field(default_factory=dict)
    #: Names bound by the enclosing function scopes: they shadow module names.
    shadowed: frozenset[str] = frozenset()

    def for_function(self, func_node: Any) -> _ReceiverHintScope:
        hints, bound, local_imports = function_scope_hints(func_node)
        module = self.module
        if module is not None and local_imports:
            # 函数内的 `import pkg.mod as alias` 同样是模块别名（RFC-0038）。
            module = ModuleHints(module.variables, {**module.imports, **local_imports})
        return _ReceiverHintScope(
            self.attributes,
            module,
            hints,
            (self.shadowed - set(local_imports)) | bound,
        )

    def hint_for(
        self, receiver: str | None, enclosing_class: str | None
    ) -> Hint | None:
        hint = call_receiver_hint(
            receiver, self.function, self.attributes, enclosing_class
        )
        if hint is None and receiver:
            hint = module_call_hint(receiver, self.module, self.shadowed)
        return hint


# Python tree-sitter right-hand-side node types that indicate a builtin
# container literal. Maps AST node type -> builtin type name.
_BUILTIN_LITERAL_NODE_TYPES: dict[str, str] = {
    "dictionary": "dict",
    "list": "list",
    "tuple": "tuple",
    "set_comprehension": "set",
    "list_comprehension": "list",
    "dictionary_comprehension": "dict",
    "generator_expression": "list",
}

# Lowercase builtin constructor names whose call expressions produce a known
# builtin type, e.g. ``dict()`` -> ``"dict"``.
_BUILTIN_CONSTRUCTOR_NAMES: frozenset[str] = frozenset(
    {"dict", "list", "set", "tuple", "str", "bytes", "bytearray", "frozenset"}
)


def _collect_local_var_types(
    func_node: Any, source: str, language: str
) -> dict[str, tuple[str, int]]:
    """RFC-0002: infer local variable types from assignments.

    Handles two patterns:
    1. ``var = ClassName(...)`` (uppercase) — project class receiver inference.
    2. ``var = builtin_literal_or_constructor`` — builtin receiver inference,
       enabling the builtin-receiver gate in ``_is_obvious_external``
       (issue #447 adversarial P1). Recognises ``{}``/``[]``/``()`` literals,
       comprehensions, and lowercase constructor calls ``dict()``/``list()``/…

    Returns ``{var: (class, assign_line)}``. The line makes typing
    flow-sensitive (P2, Codex): a call only takes the type if it appears AT or
    AFTER the binding line — ``pg.execute(); pg = ProjectGraph()`` must NOT type
    the pre-binding call. Static, Python only.
    """
    if language != "python":
        return {}
    types: dict[str, tuple[str, int]] = {}

    pending = [func_node]
    while pending:
        n = pending.pop()
        if getattr(n, "type", None) == "assignment":
            left = n.child_by_field_name("left")
            right = n.child_by_field_name("right")
            if left is not None and right is not None and left.type == "identifier":
                var = _node_text(left, source)
                line = n.start_point[0] + 1
                if right.type == "call":
                    fn = right.child_by_field_name("function")
                    if fn is not None and fn.type == "identifier":
                        cls = _node_text(fn, source)
                        if cls:
                            if cls[0].isupper():
                                # Project class: ``var = ClassName(...)``
                                types[var] = (cls, line)
                            elif cls in _BUILTIN_CONSTRUCTOR_NAMES:
                                # Builtin constructor: ``var = dict()`` / ``list()`` …
                                types[var] = (cls, line)
                elif right.type in _BUILTIN_LITERAL_NODE_TYPES:
                    # Builtin literal: ``var = {}`` / ``var = []`` / comprehension
                    types[var] = (_BUILTIN_LITERAL_NODE_TYPES[right.type], line)
        for child in reversed(getattr(n, "children", ())):
            pending.append(child)
    return types


def _bound_names(func_node: Any, source: str) -> set[str]:
    """#1699：函数（含其内层）中会重新绑定的名字：参数、赋值 / 增量赋值目标、
    for / with / except 目标、``nonlocal`` / ``global`` 声明。只会更保守。"""
    names = set(_func_param_names(func_node, source))
    target_fields = {
        "assignment": "left",
        "augmented_assignment": "left",
        "for_statement": "left",
        "for_in_clause": "left",
    }

    def _identifiers(n: Any) -> None:
        pending = [n]
        while pending:
            current = pending.pop()
            if current.type == "identifier":
                names.add(_node_text(current, source))
            for child in reversed(current.children):
                pending.append(child)

    pending = [func_node]
    while pending:
        n = pending.pop()
        field = target_fields.get(n.type)
        if field is not None:
            for target in filter(None, [n.child_by_field_name(field)]):
                _identifiers(target)
        elif n.type in ("as_pattern_target", "nonlocal_statement", "global_statement"):
            _identifiers(n)
        elif n.type in ("lambda_parameters", "parameters"):
            _identifiers(n)
        for child in reversed(n.children):
            pending.append(child)
    return names


def _func_param_names(func_node: Any, source: str) -> list[str]:
    """Parameter identifier names of a Python function def."""
    params = func_node.child_by_field_name("parameters")
    if params is None:
        return []
    names: list[str] = []
    for c in params.children:
        if c.type == "identifier":
            names.append(_node_text(c, source))
        elif c.type in (
            "typed_parameter",
            "default_parameter",
            "typed_default_parameter",
        ):
            for sub in c.children:
                if sub.type == "identifier":
                    names.append(_node_text(sub, source))
                    break
    return names


def _infer_return_class(func_node: Any, source: str) -> str | None:
    """Infer the class a Python function returns: ``return ClassName(...)`` or
    ``v = ClassName(...); return v``. Used for pytest-fixture return types."""
    local = _collect_local_var_types(func_node, source, "python")
    result: str | None = None

    pending = [func_node]
    while pending:
        n = pending.pop()
        if getattr(n, "type", None) == "return_statement":
            for c in n.children:
                if c.type == "call":
                    fn = c.child_by_field_name("function")
                    if fn is not None and fn.type == "identifier":
                        cls = _node_text(fn, source)
                        if cls and cls[0].isupper():
                            result = cls
                elif c.type == "identifier":
                    v = _node_text(c, source)
                    if v in local:
                        result = local[v][0]
        for child in reversed(getattr(n, "children", ())):
            pending.append(child)
    return result


def _collect_fixture_types(
    module_node: Any, source: str, language: str
) -> dict[str, str]:
    """RFC-0002: map function name → returned class, for pytest-fixture typing.

    A pytest test parameter is named after a fixture function; if that fixture
    returns ``ClassName(...)``, the test's parameter has that type. This is the
    dominant test pattern (``def tool(): return SomeTool()`` +
    ``def test(self, tool): tool.execute()`` → tool: SomeTool). Static,
    no runtime. Python only.
    """
    if language != "python":
        return {}
    types: dict[str, str] = {}

    pending = [module_node]
    while pending:
        n = pending.pop()
        # P2 (Codex): only treat ACTUAL pytest fixtures as fixtures — a
        # decorated_definition whose decorator mentions 'fixture'. A plain
        # ``def client(): return HttpClient()`` is NOT a fixture, so a normal
        # parameter named ``client`` must not be typed.
        if getattr(n, "type", None) == "decorated_definition":
            deco_text = ""
            inner = None
            for c in n.children:
                if c.type == "decorator":
                    deco_text += _node_text(c, source)
                elif c.type == "function_definition":
                    inner = c
            if inner is not None and "fixture" in deco_text:
                fname = get_func_name(inner, "python")
                rcls = _infer_return_class(inner, source)
                if fname and rcls:
                    types[fname] = rcls
        for child in reversed(getattr(n, "children", ())):
            pending.append(child)
    return types


def _extract_recursive(
    node: Any,
    source: str,
    language: str,
    definitions: list[dict[str, Any]],
    calls: list[dict[str, Any]],
    enclosing_class: str | None,
    local_types: dict[str, tuple[str, int]] | None,
    fixture_types: dict[str, str] | None = None,
    hint_scope: _HintScope | None = None,
    receiver_cutoff: dict[str, int] | None = None,
    go_signatures: dict[str, list[str]] | None = None,
    go_factory: dict[str, list[_GoFactoryBinding]] | None = None,
) -> None:
    # 同一份深树（生成的 lexer）在按节点递归时也会溢出。显式栈保持
    # 先序、从左到右，函数体使用当时算出的局部类型。
    branch_state = _branch_state_for((None, 0), node, language)
    stack: list[tuple[Any, ...]] = [
        (
            node,
            enclosing_class,
            local_types,
            hint_scope,
            receiver_cutoff,
            go_factory,
            branch_state,
        )
    ]
    while stack:
        (
            node,
            enclosing_class,
            local_types,
            hint_scope,
            receiver_cutoff,
            go_factory,
            branch_state,
        ) = stack.pop()
        _extract_one(
            node,
            source,
            language,
            definitions,
            calls,
            enclosing_class,
            local_types,
            fixture_types,
            hint_scope,
            receiver_cutoff,
            go_signatures,
            go_factory,
            branch_state,
            stack,
        )


def _extract_one(
    node: Any,
    source: str,
    language: str,
    definitions: list[dict[str, Any]],
    calls: list[dict[str, Any]],
    enclosing_class: str | None,
    local_types: dict[str, tuple[str, int]] | None,
    fixture_types: dict[str, str] | None,
    hint_scope: _HintScope | None,
    receiver_cutoff: dict[str, int] | None,
    go_signatures: dict[str, list[str]] | None,
    go_factory: dict[str, list[_GoFactoryBinding]] | None,
    branch_state: _BranchState,
    stack: list[Any],
) -> None:
    if not hasattr(node, "type"):
        return

    node_type = node.type
    if node_type in _FUNC_DEF_TYPES.get(language, set()):
        func_name = get_func_name(node, language)
        if func_name:
            parent_class = enclosing_class
            if language == "python":
                parent_class = find_parent_class_python(node) or enclosing_class
            elif language == "java":
                parent_class = find_parent_class_java(node) or enclosing_class
            elif language == "go" and node.type == "method_declaration":
                parent_class = find_receiver_type_go(node) or enclosing_class

            definitions.append(
                {
                    "name": func_name,
                    "start_line": node.start_point[0] + 1,
                    "start_col": node.start_point[1],
                    "end_line": node.end_point[0] + 1,
                    "end_col": node.end_point[1],
                    "class": parent_class,
                    # #1773：``@overload`` 存根，构图时由唯一的实现代表。
                    **(
                        {OVERLOAD_KEY: True} if is_overload_stub(node, language) else {}
                    ),
                }
            )
            func_types = _collect_local_var_types(node, source, language)
            cutoff = None
            if language == "go" and parent_class:
                # #1969：方法体内对接收者参数的调用，类型就是该方法的接收者类型。
                # 同名被重新绑定后不再沿用外层类型，避免把阴影变量接到原方法上。
                receiver_name = find_receiver_name_go(node)
                if receiver_name:
                    func_types = {**func_types, receiver_name: (parent_class, 0)}
                    shadow_line = _go_receiver_rebind_line(node, source, receiver_name)
                    if shadow_line is not None:
                        cutoff = {receiver_name: shadow_line}
            body_factory = go_factory
            if language == "go":
                # #2009：同一文件里，函数返回值按位置绑定到短变量声明。
                body_factory = _go_factory_bindings(node, go_signatures or {})
            if local_types and language == "python":
                # #1699：嵌套函数读取外层函数的局部变量（闭包）。外层的
                # ``x = T(...)`` 对没有在嵌套函数里重新绑定（参数、赋值、循环 / with
                # 目标、nonlocal / global）的名字同样成立。
                rebound = _bound_names(node, source)
                func_types = {
                    **{k: v for k, v in local_types.items() if k not in rebound},
                    **func_types,
                }
            # pytest-fixture typing: a parameter named after a fixture function
            # that returns a class gets that class's type. line 0 = valid for the
            # whole function body (a parameter is bound on entry).
            if language == "python" and fixture_types:
                for pname in _func_param_names(node, source):
                    if pname in fixture_types:
                        func_types[pname] = (fixture_types[pname], 0)
            func_hints = (
                hint_scope.for_function(node) if hint_scope is not None else None
            )
            for child in reversed(node.children):
                stack.append(
                    (
                        child,
                        parent_class,
                        func_types,
                        func_hints,
                        cutoff,
                        body_factory,
                        _branch_state_for(branch_state, child, language),
                    )
                )
            return

    if node_type in _CALL_NODE_TYPES.get(language, set()):
        call_info = extract_call(node, source, language)
        if call_info:
            if language == "python":
                # #1739：lambda / 非方法函数参数里的 `self` 不是方法接收者。
                mark_unbound_own_receiver(node, call_info)
            recv = call_info.get("receiver")
            if (
                language == "java"
                and node_type == "method_invocation"
                and isinstance(hint_scope, JavaReceiverHintScope)
                and (not recv or not hint_scope.shadows_type(recv.partition(".")[0]))
            ):
                # 只计算直接实参，注释及嵌套表达式中的逗号不计。
                obj = node.child_by_field_name("object")
                args = node.child_by_field_name("arguments")
                if (
                    (obj is None or obj.type in ("identifier", "field_access"))
                    and args is not None
                    and not args.has_error
                ):
                    call_info["argument_count"] = sum(
                        not child.is_extra for child in args.named_children
                    )
            if language == "kotlin" and recv in (None, "this"):
                # #1926：裸调用 / this 调用可用的隐式接收者（lambda 接收者时不按 this 绑定）。
                call_info[KOTLIN_SCOPE_KEY] = kotlin_call_scope(node, source)
            elif language == "kotlin" and recv:
                from .kotlin_receiver_hints import receiver_hint

                kotlin_hint = receiver_hint(node, recv)
                if kotlin_hint:
                    call_info["receiver_hint"] = kotlin_hint
            if local_types and recv in local_types:
                cls, bind_line = local_types[recv]
                call_line = node.start_point[0] + 1
                shadowed = (
                    receiver_cutoff is not None
                    and call_line >= receiver_cutoff.get(recv, call_line + 1)
                )
                # flow-sensitive (P2): only type calls at/after the binding line
                if call_line >= bind_line and not shadowed:
                    call_info["receiver_type"] = cls
                    # Go 保留源码里的 ``c.Method`` 全名；类型单独放在 receiver_type。
                    if language != "go":
                        call_info["full_name"] = f"{cls}.{call_info['name']}"
            if language == "go" and go_factory and recv:
                # #2009 / #2029：工厂返回值只在声明之后、所在块结束之前生效。
                # 中间的函数字面量若重新绑定了这个名字，外层工厂不再套用。
                call_line = node.start_point[0] + 1
                chosen: _GoFactoryBinding | None = None
                for binding in go_factory.get(recv, ()):
                    if not binding.decl_end <= node.start_byte <= binding.scope_end:
                        continue
                    if _go_call_inside_rebind(node, recv, binding.decl_end):
                        continue
                    if chosen is None or binding.decl_end >= chosen.decl_end:
                        chosen = binding
                cutoff_line = (
                    None if receiver_cutoff is None else receiver_cutoff.get(recv)
                )
                if chosen is not None and (
                    cutoff_line is None
                    or call_line < cutoff_line
                    or chosen.line >= cutoff_line
                ):
                    if chosen.type_name:
                        call_info["receiver_type"] = chosen.type_name
                    elif chosen.factory:
                        # 函数定义在别的文件。先记下名字，索引完成后再取返回类型。
                        call_info["receiver_factory"] = chosen.factory
                        call_info["receiver_result_index"] = chosen.result_index
            if (
                language == "go"
                and recv
                and "receiver_type" not in call_info
                and "receiver_factory" not in call_info
            ):
                # #2029：函数字面量参数 ``c *Context`` 上的调用也是 Context 的方法。
                param_type = _go_nearest_param_type(node, recv)
                if param_type:
                    call_info["receiver_type"] = param_type
            if hint_scope is not None and "receiver_type" not in call_info:
                # RFC-0038：注解给出的接收者类型，交给 Synapse 解析。
                hint = hint_scope.hint_for(recv, enclosing_class)
                if hint is not None:
                    call_info["receiver_hint"] = hint
            # Embed branch context in the call dict so edge metadata can carry it.
            call_info["branch"] = _branch_context(branch_state)
            calls.append(call_info)

    for child in reversed(node.children):
        stack.append(
            (
                child,
                enclosing_class,
                local_types,
                hint_scope,
                receiver_cutoff,
                go_factory,
                _branch_state_for(branch_state, child, language),
            )
        )


def get_func_name(node: Any, language: str) -> str | None:
    """Extract a function or method name from a definition node."""
    handler = _FUNC_NAME_DISPATCH.get(language)
    if handler is None:
        return None
    try:
        return cast("str | None", handler(node))
    except Exception:  # nosec B110
        return None


def _creation_type_node(node: Any) -> Any | None:
    """``new`` 的类型节点。Java/C# 在 type 字段；PHP 没有字段。"""
    typed = node.child_by_field_name("type")
    if typed is not None:
        return typed
    for child in getattr(node, "children", []) or []:
        if child.type in (
            "name",
            "qualified_name",
            "identifier",
            "type_identifier",
        ):
            return child
    return None


def _simple_type_name(node: Any, source: str) -> str | None:
    """类型节点的最后一个简单名，跳过类型参数。显式栈，后出现的名字覆盖前面的。"""
    if node is None:
        return None
    answers: list[str | None] = []
    pending: list[tuple[str, Any]] = [("eval", node)]
    while pending:
        kind, payload = pending.pop()
        if kind == "eval":
            current = payload
            if current is None:
                answers.append(None)
                continue
            if current.type in ("identifier", "type_identifier", "name"):
                answers.append(_node_text(current, source))
                continue
            inner = current.child_by_field_name("type") or current.child_by_field_name(
                "name"
            )
            has_inner = inner is not None and inner.type != "type_arguments"
            children = [
                child
                for child in current.children
                if child.type not in ("type_arguments", "type_argument_list")
            ]
            pending.append(("finish", (has_inner, len(children))))
            for child in reversed(children):
                pending.append(("eval", child))
            if has_inner:
                pending.append(("eval", inner))
            continue
        has_inner, count = payload
        child_names = answers[-count:] if count else []
        if count:
            del answers[-count:]
        inner_name = answers.pop() if has_inner else None
        if inner_name:
            answers.append(inner_name)
            continue
        found = None
        for name in child_names:
            if name:
                found = name
        answers.append(found)
    return answers[-1]


def _argument_count(node: Any) -> int:
    """实参个数。括号和逗号不算。"""
    args = node.child_by_field_name("arguments")
    if args is None:
        return 0
    return sum(
        1 for child in args.children if child.type not in {",", "(", ")", "comment"}
    )


def _constructed_type_text(node: Any, source: str) -> str | None:
    """构造表达式的类型路径，保留命名空间，丢掉类型参数。"""
    return _type_path(_creation_type_node(node), source)


def _type_path(node: Any, source: str) -> str | None:
    """类型路径。泛型名和可空类型用字段名，其余按子节点从左到右用点号拼。"""
    if node is None:
        return None
    answers: list[str | None] = []
    pending: list[tuple[str, Any]] = [("eval", node)]
    while pending:
        kind, payload = pending.pop()
        if kind == "eval":
            current = payload
            if current is None:
                answers.append(None)
                continue
            if current.type in ("identifier", "type_identifier", "name"):
                text = _node_text(current, source).strip()
                answers.append(text or None)
                continue
            named = current.child_by_field_name("name")
            has_named = named is not None and named.type != "type_argument_list"
            early = current.type in ("generic_name", "nullable_type")
            children = [
                child
                for child in (getattr(current, "children", []) or [])
                if child.type not in ("type_argument_list", "type_arguments", ".", "::")
            ]
            pending.append(("finish", (has_named, early, len(children))))
            if not (has_named and early):
                for child in reversed(children):
                    pending.append(("eval", child))
            if has_named:
                pending.append(("eval", named))
            continue
        has_named, early, count = payload
        child_parts = answers[-count:] if count else []
        if count:
            del answers[-count:]
        named_found = answers.pop() if has_named else None
        if named_found and early:
            answers.append(named_found)
            continue
        parts = [part for part in child_parts if part]
        answers.append(".".join(parts) if parts else None)
    return answers[-1]


def _call_info_creation(node: Any, source: str) -> dict[str, Any] | None:
    """``new Foo()`` 记成对简单类名的调用，接收者为空。"""
    name = _simple_type_name(_creation_type_node(node), source)
    if not name:
        return None
    return {
        "name": name,
        "full_name": f"new {name}",
        "line": node.start_point[0] + 1,
        "col": node.start_point[1],
        "receiver": None,
        # 构造不是同名自由函数调用。full_name 带 new，解析器不会把它绑到 function Foo。
        "construction": True,
    }


def extract_call(node: Any, source: str, language: str) -> dict[str, Any] | None:
    """Extract call target info from a call node."""
    if getattr(node, "type", None) == "object_creation_expression":
        info = _call_info_creation(node, source)
        if info is not None and language == "csharp":
            # #2030：限定名和实参个数用来选择构造函数，不改调用名。
            info["argument_count"] = _argument_count(node)
            constructed = _constructed_type_text(node, source)
            if constructed:
                info["constructed_type"] = constructed
        return info
    handler = _CALL_DISPATCH.get(language)
    if handler is None:
        return None
    try:
        return cast("dict[str, Any] | None", handler(node, source))
    except Exception:  # nosec B110
        return None


def _call_from_text(text: str, node: Any) -> dict[str, Any]:
    receiver = None
    name = text
    if "." in name:
        receiver, name = name.rsplit(".", 1)
    return {
        "name": name,
        "full_name": text,
        "line": node.start_point[0] + 1,
        "col": node.start_point[1],
        "receiver": receiver,
    }


def node_text(node: Any, source: str) -> str:
    """Extract text from a node using UTF-8 byte offsets safely."""
    return _node_text(node, source)


def _node_text(node: Any, source: str) -> str:
    if node is None:
        return ""
    text_attr = getattr(node, "text", None)
    if isinstance(text_attr, bytes):
        try:
            return text_attr.decode("utf-8", errors="replace")
        except UnicodeDecodeError:
            return ""
    if isinstance(text_attr, str):
        return text_attr
    try:
        return source.encode("utf-8")[node.start_byte : node.end_byte].decode(
            "utf-8", errors="replace"
        )
    except (IndexError, TypeError, UnicodeDecodeError):
        return ""


def find_parent_class_python(node: Any) -> str | None:
    """Walk up from a Python function node to find an enclosing class."""
    if node is None:
        return None
    current = node.parent
    while current is not None:
        if current.type == "class_definition":
            for child in current.children:
                if child.type == "identifier":
                    return _node_text_value(child)
        current = current.parent
    return None


def find_parent_class_java(node: Any) -> str | None:
    """Walk up from a Java method node to find an enclosing class."""
    if node is None:
        return None
    current = node.parent
    while current is not None:
        if current.type == "class_declaration":
            for child in current.children:
                if child.type == "identifier":
                    return _node_text_value(child)
        current = current.parent
    return None


def _go_file_result_types(root: Any) -> dict[str, list[str]]:
    """同一文件里函数名到返回值类型。同名但类型不同时不猜测。"""
    found: dict[str, list[str]] = {}
    ambiguous: set[str] = set()

    pending = [root]
    while pending:
        node = pending.pop()
        if not hasattr(node, "type"):
            continue
        if node.type in ("function_declaration", "method_declaration"):
            name_node = node.child_by_field_name("name")
            name = _node_text_value(name_node) if name_node is not None else ""
            types = _go_result_type_names(node)
            if name and types:
                if name in found and found[name] != types:
                    ambiguous.add(name)
                else:
                    found[name] = types
        for child in reversed(getattr(node, "children", []) or []):
            pending.append(child)
    for name in ambiguous:
        found.pop(name, None)
    return found


def _go_result_type_names(func_node: Any) -> list[str]:
    """按位置取出返回值的简单类型名。"""
    result = func_node.child_by_field_name("result")
    if result is None:
        return []
    nodes = (
        [child for child in result.children if child.type == "parameter_declaration"]
        if result.type == "parameter_list"
        else [result]
    )
    names: list[str] = []
    for node in nodes:
        text = _go_type_text(node)
        if not text:
            continue
        # `(a, b *Context)` 一个声明带两个名字，类型要按名字重复。
        idents = (
            [child for child in node.children if child.type == "identifier"]
            if node.type == "parameter_declaration"
            else []
        )
        names.extend([text] * (len(idents) or 1))
    return names


def _go_type_text(node: Any) -> str | None:
    """Go 形参里第一个类型文本。显式栈，名字节点直接跳过。"""
    pending = [node]
    while pending:
        current = pending.pop()
        if current.type == "parameter_declaration":
            for child in reversed(current.children):
                if child.type != "identifier":
                    pending.append(child)
            continue
        if current.type in (
            "pointer_type",
            "type_identifier",
            "qualified_type",
            "generic_type",
            "slice_type",
            "map_type",
            "array_type",
        ):
            return _normalize_go_receiver_type_for_graph(_node_text_value(current))
    return None


def _go_scope_end(stmt: Any) -> int:
    current = getattr(stmt, "parent", None)
    while current is not None and current.type not in {
        "block",
        "function_declaration",
        "method_declaration",
    }:
        current = getattr(current, "parent", None)
    if current is None:
        return int(stmt.end_byte)
    return int(current.end_byte)


def _go_name_shadows(func_node: Any) -> dict[str, list[tuple[int, int]]]:
    """参数和局部名字挡住同名的文件级函数。区间是声明结束到所在块结束。"""
    found: dict[str, list[tuple[int, int]]] = {}
    scope_end = int(func_node.end_byte)
    params = func_node.child_by_field_name("parameters")
    if params is not None:
        for decl in params.children:
            if decl.type != "parameter_declaration":
                continue
            for child in decl.children:
                if child.type != "identifier":
                    continue
                name = _node_text_value(child)
                if name and name != "_":
                    found.setdefault(name, []).append((int(child.end_byte), scope_end))
    body = func_node.child_by_field_name("body")

    def add(name: str, start: int, end: int) -> None:
        if name and name != "_":
            found.setdefault(name, []).append((start, end))

    if body is not None:
        pending = [body]
        while pending:
            node = pending.pop()
            if node.type in (
                "function_declaration",
                "method_declaration",
                "func_literal",
            ):
                continue
            if node.type in (
                "short_var_declaration",
                "assignment_statement",
                "range_clause",
            ):
                left = node.child_by_field_name("left")
                targets = (
                    left.children
                    if left is not None and left.type == "expression_list"
                    else ([left] if left is not None else [])
                )
                end = _go_scope_end(node)
                for target in targets:
                    if target is not None and target.type == "identifier":
                        add(_node_text_value(target), int(node.end_byte), end)
            elif node.type == "var_spec":
                end = _go_scope_end(node)
                for child in node.children:
                    if child.type == "identifier":
                        add(_node_text_value(child), int(node.end_byte), end)
            for child in reversed(getattr(node, "children", []) or []):
                pending.append(child)
    return found


@dataclass(frozen=True)
class _GoFactoryBinding:
    """一次工厂返回值绑定。``type_name`` 为空时只记下跨文件的函数名。"""

    type_name: str
    line: int
    decl_end: int
    scope_end: int
    factory: str
    result_index: int


def _go_factory_bindings(
    func_node: Any, signatures: dict[str, list[str]]
) -> dict[str, list[_GoFactoryBinding]]:
    """函数体内，把标识符调用的返回值绑到左侧名字。不进入嵌套函数。"""
    body = func_node.child_by_field_name("body")
    if body is None:
        return {}
    found: dict[str, list[_GoFactoryBinding]] = {}
    shadows = _go_name_shadows(func_node)

    pending = [body]
    while pending:
        node = pending.pop()
        if node.type in ("function_declaration", "method_declaration", "func_literal"):
            continue
        if node.type in ("short_var_declaration", "assignment_statement"):
            _go_record_factory_binding(node, signatures, found, shadows)
        for child in reversed(getattr(node, "children", []) or []):
            pending.append(child)
    return found


def _go_param_binds(func_node: Any, name: str) -> bool:
    """参数列表里有这个名字。没有类型时也算重新绑定。"""
    params = func_node.child_by_field_name("parameters")
    if params is None:
        return False
    for decl in params.children:
        if getattr(decl, "type", None) != "parameter_declaration":
            continue
        for child in decl.children:
            if child.type == "identifier" and _node_text_value(child) == name:
                return True
    return False


def _go_param_type(func_node: Any, name: str) -> str | None:
    """函数、方法或函数字面量里，这个参数名的简单类型。"""
    groups = []
    receiver = func_node.child_by_field_name("receiver")
    if receiver is not None:
        groups.append(receiver)
    params = func_node.child_by_field_name("parameters")
    if params is not None:
        groups.append(params)
    for group in groups:
        for decl in group.children:
            if getattr(decl, "type", None) != "parameter_declaration":
                continue
            text = _go_type_text(decl)
            if not text:
                continue
            for child in decl.children:
                if child.type == "identifier" and _node_text_value(child) == name:
                    return text
    return None


def _go_locally_rebound(func_node: Any, name: str, call_byte: int) -> bool:
    """参数列表之后的局部声明挡住了这个名字。"""
    limit = 0
    for field_name in ("receiver", "parameters"):
        header = func_node.child_by_field_name(field_name)
        if header is not None:
            limit = max(limit, int(header.end_byte))
    for start, end in _go_name_shadows(func_node).get(name, ()):
        if start <= limit:
            continue
        if start <= call_byte <= end:
            return True
    return False


def _go_nearest_param_type(node: Any, name: str) -> str | None:
    """从调用点向外，取最近一个声明了这个名字的参数类型。

    方法接收者已经由 ``local_types`` 处理。局部声明挡住名字后，不再沿用参数类型。
    """
    call_byte = int(node.start_byte)
    current = getattr(node, "parent", None)
    while current is not None:
        if current.type in {
            "func_literal",
            "function_declaration",
            "method_declaration",
        }:
            if _go_locally_rebound(current, name, call_byte):
                return None
            if (
                current.type == "method_declaration"
                and find_receiver_name_go(current) == name
            ):
                current = getattr(current, "parent", None)
                continue
            found = _go_param_type(current, name)
            if found:
                return found
        current = getattr(current, "parent", None)
    return None


def _go_call_inside_rebind(call_node: Any, name: str, decl_end: int) -> bool:
    """声明之后的函数字面量重新绑定了这个名字。"""
    current = getattr(call_node, "parent", None)
    while current is not None:
        if (
            current.type == "func_literal"
            and int(current.start_byte) >= decl_end
            and _go_param_binds(current, name)
        ):
            return True
        current = getattr(current, "parent", None)
    return False


def _go_record_factory_binding(
    stmt: Any,
    signatures: dict[str, list[str]],
    found: dict[str, list[_GoFactoryBinding]],
    shadows: dict[str, list[tuple[int, int]]],
) -> None:
    call = _go_single_identifier_call(stmt.child_by_field_name("right"))
    left = stmt.child_by_field_name("left")
    if call is None or left is None:
        return
    func = call.child_by_field_name("function")
    callee = _node_text_value(func) if func is not None else ""
    if any(start <= call.start_byte <= end for start, end in shadows.get(callee, ())):
        return
    types = signatures.get(callee) or []
    targets = left.children if left.type == "expression_list" else [left]
    names: list[str | None] = []
    for item in targets:
        if item.type in {",", ";"}:
            continue
        if item.type == "identifier":
            name = _node_text_value(item)
            names.append(name if name and name != "_" else None)
        else:
            names.append(None)
    line = stmt.start_point[0] + 1
    decl_end = int(stmt.end_byte)
    scope_end = _go_scope_end(stmt)
    for index, bound_name in enumerate(names):
        if not bound_name:
            continue
        if index < len(types):
            found.setdefault(bound_name, []).append(
                _GoFactoryBinding(types[index], line, decl_end, scope_end, "", 0)
            )
        elif not types:
            # #2029：同包另一个文件里的函数。返回类型等索引齐了再查。
            found.setdefault(bound_name, []).append(
                _GoFactoryBinding("", line, decl_end, scope_end, callee, index)
            )


def _go_single_identifier_call(right: Any) -> Any | None:
    if right is None:
        return None
    node = right
    if node.type == "expression_list":
        exprs = [child for child in node.children if child.type not in {",", ";"}]
        if len(exprs) != 1:
            return None
        node = exprs[0]
    if node.type != "call_expression":
        return None
    func = node.child_by_field_name("function")
    if func is None or func.type != "identifier":
        return None
    return node


def _go_receiver_rebind_line(method_node: Any, source: str, name: str) -> int | None:
    """方法体内最早重新绑定接收者名字的行。没有阴影时返回 None。"""
    body = method_node.child_by_field_name("body")
    if body is None:
        return None
    found: int | None = None

    def _binds(node: Any) -> bool:
        if node.type in {
            "short_var_declaration",
            "assignment_statement",
            "range_clause",
        }:
            left = node.child_by_field_name("left")
            targets = (
                left.children
                if left is not None and left.type == "expression_list"
                else ([left] if left is not None else [])
            )
            return any(
                target is not None
                and target.type == "identifier"
                and _node_text_value(target) == name
                for target in targets
            )
        if node.type in {"var_spec", "const_spec", "parameter_declaration"}:
            return any(
                child.type == "identifier" and _node_text_value(child) == name
                for child in node.children
            )
        return False

    pending = [body]
    while pending:
        node = pending.pop()
        if _binds(node):
            line = node.start_point[0] + 1
            if found is None or line < found:
                found = line
        for child in reversed(getattr(node, "children", []) or []):
            pending.append(child)
    return found


def find_receiver_name_go(node: Any) -> str | None:
    """Go 方法接收者的参数名，例如 ``func (c *Command)`` 里的 ``c``。"""
    if node is None or getattr(node, "type", None) != "method_declaration":
        return None
    receiver_node = node.child_by_field_name("receiver")
    if receiver_node is None:
        return None
    for child in receiver_node.children:
        if child.type != "parameter_declaration":
            continue
        for sub in child.children if hasattr(child, "children") else []:
            if sub.type == "identifier":
                name = _node_text_value(sub)
                return name or None
    return None


def find_receiver_type_go(node: Any) -> str | None:
    """Extract the receiver type from a Go method_declaration node."""
    if node is None or node.type != "method_declaration":
        return None

    receiver_node = node.child_by_field_name("receiver")
    if receiver_node is None:
        return None

    for child in receiver_node.children:
        if child.type != "parameter_declaration":
            continue

        type_text = None
        for sub in child.children if hasattr(child, "children") else []:
            if sub.type in (
                "type_identifier",
                "generic_type",
                "pointer_type",
                "qualified_type",
            ):
                type_text = _node_text_value(sub)
                break
            for leaf in sub.children if hasattr(sub, "children") else []:
                if leaf.type in (
                    "type_identifier",
                    "generic_type",
                    "qualified_type",
                ):
                    type_text = _node_text_value(leaf)
                    break
            if type_text is not None:
                break

        normalized = _normalize_go_receiver_type_for_graph(type_text)
        if normalized is not None:
            return normalized
    return None


def _normalize_go_receiver_type_for_graph(receiver_type: str | None) -> str | None:
    """Normalize Go receiver type for class matching in call graphs."""
    if not receiver_type:
        return None

    base = receiver_type.strip().lstrip("*").strip()
    if not base:
        return None
    if "[" not in base:
        return base

    idx = len(base) - 1
    while idx >= 0 and base[idx].isspace():
        idx -= 1
    if idx < 0 or base[idx] != "]":
        return base

    depth = 0
    for i in range(idx, -1, -1):
        if base[i] == "]":
            depth += 1
        elif base[i] == "[":
            depth -= 1
            if depth == 0:
                stripped = base[:i].rstrip()
                return stripped or None
    return base


def _node_text_value(node: Any) -> str:
    text = node.text
    return text.decode("utf-8") if isinstance(text, bytes) else str(text)
