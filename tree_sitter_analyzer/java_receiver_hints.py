"""#1743：Java 调用 ``x.m()`` 的接收者声明类型（交给 Synapse 按静态类型绑定）。

Java 的变量都有声明类型：形参、局部变量、增强 for 变量、catch 参数与外围类的字段。
这里在提取时为接收者是 ``x`` 或 ``this.x`` 的调用写下 ``receiver_hint``
（``{"type": "Gson", "source": "param"}``），解析阶段再把类型名解析为项目类、在
类及其项目祖先上找方法（``synapse_resolver/_java_typed.py``）。

只记录能确定的类型：

* 基本类型、数组、``var``、通配与类型变量以外的引用类型；泛型去掉类型实参
  （``TypeAdapter<T>`` 记为 ``TypeAdapter``），限定名保留（``JsonReader.Token``）；
* 同一方法里同名变量以不同类型声明（不同块中的同名局部）时不记录；
* 局部 / 形参遮蔽字段；``this.x`` 只看字段；
* 外围类由内到外：内部类与匿名类的字段遮蔽外层类的同名字段。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

#: 不是引用类型的类型节点。
_NON_REFERENCE_TYPES = frozenset(
    {
        "integral_type",
        "floating_point_type",
        "boolean_type",
        "void_type",
        "array_type",
    }
)
#: 不进入的嵌套作用域（它们的方法各自是函数定义）。
_NESTED_SCOPES = frozenset({"class_body", "interface_body", "enum_body"})
_IDENT = re.compile(r"^[A-Za-z_$][\w$]*$")
_THIS_FIELD = re.compile(r"^this\.([A-Za-z_$][\w$]*)$")
#: 冲突标记：同名变量有多个不同的声明类型。
_CONFLICT = ""

Hint = dict[str, str]


def _text(node: Any) -> str:
    raw = node.text
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)


def declared_type(type_node: Any) -> str | None:
    """类型节点的规范名；不可作为接收者类型（基本类型、数组、``var``）时为 None。"""
    if type_node is None or type_node.type in _NON_REFERENCE_TYPES:
        return None
    node = type_node
    if node.type == "generic_type":
        node = next(
            (
                child
                for child in node.children
                if child.type in ("type_identifier", "scoped_type_identifier")
            ),
            None,
        )
        if node is None:
            return None
    if node.type not in ("type_identifier", "scoped_type_identifier"):
        return None
    name = re.sub(r"<[^<>]*>", "", _text(node)).replace(" ", "")
    if name == "var" or not all(_IDENT.match(part) for part in name.split(".")):
        return None
    return name


def _record(names: dict[str, str], name: str, type_name: str | None) -> None:
    if not name or type_name is None:
        if name:
            names[name] = _CONFLICT
        return
    previous = names.get(name)
    names[name] = type_name if previous in (None, type_name) else _CONFLICT


def _declarators(node: Any) -> list[str]:
    return [
        _text(name)
        for declarator in node.children_by_field_name("declarator")
        if (name := declarator.child_by_field_name("name")) is not None
    ]


def _parameter_types(func_node: Any) -> dict[str, str]:
    """方法形参和记录组件共用同一声明语法，包括可变长参数。"""
    params: dict[str, str] = {}
    params_node = func_node.child_by_field_name("parameters")
    for child in params_node.children if params_node is not None else ():
        if child.type in ("formal_parameter", "spread_parameter"):
            name = child.child_by_field_name("name")
            if name is None:
                name = next(
                    (
                        c.child_by_field_name("name")
                        for c in child.children
                        if c.type == "variable_declarator"
                    ),
                    None,
                )
            type_node = child.child_by_field_name("type")
            if child.type == "spread_parameter":
                type_node = None  # ``T... xs`` 是数组
            if name is not None:
                _record(params, _text(name), declared_type(type_node))
    return params


def method_variables(func_node: Any) -> tuple[dict[str, str], dict[str, str]]:
    """``(形参, 局部)``：名字 -> 声明类型（冲突为空串）。"""
    params = _parameter_types(func_node)
    locals_: dict[str, str] = {}
    body = func_node.child_by_field_name("body")
    if body is not None:
        _collect_locals(body, locals_)
    return params, locals_


def _collect_locals(node: Any, out: dict[str, str]) -> None:
    # 生成文件的方法体可以深过递归上限（#1993）。显式栈，嵌套作用域仍不进入。
    stack: list[Any] = [node]
    while stack:
        current = stack.pop()
        children = list(current.children)
        for child in reversed(children):
            kind = child.type
            if kind in _NESTED_SCOPES:
                continue
            if kind == "local_variable_declaration":
                type_name = declared_type(child.child_by_field_name("type"))
                for name in _declarators(child):
                    _record(out, name, type_name)
            elif kind == "enhanced_for_statement":
                name = child.child_by_field_name("name")
                if name is not None:
                    _record(
                        out,
                        _text(name),
                        declared_type(child.child_by_field_name("type")),
                    )
            elif kind in ("instanceof_expression", "resource"):
                if (name := child.child_by_field_name("name")) is not None:
                    _record(out, _text(name), None)
            elif kind in ("type_pattern", "record_pattern_component"):
                for part in child.named_children:
                    if part.type == "identifier":
                        _record(out, _text(part), None)
            elif kind == "catch_formal_parameter":
                name = child.child_by_field_name("name")
                catch_types = [c for c in child.children if c.type == "catch_type"]
                type_name = None
                if len(catch_types) == 1 and len(catch_types[0].named_children) == 1:
                    type_name = declared_type(catch_types[0].named_children[0])
                if name is not None:
                    _record(out, _text(name), type_name)
            elif kind == "lambda_expression":
                params = child.child_by_field_name("parameters")
                for param in params.children if params is not None else ():
                    if param.type == "identifier":
                        _record(out, _text(param), None)  # 推断类型：未知
                    elif param.type == "formal_parameter":
                        pname = param.child_by_field_name("name")
                        if pname is not None:
                            _record(
                                out,
                                _text(pname),
                                declared_type(param.child_by_field_name("type")),
                            )
                if params is not None and params.type == "identifier":
                    _record(out, _text(params), None)
            stack.append(child)


def class_fields(class_body: Any) -> dict[str, str]:
    """类体中直接声明的字段：名字 -> 声明类型（冲突为空串）。"""
    fields: dict[str, str] = {}
    children = list(class_body.children)
    if class_body.type == "enum_body":
        for section in class_body.named_children:
            if section.type == "enum_body_declarations":
                children.extend(section.named_children)
            elif section.type == "enum_constant":
                for constant in section.children_by_field_name("name"):
                    _record(fields, _text(constant), None)
    owner = class_body.parent
    if owner is not None and owner.type == "record_declaration":
        for component in _parameter_types(owner):
            _record(fields, component, None)
    for child in children:
        if child.type in ("field_declaration", "constant_declaration"):
            type_name = declared_type(child.child_by_field_name("type"))
            for name in _declarators(child):
                _record(fields, name, type_name)
    return fields


def enclosing_fields(func_node: Any) -> list[dict[str, str]]:
    """由内到外每个外围类体（含匿名类）的字段表。"""
    scopes: list[dict[str, str]] = []
    node = func_node.parent
    while node is not None:
        if node.type in _NESTED_SCOPES:
            scopes.append(class_fields(node))
        node = node.parent
    return scopes


def _declared_type_parameters(node: Any) -> list[str]:
    """``node`` 自己声明的类型参数名（``<G extends H>`` 里的 ``G``）。"""
    type_params = node.child_by_field_name("type_parameters")
    if type_params is None:
        return []
    return [
        _text(part)
        for param in type_params.named_children
        for part in param.named_children
        if part.type == "type_identifier"
    ]


def enclosing_type_parameters(func_node: Any) -> frozenset[str]:
    """函数本身与所有外围声明的类型参数名。

    静态嵌套类实际看不到外层类的类型参数；这里一并计入，宁可少记线索，也不把类型变量
    绑到同名的项目类（#2217）。
    """
    names: set[str] = set()
    node = func_node
    while node is not None:
        names.update(_declared_type_parameters(node))
        node = node.parent
    return frozenset(names)


def enclosing_field_type_parameters(func_node: Any) -> list[frozenset[str]]:
    """与 ``enclosing_fields`` 一一对应：字段声明处（类体所属声明）作用域内的类型参数名。

    字段类型在字段声明处解析，不在调用它的方法里解析（#2217）。
    """
    scopes: list[frozenset[str]] = []
    node = func_node.parent
    while node is not None:
        if node.type in _NESTED_SCOPES:
            scopes.append(enclosing_type_parameters(node.parent))
        node = node.parent
    return scopes


@dataclass(frozen=True)
class JavaReceiverHintScope:
    """``_extract_recursive`` 的接收者线索作用域（与 Python 的 ``_ReceiverHintScope`` 同接口）。"""

    params: dict[str, str] = field(default_factory=dict)
    locals: dict[str, str] = field(default_factory=dict)
    fields: tuple[dict[str, str], ...] = ()
    # 字段初始化器没有方法作用域。没有核对外围类型前，不把限定名当作确定的类。
    unverified_scope: bool = True
    static_members: frozenset[str] = frozenset()
    # 函数作用域内的类型参数名（方法、构造器与所有外围类型）：判断形参与局部变量的类型。
    type_parameters: frozenset[str] = frozenset()
    # 与 ``fields`` 一一对应：各字段声明处作用域内的类型参数名：判断字段的类型。
    field_type_parameters: tuple[frozenset[str], ...] = ()

    @classmethod
    def for_program(cls, root: Any) -> JavaReceiverHintScope:
        """保留导入语法中的 static 信息，通配时不能排除同名字段。"""
        members: set[str] = set()
        for node in root.named_children:
            if node.type != "import_declaration" or not any(
                part.type == "static" for part in node.children
            ):
                continue
            for part in node.named_children:
                if part.type == "asterisk":
                    members.add("*")
                elif part.type == "scoped_identifier":
                    members.update(
                        _text(n) for n in part.children_by_field_name("name")
                    )
        return cls(static_members=frozenset(members))

    def shadows_type(self, name: str) -> bool:
        """同名变量即便没有可用的类型线索，也不能当成导入类。"""
        return (
            self.unverified_scope
            or "*" in self.static_members
            or name in self.static_members
            or name in self.params
            or name in self.locals
            or any(name in scope for scope in self.fields)
        )

    def for_function(self, func_node: Any) -> JavaReceiverHintScope:
        params, locals_ = method_variables(func_node)
        # 匿名类可能从未入库的父类继承字段。具名类在解析阶段核对祖先。
        owner = func_node
        while owner is not None and owner.type != "object_creation_expression":
            # 局部类可以捕获外层方法或构造器的变量，不能仅检查当前方法。
            if owner is not func_node and owner.type in (
                "method_declaration",
                "constructor_declaration",
                "compact_constructor_declaration",
                "lambda_expression",
                "static_initializer",
            ):
                break
            # 方法和外围类型的类型参数也能遮蔽单类型导入。
            for name in _declared_type_parameters(owner):
                _record(locals_, name, None)
            owner = owner.parent
        return JavaReceiverHintScope(
            params,
            locals_,
            tuple(enclosing_fields(func_node)),
            owner is not None,
            self.static_members,
            enclosing_type_parameters(func_node),
            tuple(enclosing_field_type_parameters(func_node)),
        )

    def hint_for(
        self, receiver: str | None, enclosing_class: str | None
    ) -> Hint | None:
        return self._declared_hint(receiver)

    def _declared_hint(self, receiver: str | None) -> Hint | None:
        if not receiver:
            return None
        this_field = _THIS_FIELD.match(receiver)
        if this_field is not None:
            return self._field(this_field.group(1))
        if not _IDENT.match(receiver):
            return None
        for source, names in (("local", self.locals), ("param", self.params)):
            if receiver in names:
                type_name = names[receiver]
                # #2217：声明类型是函数作用域内的类型参数时，它不是同名的项目类。
                if not type_name or self._is_type_parameter(
                    type_name, self.type_parameters
                ):
                    return None
                shadowed = self._lookup_field(receiver)
                # 字段没有可用类型（基本类型、冲突）时与改动前一样，不阻止局部的线索。
                if (
                    source == "local"
                    and shadowed
                    and shadowed[0]
                    and shadowed[0] != type_name
                ):
                    # 声明之前的 ``x`` 指向同名字段：无法按位置区分时不记录。
                    return None
                return {"type": type_name, "source": source}
        return self._field(receiver)

    @staticmethod
    def _is_type_parameter(type_name: str, type_parameters: frozenset[str]) -> bool:
        return type_name.split(".", 1)[0] in type_parameters

    def _lookup_field(self, name: str) -> tuple[str, bool] | None:
        """最内层的同名字段：``(声明类型, 该类型是否为字段声明处的类型参数)``。

        字段类型在字段声明处的作用域里判断，不看调用它的方法（#2217）。声明类型为空串
        （基本类型、冲突）时不是可用类型；没有同名字段时为 None。
        """
        for index, scope in enumerate(self.fields):
            if name in scope:
                type_name = scope[name]
                declared_in = (
                    self.field_type_parameters[index]
                    if index < len(self.field_type_parameters)
                    else frozenset()
                )
                return type_name, self._is_type_parameter(type_name, declared_in)
        return None

    def _field(self, name: str) -> Hint | None:
        found = self._lookup_field(name)
        if found is None or not found[0] or found[1]:
            return None
        return {"type": found[0], "source": "field"}


def anonymous_subclasses(root: Any) -> list[dict[str, Any]]:
    """``new T(...) { ... }`` 的匿名子类：``{base, line, end_line}``（类体的行范围）。

    匿名类没有名字，也没有 ``extends`` 边；其中的方法覆写 ``T`` 的方法，``this.m()``
    （以及裸调用 ``m()``）可能分派到它们（#1743）。
    """
    out: list[dict[str, Any]] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "object_creation_expression":
            body = next((c for c in node.children if c.type == "class_body"), None)
            base = declared_type(node.child_by_field_name("type"))
            if body is not None and base:
                out.append(
                    {
                        "base": base.rsplit(".", 1)[-1],
                        "line": body.start_point[0] + 1,
                        "end_line": body.end_point[0] + 1,
                    }
                )
        stack.extend(node.children)
    out.sort(key=lambda item: (item["line"], item["end_line"], item["base"]))
    return out


__all__ = [
    "JavaReceiverHintScope",
    "anonymous_subclasses",
    "class_fields",
    "declared_type",
    "enclosing_field_type_parameters",
    "enclosing_fields",
    "enclosing_type_parameters",
    "method_variables",
]
