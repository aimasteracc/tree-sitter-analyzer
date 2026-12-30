#!/usr/bin/env python3
"""Re-queue a CI run whose only failure is a hosted runner that never came.

GitHub cancels a queued job when no hosted runner acquires it in time. The
job then ends ``cancelled`` with no runner and no steps, and its check run
carries the annotation ``The job was not acquired by Runner of type hosted
even after multiple attempts``. That has hit macos-latest (arm64) lanes on
develop and on PRs while GitHub reported macOS arm64 capacity constraints;
no test ran, yet the fail-closed ``Quality Gate`` turned the commit red.

The gate must stay fail-closed (a lane that never ran proves nothing), so
this script asks GitHub to re-run the failed jobs instead -- but only when:

* the run concluded ``failure`` and is below ``MAX_ATTEMPTS``;
* at least one job is *stranded*: ``cancelled``, zero steps, no runner, and
  its check run carries the not-acquired annotation;
* every other failed / cancelled job is the ``Quality Gate`` itself, so a
  real test failure is never re-run away;
* the run is still the newest CI run for its branch and event. ci.yml
  cancels in-progress runs of the same ref, so re-running a superseded run
  could cancel the newer one.

#2214：列表接口返回的第一条不一定是最新的运行（2026-12-29 曾把三天前的运行
排在第一）。所以取一页中最大的运行编号，只有比本次更大才算被取代。


#2091：原生安装证明绑定本次运行尝试。缺少 runner 或部分重跑缺构建作业时，
仅在没有其他轴的真实失败时才重跑整个工作流，绝不拼接不同尝试的产物。

Stdlib only; talks to GitHub through the ``gh`` CLI (``GH_TOKEN``).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess  # nosec B404 - fixed argv to the gh CLI, no shell
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Automatic re-queues stop once a run reaches this attempt number.
MAX_ATTEMPTS = 3

#: Check-run annotation GitHub writes when no hosted runner took the job.
NOT_ACQUIRED = "was not acquired by Runner"

#: The required gate job of ci.yml; it fails *because of* stranded lanes.
GATE_JOB = "Quality Gate"
NATIVE = "Native Install Qualification"
_NATIVE_AGGREGATES = frozenset(
    {
        "Aggregate exact native axes",
        "Qualify real outdated uv on native axes / Aggregate outdated uv axes",
    }
)

_BAD = frozenset({"failure", "cancelled", "timed_out", "startup_failure"})

GhApi = Callable[[str, str], Any]


@dataclass(frozen=True)
class Decision:
    requeue: bool
    reason: str
    stranded: tuple[str, ...] = field(default_factory=tuple)
    full_run: bool = False


def is_stranded(job: Mapping[str, Any], annotations: Sequence[str]) -> bool:
    """A job GitHub cancelled because no hosted runner acquired it."""
    return (
        job.get("conclusion") == "cancelled"
        and not job.get("steps")
        and not job.get("runner_name")
        and any(NOT_ACQUIRED in message for message in annotations)
    )


def decide(
    run: Mapping[str, Any],
    jobs: Sequence[Mapping[str, Any]],
    annotations: Mapping[int, Sequence[str]],
    latest_run_id: int | None,
    max_attempts: int = MAX_ATTEMPTS,
) -> Decision:
    """Whether to re-run the failed jobs of ``run``."""
    if run.get("conclusion") != "failure":
        return Decision(False, f"run concluded {run.get('conclusion')!r}, not failure")
    attempt = int(run.get("run_attempt") or 1)
    if attempt >= max_attempts:
        return Decision(False, f"attempt {attempt} reached the limit {max_attempts}")
    if latest_run_id is None or latest_run_id > int(run.get("id") or 0):
        return Decision(False, f"superseded by newer run {latest_run_id}")

    native = run.get("name") == NATIVE
    partial = (
        native
        and attempt > 1
        and not any(j.get("name") == "Build candidate wheel once" for j in jobs)
    )
    missing_build = False
    stranded = [
        str(job.get("name", "?"))
        for job in jobs
        if is_stranded(job, annotations.get(int(job.get("id", 0)), ()))
    ]
    real: list[str] = []
    for job in jobs:
        if job.get("conclusion") not in _BAD:
            continue
        name = str(job.get("name", "?"))
        if is_stranded(job, annotations.get(int(job.get("id", 0)), ())):
            continue
        if native and name in _NATIVE_AGGREGATES and job.get("conclusion") == "failure":
            continue
        if native and job.get("conclusion") == "failure":
            failed = [
                str(step.get("name", ""))
                for step in job.get("steps") or []
                if step.get("conclusion") in _BAD
            ]
            if failed and all(
                s.startswith("Run actions/download-artifact@") for s in failed
            ):
                if partial:
                    missing_build = True
                    continue
                # 旧版 uv 依次下载构建、汇总、同平台证据。只有最后一项由平台失联引起。
                prefix = "Qualify real outdated uv on native axes / Outdated uv "
                axis = name.removeprefix(prefix)
                downloads = [
                    step.get("conclusion")
                    for step in job["steps"]
                    if str(step.get("name", "")).startswith(
                        "Run actions/download-artifact@"
                    )
                ]
                if (
                    name.startswith(prefix)
                    and f"Native {axis} Python 3.10" in stranded
                    and downloads == ["success", "success", "failure"]
                ):
                    continue
        if native or name != GATE_JOB:
            real.append(f"{name} ({job.get('conclusion')})")
    if real:
        return Decision(False, "real failures present: " + "; ".join(real))
    if missing_build:
        return Decision(True, "native retry missing build job", tuple(stranded), True)
    if not stranded:
        return Decision(False, "no job was stranded without a runner")
    return Decision(
        True, "only runner-acquisition cancellations", tuple(stranded), native
    )


def _gh_api(path: str, method: str = "GET") -> Any:
    completed = subprocess.run(  # nosec B603 - fixed argv, no shell
        ["gh", "api", "--method", method, path],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout) if completed.stdout.strip() else None


def evaluate_run(repo: str, run_id: int, gh: GhApi = _gh_api) -> Decision:
    """Fetch ``run_id`` from GitHub and decide.

    One page is enough: a CI run has well under 100 jobs, and a stranded
    job carries a handful of annotations.
    """
    run = gh(f"repos/{repo}/actions/runs/{run_id}", "GET") or {}
    attempt = int(run.get("run_attempt") or 1)
    jobs_path = f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs"
    jobs = (gh(f"{jobs_path}?per_page=100", "GET") or {}).get("jobs") or []
    annotations: dict[int, list[str]] = {}
    for job in jobs:
        if job.get("conclusion") == "cancelled" and not job.get("steps"):
            notes = gh(f"repos/{repo}/check-runs/{job['id']}/annotations", "GET") or []
            annotations[int(job["id"])] = [str(n.get("message", "")) for n in notes]
    newest_path = (
        f"repos/{repo}/actions/workflows/{run.get('workflow_id')}/runs"
        f"?branch={run.get('head_branch')}&event={run.get('event')}&per_page=20"
    )
    newest = (gh(newest_path, "GET") or {}).get("workflow_runs") or []
    latest_run_id = max((int(r["id"]) for r in newest), default=None)
    return decide(run, jobs, annotations, latest_run_id)


def render(run_id: int, decision: Decision, requeued: bool) -> str:
    lines = [
        f"### CI runner re-queue (run {run_id})",
        "",
        f"- Decision: {decision.reason}",
    ]
    lines += [f"- Stranded (no runner acquired): {name}" for name in decision.stranded]
    action = (
        "- Re-ran the full native workflow."
        if decision.full_run
        else "- Re-ran failed jobs."
    )
    lines.append(action if requeued else "- No re-run.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, gh: GhApi = _gh_api) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--dry-run", action="store_true", help="decide, do not re-run")
    args = parser.parse_args(argv)

    decision = evaluate_run(args.repo, args.run_id, gh)
    requeued = False
    if decision.requeue and not args.dry_run:
        endpoint = "rerun" if decision.full_run else "rerun-failed-jobs"
        gh(f"repos/{args.repo}/actions/runs/{args.run_id}/{endpoint}", "POST")
        requeued = True
    report = render(args.run_id, decision, requeued)
    print(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
