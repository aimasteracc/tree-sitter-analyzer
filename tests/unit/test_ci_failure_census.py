"""#2086：按平台、Python 版本、分片、测试名和类别汇总 CI 失败（scripts/ci_failure_census.py）。"""

from __future__ import annotations

from typing import Any

from scripts.ci_failure_census import (
    Record,
    aggregate,
    classify_attempts,
    log_command,
    needs_inspection,
    parse_failures,
    parse_job_name,
    render,
)

NOT_ACQUIRED = (
    "The job was not acquired by Runner of type hosted even after multiple attempts"
)
FULL_MAC = "Test Suite / Test Suite (full) (macos-latest, 3.13, 2)"
FULL_WIN = "Test Suite / Test Suite (full) (windows-latest, 3.11, 1)"
# 按作业 157303865166 与 157388659430 的真实日志行格式构造；测试名已缩短，ERROR 行为构造样例。
LOG = [
    "2026-12-22T02:41:35.0687470Z E   Failed: Timeout (>30.0s) from pytest-timeout.",
    "2026-12-22T02:41:35.0737950Z FAILED tests/known_answer/test_callers_known_answer.py"
    "::test_compact[py-1759-qualified] - Failed: Timeout (>30.0s) from pytest-timeout.",
    "2026-12-22T05:35:06.3584648Z FAILED tests/unit/resident/test_resident_loader.py"
    "::test_start_returns_at_once_while_the_load_runs - AssertionError: start() must never wait",
    "2026-12-22T05:35:07.0000000Z ERROR tests/unit/test_x.py::test_y - OSError: No space left on device",
    "2026-12-22T05:35:06.3586618Z ==== 1 failed, 29556 passed in 458.61s (0:07:38) =====",
]


def _job(
    name: str, conclusion: str, *, ran: bool = True, job_id: int = 1
) -> dict[str, Any]:
    return {
        "id": job_id,
        "name": name,
        "conclusion": conclusion,
        "steps": [{"name": "Run Tests (no coverage)", "conclusion": conclusion}]
        if ran
        else [],
        "runner_name": "GitHub Actions 1" if ran else "",
    }


def test_parse_job_name_reads_the_full_matrix_axes() -> None:
    assert parse_job_name(FULL_MAC) == (
        "Test Suite (full)",
        "macos-latest",
        "3.13",
        "2",
    )


def test_parse_job_name_reads_the_pr_fast_axes() -> None:
    name = "Test Suite / Test Suite (PR fast) (macos-latest, 3.11, false, 2)"
    assert parse_job_name(name) == ("Test Suite (PR fast)", "macos-latest", "3.11", "2")


def test_parse_job_name_keeps_a_job_without_matrix_axes() -> None:
    assert parse_job_name("Quality Gate") == ("Quality Gate", "-", "-", "-")


def test_parse_failures_reads_failed_and_error_lines() -> None:
    assert parse_failures(LOG) == [
        (
            "tests/known_answer/test_callers_known_answer.py::test_compact[py-1759-qualified]",
            "Failed: Timeout (>30.0s) from pytest-timeout.",
        ),
        (
            "tests/unit/resident/test_resident_loader.py"
            "::test_start_returns_at_once_while_the_load_runs",
            "AssertionError: start() must never wait",
        ),
        ("tests/unit/test_x.py::test_y", "OSError: No space left on device"),
    ]


def test_parse_failures_keeps_a_node_id_with_spaces_whole() -> None:
    # #2160 的 Codex 审查：参数化 ID 含空格时，节点名不能在空格处截断或整行丢失。
    line = (
        "2026-12-22T05:35:06.3584648Z FAILED tests/test_x.py::test_y[hello world]"
        " - AssertionError: x"
    )
    assert parse_failures([line]) == [
        ("tests/test_x.py::test_y[hello world]", "AssertionError: x")
    ]


def test_a_failure_replayed_in_one_job_log_is_counted_once() -> None:
    # #2160 的 Codex 审查：reusable-test.yml 先用 sed 打印耗时段之后的内容，
    # 失败时再 cat 全文，同一条 FAILED 行在一个作业日志里出现两次。
    attempts = {1: [_job(FULL_WIN, "failure", job_id=5)]}
    records = classify_attempts(
        run_id=9, attempts=attempts, annotations={}, logs={5: LOG + LOG}
    )
    assert len(records) == 3


def test_a_short_summary_assert_is_an_assertion() -> None:
    # #2160 的 Codex 审查：简短摘要里被改写的断言只写 ``assert 1 == 2``。
    line = "2026-12-22T05:35:06.3584648Z FAILED tests/test_x.py::test_y - assert 1 == 2"
    attempts = {1: [_job(FULL_WIN, "failure", job_id=5)]}
    records = classify_attempts(
        run_id=9, attempts=attempts, annotations={}, logs={5: [line]}
    )
    assert [r.category for r in records] == ["assertion"]


def test_only_a_first_attempt_success_is_skipped() -> None:
    # #2160 的 Codex 审查：只尝试一次就被取消的运行也要逐个作业检查。
    runs = [
        {"conclusion": "success", "run_attempt": 1},
        {"conclusion": "success", "run_attempt": 2},
        {"conclusion": "cancelled", "run_attempt": 1},
        {"conclusion": "failure", "run_attempt": 1},
    ]
    assert [needs_inspection(run) for run in runs] == [False, True, True, True]


def test_a_job_log_is_read_from_its_own_attempt() -> None:
    # #2160 的 Codex 审查：不带 ``--attempt`` 时 gh 下载最新尝试的日志包并按作业名
    # 取日志，早先失败的尝试会读到后来同名作业的日志。
    assert log_command("o/r", 157303865166, 2) == [
        "run",
        "view",
        "--repo",
        "o/r",
        "--job",
        "157303865166",
        "--attempt",
        "2",
        "--log",
    ]


def test_a_stranded_job_is_a_runner_record() -> None:
    attempts = {1: [_job(FULL_MAC, "cancelled", ran=False, job_id=7)]}
    records = classify_attempts(
        run_id=9, attempts=attempts, annotations={7: [NOT_ACQUIRED]}, logs={}
    )
    assert records == [
        Record(
            9, 1, FULL_MAC, "macos-latest", "3.13", "2", "-", "runner_stranded", False
        )
    ]


def test_each_pytest_failure_gets_the_shared_category() -> None:
    attempts = {1: [_job(FULL_WIN, "failure", job_id=5)]}
    records = classify_attempts(
        run_id=9, attempts=attempts, annotations={}, logs={5: LOG}
    )
    assert [r.category for r in records] == ["timeout", "assertion", "disk"]


def test_a_failure_that_passes_on_a_later_attempt_is_recovered() -> None:
    attempts = {
        1: [_job(FULL_WIN, "failure", job_id=5)],
        2: [_job(FULL_WIN, "success", job_id=6)],
    }
    records = classify_attempts(
        run_id=9, attempts=attempts, annotations={}, logs={5: LOG}
    )
    assert {r.recovered for r in records} == {True}


def test_a_failed_job_without_pytest_lines_is_infrastructure() -> None:
    job = _job(FULL_WIN, "failure", job_id=5)
    records = classify_attempts(
        run_id=9, attempts={1: [job]}, annotations={}, logs={5: []}
    )
    assert [(r.test, r.category) for r in records] == [
        ("step: Run Tests (no coverage)", "infrastructure")
    ]


def test_the_quality_gate_is_not_counted() -> None:
    attempts = {1: [_job("Quality Gate", "failure", job_id=3)]}
    assert classify_attempts(run_id=9, attempts=attempts, annotations={}, logs={}) == []


def test_aggregate_counts_per_axis_and_category() -> None:
    records = [
        Record(
            1, 1, FULL_MAC, "macos-latest", "3.13", "2", "-", "runner_stranded", False
        ),
        Record(
            2, 1, FULL_MAC, "macos-latest", "3.13", "2", "-", "runner_stranded", True
        ),
        Record(3, 1, FULL_WIN, "windows-latest", "3.11", "1", "t::a", "timeout", False),
    ]
    assert aggregate(records) == {
        ("macos-latest", "3.13", "2", "runner_stranded"): (2, 1),
        ("windows-latest", "3.11", "1", "timeout"): (1, 0),
    }


def test_render_lists_runs_and_axis_rows() -> None:
    records = [
        Record(3, 1, FULL_WIN, "windows-latest", "3.11", "1", "t::a", "timeout", False),
    ]
    text = render({"success": 2, "failure": 1}, records)
    assert text.splitlines() == [
        "### CI failure census",
        "",
        "Runs by conclusion: failure=1, success=2",
        "",
        "| os | python | shard | category | records | recovered later |",
        "|---|---|---|---|---|---|",
        "| windows-latest | 3.11 | 1 | timeout | 1 | 0 |",
        "",
        "| test | category | records |",
        "|---|---|---|",
        "| t::a | timeout | 1 |",
    ]
