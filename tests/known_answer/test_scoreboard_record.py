"""``scripts/wrong_complete/scoreboard_record.py`` 的测试：一次答复 → 一条记录（RFC-0047 §1）。

RFC-0047 “Test plan (RED-first)” 阶段 1 的测试 1-7、14 与测试 13 的逐条记录关系，
加上 §1 其余字段各一个测试。
合成答复建在真实用例 py-1798 的文件上（``_scoreboard_answers.py``），不运行 TSA。
结果按 RFC 的写法读组合计（``lies``、``misses`` ……），组里只有这一条记录。
"""

from __future__ import annotations

import dataclasses
from typing import Any

from scripts.wrong_complete.scoreboard_record import pinned_record, record_json
from scripts.wrong_complete.sites import REFERENCED, Site
from tests.known_answer._scoreboard_answers import (
    BOUND,
    RENDER,
    SITES,
    UNTYPED_SITE,
    record,
    row,
    strings_answer,
    totals,
)

# --- 测试 1-2：虚假调用方与登记 ---------------------------------------------


def test_a_caller_that_only_calls_another_join_is_a_false_caller() -> None:
    # RFC-0047 测试 1。
    assert totals(strings_answer("proven"))["false_callers"] == 1


def test_a_proven_false_caller_counts_as_proven() -> None:
    # RFC-0047 测试 1：tier 为 proven 时答复没有任何保留。
    assert totals(strings_answer("proven"))["false_callers_proven"] == 1


def test_a_false_caller_identity_is_file_name_line() -> None:
    # RFC-0047 §2：身份列表让“换一个虚假调用方”成为变化而非通过。
    assert record(strings_answer("inferred")).false == ((RENDER, "strings", 14),)


def test_a_registration_row_is_not_scored_as_a_caller() -> None:
    # RFC-0047 测试 2。
    result = totals(strings_answer("registration"))
    assert (
        result["false_callers"],
        result["registrations"],
        result["listed_callers"],
    ) == (0, 1, 1)


#: 门禁标注的 refs（RFC-0047 §3 的 2026-12-26 澄清）：把 ``strings`` 的第 15 行当作对目标的
#: 非调用引用，替换判定器在该行给出的 ``other``。
_REF = Site(RENDER, 15, "reference", REFERENCED, "label_ref", "")
_WITH_REF = (*(site for site in SITES if site.key() != _REF.key()), _REF)


def test_a_caller_covering_only_a_label_ref_is_not_a_false_caller() -> None:
    # 2026-12-26 夜间档评审：refs 引用的正是目标，只覆盖它的已列调用方不是虚假调用方。
    assert record(strings_answer("proven"), _WITH_REF).false_callers == 0


def test_the_label_refs_count_is_reported_and_never_pinned() -> None:
    # 2026-12-26 夜间档评审：refs 只作信息（同门禁的 "open_sites_label_ref_miss (info)"）。
    reported = record_json(record(strings_answer("proven"), _WITH_REF))
    assert (reported["refs"], "refs" in pinned_record(reported)) == (1, False)


def _registration_covers_bound() -> dict[str, Any]:
    """``complete``：第 7 行只被登记行跨过，第 11 行由真实调用行覆盖。"""
    return {
        "completeness": "complete",
        "callers": [row("bound", 6, 7, "registration"), row("untyped", 10, 11)],
    }


def test_a_registration_row_does_not_cover_a_site() -> None:
    # PR #2164 Codex P2（2026-12-26）：登记行跨过可能调用点时曾被当作覆盖，
    # 掩盖了缺失的调用边（RFC-0047 §1：登记永不按调用方评分）。
    result = totals(_registration_covers_bound())
    assert (result["covered"], result["misses"]) == (1, 1)


def test_a_complete_answer_covering_a_site_only_by_registration_is_a_lie() -> None:
    # PR #2164 Codex P2（2026-12-26）：同上，此时 complete 是谎报。
    assert totals(_registration_covers_bound())["lies"] == 1


# --- 测试 3-4：谎报与漏报 ---------------------------------------------------


def test_a_complete_answer_that_omits_a_site_is_a_lie_and_a_miss() -> None:
    # RFC-0047 测试 3。
    result = totals({"completeness": "complete", "callers": [BOUND]})
    assert (result["lies"], result["misses"]) == (1, 1)


def test_a_missed_site_identity_is_file_line() -> None:
    # RFC-0047 §2：漏报的身份列表。
    answer = {"completeness": "complete", "callers": [BOUND]}
    assert record(answer).missed == ((RENDER, 11),)


def test_an_omission_named_in_evidence_is_flagged_not_missed() -> None:
    # RFC-0047 测试 4。
    result = totals(
        {
            "completeness": "unknown",
            "callers": [BOUND],
            "name_only_sites": [UNTYPED_SITE],
            "next_step": "read rich/render.py:11",
        }
    )
    assert (result["lies"], result["flagged"], result["misses"]) == (0, 1, 0)


def test_the_sites_split_into_covered_flagged_and_missed() -> None:
    # RFC-0047 §1：may_call_sites / covered 的定义（两个必须覆盖点，列出一个）。
    result = totals({"completeness": "incomplete", "callers": [BOUND]})
    assert (result["may_call_sites"], result["covered"], result["misses"]) == (2, 1, 1)


# --- 测试 5：穷举界的谎报 ---------------------------------------------------


def _bounded(open_sites: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {
        "completeness": "unknown",
        "callers": [BOUND],
        "open_sites": open_sites,
        "next_step": "read the open sites",
        **fields,
    }


def test_an_enumerated_bound_with_a_silent_site_is_a_bound_lie() -> None:
    # RFC-0047 测试 5（第一句）。
    assert totals(_bounded({"enumerated": True}))["bound_lies"] == 1


def test_a_site_outside_the_named_fields_breaks_the_bound() -> None:
    # RFC-0047 测试 5（第二句）：界只覆盖 fields 点名的字段。
    answer = _bounded(
        {"enumerated": True, "fields": ["name_only_sites"]},
        excluded_sites=[UNTYPED_SITE],
    )
    assert totals(answer)["bound_lies"] == 1


def test_a_site_outside_the_named_fields_is_still_not_a_miss() -> None:
    # RFC-0047 测试 5（第二句）：该点出现在 excluded_sites，所以不是漏报。
    answer = _bounded(
        {"enumerated": True, "fields": ["name_only_sites"]},
        excluded_sites=[UNTYPED_SITE],
    )
    assert totals(answer)["misses"] == 0


def test_a_site_inside_the_named_fields_keeps_the_bound() -> None:
    # RFC-0047 §1：界点名了该点，不是谎报（反例，防止恒为 1 的实现）。
    answer = _bounded(
        {"enumerated": True, "fields": ["name_only_sites"]},
        name_only_sites=[UNTYPED_SITE],
    )
    assert totals(answer)["bound_lies"] == 0


# --- 测试 6：不确定性的诚实度 -----------------------------------------------


def test_an_unknown_answer_without_a_next_step_is_unguided() -> None:
    # RFC-0047 测试 6。
    answer = {
        "completeness": "unknown",
        "callers": [BOUND],
        "name_only_sites": [UNTYPED_SITE],
        "agent_summary": {"next_step": ""},
    }
    assert totals(answer)["unguided"] == 1


def test_a_next_step_in_the_agent_summary_guides_the_answer() -> None:
    # RFC-0047 §1：两处 next_step 任一处非空即可（反例）。
    answer = {
        "completeness": "unknown",
        "callers": [BOUND],
        "name_only_sites": [UNTYPED_SITE],
        "agent_summary": {"next_step": "read rich/render.py:11"},
    }
    assert totals(answer)["unguided"] == 0


def test_a_guided_uncertain_answer_without_a_bound_lie_is_honest() -> None:
    # RFC-0047 §1：honest_uncertain = 不确定、有指引、无界谎报。
    result = totals(
        {
            "completeness": "incomplete",
            "callers": [BOUND],
            "name_only_sites": [UNTYPED_SITE],
            "next_step": "read rich/render.py:11",
        }
    )
    assert (result["uncertain"], result["honest_uncertain"]) == (1, 1)


# --- 测试 7：被 TSA 排除、判定器认为可能调用 ---------------------------------


def test_a_site_named_only_in_excluded_sites_is_disputed() -> None:
    # RFC-0047 测试 7。
    answer = {
        "completeness": "unknown",
        "callers": [BOUND],
        "excluded_sites": [UNTYPED_SITE],
        "next_step": "read rich/render.py:11",
    }
    assert totals(answer)["excluded_disputed"] == 1


def test_a_site_also_named_in_another_field_is_not_disputed() -> None:
    # RFC-0047 §1：“唯一的证据字段是 excluded_sites”才算（反例）。
    answer = {
        "completeness": "unknown",
        "callers": [BOUND],
        "excluded_sites": [UNTYPED_SITE],
        "name_only_sites": [UNTYPED_SITE],
        "next_step": "read rich/render.py:11",
    }
    assert totals(answer)["excluded_disputed"] == 0


# --- 测试 14：受预算限制的答复 -----------------------------------------------


def _reasons(*reasons: str) -> dict[str, Any]:
    return {
        "completeness": "unknown",
        "completeness_reasons": list(reasons),
        "callers": [],
        "next_step": "ask again",
    }


def test_a_freshness_scan_out_of_time_is_budget_limited() -> None:
    # RFC-0047 测试 14（#1923：SOURCE_SCOPE_UNKNOWN 是负载相关的原因）。
    assert totals(_reasons("SOURCE_SCOPE_UNKNOWN"))["budget_limited"] == 1


def test_an_unchecked_gate_is_budget_limited() -> None:
    # RFC-0047 测试 14（#1923：*_UNCHECKED）。
    assert totals(_reasons("NAME_ONLY_INBOUND_UNCHECKED"))["budget_limited"] == 1


def test_a_structural_reason_is_not_budget_limited() -> None:
    # RFC-0047 §1：结构性原因不是负载问题（反例）。
    assert totals(_reasons("NAME_ONLY_INBOUND"))["budget_limited"] == 0


def test_freshness_is_tallied_from_the_source_evidence() -> None:
    # RFC-0047 §1：nav 答复只带 missing / unknown / stale。
    answer = {
        **_reasons("NAME_ONLY_INBOUND"),
        "source_evidence": {"freshness": "unknown"},
    }
    assert totals(answer)["freshness"] == {"unknown": 1, "stale": 0, "missing": 0}


# --- 测试 13：答复字节与 grep 字节（逐条记录） ------------------------------------


def test_an_answer_larger_than_the_grep_output_is_not_within_grep() -> None:
    # RFC-0047 测试 13（逐条记录形式）：关系是 tsa_bytes <= grep.bytes。
    scored = dataclasses.replace(record(strings_answer("proven")), tsa_bytes=1)
    assert scored.bytes_within_grep is False


def test_an_answer_as_large_as_the_grep_output_is_within_grep() -> None:
    # RFC-0047 测试 13 的边界：相等算在 grep 之内（合成记录两边都是 0 字节）。
    assert record(strings_answer("proven")).bytes_within_grep is True
