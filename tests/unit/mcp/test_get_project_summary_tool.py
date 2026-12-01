#!/usr/bin/env python3
"""
Tests for GetProjectSummaryTool MCP Tool.

Verifies toon/json format output, force_refresh behavior,
staleness detection, and fresh index loading.
Uses tmp_path fixture to avoid writing to the real project.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from tree_sitter_analyzer.mcp.tools.get_project_summary_tool import (
    GetProjectSummaryTool,
    _build_project_summary_line,
)
from tree_sitter_analyzer.mcp.utils.project_index import (
    ProjectIndex,
    ProjectIndexManager,
)


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """Create a minimal project structure for testing."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "__init__.py").write_text('"""Core source package."""\n')
    (tmp_path / "src" / "main.py").write_text("def main():\n    pass\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "__init__.py").write_text("")
    (tmp_path / "tests" / "test_foo.py").write_text("def test_foo(): pass\n")
    (tmp_path / "README.md").write_text(
        "# MyProject\n\nA great tool for doing things.\n"
    )
    (tmp_path / "pyproject.toml").write_text(
        "[tool.poetry]\nname = 'myproject'\nversion = '0.1.0'\n"
    )
    return tmp_path


@pytest.fixture
def tool(project_dir: Path) -> GetProjectSummaryTool:
    """Create a GetProjectSummaryTool pointing at the temp project directory."""
    return GetProjectSummaryTool(project_root=str(project_dir))


class TestGetProjectSummaryToolInitialization:
    """Tests for tool initialization."""

    def test_init_creates_tool(self, tool: GetProjectSummaryTool) -> None:
        """Test that initialization creates a tool instance."""
        assert tool is not None
        assert isinstance(tool, GetProjectSummaryTool)


class TestGetProjectSummaryToolDefinition:
    """Tests for get_tool_definition()."""

    def test_description_contains_when_to_use(
        self, tool: GetProjectSummaryTool
    ) -> None:
        """Test that the description contains WHEN TO USE."""
        defn = tool.get_tool_definition()
        assert "WHEN TO USE" in defn["description"]

    def test_description_contains_when_not_to_use(
        self, tool: GetProjectSummaryTool
    ) -> None:
        """Test that the description contains WHEN NOT TO USE."""
        defn = tool.get_tool_definition()
        assert "WHEN NOT TO USE" in defn["description"]

    def test_format_property_enum(self, tool: GetProjectSummaryTool) -> None:
        """Test that the format property has json option."""
        defn = tool.get_tool_definition()
        fmt_prop = defn["inputSchema"]["properties"]["format"]
        assert "json" in fmt_prop["enum"]


class TestGetProjectSummaryToolExecution:
    """Tests for execute() — core test class."""

    @pytest.mark.asyncio
    async def test_json_format_option(self, tool: GetProjectSummaryTool) -> None:
        """Test that format='json' returns a structured dictionary."""
        result = await tool.execute({"format": "json"})
        assert "file_count" in result
        assert "language_distribution" in result
        assert "top_level_structure" in result
        assert "key_files" in result
        assert "entry_points" in result

    @pytest.mark.asyncio
    async def test_force_refresh_rebuilds_index(
        self, tool: GetProjectSummaryTool, project_dir: Path
    ) -> None:
        """Test that force_refresh=True triggers a rebuild and saves a fresh index."""
        # First call builds the index
        await tool.execute({})
        cache_file = project_dir / ".tree-sitter-cache" / "project-index.json"
        assert cache_file.exists()

        # Second call with force_refresh should recreate the file
        await tool.execute({"force_refresh": True})
        assert cache_file.exists()
        # The index was rebuilt — is_fresh should be True in result
        result = await tool.execute({"force_refresh": True, "format": "json"})
        assert result.get("is_fresh") is True

    @pytest.mark.asyncio
    async def test_stale_index_reports_age_correctly(
        self, tool: GetProjectSummaryTool, project_dir: Path
    ) -> None:
        """Test that a stale index (>24h) is loaded and its age reported correctly.

        The code loads the stale index without auto-rebuilding; age_hours reflects
        the real age. force_refresh=True is required to force a rebuild.
        """
        # Build and save index with an old updated_at timestamp
        manager = ProjectIndexManager(str(project_dir))
        index = manager.build()
        # Make the index look 25 hours old
        index.updated_at = time.time() - (25 * 3600)
        manager.save(index)

        # Execute without force_refresh — should load stale index and report its age
        result = await tool.execute({"format": "json"})
        # The loaded index is 25h old, so age_hours should be ~25
        assert result["index_age_hours"] >= 24.0

    @pytest.mark.asyncio
    async def test_force_refresh_on_stale_rebuilds(
        self, tool: GetProjectSummaryTool, project_dir: Path
    ) -> None:
        """Test that force_refresh=True on a stale index triggers a rebuild."""
        # Build and save index with an old updated_at timestamp
        manager = ProjectIndexManager(str(project_dir))
        index = manager.build()
        index.updated_at = time.time() - (25 * 3600)
        manager.save(index)

        # force_refresh should bypass the stale index and rebuild
        result = await tool.execute({"force_refresh": True, "format": "json"})
        # After force rebuild, age should be near-zero
        assert result["index_age_hours"] < 1.0
        assert result["is_fresh"] is True

    @pytest.mark.asyncio
    async def test_fresh_index_loaded_from_disk(
        self, tool: GetProjectSummaryTool, project_dir: Path
    ) -> None:
        """Test that a fresh on-disk index is loaded without rebuilding."""
        # Pre-build and save the index
        manager = ProjectIndexManager(str(project_dir))
        index = manager.build()
        manager.save(index)

        # Verify the cache file exists before calling execute
        cache_file = project_dir / ".tree-sitter-cache" / "project-index.json"
        assert cache_file.exists()

        # Call execute without force_refresh — should load from disk
        result = await tool.execute({"format": "json"})
        assert result["is_fresh"] is True
        # index_age_hours should be near zero since we just built it
        assert result["index_age_hours"] < 1.0

    @pytest.mark.asyncio
    async def test_python_language_detected(self, tool: GetProjectSummaryTool) -> None:
        """Test that Python files are counted in language_distribution."""
        result = await tool.execute({"format": "json"})
        lang_dist = result["language_distribution"]
        assert "python" in lang_dist
        assert lang_dist["python"] >= 2  # src/main.py, tests/test_foo.py, etc.


@pytest.mark.asyncio
async def test_project_without_entry_point_recommends_indexed_structure(tmp_path):
    """普通库文件没有入口时，下一步不得指向已退役的搜索包装器。"""
    (tmp_path / "library.py").write_text("VALUE = 1\n", encoding="utf-8")
    tool = GetProjectSummaryTool(project_root=str(tmp_path))
    result = await tool.execute({"format": "json", "force_refresh": True})
    assert result["file_count"] == 1
    assert (
        result["agent_summary"]["next_step"]
        == "structure action=sitemap for a per-directory view"
    )


def _write_maven_app(tmp_path: Path) -> None:
    """最小 Maven 工程：src/main/java 下的 main，加上 spring-boot 父 POM。"""
    app = tmp_path / "src" / "main" / "java" / "p" / "App.java"
    app.parent.mkdir(parents=True)
    app.write_text(
        "package p;\n\n"
        "public class App {\n"
        "    public static void main(String[] args) {\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "pom.xml").write_text(
        "<project>\n"
        "  <parent>\n"
        "    <artifactId>spring-boot-starter-parent</artifactId>\n"
        "  </parent>\n"
        "</project>\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_java_main_is_card_entry_point(tmp_path: Path) -> None:
    # Issue #1998: public static void main 必须出现在名片入口里。
    _write_maven_app(tmp_path)
    tool = GetProjectSummaryTool(project_root=str(tmp_path))
    result = await tool.execute({"format": "json", "force_refresh": True})
    # 入口点是 outline 能直接用的源文件路径，不是方法标签（本 PR 的 Codex 评审）。
    assert result["entry_points"] == ["src/main/java/p/App.java"]


@pytest.mark.asyncio
async def test_pom_spring_boot_is_detected(tmp_path: Path) -> None:
    # Issue #1998: pom.xml 中的 spring-boot 标记识别为 Spring Boot。
    _write_maven_app(tmp_path)
    tool = GetProjectSummaryTool(project_root=str(tmp_path))
    result = await tool.execute({"format": "json", "force_refresh": True})
    assert result["frameworks"] == ["Spring Boot"]


@pytest.mark.asyncio
async def test_maven_card_next_step_names_structure_outline(tmp_path: Path) -> None:
    # Issue #1998: next_step 必须指向现存动作，不能再写 get_code_outline。
    _write_maven_app(tmp_path)
    tool = GetProjectSummaryTool(project_root=str(tmp_path))
    result = await tool.execute({"format": "json", "force_refresh": True})
    assert result["agent_summary"]["next_step"] == (
        "structure action=outline src/main/java/p/App.java"
    )


@pytest.mark.asyncio
async def test_gradle_detects_spring_and_junit(tmp_path: Path) -> None:
    # Issue #1998: build.gradle 里的 spring 与 junit 做粗粒度识别。
    (tmp_path / "build.gradle").write_text(
        "plugins { id 'org.springframework.boot' version '3.2.0' }\n"
        "dependencies { testImplementation "
        "'org.junit.jupiter:junit-jupiter:5.10.0' }\n",
        encoding="utf-8",
    )
    tool = GetProjectSummaryTool(project_root=str(tmp_path))
    result = await tool.execute({"format": "json", "force_refresh": True})
    assert result["frameworks"] == ["Spring", "JUnit"]


def test_critical_node_next_step_names_structure_outline() -> None:
    # Issue #1998: 有关键类时，下一步仍使用 structure action=outline。
    index = ProjectIndex(
        project_root="/tmp/petclinic",
        created_at=0.0,
        updated_at=0.0,
        file_count=50,
        language_distribution={"java": 50},
        top_level_structure=[],
        key_files=["pom.xml"],
        entry_points=[
            "src/main/java/org/springframework/samples/petclinic/PetClinicApplication.java"
        ],
        custom_notes="",
        schema_version="3",
        readme_excerpt="",
        module_descriptions={},
        critical_nodes=[{"name": "BaseEntity"}],
    )
    _, next_step = _build_project_summary_line(index, "/tmp/petclinic")
    assert next_step == (
        "structure action=outline BaseEntity for the most-referenced file's structure"
    )
