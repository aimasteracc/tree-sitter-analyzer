"""reset_call_edge_rows skips edges already in the unresolved form (cold-index perf)."""

from __future__ import annotations

import sqlite3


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
            # Already in reset form: freshly extracted and unresolved.
            (
                1,
                '{"callee_resolution": "unknown", "callee_resolved_file": ""}',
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
    assert _reset_contents(skipping)[1] == (
        2,
        '{"callee_resolution": "unknown", "callee_resolved_file": ""}',
        "unknown",
        "",
        None,
    )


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
