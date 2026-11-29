#!/usr/bin/env python3

from pathlib import Path

import pytest

from tree_sitter_analyzer.test_gap_analyzer import (
    CoverageGapResult,
    ProductionSymbol,
    _collect_files,
    _extract_test_targets,
    _is_test_file,
    _make_reason,
    _make_suggestion,
    _priority_score,
    _risk_band,
    analyze_coverage_gaps,
)


def _make_prod(name, kind="function", **kw):
    return ProductionSymbol(
        name=name,
        kind=kind,
        file_path=kw.get("file_path", "src/mod.py"),
        language=kw.get("language", "python"),
        line=kw.get("line", 1),
        end_line=kw.get("end_line", 1),
        class_name=kw.get("class_name"),
        complexity=kw.get("complexity", 0),
        risk=kw.get("risk", "low"),
    )


class TestIsTestFile:
    def test_test_prefix(self):
        assert _is_test_file("test_foo.py")

    def test_test_suffix(self):
        assert _is_test_file("foo_test.py")

    def test_spec_suffix(self):
        assert _is_test_file("foo.spec.ts")

    def test_test_dir(self):
        assert _is_test_file("tests/test_mod.py")

    def test_production_file(self):
        assert not _is_test_file("mod.py")

    def test_src_file(self):
        assert not _is_test_file("src/calculator.py")


class TestExtractTestTargets:
    def test_test_prefix(self):
        targets = _extract_test_targets("test_analyze_file")
        assert "analyze_file" in targets
        assert "analyze_file" in targets

    def test_should_prefix(self):
        targets = _extract_test_targets("should_return_ok")
        assert "return_ok" in targets

    def test_no_prefix(self):
        targets = _extract_test_targets("analyze_file")
        assert isinstance(targets, list)

    def test_with_keyword(self):
        targets = _extract_test_targets("test_parse_raises_error")
        assert len(targets) == 2


class TestRiskBand:
    def test_low(self):
        assert _risk_band(1) == "low"
        assert _risk_band(5) == "low"

    def test_medium(self):
        assert _risk_band(6) == "medium"
        assert _risk_band(10) == "medium"

    def test_high(self):
        assert _risk_band(11) == "high"
        assert _risk_band(20) == "high"

    def test_critical(self):
        assert _risk_band(21) == "critical"


class TestPriorityScore:
    def test_simple_function(self):
        sym = _make_prod("foo")
        score = _priority_score(sym)
        assert score == 0

    def test_class_bonus(self):
        cls = _make_prod("MyClass", kind="class")
        fn = _make_prod("my_func")
        assert _priority_score(cls) > _priority_score(fn)

    def test_risk_bonus(self):
        crit = _make_prod("f", risk="critical")
        low = _make_prod("f", risk="low")
        assert _priority_score(crit) > _priority_score(low)


class TestMakeSuggestion:
    def test_function(self):
        sym = _make_prod("parse_csv")
        s = _make_suggestion(sym)
        assert "test_parse_csv" in s

    def test_class(self):
        sym = _make_prod("Parser", kind="class")
        s = _make_suggestion(sym)
        assert "TestParser" in s

    def test_method(self):
        sym = _make_prod("run", class_name="Engine")
        s = _make_suggestion(sym)
        assert "TestEngine" in s
        assert "test_run" in s


class TestMakeReason:
    def test_function(self):
        sym = _make_prod("parse_csv")
        r = _make_reason(sym)
        assert "parse_csv" in r
        assert "no matching test" in r

    def test_class(self):
        sym = _make_prod("Parser", kind="class")
        r = _make_reason(sym)
        assert "class" in r.lower()
        assert "Parser" in r

    def test_high_complexity(self):
        sym = _make_prod("complex_fn", complexity=15, risk="high")
        r = _make_reason(sym)
        assert "complexity=15" in r


class TestAnalyzeCoverageGaps:
    @pytest.mark.parametrize("parent", ["workspace", "pytest", "test", "tests"])
    @pytest.mark.parametrize("root_form", ["absolute", "relative", "dot"])
    def test_collection_ignores_project_ancestors(
        self, tmp_path, monkeypatch, parent, root_form
    ):
        # #1400：项目外的 pytest/test/tests 目录不能改变生产分类或文件预算。
        project = tmp_path / parent / "project"
        expected = {
            "src/service.py": False,
            "src/test/helper.py": True,
            "test/helper.py": True,
            "tests/helper.py": True,
            "test_support/service.py": False,
        }
        for relative in expected:
            path = project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("def work():\n    pass\n", encoding="utf-8")
        root = str(project)
        if root_form == "relative":
            monkeypatch.chdir(project.parent)
            root = "project"
        elif root_form == "dot":
            monkeypatch.chdir(project)
            root = "."

        files = _collect_files(root, max_files=2)

        assert {
            Path(path).resolve().relative_to(project.resolve()).as_posix(): is_test
            for path, language, is_test in files
        } == expected

    @pytest.mark.parametrize("parent", ["workspace", "pytest"])
    @pytest.mark.parametrize("target_file", [None, "service.py"])
    def test_gap_results_ignore_project_ancestors(self, tmp_path, parent, target_file):
        # #1400：真实解析必须保留未覆盖符号、命名覆盖及目标文件作用域。
        project = tmp_path / parent / "project"
        src = project / "src"
        src.mkdir(parents=True)
        (src / "service.py").write_text(
            "def alpha():\n    return 1\n\ndef beta():\n    return 2\n",
            encoding="utf-8",
        )
        (src / "other.py").write_text("def gamma():\n    return 3\n", encoding="utf-8")
        tests = project / "tests"
        tests.mkdir()
        (tests / "test_service.py").write_text(
            "def test_alpha():\n    assert alpha() == 1\n", encoding="utf-8"
        )

        result = analyze_coverage_gaps(
            str(project), target_file=target_file, include_covered=True
        )

        assert result.total_production_symbols == (2 if target_file else 3)
        assert result.total_test_symbols == 1
        assert result.covered_count == 1
        assert result.gap_count == (1 if target_file else 2)
        assert result.coverage_pct == (50.0 if target_file else 33.3)
        assert {gap.symbol.name for gap in result.gaps} == (
            {"beta"} if target_file else {"beta", "gamma"}
        )
        assert [symbol.name for symbol in result.covered] == ["alpha"]
        assert result.summary["production_files"] == (1 if target_file else 2)
        assert result.summary["test_files"] == 1

    @pytest.fixture
    def project_with_gaps(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "calculator.py").write_text(
            "def add(a, b):\n    return a + b\n\n"
            "def subtract(a, b):\n    return a - b\n\n"
            "class Calculator:\n"
            "    def multiply(self, a, b):\n"
            "        return a * b\n"
        )
        tests = tmp_path / "tests"
        tests.mkdir()
        (tests / "test_calculator.py").write_text(
            "def test_add():\n    assert add(1, 2) == 3\n"
        )
        return tmp_path

    def test_finds_uncovered_symbols(self, project_with_gaps):
        result = analyze_coverage_gaps(str(project_with_gaps))
        assert isinstance(result, CoverageGapResult)
        assert result.total_production_symbols == 4
        assert result.gap_count == 3
        assert 0 <= result.coverage_pct <= 100

    def test_coverage_percentage(self, project_with_gaps):
        result = analyze_coverage_gaps(str(project_with_gaps))
        assert result.coverage_pct < 100

    def test_gaps_have_priority(self, project_with_gaps):
        result = analyze_coverage_gaps(str(project_with_gaps))
        for gap in result.gaps:
            assert gap.priority in ("low", "medium", "high", "critical")
            assert isinstance(gap.symbol, ProductionSymbol)
            assert isinstance(gap.reason, str)
            assert isinstance(gap.suggestion, str)

    def test_language_filter(self, project_with_gaps):
        result = analyze_coverage_gaps(str(project_with_gaps), language_filter="python")
        assert result.total_production_symbols == 4

    def test_max_gaps(self, project_with_gaps):
        result = analyze_coverage_gaps(str(project_with_gaps), max_gaps=1)
        assert len(result.gaps) <= 1

    def test_include_covered(self, project_with_gaps):
        result = analyze_coverage_gaps(str(project_with_gaps), include_covered=True)
        assert isinstance(result.covered, list)

    def test_empty_project(self, tmp_path):
        result = analyze_coverage_gaps(str(tmp_path))
        assert result.total_production_symbols == 0
        assert result.gap_count == 0
        assert result.coverage_pct == 0.0

    def test_summary_has_by_language(self, project_with_gaps):
        result = analyze_coverage_gaps(str(project_with_gaps))
        assert "by_language" in result.summary
        assert isinstance(result.summary["by_language"], dict)

    def test_summary_has_worst_files(self, project_with_gaps):
        result = analyze_coverage_gaps(str(project_with_gaps))
        assert "worst_files" in result.summary


def _write_java_petclinic(root: Path) -> None:
    """#1999：返回类型方法名 + XTests 调用仓库方法的最小夹具。"""
    main = root / "src" / "main" / "java" / "org" / "petclinic" / "model"
    tests = root / "src" / "test" / "java" / "org" / "petclinic" / "owner"
    main.mkdir(parents=True)
    tests.mkdir(parents=True)
    (main / "Person.java").write_text(
        "package org.petclinic.model;\n"
        "import java.time.LocalDate;\n"
        "public class Person {\n"
        "    public void setFirstName(String firstName) {}\n"
        '    public String toString() { return ""; }\n'
        "    public LocalDate getBirthDate() { return null; }\n"
        "}\n",
        encoding="utf-8",
    )
    (main / "OwnerRepository.java").write_text(
        "package org.petclinic.model;\n"
        "import java.util.List;\n"
        "public interface OwnerRepository {\n"
        "    List<String> findByLastNameStartingWith(String prefix);\n"
        "    String findById(int id);\n"
        "}\n",
        encoding="utf-8",
    )
    (main / "BaseEntity.java").write_text(
        "package org.petclinic.model;\n"
        "public class BaseEntity {\n"
        "    public boolean isNew() { return true; }\n"
        "}\n",
        encoding="utf-8",
    )
    (tests / "ValidatorTests.java").write_text(
        "package org.petclinic.owner;\n"
        "import org.junit.jupiter.api.Test;\n"
        "public class ValidatorTests {\n"
        "    @Test\n"
        "    void shouldNotValidateWhenFirstNameEmpty() {\n"
        "        Person person = new Person();\n"
        '        person.setFirstName("");\n'
        "        person.toString();\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    (tests / "OwnerControllerTests.java").write_text(
        "package org.petclinic.owner;\n"
        "import org.junit.jupiter.api.Test;\n"
        "public class OwnerControllerTests {\n"
        "    private OwnerRepository owners;\n"
        "    @Test\n"
        "    void processFindFormByLastName() {\n"
        '        owners.findByLastNameStartingWith("a");\n'
        "        owners.findById(1);\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )


def _java_result(root: Path) -> CoverageGapResult:
    _write_java_petclinic(root)
    return analyze_coverage_gaps(str(root), include_covered=True)


class TestJavaMethodNames1999:
    def test_person_methods_use_method_names_not_return_types(self, tmp_path: Path):
        # #1999：public String toString() / LocalDate getBirthDate() 不能报成返回类型。
        result = _java_result(tmp_path)
        names = sorted(
            symbol.name
            for symbol in [*result.covered, *(gap.symbol for gap in result.gaps)]
            if symbol.class_name == "Person" and symbol.kind == "method"
        )
        assert names == ["getBirthDate", "setFirstName", "toString"]

    def test_setter_called_from_test_is_covered(self, tmp_path: Path):
        # #1999：ValidatorTests 的 @Test 调用 setFirstName，调用图有边时不是缺口。
        result = _java_result(tmp_path)
        assert [
            gap.symbol.name for gap in result.gaps if gap.symbol.name == "setFirstName"
        ] == []
        assert [
            symbol.name for symbol in result.covered if symbol.name == "setFirstName"
        ] == ["setFirstName"]

    def test_repository_methods_called_from_tests_are_covered(self, tmp_path: Path):
        # #1999：OwnerControllerTests 调用的仓库方法不是缺口。
        result = _java_result(tmp_path)
        assert [
            gap.symbol.name
            for gap in result.gaps
            if gap.symbol.class_name == "OwnerRepository"
            and gap.symbol.kind == "method"
        ] == []
        assert sorted(
            symbol.name
            for symbol in result.covered
            if symbol.class_name == "OwnerRepository"
        ) == ["findById", "findByLastNameStartingWith"]

    def test_uncalled_method_stays_a_gap(self, tmp_path: Path):
        # #1999：没有测试调用的 isNew 仍是缺口。
        result = _java_result(tmp_path)
        assert [
            gap.symbol.name
            for gap in result.gaps
            if gap.symbol.class_name == "BaseEntity" and gap.symbol.kind == "method"
        ] == ["isNew"]

    def test_uncalled_localdate_method_is_named_getBirthDate(self, tmp_path: Path):
        # #1999：未被调用的 getBirthDate 以方法名留下，而不是 LocalDate。
        result = _java_result(tmp_path)
        assert [
            gap.symbol.name
            for gap in result.gaps
            if gap.symbol.class_name == "Person" and gap.symbol.kind == "method"
        ] == ["getBirthDate"]

    def test_unused_test_helper_does_not_cover_production(self, tmp_path: Path):
        # Codex #2046 P2：测试目录里没人调用的辅助方法不能把生产方法算成已覆盖。
        main = tmp_path / "src" / "main" / "java" / "org" / "petclinic"
        tests = tmp_path / "src" / "test" / "java" / "org" / "petclinic"
        main.mkdir(parents=True)
        tests.mkdir(parents=True)
        (main / "Person.java").write_text(
            "package org.petclinic;\n"
            "public class Person {\n"
            "    public void setFirstName(String name) {}\n"
            "    public void setNick(String nick) {}\n"
            "}\n",
            encoding="utf-8",
        )
        (tests / "ValidatorTests.java").write_text(
            "package org.petclinic;\n"
            "import org.junit.jupiter.api.Test;\n"
            "public class ValidatorTests {\n"
            "    @Test\n"
            "    void checksName() {\n"
            "        Person person = new Person();\n"
            '        person.setFirstName("");\n'
            "    }\n"
            "    void unusedHelper() {\n"
            "        Person person = new Person();\n"
            '        person.setNick("x");\n'
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        result = analyze_coverage_gaps(str(tmp_path), include_covered=True)
        assert [
            gap.symbol.name for gap in result.gaps if gap.symbol.name == "setNick"
        ] == ["setNick"]
        assert [
            symbol.name for symbol in result.covered if symbol.name == "setFirstName"
        ] == ["setFirstName"]

    def test_helper_reached_from_test_entry_covers_production(self, tmp_path: Path):
        # Codex #2046 P2：测试入口调用的辅助方法仍然算覆盖。
        main = tmp_path / "src" / "main" / "java" / "org" / "petclinic"
        tests = tmp_path / "src" / "test" / "java" / "org" / "petclinic"
        main.mkdir(parents=True)
        tests.mkdir(parents=True)
        (main / "Person.java").write_text(
            "package org.petclinic;\n"
            "public class Person {\n"
            "    public void setNick(String nick) {}\n"
            "}\n",
            encoding="utf-8",
        )
        (tests / "ValidatorTests.java").write_text(
            "package org.petclinic;\n"
            "import org.junit.jupiter.api.Test;\n"
            "public class ValidatorTests {\n"
            "    @Test\n"
            "    void savesNick() { prepare(); }\n"
            "    void prepare() {\n"
            "        Person person = new Person();\n"
            '        person.setNick("x");\n'
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        result = analyze_coverage_gaps(str(tmp_path), include_covered=True)
        assert [
            gap.symbol.name for gap in result.gaps if gap.symbol.name == "setNick"
        ] == []
        assert [
            symbol.name for symbol in result.covered if symbol.name == "setNick"
        ] == ["setNick"]


class TestJavaCallGraphScope1999:
    def test_scoped_scan_builds_graph_from_collected_java_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # Codex #2046 P2：带范围的 Java 缺口不能为了调用图重扫整库。
        main = tmp_path / "src" / "main" / "java" / "org" / "petclinic"
        tests = tmp_path / "src" / "test" / "java" / "org" / "petclinic"
        main.mkdir(parents=True)
        tests.mkdir(parents=True)
        (main / "Person.java").write_text(
            "package org.petclinic;\n"
            "public class Person {\n"
            "    public void setNick(String nick) {}\n"
            "}\n",
            encoding="utf-8",
        )
        (main / "Other.java").write_text(
            "package org.petclinic;\npublic class Other { public void extra() {} }\n",
            encoding="utf-8",
        )
        (tests / "ValidatorTests.java").write_text(
            "package org.petclinic;\n"
            "import org.junit.jupiter.api.Test;\n"
            "public class ValidatorTests {\n"
            "    @Test\n"
            "    void unused() {}\n"
            "}\n",
            encoding="utf-8",
        )
        (tmp_path / "note.py").write_text(
            "def extra():\n    return 1\n", encoding="utf-8"
        )
        (tmp_path / "main.go").write_text(
            "package main\nfunc main() {}\n", encoding="utf-8"
        )
        captured: list[list[str] | None] = []
        import tree_sitter_analyzer.call_graph as call_graph_module
        import tree_sitter_analyzer.test_gap_analyzer as gap_module

        original = call_graph_module.CallGraph.build

        def spy(self, *, source_files=None):
            captured.append(None if source_files is None else list(source_files))
            return original(self, source_files=source_files)

        monkeypatch.setattr(gap_module.CallGraph, "build", spy)
        analyze_coverage_gaps(
            str(tmp_path),
            include_covered=True,
            max_files=1,
            target_file="Person.java",
        )
        scoped = [files for files in captured if files is not None]
        assert len(scoped) == 1
        assert sorted(Path(path).name for path in scoped[0]) == [
            "Person.java",
            "ValidatorTests.java",
        ]


class TestJavaClassSuggestion1999:
    def test_class_suggestion_uses_tests_suffix(self, tmp_path: Path):
        # #1999：项目测试类是 XTests 时，建议沿用该后缀。
        result = _java_result(tmp_path)
        suggestion = next(
            gap.suggestion
            for gap in result.gaps
            if gap.symbol.kind == "class" and gap.symbol.name == "Person"
        )
        assert suggestion == "Add test class PersonTests covering its public methods"

    def test_method_suggestion_uses_tests_suffix(self, tmp_path: Path):
        # #1999：Java 方法建议同样使用已观察到的 XTests，而不是 TestX。
        result = _java_result(tmp_path)
        suggestion = next(
            gap.suggestion for gap in result.gaps if gap.symbol.name == "isNew"
        )
        assert suggestion == "Add a test for isNew in BaseEntityTests"

    def test_unknown_java_suffix_omits_test_prefix(self, tmp_path: Path):
        # #1999：看不出测试类后缀时，不为 Java 建议 TestX。
        src = tmp_path / "src" / "main" / "java" / "org" / "petclinic" / "model"
        src.mkdir(parents=True)
        (src / "Widget.java").write_text(
            "package org.petclinic.model;\npublic class Widget {}\n",
            encoding="utf-8",
        )
        result = analyze_coverage_gaps(str(tmp_path))
        suggestion = next(
            gap.suggestion
            for gap in result.gaps
            if gap.symbol.kind == "class" and gap.symbol.name == "Widget"
        )
        assert suggestion == "Add a test class covering its public methods"

    def test_test_prefix_is_suggested_when_project_uses_it(self, tmp_path: Path):
        # #1999：项目本身使用 TestX 时，建议保持这个前缀。
        src = tmp_path / "src" / "main" / "java" / "org" / "petclinic" / "model"
        tests = tmp_path / "src" / "test" / "java" / "org" / "petclinic" / "model"
        src.mkdir(parents=True)
        tests.mkdir(parents=True)
        (src / "Widget.java").write_text(
            "package org.petclinic.model;\npublic class Widget {}\n",
            encoding="utf-8",
        )
        (tests / "TestOther.java").write_text(
            "package org.petclinic.model;\npublic class TestOther {}\n",
            encoding="utf-8",
        )
        result = analyze_coverage_gaps(str(tmp_path))
        suggestion = next(
            gap.suggestion
            for gap in result.gaps
            if gap.symbol.kind == "class" and gap.symbol.name == "Widget"
        )
        assert suggestion == "Add test class TestWidget covering its public methods"


class TestSampledCoverage1999:
    def test_capped_production_files_are_sampled(self, tmp_path: Path):
        # #1999：生产文件触达上限时，coverage_pct 必须标明是样本。
        (tmp_path / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
        (tmp_path / "b.py").write_text("def beta():\n    return 2\n", encoding="utf-8")
        result = analyze_coverage_gaps(str(tmp_path), max_files=1)
        assert result.summary["production_files"] == 1
        assert result.summary["sampled"] is True

    def test_complete_production_scan_is_not_sampled(self, tmp_path: Path):
        # #1999：生产文件没有被上限截断时，覆盖率不是样本。
        (tmp_path / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
        result = analyze_coverage_gaps(str(tmp_path), max_files=1000)
        assert result.summary["production_files"] == 1
        assert result.summary["sampled"] is False
