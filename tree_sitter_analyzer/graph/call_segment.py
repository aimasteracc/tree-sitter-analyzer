"""阶段 1a：默认关闭的 CALLS 段。

段在回填之后从同一份 SQLite 流式写出，父进程不留一张活过收尾的去重字典。
查询只在开关打开且清单为 complete、校验和在打开 generation 时通过时才读段。
开关关闭时不改查询结果，也不往回答信封加字段。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextvars import ContextVar
from pathlib import Path
from typing import Any, cast

_ENV = "TSA_CALL_SEGMENT"
_KINDS = ("calls", "references", "imports", "contains", "extends", "implements")
_SERVED: ContextVar[str | None] = ContextVar(
    "tsa_call_segment_served_from", default=None
)
_OPEN: dict[str, Any] = {}

_CHECKSUM_FILES = (
    "by_callee.jsonl",
    "by_caller.jsonl",
    "by_callee.index.json",
    "by_caller.index.json",
)

_COLUMNS = (
    "id",
    "source_node_id",
    "target_node_id",
    "kind",
    "line",
    "provenance",
    "metadata",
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


def enabled() -> bool:
    """开关。默认关。环境变量 TSA_CALL_SEGMENT=1 或 CLI --call-segment。"""
    return os.environ.get(_ENV, "") == "1"


def served_from() -> str | None:
    """本进程最近一次查询走了哪份存储。开关关闭时为 None，信封不加字段。"""
    return _SERVED.get()


def stamp_response(payload: dict[str, Any]) -> dict[str, Any]:
    """开关打开且本次查询已选定存储时，在信封上写 served_from。

    开关关闭或还没有查询时原样返回同一个字典。
    """
    origin = _SERVED.get()
    if not origin:
        return payload
    payload["served_from"] = origin
    return payload


def reset_open_cache() -> None:
    """测试用：丢掉已打开的段。"""
    _OPEN.clear()
    _SERVED.set(None)


def note_phase(stats: dict[str, Any], name: str) -> None:
    """开关打开时记下此刻的父进程 VmHWM（累计高水位，单位 KiB）。"""
    if not enabled():
        return
    phases = stats.setdefault("phase_vmhwm_kib", {})
    phases[name] = _vmhwm_kib()


def _vmhwm_kib() -> int:
    try:
        text = Path("/proc/self/status").read_text(encoding="utf-8")
    except OSError:
        return 0
    for line in text.splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1])
    return 0


class SegmentRow:
    """提供 row[列名]，给现有的边读取函数用。"""

    __slots__ = ("_data",)

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def __getitem__(self, key: str) -> Any:
        return self._data[key]


class Segment:
    """已通过校验的段。按被调用名或调用方名切片。"""

    def __init__(self, root: Path, manifest: dict[str, Any]) -> None:
        self.root = root
        self.manifest = manifest
        self._callee = _load_index(root / "by_callee.index.json")
        self._caller = _load_index(root / "by_caller.index.json")
        self._callee_file = (root / "by_callee.jsonl").open("rb")
        self._caller_file = (root / "by_caller.jsonl").open("rb")

    def rows_for_callee(self, names: list[str]) -> list[SegmentRow]:
        rows = _read_names(self._callee_file, self._callee, names)
        rows.sort(key=_order_key)
        return rows

    def rows_for_caller(self, names: list[str]) -> list[SegmentRow]:
        rows = _read_names(self._caller_file, self._caller, names)
        rows.sort(key=_order_key)
        return rows


def _order_key(row: SegmentRow) -> tuple[str, str, int]:
    line = row["line"]
    return (
        row["source_node_id"],
        row["target_node_id"],
        -1 if line is None else int(line),
    )


def _load_index(path: Path) -> dict[str, tuple[int, int]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    names = payload["names"]
    offsets = payload["offsets"]
    return {names[i]: (offsets[i], offsets[i + 1]) for i in range(len(names))}


def _read_names(
    handle: Any, index: dict[str, tuple[int, int]], names: list[str]
) -> list[SegmentRow]:
    rows: list[SegmentRow] = []
    for name in names:
        span = index.get(name)
        if span is None:
            continue
        start, end = span
        handle.seek(start)
        blob = handle.read(end - start)
        for line in blob.splitlines():
            if line:
                rows.append(SegmentRow(json.loads(line)))
    return rows


def rows_for_callee(
    conn: sqlite3.Connection, names: list[str]
) -> list[SegmentRow] | None:
    """段可用时返回这些被调用名的行；不可用时返回 None，调用方继续走 SQL。"""
    segment = _segment_for(conn)
    if segment is None:
        return None
    _SERVED.set("segment")
    return segment.rows_for_callee(names)


def rows_for_caller(
    conn: sqlite3.Connection, names: list[str]
) -> list[SegmentRow] | None:
    segment = _segment_for(conn)
    if segment is None:
        return None
    _SERVED.set("segment")
    return segment.rows_for_caller(names)


def segment_has_calls(conn: sqlite3.Connection) -> bool | None:
    """段可用时用清单上的 calls 计数。开关关闭或段不可用时返回 None。"""
    if not enabled():
        return None
    segment = _segment_for(conn)
    if segment is None:
        return None
    _SERVED.set("segment")
    return int(_kind_count(segment.manifest, "calls")) > 0


def _segment_for(conn: sqlite3.Connection) -> Segment | None:
    if not enabled():
        _SERVED.set(None)
        return None
    db_path = _db_path(conn)
    if db_path is None:
        _SERVED.set("sqlite")
        return None
    key = str(db_path)
    if key in _OPEN:
        segment = cast(Segment | None, _OPEN[key])
        if segment is None:
            _SERVED.set("sqlite")
        return segment
    segment = _open(db_path)
    _OPEN[key] = segment
    if segment is None:
        _SERVED.set("sqlite")
    return segment


def _segment_root(db_path: str) -> Path:
    """官方 ``index.db`` 的段目录仍叫 call-segment。其它文件名各自一个目录。"""
    path = Path(db_path)
    directory = (
        "call-segment" if path.name == "index.db" else f"call-segment-{path.name}"
    )
    return path.parent / directory


def _open(db_path: str) -> Segment | None:
    root = _segment_root(db_path)
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("state") != "complete":
            return None
        if manifest.get("generation_id") != Path(db_path).parent.name:
            return None
        recorded = manifest.get("database_file")
        if recorded is not None and recorded != Path(db_path).name:
            return None
        if not _checksums_match(root, manifest):
            return None
        return Segment(root, manifest)
    except (OSError, json.JSONDecodeError, KeyError, IndexError, TypeError):
        return None


def on_index_finished(cache: Any, stats: dict[str, Any], *, force: bool) -> None:
    """完整重建结束后写段。增量把已有段标成 stale，不往旧段追加。

    开关关闭时不写新段，但已有的 complete 段必须标成 stale。否则同一份库
    被原地更新之后，再次打开开关会读到旧边。
    """
    conn = cache._get_conn()
    db_path = _db_path(conn)
    if not enabled():
        if db_path is not None:
            _mark_stale(db_path)
            _OPEN.pop(db_path, None)
        return
    if db_path is None:
        return
    if not force:
        _mark_stale(db_path)
        _OPEN.pop(db_path, None)
        return
    try:
        build(conn, db_path, int(stats.get("extracted_call_sites") or 0), stats)
    except Exception:
        _write_manifest(
            _segment_root(db_path),
            {"state": "failed", "generation_id": Path(db_path).parent.name},
        )
        stats["backfill_errors"] = int(stats.get("backfill_errors") or 0) + 1
        raise
    finally:
        note_phase(stats, "finish")
        _OPEN.pop(db_path, None)


def build(
    conn: sqlite3.Connection,
    db_path: str,
    extracted_call_sites: int,
    stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """从当前库的 calls 行写出段。expected_calls 是折叠后的行数。"""
    root = _segment_root(db_path)
    root.mkdir(parents=True, exist_ok=True)
    official = root / "manifest.json"
    if official.exists():
        official.unlink()
    _OPEN.pop(db_path, None)
    by_callee = _write_group(
        conn,
        root / "by_callee.jsonl",
        root / "by_callee.index.json",
        "callee_name",
        "ORDER BY callee_name, source_node_id, target_node_id, line",
    )
    by_caller = _write_group(
        conn,
        root / "by_caller.jsonl",
        root / "by_caller.index.json",
        "caller_name",
        "ORDER BY caller_name, source_node_id, target_node_id, line",
    )
    if by_callee != by_caller:
        if stats is not None:
            stats["certification_errors"] = (
                int(stats.get("certification_errors") or 0) + 1
            )
            stats["scope_complete"] = False
        _write_manifest(
            root, {"state": "failed", "generation_id": Path(db_path).parent.name}
        )
        raise RuntimeError("forward call count does not equal reverse call count")
    expected = by_callee
    if extracted_call_sites > 0 and expected == 0:
        if stats is not None:
            stats["certification_errors"] = (
                int(stats.get("certification_errors") or 0) + 1
            )
            stats["scope_complete"] = False
        _write_manifest(
            root, {"state": "failed", "generation_id": Path(db_path).parent.name}
        )
        raise RuntimeError("extracted call sites exist but the calls table is empty")
    kind_counts = _kind_counts(conn)
    receipt = {
        "extracted_call_sites": extracted_call_sites,
        "expected_calls": expected,
    }
    (root / "receipt.json").write_text(
        json.dumps(receipt, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    checksums = {name: _sha256(root / name) for name in _CHECKSUM_FILES}
    manifest = {
        "state": "complete",
        "generation_id": Path(db_path).parent.name,
        "database_file": Path(db_path).name,
        "checksum": checksums["by_callee.jsonl"],
        "checksums": checksums,
        "extracted_call_sites": extracted_call_sites,
        "expected_calls": expected,
        "kinds": [
            {
                "kind": kind,
                "store": "segment" if kind == "calls" else "sqlite",
                "count": expected if kind == "calls" else kind_counts.get(kind, 0),
            }
            for kind in _KINDS
        ],
    }
    _write_manifest(root, manifest)
    return manifest


def _write_group(
    conn: sqlite3.Connection,
    jsonl_path: Path,
    index_path: Path,
    column: str,
    order_sql: str,
) -> int:
    names: list[str] = []
    offsets: list[int] = []
    current: str | None = None
    count = 0
    sql = f"SELECT {', '.join(_COLUMNS)} FROM edges WHERE kind = 'calls' {order_sql}"
    with jsonl_path.open("wb") as handle:
        for row in conn.execute(sql):
            payload = _payload(row)
            name = payload[column]
            if name != current:
                names.append(name)
                offsets.append(handle.tell())
                current = name
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(
                "utf-8"
            )
            handle.write(encoded)
            handle.write(b"\n")
            count += 1
        offsets.append(handle.tell())
        handle.flush()
        os.fsync(handle.fileno())
    _atomic_json(index_path, {"names": names, "offsets": offsets})
    return count


def _payload(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
    values = tuple(row)
    payload: dict[str, Any] = {}
    for key, value in zip(_COLUMNS, values, strict=True):
        if key == "metadata" and not value:
            value = "{}"
        payload[key] = value
    return payload


def _kind_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT kind, COUNT(*) FROM edges GROUP BY kind")
    return {str(kind): int(count) for kind, count in rows}


def _kind_count(manifest: dict[str, Any], kind: str) -> int:
    for item in manifest.get("kinds") or []:
        if item.get("kind") == kind:
            return int(item.get("count") or 0)
    return 0


def _mark_stale(db_path: str) -> None:
    root = _segment_root(db_path)
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        return
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if manifest.get("state") != "complete":
        return
    manifest["state"] = "stale"
    _write_manifest(root, manifest)


def _write_manifest(root: Path, manifest: dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _atomic_json(root / "manifest.json", manifest)


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _checksums_match(root: Path, manifest: dict[str, Any]) -> bool:
    """查询会读的四个文件都要对上清单。旧清单只有 by_callee 的一枚校验和。"""
    recorded = manifest.get("checksums")
    names = _CHECKSUM_FILES if isinstance(recorded, dict) else ("by_callee.jsonl",)
    actual = {name: _sha256(root / name) for name in names}
    if actual["by_callee.jsonl"] != manifest.get("checksum"):
        return False
    if isinstance(recorded, dict):
        return all(actual[name] == recorded.get(name) for name in _CHECKSUM_FILES)
    return True


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _db_path(conn: sqlite3.Connection) -> str | None:
    # 认证查询用的是内存副本。路径由快照注册表按连接身份记住。
    from ..index_snapshot_registry import segment_source_database

    stamped = segment_source_database(conn)
    if stamped:
        return stamped
    rows = conn.execute("PRAGMA database_list").fetchall()
    for row in rows:
        name = row[1]
        path = row[2]
        if name == "main" and path:
            return str(path)
    return None


def read_state(root: Path) -> str:
    """没有正式清单时，半成品目录是 building，否则是 not_built。"""
    manifest_path = root / "manifest.json"
    if manifest_path.is_file():
        try:
            return str(
                json.loads(manifest_path.read_text(encoding="utf-8")).get("state")
            )
        except (OSError, json.JSONDecodeError):
            return "failed"
    if root.exists():
        return "building"
    return "not_built"
