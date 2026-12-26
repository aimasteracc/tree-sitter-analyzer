"""Elasticsearch 导航基准的答案冻结（#2081、#1993）。

verify() 只核对标注文件里的分派候选和个别直接调用方；CLI、MCP 与冷查询互相一致，
也挡不住三者给出同一个错误答案。冻结把每个方法的答案证据去掉非语义字段后，
与人工审过的冻结文件逐项比较，并点名增加和减少的条目。
"""

from __future__ import annotations

import json
from typing import Any

from scripts.benchmark_elasticsearch_navigation import (
    NON_SEMANTIC_FIELDS,
    ORDERED_FIELDS,
    _evidence,
    answer_record,
    build_parser,
    diff_projection,
    projection,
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
