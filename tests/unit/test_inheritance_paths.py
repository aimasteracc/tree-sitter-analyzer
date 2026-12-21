"""继承目录的批量路径解码必须与逐项读取一致。"""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from tree_sitter_analyzer.call_graph_self_dispatch import SubclassIndex
from tree_sitter_analyzer.graph import path_ids
from tree_sitter_analyzer.graph.read_interrupt import ReadInterrupted


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(path_ids.PATH_IDS_DDL)
        conn.execute("INSERT INTO path_ids VALUES (1, 'a:b/C.java')")
        conn.execute("INSERT INTO path_ids VALUES (2, 'd/D.kt')")
        conn.commit()
        yield conn


def directory(conn, copies=1024):
    index = SubclassIndex(SimpleNamespace(get_conn=lambda: conn))
    index.relations = [
        ("#1:C:3", "class:pkg.Base<T>"),
        ("#2:D:9", "#1:C:3"),
        ("#3:Unknown:1", "class:Absent"),
        ("legacy.java:Old:3", "class:Base"),
    ] * copies
    return index


def test_bulk_evidence_matches_scalar_with_one_read(db):
    expected = directory(db, 1).evidence()
    assert expected == {"Base": {"C", "Old"}, "C": {"D"}}
    trace = []
    db.set_trace_callback(trace.append)
    assert directory(db).evidence() == expected
    assert len([q for q in trace if "FROM path_ids" in q]) == 1


def test_no_reuse_across_rollback(db):
    db.execute("UPDATE path_ids SET path='C.txt' WHERE id=1")
    assert directory(db).evidence()["Base"] == {"Old"}
    db.rollback()
    assert directory(db).evidence()["Base"] == {"C", "Old"}


def test_missing_table_keeps_legacy_nodes(db):
    db.execute("DROP TABLE path_ids")
    assert directory(db).evidence() == {"Base": {"Old"}, "C": {"D"}}


def test_cancel_does_not_cache_empty_evidence(db):
    index = directory(db)
    db.set_progress_handler(lambda: 1, 1)
    with pytest.raises(ReadInterrupted):
        index.evidence()
    db.set_progress_handler(None, 0)
    assert index.evidence()["Base"] == {"C", "Old"}


@pytest.mark.parametrize("limit", ["_MAX_BATCH_PATHS", "_MAX_BATCH_CHARS"])
def test_oversize_falls_back_without_partial_evidence(db, monkeypatch, limit):
    monkeypatch.setattr(path_ids, limit, 1)
    trace = []
    db.set_trace_callback(trace.append)
    assert directory(db).evidence() == {"Base": {"C", "Old"}, "C": {"D"}}
    assert any("FROM path_ids WHERE id" in q for q in trace)


def test_class_count_can_retry_after_interrupt(db):
    db.execute("CREATE TABLE ast_symbol_rows (name, kind)")
    db.execute("INSERT INTO ast_symbol_rows VALUES ('Base', 'class')")
    index = directory(db)
    db.set_progress_handler(lambda: 1, 1)
    with pytest.raises(ReadInterrupted):
        index.unique_class("Base")
    db.set_progress_handler(None, 0)
    assert index.unique_class("Base")


def test_anonymous_spans_can_retry_after_interrupt(db):
    db.execute("CREATE TABLE ast_index (file_path, symbols_json, language)")
    db.execute(
        "INSERT INTO ast_index VALUES ('C.java', ?, 'java')",
        ('{"java_anonymous":[{"base":"Base","line":4,"end_line":8}]}',),
    )
    index = directory(db)
    db.set_progress_handler(lambda: 1, 1)
    with pytest.raises(ReadInterrupted):
        index.anonymous_spans({"Base"})
    db.set_progress_handler(None, 0)
    assert index.anonymous_spans({"Base"}) == [("C.java", 4, 8)]


def test_batch_paths_retain_node_encoding(db):
    paths = path_ids.load_batch_paths(db)
    assert paths == {1: "a:b/C.java", 2: "d/D.kt"}
    for node in ["file:#1", "#1", "#1:C%3A%3Af:3", "#3:A:4", "file:#10"]:
        assert path_ids.decode_node_id(
            db, node, paths=paths
        ) == path_ids.decode_node_id(db, node)
