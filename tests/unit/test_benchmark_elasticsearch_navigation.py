"""Elasticsearch 导航基准的答案冻结与分项计算（#2081、#1993）。

分项把一次探针运行的原始时刻拆成规格“分项口径（#2081）”里的各段。

verify() 只核对标注文件里的分派候选和个别直接调用方；CLI、MCP 与冷查询互相一致，
也挡不住三者给出同一个错误答案。冻结把每个方法的答案证据去掉非语义字段后，
与人工审过的冻结文件逐项比较，并点名增加和减少的条目。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from scripts import benchmark_elasticsearch_navigation as bench
from scripts.benchmark_elasticsearch_navigation import (
    NON_SEMANTIC_FIELDS,
    ORDERED_FIELDS,
    _evidence,
    answer_record,
    build_parser,
    cold_phases,
    cold_record,
    diff_projection,
    projection,
    resident_phases,
)
from scripts.verify_elasticsearch_dispatch import (
    ALIASES,
    CLUSTER,
    EXPECTED,
    SERVICE,
    verify,
)

SHARD_CALLER = "IndicesClusterStateService.createShardWhenLockAvailable"
START = {"name": "start", "file": SERVICE, "line": 400, "call_site_line": 410}
BUILD = {"name": "build", "file": ALIASES, "line": 50, "confidence_tier": "inferred"}
# 标注范围以外（不在 IndicesClusterStateService.java）的假调用方。
FAKE_CALLER = {
    "name": "fakeCaller",
    "file": ALIASES,
    "line": 300,
    "call_site_line": 310,
    "confidence_tier": "proven",
}


def _dispatch(file: str, line: int) -> dict[str, Any]:
    """callers 工具 java_dispatch_sites 的条目形状（callers_java_dispatch.py）。"""
    return {
        "file": file,
        "line": line,
        "caller": SHARD_CALLER,
        "static_target": "AllocatedIndices.createShard",
        "declaration_file": CLUSTER,
        "declaration_line": 1475,
        "receiver_type": "AllocatedIndices",
        "type_source": "field",
    }


def _answer(**overrides: Any) -> dict[str, Any]:
    """能通过 verify('createShard', ...) 的合成 callers 答案；条目故意不按顺序排列。"""
    answer: dict[str, Any] = {
        "success": True,
        "verdict": "INFO",
        "next_step": "Review java_dispatch_sites for possible runtime targets.",
        "answer_etag": "sha256:etag",
        "caller_count": 2,
        "callers": [
            {**START, "confidence_tier": "proven", "body": "void start() {}"},
            dict(BUILD),
        ],
        "completeness": "unknown",
        "completeness_reasons": ["UNRESOLVED_IN_DECLARING_FILE", "NAME_ONLY_INBOUND"],
        "java_dispatch_sites": [_dispatch(CLUSTER, 900)],
        "java_dispatch_sites_total": 1,
        "java_dispatch_sites_truncated": False,
        "name_only_sites": [
            {"file": CLUSTER, "line": 900, "caller": SHARD_CALLER},
            {"file": ALIASES, "line": 75, "caller": "MetadataIndexAliasesService.x"},
        ],
        "name_only_sites_total": 23,
        "unresolved_sites": [
            {"file": SERVICE, "line": 1500, "mechanism": "expression"},
            {"file": SERVICE, "line": 1200, "mechanism": "bare_name"},
        ],
        "unresolved_sites_total": 2,
    }
    return {**answer, **overrides}


def _projected(**overrides: Any) -> dict[str, Any]:
    return projection(_evidence(_answer(**overrides)))


PROJECTION = {
    "caller_count": 2,
    "callers": [
        {**START, "confidence_tier": "proven"},
        BUILD,
    ],
    "completeness": "unknown",
    "completeness_reasons": ["NAME_ONLY_INBOUND", "UNRESOLVED_IN_DECLARING_FILE"],
    "java_dispatch_sites": [_dispatch(CLUSTER, 900)],
    "java_dispatch_sites_truncated": False,
    "name_only_sites": [
        {"caller": "MetadataIndexAliasesService.x", "file": ALIASES, "line": 75},
        {"caller": SHARD_CALLER, "file": CLUSTER, "line": 900},
    ],
    "name_only_sites_total": 23,
    "stale": None,
    "unresolved_sites": [
        {"file": SERVICE, "line": 1200, "mechanism": "bare_name"},
        {"file": SERVICE, "line": 1500, "mechanism": "expression"},
    ],
    "unresolved_sites_total": 2,
}


def _injected_copies() -> tuple[dict[str, Any], dict[str, Any]]:
    """#2081 反例：CLI 与 MCP 两份答案带同一个标注范围外的假调用方。

    CLI 的答案经 JSON 文本读回，与基准中 ``_cli`` 的读取方式相同。
    """
    injected = {"caller_count": 3, "callers": [*_answer()["callers"], FAKE_CALLER]}
    cli = json.loads(json.dumps(_answer(**injected)))
    mcp = _answer(**injected)
    return cli, mcp


def test_non_semantic_fields_are_exactly_the_fingerprint_and_inlined_bodies() -> None:
    assert NON_SEMANTIC_FIELDS == frozenset({"answer_etag", "body"})


def test_ordered_fields_are_exactly_the_ranked_callers() -> None:
    assert ORDERED_FIELDS == frozenset({"callers"})


def test_projection_drops_only_the_non_semantic_fields_and_sorts_site_lists() -> None:
    assert _projected() == PROJECTION


def test_projection_keeps_the_caller_ranking_order() -> None:
    # PR #2167 负责人评审：callers 的先后是排名，排序会让排名变化躲过冻结。
    assert _projected()["callers"] == [{**START, "confidence_tier": "proven"}, BUILD]


def test_projection_keeps_null_for_an_unreadable_unresolved_scope() -> None:
    # None 表示声明文件读不到，不能改写成“没有未决调用点”的空列表。
    result = _projected(unresolved_sites=None, unresolved_sites_total=None)
    assert result["unresolved_sites"] is None


def test_projection_keeps_repeated_sites() -> None:
    site = {"file": SERVICE, "line": 7, "mechanism": "expression"}
    assert _projected(unresolved_sites=[site, site])["unresolved_sites"] == [
        site,
        site,
    ]


def test_answer_record_keeps_the_raw_evidence_for_review() -> None:
    reference = {name: _evidence(_answer()) for name in EXPECTED}
    assert answer_record(reference)["evidence"] == reference


def test_answer_record_compares_the_projection() -> None:
    reference = {name: _evidence(_answer()) for name in EXPECTED}
    assert answer_record(reference)["answers"] == dict.fromkeys(EXPECTED, PROJECTION)


def test_identical_projections_have_no_differences() -> None:
    assert (
        diff_projection({"createShard": PROJECTION}, {"createShard": PROJECTION}) == []
    )


def test_a_projection_read_back_from_json_has_no_differences() -> None:
    # 冻结文件是 JSON，读回后必须与新投影逐项相等。
    observed = {"createShard": _projected()}
    assert diff_projection(json.loads(json.dumps(observed)), observed) == []


def test_a_change_in_a_non_semantic_field_is_not_a_difference() -> None:
    callers = [{**START, "confidence_tier": "proven", "body": "changed"}, BUILD]
    observed = _projected(answer_etag="sha256:other", callers=callers)
    assert diff_projection({"createShard": PROJECTION}, {"createShard": observed}) == []


def test_swapped_callers_fail_the_freeze_at_the_first_position() -> None:
    # PR #2167 负责人评审：只对调 start 与 build，冷查询、CLI、MCP 一起变也必须失败。
    swapped = [dict(BUILD), {**START, "confidence_tier": "proven", "body": "x"}]
    observed = _projected(callers=swapped)
    assert diff_projection({"createShard": PROJECTION}, {"createShard": observed}) == [
        "createShard.callers order differs at index 0: "
        f'{{"call_site_line": 410, "confidence_tier": "proven", "file": "{SERVICE}", '
        '"line": 400, "name": "start"} -> '
        f'{{"confidence_tier": "inferred", "file": "{ALIASES}", "line": 50, '
        '"name": "build"}'
    ]


def test_a_removed_name_only_site_is_named() -> None:
    sites = [{"file": CLUSTER, "line": 900, "caller": SHARD_CALLER}]
    observed = _projected(name_only_sites=sites)
    assert diff_projection({"createShard": PROJECTION}, {"createShard": observed}) == [
        "createShard.name_only_sites removed: "
        f'{{"caller": "MetadataIndexAliasesService.x", "file": "{ALIASES}", "line": 75}}'
    ]


def test_a_changed_scalar_reports_both_values() -> None:
    observed = _projected(completeness="complete")
    assert diff_projection({"createShard": PROJECTION}, {"createShard": observed}) == [
        'createShard.completeness: "unknown" -> "complete"'
    ]


def test_an_extra_copy_of_a_repeated_site_is_named() -> None:
    extra = {"file": SERVICE, "line": 1200, "mechanism": "bare_name"}
    observed = _projected(unresolved_sites=[*_answer()["unresolved_sites"], extra])
    assert diff_projection({"createShard": PROJECTION}, {"createShard": observed}) == [
        "createShard.unresolved_sites added: "
        f'{{"file": "{SERVICE}", "line": 1200, "mechanism": "bare_name"}}'
    ]


def test_an_unreadable_scope_becoming_readable_reports_both_values() -> None:
    frozen = _projected(unresolved_sites=None)
    assert diff_projection({"createShard": frozen}, {"createShard": PROJECTION}) == [
        "createShard.unresolved_sites: null -> "
        f'[{{"file": "{SERVICE}", "line": 1200, "mechanism": "bare_name"}}, '
        f'{{"file": "{SERVICE}", "line": 1500, "mechanism": "expression"}}]'
    ]


def test_a_different_method_set_names_the_missing_and_extra_methods() -> None:
    assert diff_projection(
        {"createShard": PROJECTION, "removeIndex": PROJECTION},
        {"createShard": PROJECTION, "createIndex": PROJECTION},
    ) == ["removeIndex answer removed", "createIndex answer added"]


def test_injected_fake_caller_still_passes_verify() -> None:
    # #2081：verify() 只核对标注范围，单靠它放过范围外的假调用方。
    assert [verify("createShard", answer) for answer in _injected_copies()] == [
        None,
        None,
    ]


def test_injected_fake_caller_keeps_cli_and_mcp_in_agreement() -> None:
    # #2081：两份答案带同一个错误时，基准原有的 CLI 与 MCP 一致性检查也放过它。
    cli, mcp = _injected_copies()
    assert _evidence(cli) == _evidence(mcp)


def test_injected_fake_caller_fails_the_freeze_and_is_named() -> None:
    cli, _ = _injected_copies()
    observed = {"createShard": projection(_evidence(cli))}
    assert diff_projection({"createShard": PROJECTION}, observed) == [
        "createShard.caller_count: 2 -> 3",
        "createShard.callers added: "
        f'{{"call_site_line": 310, "confidence_tier": "proven", "file": "{ALIASES}", '
        '"line": 300, "name": "fakeCaller"}',
    ]


def test_a_candidate_outside_the_labelled_file_passes_verify_but_not_the_freeze() -> (
    None
):
    # #2081：verify() 只核对 IndicesClusterStateService.java 里的候选，
    # 别处多出的假候选能通过 verify()，冻结必须点名它。
    fake = _answer(
        java_dispatch_sites=[_dispatch(CLUSTER, 900), _dispatch(ALIASES, 60)]
    )
    assert verify("createShard", fake) is None
    observed = {"createShard": projection(_evidence(fake))}
    assert diff_projection({"createShard": PROJECTION}, observed) == [
        "createShard.java_dispatch_sites added: "
        f'{{"caller": "{SHARD_CALLER}", "declaration_file": "{CLUSTER}", '
        f'"declaration_line": 1475, "file": "{ALIASES}", "line": 60, '
        '"receiver_type": "AllocatedIndices", '
        '"static_target": "AllocatedIndices.createShard", "type_source": "field"}'
    ]


def test_command_line_has_no_option_that_writes_the_frozen_file() -> None:
    # #1993：基线只由人工审阅后提交，复测不能改写冻结文件。
    options = {
        flag for action in build_parser()._actions for flag in action.option_strings
    }
    assert options == {"-h", "--help", "--samples", "--frozen"}


MS = 1_000_000  # 1 ms 的纳秒数


def _probe(
    events: dict[str, tuple[int, int]],
    *,
    started: int,
    finished: int,
    exited: int,
    read: tuple[int | None, int | None] = (1000, 9192),
) -> dict[str, Any]:
    """一次探针运行的原始记录（#2081）：父进程在 0 ns 启动子进程，时刻单位为 ms。"""
    return {
        "spawned_ns": 0,
        "started_ns": started * MS,
        "finished_ns": finished * MS,
        "exited_ns": exited * MS,
        "events": [
            {
                "name": name,
                "start_ns": start * MS,
                "end_ns": end * MS,
                "read_bytes_start": read[0],
                "read_bytes_end": read[1],
            }
            for name, (start, end) in events.items()
        ],
    }


def _cold(execute_end: int, read: tuple[int | None, int | None] = (1000, 9192)) -> Any:
    """冷查询：execute 250 ms 开始，索引打开 300–450 ms，output_json 1300–1312.5 ms。"""
    record = _probe(
        {"execute": (250, execute_end), "index_open": (300, 450)},
        started=40,
        finished=1320,
        exited=1400,
        read=read,
    )
    record["events"].append(
        {
            "name": "output_json",
            "start_ns": 1300 * MS,
            "end_ns": 1312 * MS + MS // 2,
            "read_bytes_start": read[0],
            "read_bytes_end": read[1],
        }
    )
    return record


def test_cold_phases_split_a_probe_run_into_the_spec_phases() -> None:
    # #2081：口径见 docs/specs/navigation-latency.md 的“分项口径（#2081）”。
    assert cold_phases(_cold(1250)) == {
        "interpreter": 40.0,
        "client": 210.0,
        "index_open": 150.0,
        "query": 850.0,
        "serialize": 12.5,
        "other": 137.5,
        "total": 1400.0,
    }


# #2180 评审：这是请求逐出后与复跑的 execute 耗时差，不等于首次物理读盘耗时。
GAP = "evicted_minus_rerun_execute_ms"


def test_execute_gap_is_the_evicted_minus_the_rerun_execute_time() -> None:
    assert cold_record(_cold(1250), _cold(650))[GAP] == 600.0


def test_execute_gap_keeps_its_sign_when_the_rerun_is_slower() -> None:
    assert cold_record(_cold(650), _cold(1250))[GAP] == -600.0


def test_execute_gap_is_kept_when_execute_read_no_bytes() -> None:
    evicted = _cold(1250, read=(1000, 1000))
    assert cold_record(evicted, _cold(650))[GAP] == 600.0


def test_execute_gap_is_kept_without_the_storage_counter() -> None:
    evicted = _cold(1250, read=(None, None))
    assert cold_record(evicted, _cold(650))[GAP] == 600.0


def test_cold_record_names_no_first_read_field() -> None:
    record = cold_record(_cold(1250), _cold(650))
    assert set(record) == {"evicted_ms", "warm_ms", GAP, "evicted_read_bytes"}


def test_cold_record_reports_the_bytes_read_during_execute() -> None:
    assert cold_record(_cold(1250), _cold(650))["evicted_read_bytes"] == 8192


def test_cold_record_reports_zero_bytes_when_execute_read_nothing() -> None:
    evicted = _cold(1250, read=(1000, 1000))
    assert cold_record(evicted, _cold(650))["evicted_read_bytes"] == 0


def test_cold_record_reports_no_bytes_without_the_storage_counter() -> None:
    evicted = _cold(1250, read=(None, None))
    assert cold_record(evicted, _cold(650))["evicted_read_bytes"] is None


def test_resident_phases_split_ipc_from_the_host_timings() -> None:
    record = _probe({"resident_query": (90, 250)}, started=30, finished=262, exited=300)
    record["finished_ns"] += MS // 2
    host = {"execute_ns": 120 * MS, "tool_ns": 100 * MS}
    assert resident_phases(record, host) == {
        "interpreter": 30.0,
        "client": 60.0,
        "ipc": 40.0,
        "server_query": 100.0,
        "server_serialize": 20.0,
        "output": 12.5,
        "other": 37.5,
        "total": 300.0,
    }


def _ruled_out_cold() -> Any:
    """认证读取被排除的冷查询（#2180 Codex P2）：有排除标记，没有 index_open。"""
    record = _cold(1250)
    opened = next(e for e in record["events"] if e["name"] == "index_open")
    opened["name"] = "certification_ruled_out"
    return record


def test_cold_phases_mark_a_ruled_out_index_open_as_skipped() -> None:
    # 不调用 certified_index_read 是合法路径：本轮照常报告，查询即 execute 全程。
    assert cold_phases(_ruled_out_cold()) == {
        "interpreter": 40.0,
        "client": 210.0,
        "index_open": None,
        "query": 1000.0,
        "serialize": 12.5,
        "other": 137.5,
        "total": 1400.0,
    }


def test_a_ruled_out_mark_does_not_excuse_a_duplicated_index_open() -> None:
    record = _cold(1250)
    opened = next(e for e in record["events"] if e["name"] == "index_open")
    record["events"] += [dict(opened, name="certification_ruled_out"), dict(opened)]
    with pytest.raises(ValueError, match="index_open 应恰有 1 个，实际 2 个"):
        cold_phases(record)


def test_a_missing_probe_event_is_named() -> None:
    # #2180：没有认证排除标记时，缺 index_open 仍算插桩缺失。
    record = _cold(1250)
    record["events"] = [e for e in record["events"] if e["name"] != "index_open"]
    with pytest.raises(ValueError, match="index_open 应恰有 1 个，实际 0 个"):
        cold_phases(record)


def test_a_duplicated_probe_event_is_named() -> None:
    record = _cold(1250)
    record["events"].append(dict(record["events"][0]))
    with pytest.raises(ValueError, match="execute 应恰有 1 个，实际 2 个"):
        cold_phases(record)


def test_cold_observation_brackets_the_same_cli_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2081 正式耗时和页计数取自同一次子进程运行。"""

    events = []
    db = tmp_path / "index.db"
    monkeypatch.setattr(bench, "_evict", lambda path: events.append(("evict", path)))

    def pages(path):
        events.append(("pages", path))
        return 0 if len(events) == 2 else 8

    monkeypatch.setattr(bench, "resident_pages", pages)
    reads = iter((1000, 41000))
    monkeypatch.setattr(bench, "read_bytes", lambda: next(reads))

    def cli(root, name, *, cold):
        events.append((root, name, cold))
        return 571.3, _answer()

    monkeypatch.setattr(bench, "_cli", cli)
    assert bench._cold_cli(tmp_path, db, "createShard") == (
        571.3,
        _answer(),
        {"pages_before": 0, "pages_after": 8, "read_bytes": 40000},
    )
    assert events == [
        ("evict", db),
        ("pages", db),
        (tmp_path, "createShard", True),
        ("pages", db),
    ]


@pytest.mark.parametrize("before,after", [(None, 10), (5, None), (123, 122)])
def test_unavailable_io_is_never_reported_as_zero(
    before: int | None,
    after: int | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(bench, "_evict", lambda path: None)
    monkeypatch.setattr(bench, "_cli", lambda *args, **kwargs: (100, _answer()))
    monkeypatch.setattr(bench, "resident_pages", lambda path: None)
    reads = iter((before, after))
    monkeypatch.setattr(bench, "read_bytes", lambda: next(reads))
    assert bench._cold_cli(tmp_path, tmp_path / "db", "createShard")[2] == {
        "pages_before": None,
        "pages_after": None,
        "read_bytes": None,
    }


def test_unavailable_mincore_is_not_zero(tmp_path: Path) -> None:
    assert bench.resident_pages(tmp_path / "missing") is None


@pytest.mark.parametrize("status, expected", [(0, 2), (-1, None)])
def test_mincore_counts_only_low_bits_including_partial_pages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int, expected: int | None
) -> None:
    """#2081 高位保留，最后一页不足整页也必须计入。"""
    import mmap
    from unittest.mock import Mock

    def lookup(address, length, vector):
        assert length == mmap.PAGESIZE * 2 + 1
        vector[:] = [0x81, 0x80, 0x01]
        return status

    db = tmp_path / "db"
    db.write_bytes(bytes(mmap.PAGESIZE * 2 + 1))
    monkeypatch.setattr(bench.sys, "platform", "linux")
    monkeypatch.setattr(
        bench.ctypes,
        "CDLL",
        lambda _lib: SimpleNamespace(mincore=Mock(side_effect=lookup)),
    )
    assert bench.resident_pages(db) == expected


# 真实建库并启动独立的 MCP 子进程，保留完整握手、预热和清理。
@pytest.mark.slow_ok
@pytest.mark.asyncio
async def test_real_mcp_stdio_matches_direct_answer(tmp_path: Path) -> None:
    """#2081 对小型真实 Java 索引走 SDK、子进程和标准流。"""
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    (tmp_path / "IndicesService.java").write_text(
        "class IndicesService { void createShard() {} void createIndex() {} "
        "void removeIndex() {} void use() { createShard(); } }",
        encoding="utf-8",
    )
    built = await CodeGraphFullIndexTool(str(tmp_path)).execute({"mode": "full"})
    assert built["success"] is True
    tool = bench.CodeGraphCallersTool(str(tmp_path))
    reference = {
        name: _evidence(
            await tool.execute(
                {"function_name": f"IndicesService.{name}", "output_format": "json"}
            )
        )
        for name in EXPECTED
    }
    assert reference["createShard"]["caller_count"] == 1
    result = await bench._stdio_samples(tmp_path, 2, reference)
    assert len(result["samples_ms"]) == 2
    assert result["p95_ms"] == max(result["samples_ms"])


@pytest.mark.asyncio
async def test_stdio_rejects_a_changed_sample_even_after_warmup() -> None:
    def response(payload):
        return SimpleNamespace(
            isError=False,
            content=[SimpleNamespace(type="text", text=json.dumps(payload))],
        )

    session = SimpleNamespace(
        call_tool=AsyncMock(
            side_effect=[response(_answer()), response(_answer(callers=[FAKE_CALLER]))]
        )
    )
    with pytest.raises(ValueError, match="createShard.*证据"):
        await bench._stdio_series(session, 1, {"createShard": _evidence(_answer())})
    assert session.call_tool.call_count == 2


@pytest.mark.parametrize("error,bad", [(True, False), (False, True)])
@pytest.mark.asyncio
async def test_stdio_rejects_protocol_and_application_errors(error, bad) -> None:
    payload = _answer(success=not bad)
    result = SimpleNamespace(
        isError=error, content=[SimpleNamespace(type="text", text=json.dumps(payload))]
    )
    session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
    with pytest.raises(ValueError, match="createShard.*错误"):
        await bench._stdio_series(session, 1, {"createShard": _evidence(_answer())})
