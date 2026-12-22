"""已认证目录只提供输入，调用点判定始终与当前主表逻辑一致。"""

import json
import sqlite3
from contextlib import closing

import pytest

from tree_sitter_analyzer import navigation_graph as nav
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.graph.edge_store import EdgeStore
from tree_sitter_analyzer.mcp.tools import callers_tool as callers
from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool


@pytest.mark.asyncio
async def test_declaring_inputs_skip_edge_reads_only_in_verified_view(
    tmp_path, monkeypatch
):
    root = str(tmp_path)
    (tmp_path / "A.java").write_text("class A { void run() { obj.open(); other(); } }")
    (tmp_path / "B.java").write_text(
        "class B { void test() { a.run(); } void run() { other(); } }"
    )
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(nav, "_current", None)
    result = await CodeGraphFullIndexTool(root).execute({"mode": "full"})
    assert result["success"], result
    with closing(ASTCache(root)) as cache:
        expected = callers._declaring_site_pair(cache, "run", None)
        assert sum(map(len, expected)) == 4
        conn = cache.get_conn()
        graph = nav.relation_graph(root, cache, "A.run")
        trace = []
        conn.set_trace_callback(trace.append)
        assert callers._declaring_site_pair(cache, "run", None, graph) == expected
        assert sum("FROM navigation_call_inputs" in q for q in trace) == 2
        assert not any("FROM edges" in q for q in trace)
        conn.execute(
            "CREATE TEMP TABLE navigation_call_inputs(id INTEGER PRIMARY KEY,data BLOB)"
        )
        conn.execute(
            "INSERT INTO temp.navigation_call_inputs SELECT * FROM main.navigation_call_inputs WHERE id=?",
            (graph._navigation_calls["A.java"][0],),
        )
        trace.clear()
        assert callers._declaring_site_pair(cache, "run", None, graph) == expected
        assert sum("FROM edges" in q for q in trace) == 1
        assert any("FROM edges" in q and "B.java" in q for q in trace)
        trace.clear()
        assert callers._declaring_site_pair(cache, "run", None) == expected
        assert sum("FROM edges" in q for q in trace) == 2


def test_legacy_metadata_bindings_order_and_size_limit(monkeypatch):
    from tree_sitter_analyzer import navigation_call_inputs as inputs

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        store = EdgeStore(conn)
        for i, (resolution, name, meta) in enumerate(
            [
                ("unknown", "a.foo", {}),
                ("", "", {"callee_full": "abc", "callee_resolution": "project"}),
                (
                    "",
                    "",
                    {
                        "callee_full": "dynamic",
                        "callee_resolution": "annotated_receiver",
                        "callee_resolved_file": "X.java",
                        "receiver_binding": {"line": 42},
                    },
                ),
                ("unknown", "bare", {}),
                ("unknown", "new Thing", {}),
            ]
        ):
            conn.execute(
                "INSERT INTO edges(source_node_id,target_node_id,kind,line,file_path,caller_line,"
                "callee_resolution,callee_full,metadata) VALUES(?,?,'calls',?,'A.java',4,?,?,?)",
                ("src", str(i), 2 if i else None, resolution, name, json.dumps(meta)),
            )
        expected = store._read_classified_sites("A.java")
        assert [s["callee"] for s in expected] == [
            "a.foo",
            "dynamic",
            "bare",
            "new Thing",
        ]
        assert expected[-1]["reason_code"] == "construction"
        assert expected[1]["bound_to"] == {"file": "X.java", "line": 42}
        directory = inputs.build(conn, ["A.java", "Empty.java"])
        entry = directory["A.java"]
        assert inputs.read(conn, "A.java", entry) == expected
        assert inputs.read(conn, "Empty.java", directory["Empty.java"]) == []
        assert inputs.read(conn, "A.java", None) is None
        monkeypatch.setattr(inputs, "_MAX_BYTES", 5)
        assert inputs.read(conn, "A.java", entry) is None
        assert inputs.build(conn, ["A.java"]) == {}
        assert (
            conn.execute("SELECT count(*) FROM navigation_call_inputs").fetchone()[0]
            == 0
        )
        conn.execute("DROP TABLE navigation_call_inputs")
        assert inputs.read(conn, "A.java", entry) is None


def test_oversized_or_broken_projection_is_not_a_negative_answer(monkeypatch):
    import hashlib

    from tree_sitter_analyzer import navigation_call_inputs as inputs

    with closing(sqlite3.connect(":memory:")) as conn:
        EdgeStore(conn)
        conn.execute(
            "INSERT INTO edges(source_node_id,target_node_id,kind,line,file_path) "
            "VALUES ('s','t','calls',1,'A.java')"
        )
        monkeypatch.setattr(inputs, "_MAX_ROWS", 0)
        assert inputs.build(conn, ["A.java", "B.java"]).keys() == {"B.java"}
        for blob in (b"\x00", b"not zlib"):
            conn.execute("UPDATE navigation_call_inputs SET data=?", (blob,))
            corrupt = (1, hashlib.sha256(blob).hexdigest())
            assert inputs.read(conn, "B.java", corrupt) is None


def test_old_edge_schema_reads_promoted_fields_from_metadata():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE edges(id INTEGER PRIMARY KEY,source_node_id,target_node_id,kind,"
            "line,caller_line,file_path,provenance,metadata)"
        )
        conn.execute(
            "INSERT INTO edges VALUES(1,'s','t','calls',8,7,'file.py','ast',?)",
            (json.dumps({"callee_full": "callback", "callee_resolution": "unknown"}),),
        )
        sites = EdgeStore(conn, ensure_schema=False).unresolved_call_sites_in_file(
            "file.py"
        )
        assert [(site["line"], site["callee"]) for site in sites] == [(8, "callback")]
