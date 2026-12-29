"""Runner-stranded CI runs are re-queued, real failures are not (scripts/ci_runner_requeue.py)."""

from __future__ import annotations

from typing import Any

import pytest

from scripts import ci_runner_requeue
from scripts.ci_runner_requeue import GATE_JOB, MAX_ATTEMPTS, decide, is_stranded, main

REPO = "owner/repo"
RUN_ID = 42075950677
# Messages copied from the check-run annotations of the stranded jobs.
NOT_ACQUIRED = (
    "The job was not acquired by Runner of type hosted even after multiple attempts"
)
CAPACITY = (
    "Due to capacity constraints, jobs targeting macOS arm64 runners may "
    "experience longer queue times."
)
SUPERSEDED = (
    "Canceling since a higher priority waiting request for CI-refs/pull/1/merge exists"
)


def _job(
    job_id: int, name: str, conclusion: str, *, ran: bool = True
) -> dict[str, Any]:
    return {
        "id": job_id,
        "name": name,
        "conclusion": conclusion,
        "steps": [{"name": "Set up job"}] if ran else [],
        "runner_name": "GitHub Actions 1000176770" if ran else "",
    }


def _run(**overrides: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": RUN_ID,
        "conclusion": "failure",
        "run_attempt": 1,
        "workflow_id": 7,
        "head_branch": "develop",
        "event": "push",
    }
    run.update(overrides)
    return run


STRANDED = _job(
    1, "Test Suite / Test Suite (full) (macos-latest, 3.11, 1)", "cancelled", ran=False
)
GATE = _job(2, GATE_JOB, "failure")
PASSED = _job(3, "Test Suite / Test Suite (full) (macos-latest, 3.11, 2)", "success")
SKIPPED = _job(4, "Build Verification", "skipped", ran=False)


def test_stranded_requires_the_not_acquired_annotation() -> None:
    assert is_stranded(STRANDED, [CAPACITY, NOT_ACQUIRED])
    # A concurrency cancel or a manual cancel looks the same structurally.
    assert not is_stranded(STRANDED, [SUPERSEDED, CAPACITY])
    assert not is_stranded(STRANDED, [])
    ran_then_cancelled = _job(5, "x", "cancelled", ran=True)
    assert not is_stranded(ran_then_cancelled, [NOT_ACQUIRED])


def test_requeues_when_only_runner_acquisition_failed() -> None:
    decision = decide(
        _run(), [STRANDED, GATE, PASSED, SKIPPED], {1: [NOT_ACQUIRED, CAPACITY]}, RUN_ID
    )
    assert decision.requeue
    assert decision.stranded == (STRANDED["name"],)


def test_real_failure_is_never_rerun_away() -> None:
    failed = _job(
        6, "Test Suite / Test Suite (full) (macos-latest, 3.12, 1)", "failure"
    )
    decision = decide(_run(), [STRANDED, failed, GATE], {1: [NOT_ACQUIRED]}, RUN_ID)
    assert not decision.requeue
    assert "real failures present" in decision.reason
    assert failed["name"] in decision.reason


def test_concurrency_cancel_is_not_mistaken_for_a_stranded_job() -> None:
    decision = decide(_run(), [STRANDED, GATE], {1: [SUPERSEDED]}, RUN_ID)
    assert not decision.requeue


@pytest.mark.parametrize(
    ("run", "latest", "why"),
    [
        (_run(conclusion="cancelled"), RUN_ID, "not failure"),
        (_run(conclusion="success"), RUN_ID, "not failure"),
        (_run(run_attempt=MAX_ATTEMPTS), RUN_ID, "reached the limit"),
        (_run(), RUN_ID + 1, "superseded"),
        (_run(), None, "superseded"),
    ],
)
def test_guards_block_the_requeue(
    run: dict[str, Any], latest: int | None, why: str
) -> None:
    decision = decide(run, [STRANDED, GATE], {1: [NOT_ACQUIRED]}, latest)
    assert not decision.requeue
    assert why in decision.reason


def test_an_older_listed_run_does_not_supersede() -> None:
    # #2214 (2026-12-29)：develop 运行 52523616613 只有 macOS 失联，列表接口却把
    # 2026-12-26 的运行 51941704535 当作最新，本次运行没有被重跑。
    decision = decide(_run(), [STRANDED, GATE], {1: [NOT_ACQUIRED]}, RUN_ID - 1)
    assert decision.requeue


def test_failure_without_stranded_jobs_is_left_alone() -> None:
    decision = decide(_run(), [GATE, PASSED], {}, RUN_ID)
    assert not decision.requeue
    assert decision.reason == "no job was stranded without a runner"


class FakeGh:
    """Serves canned ``gh api`` responses and records every call."""

    def __init__(
        self,
        jobs: list[dict[str, Any]],
        notes: dict[int, list[str]],
        latest: int | list[int],
    ) -> None:
        self.jobs = jobs
        self.notes = notes
        self.latest = latest
        self.calls: list[tuple[str, str]] = []

    def __call__(self, path: str, method: str) -> Any:
        self.calls.append((path, method))
        if path == f"repos/{REPO}/actions/runs/{RUN_ID}":
            return _run()
        if path.startswith(f"repos/{REPO}/actions/runs/{RUN_ID}/attempts/1/jobs"):
            return {"jobs": self.jobs}
        if path.startswith(f"repos/{REPO}/check-runs/"):
            job_id = int(path.split("/")[-2])
            return [{"message": m} for m in self.notes.get(job_id, [])]
        if path.startswith(
            f"repos/{REPO}/actions/workflows/7/runs?branch=develop&event=push"
        ):
            listed = self.latest if isinstance(self.latest, list) else [self.latest]
            return {"workflow_runs": [{"id": run_id} for run_id in listed]}
        if path.endswith("/rerun-failed-jobs"):
            return None
        raise AssertionError(f"unexpected gh call {method} {path}")


def _posted(gh: FakeGh) -> list[str]:
    return [path for path, method in gh.calls if method == "POST"]


def test_main_reruns_failed_jobs_and_writes_summary(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    gh = FakeGh([STRANDED, GATE, PASSED], {1: [NOT_ACQUIRED]}, RUN_ID)
    assert main(["--repo", REPO, "--run-id", str(RUN_ID)], gh=gh) == 0
    assert _posted(gh) == [f"repos/{REPO}/actions/runs/{RUN_ID}/rerun-failed-jobs"]
    # Annotations are fetched only for jobs that never ran.
    assert [p for p, _ in gh.calls if "check-runs" in p] == [
        f"repos/{REPO}/check-runs/1/annotations"
    ]
    text = summary.read_text(encoding="utf-8")
    assert STRANDED["name"] in text and "Re-ran failed jobs." in text
    assert "Re-ran failed jobs." in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv_extra", "latest"),
    [(["--dry-run"], RUN_ID), ([], RUN_ID + 1)],
)
def test_main_does_not_post_on_dry_run_or_superseded(
    argv_extra: list[str], latest: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    gh = FakeGh([STRANDED, GATE], {1: [NOT_ACQUIRED]}, latest)
    assert main(["--repo", REPO, "--run-id", str(RUN_ID), *argv_extra], gh=gh) == 0
    assert _posted(gh) == []


def test_main_takes_the_highest_listed_run_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #2214 (2026-12-29)：列表接口的第一条不一定是最新的运行。
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    gh = FakeGh([STRANDED, GATE], {1: [NOT_ACQUIRED]}, [RUN_ID - 1, RUN_ID + 1])
    assert main(["--repo", REPO, "--run-id", str(RUN_ID)], gh=gh) == 0
    assert _posted(gh) == []


def test_gh_api_runs_the_gh_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    class Done:
        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

    def fake_run(argv: list[str], **_: Any) -> Done:
        seen.append(argv)
        return Done('{"id": 1}' if argv[3] == "GET" else "")

    monkeypatch.setattr(ci_runner_requeue.subprocess, "run", fake_run)
    assert ci_runner_requeue._gh_api("repos/x", "GET") == {"id": 1}
    assert ci_runner_requeue._gh_api("repos/x/rerun", "POST") is None
    assert seen == [
        ["gh", "api", "--method", "GET", "repos/x"],
        ["gh", "api", "--method", "POST", "repos/x/rerun"],
    ]


def test_native_runner_recovery_rebuilds_wheel_and_every_axis() -> None:
    class NativeGh(FakeGh):
        def __call__(self, path: str, method: str) -> Any:
            if path.endswith("/rerun"):
                self.calls.append((path, method))
                return None
            result = super().__call__(path, method)
            if path.endswith(f"/runs/{RUN_ID}"):
                result["name"] = "Native Install Qualification"
            return result

    jobs = [
        _job(1, "Native macos Python 3.10", "cancelled", ran=False),
        _job(2, "Aggregate exact native axes", "failure"),
        _job(3, "Build candidate wheel once", "success"),
    ]
    gh = NativeGh(jobs, {1: [NOT_ACQUIRED]}, RUN_ID)
    assert main(["--repo", REPO, "--run-id", str(RUN_ID)], gh=gh) == 0
    assert _posted(gh) == [f"repos/{REPO}/actions/runs/{RUN_ID}/rerun"]
    jobs.append(_job(4, "Native linux Python 3.10", "failure"))
    gh = NativeGh(jobs, {1: [NOT_ACQUIRED]}, RUN_ID)
    assert main(["--repo", REPO, "--run-id", str(RUN_ID)], gh=gh) == 0
    assert not _posted(gh)


def test_partial_native_retry_requires_missing_build_and_download_only() -> None:
    run = _run(name="Native Install Qualification", run_attempt=2)
    broken = _job(1, "Native windows Python 3.10", "failure")
    broken["steps"] = [
        {"name": "Run actions/download-artifact@abc", "conclusion": "failure"}
    ]
    assert decide(run, [broken], {}, RUN_ID).requeue
    assert not decide(_run(run_attempt=2), [broken], {}, RUN_ID).requeue
    assert not decide(dict(run, run_attempt=1), [broken], {}, RUN_ID).requeue
    assert not decide(
        run, [broken, _job(2, "Build candidate wheel once", "success")], {}, RUN_ID
    ).requeue
    broken["steps"].append({"name": "Test", "conclusion": "failure"})
    assert not decide(run, [broken], {}, RUN_ID).requeue


def test_native_outdated_download_must_match_missing_axis() -> None:
    run = _run(name="Native Install Qualification", run_attempt=1)
    notes = {1: [NOT_ACQUIRED]}
    lost = _job(1, "Native macos Python 3.10", "cancelled", ran=False)
    downstream = _job(
        2, "Qualify real outdated uv on native axes / Outdated uv macos", "failure"
    )
    downstream["steps"] = [
        {"name": "Run actions/download-artifact@abc", "conclusion": "success"},
        {"name": "Run actions/download-artifact@abc", "conclusion": "success"},
        {"name": "Run actions/download-artifact@abc", "conclusion": "failure"},
    ]
    assert decide(run, [downstream, lost], notes, RUN_ID).requeue
    assert not decide(run, [downstream], notes, RUN_ID).requeue
    wrong = dict(lost, name="Native linux Python 3.10")
    assert not decide(run, [wrong, downstream], notes, RUN_ID).requeue
    downstream["steps"].pop(0)
    assert not decide(run, [lost, downstream], notes, RUN_ID).requeue
