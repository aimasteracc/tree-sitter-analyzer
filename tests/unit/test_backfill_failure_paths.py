"""回填失败时的计数与返回：流式 synapse 回填、冷索引分批的跨文件回填。

这些分支只在出错时执行：解析上下文建不起来、单条边解析抛异常、整批更新写失败、
读边的游标中途失败。它们决定一次回填是“算作失败”还是“悄悄吞掉”。
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from tests.unit._ast_cache_helpers import legacy_cache
from tree_sitter_analyzer.cache import query, synapse


class _Proxy:
    """把真实连接包一层：只改写需要失败的那个方法。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        object.__setattr__(self, "_conn", conn)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._conn, name, value)


@pytest.fixture
def pending(tmp_path):
    """一个带未解析调用边的库：解析列被重置后，那条调用边就是待回填的行。"""
    (tmp_path / "svc.py").write_text(
        "def build():\n    return helper()\n", encoding="utf-8"
    )
    (tmp_path / "helper.py").write_text(
        "def helper():\n    return 1\n", encoding="utf-8"
    )
    cache = legacy_cache(str(tmp_path))
    cache.index_project(max_files=20, workers=0)
    conn = cache.get_conn()
    conn.execute(
        "UPDATE edges SET callee_resolution = 'unknown', callee_resolved_file = '', "
        "callee_symbol_id = NULL WHERE kind = 'calls'"
    )
    conn.commit()
    yield cache, conn
    cache.close()


def _resolved_edge() -> SimpleNamespace:
    return SimpleNamespace(
        callee_resolved_file="helper.py",
        caller_file="svc.py",
        caller_line=1,
        caller_name="build",
        callee_name="helper",
        callee_line=1,
    )


def test_streamed_backfill_returns_none_without_a_resolver_context(
    pending, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tree_sitter_analyzer import synapse_resolver

    def cannot_build(_cache: Any) -> None:
        raise RuntimeError("no context")

    monkeypatch.setattr(synapse_resolver, "build_resolver_context", cannot_build)
    assert synapse.run_synapse_backfill(pending[0], pending[1]) is None


def test_streamed_backfill_counts_a_row_that_cannot_be_resolved(
    pending, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cannot_resolve(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(synapse, "_resolve_indexed_callee", cannot_resolve)
    stats = synapse.run_synapse_backfill(pending[0], pending[1])
    assert (stats["total"], stats["resolved"], stats["errors"]) == (1, 0, 1)


def test_streamed_backfill_counts_a_failed_update_batch(pending) -> None:
    class FailingUpdate(_Proxy):
        def executemany(self, _sql: str, _rows: Any) -> None:
            raise sqlite3.OperationalError("disk I/O error")

    stats = synapse.run_synapse_backfill(pending[0], FailingUpdate(pending[1]))
    assert (stats["total"], stats["resolved"], stats["errors"]) == (1, 0, 1)


def test_count_resolved_edges_counts_a_failed_write_as_an_error() -> None:
    class Locked:
        def execute(self, *_args: Any, **_kwargs: Any) -> None:
            raise sqlite3.OperationalError("database is locked")

    unresolved = SimpleNamespace(callee_resolved_file="")
    assert query._count_resolved_edges(Locked(), [_resolved_edge(), unresolved]) == (
        0,
        1,
        1,
    )


def test_cold_cross_file_backfill_swallows_a_failure_before_any_batch(
    pending, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tree_sitter_analyzer.cache import graph_input_rows

    def no_edges(_conn: Any, _batch_size: int = 8192) -> Any:
        raise sqlite3.OperationalError("no such table: edges")
        yield []  # pragma: no cover — 让它成为生成器

    monkeypatch.setattr(graph_input_rows, "iter_call_edge_dict_batches", no_edges)
    stats = query.backfill_cross_file_edges(pending[0], pending[1])
    assert (stats["total"], stats["resolved"], stats["errors"]) == (0, 0, 0)


def test_cold_cross_file_backfill_reraises_a_failure_after_a_batch(
    pending, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tree_sitter_analyzer.cache import graph_input_rows
    from tree_sitter_analyzer.cross_file_resolver import CrossFileResolver

    def one_batch_then_failure(_conn: Any, _batch_size: int = 8192) -> Any:
        yield [_resolved_edge()]
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(
        graph_input_rows, "iter_call_edge_dict_batches", one_batch_then_failure
    )
    monkeypatch.setattr(
        CrossFileResolver, "resolve_call_edges", lambda self, edges: edges
    )
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        query.backfill_cross_file_edges(pending[0], pending[1])


def test_streamed_backfill_reuses_context_across_batches(pending, monkeypatch):
    """#1993：同一轮遇到第二批边时，复用原来的解析上下文。"""
    from unittest.mock import Mock

    from tree_sitter_analyzer import synapse_resolver

    cache, conn = pending
    conn.execute(
        "UPDATE edges SET callee_resolution = 'unknown', callee_resolved_file = '' "
        "WHERE kind = 'calls'"
    )
    columns = [
        row[1] for row in conn.execute("PRAGMA table_info(edges)") if row[1] != "id"
    ]
    fields = ", ".join(columns)
    projection = ", ".join("line + 1" if col == "line" else col for col in columns)
    conn.execute(
        f"INSERT INTO edges ({fields}) SELECT {projection} FROM edges WHERE kind = 'calls'"
    )

    class SmallBatches(_Proxy):
        def execute(self, sql, *args):
            cursor = self._conn.execute(sql, *args)
            if "file_path AS caller_file" in sql:
                return SimpleNamespace(fetchmany=lambda size: cursor.fetchmany(1))
            return cursor

    build = Mock(wraps=synapse_resolver.build_resolver_context)
    monkeypatch.setattr(synapse_resolver, "build_resolver_context", build)
    stats = synapse.run_synapse_backfill(cache, SmallBatches(conn))
    assert stats == {"total": 2, "resolved": 2, "unchanged": 0, "errors": 0}
    build.assert_called_once_with(cache)
