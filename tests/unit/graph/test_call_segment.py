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
    rows_for_caller,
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
    stats: dict[str, object] = {}
    with pytest.raises(RuntimeError, match="forward call count"):
        build(conn, path, extracted_call_sites=1, stats=stats)
    assert stats["certification_errors"] == 1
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


def test_note_phase_records_vmhwm_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tree_sitter_analyzer.graph.call_segment import note_phase

    stats: dict[str, object] = {}
    note_phase(stats, "extraction")
    assert "phase_vmhwm_kib" not in stats
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    note_phase(stats, "extraction")
    recorded = stats["phase_vmhwm_kib"]
    assert isinstance(recorded, dict)
    assert recorded["extraction"] > 0


def test_note_phase_records_zero_when_status_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tree_sitter_analyzer.graph import call_segment as segment

    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")

    def _unreadable(self: Path, encoding: str = "utf-8") -> str:
        raise OSError("no status")

    monkeypatch.setattr(segment.Path, "read_text", _unreadable)
    stats: dict[str, object] = {}
    segment.note_phase(stats, "extraction")
    assert stats["phase_vmhwm_kib"] == {"extraction": 0}


def test_note_phase_records_zero_when_status_has_no_high_water_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tree_sitter_analyzer.graph import call_segment as segment

    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    monkeypatch.setattr(
        segment.Path, "read_text", lambda self, encoding="utf-8": "Name:\t1\n"
    )
    stats: dict[str, object] = {}
    segment.note_phase(stats, "synapse")
    assert stats["phase_vmhwm_kib"] == {"synapse": 0}


def test_query_callees_reads_the_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    store = EdgeStore(conn, ensure_schema=False)
    rows = store.query_callees("main")
    assert [row["callee_name"] for row in rows] == ["work"]


def test_has_edges_uses_the_segment_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    store = EdgeStore(conn, ensure_schema=False)
    assert store.has_edges("calls") is True


def test_alias_rows_come_from_the_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _insert(
        conn,
        source_node_id="a.py:main:1",
        target_node_id="b.py:local_work:4",
        kind="calls",
        line=4,
        provenance="tree-sitter",
        metadata=json.dumps({"import_alias": {"name": "work"}}),
        caller_name="main",
        callee_name="local_work",
        file_path="a.py",
        caller_line=1,
        callee_full="local_work",
        callee_line=4,
        language="python",
        callee_resolution="project",
        callee_resolved_file="b.py",
        callee_symbol_id=None,
    )
    conn.execute(
        "CREATE TABLE ast_imports "
        "(file_path TEXT, local_name TEXT, alias_of TEXT, is_star INTEGER)"
    )
    conn.execute("INSERT INTO ast_imports VALUES ('a.py', 'local_work', 'work', 0)")
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    from tree_sitter_analyzer.graph.alias_edges import alias_call_rows

    rows = alias_call_rows(conn, "work")
    assert len(rows) == 1
    assert rows[0]["callee_name"] == "local_work"


def test_memory_connection_has_no_segment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = sqlite3.connect(":memory:")
    memory.row_factory = sqlite3.Row
    ensure_edge_schema(memory)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    assert rows_for_callee(memory, ["work"]) is None


def test_unreadable_manifest_is_failed(tmp_path: Path) -> None:
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "manifest.json").write_text("{", encoding="utf-8")
    assert read_state(broken) == "failed"


def test_alias_edge_rows_use_sql_when_the_segment_is_off(tmp_path: Path) -> None:
    conn, _path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    from tree_sitter_analyzer.graph.alias_edges import _alias_edge_rows

    assert len(_alias_edge_rows(conn, "work")) == 1


def test_finish_does_nothing_without_a_database_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = sqlite3.connect(":memory:")

    class _Cache:
        def _get_conn(self) -> sqlite3.Connection:
            return memory

    from tree_sitter_analyzer.graph.call_segment import on_index_finished

    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    on_index_finished(_Cache(), {}, force=True)


def test_a_second_query_reuses_the_open_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    assert rows_for_callee(conn, ["work"]) is not None
    assert rows_for_callee(conn, ["work"]) is not None


def test_empty_table_fails_when_no_stats_are_supplied(tmp_path: Path) -> None:
    conn, path = _db(tmp_path)
    with pytest.raises(RuntimeError, match="extracted call sites"):
        build(conn, path, extracted_call_sites=2)
    assert read_state(Path(path).parent / "call-segment") == "failed"


def test_unknown_callee_is_an_empty_segment_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    assert rows_for_callee(conn, ["absent"]) == []


def test_blank_line_inside_a_name_span_is_not_a_row() -> None:
    import io

    from tree_sitter_analyzer.graph.call_segment import _read_names

    blob = b"\n" + json.dumps({"callee_name": "work"}).encode("utf-8") + b"\n"
    rows = _read_names(io.BytesIO(blob), {"work": (0, len(blob))}, ["work"])
    assert [row["callee_name"] for row in rows] == ["work"]


def test_broken_manifest_json_falls_back_to_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    manifest = Path(path).parent / "call-segment" / "manifest.json"
    manifest.write_text("{", encoding="utf-8")
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    assert rows_for_callee(conn, ["work"]) is None


def test_missing_index_falls_back_to_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    (Path(path).parent / "call-segment" / "by_callee.index.json").unlink()
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    assert rows_for_callee(conn, ["work"]) is None


def test_rebuilding_replaces_the_previous_manifest(tmp_path: Path) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    first = build(conn, path, extracted_call_sites=1)
    second = build(conn, path, extracted_call_sites=1)
    assert first["state"] == "complete"
    assert second["expected_calls"] == 1


def test_empty_metadata_is_stored_as_an_object(tmp_path: Path) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.execute("UPDATE edges SET metadata = ''")
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    text = (Path(path).parent / "call-segment" / "by_callee.jsonl").read_text(
        encoding="utf-8"
    )
    assert json.loads(text)["metadata"] == "{}"


def test_segment_without_a_calls_kind_reports_no_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    manifest_path = Path(path).parent / "call-segment" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["kinds"] = [item for item in manifest["kinds"] if item["kind"] != "calls"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    store = EdgeStore(conn, ensure_schema=False)
    assert store.has_edges("calls") is False


def test_incremental_ignores_a_corrupt_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    root = Path(path).parent / "call-segment"
    root.mkdir()
    (root / "manifest.json").write_text("{", encoding="utf-8")

    class _Cache:
        def _get_conn(self) -> sqlite3.Connection:
            return conn

    from tree_sitter_analyzer.graph.call_segment import on_index_finished

    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    on_index_finished(_Cache(), {}, force=False)
    assert (root / "manifest.json").read_text(encoding="utf-8") == "{"


def test_in_memory_snapshot_uses_the_remembered_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    memory = sqlite3.connect(":memory:")
    from tree_sitter_analyzer.index_snapshot_registry import _remember_segment_source

    _remember_segment_source(memory, path)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    rows = rows_for_callee(memory, ["work"])
    assert rows is not None
    assert len(rows) == 1


def test_finish_records_a_phase_when_the_build_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)

    class _Cache:
        def _get_conn(self) -> sqlite3.Connection:
            return conn

    import tree_sitter_analyzer.graph.call_segment as segment

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("build failed")

    monkeypatch.setattr(segment, "build", _boom)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    stats: dict[str, object] = {}
    with pytest.raises(RuntimeError, match="build failed"):
        segment.on_index_finished(_Cache(), stats, force=True)
    assert stats["backfill_errors"] == 1
    recorded = stats["phase_vmhwm_kib"]
    assert isinstance(recorded, dict)
    assert recorded["finish"] > 0


def test_indexing_with_the_flag_off_marks_an_existing_segment_stale(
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
    reset_open_cache()
    assert rows_for_callee(conn, ["work"]) is not None
    monkeypatch.delenv("TSA_CALL_SEGMENT", raising=False)
    on_index_finished(_Cache(), {}, force=True)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    assert read_state(Path(path).parent / "call-segment") == "stale"
    assert rows_for_callee(conn, ["work"]) is None


def test_two_databases_in_one_directory_keep_separate_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "custom"
    directory.mkdir()
    one = directory / "one.db"
    two = directory / "two.db"
    conn_one = sqlite3.connect(one)
    conn_one.row_factory = sqlite3.Row
    ensure_edge_schema(conn_one)
    conn_two = sqlite3.connect(two)
    conn_two.row_factory = sqlite3.Row
    ensure_edge_schema(conn_two)
    _call(conn_one, "main", "work", 4)
    conn_one.commit()
    _call(conn_two, "other", "work", 9)
    conn_two.commit()
    build(conn_one, str(one), extracted_call_sites=1)
    build(conn_two, str(two), extracted_call_sites=1)
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    first = rows_for_callee(conn_one, ["work"])
    second = rows_for_callee(conn_two, ["work"])
    assert first is not None and second is not None
    assert (len(first), len(second)) == (1, 1)
    assert (first[0]["caller_name"], second[0]["caller_name"]) == ("main", "other")


def test_missing_callee_file_falls_back_to_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    (Path(path).parent / "call-segment" / "by_callee.jsonl").unlink()
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    assert rows_for_callee(conn, ["work"]) is None


def test_truncated_caller_file_falls_back_to_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    (Path(path).parent / "call-segment" / "by_caller.jsonl").write_bytes(b"")
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    assert rows_for_caller(conn, ["main"]) is None


def test_rewritten_offset_index_falls_back_to_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    index = Path(path).parent / "call-segment" / "by_callee.index.json"
    index.write_text('{"names": ["work"], "offsets": [0, 0]}', encoding="utf-8")
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    assert rows_for_callee(conn, ["work"]) is None


def test_manifest_without_the_new_identity_fields_still_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    manifest_path = Path(path).parent / "call-segment" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest["database_file"]
    del manifest["checksums"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    rows = rows_for_callee(conn, ["work"])
    assert rows is not None
    assert len(rows) == 1


def test_manifest_for_another_database_file_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    build(conn, path, extracted_call_sites=1)
    manifest_path = Path(path).parent / "call-segment" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["database_file"] = "other.db"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("TSA_CALL_SEGMENT", "1")
    reset_open_cache()
    assert rows_for_callee(conn, ["work"]) is None


def test_unbalanced_directions_fail_without_stats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, path = _db(tmp_path)
    _call(conn, "main", "work", 4)
    conn.commit()
    import tree_sitter_analyzer.graph.call_segment as segment

    real = segment._write_group
    seen = {"count": 0}

    def _second_direction_is_short(*args: object, **kwargs: object) -> int:
        seen["count"] += 1
        count = real(*args, **kwargs)
        return count if seen["count"] == 1 else count + 1

    monkeypatch.setattr(segment, "_write_group", _second_direction_is_short)
    with pytest.raises(RuntimeError, match="forward call count"):
        build(conn, path, extracted_call_sites=1)
    assert read_state(Path(path).parent / "call-segment") == "failed"


def test_disabled_finish_ignores_a_memory_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = sqlite3.connect(":memory:")

    class _Cache:
        def _get_conn(self) -> sqlite3.Connection:
            return memory

    from tree_sitter_analyzer.graph.call_segment import on_index_finished

    monkeypatch.delenv("TSA_CALL_SEGMENT", raising=False)
    on_index_finished(_Cache(), {}, force=True)
