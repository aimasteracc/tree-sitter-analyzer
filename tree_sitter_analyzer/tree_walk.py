"""先序遍历语法树，用显式栈，不随嵌套深度占用 Python 调用栈。"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any


def walk_preorder(node: Any) -> Iterator[Any]:
    """先序、从左到右。子节点逆序入栈，弹出顺序与「先处理自己、再递归子节点」相同。"""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        children = getattr(current, "children", None)
        if not children:
            continue
        for child in reversed(children):
            stack.append(child)


def count_nodes(node: Any) -> int:
    """数一棵树的节点。``children`` 只接受 list / tuple，避免把异步 mock 属性推进栈。"""
    if node is None:
        return 0
    count = 0
    stack = [node]
    while stack:
        current = stack.pop()
        count += 1
        children = getattr(current, "children", None)
        if isinstance(children, (list, tuple)):
            stack.extend(children)
    return count
