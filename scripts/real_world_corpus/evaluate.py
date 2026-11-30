"""对一次命令结果做行为断言。

语料检查使用「存在」和「至少」，不把调用边条数钉死。
本模块返回的失败原因由单元测试用精确相等锁定。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

_TRACEBACK = "Traceback (most recent call last)"
_NAME_KEYS = {"name", "symbol", "function_name", "method"}


@dataclass
class CommandResult:
    """一次命令的捕获结果。"""

    exit_code: int | None
    stdout: str
    stderr: str
    elapsed_seconds: float
    timed_out: bool
    payload: dict[str, Any] | None
    budget_seconds: float
    is_error: bool | None = None
    protocol_error: bool = False


def parse_payload(stdout: str) -> dict[str, Any] | None:
    """从 stdout 取出 JSON 对象。前面的日志行会被跳过。"""
    text = stdout.strip()
    if not text:
        return None
    try:
        value: Any = json.loads(text)
    except json.JSONDecodeError:
        value = _first_object(text)
    if isinstance(value, dict):
        return value
    return None


def evaluate(result: CommandResult, expect: dict[str, Any]) -> list[str]:
    """返回失败原因。空列表表示通过。"""
    reasons: list[str] = []
    blob = f"{result.stdout}\n{result.stderr}"
    if expect.get("no_traceback", True) and _TRACEBACK in blob:
        reasons.append("python traceback")
    over = result.timed_out or result.elapsed_seconds > result.budget_seconds
    if expect.get("within_budget", True) and over:
        reasons.append("exceeded time budget")
    if "exit_code" in expect and result.exit_code != expect["exit_code"]:
        reasons.append(f"exit code {result.exit_code}")
    verdict = _primary_verdict(result.payload)
    if verdict in (expect.get("verdict_not_in") or []):
        reasons.append(f"verdict {verdict}")
    if expect.get("success") is True and not _success(result.payload):
        reasons.append("success is not true")
    # 只看顶层 completeness。source_evidence.reason 可以另有自己的值。
    if "completeness" in expect:
        actual = (
            result.payload.get("completeness")
            if isinstance(result.payload, dict)
            else None
        )
        if actual != expect["completeness"]:
            reasons.append(f"completeness {actual}")
    if "callers_at_least" in expect:
        minimum = int(expect["callers_at_least"])
        if _caller_total(result) < minimum:
            reasons.append("callers below minimum")
    for name in expect.get("names_present") or []:
        if not _name_present(result, str(name)):
            reasons.append(f"missing name: {name}")
    lowered = blob.lower()
    for phrase in expect.get("phrases_present") or []:
        if str(phrase).lower() not in lowered:
            reasons.append(f"missing phrase: {phrase}")
    for phrase in expect.get("phrases_absent") or []:
        if str(phrase).lower() in lowered:
            reasons.append(f"forbidden phrase: {phrase}")
    for field, value in (expect.get("field_equals") or {}).items():
        actual = _field_values(result.payload, str(field))
        if not actual:
            reasons.append(f"missing field {field}")
        elif any(item != value for item in actual):
            reasons.append(f"{field} mismatch")
    if "is_error" in expect:
        if result.protocol_error:
            reasons.append("jsonrpc error")
        elif result.is_error is not expect["is_error"]:
            shown = "true" if result.is_error else "false"
            reasons.append(f"isError is {shown}")
    return reasons


def _first_object(text: str) -> Any:
    start = text.find("{")
    while start != -1:
        try:
            return json.loads(text[start:])
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
    return None


def _primary_verdict(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    verdict = payload.get("verdict")
    if isinstance(verdict, str):
        return verdict
    summary = payload.get("agent_summary")
    if isinstance(summary, dict) and isinstance(summary.get("verdict"), str):
        return str(summary["verdict"])
    return None


def _success(payload: dict[str, Any] | None) -> bool:
    return isinstance(payload, dict) and payload.get("success") is True


def _caller_total(result: CommandResult) -> int:
    payload = result.payload
    if isinstance(payload, dict) and isinstance(payload.get("caller_count"), int):
        return int(payload["caller_count"])
    if isinstance(payload, dict) and isinstance(payload.get("callers"), list):
        return len(payload["callers"])
    nested = _ints_named(payload, "caller_count")
    if nested:
        return nested[0]
    lists = _lists_named(payload, "callers")
    if lists:
        return len(lists[0])
    match = re.search(r'"caller_count"\s*:\s*(\d+)', result.stdout)
    if match:
        return int(match.group(1))
    return 0


def _name_present(result: CommandResult, name: str) -> bool:
    if isinstance(result.payload, dict):
        # 结构化响应里的 query / next_step 会回显请求名，不能当成命中。
        return _walk_names(result.payload, name)
    pattern = rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])"
    return re.search(pattern, result.stdout) is not None


_ECHO_KEYS = {"query", "next_step", "summary_line", "reason", "completeness_reason"}


def _walk_names(obj: Any, name: str) -> bool:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in _ECHO_KEYS:
                continue
            if isinstance(value, str) and key in _NAME_KEYS and value == name:
                return True
            if isinstance(value, str) and key == "signature":
                pattern = rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])"
                if re.search(pattern, value):
                    return True
            if _walk_names(value, name):
                return True
        return False
    if isinstance(obj, list):
        return any(_walk_names(item, name) for item in obj)
    return False


def _ints_named(obj: Any, field: str) -> list[int]:
    found: list[int] = []
    if isinstance(obj, dict):
        value = obj.get(field)
        if isinstance(value, int) and not isinstance(value, bool):
            found.append(value)
        for child in obj.values():
            found.extend(_ints_named(child, field))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_ints_named(item, field))
    return found


def _lists_named(obj: Any, field: str) -> list[list[Any]]:
    found: list[list[Any]] = []
    if isinstance(obj, dict):
        value = obj.get(field)
        if isinstance(value, list):
            found.append(value)
        for child in obj.values():
            found.extend(_lists_named(child, field))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_lists_named(item, field))
    return found


def _field_values(obj: Any, field: str) -> list[Any]:
    found: list[Any] = []
    if isinstance(obj, dict):
        if field in obj:
            found.append(obj[field])
        for child in obj.values():
            found.extend(_field_values(child, field))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_field_values(item, field))
    return found
