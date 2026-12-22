"""#1723：发布后按刷新的解析范围增量更新内存调用图，结果等于新库上的全新构图。

长驻进程（MCP 服务器）里：全量构图 → 编辑 1 个文件 → 显式刷新（范围回填）。
发布后的预构图按同一范围增量更新上一张图；``nav`` 的第一次调用采用它。等价门：
增量得到的图状态与在同一新库上全新构图的状态逐项相同（含边的应用顺序），覆盖
#1696 的 8 种编辑与 #1721 的 ``global`` 重新绑定；范围回填退回全量时图也全量构建。
"""

from __future__ import annotations

import asyncio

import pytest

from tests.unit.test_scoped_backfill_1696 import _EDITS, _edit, _sync, _write_tree

_REBIND_FILES = {
    "pkg/hub.py": (
        "from .base import make as _make\nfrom .base import factory\n\n\n"
        "def install(value):\n    return value\n",
        "from .base import make as _make\nfrom .base import factory\n\n\n"
        "def install(value):\n    global _make\n    _make = value\n",
    )
}
_STATE_FIELDS = (
    "_functions",
    "_func_by_name",
    "_func_by_file",
    "_func_by_qualified",
    "_callers",
    "_callees",
    "_possible_callers",
    "_possible_callees",
    "_call_edges",
    "_edge_bindings",
    "_plain_edges",
)


@pytest.fixture(autouse=True)
def _warm_enabled():
    from tree_sitter_analyzer import call_graph_memo, call_graph_warm
    from tree_sitter_analyzer.mcp.utils import auto_index_guard

    auto_index_guard.reset()
    call_graph_memo.clear()
    call_graph_warm.enable()
    yield
    call_graph_warm.wait(timeout=60)
    call_graph_warm.disable()
    call_graph_memo.clear()
    call_graph_warm._ready.clear()
    auto_index_guard.reset()


def _graph(root: str, *, persist: bool = True):
    from tree_sitter_analyzer.ast_cache import ASTCache
    from tree_sitter_analyzer.call_graph import CachedCallGraph

    graph = CachedCallGraph(root, cache=ASTCache(root), fallback=False, persist=persist)
    graph.build()
    return graph


def _normalised(state: dict) -> dict:
    out: dict = {}
    for name in _STATE_FIELDS:
        value = state[name]
        if isinstance(value, dict):
            value = {key: item for key, item in value.items() if item not in ([], None)}
        out[name] = value
    out["records"] = state["_incremental"]["records"]
    out["ids"] = state["_incremental"]["alignment"].ids
    return out


def _fresh_state(root: str) -> dict:
    from tree_sitter_analyzer import call_graph_memo, call_graph_warm

    call_graph_memo.clear()
    call_graph_warm._ready.clear()
    return _graph(root, persist=False)._export_state()


def _refresh_and_take_increment(root) -> tuple[dict, dict]:
    from tree_sitter_analyzer import call_graph_memo, call_graph_warm

    _sync(root)
    assert call_graph_warm.wait(str(root), timeout=60)
    outcome = call_graph_warm.last_outcome(str(root)) or {}
    state = call_graph_memo.latest(str(root.resolve())) or call_graph_memo.latest(
        str(root)
    )
    return outcome, state or {}


def _established(root) -> None:
    _sync(root)
    _sync(root)
    _graph(str(root))


@pytest.mark.slow_ok
@pytest.mark.parametrize("edit", sorted(_EDITS))
def test_incremental_graph_equals_a_fresh_build(tmp_path, edit: str) -> None:
    root = tmp_path / "project"
    _write_tree(root)
    _established(root)
    _edit(root, edit)

    outcome, incremental = _refresh_and_take_increment(root)

    assert outcome.get("incremental", {}).get("applied") is True, outcome
    assert _normalised(incremental) == _normalised(_fresh_state(str(root)))


@pytest.mark.slow_ok
@pytest.mark.parametrize("direction", ["add", "remove"])
def test_global_rebinding_updates_the_graph_like_a_fresh_build(
    tmp_path, direction: str
) -> None:
    root = tmp_path / "project"
    _write_tree(root)
    plain, rebinding = _REBIND_FILES["pkg/hub.py"]
    before, after = (plain, rebinding) if direction == "add" else (rebinding, plain)
    (root / "pkg" / "hub.py").write_text(before, encoding="utf-8")
    _established(root)
    (root / "pkg" / "hub.py").write_text(after, encoding="utf-8")
    import os

    info = os.stat(root / "pkg" / "hub.py")
    os.utime(root / "pkg" / "hub.py", ns=(info.st_atime_ns, info.st_mtime_ns + 2**31))

    outcome, incremental = _refresh_and_take_increment(root)

    assert outcome.get("incremental", {}).get("applied") is True, outcome
    assert _normalised(incremental) == _normalised(_fresh_state(str(root)))


@pytest.mark.slow_ok
def test_nav_adopts_the_incremental_graph(tmp_path) -> None:
    from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool

    root = tmp_path / "project"
    _write_tree(root)
    _established(root)
    _edit(root, "add_method")
    _sync(root)

    reply = asyncio.run(
        CodeGraphCallersTool(str(root)).execute(
            {"function_name": "Mixin.shared", "file_path": "pkg/base.py"}
        )
    )
    expected = {entry["name"] for entry in reply["callers"]}
    _fresh_state(str(root))
    fresh = asyncio.run(
        CodeGraphCallersTool(str(root)).execute(
            {"function_name": "Mixin.shared", "file_path": "pkg/base.py"}
        )
    )
    assert expected == {entry["name"] for entry in fresh["callers"]}
    assert expected


def test_incremental_refuses_without_a_matching_previous_graph(tmp_path) -> None:
    from tree_sitter_analyzer.call_graph_incremental import RefreshPlan, update

    class _Graph:
        _cache = None

        def _reset_graph_state(self) -> None:
            pass

    empty = RefreshPlan(None, frozenset(), frozenset(), frozenset(), "SCOPE_TOO_LARGE")
    scoped = RefreshPlan(
        "g1", frozenset({"a.py"}), frozenset({"a.py"}), frozenset(), "OK", "x"
    )

    assert update(_Graph(), {}, empty) == "BACKFILL_NOT_SCOPED:SCOPE_TOO_LARGE"  # type: ignore[arg-type]
    assert update(_Graph(), {}, scoped) == "PREVIOUS_GRAPH_NOT_ALIGNED"  # type: ignore[arg-type]
    other = {"_incremental": {"generation": "g2"}}
    assert update(_Graph(), other, scoped) == "PREVIOUS_GRAPH_OTHER_GENERATION"  # type: ignore[arg-type]


@pytest.mark.slow_ok
def test_explicit_index_refresh_updates_the_graph_incrementally(tmp_path) -> None:
    from tree_sitter_analyzer import call_graph_incremental, call_graph_memo
    from tree_sitter_analyzer.mcp.tools.ast_cache_tool import ASTCacheTool

    root = tmp_path / "project"
    _write_tree(root)
    tool = ASTCacheTool(str(root))
    asyncio.run(tool.execute({"mode": "index"}))
    asyncio.run(tool.execute({"mode": "index"}))
    _graph(str(root))
    _edit(root, "signature")

    reply = asyncio.run(tool.execute({"mode": "index"}))

    assert reply.get("call_graph_warm", {}).get("incremental") is True, (
        reply.get("call_graph_warm"),
        call_graph_incremental._plans,
    )
    from tree_sitter_analyzer import call_graph_warm

    assert call_graph_warm.wait(str(root), timeout=60)
    incremental = call_graph_memo.latest(str(root.resolve()))
    assert _normalised(incremental) == _normalised(_fresh_state(str(root)))


@pytest.mark.slow_ok
@pytest.mark.parametrize("edit", ["move", "remove", "add"])
def test_possible_only_targets_replay_like_a_fresh_graph(tmp_path, edit):
    """变更只经模糊边到达的定义，旧读者仍看到原候选，新图与全量构建相同。"""
    from tree_sitter_analyzer import call_graph_store
    from tree_sitter_analyzer.call_graph_incremental import _callers_into
    from tree_sitter_analyzer.call_graph_possible import CandidateSites

    root = tmp_path / "project"
    _write_tree(root)
    (root / "caller.py").write_text(
        "def invoke(obj):\n    obj.broadcast()\n    obj.broadcast()\n", encoding="utf-8"
    )
    # 保持含函数的文件集合不变，让增删定义都走增量路径。
    (root / "extra_target.py").write_text("def keep(): pass\n", encoding="utf-8")
    for i in range(18):
        (root / f"t{i}.py").write_text(
            f"class C{i}:\n    def broadcast(self): pass\n", encoding="utf-8"
        )
    _established(root)
    held = _graph(str(root))
    assert isinstance(held._possible_callers, CandidateSites)
    original = held.possible_callers_of("broadcast", "t0.py")
    assert [(row["name"], row["match"]) for row in original] == [
        ("invoke", "name_only")
    ]
    assert {
        c.name for c in _callers_into(held._export_state(), frozenset({"t0.py"}))
    } == {"invoke"}
    if edit == "move":
        (root / "t0.py").write_text(
            "class C0:\n\n    def broadcast(self): pass\n", encoding="utf-8"
        )
    elif edit == "remove":
        (root / "t0.py").write_text(
            "class C0:\n    def keep(self): pass\n", encoding="utf-8"
        )
    else:
        (root / "extra_target.py").write_text(
            "def keep(): pass\nclass Extra:\n    def broadcast(self): pass\n",
            encoding="utf-8",
        )
    outcome, incremental = _refresh_and_take_increment(root)
    assert outcome.get("incremental", {}).get("applied") is True, outcome
    assert held.possible_callers_of("broadcast", "t0.py") == original
    live = _graph(str(root))
    invoke = live._func_by_name["invoke"][0]
    expected = {"move": 18, "remove": 17, "add": 19}[edit]
    assert len(live._func_by_name["broadcast"]) == expected
    assert len(live.reachable_callee_refs_of(invoke)) == 2 * expected
    assert len(held._func_by_name["broadcast"]) == 18
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(call_graph_store, "load", lambda *a, **k: None)
        fresh = _fresh_state(str(root))
        oracle = _graph(str(root), persist=False)
    assert _normalised(incremental) == _normalised(fresh)
    assert live.possible_callers_of("broadcast") == oracle.possible_callers_of(
        "broadcast"
    )
    assert live.callees_of("invoke") == oracle.callees_of("invoke")


def _relations(graph, name):
    """同时核对双方定义位置、方向以及确定与可能的分界。"""
    refs = graph.resolve_targets(name)
    return {
        ref: tuple(
            frozenset(getattr(graph, field).get(ref, ()))
            for field in (
                "_callers",
                "_callees",
                "_possible_callers",
                "_possible_callees",
            )
        )
        for ref in refs
    }


@pytest.mark.slow_ok
@pytest.mark.parametrize("edit", ["add_file", "delete_file", "base_class", "body_only"])
def test_refresh_navigation_and_independent_rebuild(tmp_path, monkeypatch, edit):
    """每例真实发布两版索引并从另一目录重建，覆盖预热、失效与结构变化回退。"""
    from tree_sitter_analyzer import navigation_graph as nav
    from tree_sitter_analyzer.ast_cache import ASTCache
    from tree_sitter_analyzer.call_graph import CachedCallGraph

    root = tmp_path / "project"
    clean = tmp_path / "independent"
    _write_tree(root)
    extra = root / "extra.py"
    source = "from pkg.base import make\n\ndef added():\n    return make()\n"
    if edit == "delete_file":
        extra.write_text(source)
    _established(root)
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(nav, "_current", None)
    cache = ASTCache(str(root))
    try:
        warm = nav.relation_graph(str(root), cache, "make")
        assert warm is not None
        assert {x["name"] for x in warm.callers_of("make")} == (
            {"go", "s", "m", "added"} if edit == "delete_file" else {"go", "s", "m"}
        )
    finally:
        cache.close()
    if edit == "delete_file":
        extra.unlink()
    elif edit == "add_file":
        extra.write_text(source)
    else:
        _edit(root, edit)
    outcome, _ = _refresh_and_take_increment(root)
    if edit in {"add_file", "delete_file"}:
        assert outcome["incremental"]["reason"] == "FUNCTION_FILES_CHANGED"
    elif edit == "body_only":
        assert outcome["incremental"]["applied"] is True
    for path in root.rglob("*.py"):
        target = clean / path.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
    _sync(clean)
    reference = _graph(str(clean), persist=False)
    cache = ASTCache(str(root))
    try:
        refreshed = CachedCallGraph(str(root), cache=cache, fallback=False)
        # 必须经过真实的版本校验。预热拒绝增量时，最近一份缓存仍可能属于旧版。
        refreshed.build()
        for name in ("make", "Sub.run", "Base.fmt", "Mixin.fmt"):
            partial = nav.relation_graph(str(root), cache, name)
            assert partial is not None
            expected = _relations(reference, name)
            assert _relations(refreshed, name) == expected, (name, outcome)
            assert _relations(partial, name) == expected, name
        assert {x["name"] for x in reference.callers_of("make")} == (
            {"go", "s", "m", "added"} if edit == "add_file" else {"go", "s", "m"}
        )
        selected = "Base" if edit == "base_class" else "Mixin"
        assert {
            (x["receiver"], x["name"]) for x in reference.callees_of("Sub.run")
        } == {("Base", "shared"), (selected, "fmt")}
    finally:
        cache.close()
        reference._cache.close()


@pytest.mark.slow_ok
def test_java_anonymous_shift_keeps_possible_override_at_new_line(
    tmp_path, monkeypatch
):
    """匿名类整体下移时仍刷新候选位置，不向无关名字传播。"""
    from tests.unit.test_java_virtual_dispatch_1743 import _ANON, P
    from tree_sitter_analyzer import navigation_graph as nav
    from tree_sitter_analyzer.ast_cache import ASTCache

    root = tmp_path / "project"
    clean = tmp_path / "clean"
    for project in (root, clean):
        for name, text in _ANON.items():
            f = project / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
    _established(root)
    path = P + "Adapters.java"
    before = _graph(str(root))
    try:
        assert [
            r.start_line
            for r in before.resolve_targets("values")
            if r.file_path == path
        ] == [6]
    finally:
        before._cache.close()
    for project in (root, clean):
        (project / path).write_text("// shift\n" + _ANON[path], encoding="utf-8")
    result = _sync(root)
    from tree_sitter_analyzer import call_graph_warm

    assert call_graph_warm.wait(str(root), timeout=60)
    assert result.backfill_scope["wide_files"] == 0
    assert result.backfill_scope["scope_names"] == 0
    assert result.updated_files == 1
    _sync(clean)
    oracle = _graph(str(clean), persist=False)
    live = _graph(str(root))
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    cache = ASTCache(str(root))
    try:
        partial = nav.relation_graph(str(root), cache, "values")
        assert partial is not None
        expected = _relations(oracle, "values")
        assert _relations(live, "values") == expected
        assert _relations(partial, "values") == expected
        ref = next(ref for ref in expected if ref.file_path == path)
        # 声明起点包含 @Override 注解，原第 6 行随注释移至第 7 行。
        assert ref.start_line == 7
        assert "first" in {r.name for r in expected[ref][2]}
        assert "first" not in {r.name for r in expected[ref][0]}
    finally:
        cache.close()
        oracle._cache.close()
        live._cache.close()
