"""从同一份 TSA 索引按层读取已有定义绑定的调用点。"""

from __future__ import annotations

import sqlite3
from collections import deque
from contextlib import closing
from functools import cache as memoize
from typing import Any

from ..ast_cache import ASTCache
from ..graph.edge_store import parse_node_id, symbol_node
from ..mcp.tools.callers_confidence import PROVEN, caller_confidence
from .exporters import to_graphology
from .models import KnowledgeEdge, KnowledgeGraphSnapshot, KnowledgeNode
from .query import _json_obj

# 调用行在调用方文件里。跨文件目标必须按绑定 ID 查定义，不能拿调用行当定义行。
_SYMBOL = """
    SELECT id, file_path, name, line, kind, language FROM ast_symbol_rows
    WHERE file_path = ? AND name = ? AND line = ? AND kind IN ('function', 'method')
    LIMIT 2
"""
_INCOMING = """
    SELECT id, file_path, caller_name, caller_line, callee_resolved_file, callee_symbol_id,
           callee_resolution, metadata, line, provenance FROM edges WHERE kind = 'calls' AND callee_symbol_id = ? AND callee_resolved_file = ?
"""
_OUTGOING = """
    SELECT id, file_path, caller_name, caller_line, callee_resolved_file, callee_symbol_id,
           callee_resolution, metadata, line, provenance FROM edges WHERE kind = 'calls' AND caller_name = ?
    AND file_path = ? AND caller_line = ?
"""
_TARGET = """
    SELECT id, file_path, name, line, kind, language FROM ast_symbol_rows
    WHERE id = ? AND file_path = ? AND kind IN ('function', 'method')
    AND (SELECT count(*) FROM ast_symbol_rows AS s
         WHERE s.file_path = ast_symbol_rows.file_path AND s.name = ast_symbol_rows.name
         AND s.line = ast_symbol_rows.line AND s.kind IN ('function', 'method')) = 1
"""


def _definition(
    conn: sqlite3.Connection, path: str, name: str, line: int
) -> sqlite3.Row | None:
    rows = conn.execute(_SYMBOL, (path, name, line)).fetchall()
    return rows[0] if len(rows) == 1 else None


def _node(row: sqlite3.Row, distance: int) -> KnowledgeNode:
    return KnowledgeNode(
        symbol_node(row["file_path"], row["name"], row["line"]),
        row["kind"],
        row["name"],
        row["file_path"],
        row["language"],
        {"line": row["line"], "distance": distance},
    )


def definitions(project_root: str, name: str) -> dict[str, Any]:
    """优先返回真实定义，避免同名的调用点占满搜索结果。"""
    with closing(ASTCache(project_root)) as cache:
        rows = (
            cache.get_conn()
            .execute(
                "SELECT id, file_path, name, line, kind, language FROM ast_symbol_rows "
                "WHERE name = ? AND kind IN ('function', 'method') "
                "ORDER BY file_path, line LIMIT 51",
                (name,),
            )
            .fetchall()
        )
        return {
            "matches": [_node(row, 0).to_dict() for row in rows[:50]],
            "truncated": len(rows) > 50,
        }


def call_trace(
    project_root: str,
    node_id: str,
    *,
    direction: str = "upstream",
    depth: int = 2,
    max_nodes: int = 150,
    max_edges: int = 500,
) -> dict[str, Any]:
    """沿可绑定的调用边展开。无论总览使用哪个后端，都只读当前索引。"""
    if direction not in {"upstream", "downstream", "both"} or not 1 <= depth <= 6:
        raise ValueError("Invalid trace direction or depth (1-6)")
    ref = parse_node_id(node_id)
    with closing(ASTCache(project_root)) as cache:
        conn = cache.get_conn()
        conn.execute("BEGIN")
        root = (
            _definition(conn, ref.file_path, ref.name, ref.line)
            if 0 < ref.line <= 2**63 - 1
            else None
        )
        if root is None:
            raise ValueError("Select a unique indexed function or method definition")
        snapshot = _walk(
            conn,
            root,
            direction,
            depth,
            max(1, min(300, max_nodes)),
            max(1, min(1000, max_edges)),
        )
    # 已在遍历时探测溢出。导出器的文本 focus 会再次裁掉第二跳。
    graph = to_graphology(snapshot, lod="symbol")
    clipped = snapshot.stats["truncated"]
    graph["attributes"].update(
        focus=snapshot.nodes[0].id, backend="sqlite", truncated=clipped
    )
    graph["stats"]["export_truncated"] = clipped
    return graph


def _walk(
    conn: sqlite3.Connection,
    root: sqlite3.Row,
    direction: str,
    depth: int,
    max_nodes: int,
    max_edges: int,
) -> KnowledgeGraphSnapshot:
    # 同一次遍历缓存重复调用点的端点。换索引或发起下一次请求时不复用。
    @memoize
    def caller(path: str, name: str, line: int) -> sqlite3.Row | None:
        return _definition(conn, path, name, line)

    @memoize
    def callee(symbol_id: int, path: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = conn.execute(_TARGET, (symbol_id, path)).fetchone()
        return row

    nodes = {root["id"]: _node(root, 0)}
    edges: dict[int, KnowledgeEdge] = {}
    # 双向是两次有向遍历的并集。不能沿 A 调 B 再折返到同样调用 B 的 C。
    directions = (True, False) if direction == "both" else (direction == "upstream",)
    queue = deque((root, 0, incoming) for incoming in directions)
    visited = {(root["id"], incoming) for incoming in directions}
    truncated = False
    omitted: set[int] = set()
    # 连续遇到无法绑定的调用也要停止。多读一行只用于确认确实被截断。
    remaining = 4 * max_edges
    while queue and not truncated:
        current, level, incoming = queue.popleft()
        if level >= depth:
            continue
        params: tuple[Any, ...]
        if incoming:
            sql, params = _INCOMING, (current["id"], current["file_path"])
        else:
            sql, params = (
                _OUTGOING,
                (current["name"], current["file_path"], current["line"]),
            )
        for row in conn.execute(sql + " ORDER BY id LIMIT ?", (*params, remaining + 1)):
            if not remaining:
                truncated = True
                break
            remaining -= 1
            meta = _json_obj(row["metadata"])
            tier = caller_confidence(
                {
                    "callee_resolution": row["callee_resolution"],
                    "resolution_kind": meta.get("resolution_kind"),
                }
            )
            peer = None
            if tier == PROVEN and row["line"] and row["callee_symbol_id"]:
                peer = (
                    caller(row["file_path"], row["caller_name"], row["caller_line"])
                    if incoming
                    else callee(row["callee_symbol_id"], row["callee_resolved_file"])
                )
            if peer is None:
                omitted.add(row["id"])
                continue
            if (row["id"] not in edges and len(edges) >= max_edges) or (
                peer["id"] not in nodes and len(nodes) >= max_nodes
            ):
                truncated = True
                break
            nodes.setdefault(peer["id"], _node(peer, level + 1))
            key = (peer["id"], incoming)
            if key not in visited:
                visited.add(key)
                queue.append((peer, level + 1, incoming))
            source, target = (peer, current) if incoming else (current, peer)
            edges[row["id"]] = KnowledgeEdge(
                f"call:{row['id']}",
                nodes[source["id"]].id,
                nodes[target["id"]].id,
                "calls",
                row["line"],
                row["provenance"],
                {"confidence_tier": tier, "callee_column": meta.get("callee_column")},
            )
    return KnowledgeGraphSnapshot(
        list(nodes.values()),
        list(edges.values()),
        {
            "service_view": "trace",
            "direction": direction,
            "depth": depth,
            "truncated": truncated,
            "unbound_sites": len(omitted),
            "completeness": "unknown",
            "freshness": "unchecked",
        },
    )
