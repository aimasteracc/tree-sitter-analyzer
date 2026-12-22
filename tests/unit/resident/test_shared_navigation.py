"""独立 CLI 进程与 MCP 共用真实索引，计数实际构建及磁盘重放。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tree_sitter_analyzer import call_graph_memo
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.call_graph import CachedCallGraph
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.resident import navigation

pytestmark = pytest.mark.skipif(os.name != "posix", reason="#2081 需要 POSIX 私有通道")


def _index(root):
    cache = ASTCache(str(root))
    try:
        cache.index_project(workers=0)
    finally:
        cache.close()


def _cli(root, action="callers", name="target"):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tree_sitter_analyzer",
            "--project-root",
            str(root),
            "--" + action,
            name,
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


@pytest.mark.asyncio
async def test_cli_and_mcp_share_one_build_per_input(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TSA_RESIDENT", "first-use")
    path = tmp_path / "example.py"
    path.write_text("def target():\n    pass\n\ndef before():\n    target()\n")
    _index(tmp_path)
    call_graph_memo.clear()
    builds = []
    original = CachedCallGraph._build_after_miss

    def record(self, *args):
        builds.append(self._input_digest)
        return original(self, *args)

    monkeypatch.setattr(CachedCallGraph, "_build_after_miss", record)
    host = navigation.Host()
    host.bind(str(tmp_path))
    try:
        a, b = await asyncio.gather(
            *(asyncio.to_thread(_cli, tmp_path) for _ in range(2))
        )
        assert len(builds) == 1
        tool = CodeGraphCallersTool(project_root=str(tmp_path))
        mcp = await tool.execute({"function_name": "target"})
        assert a["callers"] == b["callers"] == mcp["callers"]
        assert "before" in str(a["callers"])
        assert len(builds) == 1
        path.write_text(path.read_text().replace("before", "after_edit"))
        _index(tmp_path)
        updated = await asyncio.to_thread(_cli, tmp_path)
        assert "after_edit" in str(updated["callers"])
        assert "before" not in str(updated["callers"])
        assert (
            updated["callers"]
            == (await tool.execute({"function_name": "target"}))["callers"]
        )
        assert len(set(builds)) == len(builds) == 2
    finally:
        host.close()
        call_graph_memo.clear()


@pytest.mark.asyncio
async def test_stdio_lifecycle_and_root_change(tmp_path, monkeypatch):
    pytest.importorskip("mcp", reason="#2081 需要 MCP SDK")
    from tree_sitter_analyzer.mcp.server import TreeSitterAnalyzerMCPServer

    monkeypatch.setenv("TSA_RESIDENT", "first-use")
    server = TreeSitterAnalyzerMCPServer(str(tmp_path))
    other = tmp_path / "other"
    other.mkdir()

    async def loop(sdk, options):
        import mcp.types as types

        assert navigation.query(str(tmp_path), "callers", {}) is None
        await sdk.notification_handlers[types.InitializedNotification](
            types.InitializedNotification(method="notifications/initialized")
        )
        assert navigation._live(navigation._directory(str(tmp_path)))
        server.set_project_path(str(other))
        assert navigation.query(str(tmp_path), "callers", {}) is None
        assert navigation._live(navigation._directory(str(other)))

    monkeypatch.setattr(server, "_run_server_loop", loop)
    await server.run()
    assert navigation.query(str(other), "callees", {}) is None


@pytest.mark.asyncio
async def test_private_endpoint_and_stale_ownership(tmp_path, monkeypatch):
    monkeypatch.setenv("TSA_RESIDENT", "first-use")
    root = str(tmp_path)
    directory = navigation._directory(root)
    directory.mkdir(mode=0o700)
    directory.chmod(0o755)
    host = navigation.Host()
    peer = navigation.Host()
    try:
        host.bind(root)
        assert not navigation._live(directory)
        directory.chmod(0o700)
        stale = directory / "session-dead"
        stale.mkdir()
        assert navigation.query(root, "callers", {}) is None
        host.bind(root)
        host.bind(root)
        peer.bind(root)
        peer.close()
        assert not stale.exists()
        assert navigation._live(directory)
        assert len(list(directory.iterdir())) == 1
        assert navigation.query(root, "full_index", {}) is None
        assert navigation.query(str(tmp_path / "elsewhere"), "callers", {}) is None
        monkeypatch.setenv("TSA_RESIDENT", "off")
        assert navigation.query(root, "callees", {}) is None
        host.bind(None)
        peer.bind(root)
        assert not navigation._live(directory)
    finally:
        host.close()
        peer.close()


@pytest.mark.asyncio
async def test_rejected_or_timed_out_job_never_retries_locally(tmp_path, monkeypatch):
    monkeypatch.setenv("TSA_RESIDENT", "first-use")
    host = navigation.Host()
    root = str(tmp_path)
    host.bind(root)
    try:
        with pytest.raises(RuntimeError, match="RESIDENT_QUERY_FAILED"):
            await asyncio.to_thread(
                navigation.query, root, "callers", {"project_root": "/"}
            )
        with pytest.raises(ValueError, match="TOO_LARGE"):
            navigation.query(
                root, "callers", {"function_name": "x" * navigation._MAX_REQUEST}
            )
        request = tmp_path / "oversize"
        request.write_bytes(b"x" * (navigation._MAX_REQUEST + 1))
        with pytest.raises(ValueError, match="TOO_LARGE"):
            await navigation._execute(root, request)
        monkeypatch.setattr(navigation, "_TIMEOUT", 0)
        with pytest.raises(TimeoutError, match="RESIDENT_TIMEOUT"):
            navigation.query(root, "callers", {})
        assert not list(navigation._directory(root).glob("session-*/job-*"))
        monkeypatch.setattr(
            navigation, "_live", lambda d, seq=iter([True, False]): next(seq)
        )
        with pytest.raises(RuntimeError, match="RESIDENT_DISCONNECTED"):
            navigation.query(root, "callers", {})
    finally:
        host.close()


@pytest.mark.asyncio
async def test_callees_and_failed_cli_result(tmp_path, monkeypatch):
    from tree_sitter_analyzer.cli.commands import mcp_commands
    from tree_sitter_analyzer.cli_main import create_argument_parser

    monkeypatch.setenv("TSA_RESIDENT", "first-use")
    (tmp_path / "file.py").write_text(
        "def inner():\n    pass\n\ndef outer():\n    inner()\n"
    )
    _index(tmp_path)
    host = navigation.Host()
    host.bind(str(tmp_path))
    try:
        result = await asyncio.to_thread(_cli, tmp_path, "callees", "outer")
        assert "inner" in str(result["callees"])
        direct = await asyncio.to_thread(
            navigation.query, str(tmp_path), "callees", {"function_name": "outer"}
        )
        assert direct["callees"] == result["callees"]
        cli_args = create_argument_parser().parse_args(
            ["--callers", "outer", "--project-root", str(tmp_path)]
        )
        answers = []
        monkeypatch.setattr(navigation, "query", lambda *a: {"success": False})
        assert (
            mcp_commands.handle_mcp_commands(
                cli_args, answers.append, pytest.fail, lambda: "json"
            )
            == 1
        )
        assert answers == [{"success": False}]
        monkeypatch.setattr(
            navigation, "query", lambda *a: {"success": True, "verdict": "WARN"}
        )
        cli_args.change_impact_fail_on_risk = "WARN"
        assert (
            mcp_commands.handle_mcp_commands(
                cli_args, answers.append, pytest.fail, lambda: "json"
            )
            == 1
        )
    finally:
        host.close()


@pytest.mark.asyncio
async def test_idle_host_uses_notifications_and_io_failure_keeps_local_path(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TSA_RESIDENT", "first-use")
    root = str(tmp_path)
    host = navigation.Host()
    try:
        host.bind(root)
        session = next(navigation._directory(root).glob("session-*"))
        assert (session / "notify").is_fifo()
        host.close()

        def unavailable(*args):
            raise PermissionError("本机不支持命名管道")

        monkeypatch.setattr(os, "mkfifo", unavailable)
        host.bind(root)
        assert navigation.query(root, "callers", {}) is None
        assert not list(navigation._directory(root).glob("session-*"))
    finally:
        host.close()


@pytest.mark.asyncio
async def test_cli_does_not_race_background_input_scan(tmp_path, monkeypatch):
    """在预热完成前不再发起第二轮索引读取，同时让事件循环继续运行。"""
    monkeypatch.setenv("TSA_RESIDENT", "background")
    loaded = asyncio.Event()
    waiting = asyncio.Event()
    calls = []

    def check(root, timeout):
        assert root == str(tmp_path) and timeout == 0
        waiting.set()
        return loaded.is_set()

    async def execute(root, request):
        calls.append(loaded.is_set())
        return b'{"success":true}'

    from tree_sitter_analyzer.resident import loader

    monkeypatch.setattr(loader, "wait", check)
    monkeypatch.setattr(navigation, "_execute", execute)
    host = navigation.Host()
    host.bind(str(tmp_path))
    job = asyncio.create_task(
        asyncio.to_thread(navigation.query, str(tmp_path), "callers", {})
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        assert not calls
        loaded.set()
        assert await job == {"success": True}
        assert calls == [True]
    finally:
        host.close()


def test_endpoint_uses_platform_temp_and_rejects_unprotected_parent(
    tmp_path, monkeypatch
):
    """遵循平台临时目录，拒绝易被其他用户替换的端点。"""
    parent = tmp_path / "runtime"
    parent.mkdir(mode=0o700)
    monkeypatch.setattr(navigation.tempfile, "tempdir", str(parent))
    assert navigation._directory(str(tmp_path)).parent == parent
    parent.chmod(0o777)
    with pytest.raises(PermissionError):
        navigation._directory(str(tmp_path))
    assert navigation.query(str(tmp_path), "callers", {}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "server,client", [("", "a.scip"), ("a.scip", ""), ("a.scip", "b.scip")]
)
async def test_scip_selection_must_agree_before_routing(
    tmp_path, monkeypatch, server, client
):
    monkeypatch.setenv("TSA_RESIDENT", "first-use")
    monkeypatch.setenv("TSA_SCIP_INDEX", server)
    root = str(tmp_path)
    host = navigation.Host()
    host.bind(root)
    try:
        monkeypatch.setattr(navigation, "_TIMEOUT", 0)
        monkeypatch.setenv("TSA_SCIP_INDEX", client)
        assert navigation.query(root, "callers", {"function_name": "target"}) is None
        monkeypatch.setenv("TSA_SCIP_INDEX", f" {server} ")
        assert navigation._live(navigation._directory(root))
    finally:
        host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["open", "publish", "notify"])
async def test_disconnect_only_falls_back_before_publication(
    tmp_path, monkeypatch, stage
):
    monkeypatch.setenv("TSA_RESIDENT", "first-use")
    root = str(tmp_path)
    host = navigation.Host()
    host.bind(root)
    session = next(navigation._directory(root).glob("session-*"))
    try:
        make = navigation.tempfile.mkdtemp
        publish = navigation._publish

        def create_then_close(**kwargs):
            result = make(**kwargs)
            host.close()
            return result

        def close_during_publish(path, data):
            if stage == "publish":
                host.close()
            publish(path, data)
            host.close()

        if stage == "open":
            monkeypatch.setattr(navigation.tempfile, "mkdtemp", create_then_close)
        else:
            monkeypatch.setattr(navigation, "_publish", close_during_publish)
        if stage == "notify":
            with pytest.raises(BrokenPipeError):
                navigation.query(root, "callers", {})
        else:
            assert navigation.query(root, "callers", {}) is None
        assert not session.exists()
    finally:
        host.close()
