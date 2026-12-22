"""#1743：Java 经声明类型的调用（虚分派）。

规则：``x.m()`` 中 ``x`` 的静态类型为 ``S`` 时，``S.m``（或 ``S`` 最近的项目祖先上的
``m``）是确定目标；``S`` 的子类型（``extends`` / ``implements``）中的覆写是可能目标
（``name_only_sites`` / ``NAME_ONLY_INBOUND``），从不确定，也从不省略。

dogfood 第 10 轮 gson：经超类型 / 接口接收者的调用 0/11 被列出；经声明类型的调用
（``gson.getDelegateAdapter`` 等）全部只是同名匹配。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool

P = "src/main/java/com/ex/"
_FILES = {
    P
    + "Shape.java": "package com.ex;\n\npublic interface Shape {\n  double area();\n}\n",
    P
    + "AbstractShape.java": (
        "package com.ex;\n\npublic abstract class AbstractShape implements Shape {\n"
        "  public abstract double area();\n\n"
        '  public String describe() {\n    return "a" + area();\n  }\n}\n'
    ),
    P
    + "Circle.java": (
        "package com.ex;\n\npublic class Circle extends AbstractShape {\n"
        "  @Override\n  public double area() {\n    return 3.14;\n  }\n}\n"
    ),
    P
    + "Square.java": (
        "package com.ex;\n\npublic class Square extends AbstractShape {\n"
        "  @Override\n  public double area() {\n    return 1;\n  }\n\n"
        "  public double side() {\n    return 1;\n  }\n}\n"
    ),
    P
    + "Box.java": (
        "package com.ex;\n\npublic class Box<T extends Shape> {\n  private final T item;\n\n"
        "  public Box(T item) {\n    this.item = item;\n  }\n\n"
        "  public T get() {\n    return item;\n  }\n\n"
        "  public double size() {\n    return item.area();\n  }\n}\n"
    ),
    P
    + "Printer.java": (
        "package com.ex;\n\npublic class Printer {\n"
        "  public void print(int x) {}\n\n  public void print(String s) {}\n\n"
        "  public int size() {\n    return 0;\n  }\n}\n"
    ),
    P
    + "Use.java": (
        "package com.ex;\n\nimport java.util.List;\n\npublic class Use {\n"
        "  private AbstractShape field;\n  private Printer shadow;\n\n"
        "  double a(Shape s) {\n    return s.area();\n  }\n\n"
        "  double b(Circle c) {\n    return c.area();\n  }\n\n"
        "  double c() {\n    Square sq = new Square();\n    return sq.side();\n  }\n\n"
        "  String d() {\n    this.field.area();\n    return field.describe();\n  }\n\n"
        "  Shape e(Box<Circle> box) {\n    return box.get();\n  }\n\n"
        "  double f(List<Shape> shapes) {\n    double t = 0;\n"
        "    for (Shape s : shapes) {\n      t += s.area();\n    }\n    return t + shapes.size();\n  }\n\n"
        "  void g(Printer p) {\n    p.print(1);\n  }\n\n"
        "  int h() {\n    int n = shadow.size();\n    Square shadow = new Square();\n    return n;\n  }\n}\n"
    ),
}


async def _index(root: Path) -> str:
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    for rel_path, text in _FILES.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    indexed = await CodeGraphFullIndexTool(str(root)).execute(
        {"mode": "full", "max_files": 50}
    )
    assert indexed["published"] is True
    return str(root)


@pytest.fixture
async def project(tmp_path) -> str:
    return await _index(tmp_path)


async def _answers(root: str, qual: str, file_name: str) -> list[dict]:
    """限定名与裸名两种问法（#1740）：两者必须一致地遵守规则。"""
    bare = qual.rsplit(".", 1)[-1]
    out = []
    for name in (qual, bare):
        out.append(
            await CodeGraphCallersTool(root).execute(
                {
                    "function_name": name,
                    "file_path": P + file_name,
                    "include_bodies": False,
                }
            )
        )
    return out


def _callers(result: dict) -> set[str]:
    return {c["name"] for c in result.get("callers") or []}


def _possible(result: dict) -> set[str]:
    return {s["caller"].rsplit(".", 1)[-1] for s in result.get("name_only_sites") or []}


@pytest.mark.asyncio
async def test_interface_receiver_binds_the_interface_method(project) -> None:
    for result in await _answers(project, "Shape.area", "Shape.java"):
        assert {"a", "f"} <= _callers(result)
        assert result["completeness"] != "complete"


@pytest.mark.asyncio
async def test_override_lists_supertype_receivers_as_possible_never_certain(
    project,
) -> None:
    for result in await _answers(project, "Circle.area", "Circle.java"):
        assert _callers(result) == {"b"}
        # Shape / AbstractShape receivers and the implicit this.area() in describe()
        # may dispatch to Circle.area: possible, never omitted.
        assert {"a", "d", "f", "describe"} <= _possible(result)
        assert "NAME_ONLY_INBOUND" in result["completeness_reasons"]
        assert result["completeness"] != "complete"


@pytest.mark.asyncio
async def test_abstract_class_receiver_and_implicit_this(project) -> None:
    for result in await _answers(project, "AbstractShape.area", "AbstractShape.java"):
        assert {"describe", "d"} <= _callers(result)
    for result in await _answers(
        project, "AbstractShape.describe", "AbstractShape.java"
    ):
        assert _callers(result) == {"d"}
        assert result["completeness"] == "complete"


@pytest.mark.asyncio
async def test_local_and_generic_typed_receivers_bind(project) -> None:
    for result in await _answers(project, "Square.side", "Square.java"):
        assert _callers(result) == {"c"}
        assert result["completeness"] == "complete"
    # ``Box<Circle> box`` is a Box: the type argument is dropped.
    for result in await _answers(project, "Box.get", "Box.java"):
        assert _callers(result) == {"e"}
        assert result["completeness"] == "complete"


@pytest.mark.asyncio
async def test_type_variable_receiver_is_not_bound(project) -> None:
    # ``T item`` with ``<T extends Shape>``: the type variable is not a project class.
    for result in await _answers(project, "Shape.area", "Shape.java"):
        assert "size" not in _callers(result)
    for result in await _answers(project, "Circle.area", "Circle.java"):
        assert "size" not in _callers(result)
        assert result["completeness"] != "complete"


@pytest.mark.asyncio
async def test_overloaded_method_is_not_bound(project) -> None:
    for result in await _answers(project, "Printer.print", "Printer.java"):
        assert "g" not in _callers(result)
        assert result["completeness"] != "complete"


@pytest.mark.asyncio
async def test_external_type_and_shadowed_field_are_not_bound(project) -> None:
    # ``shapes.size()`` is java.util.List.size; ``shadow.size()`` before a local
    # ``Square shadow`` refers to the Printer field but cannot be told apart by name.
    for result in await _answers(project, "Printer.size", "Printer.java"):
        assert "f" not in _callers(result)
        assert "h" not in _callers(result)


_ANON = {
    P
    + "Adapter.java": (
        "package com.ex;\n\npublic abstract class Adapter<T> {\n  abstract long[] values(T t);\n\n"
        "  public long first(T t) {\n    return values(t)[0];\n  }\n}\n"
    ),
    P
    + "Adapters.java": (
        "package com.ex;\n\npublic final class Adapters {\n"
        "  static final Adapter<String> STRING =\n      new Adapter<String>() {\n"
        "        @Override\n        long[] values(String s) {\n          return new long[] {s.length()};\n        }\n      };\n}\n"
    ),
    P
    + "Client.java": (
        'package com.ex;\n\npublic class Client {\n  long a(Adapter<String> ad) {\n    return ad.values("x")[0];\n  }\n}\n'
    ),
}


@pytest.mark.asyncio
async def test_anonymous_subclass_override_lists_base_class_dispatch(tmp_path) -> None:
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    for rel_path, text in _ANON.items():
        path = tmp_path / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    indexed = await CodeGraphFullIndexTool(str(tmp_path)).execute(
        {"mode": "full", "max_files": 50}
    )
    assert indexed["published"] is True

    result = await CodeGraphCallersTool(str(tmp_path)).execute(
        {
            "function_name": "values",
            "file_path": P + "Adapters.java",
            "include_bodies": False,
        }
    )

    # gson ``IntegerFieldsTypeAdapter.write`` calls the abstract ``integerValues(value)``;
    # the anonymous ``new IntegerFieldsTypeAdapter<Period>() {...}`` override may run.
    assert {"first", "a"} <= _possible(result)
    assert result["completeness"] != "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("one_hop", [False, True])
async def test_dispatch_sites_distinguish_typed_overrides_from_names(
    tmp_path, monkeypatch, one_hop
):
    from tree_sitter_analyzer import navigation_graph
    from tree_sitter_analyzer.mcp.tools.callers_agent_fields import answer_etag

    monkeypatch.setattr(navigation_graph, "MIN_INDEX_BYTES", 0 if one_hop else 10**12)
    src = tmp_path / P
    src.mkdir(parents=True)
    (src / "Service.java").write_text(
        "package com.ex;\npublic class Service {\n"
        "  interface Port<T> { void send(T msg); }\n"
        "  final Port<String> port;\n"
        "  Service(Impl impl) { this.port = impl; }\n"
        '  void invoke() { port.send("a"); }\n'
        '  void direct(Impl impl) { impl.send("b"); }\n'
        "}\n",
        encoding="utf-8",
    )
    (src / "Impl.java").write_text(
        "package com.ex;\npublic class Impl implements Service.Port<String> {\n"
        "  public void send(String msg) {}\n}\n"
        "class Other { public void send(String msg) {} }\n",
        encoding="utf-8",
    )
    root = await _index(tmp_path)
    tool = CodeGraphCallersTool(root)
    result = await tool.execute({"function_name": "Impl.send", "output_format": "json"})
    assert _callers(result) == {"direct"}
    assert result["java_dispatch_sites"] == [
        {
            "file": P + "Service.java",
            "line": 6,
            "caller": "Service.invoke",
            "static_target": "Port.send",
            "declaration_file": P + "Service.java",
            "declaration_line": 3,
            "receiver_type": "Port",
            "type_source": "field",
        }
    ]
    assert result["java_dispatch_sites_total"] == 1
    assert result["java_dispatch_sites_truncated"] is False
    assert "possible Java dispatch" in result["agent_summary"]["summary_line"]
    assert result["completeness"] != "complete"
    old = dict(result)
    del old["java_dispatch_sites"]
    assert answer_etag(old) != result["answer_etag"]
    other = await tool.execute({"function_name": "Other.send", "output_format": "json"})
    assert "java_dispatch_sites" not in other
    circle = await tool.execute(
        {"function_name": "Circle.area", "output_format": "json"}
    )
    assert {"Use.a", "Use.d", "Use.f"} <= {
        s["caller"] for s in circle["java_dispatch_sites"]
    }
    assert _callers(circle) == {"b"}


@pytest.mark.asyncio
async def test_override_blocks_exhaustive_bound_before_project_scan(
    tmp_path, monkeypatch
):
    from tree_sitter_analyzer.mcp.tools import callers_absence

    src = tmp_path / P
    src.mkdir(parents=True)
    (src / "Handler.java").write_text(
        "package com.ex;\ninterface Handler { void runTask(); }\n"
        "class Worker implements Handler {\n"
        "  @Override public void runTask() {}\n}\n"
        "class Job { void go(Handler h) { h.runTask(); } }\n",
        encoding="utf-8",
    )
    (src / "Bare.java").write_text(
        "package com.ex;\nclass Bare implements Handler { public void runTask() {} }\n",
        encoding="utf-8",
    )
    root = await _index(tmp_path)
    scans = []
    scan = callers_absence._reference_scan

    def measured(*args, **kwargs):
        scans.append(args[2])
        return scan(*args, **kwargs)

    monkeypatch.setattr(callers_absence, "_reference_scan", measured)
    tool = CodeGraphCallersTool(root)
    answer = await tool.execute(
        {"function_name": "Worker.runTask", "output_format": "json"}
    )
    assert answer["java_dispatch_sites"][0]["line"] == 6
    assert answer["open_sites"] == {"enumerated": False, "reason": "NO_SITE_LIST"}
    assert answer["verdict"] == "REVIEW"
    assert answer["completeness"] == "unknown"
    assert scans == []
    await tool.execute({"function_name": "Printer.size", "output_format": "json"})
    assert scans == ["size"]
    bare = await tool.execute(
        {"function_name": "Bare.runTask", "output_format": "json"}
    )
    assert bare["java_dispatch_sites"][0]["line"] == 6
    assert scans == ["size", "runTask"]


@pytest.mark.asyncio
async def test_dispatch_evidence_fails_closed_on_ambiguous_paths(tmp_path):
    from tree_sitter_analyzer.ast_cache import ASTCache
    from tree_sitter_analyzer.mcp.tools.callers_java_dispatch import _ancestors

    src = tmp_path / P
    src.mkdir(parents=True)
    (src / "Outside.java").write_text(
        "package other; public interface Outside {}\n", encoding="utf-8"
    )
    (src / "Impl.java").write_text(
        "package com.ex; class Impl implements Outside, Missing {}\n", encoding="utf-8"
    )
    classes = [f"class T{i} extends T{i+1} {{}}" for i in range(33)]
    (src / "Chain.java").write_text(
        "package com.ex;\n" + "\n".join(classes) + "\nclass T33 {}\n", encoding="utf-8"
    )
    cache = ASTCache(await _index(tmp_path))
    try:
        conn = cache.get_conn()
        assert _ancestors(conn, (P + "Impl.java", "Impl"), "send") == set()
        assert _ancestors(conn, (P + "Chain.java", "T0"), "run") == set()
        assert _ancestors(conn, (P + "Printer.java", "Printer"), "print") == set()
    finally:
        cache.close()


@pytest.mark.asyncio
async def test_dispatch_only_reports_bound_sites_and_does_not_hide_staleness(project):
    from tree_sitter_analyzer.ast_cache import ASTCache
    from tree_sitter_analyzer.call_graph import CachedCallGraph
    from tree_sitter_analyzer.mcp.tools.callers_agent_fields import (
        callers_delta_response,
    )
    from tree_sitter_analyzer.mcp.tools.callers_java_dispatch import (
        attach_dispatch,
        dispatch_sites,
    )

    cache = ASTCache(project)
    graph = CachedCallGraph(project, cache=cache, fallback=False)
    try:
        found = await CodeGraphCallersTool(project).execute(
            {"function_name": "Circle.area", "output_format": "json"}
        )
        sites = found["java_dispatch_sites"]
        assert callers_delta_response(found, found["callers"], "Circle.area") is None
        assert dispatch_sites(graph, cache, "Circle.area", None, sites) == sites
        wrong = [dict(sites[0], line=999)]
        assert dispatch_sites(graph, cache, "Circle.area", None, wrong) == []
        assert dispatch_sites(graph, cache, "Unknown.area", None, sites) == []
        assert dispatch_sites(graph, None, "Circle.area", None, sites) == []
        stale = {"stale": True}
        attach_dispatch(stale, sites)
        assert stale == {"stale": True}
        many = {"agent_summary": {"summary_line": "test", "next_step": "test"}}
        attach_dispatch(many, [dict(sites[0], line=i + 1) for i in range(21)])
        assert many["java_dispatch_sites_total"] == 21
        assert many["java_dispatch_sites_truncated"] is True
        assert len(many["java_dispatch_sites"]) == 20
    finally:
        cache.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", ["api.Port", "Port"])
async def test_java_dispatch_resolves_package_before_ambiguity(tmp_path, parent):
    src = tmp_path / P
    src.mkdir(parents=True)
    for package in ("api", "unrelated"):
        folder = tmp_path / "src/main/java" / package
        folder.mkdir()
        (folder / "Port.java").write_text(
            f"package {package};\npublic interface Port {{ void send(); }}\n"
        )
    imports = "import api.Port;\n" if parent == "Port" else ""
    (src / "Impl.java").write_text(
        f"package com.ex;\n{imports}class Impl implements {parent} {{\n"
        "  public void send() {}\n}\n"
    )
    (src / "Client.java").write_text(
        "package com.ex;\nimport api.Port;\nclass Client {\n"
        " void forward(Port port) { port.send(); }\n}\n"
    )
    tool = CodeGraphCallersTool(await _index(tmp_path))
    answer = await tool.execute({"function_name": "Impl.send"})
    assert [s["declaration_file"] for s in answer.get("java_dispatch_sites", [])] == [
        "src/main/java/api/Port.java"
    ]


@pytest.mark.asyncio
async def test_java_dispatch_inherited_declaration_excludes_sibling(tmp_path):
    src = tmp_path / P
    src.mkdir(parents=True)
    (src / "Impl.java").write_text(
        "package com.ex;\ninterface Base { void send(); }\n"
        "interface Sub extends Base {}\ninterface Sibling extends Base {}\n"
        "class Impl implements Sub { public void send() {} }\n"
        "class Client {\n void forward(Sub port) { port.send(); }\n"
        " void other(Sibling port) { port.send(); }\n}\n"
    )
    tool = CodeGraphCallersTool(await _index(tmp_path))
    answer = await tool.execute({"function_name": "Impl.send"})
    assert [
        (s["caller"], s["receiver_type"], s["static_target"])
        for s in answer.get("java_dispatch_sites", [])
    ] == [("Client.forward", "Sub", "Base.send")]


@pytest.mark.asyncio
async def test_java_dispatch_never_promotes_static_hiding(tmp_path):
    src = tmp_path / P
    src.mkdir(parents=True)
    (src / "Impl.java").write_text(
        "package com.ex;\nclass Base { public static void send() {} }\n"
        "class Impl extends Base { public static void send() {} }\n"
        "class Client { void forward(Base b) { b.send(); } }\n"
    )
    tool = CodeGraphCallersTool(await _index(tmp_path))
    answer = await tool.execute({"function_name": "Impl.send"})
    assert "forward" in _possible(answer)
    assert "java_dispatch_sites" not in answer


@pytest.mark.asyncio
async def test_dispatch_checks_live_modifiers_without_reparsing_unchanged_text(
    project, monkeypatch
):
    from tree_sitter_analyzer import navigation_graph as nav
    from tree_sitter_analyzer.ast_cache import ASTCache
    from tree_sitter_analyzer.mcp.tools import callers_java_dispatch as dispatch
    from tree_sitter_analyzer.mcp.tools import callers_java_overrides as overrides

    cache = ASTCache(project)
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    graph = nav.relation_graph(project, cache, "Circle.area")
    assert graph is not None and graph._navigation_evidence is not None
    count = []
    parse = overrides._parse

    def measured(text):
        count.append(1)
        return parse(text)

    try:
        answer = await CodeGraphCallersTool(project).execute(
            {"function_name": "Circle.area"}
        )
        sites = [s for s in answer["java_dispatch_sites"] if s["caller"] == "Use.a"]
        monkeypatch.setattr(overrides, "_parse", measured)

        def query():
            return dispatch.dispatch_sites(graph, cache, "Circle.area", None, sites)

        assert query() == sites
        count.clear()
        assert query() == sites
        assert count == []
        base = Path(project) / P / "Shape.java"
        base.write_text(
            base.read_text().replace(
                "double area();", "static double area() { return 0; }"
            )
        )
        assert query() == []
        assert count == [1]
        base.unlink()
        assert query() == []
    finally:
        cache.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, 33])
async def test_dispatch_caps_duplicate_type_lookup(tmp_path, count):
    from tree_sitter_analyzer.ast_cache import ASTCache
    from tree_sitter_analyzer.mcp.tools.callers_java_dispatch import _ancestors

    src = tmp_path / P
    src.mkdir(parents=True)
    (src / "Many.java").write_text("package com.ex;\nclass Many implements Shared {}\n")
    for i in range(count):
        package = "com.ex" if count == 2 else f"p{i}"
        (src / f"Other{i}.java").write_text(
            f"package {package};\ninterface Shared {{}}\n"
        )
    cache = ASTCache(await _index(tmp_path))
    try:
        assert _ancestors(cache.get_conn(), (P + "Many.java", "Many"), "run") == set()
    finally:
        cache.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("one_hop", [True, False])
async def test_direct_new_receiver(tmp_path, monkeypatch, one_hop) -> None:
    """直接构造有具体类型，工厂返回值、重载、外部类型不具有同等证据。"""
    from tree_sitter_analyzer import navigation_graph as nav

    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1 if one_hop else 10**12)
    (tmp_path / "Direct.java").write_text(
        """package caller;
import com.ex.Square;
import com.ex.Printer;
class Direct {
  double exact() { return new Square().side(); }
  double chain() { return new Factory().build().side(); }
  void overloaded() { new Printer().print(1); }
}
""",
        encoding="utf-8",
    )
    (tmp_path / "Other.java").write_text(
        """package other;
import external.Square;
class Other {
  double foreign() { return new Square().side(); }
}
""",
        encoding="utf-8",
    )
    root = await _index(tmp_path)
    for result in await _answers(root, "Square.side", "Square.java"):
        assert _callers(result) == {"c", "exact"}
        assert {"chain", "foreign"} <= _possible(result)
    for result in await _answers(root, "Printer.print", "Printer.java"):
        assert "overloaded" not in _callers(result)


def test_direct_new_without_java_context_stays_unbound():
    from tree_sitter_analyzer.cached_edge_resolution import CachedEdgeResolver

    resolver = CachedEdgeResolver(
        functions_by_name={}, functions_by_file={}, file_import_map={}
    )
    edge = {
        "language": "java",
        "callee_full": "new Square().side",
        "callee_name": "side",
    }
    assert resolver.resolve(edge, "Use.java").certain == []


@pytest.mark.asyncio
@pytest.mark.parametrize("one_hop", [True, False])
async def test_direct_new_rejects_duplicate_fqn(tmp_path, monkeypatch, one_hop):
    from tree_sitter_analyzer import navigation_graph as nav

    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1 if one_hop else 10**12)
    (tmp_path / "Square.java").write_text(
        "package com.ex;\npublic class Square { public double side(){ return 2; } }\n"
    )
    (tmp_path / "Build.java").write_text(
        "package com.ex;\nclass Build { double make(){ return new Square().side(); } }\n"
    )
    root = await _index(tmp_path)
    for result in await _answers(root, "Square.side", "Square.java"):
        assert "make" not in _callers(result)
        assert "make" in _possible(result)


def test_legacy_java_edge_cannot_bind_python_by_name():
    from tree_sitter_analyzer.cached_edge_resolution import CachedEdgeResolver
    from tree_sitter_analyzer.call_graph import FunctionRef

    foreign = FunctionRef("lib.py", "target", 1, "python")
    resolver = CachedEdgeResolver(
        functions_by_name={"target": [foreign]},
        functions_by_file={"lib.py": [foreign]},
        file_import_map={},
    )
    edge = {
        "language": "java",
        "callee_full": "target",
        "callee_name": "target",
        "callee_resolution": "project",
        "callee_resolved_file": "lib.py",
    }
    assert resolver.resolve(edge, "Use.java").certain == []


def test_java_single_global_keeps_compatible_definition():
    from tree_sitter_analyzer.synapse_resolver._java_context import JavaResolverContext
    from tree_sitter_analyzer.synapse_resolver._java_resolution import (
        resolve_java_callee,
    )

    ctx = JavaResolverContext(
        file_languages={"Use.java": "java", "Lib.java": "java"},
        global_name_table={"target": [("Lib.java", 42)]},
    )
    assert resolve_java_callee("target", "target", "Use.java", ctx) == (
        42,
        "project",
        "Lib.java",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("one_hop", [True, False])
async def test_direct_new_rejects_possible_inherited_overloads(
    tmp_path, monkeypatch, one_hop
):
    """外部祖先、继承重载和隐式 Object 方法都可能改变被调用的声明。"""
    from tree_sitter_analyzer import navigation_graph as nav

    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1 if one_hop else 10**12)
    files = {
        "Base": "class Base { public void choose() {} }",
        "Middle": "class Middle extends Base {}",
        "Foo": "class Foo extends Middle { public void choose(String s) {} }",
        "Remote": "class Remote extends External { public void other(String s) {} }",
        "Widget": "class Widget { public String toString(int n) { return null; } }",
        "Check": """class Check {
          void fromBase() { new Foo().choose(); }
          void fromExternal() { new Remote().other(); }
          void fromObject() { new Widget().toString(); }
        }""",
    }
    for name, source in files.items():
        path = tmp_path / P / (name + ".java")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("package com.ex;\n" + source + "\n", encoding="utf-8")
    root = await _index(tmp_path)
    for owner, method, caller in [
        ("Foo", "choose", "fromBase"),
        ("Base", "choose", "fromBase"),
        ("Remote", "other", "fromExternal"),
        ("Widget", "toString", "fromObject"),
    ]:
        for result in await _answers(root, f"{owner}.{method}", owner + ".java"):
            assert caller not in _callers(result)
            assert caller in _possible(result)
