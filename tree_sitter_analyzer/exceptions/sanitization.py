"""Sanitization helpers for exception contexts and MCP parameters."""

from typing import Any

_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "token",
        "key",
        "secret",
        "auth",
        "credential",
        "api_key",
        "access_token",
        "private_key",
        "session_id",
    }
)


def _sanitize_params(params: dict[str, Any]) -> dict[str, Any]:
    """Sanitize sensitive information from parameters."""
    result: dict[str, Any] = {}
    for key, value in params.items():
        result[key] = _sanitize_param_value(key, value)
    return result


def _sanitize_parameter_value(parameter_value: Any) -> Any:
    if isinstance(parameter_value, str) and len(parameter_value) > 200:
        return parameter_value[:200] + "...[TRUNCATED]"
    return parameter_value


def _sanitize_error_context(context: dict[str, Any]) -> dict[str, Any]:
    """Sanitize sensitive information from error context."""
    return _sanitize_context_dict(context)


def _sanitize_param_value(key: str, value: Any) -> Any:
    if _is_sensitive_key(key):
        return "***REDACTED***"
    if isinstance(value, str) and len(value) > 100:
        return value[:100] + "...[TRUNCATED]"
    return value


def _sanitize_context_value(key: str, value: Any) -> Any:
    """Sanitize a single key-value pair for logging."""
    if _is_sensitive_key(key):
        return "***REDACTED***"
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "...[TRUNCATED]"
    if isinstance(value, list | tuple) and len(value) > 10:
        return list(value[:10]) + ["...[TRUNCATED]"]
    if isinstance(value, dict) and len(value) > 20:
        truncated = _sanitize_context_dict(dict(list(value.items())[:20]))
        return {**truncated, "__truncated__": True}
    return value


def _sanitize_context_dict(context: dict[str, Any]) -> dict[str, Any]:
    """宽字典链用显式栈。超过 20 项只保留前 20 项并标 __truncated__。"""
    root: dict[str, Any] = {}
    stack: list[tuple[Any, ...]] = [("dict", list(context.items()), 0, root)]
    while stack:
        frame = stack[-1]
        if frame[0] == "mark":
            stack.pop()
            frame[1]["__truncated__"] = True
            continue
        _items, index, result = frame[1], frame[2], frame[3]
        if index >= len(_items):
            stack.pop()
            continue
        key, value = _items[index]
        stack[-1] = ("dict", _items, index + 1, result)
        if _is_sensitive_key(key):
            result[key] = "***REDACTED***"
            continue
        if isinstance(value, str) and len(value) > 500:
            result[key] = value[:500] + "...[TRUNCATED]"
            continue
        if isinstance(value, list | tuple) and len(value) > 10:
            result[key] = list(value[:10]) + ["...[TRUNCATED]"]
            continue
        if isinstance(value, dict) and len(value) > 20:
            child: dict[str, Any] = {}
            result[key] = child
            stack.append(("mark", child))
            stack.append(("dict", list(value.items())[:20], 0, child))
            continue
        result[key] = value
    return root


def _is_sensitive_key(key: str) -> bool:
    return any(s in key.lower() for s in _SENSITIVE_KEYS)
