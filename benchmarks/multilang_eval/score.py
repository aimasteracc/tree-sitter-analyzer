"""从 MCP JSON 里取出调用者，并对照手写标注算精确率、召回和信任分。"""

from __future__ import annotations

from typing import Any


def bytes_per_correct_caller(response_bytes: int, true_positives: int) -> float | None:
    """同一次查询的字节数除以这次答对的调用者个数。

    分母若是别的查询的真阳性，这个比值会把一次回答的成本摊到更多调用者上。
    """
    if true_positives <= 0:
        return None
    return response_bytes / true_positives


def search_hit(payload: dict[str, Any] | None, needle: str, *, field: str) -> bool:
    """命中必须出现在 ``results`` 的字段里。顶层 ``query`` 会回显请求，不算命中。"""
    if not payload or payload.get("verdict") == "NOT_FOUND":
        return False
    results = payload.get("results")
    if not isinstance(results, list):
        return False
    for item in results:
        if isinstance(item, dict):
            value = item.get(field)
            if isinstance(value, str) and needle in value:
                return True
    return False


def percentile(values: list[float], fraction: float) -> float | None:
    """线性插值分位。空样本返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * fraction
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def _leaf_name(value: str) -> str:
    text = value.strip()
    if "::" in text:
        text = text.split("::")[-1]
    if "." in text:
        text = text.split(".")[-1]
    return text


def _item_name(item: Any) -> str | None:
    if isinstance(item, str) and item.strip():
        return _leaf_name(item)
    if isinstance(item, dict):
        for key in ("name", "caller", "callee", "function_name", "symbol"):
            raw = item.get(key)
            if isinstance(raw, str) and raw.strip():
                return _leaf_name(raw)
    return None


def listed_names(payload: dict[str, Any] | None, key: str) -> list[str]:
    """取出 callers 或 callees 列表里的函数名。"""
    if not payload:
        return []
    items = payload.get(key)
    if not isinstance(items, list):
        return []
    names: list[str] = []
    for item in items:
        name = _item_name(item)
        if name:
            names.append(name)
    return names


def mentioned_names(payload: dict[str, Any] | None) -> set[str]:
    """回答里任何 ``caller`` 字段，含未解析/仅名字的位点。"""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            raw = node.get("caller")
            if isinstance(raw, str) and raw.strip():
                found.add(_leaf_name(raw))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(payload)
    return found


def completeness_of(payload: dict[str, Any] | None) -> str | None:
    if not payload:
        return None
    value = payload.get("completeness")
    return str(value) if isinstance(value, str) else None


def is_refusal(payload: dict[str, Any] | None, *, is_error: bool) -> bool:
    """工具明确说自己不知道、没找到或证据不够。没有响应不是拒绝。"""
    if payload is None:
        return False
    if is_error:
        return True
    if payload.get("success") is False:
        return True
    verdict = str(payload.get("verdict") or "")
    if verdict in {"NOT_FOUND", "ERROR", "INSUFFICIENT_EVIDENCE"}:
        return True
    code = str(payload.get("error_code") or payload.get("error_type") or "")
    if code in {"NOT_FOUND", "INSUFFICIENT_EVIDENCE", "INDEX_NOT_READY", "UNSUPPORTED"}:
        return True
    return completeness_of(payload) in {"incomplete", "unknown"}


def score_names(
    payload: dict[str, Any] | None,
    expected: set[str],
    *,
    key: str,
    is_error: bool,
) -> dict[str, Any]:
    """一次查询的集合差、以及「声称完整时是否正好说对」。"""
    reported = set(listed_names(payload, key))
    count = payload.get(f"{key[:-1]}_count") if payload else None
    if key == "callers":
        count = payload.get("caller_count") if payload else None
    elif key == "callees":
        count = payload.get("callee_count") if payload else None
    blind = isinstance(count, int) and count > 0 and not reported
    tp = reported & expected
    fp = reported - expected
    fn = expected - reported
    exact = reported == expected and not blind
    completeness = completeness_of(payload)
    truncated = bool(payload.get("truncated")) if payload else False
    claimed = completeness == "complete" and not is_error
    lie = bool(claimed and (not exact or truncated))
    refusal = is_refusal(payload, is_error=is_error) and not claimed
    silent_wrong = (
        not claimed
        and not refusal
        and not blind
        and not exact
        and payload is not None
        and not is_error
    )
    return {
        "expected": sorted(expected),
        "reported": sorted(reported),
        "tp": len(tp),
        "fp": len(fp),
        "fn": len(fn),
        "exact": exact,
        "completeness": completeness,
        "truncated": truncated,
        "claimed_complete": claimed,
        "lie": lie,
        "refusal": refusal,
        "silent_wrong": silent_wrong,
        "extractor_blind": blind,
        "next_step": bool(
            payload
            and (
                payload.get("next_step")
                or (payload.get("agent_summary") or {}).get("next_step")
            )
        ),
    }


def micro(rows: list[dict[str, Any]]) -> dict[str, float | int | None]:
    """多道查询合成一个精确率、召回率和信任分。"""
    tp = sum(int(row["tp"]) for row in rows)
    fp = sum(int(row["fp"]) for row in rows)
    fn = sum(int(row["fn"]) for row in rows)
    claims = [row for row in rows if row["claimed_complete"]]
    correct_claims = [row for row in claims if row["exact"] and not row["truncated"]]
    return {
        "queries": len(rows),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": (tp / (tp + fp)) if (tp + fp) else None,
        "recall": (tp / (tp + fn)) if (tp + fn) else None,
        "exact_queries": sum(1 for row in rows if row["exact"]),
        "complete_claims": len(claims),
        "correct_complete_claims": len(correct_claims),
        "lies": sum(1 for row in rows if row["lie"]),
        "refusals": sum(1 for row in rows if row["refusal"]),
        "silent_wrongs": sum(1 for row in rows if row["silent_wrong"]),
        "trust_score": (len(correct_claims) / len(claims)) if claims else None,
    }
