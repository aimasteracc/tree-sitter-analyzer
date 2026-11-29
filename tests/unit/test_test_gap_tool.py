#!/usr/bin/env python3

import pytest

from tree_sitter_analyzer.mcp.tools.test_gap_tool import CodeGraphTestGapTool
from tree_sitter_analyzer.test_gap_analyzer import _collect_files, analyze_coverage_gaps


@pytest.fixture
def tool(tmp_path):
    t = CodeGraphTestGapTool()
    t.set_project_path(str(tmp_path))
    return t


@pytest.fixture
def project_with_code(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "service.py").write_text(
        "def process(data):\n    return data\n\n"
        "def validate(item):\n    return bool(item)\n"
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_service.py").write_text(
        "def test_process():\n    assert process([]) == []\n"
    )
    return tmp_path


class TestCodeGraphTestGapTool:
    def test_tool_definition(self, tool):
        defn = tool.get_tool_definition()
        assert defn["name"] == "codegraph_test_gap"
        assert "inputSchema" in defn

    def test_schema_has_modes(self, tool):
        schema = tool.get_tool_schema()
        mode_enum = schema["properties"]["mode"]["enum"]
        assert "summary" in mode_enum
        assert "gaps" in mode_enum
        assert "file" in mode_enum

    def test_validate_no_mode(self):
        t = CodeGraphTestGapTool()
        assert t.validate_arguments({})

    def test_validate_invalid_mode(self):
        t = CodeGraphTestGapTool()
        with pytest.raises(ValueError, match="Invalid mode"):
            t.validate_arguments({"mode": "invalid"})

    def test_validate_file_mode_no_path(self):
        t = CodeGraphTestGapTool()
        with pytest.raises(ValueError, match="file_path"):
            t.validate_arguments({"mode": "file"})

    @pytest.mark.asyncio
    async def test_execute_summary(self, tool, project_with_code):
        tool.set_project_path(str(project_with_code))
        result = await tool.execute({"mode": "summary"})
        assert result["success"] is True
        assert "coverage_pct" in result
        assert "total_production_symbols" in result

    @pytest.mark.asyncio
    async def test_execute_gaps(self, tool, project_with_code):
        tool.set_project_path(str(project_with_code))
        # json mode pins the structured shape; in TOON mode `gaps` is a bulk
        # field carried only inside toon_content (issue #439 strip surface).
        result = await tool.execute({"mode": "gaps", "output_format": "json"})
        assert result["success"] is True
        assert "gaps" in result
        assert isinstance(result["gaps"], list)

    @pytest.mark.asyncio
    async def test_execute_file_mode(self, tool, project_with_code):
        tool.set_project_path(str(project_with_code))
        result = await tool.execute(
            {
                "mode": "file",
                "file_path": "service.py",
            }
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_execute_no_project_root(self):
        t = CodeGraphTestGapTool()
        result = await t.execute({"mode": "summary"})
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_execute_empty_project(self, tool, tmp_path):
        tool.set_project_path(str(tmp_path))
        result = await tool.execute({"mode": "gaps"})
        assert result["success"] is True
        assert result["gap_count"] == 0


class TestPackageScopeCollectFiles:
    """Issue #457: max_files cap must not let test dirs crowd out the package tree."""

    def _make_project(self, tmp_path):
        """Multi-package project with a tests/ dir that sorts before pkg/."""
        # Production package with 2 functions
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "__init__.py").write_text("")
        (tmp_path / "pkg" / "sub").mkdir()
        (tmp_path / "pkg" / "sub" / "module.py").write_text(
            "def alpha():\n    pass\n\ndef beta():\n    pass\n"
        )
        # Root-level utility (production — not in any non-prod dir)
        (tmp_path / "util.py").write_text("def helper():\n    pass\n")
        # tests/ directory with 10 files (sorts before pkg/)
        (tmp_path / "tests").mkdir()
        for i in range(10):
            (tmp_path / "tests" / f"test_x{i:02d}.py").write_text(
                f"def test_func{i}():\n    pass\n"
            )
        return tmp_path

    def test_max_files_cap_counts_production_files_only(self, tmp_path):
        """max_files cap must be reached only by production files.

        Previously a shared counter burned the budget on test files so that
        pkg/sub/module.py was never reached (issue #457).  With the fix, each
        unit of max_files corresponds to exactly one *production* file."""
        project = self._make_project(tmp_path)
        # With max_files=3 we expect exactly 3 production files in the result
        # (util.py + pkg/__init__.py + pkg/sub/module.py).  Previously, 3 test
        # files would have exhausted the budget first and no production file
        # would appear.
        files = _collect_files(str(project), None, max_files=3)
        prod = [(f, lang) for f, lang, t in files if not t]
        assert len(prod) == 3

    def test_tests_collected_after_production_cap_reached(self, tmp_path):
        """Codex P2 (#479): the production cap must not stop the walk.

        With a production dir (app/) sorting BEFORE tests/, exhausting
        max_files on production files used to early-return and skip tests/
        entirely — naming-based matching then misreported covered symbols
        as gaps.  After the fix the walk continues: production collection
        stops at the cap but ALL later test files are still collected."""
        (tmp_path / "app").mkdir()
        for i in range(5):
            (tmp_path / "app" / f"mod{i}.py").write_text(f"def fn{i}():\n    pass\n")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_mod0.py").write_text("def test_fn0():\n    pass\n")
        files = _collect_files(str(tmp_path), None, max_files=2)
        prod = [f for f, lang, t in files if not t]
        tests = [f for f, lang, t in files if t]
        assert len(prod) == 2
        assert len(tests) == 1
        assert tests[0].endswith("test_mod0.py")

    def test_package_symbols_included_in_scan(self, tmp_path):
        """pkg/sub/module.py symbols must appear in production count even when
        tests/ has many files and sorts before pkg/ (issue #457)."""
        project = self._make_project(tmp_path)
        result = analyze_coverage_gaps(str(project), max_files=5)
        # 2 functions in pkg/sub/module.py + 1 in util.py = 3 prod symbols
        assert result.total_production_symbols == 3

    def test_tests_dir_does_not_count_as_production(self, tmp_path):
        """Files inside tests/ are never counted as production symbols."""
        project = self._make_project(tmp_path)
        result = analyze_coverage_gaps(str(project), max_files=1000)
        # Production files: pkg/__init__.py, pkg/sub/module.py, util.py = 3 files
        assert result.summary["production_files"] == 3

    def test_test_files_still_used_for_naming_coverage(self, tmp_path):
        """Tests inside tests/ are still scanned for naming-convention matching
        even though they do not count as production code."""
        project = self._make_project(tmp_path)
        # test_x00.py contains test_func0 — this does not match alpha/beta/helper
        result = analyze_coverage_gaps(str(project), max_files=1000)
        # All 3 prod symbols should be gaps (test names don't match alpha/beta/helper)
        assert result.gap_count == 3

    def test_non_prod_dirs_excluded_from_production(self, tmp_path):
        """corpus/, examples/, benchmarks/ are treated as non-production dirs."""
        for non_prod in ("corpus", "examples", "benchmarks"):
            d = tmp_path / non_prod
            d.mkdir()
            (d / "sample.py").write_text("def sample_func():\n    pass\n")
        # Single production function in pkg/
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "real.py").write_text("def real_func():\n    pass\n")

        result = analyze_coverage_gaps(str(tmp_path), max_files=1000)
        # Only real_func is a production symbol; sample_func (×3) must not appear
        assert result.total_production_symbols == 1


class TestFilePathScoping:
    """Issue #693: file_path must scope the analysis, not be a silent no-op."""

    def _two_file_project(self, tmp_path):
        """Two production files with distinct symbol counts, no matching tests."""
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        # alpha.py: 3 functions
        (pkg / "alpha.py").write_text(
            "def a_one():\n    pass\n\ndef a_two():\n    pass\n\n"
            "def a_three():\n    pass\n"
        )
        # beta.py: 1 function
        (pkg / "beta.py").write_text("def b_one():\n    pass\n")
        return tmp_path

    def test_target_file_scopes_analyzer_totals(self, tmp_path):
        """analyze_coverage_gaps(target_file=...) counts only that file's symbols."""
        project = self._two_file_project(tmp_path)
        full = analyze_coverage_gaps(str(project), max_files=1000)
        scoped = analyze_coverage_gaps(
            str(project), max_files=1000, target_file="alpha.py"
        )
        # 3 (alpha) + 1 (beta) project-wide; alpha.py alone has exactly 3.
        assert full.total_production_symbols == 4
        assert scoped.total_production_symbols == 3
        assert scoped.summary["production_files"] == 1
        assert {g.symbol.file_path for g in scoped.gaps} == {
            str(project / "pkg" / "alpha.py")
        }

    def test_target_file_default_none_is_project_wide(self, tmp_path):
        """Omitting target_file keeps the existing project-wide behavior."""
        project = self._two_file_project(tmp_path)
        assert (
            analyze_coverage_gaps(str(project), max_files=1000).total_production_symbols
            == 4
        )

    @pytest.mark.asyncio
    async def test_file_path_honored_in_gaps_mode(self, tool, tmp_path):
        """#693 core: file_path in the default (gaps) mode scopes the result —
        it used to be echoed but silently ignored, so the body was identical
        regardless of the path."""
        project = self._two_file_project(tmp_path)
        tool.set_project_path(str(project))
        whole = await tool.execute({"mode": "gaps", "output_format": "json"})
        scoped = await tool.execute(
            {"mode": "gaps", "file_path": "alpha.py", "output_format": "json"}
        )
        assert whole["total_production_symbols"] == 4
        assert scoped["total_production_symbols"] == 3
        # The two responses must NOT be identical (the #693 trap).
        assert scoped["gap_count"] != whole["gap_count"]
        assert all("alpha.py" in g["file"] for g in scoped["gaps"])

    def test_target_file_found_beyond_max_files_walk_order(self, tmp_path):
        """Codex #713 P2: a scoped target later than max_files in walk order must
        still be found. Filtering after the cap returned 0 symbols; pushing the
        filter into the walk fixes it."""
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        # 20 production files that sort BEFORE the target alphabetically.
        for i in range(20):
            (pkg / f"a_mod{i:02d}.py").write_text(f"def fn{i}():\n    pass\n")
        # The target sorts last and has 2 symbols.
        (pkg / "zzz_target.py").write_text(
            "def t_one():\n    pass\n\ndef t_two():\n    pass\n"
        )
        # max_files=5 would exhaust the production budget on a_mod00..04 before
        # ever reaching zzz_target.py — the old post-cap filter returned 0.
        scoped = analyze_coverage_gaps(
            str(tmp_path), max_files=5, target_file="zzz_target.py"
        )
        assert scoped.total_production_symbols == 2
        assert scoped.summary["production_files"] == 1


class TestJavaVerificationCommand1999:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("markers", "command"),
        [
            (("pom.xml",), "mvn test"),
            (("pom.xml", "mvnw"), "./mvnw test"),
            (("mvnw",), "./mvnw test"),
            (("build.gradle",), "gradle test"),
            (("build.gradle", "gradlew"), "./gradlew test"),
            (("gradlew",), "./gradlew test"),
        ],
    )
    async def test_java_build_file_selects_wrapper_command(
        self, tool, tmp_path, markers, command
    ):
        # #1999：有包装脚本才用包装脚本；只有构建文件时用 mvn/gradle。
        for marker in markers:
            (tmp_path / marker).write_text("<project/>\n", encoding="utf-8")
        (tmp_path / "App.java").write_text(
            "public class App { public void run() {} }\n",
            encoding="utf-8",
        )
        tool.set_project_path(str(tmp_path))
        result = await tool.execute({"mode": "gaps", "output_format": "json"})
        assert result["verification_command"] == command
        assert result["agent_summary"]["verification_command"] == command
        assert result["agent_summary"]["next_step"] == (
            f"Write tests for the highest-priority gaps, then run {command}."
        )

    @pytest.mark.asyncio
    async def test_python_project_keeps_pytest(self, tool, project_with_code):
        # #1999：没有 Maven/Gradle 构建文件的 Python 项目仍使用 pytest。
        tool.set_project_path(str(project_with_code))
        result = await tool.execute({"mode": "gaps", "output_format": "json"})
        assert result["verification_command"] == "uv run pytest -q"
        assert result["agent_summary"]["next_step"] == (
            "Write tests for the highest-priority gaps, then run uv run pytest -q."
        )

    @pytest.mark.asyncio
    async def test_summary_marks_capped_coverage_sampled(self, tool, tmp_path):
        # #1999：summary 模式在生产文件被上限截断时标出 sampled。
        (tmp_path / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
        (tmp_path / "b.py").write_text("def beta():\n    return 2\n", encoding="utf-8")
        tool.set_project_path(str(tmp_path))
        result = await tool.execute({"mode": "summary", "max_files": 1})
        assert result["sampled"] is True
        assert result["coverage_pct"] == 0.0
