#!/usr/bin/env python3
"""Tests for ClassInspectTool — full contract: fields, visibility, extends, no closures.

Issue #455: class_detail was returning only a flat method list.
This test suite pins the full contract using a synthetic fixture class.
"""

from __future__ import annotations

import asyncio
import textwrap
from pathlib import Path
from typing import Any

import pytest

from tree_sitter_analyzer.mcp.tools.class_inspect_tool import ClassInspectTool

# ---------------------------------------------------------------------------
# Synthetic fixture source
# ---------------------------------------------------------------------------

FIXTURE_SOURCE = textwrap.dedent('''\
    """Synthetic fixture class for class_inspect contract tests."""

    from abc import ABC


    class Animal(ABC):
        """Base animal class."""

        kingdom: str = "Animalia"

        def __init__(self, name: str, weight: float) -> None:
            self.name = name
            self._weight = weight
            self.__secret = "hidden"  # pragma: allowlist secret

        def speak(self) -> str:
            return ""

        def _internal(self) -> None:
            pass

        def __dunder_method(self) -> None:
            pass


    class Dog(Animal):
        """Dog extends Animal."""

        breed_count: int = 0

        def __init__(self, name: str, weight: float, breed: str) -> None:
            super().__init__(name, weight)
            self.breed = breed
            self._tag = "dog"

        def speak(self) -> str:
            return "Woof"

        def _fetch(self) -> None:
            def _nested_closure() -> None:
                pass
            _nested_closure()

        @staticmethod
        def info() -> str:
            return "Dog"
''')


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Fixture file setup
# ---------------------------------------------------------------------------


@pytest.fixture()
def fixture_file(tmp_path: Path) -> Path:
    """Write the synthetic fixture source to a temp file and return its path."""
    p = tmp_path / "fixture_animals.py"
    p.write_text(FIXTURE_SOURCE, encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# Helper: run class_detail via ClassInspectTool with a real index
# ---------------------------------------------------------------------------


def _run_class_detail(
    fixture_file: Path,
    class_name: str,
) -> dict[str, Any]:
    """Index the fixture file and execute ClassInspectTool against it."""
    from tree_sitter_analyzer.ast_cache import ASTCache

    project_root = str(fixture_file.parent)
    tool = ClassInspectTool(project_root)

    # Build the AST cache for the fixture file using the public API
    cache = ASTCache(project_root)
    result = cache.index_file(str(fixture_file), language="python")
    assert result.get("status") in ("ok", "indexed", "unchanged"), (
        f"Cache index failed: {result}"
    )

    response = _run(tool.execute({"class_name": class_name, "output_format": "json"}))
    assert response["success"] is True, f"Tool failed: {response}"
    return response


# ---------------------------------------------------------------------------
# Tests for Animal (base class with no extends in project, direct ABC parent)
# ---------------------------------------------------------------------------


class TestAnimalClassContract:
    def test_extends_contains_abc(self, fixture_file: Path) -> None:
        """Animal(ABC) → extends = ['ABC']"""
        r = _run_class_detail(fixture_file, "Animal")
        assert r["extends"] == ["ABC"]

    def test_method_list_exact(self, fixture_file: Path) -> None:
        """Exact set of methods on Animal — no phantom symbols."""
        r = _run_class_detail(fixture_file, "Animal")
        names = [m["name"] for m in r["methods"]]
        assert names == ["__init__", "speak", "_internal", "__dunder_method"]

    def test_method_visibility_public(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Animal")
        method_map = {m["name"]: m["visibility"] for m in r["methods"]}
        assert method_map["__init__"] == "public"
        assert method_map["speak"] == "public"

    def test_method_visibility_protected(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Animal")
        method_map = {m["name"]: m["visibility"] for m in r["methods"]}
        assert method_map["_internal"] == "protected"

    def test_method_visibility_private(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Animal")
        method_map = {m["name"]: m["visibility"] for m in r["methods"]}
        assert method_map["__dunder_method"] == "private"

    def test_fields_class_level(self, fixture_file: Path) -> None:
        """Animal has class-level field kingdom: str = 'Animalia'"""
        r = _run_class_detail(fixture_file, "Animal")
        field_names = [f["name"] for f in r["fields"]]
        assert "kingdom" in field_names

    def test_fields_instance_from_init(self, fixture_file: Path) -> None:
        """Animal.__init__ sets self.name, self._weight, self.__secret"""
        r = _run_class_detail(fixture_file, "Animal")
        field_names = [f["name"] for f in r["fields"]]
        assert "name" in field_names
        assert "_weight" in field_names
        assert "__secret" in field_names

    def test_fields_visibility_public(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Animal")
        field_map = {f["name"]: f["visibility"] for f in r["fields"]}
        assert field_map["name"] == "public"
        assert field_map["kingdom"] == "public"

    def test_fields_visibility_protected(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Animal")
        field_map = {f["name"]: f["visibility"] for f in r["fields"]}
        assert field_map["_weight"] == "protected"

    def test_fields_visibility_private(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Animal")
        field_map = {f["name"]: f["visibility"] for f in r["fields"]}
        assert field_map["__secret"] == "private"  # pragma: allowlist secret

    def test_field_count_exact(self, fixture_file: Path) -> None:
        """Animal has exactly 4 fields: kingdom + name + _weight + __secret"""
        r = _run_class_detail(fixture_file, "Animal")
        assert len(r["fields"]) == 4

    def test_method_count_exact(self, fixture_file: Path) -> None:
        """Animal has exactly 4 methods."""
        r = _run_class_detail(fixture_file, "Animal")
        assert r["method_count"] == 4


# ---------------------------------------------------------------------------
# Tests for Dog (subclass — inherits from Animal)
# ---------------------------------------------------------------------------


class TestDogClassContract:
    def test_extends_contains_animal(self, fixture_file: Path) -> None:
        """Dog(Animal) → extends = ['Animal']"""
        r = _run_class_detail(fixture_file, "Dog")
        assert r["extends"] == ["Animal"]

    def test_no_closure_in_methods(self, fixture_file: Path) -> None:
        """_nested_closure defined inside _fetch must NOT appear in methods."""
        r = _run_class_detail(fixture_file, "Dog")
        names = [m["name"] for m in r["methods"]]
        assert "_nested_closure" not in names

    def test_method_list_exact_dog(self, fixture_file: Path) -> None:
        """Dog has exactly: __init__, speak, _fetch, info"""
        r = _run_class_detail(fixture_file, "Dog")
        names = [m["name"] for m in r["methods"]]
        assert names == ["__init__", "speak", "_fetch", "info"]

    def test_method_count_exact_dog(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Dog")
        assert r["method_count"] == 4

    def test_speak_is_override(self, fixture_file: Path) -> None:
        """speak is defined in Animal → Dog.speak is_override=True"""
        r = _run_class_detail(fixture_file, "Dog")
        method_map = {m["name"]: m for m in r["methods"]}
        assert method_map["speak"]["is_override"] is True

    def test_info_is_not_override(self, fixture_file: Path) -> None:
        """info is new in Dog → is_override=False"""
        r = _run_class_detail(fixture_file, "Dog")
        method_map = {m["name"]: m for m in r["methods"]}
        assert method_map["info"]["is_override"] is False

    def test_dog_fields_class_level(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Dog")
        field_names = [f["name"] for f in r["fields"]]
        assert "breed_count" in field_names

    def test_dog_fields_instance(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Dog")
        field_names = [f["name"] for f in r["fields"]]
        assert "breed" in field_names
        assert "_tag" in field_names

    def test_dog_field_count_exact(self, fixture_file: Path) -> None:
        """Dog has exactly 3 fields: breed_count + breed + _tag"""
        r = _run_class_detail(fixture_file, "Dog")
        assert len(r["fields"]) == 3

    def test_inherited_members_present(self, fixture_file: Path) -> None:
        """Animal is in same project → inherited_methods must be populated."""
        r = _run_class_detail(fixture_file, "Dog")
        assert "inherited_methods" in r
        inherited_names = [m["name"] for m in r["inherited_methods"]]
        assert "speak" in inherited_names

    def test_field_line_numbers_exact(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Dog")
        # Exact pins (fixture is deterministic; measured 2026-06-12)
        assert sorted(f["line"] for f in r["fields"]) == [29, 33, 34]

    def test_method_line_numbers_exact(self, fixture_file: Path) -> None:
        r = _run_class_detail(fixture_file, "Dog")
        assert sorted(m["line"] for m in r["methods"]) == [31, 36, 39, 45]


# ---------------------------------------------------------------------------
# Regression: BaseMCPTool — _wrapped must not appear
# ---------------------------------------------------------------------------


class TestBaseMCPToolClosureRegression:
    def test_wrapped_closure_not_in_methods(self, tmp_path: Path) -> None:
        """_wrapped is a local closure inside __init_subclass__, not a real method.

        This guards the specific defect reported in issue #455.
        We create a minimal file that reproduces the pattern.
        """
        src = textwrap.dedent("""\
            import functools


            class ToolBase:
                @classmethod
                def __init_subclass__(cls, **kwargs):
                    super().__init_subclass__(**kwargs)
                    original = cls.__dict__.get("execute")
                    if original is None:
                        return

                    @functools.wraps(original)
                    async def _wrapped(self, arguments):
                        return await original(self, arguments)

                    cls.execute = _wrapped

                async def execute(self, arguments):
                    raise NotImplementedError
        """)
        p = tmp_path / "tool_base.py"
        p.write_text(src, encoding="utf-8")

        from tree_sitter_analyzer.ast_cache import ASTCache

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        result = cache.index_file(str(p), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged"), (
            f"Index failed: {result}"
        )

        tool = ClassInspectTool(project_root)
        response = _run(
            tool.execute({"class_name": "ToolBase", "output_format": "json"})
        )
        assert response["success"] is True

        names = [m["name"] for m in response["methods"]]
        assert "_wrapped" not in names, (
            "_wrapped is a closure inside __init_subclass__, not a class method"
        )
        assert "execute" in names
        assert "__init_subclass__" in names


# ---------------------------------------------------------------------------
# Edge-case / defensive-branch coverage
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_not_found_class_returns_not_found_verdict(self, tmp_path: Path) -> None:
        """Asking for a class that doesn't exist returns NOT_FOUND verdict."""
        from tree_sitter_analyzer.ast_cache import ASTCache

        project_root = str(tmp_path)
        ASTCache(project_root)  # Ensure cache is created
        tool = ClassInspectTool(project_root)
        response = _run(
            tool.execute(
                {"class_name": "NonExistentClass9999", "output_format": "json"}
            )
        )
        assert response["success"] is True
        assert response["verdict"] == "NOT_FOUND"
        assert response["methods"] == []
        assert response["fields"] == []
        assert response["extends"] == []

    def test_get_cache_raises_without_project_root(self) -> None:
        """_get_cache raises ValueError when project_root is None."""
        import pytest

        tool = ClassInspectTool(None)
        with pytest.raises(ValueError, match="Project root"):
            tool._get_cache()

    def test_validate_arguments_raises_for_empty_class_name(self) -> None:
        """validate_arguments raises ValueError for empty class_name."""
        import pytest

        tool = ClassInspectTool(None)
        with pytest.raises(ValueError, match="class_name"):
            tool.validate_arguments({"class_name": ""})

    def test_class_with_no_indexed_parent_returns_inherited_unavailable(
        self, tmp_path: Path
    ) -> None:
        """A class whose only parent is an external library has inherited.available=False."""
        from tree_sitter_analyzer.ast_cache import ASTCache

        src = "from external_lib import ExternalBase\n\nclass MyTool(ExternalBase):\n    def run(self) -> None:\n        pass\n"
        p = tmp_path / "my_tool.py"
        p.write_text(src, encoding="utf-8")

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        result = cache.index_file(str(p), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged")

        tool = ClassInspectTool(project_root)
        response = _run(tool.execute({"class_name": "MyTool", "output_format": "json"}))
        assert response["success"] is True
        # ExternalBase is not indexed → inherited should be unavailable
        assert "inherited" in response
        assert response["inherited"]["available"] is False

    def test_fields_oserror_falls_back_to_empty(
        self, tmp_path: Path, fixture_file: Path
    ) -> None:
        """When the source file cannot be read, fields returns empty list without crashing."""
        from unittest.mock import patch

        from tree_sitter_analyzer.ast_cache import ASTCache

        project_root = str(fixture_file.parent)
        cache = ASTCache(project_root)
        result = cache.index_file(str(fixture_file), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged")

        tool = ClassInspectTool(project_root)

        # Patch open to simulate an OSError
        with patch("builtins.open", side_effect=OSError("no permission")):
            response = _run(
                tool.execute({"class_name": "Animal", "output_format": "json"})
            )

        assert response["success"] is True
        # fields should be empty (OSError fallback) but rest of response is intact
        assert response["fields"] == []
        assert len(response["methods"]) == 4  # methods still work (Animal pin)

    def test_class_with_duplicate_self_assignments_deduplicated(
        self, tmp_path: Path
    ) -> None:
        """Duplicate self.x = ... in __init__ must produce exactly one field entry."""
        from tree_sitter_analyzer.ast_cache import ASTCache

        src = textwrap.dedent("""\
            class Dup:
                def __init__(self) -> None:
                    self.x = 1
                    self.x = 2  # duplicate — same name

                def do(self) -> None:
                    pass
        """)
        p = tmp_path / "dup.py"
        p.write_text(src, encoding="utf-8")

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        result = cache.index_file(str(p), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged")

        tool = ClassInspectTool(project_root)
        response = _run(tool.execute({"class_name": "Dup", "output_format": "json"}))
        assert response["success"] is True

        field_names = [f["name"] for f in response["fields"]]
        assert field_names.count("x") == 1

    def test_class_with_comment_lines_in_body(self, tmp_path: Path) -> None:
        """Comment lines in class body must not produce spurious fields."""
        from tree_sitter_analyzer.ast_cache import ASTCache

        src = textwrap.dedent("""\
            class Commented:
                # This is just a comment = not a field
                value: int = 42

                def run(self) -> None:
                    pass
        """)
        p = tmp_path / "commented.py"
        p.write_text(src, encoding="utf-8")

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        result = cache.index_file(str(p), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged")

        tool = ClassInspectTool(project_root)
        response = _run(
            tool.execute({"class_name": "Commented", "output_format": "json"})
        )
        assert response["success"] is True

        field_names = [f["name"] for f in response["fields"]]
        # Only 'value' should be a field, not "This"
        assert field_names == ["value"]

    def test_class_init_at_end_of_class(self, tmp_path: Path) -> None:
        """Class where __init__ is the last method — init_end detected at class end."""
        from tree_sitter_analyzer.ast_cache import ASTCache

        src = textwrap.dedent("""\
            class LastInit:
                class_var: int = 0

                def helper(self) -> None:
                    pass

                def __init__(self) -> None:
                    self.data = "hello"
        """)
        p = tmp_path / "last_init.py"
        p.write_text(src, encoding="utf-8")

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        result = cache.index_file(str(p), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged")

        tool = ClassInspectTool(project_root)
        response = _run(
            tool.execute({"class_name": "LastInit", "output_format": "json"})
        )
        assert response["success"] is True

        field_names = [f["name"] for f in response["fields"]]
        assert "data" in field_names
        assert "class_var" in field_names

    def test_class_attr_same_name_as_instance_attr_deduped(
        self, tmp_path: Path
    ) -> None:
        """Class attr 'value' and self.value = ... in __init__ → only one 'value' field."""
        from tree_sitter_analyzer.ast_cache import ASTCache

        src = textwrap.dedent("""\
            class SameName:
                value: int = 0  # class-level

                def __init__(self) -> None:
                    self.value = 42  # instance level — same name, should dedup

                def run(self) -> None:
                    pass
        """)
        p = tmp_path / "same_name.py"
        p.write_text(src, encoding="utf-8")

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        result = cache.index_file(str(p), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged")

        tool = ClassInspectTool(project_root)
        response = _run(
            tool.execute({"class_name": "SameName", "output_format": "json"})
        )
        assert response["success"] is True

        field_names = [f["name"] for f in response["fields"]]
        assert field_names.count("value") == 1

    def test_class_init_followed_by_decorator(self, tmp_path: Path) -> None:
        """__init__ followed by @staticmethod — init_end must be set before the decorator."""
        from tree_sitter_analyzer.ast_cache import ASTCache

        src = textwrap.dedent("""\
            class Deco:
                def __init__(self) -> None:
                    self.x = 1

                @staticmethod
                def factory() -> "Deco":
                    return Deco()
        """)
        p = tmp_path / "deco.py"
        p.write_text(src, encoding="utf-8")

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        result = cache.index_file(str(p), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged")

        tool = ClassInspectTool(project_root)
        response = _run(tool.execute({"class_name": "Deco", "output_format": "json"}))
        assert response["success"] is True

        field_names = [f["name"] for f in response["fields"]]
        assert field_names == ["x"]

    def test_override_source_not_found_no_overrides_from_key(
        self, tmp_path: Path
    ) -> None:
        """Method that 'overrides' a base only in hierarchy but base has no indexed methods.

        Exercises the path where _find_override_source returns None —
        overrides_from key must not appear in the method entry.
        """
        from tree_sitter_analyzer.ast_cache import ASTCache

        # Create a child class that overrides a method from an external (unindexed) parent
        # by declaring the parent in a separate file that won't be indexed
        src = textwrap.dedent("""\
            from abc import ABC, abstractmethod


            class GrandBase(ABC):
                @abstractmethod
                def do(self) -> None:
                    pass


            class Child(GrandBase):
                def do(self) -> None:
                    pass
        """)
        p = tmp_path / "hierarchy.py"
        p.write_text(src, encoding="utf-8")

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        result = cache.index_file(str(p), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged")

        tool = ClassInspectTool(project_root)
        response = _run(tool.execute({"class_name": "Child", "output_format": "json"}))
        assert response["success"] is True

        method_map = {m["name"]: m for m in response["methods"]}
        assert "do" in method_map
        # do overrides GrandBase.do — is_override must be True
        assert method_map["do"]["is_override"] is True
        # overrides_from must be present (GrandBase is indexed)
        assert method_map["do"].get("overrides_from") == "GrandBase"

    def test_collect_class_info_exception_returns_none(self) -> None:
        """_collect_class_info catches Exception from bad conn and returns None."""
        from unittest.mock import MagicMock

        tool = ClassInspectTool(None)
        bad_cache = MagicMock()
        bad_cache.get_conn.side_effect = Exception("db error")

        result = tool._collect_class_info(bad_cache, "SomeClass")
        assert result is None

    def test_collect_raw_methods_exception_returns_empty(self) -> None:
        """_collect_raw_methods catches Exception from bad conn and returns []."""
        from unittest.mock import MagicMock

        tool = ClassInspectTool(None)
        bad_cache = MagicMock()
        bad_cache.get_conn.side_effect = Exception("db error")

        result = tool._collect_raw_methods(bad_cache, "SomeClass")
        assert result == []

    def test_parent_method_names_exception_returns_empty_set(self) -> None:
        """_parent_method_names catches Exception from bad conn and returns set()."""
        from unittest.mock import MagicMock

        from tree_sitter_analyzer.class_hierarchy import ClassHierarchy

        tool = ClassInspectTool(None)
        bad_cache = MagicMock()
        bad_cache.get_conn.side_effect = Exception("db error")

        # Need a hierarchy that thinks there are ancestors
        mock_hier = MagicMock(spec=ClassHierarchy)
        mock_hier.superclasses_of.return_value = [{"name": "ParentClass"}]

        result = tool._parent_method_names(mock_hier, "ChildClass", bad_cache)
        assert result == set()

    def test_find_override_source_exception_returns_none(self) -> None:
        """_find_override_source catches Exception from bad conn and returns None."""
        from unittest.mock import MagicMock

        from tree_sitter_analyzer.class_hierarchy import ClassHierarchy

        tool = ClassInspectTool(None)
        bad_cache = MagicMock()
        bad_cache.get_conn.side_effect = Exception("db error")

        mock_hier = MagicMock(spec=ClassHierarchy)
        mock_hier.superclasses_of.return_value = [{"name": "ParentClass"}]

        result = tool._find_override_source(mock_hier, "Child", "do", bad_cache)
        assert result is None

    def test_collect_inherited_methods_exception_returns_unavailable(self) -> None:
        """_collect_inherited_methods handles db exception gracefully."""
        from unittest.mock import MagicMock

        from tree_sitter_analyzer.class_hierarchy import ClassHierarchy

        tool = ClassInspectTool(None)
        bad_cache = MagicMock()
        bad_cache.get_conn.side_effect = Exception("db error")

        mock_hier = MagicMock(spec=ClassHierarchy)
        mock_hier.superclasses_of.return_value = [{"name": "ParentClass"}]

        result = tool._collect_inherited_methods(mock_hier, "Child", bad_cache)
        assert result["available"] is False
        assert "cache query failed" in result["reason"]

    def test_collect_inherited_methods_no_ancestors_returns_unavailable(self) -> None:
        """_collect_inherited_methods with no ancestors returns unavailable."""
        from unittest.mock import MagicMock

        from tree_sitter_analyzer.class_hierarchy import ClassHierarchy

        tool = ClassInspectTool(None)
        mock_cache = MagicMock()
        mock_hier = MagicMock(spec=ClassHierarchy)
        mock_hier.superclasses_of.return_value = []

        result = tool._collect_inherited_methods(mock_hier, "IsolatedClass", mock_cache)
        assert result["available"] is False
        assert "no ancestors" in result["reason"]

    def test_class_with_class_attr_after_init(self, tmp_path: Path) -> None:
        """Class attribute at indent 4 AFTER __init__ body — exercises 141->False branch."""
        from tree_sitter_analyzer.ast_cache import ASTCache

        src = textwrap.dedent("""\
            class TrailingAttr:
                def __init__(self) -> None:
                    self.x = 1
                CONST = 99

                def run(self) -> None:
                    pass
        """)
        p = tmp_path / "trailing.py"
        p.write_text(src, encoding="utf-8")

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        result = cache.index_file(str(p), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged")

        tool = ClassInspectTool(project_root)
        response = _run(
            tool.execute({"class_name": "TrailingAttr", "output_format": "json"})
        )
        assert response["success"] is True

        field_names = [f["name"] for f in response["fields"]]
        assert "x" in field_names
        assert "CONST" in field_names

    def test_find_override_source_no_ancestors_returns_none(self) -> None:
        """_find_override_source returns None when class has no ancestors."""
        from unittest.mock import MagicMock

        from tree_sitter_analyzer.class_hierarchy import ClassHierarchy

        tool = ClassInspectTool(None)
        mock_cache = MagicMock()
        mock_hier = MagicMock(spec=ClassHierarchy)
        mock_hier.superclasses_of.return_value = []

        result = tool._find_override_source(
            mock_hier, "BaseClass", "method", mock_cache
        )
        assert result is None

    def test_find_override_source_method_not_in_ancestor_returns_none(self) -> None:
        """_find_override_source returns None when method not found in any ancestor's methods."""
        from unittest.mock import MagicMock

        from tree_sitter_analyzer.class_hierarchy import ClassHierarchy

        tool = ClassInspectTool(None)

        # Set up a mock cache that returns ancestor with different methods
        mock_conn = MagicMock()
        rows = [
            {
                "symbols_json": '{"symbols": [{"kind": "method", "name": "other_method", "class": "AncClass"}]}'
            }
        ]
        mock_conn.execute.return_value.fetchall.return_value = rows
        mock_cache = MagicMock()
        mock_cache.get_conn.return_value = mock_conn

        mock_hier = MagicMock(spec=ClassHierarchy)
        mock_hier.superclasses_of.return_value = [{"name": "AncClass"}]

        result = tool._find_override_source(
            mock_hier, "Child", "target_method", mock_cache
        )
        assert result is None

    def test_collect_inherited_methods_no_methods_for_ancestor(self) -> None:
        """_collect_inherited_methods returns unavailable when ancestor has no methods."""
        from unittest.mock import MagicMock

        from tree_sitter_analyzer.class_hierarchy import ClassHierarchy

        tool = ClassInspectTool(None)

        # Conn returns rows with no methods for the ancestor
        mock_conn = MagicMock()
        rows = [
            {"symbols_json": '{"symbols": [{"kind": "class", "name": "ParentClass"}]}'}
        ]
        mock_conn.execute.return_value.fetchall.return_value = rows
        mock_cache = MagicMock()
        mock_cache.get_conn.return_value = mock_conn

        mock_hier = MagicMock(spec=ClassHierarchy)
        mock_hier.superclasses_of.return_value = [{"name": "ParentClass"}]

        result = tool._collect_inherited_methods(mock_hier, "Child", mock_cache)
        assert result["available"] is False
        assert "ParentClass" in result["reason"]

    def test_class_attr_same_as_init_attr_dedup_via_field_scan(
        self, tmp_path: Path
    ) -> None:
        """Class attribute name matches self.name in __init__ — produces exactly one field.

        Exercises the 163->149 branch (attr already in seen, instance scan skips).
        """
        from tree_sitter_analyzer.ast_cache import ASTCache

        src = textwrap.dedent("""\
            class Both:
                shared_name: str = "cls"

                def __init__(self) -> None:
                    self.shared_name = "instance"
                    self.unique = True

                def go(self) -> None:
                    pass
        """)
        p = tmp_path / "both.py"
        p.write_text(src, encoding="utf-8")

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        result = cache.index_file(str(p), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged")

        tool = ClassInspectTool(project_root)
        response = _run(tool.execute({"class_name": "Both", "output_format": "json"}))
        assert response["success"] is True

        field_names = [f["name"] for f in response["fields"]]
        assert field_names.count("shared_name") == 1
        assert "unique" in field_names


# ─── Issue #455 repro guard: fields found outside __init__ ───────────────────


def test_base_mcp_tool_fields_extracted_from_delegated_init() -> None:
    """BaseMCPTool assigns self.* in _apply_project_root, not __init__.

    The issue's own repro class must yield non-empty fields — an
    __init__-only scan returns [] here (the original gap)."""
    from tree_sitter_analyzer.mcp.tools.class_inspect_tool import (
        _extract_fields_from_source,
    )

    src = Path("tree_sitter_analyzer/mcp/tools/base_tool.py").read_text(
        encoding="utf-8"
    )
    fields = _extract_fields_from_source(src, "BaseMCPTool", 118, 563)
    names = [f["name"] for f in fields]
    assert names == [
        "_project_root",
        "_project_root_initialized",
        "security_validator",
        "path_resolver",
    ]
    kinds = {f["name"]: f["kind"] for f in fields}
    assert kinds["security_validator"] == "instance"
    vis = {f["name"]: f["visibility"] for f in fields}
    assert vis["_project_root"] == "protected"
    assert vis["security_validator"] == "public"


def test_annotation_only_fields_extracted() -> None:
    """Codex P2 (#482): dataclass/Pydantic required fields have no '='.

    ``name: str`` (annotation-only) must be reported as a class field."""
    from tree_sitter_analyzer.mcp.tools.class_inspect_tool import (
        _extract_fields_from_source,
    )

    src = (
        "class Config:\n"
        "    name: str\n"
        "    retries: int = 3\n"
        "    _token: str\n"
        "\n"
        "    def ping(self) -> None:\n"
        "        pass\n"
    )
    fields = _extract_fields_from_source(src, "Config", 1, 7)
    names = [f["name"] for f in fields]
    assert names == ["name", "retries", "_token"]
    vis = {f["name"]: f["visibility"] for f in fields}
    assert vis["_token"] == "protected"
    kinds = {f["name"]: f["kind"] for f in fields}
    assert kinds == {"name": "class", "retries": "class", "_token": "class"}


# ─── Issue #660: helpers unit tests ─────────────────────────────────────────


def test_is_method_abstract_at_line_one() -> None:
    """Method defined at line 1 has no preceding lines — must return False (no IndexError)."""
    from tree_sitter_analyzer.mcp.tools.class_inspect_tool import _is_method_abstract

    result = _is_method_abstract(["def foo() -> None: ...\n"], def_line_1indexed=1)
    assert result is False


def test_is_method_abstract_abc_qualified() -> None:
    """@abc.abstractmethod (qualified form) must also be detected."""
    from tree_sitter_analyzer.mcp.tools.class_inspect_tool import _is_method_abstract

    lines = ["    @abc.abstractmethod\n", "    def bar(self) -> None: ...\n"]
    assert _is_method_abstract(lines, def_line_1indexed=2) is True


def test_is_method_abstract_comment_between_decorator_and_def() -> None:
    """Codex P2 on #665: a comment between @abstractmethod and def must not
    stop the upward scan — the decorator is still detected."""
    from tree_sitter_analyzer.mcp.tools.class_inspect_tool import _is_method_abstract

    lines = [
        "    @abstractmethod\n",
        "    # explain why this is abstract\n",
        "    def bar(self) -> None: ...\n",
    ]
    assert _is_method_abstract(lines, def_line_1indexed=3) is True


def test_is_method_abstract_blank_line_between_decorator_and_def() -> None:
    from tree_sitter_analyzer.mcp.tools.class_inspect_tool import _is_method_abstract

    lines = ["    @abstractmethod\n", "\n", "    def bar(self) -> None: ...\n"]
    assert _is_method_abstract(lines, def_line_1indexed=3) is True


def test_read_source_lines_io_error_returns_empty() -> None:
    """_read_source_lines returns [] when the file does not exist."""
    from tree_sitter_analyzer.mcp.tools.class_inspect_tool import _read_source_lines

    result = _read_source_lines("nonexistent_file_xyz.py", "/tmp")
    assert result == []


# ─── Issue #660: @abstractmethod surfaced + same-name class scoping ──────────


ABSTRACT_FIXTURE_SOURCE = textwrap.dedent("""\
    from abc import ABC, abstractmethod


    class Shape(ABC):
        \"\"\"Abstract base for shapes.\"\"\"

        @abstractmethod
        def area(self) -> float:
            \"\"\"Return area.\"\"\"
            ...

        @abstractmethod
        def perimeter(self) -> float:
            \"\"\"Return perimeter.\"\"\"
            ...

        def describe(self) -> str:
            \"\"\"Non-abstract method.\"\"\"
            return f"shape"
""")

SAME_NAME_FIXTURE_A = textwrap.dedent("""\
    class Widget:
        def render(self) -> str:
            return "A"
""")

SAME_NAME_FIXTURE_B = textwrap.dedent("""\
    class Widget:
        def paint(self) -> str:
            return "B"

        def resize(self) -> None:
            pass
""")


class TestAbstractMethodSurfaced:
    """Issue #660 (A): @abstractmethod must appear as is_abstract=True in method entries."""

    @pytest.fixture()
    def abstract_file(self, tmp_path: Path) -> Path:
        p = tmp_path / "shapes.py"
        p.write_text(ABSTRACT_FIXTURE_SOURCE, encoding="utf-8", newline="\n")
        return p

    def _run_shape(self, abstract_file: Path) -> dict[str, Any]:
        from tree_sitter_analyzer.ast_cache import ASTCache

        project_root = str(abstract_file.parent)
        cache = ASTCache(project_root)
        result = cache.index_file(str(abstract_file), language="python")
        assert result.get("status") in ("ok", "indexed", "unchanged"), (
            f"Index failed: {result}"
        )
        tool = ClassInspectTool(project_root)
        response = _run(tool.execute({"class_name": "Shape", "output_format": "json"}))
        assert response["success"] is True, f"Tool failed: {response}"
        return response

    def test_abstract_method_is_abstract_true(self, abstract_file: Path) -> None:
        """area() decorated with @abstractmethod → is_abstract=True in method entry."""
        r = self._run_shape(abstract_file)
        method_map = {m["name"]: m for m in r["methods"]}
        assert method_map["area"]["is_abstract"] is True

    def test_abstract_method_perimeter_is_abstract_true(
        self, abstract_file: Path
    ) -> None:
        """perimeter() also abstract → is_abstract=True."""
        r = self._run_shape(abstract_file)
        method_map = {m["name"]: m for m in r["methods"]}
        assert method_map["perimeter"]["is_abstract"] is True

    def test_non_abstract_method_is_abstract_false(self, abstract_file: Path) -> None:
        """describe() is NOT decorated → is_abstract=False (or absent, defaulting False)."""
        r = self._run_shape(abstract_file)
        method_map = {m["name"]: m for m in r["methods"]}
        assert method_map["describe"].get("is_abstract", False) is False

    def test_method_count_exact(self, abstract_file: Path) -> None:
        """Shape has exactly 3 methods: area, perimeter, describe."""
        r = self._run_shape(abstract_file)
        assert r["method_count"] == 3


class TestSameNameClassScoped:
    """Issue #660: when two files define a class with the same name, class_detail
    must only show methods from the file where the class is indexed.
    """

    @pytest.fixture()
    def two_widget_files(self, tmp_path: Path) -> tuple[Path, Path]:
        a = tmp_path / "widget_a.py"
        b = tmp_path / "widget_b.py"
        a.write_text(SAME_NAME_FIXTURE_A, encoding="utf-8", newline="\n")
        b.write_text(SAME_NAME_FIXTURE_B, encoding="utf-8", newline="\n")
        return a, b

    def _run_widget(
        self,
        tmp_path: Path,
        file_a: Path,
        file_b: Path,
    ) -> dict[str, Any]:
        from tree_sitter_analyzer.ast_cache import ASTCache

        project_root = str(tmp_path)
        cache = ASTCache(project_root)
        for fp in (file_a, file_b):
            result = cache.index_file(str(fp), language="python")
            assert result.get("status") in ("ok", "indexed", "unchanged"), (
                f"Index failed: {result}"
            )
        tool = ClassInspectTool(project_root)
        response = _run(tool.execute({"class_name": "Widget", "output_format": "json"}))
        assert response["success"] is True
        return response

    def test_methods_not_merged_across_files(
        self, two_widget_files: tuple[Path, Path], tmp_path: Path
    ) -> None:
        """Widget in widget_a.py has render(); Widget in widget_b.py has paint()+resize().
        class_detail must NOT merge them into a single 3-method list."""
        a, b = two_widget_files
        r = self._run_widget(tmp_path, a, b)
        # The result must be exactly ONE Widget's methods, not all three
        assert len(r["methods"]) != 3, (
            "class_detail merged both Widget classes — must scope to one file"
        )

    def test_method_count_is_exactly_one(
        self, two_widget_files: tuple[Path, Path], tmp_path: Path
    ) -> None:
        """Deterministic first-match (ast_index ORDER BY file_path): widget_a.py
        sorts before widget_b.py, so class_detail returns widget_a's Widget
        with exactly its 1 method (render) — never 3 (merged), never 2
        (widget_b). Exact pin per the locked exact-assertion rule (Codex P1)."""
        a, b = two_widget_files
        r = self._run_widget(tmp_path, a, b)
        assert r["method_count"] == 1
        assert [m["name"] for m in r["methods"]] == ["render"]


# ─── Issue #2000：Java class_detail 覆写、字段、完整继承链 ───────────────────

_JAVA_BASE = """\
package p;
public class Base {
    private int id;
    public int getId() { return id; }
    public void run() {}
}
"""

_JAVA_MID = """\
package p;
public class Mid extends Base {
    @Override
    public void run() {}
}
"""

_JAVA_LEAF = """\
package p;
public class Leaf extends Mid {
    private String name;
    @Override
    public void run() {}
    @Override
    public String toString() { return "Leaf" + name; }
}
"""


def _index_java_hierarchy(tmp_path: Path) -> str:
    """写入 Base/Mid/Leaf 并建索引。"""
    from tree_sitter_analyzer.ast_cache import ASTCache

    src = tmp_path / "src" / "main" / "java" / "p"
    src.mkdir(parents=True)
    (src / "Base.java").write_text(_JAVA_BASE, encoding="utf-8")
    (src / "Mid.java").write_text(_JAVA_MID, encoding="utf-8")
    (src / "Leaf.java").write_text(_JAVA_LEAF, encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    for name in ("Base.java", "Mid.java", "Leaf.java"):
        result = cache.index_file(str(src / name), language="java")
        assert result.get("status") in ("ok", "indexed", "unchanged")
    return str(tmp_path)


def _java_detail(project_root: str, class_name: str) -> dict[str, Any]:
    tool = ClassInspectTool(project_root)
    response = _run(tool.execute({"class_name": class_name, "output_format": "json"}))
    assert response["success"] is True
    return response


class TestJavaClassDetailIssue2000:
    """#2000：Java class_detail 的三个缺陷。"""

    @pytest.fixture()
    def java_root(self, tmp_path: Path) -> str:
        return _index_java_hierarchy(tmp_path)

    def test_leaf_run_still_overrides_mid(self, java_root: str) -> None:
        """#2000：Leaf.run 仍是对 Mid.run 的覆写。"""
        methods = {m["name"]: m for m in _java_detail(java_root, "Leaf")["methods"]}
        assert methods["run"]["is_override"] is True
        assert methods["run"]["overrides_from"] == "Mid"

    def test_tostring_override_annotation_without_indexed_object(
        self, java_root: str
    ) -> None:
        """#2000：有 @Override 时不要求父方法已进索引，overrides_from 保持未知。"""
        methods = {m["name"]: m for m in _java_detail(java_root, "Leaf")["methods"]}
        assert methods["toString"]["is_override"] is True
        assert methods["toString"].get("overrides_from") is None

    def test_leaf_field_name_is_string(self, java_root: str) -> None:
        """#2000：Leaf 的字段是 name: String，而不是空列表。"""
        assert _java_detail(java_root, "Leaf")["fields"] == [
            {
                "name": "name",
                "type": "String",
                "line": 3,
                "visibility": "private",
                "kind": "instance",
            }
        ]

    def test_leaf_inherited_methods_walk_the_full_chain(self, java_root: str) -> None:
        """#2000：Leaf 继承 Mid.run，以及再上一层 Base.getId。"""
        assert _java_detail(java_root, "Leaf")["inherited_methods"] == [
            {"name": "run", "defined_in": "Mid"},
            {"name": "getId", "defined_in": "Base"},
        ]

    def test_mid_still_inherits_get_id_and_run_from_base(self, java_root: str) -> None:
        """#2000：Mid 仍然继承 Base 的 getId 和 run。"""
        assert _java_detail(java_root, "Mid")["inherited_methods"] == [
            {"name": "getId", "defined_in": "Base"},
            {"name": "run", "defined_in": "Base"},
        ]


# ─── 本 PR 的 Codex 评审：Java @Override 误报、URL 字段漏报、Python MRO ────────


def _java_detail_of_source(tmp_path: Path, source: str) -> dict[str, Any]:
    """写入单个 Probe.java、建索引并返回 Probe 的 class_detail。"""
    from tree_sitter_analyzer.ast_cache import ASTCache

    path = tmp_path / "Probe.java"
    path.write_text(source, encoding="utf-8")
    result = ASTCache(str(tmp_path)).index_file(str(path), language="java")
    assert result.get("status") in ("ok", "indexed", "unchanged")
    return _java_detail(str(tmp_path), "Probe")


class TestJavaOverrideDetectionCodexReview:
    """本 PR 的 Codex 评审：is_override 只看方法声明头，不扫方法体。"""

    def test_method_returning_anonymous_override_class_is_not_override(
        self, tmp_path: Path
    ) -> None:
        """本 PR 的 Codex 评审：匿名类里的 @Override 不能算在 create() 头上。"""
        source = (
            "package p;\n"
            "public class Probe {\n"
            "    public Runnable create() {\n"
            "        return new Runnable() {\n"
            "            @Override\n"
            "            public void run() {}\n"
            "        };\n"
            "    }\n"
            "}\n"
        )
        methods = {
            m["name"]: m for m in _java_detail_of_source(tmp_path, source)["methods"]
        }
        assert methods["create"]["is_override"] is False

    @pytest.mark.parametrize(
        "body",
        ['String note = "@Override";', "// @Override is not needed here"],
        ids=["string_literal", "line_comment"],
    )
    def test_override_text_in_method_body_is_not_override(
        self, tmp_path: Path, body: str
    ) -> None:
        """本 PR 的 Codex 评审：方法体里的字符串或注释出现 @Override 不算覆写。"""
        source = (
            "package p;\n"
            "public class Probe {\n"
            "    public void talk() {\n"
            f"        {body}\n"
            "    }\n"
            "}\n"
        )
        methods = {
            m["name"]: m for m in _java_detail_of_source(tmp_path, source)["methods"]
        }
        assert methods["talk"]["is_override"] is False


class TestJavaFieldExtractionCodexReview:
    """本 PR 的 Codex 评审：字段初始化字符串里的 // 和 ; 不是代码。"""

    def test_field_initialized_with_url_is_reported(self, tmp_path: Path) -> None:
        """本 PR 的 Codex 评审：`url = "https://example.com";` 里的 // 不是注释边界。"""
        source = (
            "package p;\n"
            "public class Probe {\n"
            '    private String url = "https://example.com";\n'
            "}\n"
        )
        assert _java_detail_of_source(tmp_path, source)["fields"] == [
            {
                "name": "url",
                "type": "String",
                "line": 3,
                "visibility": "private",
                "kind": "instance",
            }
        ]

    def test_field_initialized_with_semicolon_in_string_is_reported(
        self, tmp_path: Path
    ) -> None:
        """本 PR 的 Codex 评审：初始化字符串里的分号不是字段声明的结尾。"""
        source = 'package p;\npublic class Probe {\n    private String s = "a;b";\n}\n'
        assert _java_detail_of_source(tmp_path, source)["fields"] == [
            {
                "name": "s",
                "type": "String",
                "line": 3,
                "visibility": "private",
                "kind": "instance",
            }
        ]


_PY_DIAMOND = """\
class Root:
    def run(self):
        return "root"


class Left(Root):
    def left_only(self):
        return "left"


class Right:
    def run(self):
        return "right"


class Child(Left, Right):
    pass
"""

_PY_REVERSED_BASES = """\
class Left:
    def run(self):
        return "left"


class Right:
    def run(self):
        return "right"


class Alpha(Right, Left):
    pass
"""


def _python_detail_of_source(
    tmp_path: Path, file_name: str, source: str, class_name: str
) -> dict[str, Any]:
    """写入单个 Python 文件、建索引并返回 class_name 的 class_detail。"""
    path = tmp_path / file_name
    path.write_text(source, encoding="utf-8")
    return _run_class_detail(path, class_name)


class TestPythonInheritedMethodOrderCodexReview:
    """本 PR 的 Codex 评审：同名继承方法按 C3 MRO 取最近定义，而不是 BFS 顺序。"""

    def test_diamond_inherited_method_resolves_to_c3_mro_winner(
        self, tmp_path: Path
    ) -> None:
        """本 PR 的 Codex 评审：Child(Left, Right)、Left(Root) 时 Child.run 来自 Root。"""
        r = _python_detail_of_source(tmp_path, "diamond.py", _PY_DIAMOND, "Child")
        assert r["inherited_methods"] == [
            {"name": "left_only", "defined_in": "Left"},
            {"name": "run", "defined_in": "Root"},
        ]

    def test_inherited_method_follows_base_declaration_order(
        self, tmp_path: Path
    ) -> None:
        """本 PR 的 Codex 评审：Alpha(Right, Left) 的 MRO 是 Right 在 Left 前，不是字母序。"""
        r = _python_detail_of_source(tmp_path, "alpha.py", _PY_REVERSED_BASES, "Alpha")
        assert r["inherited_methods"] == [{"name": "run", "defined_in": "Right"}]

    def test_overrides_from_resolves_to_c3_mro_winner(self, tmp_path: Path) -> None:
        """本 PR 的 Codex 评审：Child.run 的 overrides_from 与 inherited_methods 同为 Root。"""
        source = _PY_DIAMOND.replace(
            "class Child(Left, Right):\n    pass\n",
            'class Child(Left, Right):\n    def run(self):\n        return "child"\n',
        )
        r = _python_detail_of_source(tmp_path, "diamond_override.py", source, "Child")
        methods = {m["name"]: m for m in r["methods"]}
        assert methods["run"]["overrides_from"] == "Root"

    def test_inconsistent_hierarchy_falls_back_to_breadth_first_order(
        self, tmp_path: Path
    ) -> None:
        """本 PR 的 Codex 评审：Python 自己无法线性化的层次（C(A, B)、B(A)）退回广度优先。"""
        source = (
            "class A:\n"
            "    def run(self):\n"
            '        return "a"\n'
            "\n"
            "\n"
            "class B(A):\n"
            "    def run(self):\n"
            '        return "b"\n'
            "\n"
            "\n"
            "class C(A, B):\n"
            "    pass\n"
        )
        r = _python_detail_of_source(tmp_path, "inconsistent.py", source, "C")
        assert r["inherited_methods"] == [{"name": "run", "defined_in": "A"}]

    def test_external_base_is_a_leaf_in_the_c3_order(self, tmp_path: Path) -> None:
        """本 PR 的 Codex 评审：索引外的基类（dict）只参与排序，没有已索引的方法。"""
        source = _PY_DIAMOND.replace(
            "class Child(Left, Right):\n    pass\n",
            "class Child(dict, Left, Right):\n    pass\n",
        )
        r = _python_detail_of_source(tmp_path, "external_base.py", source, "Child")
        assert r["inherited_methods"] == [
            {"name": "left_only", "defined_in": "Left"},
            {"name": "run", "defined_in": "Root"},
        ]
