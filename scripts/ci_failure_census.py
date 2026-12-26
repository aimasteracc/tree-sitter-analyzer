#!/usr/bin/env python3
"""#2086：按平台、Python 版本、分片、测试名和类别汇总 CI 的失败。

逐个读取分支上最近的 CI 运行的每一次尝试，把每个失败或取消的作业记成一条记录：

* 没有 runner 接手而被取消的作业记为 ``runner_stranded``（判定沿用
  ``scripts.ci_runner_requeue.is_stranded``）；
* 失败的测试作业按日志里的 ``FAILED`` / ``ERROR`` 行逐条记录，类别沿用各分片作业
  摘要的分类（``tests.pytest_failure_summary._category``：timeout、budget、assertion、
  disk、other），保证两处只有一个定义；
* 没有 pytest 失败行的失败作业记为 ``infrastructure``，并写出失败的步骤名。

``recovered`` 表示同名作业在同一运行的后续尝试中成功，用来区分首次失败与重试后通过。
运行级的结论（success / failure / cancelled）单独计数：取消和排队都不算通过。

只用标准库，通过 ``gh`` CLI 访问 GitHub。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess  # nosec B404 - 固定参数调用 gh CLI，不经 shell
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_runner_requeue import GATE_JOB, is_stranded  # noqa: E402
from tests.pytest_failure_summary import _category  # noqa: E402

_BAD = frozenset({"failure", "cancelled", "timed_out", "startup_failure"})
_OS = re.compile(r"^(ubuntu|macos|windows)-")
# 节点名的参数部分（方括号内）可以含空格，取到与原因分隔的 `` - `` 为止。
_FAILURE_LINE = re.compile(
    r"\d{4}-\d\d-\d\dT[\d:.]+Z (?:FAILED|ERROR) "
    r"(?P<node>[^\s\[]+(?:\[.*?\])?)(?: - (?P<reason>.*))?$"
)


@dataclass(frozen=True)
class Record:
    run_id: int
    attempt: int
    job: str
    os: str
    python: str
    shard: str
    test: str
    category: str
    recovered: bool


def parse_job_name(name: str) -> tuple[str, str, str, str]:
    """``Test Suite / Test Suite (full) (macos-latest, 3.13, 2)`` -> 套件、系统、版本、分片。"""
    last = name.rsplit(" / ", 1)[-1]
    suite, sep, axes = last.rpartition(" (")
    parts = [p.strip() for p in axes.rstrip(")").split(",")] if sep else []
    if len(parts) < 2 or not _OS.match(parts[0]):
        return (last, "-", "-", "-")
    shard = parts[-1] if len(parts) >= 3 and parts[-1].isdigit() else "-"
    return (suite, parts[0], parts[1], shard)


def parse_failures(lines: Sequence[str]) -> list[tuple[str, str]]:
    """日志中的 pytest ``FAILED`` / ``ERROR`` 行 -> ``(nodeid, 原因)``，保持原序。

    覆盖率作业先打印耗时段之后的内容、失败时再打印全文（``reusable-test.yml``），
    同一节点会出现两次，因此每个节点只取第一次。
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line in lines:
        match = _FAILURE_LINE.search(line.rstrip())
        if match and match["node"] not in seen:
            seen.add(match["node"])
            out.append((match["node"], (match["reason"] or "").strip()))
    return out


def log_command(repo: str, job_id: int, attempt: int) -> list[str]:
    """读取某次尝试中某个作业日志的 gh 参数。

    必须带 ``--attempt``：否则 gh 下载最新尝试的日志包并按作业名取日志，
    早先失败的尝试会读到后来同名作业的日志。
    """
    return [
        "run",
        "view",
        "--repo",
        repo,
        "--job",
        str(job_id),
        "--attempt",
        str(attempt),
        "--log",
    ]


def needs_inspection(run: Mapping[str, Any]) -> bool:
    """只有首次尝试就成功的运行可以跳过；取消、失败和重试过的运行都逐个作业检查。"""
    return not (
        run.get("conclusion") == "success" and int(run.get("run_attempt") or 1) == 1
    )


def classify_attempts(
    *,
    run_id: int,
    attempts: Mapping[int, Sequence[Mapping[str, Any]]],
    annotations: Mapping[int, Sequence[str]],
    logs: Mapping[int, Sequence[str]],
) -> list[Record]:
    """一次运行全部尝试中的坏作业 -> 记录；``Quality Gate`` 只是其他作业的结果，不计。"""
    records: list[Record] = []
    for attempt in sorted(attempts):
        later_ok = {
            str(job.get("name"))
            for later in sorted(attempts)
            if later > attempt
            for job in attempts[later]
            if job.get("conclusion") == "success"
        }
        for job in attempts[attempt]:
            name = str(job.get("name", "?"))
            if job.get("conclusion") not in _BAD or name == GATE_JOB:
                continue
            _suite, os_name, python, shard = parse_job_name(name)
            base = Record(
                run_id, attempt, name, os_name, python, shard, "-", "", name in later_ok
            )
            job_id = int(job.get("id", 0))
            if is_stranded(job, annotations.get(job_id, ())):
                records.append(replace(base, category="runner_stranded"))
            elif job.get("conclusion") == "cancelled":
                records.append(replace(base, category="cancelled"))
            elif job.get("conclusion") == "timed_out":
                records.append(replace(base, category="job_timeout"))
            else:
                failures = parse_failures(logs.get(job_id, ()))
                if failures:
                    records += [
                        replace(base, test=node, category=_category(reason))
                        for node, reason in failures
                    ]
                else:
                    steps = [
                        str(s.get("name", "?"))
                        for s in job.get("steps") or []
                        if s.get("conclusion") in _BAD
                    ] or ["?"]
                    records.append(
                        replace(
                            base, test=f"step: {steps[0]}", category="infrastructure"
                        )
                    )
    return records


def aggregate(
    records: Sequence[Record],
) -> dict[tuple[str, str, str, str], tuple[int, int]]:
    """``(系统, 版本, 分片, 类别)`` -> ``(记录数, 其中后续尝试通过的数)``。"""
    total: Counter[tuple[str, str, str, str]] = Counter()
    recovered: Counter[tuple[str, str, str, str]] = Counter()
    for r in records:
        key = (r.os, r.python, r.shard, r.category)
        total[key] += 1
        recovered[key] += int(r.recovered)
    return {key: (count, recovered[key]) for key, count in total.items()}


def render(run_conclusions: Mapping[str, int], records: Sequence[Record]) -> str:
    conclusions = ", ".join(f"{k}={v}" for k, v in sorted(run_conclusions.items()))
    lines = [
        "### CI failure census",
        "",
        f"Runs by conclusion: {conclusions}",
        "",
        "| os | python | shard | category | records | recovered later |",
        "|---|---|---|---|---|---|",
    ]
    rows = sorted(aggregate(records).items(), key=lambda kv: (-kv[1][0], kv[0]))
    lines += [f"| {' | '.join(key)} | {n} | {ok} |" for key, (n, ok) in rows]
    tests = Counter((r.test, r.category) for r in records if r.test != "-")
    lines += ["", "| test | category | records |", "|---|---|---|"]
    lines += [
        f"| {test} | {category} | {n} |"
        for (test, category), n in sorted(tests.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return "\n".join(lines) + "\n"


def _gh(args: Sequence[str]) -> str:
    done = subprocess.run(  # nosec B603 - 固定参数，不经 shell
        ["gh", *args], check=True, capture_output=True, text=True, encoding="utf-8"
    )
    return done.stdout


def _api(path: str) -> Any:
    text = _gh(["api", path])
    return json.loads(text) if text.strip() else {}


def collect(repo: str, workflow: str, branch: str, event: str, limit: int) -> str:
    runs = _api(
        f"repos/{repo}/actions/workflows/{workflow}/runs"
        f"?branch={branch}&event={event}&status=completed&per_page={limit}"
    ).get("workflow_runs", [])
    conclusions = Counter(str(run.get("conclusion")) for run in runs)
    records: list[Record] = []
    for run in runs:
        if not needs_inspection(run):
            continue
        last = int(run.get("run_attempt") or 1)
        attempts: dict[int, list[dict[str, Any]]] = {}
        annotations: dict[int, list[str]] = {}
        logs: dict[int, list[str]] = {}
        for attempt in range(1, last + 1):
            path = f"repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100"
            attempts[attempt] = _api(path).get("jobs", [])
            for job in attempts[attempt]:
                if job.get("conclusion") == "cancelled" and not job.get("steps"):
                    notes = (
                        _api(f"repos/{repo}/check-runs/{job['id']}/annotations") or []
                    )
                    annotations[int(job["id"])] = [
                        str(n.get("message", "")) for n in notes
                    ]
                elif job.get("conclusion") == "failure" and job.get("name") != GATE_JOB:
                    log = _gh(log_command(repo, int(job["id"]), attempt))
                    logs[int(job["id"])] = log.splitlines()
        records += classify_attempts(
            run_id=int(run["id"]), attempts=attempts, annotations=annotations, logs=logs
        )
    return render(conclusions, records)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--workflow", default="ci.yml")
    parser.add_argument("--branch", default="develop")
    parser.add_argument("--event", default="push")
    parser.add_argument(
        "--limit", type=int, default=30, help="最近的已完成运行数（最多 100）"
    )
    args = parser.parse_args(argv)
    print(
        collect(args.repo, args.workflow, args.branch, args.event, args.limit), end=""
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
