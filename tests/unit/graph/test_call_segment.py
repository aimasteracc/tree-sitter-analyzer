"""阶段 1a CALLS 段：状态、空调用、开关关闭时字节不变、同一次构建的多重集合。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from tree_sitter_analyzer.graph.call_segment import (
    build,
    enabled,
    read_state,
    reset_open_cache,
    rows_for_callee,
    stamp_response,
)
from tree_sitter_analyzer.graph.edge_store import EdgeStore, ensure_edge_schema


def _db(tmp_path: Path) -> tuple[sqlite3.Connection, str]:
    generation = tmp_path / "generation-a"
    generation.mkdir()
    path = generation / "index.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    ensure_edge_schema(conn)
    return conn, str(path)


def _insert(conn: sqlite3.Connection, **columns: object) -> None:
    names = [
        "source_node_id",
        "target_node_id",
        "kind",
        "line",
        "provenance",
        "metadata",
        "caller_name",
        "callee_name",
        "file_path",
        "caller_line",
        "callee_full",
        "callee_line",
        "language",
        "callee_resolution",
        "callee_resolved_file",
        "callee_symbol_id",
    ]
    values = [columns.get(name) for name in names]
    conn.execute(
        f"INSERT OR REPLACE INTO edges ({', '.join(names)}) "
        f"VALUES ({', '.join('?' for _ in names)})",
        values,
    )


def _call(conn: sqlite3.Connection, caller: str, callee: str, line: int) -> None:
    _insert(
        conn,
        source_node_id=f"a.py:{caller}:1",
        target_node_id=f"b.py:{callee}:{line}",
        kind="calls",
        line=line,
        provenance="tree-sitter",
        metadata="{}",
        caller_name=caller,
        callee_name=callee,
        file_path="a.py",
        caller_line=1,
        callee_full=callee,
        callee_line=line,
        language="python",
        callee_resolution="unknown",
        callee_resolved_file="",
        callee_symbol_id=None,
    )


@pytest.fixture(autouse=True)
def _clear_segment_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TSA_CALL_SEGMENT", raising=False)
    reset_open_cache()


def test_five_states_and_empty_success(tmp_path: Path) -> None:
    missing = tmp_path / "absent"
    assert read_state(missing) == "not_built"
    building = tmp_path / "half"
    building.mkdir()
    (building / "by_callee.jsonl").write_text("", encoding="utf-8")
    assert read_state(building) == "building"
    failed = tmp_path / "bad"
    failed.mkdir()
    (failed / "manifest.json").write_text(
        json.dumps({"state": "failed"}), encoding="utf-8"
    )
    assert read_state(failed) == "failed"
    stale = tmp_path / "old"
    stale.mkdir()
    (stale / "manifest.json").write_text(
        json.dumps({"state": "stale"}), encoding="utf-8"
    )
    assert read_state(stale) == "stale"

    conn, path = _db(tmp_path)
    manifest = build(conn, path, extracted_call_sites=0)
    assert read_state(Path(path).parent / "call-segment") == "complete"
    assert manifest["expected_calls"] == 0
    assert manifest["extracted_call_sites"] == 0
    kinds = {item["kind"]: item for item in manifest["kinds"]}
    assert set(kinds) == {
        "calls",
        "references",
        "imports",
        "contains",
        "extends",
        "implements",
    }
    assert kinds["calls"]["store"] == "segment"
    assert kinds["calls"]["count"] == 0
    assert kinds["implements"]["store"] == "sqlite"
    assert kinds["references"]["store"] == "sqlite"


def test_source_with_calls_rejects_empty_table(tmp_path: Path) -> None:
    conn, path = _db(tmp_path)
    stats: dict[str, object] = {}
    with pytest.raises(RuntimeError):
        build(conn, path, extracted_call_sites=2, stats=stats)
    assert stats["certification_errors"] == 1
    assert read_state(Path(path).parent / "call-segment") == "failed"


def test_yaml_only_and_script_without_calls_are_empty_success(tmp_path: Path) -> None:
    # 只有 yaml/md/json，或一个没有调用的脚本：抽取合计为 0，空成功。
    conn, path = _db(tmp_path)
    manifest = build(conn, path, extracted_call_sites=0)
    assert manifest["state"] == "complete"
    assert manifest["expected_calls"] == 0


def test_expected_calls_is_after_unique_collapse(tmp_path: Path) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    _call(conn, "main", "work", 4)
    conn.commit()
    stored = conn.execute("SELECT COUNT(*) FROM edges WHERE kind='calls'").fetchone()[0]
    assert stored == 1
    manifest = build(conn, path, extracted_call_sites=2)
    assert manifest["extracted_call_sites"] == 2
    assert manifest["expected_calls"] == 1


def test_flag_off_response_bytes_omit_served_from() -> None:
    payload = {"success": True, "results": [{"name": "main"}]}
    before = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert enabled() is False
    stamped = stamp_response(payload)
    after = json.dumps(stamped, sort_keys=True, separators=(",", ":"))
    assert after == before
    assert "served_from" not in after


def test_same_build_multiset_and_served_from_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    _call(conn, "other", "work", 9)
    _insert(
        conn,
        source_node_id="a.py:main:2",
        target_node_id="b.py:keep:3",
        kind="references",
        line=3,
        provenance="tree-sitter",
        metadata="{}",
        caller_name="main",
        callee_name="keep",
        file_path="a.py",
        caller_line=2,
        callee_full="keep",
        callee_line=3,
        language="python",
        callee_resolution="unknown",
        callee_resolved_file="",
        callee_symbol_id=None,
    )
    conn.commit()
    manifest = build(conn, path, extracted_call_sites=2)
    by_kind = {item["kind"]: item for item in manifest["kinds"]}
    assert by_kind["references"]["store"] == "sqlite"
    assert by_kind["references"]["count"] == 1
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    store = EdgeStore(conn, ensure_schema=False)
    monkeypatch.delenv("TSA_CALL_SEGMENT", raising=False)
    reset_open_cache()
    sqlite_rows = store.query_callers("work")
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    segment_rows = store.query_callers("work")
    assert json.dumps(segment_rows, sort_keys=True) == json.dumps(
        sqlite_rows, sort_keys=True
    )
    from tree_sitter_analyzer.graph.call_segment import served_from

    assert served_from() == "segment"
    envelope = {"results": segment_rows}
    before = json.dumps({"results": sqlite_rows}, sort_keys=True)
    stamped = stamp_response(dict(envelope))
    assert stamped["served_from"] == "segment"
    assert "served_from" not in before


def test_checksum_mismatch_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    jsonl = Path(path).parent / "call-segment" / "by_callee.jsonl"
    jsonl.write_bytes(jsonl.read_bytes() + b"\n")
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    assert rows_for_callee(conn, ["work"]) is None
    from tree_sitter_analyzer.graph.call_segment import served_from

    assert served_from() == "sqlite"


def test_incremental_marks_segment_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)

    class _Cache:
        def _get_conn(self) -> sqlite3.Connection:
            return conn

    from tree_sitter_analyzer.graph.call_segment import on_index_finished

    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    on_index_finished(_Cache(), {}, force=False)
    assert read_state(Path(path).parent / "call-segment") == "stale"
    before = (Path(path).parent / "call-segment" / "by_callee.jsonl").stat().st_size
    on_index_finished(_Cache(), {}, force=False)
    assert (
        Path(path).parent / "call-segment" / "by_callee.jsonl"
    ).stat().st_size == before
    reset_open_cache()
    assert rows_for_callee(conn, ["work"]) is None
    from tree_sitter_analyzer.graph.call_segment import served_from

    assert served_from() == "sqlite"


def test_generation_mismatch_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    manifest_path = Path(path).parent / "call-segment" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["generation_id"] = "other-generation"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    assert rows_for_callee(conn, ["work"]) is None
    from tree_sitter_analyzer.graph.call_segment import served_from

    assert served_from() == "sqlite"


def test_unbalanced_directions_are_not_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    import tree_sitter_analyzer.graph.call_segment as segment

    real = segment._write_group
    seen = {"n": 0}

    def _second_count_differs(*args: object, **kwargs: object) -> int:
        seen["n"] += 1
        count = real(*args, **kwargs)
        return count if seen["n"] == 1 else count + 1

    monkeypatch.setattr(segment, "_write_group", _second_count_differs)
    with pytest.raises(RuntimeError, match="forward call count"):
        build(conn, path, extracted_call_sites=1)
    assert read_state(Path(path).parent / "call-segment") == "failed"


def test_double_colon_node_id_roundtrips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _insert(
        conn,
        source_node_id="filter.rs:main:1",
        target_node_id="filter.rs:foo::bar:10",
        kind="calls",
        line=10,
        provenance="tree-sitter",
        metadata="{}",
        caller_name="main",
        callee_name="foo::bar",
        file_path="filter.rs",
        caller_line=1,
        callee_full="foo::bar",
        callee_line=10,
        language="rust",
        callee_resolution="unknown",
        callee_resolved_file="filter.rs",
        callee_symbol_id=None,
    )
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    store = EdgeStore(conn, ensure_schema=False)
    rows = store.query_callers("foo::bar")
    assert len(rows) == 1
    assert rows[0]["caller_file"] == "filter.rs"
    assert rows[0]["callee_resolved_file"] == "filter.rs"
