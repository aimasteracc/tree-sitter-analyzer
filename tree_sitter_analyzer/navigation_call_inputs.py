"""已发布目录中的逐文件调用输入。只编码原始信息，分类规则仍在读取时执行。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib
from collections.abc import Iterable
from typing import Any

from .graph.edge_store import SiteInput, classify_sites, site_inputs
from .graph.read_interrupt import raise_if_interrupted
from .navigation_java_inputs import Manifest

_MAX_BYTES = 1024 * 1024
_MAX_ROWS = 16384


def build(conn: sqlite3.Connection, paths: Iterable[str]) -> Manifest:
    """按文件写入且复用未变化的块。超限的文件始终由主表回答。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS navigation_call_inputs(id INTEGER PRIMARY KEY,data BLOB)"
    )
    manifest: Manifest = {}
    for path in paths:
        rows: list[SiteInput] = []
        for item in site_inputs(conn, path):
            if len(rows) == _MAX_ROWS:
                break
            rows.append(item)
        else:
            raw = json.dumps(rows, separators=(",", ":")).encode()
            if len(raw) > _MAX_BYTES:
                continue
            data = zlib.compress(raw, 1)
            ordinal = len(manifest) + 1
            conn.execute(
                "INSERT INTO navigation_call_inputs VALUES (?,?) "
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data WHERE data IS NOT excluded.data",
                (ordinal, data),
            )
            manifest[path] = (ordinal, hashlib.sha256(data).hexdigest())
    conn.execute("DELETE FROM navigation_call_inputs WHERE id>?", (len(manifest),))
    return manifest


def read(
    conn: sqlite3.Connection, path: str, entry: tuple[int, str] | None
) -> list[dict[str, Any]] | None:
    """摘要由同一代目录保护。缺失或损坏不能当作没有调用点。"""
    if entry is None:
        return None
    try:
        ordinal, expected = entry
        row = conn.execute(
            "SELECT data FROM navigation_call_inputs WHERE id=?", (ordinal,)
        ).fetchone()
        if row is None or hashlib.sha256(row[0]).hexdigest() != expected:
            return None
        decoder = zlib.decompressobj()
        raw = decoder.decompress(row[0], _MAX_BYTES + 1)
        if not decoder.eof or len(raw) > _MAX_BYTES:
            return None
        return classify_sites(path, json.loads(raw))
    except sqlite3.Error as exc:
        raise_if_interrupted(exc)
        return None
    except (ValueError, TypeError, zlib.error):
        return None
