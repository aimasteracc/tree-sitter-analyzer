"""Java 一跳视图的文件输入。目录只保留序号与摘要，按读到的类展开数据。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib
from collections import defaultdict
from typing import Any

from .graph.read_interrupt import raise_if_interrupted

_MAX_BYTES = 512 * 1024
_BATCH = 128
Manifest = dict[str, tuple[int, str]]


class JavaInputs:
    """复用正在遍历的符号行。每批用一次查询按原始顺序收集导入。"""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.pending: dict[str, list[dict[str, Any]]] = {}
        self.manifest: Manifest = {}
        conn.execute(
            "CREATE TABLE IF NOT EXISTS navigation_java_inputs(id INTEGER PRIMARY KEY,data BLOB)"
        )

    def add(self, path: str, symbols: list[dict[str, Any]]) -> None:
        # 与 JavaTypeIndex.register_class 和方法位置匹配读取的字段相同。
        self.pending[path] = [
            {
                k: s[k]
                for k in ("kind", "name", "parents", "superclass", "line", "class")
                if k in s
            }
            for s in symbols
            if s.get("kind") in ("class", "method", "function")
        ]
        if len(self.pending) >= _BATCH:
            self._flush()

    def _flush(self) -> None:
        marks = ",".join("?" for _ in self.pending)
        imports: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
        for path, module, name, star, line in self.conn.execute(
            "SELECT file_path,module_path,local_name,is_star,line FROM ast_imports "  # nosec B608
            f"WHERE file_path IN ({marks}) AND language='java' ORDER BY id",
            tuple(self.pending),
        ):
            imports[path].append((module, name, star, line))
        positions: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
        for path, name, line, symbol_id in self.conn.execute(
            "SELECT file_path,name,line,id FROM ast_symbol_rows "  # nosec B608
            f"WHERE file_path IN ({marks}) AND kind IN ('method','function') ORDER BY id",
            tuple(self.pending),
        ):
            positions[path].append((name, line, symbol_id))
        for path, symbols in self.pending.items():
            raw = json.dumps(
                [symbols, imports[path], positions[path]], separators=(",", ":")
            ).encode()
            if len(raw) > _MAX_BYTES:
                continue
            data = zlib.compress(raw, 1)
            ordinal = len(self.manifest) + 1
            self.conn.execute(
                "INSERT INTO navigation_java_inputs VALUES (?,?) "
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data WHERE data IS NOT excluded.data",
                (ordinal, data),
            )
            self.manifest[path] = (ordinal, hashlib.sha256(data).hexdigest())
        self.pending.clear()

    def finish(self) -> Manifest:
        if self.pending:
            self._flush()
        self.conn.execute(
            "DELETE FROM navigation_java_inputs WHERE id>?", (len(self.manifest),)
        )
        return self.manifest


def read_file(
    conn: sqlite3.Connection,
    entry: tuple[int, str] | None,
) -> tuple[list[dict[str, Any]], list[tuple[Any, ...]], list[tuple[Any, ...]]] | None:
    """旧版或损坏的文件输入退回主表。中断不能当作未命中。"""
    if entry is None:
        return None
    try:
        ordinal, expected = entry
        row = conn.execute(
            "SELECT data FROM navigation_java_inputs WHERE id=?", (ordinal,)
        ).fetchone()
        if row is None or hashlib.sha256(row[0]).hexdigest() != expected:
            return None
        decoder = zlib.decompressobj()
        raw = decoder.decompress(row[0], _MAX_BYTES + 1)
        if not decoder.eof or len(raw) > _MAX_BYTES:
            return None
        symbols, imports, positions = json.loads(raw)
        return symbols, imports, positions
    except sqlite3.Error as exc:
        raise_if_interrupted(exc)
        return None
    except (ValueError, TypeError, zlib.error):
        return None
