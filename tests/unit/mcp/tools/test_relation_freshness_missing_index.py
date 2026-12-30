"""#1943、#2183：索引缺失时提示建库，复核中断时只保留已证实的变化。"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

from tests.unit import test_navigation_refresh_equivalence_2081 as nav
from tree_sitter_analyzer import source_oracle
from tree_sitter_analyzer.mcp.tools import callers_absence as checks
from tree_sitter_analyzer.mcp.tools.relation_freshness import (
    INDEX_BUILD_STEP,
    apply_source_evidence,
)

_ALIAS = nav.P + "AliasService.java"
_NEW = nav._QUERIES[1]
_MISSING = {"freshness": "missing", "reason": "MISSING_INDEX"}


def _answer(**overrides: object) -> dict:
    base = {
        "verdict": "INFO",
        "completeness": "unknown",
        "agent_summary": {
            "summary_line": "callers: 'f' has 5 caller(s)",
            "verdict": "INFO",
            "next_step": "Review callers above.",
        },
    }
    return {**base, **overrides}


def test_missing_index_puts_the_build_step_first() -> None:
    result = _answer()
    apply_source_evidence(result, dict(_MISSING), [])
    assert result["next_step"] == INDEX_BUILD_STEP
    assert result["agent_summary"]["next_step"] == (
        f"{INDEX_BUILD_STEP} Review callers above."
    )
    assert INDEX_BUILD_STEP.startswith("No index for this project")
    assert "`--autoindex --autoindex-mode warm`" in INDEX_BUILD_STEP
    assert "`index action=auto mode=warm`" in INDEX_BUILD_STEP


def test_missing_index_keeps_verdict_completeness_and_evidence() -> None:
    result = _answer()
    apply_source_evidence(result, dict(_MISSING), [])
    assert result["verdict"] == "INFO"
    assert result["agent_summary"]["verdict"] == "INFO"
    assert result["completeness"] == "unknown"
    assert result["source_evidence"] == _MISSING
    assert "stale" not in result


def test_missing_index_prefixes_an_existing_top_level_step_once() -> None:
    result = _answer(next_step="Read rich/live.py:113.")
    apply_source_evidence(result, dict(_MISSING), [])
    apply_source_evidence(result, dict(_MISSING), [])
    assert result["next_step"] == f"{INDEX_BUILD_STEP} Read rich/live.py:113."
    assert result["agent_summary"]["next_step"].count(INDEX_BUILD_STEP) == 1


def test_complete_answer_gets_no_build_step() -> None:
    result = _answer(completeness="complete")
    apply_source_evidence(result, dict(_MISSING), [])
    assert "next_step" not in result
    assert result["agent_summary"]["next_step"] == "Review callers above."


def test_fresh_index_answer_is_unchanged() -> None:
    result = _answer()
    apply_source_evidence(
        result, {"freshness": "fresh", "reason": None, "snapshot_id": "s"}, []
    )
    assert "next_step" not in result
    assert result["agent_summary"]["next_step"] == "Review callers above."


def test_missing_declarations_or_edge_index_cannot_confirm_reuse(tmp_path):
    with closing(sqlite3.connect(":memory:")) as conn:
        cache = SimpleNamespace(get_conn=lambda: conn)

        def verify():
            return checks.redirected_call_files(
                cache,
                str(tmp_path),
                _NEW,
                nav.SERVICE,
                checked_paths=set(),
                conditional=True,
            )

        assert verify() is None
        conn.execute(
            "CREATE TABLE ast_symbol_rows(file_path, line, language, name, kind)"
        )
        conn.execute(
            "INSERT INTO ast_symbol_rows VALUES (?,1,'java','createIndex','method')",
            (nav.SERVICE,),
        )
        assert verify() is None


def test_interrupted_check_keeps_proven_difference_only(tmp_path, monkeypatch):
    from tree_sitter_analyzer.indexing_snapshot import index_source_content_hash

    nav._write_project(tmp_path)
    with closing(sqlite3.connect(":memory:")) as conn:
        cache = SimpleNamespace(get_conn=lambda: conn)
        path = tmp_path / _ALIAS
        digest = index_source_content_hash(path.read_text(encoding="utf-8"))
        conn.execute(
            "CREATE TABLE ast_index(file_path,mtime_ns,file_size,content_hash)"
        )
        conn.execute(
            "INSERT INTO ast_index VALUES (?,?,?,?)",
            (_ALIAS, path.stat().st_mtime_ns, path.stat().st_size, digest),
        )

        def verify(*paths, seconds=5):
            return checks._changed_mentions(
                cache,
                str(tmp_path),
                list(paths),
                b"createIndex",
                time.monotonic() + seconds,
            )

        path.write_bytes(path.read_bytes().replace(b"removeIndex", b"createIndex"))
        assert verify(seconds=-1) is None
        assert verify(_ALIAS, seconds=-1) is None
        assert verify("missing.java") is None
        assert verify(_ALIAS, "missing.java") == [_ALIAS]
        monkeypatch.setattr(
            source_oracle,
            "safe_index_source_path",
            lambda *a, **k: SimpleNamespace(kind="missing", data=None),
        )
        assert verify(_ALIAS) is None
