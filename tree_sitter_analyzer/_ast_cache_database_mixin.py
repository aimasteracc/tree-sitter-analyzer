"""Database lifecycle and schema integrity for :mod:`ast_cache`."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, cast

from .cache.connection_owners import ThreadConnectionToken, close_with
from .cache.schema import (
    EXPECTED_SCHEMA_VERSIONS as _EXPECTED_SCHEMA_VERSIONS,
)
from .cache.schema import (
    SQL_GET_SCHEMA_VERSION as _SQL_GET_SCHEMA_VERSION,
)
from .cache.schema import (
    apply_large_repo_indexes as _apply_large_repo_indexes,
)
from .cache.schema import (
    apply_migration_v3 as _apply_migration_v3,
)
from .cache.schema import (
    apply_migration_v4 as _apply_migration_v4,
)
from .cache.schema import (
    apply_migration_v5 as _apply_migration_v5,
)
from .cache.schema import (
    apply_migration_v6 as _apply_migration_v6,
)
from .cache.schema import (
    apply_migration_v7 as _apply_migration_v7,
)
from .cache.schema import (
    apply_migration_v8 as _apply_migration_v8,
)
from .cache.schema import (
    apply_migration_v9 as _apply_migration_v9,
)
from .cache.schema import (
    apply_migration_v10 as _apply_migration_v10,
)
from .cache.schema import (
    apply_migration_v11 as _apply_migration_v11,
)
from .cache.schema import (
    apply_migration_v12 as _apply_migration_v12,
)
from .cache.schema import (
    apply_migration_v14 as _apply_migration_v14,
)
from .cache.schema import (
    apply_migration_v15 as _apply_migration_v15,
)
from .cache.schema import (
    apply_migration_v16 as _apply_migration_v16,
)
from .cache.schema import (
    apply_migration_v17 as _apply_migration_v17,
)
from .cache.schema import (
    apply_migration_v18 as _apply_migration_v18,
)
from .cache.schema import (
    apply_migration_v19 as _apply_migration_v19,
)
from .cache.schema import (
    backfill_schema_version_row as _backfill_schema_version_row,
)
from .cache.schema import (
    check_schema_expectations as _check_schema_expectations,
)
from .cache.schema import (
    init_db as _schema_init_db,
)
from .cache.writer_state import FencedConnection, read_writer_revision
from .cache.writer_state import WriterRevision as WriterRevision
from .core.parser import Parser
from .index_snapshot_schema import apply_snapshot_migration as _apply_migration_v13


class SchemaIntegrityError(RuntimeError):
    """Raised when the cache cannot prove its expected schema is complete."""


def _schema_version_row(
    conn: sqlite3.Connection,
    version: int,
) -> sqlite3.Row | tuple[Any, ...] | None:
    try:
        return cast(
            sqlite3.Row | tuple[Any, ...] | None,
            conn.execute(_SQL_GET_SCHEMA_VERSION, (version,)).fetchone(),
        )
    except sqlite3.OperationalError:
        return None


def _verify_schema_version(
    conn: sqlite3.Connection,
    version: int,
    description: str,
    expectations: Any,
    missing: list[str],
) -> None:
    payload_ok = _check_schema_expectations(conn, expectations, missing)
    row = _schema_version_row(conn, version)
    if row is None and payload_ok:
        _backfill_schema_version_row(conn, version, description, missing)


class ASTCacheSurface:
    """Typed cross-mixin surface implemented by the concrete cache."""

    project_root: str
    db_path: str
    _local: Any
    _parser: Parser
    _fts5_available: bool | None
    _extractor_version: int
    _index_lock: Any
    _cache_dir_fd: int | None
    _uses_project_mirror: bool

    def _get_conn(self) -> sqlite3.Connection:
        raise NotImplementedError

    def call_graph_built(self) -> bool:
        raise NotImplementedError

    def backfill_cross_file_edges(self) -> dict[str, Any]:
        raise NotImplementedError


def _release_thread_pin(local: Any) -> None:
    """释放本线程连接所持的版本钉；连接换绑或关闭时调用。"""
    pin = getattr(local, "pin", None)
    local.pin = None
    if pin is not None:
        pin.release()


def _bind_thread_connection(local: Any, conn: sqlite3.Connection) -> None:
    """登记本线程连接；线程退出（本地槽清空）时在该线程内关闭它（#1904）。

    只关闭调用线程连接的 ``close()`` 管不到其他线程：那些连接原本在线程退出后
    只被引用环持有，一直打开到下次垃圾回收，WAL 模式下期间持有 SHARED 锁。
    """
    token = ThreadConnectionToken()
    close_with(token, conn)
    local.conn = conn
    local.conn_token = token


def _clear_thread_connection(local: Any) -> None:
    """本线程连接已显式关闭：清空槽位（令牌的终结器随之失效为空操作）。"""
    local.conn = None
    local.conn_token = None


class ASTCacheDatabaseMixin(ASTCacheSurface):
    """Thread-local connections, migrations, and schema verification."""

    def get_conn(self) -> sqlite3.Connection:
        """按当前绑定版本复用线程本地连接；其他线程发布后重新打开。"""
        database_path = self.db_path
        read_only = getattr(self, "_read_only", False)
        scoped = False
        if getattr(self, "_default_locator", False):
            from .cache.generation_reads import current_read_location

            location = current_read_location(self.project_root)
            if location is not None:
                read_only = location.published
                scoped = True
        conn = getattr(self._local, "conn", None)
        if (
            conn is not None
            and getattr(self._local, "db_path", database_path) != database_path
        ):
            conn.close()
            _clear_thread_connection(self._local)
            conn = None
            _release_thread_pin(self._local)
        unindexed_uri = getattr(self, "_unindexed_uri", None)
        if conn is None:
            if unindexed_uri is not None and database_path == getattr(
                self, "_db_path", None
            ):
                # 首次发布前且无旧库：空库只在进程内，不在项目里落盘（#1554）。
                conn = sqlite3.connect(unindexed_uri, uri=True, timeout=10)
                if getattr(self, "_unindexed_sealed", False):
                    conn.execute("PRAGMA query_only=ON")
            elif read_only:
                # 连接存续期间钉住所读版本，回收者不得删除（RFC-0032 slice 6）。
                from .cache.generation_pins import pin_database

                _release_thread_pin(self._local)
                self._local.pin = pin_database(Path(database_path))
                conn = sqlite3.connect(
                    Path(database_path).as_uri() + "?mode=ro", uri=True, timeout=10
                )
                if scoped:
                    # #1631：调用之间空闲时可被提前释放，不再无限期钉住旧版本。
                    from .cache.generation_reader_release import track_scoped_reader

                    track_scoped_reader(self)
            else:
                # RFC-0032 slice 5：原地写入的每次提交经修订号 CAS（schema 18）。
                fenced = sqlite3.connect(
                    database_path, timeout=10, factory=FencedConnection
                )
                fenced.tsa_fence = getattr(self, "_writer_fence", None)
                conn = fenced
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA cache_size=-65536")
            conn.execute("PRAGMA mmap_size=268435456")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.row_factory = sqlite3.Row
            _bind_thread_connection(self._local, conn)
            self._local.db_path = database_path
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        """Backward-compatible private alias for :meth:`get_conn`."""
        return self.get_conn()

    @property
    def fts5_available(self) -> bool:
        """Return whether this SQLite build supports FTS5."""
        return bool(self._fts5_available)

    @property
    def parser(self) -> Parser:
        """Return the reusable tree-sitter parser."""
        return self._parser

    def _init_db(self) -> None:
        from . import ast_cache as ast_cache_facade

        conn = self._get_conn()
        migrations = [
            (3, _apply_migration_v3),
            (4, _apply_migration_v4),
            (5, _apply_migration_v5),
            (6, _apply_migration_v6),
            (7, _apply_migration_v7),
            (8, _apply_migration_v8),
            (9, _apply_migration_v9),
            (10, _apply_migration_v10),
            (11, _apply_migration_v11),
            (12, _apply_migration_v12),
            (13, _apply_migration_v13),
            (14, _apply_migration_v14),
            (15, _apply_migration_v15),
            (16, _apply_migration_v16),
            (17, _apply_migration_v17),
            (18, _apply_migration_v18),
            (19, _apply_migration_v19),
        ]
        versions_before = _schema_versions(conn)
        self._fts5_available = _schema_init_db(
            conn,
            self._fts5_available,
            ast_cache_facade._has_fts5,
            migrations,
        )
        self._verify_schema_integrity(conn)
        from .cache import certification_tracking

        # RFC-0039 slice 2：记下初始化完成时的写入计数；执行过迁移则本连接不做增量认证。
        certification_tracking.note_initialized(
            conn, migrated=_schema_versions(conn) != versions_before
        )
        fence = getattr(self, "_writer_fence", None)
        if fence is not None:
            # 迁移提交不推进修订号；此后每次写入提交都经 CAS（RFC-0032 slice 5）。
            fence.armed = True

    def writer_revision(self) -> WriterRevision | None:
        """自定义路径缓存的当前写入修订，供保留的候选在捕获前绑定。

        先调用本方法、再构建候选（``build_index_candidate_snapshot(...,
        writer_revision=...)``）：重放时若期间有任何写入提交，同步在写入前以
        ``INDEX_CANDIDATE_SUPERSEDED`` 拒绝（RFC-0032 slice 5）。默认定位符返回
        ``None``，由版本选择器 CAS 防护。
        """
        fence = getattr(self, "_writer_fence", None)
        if getattr(self, "_default_locator", False) or fence is None:
            return None
        if not fence.armed:
            return None
        return read_writer_revision(self.get_conn())

    @staticmethod
    def _ensure_large_repo_indexes(conn: sqlite3.Connection) -> None:
        """Create non-shape-changing indexes for large-repo query paths."""
        _apply_large_repo_indexes(conn)

    def _verify_schema_integrity(self, conn: sqlite3.Connection) -> None:
        missing: list[str] = []
        for version, description, expectations in _EXPECTED_SCHEMA_VERSIONS:
            _verify_schema_version(
                conn,
                version,
                description,
                expectations,
                missing,
            )
        if not missing:
            return
        remediation = (
            f"Remove the cache DB at {self.db_path!r} and re-index "
            "(e.g. ``rm -rf .ast-cache && uv run python -m "
            "tree_sitter_analyzer --index``)."
        )
        missing_text = "; ".join(missing)
        raise SchemaIntegrityError(
            f"AST cache schema is incomplete. Missing: {missing_text}. {remediation}"
        )

    def release_thread_connection(self) -> None:
        """关闭本线程连接并释放其版本钉；下次 ``get_conn`` 按当前绑定重新打开。"""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            _clear_thread_connection(self._local)
        _release_thread_pin(self._local)

    def close(self) -> None:
        try:
            ASTCacheDatabaseMixin.release_thread_connection(self)
        finally:
            cache_dir_fd = getattr(self, "_cache_dir_fd", None)
            if cache_dir_fd is not None:
                try:
                    os.close(cache_dir_fd)
                finally:
                    self._cache_dir_fd = None


def _schema_versions(conn: Any) -> frozenset[int] | None:
    """已记录的 schema 版本；表还不存在时为 None。"""
    try:
        return frozenset(
            int(row[0])
            for row in conn.execute("SELECT version FROM ast_schema_version")
        )
    except Exception:  # nosec B110 — 新库：表尚未创建。
        return None
