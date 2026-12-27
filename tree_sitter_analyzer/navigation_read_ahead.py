"""大库按行号预读分散的数据页。查询结果始终来自原连接。"""

from __future__ import annotations

import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from itertools import pairwise
from typing import Any, Literal

from .cache.generation_routing import resolve_index_location
from .cache.index_file_facts import database_of
from .graph.read_interrupt import raise_if_interrupted

_LINUX = sys.platform == "linux"
_LIMIT = 8192
_WORKERS = 8
_Table = Literal["edges", "ast_imports"]
_MIN_FILE_PATHS = 8192
_FILE_SEGMENT_LIMIT = 262_144
_FILE_SOURCES = (
    "SELECT count(*) FROM (SELECT source_node_id FROM edges "
    "WHERE source_node_id >= ? AND source_node_id < ? LIMIT ?)"
)


def _touch_file_sources(uri: str, lower: str, upper: str) -> int:
    """在独立只读连接里遍历一段覆盖索引，不保留端点。"""
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as reader:
        args = (lower, upper, _FILE_SEGMENT_LIMIT)
        return int(reader.execute(_FILE_SOURCES, args).fetchone()[0])


def prefetch_file_sources(
    cache: Any, conn: sqlite3.Connection, paths: dict[int, str] | None
) -> None:
    """#2170：仅预读同一已发布大库的文件源端点，原连接仍要完整读取两端。"""
    if (
        not _LINUX
        or paths is None
        or len(paths) < _MIN_FILE_PATHS
        or getattr(cache, "_read_only", False) is not True
        or getattr(cache, "_default_locator", False) is not True
    ):
        return
    from .navigation_graph import MIN_INDEX_BYTES

    try:
        location = resolve_index_location(cache.project_root)
        if not location.published or location.path.stat().st_size < MIN_INDEX_BYTES:
            return
        # 原连接的中断必须传播，不能用把探测失败视为未命中的 database_of。
        main = conn.execute("PRAGMA database_list").fetchone()
        if main is None or main[2] != str(location.path):
            return
        plan = conn.execute(
            "EXPLAIN QUERY PLAN " + _FILE_SOURCES,
            ("file:", "file;", _FILE_SEGMENT_LIMIT),
        )
        if not any("SEARCH" in row[3] and "COVERING INDEX" in row[3] for row in plan):
            return
        # 按存储键字典序分四段。两端延伸至整个文件范围，兼顾旧版未压缩路径。
        keys = sorted(f"file:#{fid}" for fid in paths)
        cuts = [keys[len(keys) * i // 4] for i in (1, 2, 3)]
        uri = location.path.as_uri() + "?mode=ro&immutable=1"
        with ThreadPoolExecutor(max_workers=4) as pool:
            for lo, hi in pairwise(["file:", *cuts, "file;"]):
                pool.submit(_touch_file_sources, uri, lo, hi)
    except sqlite3.Error as exc:
        raise_if_interrupted(exc)
    except (OSError, ValueError, RuntimeError):
        return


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
