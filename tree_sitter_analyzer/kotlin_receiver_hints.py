"""Kotlin 简单形参与 when 单一正向类型测试的静态接收者证据。"""

from __future__ import annotations

import re
from typing import Any


def _text(node: Any) -> str:
    return str(node.text, "utf-8", "replace")


def _children(node: Any, kind: str) -> list[Any]:
    return [c for c in node.named_children if c.type == kind]


def _parameters(fn: Any) -> list[Any]:
    return list(_children(fn, "function_value_parameters")[0].named_children)


def _declared_type(call: Any, receiver: str) -> tuple[str, str] | None:
    """只在本函数体内取形参。分支收窄只对直接结果表达式有效。"""
    node = call.parent
    narrowed = ""
    if node.type == "when_entry":
        parts = node.named_children
        subject = node.parent.named_children[0]
        if (
            len(parts) != 2
            or parts[0].type != "type_test"
            or parts[0].children[0].type != "is"
            or subject.type != "when_subject"
            or _text(subject.named_children[0]) != receiver
        ):
            return None
        narrowed = _text(parts[0].named_children[0])
        node = node.parent.parent
    # if 分支、提前退出和 as 转换都可能使子类重载可见。没有完整流分析时宁可少绑定。
    while node.type in {"block", "return_expression"}:
        if not narrowed and re.search(rb"\b(?:is|as)\b", node.text):
            return None
        # 同一块出现局部声明时不跨过遮蔽推断。
        if _children(node, "property_declaration") or _children(
            node, "function_declaration"
        ):
            return None
        node = node.parent
    if node.type != "function_body" or node.parent.type != "function_declaration":
        return None
    fn = node.parent
    if (
        fn.has_error
        or _children(fn, "type_parameters")
        or any(c.type == "." for c in fn.children)
    ):
        return None
    scope = fn.parent
    if scope.type == "class_body":
        if _children(scope.parent, "type_parameters"):
            return None
        scope = scope.parent.parent
    if scope.type != "source_file":
        return None
    params = _parameters(fn)
    for i, p in enumerate(params):
        if p.type == "parameter" and _text(p.named_children[0]) == receiver:
            if i and params[i - 1].type == "parameter_modifiers":
                return None
            if narrowed:
                return ("when", narrowed)
            return ("param", _text(p.named_children[-1]))
    return None


def receiver_hint(call: Any, receiver: str) -> dict[str, Any] | None:
    """记录位置和具名实参，拒绝链式访问、展开和尾随 lambda。"""
    if not receiver.isidentifier() or call.has_error or call.parent is None:
        return None
    parts = call.named_children
    if (
        len(parts) != 2
        or parts[0].type != "navigation_expression"
        or parts[1].type != "value_arguments"
        or call.parent.type == "call_expression"
        or not re.fullmatch(r"\w+\.\w+", _text(parts[0]))
    ):
        return None
    evidence = _declared_type(call, receiver)
    if not evidence or not evidence[1].isidentifier():
        return None
    names = []
    for arg in parts[1].named_children:
        if arg.type != "value_argument" or _children(arg, "spread_expression"):
            return None
        names.append(
            _text(arg.children[0]) if any(c.type == "=" for c in arg.children) else ""
        )
    return {"source": evidence[0], "type": evidence[1], "arguments": names}


def _signature(fn: Any) -> dict[str, Any] | None:
    if (
        any(c.type == "." for c in fn.children)
        or _children(fn, "type_parameters")
        or any(
            re.search(r"\b(private|protected)\b", _text(m))
            for m in _children(fn, "modifiers")
        )
    ):
        return None
    params = _parameters(fn)
    if any(p.type == "parameter_modifiers" for p in params):
        return None
    args = {
        _text(p.named_children[0]): p.next_sibling.type == "="
        for p in params
        if p.type == "parameter"
    }
    return {
        "line": fn.start_point[0] + 1,
        "params": list(args),
        "optional": [k for k, v in args.items() if v],
    }


def type_evidence(root: Any) -> dict[str, Any]:
    """记录包、导入与顶层类签名。语法错误、嵌套类及别名不提供定义证据。"""
    if root.has_error:
        return {"blocked": True, "extensions": []}
    packages = _children(root, "package_header")
    package = _text(packages[0].named_children[0]) if packages else ""
    imports = {
        _text(i.named_children[-1]).split(".")[-1]: _text(i.named_children[0])
        for i in _children(root, "import")
        if i.named_children
    }
    blocked = bool(_children(root, "type_alias")) or any(
        "*" in _text(i) for i in _children(root, "import")
    )
    functions = _children(root, "function_declaration")
    types: dict[str, Any] = {}
    for cls in _children(root, "class_declaration"):
        name = _text(cls.child_by_field_name("name"))
        methods: dict[str, Any] = {}
        for body in _children(cls, "class_body"):
            for fn in _children(body, "function_declaration"):
                functions.append(fn)
                method = _text(fn.child_by_field_name("name"))
                methods[method] = _signature(fn) if method not in methods else None
        parents = []
        for group in _children(cls, "delegation_specifiers"):
            for base in group.named_children:
                parents.append(re.split(r"[\s(<]", _text(base))[0])
        types[name] = {"methods": methods, "parents": parents}
    # 即使形参数目相同，类型不匹配也可能选中扩展函数。泛型扩展按任意类型拦截。
    extensions = []
    for fn in functions:
        for dot in (c for c in fn.children if c.type == "."):
            receiver = (
                _text(dot.prev_named_sibling).split("<")[0].rstrip("?").split(".")[-1]
            )
            if _children(fn, "type_parameters") or receiver in imports:
                receiver = "Any"
            extensions.append([_text(fn.child_by_field_name("name")), receiver])
    return {
        "package": package,
        "imports": imports,
        "blocked": blocked,
        "types": types,
        "extensions": extensions,
        "aliases": [
            _text(alias.child_by_field_name("type"))
            for alias in _children(root, "type_alias")
        ],
    }
