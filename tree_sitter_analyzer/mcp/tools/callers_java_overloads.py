"""#2193：Java 限定名 ``C.m`` 覆盖 ``C`` 自己声明的同名重载组。

``C`` 声明多个 ``m`` 时，调用图分不出调用点调用的是哪一个重载，只把它记为同名匹配
（``NAME_ONLY_INBOUND``）；限定名 ``C.m`` 于是列出 0 个调用方，裸名却照常列出。

限定名问的是「谁调用 ``C`` 的 ``m``」，答案覆盖 ``C`` 自己声明的整组重载。同名匹配的
调用方只在接收者、文件与目标都有独立证据时才列为调用方，其余保持同名匹配：

* 组：声明文件里只有一个名为 ``C`` 的类型（索引按简单类名登记类），且源码中它是普通
  类或接口：不是枚举（隐式父类 ``java.lang.Enum`` 不在索引里，常量类体的方法记在枚举名
  下），也不是 record（生成的组件访问器不在索引里，索引把 record 记为 class）；``C`` 的祖先都
  不声明 ``m``（祖先的重载可能才是目标，项目外的祖先无从核对）；``m`` 不是
  ``java.lang.Object`` 的方法名；组内每个重载的形参个数固定（没有可变参数）且互不相同。
* 调用点（满足其一）：
  - ``C`` 自己的方法里的 ``m(...)`` / ``this.m(...)``：边已解析到声明文件（local），
    调用行最内层的类型就是 ``C``（不在嵌套类、局部类或匿名类里）；
  - 接收者的声明类型（``receiver_hint``）在调用文件中解析为同一个 ``C``，``C`` 的
    全限定名只指向一个文件，调用文件里没有同名的类型参数（类型参数会遮蔽类名），且
    调用点外围的类型没有继承同名的成员类型（继承来的成员类型会遮蔽同包的顶层类，
    ``resolve_type`` 不看它）：外围类型的父类型链里有项目外的类型、查不清的类型或
    声明了该成员类型的项目类型时，一律不用接收者类型作证据。

只有一个定义的方法不经过这里。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ...call_graph_binding import caller_file_key
from ...graph.read_interrupt import raise_if_interrupted
from ...receiver_proof import split_receiver
from ...synapse_resolver._annotated import receiver_hint_from_metadata
from ...synapse_resolver._java_typed import (
    JAVA_TYPED_CONFIDENCE,
    ancestor_may_declare,
    resolve_type,
)
from . import callers_java_overrides as overrides
from .callers_annotated import annotated_provenance
from .codegraph_relation_tool import classify_callee_resolution

#: ``java.lang.Object`` 的方法名（含 final 方法）：项目外的 Object 也可能提供同名重载。
_OBJECT_METHOD_NAMES = frozenset(
    {
        "equals",
        "hashCode",
        "toString",
        "clone",
        "finalize",
        "getClass",
        "notify",
        "notifyAll",
        "wait",
    }
)
#: 指向外围类自身的接收者：裸调用与 ``this.m()``。
_OWN_QUALIFIERS = frozenset({"", "this"})
_TYPE_KINDS = frozenset({"class", "enum"})
#: 源码中可以成组的声明：没有索引看不到的生成成员或隐式父类。
_PLAIN_DECLARATIONS = frozenset({"class_declaration", "interface_declaration"})
_EDGE_SQL = (
    "SELECT file_path, caller_name, caller_line, line, callee_full, "
    "callee_resolution, callee_resolved_file, metadata "
    "FROM edges WHERE kind = 'calls' AND callee_name = ?"
)

#: (调用行, 接收者, 解析种类, 解析文件, metadata)
_Site = tuple[int, str, str, str, Any]


@dataclass(frozen=True)
class _Group:
    """通过检查的重载组及解析接收者类型所需的 Java 上下文。"""

    file: str
    owner: str
    method: str
    #: ``C`` 的全限定名指向多个文件：声明类型无法证明是这一个 ``C``。
    ambiguous: bool
    #: 声明文件中各类型的类体 ``(起行, 止行, 是否为 C)``，含匿名类。
    spans: tuple[tuple[int, int, bool], ...]
    index: Any
    context: Any
    #: 读取并解析项目源码（``callers_java_overrides._Reader``）。
    reader: Any


def overload_group_callers(
    graph: Any,
    cache: Any,
    func_name: str,
    file_path: str | None,
    possible: list[dict[str, Any]],
    project_root: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(列为调用方的条目, 其余同名匹配)``；不是重载组或证据读不到时原样返回。"""
    if not possible or cache is None or not project_root:
        return [], possible
    try:
        group = _group(graph, cache, func_name, file_path, project_root)
        sites = {} if group is None else _sites_by_caller(cache, group.method)
    except Exception as exc:  # noqa: BLE001 — 证据读不到：不提升，保持同名匹配。
        raise_if_interrupted(exc)
        return [], possible
    if group is None:
        return [], possible
    bound: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    for entry in possible:
        key = (entry.get("file"), entry.get("name"), entry.get("line"))
        found = _bound_entry(group, entry, sites.get(key, ()))
        if found is None:
            rest.append(entry)
        else:
            bound.append(found)
    bound.sort(key=lambda item: (caller_file_key(item), item["call_site_line"]))
    return bound, rest


def merge_group_callers(
    callers: list[dict[str, Any]], group_callers: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """按调用方身份 ``(file, name, line)`` 合并；已绑定的条目优先。

    ``possible_callers_of`` 按单个目标排除已确定的调用方，不按整组：同一调用方可能
    对一个重载已确定、对另一个重载只是同名匹配。
    """
    bound = {_identity(caller) for caller in callers}
    extra = [caller for caller in group_callers if _identity(caller) not in bound]
    if not extra:
        return callers
    return sorted([*callers, *extra], key=caller_file_key)


def _identity(caller: dict[str, Any]) -> tuple[Any, Any, Any]:
    return caller.get("file"), caller.get("name"), caller.get("line")


def _group(
    graph: Any, cache: Any, func_name: str, file_path: str | None, project_root: str
) -> _Group | None:
    owner, _, method = func_name.rpartition(".")
    if not owner.isidentifier() or method in _OBJECT_METHOD_NAMES:
        return None
    refs = [
        ref
        for ref in graph.resolve_targets(func_name, file_path)
        if ref.receiver == owner and ref.name == method
    ]
    files = {ref.file_path for ref in refs}
    if len(refs) < 2 or len(files) != 1 or any(r.language != "java" for r in refs):
        return None
    (decl_file,) = files
    conn = cache.get_conn()
    raw = conn.execute(
        "SELECT symbols_json FROM ast_index WHERE file_path = ?", (decl_file,)
    ).fetchone()
    payload = json.loads(raw[0]) if raw else {}
    symbols = payload.get("symbols") or []
    types = [s for s in symbols if s.get("kind") in _TYPE_KINDS]
    owners = [s.get("kind") for s in types if s.get("name") == owner]
    # 枚举不成组：隐式父类 java.lang.Enum 的方法（name() 等）不在索引里，
    # 常量类体的方法又被记在枚举名下。
    if owners != ["class"]:
        return None
    reader = overrides._Reader(cache, project_root)
    (owner_line,) = [int(s.get("line") or 0) for s in types if s.get("name") == owner]
    if not _plain_declaration(reader.parse(decl_file), owner, owner_line):
        return None
    declared = [
        s
        for s in symbols
        if s.get("kind") in ("method", "function")
        and s.get("class") == owner
        and s.get("name") == method
    ]
    # 图与 symbols_json 应来自同一次索引；两者的重载对不上时不做形参分析。
    if sorted(int(s.get("line") or 0) for s in declared) != sorted(
        ref.start_line for ref in refs
    ):
        return None
    arities = [_arity(s.get("params")) for s in declared]
    if None in arities or len(set(arities)) != len(arities):
        return None
    from ...navigation_java import JavaNavigation

    nav = JavaNavigation()
    nav.directory(conn)
    index, ctx = nav.bind(conn, None)
    cls = (decl_file, owner)
    index.methods_for(cls)  # 载入声明文件：基类型与导入。
    if ancestor_may_declare(cls, method, ctx, index):
        return None
    package = ctx.file_package.get(decl_file, "")
    spans = tuple(
        (int(s.get("line") or 0), int(s.get("end_line") or 0), s.get("name") == owner)
        for s in types
    ) + tuple(
        (int(item.get("line") or 0), int(item.get("end_line") or 0), False)
        for item in payload.get("java_anonymous") or []
    )
    return _Group(
        decl_file,
        owner,
        method,
        (f"{package}.{owner}" if package else owner) in ctx.ambiguous_types,
        spans,
        index,
        ctx,
        reader,
    )


def _plain_declaration(parsed: Any, owner: str, line: int) -> bool:
    """源码里唯一名为 ``owner`` 的声明就在索引记录的行上，且是普通类或接口。

    源码读不到、解析出错或与索引对不上（文件已改动）时不成组。
    """
    if parsed is None:
        return False
    found = [
        node
        for node in overrides._type_declarations(parsed.root)
        if overrides._name(parsed, node) == owner
    ]
    return (
        len(found) == 1
        and found[0].start_point[0] + 1 == line
        and found[0].type in _PLAIN_DECLARATIONS
    )


def _type_parameter_names(parsed: Any) -> set[str]:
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


def _arity(params: Any) -> int | None:
    """与 ``java_static_arity`` 同一口径：只计固定形参，可变参数、接收者形参或语法错误为 None。"""
    if not isinstance(params, str) or not params.startswith("("):
        return None
    parsed = overrides._parse("class A_ { void m_" + params + " {} }")
    if parsed is None:
        return None
    node = next(
        (n for n in overrides._walk(parsed.root) if n.type == "formal_parameters"),
        None,
    )
    if node is None:
        return None
    found = [child for child in node.named_children if not child.is_extra]
    if not all(child.type == "formal_parameter" for child in found):
        return None
    return len(found)


def _sites_by_caller(cache: Any, method: str) -> dict[tuple[Any, ...], list[_Site]]:
    sites: dict[tuple[Any, ...], list[_Site]] = {}
    for row in cache.get_conn().execute(_EDGE_SQL, (method,)).fetchall():
        path, caller, caller_line, line, full, resolution, resolved, metadata = row
        key = (str(path), str(caller or ""), int(caller_line or 0))
        qualifier = split_receiver(str(full or method))[0]
        site = (int(line or 0), qualifier, str(resolution or ""), str(resolved or ""))
        sites.setdefault(key, []).append((*site, metadata))
    return sites


def _bound_entry(
    group: _Group, entry: dict[str, Any], sites: Any
) -> dict[str, Any] | None:
    """第一个有证据的调用点对应的调用方条目；没有时为 None。"""
    caller_file = str(entry.get("file") or "")
    for line, qualifier, resolution, resolved, metadata in sorted(
        sites, key=lambda site: site[0]
    ):
        provenance: dict[str, Any] | None = None
        if qualifier in _OWN_QUALIFIERS:
            if (
                resolution == "local"
                and resolved == group.file == caller_file
                and _innermost_is_owner(group, line)
            ):
                provenance = {}
        else:
            hint = receiver_hint_from_metadata(metadata)
            if hint is not None and _hint_is_owner(group, hint, caller_file, line):
                provenance = annotated_provenance(
                    {
                        "type": group.owner,
                        "source": hint.get("source"),
                        "confidence": JAVA_TYPED_CONFIDENCE,
                    }
                )
        if provenance is None:
            continue
        resolution, resolved_file = classify_callee_resolution(
            group.method, group.file, caller_file
        )
        caller = {k: v for k, v in entry.items() if k != "match"}
        return {
            **caller,
            "callee_resolution": resolution,
            "callee_resolved_file": resolved_file,
            **provenance,
            "call_site_line": line,
        }
    return None


def _innermost_is_owner(group: _Group, line: int) -> bool:
    """调用行最内层的类型（含匿名类）是 ``C`` 本身。"""
    enclosing = [span for span in group.spans if span[0] <= line <= span[1]]
    if not enclosing:
        return False
    size = min(end - start for start, end, _ in enclosing)
    innermost = [span for span in enclosing if span[1] - span[0] == size]
    return len(innermost) == 1 and innermost[0][2]


def _enclosing_bodies(parsed: Any, line: int) -> list[Any]:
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


def _member_type_may_shadow(
    group: _Group, parsed: Any, caller_file: str, line: int, name: str
) -> bool:
    """调用点外围的类型继承了成员类型 ``name``，或继承关系查不清。

    继承来的成员类型遮蔽同包的顶层类型，``resolve_type`` 不看它。项目外的父类型
    （含 JDK 类型）无从核对其成员类型，同样当作可能遮蔽。
    """
    closure = group.reader.closure(caller_file, _enclosing_bodies(parsed, line))
    if isinstance(closure, str):
        return True
    for file, node in closure:
        if file == overrides._JDK:
            return True
        found = group.reader.parse(file)
        if found is None or any(
            member.type in overrides._ALL_TYPE_DECLARATIONS
            and overrides._name(found, member) == name
            for member in overrides._members(node)
        ):
            return True
    return False


def _hint_is_owner(
    group: _Group, hint: dict[str, Any], caller_file: str, line: int
) -> bool:
    """接收者的声明类型在调用文件中解析为 ``C``，且没有被同名的类型参数或继承来的成员类型遮蔽。"""
    type_name = hint.get("type")
    if group.ambiguous or not isinstance(type_name, str) or not type_name:
        return False
    # 线索不记录类型参数：``<G extends H> m(G g)`` 的 ``g`` 仍记为类型 ``G``。
    parsed = group.reader.parse(caller_file)
    head = type_name.split(".")[0]
    if parsed is None or head in _type_parameter_names(parsed):
        return False
    if _member_type_may_shadow(group, parsed, caller_file, line, head):
        return False
    group.index.prepare_file(caller_file)
    resolved = resolve_type(type_name, caller_file, group.context, group.index)
    return bool(resolved == (group.file, group.owner))


__all__ = ["merge_group_callers", "overload_group_callers"]
