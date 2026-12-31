"""#2218：Java 声明类型的绑定只绑定调用点看得见的类型。继承成员类型、作用域外的嵌套同名类、
继承字段遮蔽外层字段各有反例和对照，证据不明时不绑；项目外的基类型是已知限制（#2221 补了来源判断）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.test_java_virtual_dispatch_1743 import _callers, _possible
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool
from tree_sitter_analyzer.synapse_resolver import _java_typed as jt
from tree_sitter_analyzer.synapse_resolver._java_context import JavaResolverContext
from tree_sitter_analyzer.synapse_resolver._java_scope import (
    ClassSpan,
    FileScopes,
    resolve_hint_type,
)

J = "src/main/java/"
P = J + "com/ex/"
_OVER = "int over(int a) {\n    return a;\n  }"


def _src(body: str, package: str = "com.ex", imports: str = "") -> str:
    return f"package {package};\n\n{imports}{body}\n"


_G = _src(f"class G {{\n  {_OVER}\n}}")
_H = _src(f"class H {{\n  {_OVER}\n}}")
_Q_G = _src(f"public class G {{\n  {_OVER}\n}}", "q")
_NESTED_G = f"static class G {{\n    {_OVER}\n  }}"


def _holder(name: str = "Holder", extra: str = "") -> str:
    return _src(f"class {name} {{\n  {_NESTED_G}{extra}\n}}")


def _user(parent: str = "", imports: str = "") -> str:
    ext = f" extends {parent}" if parent else ""
    body = f"class T{ext} {{\n  int use(G g) {{\n    return g.over(1);\n  }}\n}}"
    return _src(body, imports=imports)


async def _index(root: Path, files: dict[str, str]) -> str:
    for rel_path, text in files.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    indexed = await CodeGraphFullIndexTool(str(root)).execute(
        {"mode": "full", "max_files": 50}
    )
    assert indexed["published"] is True
    return str(root)


async def _ask(root: str, rel_path: str, name: str = "G.over") -> dict:
    return await CodeGraphCallersTool(root).execute(
        {"function_name": name, "file_path": rel_path, "include_bodies": False}
    )


async def _bound(
    root: str, rel_path: str, name: str = "G.over"
) -> tuple[set[str], str]:
    result = await _ask(root, rel_path, name)
    return _callers(result), result["completeness"]


# ----------------------------------------------------------------------- 情形 1：继承来的成员类型

_BASE_PLAIN = _src("class Base {\n  int other() {\n    return 0;\n  }\n}")


@pytest.mark.asyncio
async def test_inherited_member_type_does_not_bind_top_level_class(tmp_path) -> None:
    # Issue #2218: ``T extends Base`` 里的 ``G`` 是 ``Base.G``，不是同包的顶层 ``G``。
    # 顶层 ``G`` 放在 ``A.java``，先于 ``Base.java`` 登记（改动前绑到先登记的那个）。
    files = {
        P + "A.java": _G,
        P + "Base.java": _holder("Base"),
        P + "T.java": _user("Base"),
    }
    root = await _index(tmp_path, files)
    result = await _ask(root, P + "A.java")
    assert _callers(result) == set()
    assert _possible(result) == {"use"}
    assert result["completeness"] != "complete"


@pytest.mark.asyncio
async def test_inherited_member_type_via_grandparent_is_not_bound(tmp_path) -> None:
    # Issue #2218: 成员类型来自祖父类，同样遮蔽顶层 ``G``。
    files = {
        P + "A.java": _G,
        P + "Base.java": _holder("Base"),
        P + "Mid.java": _src("class Mid extends Base {\n}"),
        P + "T.java": _user("Mid"),
    }
    root = await _index(tmp_path, files)
    callers, completeness = await _bound(root, P + "A.java")
    assert callers == set()
    assert completeness != "complete"


@pytest.mark.asyncio
async def test_superclass_without_member_type_binds_top_level_class(tmp_path) -> None:
    # Issue #2218 的对照：``Base`` 没有成员类型 ``G``，``G`` 仍是同包的顶层类。
    files = {
        P + "A.java": _G,
        P + "Base.java": _BASE_PLAIN,
        P + "T.java": _user("Base"),
    }
    root = await _index(tmp_path, files)
    assert await _bound(root, P + "A.java") == ({"use"}, "complete")


@pytest.mark.asyncio
async def test_own_member_type_wins_over_an_inherited_one(tmp_path) -> None:
    # Issue #2218 的对照：``T`` 自己声明的 ``G`` 遮蔽 ``Base.G``，绑定到 ``T.G``。
    own = _src(
        f"class T extends Base {{\n  {_NESTED_G}\n\n"
        "  int use(G g) {\n    return g.over(1);\n  }\n}"
    )
    files = {P + "Base.java": _holder("Base"), P + "T.java": own}
    root = await _index(tmp_path, files)
    assert await _bound(root, P + "T.java") == ({"use"}, "complete")


# ----------------------------------------------------------------- 情形 2：不在作用域内的嵌套同名类


@pytest.fixture
async def same_file_project(tmp_path) -> str:
    holder = f"class Holder {{\n  {_NESTED_G}\n}}"
    text = _user(imports="import q.G;\n\n").rstrip("\n") + f"\n\n{holder}\n"
    return await _index(tmp_path, {P + "T.java": text, J + "q/G.java": _Q_G})


@pytest.mark.asyncio
async def test_out_of_scope_nested_class_in_same_file_not_bound(
    same_file_project,
) -> None:
    # Issue #2218: ``T.use`` 调的是导入的 ``q.G.over``，不是同文件里 ``Holder.G`` 的。
    callers, completeness = await _bound(same_file_project, P + "T.java")
    assert callers == set()
    assert completeness != "complete"


@pytest.mark.asyncio
async def test_import_binds_imported_class_not_nested_one(same_file_project) -> None:
    # Issue #2218 的对照：``import q.G`` 解析到顶层的 ``q.G``。
    assert await _bound(same_file_project, J + "q/G.java") == ({"use"}, "complete")


_USE = "int use(G g) {\n    return g.over(1);\n  }"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [f"\n\n  {_USE}", f"\n\n  static class Other {{\n    {_USE}\n  }}"],
    ids=["enclosing_class", "sibling_nested_class"],
)
async def test_nested_class_binds_in_enclosing_scope(tmp_path, extra: str) -> None:
    # Issue #2218 的对照：嵌套的 ``G`` 在外围类（及其兄弟嵌套类）里是作用域内的类型。
    root = await _index(tmp_path, {P + "Holder.java": _holder(extra=extra)})
    assert await _bound(root, P + "Holder.java") == ({"use"}, "complete")


@pytest.mark.asyncio
async def test_nested_class_of_other_file_in_package_not_bound(tmp_path) -> None:
    # Issue #2218: 嵌套类登记为 ``com.ex.G``，但同包的 ``T`` 里的 ``G`` 不是 ``Holder.G``。
    root = await _index(tmp_path, {P + "Holder.java": _holder(), P + "T.java": _user()})
    callers, completeness = await _bound(root, P + "Holder.java")
    assert callers == set()
    assert completeness != "complete"


@pytest.mark.asyncio
async def test_top_level_class_binds_over_same_named_nested(tmp_path) -> None:
    # Issue #2218 的对照：同包既有顶层 ``G`` 又有 ``Holder.G``，绑定到顶层的。
    files = {P + "Holder.java": _holder(), P + "Zeta.java": _G, P + "T.java": _user()}
    root = await _index(tmp_path, files)
    assert await _bound(root, P + "Zeta.java") == ({"use"}, "complete")
    assert (await _bound(root, P + "Holder.java"))[0] == set()


@pytest.mark.asyncio
async def test_nested_class_of_a_wildcard_import_is_not_bound(tmp_path) -> None:
    # Issue #2218: 按需导入同样只认顶层类，``q.Holder.G`` 不是 ``import q.*`` 的 ``G``。
    files = {
        J + "q/Holder.java": _src(f"class Holder {{\n  {_NESTED_G}\n}}", "q"),
        P + "T.java": _user(imports="import q.*;\n\n"),
    }
    root = await _index(tmp_path, files)
    callers, completeness = await _bound(root, J + "q/Holder.java")
    assert callers == set()
    assert completeness != "complete"


@pytest.mark.asyncio
async def test_wildcard_import_still_binds_a_top_level_class(tmp_path) -> None:
    # Issue #2218 的对照：``import q.*`` 里的顶层 ``G`` 仍然绑定。
    files = {J + "q/G.java": _Q_G, P + "T.java": _user(imports="import q.*;\n\n")}
    root = await _index(tmp_path, files)
    assert await _bound(root, J + "q/G.java") == ({"use"}, "complete")


# --------------------------------------------------------------- 情形 3：继承来的字段遮蔽外层字段

_OUTER = (
    "class Outer {{\n  G g;\n\n  class Inner extends Base {{\n"
    "    int use() {{\n      return {receiver}.over(1);\n    }}\n  }}\n}}"
)
_BASE_WITH_G = _src("class Base {\n  H g;\n}")
_BASE_WITHOUT_G = _src("class Base {\n  H other;\n}")


def _field_project(base: str, receiver: str) -> dict[str, str]:
    outer = _src(_OUTER.format(receiver=receiver))
    return {
        P + "G.java": _G,
        P + "H.java": _H,
        P + "Base.java": base,
        P + "Outer.java": outer,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("receiver", ["g", "this.g"])
async def test_inherited_field_shadows_the_outer_field_hint(tmp_path, receiver) -> None:
    # Issue #2218: ``g`` / ``this.g`` 是继承来的 ``Base.g``（``H``），不是外层的 ``G g``。
    root = await _index(tmp_path, _field_project(_BASE_WITH_G, receiver))
    result = await _ask(root, P + "G.java")
    assert _callers(result) == set()
    assert _possible(result) == {"use"}
    assert result["completeness"] != "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("receiver", ["g", "this.g"])
async def test_superclass_without_field_keeps_outer_binding(tmp_path, receiver) -> None:
    # Issue #2218 的对照：``Base`` 没有字段 ``g``，``g`` 仍是外层的 ``G g``。
    root = await _index(tmp_path, _field_project(_BASE_WITHOUT_G, receiver))
    assert await _bound(root, P + "G.java") == ({"use"}, "complete")


@pytest.mark.asyncio
async def test_field_type_resolves_in_declaring_class(tmp_path) -> None:
    # Issue #2218: 外层字段 ``G g`` 的 ``G`` 在 ``Outer`` 里解析（顶层 ``G``），
    # 不是调用所在的 ``Inner`` 里同名的成员类型。
    use = "int use() {\n      return g.over(1);\n    }"
    inner = f"class Inner {{\n    {_NESTED_G}\n\n    {use}\n  }}"
    outer = _src(f"class Outer {{\n  G g;\n\n  {inner}\n}}")
    root = await _index(tmp_path, {P + "G.java": _G, P + "Outer.java": outer})
    assert await _bound(root, P + "G.java") == ({"use"}, "complete")
    assert (await _bound(root, P + "Outer.java"))[0] == set()


# --------------------------------------------------------------- 已知限制：项目外的基类型


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", ["java.util.ArrayList<String>", "Missing"])
async def test_unresolvable_supertype_keeps_binding(tmp_path, parent: str) -> None:
    # Issue #2218 已知限制：基类型在项目外（JDK / 缺失），它可能带来同名成员类型，
    # 但这里没有 JDK 成员表，也不拒绝所有有库超类的类：绑定与改动前相同。
    root = await _index(tmp_path, {P + "G.java": _G, P + "T.java": _user(parent)})
    assert await _bound(root, P + "G.java") == ({"use"}, "complete")


@pytest.mark.asyncio
async def test_unresolvable_inner_supertype_keeps_outer_field(tmp_path) -> None:
    # Issue #2218 已知限制：内层类的基类型在项目外，外层字段的绑定与改动前相同。
    library = "java.util.ArrayList<String>"
    outer = _src(_OUTER.format(receiver="g").replace("Base", library))
    root = await _index(tmp_path, {P + "G.java": _G, P + "Outer.java": outer})
    assert await _bound(root, P + "G.java") == ({"use"}, "complete")


# ------------------------------------------------ 失败即拒绝：限定名、不确定的基类型、无声明类的字段

_RUN = "int run() {\n    return 1;\n  }"
_P_G = _src(f"public class G {{\n  {_RUN}\n}}", "p")


def _use_run(param: str, imports: str = "") -> str:
    body = f"class T {{\n  int use({param} g) {{\n    return g.run();\n  }}\n}}"
    return _src(body, imports=imports)


@pytest.fixture
async def obscured_project(tmp_path) -> str:
    # JLS 6.4.2：作用域内的类型 ``p`` 遮蔽同名的包 ``p``，``p.G`` 是 ``q.T.p.G``。
    nested = f"static class p {{\n    static class G {{\n      {_RUN}\n    }}\n  }}"
    use = "int use(p.G g) {\n    return g.run();\n  }"
    text = _src(f"class T {{\n  {nested}\n\n  {use}\n}}", "q")
    return await _index(tmp_path, {J + "p/G.java": _P_G, J + "q/T.java": text})


@pytest.mark.asyncio
async def test_type_named_like_package_obscures_qualified_hint(
    obscured_project,
) -> None:
    # Issue #2218: ``p.G`` 不是顶层的 ``p.G``，``T.use`` 不能是它的调用方。
    result = await _ask(obscured_project, J + "p/G.java", "G.run")
    assert _callers(result) == set()


@pytest.mark.asyncio
async def test_obscuring_type_binds_the_nested_class(obscured_project) -> None:
    # Issue #2218 的对照：``p.G`` 按类型解析，绑定到 ``T.p.G``。
    found = await _bound(obscured_project, J + "q/T.java", "G.run")
    assert found == ({"use"}, "complete")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["outer_class", "package", "hidden_p"])
async def test_qualified_type_still_binds(tmp_path, kind: str) -> None:
    # Issue #2218 的对照：``Outer.Inner`` 的 ``Outer`` 是项目类；``p.G`` 的 ``p`` 在调用点看不见
    # （没有类叫 ``p``，或只有没导入的 ``unrelated.p``；Codex 指出它不遮蔽包 ``p``）。
    if kind == "outer_class":
        inner = f"class Outer {{\n  static class Inner {{\n    {_RUN}\n  }}\n}}"
        files = {P + "Outer.java": _src(inner), P + "T.java": _use_run("Outer.Inner")}
        target = (P + "Outer.java", "Inner.run")
    else:
        files = {J + "p/G.java": _P_G, P + "T.java": _use_run("p.G")}
        if kind == "hidden_p":
            files[J + "unrelated/p.java"] = _src("public class p {\n}", "unrelated")
        target = (J + "p/G.java", "G.run")
    root = await _index(tmp_path, files)
    assert await _bound(root, *target) == ({"use"}, "complete")


@pytest.mark.asyncio
async def test_ambiguous_supertype_with_member_type_is_not_bound(tmp_path) -> None:
    # Issue #2218: ``Base`` 在两个按需导入的包里各有一个，解析不唯一；其中一个声明了 ``G``。
    files = {
        P + "G.java": _G,
        J + "q1/Base.java": _src(f"public class Base {{\n  {_NESTED_G}\n}}", "q1"),
        J + "q2/Base.java": _src("public class Base {\n}", "q2"),
        P + "T.java": _user("Base", imports="import q1.*;\nimport q2.*;\n\n"),
    }
    root = await _index(tmp_path, files)
    callers, completeness = await _bound(root, P + "G.java")
    assert callers == set()
    assert completeness != "complete"


@pytest.mark.asyncio
async def test_unique_supertype_declaring_nothing_still_binds(tmp_path) -> None:
    # Issue #2218 的对照：按需导入的 ``Base`` 唯一，没有成员类型 ``G``。
    files = {
        P + "G.java": _G,
        J + "q2/Base.java": _src("public class Base {\n}", "q2"),
        P + "T.java": _user("Base", imports="import q2.*;\n\n"),
    }
    root = await _index(tmp_path, files)
    assert await _bound(root, P + "G.java") == ({"use"}, "complete")


@pytest.mark.asyncio
async def test_field_declared_in_an_anonymous_class_is_not_bound(tmp_path) -> None:
    # Issue #2218: 字段在匿名类里声明，具名的外围类都没有它，无法核对声明处的作用域。
    anon = "Object make() {\n    return new Object() {\n      G g;\n\n      int use() {\n        return g.over(1);\n      }\n    };\n  }"
    root = await _index(
        tmp_path, {P + "G.java": _G, P + "T.java": _src(f"class T {{\n  {anon}\n}}")}
    )
    callers, completeness = await _bound(root, P + "G.java")
    assert callers == set()
    assert completeness != "complete"


# ------------------------------------ 基类型的来源：嵌套类的导入与项目外的类型（#2221，ES 回归）

_SVC = "public class Svc {{\n  public interface Alloc {{\n{body}  }}\n}}"
_NESTED_PARENTS = [
    pytest.param("Alloc", "import q.Svc.Alloc;\n\n", id="nested_import"),
    pytest.param("q.Svc.Alloc", "", id="qualified"),
]


def _implementer(parent: str, imports: str) -> str:
    inner = f"class Inner implements {parent} {{\n    {_USE}\n  }}"
    return _src(f"class T {{\n  {_NESTED_G}\n\n  {inner}\n}}", imports=imports)


@pytest.mark.asyncio
@pytest.mark.parametrize(("parent", "imports"), _NESTED_PARENTS)
async def test_nested_supertype_without_the_type_keeps_binding(
    tmp_path, parent: str, imports: str
) -> None:
    # Issue #2221（ES 的 MockIndexService.createShard）: 嵌套类实现别的文件里的嵌套接口
    # ``q.Svc.Alloc``，它没有成员类型 ``G``，``G`` 仍是外围类的 ``T.G``。
    svc = _src(_SVC.format(body=""), "q")
    files = {J + "q/Svc.java": svc, P + "T.java": _implementer(parent, imports)}
    root = await _index(tmp_path, files)
    assert await _bound(root, P + "T.java") == ({"use"}, "complete")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parent", "imports"),
    [*_NESTED_PARENTS, pytest.param("Alloc", "import q.Svc.*;\n\n", id="wildcard")],
)
async def test_nested_supertype_declaring_the_type_is_not_bound(
    tmp_path, parent: str, imports: str
) -> None:
    # Issue #2221 的对照：``Alloc`` 声明了 ``G``，``Inner`` 里的 ``G`` 是 ``Alloc.G``，不是 ``T.G``。
    svc = _src(_SVC.format(body=f"    {_NESTED_G}\n"), "q")
    files = {J + "q/Svc.java": svc, P + "T.java": _implementer(parent, imports)}
    root = await _index(tmp_path, files)
    callers, completeness = await _bound(root, P + "T.java")
    assert callers == set()
    assert completeness != "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parent", "imports"),
    [("Closeable", "import java.io.Closeable;\n\n"), ("Iterable<String>", "")],
    ids=["imported_library_type", "java_lang_type"],
)
async def test_library_supertype_named_like_a_hidden_project_class_keeps_binding(
    tmp_path, parent: str, imports: str
) -> None:
    # Issue #2221: 基类型是库类型或 java.lang 的类型；项目别处看不见的同名类不算解析不唯一。
    simple = parent.split("<")[0]
    hidden = _src(f"public class {simple} {{\n  {_NESTED_G}\n}}", "other")
    user = _src(f"class T implements {parent} {{\n  {_USE}\n}}", imports=imports)
    files = {P + "G.java": _G, J + f"other/{simple}.java": hidden, P + "T.java": user}
    root = await _index(tmp_path, files)
    assert await _bound(root, P + "G.java") == ({"use"}, "complete")


# -------------------------------------------------------------------- 单元：保守的位置判断


def _scopes(*spans: tuple[str, int, int]) -> FileScopes:
    return FileScopes([ClassSpan(name, start, end) for name, start, end in spans])


def _names(table: FileScopes, line: int) -> list[str]:
    return [table.spans[i].name for i in table.enclosing(line) or []]


_NESTED = (("A", 1, 20), ("B", 5, 15), ("C", 8, 10), ("D", 12, 14))


@pytest.mark.parametrize(("line", "expected"), [(9, ["C", "B", "A"]), (11, ["B", "A"])])
def test_enclosing_classes_are_listed_innermost_first(line, expected) -> None:
    assert _names(_scopes(*_NESTED), line) == expected


def test_classes_with_the_same_span_cannot_be_told_apart() -> None:
    # 同一行上的两个类：分不清谁包含谁，位置不明时不猜。
    assert _scopes(("A", 3, 3), ("G", 3, 3)).enclosing(3) is None


def test_classes_sharing_only_a_boundary_line_cannot_be_told_apart() -> None:
    assert _scopes(("A", 1, 10), ("B", 10, 20)).enclosing(10) is None


def test_unsure_classes_do_not_affect_other_names_in_the_file() -> None:
    table = _scopes(("A", 3, 3), ("G", 3, 3), ("Other", 10, 20))

    assert table.members(None, "Other") == [2]
    assert table.members(None, "G") is None


def _context(spans: dict[str, list[ClassSpan]]):
    index = jt.JavaTypeIndex(class_spans=spans)
    return JavaResolverContext(file_package=dict.fromkeys(spans, "p")), index


def test_hint_type_in_a_file_with_ambiguous_classes_is_not_resolved() -> None:
    jctx, index = _context({"T.java": [ClassSpan("T", 3, 3), ClassSpan("G", 3, 3)]})

    assert resolve_hint_type({"type": "G"}, "g.over", "T.java", 3, jctx, index) is None


def test_hint_type_resolves_a_class_declared_elsewhere_in_the_file() -> None:
    jctx, index = _context({"T.java": [ClassSpan("T", 1, 10), ClassSpan("G", 12, 20)]})

    assert resolve_hint_type({"type": "G"}, "g.over", "T.java", 5, jctx, index) == (
        "T.java",
        "G",
    )


@pytest.fixture(autouse=True)
def _fresh_guard():
    from tree_sitter_analyzer.mcp.utils import auto_index_guard

    auto_index_guard.reset()
    yield
    auto_index_guard.reset()
