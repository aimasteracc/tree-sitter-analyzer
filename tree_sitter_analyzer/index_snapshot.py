"""Authoritative, read-only capabilities for one coherent AST index snapshot."""

from __future__ import annotations

import atexit
import errno
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import quote

from . import index_snapshot_limits as limits
from .index_certification_tree import certification_root
from .index_fingerprint_memo import (
    memo_compute_deadline,
    memoized_index_fingerprint,
    memoized_projection_exact,
    pinned_fd_content_key,
)
from .index_snapshot_capability import (
    exact_call_graph_marker as _exact_call_graph_marker,
)
from .index_snapshot_capability import (
    hierarchy_matches_pinned_database as _hierarchy_matches_pinned_database,
)
from .index_snapshot_capability import (
    open_bound_database as _open_bound_database,
)
from .index_snapshot_capability import (
    path_matches_pinned_database as _path_matches_pinned_database,
)
from .index_snapshot_capability import (
    physical_storage_identity as _physical_storage_identity,
)
from .index_snapshot_capability import private_wal_database
from .index_snapshot_capability import (
    reject_sidecars as _reject_sidecars,
)
from .index_snapshot_capability import (
    require_memory_temp_store as _require_memory_temp_store,
)
from .index_snapshot_manifest import _read_bounded_manifest_impl
from .index_snapshot_registry import (
    _WAL_CONNECTION_OVERHEAD_BYTES,
    IndexSnapshot,
    IndexSnapshotRegistry,
)
from .index_snapshot_schema import (
    MANIFEST_VERSIONS,
    _fingerprint_deadline_seconds,
    index_fingerprint,
    indexed_file_count,
    validate_snapshot_schema,
)
from .index_snapshot_schema import (
    stamp_full_index_manifest as stamp_full_index_manifest,
)
from .index_snapshot_schema import (
    validate_manifest_scalars as _validate_manifest_scalars,
)
from .index_snapshot_symbols import (
    fallback_symbol_counts as _fallback_symbol_counts,  # noqa: F401
)
from .index_snapshot_symbols import has_ordinary_symbol_projection
from .index_source_snapshot import (
    SOURCE_SCOPE_DESCRIPTOR_BYTE_BUDGET,
    capture_current_source_snapshot,
    parse_source_scope_descriptor,
    recorded_source_rows,
)
from .index_symbol_projection import (
    sqlite_compile_supports_fts5,
    symbol_projection_is_exact,
)
from .resident import handle as resident_handle

ACTION_VERSION = "index.status/v1"


def _close_pinned_descriptor(fd: int) -> None:
    """Module-local seam for independently closing one pinned handle."""
    os.close(fd)


_MAX_SNAPSHOTS = 16
_MAX_CHARGED_BYTES = limits.SNAPSHOT_MIB * 1024 * 1024
_TTL_SECONDS = 35.0
# TD-003: alias for _WAL_CONNECTION_OVERHEAD_BYTES in index_snapshot_registry.py.
# (import direction: index_snapshot.py → index_snapshot_registry.py avoids circular import)
_SNAPSHOT_OVERHEAD_BYTES = _WAL_CONNECTION_OVERHEAD_BYTES
_CAPTURE_DEADLINE_SECONDS = 10.0
#: RFC-0039：认证根与 v2 扁平指纹分开入备忘录（同一内容键加这个尾标记）。
CERTIFICATION_ROOT_MEMO_TAG = "certification-root-v1"
# #1561：search.symbol / nav.pulse / nav.resolve 的整次认证调用（捕获 + 读取 +
# 读后复核）共用的绝对期限。每次认证都重新哈希全部已索引源码；在 2,412 文件的
# 本仓库（Windows、高负载）实测冷捕获 47.5-51.2 秒（其中索引指纹 18.9-28.0 秒）、
# 指纹备忘录命中后的捕获 24.9-30.6 秒、读后复核 6.2-11.8 秒，10 秒期限下三者
# 每次必然失败。60 秒覆盖本仓库的实测冷捕获；超出时工具降级为未认证但有用的
# 回答并给出 next_step，而不是谎称 fresh。其他路径仍使用 10 秒捕获期限。
_CERTIFICATION_DEADLINE_SECONDS = float(limits.CERTIFICATION_SECONDS)
_SOURCE_FILE_BYTE_LIMIT = 64 * 1024 * 1024
_SOURCE_TOTAL_BYTE_LIMIT = 128 * 1024 * 1024
_SOURCE_FILE_COUNT_LIMIT = 1024
_BACKUP_BYTE_BUDGET = _MAX_CHARGED_BYTES - _SNAPSHOT_OVERHEAD_BYTES
_clock = time.monotonic
_CERTIFIED_INDEX_REASON: ContextVar[str | None] = ContextVar(
    "certified_index_reason", default=None
)
# #1561：由消费者（search/resolve）为一次认证读取选择期限；未设置时沿用 10 秒。
_CERTIFICATION_BUDGET_SECONDS: ContextVar[float | None] = ContextVar(
    "certification_budget_seconds", default=None
)


@contextmanager
def certification_budget(seconds: float) -> Iterator[None]:
    """在当前上下文内为 ``certified_index_read`` 指定整次认证的期限。"""
    token = _CERTIFICATION_BUDGET_SECONDS.set(seconds)
    try:
        yield
    finally:
        _CERTIFICATION_BUDGET_SECONDS.reset(token)


def _require_capture_budget(deadline: float) -> None:
    if _clock() >= deadline:
        raise RuntimeError("INDEX_SNAPSHOT_DEADLINE")


def _capture_sources_with_deadline(
    root: str, source_scope: Any, deadline: float
) -> Any:
    """按平台选择同一认证范围的扫描器，兼容旧测试的双参数入口。"""
    if os.name == "nt":
        from .portable_source_snapshot import capture_portable_source_snapshot

        return capture_portable_source_snapshot(root, source_scope, deadline=deadline)
    try:
        return capture_current_source_snapshot(root, source_scope, deadline=deadline)
    except TypeError as exc:
        if "unexpected keyword argument 'deadline'" not in str(exc):
            raise
        return capture_current_source_snapshot(root, source_scope)


def _manifest_version(manifest: sqlite3.Row | None) -> int:
    """读者按哪个版本重算承诺；没有 manifest 时用写者当前的格式（v3 认证根）。"""
    return int(manifest["manifest_version"]) if manifest is not None else 3


def _index_fingerprint_with_deadline(
    connection: sqlite3.Connection,
    root: str,
    deadline: float,
    memo_key: tuple[str, ...] | None = None,
    version: int = 2,
) -> str:
    """Keep pre-deadline two-argument test seams source-compatible.

    #1561：给出「项目根 + 私有副本字节摘要」键时，同一内容只计算一次指纹。
    RFC-0039：manifest v3 时重算认证根；它与 v2 指纹分开入备忘录（键尾加版本标记）。
    """
    if version == 3:
        root_key = (*memo_key, CERTIFICATION_ROOT_MEMO_TAG) if memo_key else None
        # #1992：预算与期限随已索引文件数扩展，与写者盖章时同一口径。
        files = indexed_file_count(connection)

        def compute_root() -> str:
            budget = memo_compute_deadline(
                root_key, deadline, _clock(), _fingerprint_deadline_seconds(files)
            )
            return certification_root(
                connection, root, deadline=budget, file_count=files
            )

        return memoized_index_fingerprint(root_key, compute_root)

    def compute() -> str:
        # #1634：入表的指纹按整段预算算完，避免每次捕获都在期限处重算。
        budget = memo_compute_deadline(
            memo_key,
            deadline,
            _clock(),
            _fingerprint_deadline_seconds(indexed_file_count(connection)),
        )
        try:
            return index_fingerprint(connection, root, deadline=budget)
        except TypeError as exc:
            if "unexpected keyword argument 'deadline'" not in str(exc):
                raise
            return index_fingerprint(connection, root)

    return memoized_index_fingerprint(memo_key, compute)


REGISTRY = IndexSnapshotRegistry(
    clock=lambda: _clock(),
    max_snapshots=lambda: _MAX_SNAPSHOTS,
    max_charged_bytes=lambda: _MAX_CHARGED_BYTES,
    ttl_seconds=lambda: _TTL_SECONDS,
    capture_deadline_seconds=lambda: _CAPTURE_DEADLINE_SECONDS,
)
_CAPTURE_LOCK = threading.Lock()
atexit.register(REGISTRY.close_all)


_MANIFEST_TEXT_BYTE_BUDGET = 1024 * 1024
_MANIFEST_SCOPE_BYTE_BUDGET = SOURCE_SCOPE_DESCRIPTOR_BYTE_BUDGET
_MANIFEST_TOTAL_BYTE_BUDGET = 3 * 1024 * 1024


def _read_bounded_manifest(
    connection: sqlite3.Connection, deadline: float
) -> sqlite3.Row | None:
    """Read a manifest with owner-module budgets and monkeypatch seams."""
    return _read_bounded_manifest_impl(
        connection,
        deadline,
        clock=_clock,
        require_budget=_require_capture_budget,
        text_byte_budget=_MANIFEST_TEXT_BYTE_BUDGET,
        scope_byte_budget=_MANIFEST_SCOPE_BYTE_BUDGET,
        total_byte_budget=_MANIFEST_TOTAL_BYTE_BUDGET,
    )


def _copy_projection_evidence(
    connection: sqlite3.Connection,
    deadline: float,
    memo_key: tuple[str, ...] | None = None,
) -> tuple[sqlite3.Connection, bool]:
    """在有预算的私有内存副本上核验投影，绝不向源库执行 FTS 控制写入。

    #1561：给出源字节摘要时，同一内容的投影判定只核验一次。
    """
    _require_capture_budget(deadline)
    source_page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
    source_page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
    if source_page_size * source_page_count > _BACKUP_BYTE_BUDGET:
        raise RuntimeError("INDEX_BACKUP_BUDGET")
    evidence = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        _require_memory_temp_store(evidence)
        _require_capture_budget(deadline)
        max_backup_pages = (
            _BACKUP_BYTE_BUDGET + source_page_size - 1
        ) // source_page_size

        def progress(_status: int, remaining: int, total: int) -> None:
            copied_pages = total - remaining
            if (
                copied_pages > max_backup_pages
                or copied_pages * source_page_size > _BACKUP_BYTE_BUDGET
                or _clock() > deadline
            ):
                raise RuntimeError(
                    "INDEX_SNAPSHOT_DEADLINE"
                    if _clock() > deadline
                    else "INDEX_BACKUP_BUDGET"
                )

        # 沿用 POSIX 的分块复制与 rank=1 核验，WAL 读取同一事务所固定的版本。
        backup_pages = max(64, (512 * 1024) // source_page_size)
        connection.backup(evidence, pages=backup_pages, progress=progress, sleep=0)
        evidence_tables = {
            str(row[0])
            for row in evidence.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        evidence_fts5 = sqlite_compile_supports_fts5(evidence)
        # #1634：与指纹相同，入表的判定按整段预算算完。
        budget = memo_compute_deadline(
            memo_key,
            deadline,
            _clock(),
            _fingerprint_deadline_seconds(indexed_file_count(connection)),
        )
        projection_exact = memoized_projection_exact(
            memo_key,
            lambda: bool(
                evidence_fts5 is not None
                and has_ordinary_symbol_projection(evidence, evidence_tables)
                and symbol_projection_is_exact(
                    evidence, deadline=budget, require_fts=evidence_fts5
                )
            ),
        )
        _require_capture_budget(deadline)
        return evidence, projection_exact
    except BaseException:
        evidence.close()
        raise


def _capture_wal_snapshot(
    canonical_root: str,
    candidate: str,
    *,
    pin: bool = False,
    deadline: float,
) -> IndexSnapshot:
    """在私有目录恢复 WAL，再发布经过认证的只读内存副本；绝不连接源数据库。"""
    connection: sqlite3.Connection | None = None
    acquired = False
    try:
        if not os.path.lexists(candidate):
            return _unknown("MISSING_INDEX")
        root = os.path.realpath(canonical_root)
        from .cache.generation_routing import resolve_index_path

        if os.path.abspath(candidate) != str(resolve_index_path(root)):
            raise ValueError("INDEX_PATH_UNSAFE")
        acquired = _CAPTURE_LOCK.acquire(timeout=max(0.0, deadline - _clock()))
        if not acquired:
            raise RuntimeError("INDEX_SNAPSHOT_DEADLINE")

        with ExitStack() as private:
            content_key: list[str] = []
            private_path, wal_frames = private.enter_context(
                private_wal_database(
                    root,
                    deadline=deadline,
                    byte_limit=_BACKUP_BYTE_BUDGET,
                    check_deadline=_require_capture_budget,
                    content_key=content_key,
                )
            )
            uri = f"file:{quote(private_path, safe='/')}?mode=rw"
            staged = private.enter_context(
                closing(
                    sqlite3.connect(
                        uri,
                        uri=True,
                        timeout=0,
                        isolation_level=None,
                        check_same_thread=False,
                    )
                )
            )
            _require_memory_temp_store(staged)
            staged.row_factory = sqlite3.Row
            staged.execute("PRAGMA busy_timeout=0")
            size = int(staged.execute("PRAGMA page_size").fetchone()[0]) * int(
                staged.execute("PRAGMA page_count").fetchone()[0]
            )
            REGISTRY.ensure_capacity(size + _SNAPSHOT_OVERHEAD_BYTES)
            validate_snapshot_schema(staged, deadline=deadline)
            from .cache.build_state import build_in_progress

            if build_in_progress(staged):
                raise ValueError("CONCURRENT_WRITER")
            _require_capture_budget(deadline)
            memo_key = (root, *content_key) if content_key else None
            manifest = _read_bounded_manifest(staged, deadline)
            if manifest is not None:
                _validate_manifest_scalars(manifest)
            index = _index_fingerprint_with_deadline(
                staged, root, deadline, memo_key, _manifest_version(manifest)
            )
            recorded = recorded_source_rows(staged, deadline=deadline)
            current = None
            source_scope = None
            scope_reason: str | None = None
            if manifest is None:
                scope_reason = "SOURCE_SCOPE_DESCRIPTOR_MISSING"
            else:
                try:
                    source_scope = parse_source_scope_descriptor(
                        manifest["source_scope_descriptor"]
                    )
                except (TypeError, ValueError):
                    scope_reason = "SOURCE_SCOPE_DESCRIPTOR_INVALID"
                else:
                    current = _capture_sources_with_deadline(
                        root, source_scope, deadline
                    )
                    if current.state == "unknown":
                        raise ValueError(current.reason or "SOURCE_SCOPE_UNKNOWN")
            count = len(recorded)
            exact_sources = bool(
                current and current.state == "exact" and recorded == current.rows
            )
            exact_manifest = bool(
                manifest
                and current
                and manifest["canonical_root"] == root
                and manifest["source_fingerprint"] == current.fingerprint
                and manifest["index_fingerprint"] == index
                and manifest["file_count"] == count
                and manifest["manifest_version"] in MANIFEST_VERSIONS
            )
            call_graph_complete = _exact_call_graph_marker(staged, deadline=deadline)
            complete = exact_sources and exact_manifest and call_graph_complete
            if complete:
                reason: str | None = None
            elif not call_graph_complete:
                reason = "CALL_GRAPH_INCOMPLETE"
            elif scope_reason is not None:
                reason = scope_reason
            elif not exact_sources:
                reason = (
                    (current.reason or "SOURCE_INDEX_MISMATCH")
                    if current
                    else "SOURCE_INDEX_MISMATCH"
                )
            else:
                reason = "NO_EXACT_FULL_INDEX_MANIFEST"
            connection, projection_exact = _copy_projection_evidence(
                staged, deadline, memo_key
            )
            if wal_frames is not None:
                # 帧数须等于当前 salt 的完整前缀；损坏或未提交的当前代帧不能被忽略。
                checkpoint = tuple(
                    staged.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                )
                if checkpoint != (0, wal_frames, wal_frames):
                    raise ValueError("CONCURRENT_WRITER")
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            if complete and not projection_exact:
                complete = False
                reason = "SYMBOL_PROJECTION_INCOMPLETE"
            if source_scope is not None and current is not None:
                final_current = _capture_sources_with_deadline(
                    root, source_scope, deadline
                )
                if final_current.state != "exact":
                    raise ValueError(final_current.reason or "SOURCE_INDEX_MISMATCH")
                if (
                    current.state != "exact"
                    or final_current.rows != current.rows
                    or final_current.fingerprint != current.fingerprint
                ):
                    raise ValueError("CONCURRENT_SOURCE")
        # 源身份/内容复核及私有目录清理成功后，才能发布唯一的内存证据。
        charged = _physical_storage_identity(connection)[0] + _SNAPSHOT_OVERHEAD_BYTES
        REGISTRY.ensure_capacity(charged)
        _require_capture_budget(deadline)

        if str(resolve_index_path(root)) != candidate:
            raise ValueError("CONCURRENT_WRITER")
        snapshot = IndexSnapshot(
            None,
            current.fingerprint if current else None,
            index,
            current.generation if current else None,
            "complete" if complete else "partial",
            reason,
            root,
            count,
            _physical_storage_identity(connection),
            projection_exact,
            source_scope,
            candidate,
        )
        published = REGISTRY.publish(snapshot, connection, charged, deadline, pin=pin)
        connection = None  # ownership transferred to registry
        return published
    except FileNotFoundError as exc:
        return _unknown(str(exc))
    except sqlite3.DatabaseError as exc:
        return _unknown(
            "CONCURRENT_WRITER"
            if any(x in str(exc).lower() for x in ("locked", "busy"))
            else "CORRUPT_INDEX"
        )
    except (OSError, TimeoutError, TypeError, ValueError, RuntimeError) as exc:
        reason = "INDEX_SNAPSHOT_DEADLINE" if _clock() >= deadline else str(exc)
        if isinstance(exc, OSError) and getattr(exc, "errno", None) in (
            errno.ELOOP,
            errno.ENOTDIR,
        ):
            reason = "INDEX_PATH_SYMLINK"
        return _unknown(reason or "INDEX_SNAPSHOT_FAILED")
    finally:
        if connection is not None:
            connection.close()
        if acquired:
            _CAPTURE_LOCK.release()


def _capture_existing_snapshot(
    project_root: str, *, pin: bool = False, deadline: float | None = None
) -> IndexSnapshot:
    # Absence is platform-independent and publishes no file evidence.  Report it
    # before the secure-fd capability gate so fresh Windows installs preserve the
    # established missing-index contract; an existing database still fails closed.
    canonical_root = os.path.realpath(project_root)
    if not os.path.isdir(canonical_root):
        return _unknown("MISSING_PROJECT_ROOT")
    from .cache.generation_routing import resolve_index_path

    try:
        candidate = str(resolve_index_path(canonical_root))
    except (OSError, ValueError):
        return _unknown("INDEX_GENERATION_SELECTOR_INVALID")
    if not os.path.lexists(candidate):
        return _unknown("MISSING_INDEX")
    # Phase B-1: Replace POSIX gate with WAL read-only fallback.
    # Non-POSIX systems (Windows) and POSIX without /dev/fd use WAL path.
    # POSIX with /dev/fd continues using the existing fd-pinned backup path.
    if (
        os.name != "posix"
        or not os.path.exists("/dev/fd")
        or os.path.lexists(candidate + "-wal")
    ):
        wal_deadline = (
            _clock() + _CAPTURE_DEADLINE_SECONDS if deadline is None else deadline
        )
        return _capture_wal_snapshot(
            canonical_root, candidate, pin=pin, deadline=wal_deadline
        )
    handles: tuple[int, int, int] | None = None
    connection: sqlite3.Connection | None = None
    evidence: sqlite3.Connection | None = None
    deadline = _clock() + _CAPTURE_DEADLINE_SECONDS if deadline is None else deadline
    if not _CAPTURE_LOCK.acquire(timeout=max(0.0, deadline - _clock())):
        return _unknown("INDEX_SNAPSHOT_DEADLINE")
    try:
        try:
            root, root_fd, cache_fd, db_fd = _open_bound_database(project_root)
            handles = (root_fd, cache_fd, db_fd)
            if str(resolve_index_path(root)) != candidate:
                raise ValueError("CONCURRENT_WRITER")
            initial = os.fstat(db_fd)
            if initial.st_size + _SNAPSHOT_OVERHEAD_BYTES > _MAX_CHARGED_BYTES:
                raise RuntimeError("INDEX_SNAPSHOT_CAPACITY")
            _reject_sidecars(cache_fd)
            uri = f"file:{quote('/dev/fd/' + str(db_fd), safe='/')}?mode=ro&immutable=1"
            connection = sqlite3.connect(
                uri, uri=True, timeout=0, isolation_level=None, check_same_thread=False
            )
            _require_memory_temp_store(connection)
            if not _path_matches_pinned_database(cache_fd, db_fd):
                raise ValueError("CONCURRENT_WRITER")
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA busy_timeout=0")
            source_page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
            source_page_count = int(
                connection.execute("PRAGMA page_count").fetchone()[0]
            )
            source_bytes = source_page_size * source_page_count
            if source_bytes > _BACKUP_BYTE_BUDGET:
                raise RuntimeError("INDEX_BACKUP_BUDGET")
            REGISTRY.ensure_capacity(source_bytes + _SNAPSHOT_OVERHEAD_BYTES)
            _require_capture_budget(deadline)
            validate_snapshot_schema(connection, deadline=deadline)
            from .cache.build_state import build_in_progress

            if build_in_progress(connection):
                raise ValueError("CONCURRENT_WRITER")
            _require_capture_budget(deadline)
            memo_key = (
                root,
                *pinned_fd_content_key(
                    db_fd, initial.st_size, lambda: _require_capture_budget(deadline)
                ),
            )
            manifest = _read_bounded_manifest(connection, deadline)
            if manifest is not None:
                _validate_manifest_scalars(manifest)
            index = _index_fingerprint_with_deadline(
                connection, root, deadline, memo_key, _manifest_version(manifest)
            )
            _require_capture_budget(deadline)
            recorded = recorded_source_rows(connection, deadline=deadline)
            _require_capture_budget(deadline)
            current = None
            source_scope = None
            scope_reason = None
            if manifest is None:
                scope_reason = "SOURCE_SCOPE_DESCRIPTOR_MISSING"
            else:
                try:
                    source_scope = parse_source_scope_descriptor(
                        manifest["source_scope_descriptor"]
                    )
                except (TypeError, ValueError):
                    scope_reason = "SOURCE_SCOPE_DESCRIPTOR_INVALID"
                else:
                    _require_capture_budget(deadline)
                    current = _capture_sources_with_deadline(
                        root, source_scope, deadline
                    )
                    if current.state == "unknown":
                        raise ValueError(current.reason or "SOURCE_SCOPE_UNKNOWN")
            count = len(recorded)
            exact_sources = bool(
                current and current.state == "exact" and recorded == current.rows
            )
            exact_manifest = bool(
                manifest
                and current
                and manifest["canonical_root"] == root
                and manifest["source_fingerprint"] == current.fingerprint
                and manifest["index_fingerprint"] == index
                and manifest["file_count"] == count
                and manifest["manifest_version"] in MANIFEST_VERSIONS
            )
            _require_capture_budget(deadline)
            call_graph_complete = _exact_call_graph_marker(
                connection, deadline=deadline
            )
            complete = exact_sources and exact_manifest and call_graph_complete
            if complete:
                reason = None
            elif not call_graph_complete:
                reason = "CALL_GRAPH_INCOMPLETE"
            elif scope_reason is not None:
                reason = scope_reason
            elif not exact_sources:
                reason = (
                    current.reason or "SOURCE_INDEX_MISMATCH"
                    if current
                    else "SOURCE_INDEX_MISMATCH"
                )
            else:
                reason = "NO_EXACT_FULL_INDEX_MANIFEST"
            evidence, projection_exact = _copy_projection_evidence(
                connection, deadline, memo_key
            )
            if source_scope is not None and current is not None:
                _require_capture_budget(deadline)
                final_current = _capture_sources_with_deadline(
                    root, source_scope, deadline
                )
                if final_current.state != "exact":
                    raise ValueError(final_current.reason or "SOURCE_INDEX_MISMATCH")
                if (
                    current.state != "exact"
                    or final_current.rows != current.rows
                    or final_current.fingerprint != current.fingerprint
                ):
                    raise ValueError("CONCURRENT_SOURCE")
            _reject_sidecars(cache_fd)
            final = os.fstat(db_fd)
            if (
                initial.st_dev,
                initial.st_ino,
                initial.st_size,
                initial.st_mtime_ns,
                initial.st_ctime_ns,
            ) != (
                final.st_dev,
                final.st_ino,
                final.st_size,
                final.st_mtime_ns,
                final.st_ctime_ns,
            ) or not _path_matches_pinned_database(cache_fd, db_fd):
                raise ValueError("CONCURRENT_WRITER")
            connection.close()
            connection = None
            evidence.row_factory = sqlite3.Row
            evidence.execute("PRAGMA query_only=ON")
            evidence.execute("BEGIN")
            charged = (
                int(evidence.execute("PRAGMA page_size").fetchone()[0])
                * int(evidence.execute("PRAGMA page_count").fetchone()[0])
                + _SNAPSHOT_OVERHEAD_BYTES
            )
            if complete and not projection_exact:
                complete = False
                reason = "SYMBOL_PROJECTION_INCOMPLETE"
            snapshot = IndexSnapshot(
                None,
                current.fingerprint if current else None,
                index,
                current.generation if current else None,
                "complete" if complete else "partial",
                reason,
                root,
                count,
                _physical_storage_identity(evidence),
                projection_exact,
                source_scope,
                candidate,
            )
            _require_capture_budget(deadline)
            if not _hierarchy_matches_pinned_database(root, root_fd, cache_fd, db_fd):
                raise ValueError("CONCURRENT_WRITER")
            published = REGISTRY.publish(snapshot, evidence, charged, deadline, pin=pin)
            evidence = None
            return published
        except FileNotFoundError as exc:
            return _unknown(str(exc))
        except sqlite3.DatabaseError as exc:
            path_changed = bool(
                handles and not _path_matches_pinned_database(handles[1], handles[2])
            )
            return _unknown(
                "CONCURRENT_WRITER"
                if path_changed
                or any(x in str(exc).lower() for x in ("locked", "busy"))
                else "CORRUPT_INDEX"
            )
        except (OSError, TimeoutError, TypeError, ValueError, RuntimeError) as exc:
            reason = "INDEX_SNAPSHOT_DEADLINE" if _clock() >= deadline else str(exc)
            if isinstance(exc, OSError) and getattr(exc, "errno", None) in (
                errno.ELOOP,
                errno.ENOTDIR,
            ):
                reason = "INDEX_PATH_SYMLINK"
            return _unknown(reason or "INDEX_SNAPSHOT_FAILED")
        finally:
            if connection is not None:
                connection.close()
            if evidence is not None:
                evidence.close()
            if handles is not None:
                for fd in reversed(handles):
                    try:
                        _close_pinned_descriptor(fd)
                    except OSError:
                        # Every pinned descriptor owns an independent resource;
                        # one cleanup failure must not leak the remaining chain or
                        # replace the already-determined snapshot classification.
                        pass
    finally:
        _CAPTURE_LOCK.release()


def read_existing_snapshot(project_root: str) -> IndexSnapshot:
    """Capture a legacy unpinned capability for direct graph-reader clients."""
    return _capture_existing_snapshot(project_root)


@contextmanager
def lease_existing_snapshot(
    project_root: str, *, deadline: float | None = None
) -> Iterator[IndexSnapshot]:
    """Keep a successfully published capability pinned until response assembly."""
    snapshot = _capture_existing_snapshot(project_root, pin=True, deadline=deadline)
    try:
        yield snapshot
    finally:
        if snapshot.snapshot_id is not None:
            REGISTRY.release_pin(snapshot.snapshot_id)


@contextmanager
def lease_reusable_snapshot(
    project_root: str, *, deadline: float | None = None
) -> Iterator[IndexSnapshot | None]:
    """Pin a capability only while its source generation remains current."""
    with REGISTRY.pin_reusable(project_root) as snapshot:
        if (
            snapshot is None
            or snapshot.source_scope is None
            or snapshot.source_generation is None
        ):
            yield None
            return
        current = _capture_sources_with_deadline(
            project_root,
            snapshot.source_scope,
            deadline=(
                _clock() + _CAPTURE_DEADLINE_SECONDS if deadline is None else deadline
            ),
        )
        if current.state != "exact" or current.generation != snapshot.source_generation:
            yield None
            return
        yield snapshot


@contextmanager
def _pin_certified_reusable(project_root: str) -> Iterator[IndexSnapshot | None]:
    """固定一个可直接复用的完整能力（同一活动数据库）；没有时为 None。"""
    from .cache.generation_routing import resolve_index_path

    # RFC-0042 P2a：nav callers 请求内，活动库取本请求已按选择器与已封存库 stat
    # 证据核验过的常驻句柄；其余情况照常解析。
    handle = resident_handle.current_handle(project_root)
    with REGISTRY.pin_reusable(project_root) as reusable:
        active_database = os.path.abspath(
            str(
                handle.database
                if handle is not None
                else resolve_index_path(project_root)
            )
        )
        if (
            reusable is not None
            and reusable.snapshot_id is not None
            and reusable.source_generation is not None
            and reusable.completeness == "complete"
            and reusable.database_path is not None
            and os.path.abspath(reusable.database_path) == active_database
        ):
            yield reusable
        else:
            yield None


@contextmanager
def _lease_certified_query_snapshot(
    project_root: str, *, deadline: float
) -> Iterator[IndexSnapshot]:
    """优先复用已固定的私有数据库；仅在没有能力时重新捕获。

    RFC-0042 P1：常驻加载线程正在捕获同一项目根时，本次捕获本来也要等它持有的
    捕获锁，然后再捕获一遍同一状态；改为等它结束，按同一复用规则再查一次，
    仍不可复用才自行捕获。
    """
    with _pin_certified_reusable(project_root) as reusable:
        if reusable is not None:
            yield reusable
            return
    from .resident.loader import await_capture

    if await_capture(project_root, deadline - _clock()):
        with _pin_certified_reusable(project_root) as reusable:
            if reusable is not None:
                yield reusable
                return
    with lease_existing_snapshot(project_root, deadline=deadline) as captured:
        yield captured


def run_graph_snapshot_read(
    snapshot_id: str, project_root: str, source_generation: str | None, reader: Any
) -> dict[str, Any]:
    with acquire_index_snapshot(snapshot_id, project_root, source_generation) as (
        snapshot,
        conn,
    ):
        payload = reader(conn)
        if not isinstance(payload, dict):
            raise TypeError("graph snapshot reader must return a mapping")
        result = dict(payload)
        result.update(
            snapshot_id=snapshot.snapshot_id,
            source_generation=snapshot.source_generation,
            source_fingerprint=snapshot.source_fingerprint,
            index_fingerprint=snapshot.index_fingerprint,
        )
        return result


def read_snapshot_stats(
    snapshot_id: str, project_root: str, source_generation: str | None
) -> dict[str, Any]:
    """Read status graph statistics through the production capability seam."""
    from .index_snapshot_stats import collect_snapshot_stats

    try:
        deadline = REGISTRY.capture_deadline(snapshot_id)
        projection_exact = REGISTRY.symbol_projection_exact(snapshot_id)
    except ValueError:
        # Lightweight reader seams can supply their own connection without the
        # production registry; production-issued IDs always take the first path.
        deadline = _clock() + _CAPTURE_DEADLINE_SECONDS
        projection_exact = None
    _require_capture_budget(deadline)
    return run_graph_snapshot_read(
        snapshot_id,
        project_root,
        source_generation,
        lambda conn: collect_snapshot_stats(
            conn, deadline=deadline, projection_exact=projection_exact
        ),
    )


def acquire_index_snapshot(
    snapshot_id: str,
    project_root: str,
    source_generation: str | None = None,
    *,
    deadline: float | None = None,
) -> Any:
    """Acquire the registry-owned private copy, optionally with an absolute deadline."""
    return REGISTRY.acquire(
        snapshot_id, project_root, source_generation, deadline=deadline
    )


@dataclass(slots=True)
class CertifiedIndexRead:
    """同一索引能力中的查询连接与按需认证源码字节。"""

    snapshot: IndexSnapshot
    connection: sqlite3.Connection
    deadline: float
    _sources: dict[str, str] = field(default_factory=dict)
    _source_input_bytes: int = 0
    _source_output_bytes: int = 0
    _source_paths: set[str] = field(default_factory=set)
    _active: bool = True

    def close(self) -> None:
        """owner 作用域退出时使请求级源码字节失效。"""
        self._active = False
        self._sources.clear()
        self._source_paths.clear()

    def require_active(self) -> None:
        """拒绝超出 owner 生命周期或共同 deadline 的任何读取。"""
        if not self._active:
            raise RuntimeError("INDEX_SNAPSHOT_CLOSED")
        _require_capture_budget(self.deadline)

    def query_cache(self) -> Any:
        """返回唯一的同连接只读查询适配器。"""
        from .index_snapshot_query import CertifiedSnapshotCache

        self.require_active()
        return CertifiedSnapshotCache(self)

    def read_source(self, relative_path: str) -> str:
        """读取一次命中文件，并用同一连接中的索引摘要认证返回文本。"""
        from .indexing_snapshot import decode_index_source, index_source_content_hash
        from .source_oracle import (
            SourceOracleError,
            normalize_repo_path,
            safe_index_source_path,
        )

        path = normalize_repo_path(relative_path)
        self.require_active()
        if path in self._sources:
            return self._sources[path]
        if (
            path not in self._source_paths
            and len(self._source_paths) >= _SOURCE_FILE_COUNT_LIMIT
        ):
            raise RuntimeError("INDEX_BACKUP_BUDGET")
        self._source_paths.add(path)
        row = self.connection.execute(
            "SELECT content_hash FROM ast_index "
            "WHERE file_path = ? AND certified_at IS NOT NULL",
            (path,),
        ).fetchone()
        if row is None:
            raise ValueError("SOURCE_GENERATION_MISMATCH")
        expected = str(row[0])
        if len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected):
            raise ValueError("SOURCE_GENERATION_MISMATCH")
        root = self.snapshot.canonical_root
        if not root:
            raise ValueError("INDEX_SNAPSHOT_UNKNOWN")
        remaining_input = _SOURCE_TOTAL_BYTE_LIMIT - self._source_input_bytes
        if remaining_input <= 0:
            raise RuntimeError("INDEX_BACKUP_BUDGET")
        try:
            captured = safe_index_source_path(
                root,
                path,
                deadline=self.deadline,
                limit=min(_SOURCE_FILE_BYTE_LIMIT, remaining_input),
            )
        except SourceOracleError as exc:
            if str(exc) == "DIFF_SNAPSHOT_CAPACITY":
                raise RuntimeError("INDEX_BACKUP_BUDGET") from exc
            raise
        if captured.kind != "file" or captured.data is None:
            raise SourceOracleError("DIFF_SNAPSHOT_SOURCE_CHANGED")
        input_bytes = len(captured.data)
        if self._source_input_bytes + input_bytes > _SOURCE_TOTAL_BYTE_LIMIT:
            raise RuntimeError("INDEX_BACKUP_BUDGET")
        text = decode_index_source(captured.data)
        output_bytes = len(text.encode("utf-8"))
        if self._source_output_bytes + output_bytes > _SOURCE_TOTAL_BYTE_LIMIT:
            raise RuntimeError("INDEX_BACKUP_BUDGET")
        if index_source_content_hash(text) != expected:
            raise ValueError("SOURCE_GENERATION_MISMATCH")
        self._source_input_bytes += input_bytes
        self._source_output_bytes += output_bytes
        self._sources[path] = text
        return text


@contextmanager
def _read_certified_query_scope(
    snapshot_id: str,
    project_root: str,
    source_generation: str,
    *,
    deadline: float,
) -> Iterator[tuple[IndexSnapshot, sqlite3.Connection]]:
    """固定查询数据库和共同期限；源码仅在真正返回正文时逐文件认证。"""
    with acquire_index_snapshot(
        snapshot_id,
        project_root,
        source_generation,
        deadline=deadline,
    ) as (snapshot, connection):
        if snapshot.completeness != "complete":
            raise ValueError("INDEX_SNAPSHOT_INCOMPLETE")
        from .index_source_scope import SourceScopeDescriptor

        if not (
            isinstance(snapshot.source_scope, SourceScopeDescriptor)
            and snapshot.source_scope.roots == (".",)
            and not snapshot.source_scope.exclude_patterns
        ):
            raise ValueError("CONSTRAINED_INDEX_SCOPE")

        def deadline_breached() -> int:
            return int(_clock() >= deadline)

        connection.set_progress_handler(deadline_breached, 1_000)
        try:
            yield snapshot, connection
        finally:
            connection.set_progress_handler(None, 0)
        if _clock() >= deadline:
            raise RuntimeError("INDEX_SNAPSHOT_DEADLINE")


@contextmanager
def _certified_index_read_status(
    project_root: str,
) -> Iterator[tuple[CertifiedIndexRead | None, IndexSnapshot]]:
    """在同一租约中返回认证 owner 与已发布的快照状态。"""
    budget = _CERTIFICATION_BUDGET_SECONDS.get()
    deadline = _clock() + (_CAPTURE_DEADLINE_SECONDS if budget is None else budget)
    with _lease_certified_query_snapshot(project_root, deadline=deadline) as advertised:
        if (
            advertised.snapshot_id is None
            or advertised.source_generation is None
            or advertised.completeness != "complete"
        ):
            yield None, advertised
            return
        with _read_certified_query_scope(
            advertised.snapshot_id,
            project_root,
            advertised.source_generation,
            deadline=deadline,
        ) as (snapshot, connection):
            owner = CertifiedIndexRead(snapshot, connection, deadline)
            try:
                yield owner, advertised
            finally:
                owner.close()


@contextmanager
def certified_index_read(project_root: str) -> Iterator[CertifiedIndexRead | None]:
    """复用认证索引 owner，并只认证本次响应实际返回的源码。"""
    with _certified_index_read_status(project_root) as (owner, advertised):
        token = _CERTIFIED_INDEX_REASON.set(
            advertised.reason or "INDEX_SNAPSHOT_UNKNOWN"
        )
        try:
            yield owner
        finally:
            _CERTIFIED_INDEX_REASON.reset(token)


def _certified_index_read_reason() -> str | None:
    """返回当前认证读取租约内首次发布的失败原因。"""
    return _CERTIFIED_INDEX_REASON.get()


def verify_snapshot_source_current(
    snapshot: IndexSnapshot, *, deadline: float | None = None
) -> None:
    """Revalidate one acquired snapshot's source state after a read.

    RFC-0022 P0.4 after-read revalidation: recapture the current source over
    the snapshot's ``source_scope`` and compare the generation (or fingerprint)
    with the acquired capability. A mismatch raises ``SOURCE_GENERATION_MISMATCH``
    and the caller must emit no result. Snapshots without a scope descriptor
    (no manifest to capture against) skip the check, mirroring
    ``constraint_index_snapshot.evaluate_ordinary_snapshot``.
    """
    source_scope = snapshot.source_scope
    if source_scope is None:
        return
    source_root = snapshot.canonical_root
    if not isinstance(source_root, str) or not source_root:
        raise ValueError("INDEX_SNAPSHOT_UNKNOWN")
    deadline = _clock() + _CAPTURE_DEADLINE_SECONDS if deadline is None else deadline
    current = _capture_sources_with_deadline(source_root, source_scope, deadline)
    if current.state != "exact":
        raise ValueError(current.reason or "SOURCE_SCOPE_UNKNOWN")
    expected_generation = snapshot.source_generation
    if expected_generation is None:
        expected_fingerprint = snapshot.source_fingerprint
        if expected_fingerprint is None:
            raise ValueError("SOURCE_GENERATION_MISMATCH")
        if current.fingerprint != expected_fingerprint:
            raise ValueError("SOURCE_GENERATION_MISMATCH")
    elif current.generation != expected_generation:
        raise ValueError("SOURCE_GENERATION_MISMATCH")


@contextmanager
def read_existing_index_scope(
    snapshot_id: str,
    project_root: str,
    source_generation: str | None = None,
    *,
    deadline: float | None = None,
) -> Iterator[tuple[IndexSnapshot, sqlite3.Connection]]:
    """Acquire one certified index capability and revalidate it around the read.

    Consumer seam for the P0.1 read_existing route: acquires the registry copy
    (before-read token revalidation) under one absolute deadline, gates the
    capability (completeness + full source scope), re-captures the current
    source BEFORE the read and AGAIN after it, and compares generations both
    times. Any mismatch raises the stable code and the route emits no result.
    Reader pins and the I/O lock are released by ``acquire_index_snapshot``'s
    own cleanup on exit.
    """
    scope_deadline = (
        deadline if deadline is not None else _clock() + _CAPTURE_DEADLINE_SECONDS
    )
    with acquire_index_snapshot(
        snapshot_id, project_root, source_generation, deadline=scope_deadline
    ) as (snapshot, conn):
        try:
            # Codex P1 (#1299): a partial capability (CALL_GRAPH_INCOMPLETE /
            # SYMBOL_PROJECTION_INCOMPLETE) cannot certify project-wide graph
            # claims. RFC-0022 P0.1 oracle: graph-consuming rows do not start
            # without completeness "complete"; mirror the constraint route's
            # completeness gate.
            if snapshot.completeness != "complete":
                raise ValueError("INDEX_SNAPSHOT_INCOMPLETE")
            # A partial source scope (exclusions / non-root roots) cannot
            # certify project-wide graph claims: the after-read recapture
            # only re-checks the snapshot's OWN scope, so out-of-scope files
            # could be served uncertified. Mirror the constraint route's
            # full-scope gate.
            from .index_source_scope import SourceScopeDescriptor

            if not (
                isinstance(snapshot.source_scope, SourceScopeDescriptor)
                and snapshot.source_scope.roots == (".",)
                and not snapshot.source_scope.exclude_patterns
            ):
                raise ValueError("CONSTRAINED_INDEX_SCOPE")
            # Codex P1 (#1299): recapture BEFORE the read too. Acquisition
            # only compares the caller's token against registry metadata — a
            # source already modified when the read starts (and restored
            # mid-read) would otherwise pass the single after-read check
            # while the reader consumed the modified bytes. The pre-read
            # check runs at __enter__ (normal generator start), the
            # post-read check only on normal exit — the reader's own
            # exception always wins over the after-read check.
            verify_snapshot_source_current(snapshot, deadline=scope_deadline)
        except (ValueError, RuntimeError) as exc:
            # Codex P2 (#1299): pre-yield failures still acquired the
            # capability; carry its identity so the consumer's failure
            # envelope can cite the exact snapshot that was acquired.
            # cast(Any, ...) keeps mypy happy (ValueError/RuntimeError have
            # no such attribute) without ruff rewriting a setattr back into
            # an attribute assignment.
            cast(Any, exc)._read_existing_identity = (
                snapshot.snapshot_id,
                snapshot.source_generation,
            )
            raise

        # Codex P2 (#1299): bound the reader's SQL work with the same
        # absolute deadline. SQLite's progress handler fires every 1000 VM
        # opcodes; returning nonzero aborts the running statement. The
        # post-yield deadline re-check below is the hard guarantee even when
        # a reader swallows the abort inside its own exception guards.
        def _deadline_breached() -> int:
            return int(_clock() >= scope_deadline)

        conn.set_progress_handler(_deadline_breached, 1_000)
        try:
            yield snapshot, conn
        finally:
            conn.set_progress_handler(None, 0)
        if _clock() >= scope_deadline:
            raise RuntimeError("INDEX_SNAPSHOT_DEADLINE")
        verify_snapshot_source_current(snapshot, deadline=scope_deadline)


def _unknown(reason: str) -> IndexSnapshot:
    return IndexSnapshot(None, None, None, None, "unknown", reason, None, 0)
