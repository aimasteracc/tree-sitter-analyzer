"""``backfill_scope._edge_counts``：调用边总数与范围内的条数在 SQL 里数。

原实现把全部调用边逐行取回 Python 再判断 ``covers``：290 万条边要 24-27 秒
（#1993 的 elasticsearch 语料），占一次增量运行的 8%。这里把 SQL 的结果与逐行定义
逐项核对，并锁定临时表用完即删。
"""

from __future__ import annotations

import random
import sqlite3

import pytest

from tree_sitter_analyzer.cache import backfill_scope as bs
from tree_sitter_analyzer.graph.edge_store import EdgeStore

_FILES = [f"pkg/mod{i}/f{i}.py" for i in range(12)]
_NAMES = ["", "helper", "run", "build", "get", "make", "step", "close", "x", "y"]


def _row_by_row(conn: sqlite3.Connection, scope: bs.BackfillScope) -> tuple[int, int]:
    """#1993 之前的定义，留作对照。"""
    total = in_scope = 0
    for edge_id, file_path, callee_name in conn.execute(
        "SELECT id, file_path, callee_name FROM edges WHERE kind = 'calls'"
    ):
        total += 1
        if scope.covers(str(file_path), str(callee_name or ""), int(edge_id)):
            in_scope += 1
    return total, in_scope


def _temp_scope_tables(conn: sqlite3.Connection) -> list[str]:
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_temp_master WHERE name LIKE 'tsa_scope_%'"
        )
    ]


@pytest.fixture
def conn() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    EdgeStore(connection)
    rng = random.Random(1993)
    rows = [
        (
            f"a.py:c{i}:1",
            f"b.py:n{i}:2",
            "calls",
            i,
            rng.choice(_FILES),
            rng.choice(_NAMES),
        )
        for i in range(900)
    ]
    # 不是调用边的行不参与计数。
    rows += [
        ("a.py:c:1", f"a.py:s{i}:2", "contains", 1000 + i, _FILES[0], "")
        for i in range(80)
    ]
    connection.executemany(
        "INSERT INTO edges (source_node_id, target_node_id, kind, line, file_path, "
        "callee_name) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    return connection


@pytest.mark.parametrize(
    "scope",
    [
        bs.BackfillScope(frozenset(), frozenset(), frozenset()),
        bs.BackfillScope(
            frozenset({_FILES[0], _FILES[3], "missing.py"}), frozenset(), frozenset()
        ),
        bs.BackfillScope(frozenset(), frozenset({"get", "", "unknown"}), frozenset()),
        bs.BackfillScope(frozenset(), frozenset(), frozenset({5, 6, 7, 10_000})),
        bs.BackfillScope(
            frozenset({_FILES[1], _FILES[2]}),
            frozenset({"helper", "run"}),
            frozenset(range(20, 30)),
        ),
        # 同一条边同时按文件、名字和 id 命中：只能数一次。
        bs.BackfillScope(
            frozenset({_FILES[0]}), frozenset({"get"}), frozenset({0, 1, 2})
        ),
    ],
    ids=["empty", "files", "names", "ids", "mixed", "overlapping"],
)
def test_sql_counts_match_the_row_by_row_definition(
    conn: sqlite3.Connection, scope: bs.BackfillScope
) -> None:
    expected = _row_by_row(conn, scope)
    assert expected[0] == 900
    assert bs._edge_counts(conn, scope) == expected
    assert _temp_scope_tables(conn) == []


def test_sql_counts_drive_the_scope_too_large_decision(
    conn: sqlite3.Connection,
) -> None:
    """#1696：范围内超过一半的调用边就不值得做范围回填。"""
    wide = bs.BackfillScope(frozenset(_FILES), frozenset(), frozenset())
    total, in_scope = bs._edge_counts(conn, wide)
    assert total == 900
    assert in_scope > total * bs._MAX_SCOPE_FRACTION
