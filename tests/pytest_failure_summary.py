"""#2086：把每个 CI 分片的失败和耗时直接列在作业摘要中。"""

from __future__ import annotations

from html import escape
from itertools import chain, islice
from pathlib import Path
from typing import Any

from tests.unit_time_budget import BUDGET_FAILURE_PREFIX


def _category(reason: str) -> str:
    if "No space left on device" in reason:
        return "disk"
    if BUDGET_FAILURE_PREFIX in reason:
        return "budget"
    if "from pytest-timeout" in reason:
        return "timeout"
    # pytest 简短摘要里被改写的断言只写 ``assert ...``（#2160 的 Codex 审查）。
    if (
        "AssertionError" in reason
        or "E   assert " in reason
        or reason.startswith("assert ")
    ):
        return "assertion"
    return "other"


def write_failures(stats: dict[str, list[Any]], summary: str | None) -> None:
    """仅汇总失败，不复制断言内容或修改测试结果。"""
    failed = stats.get("failed", [])
    errors = stats.get("error", [])
    count = len(failed) + len(errors)
    if not summary or not count:
        return
    lines = [f"### pytest failures and errors ({count}, first 25)", "", "<pre>"]
    for report in islice(chain(failed, errors), 25):
        node = " ".join(report.nodeid.split())[:320]
        phase = getattr(report, "when", "collect")
        seconds = getattr(report, "duration", 0.0) or 0.0
        category = _category(str(report.longrepr))
        lines.append(escape(f"{seconds:.2f}s {phase} {category} {node}"))
    try:
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write("\n".join(["", *lines, "</pre>", ""]))
    except (OSError, UnicodeError):
        # 摘要文件不可写时保留 pytest 原始结果。
        return
