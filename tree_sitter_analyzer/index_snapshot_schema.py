"""Schema ownership and canonical fingerprints for index snapshots."""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import struct
import time
from typing import Any

from ._recorded_source_rows import finish_cursor
from .cache.schema_extensions import CURRENT_SCHEMA_VERSION, schema_update
from .index_snapshot_capability import strict_call_graph_marker
from .index_source_snapshot import (
    SOURCE_SCOPE_DESCRIPTOR_BYTE_BUDGET,
    SourceScopeDescriptor,
    canonical_source_scope_descriptor,
    capture_current_source_snapshot,
    inventory_fingerprint,
    make_source_scope_descriptor,
    recorded_source_rows,
)

# 读者要求的版本：最近一次改变查询可见内容的迁移（17）。schema 18 只增加写入修订
# 控制表（RFC-0032 slice 5），读者不依赖它，因此已发布的 v17 版本照常可读；
# 高于 CURRENT_SCHEMA_VERSION 的未来版本仍被拒绝。
SNAPSHOT_SCHEMA_VERSION = min(17, CURRENT_SCHEMA_VERSION)


def reader_schema_supported(versions: set[int]) -> bool:
    """只读查询能否使用该索引：已记录读者要求的版本，且没有未知的未来版本。

    与快照校验同一规则：v17 版本照常可读，不必等下一次写入迁移到 18
    （RFC-0032 #1664）。
    """
    return SNAPSHOT_SCHEMA_VERSION in versions and all(
        1 <= version <= CURRENT_SCHEMA_VERSION for version in versions
    )


SCHEMA_V13_INDEX_SNAPSHOT = """
CREATE TABLE IF NOT EXISTS ast_index_snapshot_manifest (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    canonical_root TEXT NOT NULL,
    source_fingerprint TEXT NOT NULL,
    index_fingerprint TEXT NOT NULL,
    file_count INTEGER NOT NULL,
    source_scope_descriptor TEXT NOT NULL,
    manifest_version INTEGER NOT NULL
);
"""
_CONTROL_TABLES = frozenset(
    {
        "ast_index_snapshot_manifest",
        "ast_cache_metadata",
        "ast_build_state",
        "ast_call_graph_state",
        "ast_resolve_state",
        "sqlite_sequence",
        # RFC-0032 slice 5：写入修订号随每次提交推进，是写入权威而非索引内容。
        "ast_writer_state",
        # RFC-0039：认证树的叶是派生数据，不进入认证根（读者总是独立重算）。
        "ast_certification_leaves",
        # RFC-0039 slice 2：距上次完整重算的增量盖章次数与时间（校验计划）。
        "ast_certification_state",
    }
)
_REQUIRED_COLUMNS = {
    "ast_index": frozenset(
        {
            "file_path",
            "content_hash",
            "language",
            "symbols_json",
            "imports_json",
            "structure_json",
            "certified_at",
        }
    ),
    "ast_imports": frozenset({"file_path", "language", "module_path", "local_name"}),
    "ast_symbol_activation": frozenset(
        {
            "symbol_id",
            "file_path",
            "last_modified_commit",
            "last_modified_at",
            "mod_count_30d",
            "mod_count_90d",
            "mod_count_all",
            "computed_at",
            "git_state",
            "activation_state",
            "last_commit_msg",
        }
    ),
    "ast_symbol_comments": frozenset({"id", "symbol_id", "line", "text", "kind"}),
    "lsp_resolution_cache": frozenset(
        {
            "symbol_id",
            "edge_id",
            "resolved_type",
            "resolved_file",
            "resolved_line",
            "lsp_server",
            "cached_at",
        }
    ),
    "ast_symbol_projection_state": frozenset(
        {"file_path", "content_hash", "symbol_count", "projection_digest"}
    ),
    "edges": frozenset(
        {
            "source_node_id",
            "target_node_id",
            "kind",
            "file_path",
            # Codex P2 (#1299): the snapshot dependency reader selects
            # callee_name; a current-version index missing it would degrade
            # to an empty dependency view and undercount risk. caller_name is
            # selected by nav.context's _callees_by_name, whose OperationalError
            # would escape the classified failure envelope (round-3). Every
            # column EdgeStore._edge_from_row indexes directly (line,
            # provenance, metadata) must also be present, or nav.context
            # would hit an IndexError outside the classified set (round-4).
            "callee_name",
            "caller_name",
            "line",
            "provenance",
            "metadata",
            # Codex P2 (#1299 round-12, C52): the certified symbol-reference
            # query binds call edges by callee_resolved_file.
            "callee_resolved_file",
        }
    ),
    "ast_index_snapshot_manifest": frozenset(
        {
            "canonical_root",
            "source_fingerprint",
            "index_fingerprint",
            "file_count",
            "source_scope_descriptor",
            "manifest_version",
        }
    ),
}
_FINGERPRINT_DEADLINE_SECONDS = 5.0
# 单次便携式扫描允许配置有限预算；超时不等同于源变化，也不能放行认证。
_FINGERPRINT_DEADLINE_ENV = "TSA_FINGERPRINT_DEADLINE_SECONDS"
# #1561：建库末尾的认证盖戳（索引指纹 + 源码捕获）共用一个绝对期限。
# 实测 2,401 文件 / 479,899 行：索引指纹 18.2 秒、源码双遍扫描 5-9 秒，
# 旧的 5 秒上限使约 700 文件以上的索引永远无法认证。120 秒覆盖行预算
# (_FINGERPRINT_ROW_BUDGET = 2M 行，按实测速率约 76 秒) 的最坏情况；
# 它限制的是写事务 (BEGIN IMMEDIATE) 的持锁时间，不是每次查询的延迟。
_STAMP_DEADLINE_SECONDS = 120.0


def _fingerprint_deadline_seconds(file_count: int | None = None) -> float:
    """读取（可配置的）认证盖戳墙钟上限，下限 1 秒防误配。

    #1992：未配置时，超出基础覆盖范围（``_FINGERPRINT_BUDGET_FLOOR_FILES``）的文件
    每千个追加 ``_STAMP_DEADLINE_SECONDS_PER_1000_EXTRA_FILES`` 秒。
    """
    # 测试会以 PortableOS 桩替换 os 模块强制走便携分支(无 environ);
    # 防御式读取,桩环境下回落默认值
    env = getattr(os, "environ", None)
    raw = env.get(_FINGERPRINT_DEADLINE_ENV, "") if env else ""
    if not raw:
        return _STAMP_DEADLINE_SECONDS + (
            _STAMP_DEADLINE_SECONDS_PER_1000_EXTRA_FILES
            * (_fingerprint_scale(file_count) / 1000)
        )
    try:
        value = float(raw)
    except ValueError:
        return _STAMP_DEADLINE_SECONDS
    if not math.isfinite(value):
        return _STAMP_DEADLINE_SECONDS
    return max(1.0, value)


_FINGERPRINT_ROW_BUDGET = 2_000_000
_FINGERPRINT_BYTE_BUDGET = 512 * 1024 * 1024
#: #1992：基础预算覆盖到这么多已索引文件；超出的部分按文件追加行数与字节。
#: elasticsearch 规模（29,907 个文件）实测约 227 行、130 KiB 每文件，这里留出约两倍余量。
_FINGERPRINT_BUDGET_FLOOR_FILES = 2_000
_FINGERPRINT_ROWS_PER_FILE = 512
_FINGERPRINT_BYTES_PER_FILE = 256 * 1024
_STAMP_DEADLINE_SECONDS_PER_1000_EXTRA_FILES = 25.0
_FINGERPRINT_CELL_BYTE_BUDGET = 4 * 1024 * 1024
_FINGERPRINT_ROW_BYTE_BUDGET = 16 * 1024 * 1024
_SCHEMA_CELL_BYTE_BUDGET = 1024 * 1024
_SCHEMA_TOTAL_BYTE_BUDGET = 4 * 1024 * 1024
_SCHEMA_TABLE_BUDGET = 4096
_SCHEMA_VALIDATION_ROW_BUDGET = 64
_SCHEMA_VALIDATION_COLUMN_BUDGET = 4096


_MANIFEST_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}\Z")
#: RFC-0039：manifest v3 的认证根。
_MANIFEST_CERTIFICATION_ROOT = re.compile(r"merkle:[0-9a-f]{64}\Z")
#: 读者接受的 manifest 版本：v2 记录扁平 ``index_fingerprint``，v3 记录认证根。
MANIFEST_VERSIONS = (2, 3)
_MANIFEST_TEXT_BYTE_BUDGET = 1024 * 1024


def validate_manifest_scalars(manifest: sqlite3.Row) -> None:
    """Reject SQLite coercions before comparisons or descriptor parsing."""
    root = manifest["canonical_root"]
    source = manifest["source_fingerprint"]
    index = manifest["index_fingerprint"]
    count = manifest["file_count"]
    descriptor = manifest["source_scope_descriptor"]
    version = manifest["manifest_version"]
    if (
        not isinstance(root, str)
        or not root
        or "\0" in root
        or len(root.encode("utf-8", "surrogatepass")) > _MANIFEST_TEXT_BYTE_BUDGET
        or not isinstance(source, str)
        or _MANIFEST_FINGERPRINT.fullmatch(source) is None
        or not isinstance(index, str)
        or not _index_commitment_matches_version(index, version)
        or not isinstance(count, int)
        or isinstance(count, bool)
        or not 0 <= count <= 2_000_000
        or not isinstance(descriptor, str)
        or not descriptor
        or len(descriptor) > SOURCE_SCOPE_DESCRIPTOR_BYTE_BUDGET
        or not descriptor.isascii()
        or not isinstance(version, int)
        or isinstance(version, bool)
        or version not in MANIFEST_VERSIONS
    ):
        raise ValueError("INDEX_MANIFEST_INVALID")


def _index_commitment_matches_version(index: str, version: object) -> bool:
    """v2 的值是 ``sha256:`` 扁平指纹，v3 的值是 ``merkle:`` 认证根（RFC-0039）。"""
    pattern = _MANIFEST_CERTIFICATION_ROOT if version == 3 else _MANIFEST_FINGERPRINT
    return pattern.fullmatch(index) is not None


def index_commitment(
    conn: sqlite3.Connection, root: str, version: int, *, deadline: float
) -> str:
    """按 manifest 版本完整重算索引承诺：v3 为认证根，否则为扁平 ``index_fingerprint``。"""
    if version == 3:
        from .index_certification_tree import certification_root

        return certification_root(conn, root, deadline=deadline)
    return index_fingerprint(conn, root, deadline=deadline)


def apply_snapshot_migration(conn: sqlite3.Connection, record_fn: Any) -> None:
    """安装 v13 manifest 表；历史迁移编号不随读取器上限变化。"""
    with schema_update(conn):
        conn.execute(SCHEMA_V13_INDEX_SNAPSHOT)
        record_fn(conn, 13, "Authoritative index snapshot manifest")


def stamp_full_index_manifest(
    conn: sqlite3.Connection,
    project_root: str,
    source_scope: SourceScopeDescriptor | None = None,
    *,
    candidate_rows: frozenset[tuple[str, str, str]] | None = None,
) -> None:
    """Certify one source/index epoch while excluding every SQLite writer.

    #1737：``candidate_rows`` 只由会在发布租约内复核源码的版本路由给出（RFC-0032：
    发布前重新扫描并比较每个文件的内容摘要，不一致即拒绝发布）。此时盖章把记录的行
    与捕获时绑定的候选行比较，不再另做一次完整的源码扫描与重哈希；之后源码的任何
    变化都由发布复核拒绝，读者仍按 RFC-0030 对当前源码独立复核。其他路由照常现场捕获。
    """
    # Finish all preceding indexing work before the certification transaction.
    conn.commit()
    transaction_started = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        transaction_started = True
        if not strict_call_graph_marker(conn):
            raise sqlite3.OperationalError("CALL_GRAPH_INCOMPLETE")
        root = os.path.realpath(os.path.abspath(project_root))
        scope = source_scope or make_source_scope_descriptor()
        scope_json = canonical_source_scope_descriptor(scope)
        stamp_deadline = time.monotonic() + _fingerprint_deadline_seconds(
            indexed_file_count(conn)
        )
        # #1561、#1993：在同一写事务中只读一次清单。指纹与集合比较使用相同的
        # 记录，写端共用绝对期限，独立读请求仍受自己的短期限约束。
        try:
            recorded = recorded_source_rows(conn, deadline=stamp_deadline)
            source = inventory_fingerprint(recorded, deadline=stamp_deadline)
        except TimeoutError as exc:
            raise RuntimeError("INDEX_FINGERPRINT_DEADLINE") from exc
        # RFC-0039：manifest v3 记录按文件分组的 Merkle 认证根，叶存入控制表，
        # 供之后的刷新只重算被改动的组。
        from .index_certification_tree import MANIFEST_VERSION, store_leaves

        index, tree = stamp_commitment(conn, root, deadline=stamp_deadline)
        if candidate_rows is not None:
            if candidate_rows != recorded:
                raise sqlite3.OperationalError(
                    "SOURCE_CHANGED:state=candidate:reason=CANDIDATE_ROWS_DIFFER:"
                    f"rows_current={len(candidate_rows)}:rows_recorded={len(recorded)}"
                )
        elif os.name == "posix" and os.path.exists("/dev/fd"):
            current = capture_current_source_snapshot(
                root, scope, deadline=stamp_deadline
            )
        else:
            from .portable_source_snapshot import capture_portable_source_snapshot

            current = capture_portable_source_snapshot(
                root, scope, deadline=stamp_deadline
            )
        if candidate_rows is None and (
            current.state != "exact" or current.rows != recorded
        ):
            # 携带具体原因(#1364 诊断):区分超时/不安全/行不一致三种死法
            raise sqlite3.OperationalError(
                f"SOURCE_CHANGED:state={current.state}:"
                f"reason={getattr(current, 'reason', None)}:"
                f"rows_current={len(current.rows) if current.rows else 0}:"
                f"rows_recorded={len(recorded)}"
            )
        store_leaves(conn, tree)
        conn.execute("DELETE FROM ast_index_snapshot_manifest")
        conn.execute(
            "INSERT INTO ast_index_snapshot_manifest "
            "(singleton, canonical_root, source_fingerprint, index_fingerprint, "
            "file_count, source_scope_descriptor, manifest_version) "
            "VALUES (1, ?, ?, ?, ?, ?, ?)",
            (root, source, index, len(recorded), scope_json, MANIFEST_VERSION),
        )
        conn.commit()
    except BaseException:
        # A failed certifier does not own any published manifest epoch. Roll the
        # transaction back so a prior valid (or observably stale) epoch remains;
        # status fingerprints determine staleness without destructive cleanup.
        if transaction_started and conn.in_transaction:
            conn.rollback()
        raise


def stamp_commitment(
    conn: sqlite3.Connection, root: str, *, deadline: float
) -> tuple[str, Any]:
    """盖章用的认证根与认证树（RFC-0039）；测试可替换这个接缝。

    slice 2：刷新已武装时只重算本连接写过的组，否则完整重算（见
    ``cache.certification_tracking``）。
    """
    from .cache.certification_tracking import commitment

    return commitment(
        conn, root, deadline=deadline, file_count=indexed_file_count(conn)
    )


def validate_snapshot_schema(
    conn: sqlite3.Connection, *, deadline: float | None = None
) -> None:
    """Validate the reader schema without unbounded SQLite work or rows."""
    deadline = (
        time.monotonic() + _FINGERPRINT_DEADLINE_SECONDS
        if deadline is None
        else deadline
    )
    found_current = False
    schema_bytes = 0

    def expired() -> int:
        return int(time.monotonic() > deadline)

    conn.set_progress_handler(expired, 1_000)
    cursor: Any = None
    try:
        cursor = conn.execute(
            "SELECT typeof(version), length(CAST(version AS BLOB)), "
            "CASE WHEN typeof(version) = 'integer' "
            "AND version BETWEEN 1 AND ? THEN 1 ELSE 0 END, "
            "CASE WHEN typeof(version) = 'integer' "
            "AND version = ? THEN 1 ELSE 0 END "
            "FROM ast_schema_version LIMIT ?",
            (
                CURRENT_SCHEMA_VERSION,
                SNAPSHOT_SCHEMA_VERSION,
                _SCHEMA_VALIDATION_ROW_BUDGET + 1,
            ),
        )
        version_rows = 0
        while True:
            _check_deadline(deadline)
            row = cursor.fetchone()
            if row is None:
                break
            version_rows += 1
            if version_rows > _SCHEMA_VALIDATION_ROW_BUDGET:
                raise ValueError("INCOMPATIBLE_SCHEMA")
            if (
                len(row) != 4
                or row[0] != "integer"
                or type(row[1]) is not int
                or not 0 <= row[1] <= 32
                or type(row[2]) is not int
                or row[2] != 1
                or type(row[3]) is not int
                or row[3] not in (0, 1)
            ):
                raise ValueError("INCOMPATIBLE_SCHEMA")
            if row[3] == 1:
                found_current = True
        if not found_current:
            raise ValueError("INCOMPATIBLE_SCHEMA")

        table_count_row = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table'"
        ).fetchone()
        _check_deadline(deadline)
        if table_count_row is None or int(table_count_row[0]) > _SCHEMA_TABLE_BUDGET:
            raise ValueError("INCOMPATIBLE_SCHEMA")
        for table, required in _REQUIRED_COLUMNS.items():
            _check_deadline(deadline)
            present = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (table,),
            ).fetchone()
            if present is None:
                raise ValueError("INCOMPATIBLE_SCHEMA")
            columns: set[str] = set()
            column_rows = 0
            cursor = conn.execute(
                "SELECT typeof(name), length(CAST(name AS BLOB)), "
                "CASE WHEN typeof(name) = 'text' "
                "AND length(CAST(name AS BLOB)) <= ? THEN name END "
                "FROM pragma_table_info(?) LIMIT ?",
                (
                    _SCHEMA_CELL_BYTE_BUDGET,
                    table,
                    _SCHEMA_VALIDATION_COLUMN_BUDGET + 1,
                ),
            )
            while True:
                _check_deadline(deadline)
                row = cursor.fetchone()
                if row is None:
                    break
                column_rows += 1
                if column_rows > _SCHEMA_VALIDATION_COLUMN_BUDGET:
                    raise ValueError("INCOMPATIBLE_SCHEMA")
                if (
                    len(row) != 3
                    or row[0] != "text"
                    or type(row[1]) is not int
                    or not 0 <= row[1] <= _SCHEMA_CELL_BYTE_BUDGET
                    or not isinstance(row[2], str)
                ):
                    raise ValueError("INCOMPATIBLE_SCHEMA")
                name_bytes = row[1]
                schema_bytes += name_bytes
                if schema_bytes > _SCHEMA_TOTAL_BYTE_BUDGET:
                    raise ValueError("INCOMPATIBLE_SCHEMA")
                columns.add(row[2])
            if not required.issubset(columns):
                raise ValueError("INCOMPATIBLE_SCHEMA")
    except sqlite3.OperationalError as exc:
        if time.monotonic() > deadline or "interrupt" in str(exc).lower():
            raise RuntimeError("INDEX_FINGERPRINT_DEADLINE") from exc
        raise
    finally:
        # #1831：期限或校验在两行之间中断时结束未读完的语句，不让保留异常的
        # traceback 借游标继续持有读事务（连接关闭后成为僵尸，私有版本无法封存）。
        finish_cursor(cursor)
        conn.set_progress_handler(None, 0)


def source_fingerprint(conn: sqlite3.Connection, _root: str) -> str:
    """Hash recorded inventory with the shared bounded, deadline-aware order."""
    deadline = time.monotonic() + _FINGERPRINT_DEADLINE_SECONDS
    try:
        rows = recorded_source_rows(conn, deadline=deadline)
        return inventory_fingerprint(rows, deadline=deadline)
    except TimeoutError as exc:
        raise RuntimeError("INDEX_FINGERPRINT_DEADLINE") from exc


def index_fingerprint(
    conn: sqlite3.Connection, root: str, *, deadline: float | None = None
) -> str:
    """Hash every query-visible SQLite table schema and typed row."""
    deadline = (
        time.monotonic() + _FINGERPRINT_DEADLINE_SECONDS
        if deadline is None
        else deadline
    )
    digest = hashlib.sha256(b"tsa-index-sqlite-v2\0")
    _frame(digest, b"root", root.encode("utf-8", "surrogatepass"))
    _preflight_schema_inventory(conn, deadline)
    # #1992：预算随已索引文件数扩展；没有 ast_index 表时沿用基础预算。
    row_budget, byte_budget = fingerprint_budgets(indexed_file_count(conn))
    inventory = [
        (str(row[0]), str(row[1] or ""))
        for row in _deadline_ordered_rows(
            conn,
            "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name",
            deadline,
        )
        if str(row[0]) not in _CONTROL_TABLES
    ]
    # Inventory every table with table_xinfo before any row expression runs.
    # Generated columns can allocate arbitrarily large values even in a tiny DB;
    # hidden virtual-table columns, unlike generated columns, are omitted by
    # SELECT * and therefore are intentionally outside the query-visible scope.
    table_columns = {
        table: _query_visible_columns(conn, table, deadline) for table, _ in inventory
    }
    rows_seen = bytes_seen = 0
    for table, schema in inventory:
        _check_deadline(deadline)
        _frame(digest, b"table", table.encode("utf-8", "surrogatepass"))
        _frame(digest, b"schema", schema.encode("utf-8", "surrogatepass"))
        columns = table_columns[table]
        _frame(digest, b"columns", _typed(columns))
        quoted_columns = tuple(_quote_identifier(column) for column in columns)
        preflight_rows, preflight_bytes = _preflight_table_rows(
            conn, table, quoted_columns, deadline, (row_budget, byte_budget)
        )
        if (
            rows_seen + preflight_rows > row_budget
            or bytes_seen + preflight_bytes > byte_budget
        ):
            raise RuntimeError("INDEX_FINGERPRINT_BUDGET")
        order_by = ", ".join(f"{column} COLLATE BINARY" for column in quoted_columns)
        selected = ", ".join(quoted_columns)
        query = f"SELECT {selected} FROM {_quote_identifier(table)} ORDER BY {order_by}"
        for row in _deadline_ordered_rows(conn, query, deadline):
            _check_deadline(deadline)
            encoded = _typed(tuple(row))
            rows_seen += 1
            bytes_seen += len(encoded)
            if rows_seen > row_budget or bytes_seen > byte_budget:
                raise RuntimeError("INDEX_FINGERPRINT_BUDGET")
            _frame(digest, b"row", encoded)
            _check_deadline(deadline)
    return "sha256:" + digest.hexdigest()


def _query_visible_columns(
    conn: sqlite3.Connection, table: str, deadline: float
) -> tuple[str, ...]:
    """Return SELECT-visible columns and reject generated expressions."""
    columns: list[str] = []
    # #1831：中断时同样立即结束语句（见 validate_snapshot_schema）。
    cursor = conn.execute(f"PRAGMA table_xinfo({_quote_identifier(table)})")
    try:
        while True:
            _check_deadline(deadline)
            row = cursor.fetchone()
            if row is None:
                break
            if len(row) < 7 or not isinstance(row[1], str):
                raise RuntimeError("INDEX_FINGERPRINT_UNSUPPORTED_SCHEMA")
            hidden = row[6]
            if hidden in (2, 3):
                raise RuntimeError("INDEX_FINGERPRINT_UNSUPPORTED_SCHEMA")
            if hidden == 0:
                columns.append(row[1])
            elif hidden != 1:
                raise RuntimeError("INDEX_FINGERPRINT_UNSUPPORTED_SCHEMA")
    finally:
        finish_cursor(cursor)
    if not columns:
        raise RuntimeError("INDEX_FINGERPRINT_UNSUPPORTED_SCHEMA")
    return tuple(columns)


def _preflight_schema_inventory(conn: sqlite3.Connection, deadline: float) -> None:
    """Bound schema text inside SQLite before Python decodes sqlite_master."""
    query = (
        "SELECT length(CAST(name AS BLOB)), length(CAST(sql AS BLOB)) "
        "FROM sqlite_master WHERE type='table'"
    )
    tables = total = 0
    for row in _deadline_ordered_rows(conn, query, deadline):
        _check_deadline(deadline)
        lengths = tuple(0 if value is None else int(value) for value in row)
        if any(length > _SCHEMA_CELL_BYTE_BUDGET for length in lengths):
            raise RuntimeError("INDEX_FINGERPRINT_SCHEMA_CELL_BUDGET")
        tables += 1
        total += sum(lengths)
        if tables > _SCHEMA_TABLE_BUDGET or total > _SCHEMA_TOTAL_BYTE_BUDGET:
            raise RuntimeError("INDEX_FINGERPRINT_SCHEMA_BUDGET")


def _fingerprint_scale(file_count: int | None) -> int:
    """超出基础覆盖范围的文件数；未知或未超出时为 0。"""
    if not file_count or file_count <= _FINGERPRINT_BUDGET_FLOOR_FILES:
        return 0
    return int(file_count) - _FINGERPRINT_BUDGET_FLOOR_FILES


def fingerprint_budgets(file_count: int | None = None) -> tuple[int, int]:
    """认证指纹的行数与字节预算（#1992）。

    基础预算覆盖到 ``_FINGERPRINT_BUDGET_FLOOR_FILES`` 个文件，之内与原常量完全相同；
    之外每个文件追加 ``_FINGERPRINT_ROWS_PER_FILE`` 行、``_FINGERPRINT_BYTES_PER_FILE``
    字节。单元格与单行上限不随规模变化。
    """
    extra = _fingerprint_scale(file_count)
    return (
        _FINGERPRINT_ROW_BUDGET + extra * _FINGERPRINT_ROWS_PER_FILE,
        _FINGERPRINT_BYTE_BUDGET + extra * _FINGERPRINT_BYTES_PER_FILE,
    )


def indexed_file_count(conn: sqlite3.Connection) -> int | None:
    """已索引的文件数（``ast_index`` 行数）；表不存在或连接读不了时为 None。"""
    try:
        row = conn.execute("SELECT count(*) FROM ast_index").fetchone()
    except (AttributeError, sqlite3.Error):
        return None
    return int(row[0]) if row and isinstance(row[0], int) else None


def _preflight_table_rows(
    conn: sqlite3.Connection,
    table: str,
    quoted_columns: tuple[str, ...],
    deadline: float,
    budgets: tuple[int, int] | None = None,
) -> tuple[int, int]:
    """Bound SQLite values before Python materializes or typed-encodes them."""
    row_budget, byte_budget = budgets or fingerprint_budgets()
    lengths = ", ".join(f"length(CAST({column} AS BLOB))" for column in quoted_columns)
    query = f"SELECT {lengths} FROM {_quote_identifier(table)}"
    rows_seen = bytes_seen = 0
    for row in _deadline_ordered_rows(conn, query, deadline):
        _check_deadline(deadline)
        cell_lengths = tuple(0 if value is None else int(value) for value in row)
        if any(length > _FINGERPRINT_CELL_BYTE_BUDGET for length in cell_lengths):
            raise RuntimeError("INDEX_FINGERPRINT_CELL_BUDGET")
        row_bytes = sum(cell_lengths)
        if row_bytes > _FINGERPRINT_ROW_BYTE_BUDGET:
            raise RuntimeError("INDEX_FINGERPRINT_ROW_BUDGET")
        rows_seen += 1
        bytes_seen += row_bytes
        if rows_seen > row_budget or bytes_seen > byte_budget:
            raise RuntimeError("INDEX_FINGERPRINT_BUDGET")
    return rows_seen, bytes_seen


def _deadline_ordered_rows(
    conn: sqlite3.Connection, query: str, deadline: float
) -> Any:
    """Stream an ORDER BY while interrupting SQLite's internal sorter."""

    def expired() -> int:
        return int(time.monotonic() > deadline)

    conn.set_progress_handler(expired, 1_000)
    try:
        yield from conn.execute(query)
    except sqlite3.OperationalError as exc:
        if time.monotonic() > deadline or "interrupt" in str(exc).lower():
            raise RuntimeError("INDEX_FINGERPRINT_DEADLINE") from exc
        raise
    except sqlite3.DataError as exc:
        raise RuntimeError("INDEX_FINGERPRINT_INVALID") from exc
    finally:
        conn.set_progress_handler(None, 0)


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


#: ``_typed`` encoding of ``None``: tag ``n`` and a zero length.
_NULL_CELL = b"n" + bytes(8)


def _typed(values: tuple[Any, ...]) -> bytes:
    """Tagged, length-prefixed encoding of each value (hashed into fingerprints).

    The certification tree encodes every row of every rooted table with this, so
    the common exact types (``str``, ``int``, ``None``) take a fast path; every
    other value goes through ``_typed_cell``. Both produce the same bytes.
    """
    parts: list[bytes] = []
    append = parts.append
    for value in values:
        kind = type(value)
        if kind is str:
            raw = value.encode("utf-8", "surrogatepass")
            append(b"t" + len(raw).to_bytes(8, "big"))
            append(raw)
        elif kind is int:
            raw = str(value).encode("ascii")
            append(b"i" + len(raw).to_bytes(8, "big"))
            append(raw)
        elif value is None:
            append(_NULL_CELL)
        else:
            append(_typed_cell(value))
    return b"".join(parts)


def _typed_cell(value: Any) -> bytes:
    """``_typed`` encoding of one value of any type (the reference rules)."""
    if value is None:
        tag, raw = b"n", b""
    elif isinstance(value, bytes):
        tag, raw = b"b", value
    elif isinstance(value, int):
        tag, raw = b"i", str(value).encode("ascii")
    elif isinstance(value, float):
        tag, raw = b"f", struct.pack(">d", value)
    else:
        tag, raw = b"t", str(value).encode("utf-8", "surrogatepass")
    return tag + len(raw).to_bytes(8, "big") + raw


def _frame(digest: Any, label: bytes, raw: bytes) -> None:
    digest.update(len(label).to_bytes(4, "big"))
    digest.update(label)
    digest.update(len(raw).to_bytes(8, "big"))
    digest.update(raw)


def _check_deadline(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise RuntimeError("INDEX_FINGERPRINT_DEADLINE")
