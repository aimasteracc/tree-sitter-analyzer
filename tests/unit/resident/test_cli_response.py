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
