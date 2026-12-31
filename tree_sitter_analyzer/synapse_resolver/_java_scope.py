"""#2218：按调用点的词法作用域解析 Java 类型名（只用索引里已有的类行范围、基类型与字段名）。

``resolve_type`` 只看文件和包，不看调用点在哪个类里。单一定义的类型绑定在索引时把边存下，
所以它把下面三种情形绑到了别的类上：

1. 继承来的成员类型：``class T extends Base`` 里的 ``G`` 是 ``Base.G``，不是同包的顶层 ``G``；
2. 不在作用域内的嵌套同名类：同文件 / 同包里别的类的 ``Holder.G`` 不是 ``T`` 里的 ``G``
   （嵌套类也登记为 ``包.G``，同包与导入的查找不能把它当成顶层类）；
3. 继承来的字段遮蔽外层字段：``Inner extends Base`` 里的 ``g`` 是 ``Base.g``，不是外层的 ``g``。

这里由内向外走调用点的外围类：类自己声明的成员类型先于继承来的；继承来的成员类型（情形 1）
和继承来的字段（情形 3）不去绑，返回 None 回到原有级联。再依次是同文件顶层类、单类型导入、
同包、按需导入，同包与按需导入只认顶层类（情形 2）。

限定名 ``p.G``：调用点看得见叫 ``p`` 的类型时只按类型解析（JLS 6.4.2，类型遮蔽同名的包）。

导入与限定名按规范名 ``包.顶层类.成员类`` 解析，嵌套类也能找到（#2221）。

已知限制（不新增拒绝，也不内置 JDK 成员表）：基类型确定不是项目类型（导入的是项目外的类，
或调用点看得见的范围里没有这个名字的项目类型，如 java.lang）时，它可能带来的同名成员类型
或字段看不见，按原来的办法绑定；查不清（解析不唯一、位置不明）时返回 None。项目别处
看不见的同名类不算数（#2221：大仓库里同名类很多）。匿名类里声明的字段不绑。
局部类的捕获变量、声明在形参之后的局部类也不在这里处理。位置信息不足以分清嵌套时
（同一行上的多个类声明）返回 None，不猜。
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._java_context import JavaResolverContext
    from ._java_typed import ClassKey, JavaTypeIndex

#: 沿基类型向上走的最大深度，与 ``_java_typed`` 的各处共用。
MAX_DEPTH = 8

#: (文件, 该文件内的类序号)
_Hit = tuple[str, int]

#: ``_lookup`` 的第三种结果：确定不是项目类型（项目外的类型，或不存在）。None 是查不清。
MISSING: _Hit = ("", -1)


@dataclass(frozen=True)
class ClassSpan:
    """``symbols_json`` 里一个类的行范围、基类型与字段名。"""

    name: str
    start: int
    end: int
    parents: tuple[str, ...] = ()
    fields: frozenset[str] = frozenset()


def add_class_span(
    spans: dict[str, list[ClassSpan]], file_path: str, symbol: dict[str, Any]
) -> None:
    spans.setdefault(file_path, []).append(
        ClassSpan(
            str(symbol["name"]),
            int(symbol.get("line") or 0),
            int(symbol.get("end_line") or 0),
            tuple(str(parent) for parent in symbol.get("parents") or ()),
            frozenset(symbol.get("java_fields") or ()),
        )
    )


class FileScopes:
    """一个文件里类声明的嵌套关系，由行范围推出。一次构建，按调用点查询。

    两个类的范围相同，或只在边界行上交叠时分不清嵌套：记为 ``unsure``，查到它们
    就放弃（None），不影响文件里的其他类。
    """

    def __init__(self, spans: list[ClassSpan]) -> None:
        self.spans = sorted(spans, key=lambda span: (span.start, -span.end))
        self.starts = [span.start for span in self.spans]
        self.container: list[int | None] = []
        self.unsure: set[int] = set()
        self.by_name: dict[str, list[int]] = {}
        stack: list[int] = []
        for i, span in enumerate(self.spans):
            while stack and self.spans[stack[-1]].end < span.start:
                stack.pop()
            parent = stack[-1] if stack else None
            if parent is not None:
                outer = self.spans[parent]
                if span.end > outer.end or (span.start, span.end) == (
                    outer.start,
                    outer.end,
                ):
                    self.unsure.update((i, parent))
            self.container.append(parent)
            stack.append(i)
            self.by_name.setdefault(span.name, []).append(i)

    def enclosing(self, line: int) -> list[int] | None:
        """包含 ``line`` 的类，由内到外；位置不明时为 None。"""
        found: list[int] = []
        i: int | None = bisect_right(self.starts, line) - 1
        while i is not None and i >= 0:
            if self.spans[i].end >= line:
                if i in self.unsure:
                    return None
                found.append(i)
            i = self.container[i]
        return found

    def outer(self, i: int) -> list[int] | None:
        """类 ``i`` 的外围类，由内到外；位置不明时为 None。"""
        found: list[int] = []
        current: int | None = i
        while current is not None:
            if current in self.unsure:
                return None
            current = self.container[current]
            if current is not None:
                found.append(current)
        return found

    def members(self, container: int | None, name: str) -> list[int] | None:
        """直接声明在 ``container`` 里（None 为顶层）的同名类；同名类位置不明时为 None。"""
        hits: list[int] = []
        for i in self.by_name.get(name, ()):
            if i in self.unsure:
                return None
            if self.container[i] == container:
                hits.append(i)
        return hits


def scope_table(index: JavaTypeIndex, file_path: str) -> FileScopes | None:
    tables = index.scope_tables
    if file_path not in tables:
        spans = index.class_spans.get(file_path)
        tables[file_path] = FileScopes(spans) if spans else None
    return tables[file_path]


def _top_level_types(index: JavaTypeIndex) -> dict[str, list[_Hit]]:
    """类名 -> 声明它的顶层类（所有文件）。"""
    if index.top_level is None:
        found: dict[str, list[_Hit]] = {}
        for file_path in index.class_spans:
            table = scope_table(index, file_path)
            if table is None:
                continue
            for i, span in enumerate(table.spans):
                if table.container[i] is None:
                    found.setdefault(span.name, []).append((file_path, i))
        index.top_level = found
    return index.top_level


def _span_names(index: JavaTypeIndex) -> frozenset[str]:
    """项目里所有类（嵌套的、任何文件的）的名字。缓存在索引对象上，与 ``top_level`` 同样懒建。"""
    cached = getattr(index, "_span_names", None)
    if cached is None:
        cached = frozenset(
            span.name for spans in index.class_spans.values() for span in spans
        )
        index._span_names = cached  # type: ignore[attr-defined]  # noqa: SLF001
    return cached


def _package_top_level(
    package: str, name: str, jctx: JavaResolverContext, index: JavaTypeIndex
) -> list[_Hit] | None:
    """``package`` 里叫 ``name`` 的顶层类；位置不明时为 None。"""
    hits = [
        hit
        for hit in _top_level_types(index).get(name, ())
        if jctx.file_package.get(hit[0], "") == package
    ]
    for file_path, i in hits:
        table = scope_table(index, file_path)
        if table is None or i in table.unsure:
            return None
    return hits


def _lookup(
    name: str,
    file_path: str,
    chain: list[int],
    jctx: JavaResolverContext,
    index: JavaTypeIndex,
    depth: int,
) -> _Hit | None:
    """``chain``（由内到外的外围类）里看得见的叫 ``name`` 的项目类型。

    确定不是项目类型时为 ``MISSING``，查不清时为 None。
    """
    name = name.split("<", 1)[0].strip()
    table = scope_table(index, file_path)
    if not name or table is None or depth > MAX_DEPTH:
        return None
    if "." in name:
        return _lookup_qualified(name, file_path, chain, jctx, index, depth)
    for position, i in enumerate(chain):
        direct = table.members(i, name)
        if direct is None or len(direct) > 1:
            return None
        if direct:
            return (file_path, direct[0])
        # 情形 1：继承来的成员类型胜过外层和同包的同名类，这里不去绑。
        if _supertypes_declare(
            file_path,
            i,
            chain[position + 1 :],
            jctx,
            index,
            _declares_member(name),
            depth,
        ):
            return None
    tops = table.members(None, name)
    if tops is None or len(tops) > 1:
        return None
    if tops:
        return (file_path, tops[0])
    return _lookup_imported(name, file_path, jctx, index)


def _lookup_qualified(
    name: str,
    file_path: str,
    chain: list[int],
    jctx: JavaResolverContext,
    index: JavaTypeIndex,
    depth: int,
) -> _Hit | None:
    head, _, rest = name.partition(".")
    if not _may_see_type(head, file_path, chain, jctx, index, depth):
        return _canonical(name, jctx, index)
    # JLS 6.4.2：调用点看得见叫 ``head`` 的类型时，它遮蔽同名的包，只能按类型解析。
    outer = _lookup(head, file_path, chain, jctx, index, depth + 1)
    if outer is None or outer == MISSING:
        return outer  # 项目外类型的成员类型也在项目外
    if "." in rest:
        return None
    table = scope_table(index, outer[0])
    inner = table.members(outer[1], rest) if table is not None else None
    return (outer[0], inner[0]) if inner and len(inner) == 1 else None


def _may_see_type(
    name: str,
    file_path: str,
    chain: list[int],
    jctx: JavaResolverContext,
    index: JavaTypeIndex,
    depth: int,
) -> bool:
    """调用点可能看得见叫 ``name`` 的类型（查不清也算），它会遮蔽同名的包。

    来源：单类型导入（含项目外的类型）、外围类声明或继承来的成员类型、同文件顶层类、
    同包与按需导入的顶层类。别处没有导入的同名类看不见，不遮蔽包。
    """
    if jctx.simple_to_fqn_by_file.get(file_path, {}).get(name):
        return True
    if name not in _span_names(index):
        return False
    table = scope_table(index, file_path)
    if table is None:
        return True
    for position, i in enumerate(chain):
        if table.members(i, name) != [] or _supertypes_declare(
            file_path,
            i,
            chain[position + 1 :],
            jctx,
            index,
            _declares_member(name),
            depth,
        ):
            return True
    if table.members(None, name) != []:
        return True
    packages = [jctx.file_package.get(file_path, "")] + list(
        jctx.wildcard_pkgs_by_file.get(file_path, [])
    )
    return any(_package_top_level(pkg, name, jctx, index) != [] for pkg in packages)


def _canonical(
    name: str, jctx: JavaResolverContext, index: JavaTypeIndex
) -> _Hit | None:
    """规范名 ``包.顶层类.成员类…`` 指的项目类型；没有哪种切分落到项目的顶层类时为 MISSING。"""
    parts = name.split(".")
    found: list[_Hit] = []
    for cut in range(len(parts) - 1, 0, -1):
        tops = _package_top_level(".".join(parts[:cut]), parts[cut], jctx, index)
        if tops is None or len(tops) > 1:
            return None
        if not tops:
            continue
        hit = tops[0]
        for member in parts[cut + 1 :]:
            table = scope_table(index, hit[0])
            inner = table.members(hit[1], member) if table is not None else None
            if not inner or len(inner) > 1:
                return None  # 可能是继承来的成员类型，或位置不明
            hit = (hit[0], inner[0])
        found.append(hit)
    if len(found) > 1:
        return None
    return found[0] if found else MISSING


def _lookup_imported(
    name: str, file_path: str, jctx: JavaResolverContext, index: JavaTypeIndex
) -> _Hit | None:
    imported = jctx.simple_to_fqn_by_file.get(file_path, {}).get(name)
    if imported:
        # 单类型导入（含嵌套类、静态导入的成员）按规范名解析；同名的导入不止一条时查不清。
        if (file_path, name) in jctx.ambiguous_imports:
            return None
        return _canonical(imported, jctx, index)
    own = jctx.file_package.get(file_path, "")
    wildcards = list(jctx.wildcard_pkgs_by_file.get(file_path, []))
    found: set[_Hit] = set()
    for package in [own, *wildcards]:
        if not package:
            continue
        hits = _package_top_level(package, name, jctx, index)
        if hits is None:
            return None
        found.update(hits)
    if found:
        return found.pop() if len(found) == 1 else None
    # 没找到：无名包与按需导入的项目类（它的成员类型）都可能带来这个名字，排除后才是项目外。
    if not own and _package_top_level("", name, jctx, index) != []:
        return None
    if any(_canonical(w, jctx, index) != MISSING for w in wildcards):
        return None
    return MISSING


def _declares_member(name: str) -> Callable[[FileScopes, int], bool]:
    def check(table: FileScopes, i: int) -> bool:
        found = table.members(i, name)
        return found is None or bool(found)

    return check


def _declares_field(name: str) -> Callable[[FileScopes, int], bool]:
    return lambda table, i: name in table.spans[i].fields


def _supertypes_declare(
    file_path: str,
    start: int,
    outer: list[int],
    jctx: JavaResolverContext,
    index: JavaTypeIndex,
    declares: Callable[[FileScopes, int], bool],
    depth: int,
) -> bool:
    """类 ``start`` 的项目超类型闭包里有没有满足 ``declares`` 的类。

    深度用尽、查不清时算有（宁可不绑）。确定不是项目类型的基类型（MISSING）跳过：已知限制。
    """
    seen: set[_Hit] = {(file_path, start)}
    pending = [(file_path, start, outer, depth)]
    while pending:
        current, i, scope, level = pending.pop()
        if level >= MAX_DEPTH:
            return True
        table = scope_table(index, current)
        if table is None:
            return True
        for parent in table.spans[i].parents:
            hit = _lookup(parent, current, scope, jctx, index, level + 1)
            if hit is None:
                return True  # 查不清：可能是项目类型，不能当作项目外的基类型
            if hit == MISSING or hit in seen:
                continue
            seen.add(hit)
            parent_table = scope_table(index, hit[0])
            parent_outer = parent_table.outer(hit[1]) if parent_table else None
            if parent_table is None or parent_outer is None:
                return True
            if declares(parent_table, hit[1]):
                return True
            pending.append((hit[0], hit[1], parent_outer, level + 1))
    return False


def _key(hit: _Hit | None, index: JavaTypeIndex) -> ClassKey | None:
    if hit is None or hit == MISSING:
        return None
    table = scope_table(index, hit[0])
    return (hit[0], table.spans[hit[1]].name) if table is not None else None


def _receiver_field(callee_full: str) -> str:
    """``g.m`` / ``this.g.m`` 的接收者字段名。"""
    return callee_full.rpartition(".")[0].removeprefix("this.")


def resolve_hint_type(
    hint: dict[str, Any],
    callee_full: str,
    file_path: str,
    line: int,
    jctx: JavaResolverContext,
    index: JavaTypeIndex,
) -> ClassKey | None:
    """线索类型在调用点（``file_path`` 第 ``line`` 行）看得见的项目类；不确定为 None。

    字段线索的类型按字段声明处所在的类解析，外层字段若可能被内层类继承来的
    同名字段遮蔽（情形 3），也不绑；具名的外围类都没有该字段（声明在匿名类里）时同样不绑。
    调用方先确认该文件有类范围。
    """
    table = scope_table(index, file_path)
    chain = table.enclosing(line) if table is not None else None
    if table is None or chain is None:
        return None
    if hint.get("source") == "field":
        field_name = _receiver_field(callee_full)
        if not field_name:
            return None
        declaring = next(
            (
                position
                for position, i in enumerate(chain)
                if field_name in table.spans[i].fields
            ),
            None,
        )
        if declaring is None:
            return None  # 字段声明在匿名类里：看不到声明处，不猜
        for position in range(declaring):
            if _supertypes_declare(
                file_path,
                chain[position],
                chain[position + 1 :],
                jctx,
                index,
                _declares_field(field_name),
                0,
            ):
                return None
        chain = chain[declaring:]
    return _key(_lookup(str(hint["type"]), file_path, chain, jctx, index, 0), index)


__all__ = [
    "MAX_DEPTH",
    "ClassSpan",
    "FileScopes",
    "add_class_span",
    "resolve_hint_type",
    "scope_table",
]
