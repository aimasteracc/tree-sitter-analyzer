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
