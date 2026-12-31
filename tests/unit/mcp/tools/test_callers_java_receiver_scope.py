"""#2193 Codex 第四轮：接收者的声明类型 / 字段要在调用点的词法作用域里解析。

``callers_java_overloads`` 用接收者的声明类型把同名匹配提升为调用方。声明类型必须在
调用点可见：嵌套的拥有者类型只在声明它的类体里按简单名可见；调用点外围类型继承来的
字段遮蔽外层类的同名字段（提取线索只看词法上的字段）。
"""

from __future__ import annotations

import pytest

from tests.unit.mcp.tools.test_callers_java_overloads import (
    _G2,
    _H2,
    P,
    _ask,
    _callers,
    _index,
    _name_only,
)

#: 嵌套类型 ``G`` 在 Holder 的类体里声明，两个重载个数不同。
_HOLDER_G = (
    "  static class G {\n"
    "    int over(int a) { return a; }\n"
    "    int over(int a, int b) { return a; }\n"
    "  }\n"
)
#: 调用 ``g.over(1)`` 的类 T（第 4 行）。
_T_USE = "class T {\n  int use(G g) { return g.over(1); }\n}\n"
#: 顶层 ``q.G``：另一个包的同名类。
_Q_G = "package q;\n\npublic class G {\n  public int over(int a) { return a; }\n}\n"


@pytest.mark.asyncio
async def test_nested_owner_out_of_scope_in_same_file_is_not_bound(tmp_path) -> None:
    # #2193 Codex 第四轮：Holder.G 在 T 里按简单名不可见，``G g`` 指导入的 q.G。
    files = {
        f"{P}p/T.java": f"package p;\n\nimport q.G;\n\n{_T_USE}\nclass Holder {{\n{_HOLDER_G}}}\n",
        f"{P}q/G.java": _Q_G,
    }
    result = await _ask(await _index(tmp_path, files), "G.over", "p/T.java")
    assert (_callers(result), _name_only(result)) == ([], ["T.use"])


@pytest.mark.asyncio
async def test_nested_owner_in_other_file_of_same_package_is_not_bound(
    tmp_path,
) -> None:
    # #2193 Codex 第四轮：索引把嵌套类登记为 ``p.G``，同包别的文件的 ``G g`` 却看不见它。
    files = {
        f"{P}p/Holder.java": f"package p;\n\nclass Holder {{\n{_HOLDER_G}}}\n",
        f"{P}p/T.java": f"package p;\n\n{_T_USE}",
    }
    result = await _ask(await _index(tmp_path, files), "G.over", "p/Holder.java")
    assert (_callers(result), _name_only(result)) == ([], ["T.use"])


@pytest.mark.asyncio
async def test_nested_owner_is_bound_inside_the_body_that_declares_it(tmp_path) -> None:
    # #2193 Codex 第四轮：对照——Holder 自己的方法里，简单名 ``G`` 就是 Holder.G。
    text = f"package p;\n\nclass Holder {{\n{_HOLDER_G}\n  int use(G g) {{ return g.over(1); }}\n}}\n"
    root = await _index(tmp_path, {f"{P}p/Holder.java": text})
    result = await _ask(root, "G.over", "p/Holder.java")
    assert (_callers(result), _name_only(result)) == (
        [(f"{P}p/Holder.java", "use", 9, "inferred")],
        [],
    )


@pytest.mark.asyncio
async def test_nested_owner_is_not_bound_through_a_qualified_type_name(
    tmp_path,
) -> None:
    # #2193 Codex 第四轮：限定名 ``Holder.G`` 要按外层类解析，不是简单名；保守不提升。
    text = (
        f"package p;\n\nclass Holder {{\n{_HOLDER_G}\n"
        "  int use(Holder.G g) { return g.over(1); }\n}\n"
    )
    root = await _index(tmp_path, {f"{P}p/Holder.java": text})
    result = await _ask(root, "G.over", "p/Holder.java")
    assert (_callers(result), _name_only(result)) == ([], ["Holder.use"])


@pytest.mark.asyncio
async def test_nested_owner_on_a_single_line_body_is_not_bound(tmp_path) -> None:
    # #2193 Codex 第四轮：类体起止行相同的单行源码，行号凑不出「在类体里面」。
    text = (
        "package p;\n\nclass Holder { static class G { int over(int a) { return a; }"
        " int over(int a, int b) { return a; } }"
        " int use(G g) { return g.over(1); } }\n"
    )
    root = await _index(tmp_path, {f"{P}p/Holder.java": text})
    result = await _ask(root, "G.over", "p/Holder.java")
    assert (_callers(result), _name_only(result)) == ([], ["Holder.use"])


def _outer(base_body: str, call: str) -> dict[str, str]:
    """``Outer`` 有字段 ``G g``；内部类 ``Inner extends Base`` 里调用 ``call``（第 6 行）。"""
    outer = (
        "package g2;\n\nclass Outer {\n  G g;\n  class Inner extends Base {\n"
        f"    int use() {{ return {call}; }}\n  }}\n}}\n"
    )
    return {
        f"{P}g2/G.java": _G2,
        f"{P}g2/H.java": _H2,
        f"{P}g2/Outer.java": outer,
        f"{P}g2/Base.java": f"package g2;\n\nclass Base {{\n{base_body}}}\n",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["g.over(1)", "this.g.over(1)"])
async def test_field_hint_shadowed_by_inherited_field_is_not_bound(
    tmp_path, call
) -> None:
    # #2193 Codex 第四轮：Inner 继承 Base.g（类型 H），``g`` 不是外层类的 ``G g``。
    root = await _index(tmp_path, _outer("  H g;\n", call))
    result = await _ask(root, "G.over", "g2/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["Inner.use"])


@pytest.mark.asyncio
async def test_field_hint_is_bound_when_no_supertype_declares_the_field(
    tmp_path,
) -> None:
    # #2193 Codex 第四轮：对照——Base 没有字段 g，``g`` 是外层类的 ``G g``。
    root = await _index(tmp_path, _outer("", "g.over(1)"))
    result = await _ask(root, "G.over", "g2/G.java")
    assert (_callers(result), _name_only(result)) == (
        [(f"{P}g2/Outer.java", "use", 6, "inferred")],
        [],
    )


@pytest.mark.asyncio
async def test_field_hint_shadowed_by_inherited_interface_constant_is_not_bound(
    tmp_path,
) -> None:
    # #2193 Codex 第四轮：接口常量也是继承来的成员，同样遮蔽外层类的字段。
    files = _outer("", "g.over(1)")
    files[f"{P}g2/Base.java"] = "package g2;\n\ninterface Base {\n  H g = null;\n}\n"
    files[f"{P}g2/Outer.java"] = files[f"{P}g2/Outer.java"].replace(
        "extends Base", "implements Base"
    )
    result = await _ask(await _index(tmp_path, files), "G.over", "g2/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["Inner.use"])


def _inherited_over(base_body: str) -> dict[str, str]:
    """``G extends q.Base``（导入）；同文件另有无关的 ``Holder.Base``。``use`` 在第 8 行。"""
    text = (
        "package p;\n\nimport q.Base;\n\nclass G extends Base {\n"
        "  int over(int a, int b) { return a; }\n"
        "  int over(int a, int b, int c) { return a; }\n"
        "  int use() { return over(1); }\n}\n"
        "\nclass Holder {\n  static class Base { }\n}\n"
    )
    return {
        f"{P}p/G.java": text,
        f"{P}q/Base.java": f"package q;\n\npublic class Base {{\n{base_body}}}\n",
    }


@pytest.mark.asyncio
async def test_group_is_refused_when_the_imported_base_declares_the_method(
    tmp_path,
) -> None:
    # #2193 Codex 第五轮：``resolve_type`` 把 ``Base`` 取成同文件的 Holder.Base，漏掉导入的
    # q.Base.over(int)；``over(1)`` 实际调用继承来的 q.Base.over，不是 G.over。
    files = _inherited_over("  public int over(int a) { return a; }\n")
    result = await _ask(await _index(tmp_path, files), "G.over", "p/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["G.use"])


@pytest.mark.asyncio
async def test_group_is_formed_when_the_imported_base_does_not_declare_the_method(
    tmp_path,
) -> None:
    # #2193 Codex 第五轮：对照——q.Base 没有 over，``over(1)`` 只能指 G 自己的重载组。
    result = await _ask(
        await _index(tmp_path, _inherited_over("")), "G.over", "p/G.java"
    )
    assert (_callers(result), _name_only(result)) == (
        [(f"{P}p/G.java", "use", 8, "proven")],
        [],
    )


def _field_in_outer(use: str) -> dict[str, str]:
    """``Outer.g`` 的类型是导入的 q.Other；内部类 Inner 里有同名的嵌套 ``Other``。"""
    text = (
        "package p;\n\nimport q.Other;\n\nclass Outer {\n  Other g;\n  class Inner {\n"
        "    static class Other {\n      int over(int a) { return a; }\n"
        "      int over(int a, int b) { return a; }\n    }\n"
        f"    {use}\n  }}\n}}\n"
    )
    return {
        f"{P}p/Outer.java": text,
        f"{P}q/Other.java": "package q;\n\npublic class Other {\n  public int over(int a) { return a; }\n}\n",
    }


@pytest.mark.asyncio
async def test_field_hint_type_is_not_resolved_at_the_call_site_for_a_nested_owner(
    tmp_path,
) -> None:
    # #2193 Codex 第五轮：字段 ``g`` 的类型在 Outer 里解析为 q.Other，线索却只记 ``Other``，
    # 调用点在 Inner 里会把它当成 Inner.Other；嵌套拥有者的字段线索一律不用。
    files = _field_in_outer("int use() { return g.over(1); }")
    result = await _ask(await _index(tmp_path, files), "Other.over", "p/Outer.java")
    assert (_callers(result), _name_only(result)) == ([], ["Inner.use"])


@pytest.mark.asyncio
async def test_param_hint_is_bound_for_a_nested_owner_inside_its_body(tmp_path) -> None:
    # #2193 Codex 第五轮：对照——形参 ``Other o`` 就声明在 Inner 里，类型确是 Inner.Other。
    files = _field_in_outer("int use(Other o) { return o.over(1); }")
    result = await _ask(await _index(tmp_path, files), "Other.over", "p/Outer.java")
    assert (_callers(result), _name_only(result)) == (
        [(f"{P}p/Outer.java", "use", 12, "inferred")],
        [],
    )


def _local_owner(use: str) -> dict[str, str]:
    """``T.use`` 里声明局部类 ``G``（两个重载），参数 ``G g`` 是导入的 q.G；调用在第 11 行。"""
    text = (
        "package p;\n\nimport q.G;\n\nclass T {\n  int use(G g) {\n"
        "    class G {\n      int over(int a) { return a; }\n"
        "      int over(int a, int b) { return a; }\n    }\n"
        f"    {use}\n  }}\n}}\n"
    )
    return {f"{P}p/T.java": text, f"{P}q/G.java": _Q_G}


@pytest.mark.asyncio
async def test_param_typed_by_import_is_not_bound_to_a_later_local_owner(
    tmp_path,
) -> None:
    # #2193 Codex 第六轮：形参 ``g`` 的类型是 q.G，局部类 G 声明在它之后，不会改写它的类型；
    # 线索只记 ``G``，``resolve_type`` 却取同文件的局部类。
    files = _local_owner("return g.over(1);")
    result = await _ask(await _index(tmp_path, files), "G.over", "p/T.java")
    assert (_callers(result), _name_only(result)) == ([], ["T.use"])


@pytest.mark.asyncio
async def test_local_owner_still_binds_its_own_bare_call(tmp_path) -> None:
    # #2193 Codex 第六轮：对照——局部类 G 自己的方法里的裸调用走自身限定名的路径，不受影响。
    files = _local_owner("return 0;")
    text = files[f"{P}p/T.java"].replace(
        "      int over(int a, int b) { return a; }\n",
        "      int over(int a, int b) { return a; }\n"
        "      int self() { return over(1); }\n",
    )
    files[f"{P}p/T.java"] = text
    result = await _ask(await _index(tmp_path, files), "G.over", "p/T.java")
    assert (_callers(result), _name_only(result)) == (
        [(f"{P}p/T.java", "self", 10, "proven")],
        [],
    )


def _captured(body: str) -> dict[str, str]:
    """``Outer`` 有字段 ``G g``，``body`` 紧跟在它后面（调用 ``g.over(1)`` 在第 7 行）。"""
    outer = f"package g2;\n\nclass Outer {{\n  G g;\n{body}}}\n"
    return {
        f"{P}g2/G.java": _G2,
        f"{P}g2/H.java": _H2,
        f"{P}g2/Outer.java": outer,
    }


#: 匿名类的项目内父类型（``new Object() {}`` 的 JDK 父类型本来就让字段线索作废）。
_BASE = {f"{P}g2/Base.java": "package g2;\n\nclass Base {}\n"}


@pytest.mark.asyncio
async def test_field_hint_is_not_bound_when_a_local_class_captures_the_parameter(
    tmp_path,
) -> None:
    # #2193 Codex 第六轮：局部类里的 ``g`` 是被捕获的形参 ``H g``，不是字段 ``G g``。
    body = (
        "  int m(H g) {\n    class Inner {\n"
        "      int use() { return g.over(1); }\n    }\n    return 0;\n  }\n"
    )
    result = await _ask(await _index(tmp_path, _captured(body)), "G.over", "g2/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["Inner.use"])


@pytest.mark.asyncio
async def test_field_hint_is_not_bound_when_an_anonymous_class_captures_the_parameter(
    tmp_path,
) -> None:
    # #2193 Codex 第六轮：匿名类里的 ``g`` 同样是被捕获的形参 ``H g``。父类型取项目内的
    # Base：``new Object() {}`` 的 JDK 父类型本来就会让字段线索作废，测不到捕获检查。
    body = (
        "  int m(H g) {\n    return new Base() {\n"
        "      int use() { return g.over(1); }\n    }.use();\n  }\n"
    )
    files = {**_captured(body), **_BASE}
    result = await _ask(await _index(tmp_path, files), "G.over", "g2/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["use"])


@pytest.mark.asyncio
async def test_field_hint_is_not_bound_inside_an_anonymous_class_of_a_field_initializer(
    tmp_path,
) -> None:
    # #2193 Codex 第六轮：保守取舍——字段初始化器里的匿名类捕获不到方法变量，但匿名类体一律
    # 当作可能捕获（与提取线索的 ``unverified_scope`` 同一口径），不用字段线索。
    body = "  Object o = new Base() {\n    int use() { return g.over(1); }\n  };\n"
    files = {**_captured(body), **_BASE}
    result = await _ask(await _index(tmp_path, files), "G.over", "g2/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["Outer.use"])


@pytest.mark.asyncio
async def test_field_hint_is_bound_in_a_member_class_that_captures_nothing(
    tmp_path,
) -> None:
    # #2193 Codex 第六轮：对照——Inner 是成员类（不在方法里），``g`` 就是外层类的字段 ``G g``。
    body = (
        "  class Inner {\n    int use() { return g.over(1); }\n  }\n"
        "  int m(H g) { return 0; }\n"
    )
    result = await _ask(await _index(tmp_path, _captured(body)), "G.over", "g2/G.java")
    assert (_callers(result), _name_only(result)) == (
        [(f"{P}g2/Outer.java", "use", 6, "inferred")],
        [],
    )


#: 顶层 ``p.G``：两个重载个数不同。
_P_G = (
    "package p;\n\npublic class G {\n"
    "  public int over(int a) { return a; }\n"
    "  public int over(int a, int b) { return a; }\n}\n"
)


@pytest.mark.asyncio
async def test_qualified_type_is_not_bound_when_its_head_is_a_member_type(
    tmp_path,
) -> None:
    # #2193 Codex 第七轮：T 的成员类 ``p`` 里有 ``G``，``p.G`` 指 ``q.T.p.G``，不是包 p 的顶层类。
    text = (
        "package q;\n\npublic class T {\n"
        "  static class p {\n    static class G {\n"
        "      int over(int a) { return a; }\n    }\n  }\n"
        "  int use(p.G g) { return g.over(1); }\n}\n"
    )
    files = {f"{P}p/G.java": _P_G, f"{P}q/T.java": text}
    result = await _ask(await _index(tmp_path, files), "G.over", "p/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["T.use"])


@pytest.mark.asyncio
async def test_package_qualified_type_keeps_name_only_matching(tmp_path) -> None:
    # #2193 Codex 第七轮：取舍——限定名一律不提升；没有同名成员类时 ``p.G`` 也只算同名匹配。
    text = "package q;\n\npublic class T {\n  int use(p.G g) { return g.over(1); }\n}\n"
    files = {f"{P}p/G.java": _P_G, f"{P}q/T.java": text}
    result = await _ask(await _index(tmp_path, files), "G.over", "p/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["T.use"])


#: 外层类 Outer 的嵌套类 G 以简单名 ``Parent`` 为父类，两个重载个数不同；``use`` 的
#: ``over(1)`` 只能是继承来的单参数重载。
_G_EXTENDS_PARENT = (
    "  static class G extends Parent {\n"
    "    int over(int a, int b) { return a; }\n"
    "    int over(int a, int b, int c) { return a; }\n"
    "    int use() { return over(1); }\n  }\n}\n"
)


@pytest.mark.asyncio
async def test_group_is_not_formed_when_the_parent_is_an_inherited_member_type(
    tmp_path,
) -> None:
    # #2193 Codex 第八轮：Outer 继承了 q.Base 的成员类 Parent，G 的 ``Parent`` 是它，
    # 不是同包的顶层 p.Parent；Base.Parent 声明 over(int)，``use`` 不属于 G 的重载组。
    files = {
        f"{P}q/Base.java": (
            "package q;\n\npublic class Base {\n  public static class Parent {\n"
            "    public int over(int a) { return a; }\n  }\n}\n"
        ),
        f"{P}p/Parent.java": "package p;\n\npublic class Parent {\n}\n",
        f"{P}p/Outer.java": (
            "package p;\n\nimport q.Base;\n\npublic class Outer extends Base {\n"
            + _G_EXTENDS_PARENT
        ),
    }
    result = await _ask(await _index(tmp_path, files), "G.over", "p/Outer.java")
    assert (_callers(result), _name_only(result)) == ([], ["G.use"])


@pytest.mark.asyncio
async def test_group_is_formed_when_the_inherited_types_do_not_include_the_parent(
    tmp_path,
) -> None:
    # #2193 Codex 第八轮：对照——Outer 继承的 Base 没有成员类 Parent，``Parent`` 就是同包的
    # 顶层 p.Parent（空类），``use`` 的 ``over(1)`` 只能是 G 自己的单参数重载。
    g = (
        "  static class G extends Parent {\n"
        "    int over(int a) { return a; }\n"
        "    int over(int a, int b) { return a; }\n"
        "    int use() { return over(1); }\n  }\n}\n"
    )
    files = {
        f"{P}q/Base.java": "package q;\n\npublic class Base {\n}\n",
        f"{P}p/Parent.java": "package p;\n\npublic class Parent {\n}\n",
        f"{P}p/Outer.java": (
            "package p;\n\nimport q.Base;\n\npublic class Outer extends Base {\n" + g
        ),
    }
    result = await _ask(await _index(tmp_path, files), "G.over", "p/Outer.java")
    assert (_callers(result), _name_only(result)) == (
        [(f"{P}p/Outer.java", "use", 9, "proven")],
        [],
    )


def _inner_extends_parent(base_body: str) -> dict[str, str]:
    """Outer 继承 q.Base；嵌套类 Inner 以简单名 ``Parent`` 为父类，用接收者类型 ``G``。"""
    return {
        f"{P}q/Base.java": f"package q;\n\npublic class Base {{\n{base_body}}}\n",
        f"{P}p/Parent.java": "package p;\n\npublic class Parent {\n}\n",
        f"{P}p/G.java": _P_G,
        f"{P}p/Outer.java": (
            "package p;\n\nimport q.Base;\n\npublic class Outer extends Base {\n"
            "  static class Inner extends Parent {\n"
            "    int use(G g) { return g.over(1); }\n  }\n}\n"
        ),
    }


@pytest.mark.asyncio
async def test_caller_is_not_promoted_when_its_parent_is_an_inherited_member_type(
    tmp_path,
) -> None:
    # #2193 Codex 第九轮：Outer 继承了 q.Base 的成员类 Parent，Inner 的 ``Parent`` 是它，
    # ``G`` 是继承来的 Base.Parent.G，不是同包的顶层 p.G；``use`` 不能提升为 p.G 的调用方。
    files = _inner_extends_parent(
        "  public static class Parent {\n    public static class G {\n"
        "      public int over(int a) { return a; }\n    }\n  }\n"
    )
    result = await _ask(await _index(tmp_path, files), "G.over", "p/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["Inner.use"])


@pytest.mark.asyncio
async def test_caller_is_promoted_when_the_inherited_types_do_not_include_its_parent(
    tmp_path,
) -> None:
    # #2193 Codex 第九轮：对照——Base 没有成员类 Parent，``Parent`` 是同包的空类 p.Parent，
    # ``G`` 是同包的顶层 p.G，``use`` 按接收者类型提升为它的重载组的调用方（inferred）。
    result = await _ask(
        await _index(tmp_path, _inner_extends_parent("")), "G.over", "p/G.java"
    )
    assert (_callers(result), _name_only(result)) == (
        [(f"{P}p/Outer.java", "use", 7, "inferred")],
        [],
    )


def _nested_parents(levels: int) -> dict[str, str]:
    """Outer 里 ``levels`` 层嵌套类，每层都以同包的空类 ``Parent`` 为父类；最内层用 ``G``。"""
    lines = ["package p;\n\npublic class Outer {\n"]
    lines += [
        f"{'  ' * k}static class N{k} extends Parent {{\n" for k in range(1, levels + 1)
    ]
    lines.append(f"{'  ' * (levels + 1)}int use(G g) {{ return g.over(1); }}\n")
    lines += [f"{'  ' * k}}}\n" for k in range(levels, -1, -1)]
    return {
        f"{P}p/Parent.java": "package p;\n\npublic class Parent {\n}\n",
        f"{P}p/G.java": _P_G,
        f"{P}p/Outer.java": "".join(lines),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("levels", "expected"),
    [
        pytest.param(
            8, ([(f"{P}p/Outer.java", "use", 12, "inferred")], []), id="at_cap"
        ),
        pytest.param(9, ([], ["N9.use"]), id="beyond_cap"),
    ],
)
async def test_nested_parent_check_stops_at_the_depth_cap(
    tmp_path, levels, expected
) -> None:
    # #2215（#2075 互调守卫）：逐层核对嵌套类型的父类型名会互相递归，深度硬顶 8；用尽时不提升。
    result = await _ask(
        await _index(tmp_path, _nested_parents(levels)), "G.over", "p/G.java"
    )
    assert (_callers(result), _name_only(result)) == expected


def _local_order(sub: str, base: str, q_body: str, base_first: bool) -> dict[str, str]:
    """方法体里的局部类 ``sub`` 以 ``base`` 为父类，同名的空局部类在它之前或之后声明。"""
    local = f"    class {base} {{\n    }}\n"
    return {
        f"{P}q/{base}.java": f"package q;\n\npublic class {base} {{\n{q_body}}}\n",
        f"{P}p/Holder.java": (
            f"package p;\n\nimport q.{base};\n\nclass Holder {{\n  int run() {{\n"
            f"{local + sub if base_first else sub + local}    return 0;\n  }}\n}}\n"
        ),
    }


#: 重载组 G 以 ``Parent`` 为父类；导入的 q.Parent 有单参数的 ``over``，G 没有。
_G_GROUP = (
    "class G extends Parent {\n    int over(int a, int b) { return a; }\n"
    "    int over(int a, int b, int c) { return a; }\n  }\n"
)
_Q_OVER = "  public int over(int a) { return a; }\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_first", "expected"),
    [
        pytest.param(False, ([], ["G.use"]), id="local_parent_declared_after"),
        pytest.param(
            True, ([(f"{P}p/Holder.java", "use", 12, "proven")], []), id="before"
        ),
    ],
)
async def test_group_ancestor_local_class_counts_after_its_declaration(
    tmp_path, base_first, expected
) -> None:
    # #2215 Codex 第十轮：局部类的作用域从声明处开始（JLS 6.3）。之后才声明的 Parent 不是 G 的
    # 父类，``Parent`` 指导入的 q.Parent，它的 ``over(int)`` 才是 ``over(1)`` 的目标。
    g = (
        "    class G extends Parent {\n      int over(int a, int b) { return a; }\n"
        "      int over(int a, int b, int c) { return a; }\n"
        "      int use() { return over(1); }\n    }\n"
    )
    files = _local_order(g, "Parent", _Q_OVER, base_first)
    result = await _ask(await _index(tmp_path, files), "G.over", "p/Holder.java")
    assert (_callers(result), _name_only(result)) == expected


@pytest.mark.asyncio
async def test_group_ancestor_member_class_is_visible_before_its_declaration(
    tmp_path,
) -> None:
    # #2215 Codex 第十轮：对照——成员类型在整个类体里可见（JLS 6.3），后声明的成员类 Parent
    # 仍是 G 的父类（空类），``g.over(1)`` 提升为 G 的重载组的调用方。
    text = (
        "package p;\n\nimport q.Parent;\n\nclass Holder {\n  static "
        + _G_GROUP
        + "  static class Parent {\n  }\n  int run(G g) { return g.over(1); }\n}\n"
    )
    files = {
        f"{P}q/Parent.java": f"package q;\n\npublic class Parent {{\n{_Q_OVER}}}\n",
        f"{P}p/Holder.java": text,
    }
    result = await _ask(await _index(tmp_path, files), "G.over", "p/Holder.java")
    assert (_callers(result), _name_only(result)) == (
        [(f"{P}p/Holder.java", "run", 12, "inferred")],
        [],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_first", "expected"),
    [
        pytest.param(False, ([], ["L.use"]), id="local_base_declared_after"),
        pytest.param(
            True, ([(f"{P}p/Holder.java", "use", 10, "inferred")], []), id="before"
        ),
    ],
)
async def test_receiver_scope_local_class_counts_after_its_declaration(
    tmp_path, base_first, expected
) -> None:
    # #2215 Codex 第十轮（同一类问题）：L 的父类 ``Base`` 是导入的 q.Base 时，``G`` 是它的成员类，
    # 不是同包的 p.G。
    q_body = (
        "  public static class G {\n    public int over(int a) { return a; }\n  }\n"
    )
    sub = (
        "    class L extends Base {\n      int use(G g) { return g.over(1); }\n    }\n"
    )
    files = {**_local_order(sub, "Base", q_body, base_first), f"{P}p/G.java": _P_G}
    result = await _ask(await _index(tmp_path, files), "G.over", "p/G.java")
    assert (_callers(result), _name_only(result)) == expected


#: ``use`` 方法体：调用 ``g.over(1)`` 与局部变量 ``G g`` 的相对位置。
_G_LAYOUTS = {
    "after": "    int result = g.over(1);\n    G g = new G();\n",
    "first": "    G g = new G();\n    int result = g.over(1);\n",
    "closed_block": "    { G g = new G(); }\n    int result = g.over(1);\n",
    "same_line": "    int result = g.over(1); G g = new G();\n",
}


def _inherited_g(layout: str) -> dict[str, str]:
    """T 继承 Base 的字段 ``H g``；``use`` 里的局部变量 ``G g`` 按 ``layout`` 摆放。"""
    return {
        f"{P}p/Base.java": "package p;\n\npublic class Base {\n  protected H g;\n}\n",
        f"{P}p/H.java": (
            "package p;\n\npublic class H {\n  public int over(int a) { return a; }\n}\n"
        ),
        f"{P}p/G.java": _P_G,
        f"{P}p/T.java": (
            "package p;\n\npublic class T extends Base {\n  int use() {\n"
            f"{_G_LAYOUTS[layout]}    return result;\n  }}\n}}\n"
        ),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        pytest.param("after", ([], ["T.use"]), id="inherited_field_before_local"),
        pytest.param("closed_block", ([], ["T.use"]), id="local_in_a_closed_block"),
        pytest.param("same_line", ([], ["T.use"]), id="same_line"),
        pytest.param(
            "first", ([(f"{P}p/T.java", "use", 6, "inferred")], []), id="local_first"
        ),
    ],
)
async def test_inherited_field_is_the_receiver_unless_a_local_is_in_scope(
    tmp_path, layout, expected
) -> None:
    # #2215 Codex 第十一轮：局部变量的线索不看声明位置，``G g`` 声明之前（或所在块之外）的
    # ``g`` 是继承来的 Base.g（类型 H），调用 H.over。同一行分不清先后，不提升。
    # 对照：先声明的局部变量遮蔽继承来的字段。
    files = _inherited_g(layout)
    result = await _ask(await _index(tmp_path, files), "G.over", "p/G.java")
    assert (_callers(result), _name_only(result)) == expected


def _captured_before_local(local_first: bool, outer: str) -> dict[str, str]:
    """局部类 L 的 ``use`` 调用 ``g.over(1)``，外围方法的形参或局部变量是 ``H g``。"""
    call, local = "        int result = g.over(1);\n", "        G g = new G();\n"
    body = local + call if local_first else call + local
    head = {
        "param": "  int run(H g) {\n",
        "local": "  int run() {\n    H g = new H();\n",
    }[outer]
    return {
        f"{P}p/H.java": (
            "package p;\n\npublic class H {\n  public int over(int a) { return a; }\n}\n"
        ),
        f"{P}p/G.java": _P_G,
        f"{P}p/T.java": (
            f"package p;\n\npublic class T {{\n{head}    class L {{\n"
            f"      int use() {{\n{body}        return result;\n      }}\n    }}\n"
            "    return 0;\n  }\n}\n"
        ),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("local_first", "outer", "expected"),
    [
        pytest.param(False, "param", ([], ["L.use"]), id="captured_parameter"),
        pytest.param(False, "local", ([], ["L.use"]), id="captured_local"),
        pytest.param(
            True,
            "param",
            ([(f"{P}p/T.java", "use", 8, "inferred")], []),
            id="local_first",
        ),
    ],
)
async def test_local_hint_needs_a_declaration_before_the_call(
    tmp_path, local_first, outer, expected
) -> None:
    # #2215 Codex 第十二轮：``G g`` 声明之前的 ``g`` 是捕获的外围形参或局部变量 ``H g``，调用
    # H.over。线索把整个方法的局部变量一起收集，不记位置；调用行看得见的最近声明要是同类型。
    files = _captured_before_local(local_first, outer)
    result = await _ask(await _index(tmp_path, files), "G.over", "p/G.java")
    assert (_callers(result), _name_only(result)) == expected


def _captured_same_type(inherits: bool) -> dict[str, str]:
    """外围方法先声明 ``G g``；局部类 L（``inherits`` 时继承字段 ``H g``）的 ``use`` 先调用后声明。"""
    extends = " extends Base" if inherits else ""
    return {
        f"{P}p/Base.java": "package p;\n\npublic class Base {\n  protected H g;\n}\n",
        f"{P}p/H.java": (
            "package p;\n\npublic class H {\n  public int over(int a) { return a; }\n}\n"
        ),
        f"{P}p/G.java": _P_G,
        f"{P}p/T.java": (
            "package p;\n\npublic class T {\n  int run() {\n    G g = new G();\n"
            f"    class L{extends} {{\n      int use() {{\n"
            "        int result = g.over(1);\n        G g = new G();\n"
            "        return result;\n      }\n    }\n    return 0;\n  }\n}\n"
        ),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inherits",
    [
        pytest.param(True, id="inherited_field_shadows_the_captured_local"),
        pytest.param(False, id="captured_local_of_the_same_type"),
    ],
)
async def test_local_hint_ignores_declarations_outside_the_innermost_type(
    tmp_path, inherits
) -> None:
    # #2215 Codex 第十三轮：外围方法的 ``G g`` 与调用之间隔着 L 的类体，L 继承的字段 ``H g``
    # 遮蔽它，调用 H.over。同一方法里局部变量不能互相遮蔽，能插进来的绑定只有类体的成员；
    # 只认调用点最内层外围类型里的声明。L 不继承字段时调用的确是 G.over，同样不提升（宁可不提升）。
    files = _captured_same_type(inherits)
    result = await _ask(await _index(tmp_path, files), "G.over", "p/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["L.use"])


#: ``use`` 方法体：增强 for 的变量 ``G g`` 与调用 ``g.over(1)`` 的相对位置。
_FOR_EACH = {
    "iterable": "    for (G g :\n        g.over(1)) {\n      return 1;\n    }\n",
    "body": "    for (G g : list) {\n      g.over(1);\n    }\n",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        pytest.param("iterable", ([], ["T.use"]), id="call_in_the_iterable"),
        pytest.param(
            "body",
            ([(f"{P}p/T.java", "use", 6, "inferred")], []),
            id="call_in_the_body",
        ),
    ],
)
async def test_for_each_variable_is_visible_only_in_the_loop_body(
    tmp_path, layout, expected
) -> None:
    # #2215 Codex 第十四轮：增强 for 的变量只在循环体里可见（JLS 6.3）。可迭代表达式换行写在
    # 变量之后时，里面的 ``g`` 是继承来的字段 ``H g``，调用 H.over。对照：循环体里的 ``g`` 是
    # ``G g``。字段写在 T 自己的类体里时提取线索已拒绝类型不同的局部变量，所以用继承来的。
    files = {
        f"{P}p/Base.java": "package p;\n\npublic class Base {\n  protected H g;\n}\n",
        f"{P}p/H.java": (
            "package p;\n\npublic class H {\n"
            "  public java.util.List<G> over(int a) { return null; }\n}\n"
        ),
        f"{P}p/G.java": _P_G,
        f"{P}p/T.java": (
            "package p;\n\npublic class T extends Base {\n"
            "  int use(java.util.List<G> list) {\n"
            f"{_FOR_EACH[layout]}    return 0;\n  }}\n}}\n"
        ),
    }
    result = await _ask(await _index(tmp_path, files), "G.over", "p/G.java")
    assert (_callers(result), _name_only(result)) == expected
