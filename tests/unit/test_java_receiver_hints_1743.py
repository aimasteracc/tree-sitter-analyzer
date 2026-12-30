"""#1743：Java 接收者声明类型线索与类型解析的单元测试（不建索引）。"""

from __future__ import annotations

from pathlib import Path

import pytest
import tree_sitter
import tree_sitter_java

from tests.unit.test_java_virtual_dispatch_1743 import (
    P,
    _answers,
    _callers,
    _index,
    _possible,
)
from tree_sitter_analyzer.java_receiver_hints import (
    JavaReceiverHintScope,
    anonymous_subclasses,
    method_variables,
)
from tree_sitter_analyzer.synapse_resolver._java_context import JavaResolverContext
from tree_sitter_analyzer.synapse_resolver._java_typed import (
    JavaTypeIndex,
    find_method,
    resolve_type,
)

_PARSER = tree_sitter.Parser(tree_sitter.Language(tree_sitter_java.language()))


def _methods(source: str) -> dict[str, object]:
    tree = _PARSER.parse(source.encode("utf-8"))
    found: dict[str, object] = {}
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in ("method_declaration", "constructor_declaration"):
            name = node.child_by_field_name("name")
            found[name.text.decode()] = node
        stack.extend(node.children)
    return found


_SOURCE = """
class Outer {
  private Gson gson;
  private int count;
  private Map<String, List<X>> map;
  private Foo dup, dup2;
  private Bar dup;

  void m(Gson a, int n, String[] arr, TypeAdapter<T> ta, Object... rest, java.util.List<X> full) {
    Square sq = new Square();
    var v = make();
    int[] xs = null;
    for (Shape s : shapes) { s.area(); }
    try { } catch (IOException e) { } catch (IllegalStateException | IllegalArgumentException multi) { }
    Runnable r = () -> { Local inLambda = null; };
    java.util.function.Function<String, Integer> f = (String typed) -> 1;
    java.util.function.Function<String, Integer> g = untyped -> 2;
    Circle same = null;
    { Square same = null; }
    Object anon = new Adapter<String>() {
      long[] values(String s) { Hidden hidden = null; return null; }
    };
    java.util.function.Function<Integer, Integer> paren = (single) -> 3;
  }

  class Inner {
    private Inner2 gson;
    void n() { gson.run(); }
  }
}
"""


def test_method_variables_records_declared_types() -> None:
    method = _methods(_SOURCE)["m"]
    params, locals_ = method_variables(method)
    assert params == {
        "a": "Gson",
        "n": "",
        "arr": "",
        "ta": "TypeAdapter",
        "rest": "",
        "full": "java.util.List",
    }
    assert locals_["sq"] == "Square"
    assert locals_["v"] == ""  # var: unknown
    assert locals_["xs"] == ""  # array
    assert locals_["s"] == "Shape"  # enhanced for
    assert locals_["e"] == "IOException"
    assert locals_["multi"] == ""  # multi-catch
    assert locals_["inLambda"] == "Local"
    assert locals_["typed"] == "String"
    assert locals_["untyped"] == ""
    assert locals_["paren"] == "java.util.function.Function"
    assert locals_["single"] == ""  # (x) -> …：带括号的单个标识符参数，类型未知
    assert locals_["same"] == ""  # Circle vs Square: conflict
    assert "hidden" not in locals_  # anonymous class body is its own scope


def test_scope_prefers_locals_and_resolves_fields() -> None:
    methods = _methods(_SOURCE)
    scope = JavaReceiverHintScope().for_function(methods["m"])
    assert scope.hint_for("sq", None) == {"type": "Square", "source": "local"}
    assert scope.hint_for("a", None) == {"type": "Gson", "source": "param"}
    assert scope.hint_for("gson", None) == {"type": "Gson", "source": "field"}
    assert scope.hint_for("this.gson", None) == {"type": "Gson", "source": "field"}
    assert scope.hint_for("map", None) == {"type": "Map", "source": "field"}
    assert scope.hint_for("count", None) is None  # primitive field
    assert scope.hint_for("dup", None) is None  # Foo vs Bar field: conflict
    assert scope.hint_for("v", None) is None
    assert scope.hint_for("missing", None) is None
    assert scope.hint_for("a.b", None) is None
    assert scope.hint_for("make()", None) is None
    assert scope.hint_for(None, None) is None
    inner = JavaReceiverHintScope().for_function(methods["n"])
    # The inner class field shadows the outer one.
    assert inner.hint_for("gson", None) == {"type": "Inner2", "source": "field"}


def test_local_shadowing_a_field_with_another_type_is_not_recorded() -> None:
    source = "class A {\n  private Printer shadow;\n  void h() { shadow.size(); Square shadow = null; }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["h"])
    assert scope.hint_for("shadow", None) is None
    assert scope.hint_for("this.shadow", None) == {"type": "Printer", "source": "field"}


def test_anonymous_subclasses_are_listed_with_their_body_span() -> None:
    tree = _PARSER.parse(_SOURCE.encode("utf-8"))
    assert anonymous_subclasses(tree.root_node) == [
        {"base": "Adapter", "line": 20, "end_line": 22}
    ]


# --------------------------------------------------------------------------- resolution


def _ctx() -> tuple[JavaResolverContext, JavaTypeIndex]:
    jctx = JavaResolverContext(
        fqn_to_file={
            "com.ex.Shape": "Shape.java",
            "com.ex.Circle": "Circle.java",
            "com.ex.Outer": "Outer.java",
            "com.other.Thing": "Thing.java",
            "com.ex.Ext": "Ext.java",
            "com.ex.Diamond": "Diamond.java",
            "com.ex.Left": "Left.java",
            "com.ex.Right": "Right.java",
        },
        simple_to_fqn_by_file={
            "Use.java": {"List": "java.util.List", "Thing": "com.other.Thing"}
        },
        wildcard_pkgs_by_file={"Use.java": ["com.other"]},
        file_package={
            "Use.java": "com.ex",
            "Circle.java": "com.ex",
            "Ext.java": "com.ex",
            "Diamond.java": "com.ex",
        },
    )
    index = JavaTypeIndex(
        classes={
            "Shape.java": {"Shape": []},
            "Circle.java": {"Circle": ["Shape"]},
            "Outer.java": {"Outer": [], "Inner": []},
            "Thing.java": {"Thing": []},
            "Ext.java": {"Ext": ["ExternalBase"]},
            "Diamond.java": {"Diamond": ["Left", "Right"]},
            "Left.java": {"Left": []},
            "Right.java": {"Right": []},
        },
        methods={
            ("Shape.java", "Shape"): {"area": [(4, 1)]},
            ("Circle.java", "Circle"): {"print": [(5, 2), (7, 3)]},
            ("Outer.java", "Inner"): {"run": [(9, 4)]},
            ("Left.java", "Left"): {"go": [(2, 5)]},
            ("Right.java", "Right"): {"go": [(2, 6)]},
        },
    )
    return jctx, index


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Circle", ("Circle.java", "Circle")),  # same package
        ("Thing", ("Thing.java", "Thing")),  # single-type import
        ("List", None),  # imported, outside the project
        ("com.ex.Shape", ("Shape.java", "Shape")),  # fully qualified
        ("Outer.Inner", ("Outer.java", "Inner")),  # nested through the outer class
        ("Outer.Missing", None),
        ("Circle<T>", ("Circle.java", "Circle")),
        ("T", None),  # type variable
        ("", None),
    ],
)
def test_resolve_type(name: str, expected) -> None:
    jctx, index = _ctx()
    assert resolve_type(name, "Use.java", jctx, index) == expected


def test_find_method_through_ancestors_and_refusals() -> None:
    jctx, index = _ctx()
    # Inherited from the project interface.
    assert find_method(("Circle.java", "Circle"), "area", jctx, index) == (
        "Shape.java",
        1,
        "Shape",
        4,
    )
    # Overloads are not bound.
    assert find_method(("Circle.java", "Circle"), "print", jctx, index) is None
    # Unresolvable base type: the method may come from it.
    assert find_method(("Ext.java", "Ext"), "area", jctx, index) is None
    # Two branches each declare it: ambiguous.
    assert find_method(("Diamond.java", "Diamond"), "go", jctx, index) is None
    assert find_method(("Shape.java", "Shape"), "nothing", jctx, index) is None


class _Node:
    """tree-sitter 节点的最小替身：只有类型、字段与子节点。"""

    def __init__(self, node_type, fields=None, children=()):
        self.type = node_type
        self._fields = fields or {}
        self.children = list(children)
        self.named_children = self.children

    def child_by_field_name(self, name):
        return self._fields.get(name)


def test_method_variables_ignores_malformed_nodes() -> None:
    """没有 name 字段的 for / catch / 形参节点不会让收集中断，也不会记下任何名字。"""
    body = _Node(
        "block",
        children=[
            _Node("enhanced_for_statement"),  # 没有 name 字段
            _Node(
                "catch_formal_parameter",
                children=[_Node("catch_type", children=[_Node("io_exception")])],
            ),
            _Node(
                "lambda_expression",
                {
                    "parameters": _Node(
                        "formal_parameters", children=[_Node("formal_parameter")]
                    )
                },
            ),
        ],
    )
    assert method_variables(_Node("method_declaration", {"body": body})) == ({}, {})


def test_receiver_names_ignore_comments_and_nonbinding_patterns():
    methods = _methods(
        "enum E { /* x */ Loader; void check(Object x) { if (x instanceof Other) {} } }\n"
        "record R(/* y */ Other value, Other... Loader) { void run() {} }"
    )
    enum = JavaReceiverHintScope().for_function(methods["check"])
    assert enum.shadows_type("Loader")
    assert not enum.shadows_type("Other")
    record = JavaReceiverHintScope().for_function(methods["run"])
    assert record.shadows_type("value")
    assert record.shadows_type("Loader")
    assert not record.shadows_type("Other")


# --------------------------------------------------------------------------- 类型参数（#2217）


def test_method_type_parameter_gives_no_param_hint() -> None:
    # Issue #2217: ``<G extends H> use(G g)`` 的 ``G`` 是类型变量，不是同名的项目类 ``G``。
    source = "class T {\n  <G extends H> String use(G g) { return g.over(1); }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["use"])
    assert scope.hint_for("g", None) is None


def test_class_type_parameter_gives_no_param_hint() -> None:
    # Issue #2217: 类级类型参数同样遮蔽同名项目类。
    source = "class T<G extends H> {\n  String use(G g) { return g.over(1); }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["use"])
    assert scope.hint_for("g", None) is None


def test_class_type_parameter_gives_no_field_hint() -> None:
    # Issue #2217: 字段的声明类型是类型参数时也不记录。
    source = "class T<G extends H> {\n  G item;\n  String use() { return item.over(1); }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["use"])
    assert scope.hint_for("item", None) is None


def test_method_type_parameter_does_not_shadow_a_field_type() -> None:
    # #2217 Codex：字段类型按字段声明处的作用域判断，方法的 <G> 与字段类型 G 无关。
    source = "class T {\n  G field;\n  <G> void use() { field.over(1); }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["use"])
    assert scope.hint_for("field", None) == {"type": "G", "source": "field"}


def test_method_type_parameter_does_not_shadow_a_this_field_type() -> None:
    # #2217 Codex：``this.field`` 同样按字段声明处的作用域判断。
    source = "class T {\n  G field;\n  <G> void use() { this.field.over(1); }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["use"])
    assert scope.hint_for("this.field", None) == {"type": "G", "source": "field"}


def test_outer_class_type_parameter_gives_no_field_hint_in_inner_method() -> None:
    # #2217 Codex：外层字段的类型是 Outer 的类型参数；内部方法自己的 <H> 不改变这点。
    source = "class Outer<G> {\n  G f;\n  class Inner {\n    <H> void m() { f.over(1); }\n  }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["m"])
    assert scope.hint_for("f", None) is None


def test_generic_method_type_parameter_gives_no_field_hint_in_local_class() -> None:
    # #2217 Codex：局部类的字段声明处在泛型方法内，方法的类型参数在字段的作用域里。
    source = (
        "class T {\n  <G> void use() {\n"
        "    class L { G f; void m() { f.over(1); } }\n  }\n}\n"
    )
    scope = JavaReceiverHintScope().for_function(_methods(source)["m"])
    assert scope.hint_for("f", None) is None


def test_local_shadowing_a_type_parameter_field_is_not_recorded() -> None:
    # #2217 Codex：字段类型是类型参数时，声明前的 ``x`` 仍指向该字段，局部的线索不能顶替它。
    source = "class T<G> {\n  G x;\n  void h() { x.m(); Square x = null; }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["h"])
    assert scope.hint_for("x", None) is None


def test_local_shadowing_a_primitive_field_keeps_its_hint() -> None:
    # #2219 复核：字段没有可用类型（``int``）时，同名局部的线索照旧记录。
    source = "class T {\n  int x;\n  void h() { Square x = null; x.m(); }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["h"])
    assert scope.hint_for("x", None) == {"type": "Square", "source": "local"}


def test_method_type_parameter_gives_no_local_hint() -> None:
    # Issue #2217: 局部变量的声明类型是方法类型参数时也不记录。
    source = "class T {\n  <G extends H> String use() { G item = null; return item.over(1); }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["use"])
    assert scope.hint_for("item", None) is None


def test_outer_class_type_parameter_gives_no_hint_in_inner_class_method() -> None:
    # Issue #2217: 内部类方法里，外围类的类型参数仍在作用域内。
    source = "class T<G> {\n  class In {\n    String use(G g) { return g.over(1); }\n  }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["use"])
    assert scope.hint_for("g", None) is None


def test_qualified_type_starting_with_a_type_parameter_name_is_not_shadowed() -> None:
    # Issue #2217 的反向对照：``pkg.G`` 是限定名，首段 ``pkg`` 不是类型参数。
    source = "class T<G> {\n  String use(pkg.G g) { return g.over(1); }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["use"])
    assert scope.hint_for("g", None) == {"type": "pkg.G", "source": "param"}


def test_ordinary_parameter_type_still_gives_a_param_hint() -> None:
    # Issue #2217 的对照：没有同名类型参数时，``G g`` 仍然是项目类 ``G``。
    source = "class T {\n  String use(G g) { return g.over(1); }\n}\n"
    scope = JavaReceiverHintScope().for_function(_methods(source)["use"])
    assert scope.hint_for("g", None) == {"type": "G", "source": "param"}


_TYPE_PARAM_G = (
    'package com.ex;\npublic class G { public String over(int i) { return ""; } }\n'
)
_TYPE_PARAM_H = (
    'package com.ex;\npublic class H { public String over(int i) { return ""; } }\n'
)


async def _index_with_user(tmp_path: Path, user_source: str) -> str:
    """项目里有同名类 ``G`` 与 ``H``；``T.use`` 用 ``G`` 作类型参数或普通类型。"""
    for name, source in (
        ("G", _TYPE_PARAM_G),
        ("H", _TYPE_PARAM_H),
        ("T", user_source),
    ):
        path = tmp_path / P / (name + ".java")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return await _index(tmp_path)


@pytest.mark.asyncio
async def test_method_type_parameter_receiver_is_not_bound_to_same_named_class(
    tmp_path,
) -> None:
    # Issue #2217: ``<G extends H> use(G g)`` 里 ``g.over(1)`` 不是项目类 ``G.over`` 的调用。
    root = await _index_with_user(
        tmp_path,
        "package com.ex;\nclass T {\n  <G extends H> String use(G g) { return g.over(1); }\n}\n",
    )
    for result in await _answers(root, "G.over", "G.java"):
        assert _callers(result) == set()
        assert _possible(result) == {"use"}
        assert result["completeness"] != "complete"


@pytest.mark.asyncio
async def test_class_type_parameter_receiver_is_not_bound_to_same_named_class(
    tmp_path,
) -> None:
    # Issue #2217: 类级类型参数 ``class T<G extends H>`` 同样遮蔽项目类 ``G``。
    root = await _index_with_user(
        tmp_path,
        "package com.ex;\nclass T<G extends H> {\n  String use(G g) { return g.over(1); }\n}\n",
    )
    for result in await _answers(root, "G.over", "G.java"):
        assert _callers(result) == set()
        assert _possible(result) == {"use"}
        assert result["completeness"] != "complete"


@pytest.mark.asyncio
async def test_field_type_is_not_shadowed_by_a_method_type_parameter(
    tmp_path,
) -> None:
    # #2217 Codex：字段 ``G field`` 是项目类 ``G``，方法的 <G> 与它无关，调用仍绑定。
    root = await _index_with_user(
        tmp_path,
        "package com.ex;\nclass T {\n  G field;\n  <G> void use() { field.over(1); }\n}\n",
    )
    for result in await _answers(root, "G.over", "G.java"):
        assert _callers(result) == {"use"}
        assert result["completeness"] == "complete"


@pytest.mark.asyncio
async def test_ordinary_parameter_receiver_still_binds_to_the_named_class(
    tmp_path,
) -> None:
    # Issue #2217 的对照：没有类型参数 ``G`` 时，``G g`` 仍然绑定到项目类 ``G``。
    root = await _index_with_user(
        tmp_path,
        "package com.ex;\nclass T {\n  String use(G g) { return g.over(1); }\n}\n",
    )
    for result in await _answers(root, "G.over", "G.java"):
        assert _callers(result) == {"use"}
        assert result["completeness"] == "complete"
