"""零调用方复核只能复用发布库静态输入，必须重新检查实际源码。"""

from __future__ import annotations

from pathlib import Path

import pytest

from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.cache import index_file_facts as facts
from tree_sitter_analyzer.mcp.tools import relation_freshness as fresh


@pytest.fixture
def published(tmp_path, monkeypatch):
    monkeypatch.setenv("TSA_EVIDENCE_STORE", "on")
    monkeypatch.setenv("TSA_INDEX_FACTS_DIR", str(tmp_path / ".facts"))
    monkeypatch.setattr(facts, "RACY_WINDOW_NS", 0)
    (tmp_path / "a.py").write_text("def a(): pass\n")
    (tmp_path / "b.py").write_text("def b(): pass\n")
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_project(workers=0)
        assert cache._read_only is True
        yield cache
    finally:
        cache.close()


def _query(cache, root: Path):
    evidence, changed = fresh.relation_source_evidence(
        cache, str(root), [], absence=True
    )
    return evidence["reason"], changed


def _reads(cache):
    reads = []

    def trace(sql):
        if sql.startswith(
            "SELECT file_path, mtime_ns, file_size, content_hash FROM ast_index"
        ):
            reads.append(sql)

    cache.get_conn().set_trace_callback(trace)
    return reads


def test_reuse_does_not_hide_changed_missing_or_restored_source(published, tmp_path):
    reads = _reads(published)
    ok = (fresh.SCOPED_REASON, [])
    assert _query(published, tmp_path) == ok
    path = tmp_path / "a.py"
    path.write_text("def a(): return 34\n")
    assert _query(published, tmp_path) == (fresh.STALE_REASON, ["a.py"])
    path.unlink()
    assert _query(published, tmp_path) == (fresh.STALE_REASON, ["a.py"])
    path.write_text("def a(): pass\n")
    assert _query(published, tmp_path) == ok
    assert len(reads) == 1


def test_republished_db_and_other_root_cannot_reuse_paths(published, tmp_path):
    assert _query(published, tmp_path) == (fresh.SCOPED_REASON, [])
    assert _query(published, tmp_path / "other") == (
        fresh.STALE_REASON,
        ["a.py", "b.py"],
    )
    assert _query(published, tmp_path) == (fresh.SCOPED_REASON, [])
    (tmp_path / "a.py").write_text("def newer(): pass\n")
    published.index_project(workers=0)
    reads = _reads(published)
    assert _query(published, tmp_path) == (fresh.SCOPED_REASON, [])
    assert len(reads) == 1


@pytest.mark.parametrize(
    "mode", ["disabled", "row_limit", "char_limit", "race", "writable"]
)
def test_no_reuse_when_evidence_or_size_is_unsuitable(
    published, tmp_path, monkeypatch, mode
):
    reads = _reads(published)
    if mode == "disabled":
        monkeypatch.setenv("TSA_EVIDENCE_STORE", "off")
    elif mode == "row_limit":
        monkeypatch.setattr(fresh, "_MAX_ROWS", 1)
    elif mode == "char_limit":
        monkeypatch.setattr(fresh, "_MAX_PATH_CHARS", 1)
    elif mode == "race":
        stamps = iter([(1,), (2,), (1,), (2,)])
        monkeypatch.setattr(facts, "evidence", lambda _: next(stamps))
    else:
        from types import SimpleNamespace

        published = SimpleNamespace(get_conn=published.get_conn, _read_only=False)
    for _ in range(2):
        assert _query(published, tmp_path) == (fresh.SCOPED_REASON, [])
    assert len(reads) == 2


def _new_files(cache, root: Path):
    from tree_sitter_analyzer.mcp.tools.unindexed_sources import unindexed_source_files

    return unindexed_source_files(cache, str(root), frozenset({"python"}))


def _path_queries(cache):
    queries = []
    cache.get_conn().set_trace_callback(queries.append)
    return queries


def test_share_paths_with_new_file_check_and_recheck_directory(published, tmp_path):
    queries = _path_queries(published)
    assert _query(published, tmp_path) == (fresh.SCOPED_REASON, [])
    assert _new_files(published, tmp_path) == []
    extra = tmp_path / "extra.py"
    extra.write_text("from a import a\na()\n")
    assert _new_files(published, tmp_path) == ["extra.py"]
    extra.unlink()
    assert _new_files(published, tmp_path) == []
    assert queries.count("SELECT file_path FROM ast_index") == 0
    assert (
        queries.count(
            "SELECT file_path, mtime_ns, file_size, content_hash FROM ast_index"
        )
        == 1
    )


def test_republished_paths_do_not_hide_new_sources(published, tmp_path):
    assert _query(published, tmp_path) == (fresh.SCOPED_REASON, [])
    extra = tmp_path / "new.py"
    extra.write_text("def new(): pass\n")
    assert _new_files(published, tmp_path) == ["new.py"]
    published.index_project(workers=0)
    queries = _path_queries(published)
    assert _new_files(published, tmp_path) == []
    assert queries.count("SELECT file_path FROM ast_index") == 1
    assert _query(published, tmp_path) == (fresh.SCOPED_REASON, [])
    assert _new_files(published, tmp_path) == []
    assert queries.count("SELECT file_path FROM ast_index") == 1


@pytest.mark.parametrize("mode", ["cold", "disabled", "writable", "race", "other_root"])
def test_new_files_fall_back_to_paths_only(published, tmp_path, monkeypatch, mode):
    from types import SimpleNamespace

    monkeypatch.setattr(fresh, "_last_inputs", None)
    if mode != "cold":
        assert _query(published, tmp_path) == (fresh.SCOPED_REASON, [])
    if mode == "disabled":
        monkeypatch.setenv("TSA_EVIDENCE_STORE", "off")
    elif mode == "writable":
        published = SimpleNamespace(get_conn=published.get_conn, _read_only=False)
    elif mode == "race":
        stamp = facts.evidence(facts.database_of(published.get_conn()))
        stamps = iter([stamp, None])
        monkeypatch.setattr(facts, "evidence", lambda _: next(stamps))
    elif mode == "other_root":
        tmp_path = tmp_path / "sub"
        tmp_path.mkdir()
    queries = _path_queries(published)
    (tmp_path / "added.py").write_text("a()\n")
    assert _new_files(published, tmp_path) == ["added.py"]
    assert queries.count("SELECT file_path FROM ast_index") == 1
    assert (
        queries.count(
            "SELECT file_path, mtime_ns, file_size, content_hash FROM ast_index"
        )
        == 0
    )


def test_path_read_failure_is_not_an_empty_project(published, tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(fresh, "_last_inputs", None)
    conn = published.get_conn()

    def deny_paths(action, table, column, database, origin):
        if action == sqlite3.SQLITE_READ and table == "ast_index":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(deny_paths)
    try:
        assert _new_files(published, tmp_path) is None
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)


def test_clean_scan_compares_fresh_stamps_without_rebuilding_baseline(
    published, tmp_path, monkeypatch
):
    root = str(tmp_path)
    conn = published.get_conn()
    rows = fresh._scan_inputs(published, conn, root)
    first = fresh.cached_index_paths(published, conn, root)
    assert first == {"a.py", "b.py"}
    assert fresh.cached_index_paths(published, conn, root) is first
    assert isinstance(first, frozenset)
    monkeypatch.setattr(fresh, "_PARALLEL_STAT_MIN", 1)
    from tree_sitter_analyzer.cache import stat_evidence

    with monkeypatch.context() as patch:
        patch.setattr(
            stat_evidence, "load", lambda root: pytest.fail("未变的文件无需核对摘要")
        )
        assert fresh._changed_files(root, rows, None) == []
        assert fresh._changed_files(root, rows, 0.0) is None
    path = tmp_path / "a.py"
    path.write_text("def c(): pass\n")
    assert fresh._changed_files(root, rows, None) == ["a.py"]


def test_selection_tracks_language_walk_and_index_but_rechecks_json(
    tmp_path, monkeypatch
):
    from tree_sitter_analyzer.mcp.tools import unindexed_sources as sources
    from tree_sitter_analyzer.mcp.tools.absence_text_kinds import JSON_MAX_BYTES

    name = tmp_path / "x.json"
    name.write_text("{}")
    rows = (
        (str(name), "x.json", None, "json"),
        (str(tmp_path / "a.py"), "a.py", "python", None),
        (str(tmp_path / "b.py"), "b.py", "python", None),
        (str(tmp_path / "other.java"), "other.java", "java", None),
    )
    py = frozenset({"python"})
    indexed = frozenset({"a.py"})
    selected = sources._candidates(rows, indexed, py)
    assert selected == (rows[0], rows[2])
    assert sources._candidates(rows, indexed, py) is selected
    assert sources._candidates(rows, frozenset(), py) == rows[:3]
    assert sources._candidates(rows, indexed, frozenset({"java"})) == (rows[0], rows[3])
    assert sources._candidates(rows[:2], indexed, py) == rows[:1]
    assert sources._candidates(rows, {"a.py"}, py) == selected

    class Cache:
        def get_conn(self):
            return None

    monkeypatch.setattr(sources, "_classified", lambda *_: rows)
    monkeypatch.setattr(sources, "effective_excludes", lambda *_: frozenset())
    monkeypatch.setattr(sources.WALK_CACHE, "walk", lambda *_: ())
    monkeypatch.setattr(fresh, "cached_index_paths", lambda *_: indexed)
    assert sources.project_files(Cache(), str(tmp_path), py) == sources.ProjectFiles(
        ["b.py"], ["x.json"]
    )
    name.write_text(" " * (JSON_MAX_BYTES + 1))
    assert sources.project_files(Cache(), str(tmp_path), py) == sources.ProjectFiles(
        ["b.py"], []
    )


def test_extra_root_stays_out_of_unindexed_but_in_config(published, tmp_path):
    from tree_sitter_analyzer.mcp.tools.unindexed_sources import project_files

    assert _query(published, tmp_path) == (fresh.SCOPED_REASON, [])
    hidden = tmp_path / ".github"
    hidden.mkdir()
    (hidden / "job.py").write_text("a()\n")
    result = project_files(published, str(tmp_path), frozenset({"python"}))
    assert result.unindexed == []
    assert ".github/job.py" in result.config
