"""#2086：CI 汇总只显示测试标识、阶段、用时和类别。"""

from types import SimpleNamespace

import pytest

from tests.pytest_failure_summary import write_failures
from tests.unit_time_budget import BUDGET_FAILURE_PREFIX


def _report(reason):
    return SimpleNamespace(
        nodeid="test.py::case[<bad>\n|]",
        duration=1.234,
        when="call",
        longrepr=reason + " secret",
    )


@pytest.mark.parametrize(
    ("reason", "category"),
    [
        ("Failed: Timeout (>30.0s) from pytest-timeout.", "timeout"),
        (BUDGET_FAILURE_PREFIX, "budget"),
        ("E AssertionError", "assertion"),
        # #2160 的 Codex 审查：pytest 简短摘要中的断言原因只有 ``assert ...``。
        ("assert 1 == 2", "assertion"),
        ("OSError: [Errno 28] No space left on device", "disk"),
        ("unknown", "other"),
    ],
)
def test_failure_summary_appends_without_failure_text(tmp_path, reason, category):
    path = tmp_path / "summary"
    path.write_text("existing\n")
    write_failures({"failed": [_report(reason)]}, str(path))
    text = path.read_text()
    assert text.startswith("existing\n")
    assert category in text and "1.23s" in text and "call" in text
    assert "test.py::case" in text and "<bad>" not in text and "secret" not in text


def test_empty_disabled_overflow_and_unwritable(tmp_path):
    path = tmp_path / "summary"
    write_failures({}, str(path))
    assert not path.exists()
    stats = {"error": [_report("error")] * 26}
    write_failures(stats, None)
    write_failures(stats, str(tmp_path))
    write_failures(stats, str(path))
    assert path.read_text().count("test.py::case") == 25
    assert "26" in path.read_text()
