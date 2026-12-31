"""#2193：接收者的声明类型 / 字段名要在调用点的词法作用域里解析。

``callers_java_overloads`` 用接收者的声明类型（``receiver_hint``）把同名匹配提升为
重载组的调用方。``resolve_type`` 与提取线索都不看调用点的词法作用域，这里补上下列
会让线索指向别处的情形，一律不用它作证据：

* 类型参数与继承来的成员类型遮蔽类名；
* 继承来的字段遮蔽外层类的同名字段（线索只记录词法上声明的字段）；
* 嵌套的拥有者类型只在声明它的类体 / 块里按简单名可见，索引却把它登记为 ``package.G``；
* 局部类与匿名类捕获外围方法的变量，遮蔽字段线索指的字段；局部类型在声明处之后才可见，
  不改写更早声明的变量的类型（线索只记简单名）；
* 局部变量线索不记位置：只认调用点最内层外围类型里、调用行之前看得见的声明。

另有两处要在「声明处」而不是「使用处」解析：重载组所在类的祖先按声明它的词法作用域
解析（``resolve_type`` 偏向同文件的同名类，会漏掉导入的那个）；字段的类型在字段声明处
解析（线索只记简单名，嵌套拥有者的调用点可能看见另一个同名类型）。走重载组的祖先与
调用点外围类型的祖先时，都核对局部父类型的声明次序：之后才声明的局部类不是父类型（JLS 6.3）。
"""

from __future__ import annotations

from typing import Any

from ...java_receiver_hints import declared_type
from . import callers_java_overrides as overrides

#: 声明它们的节点会让内部的类型成为「可执行代码里的类型」：方法、构造器、lambda、
#: 初始化块里的局部类，以及匿名类体里的成员类型。这些类型可以捕获外围的变量。
_EXECUTABLE_KINDS = frozenset(
    {
        "method_declaration",
        "constructor_declaration",
        "compact_constructor_declaration",
        "lambda_expression",
        "static_initializer",
        "block",
        "object_creation_expression",
    }
)
#: 嵌套拥有者的可见范围：声明它的类体或块的 1 起行范围 ``(起行, 止行)``；顶层类型为 None。
Scope = tuple[int, int] | None
#: 逐层核对嵌套类型的父类型名时互相递归的最大层数；用尽时当作可能遮蔽（#2075 互调守卫）。
_NESTING_MAX = 8
#: 成员类型所在的容器。其他容器（块、switch 分支）里的是局部类型，作用域从声明处开始。
_MEMBER_CONTAINERS = frozenset(
    {
        "program",
        "class_body",
        "interface_body",
        "enum_body",
        "enum_body_declarations",
        "annotation_type_body",
    }
)


def _ordered_closure(reader: Any, file: str, starts: list[Any]) -> list[Any] | str:
    """``reader.closure``，再核对局部父类型的声明次序；不合时返回原因（当作查不清）。

    局部类型的作用域从声明处开始（JLS 6.3），``_Reader`` 只看所在的块：子类型之后才声明的
    同名局部类不是它的父类型，父类型名指外层或导入的类型（Codex 第十轮）。
    """
    closure: list[Any] | str = reader.closure(file, starts)
    if isinstance(closure, str):
        return closure
    for current, node in [*((file, start) for start in starts), *closure]:
        if current == overrides._JDK:
            continue
        for supertype in overrides._direct_supertypes(node):
            if isinstance(supertype, tuple):  # 枚举常量的类体：父类型是同文件的枚举
                continue
            found = reader._resolve(current, node, supertype)
            if isinstance(found, str) or found[0] != current:
                continue
            container = found[1].parent
            if (
                container is not None
                and container.type not in _MEMBER_CONTAINERS
                and found[1].start_byte > node.start_byte
            ):
                return "a local supertype is declared after the type that names it"
    return closure


def type_parameter_names(parsed: Any) -> set[str]:
    """文件里声明的全部类型参数名（方法与类型的类型参数都算）。

    ``type_parameter`` 没有 name 字段，名字是它的 ``type_identifier`` 子节点
    （与 ``java_receiver_hints.JavaReceiverHintScope.for_function`` 同一读法）。
    """
    return {
        parsed.source[part.start_byte : part.end_byte].decode("utf-8", "replace")
        for node in overrides._walk(parsed.root)
        if node.type == "type_parameter"
        for part in node.named_children
        if part.type == "type_identifier"
    }


def enclosing_bodies(parsed: Any, line: int) -> list[Any]:
    """调用行所在的全部类型（含有类体的匿名类与枚举常量），由内到外。"""
    found = []
    for node in overrides._walk(parsed.root):
        if node.type in overrides._ALL_TYPE_DECLARATIONS:
            body = node
        elif node.type in {"object_creation_expression", "enum_constant"}:
            # 没有类体的 ``new Foo(...)`` 不是外围类型，不能算进来。
            body = next((c for c in node.children if c.type == "class_body"), None)
        else:
            continue
        if (
            body is not None
            and body.start_point[0] + 1 <= line <= body.end_point[0] + 1
        ):
            found.append(node)
    return sorted(found, key=lambda node: node.end_byte - node.start_byte)


def in_executable_code(node: Any) -> bool:
    """``node`` 自己或它在 ``program`` 之前的某个祖先是可执行代码（或匿名类）。

    成员类型（类体 / 接口体 / 枚举体里直接声明的）不是；局部类、匿名类、它们的成员类型是。
    ``enum_constant`` 的类体不属于可执行代码：它捕获不到方法的变量。
    """
    current = node
    while current is not None and current.type != "program":
        if current.type in _EXECUTABLE_KINDS:
            return True
        current = current.parent
    return False


def may_capture_variables(parsed: Any, line: int) -> bool:
    """调用点外围的某个类型可能捕获外围方法的变量（局部类、匿名类及其成员类型）。

    被捕获的变量遮蔽同名字段；提取线索只看字段声明，不知道这一点。
    """
    return any(in_executable_code(node) for node in enclosing_bodies(parsed, line))


def member_may_shadow(
    reader: Any,
    parsed: Any,
    caller_file: str,
    line: int,
    type_name: str,
    field: str | None = None,
    seen: set[tuple[str, int, int]] | None = None,
    depth: int = 0,
) -> bool:
    """调用点外围的类型继承了成员类型 ``type_name`` 或字段 ``field``，或继承关系查不清。

    继承来的成员类型遮蔽同包的顶层类型，继承来的字段遮蔽外层类的同名字段；
    ``resolve_type`` 与提取线索都不看它们。项目外的父类型（含 JDK 类型）无从核对
    其成员，同样当作可能遮蔽。``field`` 为 None 时只查成员类型；一次父类型链遍历两样都查。
    ``seen`` 记下已在核对父类型名的嵌套类型，避免重复；``depth`` 是互相递归的层数。
    """
    bodies = enclosing_bodies(parsed, line)
    closure = _ordered_closure(reader, caller_file, bodies)
    if isinstance(closure, str):
        return True
    for file, node in closure:
        if file == overrides._JDK:
            return True
        found = reader.parse(file)
        if found is None or any(
            _declares(found, member, type_name, field)
            for member in overrides._members(node)
        ):
            return True
    # 外围的嵌套类型（或它的祖先）的父类型名可能是继承来的成员类型，上面的祖先链
    # 就按同包的同名类走错了路（Codex 第九轮）。
    checked = set() if seen is None else seen
    return any(
        _supertype_may_be_inherited_member(reader, file, node, checked, depth)
        for file, node in [*((caller_file, body) for body in bodies), *closure]
    )


def _declares(parsed: Any, member: Any, type_name: str, field: str | None) -> bool:
    """成员是名为 ``type_name`` 的类型，或（给了 ``field`` 时）名为 ``field`` 的字段 / 枚举常量。"""
    if member.type in overrides._ALL_TYPE_DECLARATIONS:
        return overrides._name(parsed, member) == type_name
    if field is None:
        return False
    if member.type == "enum_constant":
        return overrides._name(parsed, member) == field
    if member.type in {"field_declaration", "constant_declaration"}:
        return any(
            overrides._name(parsed, declarator) == field
            for declarator in member.children_by_field_name("declarator")
        )
    return False


def ancestors_may_declare(
    reader: Any, decl_file: str, declaration: Any, method: str
) -> bool:
    """重载组所在类的祖先（按声明它的词法作用域解析）可能声明 ``method``。

    ``ancestor_may_declare`` 用 ``resolve_type`` 解析父类型，它偏向同文件的同名类，
    会把 ``import q.Base`` 的 ``Base`` 解析成无关的 ``Holder.Base``。这里按源码的词法
    作用域再走一遍父类型链；查不清、含 JDK 类型或任一项目类型声明了 ``method`` 时为 True。
    """
    closure = _ordered_closure(reader, decl_file, [declaration])
    if isinstance(closure, str):
        return True
    if any(
        file == overrides._JDK or reader.declares(file, node, method)
        for file, node in closure
    ):
        return True
    # 词法解析看不到外围类型继承来的成员类型：嵌套类型的父类型名可能指它（Codex 第八轮）。
    return any(
        _supertype_may_be_inherited_member(reader, file, node)
        for file, node in [(decl_file, declaration), *closure]
    )


def _supertype_may_be_inherited_member(
    reader: Any,
    file: str,
    node: Any,
    seen: set[tuple[str, int, int]] | None = None,
    depth: int = 0,
) -> bool:
    """嵌套类型 ``node`` 的某个直接父类型名可能是外围类型继承来的成员类型。

    ``class Outer extends Base { static class G extends Parent {} }`` 里的 ``Parent`` 先找
    Outer 继承来的 ``Base.Parent``，再找同包的顶层类；``_Reader`` 只做后者。顶层类型的
    父类型名不受外围类型影响。已在 ``seen`` 里的类型正在核对或已核对为否，不再重复。
    层数用尽（``_NESTING_MAX``）时当作可能（宁可不提升）。
    """
    if file == overrides._JDK or owner_scope(node) is None:
        return False
    checked = set() if seen is None else seen
    key = (file, node.start_byte, node.end_byte)
    if key in checked:
        return False
    if depth >= _NESTING_MAX:
        return True
    checked.add(key)
    parsed = reader.parse(file)
    if parsed is None:
        return True
    line = node.start_point[0] + 1
    for supertype in overrides._direct_supertypes(node):
        if isinstance(supertype, tuple):  # 枚举常量的类体：父类型是同文件的枚举
            continue
        name = overrides._simple_type_name(parsed, supertype)
        if name is None or member_may_shadow(
            reader, parsed, file, line, name, seen=checked, depth=depth + 1
        ):
            return True
    return False


def owner_scope(declaration: Any) -> Scope:
    """拥有者声明的可见范围：顶层类型为 None，否则是声明它的类体 / 块的行范围。"""
    parent = declaration.parent
    if parent is None or parent.type == "program":
        return None
    return parent.start_point[0] + 1, parent.end_point[0] + 1


def owner_visible(
    scope: Scope, type_name: str, owner_file: str, caller_file: str, line: int
) -> bool:
    """调用点按简单名能看见拥有者类型。顶层类型恒可见；嵌套类型要在声明它的类体里。

    行范围取严格不等号：单行源码里类体的起止行相同，不能靠行号凑出可见性。
    """
    if scope is None:
        return True
    start, end = scope
    return "." not in type_name and caller_file == owner_file and start < line < end


def local_declared_before(parsed: Any, line: int, name: str, type_name: str) -> bool:
    """调用行看得见的、最近声明的局部变量 ``name`` 的声明类型是 ``type_name``。

    局部变量线索把整个方法的局部变量一起收集，不记位置（Codex 第十一、十二轮）：声明在
    调用之后、或作用域不含调用行时，调用点的 ``name`` 是字段、捕获的外围变量或静态导入的
    成员。声明与调用在同一行时分不清先后，不算。

    只认调用点最内层外围类型里的声明（Codex 第十三轮）：同一方法里局部变量不能互相遮蔽，
    能插在外围声明与调用之间的绑定只有类体的成员（含继承来的字段），隔着类体的外围变量
    不作证据。
    """
    bodies = enclosing_bodies(parsed, line)
    innermost = bodies[0] if bodies else None
    best: tuple[int, Any] | None = None
    for node in overrides._walk(parsed.root):
        found = _local_declaration(parsed, node, name)
        if found is None:
            continue
        declared_line, scope, type_node = found
        if (
            declared_line < line <= scope.end_point[0] + 1
            and (
                innermost is None
                or innermost.start_byte <= node.start_byte < innermost.end_byte
            )
            and (best is None or node.start_byte > best[0])
        ):
            best = (node.start_byte, type_node)
    return best is not None and declared_type(best[1]) == type_name


def _local_declaration(
    parsed: Any, node: Any, name: str
) -> tuple[int, Any, Any] | None:
    """``node`` 声明了局部变量 ``name`` 时：``(变量可见之前的最后一行, 作用域节点, 类型节点)``。

    与 ``java_receiver_hints._collect_locals`` 记下类型的几种一致：局部变量、增强 for、
    catch 参数（单一类型）、带类型的 lambda 形参。增强 for 的变量只在循环体里可见，不含
    可迭代表达式（JLS 6.3，Codex 第十四轮）：第一项取可迭代表达式的末行，作用域取循环体。
    """
    kind = node.type
    if kind == "local_variable_declaration":
        names = [
            overrides._name(parsed, d)
            for d in node.children_by_field_name("declarator")
        ]
        if name in names:
            return node.end_point[0] + 1, node.parent, node.child_by_field_name("type")
    elif kind == "enhanced_for_statement":
        if overrides._name(parsed, node) == name:
            value = node.child_by_field_name("value")
            return (
                value.end_point[0] + 1,
                node.child_by_field_name("body"),
                node.child_by_field_name("type"),
            )
    elif kind == "catch_formal_parameter":
        if overrides._name(parsed, node) == name:
            types = [c for c in node.children if c.type == "catch_type"]
            single = len(types) == 1 and len(types[0].named_children) == 1
            type_node = types[0].named_children[0] if single else None
            line = node.child_by_field_name("name").end_point[0] + 1
            return line, node.parent, type_node
    elif kind == "formal_parameter" and overrides._name(parsed, node) == name:
        lambda_node = node.parent.parent if node.parent is not None else None
        if lambda_node is not None and lambda_node.type == "lambda_expression":
            line = node.end_point[0] + 1
            return line, lambda_node, node.child_by_field_name("type")
    return None


def receiver_field_name(qualifier: str) -> str | None:
    """字段线索的字段名：``x`` 或 ``this.x``；不是单个标识符时为 None。"""
    name = qualifier.removeprefix("this.")
    return name if name.isidentifier() else None
