"""Graph Studio 在 SQLite 上的首屏按需读取（#2176）。

打开 Graph Studio 时，浏览器请求默认总览（``lod=symbol``、无 ``focus``）与资源管理器的
文件列表。这里只读这两个视图需要的行，不构建全项目快照：

* 总览是完整图在节点集合 K 上的导出子图。K 来自按路径顺序的遍历：索引文件与 Markdown
  文档按路径合并排序；每个文件依次贡献包（首次）、文件、``symbol`` 层级允许的符号、
  以该文件为源的边行上的其他端点（按 id 排序）；每个文档贡献文档节点与链接目标。到
  ``max_nodes`` 为止，遍历外还有节点时标记截断。
* 文件列表与完整图的文件节点相同：索引文件、Markdown 文档、未索引的文件端点与链接目标。

节点与边的记录沿用 :class:`KnowledgeGraphBuilder` 的构造，与完整图一致。度数、中心度和
全图总数要读完全部边，这里不报告。
"""

from __future__ import annotations

import glob
import os
import sqlite3
from typing import Any

from ..ast_cache import ASTCache
from ..graph.edge_store import (
    _encode_node_path,
    file_node,
    parse_node_id,
    public_target_id,
)
from ..graph.path_ids import decode_node_id, encode_node_id, load_batch_paths
from ..navigation_read_ahead import prefetch_file_sources
from .builder import (
    _DEFAULT_DOC_PATTERNS,
    KnowledgeGraphBuilder,
    _iter_markdown_files,
    _json_obj,
)
from .exporters import _LOD_KINDS, to_graphology
from .models import KnowledgeEdge, KnowledgeGraphSnapshot, KnowledgeNode

_EDGE_SELECT = (
    "SELECT source_node_id, target_node_id, kind, line, provenance, metadata, "
    "caller_name, callee_name, file_path, language, callee_resolved_file FROM edges "
)
# 与完整构建读边的顺序相同，占位节点因此取同一行的语言。
_EDGE_ORDER = " ORDER BY kind, source_node_id, target_node_id, line"
_SYMBOL_KINDS = _LOD_KINDS["symbol"]
# 两个范围都走覆盖索引（源：唯一索引；目标：idx_edges_target_kind）。
_FILE_ENDPOINTS = (
    "SELECT source_node_id FROM edges "
    "WHERE source_node_id >= 'file:' AND source_node_id < 'file;' "
    "UNION SELECT target_node_id FROM edges "
    "WHERE target_node_id >= 'file:' AND target_node_id < 'file;'"
)


def overview(
    project_root: str, *, max_nodes: int, max_edges: int, mtime_ns: int | None
) -> dict[str, Any]:
    """默认总览：按路径顺序遍历得到的节点集合及其在完整图上的导出子图。"""
    max_nodes = max(1, max_nodes)
    max_edges = max(1, max_edges)
    walk = _Walk(project_root, max_nodes)
    cache = ASTCache(walk.builder.project_root)
    try:
        walk.run(cache.get_conn())
    finally:
        cache.close()
    edges = walk.induced_edges()
    stats: dict[str, Any] = {
        "project_root": walk.builder.project_root,
        "indexed_files": len(walk.indexed),
        "service_view": "first_screen",
        "service_node_count": len(walk.kept),
        "service_edge_count": len(edges),
    }
    if mtime_ns is not None:
        stats["mtime_ns"] = mtime_ns
    snapshot = KnowledgeGraphSnapshot(
        nodes=[walk.nodes[node_id] for node_id in walk.kept], edges=edges, stats=stats
    )
    payload = to_graphology(
        snapshot, lod="symbol", max_nodes=max_nodes, max_edges=max_edges
    )
    if walk.truncated:
        payload["attributes"]["truncated"] = True
        payload["stats"]["export_truncated"] = True
    return payload


def _explorer_files(conn: sqlite3.Connection) -> sqlite3.Cursor:
    """#2170：从两个覆盖索引读取路径与语言，避免按路径回表读取大段 AST。"""
    # 同一语句的两次扫描共享快照。每个 rowid 各有一个路径和一种语言，
    # MAX 只取出各列唯一的非空值，不依赖两个索引的遍历顺序或名称。
    try:
        return conn.execute(
            "SELECT MAX(file_path) AS file_path, MAX(language) AS language FROM ("
            "SELECT rowid AS id, file_path, NULL AS language FROM ast_index "
            "UNION ALL SELECT rowid, NULL, language FROM ast_index"
            ") GROUP BY id ORDER BY file_path"
        )
    except sqlite3.OperationalError as exc:
        # 无 rowid 的表仍按原查询读取，其他错误（包括中断）直接交给调用方。
        if str(exc) != "no such column: rowid":
            raise
        return conn.execute(
            "SELECT file_path, language FROM ast_index ORDER BY file_path"
        )


def explorer_nodes(project_root: str) -> list[KnowledgeNode]:
    """完整图里的全部文件与 Markdown 节点，只读文件行、文件端点的边行与文档。"""
    builder = KnowledgeGraphBuilder(project_root)
    nodes: dict[str, KnowledgeNode] = {}
    cache = ASTCache(builder.project_root)
    try:
        conn = cache.get_conn()
        for row in _explorer_files(conn):
            path = str(row["file_path"])
            builder._upsert_node(
                nodes,
                KnowledgeNode(
                    id=file_node(path),
                    kind="file",
                    label=path,
                    file_path=path,
                    language=row["language"],
                ),
            )
        paths = load_batch_paths(conn)
        prefetch_file_sources(cache, conn, paths)
        _add_edge_only_files(builder, conn, nodes, paths)
    finally:
        cache.close()
    builder._add_markdown_links(
        nodes, {}, list(_DEFAULT_DOC_PATTERNS), max_nodes=None, max_edges=None
    )
    # 与完整快照一样按 id 排列，路径相同的两行（文档与链接目标）顺序才一致。
    return sorted(
        (node for node in nodes.values() if node.kind in ("file", "markdown")),
        key=lambda node: node.id,
    )


def _add_edge_only_files(
    builder: KnowledgeGraphBuilder,
    conn: Any,
    nodes: dict[str, KnowledgeNode],
    paths: dict[int, str] | None,
) -> None:
    """补上只在边行里出现、没有索引行的文件端点，与完整构建建成的占位节点相同。

    写入的文件端点都是被索引文件自身，索引一致时没有这样的端点；先用覆盖索引取
    不重复的端点核对（本仓库 2,942 个，约 6 ms），有缺口时才按完整构建的顺序读边行，
    让占位节点取同一行的语言。
    """
    stored = conn.execute(_FILE_ENDPOINTS).fetchall()
    if all(decode_node_id(conn, str(row[0]), paths=paths) in nodes for row in stored):
        return
    rows = conn.execute(
        _EDGE_SELECT + "WHERE (source_node_id >= 'file:' AND source_node_id < 'file;') "
        "OR (target_node_id >= 'file:' AND target_node_id < 'file;')" + _EDGE_ORDER
    )
    for row in rows:
        for node_id in _endpoints(conn, row, paths):
            if node_id.startswith("file:") and node_id not in nodes:
                builder._add_placeholder_node(nodes, node_id, row["language"])


def _endpoints(conn: Any, row: Any, paths: dict[int, str] | None) -> tuple[str, str]:
    """与 ``_add_existing_edge`` 相同的端点还原：先源后目标。"""
    source = decode_node_id(conn, str(row["source_node_id"]), paths=paths)
    target = public_target_id(str(row["target_node_id"]), _json_obj(row["metadata"]))
    return source, decode_node_id(conn, target, paths=paths)


def _doc_paths(project_root: str) -> list[str]:
    return [
        os.path.relpath(path, project_root).replace("\\", "/")
        for path in _iter_markdown_files(project_root, list(_DEFAULT_DOC_PATTERNS))
    ]


class _Walk:
    """一次首屏读取的状态：节点集合 K、已载入的文件、已读出边的源。"""

    def __init__(self, project_root: str, max_nodes: int) -> None:
        self.builder = KnowledgeGraphBuilder(project_root)
        self.max_nodes = max_nodes
        self.nodes: dict[str, KnowledgeNode] = {}
        self.edges: dict[str, KnowledgeEdge] = {}
        self.kept: dict[str, None] = {}
        self.indexed: set[str] = set()
        self.own: dict[str, list[str]] = {}
        self.walked: set[str] = set()
        self.truncated = False
        self.conn: Any = None
        self.paths: dict[int, str] | None = None
        self.tokens: dict[str, str] = {}

    def run(self, conn: Any) -> None:
        self.conn = conn
        self.paths = load_batch_paths(conn)
        self.tokens = {path: f"#{fid}" for fid, path in (self.paths or {}).items()}
        self.indexed = {
            str(row[0])
            for row in conn.execute(
                "SELECT file_path FROM ast_index ORDER BY file_path"
            )
        }
        order = sorted(
            [(path, 0) for path in self.indexed]
            + [(path, 1) for path in _doc_paths(self.builder.project_root)]
        )
        for path, is_doc in order:
            if not self._keep(self._doc(path) if is_doc else self._file(path)):
                self.truncated = True
                break
        self._read_remaining_sources()

    def induced_edges(self) -> list[KnowledgeEdge]:
        """完整图里两端都在 K 中的边，按边 id 排序。"""
        return sorted(
            (
                edge
                for edge in self.edges.values()
                if edge.source in self.kept and edge.target in self.kept
            ),
            key=lambda edge: edge.id,
        )

    def _keep(self, candidates: list[str]) -> bool:
        """依次放入 K；预算用尽而仍有新节点时返回 False。"""
        for node_id in candidates:
            if node_id in self.kept:
                continue
            if len(self.kept) >= self.max_nodes:
                return False
            self.kept[node_id] = None
        return True

    def _allowed(self, node_id: str) -> bool:
        node = self.nodes.get(node_id)
        return node is not None and node.kind in _SYMBOL_KINDS

    def _load(self, path: str) -> None:
        """载入一个索引文件的行，记下它自己的节点 id（包、文件、按 id 排序的符号）。"""
        if path not in self.indexed or path in self.own:
            return
        row = self.conn.execute(
            "SELECT file_path, language, symbols_json FROM ast_index WHERE file_path = ?",
            (path,),
        ).fetchone()
        before = len(self.nodes)
        self.builder._add_file_and_symbols(self.nodes, self.edges, row)
        package = self.builder._package_node_id(path)
        own = [package, file_node(path)]
        added = list(self.nodes)[before:]
        own += sorted(
            node_id
            for node_id in added
            if node_id not in own and self.nodes[node_id].file_path == path
        )
        self.own[path] = own

    def _file(self, path: str) -> list[str]:
        self._load(path)
        own = self.own[path]
        self.walked.add(path)
        rows = self._rows_from(path)
        others: set[str] = set()
        for row in rows:
            source, target = _endpoints(self.conn, row, self.paths)
            for node_id in (source, target):
                self._load(_path_of(node_id))
            self.builder._add_existing_edge(
                self.nodes, self.edges, row, self.conn, paths=self.paths
            )
            others.update((source, target))
        own_ids = [node_id for node_id in own if self._allowed(node_id)]
        return own_ids + sorted(
            node_id
            for node_id in others
            if node_id not in own and self._allowed(node_id)
        )

    def _doc(self, rel: str) -> list[str]:
        doc_id = f"doc:{rel}"
        before = set(self.edges)
        self.builder._add_markdown_links(
            self.nodes, self.edges, [glob.escape(rel)], max_nodes=None, max_edges=None
        )
        targets = sorted(
            {
                edge.target
                for edge_id, edge in self.edges.items()
                if edge_id not in before and edge.source == doc_id
            }
        )
        for target in targets:
            path = target.removeprefix("file:")
            if path in self.indexed and path not in self.own:
                # 链接目标是索引文件：用索引行的文件节点替换链接建的节点。
                self.nodes.pop(target, None)
                self._load(path)
        return [doc_id] + [t for t in targets if self._allowed(t)]

    def _rows_from(self, path: str) -> list[Any]:
        """源节点在这个路径下的全部边行：文件节点与带路径前缀的符号，原样与 ``#id`` 两种存法。"""
        clauses: list[str] = []
        params: list[str] = []
        for base, file_form in self._forms(path):
            clauses.append(
                "source_node_id = ? OR (source_node_id >= ? AND source_node_id < ?)"
            )
            params += [f"file:{file_form}", f"{base}:", f"{base};"]
        return list(
            self.conn.execute(
                _EDGE_SELECT + "WHERE " + " OR ".join(clauses) + _EDGE_ORDER, params
            )
        )

    def _forms(self, path: str) -> list[tuple[str, str]]:
        """(符号 id 的路径前缀, 文件 id 的路径部分) 的两种存法。"""
        forms = [(_encode_node_path(path), path)]
        token = self.tokens.get(path)
        if token is None and self.paths is None:
            encoded = encode_node_id(self.conn, file_node(path), create=False)
            token = (
                encoded.removeprefix("file:") if encoded != file_node(path) else None
            )
        if token:
            forms.append((token, token))
        return forms

    def _read_remaining_sources(self) -> None:
        """K 里不在已遍历路径下的节点，补读它们作为源的边行，导出子图才完整。"""
        for node_id in list(self.kept):
            if node_id.startswith(("doc:", "package:")):
                continue
            if _path_of(node_id) in self.walked and not node_id.startswith(
                ("module:", "class:")
            ):
                continue
            stored = {node_id, encode_node_id(self.conn, node_id, create=False)}
            marks = ",".join("?" * len(stored))
            for row in self.conn.execute(  # nosec B608 — marks 只是 "?,?"
                _EDGE_SELECT + f"WHERE source_node_id IN ({marks})" + _EDGE_ORDER,
                sorted(stored),
            ):
                self.builder._add_existing_edge(
                    self.nodes, self.edges, row, self.conn, paths=self.paths
                )


def _path_of(node_id: str) -> str:
    if node_id.startswith(("module:", "class:", "doc:", "package:")):
        return ""
    return parse_node_id(node_id).file_path
