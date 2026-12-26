"""导航答案与完整重建基准的逐项比较（#2081 第 2 项的差分门）。

比较项（精确清单）：

调用点
  ``callers``：确定调用方的完整条目（含调用行），按答案顺序。
候选
  ``java_dispatch_sites``（经声明类型的可能分派）、``name_only_sites``（仅同名
  匹配）与 ``unresolved_sites``，都按答案顺序。
完整性
  ``completeness`` 与原因、``caller_count``、各候选列表的总数与截断标记、
  ``truncated`` 与 ``stale``。

列表的多出与缺少按多重集计；元素相同而顺序不同时单列 ``order``。不参与比较的
只有说明文字、耗时与随快照变化的诊断字段（``next_step``、``agent_summary``、
``answer_etag`` 等）。
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

#: 失败信息的首行；其后是差异的 JSON。
HEADER = "#2081 indexed navigation differs from the full-rebuild oracle:\n"

#: 比较项 -> 答案中的列表字段。
_LISTS = {
    "call_sites": "callers",
    "dispatch_candidates": "java_dispatch_sites",
    "name_only_candidates": "name_only_sites",
    "unresolved_sites": "unresolved_sites",
}
#: 完整性：判定、原因与各列表的总数和截断标记。
_COMPLETENESS = (
    "completeness",
    "completeness_reasons",
    "caller_count",
    "java_dispatch_sites_total",
    "java_dispatch_sites_truncated",
    "name_only_sites_total",
    "name_only_sites_truncated",
    "unresolved_sites_total",
    "truncated",
    "stale",
)


def _key(item: Any) -> str:
    return json.dumps(item, sort_keys=True)


def _list_difference(answer: list[Any], oracle: list[Any]) -> dict[str, Any]:
    extra = Counter(map(_key, answer)) - Counter(map(_key, oracle))
    missing = Counter(map(_key, oracle)) - Counter(map(_key, answer))
    found: dict[str, Any] = {}
    if extra:
        found["only_in_answer"] = [json.loads(k) for k in sorted(extra.elements())]
    if missing:
        found["only_in_oracle"] = [json.loads(k) for k in sorted(missing.elements())]
    if not found and answer != oracle:
        found["order"] = {"answer": answer, "oracle": oracle}
    return found


def navigation_differences(
    answer: dict[str, Any], oracle: dict[str, Any]
) -> dict[str, Any]:
    """一个答案与基准答案的全部差异；相同时为空字典。"""
    found: dict[str, Any] = {}
    for item, field in _LISTS.items():
        diff = _list_difference(answer.get(field) or [], oracle.get(field) or [])
        if diff:
            found[item] = diff
    completeness = {
        key: {"answer": answer.get(key), "oracle": oracle.get(key)}
        for key in _COMPLETENESS
        if answer.get(key) != oracle.get(key)
    }
    if completeness:
        found["completeness"] = completeness
    return found


def check_against_oracle(
    answers: dict[tuple[str, str], dict[str, Any]],
    oracle: dict[str, dict[str, Any]],
) -> None:
    """每个（入口，查询）的答案都须等于该查询的基准；否则失败并列出全部差异。

    入口之间从不互相比较：两个入口给出同一个旧答案时照样失败。
    """
    differences = {}
    for (surface, query), answer in sorted(answers.items()):
        diff = navigation_differences(answer, oracle[query])
        if diff:
            differences[f"{surface} {query}"] = diff
    if differences:
        raise AssertionError(HEADER + json.dumps(differences, indent=1, sort_keys=True))
