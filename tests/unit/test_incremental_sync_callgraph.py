"""Tests for incremental authoritative call-graph pipeline repair."""

from __future__ import annotations

import sqlite3

import pytest

from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.cache.callgraph_state import (
    CALL_GRAPH_PIPELINE_VERSION,
    call_graph_built,
    call_graph_edges_are_consistent,
    mark_call_graph_built_strict,
)
from tree_sitter_analyzer.incremental_sync import IncrementalSync, SyncResult
from tree_sitter_analyzer.incremental_sync_callgraph import (
    pipeline_repair_required,
    run_call_graph_pipeline,
)


class _PipelineCache:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.calls: list[str] = []
        self.cross_result: object = {"resolved": 1, "errors": 0}
        self.synapse_result: object = {"resolved": 2, "errors": 0}
        self.unresolved_result: object = {"resolved": 3, "errors": 0}

    def get_conn(self) -> sqlite3.Connection:
        return self.conn

    def backfill_cross_file_edges(self) -> object:
        self.calls.append("cross_file")
        return self.cross_result

    def _run_synapse_backfill(self) -> object:
        self.calls.append("synapse")
        return self.synapse_result

    def _run_unresolved_refs_backfill(self) -> object:
        self.calls.append("unresolved")
        return self.unresolved_result


def test_pipeline_runs_all_three_stages_in_order_with_exact_counters() -> None:
    cache = _PipelineCache()

    complete, resolved = run_call_graph_pipeline(cache)

    assert (complete, resolved, cache.calls) == (
        True,
        2,
        ["cross_file", "synapse", "unresolved"],
    )


def test_incremental_method_ambiguity_invalidates_and_restores_resolution(
    tmp_path,
) -> None:
    """保存引入同名类时撤销唯一绑定，删除后重新绑定并认证调用图。

    #1669：接收者未知的 ``obj.special()`` 不再按唯一方法名绑定；这里用类名接收者
    ``Target.special(obj)``，其绑定同样依赖 ``(Target, special)`` 在项目中唯一。
    """
    target = tmp_path / "target.py"
    caller = tmp_path / "caller.py"
    duplicate = tmp_path / "duplicate.py"
    target.write_text(
        "class Target:\n    def special(self):\n        return 1\n", encoding="utf-8"
    )
    caller.write_text(
        "def caller(obj):\n    return Target.special(obj)\n", encoding="utf-8"
    )
    cache = ASTCache(str(tmp_path))
    cache.index_project(workers=0)
    query = (
        "SELECT callee_resolution, callee_resolved_file, callee_symbol_id "
        "FROM edges WHERE kind = 'calls' AND callee_name = 'special'"
    )

    try:
        before = cache.get_conn().execute(query).fetchone()
        duplicate.write_text(
            "class Target:\n    def special(self):\n        return 2\n",
            encoding="utf-8",
        )
        ambiguous_run = IncrementalSync(cache).sync(max_files=10)
        ambiguous = cache.get_conn().execute(query).fetchone()

        duplicate.unlink()
        restored_run = IncrementalSync(cache).sync(max_files=10)
        restored = cache.get_conn().execute(query).fetchone()
        marker_current = cache.call_graph_built()
    finally:
        cache.close()

    assert tuple(before)[:2] == ("project", "target.py")
    assert (ambiguous_run.errors, ambiguous_run.backfill_errors) == (0, 0)
    assert (ambiguous["callee_resolution"], ambiguous["callee_symbol_id"]) == (
        "unknown",
        None,
    )
    assert (restored_run.errors, restored_run.backfill_errors) == (0, 0)
    assert tuple(restored)[:2] == ("project", "target.py")
    assert restored["callee_symbol_id"] is not None
    assert marker_current is True


def test_cross_file_failure_prevents_pipeline_certification() -> None:
    cache = _PipelineCache()
    cache.cross_result = {"resolved": 0, "errors": 1}

    complete, resolved = run_call_graph_pipeline(cache)
    if complete:
        mark_call_graph_built_strict(cache.conn)

    assert (complete, resolved, call_graph_built(cache.conn)) == (False, 2, False)


def test_nonmapping_stage_prevents_pipeline_certification() -> None:
    cache = _PipelineCache()
    cache.synapse_result = None

    complete, resolved = run_call_graph_pipeline(cache)

    assert (complete, resolved) == (False, 0)


def test_old_pipeline_marker_is_not_current() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE ast_call_graph_state("
        "id INTEGER PRIMARY KEY, built INTEGER NOT NULL, built_at REAL NOT NULL, "
        "pipeline_version INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "INSERT INTO ast_call_graph_state VALUES (1, 1, 1.0, ?)",
        (CALL_GRAPH_PIPELINE_VERSION - 1,),
    )

    assert call_graph_built(conn) is False


def test_pipeline_repair_required_for_stale_marker() -> None:
    result = type(
        "Result",
        (),
        {
            "new_files": 0,
            "updated_files": 0,
            "deleted_files": 0,
            "changed_during_run": 0,
        },
    )()

    assert pipeline_repair_required(result, marker_current=False) is True


def test_pipeline_publishes_exact_diagnostic_for_each_failed_stage() -> None:
    # PR #1253 review 3757240532: suppressed failures must reach MCP callers.
    cache = _PipelineCache()
    cache.cross_result = None
    cache.synapse_result = {"resolved": 0, "errors": 2}

    def unresolved_failure() -> object:
        cache.calls.append("unresolved")
        raise RuntimeError("failed")

    cache._run_unresolved_refs_backfill = unresolved_failure
    result = SyncResult()

    complete, resolved = run_call_graph_pipeline(cache, result)

    assert (complete, resolved, result.backfill_errors, result.errors) == (
        False,
        0,
        3,
        3,
    )
    assert result.details == [
        {
            "stage": "cross_file",
            "considered": "backfill",
            "action": "backfill",
            "status": "warning",
            "reason": "BACKFILL_RESULT_NOT_MAPPING",
        },
        {
            "stage": "synapse",
            "considered": "backfill",
            "action": "backfill",
            "status": "warning",
            "reason": "BACKFILL_REPORTED_ERRORS",
        },
        {
            "stage": "unresolved",
            "considered": "backfill",
            "action": "backfill",
            "status": "warning",
            "reason": "BACKFILL_EXCEPTION:RuntimeError",
        },
    ]


def test_noninteger_synapse_resolved_count_is_not_published() -> None:
    # PR #1253: malformed counters cannot cross the pipeline boundary.
    cache = _PipelineCache()
    cache.synapse_result = {"resolved": "2", "errors": 0}

    complete, resolved = run_call_graph_pipeline(cache)

    assert (complete, resolved) == (True, 0)


@pytest.mark.parametrize(
    ("resolved_file", "symbol_id"),
    [("missing.py", None), ("present.py", 999)],
)
def test_dangling_call_resolution_rejects_pipeline_marker(
    resolved_file: str,
    symbol_id: int | None,
) -> None:
    # PR #1253 thread 3761514123: certification rejects both dangling keys.
    from tree_sitter_analyzer.graph.edge_store import EdgeStore

    conn = sqlite3.connect(":memory:")
    EdgeStore(conn)
    conn.execute("CREATE TABLE ast_index (file_path TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO ast_index(file_path) VALUES ('present.py')")
    conn.execute(
        "CREATE TABLE ast_symbol_rows (id INTEGER PRIMARY KEY, file_path TEXT)"
    )
    conn.execute(
        "INSERT INTO edges (source_node_id, target_node_id, kind, "
        "callee_resolved_file, callee_symbol_id) VALUES (?, ?, 'calls', ?, ?)",
        ("caller.py:caller:1", "function:target", resolved_file, symbol_id),
    )

    with pytest.raises(
        sqlite3.OperationalError, match="CALL_GRAPH_DANGLING_RESOLUTION"
    ):
        mark_call_graph_built_strict(conn)

    assert call_graph_built(conn) is False


def test_dangling_resolved_file_without_index_table_is_inconsistent() -> None:
    # PR #1253 thread 3761514123: absence of canonical file rows is fail-closed.
    from tree_sitter_analyzer.cache.callgraph_state import (
        call_graph_edges_are_consistent,
    )
    from tree_sitter_analyzer.graph.edge_store import EdgeStore

    conn = sqlite3.connect(":memory:")
    EdgeStore(conn)
    conn.execute(
        "INSERT INTO edges (source_node_id, target_node_id, kind, "
        "callee_resolved_file) VALUES ('caller', 'target', 'calls', 'missing.py')"
    )

    assert call_graph_edges_are_consistent(conn) is False


def test_dangling_symbol_without_symbol_table_is_inconsistent() -> None:
    # PR #1253 thread 3761514123: absence of canonical symbol rows is fail-closed.
    from tree_sitter_analyzer.cache.callgraph_state import (
        call_graph_edges_are_consistent,
    )
    from tree_sitter_analyzer.graph.edge_store import EdgeStore

    conn = sqlite3.connect(":memory:")
    EdgeStore(conn)
    conn.execute("CREATE TABLE ast_index (file_path TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO ast_index(file_path) VALUES ('present.py')")
    conn.execute(
        "INSERT INTO edges (source_node_id, target_node_id, kind, "
        "callee_resolved_file, callee_symbol_id) "
        "VALUES ('caller', 'target', 'calls', 'present.py', 999)"
    )

    assert call_graph_edges_are_consistent(conn) is False


def test_resolved_symbol_must_belong_to_resolved_file() -> None:
    # PR #1253 thread 3763655048: symbol identity and file target are one fact.
    from tree_sitter_analyzer.cache.callgraph_state import (
        call_graph_edges_are_consistent,
    )
    from tree_sitter_analyzer.graph.edge_store import EdgeStore

    conn = sqlite3.connect(":memory:")
    EdgeStore(conn)
    conn.execute("CREATE TABLE ast_index (file_path TEXT PRIMARY KEY)")
    conn.executemany(
        "INSERT INTO ast_index(file_path) VALUES (?)",
        [("resolved.py",), ("other.py",)],
    )
    conn.execute(
        "CREATE TABLE ast_symbol_rows (id INTEGER PRIMARY KEY, file_path TEXT)"
    )
    conn.execute("INSERT INTO ast_symbol_rows VALUES (7, 'other.py')")
    conn.execute(
        "INSERT INTO edges (source_node_id, target_node_id, kind, "
        "callee_resolved_file, callee_symbol_id) "
        "VALUES ('caller', 'target', 'calls', 'resolved.py', 7)"
    )

    assert call_graph_edges_are_consistent(conn) is False


def test_marker_certification_rechecks_consistency_after_writer_lock(
    monkeypatch,
) -> None:
    # PR #1253 thread 3763600672: marker publication and final check are atomic.
    # #1749：只剩写锁内的那一次核验——核验时标记行已写入（即已持有写锁），失败则回滚。
    from tree_sitter_analyzer.cache import callgraph_state

    conn = sqlite3.connect(":memory:")
    pending_markers: list[int] = []

    def check(check_conn, **_kwargs) -> bool:  # #1684：写入方以自己的期限调用
        pending_markers.append(
            check_conn.execute(
                "SELECT count(*) FROM ast_call_graph_state WHERE built = 1"
            ).fetchone()[0]
        )
        return False

    monkeypatch.setattr(callgraph_state, "call_graph_edges_are_consistent", check)

    with pytest.raises(
        sqlite3.OperationalError, match="CALL_GRAPH_DANGLING_RESOLUTION"
    ):
        callgraph_state.mark_call_graph_built_strict(conn)

    assert pending_markers == [1]
    rows = conn.execute(
        "SELECT id, built, pipeline_version FROM ast_call_graph_state"
    ).fetchall()
    assert rows == []


def test_call_graph_probe_can_reuse_an_outer_progress_handler() -> None:
    # PR #1491：认证 owner 的 deadline handler 不能被内层探针覆盖或清空。
    class OuterDeadlineConnection:
        def __init__(self) -> None:
            self.connection = sqlite3.connect(":memory:")

        def execute(self, *args, **kwargs):
            return self.connection.execute(*args, **kwargs)

        def set_progress_handler(self, *_args):
            pytest.fail("install_progress_handler=False 时不得触碰外层 handler")

    connection = OuterDeadlineConnection()
    try:
        assert (
            call_graph_built(
                connection,
                deadline=float("inf"),
                install_progress_handler=False,
            )
            is False
        )
    finally:
        connection.connection.close()


def _canonical_tables(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE ast_index (file_path TEXT PRIMARY KEY)")
    conn.execute(
        "CREATE TABLE ast_symbol_rows "
        "(id INTEGER PRIMARY KEY, name TEXT, kind TEXT, file_path TEXT, line INTEGER)"
    )


def _prepared_cache() -> sqlite3.Connection:
    """与生产库打开后同形的内存库：edges 表 + 规范表 + 大库索引。"""
    from tree_sitter_analyzer.cache.schema import apply_large_repo_indexes
    from tree_sitter_analyzer.graph.edge_store import EdgeStore

    conn = sqlite3.connect(":memory:")
    EdgeStore(conn)
    _canonical_tables(conn)
    apply_large_repo_indexes(conn)
    return conn


def _plan(sql: str, conn: sqlite3.Connection) -> str:
    return " | ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))


def test_consistency_checks_read_covering_indexes_only() -> None:
    """#1993：一致性检查在大库上每次要 22-27 秒，且随查询计划变化（删掉 idx_edges_kind
    后慢 3.6 倍）。两条检查都只读覆盖索引，不再逐行探测 edges 表，也不受低选择性的
    idx_edges_kind 干扰。"""
    from tree_sitter_analyzer.cache import callgraph_state

    conn = _prepared_cache()

    file_plan = _plan(callgraph_state._DANGLING_RESOLVED_FILE_SQL, conn)
    symbol_plan = _plan(callgraph_state._DANGLING_SYMBOL_ROW_SQL, conn)

    assert "USING COVERING INDEX idx_edges_resolved_target" in file_plan
    assert "USING COVERING INDEX idx_edges_callee_symbol" in symbol_plan
    for plan in (file_plan, symbol_plan):
        assert "TEMP B-TREE" not in plan
        assert "idx_edges_kind" not in plan


def test_import_edge_with_a_missing_file_is_not_a_dangling_call() -> None:
    """#1993：只有调用边受检；imports 边解析到未索引的文件不算悬空，否则会拒绝发布。"""
    conn = _prepared_cache()
    conn.execute("INSERT INTO ast_index(file_path) VALUES ('present.py')")
    conn.executemany(
        "INSERT INTO edges (source_node_id, target_node_id, kind, "
        "callee_resolved_file) VALUES (?, ?, ?, ?)",
        [
            ("a.py:a:1", "function:target", "calls", "present.py"),
            ("a.py:a:2", "module:pkg", "imports", "not_indexed/__init__.py"),
        ],
    )

    assert call_graph_edges_are_consistent(conn) is True


def test_call_edge_with_a_symbol_id_but_no_file_is_dangling() -> None:
    """#1993：符号 id 非空而解析文件为空的调用边仍是悬空解析。"""
    conn = _prepared_cache()
    conn.execute("INSERT INTO ast_symbol_rows (id, file_path) VALUES (7, 'present.py')")
    conn.execute(
        "INSERT INTO edges (source_node_id, target_node_id, kind, "
        "callee_resolved_file, callee_symbol_id) "
        "VALUES ('caller', 'target', 'calls', '', 7)"
    )

    assert call_graph_edges_are_consistent(conn) is False


def test_many_callers_sharing_targets_find_one_dangling_edge() -> None:
    """#1993：新写法先对解析目标去重再反连接；重复目标里混入一条悬空边仍必须被发现，
    补齐规范行后必须恢复一致。"""
    conn = _prepared_cache()
    conn.executemany(
        "INSERT INTO ast_index(file_path) VALUES (?)", [("a.py",), ("b.py",)]
    )
    conn.executemany(
        "INSERT INTO ast_symbol_rows (id, name, file_path) VALUES (?, ?, ?)",
        [(1, "one", "a.py"), (2, "two", "b.py")],
    )
    resolved = [
        (f"src.py:caller{i}:1", "one" if i % 2 else "two", i % 2 + 1)
        for i in range(200)
    ]
    conn.executemany(
        "INSERT INTO edges (source_node_id, target_node_id, kind, "
        "callee_resolved_file, callee_symbol_id) "
        "VALUES (?, 'function', 'calls', "
        "(SELECT file_path FROM ast_symbol_rows WHERE id = ?), ?)",
        [(source, symbol_id, symbol_id) for source, _name, symbol_id in resolved],
    )
    assert call_graph_edges_are_consistent(conn) is True

    # 目标文件未索引：a.py 的调用边全部指向一个不存在的文件。
    conn.execute("DELETE FROM ast_index WHERE file_path = 'a.py'")
    assert call_graph_edges_are_consistent(conn) is False
    conn.execute("INSERT INTO ast_index(file_path) VALUES ('a.py')")

    # 文件仍在、规范行被删：只剩符号行缺失这一种悬空。
    conn.execute("DELETE FROM ast_symbol_rows WHERE id = 1")
    assert call_graph_edges_are_consistent(conn) is False
    conn.execute(
        "INSERT INTO ast_symbol_rows (id, name, file_path) VALUES (1, 'one', 'a.py')"
    )

    assert call_graph_edges_are_consistent(conn) is True


def test_existing_cache_gets_the_covering_indexes_on_open() -> None:
    """#1993：已建成的旧缓存没有这两个索引。打开库时幂等补建，已有的边立即被收录，
    且不改动任何版本记录（不触发重建）。"""
    from tree_sitter_analyzer.cache import callgraph_state
    from tree_sitter_analyzer.cache.schema import apply_large_repo_indexes
    from tree_sitter_analyzer.graph.edge_store import EdgeStore

    conn = sqlite3.connect(":memory:")
    EdgeStore(conn)
    _canonical_tables(conn)
    conn.execute("CREATE TABLE ast_schema_version (version INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO ast_schema_version VALUES (18)")
    conn.execute("INSERT INTO ast_index(file_path) VALUES ('present.py')")
    conn.execute(
        "INSERT INTO edges (source_node_id, target_node_id, kind, callee_resolved_file) "
        "VALUES ('caller', 'target', 'calls', 'present.py')"
    )

    def edge_index_names() -> set[str]:
        return {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = 'edges'"
            )
        }

    before = edge_index_names()
    assert "idx_edges_resolved_target" not in before
    assert "idx_edges_callee_symbol" not in before

    apply_large_repo_indexes(conn)
    after = edge_index_names()
    assert after - before == {
        "idx_edges_resolved_target",
        "idx_edges_callee_symbol",
    }
    apply_large_repo_indexes(conn)
    assert edge_index_names() == after

    assert conn.execute("SELECT version FROM ast_schema_version").fetchall() == [(18,)]
    assert call_graph_edges_are_consistent(conn) is True
    assert "USING COVERING INDEX idx_edges_resolved_target" in _plan(
        callgraph_state._DANGLING_RESOLVED_FILE_SQL, conn
    )
