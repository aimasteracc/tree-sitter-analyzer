"""一跳查询须跟踪真实读取，改动后重新计算。"""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

from tree_sitter_analyzer.cache import index_file_facts as facts
from tree_sitter_analyzer.mcp.tools import callers_absence as absence
from tree_sitter_analyzer.mcp.tools import callers_tool as callers
from tree_sitter_analyzer.mcp.tools.evidence_file_cache import FILE_CACHE


def test_live_sources_and_index_are_independent_dependencies(tmp_path, monkeypatch):
    from tree_sitter_analyzer.mcp.tools.callers_decorators import DecoratorFinding

    for path in ("Child.java", "Base.java", "Else.java"):
        (tmp_path / path).write_text("initial")
    root = str(tmp_path)
    db = tmp_path / "index.db"
    seen = []
    monkeypatch.setattr(facts, "RACY_WINDOW_NS", 0)
    monkeypatch.setattr(FILE_CACHE, "_racy", lambda _: False)
    monkeypatch.setenv("TSA_EVIDENCE_STORE", "on")
    monkeypatch.setenv("TSA_INDEX_FACTS_DIR", str(tmp_path / ".facts"))

    def check(*args, **kwargs):
        seen.append(1)
        assert FILE_CACHE.read_text(str(tmp_path / "Child.java")) == "initial"
        text = FILE_CACHE.read_text(str(tmp_path / "Base.java"))
        if text is None:
            return None
        return DecoratorFinding("@Override", absence.OVERRIDE_REASON, text)

    monkeypatch.setattr(absence, "decorator_finding", check)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE info(name)")
        cache = SimpleNamespace(get_conn=lambda: conn, _read_only=True)

        def read():
            return absence._dispatch_finding(
                cache, root, [("Child.java", 2, "java")], "build"
            )

        assert read().detail == "initial"
        (tmp_path / "Else.java").write_text("unrelated")
        assert read().detail == "initial"
        assert len(seen) == 1
        base = tmp_path / "Base.java"
        base.write_text("updated base")
        assert read().detail == "updated base"
        conn.execute("INSERT INTO info VALUES ('new')")
        conn.commit()
        assert read().detail == "updated base"
        assert len(seen) == 3
        base.unlink()
        assert read() is None
        base.write_text("restored")
        assert read().detail == "restored"
        cache._read_only = False
        assert read().detail == "restored"
        assert len(seen) == 6


def test_single_answer_reuses_classified_rows_only_within_scope():
    from tree_sitter_analyzer.query_scope import scoped

    seen = []

    class Cache:
        def symbol_declaring_files(self, name):
            return ["file.java"]

        def unresolved_call_sites_in_file(self, path):
            return scoped(path, lambda: seen.append(path) or [])

        excluded_call_sites_in_file = unresolved_call_sites_in_file

    cache = Cache()
    for _ in range(2):
        assert callers._declaring_site_pair(cache, "build", None) == ([], [])
    assert seen == ["file.java", "file.java"]


def test_dependency_scope_rejects_misses_changes_and_races(tmp_path, monkeypatch):
    from tree_sitter_analyzer.mcp.tools.evidence_file_cache import trace_sources

    path = tmp_path / "A.java"
    path.write_text("initial")
    monkeypatch.setattr(FILE_CACHE, "_racy", lambda _: False)
    with trace_sources() as outer:
        with trace_sources() as nested:
            assert FILE_CACHE.read_text(str(path)) == "initial"
        assert nested.unchanged()
        path.write_text("different")
        assert not nested.unchanged()
        assert FILE_CACHE.read_text(str(path)) == "different"
    assert not outer.unchanged()
    with trace_sources() as missing:
        assert FILE_CACHE.read_text(str(tmp_path / "missing")) is None
    assert not missing.unchanged()
    with trace_sources() as valid:
        assert FILE_CACHE.read_text(str(path)) == "different"
    assert valid.unchanged()
    path.unlink()
    assert not valid.unchanged()


def test_dispatch_avoids_reuse_without_verified_index(tmp_path, monkeypatch):
    seen = []

    def check(*args, **kwargs):
        seen.append(1)

    def unavailable():
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(absence, "decorator_finding", check)
    cache = SimpleNamespace(_read_only=True, get_conn=unavailable)
    labels = [("A.java", 1, "java")]
    assert absence._dispatch_finding(cache, str(tmp_path), labels, "a") is None
    with closing(sqlite3.connect(":memory:")) as conn:
        cache.get_conn = lambda: conn
        assert absence._dispatch_finding(cache, str(tmp_path), labels, "a") is None
    assert seen == [1, 1]
