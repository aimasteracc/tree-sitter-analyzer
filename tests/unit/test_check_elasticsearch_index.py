"""验证真实建库回放能识别数量相同但内容错误的结果。"""

import json
import sqlite3
import tarfile
from contextlib import closing
from io import BytesIO

import pytest

from scripts.check_elasticsearch_index import (
    _REVISION,
    check_index,
    check_queries,
    compare_positions,
    source_expectations,
)


@pytest.fixture
def sample():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE ast_index(file_path, language);
            INSERT INTO ast_index VALUES ('A.java', 'java'), ('Strings.java', 'java');
            CREATE TABLE ast_symbol_rows(id, file_path, name, line);
            INSERT INTO ast_symbol_rows VALUES (1, 'Strings.java', 'cleanTruncate', 952);
            CREATE TABLE edges(kind, file_path, callee_line, callee_name,
                callee_resolved_file, callee_symbol_id, caller_name, caller_line);
            INSERT INTO edges VALUES ('calls', 'A.java', 7, 'cleanTruncate', 'Strings.java', 1, 'run', 4);
        """)
        result = {
            "success": True,
            "published": True,
            "generation_id": "run",
            "scope_complete": True,
            "certification_errors": 0,
            "manifest_certification_failed": False,
            "mode": "full",
            "total_files": 2,
            "phases": {
                "ast_cache": {
                    "errors": 0,
                    "backfill_errors": 0,
                    "files_indexed": 2,
                    "files_cached": 0,
                }
            },
        }
        yield db, result


def _check(db, result):
    return check_index(
        db, result, "run", {"A.java", "Strings.java"}, [("A.java", 7)], "Strings.java"
    )


def test_correct_build_and_unchanged_sync(sample):
    db, result = sample
    assert _check(db, result) == {"java": 2, "calls": 1, "checked_calls": 1}
    result["mode"] = "incremental"
    with pytest.raises(ValueError, match="复用"):
        _check(db, result)
    result["phases"]["ast_cache"].update(files_indexed=0, files_cached=2)
    assert _check(db, result)["checked_calls"] == 1


@pytest.mark.parametrize(
    "change",
    [
        {"success": False},
        {"scope_complete": False},
        {"published": False},
        {"certification_errors": 1},
        {"manifest_certification_failed": True},
        {"generation_id": "stale"},
    ],
)
def test_reject_invalid_publication(sample, change):
    db, result = sample
    with pytest.raises(ValueError, match="发布"):
        _check(db, {**result, **change})


@pytest.mark.parametrize("field", ["errors", "backfill_errors"])
def test_reject_phase_errors(sample, field):
    db, result = sample
    result["phases"]["ast_cache"][field] = 1
    with pytest.raises(ValueError, match="发布"):
        _check(db, result)


@pytest.mark.parametrize(
    "statement, reason",
    [
        ("UPDATE ast_index SET file_path='B.java' WHERE file_path='A.java'", "路径"),
        ("UPDATE ast_symbol_rows SET line=953", "调用"),
        ("UPDATE ast_symbol_rows SET name='other'", "调用"),
        ("UPDATE edges SET callee_resolved_file='Other.java'", "调用"),
        ("UPDATE edges SET callee_line=8", "调用"),
        ("UPDATE edges SET callee_symbol_id=NULL", "调用"),
        ("INSERT INTO edges SELECT * FROM edges", "调用"),
    ],
)
def test_reject_wrong_rows(sample, statement, reason):
    db, result = sample
    db.execute(statement)
    with pytest.raises(ValueError, match=reason):
        _check(db, result)


@pytest.mark.parametrize("revision, reason", [("other", "版本"), (_REVISION, "清单")])
def test_reject_wrong_or_incomplete_archive(tmp_path, revision, reason):
    archive = tmp_path / "source.tar.gz"
    with tarfile.open(archive, "w:gz", pax_headers={"comment": revision}) as tar:
        content = b"Strings.cleanTruncate(s, 2);"
        member = tarfile.TarInfo(f"elasticsearch-{revision}/Caller.java")
        member.size = len(content)
        tar.addfile(member, BytesIO(content))
    with pytest.raises(ValueError, match=reason):
        source_expectations(archive)


def test_compare_queries_preserves_incomplete_status(sample):
    db, _ = sample
    db.execute("INSERT INTO edges SELECT * FROM edges")
    caller = {"file": "A.java", "name": "run", "line": 4, "confidence_tier": "proven"}
    nav = {"success": True, "completeness": "incomplete", "callers": [caller]}
    uql = {
        "success": True,
        "completeness": "incomplete",
        "results": {"callers": ["A.java:4 run"]},
    }
    assert check_queries(db, nav, uql) == {
        "methods": 1,
        "callers_status": "incomplete",
        "uql_status": "incomplete",
    }
    with pytest.raises(ValueError, match="查询"):
        check_queries(db, nav, {**uql, "results": {"callers": ["A.java:5 run"]}})
    with pytest.raises(ValueError, match="查询"):
        check_queries(db, {**nav, "callers": [caller, caller]}, uql)
    caller["confidence_tier"] = "candidate"
    with pytest.raises(ValueError, match="查询"):
        check_queries(db, nav, uql)


def test_explain_split_merged_and_moved_positions(tmp_path):
    (tmp_path / "A.java").write_text(
        "class A { void run() {\n"
        "  opts\n    .add(1)\n    .add(2)\n    .build();\n"
        "  first\n    .set(second.set(1));\n"
        "} }\n",
        encoding="utf-8",
    )
    with (
        closing(sqlite3.connect(":memory:")) as old,
        closing(sqlite3.connect(":memory:")) as new,
    ):
        for db, calls in (
            (old, [("add", 2), ("build", 2), ("set", 6), ("set", 7)]),
            (new, [("add", 3), ("add", 4), ("build", 5), ("set", 7)]),
        ):
            db.execute(
                "CREATE TABLE edges(file_path, kind, caller_name, caller_line, callee_name, callee_line)"
            )
            db.executemany(
                "INSERT INTO edges VALUES('A.java', 'calls', 'run', 1, ?, ?)", calls
            )
        assert compare_positions(old, new, tmp_path) == {
            "changed_files": 1,
            "moved_groups": 1,
            "split_rows": 1,
            "merged_rows": 1,
        }
        new.execute("UPDATE edges SET callee_line=8 WHERE callee_name='build'")
        with pytest.raises(ValueError, match="无法解释"):
            compare_positions(old, new, tmp_path)


def test_same_line_audit_rejects_a_duplicate_even_at_the_right_count(tmp_path):
    from scripts.check_elasticsearch_index import check_same_line

    code = "class A { void run() { /*文*/ a.set(b.set(1)); c.run(); } }"
    (tmp_path / "A.java").write_text(code, encoding="utf-8")
    columns = [code.encode().index(b"set(") + 1, code.encode().rindex(b"set(") + 1]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE edges(file_path, kind, language, callee_name, callee_full, callee_line, metadata)"
        )
        db.executemany(
            "INSERT INTO edges VALUES('A.java', 'calls', 'java', 'set', 'obj.set', 1, ?)",
            [(json.dumps({"callee_column": col}),) for col in columns],
        )
        assert check_same_line(db, tmp_path, {"A.java"}) == {
            "repeated_method_groups": 1,
            "repeated_method_sites": 2,
        }
        db.execute(
            "UPDATE edges SET metadata=?", (json.dumps({"callee_column": columns[0]}),)
        )
        with pytest.raises(ValueError, match="A.java"):
            check_same_line(db, tmp_path, {"A.java"})
