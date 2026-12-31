"""#2193：Java 限定名 ``C.m`` 覆盖 ``C`` 自己声明的同名重载组。

``C`` 声明多个 ``m`` 时，限定名 ``C.m`` 曾列出 0 个调用方：每个调用点都只是同名匹配
（``NAME_ONLY_INBOUND``），而裸名把它们全部列出。调用点只在接收者、文件与目标都有
独立证据时才成为调用方；同文件的别的类、匿名子类、别的包的同名类、祖先里的同名方法、
可变参数、形参个数相同的重载、``Object`` 的方法名、枚举、record、被遮蔽或有歧义的接收者、
类型参数类型的接收者都不绑定；
已绑定的调用方不重复列出。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tree_sitter_analyzer import navigation_graph as nav
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

P = "src/main/java/"
_G = (
    "package p;\n"
    "\n"
    "public class G {\n"
    '  public String single(Object o) { return ""; }\n'
    "\n"
    "  public String over(Object o) { return over(o, o.getClass()); }\n"
    "\n"
    '  public String over(Object o, Class<?> c) { return ""; }\n'
    "\n"
    "  public String useSingle(Object o) { return single(o); }\n"
    "\n"
    "  public String useOver(Object o) { return over(o); }\n"
    "}\n"
)
_U = (
    "package p;\n"
    "\n"
    "public class U {\n"
    "  String a(G g) { return g.single(1); }\n"
    "\n"
    "  String b(G g) { return g.over(1); }\n"
    "}\n"
)
#: Issue #2193 的复现（两个文件，原样）。
_REPRO = {f"{P}p/G.java": _G, f"{P}p/U.java": _U}
#: 复现的预期调用方：(文件, 调用方, 调用行, 置信层级)。
_REPRO_CALLERS = [
    (f"{P}p/G.java", "over", 6, "proven"),
    (f"{P}p/G.java", "useOver", 12, "proven"),
    (f"{P}p/U.java", "b", 6, "inferred"),
]
#: 再加一个形参个数为 1 的重载：组内个数不再互不相同。
_G_SAME_COUNT = _G.replace(
    "\n}\n", '\n\n  public String over(String s) { return ""; }\n}\n'
)

#: 正例与负例：显式 this、匿名子类、同文件的别的类、遮蔽、别的包、字段初始化、继承、
#: 可变参数、个数相同的重载、``Object`` 的方法名。
_PROJECT = {
    f"{P}p/G.java": _G.removesuffix("}\n")
    + "\n  String viaThis(Object o) { return this.over(o, null); }\n"
    "\n  Object anon() {\n    return new Base() {\n      String f = over(1);\n"
    "\n      String run() { return over(1); }\n    };\n  }\n}\n"
    '\nclass Base {\n  String over(int i) { return ""; }\n}\n'
    '\nclass H {\n  String over(Object o) { return ""; }\n'
    '\n  String over(Object o, int i) { return ""; }\n'
    "\n  String callH() { return over(1); }\n}\n",
    f"{P}p/U.java": _U.removesuffix("}\n")
    + "\n  String other(H h) { return h.over(1); }\n"
    "\n  String early() {\n    String n = g.over(1);\n    H g = new H();\n"
    "    return n;\n  }\n\n  G g;\n}\n",
    f"{P}q/G.java": (
        'package q;\n\npublic class G {\n  public String over(Object o) { return ""; }\n'
        '\n  public String over(Object o, int i) { return ""; }\n'
        "\n  String f = over(1);\n"
        "\n  String self() { return over(1); }\n}\n"
    ),
    f"{P}q/V.java": "package q;\n\nclass V {\n  String v(G g) { return g.over(1); }\n}\n",
    f"{P}r/Parent.java": (
        'package r;\n\nclass Parent {\n  String over(int i) { return ""; }\n}\n'
    ),
    f"{P}r/Child.java": (
        'package r;\n\nclass Child extends Parent {\n  String over(Object o) { return ""; }\n'
        '\n  String over(Object o, Class<?> c) { return ""; }\n'
        "\n  String self(Object o) { return over(o); }\n}\n"
    ),
    f"{P}r/W.java": "package r;\n\nclass W {\n  String w(Child c) { return c.over(1); }\n}\n",
    f"{P}s/Va.java": (
        'package s;\n\nclass Va {\n  String over(Object o) { return ""; }\n'
        '\n  String over(Object... os) { return ""; }\n'
        "\n  String self() { return over(1); }\n}\n"
        "\nclass VaUse {\n  String use(Va v) { return v.over(1); }\n}\n"
    ),
    f"{P}t/Same.java": (
        'package t;\n\nclass Same {\n  String over(int i) { return ""; }\n'
        '\n  String over(String s) { return ""; }\n'
        "\n  String self() { return over(1); }\n}\n"
        "\nclass SameUse {\n  String use(Same x) { return x.over(1); }\n}\n"
    ),
    f"{P}u/Obj.java": (
        'package u;\n\nclass Obj {\n  String toString(int indent) { return ""; }\n'
        '\n  String toString(int a, int b) { return ""; }\n}\n'
        "\nclass ObjUse {\n  String use(Obj o) { return o.toString(); }\n}\n"
    ),
}
#: 同一个全限定名 ``p.G`` 在两个源码根下各声明一次。
_DUPLICATE = {**_REPRO, "src/test/java/p/G.java": _G}
#: 同一文件里两个名为 ``G`` 的嵌套类型；只有 ``A.G`` 的基类声明了 ``over(int)``。
_TWO = {
    f"{P}v/Two.java": (
        'package v;\n\nclass Base {\n  String over(int i) { return ""; }\n}\n'
        "\nclass A {\n  static class G extends Base {\n"
        '    String over(Object o) { return ""; }\n'
        '\n    String over(Object o, int i) { return ""; }\n'
        "\n    String use() { return over(1); }\n  }\n}\n"
        "\nclass B {\n  static class G {\n"
        '    String over(Object o, int i, int j) { return ""; }\n  }\n}\n'
    ),
}
#: 枚举：索引把常量类体的方法记在枚举名下，也不记录隐式的父类 ``java.lang.Enum``。
_ENUMS = {
    #: 常量类体自己声明了 ``over(Object, Object)``，枚举只声明 ``over(Object)``。
    f"{P}p/E.java": (
        "package p;\n\npublic enum E {\n  A {\n"
        '    public String over(Object o, Object q) { return ""; }\n'
        "\n    public String inBody() { return over(1, 2); }\n  };\n"
        '\n  public String over(Object o) { return ""; }\n'
        "\n  public String useOver() { return over(1); }\n}\n"
    ),
    #: 常量类体不声明 ``over``，只在类体里调用它。
    f"{P}w/F.java": (
        "package w;\n\npublic enum F {\n  A {\n"
        "    public String inBody() { return over(1); }\n  };\n"
        '\n  public String over(Object o) { return ""; }\n'
        '\n  public String over(Object o, Object q) { return ""; }\n'
        "\n  public String useOver() { return over(1); }\n}\n"
    ),
    #: ``name()`` 调用的是继承自 ``java.lang.Enum`` 的方法，不在 N 声明的重载里。
    f"{P}n/N.java": (
        "package n;\n\npublic enum N {\n  A;\n"
        '\n  public String name(int i) { return ""; }\n'
        '\n  public String name(int i, int j) { return ""; }\n'
        "\n  public String use() { return name(); }\n}\n"
    ),
}
#: record 的组件 ``value`` 生成零参数访问器 ``value()``，索引里没有它。
_RECORD = {
    f"{P}k/R.java": (
        "package k;\n\npublic record R(int value) {\n"
        '  public String value(int i) { return ""; }\n'
        '\n  public String value(int i, int j) { return ""; }\n'
        "\n  public int use() { return value(); }\n}\n"
    ),
}
_G2 = (
    "package g2;\n\npublic class G {\n"
    '  public String over(int i) { return ""; }\n'
    '\n  public String over(int i, int j) { return ""; }\n}\n'
)
_H2 = 'package g2;\n\npublic class H {\n  public String over(int i) { return ""; }\n}\n'
#: 类型参数 ``G`` 遮蔽了同包的类 ``G``：``g.over(1)`` 调用的是 ``H.over``。
_TYPE_PARAMETER_CALLERS = {
    "method": "class T {\n  <G extends H> String use(G g) { return g.over(1); }\n}\n",
    "class": "class T<G extends H> {\n  String use(G g) { return g.over(1); }\n}\n",
}
#: 调用类继承的成员类型 ``G`` 遮蔽同包的顶层 ``G``（Base 有 / 没有成员类型 ``G``）。
_BASE_WITH_G = (
    "package q;\n\npublic class Base {\n  public static class G {\n"
    '    public String over(int i) { return ""; }\n  }\n}\n'
)
_BASE_PLAIN = "package q;\n\npublic class Base {}\n"
#: 同一个调用点 ``g.over(1)``（第 6 行），调用类的父类型不同。
_CALLER_HEADERS = {
    "project-base": ("import q.Base;", "class T extends Base"),
    "jdk-class": ("import java.util.List;", "class T extends Exception"),
    "jdk-interface": ("import java.util.List;", "abstract class T implements Runnable"),
}
#: 同一个调用方先调用可唯一确定的静态重载，再经接收者调用另一个重载。
_STATIC = {
    f"{P}d/G.java": (
        "package d;\n\npublic class G {\n"
        '  static String over(int a) { return ""; }\n'
        '\n  static String over(int a, int b) { return ""; }\n'
        "\n  static void use(G g) { over(1); g.over(1, 2); }\n}\n"
    ),
}


def _write(root: Path, files: dict[str, str]) -> None:
    for rel_path, text in files.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


async def _index(root: Path, files: dict[str, str], mode: str = "full") -> str:
    _write(root, files)
    indexed = await CodeGraphFullIndexTool(str(root)).execute(
        {"mode": mode, "max_files": 50}
    )
    assert indexed["published"] is True
    return str(root)


async def _ask(root: str, name: str, file_name: str) -> dict:
    return await CodeGraphCallersTool(root).execute(
        {"function_name": name, "file_path": P + file_name, "include_bodies": False}
    )


def _callers(result: dict) -> list[tuple[str, str, int, str]]:
    return sorted(
        (c["file"], c["name"], c["call_site_line"], c["confidence_tier"])
        for c in result["callers"]
    )


def _name_only(result: dict) -> list[str]:
    return sorted(site["caller"] for site in result["name_only_sites"])


@pytest.fixture
async def repro(tmp_path) -> str:
    return await _index(tmp_path, _REPRO)


@pytest.fixture
async def project(tmp_path) -> str:
    return await _index(tmp_path, _PROJECT)


@pytest.fixture
async def enums(tmp_path) -> str:
    return await _index(tmp_path, _ENUMS)


@pytest.mark.asyncio
async def test_repro_qualified_query_binds_the_overload_group(repro) -> None:
    # Issue #2193: G.over 曾答 0 个调用方，3 个调用点全是同名匹配。
    result = await _ask(repro, "G.over", "p/G.java")
    assert _callers(result) == _REPRO_CALLERS


@pytest.mark.asyncio
async def test_repro_leaves_no_name_only_site(repro) -> None:
    # Issue #2193: 三个调用点都有证据，答案不再停在 NAME_ONLY_INBOUND。
    result = await _ask(repro, "G.over", "p/G.java")
    assert (result["name_only_sites"], result["completeness"]) == ([], "complete")


@pytest.mark.asyncio
@pytest.mark.parametrize("one_hop", [False, True])
async def test_full_graph_and_one_hop_agree(tmp_path, monkeypatch, one_hop) -> None:
    # Issue #2193: 全图与一跳视图给出同一组调用方。
    if one_hop:
        monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    root = await _index(tmp_path, _REPRO)
    assert _callers(await _ask(root, "G.over", "p/G.java")) == _REPRO_CALLERS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "before, after, expected",
    [(_G, _G_SAME_COUNT, []), (_G_SAME_COUNT, _G, _REPRO_CALLERS)],
    ids=["gains-same-count", "loses-same-count"],
)
async def test_incremental_matches_full_rebuild(
    tmp_path, before, after, expected
) -> None:
    # Issue #2193: 增量更新声明文件后，答案与全量重建相同。
    root = await _index(tmp_path, {**_REPRO, f"{P}p/G.java": before})
    await _index(tmp_path, {f"{P}p/G.java": after}, mode="incremental")
    incremental = await _ask(root, "G.over", "p/G.java")
    await _index(tmp_path, {}, mode="full")
    full = await _ask(root, "G.over", "p/G.java")
    assert (_callers(incremental), _callers(full)) == (expected, expected)


@pytest.mark.asyncio
async def test_group_lists_exactly_the_evidenced_callers(project) -> None:
    # Issue #2193: 隐式 this、显式 this、声明为 G 的形参；其余调用点不在内。
    result = await _ask(project, "G.over", "p/G.java")
    assert _callers(result) == sorted(
        [*_REPRO_CALLERS, (f"{P}p/G.java", "viaThis", 14, "proven")]
    )


@pytest.mark.asyncio
async def test_same_file_other_class_callers_stay_name_only(project) -> None:
    # Issue #2193: 同文件另一个类 H 的调用方不混入 G.over。
    result = await _ask(project, "G.over", "p/G.java")
    assert {"H.callH", "U.other"} <= set(_name_only(result))


@pytest.mark.asyncio
async def test_same_file_other_class_binds_its_own_group(project) -> None:
    # Issue #2193: H.over 只列出 H 自己的调用方。
    result = await _ask(project, "H.over", "p/G.java")
    assert [(c[1], c[2]) for c in _callers(result)] == [("callH", 34), ("other", 8)]


@pytest.mark.asyncio
async def test_receiver_used_before_shadowing_local_is_not_bound(project) -> None:
    # Issue #2193: 同名局部变量之前的 g 无法按名字区分，保持同名匹配。
    result = await _ask(project, "G.over", "p/G.java")
    assert "U.early" in _name_only(result)


@pytest.mark.asyncio
async def test_anonymous_subclass_method_is_not_bound(project) -> None:
    # Issue #2193: 匿名 Base 子类方法里的 over(1) 可能是 Base.over(int)。
    result = await _ask(project, "G.over", "p/G.java")
    assert "run" in _name_only(result)


@pytest.mark.asyncio
async def test_anonymous_subclass_field_initializer_is_not_bound(project) -> None:
    # Issue #2193: 匿名类字段初始化里的调用记在外围方法 G.anon 名下，最内层类型不是 G。
    result = await _ask(project, "G.over", "p/G.java")
    assert "G.anon" in _name_only(result)


@pytest.mark.asyncio
async def test_same_named_class_in_other_package_is_separate(project) -> None:
    # Issue #2193: q.G 的调用方不属于 p.G，反之亦然。
    result = await _ask(project, "G.over", "q/G.java")
    assert [(c[0], c[1]) for c in _callers(result)] == [
        (f"{P}q/G.java", "self"),
        (f"{P}q/V.java", "v"),
    ]


@pytest.mark.asyncio
async def test_class_body_initializer_call_is_not_bound(project) -> None:
    # Issue #2193: 字段初始化里的调用没有所属方法（记为 <module>），不列为调用方。
    result = await _ask(project, "G.over", "q/G.java")
    assert "<module>" in _name_only(result)


@pytest.mark.asyncio
async def test_ancestor_overload_blocks_binding(project) -> None:
    # Issue #2193: Parent.over(int) 可能是 c.over(1) / over(o) 的目标。
    result = await _ask(project, "Child.over", "r/Child.java")
    assert (_callers(result), {"Child.self", "W.w"} <= set(_name_only(result))) == (
        [],
        True,
    )


@pytest.mark.asyncio
async def test_varargs_overload_blocks_binding(project) -> None:
    # Issue #2193: 可变参数的重载使实参个数不再对应唯一的重载。
    result = await _ask(project, "Va.over", "s/Va.java")
    assert (_callers(result), {"Va.self", "VaUse.use"} <= set(_name_only(result))) == (
        [],
        True,
    )


@pytest.mark.asyncio
async def test_overloads_with_same_parameter_count_block_binding(project) -> None:
    # Issue #2193: over(int) 与 over(String) 的个数相同，调用点不绑定。
    result = await _ask(project, "Same.over", "t/Same.java")
    assert (
        _callers(result),
        {"Same.self", "SameUse.use"} <= set(_name_only(result)),
    ) == ([], True)


@pytest.mark.asyncio
async def test_object_method_name_is_not_bound(project) -> None:
    # Issue #2193: o.toString() 调用的是 Object.toString()，不在 Obj 的重载组里。
    result = await _ask(project, "Obj.toString", "u/Obj.java")
    assert (_callers(result), "ObjUse.use" in _name_only(result)) == ([], True)


@pytest.mark.asyncio
async def test_duplicated_type_keeps_typed_receiver_name_only(tmp_path) -> None:
    # Issue #2193: p.G 声明了两次，声明类型 G 证明不了是哪一个；本类里的调用照常绑定。
    root = await _index(tmp_path, _DUPLICATE)
    result = await _ask(root, "G.over", "p/G.java")
    assert (_callers(result), _name_only(result)) == (_REPRO_CALLERS[:2], ["U.b"])


@pytest.mark.asyncio
async def test_two_same_named_types_in_one_file_are_not_a_group(tmp_path) -> None:
    # Issue #2193: 索引按简单类名登记类，两个 G 的基类证据会互相覆盖。
    root = await _index(tmp_path, _TWO)
    result = await _ask(root, "G.over", "v/Two.java")
    assert (_callers(result), "G.use" in _name_only(result)) == ([], True)


@pytest.mark.asyncio
async def test_enum_constant_body_overload_refuses_the_group(enums) -> None:
    # Issue #2193: enum constant body 声明的 over(Object, Object) 不属于 E，
    # 索引却记在 E 名下；inBody 调用的是它，枚举不成组（曾误答 complete）。
    result = await _ask(enums, "E.over", "p/E.java")
    assert (_callers(result), _name_only(result), result["completeness"]) == (
        [],
        ["E.inBody", "E.useOver"],
        "unknown",
    )


@pytest.mark.asyncio
async def test_enum_constant_body_call_is_not_bound(enums) -> None:
    # Issue #2193: enum constant body 是 F 的匿名子类，可能覆盖 over；枚举整组不绑定。
    result = await _ask(enums, "F.over", "w/F.java")
    assert (_callers(result), _name_only(result)) == ([], ["F.inBody", "F.useOver"])


@pytest.mark.asyncio
async def test_enum_inherited_member_call_is_not_bound(enums) -> None:
    # Issue #2193: Codex review — name() 调用 java.lang.Enum.name()，索引不记隐式父类。
    result = await _ask(enums, "N.name", "n/N.java")
    assert (_callers(result), _name_only(result), result["completeness"]) == (
        [],
        ["N.use"],
        "unknown",
    )


@pytest.mark.asyncio
async def test_record_accessor_call_is_not_bound(tmp_path) -> None:
    # Issue #2193: Codex review — value() 调用 record 生成的访问器，不是 R 声明的重载。
    root = await _index(tmp_path, _RECORD)
    result = await _ask(root, "R.value", "k/R.java")
    assert (_callers(result), _name_only(result)) == ([], ["R.use"])


@pytest.mark.asyncio
@pytest.mark.parametrize("where", sorted(_TYPE_PARAMETER_CALLERS))
async def test_receiver_typed_by_type_parameter_is_not_bound(tmp_path, where) -> None:
    # Issue #2193: Codex review — 形参类型 G 是类型参数（上界 H），不是类 g2.G。
    files = {
        f"{P}g2/G.java": _G2,
        f"{P}g2/H.java": _H2,
        f"{P}g2/T.java": "package g2;\n\n" + _TYPE_PARAMETER_CALLERS[where],
    }
    root = await _index(tmp_path, files)
    result = await _ask(root, "G.over", "g2/G.java")
    assert (_callers(result), _name_only(result)) == ([], ["T.use"])


async def _ask_inherited(tmp_path, kind: str, base: str) -> dict:
    imp, header = _CALLER_HEADERS[kind]
    caller = f"package g2;\n\n{imp}\n\n{header} {{\n  String use(G g) {{ return g.over(1); }}\n}}\n"
    files = {f"{P}g2/G.java": _G2, f"{P}g2/T.java": caller, f"{P}q/Base.java": base}
    return await _ask(await _index(tmp_path, files), "G.over", "g2/G.java")


@pytest.mark.asyncio
async def test_receiver_type_shadowed_by_inherited_member_type_is_not_bound(
    tmp_path,
) -> None:
    # Issue #2193: Codex review — T 继承 Base.G，``G g`` 指 q.Base.G，不是 g2.G。
    result = await _ask_inherited(tmp_path, "project-base", _BASE_WITH_G)
    assert (_callers(result), _name_only(result)) == ([], ["T.use"])


@pytest.mark.asyncio
async def test_receiver_type_binds_when_supertype_has_no_such_member_type(
    tmp_path,
) -> None:
    # Issue #2193: Codex review — 对照：父类 Base 没有成员类型 G，g.over(1) 照常绑定。
    result = await _ask_inherited(tmp_path, "project-base", _BASE_PLAIN)
    assert (_callers(result), _name_only(result)) == (
        [(f"{P}g2/T.java", "use", 6, "inferred")],
        [],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["jdk-class", "jdk-interface"])
async def test_receiver_in_class_with_library_supertype_is_not_bound(
    tmp_path, kind
) -> None:
    # Issue #2193: Codex review — 库类型的成员类型无从核对，不用接收者类型作证据。
    result = await _ask_inherited(tmp_path, kind, _BASE_PLAIN)
    assert (_callers(result), _name_only(result)) == ([], ["T.use"])


@pytest.mark.asyncio
async def test_promoted_caller_already_bound_is_listed_once(tmp_path) -> None:
    # Issue #2193: Codex review — use 经 over(1) 已绑定，g.over(1, 2) 的提升不能再列一次。
    root = await _index(tmp_path, _STATIC)
    result = await _ask(root, "G.over", "d/G.java")
    assert (_callers(result), result["caller_count"]) == (
        [(f"{P}d/G.java", "use", 8, "proven")],
        1,
    )
