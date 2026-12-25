"""Java 同行调用须逐点保存，查询方法去重。"""

from contextlib import closing

import pytest

from tests.unit._ast_cache_helpers import engine_cache
from tree_sitter_analyzer.graph.edge_store import EdgeStore, symbol_node
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool


@pytest.mark.parametrize(
    "expression",
    [
        "set(inner.set(1));",
        "set(1).set(2);",
        "set(1); inner.set(2);",
    ],
)
def test_same_line_calls_survive_sync_and_graph_lookup(tmp_path, expression):
    file = tmp_path / "Use.java"
    line = "  /*中文*/ ." + expression
    source = "class Use { void run() { outer\n" + line + "\n} }"
    file.write_text(source, encoding="utf-8")
    positions = sorted(
        [line.encode().index(b"set(") + 1, line.encode().rindex(b"set(") + 1]
    )
    with closing(engine_cache(tmp_path)) as cache:
        for force in (True, False):
            assert cache.index_project(workers=0, force=force)["errors"] == 0
            store = EdgeStore(cache.get_conn(), ensure_schema=False)
            calls = store.query_callers("set")
            assert len(calls) == 2
            assert sorted(r["callee_column"] for r in calls) == positions
            assert (
                sorted(r["callee_column"] for r in store.query_callees("run"))
                == positions
            )
            assert (
                sorted(r["callee_column"] for r in cache.get_call_edges()) == positions
            )
            target = symbol_node("Use.java", "set", 2)
            for direction in ("incoming", "both"):
                edges = store.get_edges(target, "calls", direction)
                assert [e.target_node_id for e in edges] == [target, target]
                assert sorted(e.metadata["callee_column"] for e in edges) == positions
            assert len(store.get_edges(target, direction="incoming")) == 2
            neighbors = store.get_neighbors(edges[0].source_node_id, kinds=["calls"])
            assert (
                sorted(e.metadata["callee_column"] for e in neighbors.edges)
                == positions
            )
            assert (
                sorted(r["callee_column"] for r in store.unresolved_caller_sites("set"))
                == positions
            )
        file.write_text(source.replace(expression, "set(1);"), encoding="utf-8")
        for force in (False, True):
            assert cache.index_project(workers=0, force=force)["errors"] == 0
            remaining = store.query_callers("set")
            assert [r["callee_line"] for r in remaining] == [2]
            assert "callee_column" not in remaining[0]


@pytest.mark.asyncio
async def test_overloads_on_one_line_keep_targets_but_one_caller(tmp_path):
    (tmp_path / "Loader.java").write_text(
        "package api;\npublic class Loader {\n"
        " public static int load() { return 1; }\n"
        " public static int load(int x) { return x; }\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "Use.java").write_text(
        "package client;\nimport api.Loader;\nclass Use {\n"
        " void run(){ Loader.load(Loader.load()); }\n}",
        encoding="utf-8",
    )
    root = str(tmp_path)
    result = await CodeGraphFullIndexTool(root).execute({"mode": "full"})
    assert result["published"]
    from tree_sitter_analyzer.ast_cache import ASTCache

    with closing(ASTCache(root)) as cache:
        calls = cache.get_call_edges()
        assert len(calls) == 2
        assert sorted(
            (r["callee_column"], r["java_static_method_line"]) for r in calls
        ) == [(21, 4), (33, 3)]
    answer = await CodeGraphCallersTool(root).execute({"function_name": "Loader.load"})
    assert [c["name"] for c in answer["callers"]] == ["run"]


def test_incoming_range_ignores_rows_without_matching_column_evidence(tmp_path):
    (tmp_path / "Use.java").write_text(
        "class Use { void run() { outer.set(inner.set(1)); } }", encoding="utf-8"
    )
    with closing(engine_cache(tmp_path)) as cache:
        assert cache.index_project(workers=0)["errors"] == 0
        conn = cache.get_conn()
        store = EdgeStore(conn, ensure_schema=False)
        target = symbol_node("Use.java", "set", 1)
        assert len(store.get_edges(target, "calls", "incoming")) == 2
        conn.execute("UPDATE edges SET metadata='{}' WHERE kind='calls'")
        assert store.get_edges(target, "calls", "incoming") == []


@pytest.mark.parametrize("delta", [False, True])
@pytest.mark.asyncio
async def test_knowledge_graph_preserves_columns_on_edges_only(tmp_path, delta):
    from tree_sitter_analyzer.knowledge_graph import KnowledgeGraphBuilder

    (tmp_path / "Use.java").write_text(
        "class Use { void run() {\n  a.set(b.set(1));\n} }", encoding="utf-8"
    )
    result = await CodeGraphFullIndexTool(str(tmp_path)).execute({"mode": "full"})
    assert result["published"]
    builder = KnowledgeGraphBuilder(str(tmp_path))
    graph = (
        builder.build_delta(["Use.java"])
        if delta
        else builder.build(include_docs=False)
    )
    calls = [e for e in graph.edges if e.kind == "calls"]
    assert len(calls) == len({e.id for e in calls}) == 2
    assert sorted(e.metadata["callee_column"] for e in calls) == [5, 11]
    target = symbol_node("Use.java", "set", 2)
    assert {e.target for e in calls} == {target}
    assert [(n.label, n.metadata["line"]) for n in graph.nodes if n.id == target] == [
        ("set", 2)
    ]


def test_delta_of_target_file_keeps_incoming_column_calls(tmp_path):
    from tests.unit._ast_cache_helpers import legacy_cache
    from tree_sitter_analyzer.graph.edge_store import Edge
    from tree_sitter_analyzer.knowledge_graph import KnowledgeGraphBuilder

    (tmp_path / "Api.java").write_text("class Api { void set() {} }", encoding="utf-8")
    with closing(legacy_cache(tmp_path)) as cache:
        assert cache.index_project(workers=0)["errors"] == 0
        store = EdgeStore(cache.get_conn())
        store.upsert_edges(
            [
                Edge(
                    "Other.java:run:3",
                    "Api.java:set:1",
                    "calls",
                    4,
                    metadata={"callee_column": col},
                )
                for col in (7, 14)
            ]
        )
        cache.get_conn().commit()
    graph = KnowledgeGraphBuilder(str(tmp_path)).build_delta(["Api.java"])
    assert sorted(
        e.metadata["callee_column"] for e in graph.edges if e.kind == "calls"
    ) == [7, 14]
