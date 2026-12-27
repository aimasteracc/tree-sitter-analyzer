"""Graph Studio 的 SQLite 首屏按需读取（#2176）。

首屏是完整图在一组节点上的导出子图：按路径顺序遍历索引文件与 Markdown 文档，
每个文件依次贡献包（首次）、文件、符号与出边目标，直到 ``max_nodes``。
期望值以同一索引的完整构建为对照，不以首屏实现自身为准。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from tests.unit._ast_cache_helpers import legacy_cache
from tree_sitter_analyzer.cache.generation_routing import resolve_index_path
from tree_sitter_analyzer.graph import path_ids
from tree_sitter_analyzer.graph.edge_store import Edge, EdgeStore
from tree_sitter_analyzer.knowledge_graph import first_screen
from tree_sitter_analyzer.knowledge_graph.builder import KnowledgeGraphBuilder
from tree_sitter_analyzer.knowledge_graph.query import SQLiteKnowledgeGraphQuery
from tree_sitter_analyzer.knowledge_graph.server import (
    KnowledgeGraphService,
    _make_handler,
    ensure_knowledge_graph_ready,
)
from tree_sitter_analyzer.knowledge_graph.stores import LadybugKnowledgeGraphStore

FILES = {
    "pkg/a.py": (
        "def helper():\n    return 1\n\n\ndef main():\n"
        "    return helper() + missing_call()\n"
    ),
    "pkg/b.py": "from pkg.a import helper\n\n\ndef use():\n    return helper()\n",
    "top.py": "VALUE = 1\n",
    "README.md": "See [a](pkg/a.py) and [notes](notes.txt).\n",
    "notes.txt": "plain\n",
}
#: 按规范推导的遍历顺序：README.md 的文档与链接目标，pkg/a.py、pkg/b.py、top.py
#: 各自的包（首次）、文件、符号、出边目标。调用的目标是调用点占位（如 helper:6）。
WALK = [
    "doc:README.md",
    "file:notes.txt",
    "file:pkg/a.py",
    "package:pkg",
    "pkg/a.py:helper:1",
    "pkg/a.py:main:5",
    "pkg/a.py:helper:6",
    "pkg/a.py:missing_call:6",
    "file:pkg/b.py",
    "pkg/b.py:use:4",
    "module:pkg.a",
    "pkg/b.py:helper:5",
    "package:<root>",
    "file:top.py",
    "top.py:VALUE:1",
]
DEGREES = {"degree_in", "degree_out", "centrality"}
LAYOUT = {"x", "y", "size", "color"}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    for rel, body in FILES.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(body, encoding="utf-8", newline="\n")
    ensure_knowledge_graph_ready(str(tmp_path))
    return str(tmp_path)


def _first_screen(
    root: str, *, max_nodes: int = 1200, max_edges: int = 3600
) -> dict[str, Any]:
    return SQLiteKnowledgeGraphQuery(root).graph(
        lod="symbol", focus="", max_nodes=max_nodes, max_edges=max_edges
    )


def _keys(payload: dict[str, Any]) -> list[str]:
    return [node["key"] for node in payload["nodes"]]


def _counting_build() -> Any:
    return patch.object(
        KnowledgeGraphBuilder,
        "build",
        autospec=True,
        side_effect=KnowledgeGraphBuilder.build,
    )


def _file_rows(payload: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [
        (
            f["id"],
            f["kind"],
            f["label"],
            f["file_path"],
            f["language"],
            {k: v for k, v in f["metadata"].items() if k not in DEGREES},
        )
        for f in payload["files"]
    ]


def _full_files(root: str, query: str, limit: int) -> dict[str, Any]:
    """先走一次回退构建全量快照，再由快照回答，作为对照。"""
    backend = SQLiteKnowledgeGraphQuery(root)
    backend.node("missing", limit=1)
    return backend.files(query, limit=limit)


def test_opening_the_studio_builds_no_snapshot_for_its_first_requests(
    project: str,
) -> None:
    # Issue #2176：服务打开与浏览器打开时的请求（含每 2 秒的状态轮询）不得构建全项目快照
    with _counting_build() as build:
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), _make_handler(KnowledgeGraphService(project))
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            for path in (
                "/api/files?q=&limit=5000",
                "/api/graph?lod=symbol&focus=&max_nodes=1200&max_edges=3600",
                "/api/status",
            ):
                with urllib.request.urlopen(base + path, timeout=30) as response:
                    json.loads(response.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
    assert build.call_count == 0


def test_the_first_screen_holds_the_walk_in_id_order(project: str) -> None:
    # Issue #2176：小项目在预算内时，首屏就是完整视图的全部节点
    assert _keys(_first_screen(project)) == sorted(WALK)


def test_the_first_screen_edges_are_the_full_graph_edges_among_its_nodes(
    project: str,
) -> None:
    # Issue #2176：边是完整图在保留节点上的导出子图，按边 id 排序
    payload = _first_screen(project, max_nodes=6)
    kept = set(_keys(payload))
    full = KnowledgeGraphBuilder(project).build()
    expected = [e.id for e in full.edges if e.source in kept and e.target in kept]
    assert [edge["key"] for edge in payload["edges"]] == expected


def test_the_first_screen_edge_count_on_a_cut_walk(project: str) -> None:
    # Issue #2176：前 6 个节点之间是 2 条文档链接与 3 条包含关系
    assert len(_first_screen(project, max_nodes=6)["edges"]) == 5


def test_first_screen_nodes_carry_the_full_graph_attributes_except_degrees(
    project: str,
) -> None:
    # Issue #2176：度数与中心度要读完全部边，首屏不报告；其余属性与完整图相同
    full = {node.id: node for node in KnowledgeGraphBuilder(project).build().nodes}
    got = {
        node["key"]: {
            k: v for k, v in node["attributes"].items() if k not in LAYOUT | DEGREES
        }
        for node in _first_screen(project)["nodes"]
    }
    want = {
        key: {
            "label": full[key].label,
            "kind": full[key].kind,
            "file_path": full[key].file_path,
            "language": full[key].language,
            **{m: v for m, v in full[key].metadata.items() if m not in DEGREES},
        }
        for key in got
    }
    assert got == want


def test_a_cut_walk_keeps_edges_from_nodes_of_files_it_did_not_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #2176：README 链接的 z.py 先进入 K，遍历在 m.py 截断而没走到 z.py；
    # z.py 导入 shared 的边两端都在 K 里，导出子图仍要含这条边
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    for rel, body in {
        "README.md": "See [z](z.py).\n",
        "a.py": "import shared\n",
        "m.py": "def g():\n    return 1\n",
        "z.py": "import shared\n\n\ndef h():\n    return 2\n",
    }.items():
        (tmp_path / rel).write_text(body, encoding="utf-8", newline="\n")
    root = str(tmp_path)
    ensure_knowledge_graph_ready(root)
    payload = _first_screen(root, max_nodes=5)
    kept = set(_keys(payload))
    full = KnowledgeGraphBuilder(root).build()
    expected = [e.id for e in full.edges if e.source in kept and e.target in kept]
    assert [edge["key"] for edge in payload["edges"]] == expected


def test_a_project_past_the_path_table_budget_gives_the_same_first_screen(
    project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #2176：路径表超过一次载入的上限时逐项还原 id，首屏不变
    expected = _first_screen(project)
    monkeypatch.setattr(path_ids, "_MAX_BATCH_PATHS", 0)
    payload = _first_screen(project)
    assert (_keys(payload), [e["key"] for e in payload["edges"]]) == (
        _keys(expected),
        [e["key"] for e in expected["edges"]],
    )


def test_an_unknown_index_mtime_is_left_out_of_the_stats(project: str) -> None:
    # Issue #2176：读不到索引的修改时间时不报告，与完整视图的统计一致
    stats = first_screen.overview(project, max_nodes=10, max_edges=10, mtime_ns=None)[
        "stats"
    ]
    assert "mtime_ns" not in stats


@pytest.mark.parametrize("max_nodes", [1, 6, 14, 15])
def test_a_node_budget_keeps_a_prefix_of_the_walk(project: str, max_nodes: int) -> None:
    # Issue #2176：节点预算截断的是遍历，不是全局 id 顺序
    assert _keys(_first_screen(project, max_nodes=max_nodes)) == sorted(
        WALK[:max_nodes]
    )


@pytest.mark.parametrize(("max_nodes", "truncated"), [(14, True), (15, False)])
def test_the_view_is_truncated_exactly_when_the_walk_is_cut(
    project: str, max_nodes: int, truncated: bool
) -> None:
    # Issue #2176：截断标志不能隐藏遍历外还有节点
    payload = _first_screen(project, max_nodes=max_nodes)
    assert (
        payload["attributes"]["truncated"],
        payload["stats"]["export_truncated"],
    ) == (
        truncated,
        truncated,
    )


@pytest.mark.parametrize(("max_edges", "truncated"), [(13, True), (14, False)])
def test_an_edge_budget_reached_truncates_like_the_full_view(
    project: str, max_edges: int, truncated: bool
) -> None:
    # Issue #2176：与完整视图同一规则，边数达到预算即标记截断
    payload = _first_screen(project, max_edges=max_edges)
    assert payload["attributes"]["truncated"] is truncated


def test_an_empty_index_gives_an_empty_untruncated_first_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #2176：空库是真的没有内容，不是用空画布换速度
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    ensure_knowledge_graph_ready(str(tmp_path))
    payload = _first_screen(str(tmp_path))
    assert (payload["nodes"], payload["edges"], payload["attributes"]["truncated"]) == (
        [],
        [],
        False,
    )


def test_the_first_screen_reports_no_whole_graph_totals(project: str) -> None:
    # Issue #2176：全图总数要读完全部边，首屏不给出近似值
    stats = _first_screen(project)["stats"]
    assert (
        stats.get("node_count"),
        stats.get("edge_count"),
        stats["service_view"],
    ) == (
        None,
        None,
        "first_screen",
    )


def test_explorer_lists_the_same_files_as_the_full_graph(project: str) -> None:
    # Issue #2176：资源管理器列出与完整视图相同的文件，含未索引的链接目标
    bounded = SQLiteKnowledgeGraphQuery(project).files("", limit=5000)
    assert _file_rows(bounded) == _file_rows(_full_files(project, "", 5000))


@pytest.mark.parametrize("schema", ["indexed", "missing", "without_rowid"])
def test_explorer_reads_paths_and_languages_from_covering_indexes(schema: str) -> None:
    # #2170：路径、语言和行号顺序各异，语言索引改名后仍能覆盖。
    with closing(sqlite3.connect(":memory:")) as conn:
        suffix = " WITHOUT ROWID" if schema == "without_rowid" else ""
        conn.executescript(
            "CREATE TABLE ast_index(file_path TEXT PRIMARY KEY,language TEXT,symbols_json TEXT)"
            + suffix
        )
        if schema == "indexed":
            conn.execute("CREATE INDEX other_name ON ast_index(language)")
        conn.executescript(
            "INSERT INTO ast_index(file_path,language) VALUES "
            "('z.py','python'),('gone','x'),('b.py','python'),('a.ts','typescript');"
            "DELETE FROM ast_index WHERE file_path='gone';"
        )
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        expected = [("a.ts", "typescript"), ("b.py", "python"), ("z.py", "python")]
        assert list(first_screen._explorer_files(conn)) == expected
        if schema == "indexed":
            (sql,) = statements
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql)
            scans = [row[3] for row in plan if "ast_index" in row[3]]
            assert ["USING COVERING INDEX" in scan for scan in scans] == [True, True]


def test_explorer_does_not_retry_an_interrupted_file_scan() -> None:
    # #2170：中断不能触发旧库回退。
    conn = Mock(spec=sqlite3.Connection)
    conn.execute.side_effect = sqlite3.OperationalError("interrupted")
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        first_screen._explorer_files(conn)
    conn.execute.assert_called_once()


def test_explorer_file_ids_on_the_fixture(project: str) -> None:
    # Issue #2176：按路径排序
    bounded = SQLiteKnowledgeGraphQuery(project).files("", limit=5000)
    assert [f["id"] for f in bounded["files"]] == [
        "doc:README.md",
        "file:notes.txt",
        "file:pkg/a.py",
        "file:pkg/b.py",
        "file:top.py",
    ]


def test_explorer_breaks_path_ties_in_the_full_graph_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #2176：A.md 先链接到 README.md，链接目标的文件节点先于文档节点建成；
    # 同一路径的两行要与完整视图一样按 id 排列（在本仓库实测有 155 组）
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    (tmp_path / "A.md").write_text("See [readme](README.md).\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("plain\n", encoding="utf-8")
    root = str(tmp_path)
    ensure_knowledge_graph_ready(root)
    bounded = SQLiteKnowledgeGraphQuery(root).files("", limit=5000)
    assert [f["id"] for f in bounded["files"]] == [
        f["id"] for f in _full_files(root, "", 5000)["files"]
    ]


def test_explorer_lists_a_file_known_only_from_edge_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #2176：边行的文件端点没有索引行时，完整视图从边行建出文件占位节点，
    # 资源管理器也要列出，语言取同一行
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    cache = legacy_cache(str(tmp_path))
    try:
        conn = cache.get_conn()
        conn.execute(
            "INSERT INTO ast_index (file_path, content_hash, language, mtime_ns, "
            "file_size, extractor_version, symbols_json, imports_json, "
            "structure_json, indexed_at) VALUES "
            "('a.py', '', 'python', 0, 0, 0, '{\"symbols\": []}', '[]', '{}', 'test')"
        )
        EdgeStore(conn).upsert_edges(
            [Edge("file:gone.go", "module:x", "imports", 1, "test", {})]
        )
        conn.commit()
    finally:
        cache.close()
    root = str(tmp_path)
    bounded = SQLiteKnowledgeGraphQuery(root).files("", limit=5000)
    assert _file_rows(bounded) == _file_rows(_full_files(root, "", 5000))


def test_explorer_filter_and_limit_match_the_full_graph(project: str) -> None:
    # Issue #2176：过滤与截断后的条数、总数与完整视图相同
    bounded = SQLiteKnowledgeGraphQuery(project).files("pkg", limit=1)
    full = _full_files(project, "pkg", 1)
    assert (bounded["returned"], bounded["total_matches"], _file_rows(bounded)) == (
        full["returned"],
        full["total_matches"],
        _file_rows(full),
    )


def test_a_non_default_view_falls_back_to_one_full_build(project: str) -> None:
    # Issue #2176：非默认视图照旧使用全量快照，且只构建一次
    with _counting_build() as build:
        backend = SQLiteKnowledgeGraphQuery(project)
        backend.graph(lod="symbol", focus="main", max_nodes=50, max_edges=50)
        backend.search("main", limit=5)
    assert build.call_count == 1


def test_status_reports_the_index_mtime_before_any_full_build(project: str) -> None:
    # Issue #2176：状态轮询只读索引的修改时间
    expected = os.stat(resolve_index_path(project)).st_mtime_ns
    assert SQLiteKnowledgeGraphQuery(project).status() == {"mtime_ns": expected}


def test_status_reports_full_statistics_after_a_fallback(project: str) -> None:
    # Issue #2176：快照建成后，状态与以前一样报告完整统计
    backend = SQLiteKnowledgeGraphQuery(project)
    backend.search("main", limit=1)
    assert backend.status()["node_count"] == 15


def _sync_an_edit(project: str) -> tuple[int, int]:
    """把 helper 改名为 assist 并同步；返回同步前后索引的修改时间 (T1, T2)。"""
    before = os.stat(resolve_index_path(project)).st_mtime_ns
    source = Path(project) / "pkg" / "a.py"
    source.write_text(
        source.read_text(encoding="utf-8").replace("def helper", "def assist"),
        encoding="utf-8",
        newline="\n",
    )
    ensure_knowledge_graph_ready(project)
    after = os.stat(resolve_index_path(project)).st_mtime_ns
    assert after != before  # 前提：同步确实写出了新的索引
    return before, after


def test_one_backend_shows_a_sync_in_its_next_first_screen(project: str) -> None:
    # Issue #2176（负责人评审 f9014e3f）：同一服务内同步后，首屏读到新符号
    backend = SQLiteKnowledgeGraphQuery(project)
    backend.graph(lod="symbol", focus="", max_nodes=1200, max_edges=3600)
    _sync_an_edit(project)
    keys = set(
        _keys(backend.graph(lod="symbol", focus="", max_nodes=1200, max_edges=3600))
    )
    assert ("pkg/a.py:assist:1" in keys, "pkg/a.py:helper:1" in keys) == (True, False)


def test_one_backend_reports_the_synced_index_mtime_without_a_build(
    project: str,
) -> None:
    # Issue #2176（负责人评审 f9014e3f）：首屏与状态的时间戳对应实际读取的索引，
    # 不能沿用服务启动时的值；这一路径仍不构图
    with _counting_build() as build:
        backend = SQLiteKnowledgeGraphQuery(project)
        _, synced = _sync_an_edit(project)
        stats = backend.graph(lod="symbol", focus="", max_nodes=1200, max_edges=3600)[
            "stats"
        ]
        status = backend.status()
    assert (stats["mtime_ns"], status, build.call_count) == (
        synced,
        {"mtime_ns": synced},
        0,
    )


def test_the_first_build_after_a_sync_pins_the_synced_mtime(project: str) -> None:
    # Issue #2176（负责人评审 f9014e3f）：同步后第一次搜索只构图一次，快照的时间戳是同步后的值
    backend = SQLiteKnowledgeGraphQuery(project)
    _, synced = _sync_an_edit(project)
    with _counting_build() as build:
        backend.search("assist", limit=1)
    assert (build.call_count, backend.status()["mtime_ns"]) == (1, synced)


def test_a_synced_edit_shows_up_in_the_next_first_screen(project: str) -> None:
    # Issue #2176：同步与新鲜度检查保留，首屏读的是同步后的索引
    source = Path(project) / "pkg" / "a.py"
    source.write_text(
        source.read_text(encoding="utf-8").replace("def helper", "def assist"),
        encoding="utf-8",
        newline="\n",
    )
    ensure_knowledge_graph_ready(project)
    keys = set(_keys(_first_screen(project)))
    assert ("pkg/a.py:assist:1" in keys, "pkg/a.py:helper:1" in keys) == (True, False)
