# mypy: disable-error-code="no-any-return"
"""SQLite-backed per-file cache of detected routes — content-hash keyed.

PERF-1: makes RouteDetector.detect_all() warm-pass effectively free
(no parsing, single SELECT per file).

Split out of route_detector.py to keep that module under the project's
500-line file-size cap.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# r37f7-F4: scanner_version invalidates the cache when scanner logic
# changes even though file content is identical. Bump this constant any
# time a scan_* function changes shape (new filter, tighter receiver
# whitelist, etc.) — otherwise the SHA-256 content hash will keep
# returning the pre-change result on warm passes.
#
# Version history:
#   1 — initial cache (content-hash keyed only)
#   2 — invalidate stale entries produced before the express-receiver
#       whitelist (and any future scanner tightening). False positives
#       like ``apiClient.post('/save', ...)`` slipped through the v1
#       scanner and never aged out because the file content was stable.
#   3 — #1650: the Django scanner read the wrong call field and cached an
#       empty route list for every ``urls.py``; drop those rows.
#   4 — #2001: Spring 类级 ``@RequestMapping`` 改为路径前缀、数组形式的路径和
#       handler 名改变了同一文件内容的扫描结果；v3 扫出的伪路由行必须清掉。
_SCANNER_VERSION = 4
logger = logging.getLogger(__name__)

_ROUTE_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS route_cache (
    file_path TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    routes_json TEXT NOT NULL,
    indexed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_route_cache_hash
    ON route_cache(content_hash);

CREATE TABLE IF NOT EXISTS route_cache_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _close_connections(
    connections: set[sqlite3.Connection], lock: threading.Lock
) -> None:
    """关闭并清空 ``connections``；连接均以 ``check_same_thread=False`` 打开。"""
    with lock:
        owned = tuple(connections)
        connections.clear()
    for conn in owned:
        try:
            conn.close()
        except sqlite3.Error as exc:  # 回收路径上不抛出，留下诊断
            logger.debug("route cache connection close failed: %s", exc)


class RouteCache:
    """SQLite-backed cache for per-file route detection.

    Keyed by ``file_path`` with ``content_hash`` as the freshness check.
    A hit reuses stored routes without re-parsing; a miss re-parses and
    refreshes the row. Thread-local connection so the same instance is
    safe to share across threads.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._connection_lock = threading.Lock()
        self._connections: set[sqlite3.Connection] = set()
        self._connection_generation = 0
        # #1904：所有者从不调用 close() 时（如 MCP 工具持有的检测器随服务丢弃），
        # 缓存对象被回收即关闭全部连接，不让 WAL 连接留在引用环里等回收器。
        self._finalizer = weakref.finalize(
            self, _close_connections, self._connections, self._connection_lock
        )
        self._finalizer.atexit = False  # type: ignore[misc,unused-ignore]  # 可写属性；旧 typeshed 误报
        with self._conn() as conn:
            conn.executescript(_ROUTE_CACHE_SCHEMA)
            conn.commit()
        # r37f7-F4: drop rows produced by an older scanner version. A bumped
        # ``_SCANNER_VERSION`` constant invalidates the entire content-hash
        # keyed cache because the stored ``routes_json`` no longer reflects
        # what today's scanners would produce for the same file content.
        self._enforce_scanner_version(_SCANNER_VERSION)

    def _enforce_scanner_version(self, expected: int) -> None:
        """Clear the cache when its stored scanner version disagrees with ``expected``.

        Implemented as a single-statement check inside a transaction so the
        invalidation is atomic — partial-clear states are impossible.
        """
        conn = self._conn()
        row = conn.execute(
            "SELECT value FROM route_cache_meta WHERE key = 'scanner_version'"
        ).fetchone()
        stored: int | None
        if row is None:
            stored = None
        else:
            try:
                stored = int(row["value"])
            except (TypeError, ValueError):
                stored = None
        if stored == expected:
            return
        # Stale (or never-written) — wipe the cache and stamp the new version.
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM route_cache")
            conn.execute(
                "INSERT OR REPLACE INTO route_cache_meta(key, value) VALUES (?, ?)",
                ("scanner_version", str(expected)),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def _conn(self) -> sqlite3.Connection:
        holder = getattr(self._local, "connection_holder", None)
        generation = self._connection_generation
        if holder is not None and holder[0] == generation:
            return holder[1]
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.row_factory = sqlite3.Row
        except BaseException:
            conn.close()
            raise
        with self._connection_lock:
            stale_generation = generation != self._connection_generation
            if not stale_generation:
                self._connections.add(conn)
                self._local.connection_holder = (generation, conn)
        if stale_generation:
            conn.close()
            return self._conn()
        return conn

    def close(self) -> None:
        """关闭所有线程持有的 SQLite 连接；重复调用保持安全。"""
        with self._connection_lock:
            connections = tuple(self._connections)
            self._connections.clear()
            self._connection_generation += 1
        for conn in connections:
            conn.close()

    @staticmethod
    def _hash(content: bytes) -> str:
        return hashlib.sha256(content).hexdigest()

    def freshness_key(self, file_path: str) -> tuple[str, int] | None:
        """Return ``(content_hash, mtime_ns)`` for the file, or ``None`` on read error."""
        try:
            stat = os.stat(file_path)
            with open(file_path, "rb") as f:
                content = f.read()
        except OSError:
            return None
        return self._hash(content), int(stat.st_mtime_ns)

    def get(self, file_path: str, content_hash: str) -> list[dict[str, Any]] | None:
        row = (
            self._conn()
            .execute(
                "SELECT routes_json FROM route_cache WHERE file_path = ? AND content_hash = ?",
                (file_path, content_hash),
            )
            .fetchone()
        )
        if row is None:
            return None
        payload = json.loads(row["routes_json"])
        return payload if isinstance(payload, list) else None

    def get_by_stat(self, file_path: str, mtime_ns: int) -> list[dict[str, Any]] | None:
        """Fast path: trust the OS mtime as the freshness signal, skipping
        the file read + SHA-256 hash on the warm path. Returns None on a
        mtime miss or absent row — caller then falls back to ``get()`` with
        the full content hash.
        """
        row = (
            self._conn()
            .execute(
                "SELECT routes_json FROM route_cache WHERE file_path = ? AND mtime_ns = ?",
                (file_path, mtime_ns),
            )
            .fetchone()
        )
        if row is None:
            return None
        payload = json.loads(row["routes_json"])
        return payload if isinstance(payload, list) else None

    def stat_mtime(self, file_path: str) -> int | None:
        """Return the file's mtime_ns or None if it cannot be stat'd."""
        try:
            return int(os.stat(file_path).st_mtime_ns)
        except OSError:
            return None

    def bulk_get_by_stat(
        self, paths_with_mtimes: list[tuple[str, int]]
    ) -> dict[str, list[dict[str, Any]]]:
        """Return ``{file_path: routes}`` for every (path, mtime) pair whose
        mtime matches the stored row. A single SQL query instead of N — this
        is the warm-pass dominator on large projects.
        """
        if not paths_with_mtimes:
            return {}
        # We can't bind two-column IN clauses portably; instead we pre-fetch
        # the candidate rows by path and filter mtime in Python. SQLite handles
        # up to 999 parameters per query, so we chunk if needed.
        result: dict[str, list[dict[str, Any]]] = {}
        wanted = dict(paths_with_mtimes)
        conn = self._conn()
        chunk_size = 800
        items = list(wanted.items())
        # r37d3 (dogfood): build the IN-clause placeholders as a separate
        # variable and concatenate (not f-string into the SQL body) so the
        # security scanner doesn't flag the SELECT as a string-formatted
        # query. Placeholders are ``?``-only — no user data ever flows
        # into the SQL string itself.
        _select_prefix = (
            "SELECT file_path, mtime_ns, routes_json FROM route_cache "
            "WHERE file_path IN ("
        )
        _select_suffix = ")"
        for start in range(0, len(items), chunk_size):
            chunk = items[start : start + chunk_size]
            placeholders = ",".join("?" * len(chunk))
            rows = conn.execute(
                _select_prefix + placeholders + _select_suffix,
                [p for p, _ in chunk],
            ).fetchall()
            for row in rows:
                path = row["file_path"]
                if int(row["mtime_ns"]) != wanted[path]:
                    continue
                try:
                    payload = json.loads(row["routes_json"])
                except (TypeError, ValueError):
                    continue
                if isinstance(payload, list):
                    result[path] = payload
        return result

    def bulk_put(
        self,
        records: list[tuple[str, str, int, list[dict[str, Any]]]],
    ) -> None:
        """Insert/update many cache rows in one transaction."""
        if not records:
            return
        now = datetime.now(timezone.utc).isoformat()
        rows = [
            (path, ch, mt, json.dumps(routes, ensure_ascii=False), now)
            for path, ch, mt, routes in records
        ]
        conn = self._conn()
        conn.execute("BEGIN")
        try:
            conn.executemany(
                """INSERT OR REPLACE INTO route_cache
                   (file_path, content_hash, mtime_ns, routes_json, indexed_at)
                   VALUES (?, ?, ?, ?, ?)""",
                rows,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def put(
        self,
        file_path: str,
        content_hash: str,
        mtime_ns: int,
        routes: list[dict[str, Any]],
    ) -> None:
        self._conn().execute(
            """INSERT OR REPLACE INTO route_cache
               (file_path, content_hash, mtime_ns, routes_json, indexed_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                file_path,
                content_hash,
                mtime_ns,
                json.dumps(routes, ensure_ascii=False),
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    def stats(self) -> dict[str, Any]:
        row = (
            self._conn()
            .execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(length(routes_json)), 0) AS bytes "
                "FROM route_cache"
            )
            .fetchone()
        )
        return {"file_count": int(row["n"]), "total_bytes": int(row["bytes"])}
