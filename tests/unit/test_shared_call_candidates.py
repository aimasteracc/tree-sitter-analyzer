"""#2081：共享候选列表时保留调用顺序和重复项。"""

from collections import defaultdict

import pytest

from tree_sitter_analyzer import call_graph_store
from tree_sitter_analyzer.call_graph import CachedCallGraph, FunctionRef


def _ref(i):
    return FunctionRef(f"t{i}.java", "get", 2, "java")


def test_equal_lists_are_encoded_and_decoded_once_per_memo(tmp_path):
    (tmp_path / ".ast-cache").mkdir()
    funcs = [_ref(i) for i in range(65)]
    records = [(funcs[0], [], funcs[1:], None, i) for i in range(200)]
    call_graph_store.save(str(tmp_path), "d", funcs, records)
    stored = call_graph_store.load(str(tmp_path), "d", functions=65, edges=200)
    assert stored is not None
    assert len({id(row[2]) for row in stored}) == 1
    restored = call_graph_store.decode(stored, funcs, FunctionRef)
    assert restored == records
    assert len({id(row[2]) for row in restored}) == 1
    second = [_ref(i) for i in range(65)]
    replay = call_graph_store.decode(stored, second, FunctionRef)
    assert replay[0][2][0] is second[1]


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
    assert Counted.calls <= len(targets) * 3
    assert graph._possible_callers[targets[0]] == [caller] * 500
    assert graph._possible_callees[caller] == targets * 500


@pytest.mark.parametrize("bad", [-1, 2])
def test_shared_candidates_check_function_table_bounds(bad):
    candidate = (0, bad) * 8
    with pytest.raises(ValueError, match="out of range"):
        call_graph_store.decode(
            [(0, (), candidate, None, 1)] * 2, [_ref(1)], FunctionRef
        )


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
