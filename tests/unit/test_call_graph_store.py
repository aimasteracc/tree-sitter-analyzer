"""#1675: persisted call-edge resolutions reproduce the freshly built graph exactly."""

from __future__ import annotations

import marshal
from pathlib import Path

import pytest

from tree_sitter_analyzer import call_graph_memo, call_graph_store
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.call_graph import CachedCallGraph, FunctionRef

_SOURCES = {
    "pkg/__init__.py": "from .core import helper\n",
    "pkg/core.py": (
        "def helper(x):\n    return x + 1\n\n"
        "class Engine:\n"
        "    def run(self):\n        return self.step() + helper(1)\n\n"
        "    def step(self):\n        return 2\n\n"
        "helper(0)\n"
    ),
    "app.py": (
        "from pkg.core import Engine, helper\n\n"
        "def main():\n    e = Engine()\n    e.run()\n    return helper(3)\n\n"
        "def unrelated(obj):\n    return obj.run()\n\n"
        "main()\n"
    ),
}


def _key(ref):
    return (
        ref.file_path,
        ref.name,
        ref.start_line,
        ref.end_line,
        ref.language,
        ref.receiver,
    )


def _snapshot(graph: CachedCallGraph) -> dict:
    def adj(mapping):
        return {_key(k): [_key(v) for v in vs] for k, vs in mapping.items()}

    return {
        "functions": [_key(r) for r in graph._functions],
        "by_name": {n: [_key(r) for r in rs] for n, rs in graph._func_by_name.items()},
        "by_file": {n: [_key(r) for r in rs] for n, rs in graph._func_by_file.items()},
        "by_qualified": {n: _key(r) for n, r in graph._func_by_qualified.items()},
        "callees": adj(graph._callees),
        "callers": adj(graph._callers),
        "possible_callees": adj(graph._possible_callees),
        "possible_callers": adj(graph._possible_callers),
        "call_edges": [(_key(a), _key(b), line) for a, b, line in graph._call_edges],
        "edge_bindings": dict(graph._edge_bindings),
        "plain_edges": set(graph._plain_edges),
    }


@pytest.fixture
async def indexed_project(tmp_path):
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    for rel, text in _SOURCES.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    result = await CodeGraphFullIndexTool(str(tmp_path)).execute({"mode": "full"})
    # #1831：未发布时报告类型化原因，而不是只有 ``False is True``。
    assert result["published"] is True, {
        key: result.get(key)
        for key in ("error_code", "error", "phase", "summary_line", "elapsed_seconds")
    }
    call_graph_memo.clear()
    yield str(tmp_path)
    call_graph_memo.clear()


def _build(root: str, *, persist: bool) -> CachedCallGraph:
    call_graph_memo.clear()
    cache = ASTCache(root)
    graph = CachedCallGraph(root, cache=cache, persist=persist)
    try:
        graph.build()
    finally:
        cache.close()
    assert graph.is_built
    return graph


def _stored_files(root: str) -> list[Path]:
    directory = Path(root) / ".ast-cache" / call_graph_store.DIR_NAME
    return sorted(directory.glob("*.bin")) if directory.is_dir() else []


@pytest.mark.asyncio
async def test_replayed_graph_equals_the_fresh_build(indexed_project, monkeypatch):
    fresh = _build(indexed_project, persist=True)
    assert len(_stored_files(indexed_project)) == 1
    assert fresh._call_edges, "fixture must produce call edges"

    calls = []
    original = call_graph_store.decode
    monkeypatch.setattr(
        call_graph_store,
        "decode",
        lambda *args: calls.append(1) or original(*args),
    )
    replayed = _build(indexed_project, persist=False)

    assert calls == [1]
    assert _snapshot(replayed) == _snapshot(fresh)
    for name in ("helper", "run", "step", "main"):
        assert replayed.callers_of(name) == fresh.callers_of(name)
        assert replayed.callees_of(name) == fresh.callees_of(name)


@pytest.mark.asyncio
async def test_nothing_is_written_without_persist(indexed_project):
    _build(indexed_project, persist=False)
    assert not (
        Path(indexed_project) / ".ast-cache" / call_graph_store.DIR_NAME
    ).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage", ["garbage", "bad_index", "short", "negative_group", "overflow_group"]
)
async def test_damaged_store_falls_back_to_a_fresh_build(indexed_project, damage):
    fresh = _build(indexed_project, persist=True)
    (stored,) = _stored_files(indexed_project)
    if damage == "garbage":
        stored.write_bytes(b"\x00not marshal")
    else:
        fmt, digest, functions, edges, records = marshal.loads(stored.read_bytes())
        if damage == "bad_index":
            index = next(i for i, record in enumerate(records) if record is not None)
            caller, certain, possible, binding, line = records[index]
            records[index] = (10**6, certain, possible, binding, line)
        elif damage in {"negative_group", "overflow_group"}:
            bad = -1 if damage == "negative_group" else functions
            group = (0, bad) * 8
            for i, item in enumerate(records):
                if item is not None:
                    records[i] = (*item[:2], group, *item[3:])
        else:
            records = records[:-1]
        stored.write_bytes(marshal.dumps((fmt, digest, functions, edges, records)))

    rebuilt = _build(indexed_project, persist=False)
    assert _snapshot(rebuilt) == _snapshot(fresh)


@pytest.mark.asyncio
async def test_other_code_or_inputs_never_read_the_store(indexed_project, monkeypatch):
    _build(indexed_project, persist=True)
    loads = []
    original = call_graph_store.load
    monkeypatch.setattr(
        call_graph_store,
        "load",
        lambda *args, **kwargs: loads.append(original(*args, **kwargs)) or loads[-1],
    )
    monkeypatch.setattr(call_graph_store, "source_fingerprint", lambda: "other-code")
    _build(indexed_project, persist=False)
    assert loads == [None]


@pytest.mark.asyncio
async def test_changed_inputs_miss_and_store_a_new_entry(indexed_project):
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    _build(indexed_project, persist=True)
    (Path(indexed_project) / "extra.py").write_text(
        "from pkg.core import helper\n\ndef extra():\n    return helper(9)\n",
        encoding="utf-8",
    )
    result = await CodeGraphFullIndexTool(indexed_project).execute({"mode": "full"})
    assert result["published"] is True
    fresh = _build(indexed_project, persist=True)
    assert len(_stored_files(indexed_project)) == 2
    assert any(
        ref.name == "extra"
        for ref in fresh.caller_refs_of(
            next(r for r in fresh.function_refs() if r.name == "helper")
        )
    )
    replayed = _build(indexed_project, persist=False)
    assert _snapshot(replayed) == _snapshot(fresh)


_CROSS_PROCESS = """
import sys
from tree_sitter_analyzer import call_graph_store
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.call_graph import CachedCallGraph

used = []
original = call_graph_store.decode
call_graph_store.decode = lambda *a: used.append(1) or original(*a)
cache = ASTCache(sys.argv[1])
graph = CachedCallGraph(sys.argv[1], cache=cache, persist=True)
graph.build()
cache.close()
print("replayed" if used else "built", len(graph._call_edges))
"""


@pytest.mark.asyncio
@pytest.mark.timeout(900)
@pytest.mark.slow_ok  # Two real interpreters with different PYTHONHASHSEED values.
async def test_a_new_process_with_another_hash_seed_reuses_the_store(
    indexed_project,
):
    """String hashing differs per process; the store key must not (#1675)."""
    import os
    import subprocess
    import sys

    outputs = []
    for seed in ("1", "2"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        completed = subprocess.run(
            [sys.executable, "-c", _CROSS_PROCESS, indexed_project],
            capture_output=True,
            text=True,
            timeout=600,
            env=env,
        )
        assert completed.returncode == 0, completed.stderr
        outputs.append(completed.stdout.split())
    (first, first_edges), (second, second_edges) = outputs
    assert (first, second) == ("built", "replayed")
    assert first_edges == second_edges
    assert len(_stored_files(indexed_project)) == 1


def test_stable_form_orders_sets_and_unfolds_dataclasses():
    from dataclasses import dataclass

    @dataclass
    class Box:
        items: set[str]

    a = call_graph_memo.stable_form({"k": Box({"b", "a", "c"})})
    b = call_graph_memo.stable_form({"k": Box({"c", "a", "b"})})
    assert a == b
    ((key, (type_name, fields)),) = a[1]
    assert (key, type_name.rsplit(".", 1)[-1]) == ("k", "Box")
    assert fields == [("items", ("set", ["a", "b", "c"]))]
    assert call_graph_memo.input_digest(a) == call_graph_memo.input_digest(b)


def test_store_needs_an_existing_real_ast_cache_dir(tmp_path):
    call_graph_store.save(str(tmp_path), "digest", [], [None])
    assert not (tmp_path / ".ast-cache").exists()
    assert call_graph_store.load(str(tmp_path), "digest", functions=0, edges=1) is None


def _fake_ref(name):
    return FunctionRef(file_path="a.py", name=name, start_line=1, language="python")


def test_save_skips_values_marshal_cannot_encode(tmp_path):
    (tmp_path / ".ast-cache").mkdir()
    ref = _fake_ref("f")
    call_graph_store.save(str(tmp_path), "d", [ref], [(ref, [ref], [], object(), 1)])
    assert list((tmp_path / ".ast-cache" / call_graph_store.DIR_NAME).glob("*")) == []


def test_save_write_failure_leaves_nothing_behind(tmp_path, monkeypatch):
    (tmp_path / ".ast-cache").mkdir()
    ref = _fake_ref("f")

    def fail(self, data):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", fail)
    call_graph_store.save(str(tmp_path), "d", [ref], [(ref, [ref], [], None, 1)])
    assert list((tmp_path / ".ast-cache" / call_graph_store.DIR_NAME).glob("*")) == []


def test_ast_cache_that_is_not_a_directory_is_never_used(tmp_path):
    (tmp_path / ".ast-cache").write_text("not a dir", encoding="utf-8")
    ref = _fake_ref("f")
    call_graph_store.save(str(tmp_path), "d", [ref], [None])
    assert call_graph_store.load(str(tmp_path), "d", functions=1, edges=1) is None


def test_load_rejects_count_mismatch_and_round_trips_value_refs(tmp_path):
    (tmp_path / ".ast-cache").mkdir()
    known, module_ref = _fake_ref("known"), _fake_ref("<module>")
    records = [(module_ref, [known], [known, module_ref], {"via": "x"}, 7), None]
    call_graph_store.save(str(tmp_path), "d", [known], records)
    assert call_graph_store.load(str(tmp_path), "d", functions=2, edges=2) is None
    assert call_graph_store.load(str(tmp_path), "d", functions=1, edges=3) is None
    stored = call_graph_store.load(str(tmp_path), "d", functions=1, edges=2)
    assert stored is not None
    decoded = call_graph_store.decode(stored, [known], type(known))
    caller, certain, possible, binding, line = decoded[0]
    assert (caller, certain, possible, binding, line) == (
        module_ref,
        [known],
        [known, module_ref],
        {"via": "x"},
        7,
    )
    assert certain[0] is known and decoded[1] is None
    with pytest.raises(ValueError):
        call_graph_store.decode([(0, (-1,), (), None, 1)], [known], type(known))
    with pytest.raises(ValueError):
        call_graph_store.decode([(5, (), (), None, 1)], [known], type(known))


def test_wide_candidate_groups_are_shared_only_within_one_load(tmp_path):
    """#2081: 只共享完整有序的同一候选序列，确定边、证据和行号各自保留。"""
    (tmp_path / ".ast-cache").mkdir()
    funcs = [_fake_ref(str(i)) for i in range(18)]
    group = funcs[1:] + [funcs[1]]
    other = FunctionRef("a.py", "1", 1, "java", "Other", 42)
    assert other == funcs[1]
    variants = [group, list(group), group, group[::-1], [other, *group[1:]]]
    records = [
        (funcs[i], [funcs[i + 1]], refs, {"via": str(i)}, i + 1)
        for i, refs in enumerate(variants)
    ]
    call_graph_store.save(str(tmp_path), "wide", funcs, records)
    stored = call_graph_store.load(str(tmp_path), "wide", functions=18, edges=5)
    assert stored is not None
    assert len({id(row[2]) for row in stored}) == 3
    decoded = call_graph_store.decode(stored, funcs, FunctionRef)
    assert decoded[0][2] is decoded[1][2] is decoded[2][2]
    for row, expected in zip(decoded, records, strict=True):
        assert row[:2] == expected[:2]
        assert list(map(_key, row[2])) == list(map(_key, expected[2]))
        assert row[3:] == expected[3:]
    fresh = [_fake_ref(str(i)) for i in range(18)]
    replay = call_graph_store.decode(stored, fresh, FunctionRef)
    assert replay[0][2][0] is fresh[1]
    assert decoded[0][2][0] is funcs[1]


def test_legacy_unshared_wide_candidates_still_decode(tmp_path):
    """#2081: a format-1 memo need not have interned its candidates."""
    (tmp_path / ".ast-cache").mkdir()
    directory = tmp_path / ".ast-cache" / call_graph_store.DIR_NAME
    directory.mkdir()
    groups = [tuple(range(18)) for _ in range(2)]
    rows = [(0, (), group, None, i) for i, group in enumerate(groups)]
    path = directory / call_graph_store._file_name("legacy")
    path.write_bytes(marshal.dumps((1, "legacy", 18, 2, rows), 4))
    stored = call_graph_store.load(str(tmp_path), "legacy", functions=18, edges=2)
    assert stored[0][2] is not stored[1][2]
    funcs = [_fake_ref(str(i)) for i in range(18)]
    decoded = call_graph_store.decode(stored, funcs, FunctionRef)
    assert [list(row[2]) for row in decoded] == [funcs, funcs]


@pytest.mark.parametrize(("width", "reads"), [(15, 45), (16, 16)])
def test_candidate_table_reads_per_shared_tuple(width, reads):
    """#2081: count actual lookups, including the narrow-list control."""

    class Table(list):
        lookups = 0

        def __getitem__(self, key):
            self.lookups += 1
            return super().__getitem__(key)

    table = Table(_fake_ref(str(i)) for i in range(width))
    group = tuple(range(width))
    rows = [(0, (), group, None, i) for i in range(3)]
    decoded = call_graph_store.decode(rows, table, FunctionRef)
    # Each of the three callers also needs a lookup.
    assert table.lookups == len(rows) + reads
    assert [list(row[2]) for row in decoded] == [list(table)] * 3


def test_wide_groups_distinguish_equal_refs_inside_and_outside_table(tmp_path):
    """#2081: preserve receiver, language and extent even for equal refs."""
    (tmp_path / ".ast-cache").mkdir()
    ref = _fake_ref("step")
    twin = FunctionRef("a.py", "step", 1, "java", "B", 10)
    outside = FunctionRef("a.py", "step", 1, "java", "C", 20)
    assert ref == twin == outside
    table = [ref, twin]
    variants = [ref, twin, outside, outside]
    rows = [(ref, (), [target] * 16, None, i) for i, target in enumerate(variants)]
    call_graph_store.save(str(tmp_path), "twins", table, rows)
    stored = call_graph_store.load(str(tmp_path), "twins", functions=2, edges=4)
    assert stored is not None
    decoded = call_graph_store.decode(stored, table, FunctionRef)
    assert decoded[2][2] is decoded[3][2]
    assert [[_key(r) for r in row[2]] for row in decoded] == [
        [_key(target)] * 16 for target in variants
    ]
