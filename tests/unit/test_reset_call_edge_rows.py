"""reset_call_edge_rows skips edges already in the unresolved form (cold-index perf)."""

from __future__ import annotations

import sqlite3

import pytest


def _reset_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE edges (id INTEGER PRIMARY KEY, metadata TEXT, "
        "callee_resolution TEXT, callee_resolved_file TEXT, callee_symbol_id INTEGER)"
    )
    conn.executemany(
        "INSERT INTO edges VALUES (?, ?, ?, ?, ?)",
        [
            # 已经是新提取的压缩形态：缺省即未解析，重置应跳过。
            (
                1,
                "{}",
                "unknown",
                "",
                None,
            ),
            # Resolved by the backfill: must be reset.
            (
                2,
                '{"callee_resolution": "import", "callee_resolved_file": "b.py", '
                '"callee_symbol_id": 7, "import_alias": "x"}',
                "import",
                "b.py",
                7,
            ),
            # Columns reset but metadata still carries a binding: must be rewritten.
            (
                3,
                '{"callee_resolution": "unknown", "callee_resolved_file": "", '
                '"receiver_binding": {"type": "T"}}',
                "unknown",
                "",
                None,
            ),
        ],
    )
    return conn


def _reset_contents(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT * FROM edges ORDER BY id")]


def test_reset_call_edge_rows_skips_rows_already_in_reset_form() -> None:
    from tree_sitter_analyzer.cache.write import reset_call_edge_rows

    columns = "id, metadata, callee_resolution, callee_resolved_file, callee_symbol_id"
    skipping, plain = _reset_db(), _reset_db()
    updates: list[str] = []
    skipping.set_trace_callback(
        lambda sql: updates.append(sql) if sql.startswith("UPDATE") else None
    )
    reset_call_edge_rows(
        skipping, skipping.execute(f"SELECT {columns} FROM edges").fetchall()
    )
    # Rows without the resolution columns are always rewritten (previous behavior).
    reset_call_edge_rows(
        plain, plain.execute("SELECT id, metadata FROM edges").fetchall()
    )

    assert len(updates) == 2
    assert _reset_contents(skipping) == _reset_contents(plain)
    # 解析键被撤销后，列上已有的默认值也不再写回 JSON（#1993）。
    assert _reset_contents(skipping)[1] == (2, "{}", "unknown", "", None)
    assert _reset_contents(skipping)[2] == (3, "{}", "unknown", "", None)


def test_incoming_reset_selects_only_rows_that_carry_a_resolution(monkeypatch) -> None:
    """#1993：按名字的分支只取带解析结果的边；首次索引时其余同名边都是空操作。"""
    from tree_sitter_analyzer.cache import write

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE edges (id INTEGER PRIMARY KEY, kind TEXT, file_path TEXT, "
        "callee_name TEXT, source_node_id TEXT, target_node_id TEXT, metadata TEXT, "
        "callee_resolution TEXT, callee_resolved_file TEXT, callee_symbol_id INTEGER)"
    )
    conn.execute("CREATE TABLE ast_symbol_rows (name TEXT, file_path TEXT)")
    conn.execute("INSERT INTO ast_symbol_rows VALUES ('helper', 'a.py')")
    unresolved = '{"callee_resolution": "unknown", "callee_resolved_file": ""}'
    bound = (
        '{"callee_resolution": "unknown", "callee_resolved_file": "", '
        '"receiver_binding": {"type": "T"}}'
    )
    conn.executemany(
        "INSERT INTO edges VALUES (?, 'calls', ?, 'helper', ?, ?, ?, ?, ?, ?)",
        [
            # 未解析且无解析键：重置是空操作，不应被取回。
            (1, "b.py", "b.py:1", "", unresolved, "unknown", "", None),
            (2, "c.py", "c.py:1", "", unresolved, "unknown", "", None),
            # 列上有解析：必须重置。
            (
                3,
                "d.py",
                "d.py:1",
                "",
                '{"callee_resolution": "project", "callee_resolved_file": "a.py"}',
                "project",
                "a.py",
                7,
            ),
            # 列已未解析但 metadata 留着绑定键：必须重写。
            (4, "e.py", "e.py:1", "", bound, "unknown", "", None),
        ],
    )
    selected: list[int] = []
    original = write.reset_call_edge_rows

    def capture(db: sqlite3.Connection, rows: list) -> None:
        selected.extend(int(row["id"]) for row in rows)
        original(db, rows)

    monkeypatch.setattr(write, "reset_call_edge_rows", capture)
    write._reset_incoming_edge_resolutions(conn, "a.py")

    assert sorted(selected) == [3, 4]
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT id, callee_resolution, callee_resolved_file, callee_symbol_id, "
            "instr(metadata, 'receiver_binding') FROM edges ORDER BY id"
        )
    ] == [
        (1, "unknown", "", None, 0),
        (2, "unknown", "", None, 0),
        (3, "unknown", "", None, 0),
        (4, "unknown", "", None, 0),
    ]


def test_commit_session_drops_each_batch_after_commit() -> None:
    # #1993：凑满一批就提交并丢掉载荷，失败只回滚当前批。
    from tree_sitter_analyzer.cache.helpers import IndexCommitSession

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (name TEXT)")
    inserted: list[str] = []

    def insert(row: dict, indexed_at: str, include_activation: bool) -> None:
        assert indexed_at == "now"
        assert include_activation is False
        conn.execute("INSERT INTO t VALUES (?)", (row["rel_path"],))
        inserted.append(row["rel_path"])

    stats = {"indexed": 0, "errors": 0, "files": []}
    session = IndexCommitSession(
        conn,
        stats,
        insert,
        "now",
        False,
        files_total=3,
        batch_size=2,
    )
    session.add(
        [
            {
                "status": "ok",
                "rel_path": "a.py",
                "symbols_count": 1,
                "content_hash": "a" * 16,
            },
            {
                "status": "ok",
                "rel_path": "b.py",
                "symbols_count": 1,
                "content_hash": "b" * 16,
            },
        ]
    )
    assert session.pending_results == []
    assert conn.in_transaction is True
    assert [row[0] for row in conn.execute("SELECT name FROM t ORDER BY name")] == [
        "a.py",
        "b.py",
    ]
    session.add(
        [
            {
                "status": "ok",
                "rel_path": "c.py",
                "symbols_count": 1,
                "content_hash": "c" * 16,
            },
        ]
    )
    session.finish()
    assert session.pending_results == []
    assert conn.in_transaction is False
    assert inserted == ["a.py", "b.py", "c.py"]
    assert stats["indexed"] == 3


def _ok(name: str) -> dict[str, object]:
    return {
        "status": "ok",
        "rel_path": name,
        "symbols_count": 1,
        "content_hash": "a" * 16,
    }


def test_commit_session_skips_rows_the_guard_rejects() -> None:
    # #1993：结果守卫拒绝的行不写入，同批其余行照常提交。
    from tree_sitter_analyzer.cache.helpers import IndexCommitSession

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (name TEXT)")
    inserted: list[str] = []

    def insert(row: dict, indexed_at: str, include_activation: bool) -> None:
        conn.execute("INSERT INTO t VALUES (?)", (row["rel_path"],))
        inserted.append(row["rel_path"])

    session = IndexCommitSession(
        conn,
        {"indexed": 0, "errors": 0, "files": []},
        insert,
        "now",
        False,
        files_total=2,
        batch_size=2,
        result_guard=lambda row: row["rel_path"] == "keep.py",
    )
    session.add([_ok("keep.py"), _ok("drop.py")])
    session.finish()
    assert inserted == ["keep.py"]
    assert [row[0] for row in conn.execute("SELECT name FROM t")] == ["keep.py"]


def test_commit_session_rolls_back_the_open_batch_when_insert_fails() -> None:
    # #1993：写入失败只回滚当前未提交的批。
    from tree_sitter_analyzer.cache.helpers import IndexCommitSession

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (name TEXT)")

    def insert(row: dict, indexed_at: str, include_activation: bool) -> None:
        raise RuntimeError("boom")

    session = IndexCommitSession(
        conn,
        {"indexed": 0, "errors": 0, "files": []},
        insert,
        "now",
        False,
        files_total=1,
        batch_size=2,
    )
    try:
        session.add([_ok("a.py")])
    except RuntimeError as exc:
        assert str(exc) == "boom"
    else:
        raise AssertionError("insert failure must propagate")
    assert conn.in_transaction is False
    assert list(conn.execute("SELECT name FROM t")) == []


def test_commit_session_rolls_back_when_the_final_commit_fails() -> None:
    # #1993：收尾提交失败同样回滚，不留下半截事务。
    from tree_sitter_analyzer.cache.helpers import IndexCommitSession

    class _Conn:
        def __init__(self) -> None:
            self.inner = sqlite3.connect(":memory:")
            self.inner.execute("CREATE TABLE t (name TEXT)")

        def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
            return self.inner.execute(sql, params)

        def commit(self) -> None:
            raise sqlite3.OperationalError("disk")

        def rollback(self) -> None:
            self.inner.rollback()

    conn = _Conn()

    def insert(row: dict, indexed_at: str, include_activation: bool) -> None:
        conn.execute("INSERT INTO t VALUES (?)", (row["rel_path"],))

    session = IndexCommitSession(
        conn,
        {"indexed": 0, "errors": 0, "files": []},
        insert,
        "now",
        False,
        files_total=1,
        batch_size=2,
    )
    session.add([_ok("a.py")])
    try:
        session.finish()
    except sqlite3.OperationalError as exc:
        assert str(exc) == "disk"
    else:
        raise AssertionError("commit failure must propagate")
    assert conn.inner.in_transaction is False
    assert list(conn.inner.execute("SELECT name FROM t")) == []


def test_a_full_batch_does_not_stop_the_flush(tmp_path, monkeypatch) -> None:
    # #1993：一批刚好写满时还要继续写后面的文件。
    from tests.unit._ast_cache_helpers import legacy_cache

    monkeypatch.setattr("tree_sitter_analyzer.cache.helpers._COMMIT_BATCH_SIZE", 1)
    (tmp_path / "a.py").write_text("def left():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def right():\n    return 2\n", encoding="utf-8")
    cache = legacy_cache(str(tmp_path))
    try:
        cache.index_project(workers=0, include_activation=False)
        names = [
            row[0]
            for row in cache.get_conn().execute(
                "SELECT name FROM ast_symbol_rows WHERE kind = 'function' ORDER BY name"
            )
        ]
    finally:
        cache.close()
    assert names == ["left", "right"]


def test_compact_edges_keep_caller_callee_and_symbol_answers(tmp_path) -> None:
    # #1993：压缩后的调用边与把默认字段写回 JSON 的旧行，调用方、被调用方、符号相同。
    import json

    from tests.unit._ast_cache_helpers import legacy_cache
    from tree_sitter_analyzer.graph.edge_store import EdgeStore

    (tmp_path / "a.py").write_text(
        "def caller():\n    target()\n\ndef target():\n    return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "b.py").write_text(
        "def flag(ok):\n    if ok:\n        helper()\n\ndef helper():\n    return 2\n",
        encoding="utf-8",
    )
    cache = legacy_cache(str(tmp_path))
    try:
        cache.index_project(workers=0, include_activation=False)
        conn = cache.get_conn()

        def answers() -> tuple:
            store = EdgeStore(conn, ensure_schema=False)
            symbols = [
                tuple(row)
                for row in conn.execute(
                    "SELECT name, kind, file_path, line FROM ast_symbol_rows "
                    "WHERE kind = 'function' ORDER BY file_path, line, name"
                )
            ]
            return (
                store.query_callers("target"),
                store.query_callees("caller"),
                store.query_callees("flag"),
                symbols,
            )

        compact = answers()
        unconditional = conn.execute(
            "SELECT metadata FROM edges WHERE kind = 'calls' AND callee_name = 'target'"
        ).fetchone()[0]
        conditional = json.loads(
            conn.execute(
                "SELECT metadata FROM edges WHERE kind = 'calls' AND callee_name = 'helper'"
            ).fetchone()[0]
        )
        assert unconditional == "{}"
        assert conditional["branch"]["kind"] == "if_true"
        conn.execute(
            """UPDATE edges SET metadata = json_set(
                   COALESCE(NULLIF(metadata, ''), '{}'),
                   '$.language', language,
                   '$.caller_name', caller_name,
                   '$.caller_line', caller_line,
                   '$.callee_name', callee_name,
                   '$.callee_full', callee_full,
                   '$.callee_resolution', callee_resolution,
                   '$.callee_resolved_file', callee_resolved_file
               )
               WHERE kind = 'calls' AND callee_name = 'target'"""
        )
        assert answers() == compact
        assert [row[0] for row in compact[3]] == ["caller", "target", "flag", "helper"]
        assert compact[0][0]["caller_name"] == "caller"
        assert [item["callee_name"] for item in compact[1]] == ["target"]
        assert [item["callee_name"] for item in compact[2]] == ["helper"]
    finally:
        cache.close()


def test_commit_session_finish_rolls_back_when_commit_fails() -> None:
    # 最后一批的提交失败要回滚，不能留下半截事务。
    from tree_sitter_analyzer.cache.helpers import IndexCommitSession

    class Conn:
        def __init__(self) -> None:
            self.rolled = False

        def execute(self, _sql: str) -> None:
            return None

        def commit(self) -> None:
            raise sqlite3.OperationalError("disk is full")

        def rollback(self) -> None:
            self.rolled = True

    conn = Conn()
    session = IndexCommitSession(
        conn,
        {"indexed": 0, "errors": 0, "files": []},
        lambda *_args, **_kwargs: None,
        "now",
        False,
        files_total=1,
        batch_size=10,
    )
    with pytest.raises(sqlite3.OperationalError, match="disk is full"):
        session.finish()
    assert conn.rolled is True
