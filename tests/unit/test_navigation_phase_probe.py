"""探针分段计时的行为测试（#2081）。

探针在子进程里运行 ``python -m tree_sitter_analyzer``，在被测模块执行完时给函数
包上计时。这里用临时目录里的小包代替被测包，用假时钟钉住确切的读数。
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

import scripts.navigation_phase_probe as probe
from scripts.navigation_phase_probe import Finder, Recorder, main, read_bytes, run

PACKAGE = "phase_probe_demo"
FILES = {
    "__init__.py": "",
    "target.py": (
        "import contextlib\n"
        "\n"
        "def work(value):\n"
        "    return value + 1\n"
        "\n"
        "async def fetch(value, tick):\n"
        "    tick()\n"
        "    return value * 2\n"
        "\n"
        "@contextlib.contextmanager\n"
        "def opened(log):\n"
        "    log.append('enter')\n"
        "    yield 'handle'\n"
        "    log.append('exit')\n"
        "\n"
        "def ruled_out(flag):\n"
        "    return flag\n"
    ),
    # 与 cli_main 的写法相同：在导入时用 from 绑定被测函数。
    "user.py": "from phase_probe_demo.target import work\n",
    "__main__.py": (
        "import sys\n"
        "from phase_probe_demo.target import work\n"
        "print(sys.argv[1:], work(41))\n"
        "sys.exit(3)\n"
    ),
}
TARGETS = {
    f"{PACKAGE}.target": (
        ("work", "work", "call"),
        ("fetch", "fetch", "async"),
        ("opened", "open", "enter"),
        ("ruled_out", "ruled_out", "when_true"),
    )
}


class FakeClock:
    """每读一次前进 10 ns，读数从 10 开始。"""

    def __init__(self) -> None:
        self.now = 0

    def __call__(self) -> int:
        self.now += 10
        return self.now


def _event(name: str, start: int, end: int) -> dict[str, object]:
    return {
        "name": name,
        "start_ns": start,
        "end_ns": end,
        "read_bytes_start": 7,
        "read_bytes_end": 7,
    }


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """在 tmp_path 下写出演示包，测试结束后从 sys.modules 移除。"""
    root = tmp_path / PACKAGE
    root.mkdir()
    for name, text in FILES.items():
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield root
    for name in [m for m in sys.modules if m.partition(".")[0] == PACKAGE]:
        del sys.modules[name]


@pytest.fixture
def recorder(package: Path, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    """装好查找器的记录器：假时钟，读盘计数恒为 7。"""
    recorder = Recorder(clock=FakeClock(), io=lambda: 7)
    monkeypatch.setattr(sys, "meta_path", [Finder(recorder, TARGETS), *sys.meta_path])
    return recorder


def _module(name: str) -> ModuleType:
    return importlib.import_module(f"{PACKAGE}.{name}")


def test_a_from_import_binds_the_timed_function(recorder: Recorder) -> None:
    _module("user").work(41)
    assert recorder.events == [_event("work", 10, 20)]


def test_the_timed_function_returns_the_original_result(recorder: Recorder) -> None:
    assert _module("user").work(41) == 42


def test_an_async_target_is_timed_across_the_await(recorder: Recorder) -> None:
    # 协程体内读一次时钟（20）；若只计创建协程，结束读数会是 20 而不是 30。
    assert (
        asyncio.run(_module("target").fetch(4, recorder.clock)),
        recorder.events,
    ) == (
        8,
        [_event("fetch", 10, 30)],
    )


def test_enter_times_only_entering_the_context(recorder: Recorder) -> None:
    with _module("target").opened([]):
        # 主体读一次时钟（30）；若退出时才记录，结束读数会是 40。
        recorder.clock()
    assert recorder.events == [_event("open", 10, 20)]


def test_a_when_true_target_records_a_true_result(recorder: Recorder) -> None:
    # #2180 Codex P2：认证被排除时记下标记，冷查询才能把索引打开记为跳过。
    _module("target").ruled_out(True)
    assert recorder.events == [_event("ruled_out", 10, 20)]


def test_a_when_true_target_records_nothing_for_a_false_result(
    recorder: Recorder,
) -> None:
    _module("target").ruled_out(False)
    assert recorder.events == []


def test_a_when_true_target_returns_the_original_result(recorder: Recorder) -> None:
    assert _module("target").ruled_out(0) == 0


def test_the_callers_tool_marks_a_ruled_out_certification() -> None:
    assert probe.TARGETS["tree_sitter_analyzer.mcp.tools.callers_tool"] == (
        ("CodeGraphCallersTool.execute", "execute", "async"),
        ("_certification_ruled_out", "certification_ruled_out", "when_true"),
    )


def test_the_timed_context_keeps_its_value_and_exit(recorder: Recorder) -> None:
    log: list[str] = []
    with _module("target").opened(log) as handle:
        pass
    assert (handle, log) == ("handle", ["enter", "exit"])


def test_the_wrapped_loader_delegates_other_attributes(recorder: Recorder) -> None:
    # 包装加载器只改 exec_module；get_source 等由原加载器回答（回溯显示源码要用）。
    loader = _module("target").__loader__
    assert loader.get_source(f"{PACKAGE}.target") == FILES["target.py"]


def test_the_finder_leaves_a_missing_target_to_the_import_system() -> None:
    finder = Finder(Recorder(), {"phase_probe_absent": ()})
    assert finder.find_spec("phase_probe_absent", None) is None


def _run(out: Path) -> None:
    run(
        out,
        ["--flag", "x"],
        module=PACKAGE,
        recorder=Recorder(clock=FakeClock(), io=lambda: 7),
        targets=TARGETS,
        started_ns=5,
    )


def test_run_keeps_the_exit_code(
    package: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["probe"])
    with pytest.raises(SystemExit) as exit_info:
        _run(tmp_path / "out.json")
    assert exit_info.value.code == 3


def test_run_keeps_stdout_and_the_arguments(
    package: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["probe"])
    with pytest.raises(SystemExit):
        _run(tmp_path / "out.json")
    assert capsys.readouterr().out == "['--flag', 'x'] 42\n"


def test_run_writes_the_record_even_when_the_module_exits(
    package: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["probe"])
    with pytest.raises(SystemExit):
        _run(tmp_path / "out.json")
    assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8")) == {
        "started_ns": 5,
        "finished_ns": 30,
        "read_bytes_start": 7,
        "read_bytes_end": 7,
        "events": [_event("work", 10, 20)],
    }


def test_run_removes_its_finder(
    package: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["probe"])
    before = list(sys.meta_path)
    with pytest.raises(SystemExit):
        _run(tmp_path / "out.json")
    assert sys.meta_path == before


def test_main_requires_the_separator() -> None:
    with pytest.raises(SystemExit, match="用法"):
        main(["out.json", "--callers", "x"])


def test_read_bytes_reads_the_storage_counter(tmp_path: Path) -> None:
    io = tmp_path / "io"
    io.write_text("rchar: 100\nread_bytes: 4096\nwrite_bytes: 0\n", encoding="ascii")
    assert read_bytes(io) == 4096


def test_main_passes_the_output_path_and_the_arguments_after_the_separator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Path, list[str]]] = []
    monkeypatch.setattr(probe, "run", lambda out, args: calls.append((out, args)))
    main(["out.json", "--", "--callers", "x"])
    assert calls == [(Path("out.json"), ["--callers", "x"])]


def test_read_bytes_is_none_without_the_storage_line(tmp_path: Path) -> None:
    io = tmp_path / "io"
    io.write_text("rchar: 100\nwrite_bytes: 0\n", encoding="ascii")
    assert read_bytes(io) is None


def test_read_bytes_is_none_without_the_counter_file(tmp_path: Path) -> None:
    assert read_bytes(tmp_path / "missing") is None
