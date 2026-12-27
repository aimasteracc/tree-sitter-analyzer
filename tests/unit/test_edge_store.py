from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import call, patch

import pytest

from tests.unit._ast_cache_helpers import legacy_cache
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.cache.schema import apply_migration_v8
from tree_sitter_analyzer.cache.write import (
    write_graph_edges_for_file,
)
from tree_sitter_analyzer.graph import edge_store as edge_store_module
from tree_sitter_analyzer.graph.edge_store import (
    Edge,
    EdgeKind,
    EdgeStore,
    backfill_edge_name_columns,
    class_node,
    module_node,
    parse_node_id,
    symbol_node,
)
from tree_sitter_analyzer.graph.path_ids import intern_path


def test_edge_kind_covers_unified_relationship_surface() -> None:
    expected = {
        "calls",
        "imports",
        "extends",
        "implements",
        "references",
        "contains",
        "overrides",
    }
    assert expected.issubset({kind.value for kind in EdgeKind})


def test_edge_store_crud_and_neighbors(tmp_path: Path) -> None:
    db_path = tmp_path / "edges.db"
    store = EdgeStore(str(db_path))
    try:
        source = "pkg/a.py:caller:10"
        middle = "pkg/b.py:callee:20"
        target = "pkg/c.py:leaf:30"
        store.upsert_edges(
            [
                Edge(source, middle, EdgeKind.CALLS, 11),
                Edge(middle, target, EdgeKind.REFERENCES, 21),
            ]
        )

        outgoing = store.get_edges(source, EdgeKind.CALLS)
        assert [edge.target_node_id for edge in outgoing] == [middle]

        subgraph = store.get_neighbors(source, depth=2)
        assert subgraph.nodes == sorted([source, middle, target])
        assert [edge.normalized_kind() for edge in subgraph.edges] == [
            "calls",
            "references",
        ]
    finally:
        store.close()


def test_edge_store_serializes_edges_and_subgraphs(tmp_path: Path) -> None:
    db_path = tmp_path / "edges.db"
    store = EdgeStore(str(db_path))
    try:
        source = "pkg/a.py:caller:10"
        target = "pkg/b.py:callee:20"
        edge = Edge(
            source,
            target,
            EdgeKind.CALLS,
            11,
            metadata={"z": 1},
        )
        store.upsert_edges([edge])

        subgraph = store.get_neighbors(source, depth=1)
        assert edge.to_dict()["metadata"] == {"z": 1}
        assert subgraph.to_dict() == {
            "nodes": [source, target],
            "edges": [edge.to_dict()],
        }
        assert store.conn is not None
    finally:
        store.close()


def test_upsert_computes_real_columns_once_per_edge(tmp_path: Path) -> None:
    # PR #1350：每条边只解析一次真实列，批量写入不能按列重复解析。
    store = EdgeStore(str(tmp_path / "edges.db"))
    edges = [
        Edge("a.py:caller:1", "b.py:callee:2", EdgeKind.CALLS, 3),
        Edge("b.py:callee:2", "c.py:leaf:4", EdgeKind.CALLS, 5),
    ]
    try:
        with patch.object(
            edge_store_module,
            "_edge_real_columns",
            wraps=edge_store_module._edge_real_columns,
        ) as real_columns:
            store.upsert_edges(edges)
        assert real_columns.call_args_list == [call(edge) for edge in edges]
        assert [
            tuple(row)
            for row in store.conn.execute(
                "SELECT caller_name, callee_name, file_path FROM edges ORDER BY line"
            )
        ] == [("caller", "callee", "a.py"), ("callee", "leaf", "b.py")]
    finally:
        store.close()


def test_edge_store_reuses_external_transaction(tmp_path: Path) -> None:
    db_path = tmp_path / "edges.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE marker (value TEXT NOT NULL)")
        conn.commit()
        conn.execute("INSERT INTO marker (value) VALUES ('pending')")

        store = EdgeStore(conn)
        assert store.conn is conn
        store.upsert_edges(
            [
                Edge(
                    "pkg/a.py:caller:10",
                    "pkg/b.py:callee:20",
                    EdgeKind.CALLS,
                    11,
                )
            ]
        )
        store.close()

        other = sqlite3.connect(str(db_path))
        try:
            marker_count = other.execute("SELECT COUNT(*) FROM marker").fetchone()[0]
            assert marker_count == 0
        finally:
            other.close()

        conn.commit()

        other = sqlite3.connect(str(db_path))
        try:
            marker_count = other.execute("SELECT COUNT(*) FROM marker").fetchone()[0]
            edge_count = other.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
            assert marker_count == 1
            assert edge_count == 1
        finally:
            other.close()
    finally:
        conn.close()


def test_edge_store_query_directions_filters_and_fallbacks(tmp_path: Path) -> None:
    db_path = tmp_path / "edges.db"
    store = EdgeStore(str(db_path))
    try:
        source = "pkg/a.py:caller:10"
        middle = "pkg/b.py:callee:20"
        leaf = "pkg/c.py:leaf:30"
        store.upsert_edges(
            [
                Edge(source, middle, EdgeKind.CALLS, 11),
                Edge(middle, leaf, "custom", 21),
                Edge(leaf, source, EdgeKind.REFERENCES, 31),
            ]
        )
        store.conn.execute(
            """INSERT INTO edges
               (source_node_id, target_node_id, kind, line, provenance, metadata)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("manual", source, EdgeKind.CALLS.value, 1, None, "{broken"),
        )
        store.conn.commit()

        assert [
            edge.source_node_id
            for edge in store.get_edges(source, direction="incoming")
        ] == [
            "manual",
            leaf,
        ]
        assert [
            edge.source_node_id
            for edge in store.get_edges(source, EdgeKind.CALLS, direction="incoming")
        ] == ["manual"]
        assert {
            edge.target_node_id
            for edge in store.get_edges(source, EdgeKind.CALLS, direction="both")
        } == {middle, source}
        assert {
            edge.source_node_id for edge in store.get_edges(source, direction="both")
        } == {source, leaf, "manual"}
        fallback_edge = store.get_edges("manual", EdgeKind.CALLS)[0]
        assert fallback_edge.provenance == "tree-sitter"
        assert fallback_edge.metadata == {}
        assert store.get_neighbors(source, depth=0).to_dict() == {
            "nodes": [source],
            "edges": [],
        }
        assert store.get_neighbors(source, kinds=[EdgeKind.CALLS]).nodes == [
            source,
            middle,
        ]
        assert store.get_neighbors(source, depth=3).nodes == [source, middle, leaf]
        with pytest.raises(ValueError, match="direction"):
            store.get_edges(source, direction="sideways")
    finally:
        store.close()


def test_edge_store_neighbors_deduplicates_null_line_edges(tmp_path: Path) -> None:
    db_path = tmp_path / "edges.db"
    store = EdgeStore(str(db_path))
    try:
        source = "pkg/a.py:caller"
        target = "pkg/b.py:callee"
        store.upsert_edges(
            [
                Edge(source, target, EdgeKind.CALLS),
                Edge(source, target, EdgeKind.CALLS),
            ]
        )

        subgraph = store.get_neighbors(source)
        assert len(subgraph.edges) == 1
    finally:
        store.close()


def test_edge_store_inheritance_tree_and_node_helpers(tmp_path: Path) -> None:
    db_path = tmp_path / "edges.db"
    store = EdgeStore(str(db_path))
    try:
        store.upsert_edges(
            [
                Edge("pkg/model.py:Child:10", "pkg/model.py:Base:1", EdgeKind.EXTENDS),
                Edge("pkg/model.py:Child:10", "class:Protocol", EdgeKind.IMPLEMENTS),
            ]
        )

        assert symbol_node("pkg/model.py", "Child") == "pkg/model.py:Child"
        assert [
            edge["source_node_id"] for edge in store.get_inheritance_tree("Base")
        ] == ["pkg/model.py:Child:10"]
        assert [
            edge["target_node_id"] for edge in store.get_inheritance_tree("Protocol")
        ] == ["class:Protocol"]
    finally:
        store.close()


def _insert_raw_edge(
    conn: sqlite3.Connection,
    source_node_id: str,
    target_node_id: str,
    kind: str,
    file_path: str,
) -> None:
    """Insert one edge row with explicit source/file_path columns.

    Bypasses ``upsert_edges`` so a test can craft the belt-and-braces case
    where ``file_path`` is empty (pre-B1.1 rows) and only the ``source_node_id``
    predicate matches — the path that justified keeping all three deletion
    predicates in ``replace_edges_for_file``.
    """
    conn.execute(
        "INSERT INTO edges (source_node_id, target_node_id, kind, file_path) "
        "VALUES (?, ?, ?, ?)",
        (source_node_id, target_node_id, kind, file_path),
    )


def test_replace_edges_for_file_deletes_all_predicate_kinds(tmp_path: Path) -> None:
    """``replace_edges_for_file`` removes file_path / file-node / symbol-prefix
    rows for the target file and leaves every other file's rows intact (#990).

    The deletion was split from one ``OR`` predicate into three index-driven
    statements; this pins the exact surviving row set so a future refactor that
    drops a predicate (or mis-bounds the prefix range) goes red.
    """
    store = EdgeStore(str(tmp_path / "edges.db"))
    conn = store.conn
    try:
        # Rows that MUST be deleted for "pkg/a.py":
        _insert_raw_edge(conn, "file:pkg/a.py", "module:dep", "imports", "pkg/a.py")
        _insert_raw_edge(
            conn, "pkg/a.py:foo:10", "pkg/a.py:bar:11", "calls", "pkg/a.py"
        )
        # Symbol-prefixed row with EMPTY file_path — only the source-prefix
        # range predicate catches it (the belt-and-braces fallback).
        _insert_raw_edge(conn, "pkg/a.py:Baz:20", "class:Thing", "extends", "")
        # Row whose file_path is pkg/a.py but source is another file's node —
        # caught by the file_path equality predicate.
        _insert_raw_edge(conn, "pkg/z.py:q:2", "pkg/a.py:r:3", "calls", "pkg/a.py")

        # Rows that MUST survive (different file):
        _insert_raw_edge(conn, "pkg/ab.py:x:1", "pkg/ab.py:y:2", "calls", "pkg/ab.py")
        _insert_raw_edge(conn, "file:pkg/ab.py", "module:dep", "imports", "pkg/ab.py")
        conn.commit()

        store.replace_edges_for_file("pkg/a.py", [])

        survivors = sorted(
            row[0] for row in conn.execute("SELECT source_node_id FROM edges")
        )
        assert survivors == ["file:pkg/ab.py", "pkg/ab.py:x:1"]
    finally:
        store.close()


def test_replace_edges_for_file_preserve_calls_keeps_calls_rows(
    tmp_path: Path,
) -> None:
    """``preserve_calls=True`` deletes structural edges for the file but keeps
    its CALLS rows (#990 — same three-predicate split must honor the clause)."""
    store = EdgeStore(str(tmp_path / "edges.db"))
    conn = store.conn
    try:
        _insert_raw_edge(conn, "file:pkg/a.py", "module:dep", "imports", "pkg/a.py")
        _insert_raw_edge(
            conn, "pkg/a.py:foo:10", "pkg/a.py:bar:11", "calls", "pkg/a.py"
        )
        _insert_raw_edge(conn, "pkg/a.py:Baz:20", "class:Thing", "extends", "")
        conn.commit()

        store.replace_edges_for_file("pkg/a.py", [], preserve_calls=True)

        rows = sorted(
            (row[0], row[1])
            for row in conn.execute("SELECT source_node_id, kind FROM edges")
        )
        # Only the CALLS row survives; imports + extends are removed.
        assert rows == [("pkg/a.py:foo:10", "calls")]
    finally:
        store.close()


class _SQLCapturingConnection:
    """Wraps a sqlite3 connection, recording every ``execute`` SQL/params.

    Used to assert the EXACT statements ``replace_edges_for_file`` issues are
    index-driven — so reintroducing the old single ``OR`` predicate (which the
    planner turns into a full table SCAN) goes red here, not just in prod.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        self.calls.append((sql, params))
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def test_replace_edges_for_file_deletes_use_indexes_not_full_scan(
    tmp_path: Path,
) -> None:
    """Every DELETE ``replace_edges_for_file`` issues must be index-driven (#990).

    A single ``file_path = ? OR source_node_id = ? OR source_node_id LIKE ?``
    forced a full ``edges`` SCAN — ~1.8 s per file on a 160k-edge warm cache,
    so the per-file resolve refresh read as a hang. We capture the real SQL the
    method runs and EXPLAIN each DELETE: any plan step that SCANs without an
    index fails the test, so a regression reintroducing the OR goes red.
    """
    real_conn = sqlite3.connect(str(tmp_path / "edges.db"))
    real_conn.row_factory = sqlite3.Row
    store = EdgeStore(real_conn)
    try:
        capture = _SQLCapturingConnection(real_conn)
        store._conn = capture  # type: ignore[assignment]

        store.replace_edges_for_file("pkg/a.py", [])

        delete_calls = [
            (sql, params)
            for sql, params in capture.calls
            if sql.strip().upper().startswith("DELETE")
        ]
        # 文件列 1 条，源节点 2 条（完整路径与 #id），源前缀 2 条，空 file_path
        # 的目标前缀 2 条。每条单独走索引（#990 / #1673 / #1993）。
        assert len(delete_calls) == 7

        scan_steps = []
        for sql, params in delete_calls:
            plan = real_conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            for step in plan:
                detail = step["detail"]
                if "SCAN" in detail and "USING INDEX" not in detail:
                    scan_steps.append(detail)
        assert scan_steps == []
    finally:
        store.close()


def test_edge_store_call_queries_and_node_parser(tmp_path: Path) -> None:
    db_path = tmp_path / "edges.db"
    store = EdgeStore(str(db_path))
    try:
        assert store.has_edges() is False
        store.upsert_edges(
            [
                Edge(
                    symbol_node("pkg/a.py", "foo", 10),
                    symbol_node("pkg/a.py", "bar", 11),
                    EdgeKind.CALLS,
                    11,
                    metadata={"callee_full": "bar"},
                ),
                Edge(
                    symbol_node("pkg/b.py", "baz", 20),
                    symbol_node("pkg/a.py", "foo", 10),
                    EdgeKind.CALLS,
                    21,
                    metadata={"callee_full": "foo"},
                ),
                Edge(
                    symbol_node("pkg/a.py", "bar", 11),
                    symbol_node("pkg/c.py", "qux", 30),
                    EdgeKind.CALLS,
                    31,
                    metadata={"callee_full": "qux"},
                ),
            ]
        )

        assert parse_node_id("pkg/a.py:foo:10").name == "foo"
        assert parse_node_id("file:pkg/a.py").file_path == "pkg/a.py"
        assert parse_node_id("module:pkg.a").name == "pkg.a"
        assert parse_node_id("class:Thing").name == "Thing"
        assert parse_node_id("pkg/a.py:foo:not-int").line == 0
        assert parse_node_id("loose").name == "loose"
        assert store.has_edges() is True
        assert store.has_edges(EdgeKind.CALLS) is True
        assert store.query_callees("foo", "pkg/a.py") == [
            {
                "caller_name": "foo",
                "caller_file": "pkg/a.py",
                "caller_line": 10,
                "callee_name": "bar",
                "callee_full": "bar",
                "callee_file": "pkg/a.py",
                "callee_resolved_file": "",
                "callee_line": 11,
                "depth": 1,
            }
        ]
        assert store.query_callees("foo", "pkg/other.py") == []
        assert store.query_callees("foo", "pkg/a.py", max_depth=0) == []
        callees_depth2 = store.query_callees("foo", "pkg/a.py", max_depth=2)
        assert [(entry["callee_name"], entry["depth"]) for entry in callees_depth2] == [
            ("bar", 1),
            ("qux", 2),
        ]
        callers = store.query_callers("bar", max_depth=2)
        assert [entry["caller_name"] for entry in callers] == ["foo", "baz"]
        assert [
            entry["caller_name"] for entry in store.query_callers("bar", "pkg/a.py")
        ] == ["foo"]
    finally:
        store.close()


def test_edge_store_call_queries_deduplicate_and_fallback_to_call_site_file(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "edges.db"
    store = EdgeStore(str(db_path))
    try:
        source = symbol_node("pkg/a.py", "foo", 10)
        target = symbol_node("pkg/b.py", "bar", 20)
        store.upsert_edges(
            [
                Edge(source, target, EdgeKind.CALLS, metadata={"callee_full": "bar"}),
                Edge(source, target, EdgeKind.CALLS, metadata={"callee_full": "bar"}),
            ]
        )

        assert len(store.query_callers("bar")) == 1
        assert [
            entry["caller_name"] for entry in store.query_callers("bar", "pkg/a.py")
        ] == ["foo"]
        assert [
            entry["caller_name"] for entry in store.query_callers("bar", "pkg/b.py")
        ] == ["foo"]
        assert store.query_callers("bar", "pkg/other.py") == []
    finally:
        store.close()


def test_ast_cache_creates_edges_schema(tmp_path: Path) -> None:
    cache = legacy_cache(str(tmp_path))
    try:
        conn = sqlite3.connect(cache.db_path)
        conn.row_factory = sqlite3.Row
        try:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(edges)")}
            assert {
                "source_node_id",
                "target_node_id",
                "kind",
                "line",
                "provenance",
                "metadata",
            }.issubset(columns)
            version = conn.execute(
                "SELECT version FROM ast_schema_version WHERE version = 8"
            ).fetchone()
            assert version is not None
        finally:
            conn.close()
    finally:
        cache.close()


def test_edge_store_migration_ignores_operational_error() -> None:
    class FailingConn:
        def executescript(self, _schema: str) -> None:
            raise sqlite3.OperationalError("boom")

    def record_fn(*_args: Any) -> None:
        raise AssertionError("record_fn should not run after DDL failure")

    apply_migration_v8(FailingConn(), record_fn)  # type: ignore[arg-type]


def test_ast_cache_writes_calls_imports_contains_and_extends_edges(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "\n".join(
            [
                "import os",
                "",
                "class Base:",
                "    pass",
                "",
                "class Child(Base):",
                "    def method(self):",
                "        helper()",
                "",
                "def helper():",
                "    return os.getcwd()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cache = ASTCache(str(tmp_path))
    try:
        result = cache.index_file(str(sample))
        assert result["status"] == "indexed"

        store = EdgeStore(cache.get_conn())
        kinds = {
            row["kind"]
            for row in cache.get_conn()
            .execute("SELECT kind FROM edges ORDER BY kind")
            .fetchall()
        }
        assert {"calls", "imports", "contains", "extends"}.issubset(kinds)

        child_node = symbol_node("sample.py", "Child", 6)
        inheritance = store.get_edges(child_node, EdgeKind.EXTENDS)
        assert inheritance
        assert inheritance[0].target_node_id == symbol_node("sample.py", "Base", 3)

        contains = store.get_edges(child_node, EdgeKind.CONTAINS)
        assert [edge.target_node_id for edge in contains] == [
            symbol_node("sample.py", "method", 7)
        ]

        imports = store.get_edges("file:sample.py", EdgeKind.IMPORTS)
        assert any(edge.target_node_id == "module:os" for edge in imports)
    finally:
        cache.close()


def test_ast_cache_call_queries_read_from_edge_store_when_legacy_edges_missing(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "def foo():\n    bar()\n\ndef bar():\n    return 1\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(tmp_path))
    try:
        assert cache.index_file(str(sample))["status"] == "indexed"
        # B1.3: CALLS rows live only in the unified ``edges`` table.
        assert cache.has_call_edges() is True
        callers = cache.query_callers("bar")
        callees = cache.query_callees("foo", caller_file="sample.py")
        assert [entry["caller_name"] for entry in callers] == ["foo"]
        assert [entry["callee_name"] for entry in callees] == ["bar"]
    finally:
        cache.close()


def test_ast_cache_call_queries_fall_back_when_edge_store_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class BrokenStore:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def has_edges(self, *_args: Any, **_kwargs: Any) -> bool:
            raise sqlite3.OperationalError("missing edges")

    monkeypatch.setattr(edge_store_module, "EdgeStore", BrokenStore)
    cache = ASTCache(str(tmp_path))
    try:
        assert cache.query_callers("missing") == []
        assert cache.query_callees("missing") == []
    finally:
        cache.close()


def test_ast_cache_call_queries_fall_back_when_edge_store_empty(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class EmptyStore:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def has_edges(self, *_args: Any, **_kwargs: Any) -> bool:
            return False

    monkeypatch.setattr(edge_store_module, "EdgeStore", EmptyStore)
    cache = ASTCache(str(tmp_path))
    try:
        assert cache.query_callees("missing") == []
    finally:
        cache.close()


def test_ast_cache_get_call_edges_handles_missing_table(tmp_path: Path) -> None:
    cache = legacy_cache(str(tmp_path))
    try:
        # B1.3: CALLS rows live in the unified ``edges`` table. Dropping it
        # exercises the missing-table degrade path for both readers.
        cache.get_conn().execute("DROP TABLE edges")
        cache.get_conn().commit()

        assert cache.get_call_edges() == []
        assert cache.has_call_edges() is False
    finally:
        cache.close()


def test_ast_cache_resolve_only_refreshes_edge_store(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = legacy_cache(str(tmp_path))
    try:
        monkeypatch.setattr(
            cache,
            "_run_synapse_backfill",
            lambda: {"updated": 1},
        )
        monkeypatch.setattr(
            cache,
            "_refresh_graph_edges_from_cache",
            lambda: {"files": 2, "errors": 0},
        )

        stats = cache.index_project(resolve_only=True)

        assert stats["mode_used"] == "resolve_only"
        assert stats["synapse_backfill"] == {"updated": 1}
        assert stats["edge_store_refresh"] == {"files": 2, "errors": 0}
    finally:
        cache.close()


def test_ast_cache_post_index_backfill_swallows_edge_refresh_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = ASTCache(str(tmp_path))
    try:
        monkeypatch.setattr(
            cache,
            "backfill_cross_file_edges",
            lambda: {"processed": 1},
        )
        monkeypatch.setattr(cache, "_run_synapse_backfill", lambda: None)

        def fail_refresh(file_paths: list[str] | None = None) -> dict[str, int]:
            assert file_paths == ["sample.py"]
            raise RuntimeError("refresh failed")

        monkeypatch.setattr(cache, "_refresh_graph_edges_from_cache", fail_refresh)
        stats: dict[str, Any] = {"files": [{"file": "sample.py", "status": "indexed"}]}

        cache._post_index_backfill(stats)

        assert stats["cross_file_backfill"] == {"processed": 1}
        assert "edge_store_refresh" not in stats
    finally:
        cache.close()


def test_ast_cache_refresh_edges_from_all_cached_rows_counts_json_errors(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text("def ok():\n    return 1\n", encoding="utf-8")
    cache = legacy_cache(str(tmp_path))
    try:
        assert cache.index_file(str(sample))["status"] == "indexed"
        cache.get_conn().execute(
            """INSERT OR REPLACE INTO ast_index
               (file_path, content_hash, language, mtime_ns, file_size,
                extractor_version, symbols_json, imports_json, structure_json,
                indexed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "broken.py",
                "hash",
                "python",
                0,
                0,
                0,
                "{broken",
                "[]",
                "{}",
                "now",
            ),
        )
        cache.get_conn().commit()

        assert cache._refresh_graph_edges_from_cache() == {"files": 1, "errors": 1}
    finally:
        cache.close()


def test_project_index_refreshes_edge_store_with_resolved_call_metadata(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "def foo():\n    bar()\n\ndef bar():\n    return 1\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(tmp_path))
    try:
        stats = cache.index_project(force=True)
        assert stats["indexed"] == 1

        # B1.3: CALLS rows live only in the unified ``edges`` table; querying
        # callees reads them directly (no ast_call_edges to clear).
        callees = cache.query_callees("foo", caller_file="sample.py")
        assert callees == [
            {
                "caller_name": "foo",
                "caller_file": "sample.py",
                "caller_line": 1,
                "callee_name": "bar",
                "callee_full": "bar",
                "callee_file": "sample.py",
                "callee_resolved_file": "sample.py",
                "callee_line": 2,
                "depth": 1,
            }
        ]
    finally:
        cache.close()


def test_write_graph_edges_handles_empty_imports_and_missing_parent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "edges.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        EdgeStore(conn)
        written = write_graph_edges_for_file(
            conn,
            "pkg/sample.py",
            "python",
            {
                "symbols": [
                    {"kind": "class", "name": "Child", "line": 3, "parents": ["Base"]},
                    {"kind": "function", "name": "module_call", "line": 8},
                ]
            },
            ["", {"text": "from os import path", "line": 1}],
            [
                {
                    "caller_name": "",
                    "caller_line": 0,
                    "callee_name": "module_call",
                    "callee_full": "module_call",
                    "callee_line": 8,
                }
            ],
        )
        assert written is True
        store = EdgeStore(conn)
        kinds = {row["kind"] for row in conn.execute("SELECT kind FROM edges")}
        assert {"calls", "extends", "imports"}.issubset(kinds)
        assert store.get_inheritance_tree("Base")[0]["target_node_id"] == "class:Base"
    finally:
        conn.close()


def test_write_graph_edges_logs_operational_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class BrokenEdgeStore:
        def __init__(self, _conn: sqlite3.Connection, **_kwargs: Any) -> None:
            pass

        def replace_edges_for_file(
            self, _file_path: str, _edges: list[Edge], **_kwargs: Any
        ) -> None:
            raise sqlite3.OperationalError("boom")

    monkeypatch.setattr(edge_store_module, "EdgeStore", BrokenEdgeStore)
    conn = sqlite3.connect(str(tmp_path / "edges.db"))
    try:
        written = write_graph_edges_for_file(
            conn,
            "pkg/sample.py",
            "python",
            {"symbols": []},
            [],
            [],
        )
        assert written is False
    finally:
        conn.close()


def test_compact_metadata_drops_column_copies_and_the_unconditional_branch() -> None:
    # #1993：列上已有的字段和无条件分支不再进 JSON；条件分支留下。
    from tree_sitter_analyzer.graph.edge_metadata import compact_metadata

    encoded = compact_metadata(
        {
            "language": "java",
            "caller_name": "run",
            "caller_line": 4,
            "callee_name": "work",
            "callee_full": "work",
            "callee_resolution": "unknown",
            "callee_resolved_file": "",
            "branch": {
                "condition_text": None,
                "kind": "unconditional",
                "nesting_depth": 0,
            },
            "argument_count": 0,
        }
    )
    assert encoded == '{"argument_count": 0}'
    assert (
        compact_metadata(
            {
                "branch": {
                    "condition_text": "flag",
                    "kind": "if_true",
                    "nesting_depth": 1,
                }
            }
        )
        == '{"branch": {"condition_text": "flag", "kind": "if_true", "nesting_depth": 1}}'
    )


def test_upsert_stores_empty_object_for_a_default_call(tmp_path: Path) -> None:
    store = EdgeStore(str(tmp_path / "edges.db"))
    try:
        store.upsert_edges(
            [
                Edge(
                    "pkg/a.py:caller:2",
                    "pkg/a.py:target:4",
                    EdgeKind.CALLS,
                    3,
                    metadata={
                        "language": "python",
                        "caller_name": "caller",
                        "caller_line": 2,
                        "callee_name": "target",
                        "callee_full": "target",
                        "callee_resolution": "unknown",
                        "callee_resolved_file": "",
                        "branch": {
                            "condition_text": None,
                            "kind": "unconditional",
                            "nesting_depth": 0,
                        },
                    },
                )
            ]
        )
        row = store.conn.execute(
            "SELECT metadata, caller_name, callee_name, language, caller_line "
            "FROM edges"
        ).fetchone()
        assert tuple(row) == ("{}", "caller", "target", "python", 2)
        names = {
            item[0]
            for item in store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert "idx_edges_kind" not in names
        assert "idx_edges_source_kind" not in names
        assert "idx_edges_callee_name" in names
        stored = store.conn.execute("SELECT source_node_id FROM edges").fetchone()[0]
        assert stored == "#1:caller:2"
        callers = store.query_callers("target", "pkg/a.py")
        assert len(callers) == 1
        assert callers[0]["caller_file"] == "pkg/a.py"
        assert callers[0]["caller_name"] == "caller"
    finally:
        store.close()


def test_parse_node_id_round_trips_a_colon_inside_the_path() -> None:
    # #2076：路径里的冒号以前被当成名字的起点，``src:copy/a.py`` 被拆成 ``src``。
    parsed = parse_node_id(symbol_node("src:copy/a.py", "f", 10))
    assert (parsed.file_path, parsed.name, parsed.line) == ("src:copy/a.py", "f", 10)


def test_windows_drive_stays_unescaped_when_the_rest_of_the_path_has_a_colon() -> None:
    parsed = parse_node_id(symbol_node("C:/src:copy/a.rs", "Foo::bar", 10))
    assert (parsed.file_path, parsed.name, parsed.line) == (
        "C:/src:copy/a.rs",
        "Foo::bar",
        10,
    )


def test_inheritance_tree_finds_an_escaped_qualified_base(tmp_path: Path) -> None:
    # #2076：``ns::Base`` 存成 ``ns%3A%3ABase`` 后，继承查询仍要找到这条边。
    db_path = tmp_path / "edges.db"
    store = EdgeStore(str(db_path))
    try:
        child = symbol_node("base.h", "ns::Child", 10)
        base = symbol_node("base.h", "ns::Base", 1)
        store.upsert_edges([Edge(child, base, EdgeKind.EXTENDS)])
        assert [
            edge["source_node_id"] for edge in store.get_inheritance_tree("ns::Base")
        ] == [child]
    finally:
        store.close()


def test_backfill_edge_name_columns_decodes_path_tokens() -> None:
    """旧库的行三列名字为空：从节点 id 回填。#2071 起节点 id 里的路径是 ``#id``，
    回填前要换回路径，否则 ``file_path`` 会被写成 ``#1``。"""
    conn = sqlite3.connect(":memory:")
    try:
        EdgeStore(conn)
        token = intern_path(conn, "pkg/a.py")
        conn.execute(
            "INSERT INTO edges (source_node_id, target_node_id, kind, "
            "caller_name, callee_name, file_path) VALUES (?, ?, 'calls', '', '', '')",
            (f"{token}:helper:3", f"{token}:run:4"),
        )
        backfill_edge_name_columns(conn)
        row = conn.execute(
            "SELECT caller_name, callee_name, file_path FROM edges"
        ).fetchone()
        assert tuple(row) == ("helper", "run", "pkg/a.py")
        # 幂等：三列已满的行不再触碰。
        conn.execute("UPDATE edges SET caller_name = 'kept'")
        backfill_edge_name_columns(conn)
        assert conn.execute("SELECT caller_name FROM edges").fetchone()[0] == "kept"
    finally:
        conn.close()


def test_qualified_callees_skip_the_same_bare_name_in_another_class() -> None:
    """按限定名取被调方时，另一个类里同名方法的行不能混进来。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        store = EdgeStore(conn)
        conn.executemany(
            "INSERT INTO edges (source_node_id, target_node_id, kind, line, "
            "caller_name, callee_name) VALUES (?, ?, 'calls', ?, 'spin', ?)",
            [
                ("a.py:Widget.spin:3", "a.py:Widget.turn:4", 3, "turn"),
                ("b.py:Other.spin:5", "b.py:Other.step:6", 5, "step"),
            ],
        )
        callees = store.query_callees("Widget.spin")
        assert [edge["callee_name"] for edge in callees] == ["Widget.turn"]
    finally:
        conn.close()


def test_symbol_node_without_colon_keeps_the_historical_id() -> None:
    # #2076：转义只作用于名字里的冒号，旧的普通 id 一个字符都不能变。
    assert symbol_node("pkg/a.py", "foo", 10) == "pkg/a.py:foo:10"
    assert symbol_node("pkg/model.py", "Child") == "pkg/model.py:Child"


def test_parse_node_id_round_trips_rust_path() -> None:
    # #2076：``Foo::bar`` 被 rsplit(':', 2) 拆成名字 ``bar``。
    parsed = parse_node_id(symbol_node("src/main.rs", "Foo::bar", 10))
    assert (parsed.file_path, parsed.name, parsed.line) == (
        "src/main.rs",
        "Foo::bar",
        10,
    )


def test_parse_node_id_reads_legacy_unescaped_rust_path() -> None:
    # #2076：已经写入索引、名字未转义的 id 仍要读回完整限定名。
    parsed = parse_node_id("src/main.rs:Foo::bar:10")
    assert (parsed.file_path, parsed.name, parsed.line) == (
        "src/main.rs",
        "Foo::bar",
        10,
    )


def test_parse_node_id_round_trips_non_ascii_name() -> None:
    parsed = parse_node_id(symbol_node("src/lib.rs", "名字", 3))
    assert (parsed.file_path, parsed.name, parsed.line) == ("src/lib.rs", "名字", 3)


def test_parse_node_id_round_trips_a_colon_inside_the_name() -> None:
    parsed = parse_node_id(symbol_node("include/fmt/core.h", "a:b", 4))
    assert (parsed.file_path, parsed.name, parsed.line) == (
        "include/fmt/core.h",
        "a:b",
        4,
    )


def test_parse_node_id_round_trips_a_numeric_suffix_inside_the_name() -> None:
    # 没有行号时，名字本身可以以 ``:数字`` 结尾，不能被当成行号。
    parsed = parse_node_id(symbol_node("include/fmt/core.h", "foo:10"))
    assert (parsed.file_path, parsed.name, parsed.line) == (
        "include/fmt/core.h",
        "foo:10",
        0,
    )


def test_parse_node_id_round_trips_percent_and_colon_in_the_name() -> None:
    parsed = parse_node_id(symbol_node("src/main.rs", "a%b:c", 1))
    assert (parsed.file_path, parsed.name, parsed.line) == ("src/main.rs", "a%b:c", 1)


def test_parse_node_id_keeps_windows_drive_and_rust_path() -> None:
    parsed = parse_node_id(symbol_node("C:/src/main.rs", "Foo::bar", 8))
    assert (parsed.file_path, parsed.name, parsed.line) == (
        "C:/src/main.rs",
        "Foo::bar",
        8,
    )


def test_class_node_id_keeps_a_double_colon() -> None:
    assert class_node("Foo::Bar") == "class:Foo::Bar"
    assert parse_node_id("class:Foo::Bar").name == "Foo::Bar"


def test_module_node_id_keeps_a_double_colon() -> None:
    assert module_node("std::io") == "module:std::io"
    assert parse_node_id("module:std::io").name == "std::io"


def test_file_node_id_keeps_a_windows_drive() -> None:
    assert parse_node_id("file:C:/src/main.rs").file_path == "C:/src/main.rs"


def test_calls_row_keeps_qualified_callee_name(tmp_path: Path) -> None:
    # #2076：列上的 callee_name 来自 parse_node_id，限定名必须整段留下。
    db_path = tmp_path / "edges.db"
    store = EdgeStore(str(db_path))
    try:
        store.upsert_edges(
            [
                Edge(
                    symbol_node("src/main.rs", "caller", 1),
                    symbol_node("src/lib.rs", "Foo::bar", 4),
                    EdgeKind.CALLS,
                    2,
                    metadata={
                        "callee_full": "Foo::bar",
                        "callee_resolved_file": "src/lib.rs",
                    },
                )
            ]
        )
        row = store._conn.execute(
            "SELECT caller_name, callee_name, file_path, callee_resolved_file "
            "FROM edges WHERE kind = 'calls'"
        ).fetchone()
        assert tuple(row) == ("caller", "Foo::bar", "src/main.rs", "src/lib.rs")
    finally:
        store.close()


@pytest.mark.parametrize("prefix", ["module:", "class:", ""])
def test_non_symbol_name_keeps_literal_percent_sequences(prefix: str) -> None:
    """#2076：未通过 symbol_node 编码的名字不应解码。"""
    name = "a%3Ab%25"
    assert parse_node_id(prefix + name).name == name


def test_unresolved_site_expands_stored_source_token(tmp_path: Path) -> None:
    """#1993：未解析的调用位置和按导入过滤的源文件必须指向原始路径。"""
    store = EdgeStore(str(tmp_path / "sites.db"))
    try:
        path = "pkg:copy/a.ts"
        store.upsert_edges(
            [
                Edge(
                    symbol_node(path, "run", 3),
                    symbol_node(path, "missing"),
                    EdgeKind.CALLS,
                    4,
                )
            ]
        )
        row = store._conn.execute("SELECT * FROM edges").fetchone()
        assert row["source_node_id"] == "#1:run:3"
        assert edge_store_module._source_file(row, store._conn) == path
        assert store.unresolved_caller_sites("missing") == [
            {"file": path, "line": 4, "caller": "run", "callee": "missing"}
        ]
    finally:
        store.close()


def test_batch_interns_each_repeated_path_once(tmp_path: Path) -> None:
    """同一文件上各不相同的调用也不应逐条去 SQLite 查路径号。"""
    store = EdgeStore(str(tmp_path / "edges.db"))
    try:
        paths = ("src:archive/A.java", "lib/B.java")
        edges = [
            Edge(
                symbol_node(paths[0], f"caller{i}", i),
                symbol_node(paths[1], "B::target", 8),
                EdgeKind.CALLS,
                i,
            )
            for i in range(1, 21)
        ]
        edges.append(
            Edge(f"file:{paths[0]}", edges[0].source_node_id, EdgeKind.CONTAINS)
        )
        queries: list[str] = []
        store.conn.execute("BEGIN")
        store.conn.set_trace_callback(queries.append)
        store.upsert_edges(edges)
        store.conn.set_trace_callback(None)
        assert [q for q in queries if q.startswith("SELECT id FROM path_ids")] == [
            f"SELECT id FROM path_ids WHERE path = '{path}'" for path in reversed(paths)
        ]
    finally:
        store.close()


def test_rolled_back_batch_cannot_reuse_a_reassigned_path_id(tmp_path: Path) -> None:
    """前批回滚后，同一连接上的新批次也必须重新查询路径编号。"""
    conn = sqlite3.connect(tmp_path / "edges.db")
    try:
        store = EdgeStore(conn)
        edges = [Edge("A.java:run:2", "B.java:go:4", EdgeKind.CALLS, 3)]
        conn.execute("BEGIN")
        store.upsert_edges(edges)
        conn.rollback()
        assert intern_path(conn, "C.java") == "#1"
        store.upsert_edges(edges)
        assert [
            tuple(r)
            for r in conn.execute("SELECT source_node_id, target_node_id FROM edges")
        ] == [("#3:run:2", "#2:go:4")]
    finally:
        conn.close()


def test_bulk_encoding_preserves_individual_edge_rows(tmp_path: Path) -> None:
    """共享节点、不同列号、转义与旧格式同时出现时，落库值仍与逐条写入相同。"""
    source = symbol_node("C:/src:copy/a.rs", "Foo::bar", 7)
    target = symbol_node("src/other.rs", "x:y%3A", 11)
    edges = [
        Edge(source, target, EdgeKind.CALLS, 8, metadata={"callee_column": column})
        for column in (3, 24)
    ]
    edges.extend(
        [
            Edge("file:C:/src:copy/a.rs", source, EdgeKind.CONTAINS),
            Edge("src/other.rs:Foo::bar:8", "module:pkg", EdgeKind.IMPORTS),
            Edge(source, "class:Service", EdgeKind.EXTENDS),
        ]
    )

    def stored(name: str, batches: list[list[Edge]]) -> list[list[tuple]]:
        store = EdgeStore(str(tmp_path / name))
        try:
            for batch in batches:
                store.conn.execute("BEGIN")
                store.upsert_edges(batch)
            return [
                [tuple(r) for r in store.conn.execute(sql)]
                for sql in (
                    "SELECT * FROM edges ORDER BY id",
                    "SELECT * FROM path_ids ORDER BY id",
                )
            ]
        finally:
            store.close()

    assert stored("batch.db", [edges]) == stored("single.db", [[e] for e in edges])
