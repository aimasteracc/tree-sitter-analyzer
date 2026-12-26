"""RFC-0047 记分板测试共用的合成答复（非测试模块，不运行 TSA）。

全部建在真实用例 ``py-1798-unique-name-scope-parity`` 的文件上：``rich/render.py`` 里
``bound``（第 7 行，``target``）与 ``untyped``（第 11 行，``possible``）是可能调用点，
``strings``（第 15 行 ``", ".join``）与 ``paths``（第 19 行 ``os.path.join``）判定为 ``other``。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from scripts.wrong_complete import scoreboard as sb
from scripts.wrong_complete.grep_cost import GrepCost
from scripts.wrong_complete.sites import Site
from tests.known_answer._cases_python import UNIQUE_NAME_SCOPE_PARITY as JOIN
from tests.known_answer._runner import oracle_sites

SITES = oracle_sites(JOIN)
RENDER = "rich/render.py"
#: ``untyped`` 里 ``text.join(lines)``：判定器的 ``possible`` 点（未绑定接收者）。
UNTYPED_SITE = {"file": RENDER, "line": 11, "caller": "untyped"}
_NO_GREP = GrepCost(hit_lines=0, true_lines=0, noise_lines=0, bytes=0)


def row(name: str, line: int, end_line: int, tier: str = "proven") -> dict[str, Any]:
    """``callers`` 里的一行（``rich/render.py``）。"""
    return {
        "file": RENDER,
        "name": name,
        "line": line,
        "end_line": end_line,
        "confidence_tier": tier,
    }


#: 列出 ``bound``：覆盖第 7 行的可能调用点。
BOUND = row("bound", 6, 7)


def strings_answer(tier: str) -> dict[str, Any]:
    """列出 ``strings``（其唯一用法是 ``", ".join(parts)``，判定为 ``other``）。"""
    return {
        "completeness": "incomplete",
        "callers": [BOUND, row("strings", 14, 15, tier)],
        "name_only_sites": [UNTYPED_SITE],
        "next_step": "read rich/render.py:11",
    }


def record(answer: Mapping[str, Any], sites: Iterable[Site] = SITES) -> sb.Record:
    """在 py-1798 用例上给合成答复评分（裸名模式，grep 与字节为 0）；``sites`` 缺省为判定器的点。"""
    return sb.score_answer(
        answer,
        sites,
        JOIN.files,
        case=JOIN.case_id,
        target=JOIN.target,
        mode="bare",
        grep=_NO_GREP,
        tsa_bytes=0,
    )


def group(*records: sb.Record) -> sb.Group:
    """``known_answer/python`` 组。"""
    return sb.Group(
        repo="known_answer",
        language="python",
        status=sb.MEASURED_ORACLE,
        truth_kind="oracle",
        truth_source="unconfirmed",
        records=records,
    )


def totals(answer: Mapping[str, Any]) -> dict[str, Any]:
    """只含这一条记录的组合计（RFC 用组字段名描述每个测试的结果）。"""
    return sb.group_json(group(record(answer)))
