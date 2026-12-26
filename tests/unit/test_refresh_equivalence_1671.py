"""等价门（#1671 / #1673）：刷新后发布的索引内容必须等于同一源码的全新重建。

三种情形：(a) 无变化，(b) 编辑一个文件，(c) 新增并删除文件。项目含跨文件调用
（回填结果参与比较）与一个稳定失败文件。比较使用 ``_index_canonical_dump`` 的
规范化转储，排除项见该模块文档（仅时间戳、写入身份与代理键映射）。
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from types import SimpleNamespace

import pytest

from tests.unit._index_canonical_dump import canonical_dump, dump_differences

_FILES = {
    "pkg/__init__.py": "",
    "pkg/core.py": (
        "class Engine:\n"
        "    def run(self):\n"
        "        return helper()\n\n\n"
        "def helper():\n"
        "    return 1\n"
    ),
    "pkg/api.py": (
        "from pkg.core import Engine, helper\n\n\n"
        "def serve():\n"
        "    return Engine().run() + helper()\n"
    ),
    "app.py": "from pkg.api import serve\n\n\ndef main():\n    return serve()\n",
    "broken.py": "def broken():\n    return 4\n",
}
_REASON = 'Lua grammar not installed — pip install "tree-sitter-analyzer[lua]"'


@pytest.fixture
def root(tmp_path, monkeypatch):
    from tree_sitter_analyzer.core.parser import Parser
    from tree_sitter_analyzer.mcp.utils import auto_index_guard

    project = tmp_path / "project"
    for name, text in _FILES.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    original = Parser.parse_code

    def parse_code(self, source_code, language, filename=None, *args, **kwargs):
        if filename is not None and os.path.basename(filename) == "broken.py":
            return SimpleNamespace(success=False, error_message=_REASON)
        return original(self, source_code, language, filename, *args, **kwargs)

    monkeypatch.setattr(Parser, "parse_code", parse_code)
    auto_index_guard.reset()
    yield str(project)
    auto_index_guard.reset()


def _index_project(root):
    from tree_sitter_analyzer.ast_cache import ASTCache

    cache = ASTCache(root)
    try:
        cache.index_project(workers=0)
    finally:
        cache.close()


def _sync(root):
    from tree_sitter_analyzer.ast_cache import ASTCache
    from tree_sitter_analyzer.incremental_sync import IncrementalSync
    from tree_sitter_analyzer.index_source_scope import make_source_scope_descriptor

    scope = make_source_scope_descriptor()
    cache = ASTCache(root)
    try:
        IncrementalSync(cache).sync(
            max_files=scope.certification_max_files,
            exclude_patterns=scope.effective_excludes,
            source_scope=scope,
        )
    finally:
        cache.close()


def _full_index(root, mode="incremental"):
    import asyncio

    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    return asyncio.run(CodeGraphFullIndexTool(root).execute({"mode": mode}))


def _forced_full_index(root):
    _full_index(root, mode="full")


#: #1993：--full-index 的增量刷新（各阶段共用一个连接）与强制重建比较。
_REFRESH = {"index_project": _index_project, "sync": _sync, "full_index": _full_index}
_REBUILD = {**_REFRESH, "full_index": _forced_full_index}


def _prepare(root, route):
    if route == "full_index":
        # #1993：--full-index 有失败文件时不盖章；去掉稳定失败文件才走认证路径。
        os.remove(os.path.join(root, "broken.py"))


def _freshness(root):
    """读者对已发布索引的新鲜度判定：完整性与原因。"""
    import asyncio

    from tree_sitter_analyzer.mcp.tools.codegraph_status_tool import (
        CodeGraphStatusTool,
    )

    status = asyncio.run(CodeGraphStatusTool(root).execute({}))
    return status["snapshot_completeness"], status["oracle_reason"]


def _published_dump(root):
    from tree_sitter_analyzer.cache.generation_routing import resolve_index_location

    location = resolve_index_location(root)
    assert location.published is True
    return canonical_dump(location.path, project_root=root)


def _wipe_index(root):
    cache = os.path.join(root, ".ast-cache")
    # 已封存的版本文件带只读位（RFC-0032 slice 3），删除前先恢复写权限。
    for directory, _dirs, files in os.walk(cache):
        for name in files:
            os.chmod(os.path.join(directory, name), stat.S_IWRITE | stat.S_IREAD)
    shutil.rmtree(cache)


def _write(root, name, text):
    path = os.path.join(root, name)
    with open(path, "w", encoding="utf-8") as stream:
        stream.write(text)
    info = os.stat(path)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))


def _change(root, scenario):
    if scenario == "edit":
        _write(
            root,
            "pkg/core.py",
            _FILES["pkg/core.py"].replace("return 1", "return 2")
            + "\n\ndef extra():\n    return helper()\n",
        )
    elif scenario == "add_delete":
        _write(
            root,
            "pkg/extra.py",
            "from pkg.core import helper\n\n\ndef more():\n    return helper()\n",
        )
        os.remove(os.path.join(root, "pkg/api.py"))
    elif scenario == "touch":
        # #1707：按原字节重写（mtime 设到竞争窗口之外）：零变化，不发布，
        # 新戳记记在 stat 证据里（转储按读者的规则合并）。
        for name in ("pkg/core.py", "app.py"):
            path = os.path.join(root, name)
            with open(path, "rb") as stream:
                data = stream.read()
            with open(path, "wb") as stream:
                stream.write(data)
            past = time.time_ns() - 3_600_000_000_000
            os.utime(path, ns=(past, past))


# slow_ok：每个用例做四次真实刷新（含一次全新重建）并转储两份完整索引。
@pytest.mark.slow_ok
@pytest.mark.parametrize("route", ["index_project", "sync", "full_index"])
@pytest.mark.parametrize(
    "scenario", ["noop", "edit", "add_delete", "touch", "touch_edit"]
)
def test_refreshed_index_equals_a_fresh_rebuild(root, route, scenario) -> None:
    refresh = _REFRESH[route]
    _prepare(root, route)
    refresh(root)
    refresh(root)  # 第二次：父版本带稳定失败记录，零变化判定可用
    if scenario == "touch_edit":
        # 先只改 mtime（零变化刷新），再真正编辑另一个文件：发布的新版本带新戳记。
        _change(root, "touch")
        refresh(root)
        _change(root, "edit")
    else:
        _change(root, scenario)
    refresh(root)
    refreshed = _published_dump(root)
    refreshed_freshness = _freshness(root)

    _wipe_index(root)
    _REBUILD[route](root)
    rebuilt = _published_dump(root)

    assert dump_differences(refreshed, rebuilt) == {}
    assert refreshed["ast_index"]  # 非空：比较的不是两个空库
    # #1993：读者的新鲜度判定也与重建一致。
    assert refreshed_freshness == _freshness(root)


def _failed_incremental_full_index(root, monkeypatch):
    """#1993：编辑后的增量 --full-index 漏记写入：完整重算核对失败闭合。

    返回（是否发布，不一致记录数）。
    """
    from tree_sitter_analyzer.cache import certification_tracking as ct

    _prepare(root, "full_index")
    _full_index(root)
    _change(root, "edit")
    with monkeypatch.context() as patch:
        patch.setattr(ct, "_dirty_groups", lambda _conn: {})  # 模拟漏记的写入
        published = _full_index(root)["published"]
    mismatched = len(ct.mismatches())
    ct.clear_mismatches()  # 预期的失败闭合，不让套件的认证门报错
    return published, mismatched


# slow_ok：两次真实的 --full-index。
@pytest.mark.slow_ok
def test_a_failed_incremental_certification_leaves_the_old_index_stale(
    root, monkeypatch
) -> None:
    # #1993：认证失败、未发布之后，读者不得把旧版本判为新鲜（源码已改）。
    failed = _failed_incremental_full_index(root, monkeypatch)

    assert (failed, _freshness(root)) == (
        (False, 1),
        ("partial", "SOURCE_INDEX_MISMATCH"),
    )


# slow_ok：四次真实的 --full-index（含一次强制重建）并转储两份完整索引。
@pytest.mark.slow_ok
def test_a_retry_after_a_failed_incremental_certification_equals_a_rebuild(
    root, monkeypatch
) -> None:
    # #1993：去掉故障后在同一目录重试增量刷新：须发布，且内容与新鲜度等于强制重建。
    _failed_incremental_full_index(root, monkeypatch)

    retried = _full_index(root)
    refreshed = _published_dump(root)
    refreshed_freshness = _freshness(root)
    _wipe_index(root)
    _forced_full_index(root)
    rebuilt = _published_dump(root)

    assert (
        retried["published"],
        dump_differences(refreshed, rebuilt),
        refreshed_freshness,
    ) == (True, {}, _freshness(root))
