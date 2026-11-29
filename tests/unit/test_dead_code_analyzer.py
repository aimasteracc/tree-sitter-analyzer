"""Tests for dead_code_analyzer — transitive dead code, unused imports, unreferenced variables."""

from __future__ import annotations

import pytest

from tree_sitter_analyzer.call_graph import CallGraph
from tree_sitter_analyzer.dead_code_analyzer import (
    DeadCodeResult,
    _is_known_entry,
    _is_test_file,
    analyze_dead_code,
    find_transitive_dead_code,
    find_unreferenced_variables,
    find_unused_imports,
)

# ---------------------------------------------------------------------------
# _is_test_file
# ---------------------------------------------------------------------------


class TestIsTestFile:
    def test_prefixed_test_file(self) -> None:
        assert _is_test_file("test_foo.py") is True

    def test_suffixed_test_file(self) -> None:
        assert _is_test_file("foo_test.py") is True

    def test_spec_file(self) -> None:
        assert _is_test_file("bar.spec.ts") is True

    def test_test_directory(self) -> None:
        assert _is_test_file("tests/test_main.py") is True

    def test_regular_file(self) -> None:
        assert _is_test_file("src/main.py") is False

    def test_nested_test_dir(self) -> None:
        assert _is_test_file("project/tests/helper.py") is True


# ---------------------------------------------------------------------------
# _is_known_entry
# ---------------------------------------------------------------------------


class TestIsKnownEntry:
    def test_python_main(self) -> None:
        assert _is_known_entry("main", "python") is True

    def test_python_setup(self) -> None:
        assert _is_known_entry("setup", "python") is True

    def test_java_init(self) -> None:
        assert _is_known_entry("init", "java") is True

    def test_javascript_handler(self) -> None:
        assert _is_known_entry("handler", "javascript") is True

    def test_go_testmain(self) -> None:
        assert _is_known_entry("TestMain", "go") is True

    def test_unknown_language(self) -> None:
        # ruby has no entry pattern (see _KNOWN_ENTRY_PATTERNS comment):
        # unlike rust/csharp/kotlin/swift, it has no single canonical
        # entry-function convention (Codex #1157 follow-up).
        assert _is_known_entry("main", "ruby") is False

    def test_non_entry_name(self) -> None:
        assert _is_known_entry("helper_func", "python") is False

    def test_rust_main(self) -> None:
        assert _is_known_entry("main", "rust") is True

    def test_csharp_main(self) -> None:
        assert _is_known_entry("Main", "csharp") is True

    def test_kotlin_main(self) -> None:
        assert _is_known_entry("main", "kotlin") is True

    def test_swift_main(self) -> None:
        assert _is_known_entry("main", "swift") is True


# ---------------------------------------------------------------------------
# find_transitive_dead_code
# ---------------------------------------------------------------------------


class TestFindTransitiveDeadCode:
    """Test transitive dead-code detection via a mock CallGraph."""

    @pytest.fixture()
    def simple_graph(self, tmp_path):
        """Create a project with two files: one calling the other."""
        source = tmp_path / "main.py"
        source.write_text(
            "def caller():\n"
            "    return callee()\n\n"
            "def callee():\n"
            "    return 1\n\n"
            "def main():\n"
            "    return live_helper()\n\n"
            "def live_helper():\n"
            "    return 2\n"
        )
        return CallGraph(str(tmp_path))

    def test_finds_root_dead_function(self, simple_graph) -> None:
        """Functions never called from outside should be flagged dead."""
        dead = find_transitive_dead_code(simple_graph)
        by_name = {item.function.name: item for item in dead}

        assert by_name["caller"].reason == "no_callers_has_dead_callees"
        assert "main" not in by_name

    def test_propagates_to_callees(self, simple_graph) -> None:
        """Functions only called from dead functions should also be dead."""
        dead = find_transitive_dead_code(simple_graph)
        by_name = {item.function.name: item for item in dead}

        assert by_name["callee"].reason == "unreachable_from_entry"
        assert by_name["caller"].dead_callees == ["callee"]
        assert "live_helper" not in by_name

    def test_excludes_test_files_when_flag_set(self, tmp_path) -> None:
        """When include_test_files=False, test-file functions are excluded."""
        test_file = tmp_path / "test_helper.py"
        test_file.write_text("def helper():\n    return 1\n")

        dead = find_transitive_dead_code(CallGraph(str(tmp_path)))

        assert dead == []

    def test_entry_points_are_not_dead(self, tmp_path) -> None:
        """Known entry-point names should not be flagged."""
        source = tmp_path / "app.py"
        source.write_text("def main():\n    return 1\n")

        dead = find_transitive_dead_code(CallGraph(str(tmp_path)))

        assert dead == []

    def test_live_same_name_callee_not_listed_as_dead(self) -> None:
        # #1619：死函数 inner@5 与活函数 inner@9 同名且无 receiver；按 qualified_name
        # 判断时，orphan 调用的活 inner@9 被误列为死被调方。
        from unittest.mock import MagicMock

        from tree_sitter_analyzer.call_graph import FunctionRef

        main = FunctionRef("m.py", "main", 1, "python")
        inner_dead = FunctionRef("m.py", "inner", 5, "python")
        inner_live = FunctionRef("m.py", "inner", 9, "python")
        orphan = FunctionRef("m.py", "orphan", 13, "python")
        callees_map = {main: [inner_live], orphan: [inner_live]}
        graph = MagicMock()
        graph.function_refs.return_value = [main, inner_dead, inner_live, orphan]
        graph.reachable_callee_refs_of.side_effect = lambda f: callees_map.get(f, [])
        graph.callee_refs_of.side_effect = lambda f: callees_map.get(f, [])
        graph.caller_refs_of.return_value = []

        dead = find_transitive_dead_code(graph)

        assert {item.function.start_line: item.dead_callees for item in dead} == {
            5: [],
            13: [],
        }


# ---------------------------------------------------------------------------
# find_unused_imports
# ---------------------------------------------------------------------------


class TestFindUnusedImports:
    def test_detects_unused_import(self, tmp_path) -> None:
        """A file importing `os` but never referencing it should report unused."""
        helper = tmp_path / "helper.py"
        helper.write_text("def unused():\n    return 1\n")
        py = tmp_path / "a.py"
        py.write_text("from helper import unused\n\ndef foo():\n    pass\n")

        unused = find_unused_imports(str(tmp_path))

        assert [(item.file, item.line, item.unused_names) for item in unused] == [
            ("a.py", 1, ["unused"])
        ]

    def test_used_import_not_flagged(self, tmp_path) -> None:
        """An import that IS referenced in code should not be flagged."""
        helper = tmp_path / "helper.py"
        helper.write_text("def used():\n    return 1\n")
        py = tmp_path / "b.py"
        py.write_text("from helper import used\n\ndef foo():\n    return used()\n")

        assert find_unused_imports(str(tmp_path)) == []

    def test_multiple_unused_names(self, tmp_path) -> None:
        """`from x import a, b, c` where only a is used should flag b, c."""
        helper = tmp_path / "helper.py"
        helper.write_text(
            "def used():\n    return 1\n"
            "def unused_a():\n    return 2\n"
            "def unused_b():\n    return 3\n"
        )
        py = tmp_path / "c.py"
        py.write_text(
            "from helper import used, unused_a, unused_b\n\n"
            "def f():\n"
            "    return used()\n"
        )

        unused = find_unused_imports(str(tmp_path))

        assert [(item.file, item.unused_names) for item in unused] == [
            ("c.py", ["unused_a", "unused_b"])
        ]

    def test_java_annotation_import_uses_simple_name(self, tmp_path) -> None:
        # #1997: @Entity 用到了简单名，真正没用的是 java.util.Map。
        src = tmp_path / "src"
        src.mkdir()
        (src / "Owner.java").write_text(
            "package p;\n"
            "\n"
            "import jakarta.persistence.Entity;\n"
            "import java.util.List;\n"
            "import java.util.Map;\n"
            "\n"
            "@Entity\n"
            "public class Owner {\n"
            "    private List<String> pets;\n"
            "    private String name;\n"
            "\n"
            "    public String getName() { return name; }\n"
            "}\n",
            encoding="utf-8",
        )

        unused = find_unused_imports(str(tmp_path))

        assert [
            (item.file, item.line, item.import_text, item.unused_names)
            for item in unused
        ] == [("src/Owner.java", 5, "java.util.Map", ["Map"])]

    def test_unreadable_file_returns_empty(self, tmp_path) -> None:
        """A binary or unreadable file should produce an empty list, not crash."""
        binary = tmp_path / "binary.py"
        binary.write_bytes(b"\x00\xff\x00")

        assert find_unused_imports(str(tmp_path)) == []


def _java_unused(tmp_path, source: str):
    """返回单个 Java 文件的未使用导入（文件、行、导入文本、未使用名）。"""
    (tmp_path / "Owner.java").write_text(source)
    return [
        (item.file, item.line, item.import_text, item.unused_names)
        for item in find_unused_imports(str(tmp_path))
    ]


class TestJavaUnusedImports:
    """#1997：Java 导入按简单名绑定，注解算使用。"""

    def test_annotation_use_counts_as_import_use(self, tmp_path) -> None:
        # #1997：@Entity 使用了 jakarta.persistence.Entity，不能报 jakarta。
        source = (
            "package p;\n"
            "import jakarta.persistence.Entity;\n"
            "@Entity\n"
            "public class Owner {}\n"
        )
        assert _java_unused(tmp_path, source) == []

    def test_annotation_with_arguments_counts_as_use(self, tmp_path) -> None:
        # #1997：带参数的 @Valid 同样算使用。
        source = (
            "package p;\n"
            "import jakarta.validation.Valid;\n"
            '@Valid("x")\n'
            "public class Owner {}\n"
        )
        assert _java_unused(tmp_path, source) == []

    def test_qualified_annotation_does_not_cover_sibling_import(
        self, tmp_path
    ) -> None:
        # #1997：@jakarta.persistence.Table 不是对 Entity 这个简单名的使用。
        source = (
            "package p;\n"
            "import jakarta.persistence.Entity;\n"
            '@jakarta.persistence.Table(name = "t")\n'
            "public class Owner {}\n"
        )
        assert _java_unused(tmp_path, source) == [
            ("Owner.java", 2, "jakarta.persistence.Entity", ["Entity"])
        ]

    def test_unused_stdlib_import_reports_simple_name(self, tmp_path) -> None:
        # #1997：未使用的 java.util.Map 绑定简单名 Map，不是首段 java。
        source = "package p;\nimport java.util.Map;\npublic class Owner {}\n"
        assert _java_unused(tmp_path, source) == [
            ("Owner.java", 2, "java.util.Map", ["Map"])
        ]

    def test_used_stdlib_type_not_flagged(self, tmp_path) -> None:
        # #1997：List<String> 使用了 java.util.List。
        source = (
            "package p;\n"
            "import java.util.List;\n"
            "public class Owner { private List<String> pets; }\n"
        )
        assert _java_unused(tmp_path, source) == []

    def test_sample_reports_only_unused_map(self, tmp_path) -> None:
        # #1997：注解和已用类型都不算未使用，只留下 Map。
        source = (
            "package p;\n"
            "\n"
            "import jakarta.persistence.Entity;\n"
            "import java.util.List;\n"
            "import java.util.Map;\n"
            "\n"
            "@Entity\n"
            "public class Owner {\n"
            "    private List<String> pets;\n"
            "    private String name;\n"
            "    public String getName() { return name; }\n"
            "}\n"
        )
        assert _java_unused(tmp_path, source) == [
            ("Owner.java", 5, "java.util.Map", ["Map"])
        ]

    def test_used_static_import_not_flagged(self, tmp_path) -> None:
        # #1997：静态导入绑定成员简单名，调用处算使用。
        source = (
            "package p;\n"
            "import static org.junit.Assert.assertEquals;\n"
            "public class Owner { void t() { assertEquals(1, 1); } }\n"
        )
        assert _java_unused(tmp_path, source) == []

    def test_unused_static_import_reports_member_name(self, tmp_path) -> None:
        # #1997：未使用的静态导入报告成员简单名。
        source = (
            "package p;\n"
            "import static org.junit.Assert.assertEquals;\n"
            "public class Owner {}\n"
        )
        assert _java_unused(tmp_path, source) == [
            ("Owner.java", 2, "org.junit.Assert.assertEquals", ["assertEquals"])
        ]

    def test_stdlib_wildcard_import_not_reported(self, tmp_path) -> None:
        # #1997：import java.util.* 维持既有策略，不另报未使用。
        source = (
            "package p;\n"
            "import java.util.*;\n"
            "public class Owner { private String name; }\n"
        )
        assert _java_unused(tmp_path, source) == []

    def test_third_party_wildcard_keeps_first_segment(self, tmp_path) -> None:
        # #1997：非标准库星号导入仍按抽取器首段绑定，不改策略。
        source = "package p;\nimport com.example.*;\npublic class Owner {}\n"
        assert _java_unused(tmp_path, source) == [
            ("Owner.java", 2, "com.example", ["com"])
        ]

    def test_static_wildcard_not_reported(self, tmp_path) -> None:
        # #1997：静态星号导入维持原样，不按类名另报。
        source = (
            "package p;\n"
            "import static org.junit.Assert.*;\n"
            "public class Owner {}\n"
        )
        assert _java_unused(tmp_path, source) == []


# ---------------------------------------------------------------------------
# find_unreferenced_variables
# ---------------------------------------------------------------------------


class TestFindUnreferencedVariables:
    def test_detects_unreferenced_assignment(self, tmp_path) -> None:
        """A module-level variable never referenced should be flagged."""
        py = tmp_path / "vars.py"
        py.write_text("UNUSED = 1\n\ndef foo():\n    return 2\n")

        variables = find_unreferenced_variables(str(tmp_path))

        assert [(item.file, item.name, item.line) for item in variables] == [
            ("vars.py", "UNUSED", 1)
        ]

    def test_referenced_variable_not_flagged(self, tmp_path) -> None:
        """A variable used in a function body should NOT be flagged."""
        py = tmp_path / "vars.py"
        py.write_text("USED = 1\n\ndef foo():\n    return USED\n")

        assert find_unreferenced_variables(str(tmp_path)) == []

    def test_class_attribute_not_flagged_as_unreferenced(self, tmp_path) -> None:
        """Class body assignments are NOT module-level variables."""
        py = tmp_path / "klass.py"
        py.write_text("class Example:\n    value = 1\n")

        assert find_unreferenced_variables(str(tmp_path)) == []


# ---------------------------------------------------------------------------
# analyze_dead_code (top-level)
# ---------------------------------------------------------------------------


class TestAnalyzeDeadCode:
    def test_returns_dead_code_result(self, tmp_path) -> None:
        """Top-level entry should return a DeadCodeResult."""
        py = tmp_path / "simple.py"
        py.write_text("import os\n\ndef dead():\n    pass\n")

        result = analyze_dead_code(str(tmp_path))

        assert isinstance(result, DeadCodeResult)
        assert result.stats["dead_functions"] == 1

    def test_stats_populated(self, tmp_path) -> None:
        """The stats dict should contain file/function counts."""
        py = tmp_path / "simple.py"
        py.write_text("def dead():\n    pass\n")

        result = analyze_dead_code(str(tmp_path))

        assert result.stats == {
            "total_functions": 1,
            "dead_functions": 1,
            "unused_imports": 0,
            "unreferenced_variables": 0,
            "total_call_edges": 0,
        }

    def test_excludes_dirs(self, tmp_path) -> None:
        """node_modules/.git etc. should be excluded from analysis."""
        excluded = tmp_path / "node_modules"
        excluded.mkdir()
        (excluded / "ignored.py").write_text("def dead():\n    pass\n")
        (tmp_path / "kept.py").write_text("def main():\n    return 1\n")

        result = analyze_dead_code(str(tmp_path))

        assert result.stats["total_functions"] == 1
        assert result.dead_functions == []


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestDeadCodeErrorHandling:
    def test_nonexistent_directory_returns_empty(self) -> None:
        """Passing a path that does not exist should not crash."""
        result = analyze_dead_code("/path/that/does/not/exist")

        assert result.stats["total_functions"] == 0
        assert result.dead_functions == []
        assert result.unused_imports == []
        assert result.unreferenced_variables == []

    def test_binary_file_skipped(self, tmp_path) -> None:
        """Binary files should be silently skipped."""
        binary = tmp_path / "binary.py"
        binary.write_bytes(b"\x00\xff\x00")

        result = analyze_dead_code(str(tmp_path))

        assert result.stats["total_functions"] == 0

    def test_symlink_handled(self, tmp_path) -> None:
        """Symlinked files should not cause infinite loops."""
        target = tmp_path / "target.py"
        target.write_text("def main():\n    return 1\n")
        link = tmp_path / "link.py"
        link.symlink_to(target)

        result = analyze_dead_code(str(tmp_path), max_files=10)

        assert result.stats["total_functions"]


def test_excludes_dot_prefixed_vendored_dirs(tmp_path):
    """F2 regression: dead-code analysis must not walk into hidden/vendored
    dot-dirs (.benchmark-repos, .ast-cache). Cloned target repos there are not
    the project's own code and were polluting unused-imports / unreferenced
    variables output."""
    from tree_sitter_analyzer.dead_code_analyzer import (
        find_unreferenced_variables,
        find_unused_imports,
    )

    # project's own file: an unreferenced module-level variable
    (tmp_path / "own.py").write_text("UNUSED_VAR = 1\n\n\ndef f():\n    return 2\n")
    # vendored / hidden tree that must be ignored (its LEAKED_VAR must NOT surface)
    vendored = tmp_path / ".benchmark-repos" / "excalidraw"
    vendored.mkdir(parents=True)
    (vendored / "App.py").write_text("LEAKED_VAR = 9\n\n\ndef g():\n    return 3\n")

    variables = find_unreferenced_variables(str(tmp_path))
    var_files = {v.file.replace("\\", "/") for v in variables}
    var_names = {v.name for v in variables}

    # F2: the vendored dot-dir tree must be excluded entirely.
    assert not any(".benchmark-repos" in f for f in var_files), var_files
    assert "LEAKED_VAR" not in var_names, var_names
    # ...but the project's OWN code is still analyzed (analysis not broken).
    assert any("own.py" in f for f in var_files), var_files
    assert "UNUSED_VAR" in var_names, var_names

    # also sanity-check the imports walk doesn't surface the vendored tree.
    imports = find_unused_imports(str(tmp_path))
    assert not any(".benchmark-repos" in i.file.replace("\\", "/") for i in imports), [
        i.file for i in imports
    ]


# ---------------------------------------------------------------------------
# Canonical EXCLUDE_DIRS single-source (centralize-exclude-dirs)
# ---------------------------------------------------------------------------


def test_exclude_dirs_is_canonical_constant() -> None:
    """dead_code_analyzer must source its excluded-dir set from the single
    canonical ``constants.EXCLUDE_DIRS`` rather than defining its own private
    copy that can drift. The module-level name must BE the canonical object."""
    from tree_sitter_analyzer import dead_code_analyzer
    from tree_sitter_analyzer.constants import EXCLUDE_DIRS

    assert dead_code_analyzer._EXCLUDE_DIRS is EXCLUDE_DIRS


def test_exclude_dirs_covers_previously_excluded_dirs() -> None:
    """Migrating to the canonical constant must not lose any directory that
    dead_code_analyzer previously excluded — the canonical set is the union,
    so every historical entry is still covered (behavior unchanged)."""
    from tree_sitter_analyzer.dead_code_analyzer import _EXCLUDE_DIRS

    # The exact set dead_code_analyzer carried before centralization.
    previously_excluded = {
        "node_modules",
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        "htmlcov",
        ".cache",
        ".eggs",
        ".idea",
        ".vscode",
        ".claude",
    }
    missing = previously_excluded - set(_EXCLUDE_DIRS)
    assert not missing, (
        f"canonical EXCLUDE_DIRS dropped previously-excluded dirs: {missing}"
    )
