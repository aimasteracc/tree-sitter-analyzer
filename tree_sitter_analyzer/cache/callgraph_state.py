"""Persisted call-graph pipeline certification for AST cache readers."""

from __future__ import annotations

import logging
import sqlite3
import time

logger = logging.getLogger(__name__)

CALL_GRAPH_PIPELINE_VERSION = 2
_CALL_GRAPH_MARKER_DEADLINE_SECONDS = 5.0
_BUILT_MARKER_ID = 1
_EXPLICITLY_INCOMPLETE_ID = 2
_CREATE_DDL = (
    "CREATE TABLE IF NOT EXISTS ast_call_graph_state ("
    "id INTEGER PRIMARY KEY, "
    "built INTEGER NOT NULL, "
    "built_at REAL NOT NULL, "
    "pipeline_version INTEGER NOT NULL DEFAULT 0)"
)


def _ensure_state_schema(conn: sqlite3.Connection) -> None:
    """Create the writer schema and downgrade legacy markers to version zero."""
    conn.execute(_CREATE_DDL)
    columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(ast_call_graph_state)")
    }
    if "pipeline_version" not in columns:
        try:
            conn.execute(
                "ALTER TABLE ast_call_graph_state "
                "ADD COLUMN pipeline_version INTEGER NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError:
            # Another writer may have won the migration race.
            columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(ast_call_graph_state)")
            }
            if "pipeline_version" not in columns:
                raise


def mark_call_graph_built(conn: sqlite3.Connection) -> None:
    """Best-effort wrapper for authoritative pipeline certifiers."""
    try:
        mark_call_graph_built_strict(conn)
    except sqlite3.OperationalError:
        logger.debug("could not mark call-graph-built", exc_info=True)


#: #1684：写入方核验悬空解析的期限（秒）。读者的 5 秒期限下，两条遍历全部调用
#: 边的 NOT EXISTS 查询在负载高的机器上（本仓库 23 万条边）会被中断，返回值与
#: “确有悬空解析”无法区分：一致的图被报告为 ``CALL_GRAPH_DANGLING_RESOLUTION``，
#: 整份全量索引因此不发布并被反复重建。
_WRITER_CHECK_DEADLINE_SECONDS = 120.0

#: #1993：悬空解析核验的 SQL。旧写法逐行遍历 ``edges``，对每条调用边做一次相关子查询，
#: 成本随“调用边数”增长：本仓库 23 万条边尚可在期限内完成；3 万文件的 elasticsearch
#: （约 290 万条调用边）每次核验 22-27 秒，读者 5 秒期限必然超时，已建成、已认证的
#: 调用图因此被报告成“未建成”。新写法先取 DISTINCT 解析目标，再做反连接：探测次数从
#: “边数”降到“不同目标数”，并由 :data:`~tree_sitter_analyzer.cache.schema.LARGE_REPO_INDEXES`
#: 中的两个部分覆盖索引供数（3 万文件的 elasticsearch：0.04-0.07 秒）。
#:
#: ``+kind`` 让 ``kind`` 条件不可走索引：无统计信息时规划器把 ``kind = 'calls'`` 估成约
#: 10 行，总会改选低选择性的 ``idx_edges_kind``，覆盖索引因此落选（同 cache/write.py）。
#: 部分索引的 WHERE 是**单个**查询项，规划器只在单个 WHERE 项能蕴含整个索引 WHERE 时才
#: 选用它；``kind`` 作为索引尾列存放，残余过滤才能不回表。没有这两个索引的旧库（已发布
#: 的 generation、它的只读快照）退回全表扫描，耗时与旧写法相当（24-35 秒），不影响正确性。
#: imports 等其他边种的解析文件不在核验范围内，语义与旧写法逐项一致。
_DANGLING_RESOLVED_FILE_SQL = (
    "SELECT 1 FROM (SELECT DISTINCT callee_resolved_file AS file_path FROM edges "
    "WHERE +kind = 'calls' AND callee_resolved_file <> '') AS d "
    "WHERE NOT EXISTS (SELECT 1 FROM ast_index AS i "
    "WHERE i.file_path = d.file_path) LIMIT 1"
)
_DANGLING_SYMBOL_ROW_SQL = (
    "SELECT 1 FROM (SELECT DISTINCT callee_symbol_id AS id, "
    "callee_resolved_file AS file_path FROM edges "
    "WHERE +kind = 'calls' AND callee_symbol_id IS NOT NULL) AS d "
    "WHERE NOT EXISTS (SELECT 1 FROM ast_symbol_rows AS s "
    "WHERE s.id = d.id AND s.file_path = d.file_path) LIMIT 1"
)


def writer_marker_is_current(conn: sqlite3.Connection) -> bool:
    """写入方读取标记是否当前：使用写入方期限，避免负载下的超时被当作“未建成”。

    读者仍使用 5 秒期限；写入方据此决定是否重跑整条回填流水线、是否盖清单，
    一次误判就是一次完整重建（#1684）。
    """
    return call_graph_marker_is_current(
        conn, deadline=time.monotonic() + _WRITER_CHECK_DEADLINE_SECONDS
    )


def _require_consistent_edges(conn: sqlite3.Connection) -> None:
    """写入方核验：确有悬空解析与核验超时分别报告。"""
    deadline = time.monotonic() + _WRITER_CHECK_DEADLINE_SECONDS
    if call_graph_edges_are_consistent(conn, deadline=deadline):
        return
    if time.monotonic() > deadline:
        raise sqlite3.OperationalError("CALL_GRAPH_CHECK_DEADLINE")
    raise sqlite3.OperationalError("CALL_GRAPH_DANGLING_RESOLUTION")


def mark_call_graph_built_strict(conn: sqlite3.Connection) -> None:
    """Persist and verify the exact current pipeline marker transactionally.

    #1749：边的一致性只在取得写锁后核验一次。原先写锁前还有一次乐观核验，两次结论
    相同：不一致时写锁内的核验同样抛出同一错误并回滚到保存点，标记不会落库。
    """
    _ensure_state_schema(conn)
    savepoint = "call_graph_marker_certification"
    conn.execute(f"SAVEPOINT {savepoint}")
    try:
        # This write obtains SQLite's writer lock.  Checking the canonical graph
        # after it leaves no gap before marker publication, without discarding
        # an existing caller transaction.
        conn.execute(
            "INSERT INTO ast_call_graph_state (id, built, built_at, pipeline_version) "
            "VALUES (1, 1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "built = excluded.built, built_at = excluded.built_at, "
            "pipeline_version = excluded.pipeline_version",
            (time.time(), CALL_GRAPH_PIPELINE_VERSION),
        )
        conn.execute(
            "DELETE FROM ast_call_graph_state WHERE id = ?",
            (_EXPLICITLY_INCOMPLETE_ID,),
        )
        _require_consistent_edges(conn)
        if not exact_call_graph_marker(
            conn, deadline=time.monotonic() + _WRITER_CHECK_DEADLINE_SECONDS
        ):
            raise sqlite3.OperationalError("CALL_GRAPH_MARKER_VERIFY_FAILED")
    except Exception:
        conn.execute(f"ROLLBACK TO {savepoint}")
        conn.execute(f"RELEASE {savepoint}")
        raise
    conn.execute(f"RELEASE {savepoint}")
    conn.commit()


def clear_call_graph_built(conn: sqlite3.Connection) -> None:
    """Best-effort invalidation of pipeline certification."""
    try:
        clear_call_graph_built_strict(conn)
    except sqlite3.OperationalError:
        logger.debug("could not clear call-graph-built", exc_info=True)


def clear_call_graph_built_strict(conn: sqlite3.Connection) -> None:
    """Write an explicit incomplete marker at pipeline version zero."""
    _ensure_state_schema(conn)
    now = time.time()
    conn.execute(
        "INSERT INTO ast_call_graph_state (id, built, built_at, pipeline_version) "
        "VALUES (1, 0, ?, 0) "
        "ON CONFLICT(id) DO UPDATE SET built = excluded.built, "
        "built_at = excluded.built_at, pipeline_version = 0",
        (now,),
    )
    conn.execute(
        "INSERT INTO ast_call_graph_state (id, built, built_at, pipeline_version) "
        "VALUES (?, 0, ?, 0) "
        "ON CONFLICT(id) DO UPDATE SET built = excluded.built, "
        "built_at = excluded.built_at, pipeline_version = 0",
        (_EXPLICITLY_INCOMPLETE_ID, now),
    )
    conn.commit()


def exact_call_graph_marker(
    conn: sqlite3.Connection,
    *,
    deadline: float | None = None,
    install_progress_handler: bool = True,
) -> bool:
    """Check the exact marker with bounded SQL and scalar-only fetches."""
    expires_at = (
        time.monotonic() + _CALL_GRAPH_MARKER_DEADLINE_SECONDS
        if deadline is None
        else deadline
    )

    def expired() -> int:
        return int(time.monotonic() > expires_at)

    candidate = getattr(conn, "set_progress_handler", None)
    progress_handler = (
        candidate if install_progress_handler and callable(candidate) else None
    )
    if progress_handler is not None:
        progress_handler(expired, 1_000)
    try:
        count_row = conn.execute(
            "SELECT COUNT(*) FROM ast_call_graph_state WHERE id IN (1, 2)"
        ).fetchone()
        if (
            time.monotonic() > expires_at
            or count_row is None
            or len(count_row) != 1
            or type(count_row[0]) is not int
            or count_row[0] != 1
        ):
            return False
        marker_row = conn.execute(
            "SELECT 1 FROM ast_call_graph_state "
            "WHERE id = 1 AND typeof(id) = 'integer' "
            "AND built = 1 AND typeof(built) = 'integer' "
            f"AND pipeline_version = {CALL_GRAPH_PIPELINE_VERSION} "
            "AND typeof(pipeline_version) = 'integer' LIMIT 1"
        ).fetchone()
        return bool(
            time.monotonic() <= expires_at
            and marker_row is not None
            and len(marker_row) == 1
            and type(marker_row[0]) is int
            and marker_row[0] == 1
        )
    except (sqlite3.DatabaseError, AttributeError, TypeError, ValueError):
        return False
    finally:
        if progress_handler is not None:
            progress_handler(None, 0)


def call_graph_edges_are_consistent(
    conn: sqlite3.Connection,
    *,
    deadline: float | None = None,
    install_progress_handler: bool = True,
) -> bool:
    """Reject resolved call targets that no longer have canonical rows."""
    expires_at = (
        time.monotonic() + _CALL_GRAPH_MARKER_DEADLINE_SECONDS
        if deadline is None
        else deadline
    )

    def expired() -> int:
        return int(time.monotonic() > expires_at)

    candidate = getattr(conn, "set_progress_handler", None)
    progress_handler = (
        candidate if install_progress_handler and callable(candidate) else None
    )
    if progress_handler is not None:
        progress_handler(expired, 1_000)
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('edges', 'ast_index', 'ast_symbol_rows')"
            ).fetchall()
        }
        if "edges" not in tables:
            return True
        if "ast_index" in tables:
            missing_file = conn.execute(_DANGLING_RESOLVED_FILE_SQL).fetchone()
        else:
            missing_file = conn.execute(
                "SELECT 1 FROM edges WHERE kind = 'calls' "
                "AND callee_resolved_file <> '' LIMIT 1"
            ).fetchone()
        if missing_file is not None:
            return False
        if "ast_symbol_rows" in tables:
            missing_symbol = conn.execute(_DANGLING_SYMBOL_ROW_SQL).fetchone()
        else:
            missing_symbol = conn.execute(
                "SELECT 1 FROM edges WHERE kind = 'calls' "
                "AND callee_symbol_id IS NOT NULL LIMIT 1"
            ).fetchone()
        return bool(time.monotonic() <= expires_at and missing_symbol is None)
    except (sqlite3.DatabaseError, AttributeError, TypeError, ValueError):
        return False
    finally:
        if progress_handler is not None:
            progress_handler(None, 0)


def call_graph_marker_is_current(
    conn: sqlite3.Connection,
    *,
    deadline: float | None = None,
    install_progress_handler: bool = True,
) -> bool:
    """Require both the exact marker and non-dangling resolved call targets."""
    expires_at = (
        time.monotonic() + _CALL_GRAPH_MARKER_DEADLINE_SECONDS
        if deadline is None
        else deadline
    )
    return exact_call_graph_marker(
        conn,
        deadline=expires_at,
        install_progress_handler=install_progress_handler,
    ) and call_graph_edges_are_consistent(
        conn,
        deadline=expires_at,
        install_progress_handler=install_progress_handler,
    )


def call_graph_built(
    conn: sqlite3.Connection,
    *,
    deadline: float | None = None,
    install_progress_handler: bool = True,
) -> bool:
    """Compatibility name for the shared exact marker predicate."""
    return call_graph_marker_is_current(
        conn,
        deadline=deadline,
        install_progress_handler=install_progress_handler,
    )
