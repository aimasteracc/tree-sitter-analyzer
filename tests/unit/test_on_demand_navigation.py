"""大索引一跳查询与全图的差分测试。"""

from __future__ import annotations

import pytest

from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.call_graph import CachedCallGraph
from tree_sitter_analyzer.mcp.tools.callees_tool import CodeGraphCalleesTool
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.resident import loader


def _index(root):
    cache = ASTCache(str(root))
    try:
        cache.index_project(workers=0)
    finally:
        cache.close()


@pytest.fixture
def project(tmp_path):
    (tmp_path / "lib.py").write_text(
        "def leaf(): pass\ndef target(): leaf()\ndef unrelated(): leaf()\n"
    )
    (tmp_path / "app.py").write_text(
        "from lib import target as run\ndef start(): run()\n"
        "class A:\n    def target(self): pass\n"
        "class B:\n    def target(self): pass\n"
        "def other(obj): obj.target()\n"
    )
    _index(tmp_path)
    return str(tmp_path)


@pytest.mark.asyncio
async def test_one_hop_never_materializes_unrelated_edges(project, monkeypatch):
    async def answers():
        return [
            await tool(project_root=project).execute({"function_name": name})
            for tool in (CodeGraphCallersTool, CodeGraphCalleesTool)
            for name in ("target", "A.target", "start")
        ]

    expected = await answers()
    from tree_sitter_analyzer import navigation_graph as nav

    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(
        CachedCallGraph, "_build_from_cache", lambda *_: pytest.fail("full graph")
    )
    assert await answers() == expected


def test_loader_defers_full_graph(project, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav

    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(loader, "_skip_reason", lambda _: None)
    monkeypatch.setattr(loader, "_lease", lambda _: None)
    monkeypatch.setattr(
        loader, "_bind_snapshot_graph", lambda _: pytest.fail("full snapshot")
    )
    assert loader.load(project)["graph"] == {"deferred": True}


def test_reuse_scoped_rows_eviction_and_invalidation(project, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav

    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    version = ["first"]
    monkeypatch.setattr(nav, "_identity", lambda cache: version[0])
    cache = ASTCache(project)
    try:
        fetch = nav.graph_input_rows.read_call_edge_rows_matching
        reads = []

        def count(conn, columns):
            rows = fetch(conn, columns)
            reads.append([row["callee_name"] for row in rows.to_dicts()])
            return rows

        monkeypatch.setattr(nav.graph_input_rows, "read_call_edge_rows_matching", count)
        a = nav.relation_graph(project, cache, "target")
        b = nav.relation_graph(project, cache, "A.target")
        assert a._callers is b._callers and a._cache is None
        assert len(reads) == 1 and "run" in reads[0] and reads[0].count("leaf") == 1
        for name in ("leaf", "start", "other", "unrelated"):
            graph = nav.relation_graph(project, cache, name)
            assert graph._functions is a._functions
        assert nav.relation_graph(project, cache, "target")._callers is not a._callers
        assert len(reads) == 6
        version[0] = "second"
        changed = nav.relation_graph(project, cache, "target")
        assert changed._functions is not a._functions
        version[0] = None
        cold = nav.relation_graph(project, cache, "target")
        assert (
            nav.relation_graph(project, cache, "target")._functions
            is not cold._functions
        )
    finally:
        cache.close()


def test_damaged_read_does_not_publish_a_view(project, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav

    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(nav, "_identity", lambda cache: "stable")
    cache = ASTCache(project)
    try:
        original = nav._resolve_edge

        def interrupt(*args):
            raise MemoryError

        monkeypatch.setattr(nav, "_resolve_edge", interrupt)
        with pytest.raises(MemoryError):
            nav.relation_graph(project, cache, "target")
        monkeypatch.setattr(nav, "_resolve_edge", original)
        graph = nav.relation_graph(project, cache, "target")
        assert graph.callees_of("target")
        graph._func_by_name["A.target"] = []
        assert nav.relation_graph(project, cache, "A.target") is None
        assert nav.relation_graph(project, cache, "target()") is None
        assert not nav.large_index(None)
        assert not nav.large_index(project + "/missing")
    finally:
        cache.close()


@pytest.mark.asyncio
async def test_qualified_callees_do_not_union_other_receivers(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav

    (tmp_path / "sample.py").write_text(
        "def alpha(): pass\ndef beta(): pass\n"
        "class A:\n    def run(self): alpha()\n"
        "class B:\n    def run(self): beta()\n"
    )
    _index(tmp_path)
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    tool = CodeGraphCalleesTool(project_root=str(tmp_path))
    monkeypatch.setattr(tool, "_cache_call_graph_built", lambda _: True)
    result = await tool.execute({"function_name": "A.run"})
    assert [row["name"] for row in result["callees"]] == ["alpha"]


def test_java_evidence_loaded_once_per_index(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav
    from tree_sitter_analyzer.synapse_resolver import _java_typed

    (tmp_path / "Example.java").write_text(
        "class Example extends Parent {\n void f(){ first(); }\n void g(){ second(); }\n}\n"
    )
    _index(tmp_path)
    cache = ASTCache(str(tmp_path))
    loads = []
    original = _java_typed.load_java_call_context

    def record(conn, **kwargs):
        loads.append(1)
        return original(conn, **kwargs)

    monkeypatch.setattr(_java_typed, "load_java_call_context", record)
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(nav, "_identity", lambda _: "one")
    try:
        for method in ("f", "g"):
            assert nav.relation_graph(str(tmp_path), cache, method)._built
        assert loads == [1]
    finally:
        cache.close()


def test_changed_identity_during_read_abandons_view(project, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav

    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    versions = iter(("before", "after"))
    monkeypatch.setattr(nav, "_identity", lambda cache: next(versions))
    cache = ASTCache(project)
    try:
        assert nav.relation_graph(project, cache, "target") is None
        assert nav._current is None
    finally:
        cache.close()


def test_small_certified_index_still_warms_and_binds(project, monkeypatch):
    from tree_sitter_analyzer import call_graph_warm

    monkeypatch.setattr(loader, "_skip_reason", lambda _: None)
    monkeypatch.setattr(loader, "_lease", lambda _: None)
    monkeypatch.setattr(call_graph_warm, "warm_now", lambda _: {"warmed": True})
    bound = []
    monkeypatch.setattr(loader, "_bind_snapshot_graph", bound.append)
    result = loader.load(project)
    assert result["graph"] == {"warmed": True}
    assert bound == [project]


@pytest.mark.asyncio
async def test_new_generation_replaces_relation_answers(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav

    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    source = tmp_path / "reader.py"
    tool = CodeGraphCallersTool(project_root=str(tmp_path))
    for caller in ("before", "after_edit"):
        source.write_text(f"def leaf(): pass\ndef {caller}(): leaf()\n")
        _index(tmp_path)
        response = await tool.execute({"function_name": "leaf"})
        assert [ref["name"] for ref in response["callers"]] == [caller]


def test_java_navigation_reads_only_reachable_files(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav

    for path, source in {
        "Base.java": "package a;\npublic class Base {\n public void target() {}\n}",
        "Middle.java": "package b;\nimport a.*;\npublic class Middle extends Base {}",
        "Example.java": (
            "package c;\nimport b.Middle;\npublic class Example extends Middle {\n"
            " void run(){ target(); }\n void repeat(){ target(); }\n}"
        ),
        "Noise.java": "package d;\nclass Base {\n public void target() {}\n}",
    }.items():
        (tmp_path / path).write_text(source)
    _index(tmp_path)
    root = str(tmp_path)
    cache = ASTCache(root)
    try:
        full = CachedCallGraph(root, fallback=False)
        full._cache = cache
        expected = full.callees_of("Example.run")
        assert [ref["file"] for ref in expected] == ["Base.java"]
        monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
        monkeypatch.setattr(nav, "_identity", lambda _: "stable")
        queries = []
        cache.get_conn().set_trace_callback(queries.append)
        assert (
            nav.relation_graph(root, cache, "run").callees_of("Example.run") == expected
        )
        assert (
            nav.relation_graph(root, cache, "repeat").callees_of("Example.repeat")
            == expected
        )
        reads = [q.lower() for q in queries]
        assert (
            sum(
                "symbols_json" in q
                and "from ast_index" in q
                and "language = 'python'" not in q
                and "where file_path =" not in q
                for q in reads
            )
            == 1
        )
        for table in ("ast_imports", "ast_symbol_rows"):
            details = [q for q in reads if f"from {table} where file_path =" in q]
            assert len(details) == 3
            for path in ("base", "middle", "example"):
                assert sum(f"'{path}.java'" in q for q in details) == 1
    finally:
        cache.close()


def test_lazy_java_missing_position_and_static_import(tmp_path):
    import sqlite3

    from tree_sitter_analyzer import navigation_graph as nav
    from tree_sitter_analyzer.synapse_resolver._java_typed import java_inherited_method

    (tmp_path / "Sample.java").write_text(
        "package p;\nimport static other.Util.shadow;\n"
        "class Base {\n void missing() {}\n void shadow() {}\n"
        " void pick() {}\n void pick(int arg) {}\n void valid() {}\n}\n"
        "class Child extends Base {\n void run() { valid(); }\n}\n"
    )
    _index(tmp_path)
    cache = ASTCache(str(tmp_path))
    conn = sqlite3.connect(":memory:")
    try:
        cache.get_conn().backup(conn)
        conn.execute("DELETE FROM ast_symbol_rows WHERE name = 'missing'")
        directory = nav._Index(str(tmp_path), cache)
        java = directory.java
        directory.view(str(tmp_path), cache, "missing")
        bundle = java.bind(conn, None)
        assert not java.loaded and java.index.prepare_file is None
        assert bundle[0].prepare_file is not None

        def resolve(name):
            return java_inherited_method(*bundle, "Sample.java", "Child", name)

        assert resolve("shadow") is None
        assert resolve("missing") is None
        assert resolve("pick") is None
        assert resolve("valid") == ("Sample.java", "Base", 8)
        assert java.loaded == {"Sample.java"}
        assert "shadow" in java.index.methods[("Sample.java", "Base")]
        assert "missing" not in java.index.methods[("Sample.java", "Base")]
    finally:
        conn.close()
        cache.close()


def test_java_views_materialize_only_requested_definitions(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav

    (tmp_path / "Example.java").write_text(
        "package p;\nclass Parent {\n void first() {}\n void second() {}\n}\n"
        "class Example extends Parent {\n void f() { first(); }\n"
        " void g() { second(); }\n void unrelated() {}\n}"
    )
    _index(tmp_path)
    root = str(tmp_path)
    cache = ASTCache(root)
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(nav, "_identity", lambda _: "stable")
    try:
        a = nav.relation_graph(root, cache, "f")
        assert {ref.name for ref in a._functions} == {"f", "first"}
        assert [r["name"] for r in a.callees_of("Example.f")] == ["first"]
        b = nav.relation_graph(root, cache, "g")
        assert {ref.name for ref in b._functions} == {"g", "second"}
        assert [r["name"] for r in b.callees_of("Example.g")] == ["second"]
        assert {ref.name for ref in a._functions} == {"f", "first"}
        assert nav.relation_graph(root, cache, "f")._functions is a._functions
    finally:
        cache.close()


def test_query_cost_never_aggregates_all_symbols(project, monkeypatch):
    from tree_sitter_analyzer.cache import query_cost

    monkeypatch.setattr(ASTCache, "get_stats", lambda _: pytest.fail("aggregate"))
    assert query_cost._index_holds_rows(project)


def test_declaring_site_classification_shared_without_path_lookups(project):
    from tree_sitter_analyzer.graph.edge_store import EdgeStore
    from tree_sitter_analyzer.query_scope import query_scope

    cache = ASTCache(project)
    try:
        conn = cache.get_conn()
        store = EdgeStore(conn)
        before = store.unresolved_call_sites_in_file("app.py")
        excluded = store.excluded_call_sites_in_file("app.py")
        assert before or excluded
        sql = []
        conn.set_trace_callback(sql.append)
        with query_scope():
            assert store.unresolved_call_sites_in_file("app.py") == before
            assert store.excluded_call_sites_in_file("app.py") == excluded
        assert sum("FROM edges" in q for q in sql) == 1
        assert not any("FROM path_ids" in q for q in sql)
    finally:
        cache.close()


@pytest.mark.asyncio
async def test_java_repeat_reuses_index_evidence_only(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav
    from tree_sitter_analyzer.mcp.tools import callers_tool

    (tmp_path / "Example.java").write_text(
        "class Example {\n void run() { target(); }\n void target() {}\n}"
    )
    _index(tmp_path)
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(nav, "_identity", lambda _: "first")
    checks = []
    reader = callers_tool.unattributed_sites

    def count(*args):
        checks.append(1)
        return reader(*args)

    monkeypatch.setattr(callers_tool, "unattributed_sites", count)
    tool = CodeGraphCallersTool(project_root=str(tmp_path))
    args = {"function_name": "Example.target"}
    first = await tool.execute(args)
    assert first["caller_count"] == 1
    assert await tool.execute(args) == first
    assert checks == [1]
    monkeypatch.setattr(nav, "_identity", lambda _: "second")
    assert await tool.execute(args) == first
    assert checks == [1, 1]


def test_navigation_partial_index_tracks_alias_changes_and_old_readers(project):
    import sqlite3

    from tree_sitter_analyzer import navigation_graph as nav

    cache = ASTCache(project)
    copy = sqlite3.connect(":memory:")
    try:
        cache.get_conn().backup(copy)
        plan = copy.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM edges WHERE "
            + nav.NAVIGATION_FILTER
            + " ORDER BY rowid"
        ).fetchall()
        assert any("idx_edges_navigation" in row[3] for row in plan)
        assert nav._extra_names(copy, [], [])["target"]
        copy.execute(
            "UPDATE edges SET callee_resolution='unknown' WHERE callee_name='run'"
        )
        assert "target" not in nav._extra_names(copy, [], [])
        copy.rollback()
        copy.execute("DROP INDEX idx_edges_navigation")
        assert nav._extra_names(copy, [], [])["target"]
    finally:
        copy.close()
        cache.close()


def test_scoped_navigation_does_not_decode_unrelated_payloads(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav

    (tmp_path / "Example.java").write_text(
        "class Example {\n void f() { target(); }\n void target() {}\n}"
    )
    (tmp_path / "Noise.java").write_text("class Noise {\n void unrelatedMethod() {}\n}")
    _index(tmp_path)
    cache = ASTCache(str(tmp_path))
    try:
        monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
        decoded = nav.json.loads

        def check(raw, *args, **kwargs):
            assert "unrelatedMethod" not in str(raw)
            return decoded(raw, *args, **kwargs)

        monkeypatch.setattr(nav.json, "loads", check)
        graph = nav.relation_graph(str(tmp_path), cache, "f")
        assert [r["name"] for r in graph.callees_of("Example.f")] == ["target"]
    finally:
        cache.close()


def test_legacy_index_preserves_java_and_reexport_evidence(tmp_path):
    import sqlite3
    from types import SimpleNamespace

    from tree_sitter_analyzer import navigation_graph as nav

    (tmp_path / "Types.java").write_text(
        "interface I {}\nclass P {\n void leaf() {}\n}\n"
        "class C extends P implements I {\n void run(){ leaf(); missing(); }\n"
        " void next(){ unknown.external(); }\n}"
    )
    (tmp_path / "Empty.java").write_text("class Empty {}")
    _index(tmp_path)
    cache = ASTCache(str(tmp_path))
    copy = sqlite3.connect(":memory:")
    try:
        cache.get_conn().backup(copy)
        copy.execute("DROP TABLE ast_symbol_projection_state")
        copy.execute(
            "UPDATE edges SET kind='implements' WHERE kind='extends' AND target_node_id LIKE '%:I:%'"
        )
        copy.execute(
            "UPDATE edges SET callee_resolution='project', callee_resolved_file='Types.java' "
            "WHERE callee_name='external'"
        )
        legacy = SimpleNamespace(get_conn=lambda: copy, get_imports=cache.get_imports)
        index = nav._Index(str(tmp_path), legacy)
        first = index.view(str(tmp_path), legacy, "next")
        assert first._built and index.full
        assert (len(index.relations), len(index.extends)) == (2, 1)
        assert index.binding is not None
        second = index.view(str(tmp_path), legacy, "run")
        assert [r["name"] for r in second.callees_of("C.run")] == ["leaf"]
        assert second._functions is first._functions
        assert index.java.loaded == {"Types.java"}
        assert "leaf" in index.java.index.methods[("Types.java", "P")]
    finally:
        copy.close()
        cache.close()


def test_orphan_edge_does_not_require_caller_imports(tmp_path):
    import sqlite3
    from types import SimpleNamespace

    from tree_sitter_analyzer import navigation_graph as nav

    (tmp_path / "App.java").write_text("class App {\n void run(){ leaf(); }\n}")
    _index(tmp_path)
    cache = ASTCache(str(tmp_path))
    copy = sqlite3.connect(":memory:")
    try:
        cache.get_conn().backup(copy)
        copy.execute("UPDATE edges SET file_path='Missing.java' WHERE kind='calls'")
        fixture = SimpleNamespace(get_conn=lambda: copy)
        index = nav._Index(str(tmp_path), fixture)
        graph = index.view(str(tmp_path), fixture, "leaf")
        assert not index.full
        assert graph.callers_of("leaf") == []
    finally:
        copy.close()
        cache.close()


def test_view_fact_retries_partial_reads_and_isolates_results():
    from types import SimpleNamespace

    from tree_sitter_analyzer.mcp.tools.callers_tool import _view_fact

    graph = SimpleNamespace(_navigation_evidence={})
    sequence = iter([None, (None, []), (1, [{"name": "leaf"}])])

    def read():
        return _view_fact(graph, "inbound", ("leaf",), lambda: next(sequence))

    assert read() is None
    assert read() == (None, [])
    value = read()
    value[1][0]["name"] = "mutated"
    assert read() == (1, [{"name": "leaf"}])


@pytest.mark.asyncio
async def test_no_root_keeps_unfiltered_sites(project, monkeypatch):
    tool = CodeGraphCallersTool()
    cache = ASTCache(project)
    try:
        monkeypatch.setattr(tool, "_project_root", None)
        monkeypatch.setattr(
            tool,
            "_graph_for",
            lambda _: (CachedCallGraph(project, fallback=False), "cache"),
        )
        monkeypatch.setattr(tool, "_try_get_cache", lambda: cache)
        result = await tool.execute({"function_name": "target"})
        assert result["success"] and result["caller_count"] == 2
        assert sorted(r["name"] for r in result["callers"]) == ["other", "start"]
    finally:
        cache.close()


def test_force_full_index_builds_navigation_index(tmp_path):
    (tmp_path / "Example.java").write_text(
        "class Example {\n void run(){ leaf(); }\n void leaf(){}\n}"
    )
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_project(force=True, workers=0)
    finally:
        cache.close()
    cache = ASTCache(str(tmp_path))
    try:
        assert "idx_edges_navigation" in {
            row[1] for row in cache.get_conn().execute("PRAGMA index_list(edges)")
        }
    finally:
        cache.close()


def test_external_producer_only_reads_one_language(project):
    from tree_sitter_analyzer.mcp.tools.callers_external_producers import (
        ExternalProducers,
    )

    cache = ASTCache(project)
    try:
        sql = []
        cache.get_conn().set_trace_callback(sql.append)
        producers = ExternalProducers(cache, project)
        assert producers._language("app.py") == "python"
        assert producers._language("app.py") == "python"
        reads = [q for q in sql if "language FROM ast_index" in q]
        assert len(reads) == 1 and "'app.py'" in reads[0]
    finally:
        cache.close()


def test_first_java_view_does_not_decode_anonymous_body_twice(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav

    (tmp_path / "Adapter.java").write_text(
        "package p;\nabstract class Adapter {\n abstract void visit();\n void run(){ visit(); }\n}"
    )
    (tmp_path / "Example.java").write_text(
        "package p;\nclass Example {\n Adapter item = new Adapter() {\n"
        " @Override\n void visit(){ uniqueAnonymousBody(); }\n };\n}"
    )
    _index(tmp_path)
    cache = ASTCache(str(tmp_path))
    try:
        monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
        original = nav.json.loads
        seen = []

        def count(raw, *args, **kwargs):
            value = original(raw, *args, **kwargs)
            if isinstance(value, dict) and value.get("java_anonymous"):
                seen.append(value["java_anonymous"])
            return value

        monkeypatch.setattr(nav.json, "loads", count)
        graph = nav.relation_graph(str(tmp_path), cache, "visit")
        assert {ref.file_path for ref in graph._func_by_name["visit"]} == {
            "Example.java",
            "Adapter.java",
        }
        assert len(seen) == 1
    finally:
        cache.close()


def test_first_view_streams_symbol_payloads_in_file_order():
    """匿名类和按名称命中的定义合并时，禁止临时排序整批 JSON。"""
    import sqlite3

    from tree_sitter_analyzer import navigation_graph as nav

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(
            """
            CREATE TABLE ast_index(file_path TEXT, symbols_json TEXT, language TEXT);
            CREATE INDEX idx_ast_language ON ast_index(language);
            CREATE TABLE ast_symbol_rows(file_path TEXT, name TEXT, kind TEXT);
            INSERT INTO ast_index VALUES
              ('Z.java','{"java_anonymous": []}','java'),
              ('B.java','{}','java'),
              ('A.java','{"java_anonymous": []}','java'),
              ('C.java','{}','java');
            INSERT INTO ast_symbol_rows VALUES
              ('B.java','run','method'), ('A.java','run','method');
            """
        )
        queries = []
        conn.set_trace_callback(queries.append)
        rows = nav._definition_rows(conn, {"run"}, {"A.java": 3, "B.java": 2}, True)
        assert [row[0] for row in rows] == ["Z.java", "B.java", "A.java"]
        conn.set_trace_callback(None)
        sql = next(q for q in queries if "symbols_json" in q)
        plan = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
        assert not any("TEMP B-TREE" in step[3] for step in plan), plan
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_repeat_copies_only_visible_exclusions(project, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav
    from tree_sitter_analyzer.mcp.tools import callers_tool as tool

    version = ["first"]
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(nav, "_identity", lambda _: version[0])
    cap = tool._UNRESOLVED_SITES_CAP
    copies = []
    reads = []

    class Binding(dict):
        def __deepcopy__(self, memo):
            copies.append(self["line"])
            return Binding(self)

    def exclusions(*args):
        reads.append(version[0])
        return [
            {
                "file": "lib.py",
                "line": line,
                "callee": "other",
                "bound_to": Binding(line=line),
                "reason_code": "visible" if line <= cap else "hidden",
            }
            for line in range(3 * cap, 0, -1)
        ]

    monkeypatch.setattr(tool, "_declaring_file_excluded", exclusions)
    monkeypatch.setattr(tool, "_declaring_file_unresolved", lambda *_: [])
    callers = CodeGraphCallersTool(project_root=project)
    args = {"function_name": "target"}
    first = await callers.execute(args)
    etag = first["answer_etag"]
    for _ in range(2):
        first["excluded_sites"][0]["bound_to"]["line"] = -1
        first["excluded_sites"][0]["reason_code"] = "changed"
        copies.clear()
        first = await callers.execute(args)
        assert first["answer_etag"] == etag
        assert first["excluded_sites_total"] == 3 * cap
        assert first["excluded_by_reason"] == {"visible": cap, "hidden": 2 * cap}
        assert [s["bound_to"]["line"] for s in first["excluded_sites"]] == list(
            range(1, cap + 1)
        )
        assert reads == ["first"]
        assert set(copies) <= set(range(1, cap + 1))
    version[0] = "second"
    assert await callers.execute(args) == first
    assert reads == ["first", "second"]


def test_rank_classifies_each_normalized_file_once(monkeypatch):
    from tree_sitter_analyzer.mcp.tools import callers_site_rank as rank

    paths = []
    original = rank.is_test_path

    def counted(path):
        paths.append(path)
        return original(path)

    monkeypatch.setattr(rank, "is_test_path", counted)
    sites = [
        {"file": "test/lib.py", "line": 1},
        {"file": "src/lib.py", "line": 3},
        {"file": r"src\lib.py", "line": 2},
    ]
    assert rank.rank_sites(None, sites, "f", None) == [sites[2], sites[1], sites[0]]
    assert sorted(paths) == ["src/lib.py", "test/lib.py"]


@pytest.mark.asyncio
async def test_warm_view_reuses_line_map_and_import_ranking(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_graph as nav
    from tree_sitter_analyzer.mcp.tools import callers_site_rank as rank
    from tree_sitter_analyzer.mcp.tools import callers_tool as tool

    (tmp_path / "Service.java").write_text(
        "package api;\ninterface Service { void run(); }\n"
        "class Task implements Service { public void run() {} }\n"
    )
    (tmp_path / "Use.java").write_text(
        "package api;\nimport api.Task;\nclass Use {\n"
        " void a(Service s) { s.run(); }\n void b(Service s) { s.run(); }\n}\n"
    )
    _index(tmp_path)
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    version = ["v1"]
    monkeypatch.setattr(nav, "_identity", lambda _: version[0])
    reads = []
    lines = tool.call_edge_lines
    importers = rank._importers

    def read_lines(*args):
        reads.append("lines")
        return lines(*args)

    def read_importers(*args):
        reads.append("imports")
        return importers(*args)

    monkeypatch.setattr(tool, "call_edge_lines", read_lines)
    monkeypatch.setattr(rank, "_importers", read_importers)
    callers = CodeGraphCallersTool(project_root=str(tmp_path))
    args = {"function_name": "Task.run"}
    first = await callers.execute(args)
    assert first["java_dispatch_sites_total"] == 2
    assert await callers.execute(args) == first
    assert sorted(reads) == ["imports", "lines"]
    version[0] = "v2"
    assert await callers.execute(args) == first
    assert sorted(reads) == ["imports", "imports", "lines", "lines"]
