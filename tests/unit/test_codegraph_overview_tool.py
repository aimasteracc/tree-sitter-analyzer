"""Unit tests for codegraph_overview_tool.py — CodeGraphOverviewTool MCP tool."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tree_sitter_analyzer.call_graph import FunctionRef
from tree_sitter_analyzer.mcp.tools.codegraph_overview_tool import (
    CodeGraphOverviewTool,
    _compute_depth_distribution,
    _compute_module_coupling,
    _find_dead_code,
    _find_entry_points,
    _find_hub_functions,
)

FIXTURES_DIR = Path(__file__).parent.parent / "fixtures" / "call_graph"
PY_PROJECT = str(FIXTURES_DIR / "python_project")


@pytest.fixture
def tool():
    return CodeGraphOverviewTool(PY_PROJECT)


async def _execute(tool, args=None):
    return await tool.execute(args or {"output_format": "json"})


# ============================================================
# Initialization and configuration
# ============================================================


class TestCodeGraphOverviewToolInit:
    def test_init_with_project_root(self):
        t = CodeGraphOverviewTool(PY_PROJECT)
        assert t.project_root == PY_PROJECT
        assert not t.call_graph_initialized

    def test_init_without_project_root(self):
        t = CodeGraphOverviewTool()
        assert t.project_root is None

    def test_set_project_path_resets_graph(self, tool):
        tool.get_call_graph()
        assert tool.call_graph_initialized
        tool.set_project_path(PY_PROJECT)
        assert not tool.call_graph_initialized

    def test_get_call_graph_caches(self, tool):
        cg1 = tool.get_call_graph()
        cg2 = tool.get_call_graph()
        assert cg1 is cg2

    def test_get_call_graph_raises_without_root(self):
        t = CodeGraphOverviewTool()
        with pytest.raises(ValueError, match="Project root not set"):
            t.get_call_graph()


# ============================================================
# Tool definition and schema
# ============================================================


class TestCodeGraphOverviewToolDefinition:
    def test_get_tool_definition(self, tool):
        defn = tool.get_tool_definition()
        assert defn["name"] == "codegraph_overview"
        assert "entry points" in defn["description"].lower()
        assert "dead code" in defn["description"].lower()
        assert "inputSchema" in defn

    def test_get_tool_schema_has_required_properties(self, tool):
        schema = tool.get_tool_schema()
        props = schema["properties"]
        assert "max_entry_points" in props
        assert "max_hubs" in props
        assert "max_dead" in props
        assert "max_coupled_files" in props
        assert "output_format" in props

    def test_validate_arguments_always_true(self, tool):
        assert tool.validate_arguments({}) is True
        assert tool.validate_arguments({"max_entry_points": 5}) is True


# ============================================================
# Execute — integration with call graph
# ============================================================


class TestCodeGraphOverviewToolExecute:
    @pytest.mark.asyncio
    async def test_execute_returns_success(self, tool):
        result = await _execute(tool)
        assert result["success"] is True
        assert result["project_root"] == PY_PROJECT

    @pytest.mark.asyncio
    async def test_execute_summary_fields(self, tool):
        result = await _execute(tool)
        summary = result["summary"]
        assert "function_count" in summary
        assert "call_edge_count" in summary
        assert "file_count" in summary
        assert "entry_point_count" in summary
        assert "dead_code_count" in summary
        assert "max_call_depth" in summary
        assert summary["function_count"] == 15

    @pytest.mark.asyncio
    async def test_execute_entry_points(self, tool):
        result = await _execute(tool, {"max_entry_points": 5, "output_format": "json"})
        entry_points = result["entry_points"]
        assert isinstance(entry_points, list)
        assert len(entry_points) <= 5
        if entry_points:
            ep = entry_points[0]
            assert "name" in ep
            assert "file" in ep
            assert "line" in ep
            assert "callee_count" in ep

    @pytest.mark.asyncio
    async def test_execute_hub_functions(self, tool):
        result = await _execute(tool, {"max_hubs": 3, "output_format": "json"})
        hubs = result["hub_functions"]
        assert isinstance(hubs, list)
        assert len(hubs) <= 3

    @pytest.mark.asyncio
    async def test_execute_dead_code(self, tool):
        result = await _execute(tool, {"max_dead": 5, "output_format": "json"})
        dead = result["dead_code"]
        assert isinstance(dead, list)
        assert len(dead) <= 5

    @pytest.mark.asyncio
    async def test_execute_depth_distribution(self, tool):
        result = await _execute(tool)
        depth = result["call_depth_distribution"]
        assert "max_depth" in depth
        assert "avg_depth" in depth
        assert "distribution" in depth

    @pytest.mark.asyncio
    async def test_execute_module_coupling(self, tool):
        result = await _execute(tool, {"max_coupled_files": 3, "output_format": "json"})
        coupling = result["module_coupling"]
        assert isinstance(coupling, list)
        assert len(coupling) <= 3

    @pytest.mark.asyncio
    async def test_execute_toon_format(self, tool):
        result = await _execute(tool, {"output_format": "toon"})
        assert "success" in result

    @pytest.mark.asyncio
    async def test_execute_has_agent_summary_envelope(self, tool):
        """#743: codegraph_overview must include agent_summary dict and summary_line."""
        result = await _execute(tool, {"output_format": "json"})
        assert "agent_summary" in result, "agent_summary missing from envelope"
        assert "summary_line" in result, "summary_line missing from envelope"
        # Codex P2: agent_summary must be a dict so direct callers can read
        # agent_summary["verdict"] without the MCP server normalizer.
        assert isinstance(result["agent_summary"], dict), "agent_summary must be a dict"
        assert isinstance(result["summary_line"], str)
        assert result["agent_summary"]["summary_line"] == result["summary_line"]
        assert "verdict" in result["agent_summary"]

    @pytest.mark.asyncio
    async def test_execute_empty_project(self, tmp_path):
        empty_dir = str(tmp_path / "empty")
        import os

        os.makedirs(empty_dir)
        t = CodeGraphOverviewTool(empty_dir)
        result = await _execute(t)
        # Issue #1958：0 个函数不是一份概览，而是证据不足。
        assert result["success"] is False
        assert result["error_code"] == "INSUFFICIENT_EVIDENCE"
        assert result["summary"]["function_count"] == 0


# ============================================================
# Standalone helper functions
# ============================================================


class TestFindEntryPoints:
    def test_finds_entry_points(self, tool):
        graph = tool.get_call_graph()
        graph.build()
        eps = _find_entry_points(graph, 100)
        assert isinstance(eps, list)
        for ep in eps:
            assert "name" in ep
            assert "callee_count" in ep

    def test_respects_limit(self, tool):
        graph = tool.get_call_graph()
        graph.build()
        eps = _find_entry_points(graph, 1)
        assert len(eps) <= 1


class TestFindHubFunctions:
    def test_hubs_have_min_three_callers(self, tool):
        graph = tool.get_call_graph()
        graph.build()
        hubs = _find_hub_functions(graph, 100)
        # The python_project fixture has no functions called by 3+ callers.
        assert len(hubs) == 0

    def test_hub_caller_files_are_sampled(self):
        hub = FunctionRef("hub.py", "hub", 1, "python")
        callers = [
            FunctionRef(f"caller_{i}.py", f"caller_{i}", i + 1, "python")
            for i in range(40)
        ]
        graph = MagicMock()
        graph.function_refs.return_value = [hub, *callers]
        callers_map = {hub: callers, **{c: [] for c in callers}}
        graph.caller_refs_of.side_effect = lambda f: callers_map.get(f, [])

        hubs = _find_hub_functions(graph, 10)

        assert hubs[0]["caller_count"] == 40
        assert hubs[0]["caller_file_count"] == 40
        assert len(hubs[0]["caller_files"]) == 25
        assert hubs[0]["caller_files_truncated"] is True


class TestFindDeadCode:
    def test_dead_code_has_no_callers_or_callees(self, tool):
        graph = tool.get_call_graph()
        graph.build()
        dead = _find_dead_code(graph, 100)
        for d in dead:
            assert "name" in d
            assert "file" in d


class TestComputeDepthDistribution:
    def test_returns_expected_keys(self, tool):
        graph = tool.get_call_graph()
        graph.build()
        dist = _compute_depth_distribution(graph)
        assert "max_depth" in dist
        assert "avg_depth" in dist
        assert "distribution" in dist
        assert dist["max_depth"] == 2

    def test_handles_cycles_without_recursive_explosion(self):
        a = FunctionRef("graph.py", "a", 1, "python")
        b = FunctionRef("graph.py", "b", 2, "python")
        c = FunctionRef("graph.py", "c", 3, "python")
        d = FunctionRef("graph.py", "d", 4, "python")
        callees_map = {a: [b, c], b: [d], c: [d], d: [b]}
        graph = MagicMock()
        graph.function_refs.return_value = [a, b, c, d]
        graph.callee_refs_of.side_effect = lambda f: callees_map.get(f, [])

        dist = _compute_depth_distribution(graph)

        assert dist["depth_cap"] == 10
        assert dist["max_depth"] <= dist["depth_cap"]
        assert sum(dist["distribution"].values()) == 4

    def test_uses_function_references_not_ambiguous_names(self):
        root = FunctionRef("root.py", "run", 1, "python")
        unrelated = FunctionRef("a.py", "handle", 1, "python")
        target = FunctionRef("b.py", "handle", 1, "python")
        leaf = FunctionRef("b.py", "leaf", 2, "python")
        callees_map = {root: [target], target: [leaf]}
        graph = MagicMock()
        graph.function_refs.return_value = [root, unrelated, target, leaf]
        graph.callee_refs_of.side_effect = lambda f: callees_map.get(f, [])

        dist = _compute_depth_distribution(graph)

        assert dist["distribution"]["depth_0"] == 2
        assert dist["distribution"]["depth_1"] == 1
        assert dist["distribution"]["depth_2"] == 1

    def test_caps_deep_call_chains(self):
        funcs = [FunctionRef("chain.py", f"f{i}", i + 1, "python") for i in range(13)]
        callees_map = {funcs[i]: [funcs[i + 1]] for i in range(len(funcs) - 1)}
        graph = MagicMock()
        graph.function_refs.return_value = funcs
        graph.callee_refs_of.side_effect = lambda f: callees_map.get(f, [])

        dist = _compute_depth_distribution(graph)

        assert dist["max_depth"] == dist["depth_cap"]
        assert dist["capped"] is True
        assert dist["distribution"]["depth_10+"] == 3

    def test_same_name_functions_each_counted(self):
        # #1619：两个同名嵌套 inner（无 receiver）按 qualified_name 作键会互相覆盖。
        inner_a = FunctionRef("m.py", "inner", 5, "python")
        inner_b = FunctionRef("m.py", "inner", 9, "python")
        leaf = FunctionRef("m.py", "leaf", 13, "python")
        callees_map = {inner_a: [leaf]}
        graph = MagicMock()
        graph.function_refs.return_value = [inner_a, inner_b, leaf]
        graph.callee_refs_of.side_effect = lambda f: callees_map.get(f, [])

        dist = _compute_depth_distribution(graph)

        assert dist["distribution"] == {"depth_0": 2, "depth_1": 1}


class TestComputeModuleCoupling:
    def test_coupling_cross_file_only(self, tool):
        graph = tool.get_call_graph()
        graph.build()
        coupling = _compute_module_coupling(graph, 100)
        assert len(coupling) == 1
        assert coupling[0]["outgoing_calls"] == 4
        assert coupling[0]["target_files"] == 2


@pytest.mark.slow_ok  # 两次真实索引（首建 + 刷新）即被测行为
@pytest.mark.asyncio
async def test_overview_counts_new_function_after_in_server_refresh(tmp_path):
    # Issue #1611：刷新索引后 overview 仍报告旧调用图的函数数。
    from tests.unit._index_refresh_support import (
        add_caller_and_refresh,
        make_indexed_project,
    )

    project = await make_indexed_project(tmp_path)
    tool = CodeGraphOverviewTool(str(project))
    await tool.execute({})
    await add_caller_and_refresh(project)
    result = await tool.execute({})
    assert result["summary_line"].split(",")[0] == "3 functions"


def test_find_dead_code_drops_orphans_used_as_values(tmp_path) -> None:
    """#1790：分发表里的孤立函数不是死代码；只被死函数引用的目标仍是死代码。"""
    from tree_sitter_analyzer.call_graph import CallGraph

    (tmp_path / "mod.py").write_text(
        "def in_table():\n    return 1\n\n"
        "def orphan():\n    return 2\n\n"
        "def _callback():\n    return 3\n\n"
        "def dead_registrar(register):\n    return register(_callback)\n\n"
        "class Thing:\n    def __init__(self):\n        pass\n\n"
        "TABLE = [in_table]\n",
        encoding="utf-8",
    )

    dead = _find_dead_code(CallGraph(str(tmp_path)), 50)

    assert sorted(item["name"] for item in dead) == [
        "_callback",
        "dead_registrar",
        "orphan",
    ]


# #2005：门面把上限以字符串传入时必须转成 int，非法值要点名参数。


@pytest.mark.asyncio
async def test_overview_numeric_string_cap_matches_integer(tool) -> None:
    """数字字符串上限与同值整数返回同一批入口。"""
    as_int = await _execute(tool, {"max_entry_points": 1, "output_format": "json"})
    as_str = await _execute(tool, {"max_entry_points": "1", "output_format": "json"})
    assert as_str["success"] is True
    assert as_str["entry_points"] == as_int["entry_points"]
    assert len(as_str["entry_points"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    ["max_entry_points", "max_hubs", "max_dead", "max_coupled_files"],
)
async def test_overview_non_numeric_cap_names_the_parameter(tool, key: str) -> None:
    """无法转成整数时，错误点名该参数且不是 TypeError。"""
    result = await _execute(tool, {key: "abc", "output_format": "json"})
    assert result["success"] is False
    assert result["error_type"] == "validation"
    assert result["error"] == f"{key}: an integer is required, got 'abc'"
    assert "TypeError" not in result["error"]


def test_health_facade_types_overview_integer_caps() -> None:
    """health 公共 schema 把 overview 的上限声明为 integer。"""
    from tree_sitter_analyzer.mcp.tools.health_facade import build_health_facade

    props = build_health_facade(project_root=None).get_tool_schema()["properties"]
    for name in ("max_entry_points", "max_hubs", "max_dead", "max_coupled_files"):
        assert props[name]["type"] == "integer"


def _write_py_modules(root: Path, count: int) -> None:
    """#1994：写出 ``count`` 个带函数的源文件。"""
    for index in range(count):
        (root / f"mod_{index}.py").write_text(
            f"def kept_{index}():\n    return {index}\n",
            encoding="utf-8",
        )


def test_overview_default_scan_file_budget_is_500() -> None:
    """#1994：overview 的默认文件预算是 500。"""
    default = CodeGraphOverviewTool().get_tool_schema()["properties"]["max_files"][
        "default"
    ]
    assert default == 500


@pytest.mark.asyncio
async def test_overview_scan_stops_at_exact_file_cap(tmp_path: Path) -> None:
    """#1994：超过上限时恰好检查上限个文件，并标明这不是完整概览。"""
    _write_py_modules(tmp_path, 4)
    result = await CodeGraphOverviewTool(str(tmp_path)).execute(
        {"max_files": 2, "output_format": "json"}
    )

    assert result["success"] is True
    assert result["truncated"] is True
    assert result["files_checked"] == 2
    assert result["verdict"] == "INFO"
    assert "not a complete overview" in result["summary_line"]
    assert "Scan stopped" in result["agent_summary"]["next_step"]
    assert "index action=full" in result["agent_summary"]["next_step"]


@pytest.mark.asyncio
async def test_overview_under_scan_cap_is_complete(tmp_path: Path) -> None:
    """#1994：不超过默认上限的树不标 truncated。"""
    _write_py_modules(tmp_path, 2)
    result = await CodeGraphOverviewTool(str(tmp_path)).execute(
        {"output_format": "json"}
    )

    assert result["truncated"] is False
    assert result["files_checked"] == 2
    assert result["summary"]["file_count"] == 2
