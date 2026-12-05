"""边节点 id 里的路径换成整数 ``#id``（#1993）。

``path_ids`` 保存路径正文。节点 id 写成 ``#id:name:line`` 或 ``file:#id``，
``module:`` 与 ``class:`` 不变。``edges.file_path`` 仍是真实路径，按文件
过滤的 SQL 不用改写。读路径只查找、不插入；没登记的 id 原样返回，旧行仍能对上。
"""

from __future__ import annotations

import sqlite3

PATH_IDS_DDL = (
    "CREATE TABLE IF NOT EXISTS path_ids ("
    "id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)"
)


def _is_token(path: str) -> bool:
    return len(path) > 1 and path[0] == "#" and path[1:].isdigit()


def _is_interrupt(exc: sqlite3.OperationalError) -> bool:
    """读取被期限中断（``interrupted``）。

    这种错误必须原样抛出。当成“没登记”返回 ``None`` 会让调用方把 ``#id`` 当成路径继续用，
    一次没读完的查询就成了看似完整的答案（#1873）。
    """
    return "interrupted" in str(exc)


def _file_key(conn: sqlite3.Connection) -> str | None:
    """磁盘库按文件名缓存。内存库不缓存：连接不能挂属性，id 关闭后会被复用。"""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
    except sqlite3.OperationalError as exc:
        if _is_interrupt(exc):
            raise
        return None
    name = str(row[2] or "") if row is not None else ""
    return name or None


# (文件, 路径) -> id，以及 (文件, id) -> 路径。只服务磁盘上的同一份库。
_ID_BY_PATH: dict[tuple[str, str], int] = {}
_PATH_BY_ID: dict[tuple[str, int], str] = {}


def _remember(key: str, path: str, fid: int) -> None:
    _ID_BY_PATH[(key, path)] = fid
    _PATH_BY_ID[(key, fid)] = path


def intern_path(conn: sqlite3.Connection, path: str) -> str:
    """返回 ``#id``。空串与已经是 token 的值原样返回。"""
    if not path or _is_token(path):
        return path
    key = _file_key(conn)
    if key is not None:
        fid = _ID_BY_PATH.get((key, path))
        if fid is not None:
            return f"#{fid}"
    try:
        row = conn.execute("SELECT id FROM path_ids WHERE path = ?", (path,)).fetchone()
    except sqlite3.OperationalError as exc:
        if _is_interrupt(exc):
            raise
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
    if key is not None:
        _remember(key, path, fid)
    return f"#{fid}"


def token_for(conn: sqlite3.Connection, path: str) -> str | None:
    """已登记的 ``#id``。没登记则返回 None，不插入，也不建表。"""
    if not path:
        return None
    if _is_token(path):
        return path
    key = _file_key(conn)
    if key is not None:
        fid = _ID_BY_PATH.get((key, path))
        if fid is not None:
            return f"#{fid}"
    try:
        row = conn.execute("SELECT id FROM path_ids WHERE path = ?", (path,)).fetchone()
    except sqlite3.OperationalError as exc:
        if _is_interrupt(exc):
            raise
        return None
    if row is None:
        return None
    fid = int(row[0])
    if key is not None:
        _remember(key, path, fid)
    return f"#{fid}"


def path_for_token(conn: sqlite3.Connection, token: str) -> str | None:
    if not _is_token(token):
        return None
    fid = int(token[1:])
    key = _file_key(conn)
    if key is not None:
        found = _PATH_BY_ID.get((key, fid))
        if found is not None:
            return found
    try:
        row = conn.execute("SELECT path FROM path_ids WHERE id = ?", (fid,)).fetchone()
    except sqlite3.OperationalError as exc:
        if _is_interrupt(exc):
            raise
        return None
    if row is None:
        return None
    path = str(row[0])
    if key is not None:
        _remember(key, path, fid)
    return path


def _split(node_id: str) -> tuple[str, str, int | None]:
    parts = node_id.rsplit(":", 2)
    if len(parts) == 3:
        try:
            return parts[0], parts[1], int(parts[2])
        except ValueError:
            pass
    if ":" in node_id:
        path, name = node_id.rsplit(":", 1)
        return path, name, None
    return "", node_id, None


def encode_node_id(conn: sqlite3.Connection, node_id: str, *, create: bool) -> str:
    """把路径换成 ``#id``。``create=False`` 时没登记的路径保持原样。"""
    if not node_id or node_id.startswith(("module:", "class:")):
        return node_id
    if node_id.startswith("file:"):
        path = node_id[5:]
        if _is_token(path):
            return node_id
        token = intern_path(conn, path) if create else token_for(conn, path)
        return node_id if not token else f"file:{token}"
    if node_id.startswith("#"):
        head, sep, _tail = node_id[1:].partition(":")
        if sep and head.isdigit():
            return node_id
    path, name, line = _split(node_id)
    if not path or _is_token(path):
        return node_id
    token = intern_path(conn, path) if create else token_for(conn, path)
    if not token:
        return node_id
    if line is None:
        return f"{token}:{name}" if name else token
    return f"{token}:{name}:{line}"


def decode_node_id(conn: sqlite3.Connection, node_id: str) -> str:
    """把 ``#id`` 换回路径。没有登记时原样返回。"""
    if not node_id or node_id.startswith(("module:", "class:")):
        return node_id
    if node_id.startswith("file:"):
        real = path_for_token(conn, node_id[5:])
        return node_id if real is None else f"file:{real}"
    if node_id.startswith("#"):
        head, sep, tail = node_id[1:].partition(":")
        if head.isdigit():
            real = path_for_token(conn, f"#{head}")
            if real is None:
                return node_id
            return f"{real}:{tail}" if sep else real
    return node_id
