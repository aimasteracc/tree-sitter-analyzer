"""``path_ids`` 的读路径：中断不是缺行，缺表也不是中断（#1873）。"""

from __future__ import annotations

import sqlite3

import pytest

from tree_sitter_analyzer.graph.path_ids import (
    PATH_IDS_DDL,
    decode_node_id,
    encode_node_id,
    intern_path,
    path_for_token,
    token_for,
)
from tree_sitter_analyzer.graph.read_interrupt import ReadInterrupted


class _Execute:
    """只替换 ``execute``，其余交给真实连接。"""

    def __init__(self, conn: sqlite3.Connection, execute) -> None:
        self._conn = conn
        self._execute = execute

    def execute(self, sql: str, params=()):
        return self._execute(self._conn, sql, params)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def test_intern_creates_the_table_and_reuses_the_id() -> None:
    conn = sqlite3.connect(":memory:")
    assert intern_path(conn, "pkg/a.py") == "#1"
    assert intern_path(conn, "pkg/a.py") == "#1"
    assert conn.execute("SELECT path FROM path_ids WHERE id = 1").fetchone()[0] == (
        "pkg/a.py"
    )


def test_intern_leaves_empty_and_existing_tokens_unchanged() -> None:
    conn = sqlite3.connect(":memory:")
    assert intern_path(conn, "") == ""
    assert intern_path(conn, "#4") == "#4"
    assert (
        conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'path_ids'"
        ).fetchone()
        is None
    )


def test_token_lookup_without_the_table_is_unregistered() -> None:
    conn = sqlite3.connect(":memory:")
    assert token_for(conn, "pkg/a.py") is None
    assert path_for_token(conn, "#1") is None


def test_unknown_token_stays_unregistered() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(PATH_IDS_DDL)
    assert token_for(conn, "") is None
    assert token_for(conn, "#3") == "#3"
    assert path_for_token(conn, "pkg/a.py") is None
    assert path_for_token(conn, "#3") is None


def test_database_list_failure_does_not_hide_a_registered_path() -> None:
    conn = sqlite3.connect(":memory:")
    intern_path(conn, "pkg/a.py")

    def execute(inner, sql, params):
        if sql.startswith("PRAGMA"):
            raise sqlite3.OperationalError("disk I/O error")
        return inner.execute(sql, params)

    assert token_for(_Execute(conn, execute), "pkg/a.py") == "#1"


def test_interrupted_token_lookup_is_not_a_missing_row() -> None:
    conn = sqlite3.connect(":memory:")
    intern_path(conn, "pkg/a.py")

    def execute(inner, sql, params):
        if sql.startswith("SELECT"):
            raise sqlite3.OperationalError("interrupted")
        return inner.execute(sql, params)

    with pytest.raises(ReadInterrupted):
        path_for_token(_Execute(conn, execute), "#1")


def test_lost_insert_race_returns_the_id_that_won() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(PATH_IDS_DDL)
    conn.execute("INSERT INTO path_ids(id, path) VALUES (7, 'pkg/a.py')")
    selects = {"n": 0}

    def execute(inner, sql, params):
        if sql.startswith("SELECT") and selects["n"] == 0:
            selects["n"] += 1
            return inner.execute(
                "SELECT id FROM path_ids WHERE path = ?", ("__missing__",)
            )
        if sql.startswith("INSERT"):
            raise sqlite3.IntegrityError("UNIQUE constraint failed: path_ids.path")
        return inner.execute(sql, params)

    assert intern_path(_Execute(conn, execute), "pkg/a.py") == "#7"


def test_encode_preserves_synthetic_and_already_encoded_ids() -> None:
    conn = sqlite3.connect(":memory:")
    assert (
        encode_node_id(conn, "", create=False),
        encode_node_id(conn, "class:Foo", create=True),
        encode_node_id(conn, "module:pkg", create=True),
        encode_node_id(conn, "file:#1", create=False),
        encode_node_id(conn, "#1:Foo:3", create=False),
        encode_node_id(conn, "#1", create=False),
        encode_node_id(conn, "#name:1", create=False),
    ) == ("", "class:Foo", "module:pkg", "file:#1", "#1:Foo:3", "#1", "#name:1")


def test_encode_replaces_a_path_and_drops_a_non_numeric_line() -> None:
    conn = sqlite3.connect(":memory:")
    assert encode_node_id(conn, "pkg/a.py:Foo:3", create=True) == "#1:Foo:3"
    # 最后一段不是行号时，``rsplit`` 把它当成名字，路径含前一段。
    assert encode_node_id(conn, "pkg/a.py:Foo:nope", create=True) == "#2:nope"
    assert conn.execute("SELECT path FROM path_ids WHERE id = 2").fetchone()[0] == (
        "pkg/a.py:Foo"
    )


def test_decode_restores_a_registered_path_and_leaves_unknown_ids() -> None:
    conn = sqlite3.connect(":memory:")
    encode_node_id(conn, "pkg/a.py:Foo:3", create=True)
    assert decode_node_id(conn, "#1:Foo:3") == "pkg/a.py:Foo:3"
    assert (
        decode_node_id(conn, "#99:Foo:1"),
        decode_node_id(conn, "#name:1"),
        decode_node_id(conn, "file:#99"),
        decode_node_id(conn, "class:Foo"),
    ) == ("#99:Foo:1", "#name:1", "file:#99", "class:Foo")
