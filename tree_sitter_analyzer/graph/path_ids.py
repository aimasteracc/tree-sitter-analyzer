"""边节点 id 里的路径换成整数 ``#id``（#1993）。

``path_ids`` 保存路径正文。节点 id 写成 ``#id:name:line`` 或 ``file:#id``，
``module:`` 与 ``class:`` 不变。``edges.file_path`` 仍是真实路径，按文件
过滤的 SQL 不用改写。读路径只查找、不插入；没登记的 id 原样返回，旧行仍能对上。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from functools import partial

from .read_interrupt import raise_if_interrupted

PATH_IDS_DDL = (
    "CREATE TABLE IF NOT EXISTS path_ids ("
    "id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)"
)


def _is_token(path: str) -> bool:
    return len(path) > 1 and path[0] == "#" and path[1:].isdigit()


# 文件名无法标识 SQLite 事务或数据库实例。始终在调用者的连接上读取，
# 让索引查找遵守该连接的可见性、回滚与快照边界。
def intern_path(conn: sqlite3.Connection, path: str) -> str:
    """返回 ``#id``。空串与已经是 token 的值原样返回。"""
    if not path or _is_token(path):
        return path
    try:
        row = conn.execute("SELECT id FROM path_ids WHERE path = ?", (path,)).fetchone()
    except sqlite3.OperationalError as exc:
        raise_if_interrupted(exc)
        conn.execute(PATH_IDS_DDL)
        row = None
    if row is None:
        try:
            cur = conn.execute("INSERT INTO path_ids(path) VALUES (?)", (path,))
            fid = int(cur.lastrowid or 0)
        except sqlite3.IntegrityError:
            fid = int(
                conn.execute(
                    "SELECT id FROM path_ids WHERE path = ?", (path,)
                ).fetchone()[0]
            )
    else:
        fid = int(row[0])
    return f"#{fid}"


def token_for(conn: sqlite3.Connection, path: str) -> str | None:
    """已登记的 ``#id``。没登记则返回 None，不插入，也不建表。"""
    if not path:
        return None
    if _is_token(path):
        return path
    try:
        row = conn.execute("SELECT id FROM path_ids WHERE path = ?", (path,)).fetchone()
    except sqlite3.OperationalError as exc:
        raise_if_interrupted(exc)
        return None
    if row is None:
        return None
    fid = int(row[0])
    return f"#{fid}"


_MAX_BATCH_PATHS = 50_000
_MAX_BATCH_CHARS = 8_000_000


def load_batch_paths(conn: sqlite3.Connection) -> dict[int, str] | None:
    """当前连接的一次性路径表，超过预算或缺表时交回逐项读取。"""
    paths: dict[int, str] = {}
    chars = 0
    try:
        rows = conn.execute(
            "SELECT id, path FROM path_ids LIMIT ?", (_MAX_BATCH_PATHS + 1,)
        )
        for fid, path in rows:
            chars += len(path)
            if len(paths) >= _MAX_BATCH_PATHS or chars > _MAX_BATCH_CHARS:
                return None
            paths[int(fid)] = str(path)
    except sqlite3.OperationalError as exc:
        raise_if_interrupted(exc)
        return None
    return paths


def path_for_token(
    conn: sqlite3.Connection, token: str, *, paths: dict[int, str] | None = None
) -> str | None:
    if not _is_token(token):
        return None
    fid = int(token[1:])
    if paths is not None:
        return paths.get(fid)
    try:
        row = conn.execute("SELECT path FROM path_ids WHERE id = ?", (fid,)).fetchone()
    except sqlite3.OperationalError as exc:
        raise_if_interrupted(exc)
        return None
    if row is None:
        return None
    return str(row[0])


def _split(node_id: str) -> tuple[str, str, int | None]:
    """与 ``split_node_id`` 同一规则。名字里的冒号不再被当成路径。"""
    from .edge_store import split_node_id

    return split_node_id(node_id)


def encode_node_id(conn: sqlite3.Connection, node_id: str, *, create: bool) -> str:
    """把路径换成 ``#id``。``create=False`` 时没登记的路径保持原样。"""
    lookup = intern_path if create else token_for
    return encode_with_lookup(node_id, partial(lookup, conn))


def encode_with_lookup(node_id: str, lookup: Callable[[str], str | None]) -> str:
    """只替换路径号的查找方式，批次写入与单项读写共用同一编码规则。"""
    if not node_id or node_id.startswith(("module:", "class:")):
        return node_id
    if node_id.startswith("file:"):
        path = node_id[5:]
        if _is_token(path):
            return node_id
        token = lookup(path)
        return node_id if not token else f"file:{token}"
    if node_id.startswith("#"):
        head, sep, _tail = node_id[1:].partition(":")
        if sep and head.isdigit():
            return node_id
    from .edge_store import _encode_node_name, _encode_node_path

    path, name, line = _split(node_id)
    # 无行号的旧式单冒号尾段有歧义，保留原值。新名字已转义，旧限定名使用双冒号。
    if line is None and ":" in name:
        raw_name = node_id.removeprefix(_encode_node_path(path) + ":")
        if ":" in raw_name.replace("::", ""):
            return node_id
    if not path or _is_token(path):
        return node_id
    token = lookup(path)
    if not token:
        return node_id
    # split_node_id 会把 %3A 还原。写回时重新转义，才能和 symbol_node 的 id 相同。
    encoded = _encode_node_name(name)
    if line is None:
        return f"{token}:{encoded}" if encoded else token
    return f"{token}:{encoded}:{line}"


def decode_node_id(
    conn: sqlite3.Connection, node_id: str, *, paths: dict[int, str] | None = None
) -> str:
    """把 ``#id`` 换回路径。没有登记时原样返回。"""
    if not node_id or node_id.startswith(("module:", "class:")):
        return node_id
    if node_id.startswith("file:"):
        real = path_for_token(conn, node_id[5:], paths=paths)
        return node_id if real is None else f"file:{real}"
    if node_id.startswith("#"):
        head, sep, tail = node_id[1:].partition(":")
        if head.isdigit():
            real = path_for_token(conn, f"#{head}", paths=paths)
            if real is None:
                return node_id
            if not sep:
                return real
            # 路径写回 id 时重新转义，parse_node_id 才能把冒号还回路径。
            from .edge_store import _encode_node_path

            return f"{_encode_node_path(real)}:{tail}"
    return node_id
