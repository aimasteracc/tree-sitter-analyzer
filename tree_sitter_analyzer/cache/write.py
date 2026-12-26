"""Pure ASTCache write helpers with explicit parameters."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from ..index_symbol_projection import (
    delete_fts_rows as _delete_fts_rows,
)
from ..index_symbol_projection import (
    upsert_symbol_projection_state,
)
from .backfill_scope import record_file_write
from .symbol_comments import delete_file_symbol_comments as _delete_symbol_comments

logger = logging.getLogger(__name__)
_COMMIT_MSG_CACHE: OrderedDict[tuple[str, str], tuple[float, str | None]] = (
    OrderedDict()
)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def _delete_file_rows_if_table_present(
    conn: sqlite3.Connection,
    table: str,
    rel_path: str,
) -> None:
    if _table_exists(conn, table):
        conn.execute(
            f"DELETE FROM {table} WHERE file_path = ?",  # nosec B608
            (rel_path,),
        )


#: 受某文件影响的调用边：解析到该文件，或调用名属于该文件声明的符号（#1562）。
#: `+kind` 让 kind 条件不可走索引：小表上规划器会改选低选择性的 idx_edges_kind
#: （CI 的 SQLite 实测如此），这里强制两支分别走 resolved / callee_name 索引。
#: 带解析结果的调用边：列上有解析，或 metadata 里留着解析器写入的键。
#: 未解析的边没有可撤销的东西；首次索引时同名边几乎全是这种行，逐行取回、
#: JSON 解码再跳过，让冷建随边数二次增长（#1993）。
CARRIES_RESOLUTION_SQL = (
    "(callee_resolution != 'unknown' OR callee_resolved_file != '' "
    "OR callee_symbol_id IS NOT NULL"
    " OR metadata LIKE '%\"callee_symbol_id\"%'"
    " OR metadata LIKE '%\"receiver_binding\"%'"
    " OR metadata LIKE '%\"java_static_method_line\"%'"
    " OR metadata LIKE '%\"import_alias\"%')"
)

INCOMING_RESOLUTION_ROWS_SQL = (
    "SELECT id, metadata, callee_resolution, callee_resolved_file, "
    "callee_symbol_id FROM edges "
    "WHERE +kind = 'calls' AND callee_resolved_file = ? "
    "UNION SELECT id, metadata, callee_resolution, callee_resolved_file, "
    "callee_symbol_id FROM edges "
    "WHERE +kind = 'calls' AND callee_name IN ("
    "SELECT name FROM ast_symbol_rows WHERE file_path = ?) "
    f"AND {CARRIES_RESOLUTION_SQL}"
)


#: 解析写入 metadata 的键（Synapse ``_update_params``）；新提取的边没有它们。
_RESOLUTION_METADATA_KEYS = (
    "callee_symbol_id",
    "receiver_binding",
    "import_alias",
    "java_static_method_line",
)


def reset_call_edge_rows(conn: sqlite3.Connection, rows: list[Any]) -> None:
    """把调用边恢复为新提取时的未解析形态（列与 metadata 都与全新重建相同）。

    #1696：解析写入的 ``receiver_binding`` / ``import_alias`` 也一并移除，否则重新
    解析为未知或别的目标时，旧来源会留在 metadata 里，与全新重建不同。

    已经是未解析形态的行不再写一遍：冷建时入边几乎都是这种行。
    """
    from ..graph.edge_metadata import compact_metadata

    for row in rows:
        stored = row["metadata"]
        metadata = json.loads(stored or "{}")
        # 与新提取的未解析边同形：解析键和列上已有的默认值都不进 JSON
        # （#1671 等价门；#1993 压缩）。读者以缺键与列默认值同义。
        for key in _RESOLUTION_METADATA_KEYS:
            metadata.pop(key, None)
        metadata.pop("callee_resolution", None)
        metadata.pop("callee_resolved_file", None)
        encoded = compact_metadata(metadata)
        if _already_reset(row, stored, encoded):
            continue
        conn.execute(
            "UPDATE edges SET callee_resolution = 'unknown', "
            "callee_resolved_file = '', callee_symbol_id = NULL, metadata = ? "
            "WHERE id = ?",
            (encoded, row["id"]),
        )


_RESET_COLUMNS = ("callee_resolution", "callee_resolved_file", "callee_symbol_id")


def _already_reset(row: Any, stored: Any, encoded: str) -> bool:
    """Whether ``row`` already holds exactly what the reset UPDATE would write."""
    keys = row.keys() if hasattr(row, "keys") else ()
    if not all(column in keys for column in _RESET_COLUMNS):
        return False
    return (
        stored == encoded
        and row["callee_resolution"] == "unknown"
        and row["callee_resolved_file"] == ""
        and row["callee_symbol_id"] is None
    )


def edge_table_has_rows(conn: sqlite3.Connection) -> bool:
    """``edges`` 里是否已有行。空表才是冷装入，增量刷新不能跳过逐文件删除。"""
    if not _table_exists(conn, "edges"):
        return False
    return conn.execute("SELECT 1 FROM edges LIMIT 1").fetchone() is not None


def any_resolved_call_edges(conn: sqlite3.Connection) -> bool:
    """是否存在带解析结果的调用边（#1993）。

    提交循环只写入未解析的边，解析在循环之后；循环开始时一条都没有，逐文件的
    入边重置就不可能命中任何行，调用方据此整轮跳过。
    """
    if not _table_exists(conn, "edges"):
        return False
    row = conn.execute(
        "SELECT 1 FROM edges WHERE +kind = 'calls' "
        f"AND {CARRIES_RESOLUTION_SQL} LIMIT 1"
    ).fetchone()
    return row is not None


def _reset_incoming_edge_resolutions(
    conn: sqlite3.Connection,
    rel_path: str,
    *,
    incoming: bool = True,
) -> None:
    """撤销指向旧代际或受该文件符号唯一性影响的调用解析。

    #1562：两个条件分成 UNION 两支，各走 ``idx_edges_resolved`` 与
    ``idx_edges_callee_name``。原先的 ``OR`` 让规划器退回 ``idx_edges_kind``，
    每个文件都扫描全部调用边，首次索引因此随边数二次增长（62,263 条边时
    每次查询 252 ms，UNION 为 0.55 ms，结果集逐行一致）。
    #1993：按名字的一支只取带解析结果的边（``CARRIES_RESOLUTION_SQL``），
    未解析的同名边对重置是空操作，不再取回 Python 逐行跳过。
    ``incoming=False``（提交循环开始时库里没有带解析的边）连查询也不做，
    改动文件仍照常登记给回填范围。
    """
    # 冷启动这一代还没有带解析的边，也没有指向本文件的旧继承边。此时二级索引
    # 被卸下，范围扫描会变成全表扫描，所以查询整段跳过（#1993）。改动文件仍要登记：
    # 回填范围据它判断，少登记一个文件就退回全量回填（CHANGED_FILE_NOT_RECORDED）。
    # 未武装时 record_file_write 是空操作，冷启动不付代价。
    if not incoming:
        record_file_write(conn, rel_path, (), ())
        return
    rows = conn.execute(INCOMING_RESOLUTION_ROWS_SQL, (rel_path, rel_path)).fetchall()
    from ..graph.path_ids import token_for

    prefixes = [f"{rel_path}:"]
    token = token_for(conn, rel_path)
    if token is not None and token != rel_path:
        prefixes.append(f"{token}:")
    # #1696：继承这些类的文件须在本轮回填中重新解析基类，删除前记下它们；被重置的
    # 边在重置前记下原解析，范围回填据解析面差异决定恢复还是重新解析。
    extends_edges: list[tuple[str, str, str]] = []
    ranges: list[tuple[str, str]] = []
    for prefix in prefixes:
        target_range = (prefix, prefix + "\U0010ffff")
        ranges.append(target_range)
        extends_edges.extend(
            (str(row[0]), str(row[1]), str(row[2]))
            for row in conn.execute(
                # #1993：``+kind`` 让规划器走 ``idx_edges_target_kind`` 的范围；
                # 否则它改选低选择性的 ``idx_edges_kind``，每个文件都扫描全部继承边。
                "SELECT file_path, source_node_id, target_node_id FROM edges "
                "WHERE +kind IN ('extends', 'implements') "
                "AND target_node_id >= ? AND target_node_id < ?",
                target_range,
            )
        )
    record_file_write(conn, rel_path, [row["id"] for row in rows], extends_edges)
    reset_call_edge_rows(conn, rows)
    for target_range in ranges:
        conn.execute(
            "DELETE FROM edges WHERE +kind IN ('extends', 'implements') "
            "AND target_node_id >= ? AND target_node_id < ?",
            target_range,
        )


def discard_file_rows(
    conn: sqlite3.Connection,
    rel_path: str,
    fts5_available: bool | None,
) -> bool:
    """Remove one file generation without committing the current transaction."""
    # Resolver contexts retain symbol-row IDs and project targets independently
    # of SQLite transactions.  Clear them before the first mutation so the
    # ensuing pipeline cannot resurrect a deleted/replaced generation.
    _clear_symbol_resolver_context()
    has_edges = _table_exists(conn, "edges")
    if has_edges:
        # 先撤销受影响的入边解析，再删除符号行：按名称匹配的分支读取本文件的
        # 符号名，删除之后再执行就什么也匹配不到（#1673 等价门在本仓库发现：
        # 清除 corpus 文件后，18 条 ``create`` 调用停留在错误的解析上）。
        _reset_incoming_edge_resolutions(conn, rel_path)
    if fts5_available:
        _delete_fts_rows(conn, rel_path)
    _delete_symbol_comments(conn, rel_path)
    _delete_file_rows_if_table_present(conn, "ast_symbol_rows", rel_path)
    _delete_file_rows_if_table_present(conn, "ast_symbol_projection_state", rel_path)
    for table in ("ast_imports", "ast_symbol_activation"):
        _delete_file_rows_if_table_present(conn, table, rel_path)
    if has_edges:
        from ..graph.edge_store import EdgeStore

        EdgeStore(conn, ensure_schema=False).replace_edges_for_file(rel_path, [])
    cursor = conn.execute(
        "DELETE FROM ast_index WHERE file_path = ?",
        (rel_path,),
    )
    return cursor.rowcount > 0


def invalidate_file_rows(
    conn: sqlite3.Connection,
    rel_path: str,
    fts5_available: bool | None,
) -> bool:
    """Remove one file's primary and derived cache rows."""
    changes_before = conn.total_changes
    try:
        removed = discard_file_rows(conn, rel_path, fts5_available)
        if conn.total_changes > changes_before:
            from .callgraph_state import clear_call_graph_built_strict

            clear_call_graph_built_strict(conn)
        else:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    return removed


def _clear_symbol_resolver_context() -> None:
    """Invalidate resolver snapshots containing replaced symbol-row IDs."""
    from ..synapse_resolver._context import clear_resolver_context_cache

    clear_resolver_context_cache()


def write_fts5_symbols(
    conn: sqlite3.Connection,
    rel_path: str,
    language: str,
    symbols: dict[str, Any],
    fts5_available: bool = True,
) -> list[dict[str, Any]]:
    """Replace ordinary symbol rows and, when available, their FTS projection."""
    _clear_symbol_resolver_context()
    if _table_exists(conn, "edges"):
        _reset_incoming_edge_resolutions(conn, rel_path)
    if fts5_available:
        _delete_fts_rows(conn, rel_path)
    _delete_symbol_comments(conn, rel_path)
    conn.execute("DELETE FROM ast_symbol_rows WHERE file_path = ?", (rel_path,))
    sym_list = symbols.get("symbols", [])
    if not sym_list:
        upsert_symbol_projection_state(conn, rel_path)
        return []
    sym_params = [
        (
            sym.get("name") or sym.get("text", ""),
            sym.get("kind", "unknown"),
            rel_path,
            language,
            sym.get("line", 0),
            sym.get("end_line", 0),
        )
        for sym in sym_list
    ]
    conn.executemany(
        "INSERT INTO ast_symbol_rows (name, kind, file_path, language, line, end_line) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        sym_params,
    )
    start_id = conn.execute(
        "SELECT id FROM ast_symbol_rows WHERE file_path = ? ORDER BY id ASC LIMIT 1",
        (rel_path,),
    ).fetchone()
    base_id = start_id[0] if start_id else 0
    fts_params = [
        (base_id + i, p[0], p[1], rel_path, language) for i, p in enumerate(sym_params)
    ]
    if fts5_available:
        conn.executemany(
            "INSERT INTO ast_symbols_fts (rowid, name, kind, file_path, language) "
            "VALUES (?, ?, ?, ?, ?)",
            fts_params,
        )
    upsert_symbol_projection_state(conn, rel_path)
    _reset_incoming_edge_resolutions(conn, rel_path)
    return [
        {"id": base_id + i, "line": p[4], "end_line": p[5]}
        for i, p in enumerate(sym_params)
    ]


def write_fts5_symbols_from_tuples(
    conn: sqlite3.Connection,
    rel_path: str,
    language: str,
    symbol_rows: list[tuple[str, str, int, int]],
    fts5_available: bool = True,
    *,
    invalidate_affected_resolutions: bool = True,
    skip_incoming: bool = False,
) -> list[dict[str, Any]]:
    """Insert ordinary worker symbol rows and optional FTS projection.

    ``skip_incoming``（#1993）：提交循环开始时库里没有带解析的边，入边查询不可能
    命中，跳过查询但保留改动登记。
    """
    _clear_symbol_resolver_context()
    if invalidate_affected_resolutions and _table_exists(conn, "edges"):
        _reset_incoming_edge_resolutions(conn, rel_path, incoming=not skip_incoming)
    if fts5_available:
        _delete_fts_rows(conn, rel_path)
    _delete_symbol_comments(conn, rel_path)
    conn.execute("DELETE FROM ast_symbol_rows WHERE file_path = ?", (rel_path,))
    if not symbol_rows:
        upsert_symbol_projection_state(conn, rel_path)
        return []
    inserted: list[dict[str, Any]] = []
    sym_params = [(n, k, rel_path, language, ln, el) for n, k, ln, el in symbol_rows]
    conn.executemany(
        "INSERT INTO ast_symbol_rows (name, kind, file_path, language, line, end_line) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        sym_params,
    )
    start_id = conn.execute(
        "SELECT id FROM ast_symbol_rows WHERE file_path = ? ORDER BY id ASC LIMIT 1",
        (rel_path,),
    ).fetchone()
    base_id = start_id[0] if start_id else 0
    fts_params = [
        (base_id + i, n, k, rel_path, language)
        for i, (n, k, _ln, _el) in enumerate(symbol_rows)
    ]
    if fts5_available:
        conn.executemany(
            "INSERT INTO ast_symbols_fts (rowid, name, kind, file_path, language) "
            "VALUES (?, ?, ?, ?, ?)",
            fts_params,
        )
    upsert_symbol_projection_state(conn, rel_path)
    if invalidate_affected_resolutions:
        _reset_incoming_edge_resolutions(conn, rel_path, incoming=not skip_incoming)
    for i, (_n, _k, ln, el) in enumerate(symbol_rows):
        inserted.append(
            {
                "id": base_id + i,
                "line": ln,
                "end_line": el,
            }
        )
    return inserted


def _parse_import_raw(raw: Any) -> tuple[str, int]:
    """Extract (text, line) from a raw import entry (str or dict)."""
    if isinstance(raw, dict):
        text = raw.get("text") or raw.get("statement") or ""
        line = int(raw.get("line", 0) or 0)
    else:
        text = str(raw)
        line = 0
    return text, line


def _insert_import_entry(
    conn: sqlite3.Connection,
    rel_path: str,
    language: str,
    entry: Any,
) -> bool:
    """Insert one parsed import entry into ast_imports.

    Returns True on success, False when a fatal OperationalError fires.
    """
    try:
        conn.execute(
            """INSERT INTO ast_imports
               (file_path, language, module_path, local_name,
                is_relative, is_star, alias_of, line)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                rel_path,
                language,
                entry.module_path,
                entry.local_name,
                1 if entry.is_relative else 0,
                1 if entry.is_star else 0,
                entry.alias_of,
                entry.line,
            ),
        )
        return True
    except sqlite3.OperationalError as exc:
        logger.debug("ast_imports write failed for %s: %s", rel_path, exc)
        return False


def _fetch_commit_msgs(shas: list[str], repo_root: str) -> dict[str, str]:
    """有界批量读取不可变 SHA 的消息，跨文件缓存；缺失值不伪造为空串。"""
    from ..git_readonly import run_git_readonly
    from ..source_oracle import SourceOracleError

    root = os.path.realpath(repo_root)
    requested = list(
        dict.fromkeys(s for s in shas if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", s))
    )
    now = time.monotonic()
    pending = [
        s
        for s in requested
        if (root, s) not in _COMMIT_MSG_CACHE or _COMMIT_MSG_CACHE[(root, s)][0] < now
    ]
    deadline = now + 5.0
    for offset in range(0, min(len(pending), 4096), 256):
        batch = pending[offset : offset + 256]
        found: dict[str, str] = {}
        try:
            raw = run_git_readonly(
                root,
                ["log", "--no-walk", "--stdin", "--format=%H%x00%s%x00"],
                deadline=deadline,
                limit=1024 * 1024,
                input_=("\n".join(batch) + "\n").encode("ascii"),
            )
            fields = raw.decode("utf-8", errors="replace").split("\0")
            for i in range(0, len(fields) - 1, 2):
                sha = fields[i].strip()
                if sha in batch:
                    found[sha] = fields[i + 1][:120]
        except (SourceOracleError, OSError) as exc:
            logger.warning("COMMIT_MESSAGE_MISSING: %s", exc)
        for sha in batch:
            message = found.get(sha)
            _COMMIT_MSG_CACHE[(root, sha)] = (
                float("inf") if message is not None else now + 60,
                message,
            )
            _COMMIT_MSG_CACHE.move_to_end((root, sha))
        while len(_COMMIT_MSG_CACHE) > 4096:
            _COMMIT_MSG_CACHE.popitem(last=False)
        if time.monotonic() >= deadline:
            break
    result: dict[str, str] = {}
    for sha in requested:
        cached = _COMMIT_MSG_CACHE.get((root, sha))
        if cached is not None and cached[1] is not None:
            result[sha] = cached[1]
    if len(result) != len(requested):
        logger.warning(
            "COMMIT_MESSAGE_MISSING: %d SHA(s)", len(requested) - len(result)
        )
    return result


def write_activation_for_file(
    conn: sqlite3.Connection,
    rel_path: str,
    inserted_symbol_rows: list[dict[str, Any]],
    project_root: str,
) -> None:
    """只写 pending/disabled 占位行，Git 与提交消息统一延迟到 flush。"""
    if not inserted_symbol_rows:
        try:
            conn.execute(
                "DELETE FROM ast_symbol_activation WHERE file_path = ?",
                (rel_path,),
            )
        except sqlite3.OperationalError:
            pass
        return
    try:
        from .. import git_activation
    except Exception as exc:  # pragma: no cover
        logger.debug("git_activation import failed: %s", exc)
        return
    # disabled 也保留显式占位，不能把缺行误当成完成计算。
    state = "disabled" if git_activation._activation_disabled() else "pending"  # noqa: SLF001
    try:
        conn.execute(
            "DELETE FROM ast_symbol_activation WHERE file_path = ?",
            (rel_path,),
        )
        for r in inserted_symbol_rows:
            conn.execute(
                """INSERT OR REPLACE INTO ast_symbol_activation (
                    symbol_id, file_path,
                    last_modified_commit, last_modified_at,
                    mod_count_30d, mod_count_90d, mod_count_all,
                    computed_at, git_state, activation_state, last_commit_msg
                ) VALUES (?, ?, NULL, NULL, 0, 0, 0, 0, NULL, ?, NULL)""",
                (int(r["id"]), rel_path, state),
            )
    except sqlite3.OperationalError as exc:
        logger.debug("activation write failed for %s: %s", rel_path, exc)


def _flush_pending_activations(
    conn: sqlite3.Connection,
    project_root: str,
    batch_size: int = 50,
) -> dict[str, int]:
    """有界刷新 pending：DB 故障回滚重试，消息缺失保留 pending，disabled 不动。

    Git 计算异常保留 canonical 的 computed/零值降级，但不伪造有效 git_state。
    提交消息通过共享 SHA 批次及负缓存读取；返回 flushed/errors 数量。
    """
    from .. import git_activation

    if git_activation._activation_disabled():
        # 暂停计算不等于完成；旧 pending 留给显式重新启用后的刷新。
        return {"flushed": 0, "errors": 0}

    try:
        pending_paths = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT file_path FROM ast_symbol_activation"
                " WHERE activation_state = 'pending'"
                " LIMIT ?",
                (batch_size,),
            ).fetchall()
        ]
    except sqlite3.DatabaseError:
        # 查询失败代表队列不可用，不等于没有工作；已初始化的 schema 必须包含该列。
        return {"flushed": 0, "errors": 1}

    flushed = 0
    errors = 0
    for rel_path in pending_paths:
        try:
            # 同一快照内读身份并发布，另一连接重索引时由 SQLite 拒绝旧快照写回。
            conn.execute("SAVEPOINT tsa_activation_flush")
            sym_rows = conn.execute(
                "SELECT s.id, s.line, s.end_line FROM ast_symbol_rows s "
                "JOIN ast_symbol_activation a ON a.symbol_id=s.id "
                "WHERE s.file_path=? AND a.activation_state='pending'",
                (rel_path,),
            ).fetchall()
            symbols = [{"id": r[0], "line": r[1], "end_line": r[2]} for r in sym_rows]
            try:
                activation_rows = git_activation.compute_symbol_activation(
                    os.path.join(project_root, rel_path),
                    symbols,
                    repo_root=project_root,
                )
            except Exception as exc:
                # 仅 Git 计算失败使用既有零值降级；数据库失败必须保留 pending。
                logger.debug(
                    "git activation computation failed for %s: %s", rel_path, exc
                )
                conn.execute(
                    "UPDATE ast_symbol_activation SET activation_state='computed', "
                    "last_modified_commit=NULL,last_modified_at=NULL,last_commit_msg=NULL, "
                    "mod_count_30d=0,mod_count_90d=0,mod_count_all=0,computed_at=0,git_state=NULL "
                    "WHERE file_path=? AND activation_state='pending'",
                    (rel_path,),
                )
                conn.commit()
                errors += 1
                continue
            shas = [
                r.last_modified_commit
                for r in activation_rows
                if r.last_modified_commit
            ]
            commit_msgs = _fetch_commit_msgs(shas, project_root)
            if any(sha not in commit_msgs for sha in shas):
                conn.execute("RELEASE SAVEPOINT tsa_activation_flush")
                errors += 1
                continue
            # 消息与统计共同写入；不能先宣称 computed 再补消息。
            for r in activation_rows:
                conn.execute(
                    """UPDATE ast_symbol_activation
                       SET last_modified_commit = ?,
                           last_modified_at = ?,
                           mod_count_30d = ?,
                           mod_count_90d = ?,
                           mod_count_all = ?,
                           computed_at = ?,
                            git_state = ?,
                            last_commit_msg = ?,
                            activation_state = 'computed'
                       WHERE file_path = ? AND symbol_id = ? AND activation_state='pending'""",
                    (
                        r.last_modified_commit,
                        r.last_modified_at,
                        int(r.mod_count_30d),
                        int(r.mod_count_90d),
                        int(r.mod_count_all),
                        int(r.computed_at),
                        r.git_state,
                        commit_msgs.get(r.last_modified_commit or ""),
                        rel_path,
                        int(r.symbol_id),
                    ),
                )
            # 没有 Git 记录的占位行仍按 canonical 语义完成，不改 disabled。
            conn.execute(
                """UPDATE ast_symbol_activation
                   SET activation_state = 'computed'
                   WHERE file_path = ? AND activation_state = 'pending'""",
                (rel_path,),
            )
            conn.commit()
            flushed += 1
        except sqlite3.DatabaseError as exc:
            logger.debug("_flush_pending_activations failed for %s: %s", rel_path, exc)
            conn.rollback()
            errors += 1
        except BaseException:
            conn.rollback()
            raise

    return {"flushed": flushed, "errors": errors}


def write_imports_for_file(
    conn: sqlite3.Connection,
    rel_path: str,
    language: str,
    imports: list[str] | list[dict[str, Any]],
) -> None:
    """Refresh ast_imports rows for rel_path."""
    try:
        from ..synapse_resolver import parse_imports
    except Exception as exc:  # pragma: no cover
        logger.debug("synapse_resolver import failed: %s", exc)
        return
    try:
        conn.execute("DELETE FROM ast_imports WHERE file_path = ?", (rel_path,))
    except sqlite3.OperationalError:
        return
    for raw in imports or []:
        text, line = _parse_import_raw(raw)
        if not text:
            continue
        for entry in parse_imports(text, language, rel_path, line):
            if not _insert_import_entry(conn, rel_path, language, entry):
                return


#: Languages whose import specifiers are importer-relative, so the resolved
#: file must be computed at index time rather than derived from the target.
_RELATIVE_SPECIFIER_LANGUAGES = ("typescript", "javascript")


def _import_specifier_resolver(
    conn: sqlite3.Connection, language: str
) -> Callable[[str, str], str]:
    """Return a ``(specifier, importer) -> resolved_file`` callable.

    Languages without importer-relative specifiers get a no-op resolver, so
    Python keeps matching through its module-name branch unchanged.
    """
    if language not in _RELATIVE_SPECIFIER_LANGUAGES:
        return lambda specifier, importer: ""
    try:
        from ..synapse_resolver._typescript_imports import (
            resolve_typescript_specifier,
        )

        indexed = {
            str(row[0]) for row in conn.execute("SELECT file_path FROM ast_index")
        }
    except Exception as exc:  # pragma: no cover - resolution is best-effort
        logger.debug("import specifier resolver unavailable: %s", exc)
        return lambda specifier, importer: ""

    def resolve(specifier: str, importer: str) -> str:
        return resolve_typescript_specifier(specifier, importer, indexed)

    return resolve


def write_graph_edges_for_file(
    conn: sqlite3.Connection,
    rel_path: str,
    language: str,
    symbols: dict[str, Any],
    imports: list[str] | list[dict[str, Any]],
    call_edges: list[dict[str, Any]],
    *,
    preserve_calls: bool = False,
    skip_deletes: bool = False,
) -> bool:
    """Refresh unified EdgeStore rows derived from one indexed file.

    ``preserve_calls=True`` rebuilds only the structural edges (EXTENDS /
    CONTAINS / IMPORTS) and leaves existing CALLS rows — with their second-pass
    resolution columns — untouched. Used by ``_refresh_graph_edges_from_cache``,
    which (post-B1.3) has no extracted call-edge source to rebuild calls from.
    """
    try:
        from ..graph.edge_store import (
            Edge,
            EdgeKind,
            EdgeStore,
            class_node,
            file_node,
            module_node,
            symbol_node,
        )
        from ..synapse_resolver import parse_imports
    except Exception as exc:  # pragma: no cover
        logger.debug("edge store import failed for %s: %s", rel_path, exc)
        return False

    symbol_items = symbols.get("symbols", [])
    class_nodes = {
        sym.get("name", ""): symbol_node(rel_path, sym.get("name", ""), sym.get("line"))
        for sym in symbol_items
        if sym.get("kind") == "class" and sym.get("name")
    }
    edges: list[Edge] = []

    for edge in call_edges:
        caller_name = edge.get("caller_name", "")
        source = (
            symbol_node(rel_path, caller_name, edge.get("caller_line"))
            if caller_name
            else file_node(rel_path)
        )
        callee_name = edge.get("callee_name", "")
        resolved_file = str(edge.get("callee_resolved_file") or "")
        target_file = resolved_file or rel_path
        target = symbol_node(target_file, callee_name, edge.get("callee_line"))
        edge_metadata: dict[str, Any] = {
            "language": language,
            "caller_name": caller_name,
            "caller_line": edge.get("caller_line", 0),
            "callee_name": callee_name,
            "callee_full": edge.get("callee_full", ""),
            "callee_resolution": edge.get("callee_resolution", "unknown"),
            "callee_resolved_file": resolved_file,
        }
        branch_ctx = edge.get("branch")
        if branch_ctx is not None:
            edge_metadata["branch"] = branch_ctx
        receiver_hint = edge.get("receiver_hint")
        if receiver_hint is not None:
            edge_metadata["receiver_hint"] = receiver_hint
        receiver_type = edge.get("receiver_type")
        if isinstance(receiver_type, str) and receiver_type:
            # #1969：Go 同文件接收者调用按这个类型绑定。
            edge_metadata["receiver_type"] = receiver_type
        factory = edge.get("receiver_factory")
        if isinstance(factory, str) and factory:
            # #2029：跨文件工厂名先落在边上，回填时再解析返回类型。
            edge_metadata["receiver_factory"] = factory
            edge_metadata["receiver_result_index"] = int(
                edge.get("receiver_result_index") or 0
            )
        constructed = edge.get("constructed_type")
        if isinstance(constructed, str) and constructed:
            # #2030：C# 构造调用的类型路径。
            edge_metadata["constructed_type"] = constructed
        argument_count = edge.get("argument_count")
        if "callee_column" in edge:
            edge_metadata["callee_column"] = edge["callee_column"]
        if isinstance(argument_count, int):
            edge_metadata["argument_count"] = argument_count
        kotlin_scope = edge.get("kotlin_scope")
        if kotlin_scope is not None:
            # #1926：Kotlin 裸调用可用的隐式接收者（构图按它决定是否按 this 绑定）。
            edge_metadata["kotlin_scope"] = kotlin_scope
        edges.append(
            Edge(
                source,
                target,
                EdgeKind.CALLS,
                edge.get("callee_line"),
                metadata=edge_metadata,
            )
        )

    # #2002：Java 类型引用不是调用边，与 CALLS 分开写入。
    from ..java_type_references import reference_edges

    edges.extend(reference_edges(rel_path, symbols))

    resolve_specifier = _import_specifier_resolver(conn, language)
    for raw in imports or []:
        text, line = _parse_import_raw(raw)
        if not text:
            continue
        for entry in parse_imports(text, language, rel_path, line):
            target = module_node(entry.module_path)
            edges.append(
                Edge(
                    file_node(rel_path),
                    target,
                    EdgeKind.IMPORTS,
                    line or entry.line,
                    metadata={
                        "language": language,
                        "local_name": entry.local_name,
                        "is_relative": entry.is_relative,
                        "is_star": entry.is_star,
                        "alias_of": entry.alias_of,
                        # Importer-relative specifiers cannot be derived from
                        # the target, so resolve here and let the query match
                        # on the language-neutral resolved-file column.
                        "callee_resolved_file": resolve_specifier(
                            entry.module_path, rel_path
                        ),
                    },
                )
            )

    for sym in symbol_items:
        if sym.get("kind") in ("function", "method") and sym.get("class"):
            cls_name = sym["class"]
            edges.append(
                Edge(
                    class_nodes.get(cls_name, class_node(cls_name)),
                    symbol_node(rel_path, sym.get("name", ""), sym.get("line")),
                    EdgeKind.CONTAINS,
                    sym.get("line"),
                    metadata={"language": language},
                )
            )
        # Java 枚举也可以实现接口，增量更新需要据此找到依赖接口字段的调用方。
        elif sym.get("parents") and (
            sym.get("kind") == "class"
            or (language == "java" and sym.get("kind") == "enum")
        ):
            source = class_nodes.get(
                sym.get("name", ""),
                symbol_node(rel_path, sym.get("name", ""), sym.get("line")),
            )
            for parent in sym.get("parents", []):
                base_parent = str(parent).rsplit(".", 1)[-1]
                parent_target = class_nodes.get(str(parent)) or class_nodes.get(
                    base_parent
                )
                edges.append(
                    Edge(
                        source,
                        parent_target or class_node(str(parent)),
                        EdgeKind.EXTENDS,
                        sym.get("line"),
                        metadata={"language": language, "parent": str(parent)},
                    )
                )

    try:
        if "comments" in symbols and _table_exists(conn, "ast_symbol_comments"):
            _delete_symbol_comments(conn, rel_path)
            owners = conn.execute(
                "SELECT id, line, end_line FROM ast_symbol_rows WHERE file_path=? "
                "AND kind IN ('function','method','class') ORDER BY end_line-line, line DESC, id",
                (rel_path,),
            ).fetchall()
            for comment in symbols["comments"]:
                matches = [s for s in owners if s[1] <= comment["line"] <= s[2]]
                if matches:
                    conn.execute(
                        "INSERT INTO ast_symbol_comments(symbol_id,line,text,kind) VALUES (?,?,?,?)",
                        (
                            matches[0][0],
                            comment["line"],
                            comment["text"],
                            comment["kind"],
                        ),
                    )
        EdgeStore(conn, ensure_schema=False).replace_edges_for_file(
            rel_path,
            edges,
            preserve_calls=preserve_calls,
            skip_deletes=skip_deletes,
        )
    except sqlite3.OperationalError as exc:
        logger.debug("edge store write failed for %s: %s", rel_path, exc)
        return False
    return True
