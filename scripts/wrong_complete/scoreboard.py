"""信任记分板（RFC-0047）：把 ``nav action=callers`` 的答复变成可钉住的数字。

每个答复一条记录（§1 的字段，单条记录的评分在 ``scoreboard_record.py``，经本模块
导出），按仓库 × 语言聚合成组，与按档位存放的基线
``scoreboard_baseline/<tier>.json`` 精确比较，并输出一张 Markdown 表。评分复用
``scorer.py``（不改动）；grep 成本只在 ``grep_cost.py`` 定义。

本模块**不导入** ``tree_sitter_analyzer``：``tsa_bytes`` 由调用方量好传入。夜间板由各矩阵
作业的组 JSON 合并，所以钉住、比较、渲染另有 JSON 形式（``*_json``）。不分测试 / 非测试
路径、不用与答复无关的调用方区间、不量紧凑答复（RFC-0047 “Resolved questions” 4、6、7）。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from scripts.wrong_complete.scoreboard_record import (
    GREP_PINNED,
    MAX_BUDGET_RETRIES,
    PINNED_FLAGS,
    REPORTED_FLAGS,
    SUMMED,
    Record,
    is_budget_limited,
    pinned_record,
    record_json,
    score_answer,
)

__all__ = [
    "COUNT_KEYS",
    "MAX_BUDGET_RETRIES",
    "MEASURED_LABELS",
    "MEASURED_ORACLE",
    "UNMEASURED",
    "Board",
    "Group",
    "Record",
    "board_json",
    "compare",
    "compare_json",
    "group_json",
    "is_budget_limited",
    "parity_shape",
    "pin",
    "pin_json",
    "pinned_totals",
    "record_json",
    "render_json",
    "render_markdown",
    "restrict",
    "score_answer",
]

SCHEMA = "tsa-trust-scoreboard/1"
#: 组的状态（§2）。发布档的 ``fixture_only`` 在阶段 3 加入。
MEASURED_ORACLE = "measured_oracle"
#: 夜间档的 hono / zod：用门禁的版本化标注评分（§3）。
MEASURED_LABELS = "measured_labels"
UNMEASURED = "unmeasured"

_VERDICTS = ("complete", "incomplete", "unknown")
#: nav 答复只带这三种新鲜度（``relation_freshness.py:247-279``），从不写“新鲜”。
_FRESHNESS = ("unknown", "stale", "missing")
#: 棘轮字段（§4）：变多是回退，变少要重钉。
_RATCHET = (
    "misses",
    "false_callers",
    "false_callers_proven",
    "excluded_disputed",
    "unguided",
)
#: 组 JSON 里的全部计数（未测量的组全部为 ``null``）。
COUNT_KEYS = (
    "answers",
    "verdicts",
    "freshness",
    *SUMMED,
    *PINNED_FLAGS,
    *REPORTED_FLAGS,
    "grep",
    "tsa_bytes",
)


@dataclass(frozen=True)
class Group:
    """一个仓库 × 语言的记录组；``unmeasured`` 组没有记录。"""

    repo: str
    language: str
    status: str
    truth_kind: str | None
    truth_source: str | None
    records: tuple[Record, ...] = ()

    @property
    def label(self) -> str:
        """消息与表格里的组名。"""
        return f"{self.repo}/{self.language}"


@dataclass(frozen=True)
class Board:
    """一个档位（``pr`` / ``nightly`` / ``release``）的记分板。"""

    tier: str
    groups: tuple[Group, ...]
    tsa_commit: str | None = None


# --- JSON：组、板、基线 -----------------------------------------------------------


def _tally(values: Iterable[str | None], keys: Sequence[str]) -> dict[str, int]:
    counts = dict.fromkeys(keys, 0)
    for value in values:
        name = "absent" if value is None else value
        counts[name] = counts.get(name, 0) + 1
    return counts


def pinned_totals(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """组里要钉住的合计，只由记录（完整或已钉的 JSON 形式）推出。"""
    return {
        "answers": len(records),
        "verdicts": _tally((r["completeness"] for r in records), _VERDICTS),
        "freshness": _tally((r["freshness"] for r in records), _FRESHNESS),
        **{key: sum(int(r[key]) for r in records) for key in SUMMED},
        **{key: sum(1 for r in records if r[f]) for key, f in PINNED_FLAGS.items()},
        "grep": {k: sum(int(r["grep"][k]) for r in records) for k in GREP_PINNED},
    }


def _group_header(group: Group) -> dict[str, Any]:
    truth = None
    if group.truth_kind is not None:
        truth = {"kind": group.truth_kind, "source": group.truth_source}
    return {
        "repo": group.repo,
        "language": group.language,
        "status": group.status,
        "truth": truth,
    }


def group_json(
    group: Group, records: Sequence[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """一组的 JSON（§2）；``unmeasured`` 组的计数全部为 ``null``，绝不写 0。

    ``records``（记录 JSON）给出时代替 ``group.records``：夜间档的记录随 judge 行写下。
    """
    header = _group_header(group)
    if group.status == UNMEASURED:
        return {
            **header,
            **dict.fromkeys(COUNT_KEYS),
            "parity_mismatches": None,
            "records": [],
        }
    if records is None:
        records = [record_json(r) for r in group.records]
    totals = pinned_totals(records)
    reported = {
        key: sum(1 for r in records if r[f]) for key, f in REPORTED_FLAGS.items()
    }
    grep = {**totals.pop("grep"), "bytes": sum(r["grep"]["bytes"] for r in records)}
    return {
        **header,
        **totals,
        **reported,
        "grep": grep,
        "tsa_bytes": sum(r["tsa_bytes"] for r in records),
        "parity_mismatches": None,
        "records": records,
    }


def board_json(board: Board) -> dict[str, Any]:
    """整张板的 JSON（夜间 / 发布档上传为 artifact）。"""
    return {
        "schema": SCHEMA,
        "tier": board.tier,
        "tsa_commit": board.tsa_commit,
        "groups": [group_json(group) for group in board.groups],
    }


def _pinned_group(group: Mapping[str, Any]) -> dict[str, Any]:
    header = {k: group[k] for k in ("repo", "language", "status", "truth")}
    if group["status"] == UNMEASURED:
        return {**header, "records": []}
    records = [pinned_record(r) for r in group["records"]]
    return {**header, **pinned_totals(records), "records": records}


def pin(board: Board) -> dict[str, Any]:
    """基线（§4）：除字节外的全部计数与身份列表；违反不靠基线的规则的板拒绝钉住。"""
    return pin_json(board_json(board))


def pin_json(board: Mapping[str, Any]) -> dict[str, Any]:
    """``pin`` 的 JSON 形式：``board`` 是 ``board_json`` 的输出或读回的同形 JSON。"""
    groups = board["groups"]
    if refused := [m for g in groups for m in invariant_messages(g)]:
        raise ValueError("never pinned: " + "; ".join(refused))
    return {
        "schema": SCHEMA,
        "tier": board["tier"],
        "groups": [_pinned_group(g) for g in groups],
    }


def restrict(baseline: Mapping[str, Any], cases: Iterable[str]) -> dict[str, Any]:
    """只留 ``cases`` 的已钉记录，组合计由这些记录重算；没有记录的组去掉。"""
    wanted = frozenset(cases)
    groups = []
    for group in baseline["groups"]:
        records = [r for r in group["records"] if r["case"] in wanted]
        if records:
            groups.append({**group, **pinned_totals(records), "records": records})
    return {**baseline, "groups": groups}


# --- compare()：板 vs 基线（§4） --------------------------------------------------

#: 必须与基线相等的组字段（变化即失败，在同一 PR 里重钉并写一行理由）。
_EXACT = (
    "answers",
    "verdicts",
    "freshness",
    "may_call_sites",
    "covered",
    "flagged",
    "listed_callers",
    "registrations",
    "uncertain",
    "honest_uncertain",
)
_QUIET = "re-run on a quiet runner"
#: 记录的字节关系字段（tsa_bytes <= grep.bytes）；字节值本身不钉（§4）。
_RELATION = "bytes_within_grep"


def _label(group: Mapping[str, Any]) -> str:
    return f"{group['repo']}/{group['language']}"


def _structural(label: str, records: Sequence[Mapping[str, Any]]) -> list[str]:
    return [
        f"{label} {r['case']}/{r['mode']}: covered {r['covered']} + flagged {r['flagged']}"
        f" + misses {r['misses']} != may_call_sites {r['may_call_sites']} (scorer defect)"
        for r in records
        if r["covered"] + r["flagged"] + r["misses"] != r["may_call_sites"]
    ]


def invariant_messages(group: Mapping[str, Any]) -> list[str]:
    """不靠基线、每一档都成立的规则（§4）；有违例的组永不钉住，未测量的组不查。"""
    if group["status"] == UNMEASURED:
        return []
    label, records = _label(group), group["records"]
    messages = [
        f"{label} {key} == {group[key]}: must be 0, never pinned"
        for key in ("lies", "bound_lies")
        if group[key]
    ]
    if stale := group["freshness"].get("stale", 0):
        messages.append(
            f"{label} freshness.stale == {stale}: must be 0"
            " (the index was built from the scored checkout: harness defect)"
        )
    if not records:
        messages.append(f"{label}: measured group has no records: nothing was measured")
    return [*_structural(label, records), *messages]


def _ratchet(
    label: str, group: Mapping[str, Any], pinned: Mapping[str, Any]
) -> list[str]:
    messages = []
    for key in _RATCHET:
        got, was = group[key], pinned[key]
        if got > was:
            messages.append(
                f"{label} {key} regressed {was}→{got}:"
                " each new identity needs an owner-approved verdict"
            )
        elif got < was:
            messages.append(f"{label} {key} improved {was}→{got}: re-pin")
    return messages


def _exact(
    label: str, group: Mapping[str, Any], pinned: Mapping[str, Any]
) -> list[str]:
    budget = group["budget_limited"]
    pairs = [(key, group[key], pinned[key]) for key in _EXACT]
    pairs += [(f"grep.{k}", group["grep"][k], pinned["grep"][k]) for k in GREP_PINNED]
    return [
        f"{label} {key} changed {was}→{got}: re-pin with a one-line reason"
        + (
            f" ({budget} budget-limited: {_QUIET})"
            if key == "verdicts" and budget
            else ""
        )
        for key, got, was in pairs
        if got != was
    ]


def _records(
    label: str,
    records: Sequence[Mapping[str, Any]],
    pinned: Sequence[Mapping[str, Any]],
) -> list[str]:
    expected = {(r["case"], r["mode"]): r for r in pinned}
    actual = {(r["case"], r["mode"]): r for r in records}
    messages = [
        f"{label} {c}/{m}: pinned record missing from the board"
        for c, m in expected
        if (c, m) not in actual
    ]
    for (case, mode), record in actual.items():
        want = expected.get((case, mode))
        if want is None:
            messages.append(f"{label} {case}/{mode}: record missing from the baseline")
            continue
        got = pinned_record(record)
        quiet = f" (budget-limited: {_QUIET})" if record["budget_limited"] else ""
        messages += [
            _record_message(f"{label} {case}/{mode}", key, want.get(key), got.get(key))
            + quiet
            for key in [*got, *(k for k in want if k not in got)]
            if got.get(key) != want.get(key)
        ]
    return messages


def _record_message(where: str, key: str, want: Any, got: Any) -> str:
    """一条记录的一个字段变了；字节关系翻转单独成句（测试 13，要求重钉）。"""
    if key == _RELATION:
        return f"{where} bytes relation changed {json.dumps(want)}→{json.dumps(got)}: re-pin"
    return f"{where} {key}: pinned {want!r}, got {got!r}"


def _compare_group(
    label: str, group: Mapping[str, Any], pinned: Mapping[str, Any]
) -> list[str]:
    header = ("status", "truth")
    if any(group[key] != pinned.get(key) for key in header):
        was = [pinned.get(key) for key in header]
        return [f"{label} status/truth changed {was}→{[group[k] for k in header]}"]
    if group["status"] == UNMEASURED:
        return []
    return [
        *invariant_messages(group),
        *_ratchet(label, group, pinned),
        *_exact(label, group, pinned),
        *_records(label, group["records"], pinned["records"]),
    ]


def compare(board: Board, baseline: Mapping[str, Any]) -> list[str]:
    """板与基线的差异，每条违例一条消息；空列表即通过（§4）。

    ``lies`` / ``bound_lies`` 只看板（基线里即使写了也不采信）；字节值只报告不比较，
    逐条记录的字节关系 ``bytes_within_grep`` 照常比较。
    """
    return compare_json(board_json(board), baseline)


def compare_json(board: Mapping[str, Any], baseline: Mapping[str, Any]) -> list[str]:
    """``compare`` 的 JSON 形式（夜间档：板由各组的 JSON 合并而来）。"""
    actual = {_label(g): g for g in board["groups"]}
    pinned = {_label(g): g for g in baseline.get("groups") or []}
    messages = [
        f"{label}: pinned group missing from the board"
        for label in pinned
        if label not in actual
    ]
    messages += [
        f"{label}: group missing from the baseline"
        for label in actual
        if label not in pinned
    ]
    unmeasured = sorted(k for k, g in actual.items() if g["status"] == UNMEASURED)
    was = sorted(k for k, g in pinned.items() if g["status"] == UNMEASURED)
    if unmeasured != was:
        messages.append(f"unmeasured groups changed {was}→{unmeasured}")
    for label, group in actual.items():
        if label in pinned:
            messages += _compare_group(label, group, pinned[label])
    return messages


# --- Markdown（§6） ---------------------------------------------------------------

_COLUMNS = (
    "repo",
    "language",
    "status",
    "truth source",
    "answers",
    "complete / incomplete / unknown",
    "may-call sites",
    "covered / flagged / **misses**",
    "**lies**",
    "**false callers** (proven)",
    "honest / uncertain",
    "grep hit lines (noise)",
    "TSA bytes",
    "grep bytes",
    "relation",
)
READING_RULE = (
    "Reading rule: *lies* must be 0. *Misses* are grep-findable call sites the answer"
    " neither listed nor named; each one is a reason to grep. *False callers* are listed"
    " callers that only call something else. *Honest / uncertain* says how many"
    ' non-`complete` answers kept the uncertainty contract. "unmeasured" means no truth'
    " exists for that group; it is never a pass. The bytes relation compares the full"
    " answer with `grep -C1` output only."
)


def _cells(group: Mapping[str, Any]) -> list[str]:
    head = [group["repo"], group["language"], group["status"]]
    if group["status"] == UNMEASURED:
        return [*head, *[UNMEASURED] * (len(_COLUMNS) - len(head))]
    verdicts, grep = group["verdicts"], group["grep"]
    tsa, grep_bytes = group["tsa_bytes"], grep["bytes"]
    return [
        *head,
        str((group["truth"] or {}).get("source")),
        str(group["answers"]),
        " / ".join(str(verdicts[v]) for v in _VERDICTS),
        str(group["may_call_sites"]),
        f"{group['covered']} / {group['flagged']} / {group['misses']}",
        str(group["lies"]),
        f"{group['false_callers']} ({group['false_callers_proven']})",
        f"{group['honest_uncertain']} / {group['uncertain']}",
        f"{grep['hit_lines']} ({grep['noise_lines']})",
        str(tsa),
        str(grep_bytes),
        "TSA <= grep" if tsa <= grep_bytes else "TSA > grep",
    ]


def _identities(groups: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = []
    for group in groups:
        for r in group["records"]:
            where = f"- {_label(group)} {r['case']}/{r['mode']}"
            lines += [f"{where} missed {f}:{n}" for f, n in r["missed"]]
            lines += [f"{where} false {f}:{n} {name}" for f, name, n in r["false"]]
    return lines or ["- none"]


def render_markdown(board: Board) -> str:
    """表格 + 读法 + 非零身份列表（失败消息即此文本，红灯自己说明原因）。"""
    return render_json(board_json(board))


def render_json(board: Mapping[str, Any]) -> str:
    """``render_markdown`` 的 JSON 形式（夜间档的运行摘要）。"""
    groups = board["groups"]
    rows = [_COLUMNS, ("---",) * len(_COLUMNS), *(_cells(g) for g in groups)]
    table = ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(
        [
            *table,
            "",
            READING_RULE,
            "",
            "Missed and false identities:",
            *_identities(groups),
        ]
    )


# --- CLI↔MCP 一致性投影（一处定义） -----------------------------------------------


def parity_shape(answer: Mapping[str, Any]) -> tuple[Any, ...]:
    """两次答复“相同”的投影：判定、原因、调用方 ``(file, name)``、名字匹配点 ``(file, line)``。

    已知答案语料的 #1798 断言与发布档的 CLI↔MCP 一致性检查共用这一处定义。
    """
    return (
        answer["completeness"],
        tuple(answer.get("completeness_reasons") or ()),
        tuple(sorted((c["file"], c["name"]) for c in answer.get("callers") or [])),
        tuple(
            sorted((s["file"], s["line"]) for s in answer.get("name_only_sites") or [])
        ),
    )
