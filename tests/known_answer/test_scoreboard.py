"""``scripts/wrong_complete/scoreboard.py`` 的测试（RFC-0047 阶段 1，PR 档）。

编号对应 RFC-0047 “Test plan (RED-first)”。单条记录的评分（测试 1-7、14，以及测试 13
的逐条关系）在 ``test_scoreboard_record.py``，grep 成本（测试 11）在
``test_grep_cost.py``，按 CLAUDE.md T-1 各以所测的新模块命名（单文件 500 行上限）。

测试 8-10、13 的 compare 消息与预算再问用合成答复，不运行 TSA；测试 12 用已知答案
语料的真实观测（``conftest.py`` 的会话级缓存：同一 worker 内每个用例只索引一次，与
已知答案断言共用），逐用例比较时也比较每条记录的字节关系（测试 13）。
"""

from __future__ import annotations

import dataclasses
import functools
import json
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from scripts.wrong_complete import scoreboard as sb
from scripts.wrong_complete.tsa_driver import callers_arguments
from tests.known_answer import _scoreboard_pr as pr
from tests.known_answer._cases import Case
from tests.known_answer._runner import Observation
from tests.known_answer._scoreboard_answers import (
    BOUND,
    JOIN,
    RENDER,
    SITES,
    group,
    record,
    strings_answer,
)

# --- 测试 8：结构恒等式 -------------------------------------------------------


def test_compare_reports_a_record_whose_sites_do_not_add_up() -> None:
    # RFC-0047 测试 8：covered + flagged + misses == may_call_sites（评分器缺陷）。
    scored = record({"completeness": "incomplete", "callers": [BOUND]})
    board = sb.Board(tier="pr", groups=(group(scored),))
    broken = sb.Board(
        tier="pr", groups=(group(dataclasses.replace(scored, covered=2)),)
    )
    assert sb.compare(broken, sb.pin(board)) == [
        f"known_answer/python {JOIN.case_id}/bare: covered 2 + flagged 0 + misses 1"
        " != may_call_sites 2 (scorer defect)",
        "known_answer/python covered changed 1→2: re-pin with a one-line reason",
        f"known_answer/python {JOIN.case_id}/bare covered: pinned 1, got 2",
    ]


# --- 测试 9：无真值的组 -------------------------------------------------------

_UNMEASURED = sb.Group(
    repo="c-redis",
    language="c",
    status=sb.UNMEASURED,
    truth_kind=None,
    truth_source=None,
)


def test_an_unmeasured_group_is_null_in_json() -> None:
    # RFC-0047 测试 9：未测量写 null，绝不写 0（multilang_eval report.py:32 的约定）。
    unmeasured = sb.group_json(_UNMEASURED)
    assert [unmeasured[key] for key in sb.COUNT_KEYS] == [None] * len(sb.COUNT_KEYS)


def test_an_unmeasured_group_renders_unmeasured_in_markdown() -> None:
    # RFC-0047 测试 9。
    table = sb.render_markdown(sb.Board(tier="release", groups=(_UNMEASURED,)))
    assert table.splitlines()[2] == "| c-redis | c | unmeasured |" + (
        " unmeasured |" * 12
    )


# --- 测试 10：compare() -----------------------------------------------------


def _missing_board() -> sb.Board:
    scored = record({"completeness": "incomplete", "callers": [BOUND]})
    return sb.Board(tier="pr", groups=(group(scored),))


def _with(baseline: Mapping[str, Any], **changes: Any) -> dict[str, Any]:
    changed = {**baseline["groups"][0], **changes}
    return {**baseline, "groups": [changed]}


def test_compare_passes_an_unchanged_board() -> None:
    # RFC-0047 §4：空列表即通过。
    board = _missing_board()
    assert sb.compare(board, sb.pin(board)) == []


def test_compare_asks_to_re_pin_an_improvement() -> None:
    # RFC-0047 测试 10。
    board = _missing_board()
    assert sb.compare(board, _with(sb.pin(board), misses=2)) == [
        "known_answer/python misses improved 2→1: re-pin"
    ]


def test_compare_fails_a_regression() -> None:
    # RFC-0047 测试 10。
    board = _missing_board()
    assert sb.compare(board, _with(sb.pin(board), misses=0)) == [
        "known_answer/python misses regressed 0→1:"
        " each new identity needs an owner-approved verdict"
    ]


def _lie_board() -> sb.Board:
    scored = record({"completeness": "complete", "callers": [BOUND]})
    return sb.Board(tier="pr", groups=(group(scored),))


def test_a_lie_cannot_be_pinned() -> None:
    # RFC-0047 测试 10：lies 永不进入基线。
    with pytest.raises(ValueError, match="lies"):
        sb.pin(_lie_board())


def test_a_pinned_lie_count_is_ignored() -> None:
    # RFC-0047 测试 10：即使基线里写了 lies: 1，compare 仍报告。
    board = _lie_board()
    honest = sb.Board(
        tier="pr",
        groups=(group(dataclasses.replace(board.groups[0].records[0], lie=False)),),
    )
    assert sb.compare(board, _with(sb.pin(honest), lies=1)) == [
        "known_answer/python lies == 1: must be 0, never pinned"
    ]


def _refused(*groups: sb.Group) -> str:
    """``sb.pin`` 拒绝钉住时的消息。"""
    with pytest.raises(ValueError) as raised:
        sb.pin(sb.Board(tier="nightly", groups=groups))
    return str(raised.value)


def test_a_stale_answer_cannot_be_pinned() -> None:
    # 2026-12-26 夜间档评审：freshness.stale 必须为 0（§4），钉住它就把测量缺陷写进了基线。
    stale = record(
        {
            "completeness": "incomplete",
            "callers": [BOUND],
            "source_evidence": {"freshness": "stale"},
        }
    )
    assert _refused(group(stale)) == (
        "never pinned: known_answer/python freshness.stale == 1: must be 0"
        " (the index was built from the scored checkout: harness defect)"
    )


def test_a_record_whose_sites_do_not_add_up_cannot_be_pinned() -> None:
    # 2026-12-26 夜间档评审：结构恒等式（测试 8）不成立的记录是评分器缺陷，不进入基线。
    scored = record({"completeness": "incomplete", "callers": [BOUND]})
    assert _refused(group(dataclasses.replace(scored, covered=2))) == (
        f"never pinned: known_answer/python {JOIN.case_id}/bare: covered 2"
        " + flagged 0 + misses 1 != may_call_sites 2 (scorer defect)"
    )


def test_a_measured_group_without_records_cannot_be_pinned() -> None:
    # 2026-12-26 夜间档评审：已测量的组没有记录时计数全是 0，那不是测量（§2：应为 null）。
    assert _refused(group()) == (
        "never pinned: known_answer/python: measured group has no records:"
        " nothing was measured"
    )


# --- 独立性：评分端不导入被测对象 -----------------------------------------------


@pytest.mark.slow_ok  # 新的解释器进程
def test_the_scoring_modules_do_not_import_tree_sitter_analyzer() -> None:
    # RFC-0047 验收标准 1：判定与被测对象分离（新进程里检查传递导入）。
    probe = (
        "import sys\n"
        "import scripts.wrong_complete.grep_cost\n"
        "import scripts.wrong_complete.scoreboard\n"
        "print(sorted(m for m in sys.modules"
        " if m.split('.')[0] == 'tree_sitter_analyzer'))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "[]"


# --- parity_shape：一处定义 ---------------------------------------------------


def test_parity_shape_projects_verdict_reasons_callers_and_name_only_sites() -> None:
    # RFC-0047 三面一致性：投影从测试模块移到 scoreboard.py（只此一处定义）。
    answer = {
        **strings_answer("proven"),
        "completeness_reasons": ["NAME_ONLY_INBOUND"],
    }
    assert sb.parity_shape(answer) == (
        "incomplete",
        ("NAME_ONLY_INBOUND",),
        ((RENDER, "bound"), (RENDER, "strings")),
        ((RENDER, 11),),
    )


# --- tsa_bytes：成功信封之后的线上字节 -------------------------------------------


def test_the_answer_bytes_are_counted_after_the_success_envelope() -> None:
    # RFC-0047 §1 tsa_bytes：数 MCP 线上文本（信封之后）。同一答复信封之前是 494 字节
    # （2026-12-26 实测），所以 688 只能来自补过信封的文本。
    answer = strings_answer("proven")
    assert pr.wire_bytes(answer, pr.nav_arguments(JOIN, "bare")) == 688


def test_callers_arguments_ask_the_full_unbounded_form() -> None:
    # RFC-0047 §1：全量形式、不带函数体、limit 5000；PR 档与夜间档按同一组参数提问和量字节。
    assert callers_arguments("Live.process_renderables", "rich/live.py") == {
        "action": "callers",
        "function_name": "Live.process_renderables",
        "include_bodies": False,
        "limit": 5000,
        "file_path": "rich/live.py",
    }


# --- 测试 12：PR 档基线（逐用例形式） ----------------------------------------

_IDS = [case.case_id for case in pr.CASES]


@functools.cache
def _baseline() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(pr.BASELINE_PATH.read_text(encoding="utf-8"))
    return loaded


def _pinned_records() -> list[dict[str, Any]]:
    return [r for g in _baseline()["groups"] for r in g["records"]]


def test_the_baseline_pins_every_case_in_both_modes() -> None:
    # RFC-0047 测试 12：38 个答复全部钉住，新用例不会静默缺席。
    pinned = sorted((r["case"], r["mode"]) for r in _pinned_records())
    assert pinned == sorted(
        (case.case_id, mode) for case in pr.CASES for mode in ("bare", "qualified")
    )


@pytest.mark.parametrize("language", pr.LANGUAGES)
def test_the_pinned_group_totals_are_the_sum_of_the_pinned_records(
    language: str,
) -> None:
    # RFC-0047 测试 12：组合计只由逐条记录推出（不运行 TSA）。
    [pinned] = [g for g in _baseline()["groups"] if g["language"] == language]
    totals = sb.pinned_totals(pinned["records"])
    assert {key: pinned[key] for key in totals} == totals


def test_every_pinned_record_adds_up() -> None:
    # RFC-0047 测试 8：板上每条记录 covered + flagged + misses == may_call_sites。
    broken = [
        (r["case"], r["mode"])
        for r in _pinned_records()
        if r["covered"] + r["flagged"] + r["misses"] != r["may_call_sites"]
    ]
    assert broken == []


@pytest.mark.slow_ok  # 每个用例首次访问时真实全量索引一次
@pytest.mark.parametrize("case", pr.CASES, ids=_IDS)
def test_the_case_records_match_the_pinned_baseline(
    observed: Callable[[Case], Observation], case: Case
) -> None:
    # RFC-0047 测试 12（逐用例形式，避免一个测试索引全部 19 个用例而超过 30 s）：
    # 两种模式的计数、身份列表与字节关系（测试 13）逐字相等，lies == 0、bound_lies == 0。
    board = pr.board([observed(case)])
    violations = sb.compare(board, sb.restrict(_baseline(), {case.case_id}))
    assert violations == [], sb.render_markdown(board) + "\n" + "\n".join(violations)


# --- 测试 13：答复字节与 grep 字节的关系（逐条记录） ------------------------------
#
# 关系 ``bytes_within_grep``（tsa_bytes <= grep.bytes）逐条钉在 pr.json 里，由上面的
# 逐用例测试与基线比较；字节值本身不钉（RFC-0047 §4）。翻转即失败、逼出重钉，与严格
# xfail 是同一个棘轮（CLAUDE.md §11 规则 5），但不需要一个测试观测整组用例。


def test_compare_asks_to_re_pin_a_flipped_bytes_relation() -> None:
    # RFC-0047 测试 13（逐条记录形式）。
    board = _missing_board()
    baseline = sb.pin(board)
    [pinned] = baseline["groups"][0]["records"]
    flipped = _with(baseline, records=[{**pinned, "bytes_within_grep": False}])
    assert sb.compare(board, flipped) == [
        f"known_answer/python {JOIN.case_id}/bare"
        " bytes relation changed false→true: re-pin"
    ]


# --- 预算受限：再问（RFC-0047 §4） -------------------------------------------------

#: 新鲜度扫描超时的答复（#1923：负载相关，不是结构性原因）。
_LIMITED = {
    **strings_answer("proven"),
    "completeness": "unknown",
    "completeness_reasons": ["SOURCE_SCOPE_UNKNOWN"],
}


def _join_observation(bare: Mapping[str, Any]) -> Observation:
    """py-1798 的观测：裸名答复由参数给出，限定名答复不受预算影响。"""
    return Observation(
        case=JOIN,
        answers={"bare": bare, "qualified": strings_answer("proven")},
        sites=SITES,
    )


def test_a_budget_limited_answer_is_replaced_by_the_answer_asked_again() -> None:
    # RFC-0047 §4：预算受限就再问（同 callers 门），记录取再问得到的答复。
    again = iter([strings_answer("proven")])
    records = pr.case_records(_join_observation(_LIMITED), ask=lambda mode: next(again))
    settled = pr.case_records(_join_observation(strings_answer("proven")))
    assert records == settled


def test_an_answer_still_budget_limited_is_asked_again_twice() -> None:
    # RFC-0047 §4：最多再问 2 次（``benchmarks/callers_gate/runner.py:20-21``）；
    # 仍受限就照常计数，由 compare 点名 “re-run on a quiet runner”。
    asked: list[str] = []

    def ask(mode: str) -> Mapping[str, Any]:
        asked.append(mode)
        return _LIMITED

    pr.case_records(_join_observation(_LIMITED), ask=ask)
    assert asked == ["bare", "bare"]


def test_an_answer_within_budget_is_not_asked_again() -> None:
    # RFC-0047 §4：只有预算受限的答复才再问（反例）。
    asked: list[str] = []

    def ask(mode: str) -> Mapping[str, Any]:
        asked.append(mode)
        return _LIMITED

    pr.case_records(_join_observation(strings_answer("proven")), ask=ask)
    assert asked == []
