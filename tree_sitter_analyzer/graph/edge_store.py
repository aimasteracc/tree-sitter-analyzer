"""SQLite-backed unified edge store.

The store is intentionally small and dependency-light: it is used by
``ASTCache`` during indexing and by graph/query features at read time.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache, partial
from typing import Any, cast

from ..cached_annotated_binding import ANNOTATED_RECEIVER
from .alias_edges import alias_call_rows, import_alias_of
from .edge_metadata import compact_metadata
from .es_import_sites import imported_unresolved_rows, row_ids
from .path_ids import (
    decode_node_id,
    encode_node_id,
    encode_with_lookup,
    intern_path,
    token_for,
)


class EdgeKind(str, Enum):
    """Supported code relationship edge kinds."""

    CALLS = "calls"
    IMPORTS = "imports"
    EXTENDS = "extends"
    IMPLEMENTS = "implements"
    REFERENCES = "references"
    CONTAINS = "contains"
    OVERRIDES = "overrides"
    TYPE_OF = "type_of"
    RETURNS = "returns"
    INSTANTIATES = "instantiates"
    DECORATES = "decorates"


@dataclass(frozen=True)
class Edge:
    """One directed relationship between two indexed code nodes."""

    source_node_id: str
    target_node_id: str
    kind: EdgeKind | str
    line: int | None = None
    provenance: str = "tree-sitter"
    metadata: dict[str, Any] = field(default_factory=dict)

    def normalized_kind(self) -> str:
        return self.kind.value if isinstance(self.kind, EdgeKind) else str(self.kind)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_node_id": self.source_node_id,
            "target_node_id": self.target_node_id,
            "kind": self.normalized_kind(),
            "line": self.line,
            "provenance": self.provenance,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class Subgraph:
    """A small reachable graph slice."""

    nodes: list[str]
    edges: list[Edge]

    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": list(self.nodes),
            "edges": [edge.to_dict() for edge in self.edges],
        }


@dataclass(frozen=True)
class NodeRef:
    """Parsed node id components used by graph read paths."""

    file_path: str
    name: str
    line: int


# 同一谓词用于部分索引和查询。旧库没有索引也能读取，改名绑定更新由 SQLite 同步。
NAVIGATION_FILTER = """CASE WHEN +kind IN ('extends','implements') OR (+kind = 'calls' AND (
              (callee_resolution = 'project' AND instr(metadata, 'import_alias') > 0)
              OR instr(callee_name, '.') > 0
              OR (lower(substr(callee_full, 1, 4)) = 'new ' AND trim(callee_name) <> callee_name)
              OR (callee_full <> '' AND callee_full IS NOT callee_name
                  AND substr(callee_full, -length(callee_name)-1) IS NOT '.' || callee_name
                  AND callee_full IS NOT 'new ' || callee_name)
           )) THEN 1 ELSE 0 END = 1"""

EDGE_STORE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_node_id TEXT NOT NULL,
    target_node_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    line INTEGER,
    provenance TEXT DEFAULT 'tree-sitter',
    metadata TEXT,
    caller_name TEXT NOT NULL DEFAULT '',
    callee_name TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL DEFAULT '',
    caller_line INTEGER NOT NULL DEFAULT 0,
    callee_full TEXT NOT NULL DEFAULT '',
    callee_line INTEGER NOT NULL DEFAULT 0,
    language TEXT NOT NULL DEFAULT '',
    callee_resolution TEXT NOT NULL DEFAULT 'unknown',
    callee_resolved_file TEXT NOT NULL DEFAULT '',
    callee_symbol_id INTEGER,
    UNIQUE(source_node_id, target_node_id, kind, line)
)
""".strip(),
    # idx_edges_source_kind 与 UNIQUE(source, target, kind, line) 的最左列重复，
    # 新库不再建（#1993）。idx_edges_kind 选择性太低，规划器还会误选它做全表扫描。
    "CREATE INDEX IF NOT EXISTS idx_edges_target_kind ON edges(target_node_id, kind)",
    "CREATE INDEX IF NOT EXISTS idx_edges_callee_name ON edges(callee_name, kind)",
    "CREATE INDEX IF NOT EXISTS idx_edges_caller_name ON edges(caller_name, kind)",
    "CREATE INDEX IF NOT EXISTS idx_edges_file_path ON edges(file_path)",
    "CREATE INDEX IF NOT EXISTS idx_edges_resolved ON edges(callee_resolved_file)",
)

# 冷启动批量写入时先丢掉这些二级索引，装完再一次性建（#1993）。
# 唯一索引跟着表走，不能丢。
_SECONDARY_EDGE_INDEXES: tuple[str, ...] = (
    "idx_edges_navigation",
    "idx_edges_target_kind",
    "idx_edges_callee_name",
    "idx_edges_caller_name",
    "idx_edges_file_path",
    "idx_edges_resolved",
    "idx_edges_source_kind",
    "idx_edges_kind",
)

EDGE_STORE_SCHEMA = ";\n\n".join(EDGE_STORE_SCHEMA_STATEMENTS) + ";"

# Real columns promoted from the JSON ``metadata`` blob. ALTER TABLE has no
# IF NOT EXISTS form, so these are added only when a legacy ``edges`` table
# (v8/v9/v10 shape) is missing them. B1.1 promoted caller_name/callee_name/
# file_path; B1.3 promotes the remaining resolution scalars so synapse /
# unresolved second-pass resolution can UPDATE them in place (no ast_call_edges).
_EDGE_NAME_COLUMNS: tuple[tuple[str, str], ...] = (
    (
        "caller_name",
        "ALTER TABLE edges ADD COLUMN caller_name TEXT NOT NULL DEFAULT ''",
    ),
    (
        "callee_name",
        "ALTER TABLE edges ADD COLUMN callee_name TEXT NOT NULL DEFAULT ''",
    ),
    ("file_path", "ALTER TABLE edges ADD COLUMN file_path TEXT NOT NULL DEFAULT ''"),
    (
        "caller_line",
        "ALTER TABLE edges ADD COLUMN caller_line INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "callee_full",
        "ALTER TABLE edges ADD COLUMN callee_full TEXT NOT NULL DEFAULT ''",
    ),
    (
        "callee_line",
        "ALTER TABLE edges ADD COLUMN callee_line INTEGER NOT NULL DEFAULT 0",
    ),
    ("language", "ALTER TABLE edges ADD COLUMN language TEXT NOT NULL DEFAULT ''"),
    (
        "callee_resolution",
        "ALTER TABLE edges ADD COLUMN callee_resolution TEXT NOT NULL "
        "DEFAULT 'unknown'",
    ),
    (
        "callee_resolved_file",
        "ALTER TABLE edges ADD COLUMN callee_resolved_file TEXT NOT NULL DEFAULT ''",
    ),
    ("callee_symbol_id", "ALTER TABLE edges ADD COLUMN callee_symbol_id INTEGER"),
)


def ensure_edge_schema(conn: sqlite3.Connection) -> None:
    """Create the ``edges`` table + indexes; ALTER legacy tables for new columns.

    The table is created first (no-op if present), then the promoted name/file
    columns are added on legacy (v8/v9) tables before the name-column indexes
    are created — ``CREATE INDEX ON edges(callee_name, ...)`` would otherwise
    fail on a table that predates the column.
    """
    conn.execute(EDGE_STORE_SCHEMA_STATEMENTS[0])
    existing = {row[1] for row in conn.execute("PRAGMA table_info(edges)").fetchall()}
    for column, ddl in _EDGE_NAME_COLUMNS:
        if column not in existing:
            conn.execute(ddl)
    from .path_ids import PATH_IDS_DDL

    conn.execute(PATH_IDS_DDL)
    ensure_secondary_edge_indexes(conn)


def drop_secondary_edge_indexes(conn: sqlite3.Connection) -> None:
    """冷启动装载前去掉二级索引。唯一索引保留，插入仍能去重。"""
    for name in _SECONDARY_EDGE_INDEXES:
        conn.execute(f"DROP INDEX IF EXISTS {name}")


def ensure_secondary_edge_indexes(conn: sqlite3.Connection) -> None:
    """建查询用的二级索引。已存在的同名索引不动。"""
    for statement in EDGE_STORE_SCHEMA_STATEMENTS[1:]:
        conn.execute(statement)


def backfill_edge_name_columns(conn: sqlite3.Connection) -> None:
    """Populate caller_name/callee_name/file_path for pre-v10 rows.

    Re-parses existing node ids so legacy ``edges`` rows (written before the
    columns existed) become queryable via the name indexes. Idempotent: only
    touches rows where all three promoted columns are still empty.
    """
    rows = conn.execute(
        "SELECT id, source_node_id, target_node_id FROM edges "
        "WHERE caller_name = '' AND callee_name = '' AND file_path = ''"
    ).fetchall()
    for row in rows:
        source = parse_node_id(decode_node_id(conn, row[1]))
        target = parse_node_id(decode_node_id(conn, row[2]))
        conn.execute(
            "UPDATE edges SET caller_name = ?, callee_name = ?, file_path = ? "
            "WHERE id = ?",
            (source.name, target.name, source.file_path, row[0]),
        )


class EdgeStore:
    """CRUD and traversal API for the unified ``edges`` table."""

    def __init__(
        self,
        conn_or_db_path: sqlite3.Connection | str,
        *,
        ensure_schema: bool = True,
    ) -> None:
        self._owns_conn = isinstance(conn_or_db_path, str)
        if self._owns_conn:
            self._conn = sqlite3.connect(str(conn_or_db_path), timeout=10)
            self._conn.row_factory = sqlite3.Row
        else:
            self._conn = cast(sqlite3.Connection, conn_or_db_path)
        if ensure_schema:
            self.ensure_schema()

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def ensure_schema(self) -> None:
        ensure_edge_schema(self._conn)
        self._commit_if_owned()

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    def replace_edges_for_file(
        self,
        file_path: str,
        edges: list[Edge],
        *,
        preserve_calls: bool = False,
        skip_deletes: bool = False,
    ) -> None:
        """Replace all edges whose source belongs to ``file_path``.

        Deletion is keyed on the indexed ``file_path`` real column (B1.3) — the
        source's file is recorded there for every edge kind — which replaces the
        ``source_node_id LIKE 'file:%'`` prefix scan that was a full-table hot
        spot on large repos. The node-id predicates remain as a belt-and-braces
        fallback for any pre-B1.1 row whose ``file_path`` column was never
        backfilled.

        ``preserve_calls=True`` keeps existing CALLS rows (and their second-pass
        resolution columns) intact — used by the structural-edge refresh path,
        which has no extracted call-edge source to rebuild them from after the
        ``ast_call_edges`` table was dropped.

        Performance (#990): the deletion is issued as three separate
        index-driven statements rather than a single ``OR`` predicate. A single
        ``file_path = ? OR source_node_id = ? OR source_node_id LIKE ?`` forces
        SQLite into a full ``edges`` table SCAN — the trailing ``LIKE`` cannot
        use any index and the ``OR`` poisons index selection for the whole
        clause. On a warm 1900-file / 160k-edge cache that is ~1.8 s *per file*
        (a full scan each), so the resolve-only refresh — which calls this once
        per indexed file — took ~55 minutes and read as a hang. Split apart,
        each statement uses an index: ``file_path`` → ``idx_edges_file_path``,
        the ``file:`` node id → ``idx_edges_source_kind`` (equality), and the
        symbol-prefixed sources via a half-open range scan (``>=`` / ``<``) over
        the same index instead of a ``LIKE`` SCAN. Same row set, milliseconds
        instead of seconds.
        """
        if not skip_deletes:
            calls_clause = "" if not preserve_calls else "kind != 'calls' AND "
            # 节点 id 里的路径是 ``#id``。旧行仍是完整路径，两种前缀都删。
            # 只查找、不登记：缺失文件的删除不能往 path_ids 插入，否则
            # total_changes 会把已认证的调用图标记清掉（#1993）。
            # 每条语句单独走索引：OR 会把删除变成全表扫描（#990）。
            token = token_for(self._conn, file_path) or file_path
            self._conn.execute(
                f"DELETE FROM edges WHERE {calls_clause}file_path = ?",  # nosec B608
                (file_path,),
            )
            for source_id in (file_node(file_path), f"file:{token}"):
                self._conn.execute(
                    f"DELETE FROM edges WHERE {calls_clause}source_node_id = ?",  # nosec B608
                    (source_id,),
                )
            for prefix in (f"{file_path}:", f"{token}:"):
                self._conn.execute(
                    f"DELETE FROM edges WHERE {calls_clause}"  # nosec B608
                    "source_node_id >= ? AND source_node_id < ?",
                    (prefix, prefix + "\U0010ffff"),
                )
                # #1673：源为占位节点的边没有 file_path，按目标前缀删除。
                self._conn.execute(
                    f"DELETE FROM edges WHERE {calls_clause}"  # nosec B608
                    "+file_path = '' AND target_node_id >= ? AND target_node_id < ?",
                    (prefix, prefix + "\U0010ffff"),
                )
        self.upsert_edges(edges)

    def backfill_name_columns(self) -> None:
        """Populate caller_name/callee_name/file_path for pre-v10 rows."""
        backfill_edge_name_columns(self._conn)
        self._commit_if_owned()

    def upsert_edges(self, edges: list[Edge]) -> None:
        if not edges:
            return
        # #1993：编号仅在当前连接的事务里有效。缓存限于这一次参数准备，
        # 既不挂在连接上，也不把调用点列号并入共享目标。
        encode: Callable[[str], str]
        if self._conn.in_transaction:
            lookup = lru_cache(maxsize=128)(partial(intern_path, self._conn))
            encode = lru_cache(maxsize=512)(partial(encode_with_lookup, lookup=lookup))
        else:
            encode = partial(encode_node_id, self._conn, create=True)
        params = []
        for edge in edges:
            real_columns = _edge_real_columns(edge)
            target = encode(edge.target_node_id)
            # 只为冲突调用的落盘键加列号，读出时还原公共节点，保留独立行号与符号绑定。
            column = edge.metadata.get("callee_column")
            if column is not None:
                target = f"{target}@{column}"
            params.append(
                (
                    encode(edge.source_node_id),
                    target,
                    edge.normalized_kind(),
                    edge.line,
                    edge.provenance,
                    compact_metadata(edge.metadata),
                    *(
                        real_columns[col]
                        for col in (
                            "caller_name",
                            "callee_name",
                            "file_path",
                            "caller_line",
                            "callee_full",
                            "callee_line",
                            "language",
                            "callee_resolution",
                            "callee_resolved_file",
                            "callee_symbol_id",
                        )
                    ),
                )
            )
        self._conn.executemany(
            """INSERT OR REPLACE INTO edges
               (source_node_id, target_node_id, kind, line, provenance,
                metadata, caller_name, callee_name, file_path,
                caller_line, callee_full, callee_line, language,
                callee_resolution, callee_resolved_file, callee_symbol_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            params,
        )
        self._commit_if_owned()

    def _commit_if_owned(self) -> None:
        if self._owns_conn:
            self._conn.commit()

    def has_edges(self, kind: EdgeKind | str | None = None) -> bool:
        """Return true when the store contains at least one edge."""
        kind_value = _kind_value(kind)
        if kind_value is None:
            row = self._conn.execute("SELECT 1 FROM edges LIMIT 1").fetchone()
        else:
            row = self._conn.execute(
                "SELECT 1 FROM edges WHERE kind = ? LIMIT 1",
                (kind_value,),
            ).fetchone()
        return row is not None

    def get_edges(
        self,
        node_id: str,
        kind: EdgeKind | str | None = None,
        direction: str = "outgoing",
    ) -> list[Edge]:
        """Return edges touching ``node_id`` in one direction or both."""
        kind_value = _kind_value(kind)
        if direction not in {"outgoing", "incoming", "both"}:
            raise ValueError("direction must be outgoing, incoming, or both")
        # 新行的节点 id 是 ``#id``，手工插入或旧库仍是完整路径。两种都查。
        stored = encode_node_id(self._conn, node_id, create=False)
        wanted = (node_id,) if stored == node_id else (stored, node_id)
        # 两种形式的查询各返回自己的行；按 id 建字典去重，先见到的留在前面。
        rows_by_id: dict[int, sqlite3.Row] = {}
        for one in wanted:
            if kind_value is not None:
                sql, params = _edge_query_with_kind(direction, one, kind_value)
            else:
                sql, params = _edge_query_without_kind(direction, one)
            for row in self._conn.execute(sql, params):
                rows_by_id.setdefault(int(row["id"]), row)
            if direction != "outgoing" and kind_value in (None, "calls"):
                # 使用目标索引的前缀范围，仅匹配带列号的同一调用目标。
                for row in self._conn.execute(
                    "SELECT * FROM edges WHERE kind='calls' "
                    "AND target_node_id >= ? AND target_node_id < ?",
                    (one + "@0", one + "@:"),
                ):
                    if _edge_from_row(row, self._conn).target_node_id == node_id:
                        rows_by_id.setdefault(int(row["id"]), row)
        edges = [_edge_from_row(row, self._conn) for row in rows_by_id.values()]
        edges.sort(
            key=lambda edge: (
                edge.normalized_kind(),
                edge.source_node_id,
                edge.target_node_id,
                -1 if edge.line is None else edge.line,
            )
        )
        return edges

    def get_neighbors(
        self,
        node_id: str,
        depth: int = 2,
        kinds: list[EdgeKind | str] | None = None,
    ) -> Subgraph:
        """Breadth-first outgoing traversal from ``node_id``."""
        if depth <= 0:
            return Subgraph(nodes=[node_id], edges=[])
        kind_values = {_kind_value(kind) for kind in kinds or []}
        seen_nodes = {node_id}
        seen_edges: set[tuple[str, str, str, int | None, int | None]] = set()
        edges: list[Edge] = []
        queue: deque[tuple[str, int]] = deque([(node_id, 0)])
        while queue:
            current, current_depth = queue.popleft()
            if current_depth >= depth:
                continue
            for edge in self.get_edges(current, direction="outgoing"):
                if kind_values and edge.normalized_kind() not in kind_values:
                    continue
                edge_key = (
                    edge.source_node_id,
                    edge.target_node_id,
                    edge.normalized_kind(),
                    edge.line,
                    edge.metadata.get("callee_column"),
                )
                if edge_key in seen_edges:
                    continue
                seen_edges.add(edge_key)
                edges.append(edge)
                if edge.target_node_id not in seen_nodes:
                    seen_nodes.add(edge.target_node_id)
                    queue.append((edge.target_node_id, current_depth + 1))
        return Subgraph(nodes=sorted(seen_nodes), edges=edges)

    def get_inheritance_tree(self, class_name: str) -> list[dict[str, Any]]:
        """Return inheritance edges whose target is ``class_name``."""
        plain_colon, plain_dot = _inheritance_like(class_name)
        encoded_colon, encoded_dot = _inheritance_like(_encode_node_name(class_name))
        rows = self._conn.execute(
            """SELECT * FROM edges
               WHERE kind IN (?, ?)
                 AND (
                    target_node_id = ?
                    OR target_node_id = ?
                    OR target_node_id LIKE ? ESCAPE '\\'
                    OR target_node_id LIKE ? ESCAPE '\\'
                    OR target_node_id LIKE ? ESCAPE '\\'
                    OR target_node_id LIKE ? ESCAPE '\\'
                 )
               ORDER BY source_node_id, line""",
            (
                EdgeKind.EXTENDS.value,
                EdgeKind.IMPLEMENTS.value,
                class_name,
                class_node(class_name),
                plain_colon,
                plain_dot,
                encoded_colon,
                encoded_dot,
            ),
        ).fetchall()
        return [_edge_from_row(row, self._conn).to_dict() for row in rows]

    def query_callers(
        self,
        callee_name: str,
        callee_file: str | None = None,
        max_depth: int = 1,
    ) -> list[dict[str, Any]]:
        """Return callers of ``callee_name`` from unified CALLS edges."""
        return _bfs_call_edges(
            self._conn,
            start_name=callee_name,
            start_file=callee_file,
            max_depth=max_depth,
            direction="callers",
        )

    def count_unresolved_callers(
        self,
        callee_name: str,
        callee_file: str | None = None,
        bound_targets: Collection[tuple[str, int]] | None = None,
    ) -> int:
        """Count inbound CALLS edges into ``callee_name`` not known resolved.

        This is deliberately **not** the set of listed callers.  The list is
        assembled by ``query_callers`` (``_bfs_call_edges``) and then deduplicated
        by caller file/name/line with module-level sites removed; this counts raw
        inbound edges through ``_direct_callers``, module-level rows included.
        The two answer different questions — how many call sites were listed,
        versus how many edges into the symbol stayed unresolved — so a
        ``caller_count`` of 0 beside a non-zero count here is the intended
        reading rather than a contradiction; a module-level site is the ordinary
        way that happens.  No duplicate can inflate the count, because ``edges``
        is UNIQUE over ``(source_node_id, target_node_id, kind, line)``.
        Resolution is read through ``_resolution_is_resolved``; see
        ``_RESOLVED_CALLEE_RESOLUTIONS`` for why an unrecognised value counts as
        unresolved.
        """
        return len(
            self.unresolved_caller_sites(callee_name, callee_file, bound_targets)
        )

    def unresolved_caller_sites(
        self,
        callee_name: str,
        callee_file: str | None = None,
        bound_targets: Collection[tuple[str, int]] | None = None,
    ) -> list[dict[str, Any]]:
        """The edges :meth:`count_unresolved_callers` counts, as call sites.

        #1706: a bare count told the agent that inbound edges were unresolved but
        not where they are. Each site is ``{file, line, caller, callee}``; ``line``
        is the call line, ``caller`` is ``<module>`` for a module-level site, and
        ``callee`` is the call's source text. The count is derived from this list,
        so the number a response reports and the sites it names describe the same
        edges.
        """
        sites: list[dict[str, Any]] = []
        direct = _direct_callers(self._conn, callee_name, callee_file)

        # #1764: an unresolved TS/JS call through an import keeps its placeholder
        # target in the calling file, so the declaring-file filter above drops it.
        imported = (
            imported_unresolved_rows(
                self._conn,
                callee_name,
                callee_file.replace("\\", "/"),
                row_ids(direct),
                is_resolved=_resolution_is_resolved,
                source_file=lambda row: _source_file(row, self._conn),
            )
            if callee_file
            else []
        )
        for row in [*direct, *imported]:
            if _resolution_is_resolved(row) or _bound_to(row, bound_targets):
                continue
            edge = _edge_from_row(row, self._conn)
            source = parse_node_id(edge.source_node_id)
            callee_full = _row_col(row, "callee_full", "callee_full", edge)
            caller = _row_col(row, "caller_name", "caller_name", edge)
            sites.append(
                {
                    "file": str(source.file_path or "").replace("\\", "/"),
                    "line": int(edge.line or 0),
                    "caller": str(caller or "") or "<module>",
                    "callee": str(callee_full or callee_name),
                }
            )
            if "callee_column" in edge.metadata:
                sites[-1]["callee_column"] = edge.metadata["callee_column"]
        return sites

    def count_unresolved_calls_in_file(self, file_path: str) -> int:
        """Count unresolved CALLS edges originating in ``file_path``.

        A computed callee is recorded under its source text — ``HANDLERS[name]``,
        ``getattr(self, name)`` — so the row names no symbol and a per-symbol
        lookup cannot see it. Asking the declaring file instead is what makes
        RFC-0028 §1.2's scope guard decidable: an unresolved call inside a file
        may target anything that file declares.

        Derived from ``unresolved_call_sites_in_file``, so the number a response
        reports and the sites it names can never describe different edge sets.
        """
        sites = self.unresolved_call_sites_in_file(file_path)
        return len(sites)

    def _classified_call_sites_in_file(self, file_path: str) -> list[dict[str, Any]]:
        """Every non-resolved CALLS edge in ``file_path``, classified with its reason.

        One scan behind both public views, so the sites that gate the file and the
        sites reported as excluded are complements of a single derivation rather
        than two lists that can drift — the same rule §1.2's amendment applied to
        the two counting paths.

        Rows are read rather than aggregated because ``_resolution_is_resolved``
        falls back to the metadata JSON for rows written by a schema that kept the
        marker there; a raw ``NOT IN`` over the column alone disagrees on exactly
        those rows.
        """
        from ..query_scope import scoped

        return scoped(
            ("classified_sites", self._conn, file_path),
            lambda: self._read_classified_sites(file_path),
        )

    def _read_classified_sites(self, file_path: str) -> list[dict[str, Any]]:
        projected = call_site_reader(self._conn)
        if projected is not None:
            sites = projected(file_path)
            if sites is not None:
                return sites
        return classify_sites(file_path, site_inputs(self._conn, file_path))

    def unresolved_call_sites_in_file(
        self,
        file_path: str,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """The unresolved CALLS edges in ``file_path``, each with its mechanism.

        A count tells a caller that something is unresolved; this tells it *which
        sites* and *what kind*. RFC-0028 §1.3: the answer to "is this list a
        census" has to be checkable, and a bare count leaves the caller to re-read
        the whole file to find the edges the count refers to. Naming the sites
        turns an unbounded search into a bounded one.

        ``mechanism`` is the syntactic shape that left the callee unresolved —
        ``string_keyed_dispatch``, ``reflection``, ``own_class_attribute``,
        ``module_or_object_attribute``, ``expression``, or ``bare_name``. It is
        the difference between "go look at line 47" and "go look at a computed
        dispatch site at line 47".

        ``limit`` caps the returned list after ordering by line, so the answer is
        deterministic; ``None`` returns every site.
        """
        sites = [
            site
            for site in self._classified_call_sites_in_file(file_path)
            if site["classification"] == "unresolved"
        ]
        return sites[:limit] if limit is not None else sites

    def excluded_call_sites_in_file(
        self,
        file_path: str,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """The CALLS edges in ``file_path`` that were ruled out, and on what grounds.

        The complement of ``unresolved_call_sites_in_file``, from the same scan.
        RFC-0028 §1.3: without this, "this file is not a census" is an assertion
        nobody can check — the caller cannot tell a file gated by one genuine
        dispatch site from one gated by three hundred builtin attribute calls.
        Measured on the self-repo corpus, that distinction is the whole difference
        between 319 gating sites and a file that is simply a browser asset.
        """
        sites = [
            site
            for site in self._classified_call_sites_in_file(file_path)
            if site["classification"] == "excluded"
        ]
        return sites[:limit] if limit is not None else sites

    def query_callees(
        self,
        caller_name: str,
        caller_file: str | None = None,
        max_depth: int = 1,
    ) -> list[dict[str, Any]]:
        """Return callees of ``caller_name`` from unified CALLS edges."""
        return _bfs_call_edges(
            self._conn,
            start_name=caller_name,
            start_file=caller_file,
            max_depth=max_depth,
            direction="callees",
        )


_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def _encode_node_name(name: str) -> str:
    """名字里的 ``:`` 不能当分隔符。先转义 ``%``，再转义 ``:``。"""
    return name.replace("%", "%25").replace(":", "%3A")


def _decode_node_name(name: str) -> str:
    return name.replace("%3A", ":").replace("%25", "%")


def _inheritance_like(class_name: str) -> tuple[str, str]:
    """LIKE 片段。名字里的 ``%`` / ``_`` 是字面量，两边的 ``%`` 才是通配。"""
    escaped = class_name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%:{escaped}:%", f"%.{escaped}:%"


def _encode_node_path(file_path: str) -> str:
    """路径里的 ``:`` 也转义。Windows 盘符 ``C:`` 保持原样，它不是分隔符。"""
    if _WINDOWS_DRIVE.match(file_path):
        return file_path[:2] + _encode_node_name(file_path[2:])
    return _encode_node_name(file_path)


def symbol_node(file_path: str, name: str, line: int | None = None) -> str:
    """文件内符号的稳定节点 id。不含冒号的路径和名字与旧格式相同。"""
    path = _encode_node_path(file_path)
    clean = _encode_node_name((name or "<anonymous>").replace("\n", " ").strip())
    if line is None:
        return f"{path}:{clean}"
    return f"{path}:{clean}:{int(line)}"


def file_node(file_path: str) -> str:
    return f"file:{file_path}"


def module_node(module_path: str) -> str:
    return f"module:{module_path}"


def class_node(class_name: str) -> str:
    return f"class:{class_name}"


def split_node_id(node_id: str) -> tuple[str, str, int | None]:
    """拆成路径、名字、行号。没有行号时第三项是 None。

    ``file:`` / ``module:`` / ``class:`` 的第一个冒号是前缀，后面整段都算
    路径或名字。符号 id 从左拆：Windows 盘符留在路径里，其后第一个冒号之前
    是路径；末段能转成整数时是行号，中间是名字。``%3A`` 还原成 ``:``，因此
    ``Foo::bar`` 与名字里的单个 ``:`` 都不会被当成路径。旧索引里未转义的
    ``::`` 仍按这个从左规则读对。
    """
    if node_id.startswith("file:"):
        return node_id.removeprefix("file:"), "", None
    if node_id.startswith("module:"):
        return "", node_id.removeprefix("module:"), None
    if node_id.startswith("class:"):
        return "", node_id.removeprefix("class:"), None
    drive = ""
    rest = node_id
    if _WINDOWS_DRIVE.match(node_id):
        drive = node_id[:2]
        rest = node_id[2:]
    path, sep, remainder = rest.partition(":")
    if not sep:
        return "", node_id, None
    name = remainder
    line: int | None = None
    if ":" in remainder:
        head, tail = remainder.rsplit(":", 1)
        try:
            line = int(tail)
        except ValueError:
            name = remainder
        else:
            name = head
    return drive + _decode_node_name(path), _decode_node_name(name), line


def parse_node_id(node_id: str) -> NodeRef:
    """把稳定节点 id 拆成路径、名字、行号。缺行号时行号为 0。"""
    file_path, name, line = split_node_id(node_id)
    return NodeRef(file_path=file_path, name=name, line=0 if line is None else line)


def _edge_real_columns(edge: Edge) -> dict[str, Any]:
    """Derive every promoted real-column value for one ``Edge``.

    ``caller_name``/``callee_name``/``file_path`` mirror ``parse_node_id`` over
    the source/target node ids (so SQL pushdown returns the same rows the legacy
    Python-side filter did). The resolution scalars (``caller_line``,
    ``callee_full``, ``language``, ``callee_resolution``, ``callee_resolved_file``,
    ``callee_symbol_id``) come from ``metadata`` — the same values that previously
    only lived in the JSON blob — so synapse / unresolved second-pass resolution
    can UPDATE them in place without a separate ``ast_call_edges`` table.
    ``callee_line`` is the call-site line (== ``edge.line`` == legacy
    ``ast_call_edges.callee_line``).
    """
    source = parse_node_id(edge.source_node_id)
    target = parse_node_id(edge.target_node_id)
    meta = edge.metadata
    symbol_id = meta.get("callee_symbol_id")
    return {
        "caller_name": source.name,
        "callee_name": target.name,
        "file_path": source.file_path,
        "caller_line": _as_int(meta.get("caller_line"), source.line),
        "callee_full": str(meta.get("callee_full", "")),
        "callee_line": _as_int(edge.line, target.line),
        "language": str(meta.get("language", "")),
        "callee_resolution": str(meta.get("callee_resolution", "unknown")),
        "callee_resolved_file": str(meta.get("callee_resolved_file", "")),
        "callee_symbol_id": int(symbol_id) if symbol_id is not None else None,
    }


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return int(default)
        return int(value)
    except (TypeError, ValueError):
        return int(default) if isinstance(default, int) else 0


def _kind_value(kind: EdgeKind | str | None) -> str | None:
    if kind is None:
        return None
    return kind.value if isinstance(kind, EdgeKind) else str(kind)


def _edge_query_with_kind(
    direction: str,
    node_id: str,
    kind_value: str,
) -> tuple[str, tuple[str, ...]]:
    if direction == "outgoing":
        return (
            "SELECT * FROM edges WHERE source_node_id = ? AND kind = ? "
            "ORDER BY kind, source_node_id, target_node_id, line",
            (node_id, kind_value),
        )
    if direction == "incoming":
        return (
            "SELECT * FROM edges WHERE target_node_id = ? AND kind = ? "
            "ORDER BY kind, source_node_id, target_node_id, line",
            (node_id, kind_value),
        )
    return (
        "SELECT * FROM edges WHERE (source_node_id = ? OR target_node_id = ?) "
        "AND kind = ? ORDER BY kind, source_node_id, target_node_id, line",
        (node_id, node_id, kind_value),
    )


def _edge_query_without_kind(
    direction: str, node_id: str
) -> tuple[str, tuple[str, ...]]:
    if direction == "outgoing":
        return (
            "SELECT * FROM edges WHERE source_node_id = ? "
            "ORDER BY kind, source_node_id, target_node_id, line",
            (node_id,),
        )
    if direction == "incoming":
        return (
            "SELECT * FROM edges WHERE target_node_id = ? "
            "ORDER BY kind, source_node_id, target_node_id, line",
            (node_id,),
        )
    return (
        "SELECT * FROM edges WHERE (source_node_id = ? OR target_node_id = ?) "
        "ORDER BY kind, source_node_id, target_node_id, line",
        (node_id, node_id),
    )


def public_target_id(target: str, metadata: Any) -> str:
    """调用列只区分存储行，所有图读取器须还原同一个目标节点。"""
    if isinstance(metadata, dict) and "callee_column" in metadata:
        return target.removesuffix(f"@{metadata['callee_column']}")
    return target


def _edge_from_row(row: sqlite3.Row, conn: sqlite3.Connection | None = None) -> Edge:
    try:
        metadata = json.loads(row["metadata"] or "{}")
    except (TypeError, json.JSONDecodeError):
        metadata = {}
    source = row["source_node_id"]
    target = public_target_id(row["target_node_id"], metadata)
    if conn is not None:
        source = decode_node_id(conn, source)
        target = decode_node_id(conn, target)
    return Edge(
        source_node_id=source,
        target_node_id=target,
        kind=row["kind"],
        line=row["line"],
        provenance=row["provenance"] or "tree-sitter",
        metadata=metadata,
    )


def _bfs_call_edges(
    conn: sqlite3.Connection,
    start_name: str,
    start_file: str | None,
    max_depth: int,
    direction: str,
) -> list[dict[str, Any]]:
    if max_depth <= 0:
        return []
    start_file = start_file.replace("\\", "/") if start_file else None
    visited: set[str] = set()
    result: list[dict[str, Any]] = []
    queue: deque[tuple[str, str | None, int]] = deque([(start_name, start_file, 0)])
    while queue:
        current_name, current_file, depth = queue.popleft()
        if depth >= max_depth:
            continue
        rows = (
            _direct_callers(conn, current_name, current_file)
            if direction == "callers"
            else _direct_callees(conn, current_name, current_file)
        )
        for row in rows:
            edge = _edge_from_row(row, conn)
            source = parse_node_id(edge.source_node_id)
            target = parse_node_id(edge.target_node_id)
            key = (
                f"{source.file_path}:{source.name}:{source.line}:"
                f"{target.file_path}:{target.name}:{target.line}:{edge.metadata.get('callee_column')}"
            )
            if key in visited:
                continue
            visited.add(key)
            result.append(_call_edge_entry(row, edge, source, target, depth))
            if max_depth > 1:
                if direction == "callers":
                    queue.append((source.name, source.file_path, depth + 1))
                else:
                    queue.append((target.name, None, depth + 1))
    return result


def _callers_by_name(conn: sqlite3.Connection, callee_name: str) -> list[sqlite3.Row]:
    """CALLS rows whose callee matches ``callee_name`` (index-backed pushdown).

    The ``callee_name`` column holds the *bare* callee name (target node name).
    A query may pass a fully-qualified name (e.g. ``engine.handleHTTPRequest``)
    that only matches via ``metadata.callee_full``; in that case the candidate
    set is narrowed by the bare suffix and ``_matches_callee`` confirms the full
    match in Python. Either way the SQL stays on ``idx_edges_callee_name``.
    """
    bare = callee_name.split(".")[-1] if "." in callee_name else callee_name
    if callee_name == bare:
        return conn.execute(
            "SELECT * FROM edges WHERE kind = ? AND callee_name = ? "
            "ORDER BY source_node_id, target_node_id, line",
            (EdgeKind.CALLS.value, callee_name),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM edges WHERE kind = ? AND callee_name IN (?, ?) "
        "ORDER BY source_node_id, target_node_id, line",
        (EdgeKind.CALLS.value, callee_name, bare),
    ).fetchall()


def _callees_by_name(
    conn: sqlite3.Connection, caller_name: str, bare: str
) -> list[sqlite3.Row]:
    """CALLS rows whose caller matches ``caller_name``/``bare`` (index-backed)."""
    if caller_name == bare:
        return conn.execute(
            "SELECT * FROM edges WHERE kind = ? AND caller_name = ? "
            "ORDER BY source_node_id, target_node_id, line",
            (EdgeKind.CALLS.value, caller_name),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM edges WHERE kind = ? AND caller_name IN (?, ?) "
        "ORDER BY source_node_id, target_node_id, line",
        (EdgeKind.CALLS.value, caller_name, bare),
    ).fetchall()


#: Per-request memo of :func:`_direct_callers` (#1840).  One ``callers`` answer asks
#: the same ``(name, file)`` twice — the unattributed-site check and the unresolved
#: inbound check both read the target's direct inbound edges — and each read costs
#: the edge SQL plus the alias lookups.  Outside :func:`direct_callers_memo` every
#: call reads the index live, so only an answer that opts in shares the read.
_DIRECT_CALLERS_MEMO: ContextVar[
    dict[tuple[int, str, str | None], list[sqlite3.Row]] | None
] = ContextVar("edge_store_direct_callers_memo", default=None)


@contextmanager
def direct_callers_memo() -> Iterator[None]:
    """Share identical :func:`_direct_callers` reads until the block exits.

    The index does not change inside one answer (it is read from one bound
    snapshot), so a repeated ``(connection, name, file)`` read returns the rows
    of the first.  Every caller still runs its own check over those rows.
    """
    token = _DIRECT_CALLERS_MEMO.set({})
    try:
        yield
    finally:
        _DIRECT_CALLERS_MEMO.reset(token)


def _direct_callers(
    conn: sqlite3.Connection,
    callee_name: str,
    callee_file: str | None,
) -> list[sqlite3.Row]:
    memo = _DIRECT_CALLERS_MEMO.get()
    if memo is None:
        return _read_direct_callers(conn, callee_name, callee_file)
    key = (id(conn), callee_name, callee_file)
    if key not in memo:
        memo[key] = _read_direct_callers(conn, callee_name, callee_file)
    return list(memo[key])


def _read_direct_callers(
    conn: sqlite3.Connection,
    callee_name: str,
    callee_file: str | None,
) -> list[sqlite3.Row]:
    rows: list[sqlite3.Row] = []
    fallback_rows: list[sqlite3.Row] = []
    aliased = alias_call_rows(conn, callee_name)
    alias_ids = {id(row) for row in aliased}
    for row in [*_callers_by_name(conn, callee_name), *aliased]:
        edge = _edge_from_row(row, conn)
        source = parse_node_id(edge.source_node_id)
        target = parse_node_id(edge.target_node_id)
        if id(row) not in alias_ids and not _matches_callee(row, target, callee_name):
            continue
        if callee_file:
            resolved_file = str(
                _row_col(row, "callee_resolved_file", "callee_resolved_file", edge)
                or ""
            )
            # B1.3: cross-file resolution lives in the ``callee_resolved_file``
            # column on the original (same-file) CALLS edge, so a query scoped
            # to the callee's resolved file must match it even when the edge's
            # target node still points at the unresolved same-file symbol.
            if target.file_path == callee_file or resolved_file == callee_file:
                rows.append(row)
            elif source.file_path == callee_file:
                fallback_rows.append(row)
            continue
        rows.append(row)
    return rows or fallback_rows


def _source_file(row: sqlite3.Row, conn: sqlite3.Connection | None = None) -> str:
    """调用边所在文件（含 ``file:`` 前缀的模块节点）。

    第二个参数可省略：测试把这个函数直接当作单参数回调。传入连接时才把
    ``#id`` 路径解回真实路径。
    """
    source = parse_node_id(_edge_from_row(row, conn).source_node_id)
    return str(source.file_path or "").replace("\\", "/")


def _direct_callees(
    conn: sqlite3.Connection,
    caller_name: str,
    caller_file: str | None,
) -> list[sqlite3.Row]:
    rows: list[sqlite3.Row] = []
    bare = caller_name.split(".")[-1] if "." in caller_name else caller_name
    for row in _callees_by_name(conn, caller_name, bare):
        edge = _edge_from_row(row, conn)
        source = parse_node_id(edge.source_node_id)
        if source.name not in {caller_name, bare}:
            continue
        if caller_file and source.file_path != caller_file:
            continue
        rows.append(row)
    return rows


def _row_col(row: sqlite3.Row, column: str, meta_key: str, edge: Edge) -> Any:
    """Read a promoted real column, falling back to the metadata JSON.

    Post-v11 every edge row carries the resolution scalars as real columns, so
    synapse / unresolved second-pass UPDATEs are visible here. The metadata
    fallback keeps the reader resilient to rows written by an older schema that
    happen to coexist in the same DB.
    """
    try:
        value = row[column]
    except (IndexError, KeyError):
        value = None
    if value in (None, "", 0):
        meta_value = edge.metadata.get(meta_key)
        if meta_value not in (None, "", 0):
            return meta_value
    return value


# Resolutions that establish an edge's callee.  The set is inverted on purpose:
# the schema default ('unknown'), the second pass's 'unresolved_refs'
# placeholder, and any marker a later version adds all read as "not known to be
# resolved".  Degrading an unrecognised marker toward "incomplete" is the safe
# direction — reporting a complete caller list over an unresolved edge is the
# error a caller cannot detect.
#
# 'external' is listed because it is a *terminal* resolution, not an unknown one:
# the callee was resolved to a symbol outside the project.  `synapse.py` relies
# on exactly that distinction when it refuses to re-scan edges already marked
# ('external', 'stdlib') — "target lives outside the project, no resolved_file
# by design".  Omitting it made this reader disagree with that writer about a
# finished edge: measured on the 2,174-file self-repo corpus, 4,247 CALLS rows
# (2.58%) carry it, and counting them as unresolved gated 1,562 files instead of
# 1,363, barring every symbol they declare from answering `complete`.  The
# inversion above still covers genuinely unrecognised markers; this set lists the
# markers the writer treats as final.
_RESOLVED_CALLEE_RESOLUTIONS = frozenset(
    {"project", "builtin", "stdlib", "local", "external"}
)


def annotated_binding_target(
    row: sqlite3.Row, edge: Edge | None = None
) -> tuple[str, int] | None:
    """RFC-0038: (file, line) an ``annotated_receiver`` edge is bound to."""
    edge = edge if edge is not None else _edge_from_row(row)
    resolution = str(
        _row_col(row, "callee_resolution", "callee_resolution", edge) or ""
    )
    if resolution != ANNOTATED_RECEIVER:
        return None
    binding = edge.metadata.get("receiver_binding")
    resolved_file = str(
        _row_col(row, "callee_resolved_file", "callee_resolved_file", edge) or ""
    )
    if not isinstance(binding, dict) or not resolved_file:
        return None
    try:
        return (resolved_file, int(binding.get("line") or 0))
    except (TypeError, ValueError):
        return None


def _bound_to(
    row: sqlite3.Row, bound_targets: Collection[tuple[str, int]] | None
) -> bool:
    """Whether ``row`` is an annotated edge bound to one of ``bound_targets``."""
    if not bound_targets:
        return False
    target = annotated_binding_target(row)
    return target is not None and target in bound_targets


_SiteReader = Callable[[str], list[dict[str, Any]] | None]


def call_site_reader(
    conn: sqlite3.Connection, reader: _SiteReader | None = None
) -> _SiteReader | None:
    """同一回答、同一连接共用经核验的读取器。作用域外不保留任何引用。"""
    from ..query_scope import scoped

    return scoped(("call_site_reader", conn), lambda: reader)


SiteInput = tuple[int, str, str, tuple[str, int] | None]


def site_inputs(conn: sqlite3.Connection, path: str) -> Iterator[SiteInput]:
    """读取调用点原始字段。旧行与注解绑定仍通过相同的元数据读取器。"""
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute(
        "SELECT * FROM edges WHERE kind = ? AND file_path = ? ORDER BY line, id",
        (EdgeKind.CALLS.value, path),
    )
    columns = {column[0] for column in rows.description}
    current = {"callee_full", "callee_resolution"} <= columns
    for row in rows:
        full = row["callee_full"] if current else None
        resolution = row["callee_resolution"] if current else None
        bound = None
        if not full or not resolution or resolution == ANNOTATED_RECEIVER:
            edge = _edge_from_row(row)
            full = _row_col(row, "callee_full", "callee_full", edge)
            resolution = _row_col(row, "callee_resolution", "callee_resolution", edge)
            bound = annotated_binding_target(row, edge)
        yield (
            int(row["line"] or row["caller_line"] or 0),
            str(full or ""),
            str(resolution or ""),
            bound,
        )


def classify_sites(file_path: str, rows: Iterable[SiteInput]) -> list[dict[str, Any]]:
    """主表和目录共用一套判定，保留行号相同时调用边的顺序。"""
    normalized = file_path.replace("\\", "/")
    sites: list[dict[str, Any]] = []
    for line, callee_full, resolution, bound in rows:
        if resolution in _RESOLVED_CALLEE_RESOLUTIONS:
            continue
        reason = exclusion_reason(callee_full)
        site: dict[str, Any] = {
            "file": normalized,
            "line": line,
            "callee": callee_full,
            "mechanism": call_mechanism(callee_full),
            "classification": "excluded" if reason else "unresolved",
        }
        if reason:
            site["reason_code"] = reason
        if bound is not None:
            # RFC-0038：经注解绑定的边对其绑定目标已解析，对其余目标仍未解析。
            site["resolution"] = ANNOTATED_RECEIVER
            site["bound_to"] = {"file": bound[0], "line": bound[1]}
        sites.append(site)
    return sites


def _resolution_is_resolved(row: sqlite3.Row, edge: Edge | None = None) -> bool:
    """Whether an edge row's ``callee_resolution`` establishes its callee.

    The single reader behind every completeness count.  The marker is read
    through ``_row_col``, which falls back to the metadata JSON for rows written
    by a schema that kept it there; aggregating the column in SQL instead
    disagrees with that fallback on exactly those rows, which is how a caller
    list and its completeness could describe different edge sets.
    """
    edge = edge if edge is not None else _edge_from_row(row)
    resolution = str(
        _row_col(row, "callee_resolution", "callee_resolution", edge) or ""
    )
    return resolution in _RESOLVED_CALLEE_RESOLUTIONS


#: Receiver names whose attribute calls cannot reach a symbol the scanning file
#: declares.  `list.append`, `dict.get`, `set.add`, `super().__init__` — the
#: attribute belongs to a builtin type, not to anything the project defines.
_BUILTIN_RECEIVERS = frozenset(
    {
        "list",
        "dict",
        "set",
        "frozenset",
        "tuple",
        "str",
        "bytes",
        "bytearray",
        "int",
        "float",
        "bool",
        "complex",
        "object",
        "type",
        "super",
    }
)

#: ``<name>.<attribute>`` or ``<name>().<attribute>`` and nothing else.
#: Deliberately strict.  A looser "text before the first dot" reading would take
#: the receiver of ``getattr(importlib.import_module(m), cls).x`` to be
#: ``getattr(importlib`` and could excuse a genuine dispatch site, and
#: ``handlers["read"]`` has no receiver text at all.
_DOTTED_CALLEE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)(?:\(\))?\.([A-Za-z_][A-Za-z0-9_]*)$"
)


def exclusion_reason(callee_full: str) -> str | None:
    """Why this callee cannot name a file-local symbol, or ``None`` if it might.

    The single place the exclusion decision is made, so the sites that gate a
    file and the sites reported as excluded are complements of one derivation
    rather than two lists that can drift.

    ``builtin_receiver``：属性属于内建类型，项目里的声明不可能是它的目标。
    ``construction``：``new Type`` 构造的是类型，不是文件里某个方法的动态调用。
    其余形状（局部变量、``self.``/``cls.``、计算分发、反射）仍返回 ``None``，
    因为它们可能指向本文件声明的符号。
    """
    text = callee_full or ""
    if text.startswith("new "):
        return "construction"
    match = _DOTTED_CALLEE.match(text)
    if match is None:
        return None
    if match.group(1) in _BUILTIN_RECEIVERS:
        return "builtin_receiver"
    return None


def _can_target_local_symbol(callee_full: str) -> bool:
    """Whether an unresolved call with this callee could name a file-local symbol.

    Conservative by construction: only a dotted callee whose receiver is a
    builtin type name is ruled out.  Bare names, ``self.``/``cls.``, computed
    dispatch (``handlers["read"]``), ``getattr(...)``, and any receiver that is a
    local variable all stay counted, because each may name something the file
    declares.  Over-counting only holds a symbol at ``incomplete``; under-counting
    would certify absence over a real edge, the one direction RFC-0028 §1 forbids.
    """
    return exclusion_reason(callee_full) is None


#: Prefixes that mark a call site whose callee is computed by reflection rather
#: than named at the call.
_REFLECTION_PREFIXES = ("getattr(", "setattr(", "hasattr(", "globals(", "vars(")


def call_mechanism(callee_full: str) -> str:
    """Classify the syntactic shape that left a callee unresolved.

    The point is not taxonomy.  A caller told "3 unresolved calls sit in a file
    that declares X" still has to read the file to find them; a caller told the
    three sites, and that two of them are string-keyed dispatch, can act on the
    decision that actually matters — enumerate the keys, or read the site.  This
    is the evidence half of RFC-0028 §1.3: a count says how much is unknown, a
    mechanism says what kind of unknown it is.

    Order matters.  ``getattr(self, name)`` is reflection, not an own-class
    attribute, and ``HANDLERS[name]`` has no receiver text at all.
    """
    text = (callee_full or "").strip()
    if not text:
        return "expression"
    if "[" in text:
        return "string_keyed_dispatch"
    if text.startswith(_REFLECTION_PREFIXES):
        return "reflection"
    if text.startswith(("self.", "cls.")):
        return "own_class_attribute"
    if "(" in text:
        return "expression"
    if "." in text:
        return "module_or_object_attribute"
    return "bare_name"


def _matches_callee(row: sqlite3.Row, target: NodeRef, callee_name: str) -> bool:
    edge = _edge_from_row(row)
    names = {target.name, str(_row_col(row, "callee_full", "callee_full", edge) or "")}
    return callee_name in names


def _call_edge_entry(
    row: sqlite3.Row,
    edge: Edge,
    source: NodeRef,
    target: NodeRef,
    depth: int,
) -> dict[str, Any]:
    resolved_file = str(
        _row_col(row, "callee_resolved_file", "callee_resolved_file", edge) or ""
    )
    callee_full = str(_row_col(row, "callee_full", "callee_full", edge) or "")
    entry: dict[str, Any] = {
        "caller_name": source.name,
        "caller_file": source.file_path,
        "caller_line": source.line,
        "callee_name": target.name,
        "callee_full": callee_full,
        "callee_file": resolved_file or target.file_path,
        "callee_resolved_file": resolved_file,
        "callee_line": target.line or edge.line or 0,
        "depth": depth + 1,
    }
    if "callee_column" in edge.metadata:
        entry["callee_column"] = edge.metadata["callee_column"]
    if annotated_binding_target(row, edge) is not None:
        entry["receiver_binding"] = edge.metadata.get("receiver_binding")
    alias = import_alias_of(edge)
    if alias is not None:
        entry["import_alias"] = alias
    return entry
