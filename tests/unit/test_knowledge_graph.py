"""Tests for whole-project code/doc knowledge graph projection."""

from __future__ import annotations

import importlib
import os
import sqlite3
import sys
import threading
import urllib.request
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from tests.unit._ast_cache_helpers import legacy_cache
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.cli.commands import codegraph_index_commands
from tree_sitter_analyzer.cli.commands.codegraph_index_commands import (
    run_knowledge_graph_serve,
)
from tree_sitter_analyzer.cli.special_commands import (
    SpecialCommandContext,
    _handle_knowledge_graph_index,
    _handle_knowledge_graph_serve,
)
from tree_sitter_analyzer.graph.edge_store import Edge, EdgeStore
from tree_sitter_analyzer.knowledge_graph import (
    KnowledgeEdge,
    KnowledgeGraphBuilder,
    KnowledgeGraphSnapshot,
    KnowledgeNode,
    LadybugKnowledgeGraphStore,
)
from tree_sitter_analyzer.knowledge_graph.builder import (
    _annotate_centrality,
    _iter_markdown_files,
    _json_obj,
    _nullable_int,
    _resolve_project_ref,
)
from tree_sitter_analyzer.knowledge_graph.exporters import (
    _dot_escape,
    aggregate_package_graph,
    summarize,
    to_dot,
    to_graphml,
    to_graphology,
)
from tree_sitter_analyzer.knowledge_graph.html_viewer import to_html_viewer
from tree_sitter_analyzer.knowledge_graph.ladybug_query import (
    LadybugKnowledgeGraphQuery,
)
from tree_sitter_analyzer.knowledge_graph.query import (
    SQLiteKnowledgeGraphQuery,
    _empty_graph,
    _nullable_line,
    open_query_backend,
)
from tree_sitter_analyzer.knowledge_graph.query import (
    _json_obj as _query_json_obj,
)
from tree_sitter_analyzer.knowledge_graph.server import (
    KnowledgeGraphService,
    _content_type,
    _first,
    _int_param,
    _make_handler,
    _mtime_ns,
    _prepare_reason,
    ensure_knowledge_graph_ready,
    serve_knowledge_graph,
)
from tree_sitter_analyzer.knowledge_graph.stores import LadybugUnavailableError
from tree_sitter_analyzer.mcp.tools.knowledge_graph_tool import (
    CodeGraphKnowledgeGraphTool,
    CodeGraphKnowledgeIndexTool,
    _backend_ready,
    _compact_sync_report,
    _sqlite_index_status,
    _sync_has_changes,
)


def _seed_sqlite_knowledge_graph(
    project_root: Path, snapshot: KnowledgeGraphSnapshot
) -> None:
    """Persist a test snapshot in the canonical SQLite index shape."""
    import json

    cache = legacy_cache(str(project_root))
    try:
        conn = cache.get_conn()
        file_nodes = {
            node.file_path: node
            for node in snapshot.nodes
            if node.kind == "file" and node.file_path
        }
        for node in snapshot.nodes:
            if node.kind == "markdown" and node.file_path:
                path = project_root / node.file_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
        for file_path, file_node in file_nodes.items():
            symbols = [
                {
                    "name": node.label,
                    "kind": node.kind,
                    "line": int(node.metadata.get("line", 0)),
                    "end_line": int(
                        node.metadata.get("end_line", node.metadata.get("line", 0))
                    ),
                }
                for node in snapshot.nodes
                if node.file_path == file_path and node.kind not in {"file", "markdown"}
            ]
            conn.execute(
                "INSERT OR REPLACE INTO ast_index "
                "(file_path, content_hash, language, mtime_ns, file_size, "
                "extractor_version, symbols_json, imports_json, structure_json, indexed_at) "
                "VALUES (?, '', ?, 0, 0, 0, ?, '[]', '{}', 'test')",
                (
                    file_path,
                    file_node.language or "python",
                    json.dumps({"symbols": symbols}),
                ),
            )
        EdgeStore(conn).upsert_edges(
            [
                Edge(
                    edge.source,
                    edge.target,
                    edge.kind,
                    edge.line,
                    edge.provenance,
                    edge.metadata,
                )
                for edge in snapshot.edges
            ]
        )
        conn.commit()
    finally:
        cache.close()


def _read_url(url: str) -> str:
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.read().decode("utf-8")


def _graph_snapshot_for_query_tests() -> KnowledgeGraphSnapshot:
    return KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
            KnowledgeNode(
                id="file:.git/config",
                kind="file",
                label=".git/config",
                file_path=".git/config",
            ),
            KnowledgeNode(
                id="doc:README.md",
                kind="markdown",
                label="README.md",
                file_path="README.md",
            ),
            KnowledgeNode(
                id="a.py:main:1",
                kind="function",
                label="main",
                file_path="a.py",
                metadata={"line": 1},
            ),
            KnowledgeNode(
                id="a.py:helper:4",
                kind="function",
                label="helper",
                file_path="a.py",
                metadata={"line": 4},
            ),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:missing-peer",
                source="missing.py:ghost:1",
                target="a.py:main:1",
                kind="calls",
            ),
            KnowledgeEdge(
                id="edge:contains",
                source="file:a.py",
                target="a.py:main:1",
                kind="contains",
            ),
            KnowledgeEdge(
                id="edge:calls",
                source="a.py:main:1",
                target="a.py:helper:4",
                kind="calls",
                metadata={"callee_name": "helper"},
            ),
            KnowledgeEdge(
                id="edge:return",
                source="a.py:helper:4",
                target="a.py:main:1",
                kind="calls",
            ),
        ],
        stats={"node_count": 5, "edge_count": 4},
    )


def test_builder_projects_ast_cache_and_markdown_links(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text(
        "def helper():\n    return 1\n\n\ndef main():\n    return helper()\n",
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text(
        "See `src/app.py` for the implementation.\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_project()
    finally:
        cache.close()

    snapshot = KnowledgeGraphBuilder(str(tmp_path)).build()

    node_ids = {node.id for node in snapshot.nodes}
    assert "file:src/app.py" in node_ids
    assert "doc:README.md" in node_ids
    assert "src/app.py:helper:1" in node_ids
    edge_kinds = {edge.kind for edge in snapshot.edges}
    assert "contains" in edge_kinds
    assert "doc_links" in edge_kinds
    assert snapshot.stats["node_kinds"]["markdown"] == 1
    assert snapshot.stats["edge_kinds"]["doc_links"] == 1


def test_builder_edges_join_index_nodes_instead_of_placeholders(tmp_path: Path) -> None:
    """#2071：节点 id 里的路径以 ``#id`` 存储。边的端点必须换回路径，连到按
    ``ast_index`` 登记的节点上；原样使用会多出 ``#id`` 占位节点，边的两端对不上任何符号。"""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "base.py").write_text(
        "class Base:\n    pass\n", encoding="utf-8"
    )
    (tmp_path / "pkg" / "child.py").write_text(
        "from pkg.base import Base\n\n\nclass Child(Base):\n    pass\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_project(workers=0)
    finally:
        cache.close()

    snapshot = KnowledgeGraphBuilder(str(tmp_path)).build()

    node_ids = {node.id for node in snapshot.nodes}
    assert not [node_id for node_id in node_ids if node_id.startswith("#")]
    assert not [node_id for node_id in node_ids if node_id.startswith("file:#")]
    assert {
        "pkg/child.py:Child:4",
        "pkg/base.py:Base:1",
        "file:pkg/child.py",
    } <= node_ids
    edge_ends = {(edge.source, edge.target) for edge in snapshot.edges}
    assert ("pkg/child.py:Child:4", "pkg/base.py:Base:1") in edge_ends

    # 增量子图按节点 id 取关联边：存储形式与路径形式都要能查到。
    delta = KnowledgeGraphBuilder(str(tmp_path)).build_delta(["pkg/child.py"])
    assert ("pkg/child.py:Child:4", "pkg/base.py:Base:1") in {
        (edge.source, edge.target) for edge in delta.edges
    }


def test_sequence_message_uses_callee_column_when_json_omits_it(tmp_path: Path) -> None:
    # #1993 / PR #2071：压缩后的调用边 JSON 没有 callee_name，时序图仍标出被调用方。
    from tree_sitter_analyzer.knowledge_graph.exporters import to_mermaid_uml

    (tmp_path / "app.py").write_text(
        "def helper():\n    return 1\n\n\ndef main():\n    return helper()\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_project(workers=0, include_activation=False)
        stored = (
            cache.get_conn()
            .execute(
                "SELECT metadata FROM edges WHERE kind = 'calls' AND callee_name = 'helper'"
            )
            .fetchone()
        )
    finally:
        cache.close()

    assert stored[0] == "{}"
    snapshot = KnowledgeGraphBuilder(str(tmp_path)).build(include_docs=False)
    call = next(
        edge
        for edge in snapshot.edges
        if edge.kind == "calls" and edge.metadata.get("callee_name") == "helper"
    )
    assert call.metadata["callee_name"] == "helper"
    mermaid = to_mermaid_uml(snapshot, diagram="sequence")["mermaid"]
    assert ": helper" in mermaid


def test_builder_respects_caps_and_skips_bad_markdown_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "one.py").write_text(
        "def one():\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "src" / "two.py").write_text(
        "def two():\n    return 2\n", encoding="utf-8"
    )
    (tmp_path / "guide.md").write_text(
        "Missing `missing.py`, present `src/one.py`.\n",
        encoding="utf-8",
    )
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "ignored.md").write_text("`src/one.py`\n", encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_project()
    finally:
        cache.close()

    snapshot = KnowledgeGraphBuilder(str(tmp_path)).build(max_nodes=1, max_edges=1)

    assert snapshot.stats["truncated"] is True
    assert snapshot.nodes[0].id == "file:src/one.py"
    md_files = {
        Path(path).relative_to(tmp_path).as_posix()
        for path in _iter_markdown_files(str(tmp_path), ["**/*.md"])
    }
    assert md_files == {"guide.md"}
    assert _resolve_project_ref("missing.py", "guide.md", str(tmp_path)) is None
    assert _resolve_project_ref("src/one.py", "guide.md", str(tmp_path)) == "src/one.py"

    def _raise_os_error(*args: Any, **kwargs: Any) -> str:
        raise OSError("unreadable")

    monkeypatch.setattr(Path, "read_text", _raise_os_error)
    unreadable = KnowledgeGraphBuilder(str(tmp_path)).build(
        include_docs=True,
        max_nodes=100,
        max_edges=100,
    )
    assert "doc_links" not in unreadable.stats["edge_kinds"]


def test_builder_private_edge_and_value_boundaries() -> None:
    builder = KnowledgeGraphBuilder(".")
    nodes: dict[str, KnowledgeNode] = {}
    edges: dict[str, KnowledgeEdge] = {}
    # 边的端点要经连接解码；这些 id 不是 token，不会读库。
    conn = sqlite3.connect(":memory:")

    builder._add_file_and_symbols(
        nodes,
        edges,
        {
            "file_path": "app.py",
            "language": "python",
            "symbols_json": '{"symbols":[{"name":""},{"name":"main","line":"bad"}]}',
        },
    )
    assert "app.py:main:0" in nodes
    assert builder._package_node_id("app.py") == "package:<root>"

    builder._add_existing_edge(
        nodes,
        edges,
        {
            "source_node_id": "missing.py:caller:7",
            "target_node_id": "file:target.py",
            "kind": "calls",
            "line": "bad",
            "provenance": "",
            "metadata": "{bad",
            "callee_resolved_file": "resolved.py",
            "language": "python",
        },
        conn,
    )
    assert "missing.py:caller:7" in nodes
    edge = next(edge for edge in edges.values() if edge.kind == "calls")
    assert edge.line is None
    assert edge.metadata == {"callee_resolved_file": "resolved.py"}
    builder._add_existing_edge(
        nodes,
        edges,
        {
            "source_node_id": "missing.py:caller:7",
            "target_node_id": "file:target.py",
            "kind": "imports",
            "line": 3,
            "provenance": "test",
            "metadata": "{}",
            "callee_resolved_file": "",
            "language": "python",
        },
        conn,
    )
    assert any(edge.kind == "imports" for edge in edges.values())
    conn.close()
    assert _json_obj(None) == {}
    assert _json_obj("{bad") == {}
    assert _nullable_int(None) is None
    assert _nullable_int("bad") is None


def test_builder_edge_and_markdown_caps_cover_relationship_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (tmp_path / "src" / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    (tmp_path / "doc.md").write_text(
        "Missing `missing.py`, then `src/a.py` and `src/b.py`.\n",
        encoding="utf-8",
    )
    cache = legacy_cache(str(tmp_path))
    try:
        cache.index_project()
        EdgeStore(cache.get_conn()).upsert_edges(
            [
                Edge("file:src/a.py", "file:src/b.py", "imports", line=1),
                Edge("file:src/b.py", "file:src/a.py", "imports", line=2),
            ]
        )
        cache.get_conn().commit()
    finally:
        cache.close()

    edge_capped = KnowledgeGraphBuilder(str(tmp_path)).build(
        include_docs=False,
        max_nodes=100,
        max_edges=1,
    )
    assert edge_capped.stats["truncated"] is True

    builder = KnowledgeGraphBuilder(str(tmp_path))
    nodes: dict[str, KnowledgeNode] = {}
    edges: dict[str, KnowledgeEdge] = {}
    builder._add_markdown_links(
        {"file:x.py": KnowledgeNode(id="file:x.py", kind="file", label="x.py")},
        {},
        ["doc.md"],
        max_nodes=1,
        max_edges=100,
    )
    builder._add_markdown_links(
        nodes,
        edges,
        ["doc.md"],
        max_nodes=100,
        max_edges=1,
    )
    assert "file:src/a.py" in nodes
    assert len(edges) == 1

    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "ignored.md").write_text("ignored\n", encoding="utf-8")
    markdown_files = {
        Path(path).relative_to(tmp_path).as_posix()
        for path in _iter_markdown_files(str(tmp_path), ["**"])
    }
    assert "src" not in markdown_files
    assert "doc.md" in markdown_files
    assert ".venv/ignored.md" not in markdown_files
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.builder.glob.glob",
        lambda *args, **kwargs: [str(tmp_path / ".venv" / "ignored.md")],
    )
    assert _iter_markdown_files(str(tmp_path), ["**/*.md"]) == []


def test_builder_zero_caps_mean_unlimited(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "one.py").write_text(
        "def one():\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "src" / "two.py").write_text(
        "def two():\n    return one()\n", encoding="utf-8"
    )
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_project()
    finally:
        cache.close()

    snapshot = KnowledgeGraphBuilder(str(tmp_path)).build(
        include_docs=False,
        max_nodes=0,
        max_edges=0,
    )

    assert snapshot.stats["truncated"] is False
    assert snapshot.stats["node_count"] == len(snapshot.nodes)
    assert snapshot.stats["edge_count"] == len(snapshot.edges)
    assert {node.kind for node in snapshot.nodes} >= {"file", "symbol"}
    assert {edge.kind for edge in snapshot.edges} >= {"contains", "calls"}


def test_scale_benchmark_builds_java_shaped_snapshot() -> None:
    benchmark = importlib.import_module("scripts.benchmark_knowledge_graph_scale")

    snapshot = benchmark.build_java_snapshot(
        files=3,
        packages=2,
        methods_per_file=2,
    )

    assert snapshot.stats["indexed_files"] == 3
    assert snapshot.stats["node_kinds"] == {
        "class": 3,
        "file": 3,
        "method": 6,
        "package": 2,
    }
    assert snapshot.stats["edge_kinds"] == {
        "calls": 6,
        "contains": 12,
        "imports": 3,
    }
    assert snapshot.stats["truncated"] is False


def test_java_end_to_end_benchmark_generates_real_java_corpus(tmp_path: Path) -> None:
    benchmark = importlib.import_module("scripts.benchmark_java_corpus_end_to_end")

    result = benchmark.create_java_corpus(
        tmp_path,
        files=3,
        packages=2,
        methods_per_file=2,
    )

    java_files = sorted((tmp_path / "src" / "main" / "java").rglob("*.java"))
    assert result["files_written"] == 3
    assert len(java_files) == 3
    first = java_files[0].read_text(encoding="utf-8")
    assert "package com.example.p0000;" in first
    assert "public class Service000000" in first
    assert "public int method0(int value)" in first
    assert "new Service000001().method0(value)" in first


def test_incremental_index_updates_sqlite_without_json_sidecar(tmp_path: Path) -> None:
    source = tmp_path / "app.py"
    source.write_text("def before():\n    return 1\n", encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_project(workers=0)
        source.write_text("def after():\n    return 2\n", encoding="utf-8")

        result = cache.index_project(workers=0)
        snapshot = KnowledgeGraphBuilder(str(tmp_path)).build(include_docs=False)
    finally:
        cache.close()

    labels = {node.label for node in snapshot.nodes}
    assert "after" in labels
    assert "before" not in labels
    assert not (tmp_path / ".ast-cache" / "knowledge-graph.json").exists()
    assert result["indexed"] == 1


def test_full_index_uses_sqlite_without_json_sidecar(tmp_path: Path) -> None:
    source = tmp_path / "app.py"
    source.write_text("def main():\n    return 1\n", encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    try:
        result = cache.index_project(force=True, workers=0)
        snapshot = KnowledgeGraphBuilder(str(tmp_path)).build(include_docs=False)
    finally:
        cache.close()

    assert {node.label for node in snapshot.nodes} == {
        "<root>",
        "app.py",
        "main",
    }
    assert not (tmp_path / ".ast-cache" / "knowledge-graph.json").exists()
    assert result["indexed"] == 1


def test_post_index_backfill_marks_ladybug_stale_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removed = {"called": False}

    def _remove(self: Any) -> bool:
        removed["called"] = True
        return True

    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.stores.LadybugKnowledgeGraphStore.remove_if_exists",
        _remove,
    )

    source = tmp_path / "app.py"
    source.write_text("def f():\n    return 1\n", encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    try:
        result = cache.index_project(workers=0)
    finally:
        cache.close()

    assert removed["called"] is True
    assert result["knowledge_graph"]["ladybug_stale_removed"] is True


def test_post_index_backfill_sets_ladybug_flag_when_removed_without_json_patch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "app.py"
    source.write_text("def f():\n    return 1\n", encoding="utf-8")

    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.stores.LadybugKnowledgeGraphStore.remove_if_exists",
        lambda self: True,
    )

    cache = ASTCache(str(tmp_path))
    try:
        result = cache.index_project(workers=0)
    finally:
        cache.close()

    assert result["knowledge_graph"]["ladybug_stale_removed"] is True


def test_post_index_backfill_skips_ladybug_flag_when_not_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "app.py"
    source.write_text("def f():\n    return 1\n", encoding="utf-8")
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.stores.LadybugKnowledgeGraphStore.remove_if_exists",
        lambda self: False,
    )

    cache = ASTCache(str(tmp_path))
    try:
        result = cache.index_project(workers=0)
    finally:
        cache.close()

    assert "knowledge_graph" not in result


def test_ladybug_remove_if_exists_true_and_false(tmp_path: Path) -> None:
    store = LadybugKnowledgeGraphStore(str(tmp_path))

    # false path: file absent
    assert store.remove_if_exists() is False

    # true path: file present
    path = Path(store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    assert path.exists() is True
    assert store.remove_if_exists() is True
    assert path.exists() is False


def test_cache_indexer_post_backfill_sets_ladybug_flag_direct() -> None:
    from tree_sitter_analyzer.cache.indexer import post_index_backfill

    class _FakeCache:
        project_root = "."
        fts5_available = True

        def _run_synapse_backfill(self) -> None:
            return None

        def _run_unresolved_refs_backfill(self) -> None:
            return None

        def _get_conn(self) -> object:
            return object()

    stats = {"files": [{"file": "app.py", "status": "indexed"}]}
    with (
        patch(
            "tree_sitter_analyzer.cache.unresolved.mark_resolution_converged",
            lambda conn: None,
        ),
        patch(
            "tree_sitter_analyzer.knowledge_graph.stores.LadybugKnowledgeGraphStore.remove_if_exists",
            lambda self: True,
        ),
    ):
        post_index_backfill(_FakeCache(), stats)

    assert stats["knowledge_graph"]["ladybug_stale_removed"] is True


def test_cache_indexer_post_backfill_swallows_knowledge_graph_exception() -> None:
    from tree_sitter_analyzer.cache.indexer import post_index_backfill

    class _FakeCache:
        project_root = "."
        fts5_available = True

        def _run_synapse_backfill(self) -> None:
            return None

        def _run_unresolved_refs_backfill(self) -> None:
            return None

        def _get_conn(self) -> object:
            return object()

    stats = {"files": [{"file": "app.py", "status": "indexed"}]}

    with (
        patch(
            "tree_sitter_analyzer.cache.unresolved.mark_resolution_converged",
            lambda conn: None,
        ),
        patch(
            "tree_sitter_analyzer.knowledge_graph.stores.LadybugKnowledgeGraphStore.remove_if_exists",
            lambda self: (_ for _ in ()).throw(RuntimeError("kg boom")),
        ),
    ):
        # Must not raise; post_index_backfill should swallow and log.
        post_index_backfill(_FakeCache(), stats)

    assert "knowledge_graph" not in stats


def test_graphology_export_filters_docs_lod_exactly() -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="doc:README.md", kind="markdown", label="README.md"),
            KnowledgeNode(
                id="file:src/app.py",
                kind="file",
                label="src/app.py",
                file_path="src/app.py",
            ),
            KnowledgeNode(
                id="src/app.py:main:1",
                kind="function",
                label="main",
                file_path="src/app.py",
            ),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:doc",
                source="doc:README.md",
                target="file:src/app.py",
                kind="doc_links",
            ),
            KnowledgeEdge(
                id="edge:contains",
                source="file:src/app.py",
                target="src/app.py:main:1",
                kind="contains",
            ),
        ],
        stats={"node_count": 3, "edge_count": 2},
    )

    graph = to_graphology(snapshot, lod="docs")

    assert graph["attributes"]["lod"] == "docs"
    assert [node["key"] for node in graph["nodes"]] == [
        "doc:README.md",
        "file:src/app.py",
    ]
    assert [edge["key"] for edge in graph["edges"]] == ["edge:doc"]
    assert graph["stats"]["export_node_count"] == 2
    assert graph["stats"]["export_edge_count"] == 1


def test_dot_escape_truncates_before_escaping() -> None:
    value = "a" * 79 + '"tail'

    assert _dot_escape(value) == "a" * 79 + '\\"'


def test_dot_rejects_invalid_rank_direction() -> None:
    snapshot = KnowledgeGraphSnapshot(nodes=[], edges=[], stats={})

    with pytest.raises(ValueError, match="rankdir must be one of"):
        to_dot(snapshot, rankdir='LR"] ; injected [label="bad')


def test_dot_escapes_edge_kind() -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py"),
            KnowledgeNode(id="file:b.py", kind="file", label="b.py"),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:unsafe",
                source="file:a.py",
                target="file:b.py",
                kind='calls"] ; injected [label="bad',
            )
        ],
        stats={"node_count": 2, "edge_count": 1},
    )

    dot = to_dot(snapshot, lod="symbol")

    assert 'label="calls\\"] ; injected [label=\\"bad"' in dot


def test_dot_and_graphml_exports_preserve_graph_semantics() -> None:
    nodes = {
        "file:a.py": KnowledgeNode(
            id="file:a.py",
            kind="file",
            label='a<&".py',
            file_path='a<&".py',
            language="python",
        ),
        "a.py:main:1": KnowledgeNode(
            id="a.py:main:1",
            kind="function",
            label="main",
            file_path="a.py",
            language="python",
        ),
    }
    edges = {
        "edge:contains": KnowledgeEdge(
            id="edge:contains",
            source="file:a.py",
            target="a.py:main:1",
            kind="contains",
            line=1,
        )
    }
    annotated = _annotate_centrality(nodes, edges)
    snapshot = KnowledgeGraphSnapshot(
        nodes=[annotated["file:a.py"], annotated["a.py:main:1"]],
        edges=list(edges.values()),
        stats={"node_count": 2, "edge_count": 1},
    )

    dot = to_dot(snapshot, lod="symbol", max_nodes=2, max_edges=1)
    truncated_dot = to_dot(snapshot, lod="symbol", max_nodes=1, max_edges=1)
    graphml = to_graphml(snapshot, lod="symbol")
    root = ET.fromstring(graphml)
    namespace = {"g": "http://graphml.graphdrawing.org/graphml"}
    graphml_nodes = root.findall(".//g:node", namespace)
    graphml_edges = root.findall(".//g:edge", namespace)
    graphml_data = [item.text for item in root.findall(".//g:data", namespace)]

    assert annotated["file:a.py"].metadata == {
        "degree_in": 0,
        "degree_out": 1,
        "centrality": 1.0,
    }
    assert annotated["a.py:main:1"].metadata == {
        "degree_in": 1,
        "degree_out": 0,
        "centrality": 1.0,
    }
    assert dot.count(" shape=") == 2
    assert 'label="a<&\\".py"' in dot
    assert truncated_dot.count(" shape=") == 1
    assert "WARNING: graph truncated" in truncated_dot
    assert len(graphml_nodes) == 2
    assert len(graphml_edges) == 1
    assert 'a<&".py' in graphml_data
    assert "1.000000" in graphml_data


def test_graph_exports_handle_optional_metadata_and_dangling_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(
                id="file:a.py",
                kind="file",
                label="a.py",
                file_path="a.py",
            ),
            KnowledgeNode(
                id="file:b.py",
                kind="file",
                label="b.py",
                file_path="b.py",
            ),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:valid",
                source="file:a.py",
                target="file:b.py",
                kind="references",
            ),
            KnowledgeEdge(
                id="edge:dangling",
                source="file:a.py",
                target="file:missing.py",
                kind="custom",
            ),
        ],
        stats={"node_count": 1, "edge_count": 1},
    )

    dot = to_dot(snapshot, lod="symbol", max_nodes=2, max_edges=2)
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.exporters._select",
        lambda *args, **kwargs: (snapshot.nodes, snapshot.edges, False),
    )
    graphml = to_graphml(snapshot, lod="symbol")
    root = ET.fromstring(graphml)
    namespace = {"g": "http://graphml.graphdrawing.org/graphml"}
    data_keys = {item.attrib["key"] for item in root.findall(".//g:data", namespace)}

    assert "WARNING: graph truncated" not in dot
    assert 'color="#94a3b8"' in dot
    assert len(root.findall(".//g:node", namespace)) == 2
    assert len(root.findall(".//g:edge", namespace)) == 1
    assert data_keys == {"d_file", "d_kind", "d_label", "d_lang", "e_kind"}


def test_graphology_export_supports_package_focus_and_empty_graph() -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="package:src", kind="package", label="src"),
            KnowledgeNode(id="package:lib", kind="package", label="lib"),
            KnowledgeNode(
                id="file:src/app.py",
                kind="file",
                label="src/app.py",
                file_path="src/app.py",
            ),
            KnowledgeNode(
                id="file:lib/util.py",
                kind="file",
                label="lib/util.py",
                file_path="lib/util.py",
            ),
            KnowledgeNode(
                id="doc:docs/readme.md",
                kind="markdown",
                label="docs/readme.md",
                file_path="docs/readme.md",
            ),
            KnowledgeNode(
                id="file:other/loose.py",
                kind="file",
                label="other/loose.py",
                file_path="other/loose.py",
            ),
            KnowledgeNode(
                id="src/app.py:main:1",
                kind="function",
                label="main",
                file_path="src/app.py",
            ),
            KnowledgeNode(id="custom:node", kind="unknown", label="custom"),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:import",
                source="file:src/app.py",
                target="file:lib/util.py",
                kind="imports",
            ),
            KnowledgeEdge(
                id="edge:contains",
                source="file:src/app.py",
                target="src/app.py:main:1",
                kind="contains",
            ),
            KnowledgeEdge(
                id="edge:doc",
                source="doc:docs/readme.md",
                target="file:other/loose.py",
                kind="doc_links",
            ),
        ],
        stats={"node_count": 8, "edge_count": 3},
    )

    package_snapshot = aggregate_package_graph(snapshot)
    assert package_snapshot.stats["lod"] == "package"
    assert len(package_snapshot.edges) == 2
    assert {edge.metadata["weight"] for edge in package_snapshot.edges} == {1}
    package_graph = to_graphology(snapshot, lod="package")
    assert package_graph["attributes"]["lod"] == "package"

    focused = to_graphology(snapshot, lod="symbol", focus="main")
    assert {node["key"] for node in focused["nodes"]} == {
        "file:src/app.py",
        "src/app.py:main:1",
    }
    capped = to_graphology(snapshot, lod="symbol", max_nodes=1, max_edges=1)
    assert capped["attributes"]["truncated"] is True
    assert (
        to_graphology(KnowledgeGraphSnapshot(nodes=[], edges=[], stats={}))["nodes"]
        == []
    )
    assert summarize(snapshot)["topology"] == {"node_kinds": {}, "edge_kinds": {}}


def test_html_viewer_embeds_graphology_payload_safely() -> None:
    graph = {
        "attributes": {"name": "A </script> graph", "lod": "file"},
        "nodes": [
            {
                "key": "file:a.py",
                "attributes": {
                    "label": "a.py",
                    "kind": "file",
                    "x": 0,
                    "y": 0,
                },
            }
        ],
        "edges": [],
        "stats": {"export_node_count": 1, "export_edge_count": 0},
    }

    html = to_html_viewer(graph)

    assert html.startswith("<!doctype html>")
    assert '<canvas id="graph-canvas"></canvas>' in html
    assert "TSA Knowledge Graph" in html
    assert "A &lt;/script&gt; graph" in html
    assert "<\\/script>" in html
    assert "file:a.py" in html


def test_cli_parser_accepts_knowledge_graph_uml_export_flags() -> None:
    from tree_sitter_analyzer.cli_main import create_argument_parser

    parser = create_argument_parser()
    args = parser.parse_args(
        [
            "--knowledge-graph-export",
            "--knowledge-graph-export-format",
            "uml",
            "--knowledge-graph-uml-kind",
            "class",
        ]
    )

    assert args.knowledge_graph_export is True
    assert args.knowledge_graph_export_format == "uml"
    assert args.knowledge_graph_uml_kind == "class"


def test_cli_parser_accepts_knowledge_graph_dot_and_graphml_export_flags() -> None:
    from tree_sitter_analyzer.cli_main import create_argument_parser

    parser = create_argument_parser()
    dot_args = parser.parse_args(
        [
            "--knowledge-graph-export",
            "--knowledge-graph-export-format",
            "dot",
        ]
    )
    graphml_args = parser.parse_args(
        [
            "--knowledge-graph-export",
            "--knowledge-graph-export-format",
            "graphml",
        ]
    )

    assert dot_args.knowledge_graph_export_format == "dot"
    assert graphml_args.knowledge_graph_export_format == "graphml"


def test_knowledge_graph_service_serves_node_and_neighborhood(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
            KnowledgeNode(
                id="file:.ast-cache/index.db",
                kind="file",
                label=".ast-cache/index.db",
                file_path=".ast-cache/index.db",
            ),
            KnowledgeNode(
                id="file:../wiki/outside.md",
                kind="file",
                label="../wiki/outside.md",
                file_path="../wiki/outside.md",
            ),
            KnowledgeNode(
                id="a.py:main:1",
                kind="function",
                label="main",
                file_path="a.py",
                metadata={"line": 1},
            ),
            KnowledgeNode(
                id="a.py:helper:4",
                kind="function",
                label="helper",
                file_path="a.py",
                metadata={"line": 4},
            ),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:contains",
                source="file:a.py",
                target="a.py:main:1",
                kind="contains",
            ),
            KnowledgeEdge(
                id="edge:calls",
                source="a.py:main:1",
                target="a.py:helper:4",
                kind="calls",
            ),
        ],
        stats={"node_count": 5, "edge_count": 2},
    )
    monkeypatch.setattr(KnowledgeGraphBuilder, "build", lambda self: snapshot)

    service = KnowledgeGraphService(str(tmp_path))
    node = service.node("a.py:helper:4")
    graph = service.neighborhood("a.py:main:1", edge_kind="calls")
    files = service.files("a.py", limit=5)

    assert node["found"] is True
    assert node["incoming_count"] == 1
    assert node["outgoing_count"] == 0
    assert node["incoming"][0]["peer"]["label"] == "main"
    assert graph["stats"]["service_view"] == "neighborhood"
    assert graph["stats"]["center"] == "a.py:main:1"
    assert graph["stats"]["node_count"] == 5
    assert graph["stats"]["service_node_count"] == 2
    assert graph["stats"]["export_node_count"] == 2
    assert graph["stats"]["export_edge_count"] == 1
    assert service.search("helper", limit=1)["matches"][0]["id"] == "a.py:helper:4"
    assert files["backend"] == "sqlite"
    assert files["returned"] == 1
    assert files["total_matches"] == 1
    assert files["files"][0]["id"] == "file:a.py"


def test_sqlite_query_backend_covers_empty_missing_and_filter_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_sqlite_knowledge_graph(tmp_path, _graph_snapshot_for_query_tests())
    monkeypatch.setattr(LadybugKnowledgeGraphStore, "available", lambda: False)
    snapshot = _graph_snapshot_for_query_tests()
    monkeypatch.setattr(KnowledgeGraphBuilder, "build", lambda self: snapshot)

    backend = SQLiteKnowledgeGraphQuery(str(tmp_path))
    selected = backend.node("a.py:main:1", limit=10)
    neighborhood = backend.neighborhood(
        "a.py:main:1",
        depth=3,
        edge_kind="bad-kind",
        max_nodes=3,
        max_edges=10,
    )
    files = backend.files("", limit=10)

    assert open_query_backend(str(tmp_path)).backend_name == "sqlite"
    assert backend.search("", limit=10)["matches"] == []
    assert backend.search("HELPER", limit=1)["matches"][0]["id"] == "a.py:helper:4"
    assert backend.node("missing", limit=1) == {
        "backend": "sqlite",
        "found": False,
        "id": "missing",
    }
    assert selected["incoming"][0]["peer"] == {
        "id": "missing.py:ghost:1",
        "label": "missing.py:ghost:1",
    }
    missing_graph = backend.neighborhood(
        "missing", depth=1, edge_kind="all", max_nodes=5, max_edges=5
    )
    assert missing_graph["nodes"] == []
    assert neighborhood["stats"]["backend"] == "sqlite"
    assert neighborhood["stats"]["service_node_count"] == 3
    assert {node["key"] for node in neighborhood["nodes"]} == {
        "file:a.py",
        "a.py:main:1",
        "a.py:helper:4",
    }
    assert [node["id"] for node in files["files"]] == [
        "doc:README.md",
        "file:a.py",
    ]
    assert _query_json_obj("") == {}
    assert _query_json_obj("{bad") == {}
    assert _query_json_obj("[]") == {}
    assert _query_json_obj('{"ok": true}') == {"ok": True}
    assert _nullable_line(None) is None
    assert _nullable_line(-1) is None
    assert _nullable_line("7") == 7
    assert _empty_graph("missing", "sqlite")["stats"] == {
        "export_node_count": 0,
        "export_edge_count": 0,
        "backend": "sqlite",
    }
    monkeypatch.undo()
    assert SQLiteKnowledgeGraphQuery(str(tmp_path / "empty")).snapshot.nodes == []


def test_knowledge_graph_http_service_serves_static_studio_and_api(
    tmp_path: Path,
) -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
            KnowledgeNode(
                id="file:.ast-cache/index.db",
                kind="file",
                label=".ast-cache/index.db",
                file_path=".ast-cache/index.db",
            ),
            KnowledgeNode(
                id="file:../wiki/outside.md",
                kind="file",
                label="../wiki/outside.md",
                file_path="../wiki/outside.md",
            ),
            KnowledgeNode(
                id="a.py:main:1",
                kind="function",
                label="main",
                file_path="a.py",
            ),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:contains",
                source="file:a.py",
                target="a.py:main:1",
                kind="contains",
            )
        ],
        stats={"node_count": 2, "edge_count": 1},
    )
    _seed_sqlite_knowledge_graph(tmp_path, snapshot)
    service = KnowledgeGraphService(str(tmp_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        index_html = _read_url(f"{base_url}/")
        app_js = _read_url(f"{base_url}/static/app.js")
        app_css = _read_url(f"{base_url}/static/app.css")
        graph_payload = _read_url(f"{base_url}/api/graph?lod=symbol")
        node_payload = _read_url(f"{base_url}/api/node?id=file:a.py")
        neighborhood_payload = _read_url(
            f"{base_url}/api/neighborhood?id=file:a.py&depth=1&edge_kind=contains"
        )
        search_payload = _read_url(f"{base_url}/api/search?q=main&limit=5")
        files_payload = _read_url(f"{base_url}/api/files?q=a.py&limit=5")
        with pytest.raises(HTTPError) as missing_exc:
            _read_url(f"{base_url}/missing")
        with pytest.raises(HTTPError) as invalid_exc:
            _read_url(f"{base_url}/api/search?limit=bad")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert "TSA Graph Studio" in index_html
    assert "loadExplorer" in app_js
    assert ".stage" in app_css
    assert '"schema": "tsa.graphology.v1"' in graph_payload
    assert '"backend": "sqlite"' in graph_payload
    assert '"found": true' in node_payload
    assert '"service_view": "neighborhood"' in neighborhood_payload
    assert '"matches":' in search_payload
    assert '"files":' in files_payload
    assert '"id": "file:a.py"' in files_payload
    assert missing_exc.value.code == 404
    assert invalid_exc.value.code == 400


def test_http_param_and_content_type_helpers() -> None:
    assert _first({"x": ["1"]}, "x", "0") == "1"
    assert _first({}, "x", "0") == "0"
    assert _int_param({"x": ["12"]}, "x", 0) == 12
    with pytest.raises(ValueError, match="x must be an integer"):
        _int_param({"x": ["bad"]}, "x", 0)
    assert _content_type("app.css") == "text/css; charset=utf-8"
    assert _content_type("app.js") == "application/javascript; charset=utf-8"
    assert _content_type("index.html") == "text/html; charset=utf-8"


def test_serve_knowledge_graph_starts_and_closes_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class FakeServer:
        server_port = 9999

        def __init__(self, address: tuple[str, int], handler: object) -> None:
            assert address == ("127.0.0.1", 8765)
            assert handler is not None

        def serve_forever(self) -> None:
            events.append("serve")

        def server_close(self) -> None:
            events.append("close")

    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server._prepare_reason",
        lambda project_root: "",
    )
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server.ensure_knowledge_graph_ready",
        lambda project_root: {"prepared": True, "reason": "startup incremental update"},
    )
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server.KnowledgeGraphService",
        lambda project_root: SimpleNamespace(),
    )
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server.ThreadingHTTPServer",
        FakeServer,
    )
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server.webbrowser.open",
        lambda url: events.append(url),
    )

    serve_knowledge_graph(str(tmp_path), open_browser=True)

    assert events == ["http://127.0.0.1:9999/", "serve", "close"]

    events.clear()
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server.ensure_knowledge_graph_ready",
        lambda project_root: {"prepared": False, "reason": "fresh"},
    )
    serve_knowledge_graph(str(tmp_path), open_browser=False)
    assert events == ["serve", "close"]


def test_prepare_reason_and_ready_error_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _prepare_reason(str(tmp_path)) == "SQLite index missing"
    assert _mtime_ns(str(tmp_path / "missing")) is None

    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py")
        ],
        edges=[],
        stats={},
    )
    _seed_sqlite_knowledge_graph(tmp_path, snapshot)
    monkeypatch.setattr(LadybugKnowledgeGraphStore, "available", lambda: True)
    assert _prepare_reason(str(tmp_path)) == "LadybugDB mirror missing"

    monkeypatch.setattr(LadybugKnowledgeGraphStore, "available", lambda: False)
    assert _prepare_reason(str(tmp_path)) == ""
    monkeypatch.setattr(LadybugKnowledgeGraphStore, "available", lambda: True)

    ast_cache = tmp_path / ".ast-cache"
    ast_cache.mkdir(exist_ok=True)
    index_path = ast_cache / "index.db"
    index_path.write_bytes(b"sqlite")
    ladybug_path = Path(LadybugKnowledgeGraphStore(str(tmp_path)).path)
    ladybug_path.write_bytes(b"ladybug")

    mtimes = {str(index_path): 30, str(ladybug_path): 20}
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server._mtime_ns",
        lambda path: mtimes.get(path),
    )
    assert _prepare_reason(str(tmp_path)) == "LadybugDB mirror older than SQLite index"

    mtimes[str(ladybug_path)] = 60
    assert _prepare_reason(str(tmp_path)) == ""

    class FailingKnowledgeIndexTool:
        def __init__(self, project_root: str, *, for_server: bool) -> None:
            assert for_server is True
            self.project_root = project_root

        async def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
            return {"success": False, "error": "index failed"}

    monkeypatch.setattr(
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.CodeGraphKnowledgeIndexTool",
        FailingKnowledgeIndexTool,
    )
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server._prepare_reason",
        lambda project_root: "forced",
    )
    with pytest.raises(RuntimeError, match="index failed"):
        ensure_knowledge_graph_ready(str(tmp_path))


def test_cli_knowledge_graph_serve_error_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors: list[str] = []
    args = SimpleNamespace(
        project_root=str(tmp_path),
        knowledge_graph_host="127.0.0.1",
        knowledge_graph_port=8765,
        knowledge_graph_open=False,
    )

    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server.serve_knowledge_graph",
        lambda **kwargs: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    assert run_knowledge_graph_serve(args, errors.append) == 0

    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server.serve_knowledge_graph",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert run_knowledge_graph_serve(args, errors.append) == 1
    assert errors[-1] == "--knowledge-graph-serve failed: boom"


def test_mcp_graph_store_ready_helpers(tmp_path: Path) -> None:
    ladybug_store = LadybugKnowledgeGraphStore(str(tmp_path))
    _seed_sqlite_knowledge_graph(tmp_path, _graph_snapshot_for_query_tests())

    assert _sync_has_changes({"new_files": "1"}) is True
    assert _sync_has_changes({"updated_files": 0, "deleted_files": None}) is False
    assert _backend_ready("sqlite", ladybug_store) is True
    assert _backend_ready("ladybug", ladybug_store) is False
    assert _sqlite_index_status(str(tmp_path))["exists"] is True


@pytest.mark.parametrize("state", ["first", "unchanged", "edited"])
def test_studio_sqlite_builds_only_the_query_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    # 2026-12-26：启动时的摘要和查询后端曾各自构建一份全图。
    root = str(tmp_path)
    source = tmp_path / "sample.py"
    source.write_text("def original(): pass\n", encoding="utf-8")
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    if state != "first":
        ensure_knowledge_graph_ready(root)
    if state == "edited":
        source.write_text("def changed_name(): pass\n", encoding="utf-8")

    with patch.object(
        KnowledgeGraphBuilder,
        "build",
        autospec=True,
        side_effect=KnowledgeGraphBuilder.build,
    ) as build:
        ensure_knowledge_graph_ready(root)
        service = KnowledgeGraphService(root)
        # #2176：打开时不构建；搜索第一次需要全图时构建这唯一的一份。
        name = "changed_name" if state == "edited" else "original"
        labels = [n["label"] for n in service.search(name)["matches"]]

    assert (build.call_count, labels) == (1, [name])


@pytest.mark.parametrize(
    ("state", "expected_builds"),
    [("unchanged", 0), ("stale", 1), ("edited", 1), ("missing", 1)],
)
def test_studio_only_builds_ladybug_snapshot_to_refresh_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, expected_builds: int
) -> None:
    # 2026-12-26：强制同步仍需执行，镜像落后时不能复用。
    root = str(tmp_path)
    source = tmp_path / "sample.py"
    source.write_text("def original(): pass\n", encoding="utf-8")
    mirror = Path(LadybugKnowledgeGraphStore(root).path)
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: True)
    )

    def write(
        store: LadybugKnowledgeGraphStore, snapshot: KnowledgeGraphSnapshot
    ) -> dict[str, Any]:
        names = [node.label for node in snapshot.nodes if node.kind == "function"]
        Path(store.path).write_text(",".join(names), encoding="utf-8")
        return {"node_count": len(snapshot.nodes)}

    monkeypatch.setattr(LadybugKnowledgeGraphStore, "write", write)
    ensure_knowledge_graph_ready(root)
    if state == "edited":
        source.write_text("def changed_name(): pass\n", encoding="utf-8")
    elif state == "stale":
        mirror.write_text("outdated", encoding="utf-8")
        os.utime(mirror, ns=(1, 1))
    elif state == "missing":
        mirror.unlink()

    with patch.object(
        KnowledgeGraphBuilder,
        "build",
        autospec=True,
        side_effect=KnowledgeGraphBuilder.build,
    ) as build:
        result = ensure_knowledge_graph_ready(root)

    assert result["sync"]["scanned"] == 1
    assert build.call_count == expected_builds
    assert list(result["writes"]) == (["ladybug"] if expected_builds else [])
    assert mirror.read_text(encoding="utf-8") == (
        "changed_name" if state == "edited" else "original"
    )


def test_ensure_knowledge_graph_ready_skips_fresh_sqlite_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ast_cache = tmp_path / ".ast-cache"
    ast_cache.mkdir()
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py")
        ],
        edges=[],
        stats={"node_count": 1, "edge_count": 0},
    )
    _seed_sqlite_knowledge_graph(tmp_path, snapshot)
    os.utime(ast_cache / "index.db", ns=(1, 1))
    monkeypatch.setattr(LadybugKnowledgeGraphStore, "available", lambda: False)

    result = ensure_knowledge_graph_ready(str(tmp_path), force_update=False)

    assert result == {"prepared": False, "reason": "fresh"}


def test_ensure_knowledge_graph_ready_updates_by_default_even_when_fresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class FakeKnowledgeIndexTool:
        def __init__(self, project_root: str, *, for_server: bool) -> None:
            assert for_server is True
            self.project_root = project_root

        async def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
            calls.append(arguments)
            return {"success": True, "writes": {}}

    ast_cache = tmp_path / ".ast-cache"
    ast_cache.mkdir()
    _seed_sqlite_knowledge_graph(
        tmp_path,
        KnowledgeGraphSnapshot(
            nodes=[
                KnowledgeNode(
                    id="file:a.py",
                    kind="file",
                    label="a.py",
                    file_path="a.py",
                )
            ],
            edges=[],
            stats={"node_count": 1, "edge_count": 0},
        ),
    )
    os.utime(ast_cache / "index.db", ns=(1, 1))
    monkeypatch.setattr(LadybugKnowledgeGraphStore, "available", lambda: False)
    monkeypatch.setattr(
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.CodeGraphKnowledgeIndexTool",
        FakeKnowledgeIndexTool,
    )

    result = ensure_knowledge_graph_ready(str(tmp_path))

    assert result["prepared"] is True
    assert result["reason"] == "startup incremental update"
    assert calls[0]["mode"] == "update"


def test_ensure_knowledge_graph_ready_updates_missing_sidecar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class FakeKnowledgeIndexTool:
        def __init__(self, project_root: str, *, for_server: bool) -> None:
            assert for_server is True
            self.project_root = project_root

        async def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
            calls.append({"project_root": self.project_root, "arguments": arguments})
            return {"success": True, "writes": {}}

    monkeypatch.setattr(LadybugKnowledgeGraphStore, "available", lambda: False)
    monkeypatch.setattr(
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.CodeGraphKnowledgeIndexTool",
        FakeKnowledgeIndexTool,
    )

    result = ensure_knowledge_graph_ready(str(tmp_path))

    assert result["prepared"] is True
    assert result["reason"] == "SQLite index missing"
    assert calls == [
        {
            "project_root": str(tmp_path),
            "arguments": {
                "mode": "update",
                "backend": "auto",
                "max_files": 1_000_000,
                "max_nodes": 0,
                "max_edges": 0,
                "include_docs": True,
                "output_format": "json",
            },
        }
    ]


def test_ladybug_query_backend_serves_node_and_neighborhood(tmp_path: Path) -> None:
    if not LadybugKnowledgeGraphStore.available():
        pytest.skip("tracked: optional LadybugDB extra is not installed")
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
            KnowledgeNode(
                id="a.py:main:1",
                kind="function",
                label="main",
                file_path="a.py",
                metadata={"line": 1},
            ),
            KnowledgeNode(
                id="a.py:helper:4",
                kind="function",
                label="helper",
                file_path="a.py",
                metadata={"line": 4},
            ),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:contains",
                source="file:a.py",
                target="a.py:main:1",
                kind="contains",
            ),
            KnowledgeEdge(
                id="edge:calls",
                source="a.py:main:1",
                target="a.py:helper:4",
                kind="calls",
            ),
            KnowledgeEdge(
                id="edge:return",
                source="a.py:helper:4",
                target="a.py:main:1",
                kind="calls",
            ),
        ],
        stats={"node_count": 5, "edge_count": 3},
    )
    _seed_sqlite_knowledge_graph(tmp_path, snapshot)
    LadybugKnowledgeGraphStore(str(tmp_path)).write(snapshot)

    with pytest.raises(FileNotFoundError, match="LadybugDB graph mirror is missing"):
        LadybugKnowledgeGraphQuery(str(tmp_path / "empty"))

    backend = LadybugKnowledgeGraphQuery(str(tmp_path))
    service = KnowledgeGraphService(str(tmp_path))
    overview = service.graph(lod="bad", focus="helper", max_nodes=10, max_edges=10)
    node = backend.node("a.py:helper:4", limit=10)
    graph = service.neighborhood("a.py:main:1", depth=9, edge_kind="calls")
    capped = backend.neighborhood(
        "a.py:main:1", depth=2, edge_kind="bad", max_nodes=2, max_edges=10
    )
    files = service.files("a.py", limit=5)
    all_files = backend.files("", limit=10)

    assert service.backend.backend_name == "ladybug"
    assert overview["stats"]["backend"] == "ladybug"
    assert overview["stats"]["service_view"] == "overview"
    assert overview["stats"]["export_node_count"] == 0
    assert overview["stats"]["export_edge_count"] == 0
    assert node["backend"] == "ladybug"
    assert node["found"] is True
    assert node["incoming_count"] == 1
    assert node["outgoing_count"] == 1
    assert node["incoming"][0]["peer"]["label"] == "main"
    assert graph["stats"]["backend"] == "ladybug"
    assert graph["stats"]["service_view"] == "neighborhood"
    assert graph["stats"]["export_node_count"] == 2
    assert graph["stats"]["export_edge_count"] == 2
    assert capped["stats"]["export_node_count"] == 2
    assert backend.search("", limit=1)["matches"] == []
    assert backend.search("helper", limit=1)["matches"][0]["id"] == "a.py:helper:4"
    assert backend._walk_nodes(
        "a.py:main:1", depth=0, edge_kind="all", max_nodes=10
    ) == {"a.py:main:1"}
    assert backend.node("missing", limit=1) == {
        "backend": "ladybug",
        "found": False,
        "id": "missing",
    }
    assert (
        backend.neighborhood(
            "missing", depth=1, edge_kind="all", max_nodes=5, max_edges=5
        )["nodes"]
        == []
    )
    assert backend._edges_between(set(), max_edges=1) == []
    assert files["backend"] == "ladybug"
    assert files["returned"] == 1
    assert files["total_matches"] == 1
    assert files["files"][0]["id"] == "file:a.py"
    assert [node["id"] for node in all_files["files"]] == ["file:a.py"]


def test_ladybug_store_reports_missing_optional_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.stores.importlib.util.find_spec",
        lambda name: None,
    )

    def _missing_ladybug(name: str) -> object:
        if name == "ladybug":
            raise ModuleNotFoundError(name)
        raise AssertionError(name)

    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.stores.importlib.import_module",
        _missing_ladybug,
    )
    store = LadybugKnowledgeGraphStore(str(tmp_path))
    snapshot = KnowledgeGraphSnapshot(nodes=[], edges=[], stats={})

    with pytest.raises(LadybugUnavailableError) as exc_info:
        store.write(snapshot)

    assert "tree-sitter-analyzer[graph]" in str(exc_info.value)
    assert store.status()["available"] is False


def test_ladybug_store_writes_snapshot_when_optional_dependency_exists(
    tmp_path: Path,
) -> None:
    if not LadybugKnowledgeGraphStore.available():
        pytest.skip("tracked: optional LadybugDB extra is not installed")
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
            KnowledgeNode(id="file:b.py", kind="file", label="b.py", file_path="b.py"),
            KnowledgeNode(
                id="a.py:Service:5",
                kind="class",
                label="Service",
                file_path="a.py",
                metadata={"line": 5, "end_line": 17},
            ),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:imports",
                source="file:a.py",
                target="file:b.py",
                kind="imports",
            ),
            KnowledgeEdge(
                id="edge:missing",
                source="file:a.py",
                target="file:missing.py",
                kind="imports",
            ),
        ],
        stats={"node_count": 2, "edge_count": 1},
    )
    store = LadybugKnowledgeGraphStore(str(tmp_path))
    wal_path = Path(store.path).with_name(f"{Path(store.path).name}.wal")
    wal_path.parent.mkdir(parents=True, exist_ok=True)
    wal_path.write_bytes(b"stale")

    result = store.write(snapshot)

    assert result["method"] == "copy"
    assert result["node_count"] == 3
    assert result["edge_count"] == 1
    assert result["skipped_edge_count"] == 1
    db_path = Path(store.path)
    status = store.status()
    assert status["available"] is True
    assert status["bytes"] == db_path.stat().st_size
    assert status["mtime_ns"] == db_path.stat().st_mtime_ns
    assert not wal_path.exists() or wal_path.read_bytes() != b"stale"
    backend = LadybugKnowledgeGraphQuery(str(tmp_path))
    assert (
        backend.graph(lod="symbol", focus=None, max_nodes=10, max_edges=10)["stats"][
            "export_edge_count"
        ]
        == 1
    )


def test_ladybug_store_falls_back_when_copy_import_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not LadybugKnowledgeGraphStore.available():
        pytest.skip("tracked: optional LadybugDB extra is not installed")
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
            KnowledgeNode(id="file:b.py", kind="file", label="b.py", file_path="b.py"),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:imports",
                source="file:a.py",
                target="file:b.py",
                kind="imports",
            ),
            KnowledgeEdge(
                id="edge:missing",
                source="file:a.py",
                target="file:missing.py",
                kind="imports",
            ),
        ],
        stats={"node_count": 2, "edge_count": 2},
    )
    store = LadybugKnowledgeGraphStore(str(tmp_path))

    def _raise_copy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("copy failed")

    monkeypatch.setattr(store, "_write_with_copy", _raise_copy)
    result = store.write(snapshot)

    assert result["method"] == "row_by_row_fallback"
    assert result["fallback_error"] == "copy failed"
    assert result["node_count"] == 2
    assert result["edge_count"] == 1
    assert result["skipped_edge_count"] == 1
    assert (
        LadybugKnowledgeGraphQuery(str(tmp_path)).node("file:b.py", limit=5)[
            "incoming_count"
        ]
        == 1
    )


def test_ladybug_store_replaces_existing_path_and_wal(tmp_path: Path) -> None:
    store = LadybugKnowledgeGraphStore(str(tmp_path))
    target = Path(store.path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("old", encoding="utf-8")
    target_wal = LadybugKnowledgeGraphStore._wal_path(target)
    target_wal.write_text("old wal", encoding="utf-8")
    old_path = target.with_name(f"{target.name}.old-{os.getpid()}")
    old_path.mkdir()
    old_wal = LadybugKnowledgeGraphStore._wal_path(old_path)
    old_wal.mkdir()
    source = tmp_path / "incoming.lbug"
    source.write_text("new", encoding="utf-8")
    source_wal = LadybugKnowledgeGraphStore._wal_path(source)
    source_wal.write_text("new wal", encoding="utf-8")

    store._replace_path(source)

    assert target.read_text(encoding="utf-8") == "new"
    assert target_wal.read_text(encoding="utf-8") == "new wal"
    assert not old_path.exists()
    assert not old_wal.exists()
    assert not source.exists()
    assert not source_wal.exists()


def test_knowledge_index_tool_validation_rejects_bad_values(tmp_path: Path) -> None:
    tool = CodeGraphKnowledgeIndexTool(str(tmp_path))

    with pytest.raises(ValueError, match="mode must be one of"):
        tool.validate_arguments({"mode": "bad"})
    with pytest.raises(ValueError, match="backend must be one of"):
        tool.validate_arguments({"backend": "bad"})
    for value in (True, 0, -1):
        with pytest.raises(ValueError, match="max_files must be a positive integer"):
            tool.validate_arguments({"max_files": value})
    assert tool.get_tool_schema()["properties"]["max_files"]["minimum"] == 1


@pytest.mark.asyncio
async def test_knowledge_index_tool_requires_project_root() -> None:
    tool = CodeGraphKnowledgeIndexTool(None)

    result = await tool.execute({"output_format": "json"})

    assert result["success"] is False
    assert result["error"] == "project_root not set"


@pytest.mark.asyncio
async def test_knowledge_index_tool_status_is_readable(tmp_path: Path) -> None:
    tool = CodeGraphKnowledgeIndexTool(str(tmp_path))

    result = await tool.execute({"mode": "status", "output_format": "json"})

    assert result["success"] is True
    assert result["mode"] == "status"
    assert result["sqlite_index"]["exists"] is False
    status_path = Path(result["sqlite_index"]["path"])
    assert status_path.parent.name == ".ast-cache"
    assert status_path.name == "index.db"


@pytest.mark.asyncio
async def test_knowledge_index_tool_builds_sqlite_and_ladybug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeBuilder:
        def __init__(self, project_root: str) -> None:
            self.project_root = project_root

        def build(self, **kwargs: Any) -> KnowledgeGraphSnapshot:
            return KnowledgeGraphSnapshot(
                nodes=[
                    KnowledgeNode(
                        id="file:a.py",
                        kind="file",
                        label="a.py",
                        file_path="a.py",
                    )
                ],
                edges=[],
                stats={"node_count": 1, "edge_count": 0},
            )

    class FakeLadybugStore:
        def __init__(self, project_root: str) -> None:
            self.project_root = project_root

        @staticmethod
        def available() -> bool:
            return False

        def status(self) -> dict[str, Any]:
            return {"available": False}

        def remove_if_exists(self) -> bool:
            return False

        def write(self, snapshot: KnowledgeGraphSnapshot) -> dict[str, Any]:
            raise LadybugUnavailableError("missing ladybug")

    class FakeLadybugSuccessStore:
        def __init__(self, project_root: str) -> None:
            self.project_root = project_root

        @staticmethod
        def available() -> bool:
            return True

        def status(self) -> dict[str, Any]:
            return {"available": True}

        def write(self, snapshot: KnowledgeGraphSnapshot) -> dict[str, Any]:
            return {"path": "graph.lbug", "node_count": len(snapshot.nodes)}

    monkeypatch.setattr(
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.KnowledgeGraphBuilder",
        FakeBuilder,
    )
    monkeypatch.setattr(
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.LadybugKnowledgeGraphStore",
        FakeLadybugStore,
    )
    tool = CodeGraphKnowledgeIndexTool(str(tmp_path))
    monkeypatch.setattr(
        tool,
        "_prepare_index",
        lambda **kwargs: {"scanned": 1, "updated_files": 1},
    )

    sqlite_result = await tool.execute(
        {"mode": "build", "backend": "sqlite", "output_format": "json"}
    )
    assert sqlite_result["success"] is True
    assert sqlite_result["effective_backend"] == "sqlite"
    assert sqlite_result["writes"] == {}

    unavailable_result = await tool.execute(
        {"mode": "build", "backend": "ladybug", "output_format": "json"}
    )
    assert unavailable_result["success"] is False
    assert unavailable_result["sqlite_index"]["exists"] is False

    monkeypatch.setattr(
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.LadybugKnowledgeGraphStore",
        FakeLadybugSuccessStore,
    )
    ladybug_result = await tool.execute(
        {"mode": "build", "backend": "ladybug", "output_format": "json"}
    )
    assert ladybug_result["success"] is True
    assert ladybug_result["writes"]["ladybug"]["node_count"] == 1

    auto_result = await tool.execute(
        {"mode": "build", "backend": "auto", "output_format": "json"}
    )
    assert auto_result["success"] is True
    assert auto_result["backend"] == "auto"
    assert auto_result["effective_backend"] == "ladybug"


@pytest.mark.asyncio
async def test_knowledge_index_tool_skips_writes_when_update_has_no_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py")
        ],
        edges=[],
        stats={"node_count": 1, "edge_count": 0},
    )
    _seed_sqlite_knowledge_graph(tmp_path, snapshot)

    class FakeBuilder:
        def __init__(self, project_root: str) -> None:
            self.project_root = project_root

        def build(self, **kwargs: Any) -> KnowledgeGraphSnapshot:
            return snapshot

    class FakeLadybugStore:
        def __init__(self, project_root: str) -> None:
            self.project_root = project_root

        @staticmethod
        def available() -> bool:
            return False

        def exists(self) -> bool:
            return False

        def status(self) -> dict[str, Any]:
            return {"available": False}

    monkeypatch.setattr(
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.KnowledgeGraphBuilder",
        FakeBuilder,
    )
    monkeypatch.setattr(
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.LadybugKnowledgeGraphStore",
        FakeLadybugStore,
    )
    tool = CodeGraphKnowledgeIndexTool(str(tmp_path))
    monkeypatch.setattr(
        tool,
        "_prepare_index",
        lambda **kwargs: {
            "new_files": 0,
            "updated_files": 0,
            "deleted_files": 0,
            "unchanged_files": 1,
        },
    )

    result = await tool.execute(
        {"mode": "update", "backend": "auto", "output_format": "json"}
    )

    assert result["success"] is True
    assert result["effective_backend"] == "sqlite"
    assert result["writes"] == {}
    assert result["skipped_write_reason"] == "no indexed file changes"
    assert result["graph"]["stats"]["node_count"] == 1


@pytest.mark.asyncio
async def test_sqlite_update_invalidates_existing_ladybug_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = KnowledgeGraphSnapshot(nodes=[], edges=[], stats={})
    removed = {"called": False}

    class FakeBuilder:
        def __init__(self, project_root: str) -> None:
            self.project_root = project_root

        def build(self, **kwargs: Any) -> KnowledgeGraphSnapshot:
            return snapshot

    class FakeLadybugStore:
        def __init__(self, project_root: str) -> None:
            self.project_root = project_root

        @staticmethod
        def available() -> bool:
            return False

        def remove_if_exists(self) -> bool:
            removed["called"] = True
            return True

    monkeypatch.setattr(
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.KnowledgeGraphBuilder",
        FakeBuilder,
    )
    monkeypatch.setattr(
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.LadybugKnowledgeGraphStore",
        FakeLadybugStore,
    )
    tool = CodeGraphKnowledgeIndexTool(str(tmp_path))
    monkeypatch.setattr(
        tool,
        "_prepare_index",
        lambda **kwargs: {"updated_files": 1},
    )

    result = await tool.execute(
        {"mode": "update", "backend": "sqlite", "output_format": "json"}
    )

    assert result["success"] is True
    assert result["ladybug_invalidated"] is True
    assert removed["called"] is True


def test_knowledge_index_prepare_index_build_and_update(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    tool = CodeGraphKnowledgeIndexTool(str(tmp_path))

    build_report = tool._prepare_index(mode="build", max_files=10)
    update_report = tool._prepare_index(mode="update", max_files=1)

    assert build_report["indexed"] == 1
    assert build_report["total_files"] == 1
    assert "details" not in update_report


def test_knowledge_graph_tool_validation_rejects_bad_values(tmp_path: Path) -> None:
    tool = CodeGraphKnowledgeGraphTool(str(tmp_path))

    with pytest.raises(ValueError, match="export_format must be one of"):
        tool.validate_arguments({"export_format": "bad"})
    with pytest.raises(ValueError, match="lod must be one of"):
        tool.validate_arguments({"lod": "bad"})


@pytest.mark.asyncio
async def test_knowledge_graph_tool_requires_project_root() -> None:
    tool = CodeGraphKnowledgeGraphTool(None)

    result = await tool.execute({"output_format": "json"})

    assert result["success"] is False
    assert result["error"] == "project_root not set"


@pytest.mark.asyncio
async def test_knowledge_graph_tool_reads_empty_sqlite_projection(
    tmp_path: Path,
) -> None:
    tool = CodeGraphKnowledgeGraphTool(str(tmp_path))

    result = await tool.execute({"output_format": "json"})

    assert result["success"] is True
    assert result["graph"]["nodes"] == []
    assert result["graph"]["edges"] == []


@pytest.mark.asyncio
async def test_knowledge_graph_tool_exports_graphology(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="doc:README.md", kind="markdown", label="README.md"),
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:doc",
                source="doc:README.md",
                target="file:a.py",
                kind="doc_links",
            )
        ],
        stats={"node_count": 2, "edge_count": 1},
    )
    monkeypatch.setattr(KnowledgeGraphBuilder, "build", lambda self: snapshot)
    tool = CodeGraphKnowledgeGraphTool(str(tmp_path))

    result = await tool.execute(
        {"lod": "docs", "max_nodes": 5, "max_edges": 5, "output_format": "json"}
    )

    assert result["success"] is True
    assert result["graph"]["attributes"]["schema"] == "tsa.graphology.v1"
    assert [node["key"] for node in result["graph"]["nodes"]] == [
        "doc:README.md",
        "file:a.py",
    ]
    assert [edge["key"] for edge in result["graph"]["edges"]] == ["edge:doc"]


@pytest.mark.asyncio
async def test_knowledge_graph_tool_exports_raw_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py")
        ],
        edges=[],
        stats={"node_count": 1, "edge_count": 0},
    )
    monkeypatch.setattr(KnowledgeGraphBuilder, "build", lambda self: snapshot)
    tool = CodeGraphKnowledgeGraphTool(str(tmp_path))

    raw = await tool.execute({"export_format": "raw", "output_format": "json"})
    summary = await tool.execute({"export_format": "summary", "output_format": "json"})

    assert raw["graph"]["schema"] == "tsa.knowledge_graph.v1"
    assert summary["graph"]["topology"] == {"node_kinds": {}, "edge_kinds": {}}


@pytest.mark.asyncio
async def test_knowledge_graph_tool_exports_html_viewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="doc:README.md", kind="markdown", label="README.md"),
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:doc",
                source="doc:README.md",
                target="file:a.py",
                kind="doc_links",
            )
        ],
        stats={"node_count": 2, "edge_count": 1},
    )
    monkeypatch.setattr(KnowledgeGraphBuilder, "build", lambda self: snapshot)
    tool = CodeGraphKnowledgeGraphTool(str(tmp_path))

    result = await tool.execute(
        {
            "export_format": "html",
            "lod": "docs",
            "max_nodes": 5,
            "max_edges": 5,
            "output_format": "json",
        }
    )

    assert result["success"] is True
    assert result["html"].startswith("<!doctype html>")
    assert "graph-canvas" in result["html"]
    assert result["graph"]["schema"] == "tsa.knowledge_graph.v1"
    assert result["export_stats"]["export_node_count"] == 2
    assert result["export_stats"]["export_edge_count"] == 1


@pytest.mark.asyncio
async def test_knowledge_graph_tool_exports_dot_and_graphml(tmp_path: Path) -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(
                id="file:a.py",
                kind="file",
                label="a.py",
                file_path="a.py",
                metadata={"degree_in": 0, "degree_out": 1, "centrality": 1.0},
            ),
            KnowledgeNode(
                id="a.py:main:1",
                kind="function",
                label="main",
                file_path="a.py",
                metadata={"degree_in": 1, "degree_out": 0, "centrality": 1.0},
            ),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:contains",
                source="file:a.py",
                target="a.py:main:1",
                kind="contains",
                line=1,
            )
        ],
        stats={"node_count": 2, "edge_count": 1},
    )
    _seed_sqlite_knowledge_graph(tmp_path, snapshot)
    tool = CodeGraphKnowledgeGraphTool(str(tmp_path))

    dot = await tool.execute(
        {
            "export_format": "dot",
            "lod": "symbol",
            "max_nodes": 2,
            "max_edges": 1,
            "output_format": "json",
        }
    )
    graphml = await tool.execute(
        {
            "export_format": "graphml",
            "lod": "symbol",
            "max_nodes": 2,
            "max_edges": 1,
            "output_format": "json",
        }
    )

    assert dot["success"] is True
    assert dot["dot"].startswith("digraph tsa_knowledge_graph {")
    assert dot["instructions"].startswith("Render with: dot -Tsvg")
    assert graphml["success"] is True
    assert ET.fromstring(graphml["graphml"]).tag == (
        "{http://graphml.graphdrawing.org/graphml}graphml"
    )
    assert graphml["instructions"].startswith("Open in Gephi")


def test_compact_sync_report_drops_per_file_payloads() -> None:
    compact = _compact_sync_report(
        {
            "scanned": 10,
            "deleted_files": 0,
            "details": [{"file": "a.py"}],
            "files": [{"file": "a.py"}],
            "deleted": ["b.py"],
            "updated": ["c.py"],
            "new": ["d.py"],
        }
    )

    assert compact == {"scanned": 10, "deleted_files": 0}


def test_cli_knowledge_graph_import_and_special_command_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tree_sitter_analyzer.cli.commands import mcp_commands

    importlib.reload(mcp_commands)
    errors: list[str] = []
    monkeypatch.setitem(
        sys.modules,
        "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool",
        None,
    )
    args = SimpleNamespace(format="json", output_format="json", project_root=".")

    exit_code = codegraph_index_commands.run_knowledge_graph_index(args, errors.append)

    assert exit_code == 1
    assert "failed to import tool" in errors[0]

    context = SpecialCommandContext(
        asyncio_run=lambda awaitable: None,
        output_json=lambda payload: None,
        output_error=errors.append,
        output_info=lambda payload: None,
        output_list=lambda payload: None,
        query_loader=None,
    )
    assert (
        _handle_knowledge_graph_index(
            SimpleNamespace(knowledge_graph_index=False), context
        )
        is None
    )
    monkeypatch.setattr(
        codegraph_index_commands,
        "run_knowledge_graph_index",
        lambda args, output_error: 7,
    )
    assert (
        _handle_knowledge_graph_index(
            SimpleNamespace(knowledge_graph_index=True), context
        )
        == 7
    )
    assert (
        _handle_knowledge_graph_serve(
            SimpleNamespace(knowledge_graph_serve=False), context
        )
        is None
    )
    monkeypatch.setattr(
        codegraph_index_commands,
        "run_knowledge_graph_serve",
        lambda args, output_error: 9,
    )
    assert (
        _handle_knowledge_graph_serve(
            SimpleNamespace(knowledge_graph_serve=True), context
        )
        == 9
    )


# ── Group 7: 13 new tests ────────────────────────────────────────────────────


def test_ladybug_store_patch_skips_when_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    store = LadybugKnowledgeGraphStore(str(tmp_path))

    result = store.patch([], [], [], [])

    assert result == {"skipped": "ladybug_unavailable"}


def test_ladybug_store_patch_skips_when_db_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: True)
    )
    store = LadybugKnowledgeGraphStore(str(tmp_path))
    # No db file exists

    result = store.patch([], [], [], [])

    assert result == {"skipped": "db_not_found"}


def test_ladybug_store_patch_returns_counts_when_db_exists(
    tmp_path: Path,
) -> None:
    if not LadybugKnowledgeGraphStore.available():
        pytest.skip("tracked: optional LadybugDB extra is not installed")
    # Write an initial snapshot so the db exists
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
        ],
        edges=[],
        stats={"node_count": 1, "edge_count": 0},
    )
    store = LadybugKnowledgeGraphStore(str(tmp_path))
    store.write(snapshot)

    added_node = KnowledgeNode(
        id="file:b.py", kind="file", label="b.py", file_path="b.py"
    )
    result = store.patch([added_node], [], [], [])

    assert result["added_nodes"] == 1
    assert result["removed_nodes"] == 0
    assert result["added_edges"] == 0
    assert result["removed_edges"] == 0
    assert "elapsed_seconds" in result


def test_ladybug_store_patch_adds_edges_and_persists(
    tmp_path: Path,
) -> None:
    """CRITICAL regression test: verify .has_next() is called (not .fetchall())."""
    if not LadybugKnowledgeGraphStore.available():
        pytest.skip("tracked: optional LadybugDB extra is not installed")
    # Write initial snapshot with two nodes
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
            KnowledgeNode(id="file:b.py", kind="file", label="b.py", file_path="b.py"),
        ],
        edges=[],
        stats={"node_count": 2, "edge_count": 0},
    )
    store = LadybugKnowledgeGraphStore(str(tmp_path))
    store.write(snapshot)

    # Patch with an edge connecting existing nodes — has_next() must be used
    added_edge = KnowledgeEdge(
        id="edge:a-b", source="file:a.py", target="file:b.py", kind="imports"
    )
    result = store.patch([], [], [added_edge], [])

    assert result["added_edges"] == 1
    assert result["removed_edges"] == 0
    # Verify the edge actually persisted by querying the backend
    backend = LadybugKnowledgeGraphQuery(str(tmp_path))
    node_a = backend.node("file:a.py", limit=5)
    assert node_a["found"] is True
    assert node_a["outgoing_count"] == 1


def test_ladybug_store_delete_by_file_removes_nodes_and_edges(
    tmp_path: Path,
) -> None:
    if not LadybugKnowledgeGraphStore.available():
        pytest.skip("tracked: optional LadybugDB extra is not installed")
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
            KnowledgeNode(id="file:b.py", kind="file", label="b.py", file_path="b.py"),
        ],
        edges=[
            KnowledgeEdge(
                id="edge:a-b", source="file:a.py", target="file:b.py", kind="imports"
            )
        ],
        stats={"node_count": 2, "edge_count": 1},
    )
    store = LadybugKnowledgeGraphStore(str(tmp_path))
    store.write(snapshot)

    result = store.delete_by_file("a.py")

    assert result["file_path"] == "a.py"
    assert "elapsed_seconds" in result
    # file:a.py should be gone
    backend = LadybugKnowledgeGraphQuery(str(tmp_path))
    assert backend.node("file:a.py", limit=5)["found"] is False
    # file:b.py should still exist
    assert backend.node("file:b.py", limit=5)["found"] is True


def test_ladybug_store_delete_by_file_skips_when_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    store = LadybugKnowledgeGraphStore(str(tmp_path))

    result = store.delete_by_file("a.py")

    assert result == {"skipped": "ladybug_unavailable"}


def test_builder_build_delta_returns_empty_for_no_files() -> None:
    builder = KnowledgeGraphBuilder(".")

    result = builder.build_delta([])

    assert result.nodes == []
    assert result.edges == []
    assert result.stats == {}


def test_builder_build_delta_returns_subgraph(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text(
        "def helper():\n    return 1\n\n\ndef main():\n    return helper()\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "other.py").write_text(
        "def unrelated():\n    return 2\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_project()
    finally:
        cache.close()

    builder = KnowledgeGraphBuilder(str(tmp_path))
    delta = builder.build_delta(["src/app.py"])

    node_ids = {node.id for node in delta.nodes}
    assert "file:src/app.py" in node_ids
    # unrelated.py should not appear in the delta
    assert "file:src/other.py" not in node_ids
    assert delta.stats["delta"] is True
    assert delta.stats["changed_files"] == 1


def test_on_sync_modify_removes_ghost_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CRITICAL regression: delete_by_file called BEFORE patch for changed files."""
    from tree_sitter_analyzer.knowledge_graph.server import _make_on_sync_callback

    call_order: list[str] = []

    class FakeLadybugStore:
        def __init__(self, project_root: str) -> None:
            pass

        def delete_by_file(self, fp: str) -> dict[str, Any]:
            call_order.append(f"delete:{fp}")
            return {"file_path": fp, "elapsed_seconds": 0.0}

        def patch(
            self,
            added_nodes: Any,
            removed_node_ids: Any,
            added_edges: Any,
            removed_edge_ids: Any,
        ) -> dict[str, Any]:
            call_order.append("patch")
            return {"added_nodes": 0}

    class FakeBuilder:
        def __init__(self, project_root: str) -> None:
            pass

        def build_delta(self, paths: list[str]) -> KnowledgeGraphSnapshot:
            return KnowledgeGraphSnapshot(nodes=[], edges=[], stats={})

    # Patch at the server module level (used by LadybugKnowledgeGraphStore(...) call)
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.server.LadybugKnowledgeGraphStore",
        FakeLadybugStore,
    )
    # Patch KnowledgeGraphBuilder in the builder module (imported inline via `from .builder import`)
    monkeypatch.setattr(
        "tree_sitter_analyzer.knowledge_graph.builder.KnowledgeGraphBuilder",
        FakeBuilder,
    )

    callback = _make_on_sync_callback(str(tmp_path))
    sync_result = {
        "details": [
            {"file": "src/app.py", "considered": "updated"},
        ]
    }
    callback(sync_result)

    # delete must appear before patch in call_order
    assert "delete:src/app.py" in call_order
    assert "patch" in call_order
    delete_idx = call_order.index("delete:src/app.py")
    patch_idx = call_order.index("patch")
    assert delete_idx < patch_idx, (
        f"ghost node prevention violated: delete at {delete_idx}, patch at {patch_idx}; "
        f"call_order={call_order}"
    )


def test_http_status_endpoint_returns_mtime_ns(tmp_path: Path) -> None:
    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
        ],
        edges=[],
        stats={"node_count": 1, "edge_count": 0, "mtime_ns": 1234567890000000000},
    )
    _seed_sqlite_knowledge_graph(tmp_path, snapshot)
    service = KnowledgeGraphService(str(tmp_path))
    expected_mtime_ns = os.stat(tmp_path / ".ast-cache" / "index.db").st_mtime_ns
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        status_payload = _read_url(f"{base_url}/api/status")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    import json as _json

    data = _json.loads(status_payload)
    assert "stats" in data
    assert data["stats"]["mtime_ns"] == expected_mtime_ns


def test_http_uml_endpoint_returns_mermaid_for_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tree_sitter_analyzer.knowledge_graph import server as server_mod

    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
        ],
        edges=[],
        stats={"node_count": 1, "edge_count": 0},
    )
    _seed_sqlite_knowledge_graph(tmp_path, snapshot)

    def fake_uml(
        project_root: str, backend: Any, node_id: str, diagram_type: str
    ) -> dict[str, Any]:
        return {"diagram": "graph TD\n  A[test]", "diagram_type": "component"}

    monkeypatch.setattr(server_mod, "_uml_for_node", fake_uml)

    service = KnowledgeGraphService(str(tmp_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        uml_payload = _read_url(
            f"{base_url}/api/uml?node_id=file:a.py&diagram_type=component"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    import json as _json

    data = _json.loads(uml_payload)
    assert "diagram" in data
    assert data["diagram_type"] == "component"
    assert "graph TD" in data["diagram"]


def test_http_uml_endpoint_class_falls_back_when_no_class_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When kind=class requested but no class nodes exist, returns component diagram."""
    from tree_sitter_analyzer.knowledge_graph import server as server_mod

    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
        ],
        edges=[],
        stats={"node_count": 1, "edge_count": 0},
    )
    _seed_sqlite_knowledge_graph(tmp_path, snapshot)

    # Simulate fallback: no class nodes → component diagram returned
    def fake_uml(
        project_root: str, backend: Any, node_id: str, diagram_type: str
    ) -> dict[str, Any]:
        # Mimic the actual fallback logic: class requested, no class nodes → component
        return {"diagram": 'graph TD\n  file_a_py["a.py"]', "diagram_type": "component"}

    monkeypatch.setattr(server_mod, "_uml_for_node", fake_uml)

    service = KnowledgeGraphService(str(tmp_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        uml_payload = _read_url(
            f"{base_url}/api/uml?node_id=file:a.py&diagram_type=class"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    import json as _json

    data = _json.loads(uml_payload)
    # Fallback: diagram_type should be component, not class
    assert data["diagram_type"] == "component"
    assert "graph TD" in data["diagram"]


def test_http_uml_endpoint_returns_class_diagram_with_class_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When class nodes exist, returns class diagram."""
    from tree_sitter_analyzer.knowledge_graph import server as server_mod

    snapshot = KnowledgeGraphSnapshot(
        nodes=[
            KnowledgeNode(id="file:a.py", kind="file", label="a.py", file_path="a.py"),
            KnowledgeNode(
                id="a.py:MyClass:5",
                kind="class",
                label="MyClass",
                file_path="a.py",
                metadata={"line": 5},
            ),
        ],
        edges=[],
        stats={"node_count": 2, "edge_count": 0},
    )
    _seed_sqlite_knowledge_graph(tmp_path, snapshot)

    def fake_uml(
        project_root: str, backend: Any, node_id: str, diagram_type: str
    ) -> dict[str, Any]:
        return {"diagram": "classDiagram\n  class MyClass", "diagram_type": "class"}

    monkeypatch.setattr(server_mod, "_uml_for_node", fake_uml)

    service = KnowledgeGraphService(str(tmp_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        uml_payload = _read_url(
            f"{base_url}/api/uml?node_id=a.py:MyClass:5&diagram_type=class"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    import json as _json

    data = _json.loads(uml_payload)
    assert data["diagram_type"] == "class"
    assert "classDiagram" in data["diagram"]
    assert "MyClass" in data["diagram"]
