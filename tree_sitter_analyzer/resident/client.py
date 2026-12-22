"""常驻服务的同步 JSON 客户端，不加载异步服务或全局命令表。"""

from __future__ import annotations

import json
import os
import sys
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
    print(json.dumps(answer, indent=2, ensure_ascii=False))
    return 0 if answer.get("success") else 1


def _exit_if_bare_version_request(argv: list[str]) -> None:
    """``--version`` 快速路径：仅当参数恰为 ``["--version"]`` 时生效。

    完整解析器会导入全部参数组（含 MCP 工具与缓存栈，数百个模块）。
    此处用同一 formatter 与同一 ``%(prog)s`` 版本动作的最小解析器输出完全相同的
    文本并以退出码 0 退出；其余参数组合仍走完整解析器，保持原有校验顺序。
    """
    if argv != ["--version"]:
        return
    import argparse

    from .. import __version__
    from ..cli.agent_help import program_name

    # 与完整解析器共用程序名和版本动作。
    parser = argparse.ArgumentParser(
        prog=program_name(sys.argv[0]),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.parse_args(argv)


def main() -> None:
    """先分派完整的 JSON 请求。未发布才加载常规解析器。"""
    os.environ["LOG_LEVEL"] = "ERROR"
    _exit_if_bare_version_request(sys.argv[1:])
    status = simple_query(sys.argv[1:])
    if status is not None:
        sys.exit(status)
    from ..cli_main import run_local

    run_local()
