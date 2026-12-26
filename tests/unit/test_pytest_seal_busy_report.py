"""#1904：测试会话中的 INDEX_GENERATION_SEAL_BUSY 警告写进作业日志和作业摘要。"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import pytest_seal_busy_report as report

_PREFIX = f"pid {os.getpid()} python {sys.version.split()[0]}: "
_HELD = "INDEX_GENERATION_SEAL_BUSY: build database still held after 1.0 s"


def _record(message: str, level: int = logging.WARNING) -> logging.LogRecord:
    return logging.makeLogRecord(
        {"msg": message, "levelno": level, "levelname": logging.getLevelName(level)}
    )


def test_the_marker_is_the_production_constant() -> None:
    from tree_sitter_analyzer.cache.generation_seal import SEAL_BUSY

    assert report.SEAL_BUSY == SEAL_BUSY


def test_the_collector_keeps_only_seal_busy_warnings() -> None:
    collector = report.SealBusyCollector()
    collector.handle(_record(_HELD))
    collector.handle(_record("some other warning"))
    collector.handle(_record(_HELD, level=logging.INFO))
    assert collector.drain() == [_PREFIX + _HELD]


def test_a_drained_collector_starts_empty() -> None:
    collector = report.SealBusyCollector()
    collector.handle(_record(_HELD))
    collector.drain()
    assert collector.drain() == []


def test_events_are_read_from_report_properties() -> None:
    reports = [
        SimpleNamespace(
            nodeid="tests/a.py::t", user_properties=[("seal_busy", ["m1", "m2"])]
        ),
        SimpleNamespace(nodeid="tests/b.py::t", user_properties=[("other", "x")]),
        SimpleNamespace(nodeid="tests/c.py::t", user_properties=[]),
    ]
    assert report.events_from(reports) == [
        ("tests/a.py::t", "m1"),
        ("tests/a.py::t", "m2"),
    ]


def test_summary_lines_escape_and_list_each_event() -> None:
    assert report.summary_lines([("tests/a.py::t[<x>]", "held")]) == [
        "### Index seal busy events (#1904): 1",
        "",
        "<pre>",
        "tests/a.py::t[&lt;x&gt;]: held",
        "</pre>",
    ]


def test_no_events_write_no_summary(tmp_path: Path) -> None:
    path = tmp_path / "summary"
    report.write_summary([], str(path))
    assert path.exists() is False


def test_events_are_appended_to_the_summary(tmp_path: Path) -> None:
    path = tmp_path / "summary"
    path.write_text("existing\n", encoding="utf-8")
    report.write_summary([("tests/a.py::t", "held")], str(path))
    assert path.read_text(encoding="utf-8") == (
        "existing\n\n### Index seal busy events (#1904): 1\n\n<pre>\n"
        "tests/a.py::t: held\n</pre>\n"
    )


def test_the_session_plugin_hears_the_production_logger(
    request: pytest.FixtureRequest,
) -> None:
    # conftest 安装的插件必须收到生产记录器（generation_store）发出的警告。
    plugin = request.config.pluginmanager.get_plugin(report.PLUGIN_NAME)
    logging.getLogger("tree_sitter_analyzer.cache.generation_store").warning(_HELD)
    # 取走，免得本测试的 teardown 报告把探针当成真实事件带进作业摘要。
    assert plugin.collector.drain() == [_PREFIX + _HELD]
