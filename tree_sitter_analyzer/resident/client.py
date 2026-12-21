"""常驻服务的同步 JSON 客户端，不加载异步服务或全局命令表。"""

from __future__ import annotations

import os
from typing import Any


def simple_query(argv: list[str]) -> int | None:
    """只接受完整且不重复的选项对。其他参数由原解析器处理。"""
    if len(argv) not in (4, 6):
        return None
    options = dict(zip(argv[::2], argv[1::2], strict=True))
    if len(options) * 2 != len(argv) or options.pop("--format", "") != "json":
        return None
    root = options.pop("--project-root", None)
    if len(options) != 1 or (root is not None and (not root or root.startswith("-"))):
        return None
    flag, name = options.popitem()
    if (
        flag not in {"--callers", "--callees"}
        or not name.strip()
        or name.startswith("-")
    ):
        return None
    if root is not None and not os.path.isdir(root):
        return None

    from .navigation import query

    action = flag[2:]
    args: dict[str, Any] = {
        "function_name": name,
        "file_path": None,
        "limit": 50,
        "include_bodies": True,
        "if_none_match": None,
        "output_format": "json",
    }
    if action == "callers":
        args["previous_entries"] = None
    try:
        answer = query(root or os.getcwd(), action, args)
    except Exception as exc:
        # 请求可能已经发布。复用原错误信封，绝不再次分派。
        from ..cli.commands.mcp_commands import MCP_COMMAND_SPECS, _build_error_envelope

        spec = next(s for s in MCP_COMMAND_SPECS if s.flag_name == action)
        answer = _build_error_envelope(action, spec.label, exc)
    if answer is None:
        return None
    from ..output_manager import output_json

    output_json(answer)
    return 0 if answer.get("success") else 1
