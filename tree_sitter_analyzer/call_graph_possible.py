"""调用图中的“可能边”：无法区分的同名候选（#1559 / #1560）。

精确答案（nav callers / callees）只使用确定的边；而安全 / 影响类消费者
（死代码、爆炸半径、风险评分、change-impact 的上游计数）必须**过近似**：
一个只经由接收者未知的调用（``x.publish()``）到达的方法，不能因为模糊候选
被丢弃就显示 0 个调用方——那会把判定翻成 SAFE，属于最糟糕的假绿。

因此模糊候选不进入 ``_callers`` / ``_callees``，而是记录在这里，并通过
``reachable_*`` / ``possible_*`` 接口提供给安全类消费者，输出中以
``match: "name_only"`` 标记。
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from heapq import merge
from operator import is_, itemgetter
from typing import TYPE_CHECKING, Any

from .call_graph_binding import ref_identity

if TYPE_CHECKING:
    from .call_graph import FunctionRef
    from .call_graph_store import EdgeRecord

#: 仅凭同名匹配得到的调用方 / 被调用方在输出中的标记值。
NAME_ONLY_MATCH = "name_only"


def has_shared_candidates(records: list[EdgeRecord], minimum: int) -> bool:
    """仅在发现重复宽列表时分组，限制探测占用，漏掉远距离重复只影响性能。"""
    # 滑动窗口对照中仅一对重复就能让分组峰值翻倍。按候选槽位加权，
    # 至少四分之一可省时才为整图建索引，短列表也计入总代价。
    slots = sum(len(r[2]) for r in records if r is not None)
    repeated = 0
    samples: dict[tuple[int, int, int], Sequence[FunctionRef]] = {}
    for record in records:
        if record is None or len(record[2]) < minimum:
            continue
        group = record[2]
        # 先用长度和首尾对象筛选，再逐项验证。只借用现存列表，不复制候选。
        key = len(group), id(group[0]), id(group[-1])
        previous = samples.get(key)
        if previous is group or (
            previous is not None and all(map(is_, previous, group))
        ):
            repeated += len(group)
            if 4 * repeated >= slots:
                return True
            continue
        if len(samples) >= 256:
            samples.clear()
        samples[key] = group
    return False


class CandidateLists(Mapping["FunctionRef", list["FunctionRef"]]):
    """前向查询按原顺序保留各调用点的候选列表。"""

    def __init__(self) -> None:
        self.sites: dict[FunctionRef, list[Sequence[FunctionRef]]] = {}

    def retained_elements(self) -> int:
        """按调用方、调用点引用及每组候选的容器和内容计数。"""
        count = len(self.sites)
        seen: set[int] = set()
        for groups in self.sites.values():
            count += len(groups)
            for group in groups:
                if id(group) not in seen:
                    seen.add(id(group))
                    count += 1 + len(group)
        return count

    def __iter__(self) -> Iterator[FunctionRef]:
        return iter(self.sites)

    def __len__(self) -> int:
        return len(self.sites)

    def __getitem__(self, key: FunctionRef) -> list[FunctionRef]:
        return [target for candidates in self.sites[key] for target in candidates]


class CandidateSites(Mapping["FunctionRef", list["FunctionRef"]]):
    """反向查询为每组候选保留一个有序的调用点序列。"""

    def __init__(self) -> None:
        self.streams: dict[FunctionRef, list[list[tuple[int, FunctionRef]]]] = {}

    def retained_elements(self) -> int:
        """反向键和索引项各算一项，每个序列只算一次，每个调用点含元组和两个字段。"""
        count = len(self.streams)
        seen: set[int] = set()
        for streams in self.streams.values():
            count += len(streams)
            for stream in streams:
                if id(stream) not in seen:
                    seen.add(id(stream))
                    count += 1 + 3 * len(stream)
        return count

    def __iter__(self) -> Iterator[FunctionRef]:
        return iter(self.streams)

    def __len__(self) -> int:
        return len(self.streams)

    def __getitem__(self, key: FunctionRef) -> list[FunctionRef]:
        streams = self.streams[key]
        if len(streams) == 1:
            return [caller for _, caller in streams[0]]
        # 候选列表里的重复目标也要保留对应次数的调用。
        return [caller for _, caller in merge(*streams, key=itemgetter(0))]


class PossibleEdgesMixin:
    """为 :class:`CallGraph` 提供可能边的存储与查询。"""

    if TYPE_CHECKING:
        _callers: dict[FunctionRef, list[FunctionRef]]
        _callees: dict[FunctionRef, list[FunctionRef]]

        def build(self) -> None: ...

        def _resolve_targets(
            self, func_name: str, file_path: str | None = None
        ) -> list[FunctionRef]: ...

    def _init_possible_edges(self) -> None:
        self._possible_callees: Mapping[FunctionRef, list[FunctionRef]] = {}
        self._possible_callers: Mapping[FunctionRef, list[FunctionRef]] = {}

    def _group_possible_edges(self, records: list[EdgeRecord]) -> None:
        """只在本次构图内共享有序候选，避免在不同快照间复用引用。"""
        forward, reverse = CandidateLists(), CandidateSites()
        groups: dict[tuple[int, ...], Sequence[FunctionRef]] = {}
        streams: dict[int, list[tuple[int, FunctionRef]]] = {}
        for ordinal, record in enumerate(records):
            if record is None or not record[2]:
                continue
            caller, certain, candidates, binding, line = record
            # 解码后的候选列表已经共享，避免逐调用点重复扫描。
            stream = streams.get(id(candidates))
            if stream is None:
                key = tuple(map(id, candidates))
                shared = groups.setdefault(key, candidates)
                if shared is candidates:
                    stream = streams[id(shared)] = []
                    for target in shared:
                        reverse.streams.setdefault(target, []).append(stream)
                else:
                    stream = streams[id(shared)]
                    records[ordinal] = (caller, certain, shared, binding, line)
                    candidates = shared
            stream.append((ordinal, caller))
            forward.sites.setdefault(caller, []).append(candidates)
        self._possible_callees = forward
        self._possible_callers = reverse

    def reachable_callee_refs_of(self, func: FunctionRef) -> list[FunctionRef]:
        """确定的被调用方加上模糊候选；供死代码 / 爆炸半径过近似使用。"""
        self.build()
        return [*self._callees.get(func, []), *self._possible_callees.get(func, [])]

    def reachable_caller_refs_of(self, func: FunctionRef) -> list[FunctionRef]:
        """确定的调用方加上仅同名匹配的调用方；供影响 / 风险过近似使用。"""
        self.build()
        return [*self._callers.get(func, []), *self._possible_callers.get(func, [])]

    def possible_caller_refs_of(self, func: FunctionRef) -> list[FunctionRef]:
        """只经由同名匹配到达 ``func`` 的调用方（不含已确定的调用方）。"""
        self.build()
        certain = set(self._callers.get(func, []))
        seen: set[FunctionRef] = set()
        result: list[FunctionRef] = []
        for caller in self._possible_callers.get(func, []):
            if caller not in certain and caller not in seen:
                seen.add(caller)
                result.append(caller)
        # 边的读取顺序随平台 / SQLite 而异，按位置排序保证输出确定。
        return sorted(result, key=lambda ref: (ref.file_path, ref.start_line, ref.name))

    def possible_callers_of(
        self, func_name: str, file_path: str | None = None
    ) -> list[dict[str, Any]]:
        """``callers_of`` 的过近似补集：仅同名匹配的调用方，带 ``match`` 标记。"""
        self.build()
        seen: set[tuple[str, str, int]] = set()
        result: list[dict[str, Any]] = []
        for target in self._resolve_targets(func_name, file_path):
            for caller in self.possible_caller_refs_of(target):
                # #1596：过近似一侧同样不得合并同名调用方。
                key = ref_identity(caller)
                if key not in seen:
                    seen.add(key)
                    result.append({**caller.to_dict(), "match": NAME_ONLY_MATCH})
        return result
