"""热门名称的预读必须有界，且不能替代正式查询。"""

import sqlite3
from contextlib import ExitStack, closing
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import Mock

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


@pytest.fixture
def endpoints(store, monkeypatch):
    """#2170：八个路径号的数值顺序与字典顺序不同，每段有两种端点。"""
    ahead, cache, location = store
    monkeypatch.setattr(ahead, "_MIN_FILE_PATHS", 8)
    cache._default_locator = True
    conn = cache.get_conn()
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        ALTER TABLE edges ADD COLUMN source_node_id TEXT;
        ALTER TABLE edges ADD COLUMN target_node_id TEXT;
        CREATE INDEX endpoint_idx ON edges(source_node_id, target_node_id);
        CREATE TABLE path_ids(id INTEGER PRIMARY KEY, path TEXT);
        CREATE TABLE ast_index(file_path TEXT PRIMARY KEY,language TEXT);
        """
    )
    paths = {i: f"{i}.py" for i in (1, 2, 3, 4, 11, 12, 13, 20)}
    conn.executemany("INSERT INTO path_ids VALUES (?,?)", paths.items())
    conn.executemany(
        "INSERT INTO ast_index VALUES (?, 'python')", [(p,) for p in paths.values()]
    )
    conn.executemany(
        "UPDATE edges SET source_node_id=?, target_node_id='file:#1' WHERE id=?",
        [(f"file:#{i}", j) for j, i in enumerate(paths, 1)],
    )
    conn.commit()
    cache.close = lambda: None
    return ahead, cache, location, paths


@pytest.mark.parametrize("fail", [False, True])
def test_file_read_ahead_keeps_one_authoritative_endpoint_query(
    endpoints, monkeypatch, fail
):
    # #2170：预读每段只允许一行，正式查询仍须读取全部端点，且只执行一次。
    from tree_sitter_analyzer.knowledge_graph import first_screen as screen

    ahead, cache, location, paths = endpoints
    conn = cache.get_conn()
    monkeypatch.setattr(screen, "ASTCache", lambda root: cache)
    monkeypatch.setattr(ahead, "_FILE_SEGMENT_LIMIT", 1)
    calls = []
    touch = ahead._touch_file_sources

    def traced(uri, lower, upper):
        if fail:
            calls.append((lower, upper, uri, None))
            raise sqlite3.OperationalError("worker failed")
        calls.append((lower, upper, uri, touch(uri, lower, upper)))

    monkeypatch.setattr(ahead, "_touch_file_sources", traced)
    statements = []
    conn.set_trace_callback(statements.append)
    nodes = screen.explorer_nodes(cache.project_root)
    bounds = ["file:", "file:#12", "file:#2", "file:#3", "file;"]
    uri = location.path.as_uri() + "?mode=ro&immutable=1"
    assert sorted(calls) == [
        (lo, hi, uri, None if fail else 1) for lo, hi in pairwise(bounds)
    ]
    assert statements.count(screen._FILE_ENDPOINTS) == 1
    assert [n.file_path for n in nodes] == sorted(paths.values())


@pytest.mark.parametrize(
    "mode",
    "small missing disabled other unpublished writable custom tiny noindex no_threads gone".split(),
)
def test_file_read_ahead_skips_unsafe_or_unavailable_reads(
    endpoints, monkeypatch, mode
):
    ahead, cache, location, paths = endpoints
    calls = []
    monkeypatch.setattr(ahead, "_touch_file_sources", lambda *args: calls.append(args))
    conn = cache.get_conn()
    if mode == "small":
        paths.pop(1)
    elif mode == "missing":
        paths = None
    elif mode == "disabled":
        monkeypatch.setattr(ahead, "_LINUX", False)
    elif mode == "other":
        location.path = location.path.with_name("other.db")
        location.path.write_bytes(b"other")
    elif mode == "unpublished":
        location.published = False
    elif mode == "writable":
        cache._read_only = False
    elif mode == "custom":
        cache._default_locator = False
    elif mode == "tiny":
        monkeypatch.setattr(nav, "MIN_INDEX_BYTES", location.path.stat().st_size + 1)
    elif mode == "noindex":
        conn.execute("DROP INDEX endpoint_idx")
    elif mode == "no_threads":
        monkeypatch.setattr(ahead, "ThreadPoolExecutor", Mock(side_effect=RuntimeError))
    elif mode == "gone":
        monkeypatch.setattr(
            ahead, "resolve_index_location", Mock(side_effect=FileNotFoundError)
        )
    ahead.prefetch_file_sources(cache, conn, paths)
    assert calls == []


def test_file_read_ahead_propagates_main_connection_interrupt(endpoints):
    # #2170：版本校验也使用原连接，不能把该连接的中断当作预读失败。
    from tree_sitter_analyzer.graph.read_interrupt import ReadInterrupted

    ahead, cache, _, paths = endpoints
    conn = cache.get_conn()
    conn.set_progress_handler(lambda: 1, 1)
    try:
        with pytest.raises(ReadInterrupted, match="interrupted"):
            ahead.prefetch_file_sources(cache, conn, paths)
    finally:
        conn.set_progress_handler(None, 0)
