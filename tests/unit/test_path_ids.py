"""``graph/path_ids`` 的边角分支。

读库出错但不等于中断、空值与已是 token 的输入、并发登记撞上唯一约束、行号不是数字、
写入路径被中断。这些路径都不该把 ``#id`` 当成路径，也不该把中断吞掉。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tree_sitter_analyzer.graph import path_ids
from tree_sitter_analyzer.graph.edge_store import file_node, symbol_node
from tree_sitter_analyzer.graph.path_ids import (
    _split,
    decode_node_id,
    encode_node_id,
    intern_path,
    path_for_token,
    token_for,
)


class _BlindOnce:
    """第一条 ``SELECT id`` 看不到行（模拟另一个写入方抢先登记），其余语句照常。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._blind = True

    def execute(self, sql: str, *args: Any) -> Any:
        if self._blind and sql.startswith("SELECT id FROM path_ids WHERE path"):
            self._blind = False
            return SimpleNamespace(fetchone=lambda: None)
        return self._conn.execute(sql, *args)


def _interrupt_every_statement(conn: sqlite3.Connection) -> None:
    conn.set_progress_handler(lambda: 1, 1)


def test_lookup_errors_other_than_interrupt_read_as_missing(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "index.db")
    assert intern_path(conn, "pkg/a.py") == "#1"
    assert token_for(conn, "pkg/b.py") is None  # 没登记：不插入
    assert path_for_token(conn, "#9") is None  # 没有这一行


def test_empty_and_token_inputs_pass_through(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "index.db")
    assert intern_path(conn, "") == ""
    assert intern_path(conn, "#7") == "#7"
    assert token_for(conn, "") is None
    assert token_for(conn, "#7") == "#7"
    assert path_for_token(conn, "pkg/a.py") is None
    token = intern_path(conn, "pkg/a.py")
    assert encode_node_id(conn, f"file:{token}", create=True) == f"file:{token}"
    assert encode_node_id(conn, f"{token}:helper:3", create=True) == f"{token}:helper:3"


def test_malformed_node_ids_stay_as_written(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "index.db")
    intern_path(conn, "pkg/a.py")
    # 行号不是数字：按“路径:名字”拆，拆出来的路径没登记，原样返回。
    odd = "pkg/a.py:helper:not_a_number"
    assert encode_node_id(conn, odd, create=False) == odd
    assert _split("helper") == ("", "helper", None)
    # 以 ``#`` 开头但不是数字的 id 不是路径占位符。
    assert decode_node_id(conn, "#fragment:tail") == "#fragment:tail"


def test_interrupted_writes_and_lookups_raise(
    tmp_path: Path,
) -> None:
    conn = sqlite3.connect(tmp_path / "index.db")
    intern_path(conn, "pkg/a.py")
    _interrupt_every_statement(conn)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        intern_path(conn, "pkg/new.py")
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        token_for(conn, "pkg/other.py")
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        path_for_token(conn, "#1")


def test_in_memory_databases_do_not_cache_but_still_resolve() -> None:
    conn = sqlite3.connect(":memory:")
    assert intern_path(conn, "pkg/a.py") == "#1"
    # 在同一事务中可见。
    assert token_for(conn, "pkg/a.py") == "#1"
    assert path_for_token(conn, "#1") == "pkg/a.py"


def test_hash_prefixed_ids_that_are_not_tokens_stay_as_written(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "index.db")
    assert encode_node_id(conn, "#fragment:tail", create=False) == "#fragment:tail"
    assert encode_node_id(conn, "#12", create=False) == "#12"


def test_concurrent_registration_is_resolved_by_rereading(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "index.db")
    assert intern_path(conn, "pkg/a.py") == "#1"
    # 另一个写入方已经登记了同一路径（直接写表，绕过本进程的缓存）。
    conn.execute("INSERT INTO path_ids(path) VALUES ('pkg/b.py')")
    conn.commit()
    assert intern_path(_BlindOnce(conn), "pkg/b.py") == "#2"
    assert path_for_token(conn, "#2") == "pkg/b.py"


def test_rollback_does_not_publish_or_reuse_paths(tmp_path: Path) -> None:
    """回滚后整数可以重用，读者不得把旧路径误认为新文件。"""
    db = tmp_path / "index.db"
    conn = sqlite3.connect(db)
    conn.execute(path_ids.PATH_IDS_DDL)
    conn.commit()
    reader = sqlite3.connect(db)
    try:
        assert intern_path(conn, "aborted.py") == "#1"
        assert token_for(reader, "aborted.py") is None
        conn.rollback()
        assert token_for(conn, "aborted.py") is None
        assert path_for_token(conn, "#1") is None
        assert intern_path(conn, "new.py") == "#1"
        conn.commit()
        assert intern_path(conn, "new.py") == "#1"
        assert path_for_token(reader, "#1") == "new.py"
        assert token_for(reader, "aborted.py") is None
    finally:
        reader.close()
        conn.close()


@pytest.mark.parametrize("path", ["src:archive/a.rs", "C:/lib%3A/a.rs", "src/a.rs"])
def test_file_and_qualified_symbol_share_one_raw_path(path: str) -> None:
    """#2076 和 #1993：文件和符号使用同一条未经转义的路径。"""
    with closing(sqlite3.connect(":memory:")) as conn:
        node = symbol_node(path, "Foo::bar", 8)
        encoded = encode_node_id(conn, node, create=True)
        assert path_for_token(conn, "#1") == path
        assert encode_node_id(conn, file_node(path), create=False) == "file:#1"
        assert decode_node_id(conn, encoded) == node
        assert encode_node_id(conn, node, create=False) == encoded
        assert encoded == "#1:Foo%3A%3Abar:8"


def test_legacy_qualified_symbol_uses_canonical_name() -> None:
    """#2076：旧式未转义限定名仍能定位同一条边。"""
    with closing(sqlite3.connect(":memory:")) as conn:
        old = "src/a.rs:Foo::bar:8"
        assert encode_node_id(conn, old, create=True) == "#1:Foo%3A%3Abar:8"


def test_colons_without_line_number_round_trip() -> None:
    """#2076：路径和名字都包含冒号、没有行号时，保留转义层次。"""
    with closing(sqlite3.connect(":memory:")) as conn:
        node = symbol_node("C:/src:copy/a.rs", "a:b%3A")
        token = encode_node_id(conn, node, create=True)
        assert token == "#1:a%3Ab%253A"
        assert decode_node_id(conn, token) == node


def test_token_without_symbol_preserves_raw_path(tmp_path: Path) -> None:
    """#1993：独立文件号没有符号分隔符，返回原始路径。"""
    with closing(sqlite3.connect(tmp_path / "index.db")) as conn:
        path = "src:a/%3A.rs"
        token = intern_path(conn, path)
        assert decode_node_id(conn, token) == path


def test_escaped_path_does_not_hide_invalid_line() -> None:
    """#2076：路径的转义不能让非法行号变成合法符号。"""
    with closing(sqlite3.connect(":memory:")) as conn:
        odd = "src%3Aa/a.rs:helper:not_a_number"
        assert encode_node_id(conn, odd, create=True) == odd
        assert token_for(conn, "src:a/a.rs") is None
