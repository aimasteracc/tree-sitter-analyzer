#!/usr/bin/env python3
"""
Tests for the Query MCP Tool.

This module tests the QueryTool class which provides
tree-sitter query functionality.
"""

from pathlib import Path

import pytest

from tests.unit.mcp import _test_query_tool_test_mixin as _query_mixins
from tests.unit.mcp import (
    _test_query_tool_test_mixin_extra as _query_coverage_mixins,
)
from tree_sitter_analyzer.mcp.tools.query_tool import QueryTool


@pytest.fixture
def tool():
    """Create a fresh tool instance for each test."""
    return QueryTool()


@pytest.fixture
def sample_python_file(tmp_path: Path):
    """Create a sample Python file for testing."""
    python_file = tmp_path / "sample.py"
    python_file.write_text(
        """import os\n\nclass SampleClass:\n    def __init__(self):\n        self.value = 0\n\n    def method1(self):\n        return self.value\n\n    def method2(self, x):\n        return x * 2\n\ndef standalone_function():\n    return \"hello\"\n"""
    )
    return python_file


@pytest.fixture
def mock_query_results():
    """Create mock query results."""
    return [
        {
            "capture_name": "method",
            "content": "def method1(self):\n    return self.value",
            "start_line": 6,
            "end_line": 7,
            "node_type": "function_definition",
        },
        {
            "capture_name": "method",
            "content": "def method2(self, x):\n    return x * 2",
            "start_line": 9,
            "end_line": 10,
            "node_type": "function_definition",
        },
    ]


class TestQueryToolInitialization(_query_mixins.TestQueryToolInitializationTestMixin):
    """Tests for tool initialization."""

    pass


class TestSetProjectPath(_query_mixins.TestSetProjectPathTestMixin):
    """Tests for set_project_path method."""

    pass


class TestGetToolDefinition(_query_mixins.TestGetToolDefinitionTestMixin):
    """Tests for get_tool_definition method."""

    pass


class TestValidateArguments(_query_mixins.TestValidateArgumentsTestMixin):
    """Tests for validate_arguments method."""

    pass


class TestExecute(_query_mixins.TestExecuteTestMixin):
    """Tests for execute method."""

    pass


class TestFormatSummary(_query_mixins.TestFormatSummaryTestMixin):
    """Tests for _format_summary method."""

    pass


class TestExtractNameFromContent(_query_mixins.TestExtractNameFromContentTestMixin):
    """Tests for _extract_name_from_content method."""

    pass


class TestGetAvailableQueries(_query_mixins.TestGetAvailableQueriesTestMixin):
    """Tests for get_available_queries method."""

    pass


class TestExecuteAdditionalCoverage(
    _query_mixins.TestExecuteAdditionalCoverageTestMixin
):
    """Additional coverage for execute."""

    pass


class TestFormatSummaryAdditional(_query_mixins.TestFormatSummaryAdditionalTestMixin):
    """Additional coverage for _format_summary."""

    pass


class TestExtractNameAdditional(_query_mixins.TestExtractNameAdditionalTestMixin):
    """Additional coverage for _extract_name_from_content."""

    pass


class TestValidateArgumentsAdditional(
    _query_mixins.TestValidateArgumentsAdditionalTestMixin
):
    """Additional coverage for validate_arguments."""

    pass


class TestExecuteCoverageBoost(_query_mixins.TestExecuteCoverageBoostTestMixin):
    """Coverage for execute edge branches."""

    pass


class TestFormatSummaryCoverageBoost(
    _query_mixins.TestFormatSummaryCoverageBoostTestMixin
):
    """Coverage for _format_summary branches."""

    pass


class TestExtractNameCoverageBoost(_query_mixins.TestExtractNameCoverageBoostTestMixin):
    """Coverage for _extract_name_from_content branches."""

    pass


class TestValidateArgumentsCoverageBoost(
    _query_mixins.TestValidateArgumentsCoverageBoostTestMixin
):
    """Coverage for validate_arguments branches."""

    pass


class TestCategorizeQueries(_query_mixins.TestCategorizeQueriesTestMixin):
    """Tests for _categorize_queries."""

    pass


class TestExecuteInvalidQueryKey(_query_mixins.TestExecuteInvalidQueryKeyTestMixin):
    """Tests for execute when query_key/empty results handling."""

    pass


class TestBuildNextSteps(_query_mixins.TestBuildNextStepsTestMixin):
    """Tests for _build_next_steps method."""

    pass


class TestCategorizeQueriesCoverage(
    _query_coverage_mixins.TestCategorizeQueriesCoverageTestMixin
):
    """Coverage for _categorize_queries remaining branches."""

    pass


@pytest.mark.asyncio
async def test_query_directory_file_path_is_a_validation_error(tmp_path: Path) -> None:
    """#2005：目录 file_path 是校验错误，DSL 按文件执行。"""
    from tree_sitter_analyzer.mcp.tools.search_facade import build_search_facade

    package = tmp_path / "pkg"
    package.mkdir()
    (package / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    facade = build_search_facade(str(tmp_path))
    result = await facade.execute(
        {
            "action": "query",
            "file_path": str(package),
            "query_key": "functions",
            "output_format": "json",
        }
    )
    assert result["success"] is False
    assert result["error_type"] == "validation"
    assert result["error"] == "file_path must be a file; the DSL runs per file"
    assert "IsADirectoryError" not in result["error"]


@pytest.mark.asyncio
async def test_query_without_file_path_is_a_validation_error(tmp_path: Path) -> None:
    """#2005：缺 file_path 仍要求 file_path 或 symbol，且归类为校验错误。"""
    from tree_sitter_analyzer.mcp.server_utils.error_recovery import (
        build_agent_friendly_error,
    )
    from tree_sitter_analyzer.mcp.tools.search_facade import build_search_facade

    facade = build_search_facade(str(tmp_path))
    with pytest.raises(Exception, match="file_path or symbol is required") as exc:
        await facade.execute(
            {"action": "query", "query_key": "functions", "output_format": "json"}
        )
    payload = build_agent_friendly_error("search", exc.value, arguments={})
    assert payload["error_type"] == "validation"
    assert "file_path or symbol is required" in payload["error"]


def test_empty_query_next_step_uses_search_text() -> None:
    """#2005：空结果的 next_step 指向本服务的 search action=text。"""
    from tree_sitter_analyzer.mcp.tools.query_helpers import build_query_agent_summary

    summary = build_query_agent_summary(
        file_path="OwnerController.java",
        language="java",
        query="(method_declaration)",
        count=0,
        elapsed_ms=1.0,
        truncated=False,
    )
    assert summary["next_step"] == (
        "Try a broader query_key, or use search action=text to find the symbol by text."
    )
