"""#2170 第 6 项：星图服务端计时脚本的行为。

计时值不确定，只断言结构与文档化的不变量（P50 <= P95 <= max）；
数量、指纹、构建次数、退出码都钉死确切值。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from scripts import benchmark_graph_studio_server as bench
from tree_sitter_analyzer.cache.generation_routing import (
    IndexLocation,
    resolve_index_location,
)
from tree_sitter_analyzer.knowledge_graph.builder import KnowledgeGraphBuilder
from tree_sitter_analyzer.knowledge_graph.server import ensure_knowledge_graph_ready
from tree_sitter_analyzer.knowledge_graph.stores import LadybugKnowledgeGraphStore

# 首屏的确切条数：由下方夹具跑一次脚本实测得到。
FILES, NODES, EDGES = 2, 12, 11


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    # target 在两个文件里各定义一次（a.py 第 1 行、b.py 第 2 行），用来造出歧义。
    (tmp_path / "a.py").write_text(
        "def target():\n    return 1\n\n"
        "def middle():\n    target()\n    return target()\n\n"
        "def entry():\n    return middle()\n",
        encoding="utf-8",
    )
    (tmp_path / "b.py").write_text(
        "\ndef target(): return 2\ndef other(): return target()\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    ensure_knowledge_graph_ready(str(tmp_path))
    return str(tmp_path)


def _run(
    project: str, capsys: pytest.CaptureFixture[str], *args: str
) -> tuple[int, dict[str, Any], str]:
    code = bench.main([project, *args])
    captured = capsys.readouterr()
    result = json.loads(captured.out) if captured.out else {}
    return code, result, captured.err


def _files_under(root: str) -> list[str]:
    return sorted(
        os.path.relpath(os.path.join(d, f), root)
        for d, _, names in os.walk(root)
        for f in names
    )


def test_missing_index_exits_2_with_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    code, result, err = _run(str(tmp_path), capsys)
    assert (code, result) == (2, {})
    assert "no published index" in err


def test_missing_index_creates_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    before = _files_under(str(tmp_path))
    bench.main([str(tmp_path)])
    assert _files_under(str(tmp_path)) == before


def test_unpublished_legacy_index_exits_2_without_opening_it(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #2222 Codex：旧式 .ast-cache/index.db 存在但未发布时，ASTCache 会以可写方式打开它
    # 并可能改写结构；脚本必须在发出任何请求之前就拒绝。
    legacy = tmp_path / "index.db"
    legacy.write_bytes(b"legacy")
    opened: list[str] = []
    monkeypatch.setattr(
        bench, "resolve_index_location", lambda root: IndexLocation(legacy, False)
    )
    monkeypatch.setattr(bench, "serving", lambda root: opened.append(root))
    code, _, err = _run(str(tmp_path), capsys)
    assert (code, opened, legacy.read_bytes()) == (2, [], b"legacy")


def test_truncated_definitions_are_unresolved(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #2222 Codex：/api/definitions 只返回前 50 个同名定义；截断时无法确认唯一，不计时。
    (tmp_path / "c.py").write_text("def dup(): pass\n" * 51, encoding="utf-8")
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    ensure_knowledge_graph_ready(str(tmp_path))
    _, result, _ = _run(str(tmp_path), capsys, "--rounds", "1", "--symbol", "dup:1")
    (item,) = result["unresolved"]
    assert (item["reason"], len(item["candidates"]), result["expansions"]) == (
        "definitions_truncated",
        50,
        [],
    )


def test_first_screen_runs_the_requested_number_of_rounds(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result, _ = _run(project, capsys, "--rounds", "2")
    assert code == 0
    assert [r["round"] for r in result["first_screen"]["rounds"]] == [1, 2]


def test_first_screen_item_counts(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(project, capsys, "--rounds", "1")
    first = result["first_screen"]["rounds"][0]
    assert (
        first["files"]["count"],
        first["graph"]["nodes"],
        first["graph"]["edges"],
    ) == (
        FILES,
        NODES,
        EDGES,
    )


def test_first_screen_never_runs_a_full_build(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(project, capsys, "--rounds", "2")
    assert [r["full_builds"] for r in result["first_screen"]["rounds"]] == [0, 0]


def test_first_screen_fingerprints_are_identical_across_rounds(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(project, capsys, "--rounds", "2")
    rounds = result["first_screen"]["rounds"]
    assert len({r["files"]["fingerprint"] for r in rounds}) == 1
    assert len({r["graph"]["fingerprint"] for r in rounds}) == 1
    assert len({r["status"]["fingerprint"] for r in rounds}) == 1
    assert result["first_screen"]["stable"] is True


def test_first_screen_reports_the_backend_in_use(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(project, capsys, "--rounds", "1")
    assert result["first_screen"]["rounds"][0]["backend"] == "sqlite"


def test_index_identity_is_reported_and_unchanged(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result, _ = _run(project, capsys, "--rounds", "1")
    assert code == 0
    assert result["index_unchanged"] is True
    assert result["index_before"] == result["index_after"]
    assert (
        result["index_before"]["generation_id"]
        == resolve_index_location(project).selector.generation_id
    )
    assert result["index_before"]["path"].endswith("index.db")


def test_symbol_with_callers_is_an_expansion(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(
        project, capsys, "--rounds", "1", "--repeat", "4", "--symbol", "middle"
    )
    (item,) = result["expansions"]
    assert (item["id"], item["nodes"], item["edges"]) == ("a.py:middle:4", 2, 1)
    assert result["empty_expansions"] == []


def test_expansion_timing_structure(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(
        project, capsys, "--rounds", "1", "--repeat", "4", "--symbol", "middle"
    )
    (item,) = result["expansions"]
    assert len(item["hot_samples_ms"]) == 4
    assert item["hot_p50_ms"] <= item["hot_p95_ms"] <= item["hot_max_ms"]
    assert (type(item["definitions_ms"]), type(item["first_ms"])) == (float, float)


def test_expansion_whose_answer_changes_is_not_stable(
    project: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 重复展开的答案必须逐次相同；第三次请求换了答案时要标出不稳定。
    original, calls = bench.timed_get, []

    def drifting(port: int, path: str) -> tuple[float, Any]:
        ms, payload = original(port, path)
        if path.startswith("/api/trace"):
            calls.append(path)
            if len(calls) == 3:
                payload["edges"] = []
        return ms, payload

    monkeypatch.setattr(bench, "timed_get", drifting)
    _, result, _ = _run(
        project, capsys, "--rounds", "1", "--repeat", "3", "--symbol", "middle"
    )
    (item,) = result["expansions"]
    assert (item["stable"], item["edges"]) == (False, 1)


def test_expansion_is_stable_and_reports_trace_stats(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(
        project, capsys, "--rounds", "1", "--repeat", "3", "--symbol", "middle"
    )
    (item,) = result["expansions"]
    assert (item["stable"], item["unbound_sites"], item["truncated"]) == (
        True,
        0,
        False,
    )


def test_line_selects_one_of_two_same_named_definitions(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(
        project, capsys, "--rounds", "1", "--repeat", "2", "--symbol", "target:1"
    )
    (item,) = result["expansions"]
    assert (item["id"], item["nodes"], item["edges"]) == ("a.py:target:1", 3, 3)


def test_expansion_runs_no_full_build(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(
        project, capsys, "--rounds", "1", "--repeat", "2", "--symbol", "middle"
    )
    assert result["expansion_full_builds"] == 0


def test_symbol_without_callers_is_listed_as_empty(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(
        project, capsys, "--rounds", "1", "--repeat", "2", "--symbol", "entry"
    )
    assert [e["id"] for e in result["empty_expansions"]] == ["a.py:entry:8"]
    assert result["expansions"] == []


def test_ambiguous_name_is_unresolved_with_candidates(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(project, capsys, "--rounds", "1", "--symbol", "target")
    (item,) = result["unresolved"]
    assert (item["symbol"], item["reason"], item["candidates"]) == (
        "target",
        "ambiguous",
        ["a.py:target:1", "b.py:target:2"],
    )


def test_missing_name_is_unresolved_as_not_found(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(project, capsys, "--rounds", "1", "--symbol", "nope")
    (item,) = result["unresolved"]
    assert (item["symbol"], item["reason"], item["candidates"]) == (
        "nope",
        "not_found",
        [],
    )


def test_wrong_line_is_unresolved_with_its_own_reason(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(project, capsys, "--rounds", "1", "--symbol", "middle:99")
    (item,) = result["unresolved"]
    assert (item["reason"], item["candidates"]) == (
        "no_definition_at_line",
        ["a.py:middle:4"],
    )


def test_output_states_that_browser_frames_are_excluded(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(project, capsys, "--rounds", "1")
    assert "browser" in result["scope"]
    assert "JSON" in result["scope"]


def test_output_records_parameters(
    project: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _, result, _ = _run(
        project, capsys, "--rounds", "1", "--repeat", "2", "--depth", "3"
    )
    assert result["parameters"]["rounds"] == 1
    assert result["parameters"]["repeat"] == 2
    assert result["parameters"]["depth"] == 3


def test_output_option_writes_the_file_and_not_stdout(
    project: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "out" / "result.json"
    target.parent.mkdir()
    code = bench.main([project, "--rounds", "1", "--output", str(target)])
    assert (code, capsys.readouterr().out) == (0, "")
    assert json.loads(target.read_text(encoding="utf-8"))["index_unchanged"] is True


def test_nearest_rank_percentile() -> None:
    values = [5.0, 1.0, 4.0, 2.0, 3.0, 10.0, 9.0, 8.0, 7.0, 6.0]
    assert (bench.percentile(values, 50), bench.percentile(values, 95)) == (5.0, 10.0)


def test_percentile_of_one_sample_is_that_sample() -> None:
    assert bench.percentile([7.5], 95) == 7.5


def test_parse_symbol_splits_a_trailing_line_number() -> None:
    assert [bench.parse_symbol(s) for s in ("a", "a:12", "a:b")] == [
        ("a", None),
        ("a", 12),
        ("a:b", None),
    ]


def test_identity_without_generation_routing_has_no_generation_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "index.db"
    db.write_bytes(b"abc")
    monkeypatch.setattr(
        bench, "resolve_index_location", lambda root: IndexLocation(db, False)
    )
    identity = bench.index_identity(str(tmp_path))
    assert (identity["generation_id"], identity["size"]) == (None, 3)


def test_identity_helper_sees_an_mtime_change(project: str) -> None:
    before = bench.index_identity(project)
    path = Path(before["path"])
    os.utime(path, ns=(path.stat().st_atime_ns, before["mtime_ns"] + 1_000_000_000))
    after = bench.index_identity(project)
    assert (before == after, after["mtime_ns"] - before["mtime_ns"]) == (
        False,
        1_000_000_000,
    )


def test_changed_index_exits_3_and_flags_it(
    project: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = bench.first_screen_round

    def touch_then_run(root: str, index: int) -> dict[str, Any]:
        path = Path(bench.index_identity(root)["path"])
        os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 10**9))
        return original(root, index)

    monkeypatch.setattr(bench, "first_screen_round", touch_then_run)
    code, result, _ = _run(project, capsys, "--rounds", "1")
    assert (code, result["index_unchanged"]) == (3, False)


def test_build_counter_counts_a_real_full_build(project: str) -> None:
    with bench.count_builds() as counter:
        KnowledgeGraphBuilder(project).build()
    assert counter.count == 1


def test_build_counter_restores_the_class_attribute() -> None:
    original = KnowledgeGraphBuilder.__dict__["build"]
    with bench.count_builds():
        pass
    assert KnowledgeGraphBuilder.__dict__["build"] is original
