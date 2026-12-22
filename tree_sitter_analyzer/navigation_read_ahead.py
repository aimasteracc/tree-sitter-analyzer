"""大库按行号预读分散的数据页。查询结果始终来自原连接。"""

from __future__ import annotations

import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from typing import Any, Literal

from .cache.generation_routing import resolve_index_location
from .cache.index_file_facts import database_of
from .graph.read_interrupt import raise_if_interrupted

_LINUX = sys.platform == "linux"
_LIMIT = 8192
_WORKERS = 8
_Table = Literal["edges", "ast_imports"]


def _touch(uri: str, table: _Table, ids: list[int]) -> None:
    """仅触及主表页，不保留行。连接在工作线程内打开、关闭。"""
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as reader:
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            reader.execute(
                f"SELECT count(file_path) FROM {table} WHERE id IN ({marks})",  # nosec B608
                chunk,
            ).fetchone()


def _matching(conn: sqlite3.Connection, names: str | list[str]) -> list[int]:
    """强制只读覆盖索引。旧库缺少对应索引时放弃预读，避免扫描主表。"""
    cap = _LIMIT + 1
    if isinstance(names, str):
        ids: set[int] = set()
        for column in ("caller_name", "callee_name"):
            ids.update(
                row[0]
                for row in conn.execute(
                    f"SELECT id FROM edges INDEXED BY idx_edges_{column} "  # nosec B608
                    f"WHERE {column}=? AND kind='calls' LIMIT ?",
                    (names, cap),
                )
            )
        return sorted(ids)
    marks = ",".join("?" * len(names))
    return sorted(
        row[0]
        for row in conn.execute(
            "SELECT id FROM ast_imports INDEXED BY idx_imp_local "  # nosec B608
            f"WHERE local_name IN ({marks}) LIMIT ?",
            (*names, cap),
        )
    )


def submit(stack: ExitStack, cache: Any, names: str | list[str]) -> None:
    """单个方法查双向调用边，名称列表查导入。退出作用域时回收全部线程。"""
    if not _LINUX or getattr(cache, "_read_only", False) is not True:
        return
    from .navigation_graph import MIN_INDEX_BYTES

    try:
        location = resolve_index_location(cache.project_root)
        conn = cache.get_conn()
        if (
            not location.published
            or str(location.path) != database_of(conn)
            or location.path.stat().st_size < MIN_INDEX_BYTES
        ):
            return
        ids = _matching(conn, names)
        if not 128 <= len(ids) <= _LIMIT:
            return
        uri = location.path.as_uri() + "?mode=ro&immutable=1"
        table: _Table = "edges" if isinstance(names, str) else "ast_imports"
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=_WORKERS))
        step = -(-len(ids) // _WORKERS)
        # 不读取任务返回值。失败只会让随后的权威查询自行读盘。
        for offset in range(0, len(ids), step):
            pool.submit(_touch, uri, table, ids[offset : offset + step])
    except sqlite3.Error as exc:
        raise_if_interrupted(exc)
    except (OSError, ValueError, RuntimeError):
        return
