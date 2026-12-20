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
                for q in reads
            )
            == 1
        )
        for table in ("ast_imports", "ast_symbol_rows"):
            details = [
                q for q in reads if f"from {table}" in q and "local_name =" not in q
            ]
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
        bundle = java.bind(conn, directory.definitions._func_by_file)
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
