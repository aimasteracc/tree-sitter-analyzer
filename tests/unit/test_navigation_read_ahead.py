"""热门名称的预读必须有界，且不能替代正式查询。"""

import sqlite3
from contextlib import ExitStack, closing
from types import SimpleNamespace

import pytest

from tree_sitter_analyzer import navigation_graph as nav
from tree_sitter_analyzer.mcp.tools import callers_site_rank as rank
from tree_sitter_analyzer.mcp.tools import relation_freshness as fresh


@pytest.fixture
def store(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_read_ahead as ahead

    path = tmp_path.resolve() / "test # %.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            """
        CREATE TABLE edges(id INTEGER PRIMARY KEY, file_path, caller_name, callee_name, kind);
        CREATE TABLE ast_imports(id INTEGER PRIMARY KEY, file_path, local_name);
        CREATE INDEX idx_edges_caller_name ON edges(caller_name, kind);
        CREATE INDEX idx_edges_callee_name ON edges(callee_name, kind);
        CREATE INDEX idx_imp_local ON ast_imports(local_name);
        """
        )
        db.executemany(
            "INSERT INTO edges VALUES (?, 'a', ?, ?, 'calls')",
            [
                (i, "x" if i <= 160 else "y", "x" if i >= 128 else "y")
                for i in range(1, 257)
            ],
        )
        db.executemany(
            "INSERT INTO ast_imports VALUES (?, ?, 'Main')",
            [(i, str(i % 2)) for i in range(1, 257)],
        )
        db.commit()
        location = SimpleNamespace(path=path, published=True)
        monkeypatch.setattr(ahead, "resolve_index_location", lambda root: location)
        monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
        monkeypatch.setattr(ahead, "_LINUX", True)
        cache = SimpleNamespace(
            get_conn=lambda: db, _read_only=True, project_root=str(tmp_path)
        )
        yield ahead, cache, location


def test_disjoint_readers_and_authoritative_rank(store, monkeypatch):
    ahead, cache, location = store
    calls = []
    original = ahead._touch

    def traced(uri, table, ids):
        assert uri == location.path.as_uri() + "?mode=ro&immutable=1"
        original(uri, table, ids)
        calls.append((table, ids))

    monkeypatch.setattr(ahead, "_touch", traced)
    with ExitStack() as stack:
        ahead.submit(stack, cache, "x")
    assert len(calls) == 8
    assert sorted(i for table, ids in calls if table == "edges" for i in ids) == list(
        range(1, 257)
    )
    calls.clear()
    assert rank._importers(cache, "Main.x", set()) == {"0", "1"}
    assert sorted(
        i for table, ids in calls if table == "ast_imports" for i in ids
    ) == list(range(1, 257))

    def broken(*args):
        raise sqlite3.OperationalError("unavailable")

    monkeypatch.setattr(ahead, "_touch", broken)
    assert rank._importers(cache, "Main.x", set()) == {"0", "1"}


@pytest.mark.parametrize(
    "mode",
    [
        "small",
        "large",
        "other",
        "unpublished",
        "writable",
        "disabled",
        "noindex",
        "no_threads",
    ],
)
def test_skip_or_degrade(store, mode, monkeypatch):
    ahead, cache, location = store
    calls = []
    monkeypatch.setattr(ahead, "_touch", lambda *args: calls.append(args))
    if mode == "large":
        monkeypatch.setattr(ahead, "_LIMIT", 128)
    if mode == "other":
        location.path = location.path.with_name("other.db")
    if mode == "unpublished":
        location.published = False
    if mode == "writable":
        cache._read_only = False
    if mode == "disabled":
        monkeypatch.setattr(ahead, "_LINUX", False)
    if mode == "noindex":
        cache.get_conn().execute("DROP INDEX idx_edges_caller_name")
    if mode == "no_threads":

        def fail(*args, **kwargs):
            raise RuntimeError("no threads")

        monkeypatch.setattr(ahead, "ThreadPoolExecutor", fail)
    with ExitStack() as stack:
        ahead.submit(stack, cache, "absent" if mode == "small" else "x")
    assert calls == []


@pytest.mark.parametrize("switch", [False, True])
def test_reuse_only_equal_tuples_after_live_stat(tmp_path, monkeypatch, switch):
    path = tmp_path / "s"
    path.write_bytes(b"x")
    stamp = fresh._stamp(str(path))
    paths = [str(path)] * 128
    paths[1] = str(tmp_path / "missing")
    expected = [stamp] * 128
    expected[2] = (0, 1)
    monkeypatch.setattr(fresh, "_LINUX", True)
    monkeypatch.setattr(fresh, "_LARGE_SCAN", 1)
    monkeypatch.setattr(fresh, "_FAST_STAT_NS", 0 if switch else 10**12)
    assert fresh._prefetch_stamps(paths) == [stamp, None] + [stamp] * 126
    got = fresh._prefetch_stamps(paths, expected)
    assert got == [stamp, None] + [stamp] * 126
    assert got[0] is stamp
    assert got[2] is not expected[2]
    assert (got[-1] is stamp) is (not switch)
