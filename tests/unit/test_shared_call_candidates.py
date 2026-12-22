"""#2081：共享候选列表时保留调用顺序和重复项。"""

from collections import defaultdict

import pytest

from tree_sitter_analyzer import call_graph_store
from tree_sitter_analyzer.call_graph import CachedCallGraph, FunctionRef


def _ref(i):
    return FunctionRef(f"t{i}.java", "get", 2, "java")


def test_grouped_adjacency_preserves_order_and_duplicate_sites(tmp_path):
    graph = CachedCallGraph(str(tmp_path))
    graph._built = True
    a, b, c = (_ref(i) for i in range(3))
    targets = [_ref(i) for i in range(3, 23)]
    other = FunctionRef("t3.java", "get", 2, "java", "Other", 12)
    assert targets[0] == other
    groups = [targets, targets[1:] + targets[:2], [other, *targets[1:]]]
    records = [None, (a, [targets[0]], [], None, 12)]
    incoming = defaultdict(list)
    outgoing = defaultdict(list)
    for i in range(60):
        caller = [a, c, b, b][i % 4]
        candidates = list(groups[i % 3])
        records.append((caller, [], candidates, None, i))
        outgoing[caller].extend(candidates)
        for target in candidates:
            incoming[target].append(caller)
    graph._apply_edge_records(records)
    assert dict(graph._possible_callers) == dict(incoming)
    assert len(graph._possible_callees) == 3
    for caller in outgoing:
        assert list(map(id, graph._possible_callees[caller])) == list(
            map(id, outgoing[caller])
        )
    assert graph._callers[targets[0]] == [a]
    assert graph.possible_caller_refs_of(targets[0]) == [b, c]
    assert graph.reachable_caller_refs_of(targets[0]) == [a, *incoming[targets[0]]]
    assert graph.reachable_callee_refs_of(b) == outgoing[b]
    assert graph.reachable_caller_refs_of(_ref(50)) == []
    assert graph.reachable_callee_refs_of(_ref(50)) == []
    assert len({id(record[2]) for record in records if record and record[2]}) == 3


def test_no_per_site_expansion_for_repeated_targets(tmp_path):
    class Counted(FunctionRef):
        calls = 0

        def __hash__(self):
            Counted.calls += 1
            return super().__hash__()

    graph = CachedCallGraph(str(tmp_path))
    targets = [Counted(f"t{i}.java", "get", 2, "java") for i in range(64)]
    caller = _ref(80)
    records = [(caller, [], list(targets), None, i) for i in range(500)]
    graph._apply_edge_records(records)
    assert Counted.calls == len(targets)
    assert graph._possible_callers[targets[0]] == [caller] * 500
    assert graph._possible_callees[caller] == targets * 500


def test_shared_memo_fast_path_and_mixed_exact_edges(tmp_path):
    (tmp_path / ".ast-cache").mkdir()
    caller = _ref(99)
    targets = [_ref(i) for i in range(18)]
    funcs = [caller, *targets]
    rows = [
        None,
        (caller, [targets[1]], [], None, 4),
        (caller, [], targets, None, 7),
        (caller, [], targets, None, 8),
    ]
    call_graph_store.save(str(tmp_path), "mix", funcs, rows)
    stored = call_graph_store.load(str(tmp_path), "mix", functions=len(funcs), edges=4)
    replay = call_graph_store.decode(stored, funcs, FunctionRef)
    graph = CachedCallGraph(str(tmp_path))
    graph._apply_edge_records(replay)
    graph._built = True
    assert graph.reachable_callee_refs_of(caller) == [targets[1], *targets, *targets]
    assert graph.possible_caller_refs_of(targets[1]) == []
    assert graph.possible_caller_refs_of(targets[0]) == [caller]
    assert len(graph._possible_callers) == len(targets)
    assert list(graph._possible_callees) == [caller]
    assert graph._possible_callers[targets[-1]] == [caller, caller]


def _state(tmp_path, groups):
    graph = CachedCallGraph(str(tmp_path))
    graph._built = True
    records = [(_ref(90), [], list(group), None, i) for i, group in enumerate(groups)]
    graph._apply_edge_records(records)
    return graph, {
        "_possible_callers": graph._possible_callers,
        "_possible_callees": graph._possible_callees,
    }


@pytest.mark.parametrize(
    ("width", "sites", "elements"), [(2, 1, 9), (16, 1, 51), (16, 3, 65)]
)
def test_estimate_charges_physical_groups_without_expansion(
    tmp_path, monkeypatch, width, sites, elements
):
    """两个状态槽、双向索引、去重后的候选和调用点序列，不能按笛卡尔积计费。"""
    from tree_sitter_analyzer import call_graph_memo as memo
    from tree_sitter_analyzer.call_graph_possible import CandidateLists, CandidateSites

    targets = [_ref(i) for i in range(width)]
    _, state = _state(tmp_path, [targets] * sites)

    def forbidden(*args):
        pytest.fail("不能为估算预算展开邻居")

    for cls in (CandidateLists, CandidateSites):
        monkeypatch.setattr(cls, "__getitem__", forbidden)
    assert memo.estimate_state_bytes(state) == elements * memo.BYTES_PER_ELEMENT
    if width == 16 and sites > 1:
        state["alias"] = state["_possible_callers"]
        assert (
            memo.estimate_state_bytes(state) == (elements + 1) * memo.BYTES_PER_ELEMENT
        )


def test_shared_roots_respect_budget_and_leave_old_reader_intact(tmp_path, monkeypatch):
    from tree_sitter_analyzer import call_graph_memo as memo

    targets = [_ref(i) for i in range(16)]
    held, first = _state(tmp_path, [targets] * 3)
    _, second = _state(tmp_path, [targets, targets[::-1], targets])
    # 新图新增一组，正反向各多 16 项，另加组和序列本身。
    monkeypatch.setattr(memo, "BYTES_PER_ELEMENT", 1024 * 1024)
    monkeypatch.setenv(memo.GRAPH_MB_ENV, "90")
    memo.clear()
    try:
        memo.store("first", "d1", first)
        memo.add_key("first", first, "alias")
        assert memo.stats()["roots"] == {"first": 65 * 1024**2}
        memo.store("second", "d2", second)
        assert memo.stats()["roots"] == {"second": 99 * 1024**2}
        assert memo.lookup("first", "d1") is None
        assert memo.lookup("first", "alias") is None
        assert memo.lookup("second", "d2") is second
        assert held.reachable_callee_refs_of(_ref(90)) == targets * 3
        assert held.reachable_caller_refs_of(targets[0]) == [_ref(90)] * 3
    finally:
        memo.clear()


def test_unique_wide_lists_keep_eager_indexes(tmp_path):
    """首尾相同但中间不同的宽列表不值得构建共享索引。"""
    targets = [_ref(i) for i in range(16)]
    groups = [[targets[0], _ref(i + 100), *targets[2:]] for i in range(300)]
    graph, _ = _state(tmp_path, groups)
    shifted, _ = _state(tmp_path, [[_ref(i), *targets[1:]] for i in range(300)])
    assert isinstance(shifted._possible_callers, dict)
    assert isinstance(graph._possible_callers, dict)
    assert isinstance(graph._possible_callees, dict)
    assert graph.reachable_caller_refs_of(targets[0]) == [_ref(90)] * 300
    assert graph.reachable_callee_refs_of(_ref(90)) == [
        ref for group in groups for ref in group
    ]


@pytest.mark.parametrize(("sites", "compact"), [(4, True), (5, False), (2000, False)])
def test_grouping_requires_a_quarter_of_the_candidate_slots(tmp_path, sites, compact):
    """只让第一对宽列表重复，避免极少的重复触发整图分组。"""
    from tree_sitter_analyzer.call_graph_possible import CandidateSites

    refs = [_ref(i) for i in range(sites + 64)]
    groups = [refs[:64], *(refs[i : i + 64] for i in range(sites - 1))]
    graph, _ = _state(tmp_path, groups)
    assert isinstance(graph._possible_callers, CandidateSites) is compact
    assert graph.reachable_caller_refs_of(refs[0]) == [_ref(90)] * 2
    assert graph.reachable_callee_refs_of(_ref(90)) == [
        ref for group in groups for ref in group
    ]


def test_distant_repeats_are_still_shared(tmp_path):
    """#2081: 仅探测 256 组时，循环中的重复项全部漏判。"""
    refs = [_ref(i) for i in range(273)]
    cycle = [refs[i : i + 16] for i in range(257)]
    groups = cycle * 3
    graph, _ = _state(tmp_path, groups)
    assert len(graph._possible_callers[refs[10]]) == 33
    assert len(graph._possible_callers.streams[refs[10]]) == 11
    assert len({id(g) for g in graph._possible_callees.sites[_ref(90)]}) == 257


def test_unchanged_counts_when_first_and_last_targets_collide(tmp_path):
    """#2081: 首尾相同不足以判定整组相同。"""
    targets = [_ref(i) for i in range(16)]
    variant = [targets[0], _ref(51), *targets[2:]]
    graph, _ = _state(tmp_path, [targets, variant] * 10)
    assert len(graph._possible_callers.streams[targets[0]]) == 2
    assert graph.reachable_callee_refs_of(_ref(90)) == (targets + variant) * 10


def test_invalidation_visits_each_shared_stream_once(tmp_path, monkeypatch):
    """#2081: 变更文件包含多个目标时，只需收集调用方集合。"""
    from tree_sitter_analyzer.call_graph_incremental import _callers_into
    from tree_sitter_analyzer.call_graph_possible import CandidateSites

    targets = [_ref(i) for i in range(16)]
    graph, state = _state(tmp_path, [targets] * 3)
    state["_func_by_file"] = {"changed": targets}
    state["_callers"] = {targets[0]: [_ref(91)]}

    def no_expansion(*args):
        pytest.fail("invalidation must not materialize a list per target")

    assert isinstance(graph._possible_callers, CandidateSites)

    class CountedStream(list):
        reads = 0

        def __iter__(self):
            self.reads += 1
            return super().__iter__()

    streams = graph._possible_callers.streams
    shared = CountedStream(streams[targets[0]][0])
    for target in targets:
        streams[target] = [shared]
    monkeypatch.setattr(CandidateSites, "__getitem__", no_expansion)
    assert _callers_into(state, frozenset({"changed"})) == {_ref(90), _ref(91)}
    assert shared.reads == 1
