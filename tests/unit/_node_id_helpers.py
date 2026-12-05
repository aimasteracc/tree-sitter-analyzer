"""测试里读写 ``edges`` 节点 id 的统一入口。

#2071 起，节点 id 里的路径以 ``#id`` 存储（``#12:Name:3``、``file:#12``），路径正文在
``path_ids`` 表。直接拿路径形式的节点 id 去 SQL 里比较会一条都查不到；白盒断言一律经过
这里：``stored_node_id`` 把路径形式换成库里的存储形式，``logical_node_id`` 把读出来的值
换回路径。解码失败时 token 原样返回，断言照样会失败，不会被悄悄放过。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from tree_sitter_analyzer.graph.path_ids import decode_node_id, encode_node_id


def stored_node_id(conn: sqlite3.Connection, node_id: str) -> str:
    """路径形式的节点 id 在库里的存储形式；没登记的路径保持原样。"""
    return encode_node_id(conn, node_id, create=False)


def logical_node_id(conn: sqlite3.Connection, stored: Any) -> str:
    """从库里读出的节点 id 换回路径形式。"""
    return decode_node_id(conn, str(stored))
