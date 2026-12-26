"""#1904：把测试会话中的 INDEX_GENERATION_SEAL_BUSY 警告写进作业日志和作业摘要。

构建库在封存时仍被持有，封存就退回字节副本，并记录一条带创建栈的警告
（``tree_sitter_analyzer/cache/generation_store.py`` 的 SealBusy 分支）。pytest 只在
测试失败时显示捕获的日志，所以测试通过时，CI 上看不到这条证据，#1904 的
“等下一次发生”也就无从等起。本插件：

* 在每个进程里给 ``tree_sitter_analyzer.cache`` 记录器挂一个处理器，只收这类警告；
* 每个测试期间把发出警告的两个记录器（``EMITTERS``）的级别降到 WARNING，测试后
  恢复：进程内跑过 CLI 的测试会把 ``tree_sitter_analyzer`` 留在 ERROR
  （``cli_main._configure_logging``），否则警告在发出处就被丢弃（#2163 CI）；
* 带 ``seal_busy_expected`` 标记的测试是故意制造封存繁忙的，它们的警告只计数；
  其余测试的警告才是 #1904 要找的意外事件；
* 把收到的警告放进 teardown 报告的 ``user_properties``，xdist 会把它带回控制进程；
* 会话结束时写到终端（即作业日志），有意外事件时再追加到 ``GITHUB_STEP_SUMMARY``。

插件不导入生产模块，否则会改变“加载线程不导入任何模块”一类测试的前提。
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Generator, Iterable, Sequence
from html import escape
from pathlib import Path
from typing import Any

import pytest

#: 与 ``tree_sitter_analyzer.cache.generation_seal.SEAL_BUSY`` 相同（单元测试核对）。
SEAL_BUSY = "INDEX_GENERATION_SEAL_BUSY"
LOGGER_NAME = "tree_sitter_analyzer.cache"
#: 发出 SEAL_BUSY 警告的模块记录器（``logging.getLogger(__name__)``）。
EMITTERS = (
    "tree_sitter_analyzer.cache.generation_store",
    "tree_sitter_analyzer.cache.generation_seal",
)
PROPERTY = "seal_busy"
EXPECTED_PROPERTY = "seal_busy_expected"
EXPECTED_MARKER = "seal_busy_expected"
PLUGIN_NAME = "seal-busy-report"
#: 作业摘要只列前几条、每条截断；完整内容在作业日志里。
_SUMMARY_EVENTS = 10
_SUMMARY_CHARS = 2000


class SealBusyCollector(logging.Handler):
    """只收集以 ``SEAL_BUSY`` 开头的 WARNING 及以上记录，并注明进程和 Python 版本。"""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        # 级别只由 Logger.callHandlers 检查；直接调用 handle() 时也要守住。
        if record.levelno < self.level:
            return
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - 诊断绝不能影响被测代码
            return
        if message.startswith(SEAL_BUSY):
            version = sys.version.split()[0]
            self._messages.append(f"pid {os.getpid()} python {version}: {message}")

    def drain(self) -> list[str]:
        """取走已收集的警告。"""
        drained, self._messages = self._messages, []
        return drained


class EmitterLevels:
    """测试期间让 ``EMITTERS`` 至少放行 WARNING，之后恢复各自原来的级别。"""

    def __init__(self) -> None:
        self._saved: dict[str, int] = {}

    def lower(self) -> None:
        if self._saved:  # 尚未恢复：不要把降过的级别当成原级别保存
            return
        for name in EMITTERS:
            logger = logging.getLogger(name)
            self._saved[name] = logger.level
            if logger.level == logging.NOTSET or logger.level > logging.WARNING:
                logger.setLevel(logging.WARNING)

    def restore(self) -> None:
        for name, level in self._saved.items():
            logging.getLogger(name).setLevel(level)
        self._saved = {}


def property_for(item: Any) -> str:
    """故意制造封存繁忙的测试（带标记）记为预期事件，其余记为意外事件。"""
    if item.get_closest_marker(EXPECTED_MARKER) is not None:
        return EXPECTED_PROPERTY
    return PROPERTY


def events_from(reports: Iterable[Any], key: str = PROPERTY) -> list[tuple[str, str]]:
    """测试报告带回的警告 -> ``(nodeid, 警告)``，保持顺序。"""
    events: list[tuple[str, str]] = []
    for test_report in reports:
        for name, value in getattr(test_report, "user_properties", None) or ():
            if name == key:
                events.extend((test_report.nodeid, str(message)) for message in value)
    return events


def summary_lines(events: Sequence[tuple[str, str]], expected: int = 0) -> list[str]:
    """作业摘要里的一节：列出意外事件，预期事件只计数。"""
    heading = (
        f"### Index seal busy events (#1904): {len(events)} unexpected, "
        f"{expected} expected"
    )
    lines = [heading, "", "<pre>"]
    lines += [
        escape(f"{nodeid}: {message[:_SUMMARY_CHARS]}")
        for nodeid, message in events[:_SUMMARY_EVENTS]
    ]
    lines.append("</pre>")
    return lines


def write_summary(
    events: Sequence[tuple[str, str]], summary: str | None, expected: int = 0
) -> None:
    """有意外事件时追加到作业摘要；摘要文件不可写时不影响测试结果。"""
    if not summary or not events:
        return
    try:
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write("\n".join(["", *summary_lines(events, expected), ""]))
    except (OSError, UnicodeError):
        return


class SealBusyReport:
    """由 :func:`install` 注册的 pytest 钩子。"""

    def __init__(self, *, worker: bool) -> None:
        self.collector = SealBusyCollector()
        self.levels = EmitterLevels()
        self.worker = worker
        self.events: list[tuple[str, str]] = []
        self.expected = 0

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        # 有些测试会清掉记录器的处理器，所以每个测试前都确认一次。
        logger = logging.getLogger(LOGGER_NAME)
        if self.collector not in logger.handlers:
            logger.addHandler(self.collector)
        self.levels.lower()

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_teardown(self, item: pytest.Item) -> Generator[None, None, None]:
        try:
            yield
        finally:
            # 夹具（如 caplog）已恢复它们改过的级别，再恢复本插件改过的。
            self.levels.restore()

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: Any):
        test_report = yield
        if call.when == "teardown":
            messages = self.collector.drain()
            if messages:
                test_report.user_properties.append((property_for(item), messages))
        return test_report

    def pytest_runtest_logreport(self, report: Any) -> None:
        if not self.worker:
            self.events.extend(events_from([report]))
            self.expected += len(events_from([report], EXPECTED_PROPERTY))

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        if self.worker or not (self.events or self.expected):
            return
        terminalreporter.write_sep(
            "-",
            f"index seal busy events (#1904): {len(self.events)} unexpected, "
            f"{self.expected} expected",
        )
        for nodeid, message in self.events:
            terminalreporter.write_line(f"{nodeid}: {message}")
        write_summary(self.events, os.environ.get("GITHUB_STEP_SUMMARY"), self.expected)


def install(config: pytest.Config) -> None:
    """在 conftest 的 ``pytest_configure`` 里调用。"""
    config.addinivalue_line(
        "markers",
        f"{EXPECTED_MARKER}: the test provokes INDEX_GENERATION_SEAL_BUSY on purpose "
        "(#1904 counts its warnings as expected)",
    )
    config.pluginmanager.register(
        SealBusyReport(worker=hasattr(config, "workerinput")), PLUGIN_NAME
    )
