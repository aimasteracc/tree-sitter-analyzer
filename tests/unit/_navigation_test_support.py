"""导航测试的共享项目构造器，避免测试主页重复膨胀。"""

import asyncio
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool
from tree_sitter_analyzer.mcp.tools.search_facade import build_search_facade

INDEXED_SOURCE = "def target():\n    return 'INDEXED_MARKER'\n"
MOVED_SOURCE = "# MOVED_MARKER\n\ndef target():\n    return 'CURRENT_MARKER'\n"


def publish_trace_fixture(root: Path, mode: str) -> None:
    """#2170：要求真实发布完成，让星图和导航读取同一份索引。"""
    result = asyncio.run(
        CodeGraphFullIndexTool(str(root)).execute({"mode": mode, "max_files": 50})
    )
    assert result["published"] is True


def cli_trace_callers(root: Path, target: str, file: str) -> dict[str, Any]:
    """保留 CLI 的参数解析、调用方路由及 JSON 输出。"""
    from tree_sitter_analyzer.cli.commands import mcp_commands
    from tree_sitter_analyzer.cli_main import create_argument_parser

    args = create_argument_parser().parse_args(
        ["--project-root", str(root), "--callers", target, "--callers-file", file]
        + ["--call-no-bodies", "--format", "json"]
    )
    output: list[dict[str, Any]] = []
    code = mcp_commands.handle_mcp_commands(
        args, output.append, pytest.fail, lambda: "json"
    )
    assert (code, len(output)) == (0, 1)
    return output[0]


def reject_certified_capture(monkeypatch: Any) -> None:
    """把重建期间的认证快照捕获转换为立即失败。"""
    import tree_sitter_analyzer.index_snapshot as snapshot_owner

    monkeypatch.setattr(
        snapshot_owner,
        "certified_index_read",
        lambda _root: pytest.fail("重建期间不应捕获认证快照"),
    )


async def assert_sqlite_deadline_falls_back(
    tmp_path: Path, monkeypatch: Any, tool: Any, arguments: dict[str, Any]
) -> None:
    """SQLite 截止异常只能降级正文，不能中断公开查询。"""
    import tree_sitter_analyzer.index_snapshot as snapshot_owner

    @contextmanager
    def interrupted(_project_root):
        raise sqlite3.OperationalError("interrupted")
        yield None

    calls: list[tuple[dict[str, Any], Any, Any]] = []

    async def execute_bound(received, bound_cache, source_reader):
        calls.append((received, bound_cache, source_reader))
        return {"success": True, "fallback": True}

    monkeypatch.setattr(snapshot_owner, "certified_index_read", interrupted)
    monkeypatch.setattr(tool, "_execute_bound", execute_bound)

    result = await tool.execute(arguments)

    assert result == {"success": True, "fallback": True}
    assert calls == [(arguments, None, None)]


class FTSAndLinearCache:
    """同时提供 FTS 命中和线性后缀命中的最小缓存。"""

    fts5_available = True

    def get_conn(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE VIRTUAL TABLE ast_symbols_fts USING fts5(name, kind, docstring)"
        )
        conn.execute(
            "CREATE TABLE ast_symbol_rows"
            "(id INTEGER PRIMARY KEY, name TEXT, kind TEXT, file_path TEXT,"
            " language TEXT, line INTEGER, end_line INTEGER)"
        )
        rows = (
            (1, "Service", "svc.py", 1, 10),
            (2, "UserService", "app.py", 5, 20),
        )
        for row_id, name, file_path, line, end_line in rows:
            conn.execute(
                "INSERT INTO ast_symbol_rows VALUES (?,?,?,?,?,?,?)",
                (row_id, name, "class", file_path, "python", line, end_line),
            )
            conn.execute(
                "INSERT INTO ast_symbols_fts(rowid,name,kind) VALUES (?,?,?)",
                (row_id, name, "class"),
            )
        conn.commit()
        return conn

    def _search_symbols_linear(self, query, language=None):
        return [
            {
                "name": name,
                "kind": "class",
                "file": file_path,
                "language": "python",
                "line": line,
                "end_line": end_line,
            }
            for name, file_path, line, end_line in (
                ("Service", "svc.py", 1, 10),
                ("UserService", "app.py", 5, 20),
            )
        ]


async def published_search(tmp_path: Path) -> tuple[Path, Any, Any]:
    source = tmp_path / "sample.py"
    source.write_text(INDEXED_SOURCE, encoding="utf-8")
    indexed = await CodeGraphFullIndexTool(str(tmp_path)).execute(
        {"mode": "full", "max_files": 10}
    )
    assert indexed["success"] is True
    assert indexed["published"] is True
    facade = build_search_facade(str(tmp_path))
    return source, facade, facade.action_map["symbol"]


def assert_source_failure(
    result: dict[str, Any], operation: str, reason: str, freshness: str
) -> None:
    """精确断言认证失败不会泄漏任何缓存坐标。"""
    assert result == {
        "success": False,
        "error_code": "SOURCE_EVIDENCE_UNAVAILABLE",
        "error": f"{operation} source evidence unavailable: {reason}",
        "source_evidence": {
            "freshness": freshness,
            "snapshot_id": None,
            "source_generation": None,
            "reason": reason,
        },
        "verdict": "ERROR",
        "results": [],
    }


async def verify_certified_search_evidence(tmp_path: Path) -> None:
    """认证搜索必须发布非空 owner 身份和 fresh 证据。"""
    _source, facade, symbol = await published_search(tmp_path)
    result = await facade.execute({"action": "symbol", "query": "target"})
    evidence = result["source_evidence"]
    assert evidence == {
        "freshness": "fresh",
        "snapshot_id": evidence["snapshot_id"],
        "source_generation": evidence["source_generation"],
        "reason": None,
    }
    assert (evidence["snapshot_id"] is None, evidence["source_generation"] is None) == (
        False,
        False,
    )
    symbol._cache.close()


async def verify_uncertified_search_not_found(project: Path) -> None:
    """未认证空结果只能是 WARN，不能冒充 fresh NOT_FOUND。"""
    from tree_sitter_analyzer.mcp.tools.symbol_search_tool import (
        CodeGraphSymbolSearchTool,
    )

    tool = CodeGraphSymbolSearchTool(str(project))
    result = await tool.execute({"query": "missing"})
    assert (result["success"], result["verdict"], result["results"]) == (
        True,
        "WARN",
        [],
    )
    assert result["source_evidence"] == {
        "freshness": "unknown",
        "snapshot_id": None,
        "source_generation": None,
        "reason": "SOURCE_SCOPE_DESCRIPTOR_MISSING",
    }
    tool._cache.close()


async def verify_equal_length_search_rewrite_is_stale(tmp_path: Path) -> None:
    """内容摘要必须识别等长且恢复 mtime 的改写。"""
    source, facade, symbol = await published_search(tmp_path)
    before = source.stat()
    replacement = INDEXED_SOURCE.replace("target", "moved_").replace(
        "INDEXED", "CURRENT"
    )
    assert len(replacement) == len(INDEXED_SOURCE)
    source.write_text(replacement, encoding="utf-8")
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    result = await facade.execute({"action": "symbol", "query": "target"})
    assert_source_failure(result, "Symbol search", "SOURCE_INDEX_MISMATCH", "stale")
    symbol._cache.close()


def assert_no_mixed_source(result: dict[str, Any]) -> None:
    """允许稳定失败或仅坐标成功，但禁止把当前正文贴到旧索引记录。"""
    if result.get("success") is False:
        assert result.get("results", []) == []
        return
    hits = [row for row in result["results"] if row["name"] == "target"]
    assert len(hits) == 1
    hit = hits[0]
    rendered = "\n".join(
        value
        for value in (
            str(hit.get("code", "")),
            str((hit.get("body") or {}).get("content", "")),
        )
        if value
    )
    assert "MOVED_MARKER" not in rendered
    assert "CURRENT_MARKER" not in rendered
    if rendered:
        assert "INDEXED_MARKER" in rendered


def build_indexed_project(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "app.py").write_text(
        "class UserService:\n"
        "    def get_user(self, user_id):\n        return self._find_user(user_id)\n\n"
        "    def _find_user(self, user_id):\n        pass\n\n"
        "def handle_request(request):\n"
        "    svc = UserService()\n    return svc.get_user(1)\n",
        encoding="utf-8",
    )
    (project / "utils.py").write_text(
        "def format_user(user):\n    return str(user)\n\n"
        "def validate_input(data):\n    return bool(data)\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(project))
    # #1625：增量运行现在会认证清单；这里显式保持未认证，供“未认证不可宣称”用例使用。
    cache.index_project(max_files=100, certify_manifest=False)
    cache.close()
    return project


def build_many_relation_project(tmp_path: Path, relation: str) -> str:
    if relation == "callers":
        (tmp_path / "target.py").write_text(
            "def target():\n    return 42\n", encoding="utf-8"
        )
        for i in range(60):
            (tmp_path / f"caller_{i:03d}.py").write_text(
                f"from target import target\n\n\ndef fn_{i:03d}():\n    return target()\n",
                encoding="utf-8",
            )
    else:
        helpers = "\n".join(
            f"def helper_{i:03d}():\n    return {i}\n" for i in range(60)
        )
        (tmp_path / "helpers.py").write_text(helpers, encoding="utf-8")
        calls = "\n    ".join(f"helper_{i:03d}()" for i in range(60))
        imports = ", ".join(f"helper_{i:03d}" for i in range(60))
        (tmp_path / "hub.py").write_text(
            f"from helpers import {imports}\n\n\ndef hub():\n    {calls}\n",
            encoding="utf-8",
        )
    return str(tmp_path)


AMBIGUOUS_PUBLISH_PROJECT = {
    "gen_store.py": (
        "class GenerationStore:\n    def publish(self, item):\n        return item\n"
    ),
    "registry.py": (
        "class Registry:\n    def publish(self, item):\n        return item\n"
    ),
    "app.py": (
        "import gen_store\nimport registry\n\n\n"
        "def relay(x):\n    return x.publish(1)\n"
    ),
    "tests/test_gen_store.py": (
        "import gen_store\nfrom app import relay\n\n\n"
        "def test_relay():\n"
        "    assert relay(gen_store.GenerationStore()) == 1\n\n\n"
        "def test_publish_any(store):\n"
        "    assert store.publish(2) == 2\n"
    ),
}


async def index_ambiguous_publish_project(root: Path) -> str:
    """#1559：两个类都定义 publish，`x.publish()` 的接收者无法解析。"""
    for rel, text in AMBIGUOUS_PUBLISH_PROJECT.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    indexed = await CodeGraphFullIndexTool(str(root)).execute(
        {"mode": "full", "max_files": 20}
    )
    assert indexed["published"] is True
    return str(root)


#: #1619：两个嵌套的同名 ``inner``（无 receiver，qualified_name 相同），各自调用
#: ``apply_budget`` 并各有一个独有的被调函数（``log_a`` / ``log_b``）。
SAME_NAME_NESTED_SOURCE = (
    "def apply_budget(x):\n    return x\n\n\n"
    "def log_a(x):\n    return x\n\n\n"
    "def log_b(x):\n    return x\n\n\n"
    "def outer_a(a):\n"
    "    def inner(b):\n"
    "        return apply_budget(log_a(b))\n"
    "    return inner(a)\n\n\n"
    "def outer_b(a):\n"
    "    def inner(b):\n"
    "        return apply_budget(log_b(b))\n"
    "    return inner(a)\n"
)


async def index_same_name_nested_project(root: Path) -> str:
    """#1619：建立只含 ``pulse.py``（两个同名嵌套 ``inner``）的项目并完成索引。"""
    (root / "pulse.py").write_text(SAME_NAME_NESTED_SOURCE, encoding="utf-8")
    indexed = await CodeGraphFullIndexTool(str(root)).execute(
        {"mode": "full", "max_files": 10}
    )
    assert indexed["published"] is True
    return str(root)


INDICES_PACKAGE = "src/main/java/org/example/indices/"
INDICES_SERVICE = INDICES_PACKAGE + "IndicesService.java"
INDICES_CLUSTER = INDICES_PACKAGE + "ClusterStateService.java"
# 仿照 Elasticsearch 的 IndicesClusterStateService：字段的静态类型是接口，
# 构造器传入实现；经字段的调用只是可能分派（候选），经实现类型的调用是确定调用方。
INDICES_FILES = {
    INDICES_PACKAGE + "AllocatedIndices.java": (
        "package org.example.indices;\n\npublic interface AllocatedIndices {\n"
        "  void createIndex(String name);\n\n  void removeIndex(String name);\n}\n"
    ),
    INDICES_SERVICE: (
        "package org.example.indices;\n\n"
        "public class IndicesService implements AllocatedIndices {\n"
        "  @Override\n  public void createIndex(String name) {}\n\n"
        "  @Override\n  public void removeIndex(String name) {}\n}\n"
    ),
    INDICES_CLUSTER: (
        "package org.example.indices;\n\npublic class ClusterStateService {\n"
        "  private final AllocatedIndices indices;\n\n"
        "  ClusterStateService(IndicesService service) {\n"
        "    this.indices = service;\n  }\n\n"
        "  void applyState(String name) {\n    indices.removeIndex(name);\n  }\n\n"
        "  void updateIndices(String name) {\n    indices.createIndex(name);\n  }\n}\n"
    ),
    INDICES_PACKAGE + "AliasService.java": (
        "package org.example.indices;\n\npublic class AliasService {\n"
        "  void applyAliases(IndicesService service, String name) {\n"
        "    service.removeIndex(name);\n  }\n}\n"
    ),
}
SHARD_FILE = (
    INDICES_PACKAGE + "ShardService.java",
    "package org.example.indices;\n\npublic class ShardService {\n"
    "  void closeShard(AllocatedIndices indices, String name) {\n"
    "    indices.removeIndex(name);\n  }\n\n"
    "  void openShard(IndicesService service, String name) {\n"
    "    service.createIndex(name);\n  }\n}\n",
)
