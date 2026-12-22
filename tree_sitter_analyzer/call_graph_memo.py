"""按构图输入的内容摘要复用已构建的内存调用图（#1657）。

#1651 之后，刷新索引后的第一次 ``nav callers`` 仍需 5–11 s：``index_identity``
随新 generation 变化，内存调用图被丢弃，``CachedCallGraph._build_from_cache``
重新解析约 18.5 万条边。无变化的刷新会发布一个内容完全相同的新 generation，
这正是最常见、也最该省掉的情形。

复用规则（RFC-0030：路径与 generation 都不是新鲜度证据）：

1. 键是本次构图**实际消费的数据**的摘要：``get_call_edges`` / ``get_functions`` /
   ``get_imports`` 返回的行，以及包再导出绑定与子类索引加载到的证据。构图是这些
   输入的确定性函数，输入逐字节相同则构出的图相同。
2. generation id、库路径、``indexed_at`` 都不进入键：内容相同的新 generation
   命中，内容不同的同一 generation 不命中。
3. 摘要按读取顺序计算，顺序不同即视为不同输入（列表顺序影响答案顺序）。
   序列化的偶然差异只会造成未命中（多一次重建），不会造成误命中。
4. 只保存每个项目根最近一次构图的状态，并限制项目根数量，内存上限约为一张图。

这里只负责摘要与存取；身份绑定（``index_bound_graph`` 与 relation mixin，
#1564 / #1610 / #1611 / #1613）照旧决定何时新建图对象，新建的图在构建时才查询
本记忆。
"""

from __future__ import annotations

import dataclasses
import hashlib
import marshal
import os
import pickle  # nosec B403 — 只序列化本进程读出的数据用于摘要，从不反序列化。
import threading
from collections import OrderedDict
from typing import Any

from .call_graph_possible import CandidateLists, CandidateSites

#: marshal 格式版本：0 不含引用 / 驻留标记（版本 ≥3 会按引用计数写引用标记）。
_MARSHAL_VERSION = 0
#: 大列表每块的行数（调用边约 18.7 万行，分块后每块的字节副本只有数 MB）。
_CHUNK_ROWS = 8192
#: 记忆保存的项目根个数上限（每个根只保留最近一次构图）。
_MAX_ROOTS = 4
#: RFC-0043 §4：所有项目根的图状态合计的估算字节上限（MiB），环境变量覆盖。
GRAPH_MB_ENV = "TSA_RESIDENT_GRAPH_MB"
DEFAULT_GRAPH_MB = 256
#: 估算用：图状态中每个元素（容器条目）的字节数。7 个基准仓库实测保留内存为
#: 每元素 54–155 字节（RFC-0043 §4），取 200 作为预算权重。不同容器的实际占用需单独测量。
BYTES_PER_ELEMENT = 200

_LOCK = threading.Lock()
#: 项目根 -> (输入摘要, 构建完成的图状态)。
_MEMO: OrderedDict[str, tuple[str, dict[str, Any]]] = OrderedDict()
#: #1723：项目根 -> 当前状态的其他键（增量结果先按版本键存入，再补登输入摘要）。
_EXTRA_KEYS: dict[str, set[str]] = {}
#: RFC-0043 §4：项目根 -> 其图状态的估算字节数。
_SIZES: dict[str, int] = {}


def budget_bytes() -> int:
    """图状态合计的字节上限；``TSA_RESIDENT_GRAPH_MB`` 不是正整数时取默认值。"""
    raw = os.environ.get(GRAPH_MB_ENV, "").strip()
    try:
        megabytes = int(raw) if raw else DEFAULT_GRAPH_MB
    except ValueError:
        megabytes = DEFAULT_GRAPH_MB
    if megabytes <= 0:
        megabytes = DEFAULT_GRAPH_MB
    return megabytes * 1024 * 1024


def estimate_state_bytes(state: dict[str, Any]) -> int:
    """图状态的估算字节数：容器条目数（嵌套一层）乘以 :data:`BYTES_PER_ELEMENT`。

    构图状态由按名分组的字典与列表组成；条目数与保留内存近似成正比。只数到
    第二层。共享候选按实际存储的索引、组和调用点计数，不展开邻接表。
    """
    elements = 0
    counted: set[int] = set()
    for value in state.values():
        elements += 1
        if isinstance(value, CandidateLists | CandidateSites):
            if id(value) not in counted:
                counted.add(id(value))
                elements += value.retained_elements()
        elif isinstance(value, dict):
            elements += len(value)
            for inner in value.values():
                if isinstance(inner, list | tuple | set | frozenset | dict):
                    elements += len(inner)
        elif isinstance(value, list | tuple | set | frozenset):
            elements += len(value)
    return elements * BYTES_PER_ELEMENT


def stats() -> dict[str, Any]:
    """各项目根的估算字节数、合计与上限（诊断与测试）。"""
    with _LOCK:
        sizes = {root: _SIZES.get(root, 0) for root in _MEMO}
    return {"roots": sizes, "bytes": sum(sizes.values()), "budget": budget_bytes()}


def _evict_over_budget(keep: str) -> None:
    """在锁内调用：按最久未用的顺序逐出其他项目根，直到数量与字节都在上限内。

    刚存入的根（``keep``）从不逐出：单个根即使超出上限也照旧保留，内存上限仍
    约为一张图（与引入预算前相同）；预算只约束多个根同时驻留。正在使用某个
    状态的请求持有它的引用，逐出只是让记忆不再命中，从不影响进行中的答案。
    """
    budget = budget_bytes()
    while len(_MEMO) > 1:
        total = sum(_SIZES.get(root, 0) for root in _MEMO)
        if len(_MEMO) <= _MAX_ROOTS and total <= budget:
            return
        victim = next(root for root in _MEMO if root != keep)
        _MEMO.pop(victim)
        _EXTRA_KEYS.pop(victim, None)
        _SIZES.pop(victim, None)


def stable_form(value: Any) -> Any:
    """``value`` 的跨进程稳定表示（#1675），供摘要使用。

    字符串哈希按进程随机化，集合的迭代顺序（因而 marshal / pickle 的字节）在
    进程间不同；同一内容在新进程里会算出另一个摘要。这里把集合按元素的
    marshal 字节排序，数据类展开为 (类名, 字段) 元组，其余容器保持原有顺序
    （字典与列表的顺序来自读库顺序，本身就是输入的一部分）。结果只含内建
    类型，摘要因此也走 marshal 快路径。无法表示的值原样返回（摘要随之退回
    pickle，最多造成未命中）。
    """
    results: list[Any] = []
    pending: list[tuple[Any, tuple[Any, ...] | None]] = [(value, None)]
    while pending:
        current, state = pending.pop()
        if state is None:
            if isinstance(current, set | frozenset):
                items = list(current)
                pending.append((current, ("set", len(items))))
                for item in reversed(items):
                    pending.append((item, None))
                continue
            if isinstance(current, dict):
                pairs = list(current.items())
                pending.append((current, ("dict", len(pairs))))
                for key, item in reversed(pairs):
                    pending.append((item, None))
                    pending.append((key, None))
                continue
            if isinstance(current, list | tuple):
                pending.append((current, ("seq", len(current), type(current).__name__)))
                for item in reversed(current):
                    pending.append((item, None))
                continue
            if dataclasses.is_dataclass(current) and not isinstance(current, type):
                fields = list(dataclasses.fields(current))
                pending.append(
                    (
                        current,
                        (
                            "dc",
                            len(fields),
                            type(current).__qualname__,
                            tuple(field.name for field in fields),
                        ),
                    )
                )
                for field in reversed(fields):
                    pending.append((getattr(current, field.name), None))
                continue
            results.append(current)
            continue
        kind = state[0]
        count = int(state[1])
        if kind == "dict":
            width = count * 2
            flat = results[-width:] if width else []
            if width:
                del results[-width:]
            results.append(
                ("dict", [(flat[i], flat[i + 1]) for i in range(0, width, 2)])
            )
            continue
        built = results[-count:] if count else []
        if count:
            del results[-count:]
        if kind == "set":
            try:
                results.append(("set", sorted(built, key=_order_key)))
            except ValueError:
                results.append(current)
            continue
        if kind == "seq":
            results.append((state[2], built))
            continue
        results.append((state[2], list(zip(state[3], built, strict=True))))
    return results[-1]


def _order_key(item: Any) -> bytes:
    return marshal.dumps(item, _MARSHAL_VERSION)


def input_digest(*parts: Any) -> str | None:
    """构图输入的内容摘要；无法序列化时返回 None（不记忆、照常构建）。

    每个部分单独序列化并带上长度与序列化器标记，拼接无二义。``marshal`` 只接受
    内建类型，比 pickle 快约 3 倍（18.7 万条边约 0.2 s）；含数据类的部分（包再导出
    绑定证据）退回 pickle。两者都可无损还原，所以字节相同即内容相同；同一内容
    偶然序列化出不同字节只会造成未命中。
    """
    hasher = hashlib.blake2b(digest_size=32)
    for part in parts:
        if isinstance(part, list) and len(part) > _CHUNK_ROWS:
            # 大列表分块序列化：峰值内存只多一个块，而不是整份边数据的字节副本。
            hasher.update(b"L" + len(part).to_bytes(8, "big"))
            for start in range(0, len(part), _CHUNK_ROWS):
                if not _feed(hasher, part[start : start + _CHUNK_ROWS]):
                    return None
        elif not _feed(hasher, part):
            return None
    return hasher.hexdigest()


def _feed(hasher: Any, part: Any) -> bool:
    """写入 ``标记 + 长度 + 字节``；标记决定结构，前缀无二义。"""
    encoded = _encode(part)
    if encoded is None:
        return False
    tag, payload = encoded
    hasher.update(tag + len(payload).to_bytes(8, "big"))
    hasher.update(payload)
    return True


def _encode(part: Any) -> tuple[bytes, bytes] | None:
    try:
        # 版本 0：不写对象引用标记与驻留标记，字节只取决于值，不取决于引用计数。
        return b"m", marshal.dumps(part, _MARSHAL_VERSION)
    except ValueError:
        pass
    try:
        return b"p", pickle.dumps(part, protocol=pickle.HIGHEST_PROTOCOL)
    except (pickle.PicklingError, TypeError, AttributeError, RecursionError):
        return None


def lookup(root: str, digest: str) -> dict[str, Any] | None:
    """摘要相同时返回已构建的图状态，否则 None。"""
    with _LOCK:
        entry = _MEMO.get(root)
        if entry is None or (
            entry[0] != digest and digest not in _EXTRA_KEYS.get(root, ())
        ):
            return None
        _MEMO.move_to_end(root)
        return entry[1]


def latest(root: str) -> dict[str, Any] | None:
    """#1723：`root` 最近一次构图的状态（不论摘要）；供发布后的增量更新作为基础。"""
    with _LOCK:
        entry = _MEMO.get(root)
        return entry[1] if entry is not None else None


def store(root: str, digest: str, state: dict[str, Any]) -> None:
    """记录 ``root`` 最近一次构图；同根的旧状态被替换。"""
    size = estimate_state_bytes(state)
    with _LOCK:
        _MEMO[root] = (digest, state)
        _SIZES[root] = size
        _EXTRA_KEYS.pop(root, None)
        _MEMO.move_to_end(root)
        _evict_over_budget(root)


#: #1708：正在构建的图：(项目根, 输入摘要) -> 构建完成时置位的事件。
_INFLIGHT: dict[tuple[str, str], threading.Event] = {}


def claim(root: str, digest: str) -> threading.Event | None:
    """为 ``(root, digest)`` 认领一次构建。

    返回 ``None`` 表示由调用方构建（完成或放弃时必须调用 :func:`release`）；
    返回事件表示同一输入的构建已在进行（例如发布后的后台预构图），调用方应等待
    该事件，再按同一摘要 :func:`lookup`。摘要不同（另一个版本的输入）互不等待。
    """
    with _LOCK:
        event = _INFLIGHT.get((root, digest))
        if event is not None:
            return event
        _INFLIGHT[(root, digest)] = threading.Event()
        return None


def release(root: str, digest: str) -> None:
    """结束 :func:`claim` 认领的构建（成功与否），唤醒等待者。"""
    with _LOCK:
        event = _INFLIGHT.pop((root, digest), None)
    if event is not None:
        event.set()


def add_key(root: str, state: dict[str, Any], digest: str) -> bool:
    """#1723：为 ``root`` 当前的图状态再登记一个键（增量结果补算出的输入摘要）。

    只在 ``state`` 仍是当前状态时登记并返回 True；之后按任一键都能取到它。
    """
    with _LOCK:
        entry = _MEMO.get(root)
        if entry is None or entry[1] is not state:
            return False
        _EXTRA_KEYS.setdefault(root, set()).add(digest)
        return True


def discard(root: str) -> None:
    """丢弃 ``root`` 的记忆（输入已变、即将重建时调用）。"""
    with _LOCK:
        _MEMO.pop(root, None)
        _EXTRA_KEYS.pop(root, None)
        _SIZES.pop(root, None)


def clear() -> None:
    """清空记忆（测试与项目根切换后的显式释放）。"""
    with _LOCK:
        _MEMO.clear()
        _EXTRA_KEYS.clear()
        _SIZES.clear()
