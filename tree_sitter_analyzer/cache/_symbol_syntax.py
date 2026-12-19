"""Tree-sitter syntax navigation helpers for symbol extraction."""

from __future__ import annotations

from typing import Any

from . import node_taxonomy as _taxonomy
from ._symbol_rules import _CLASS_LIKE

_C_DECLARATOR_WRAPPERS = (
    "function_declarator",
    "pointer_declarator",
    "array_declarator",
)


def _node_text(node: Any, source: str) -> str:
    """Extract node text while respecting tree-sitter's UTF-8 byte offsets."""
    if node is None:
        return ""
    text_attr = getattr(node, "text", None)
    if isinstance(text_attr, bytes):
        return text_attr.decode("utf-8", errors="replace")
    if isinstance(text_attr, str):
        return text_attr
    try:
        return source.encode("utf-8")[node.start_byte : node.end_byte].decode(
            "utf-8", errors="replace"
        )
    except (IndexError, TypeError, UnicodeDecodeError):
        return ""


def cpp_enclosing_namespace(node: Any, source: str) -> str:
    """从内到外收集 C++ 命名空间，返回 ``outer::inner``。没有则空串。

    匿名命名空间不计入。这是符号上的独立字段，不写进 ``class``，
    否则自由函数会被当成方法，裸名解析会把它丢掉。
    """
    names: list[str] = []
    current = getattr(node, "parent", None)
    for _ in range(256):
        if current is None:
            break
        if getattr(current, "type", "") == "namespace_definition":
            name = _cpp_namespace_name(current, source)
            if name:
                names.append(name)
        current = getattr(current, "parent", None)
    names.reverse()
    return "::".join(names)


def _cpp_namespace_name(node: Any, source: str) -> str:
    name = (
        node.child_by_field_name("name")
        if hasattr(node, "child_by_field_name")
        else None
    )
    if name is not None:
        return _node_text(name, source).strip()
    for child in getattr(node, "children", ()) or ():
        if getattr(child, "type", "") in ("namespace_identifier", "identifier"):
            return _node_text(child, source).strip()
    return ""


def _find_parent_class(
    node: Any, source: str, language: str | None = None
) -> str | None:
    """按语言查找最近的所属类；未传语言时保留历史调用约定。"""
    if language is not None:
        language = _taxonomy.normalize_language(language)
    if language == "go" and getattr(node, "type", None) == "method_declaration":
        # #1969：Go 方法的所属类型写在接收者上，不在外层 class 节点里。
        from ..function_extraction import find_receiver_type_go

        return find_receiver_type_go(node)
    if language in ("javascript", "typescript") and node.type == "function_expression":
        return None
    class_like = (
        _CLASS_LIKE if language is None else _taxonomy.nodes_for(language, "class_like")
    )
    function_like = (
        frozenset()
        if language is None
        else _taxonomy.nodes_for(language, "function_like")
    )
    parent = node.parent
    while parent:
        if parent.type in class_like:
            if parent.type == "impl_item":
                type_node = parent.child_by_field_name("type")
                if type_node is not None:
                    return _node_text(type_node, source).split("<")[0].strip() or None
            else:
                name_node = parent.child_by_field_name("name")
                if name_node:
                    return _node_text(name_node, source)
                # #1765：`const X = class extends B {...}` 的方法属于类 `X`。
                expression_name = jsts_class_expression_name(parent, source)
                if expression_name:
                    return expression_name
                if parent.type == "companion_object":
                    parent = parent.parent
                    continue
            if language is not None:
                return None
        if parent.type in function_like:
            return None
        parent = parent.parent
    return None


def _extract_parent_classes(node: Any, source: str, language: str) -> list[str]:
    """Extract direct base-class names from a class definition."""
    try:
        extractor = _PARENT_EXTRACTORS.get(language)
        return extractor(node, source) if extractor is not None else []
    except Exception:  # nosec B110 - tolerate incomplete parser nodes
        return []


def _python_parents(node: Any, source: str) -> list[str]:
    return [
        _node_text(arg, source)
        for child in node.children
        if child.type == "argument_list"
        for arg in child.children
        if arg.type in ("identifier", "attribute", "type")
    ]


def jsts_class_expression_name(node: Any, source: str) -> str | None:
    """#1765：匿名类表达式恰是 ``const X = class ...`` 的初始值时返回 ``X``。"""
    if node.type != "class" or node.child_by_field_name("name") is not None:
        return None
    parent = node.parent
    if (
        parent is None
        or parent.type != "variable_declarator"
        or parent.child_by_field_name("value") != node
    ):
        return None
    name = parent.child_by_field_name("name")
    return (
        _node_text(name, source)
        if name is not None and name.type == "identifier"
        else None
    )


def _javascript_parents(node: Any, source: str) -> list[str]:
    """``class A extends B``：JS 的 ``class_heritage`` 直接含基类表达式；TS 的放在
    ``extends_clause`` 里（#1765：此前 TS 类的 ``parents`` 总是空的，``implements``
    的接口不提供实现，不计入）。"""
    heritage = [child for child in node.children if child.type == "class_heritage"]
    clauses = [
        clause
        for child in heritage
        for clause in (
            [child] + [c for c in child.children if c.type == "extends_clause"]
        )
    ]
    return [
        _node_text(parent, source)
        for clause in clauses
        for parent in clause.children
        if parent.type in ("identifier", "member_expression")
    ]


#: Java clauses that list a type's interfaces (``implements`` of a class / enum /
#: record, ``extends`` of an interface).
_JAVA_INTERFACE_CLAUSES = frozenset({"super_interfaces", "extends_interfaces"})
_JAVA_ANNOTATIONS = frozenset({"marker_annotation", "annotation"})


def _java_parents(node: Any, source: str) -> list[str]:
    """Direct supertypes as written, without type arguments or type annotations.

    #1880: ``extends A<String>`` (``generic_type``), ``extends pkg.A``
    (``scoped_type_identifier``), ``extends @Ann A`` (``annotated_type``) and an
    interface's ``extends`` (``extends_interfaces``) all used to be dropped, so
    the index had no supertype edge for them. ``pkg.A<T>`` is recorded as
    ``pkg.A``; a node that is not a type name is skipped.
    """
    supertypes: list[Any] = []
    for child in node.children:
        if child.type == "superclass":
            supertypes.extend(child.named_children)
        elif child.type in _JAVA_INTERFACE_CLAUSES:
            for type_list in child.named_children:
                if type_list.type == "type_list":
                    supertypes.extend(type_list.named_children)
    names = (_java_type_name(supertype, source) for supertype in supertypes)
    return [name for name in names if name]


def java_superclass(node: Any, source: str) -> str | None:
    """The ``extends`` type of a Java class (as in :func:`_java_parents`), if any.

    #1880: ``parents`` lists the superclass and the interfaces alike; the typed
    resolver needs to know which one is the superclass (a class method wins over
    an interface method).
    """
    clause = next((c for c in node.children if c.type == "superclass"), None)
    if clause is None:
        return None
    return next(
        (
            name
            for child in clause.named_children
            if (name := _java_type_name(child, source))
        ),
        None,
    )


def _java_type_name(node: Any, source: str) -> str | None:
    """``A`` / ``pkg.A``。注解和泛型先剥掉，限定名按从左到右用显式栈拼。"""
    parts: list[str | None] = []
    pending: list[Any] = [node]
    while pending:
        current = pending.pop()
        while current is not None and current.type in ("annotated_type", "generic_type"):
            if current.type == "annotated_type":
                current = next(
                    (
                        child
                        for child in current.named_children
                        if child.type not in _JAVA_ANNOTATIONS
                    ),
                    None,
                )
            else:
                current = current.named_children[0] if current.named_children else None
        if current is None:
            parts.append(None)
            continue
        if current.type == "type_identifier":
            parts.append(_node_text(current, source) or None)
            continue
        if current.type == "scoped_type_identifier":
            kids = [
                part
                for part in current.named_children
                if part.type in ("type_identifier", "scoped_type_identifier")
            ]
            if not kids:
                parts.append(None)
                continue
            for part in reversed(kids):
                pending.append(part)
            continue
        parts.append(None)
    if not parts or not all(parts):
        return None
    return ".".join(str(part) for part in parts)


def _kotlin_parents(node: Any, source: str) -> list[str]:
    """Direct supertypes of a Kotlin class / interface / named companion object.

    #1916: Kotlin had no parent extractor, so no Kotlin class had a supertype
    edge. ``class A : pkg.B<T>(1), @Ann I, J by d`` gives ``["pkg.B", "I", "J"]``:
    type arguments, annotations, the constructor call and the delegate are
    removed. A function type (``(Int) -> Int``) names no class and is skipped.
    """
    names = (
        _kotlin_type_name(type_node, source)
        for _call, type_node in _kotlin_supertypes(node)
    )
    return [name for name in names if name]


def kotlin_superclass(node: Any, source: str) -> str | None:
    """The superclass of a Kotlin class when the syntax identifies it, else None.

    #1916: only a class can be called as a constructor (``: B()``), so that entry
    is the superclass. An entry without the call may be an interface or a class
    initialised by a secondary constructor (``class S : B { constructor() :
    super() }``), so nothing is recorded for it. An interface has no superclass.
    """
    if any(child.type == "interface" for child in node.children):
        return None
    return next(
        (
            name
            for is_call, type_node in _kotlin_supertypes(node)
            if is_call and (name := _kotlin_type_name(type_node, source))
        ),
        None,
    )


#: ``delegation_specifier`` children that carry a supertype (``: B``, ``: B()``,
#: ``: I by d``); annotations and function types are not supertypes by name.
_KOTLIN_SUPERTYPE = frozenset(
    {"user_type", "constructor_invocation", "explicit_delegation"}
)


def _kotlin_supertypes(node: Any) -> list[tuple[bool, Any]]:
    """``(called as a constructor, type node)`` per ``delegation_specifier``."""
    found: list[tuple[bool, Any]] = []
    for clause in node.children:
        if clause.type != "delegation_specifiers":
            continue
        for specifier in clause.named_children:
            entry = next(
                (c for c in specifier.named_children if c.type in _KOTLIN_SUPERTYPE),
                None,
            )
            if entry is None:
                continue
            if entry.type == "user_type":
                found.append((False, entry))
                continue
            type_node = next(
                (c for c in entry.named_children if c.type == "user_type"), None
            )
            if type_node is not None:
                found.append((entry.type == "constructor_invocation", type_node))
    return found


def _kotlin_type_name(node: Any, source: str) -> str | None:
    """``B`` / ``pkg.B`` for a Kotlin ``user_type``; None for anything else."""
    if node.type != "user_type":
        return None
    parts = [
        _node_text(child, source)
        for child in node.named_children
        if child.type == "identifier"
    ]
    if not parts or not all(parts):
        return None
    return ".".join(parts)


def _cpp_parents(node: Any, source: str) -> list[str]:
    return [
        _node_text(parent, source)
        for child in node.children
        if child.type == "base_class_clause"
        for parent in child.children
        if parent.type in ("type_identifier", "qualified_identifier")
    ]


_PARENT_EXTRACTORS = {
    "python": _python_parents,
    "javascript": _javascript_parents,
    "typescript": _javascript_parents,
    "java": _java_parents,
    "kotlin": _kotlin_parents,
    "c": _cpp_parents,
    "cpp": _cpp_parents,
}


def _c_function_def_name(node: Any, source: str) -> str | None:
    """Recover a C function name from its declarator chain."""
    return _c_declarator_name(node.child_by_field_name("declarator"), source, 0)


def _c_declarator_name(declarator: Any, source: str, depth: int) -> str | None:
    """Descend a bounded C declarator chain to its innermost identifier."""
    if declarator is None or depth > 16:
        return None
    if declarator.type in ("identifier", "field_identifier", "type_identifier"):
        return _node_text(declarator, source) or None
    if declarator.type == "parenthesized_declarator":
        return _parenthesized_c_declarator_name(declarator, source, depth)
    if declarator.type in _C_DECLARATOR_WRAPPERS:
        return _c_declarator_name(
            declarator.child_by_field_name("declarator"), source, depth + 1
        )
    return None


def _parenthesized_c_declarator_name(
    declarator: Any, source: str, depth: int
) -> str | None:
    for child in declarator.children:
        if child.type in _C_DECLARATOR_WRAPPERS or child.type.endswith("identifier"):
            name = _c_declarator_name(child, source, depth + 1)
            if name is not None:
                return name
    return None


def _bash_subscript_base(subscript: Any) -> Any:
    """Return the base variable node of a Bash subscript assignment."""
    base = subscript.child_by_field_name("name")
    if base is not None:
        return base
    return next(
        (
            child
            for child in subscript.children
            if child.type in ("variable_name", "word")
        ),
        None,
    )


def _scala_symbol_from_node(node: Any, source: str) -> dict[str, Any] | None:
    if node.type not in _taxonomy.nodes_for("scala", "deferred_class_like"):
        return None
    name = _scala_symbol_name(node, source)
    if not name:
        return None
    return {
        "kind": "enum" if node.type == "enum_definition" else "class",
        "name": name,
        "line": node.start_point[0] + 1,
        "end_line": node.end_point[0] + 1,
        "language": "scala",
    }


def _scala_symbol_name(node: Any, source: str) -> str | None:
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return _node_text(name_node, source)
    for child in node.children:
        if child.type in ("identifier", "type_identifier"):
            return _node_text(child, source)
    if node.type != "given_definition":
        return None
    type_name = _scala_given_type_text(node, source)
    return (
        f"given {type_name}"
        if type_name
        else f"anonymous_given_{node.start_point[0] + 1}"
    )


def _scala_given_type_text(node: Any, source: str) -> str | None:
    type_nodes = {
        "generic_type",
        "type_identifier",
        "stable_type_identifier",
        "tuple_type",
        "function_type",
    }
    for child in node.children:
        if child.type in type_nodes:
            return _node_text(child, source)
    return None
