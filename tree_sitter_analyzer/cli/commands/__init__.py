#!/usr/bin/env python3
"""
CLI Commands Package

This package contains all command implementations for the CLI interface.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .advanced_command import AdvancedCommand
    from .base_command import BaseCommand
    from .default_command import DefaultCommand
    from .partial_read_command import PartialReadCommand
    from .query_command import QueryCommand
    from .structure_command import StructureCommand
    from .summary_command import SummaryCommand
    from .table_command import TableCommand

_MODULES = {
    "AdvancedCommand": ".advanced_command",
    "BaseCommand": ".base_command",
    "DefaultCommand": ".default_command",
    "PartialReadCommand": ".partial_read_command",
    "QueryCommand": ".query_command",
    "StructureCommand": ".structure_command",
    "SummaryCommand": ".summary_command",
    "TableCommand": ".table_command",
}

__all__ = [
    "BaseCommand",
    "AdvancedCommand",
    "DefaultCommand",
    "PartialReadCommand",
    "QueryCommand",
    "StructureCommand",
    "SummaryCommand",
    "TableCommand",
]


def __getattr__(name: str) -> Any:
    """保留命令包的公开导出，导航请求无需引入单文件分析引擎。"""
    module = _MODULES.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    command = getattr(import_module(module, __name__), name)
    globals()[name] = command
    return command


def __dir__() -> list[str]:
    """尚未加载的命令仍可通过自省发现。"""
    return sorted(set(globals()).union(__all__))
