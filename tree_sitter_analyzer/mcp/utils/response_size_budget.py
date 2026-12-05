"""项目级 MCP JSON 的总字节预算（#2007）。

pi 在 20480 字节处从中间截断工具文本。各动作已有按列表的 ``max_*``，
但没有总大小标记，默认项目级回答会把枢纽函数和热力图裁掉。

这里只在序列化边界裁剪：分析总数保持原值，已列出的计数改成裁剪后的长度。
先丢掉嵌套的大列表，再从低优先级列表的尾部缩短。字节数按服务器补完
``summary_line`` / ``agent_summary`` 之后的 JSON 计算。调用方把某个 ``max_*``
提到默认值以上时不裁行，只在仍然超过预算时附上 ``output_budget``。JSON 仍是
唯一线路格式。
"""

from __future__ import annotations

import copy
import json
from typing import Any

# pi 的 MCP_OUTPUT_MAX_BYTES。按服务器 _json_dumps（indent=2）的 UTF-8 字节计。
MCP_OUTPUT_MAX_BYTES = 20 * 1024

# 嵌套明细：父级条目（枢纽、文件热度、死函数）留下，这些列表删掉。
_NESTED_OMIT_KEYS = frozenset(
    {
        "caller_files",
        "dead_callees",
        "top_functions",
        "top_targets",
        "decision_points",
    }
)

# 尾部可缩短的列表。靠后的是摘要里更值得留下的部分（枢纽、可能的死代码）。
# 第三项是非激进裁剪时至少保留的条数。
_SHRINK_STEPS: tuple[tuple[str, str, int], ...] = (
    ("list", "propagation_chains", 0),
    ("dict", "files_at_risk", 5),
    ("list", "entry_points", 3),
    ("list", "module_coupling", 0),
    ("list", "unused_imports", 5),
    ("list", "unreferenced_variables", 5),
    ("list", "results", 3),
    ("list", "dead_functions", 8),
    ("list", "gaps", 8),
    ("list", "functions", 10),
    ("list", "file_heatmaps", 8),
    ("list", "dead_code", 5),
    ("list", "possibly_dead", 5),
    ("list", "possibly_dead_functions", 5),
    ("list", "hub_functions", 8),
)

# 激进裁剪时仍留下一条，避免只剩一个丢掉枢纽的头。
_KEEP_HEAD = frozenset({"hub_functions", "possibly_dead", "possibly_dead_functions"})

_OVERVIEW_NOTE = (
    "Default JSON is capped at 20480 bytes; raise max_entry_points, max_hubs, "
    "max_dead, or max_coupled_files to list more, and a body over that cap sets "
    "output_budget.exceeded."
)
_HEATMAP_NOTE = (
    "Default JSON is capped at 20480 bytes; raise max_files to keep more "
    "file_heatmaps, and a body over that cap sets output_budget.exceeded."
)
_DEAD_NOTE = (
    "Default JSON is capped at 20480 bytes; raise max_dead, max_imports, or "
    "max_variables to list more, and a body over that cap sets "
    "output_budget.exceeded."
)
_UNREACHABLE_NOTE = (
    "Default JSON is capped at 20480 bytes; raise max_files to scan further, "
    "and a body over that cap sets output_budget.exceeded."
)
_TEST_GAP_NOTE = (
    "Default JSON is capped at 20480 bytes; raise max_gaps or max_files to "
    "list more gaps, and a body over that cap sets output_budget.exceeded."
)
_BLAST_NOTE = (
    "Default JSON is capped at 20480 bytes. Totals stay exact; re-query one "
    "function with nav action=impact mode=function_impact for its callers."
)

# 剖面对应门面工具名。信封里的 summary_line 用这个名字，计量必须一致。
_PROFILE_TOOL_NAME = {
    "overview": "health",
    "heatmap": "health",
    "dead": "health",
    "unreachable": "health",
    "test_gap": "health",
    "blast_radius": "nav",
}

# 列表缩短后要跟着改的「已列出」计数。分析总数（total_* / gap_count）不动。
_LISTED_FIELDS = {
    "unused_imports": ("stats", "unused_imports_listed"),
    "unreferenced_variables": ("stats", "unreferenced_variables_listed"),
    "dead_functions": ("stats", "dead_functions_listed"),
    "gaps": ("", "returned_gaps"),
}

# 各动作的默认 max_*。只有调用方传入严格更大的值才算主动加长列表。
_PROFILES: dict[str, dict[str, Any]] = {
    "overview": {
        "defaults": {
            "max_entry_points": 30,
            "max_hubs": 20,
            "max_dead": 20,
            "max_coupled_files": 15,
        },
        "note": _OVERVIEW_NOTE,
    },
    "heatmap": {"defaults": {"max_files": 200}, "note": _HEATMAP_NOTE},
    "dead": {
        "defaults": {"max_dead": 50, "max_imports": 50, "max_variables": 50},
        "note": _DEAD_NOTE,
    },
    "unreachable": {"defaults": {"max_files": 500}, "note": _UNREACHABLE_NOTE},
    "test_gap": {
        "defaults": {"max_files": 1000, "max_gaps": 50},
        "note": _TEST_GAP_NOTE,
    },
    "blast_radius": {"defaults": {}, "note": _BLAST_NOTE},
}


def mcp_response_bytes(payload: Any) -> int:
    """服务器实际下发的 UTF-8 字节数，与 ``_json_dumps`` 相同。"""
    return len(json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"))


def apply_response_size_budget(
    payload: dict[str, Any],
    *,
    profile: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按剖面裁到 20480 字节，或在调用方加长 ``max_*`` 时只打超额标记。

    不修改 ``payload``。未超过预算时返回原对象。
    """
    if profile not in _PROFILES:
        raise ValueError(f"unknown response budget profile: {profile}")
    size = _wire_bytes(payload, profile)
    if size is None or size <= MCP_OUTPUT_MAX_BYTES:
        return payload
    if _caller_raised_cap(profile, arguments):
        noted = dict(payload)
        noted["output_budget"] = {
            "limit_bytes": MCP_OUTPUT_MAX_BYTES,
            "exceeded": True,
        }
        return noted
    return _trim(payload, profile)


def _wire_bytes(payload: Any, profile: str) -> int | None:
    """下发字节数，含服务器随后补上的 summary_line 和 agent_summary。"""
    try:
        from ..server_utils.error_recovery import ensure_canonical_success_envelope

        sent = ensure_canonical_success_envelope(
            _PROFILE_TOOL_NAME[profile], copy.deepcopy(payload)
        )
        return mcp_response_bytes(sent)
    except (TypeError, ValueError, KeyError):
        return None


def _caller_raised_cap(profile: str, arguments: dict[str, Any] | None) -> bool:
    """调用方是否把该剖面的某个 ``max_*`` 设得比默认更大。"""
    if not arguments:
        return False
    defaults: dict[str, int] = _PROFILES[profile]["defaults"]
    for key, default in defaults.items():
        if key not in arguments:
            continue
        try:
            value = int(arguments[key])
        except (TypeError, ValueError):
            continue
        if value > default:
            return True
    return False


def _trim(payload: dict[str, Any], profile: str) -> dict[str, Any]:
    work = copy.deepcopy(payload)
    omitted: dict[str, dict[str, int]] = {}
    _strip_nested(work, omitted)
    work["truncated"] = True
    work["omitted_sections"] = omitted
    _append_note(work, str(_PROFILES[profile]["note"]))
    if _over(work, profile):
        _shrink(work, omitted, profile, aggressive=False)
    if _over(work, profile):
        _shrink(work, omitted, profile, aggressive=True)
    if _over(work, profile):
        work["output_budget"] = {
            "limit_bytes": MCP_OUTPUT_MAX_BYTES,
            "exceeded": True,
        }
    return work


def _over(payload: dict[str, Any], profile: str) -> bool:
    size = _wire_bytes(payload, profile)
    return size is None or size > MCP_OUTPUT_MAX_BYTES


def _append_note(payload: dict[str, Any], note: str) -> None:
    step = payload.get("next_step")
    if isinstance(step, str) and note not in step:
        payload["next_step"] = f"{step} {note}"
    summary = payload.get("agent_summary")
    if not isinstance(summary, dict):
        return
    inner = summary.get("next_step")
    if isinstance(inner, str) and note not in inner:
        summary["next_step"] = f"{inner} {note}"


def _strip_nested(node: Any, omitted: dict[str, dict[str, int]]) -> None:
    """删掉嵌套大列表，父对象和已有计数字段不动。"""
    frames: list[tuple[Any, list[Any] | None, int]] = [(node, None, 0)]
    while frames:
        current, seq, index = frames[-1]
        if isinstance(current, dict) and seq is None:
            frames[-1] = (current, list(current), 0)
            continue
        if isinstance(current, dict):
            keys = seq or []
            if index >= len(keys):
                frames.pop()
                continue
            key = keys[index]
            frames[-1] = (current, keys, index + 1)
            if key not in current:
                continue
            value = current[key]
            if key in _NESTED_OMIT_KEYS and isinstance(value, list) and value:
                bucket = omitted.setdefault(
                    key, {"total": 0, "listed": 0, "omitted": 0}
                )
                bucket["total"] += len(value)
                bucket["omitted"] += len(value)
                current.pop(key)
                if key == "caller_files":
                    current["caller_files_truncated"] = True
                continue
            frames.append((value, None, 0))
            continue
        if isinstance(current, list):
            if index >= len(current):
                frames.pop()
                continue
            frames[-1] = (current, seq, index + 1)
            frames.append((current[index], None, 0))
            continue
        frames.pop()


def _shrink(
    work: dict[str, Any],
    omitted: dict[str, dict[str, int]],
    profile: str,
    *,
    aggressive: bool,
) -> None:
    for kind, key, preferred in _SHRINK_STEPS:
        if not _over(work, profile):
            return
        if aggressive and key in _KEEP_HEAD:
            minimum = 1
        elif aggressive:
            minimum = 0
        else:
            minimum = preferred
        if kind == "list":
            _fit_list(work, key, minimum, omitted, profile)
        else:
            _fit_dict(work, key, minimum, omitted, profile)


def _record(
    omitted: dict[str, dict[str, int]], key: str, total: int, listed: int
) -> None:
    if listed >= total:
        omitted.pop(key, None)
        return
    omitted[key] = {"total": total, "listed": listed, "omitted": total - listed}


def _sync_listed_count(work: dict[str, Any], key: str, count: int) -> None:
    """列表缩短后，把「已列出」计数改成最终长度。字段不存在则不新增。"""
    spec = _LISTED_FIELDS.get(key)
    if spec is None:
        return
    parent, field = spec
    target = work.get(parent) if parent else work
    if isinstance(target, dict) and isinstance(target.get(field), int):
        target[field] = count


def _fit_list(
    work: dict[str, Any],
    key: str,
    minimum: int,
    omitted: dict[str, dict[str, int]],
    profile: str,
) -> None:
    current = work.get(key)
    if not isinstance(current, list) or not _over(work, profile):
        return
    prior = omitted.get(key)
    total = prior["total"] if prior is not None else len(current)
    if len(current) <= minimum:
        return

    def place(count: int) -> None:
        work[key] = current[:count]
        _sync_listed_count(work, key, count)
        _record(omitted, key, total, count)

    place(minimum)
    if _over(work, profile):
        return
    best = minimum
    lo = minimum
    hi = len(current)
    while lo <= hi:
        mid = (lo + hi) // 2
        place(mid)
        if not _over(work, profile):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    place(best)


def _fit_dict(
    work: dict[str, Any],
    key: str,
    minimum: int,
    omitted: dict[str, dict[str, int]],
    profile: str,
) -> None:
    current = work.get(key)
    if not isinstance(current, dict) or not _over(work, profile):
        return
    items = list(current.items())
    prior = omitted.get(key)
    total = prior["total"] if prior is not None else len(items)
    if len(items) <= minimum:
        return

    def place(count: int) -> None:
        work[key] = dict(items[:count])
        _record(omitted, key, total, count)

    place(minimum)
    if _over(work, profile):
        return
    best = minimum
    lo = minimum
    hi = len(items)
    while lo <= hi:
        mid = (lo + hi) // 2
        place(mid)
        if not _over(work, profile):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    place(best)
