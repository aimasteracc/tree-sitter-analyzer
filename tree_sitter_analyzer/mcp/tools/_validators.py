#!/usr/bin/env python3
"""Shared validation utilities for MCP tool argument validation.

Extracted from per-tool inline guards so all tools that accept positive-integer
params share the same float-handling and bool-guard path (P1-B, RFC-0015).

Also provides invalid_enum_error() to raise consistent, actionable enum validation
errors that enumerate valid values (issue #449).
"""

from __future__ import annotations

import re
from typing import Any

# 只接受十进制整数字符串（"80"、"-1"）。"80.0" / "abc" 不是整数。
_DECIMAL_INTEGER = re.compile(r"[+-]?\d+")


def coerce_integer(value: Any, key: str) -> int:
    """把单个参数值转成 int。

    接受 int、整值 float 和十进制数字字符串。失败时点名参数，
    并说明需要整数，避免把 TypeError 漏给调用方。#2005
    """
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError(f"{key}: an integer is required, got {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{key}: an integer is required, got {value!r}")
        return int(value)
    text = value.strip()
    if not _DECIMAL_INTEGER.fullmatch(text):
        raise ValueError(f"{key}: an integer is required, got {value!r}")
    return int(text, 10)


def coerce_integer_argument(arguments: dict[str, Any], key: str, default: int) -> int:
    """读取整数上限。缺省返回 default；数字字符串就地转成 int。#2005"""
    if key not in arguments or arguments[key] is None:
        return default
    coerced = coerce_integer(arguments[key], key)
    arguments[key] = coerced
    return coerced


def _validate_positive_int(arguments: dict, key: str) -> None:
    """Validate and in-place coerce a positive-integer argument.

    Accepts non-bool int >= 1 and whole-number float >= 1 (coerced to int).
    Rejects booleans, fractional floats, non-numeric values, and zero/negative
    inputs with a precise ValueError.

    In-place coercion is safe because validate_arguments always runs before
    execute and the facade passes a projected copy, so the mutation is contained.

    Two failure modes fixed (RFC-0015 P1-B, reproduced 2026-06-11):
    1. Float input from LLM: LLM clients emit 30.0 even with "type": "integer"
       in the schema. isinstance(30.0, int) is False, so the old guard raised
       a spurious ValueError for valid caller intent.
    2. Bool pass-through: isinstance(True, int) is True and True < 1 is False
       (True == 1), so max_edges=True silently produced max_edges=1 with no
       error. This guard now explicitly rejects booleans.
    """
    value = arguments.get(key)
    if value is None:
        return
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a positive integer, got bool {value!r}")
    if isinstance(value, float):
        if value != int(value) or value < 1:
            raise ValueError(f"{key} must be a positive integer, got float {value!r}")
        arguments[key] = int(value)
        return
    # #2005：门面 additionalProperties 会把未声明的整数以字符串送来。
    if isinstance(value, str):
        coerced = coerce_integer(value, key)
        if coerced < 1:
            raise ValueError(f"{key} must be a positive integer, got {value!r}")
        arguments[key] = coerced
        return
    if not isinstance(value, int) or value < 1:
        raise ValueError(f"{key} must be a positive integer, got {value!r}")


def invalid_enum_error(
    param_name: str, got: str, valid: list[str], context: str = ""
) -> ValueError:
    """Raise a ValueError for invalid enum values with enumeration of valid values.

    Args:
        param_name: The parameter name (e.g., 'mode', 'action', 'format_type')
        got: The invalid value received
        valid: List of valid enum values (will be sorted for consistent output)
        context: Optional context string to append (e.g., "for action=dead")

    Returns:
        A ValueError with an enumerated message suitable for recovery.

    Example:
        >>> raise invalid_enum_error("mode", "invalid", ["all", "file", "project"])
        ValueError: Invalid mode: 'invalid'. Valid values: all, file, project
    """
    sorted_valid = sorted(valid)
    message = f"Invalid {param_name}: {got!r}. Valid values: {', '.join(sorted_valid)}"
    if context:
        message += f" ({context})"
    return ValueError(message)
