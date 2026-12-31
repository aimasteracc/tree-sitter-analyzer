"""#1743：按接收者的声明类型绑定 Java 调用 ``x.m()``（虚分派的静态目标）。

提取器给 ``x`` 记下声明类型（``java_receiver_hints.py``）。这里：

1. 在调用文件的 Java 上下文里把类型名解析为项目类：同文件（含嵌套类）、单类型导入、
   同包、按需导入（``import a.b.*``），以及 ``Outer.Inner`` 限定名；
2. 在该类上找 ``m``；没有就沿项目祖先（``extends`` / ``implements``，深度优先）找，
   恰有一个定义时绑定。

结果是 RFC-0038 的 ``annotated_receiver`` 绑定：声明类型上的定义是确定目标，其子类型
中的覆写由调用图记为可能目标（``NAME_ONLY_INBOUND``），从不省略。

以下情形不绑定（返回 None，回到原有级联）：类型解析不到项目类（JDK / 第三方 /
类型变量）；``m`` 在该类上有多个重载；祖先链上有解析不到的基类型而类本身没有
声明 ``m``；不同祖先分支各有一个 ``m``。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..cached_annotated_binding import ANNOTATED_RECEIVER
from ._java_scope import MAX_DEPTH, add_class_span, resolve_hint_type, scope_table

if TYPE_CHECKING:
    from . import ResolvedCallee
    from ._context import ResolverContext
    from ._java_context import JavaResolverContext
    from ._java_scope import ClassSpan, FileScopes

#: 与 Python 注解绑定相同的置信度（声明类型同样不保证运行时类型）。
JAVA_TYPED_CONFIDENCE = 0.8
_MAX_DEPTH = MAX_DEPTH

ClassKey = tuple[str, str]  # (文件, 类名)


@dataclass
class JavaTypeIndex:
    """Java 类、基类型与方法定义（每个解析上下文构建一次）。"""

    #: 文件 -> 类名 -> 基类型名（``extends`` 与 ``implements``，源码中的写法）。
    classes: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    #: (文件, 类) -> 方法名 -> [(定义行, 符号 id)]
    methods: dict[ClassKey, dict[str, list[tuple[int, int]]]] = field(
        default_factory=dict
    )
    #: (文件, 类) -> ``extends`` 的类名（#1880：只有类有；旧索引没有此证据）。
    superclasses: dict[ClassKey, str] = field(default_factory=dict)
    # 仅一跳视图绑定本次请求的文件读取器，全图已经加载全部证据。
    prepare_file: Callable[[str], None] | None = None
    # 只含固定形参的静态方法，按索引中的符号编号取形参个数。
    static_arities: dict[int, int] = field(default_factory=dict)

    # 只在静态调用已命中唯一重载时检查调用点所在类及所有外围类。
    declared_types: dict[str, set[str]] = field(default_factory=dict)
    fields: dict[ClassKey, set[str]] = field(default_factory=dict)
    parent_scopes: dict[str, list[tuple[int, int, list[str]]]] = field(
        default_factory=dict
    )
    # #2218：每个文件的类行范围（只在索引时加载），调用点据此判断类型名的作用域。
    class_spans: dict[str, list[ClassSpan]] = field(default_factory=dict)
    scope_tables: dict[str, FileScopes | None] = field(default_factory=dict)
    top_level: dict[str, list[tuple[str, int]]] | None = None

    def register_class(self, file_path: str, name: str, symbol: dict[str, Any]) -> None:
        self.classes.setdefault(file_path, {})[name] = [
            str(parent) for parent in symbol.get("parents") or []
        ]
        self.fields[(file_path, name)] = set(symbol.get("java_fields") or ())
        if parents := self.classes[file_path][name]:
            self.parent_scopes.setdefault(file_path, []).append(
                (
                    int(symbol.get("line") or 0),
                    int(symbol.get("end_line") or 0),
                    parents,
                )
            )
        if symbol.get("superclass"):
            self.superclasses[(file_path, name)] = str(symbol["superclass"])

    def methods_for(self, cls: ClassKey) -> dict[str, list[tuple[int, int]]]:
        if self.prepare_file is not None:
            self.prepare_file(cls[0])
        return self.methods.get(cls, {})


def java_type_index(ctx: ResolverContext) -> JavaTypeIndex:
    cached = getattr(ctx, "_java_type_index", None)
    if isinstance(cached, JavaTypeIndex):
        return cached
    index = JavaTypeIndex()
    cache = getattr(ctx, "cache", None)
    if cache is not None:
        try:
            _load(cache.get_conn(), index)
        except Exception:  # nosec B110 — 缺表：没有类型证据，不绑定。
            index = JavaTypeIndex()
    ctx._java_type_index = index  # type: ignore[attr-defined]  # noqa: SLF001
    return index


def _load(conn: Any, index: JavaTypeIndex) -> None:
    by_position: dict[tuple[str, str, int], int] = {}
    duplicates: set[tuple[str, str, int]] = set()
    for row in conn.execute(
        "SELECT id, name, file_path, line FROM ast_symbol_rows WHERE kind IN ('method', 'function')"
    ):
        position = (str(row[2]), str(row[1]), int(row[3] or 0))
        if position in by_position:
            duplicates.add(position)
        by_position[position] = int(row[0])
    for file_path, symbols_json in conn.execute(
        "SELECT file_path, symbols_json FROM ast_index WHERE language = 'java'"
    ):
        try:
            symbols = json.loads(symbols_json).get("symbols", [])
        except (TypeError, ValueError, AttributeError):
            continue
        for symbol in symbols:
            kind = symbol.get("kind")
            name = str(symbol.get("name") or "")
            if kind in ("class", "enum") and name:
                index.declared_types.setdefault(file_path, set()).add(name)
                index.register_class(file_path, name, symbol)
                add_class_span(index.class_spans, file_path, symbol)
            elif kind in ("method", "function") and name and symbol.get("class"):
                line = int(symbol.get("line") or 0)
                sym_id = by_position.get((file_path, name, line))
                if sym_id is None:
                    continue
                key = (file_path, str(symbol["class"]))
                arity = symbol.get("java_static_arity")
                # 同一行同名声明可能分属不同的类，不能把形参个数记到另一声明上。
                if (
                    type(arity) is int
                    and arity >= 0
                    and (file_path, name, line) not in duplicates
                ):
                    index.static_arities[sym_id] = arity
                index.methods.setdefault(key, {}).setdefault(name, []).append(
                    (line, sym_id)
                )


def _static_owner(
    ctx: ResolverContext, row: Any, target: ResolvedCallee, receiver: str
) -> str | None:
    """限定类名必须与目标路径一致。裸调用仅采信本类无继承的静态方法。"""
    caller = row["caller_file"]
    if target.resolution == "local":
        if receiver or target.resolved_file != caller:
            return None
        index = java_type_index(ctx)
        owners = [
            owner
            for owner, parents in index.classes.get(caller, {}).items()
            if not parents
            for line, sid in index.methods_for((caller, owner)).get(
                row["caller_name"], []
            )
            if line == row["caller_line"] and sid in index.static_arities
        ]
        return owners[0] if len(owners) == 1 else None
    java = ctx.lang_context("java")
    if not receiver or java is None or (caller, receiver) in java.ambiguous_imports:
        return None
    # 文件内的成员类型和局部类型可以遮蔽导入。无法划清作用域时保留候选。
    if receiver.partition(".")[0] in java_type_index(ctx).declared_types.get(
        caller, ()
    ):
        return None
    fqn = receiver
    if "." not in receiver:
        package = java.file_package.get(caller, "")
        fqn = java.simple_to_fqn_by_file.get(caller, {}).get(
            receiver, f"{package}.{receiver}" if package else receiver
        )
    if fqn in java.ambiguous_types or java.fqn_to_file.get(fqn) != target.resolved_file:
        return None
    return fqn.rpartition(".")[2]


# JDK 21 中没有字段和父接口的标记接口。只认全限定名或显式单类型导入。
_FIELDLESS_MARKERS = frozenset(
    {"java.util.EventListener", "java.io.Serializable", "java.lang.Cloneable"}
)


def _may_inherit_field(
    file: str,
    parents: list[str],
    name: str,
    java: JavaResolverContext,
    index: JavaTypeIndex,
) -> bool:
    """父类或接口证据缺失、冲突或存在同名字段时，不能认定接收者是类名。"""
    pending = [(file, parent, 0) for parent in parents]
    # 同一祖先仅在更深路径上重查。菱形继承不重复展开，循环最终触及深度上限。
    depths: dict[ClassKey, int] = {}
    while pending:
        file, parent, depth = pending.pop()
        key = resolve_type(parent, file, java, index)
        if key is None:
            qualified = java.simple_to_fqn_by_file.get(file, {}).get(parent, parent)
            if (
                qualified in _FIELDLESS_MARKERS
                and (file, parent) not in java.ambiguous_imports
            ):
                continue
            return True
        if depth >= _MAX_DEPTH or (file, parent) in java.ambiguous_imports:
            return True
        path, owner = key
        package = java.file_package.get(path, "")
        fqn = f"{package}.{owner}" if package else owner
        if (
            fqn in java.ambiguous_types
            or name in index.fields[key]
            or name in index.declared_types.get(path, ())
        ):
            return True
        if depth > depths.get(key, -1):
            depths[key] = depth
            pending.extend(
                (path, base, depth + 1) for base in index.classes[path][owner]
            )
    return False


def resolve_static_overload(
    ctx: ResolverContext, row: Any, target: ResolvedCallee
) -> ResolvedCallee:
    """仅在类型和静态重载都唯一时把文件级目标细化到定义行。"""
    try:
        facts = json.loads(row["metadata"] or "{}")
    except (ValueError, TypeError):
        return target
    count = facts.get("argument_count") if isinstance(facts, dict) else None
    if type(count) is not int or count < 0:
        return target
    receiver, _, name = (row["callee_full"] or row["callee_name"]).rpartition(".")
    owner = _static_owner(ctx, row, target, receiver)
    if not owner:
        return target
    index = java_type_index(ctx)
    key = (target.resolved_file, owner)
    methods = index.methods_for(key).get(name, [])
    # 不跨过不明签名、可变参数、实例方法或同一行的重复定义。
    if (
        len(methods) < 2
        or len({line for line, _ in methods}) != len(methods)
        or any(sid not in index.static_arities for _, sid in methods)
    ):
        return target
    matches = [
        (line, sid) for line, sid in methods if index.static_arities[sid] == count
    ]
    if len(matches) != 1:
        return target
    if receiver:
        java = ctx.lang_context("java")
        caller = row["caller_file"]
        for start, end, parents in index.parent_scopes.get(caller, ()):
            if start <= row["line"] <= end and (
                java is None
                or _may_inherit_field(
                    caller, parents, receiver.partition(".")[0], java, index
                )
            ):
                return target
    from . import ResolvedCallee

    line, symbol_id = matches[0]
    return ResolvedCallee(
        symbol_id, target.resolution, target.resolved_file, java_static_method_line=line
    )


def resolve_type(
    name: str, file_path: str, jctx: JavaResolverContext, index: JavaTypeIndex
) -> ClassKey | None:
    """Java 类型名在 ``file_path`` 中指向的项目类；不是项目类时为 None。"""
    name = name.split("<", 1)[0].strip()
    if not name:
        return None
    if "." in name:
        target = jctx.fqn_to_file.get(name)
        simple = name.rsplit(".", 1)[1]
        if target and simple in index.classes.get(target, {}):
            return (target, simple)
        head, _, rest = name.partition(".")
        outer = resolve_type(head, file_path, jctx, index)
        if outer is None or "." in rest:
            return None
        return (outer[0], rest) if rest in index.classes.get(outer[0], {}) else None
    if name in index.classes.get(file_path, {}):
        return (file_path, name)
    imported = jctx.simple_to_fqn_by_file.get(file_path, {}).get(name)
    if imported:
        target = jctx.fqn_to_file.get(imported)
        if target and name in index.classes.get(target, {}):
            return (target, name)
        return None  # 导入的是项目外的类型
    package = jctx.file_package.get(file_path, "")
    candidates = []
    if package:
        candidates.append(f"{package}.{name}")
    candidates += [
        f"{pkg}.{name}" for pkg in jctx.wildcard_pkgs_by_file.get(file_path, [])
    ]
    found = {
        (target, name)
        for fqn in candidates
        if (target := jctx.fqn_to_file.get(fqn))
        and name in index.classes.get(target, {})
    }
    return found.pop() if len(found) == 1 else None


def find_method(
    cls: ClassKey,
    method: str,
    jctx: JavaResolverContext,
    index: JavaTypeIndex,
    depth: int = 0,
) -> tuple[str, int, str, int] | None:
    """``(定义文件, 符号 id, 所属类, 定义行)``；无法唯一确定时为 None。"""
    if depth > _MAX_DEPTH:
        return None
    own = index.methods_for(cls).get(method)
    if own is not None:
        if len(own) != 1:
            return None  # 重载：调用的是哪一个取决于实参类型
        line, sym_id = own[0]
        return (cls[0], sym_id, cls[1], line)
    # #1880：超类链上的类声明了该方法时，它胜过任何接口方法（Java 的 class wins），
    # 项目外的接口也不会带来项目方法，因此不必因它放弃；项目内的接口仍照常比对。
    in_chain = _superclass_hit(cls, method, jctx, index, depth) is not None
    superclass = index.superclasses.get(cls)
    found: set[tuple[str, int, str, int]] = set()
    for parent in index.classes.get(cls[0], {}).get(cls[1], []):
        resolved = resolve_type(parent, cls[0], jctx, index)
        if resolved is None:
            if in_chain and parent != superclass:
                continue  # 项目外的接口：超类链上的方法胜出
            return None  # 基类型在项目外：方法可能来自它
        hit = find_method(resolved, method, jctx, index, depth + 1)
        if hit is not None:
            found.add(hit)
        elif _declares_anywhere(resolved, method, jctx, index, depth + 1):
            return None  # 祖先里有该名字但无法唯一确定（重载 / 外部基类型）
    return found.pop() if len(found) == 1 else None


def _superclass_hit(
    cls: ClassKey,
    method: str,
    jctx: JavaResolverContext,
    index: JavaTypeIndex,
    depth: int,
) -> tuple[str, int] | None:
    """#1880：沿 ``extends`` 类链（不含接口）找到的唯一 ``method`` 定义；否则 None。"""
    current = cls
    while depth <= _MAX_DEPTH:
        superclass = index.superclasses.get(current)
        if superclass is None:
            return None
        resolved = resolve_type(superclass, current[0], jctx, index)
        if resolved is None:
            return None
        own = index.methods_for(resolved).get(method)
        if own is not None:
            return (resolved[0], own[0][1]) if len(own) == 1 else None
        current = resolved
        depth += 1
    return None


def ancestor_may_declare(
    cls: ClassKey,
    method: str,
    jctx: JavaResolverContext,
    index: JavaTypeIndex,
) -> bool:
    """本类成员已加载。任一祖先同名或证据不全时，不排除继承重载。"""
    return _declares_anywhere(cls, method, jctx, index, 0, include_self=False)


def _declares_anywhere(
    cls: ClassKey,
    method: str,
    jctx: JavaResolverContext,
    index: JavaTypeIndex,
    depth: int,
    *,
    include_self: bool = True,
) -> bool:
    if depth > _MAX_DEPTH:
        return True
    if include_self and method in index.methods_for(cls):
        return True
    for parent in index.classes.get(cls[0], {}).get(cls[1], []):
        resolved = resolve_type(parent, cls[0], jctx, index)
        if resolved is None or _declares_anywhere(
            resolved, method, jctx, index, depth + 1
        ):
            return True
    return False


def load_java_call_context(
    conn: Any,
    *,
    declarations: JavaTypeIndex | None = None,
    packages: dict[str, str] | None = None,
) -> tuple[JavaTypeIndex, JavaResolverContext]:
    """从索引连接构建 Java 类型索引与解析上下文（一次构图共用）。"""
    from ._imports import ImportEntry
    from ._java_context import JavaResolverContext, build_java_context
    from ._java_imports import _PACKAGE_MARKER

    if declarations is not None:
        ctx = JavaResolverContext()
        ctx.file_package.update(
            packages
            if packages is not None
            else conn.execute(
                "SELECT file_path, module_path FROM ast_imports "
                "WHERE local_name = ? AND language = 'java' ORDER BY id",
                (_PACKAGE_MARKER,),
            )
        )
        for path, names in declarations.classes.items():
            package = ctx.file_package.get(path, "")
            for name in names:
                ctx.register_type(f"{package}.{name}" if package else name, path)
        return declarations, ctx

    index = JavaTypeIndex()
    _load(conn, index)
    file_symbols = {
        file_path: [(name, "class", 0) for name in classes]
        for file_path, classes in index.classes.items()
    }
    imports_by_file: dict[str, list[ImportEntry]] = {}
    rows = conn.execute(
        "SELECT file_path, module_path, local_name, is_star, line "
        "FROM ast_imports WHERE language = 'java'"
    ).fetchall()
    for row in rows:
        file_path = str(row[0])
        imports_by_file.setdefault(file_path, []).append(
            ImportEntry(
                file_path=file_path,
                language="java",
                module_path=str(row[1] or ""),
                local_name=str(row[2] or ""),
                is_star=bool(row[3]),
                line=int(row[4] or 0),
            )
        )
    context = build_java_context(
        imports_by_file,
        file_symbols,
        {},
        {},
        dict.fromkeys(file_symbols, "java"),
    )
    return index, context


def java_inherited_method(
    index: JavaTypeIndex,
    jctx: JavaResolverContext,
    caller_file: str,
    caller_class: str,
    method: str,
) -> tuple[str, str, int] | None:
    """#2003：外围类没有 ``method`` 时，继承链上唯一项目定义的文件、类与行。

    外围类自己的方法、重载、静态导入的同名方法都返回 None，留给既有绑定。
    """
    if index.prepare_file is not None:
        index.prepare_file(caller_file)
    if jctx.static_imports_by_file.get(caller_file, {}).get(method):
        return None
    hit = find_method((caller_file, caller_class), method, jctx, index)
    if hit is None:
        return None
    def_file, _symbol_id, owner, line = hit
    if def_file == caller_file and owner == caller_class:
        return None
    return def_file, owner, line


def resolve_java_typed_receiver(
    hint: dict[str, Any] | None,
    method: str,
    caller_file: str,
    ctx: ResolverContext,
    line: int = 0,
    callee_full: str = "",
) -> ResolvedCallee | None:
    """按声明类型绑定 ``x.method()``；无法判定时为 None。

    给出调用行 ``line`` 时按调用点的作用域解析类型名（#2218，``_java_scope``）；
    没有行号或该文件没有类范围（手工构造的索引）时按文件与包解析。
    """
    if not hint or not method or not hint.get("type"):
        return None
    jctx = ctx.lang_context("java")
    if jctx is None:
        return None
    from . import ResolvedCallee

    index = java_type_index(ctx)
    if line > 0 and scope_table(index, caller_file) is not None:
        cls = resolve_hint_type(hint, callee_full, caller_file, line, jctx, index)
    else:
        cls = resolve_type(str(hint["type"]), caller_file, jctx, index)
    if cls is None:
        return None
    bound = find_method(cls, method, jctx, index)
    if bound is None:
        return None
    def_file, sym_id, owner, line = bound
    binding = {
        "source": str(hint.get("source") or ""),
        "type": cls[1],
        "type_file": cls[0],
        "owner": owner,
        "line": line,
        "confidence": JAVA_TYPED_CONFIDENCE,
    }
    return ResolvedCallee(sym_id, ANNOTATED_RECEIVER, def_file, binding=binding)


__all__ = [
    "JavaTypeIndex",
    "find_method",
    "java_inherited_method",
    "java_type_index",
    "load_java_call_context",
    "resolve_java_typed_receiver",
    "resolve_type",
]
