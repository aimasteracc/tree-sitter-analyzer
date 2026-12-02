"""Tests for CodeGraph Navigate tool — unified symbol navigation hub."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from tests.unit._navigation_test_support import assert_sqlite_deadline_falls_back
from tree_sitter_analyzer.mcp.tools.codegraph_navigate_tool import (
    CodeGraphNavigateTool,
    _transitive_callees,
    _transitive_callers,
)


@pytest.fixture
def tool():
    return CodeGraphNavigateTool()


@pytest.fixture
def tool_with_root(tmp_path):
    return CodeGraphNavigateTool(str(tmp_path))


class TestToolDefinition:
    def test_tool_name(self, tool):
        defn = tool.get_tool_definition()
        assert defn["name"] == "codegraph_navigate"

    def test_schema_requires_symbol(self, tool):
        schema = tool.get_tool_schema()
        assert "symbol" in schema["properties"]
        assert "symbol" in schema["required"]

    def test_schema_modes(self, tool):
        schema = tool.get_tool_schema()
        modes = schema["properties"]["mode"]["enum"]
        assert "definition" in modes
        assert "references" in modes
        assert "hierarchy" in modes
        assert "full" in modes


class TestValidateArguments:
    def test_missing_symbol_raises(self, tool):
        with pytest.raises(ValueError, match="symbol is required"):
            tool.validate_arguments({})

    def test_valid_symbol(self, tool):
        assert tool.validate_arguments({"symbol": "foo"}) is True


class TestExecuteDefinition:
    @pytest.mark.asyncio
    async def test_sqlite_deadline_falls_back_to_coordinate_query(
        self, tmp_path, monkeypatch
    ):
        await assert_sqlite_deadline_falls_back(
            tmp_path,
            monkeypatch,
            CodeGraphNavigateTool(str(tmp_path)),
            {"symbol": "target"},
        )

    @pytest.mark.asyncio
    async def test_certified_sql_error_reaches_coordinate_fallback(
        self, tmp_path, monkeypatch
    ):
        """认证查询的数据库错误必须退出 owner 并重试普通坐标查询。"""
        import tree_sitter_analyzer.index_snapshot as snapshot_owner

        bound_cache = object()
        owner = MagicMock()
        owner.query_cache.return_value = bound_cache
        owner.read_source = MagicMock()

        @contextmanager
        def certified(_project_root):
            yield owner

        calls: list[tuple[object | None, object | None]] = []

        async def execute_bound(_arguments, cache, source_reader):
            calls.append((cache, source_reader))
            if cache is bound_cache:
                raise sqlite3.DatabaseError("corrupt certified lookup")
            return {"success": True, "fallback": True}

        tool = CodeGraphNavigateTool(str(tmp_path))
        monkeypatch.setattr(snapshot_owner, "certified_index_read", certified)
        monkeypatch.setattr(tool, "_execute_bound", execute_bound)

        result = await tool.execute({"symbol": "target"})

        assert result == {"success": True, "fallback": True}
        assert calls == [(bound_cache, owner.read_source), (None, None)]

    def test_bound_definition_sql_error_is_not_converted_to_not_found(self, tool):
        """严格认证缓存的 SQL 故障不能伪装成坐标不存在。"""

        class StrictCache:
            strict_sql_errors = True
            _fts5_available = False

            @staticmethod
            def get_conn():
                connection = MagicMock()
                connection.execute.side_effect = sqlite3.DatabaseError("broken")
                return connection

        for lookup in (tool._resolve_definition, tool._find_references):
            with pytest.raises(sqlite3.DatabaseError, match="broken"):
                lookup("target", 50, StrictCache())

    def test_unbound_sql_errors_remain_explanatory_results(self, tool):
        """普通坐标查询的数据库故障仍返回可诊断结果。"""
        with (
            patch.object(tool, "get_cache", return_value=MagicMock()),
            patch(
                "tree_sitter_analyzer.symbol_resolver.SymbolResolver",
                side_effect=sqlite3.DatabaseError("broken"),
            ),
        ):
            definition = tool._resolve_definition("target", 50)
            references = tool._find_references("target", 50)

        assert definition == {
            "found": False,
            "reason": "SQLite definition lookup failed",
        }
        assert references == {
            "found": False,
            "reason": "SQLite reference lookup failed",
        }

    def test_non_database_lookup_failures_remain_explanatory_results(self, tool):
        """普通解析故障仍返回可诊断的坐标查询结果。"""
        cache = MagicMock()
        with (
            patch.object(tool, "get_cache", return_value=cache),
            patch(
                "tree_sitter_analyzer.symbol_resolver.SymbolResolver",
                side_effect=RuntimeError("resolver failed"),
            ),
        ):
            definition = tool._resolve_definition("target", 50)
            references = tool._find_references("target", 50)

        assert definition == {"found": False, "reason": "resolver failed"}
        assert references == {"found": False, "reason": "resolver failed"}

    @pytest.mark.asyncio
    async def test_definition_no_cache(self, tool):
        with patch.object(tool, "get_cache", return_value=None):
            result = await tool.execute(
                {"symbol": "foo", "mode": "definition", "output_format": "json"}
            )
        assert result["success"] is True
        assert result["definition"]["found"] is False

    @pytest.mark.asyncio
    async def test_definition_with_cache(self, tool_with_root):
        mock_cache = MagicMock()
        mock_conn = MagicMock()
        mock_conn.execute.return_value.fetchone.return_value = (10,)
        mock_cache.get_conn.return_value = mock_conn

        mock_resolver = MagicMock()
        mock_result = MagicMock()
        mock_result.definitions = []
        mock_result.resolved_via = "fts"
        mock_resolver.resolve.return_value = mock_result

        with (
            patch.object(tool_with_root, "get_cache", return_value=mock_cache),
            patch(
                "tree_sitter_analyzer.symbol_resolver.SymbolResolver",
                return_value=mock_resolver,
            ),
        ):
            result = await tool_with_root.execute(
                {"symbol": "parse_tree", "mode": "definition", "output_format": "json"}
            )
        assert result["success"] is True
        assert "definition" in result

    def test_definition_body_inlining_without_cache_keeps_coordinates(
        self, tool_with_root
    ):
        # PR #1491：认证 cache 不可用时只保留坐标，不得触发普通文件读取。
        result = {
            "definition": {
                "found": True,
                "definitions": [{"name": "target", "file": "sample.py", "line": 1}],
            }
        }
        with patch.object(tool_with_root, "get_cache", return_value=None):
            tool_with_root._inline_definition_bodies(result)
        assert result["definition"]["definitions"] == [
            {"name": "target", "file": "sample.py", "line": 1}
        ]


class TestExecuteHierarchy:
    def test_bound_hierarchy_never_parses_live_files(self, tool, monkeypatch):
        """认证缓存为空时也不能退回实时文件解析。"""
        from tree_sitter_analyzer.call_graph import CallGraph

        class EmptyCache:
            @staticmethod
            def get_call_edges():
                return []

            @staticmethod
            def get_functions():
                return []

            @staticmethod
            def get_imports():
                return {}

        monkeypatch.setattr(
            CallGraph,
            "build",
            lambda _self: pytest.fail("认证层级查询不能解析实时文件"),
        )

        result = tool._call_hierarchy("target", None, 1, 50, EmptyCache())

        assert result["callers"] == []
        assert result["callees"] == []

    @pytest.mark.asyncio
    async def test_hierarchy_no_graph(self, tool):
        mock_graph = MagicMock()
        mock_graph.build.side_effect = Exception("no project")
        with patch.object(tool, "get_call_graph", return_value=mock_graph):
            result = await tool.execute(
                {"symbol": "foo", "mode": "hierarchy", "output_format": "json"}
            )
        assert result["success"] is True
        assert result["hierarchy"]["callers"] == []
        assert result["hierarchy"]["callees"] == []

    @pytest.mark.asyncio
    async def test_hierarchy_with_callers_and_callees(self, tool):
        mock_graph = MagicMock()
        mock_graph.callers_of.return_value = [
            {"name": "bar", "file": "b.py", "line": 5, "language": "python"},
        ]
        mock_graph.callees_of.return_value = [
            {"name": "baz", "file": "c.py", "line": 10, "language": "python"},
        ]
        with patch.object(tool, "get_call_graph", return_value=mock_graph):
            result = await tool.execute(
                {
                    "symbol": "foo",
                    "mode": "hierarchy",
                    "depth": 1,
                    "output_format": "json",
                }
            )
        assert result["success"] is True
        assert result["hierarchy"]["caller_count"] == 1
        assert result["hierarchy"]["callees_count"] == 1
        assert result["hierarchy"]["callers"][0]["name"] == "bar"
        assert result["hierarchy"]["callees"][0]["name"] == "baz"

    @pytest.mark.asyncio
    async def test_hierarchy_transitive_depth(self, tool):
        mock_graph = MagicMock()
        mock_graph.build.return_value = None

        def callers_of(name, fp=None):
            if name == "foo":
                return [
                    {"name": "bar", "file": "b.py", "line": 5, "language": "python"},
                ]
            if name == "bar":
                return [
                    {"name": "baz", "file": "c.py", "line": 10, "language": "python"},
                ]
            return []

        mock_graph.callers_of.side_effect = callers_of
        mock_graph.callees_of.return_value = []
        with patch.object(tool, "get_call_graph", return_value=mock_graph):
            result = await tool.execute(
                {
                    "symbol": "foo",
                    "mode": "hierarchy",
                    "depth": 3,
                    "output_format": "json",
                }
            )
        assert result["success"] is True
        tc = result["hierarchy"]["transitive_callers"]
        names = [r["name"] for r in tc]
        assert "bar" in names
        assert "baz" in names

    @pytest.mark.asyncio
    async def test_hierarchy_lists_capped_but_counts_full(self, tool):
        """Wave 1b (audit nav-08b): emitted caller/callee lists are capped so a
        hub does not overflow the token budget; counts stay accurate."""
        from tree_sitter_analyzer.mcp.tools.codegraph_navigate_tool import _MAX_LISTED

        mock_graph = MagicMock()
        mock_graph.build.return_value = None
        mock_graph.callers_of.return_value = [
            {"name": f"c{i}", "file": f"f{i}.py", "line": i, "language": "python"}
            for i in range(_MAX_LISTED + 12)
        ]
        mock_graph.callees_of.return_value = []
        with patch.object(tool, "get_call_graph", return_value=mock_graph):
            result = await tool.execute(
                {
                    "symbol": "hub",
                    "mode": "hierarchy",
                    "depth": 1,
                    "output_format": "json",
                }
            )
        h = result["hierarchy"]
        assert len(h["callers"]) == _MAX_LISTED
        assert h["caller_count"] == _MAX_LISTED + 12
        assert h["lists_truncated"] is True
        assert h["listed_cap"] == _MAX_LISTED

    @pytest.mark.asyncio
    async def test_hierarchy_not_found_hint_suggests_class_hierarchy(self, tool):
        """Hierarchy mode NOT_FOUND: hint must redirect to --class-hierarchy."""
        mock_graph = MagicMock()
        mock_graph.build.side_effect = Exception("no graph")
        with patch.object(tool, "get_call_graph", return_value=mock_graph):
            result = await tool.execute(
                {"symbol": "MyClass", "mode": "hierarchy", "output_format": "json"}
            )
        assert result["verdict"] == "NOT_FOUND"
        assert "--class-hierarchy" in result["hint"]
        assert "--class-hierarchy-class MyClass" in result["hint"]
        # PR #1350：默认 summary 模式忽略类名，提示必须显式选择 tree。
        assert "--class-hierarchy-mode tree" in result["hint"]
        assert "CALL graph" in result["hint"]

    @pytest.mark.asyncio
    async def test_hierarchy_not_found_agent_summary_mentions_class_hierarchy(
        self, tool
    ):
        """agent_summary.next_step for hierarchy NOT_FOUND must reference --class-hierarchy."""
        mock_graph = MagicMock()
        mock_graph.build.side_effect = Exception("no graph")
        with patch.object(tool, "get_call_graph", return_value=mock_graph):
            result = await tool.execute(
                {"symbol": "MyClass", "mode": "hierarchy", "output_format": "json"}
            )
        next_step = result["agent_summary"]["next_step"]
        assert "--class-hierarchy" in next_step
        assert "--class-hierarchy-mode tree" in next_step
        assert "MyClass" in next_step

    @pytest.mark.asyncio
    async def test_non_hierarchy_not_found_uses_generic_hint(self, tool):
        """Full mode NOT_FOUND: hint must NOT inject class-hierarchy suggestion."""
        mock_graph = MagicMock()
        mock_graph.build.side_effect = Exception("no graph")
        with (
            patch.object(tool, "get_cache", return_value=None),
            patch.object(tool, "get_call_graph", return_value=mock_graph),
        ):
            result = await tool.execute(
                {"symbol": "unknown_fn", "mode": "full", "output_format": "json"}
            )
        assert result["verdict"] == "NOT_FOUND"
        hint = result.get("hint", "")
        assert "--class-hierarchy" not in hint


class TestExecuteFull:
    @pytest.mark.asyncio
    async def test_full_mode(self, tool):
        mock_graph = MagicMock()
        mock_graph.build.return_value = None
        mock_graph.callers_of.return_value = []
        mock_graph.callees_of.return_value = []
        with (
            patch.object(tool, "get_cache", return_value=None),
            patch.object(tool, "get_call_graph", return_value=mock_graph),
        ):
            result = await tool.execute(
                {"symbol": "foo", "mode": "full", "output_format": "json"}
            )
        assert result["success"] is True
        assert "definition" in result
        assert "references" in result
        assert "hierarchy" in result


class TestExecuteOutputFormat:
    @pytest.mark.asyncio
    async def test_json_format(self, tool):
        mock_graph = MagicMock()
        mock_graph.build.side_effect = Exception("no project")
        with patch.object(tool, "get_call_graph", return_value=mock_graph):
            result = await tool.execute(
                {"symbol": "foo", "mode": "hierarchy", "output_format": "json"}
            )
        assert "toon_content" not in result
        assert "success" in result


class TestTransitiveHelpers:
    def test_transitive_callers_bounded(self):
        graph = MagicMock()

        def callers_of(name, fp=None):
            return [
                {
                    "name": f"{name}_caller",
                    "file": "f.py",
                    "line": 1,
                    "language": "python",
                }
            ]

        graph.callers_of.side_effect = callers_of
        result = _transitive_callers(graph, "root", None, 3)
        assert len(result) <= 50

    def test_transitive_callees_no_cycles(self):
        graph = MagicMock()

        def callees_of(name, fp=None):
            if name == "a":
                return [{"name": "b", "file": "f.py", "line": 1, "language": "python"}]
            if name == "b":
                return [{"name": "a", "file": "f.py", "line": 5, "language": "python"}]
            return []

        graph.callees_of.side_effect = callees_of
        result = _transitive_callees(graph, "a", None, 5)
        names = [r["name"] for r in result]
        assert names.count("a") <= 1
        assert names.count("b") <= 1


class TestProjectRootChanged:
    def test_resets_caches(self, tool_with_root):
        tool_with_root._call_graph = MagicMock()  # noqa: SLF001 — test setup write
        tool_with_root._cache = MagicMock()  # noqa: SLF001 — test setup write
        tool_with_root._on_project_root_changed(None)
        assert not tool_with_root.call_graph_initialized
        assert not tool_with_root.cache_initialized


class TestDefinitionBodyInlining:
    """P2: nav navigate inlines the definition body (coordinates -> content)."""

    @pytest.fixture
    def indexed(self, tmp_path):
        from tree_sitter_analyzer.ast_cache import ASTCache

        (tmp_path / "svc.py").write_text(
            "class UserService:\n"
            "    def get_user(self, user_id):\n"
            "        return self._find(user_id)\n"
            "\n"
            "    def _find(self, user_id):\n"
            "        return 'FOUND_MARKER'\n",
            encoding="utf-8",
        )
        cache = ASTCache(str(tmp_path))
        # #1625：增量运行现在会认证清单；本组用例需要显式未认证的索引。
        cache.index_project(max_files=100, certify_manifest=False)
        cache.close()
        return str(tmp_path)

    @pytest.mark.asyncio
    async def test_uncertified_definition_stays_coordinate_only(self, indexed):
        tool = CodeGraphNavigateTool(indexed)
        result = await tool.execute(
            {"symbol": "_find", "mode": "definition", "output_format": "json"}
        )
        assert result["definition"]["found"] is True
        defs = result["definition"]["definitions"]
        assert all("body" not in definition for definition in defs)
        assert "no Read needed" not in result.get("next_step", "")

    @pytest.mark.asyncio
    async def test_certified_definition_restores_indexed_body(self, tmp_path):
        from tree_sitter_analyzer.mcp.tools.full_index_tool import (
            CodeGraphFullIndexTool,
        )

        (tmp_path / "svc.py").write_text(
            "def target():\n    return 'CERTIFIED_NAV_BODY'\n", encoding="utf-8"
        )
        indexed = await CodeGraphFullIndexTool(str(tmp_path)).execute(
            {"mode": "full", "max_files": 10}
        )
        assert indexed["published"] is True
        result = await CodeGraphNavigateTool(str(tmp_path)).execute(
            {"symbol": "target", "mode": "definition", "output_format": "json"}
        )
        body = result["definition"]["definitions"][0]["body"]["content"]
        assert "CERTIFIED_NAV_BODY" in body

    @pytest.mark.asyncio
    async def test_definition_move_after_bound_query_drops_body(
        self, tmp_path, monkeypatch
    ):
        from tree_sitter_analyzer.mcp.tools.full_index_tool import (
            CodeGraphFullIndexTool,
        )
        from tree_sitter_analyzer.symbol_resolver import SymbolResolver

        source = tmp_path / "svc.py"
        source.write_text("def target():\n    return 'INDEXED_NAV'\n", encoding="utf-8")
        assert (
            await CodeGraphFullIndexTool(str(tmp_path)).execute(
                {"mode": "full", "max_files": 10}
            )
        )["published"] is True
        original = SymbolResolver.resolve

        def resolve_then_move(self, symbol):
            found = original(self, symbol)
            source.write_text(
                "\n\ndef target():\n    return 'MOVED_NAV'\n", encoding="utf-8"
            )
            return found

        monkeypatch.setattr(SymbolResolver, "resolve", resolve_then_move)
        result = await CodeGraphNavigateTool(str(tmp_path)).execute(
            {"symbol": "target", "mode": "definition", "output_format": "json"}
        )
        assert all("body" not in row for row in result["definition"]["definitions"])
        assert "no Read needed" not in result.get("next_step", "")


def _definition_stub(count):
    record = MagicMock()
    record.to_dict.return_value = {"name": "f", "file": f"m{count}.py", "line": 1}
    return record


class TestLimitContract:
    """``limit`` bounds both listings; counts stay complete."""

    def test_schema_declares_limit(self, tool):
        prop = tool.get_tool_schema()["properties"]["limit"]
        assert prop["type"] == "integer"
        assert prop["default"] == 50
        assert prop["minimum"] == 1

    @pytest.mark.asyncio
    async def test_references_are_capped_and_reported(self, tool_with_root):
        refs = [MagicMock() for _ in range(120)]
        for i, r in enumerate(refs):
            r.to_dict.return_value = {"file": f"m{i}.py", "line": i + 1}
        ref_result = MagicMock()
        ref_result.references = refs
        ref_result.definitions = []

        mock_resolver = MagicMock()
        mock_resolver.find_references.return_value = ref_result

        with (
            patch.object(tool_with_root, "get_cache", return_value=MagicMock()),
            patch.object(tool_with_root, "_inline_definition_bodies"),
            patch(
                "tree_sitter_analyzer.symbol_resolver.SymbolResolver",
                return_value=mock_resolver,
            ),
        ):
            result = await tool_with_root.execute(
                {
                    "symbol": "f",
                    "mode": "references",
                    "limit": 10,
                    "output_format": "json",
                }
            )

        references = result["references"]
        assert len(references["references"]) == 10
        assert references["reference_count"] == 120, "the count must stay complete"
        assert references["references_truncated"] is True
        assert references["listed_cap"] == 10
        assert result["truncated"] is True

    @pytest.mark.asyncio
    async def test_definitions_are_capped_and_reported(self, tool_with_root):
        resolve_result = MagicMock()
        resolve_result.definitions = [_definition_stub(i) for i in range(80)]
        resolve_result.resolved_via = "fts"

        mock_resolver = MagicMock()
        mock_resolver.resolve.return_value = resolve_result

        with (
            patch.object(tool_with_root, "get_cache", return_value=MagicMock()),
            patch.object(tool_with_root, "_inline_definition_bodies"),
            patch(
                "tree_sitter_analyzer.symbol_resolver.SymbolResolver",
                return_value=mock_resolver,
            ),
        ):
            result = await tool_with_root.execute(
                {
                    "symbol": "f",
                    "mode": "definition",
                    "limit": 5,
                    "output_format": "json",
                }
            )

        definition = result["definition"]
        assert len(definition["definitions"]) == 5
        assert definition["count"] == 80, "the count must stay complete"
        assert definition["definitions_truncated"] is True
        assert result["truncated"] is True

    @pytest.mark.asyncio
    async def test_within_limit_is_not_reported_as_truncated(self, tool_with_root):
        resolve_result = MagicMock()
        resolve_result.definitions = [_definition_stub(i) for i in range(3)]
        resolve_result.resolved_via = "fts"
        mock_resolver = MagicMock()
        mock_resolver.resolve.return_value = resolve_result

        with (
            patch.object(tool_with_root, "get_cache", return_value=MagicMock()),
            patch.object(tool_with_root, "_inline_definition_bodies"),
            patch(
                "tree_sitter_analyzer.symbol_resolver.SymbolResolver",
                return_value=mock_resolver,
            ),
        ):
            result = await tool_with_root.execute(
                {"symbol": "f", "mode": "definition", "output_format": "json"}
            )

        assert result["truncated"] is False
        assert result["definition"]["definitions_truncated"] is False
        assert "listing" not in result["agent_summary"]["summary_line"]

    @pytest.mark.asyncio
    async def test_truncated_summary_tells_the_agent_to_raise_limit(
        self, tool_with_root
    ):
        refs = [MagicMock() for _ in range(60)]
        for i, r in enumerate(refs):
            r.to_dict.return_value = {"file": f"m{i}.py", "line": i + 1}
        ref_result = MagicMock()
        ref_result.references = refs
        ref_result.definitions = []
        mock_resolver = MagicMock()
        mock_resolver.find_references.return_value = ref_result

        with (
            patch.object(tool_with_root, "get_cache", return_value=MagicMock()),
            patch.object(tool_with_root, "_inline_definition_bodies"),
            patch(
                "tree_sitter_analyzer.symbol_resolver.SymbolResolver",
                return_value=mock_resolver,
            ),
        ):
            result = await tool_with_root.execute(
                {
                    "symbol": "f",
                    "mode": "references",
                    "limit": 25,
                    "output_format": "json",
                }
            )

        summary = result["agent_summary"]
        assert "60 refs" in summary["summary_line"]
        assert "25/60 refs" in summary["summary_line"]
        assert "limit=25" in summary["next_step"]
        assert "raise limit" in summary["next_step"]

    @pytest.mark.asyncio
    async def test_limit_below_one_is_clamped_rather_than_empty(self, tool_with_root):
        resolve_result = MagicMock()
        resolve_result.definitions = [_definition_stub(i) for i in range(3)]
        resolve_result.resolved_via = "fts"
        mock_resolver = MagicMock()
        mock_resolver.resolve.return_value = resolve_result

        with (
            patch.object(tool_with_root, "get_cache", return_value=MagicMock()),
            patch.object(tool_with_root, "_inline_definition_bodies"),
            patch(
                "tree_sitter_analyzer.symbol_resolver.SymbolResolver",
                return_value=mock_resolver,
            ),
        ):
            result = await tool_with_root.execute(
                {
                    "symbol": "f",
                    "mode": "definition",
                    "limit": 0,
                    "output_format": "json",
                }
            )

        assert len(result["definition"]["definitions"]) == 1
        assert result["listed_cap"] == 1


class TestBodyInliningDegrades:
    """When no body resolves, the response stays coordinate-only."""

    @pytest.fixture
    def indexed(self, tmp_path):
        from tree_sitter_analyzer.ast_cache import ASTCache

        (tmp_path / "svc.py").write_text(
            "def present():\n    return 1\n", encoding="utf-8"
        )
        cache = ASTCache(str(tmp_path))
        cache.index_project(max_files=100)
        cache.close()
        return str(tmp_path)

    def test_unresolvable_body_leaves_coordinates_and_no_deterrent(self, indexed):
        tool = CodeGraphNavigateTool(indexed)
        record = {"name": "ghost", "file": "absent.py", "line": 1}
        result = {"definition": {"found": True, "definitions": [record]}}

        tool._inline_definition_bodies(result)

        definition = result["definition"]
        assert "body" not in definition["definitions"][0]
        assert "bodied_count" not in definition
        assert "body_cap" not in definition
        assert "next_step" not in result, (
            "the 'no Read needed' deterrent must only appear when content was given"
        )

    def test_unbound_body_helper_does_not_report_bodied_count(self, indexed):
        tool = CodeGraphNavigateTool(indexed)
        result = {
            "definition": {
                "found": True,
                "definitions": [
                    {"name": "present", "file": "svc.py", "line": 1, "end_line": 2}
                ],
            }
        }

        tool._inline_definition_bodies(result)

        definition = result["definition"]
        assert "bodied_count" not in definition
        assert "body_cap" not in definition


@pytest.mark.slow_ok  # 两次真实索引（首建 + 刷新）即被测行为
@pytest.mark.asyncio
async def test_navigate_hierarchy_sees_new_caller_after_in_server_refresh(tmp_path):
    # Issue #1611：references 已含新调用者，但 hierarchy 仍来自旧调用图。
    from tests.unit._index_refresh_support import (
        add_caller_and_refresh,
        make_indexed_project,
    )

    project = await make_indexed_project(tmp_path)
    tool = CodeGraphNavigateTool(str(project))
    await tool.execute({"symbol": "target"})
    await add_caller_and_refresh(project)
    result = await tool.execute({"symbol": "target"})
    assert sorted(c["name"] for c in result["hierarchy"]["callers"]) == [
        "new_caller",
        "old_caller",
    ]


def _index_java_owner(tmp_path, *, controller: bool) -> None:
    """#2002 夹具：Owner，以及可选的控制器和测试。"""
    from tree_sitter_analyzer.ast_cache import ASTCache

    files = {
        "src/main/java/p/Owner.java": (
            "package p;\n"
            "public class Owner {\n"
            "    private String firstName;\n"
            "    public String getFirstName() { return firstName; }\n"
            "}\n"
        ),
    }
    if controller:
        files["src/main/java/p/OwnerController.java"] = (
            "package p;\n"
            "public class OwnerController {\n"
            "    public Owner findOwner(int id) {\n"
            "        Owner owner = new Owner();\n"
            "        return owner;\n"
            "    }\n"
            "}\n"
        )
        files["src/test/java/p/OwnerControllerTests.java"] = (
            "package p;\n"
            "import org.springframework.boot.test.autoconfigure.web.servlet.WebMvcTest;\n"
            "@WebMvcTest(OwnerController.class)\n"
            "public class OwnerControllerTests {}\n"
        )
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    cache.index_project(max_files=50)
    cache.close()


def test_navigate_owner_references_include_type_and_creation(tmp_path):
    # #2002：返回类型、变量类型、new Owner() 正好 3 处，都在控制器里。
    _index_java_owner(tmp_path, controller=True)
    result = asyncio.run(
        CodeGraphNavigateTool(str(tmp_path)).execute(
            {"symbol": "Owner", "mode": "references", "output_format": "json"}
        )
    )
    refs = result["references"]
    assert refs["found"] is True
    assert refs["reference_count"] == 3
    assert sorted(
        (item["line"], item["reference_type"]) for item in refs["references"]
    ) == [
        (3, "type"),
        (4, "object_creation"),
        (4, "type"),
    ]
    assert {item["file"] for item in refs["references"]} == {
        "src/main/java/p/OwnerController.java"
    }


def _java_type_names(source: str) -> list[str]:
    import tree_sitter
    import tree_sitter_java

    from tree_sitter_analyzer.java_type_references import collect_java_type_references

    parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_java.language()))
    tree = parser.parse(source.encode("utf-8"))
    return [item["name"] for item in collect_java_type_references(tree, source)]


def test_java_type_name_uses_utf8_offsets():
    # #2002：中文注释之后，字节偏移不能按 Python 字符下标去切。
    assert _java_type_names("// 中文\nclass Use { Owner value; }\n") == ["Owner"]


def test_java_type_parameter_use_is_not_a_concrete_class():
    # #2002：类或方法上的类型参数不是具体类引用。
    assert (
        _java_type_names("class Result<Value> { Value get() { return null; } }\n") == []
    )
    assert (
        _java_type_names(
            "class Box { <Value> Value get(Value value) { return value; } }\n"
        )
        == []
    )
    assert _java_type_names(
        "class Result<Value> { Owner get() { return null; } }\n"
    ) == ["Owner"]


def test_navigate_owner_controller_class_literal_is_one_reference(tmp_path):
    # #2002：OwnerController.class 是 OwnerController 的一处引用。
    _index_java_owner(tmp_path, controller=True)
    result = asyncio.run(
        CodeGraphNavigateTool(str(tmp_path)).execute(
            {
                "symbol": "OwnerController",
                "mode": "references",
                "output_format": "json",
            }
        )
    )
    refs = result["references"]
    assert refs["found"] is True
    assert refs["reference_count"] == 1
    assert refs["references"][0]["file"] == "src/test/java/p/OwnerControllerTests.java"
    assert refs["references"][0]["line"] == 3
    assert refs["references"][0]["reference_type"] == "class_literal"


def test_navigate_zero_refs_does_not_say_symbol_missing(tmp_path):
    # #2002：解析到定义但没有引用时，不能提示符号不在索引里。
    _index_java_owner(tmp_path, controller=False)
    result = asyncio.run(
        CodeGraphNavigateTool(str(tmp_path)).execute(
            {"symbol": "Owner", "mode": "references", "output_format": "json"}
        )
    )
    assert result["references"]["definition_count"] == 1
    assert result["references"]["reference_count"] == 0
    assert result["references"]["found"] is False
    assert result["verdict"] == "INFO"
    assert result["agent_summary"]["next_step"] == (
        "Use nav action=callers/callees for the call graph, "
        "or nav action=impact for blast-radius analysis."
    )
