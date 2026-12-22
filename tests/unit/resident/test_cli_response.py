"""共享服务答复通知与独立 CLI 启动成本的回归测试。"""

from __future__ import annotations

import asyncio
import json
import os
import selectors
import subprocess
import sys
import threading

import pytest

from tree_sitter_analyzer import source_fingerprint
from tree_sitter_analyzer.resident import navigation


@pytest.mark.parametrize("action", ["callers", "callees"])
def test_resident_hit_does_not_import_file_analysis(action):
    """在新解释器中沿真实参数解析和命令分发路径检查导入边界。"""
    code = """
import sys, json
from tree_sitter_analyzer.resident import navigation
def answer(root, action, args):
    return {"success": True, "action": action, "imports": sorted(sys.modules)}
navigation.query = answer
from tree_sitter_analyzer.cli_main import main
main()
"""
    proc = subprocess.run(
        [sys.executable, "-c", code, "--" + action, "f", "--format", "json"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    result = json.loads(proc.stdout)
    assert result["action"] == action
    assert "tree_sitter_analyzer.cli.commands.base_command" not in result["imports"]
    assert "tree_sitter_analyzer.core.analysis_engine" not in result["imports"]


def test_file_command_exports_are_stable():
    from importlib import import_module

    from tree_sitter_analyzer.cli import commands

    assert set(commands.__all__).issubset(dir(commands))
    for name in commands.__all__:
        cls = getattr(commands, name)
        assert cls.__name__ == name
        assert cls is getattr(import_module(cls.__module__), name)
    with pytest.raises(AttributeError):
        _ = commands.UnknownCommand


def test_fingerprint_keeps_posix_names_without_relativizing_each_file(
    tmp_path, monkeypatch
):
    pkg = tmp_path / "pkg"
    nested = pkg / "nested"
    nested.mkdir(parents=True)
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "skip.py").write_bytes(b"x")
    (pkg / "skip.txt").write_bytes(b"x")
    paths = [pkg / "one.py", nested / "one.py", nested / "two.py"]
    for path in paths:
        path.write_bytes(b"abc")
    expected = sorted(
        f"{p.relative_to(pkg).as_posix()}|3|{p.stat().st_mtime_ns}" for p in paths
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(
            source_fingerprint, "Path", lambda *_: pytest.fail("逐文件构造路径")
        )
        actual = source_fingerprint._entries(pkg)
    assert sorted(actual) == expected


@pytest.mark.skipif(os.name != "posix", reason="#2081 需要本机命名管道")
@pytest.mark.asyncio
async def test_cli_waits_for_its_own_completion(tmp_path, monkeypatch):
    """让两个请求都进入等待，再逐个应答，无需依赖耗时阈值。"""
    root = str(tmp_path)
    monkeypatch.setenv("TSA_RESIDENT", "first-use")
    host = navigation.Host()
    host.bind(root)
    waiting = threading.Event()
    seen = set()
    woke = set()
    lock = threading.Lock()

    class ObservedSelector(selectors.DefaultSelector):
        def select(self, timeout=None):
            with lock:
                seen.add(self)
                if len(seen) == 2:
                    waiting.set()
            ready = super().select(timeout)
            if ready:
                woke.add(self)
            return ready

    async def execute(root, request):
        assert await asyncio.to_thread(waiting.wait, 3)
        return json.dumps(json.loads(request.read_bytes())[1]).encode()

    monkeypatch.setattr(navigation, "_execute", execute)
    monkeypatch.setattr(selectors, "DefaultSelector", ObservedSelector)
    try:
        args = [{"function_name": name} for name in ("a", "b")]
        result = await asyncio.gather(
            *(asyncio.to_thread(navigation.query, root, "callers", arg) for arg in args)
        )
        assert result == args
        assert len(woke) == 2
        assert not list(navigation._directory(root).glob("session-*/job-*"))
    finally:
        host.close()


@pytest.mark.skipif(os.name != "posix", reason="#2081 需要本机命名管道")
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "regular"])
async def test_lost_signal_preserves_the_published_answer(tmp_path, monkeypatch, kind):
    """通知端丢失或被替换时只取已发布的答复，不重发也不写入普通文件。"""
    root = str(tmp_path)
    monkeypatch.setenv("TSA_RESIDENT", "first-use")
    host = navigation.Host()
    host.bind(root)
    seen = []
    sentinel = tmp_path / "sentinel"
    sentinel.write_bytes(b"unchanged")

    async def execute(root, request):
        seen.append(request.name)
        done = request.parent / "done"
        assert done.is_fifo()
        done.unlink()
        if kind == "regular":
            os.link(sentinel, done)
        return b'{"success":true}'

    monkeypatch.setattr(navigation, "_execute", execute)
    try:
        answer = await asyncio.to_thread(navigation.query, root, "callees", {})
        assert answer == {"success": True}
        assert seen == ["running"]
        assert sentinel.read_bytes() == b"unchanged"
    finally:
        host.close()


def test_simple_json_request_does_not_load_server_or_global_parser():
    code = """
import sys
from tree_sitter_analyzer.resident import navigation
def answer(root, action, args):
    return dict(success=True, args=args, imports=sorted(sys.modules))
navigation.query = answer
from tree_sitter_analyzer.cli_main import main
main()
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            "--project-root",
            os.getcwd(),
            "--callers",
            "Some.run",
            "--format",
            "json",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    data = json.loads(result.stdout)
    assert "asyncio" not in data["imports"]
    assert "tree_sitter_analyzer.cli.argument_parser_builder" not in data["imports"]
    assert data["args"] == {
        "function_name": "Some.run",
        "file_path": None,
        "limit": 50,
        "include_bodies": True,
        "if_none_match": None,
        "previous_entries": None,
        "output_format": "json",
    }


@pytest.mark.parametrize("action", ["callers", "callees"])
def test_simple_client_matches_registry_and_never_resubmits(
    action, monkeypatch, capsys
):
    from tree_sitter_analyzer.cli.commands.mcp_commands import MCP_COMMAND_SPECS
    from tree_sitter_analyzer.cli_main import create_argument_parser
    from tree_sitter_analyzer.resident.client import simple_query

    argv = ["--format", "json", "--" + action, "f"]
    sent = []

    def query(root, name, args):
        sent.append((root, name, args))
        raise RuntimeError("RESIDENT_DISCONNECTED")

    monkeypatch.setattr(navigation, "query", query)
    assert simple_query(argv) == 1
    parsed = create_argument_parser().parse_args(argv)
    spec = next(s for s in MCP_COMMAND_SPECS if s.flag_name == action)
    assert sent == [(os.getcwd(), action, spec.build_tool_args(parsed, "json"))]
    assert json.loads(capsys.readouterr().out)["success"] is False


def test_simple_client_defers_to_parser(tmp_path, monkeypatch):
    from tree_sitter_analyzer.resident.client import simple_query

    def unexpected(*args):
        pytest.fail("不完整或附加的参数不能进入常驻快捷路径")

    monkeypatch.setattr(navigation, "query", unexpected)
    basic = ["--callers", "f", "--format", "json"]
    for flags in (
        [],
        ["--help"],
        basic * 2,
        basic + ["--format", "json"],
        basic + ["--project-root", str(tmp_path / "missing")],
        basic + ["--project-root", "--invalid"],
        basic + ["--call-limit", "3"],
        ["--callers", " ", "--format", "json"],
        ["--callers", "f", "--format", "table"],
    ):
        assert simple_query(flags) is None
    monkeypatch.setattr(navigation, "query", lambda *_: None)
    assert simple_query(basic) is None


def test_cli_main_dispatches_exactly_once(monkeypatch, capsys):
    from tree_sitter_analyzer import cli_main

    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    monkeypatch.setattr(sys, "argv", ["tsa", "--callers", "foo", "--format", "json"])
    monkeypatch.setattr(navigation, "query", lambda *_: {"success": True})
    with pytest.raises(SystemExit) as done:
        cli_main.main()
    assert done.value.code == 0
    assert json.loads(capsys.readouterr().out) == {"success": True}
    monkeypatch.setattr(sys, "argv", ["tsa", "--help"])
    with pytest.raises(SystemExit) as help_done:
        cli_main.main()
    assert help_done.value.code == 0
    assert "--callers" in capsys.readouterr().out
    assert (
        cli_main.handle_special_commands(
            cli_main.create_argument_parser().parse_args([])
        )
        is None
    )


def test_json_entry_skips_parser_database_and_logging():
    code = """
import runpy, sys
from tree_sitter_analyzer.resident import navigation
def answer(root, action, args):
    return {"success":True, "imports":sorted(sys.modules)}
navigation.query = answer
runpy.run_module("tree_sitter_analyzer", run_name="__main__")
"""
    proc = subprocess.run(
        [sys.executable, "-c", code, "--callers", "f", "--format", "json"],
        check=True,
        capture_output=True,
        text=True,
    )
    imports = set(json.loads(proc.stdout)["imports"])
    assert not imports.intersection(
        {
            "tree_sitter_analyzer.cli_main",
            "tree_sitter_analyzer.resident.loader",
            "tree_sitter_analyzer.output_manager",
            "tree_sitter_analyzer.query_loader",
        }
    )


def test_module_and_installed_entry_share_the_same_dispatcher(monkeypatch):
    import runpy

    from tree_sitter_analyzer.resident import client

    events = []
    monkeypatch.setattr(sys, "argv", ["tsa", "--callees", "f", "--format", "json"])
    monkeypatch.setattr(client, "simple_query", lambda argv: events.append(argv) or 1)
    with pytest.raises(SystemExit) as done:
        runpy.run_module("tree_sitter_analyzer", run_name="__main__")
    assert done.value.code == 1
    assert events == [["--callees", "f", "--format", "json"]]
