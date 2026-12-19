"""``graph/path_ids`` 的读取被中断时必须抛出，不能当成“没登记”。

节点 id 里的路径以 ``#id`` 存储，读路径靠 ``path_ids`` 翻译。翻译时把 ``interrupted``
吞成 ``None``，``#id`` 就会被当成路径继续用，一次没读完的查询成了看似完整的答案（#1873）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tree_sitter_analyzer.graph.path_ids import (
    decode_node_id,
    encode_node_id,
    intern_path,
    path_for_token,
    token_for,
)


def _interrupt_every_statement(conn: sqlite3.Connection) -> None:
    # 与期限处理器相同的中断方式：下一条语句一执行就被 SQLite 中止。
    conn.set_progress_handler(lambda: 1, 1)


def test_interrupted_lookup_raises_instead_of_returning_none(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "index.db")
    token = intern_path(conn, "pkg/a.py")
    assert encode_node_id(conn, "pkg/a.py:helper:3", create=True) == f"{token}:helper:3"

    _interrupt_every_statement(conn)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        path_for_token(conn, token)
    # 没在进程内缓存里见过的路径，才会真的去读库。
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        token_for(conn, "pkg/b.py")
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        decode_node_id(conn, f"{token}:helper:3")
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        encode_node_id(conn, "pkg/c.py:run:1", create=False)


def test_missing_table_still_means_unregistered(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "fresh.db")
    assert token_for(conn, "pkg/a.py") is None
    assert (
        encode_node_id(conn, "pkg/a.py:helper:3", create=False) == "pkg/a.py:helper:3"
    )
    assert decode_node_id(conn, "#7:helper:3") == "#7:helper:3"


def test_registered_ids_round_trip(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "index.db")
    assert encode_node_id(conn, "file:pkg/a.py", create=True) == "file:#1"
    assert decode_node_id(conn, "file:#1") == "file:pkg/a.py"
    assert decode_node_id(conn, "#1:helper:3") == "pkg/a.py:helper:3"
    conn.close()
