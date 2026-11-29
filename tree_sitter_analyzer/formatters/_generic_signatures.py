"""没有专用签名表的语言共用的紧凑目录。

一行一个函数或方法：``name →return(Np) start-end``。数据来自
``functions``、``methods``，以及类上嵌套的 ``methods``。
"""

from __future__ import annotations

from typing import Any


def format_generic_signatures_table(data: dict[str, Any]) -> str:
    """把结构分析结果渲染成签名目录。"""
    lines = ["# signatures", ""]
    entries = _signature_entries(data)
    if not entries:
        lines.append("(no signatures extracted)")
    for item in entries:
        lines.append(_signature_line(item))
    lines.append("")
    lines.append("next_step: Pick a name, then use --partial-read for the body.")
    return "\n".join(lines)


def _signature_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for key in ("functions", "methods"):
        entries.extend(_as_dicts(data.get(key)))
    for cls in _as_dicts(data.get("classes")):
        entries.extend(_as_dicts(cls.get("methods")))
    return entries


def _single_line(value: Any) -> str:
    """把多行类型压成一行，避免一条签名被换行拆开。"""
    return " ".join(str(value).split())


def _as_dicts(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _signature_line(item: dict[str, Any]) -> str:
    name = str(item.get("name") or "?")
    params = item.get("parameters") or []
    count = len(params) if isinstance(params, list) else 0
    line_range = (
        item.get("line_range") if isinstance(item.get("line_range"), dict) else {}
    )
    start = line_range.get("start", item.get("start_line", 0))
    end = line_range.get("end", item.get("end_line", start))
    return_type = _single_line(item.get("return_type") or "")
    receiver = _single_line(item.get("receiver_type") or "")
    prefix = f"({receiver}) " if receiver else ""
    returned = f" →{return_type}" if return_type else ""
    return f"  {prefix}{name}{returned}({count}p) {start}-{end}"
