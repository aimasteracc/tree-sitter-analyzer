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
