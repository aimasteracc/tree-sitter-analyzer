"""信任记分板的单条记录（RFC-0047 §1）：一次 ``nav action=callers`` 答复 → 一条记录。

评分复用 ``scorer.py``（不改动）：``covered`` / ``flagged`` / ``misses`` 就是
``Score.listed`` / ``evidenced`` / ``silent``，``lie`` 就是非空的 ``wrong_complete``。
本模块只补上 §1 里 ``scorer`` 没有的字段（虚假调用方、登记、穷举界谎报、无指引、
预算受限……），并给出记录的 JSON 形式。

从 ``scoreboard.py`` 拆出，只为守住单文件 500 行的上限；对外仍经 ``scoreboard`` 使用。
本模块**不导入** ``tree_sitter_analyzer``：``tsa_bytes`` 由调用方量好传入。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from scripts.wrong_complete.grep_cost import GrepCost
from scripts.wrong_complete.scorer import (
    EVIDENCE_FIELDS,
    evidence_keys,
    listed_callers,
    score,
)
from scripts.wrong_complete.sites import REFERENCED, Site, Target

#: ``confidence_tier``：登记型装饰器，不是调用边（``callers_confidence.py:42-45``）。
_REGISTRATION = "registration"
#: ``confidence_tier``：解析器把边绑定到了项目内定义，答复没有任何保留。
_PROVEN = "proven"
_EXCLUDED = "excluded_sites"
#: 负载相关的原因（#1923）：新鲜度扫描超时，或某道检查本次没能运行。
_BUDGET_REASON = "SOURCE_SCOPE_UNKNOWN"
_UNCHECKED_SUFFIX = "_UNCHECKED"
#: 预算受限的答复最多再问几次（RFC-0047 §4，同 ``benchmarks/callers_gate/runner.py:20-21``）。
#: PR 档与夜间档共用这一处定义。
MAX_BUDGET_RETRIES = 2

#: 逐条记录相加的计数。
SUMMED = (
    "may_call_sites",
    "covered",
    "flagged",
    "misses",
    "excluded_disputed",
    "listed_callers",
    "registrations",
    "false_callers",
    "false_callers_proven",
)
#: 要钉住的标志：组字段 → 记录字段（组里数“为真”的记录）。
PINNED_FLAGS = {
    "uncertain": "uncertain",
    "honest_uncertain": "honest_uncertain",
    "unguided": "unguided",
}
#: 只报告的标志：lies / bound_lies 永不钉（§4），预算受限不自动钉（§4）。
REPORTED_FLAGS = {
    "lies": "lie",
    "bound_lies": "bound_lie",
    "budget_limited": "budget_limited",
}
#: 要钉住的 grep 字段；``bytes`` 只报告（§4）。
GREP_PINNED = ("hit_lines", "true_lines", "noise_lines")
#: 只报告的计数：门禁标注的 ``refs``（§3 的 2026-12-26 澄清，同门禁记为 info）。
_REFS = "refs"
_UNPINNED_KEYS = frozenset({*REPORTED_FLAGS.values(), "tsa_bytes", _REFS})


@dataclass(frozen=True)
class Record:
    """一次答复的评分记录（RFC-0047 §1）。``case`` 与 ``mode`` 是记录的键。"""

    case: str
    target: Target
    mode: str
    completeness: str
    reasons: tuple[str, ...]
    freshness: str | None
    may_call_sites: int
    covered: int
    flagged: int
    misses: int
    excluded_disputed: int
    lie: bool
    bound_lie: bool
    listed_callers: int
    registrations: int
    false_callers: int
    false_callers_proven: int
    uncertain: bool
    honest_uncertain: bool
    unguided: bool
    budget_limited: bool
    missed: tuple[tuple[str, int], ...]
    false: tuple[tuple[str, str, int], ...]
    grep: GrepCost
    tsa_bytes: int
    #: 真值里只报告的非调用引用（门禁标注的 refs）个数；不必覆盖，也不钉住。
    refs: int
    surface: str = "mcp"

    @property
    def bytes_within_grep(self) -> bool:
        """测试 13 的逐条关系：答复字节不多于 grep 字节（钉布尔值，不钉字节）。"""
        return self.tsa_bytes <= self.grep.bytes


def is_budget_limited(answer: Mapping[str, Any]) -> bool:
    """答复带负载相关的原因（#1923）：值得再问一次，而不是当作结构性结论。"""
    reasons = answer.get("completeness_reasons") or ()
    return any(
        str(r) == _BUDGET_REASON or str(r).endswith(_UNCHECKED_SUFFIX) for r in reasons
    )


def _has_next_step(answer: Mapping[str, Any]) -> bool:
    """顶层或 ``agent_summary`` 的 ``next_step`` 有一处是非空字符串。"""
    summary = answer.get("agent_summary")
    candidates = [answer.get("next_step")]
    if isinstance(summary, Mapping):
        candidates.append(summary.get("next_step"))
    return any(isinstance(step, str) and step.strip() for step in candidates)


def _field_keys(
    answer: Mapping[str, Any], fields: Iterable[str]
) -> set[tuple[str, int]]:
    """指定证据字段里的 ``(file, line)``（与 ``scorer.evidence_keys`` 同一解析）。"""
    return evidence_keys({field: answer.get(field) for field in fields})


def _bound_lie(answer: Mapping[str, Any], uncovered: Sequence[Site]) -> bool:
    """``open_sites.enumerated`` 为真，却有可能调用点既未被覆盖、也不在点名字段里。

    界只覆盖 ``open_sites.fields`` 点名的字段（``callers_open_sites.py:10-12``）：
    只出现在别的证据字段（如 ``excluded_sites``）里的点也会打破它。
    """
    bound = answer.get("open_sites")
    if not isinstance(bound, Mapping) or bound.get("enumerated") is not True:
        return False
    named = _field_keys(answer, [str(f) for f in bound.get("fields") or []])
    return any(site.key() not in named for site in uncovered)


def score_answer(
    answer: Mapping[str, Any],
    sites: Iterable[Site],
    sources: Mapping[str, str],
    *,
    case: str,
    target: Target,
    mode: str,
    grep: GrepCost,
    tsa_bytes: int,
) -> Record:
    """按 §1 给一次答复评分；``sources`` 用于补出缺失的调用方区间（同 ``scorer``）。"""
    sites = tuple(sites)
    may_call = [site for site in sites if site.must_cover]
    # 门禁标注的 refs 引用的正是目标：只覆盖它的调用方不算虚假调用方（§3，2026-12-26）。
    refs = [site for site in sites if site.verdict == REFERENCED]
    rows = answer.get("callers") or []
    # 登记行永不按调用方评分（§1）：去掉后再判覆盖，否则跨过可能调用点的登记行
    # 会掩盖缺失的调用边，也让该点躲过界谎报检查（PR #2164 Codex P2）。
    calls = [row for row in rows if row.get("confidence_tier") != _REGISTRATION]
    result = score({**answer, "callers": calls}, may_call, sources)
    tiers = [row.get("confidence_tier") for row in rows]
    listed = [
        (caller, tier)
        for caller, tier in zip(listed_callers(answer, sources), tiers, strict=True)
        if tier != _REGISTRATION
    ]
    related = [*may_call, *refs]
    false = [(c, t) for c, t in listed if not any(c.covers(s) for s in related)]
    others = _field_keys(answer, [f for f in EVIDENCE_FIELDS if f != _EXCLUDED])
    completeness = str(answer.get("completeness"))
    reasons = tuple(str(r) for r in answer.get("completeness_reasons") or ())
    uncertain = completeness != "complete"
    unguided = uncertain and not _has_next_step(answer)
    bound_lie = _bound_lie(answer, (*result.evidenced, *result.silent))
    evidence = answer.get("source_evidence")
    freshness = evidence.get("freshness") if isinstance(evidence, Mapping) else None
    return Record(
        case=case,
        target=target,
        mode=mode,
        completeness=completeness,
        reasons=reasons,
        freshness=None if freshness is None else str(freshness),
        may_call_sites=len(may_call),
        covered=len(result.listed),
        flagged=len(result.evidenced),
        misses=len(result.silent),
        excluded_disputed=sum(1 for s in result.evidenced if s.key() not in others),
        lie=bool(result.wrong_complete),
        bound_lie=bound_lie,
        listed_callers=len(listed),
        registrations=tiers.count(_REGISTRATION),
        false_callers=len(false),
        false_callers_proven=sum(1 for _c, t in false if t == _PROVEN),
        uncertain=uncertain,
        honest_uncertain=uncertain and not unguided and not bound_lie,
        unguided=unguided,
        budget_limited=is_budget_limited(answer),
        missed=tuple(sorted(site.key() for site in result.silent)),
        false=tuple(sorted((c.file, c.name, c.line) for c, _t in false)),
        grep=grep,
        tsa_bytes=tsa_bytes,
        refs=len(refs),
    )


def record_json(record: Record) -> dict[str, Any]:
    """一条记录的 JSON（§2 的 ``records`` 元素）。"""
    target = record.target
    return {
        "case": record.case,
        "target": {
            "file": target.file,
            "qualified": target.qualified,
            "line": target.line,
        },
        "mode": record.mode,
        "surface": record.surface,
        "completeness": record.completeness,
        "reasons": list(record.reasons),
        "freshness": record.freshness,
        **{key: getattr(record, key) for key in SUMMED},
        **{key: getattr(record, key) for key in PINNED_FLAGS.values()},
        **{key: getattr(record, key) for key in REPORTED_FLAGS.values()},
        "missed": [list(key) for key in record.missed],
        "false": [list(key) for key in record.false],
        "grep": {
            **{k: getattr(record.grep, k) for k in GREP_PINNED},
            "bytes": record.grep.bytes,
        },
        "tsa_bytes": record.tsa_bytes,
        "bytes_within_grep": record.bytes_within_grep,
        _REFS: record.refs,
    }


def pinned_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """记录进基线的部分：去掉只报告的字段（谎报标志、预算受限、字节、refs）。

    字节关系 ``bytes_within_grep`` 留下：字节值不钉，关系钉（测试 13）。
    """
    pinned = {k: v for k, v in record.items() if k not in _UNPINNED_KEYS}
    pinned["grep"] = {k: record["grep"][k] for k in GREP_PINNED}
    return pinned
