"""
Comprehensive tests for Base Formatter (formatters/base_formatter.py)

Tests for BaseFormatter and BaseTableFormatter classes, including abstract methods,
format conversion, helper methods, and platform-specific handling.
"""

from typing import Any
from unittest.mock import patch

import pytest

from tree_sitter_analyzer.formatters.base_formatter import (
    BaseFormatter,
    BaseTableFormatter,
)
from tree_sitter_analyzer.formatters.bash_formatter import BashTableFormatter
from tree_sitter_analyzer.formatters.csharp_formatter import CSharpTableFormatter
from tree_sitter_analyzer.formatters.go_formatter import GoTableFormatter
from tree_sitter_analyzer.formatters.javascript_formatter import (
    JavaScriptTableFormatter,
)
from tree_sitter_analyzer.formatters.kotlin_formatter import KotlinTableFormatter
from tree_sitter_analyzer.formatters.php_formatter import PHPTableFormatter
from tree_sitter_analyzer.formatters.ruby_formatter import RubyTableFormatter
from tree_sitter_analyzer.formatters.rust_formatter import RustTableFormatter


class ConcreteFormatter(BaseFormatter):
    """Concrete implementation of BaseFormatter for testing."""

    def __init__(self) -> None:
        super().__init__()
        self.summary_called = False
        self.structure_called = False
        self.advanced_called = False
        self.table_called = False

    def format_summary(self, analysis_result: dict[str, Any]) -> str:
        self.summary_called = True
        return "Summary"

    def format_structure(self, analysis_result: dict[str, Any]) -> str:
        self.structure_called = True
        return "Structure"

    def format_advanced(
        self, analysis_result: dict[str, Any], output_format: str = "json"
    ) -> str:
        self.advanced_called = True
        return f"Advanced: {output_format}"

    def format_table(
        self, analysis_result: dict[str, Any], table_type: str = "full"
    ) -> str:
        self.table_called = True
        return f"Table: {table_type}"


class ConcreteTableFormatter(BaseTableFormatter):
    """Concrete implementation of BaseTableFormatter for testing."""

    def _format_full_table(self, data: dict[str, Any]) -> str:
        return "Full Table"

    def _format_compact_table(self, data: dict[str, Any]) -> str:
        return "Compact Table"


class TestBaseFormatter:
    """Test BaseFormatter abstract base class."""

    def test_cannot_instantiate_base_formatter_directly(self) -> None:
        """Test that BaseFormatter cannot be instantiated directly."""
        with pytest.raises(TypeError):
            BaseFormatter()  # type: ignore

    def test_concrete_formatter_initialization(self) -> None:
        """Test concrete formatter can be instantiated."""
        formatter = ConcreteFormatter()
        assert formatter is not None
        assert isinstance(formatter, BaseFormatter)

    def test_format_summary_abstract_method(self) -> None:
        """Test format_summary abstract method."""
        formatter = ConcreteFormatter()
        result = formatter.format_summary({})
        assert result == "Summary"
        assert formatter.summary_called

    def test_format_structure_abstract_method(self) -> None:
        """Test format_structure abstract method."""
        formatter = ConcreteFormatter()
        result = formatter.format_structure({})
        assert result == "Structure"
        assert formatter.structure_called

    def test_format_advanced_abstract_method(self) -> None:
        """Test format_advanced abstract method."""
        formatter = ConcreteFormatter()
        result = formatter.format_advanced({}, "json")
        assert result == "Advanced: json"
        assert formatter.advanced_called

    def test_format_advanced_with_different_formats(self) -> None:
        """Test format_advanced with different output formats."""
        formatter = ConcreteFormatter()

        result_json = formatter.format_advanced({}, "json")
        assert "json" in result_json

        result_xml = formatter.format_advanced({}, "xml")
        assert "xml" in result_xml

    def test_format_table_abstract_method(self) -> None:
        """Test format_table abstract method."""
        formatter = ConcreteFormatter()
        result = formatter.format_table({}, "full")
        assert result == "Table: full"
        assert formatter.table_called

    def test_format_table_with_different_types(self) -> None:
        """Test format_table with different table types."""
        formatter = ConcreteFormatter()

        result_full = formatter.format_table({}, "full")
        assert "full" in result_full

        result_compact = formatter.format_table({}, "compact")
        assert "compact" in result_compact

    def test_all_abstract_methods_must_be_implemented(self) -> None:
        """Test that all abstract methods must be implemented."""

        class IncompleteFormatter(BaseFormatter):
            def __init__(self) -> None:
                pass

        with pytest.raises(TypeError):
            IncompleteFormatter()  # type: ignore


class TestBaseTableFormatter:
    """Test BaseTableFormatter class."""

    def test_initialization_default_format_type(self) -> None:
        """Test default format_type initialization."""
        formatter = ConcreteTableFormatter()
        assert formatter.format_type == "full"

    def test_initialization_with_format_type(self) -> None:
        """Test initialization with custom format type."""
        formatter = ConcreteTableFormatter(format_type="compact")
        assert formatter.format_type == "compact"

        formatter_csv = ConcreteTableFormatter(format_type="csv")
        assert formatter_csv.format_type == "csv"

    @patch("os.name", "nt")
    def test_get_platform_newline_windows(self) -> None:
        """Test platform newline detection on Windows."""
        formatter = ConcreteTableFormatter()
        newline = formatter._get_platform_newline()
        assert newline == "\r\n"

    @patch("os.name", "posix")
    def test_get_platform_newline_unix(self) -> None:
        """Test platform newline detection on Unix."""
        formatter = ConcreteTableFormatter()
        newline = formatter._get_platform_newline()
        assert newline == "\n"

    @patch("os.name", "nt")
    def test_convert_to_platform_newlines_windows(self) -> None:
        """Test newline conversion on Windows."""
        formatter = ConcreteTableFormatter()
        text = "Line 1\nLine 2\nLine 3"
        result = formatter._convert_to_platform_newlines(text)
        assert result == "Line 1\r\nLine 2\r\nLine 3"

    @patch("os.name", "posix")
    def test_convert_to_platform_newlines_unix(self) -> None:
        """Test newline conversion on Unix (no change)."""
        formatter = ConcreteTableFormatter()
        text = "Line 1\nLine 2\nLine 3"
        result = formatter._convert_to_platform_newlines(text)
        assert result == "Line 1\nLine 2\nLine 3"

    def test_format_structure_full_table(self) -> None:
        """Test format_structure with full table format."""
        formatter = ConcreteTableFormatter(format_type="full")
        result = formatter.format_structure({})
        assert "Full Table" in result

    def test_format_structure_invalid_format_type(self) -> None:
        """Test format_structure with invalid format type."""
        formatter = ConcreteTableFormatter(format_type="invalid")

        with pytest.raises(ValueError, match="Unsupported format type"):
            formatter.format_structure({})

    def test_create_full_signature_simple(self) -> None:
        """Test creating full signature for simple method."""
        formatter = ConcreteTableFormatter()
        method = {"parameters": [], "return_type": "void", "is_static": False}

        signature = formatter._create_full_signature(method)
        assert signature == "():void"

    def test_create_full_signature_with_parameters(self) -> None:
        """Test creating full signature with parameters."""
        formatter = ConcreteTableFormatter()
        method = {
            "parameters": [
                {"name": "x", "type": "int"},
                {"name": "y", "type": "String"},
            ],
            "return_type": "boolean",
            "is_static": False,
        }

        signature = formatter._create_full_signature(method)
        assert signature == "(x:int, y:String):boolean"

    def test_create_full_signature_static_method(self) -> None:
        """Test creating full signature for static method."""
        formatter = ConcreteTableFormatter()
        method = {"parameters": [], "return_type": "void", "is_static": True}

        signature = formatter._create_full_signature(method)
        assert "[static]" in signature
        assert "():void" in signature

    def test_create_full_signature_with_default_types(self) -> None:
        """Test creating signature with default types when missing."""
        formatter = ConcreteTableFormatter()
        method = {"parameters": [{"name": "x"}]}  # Missing type

        signature = formatter._create_full_signature(method)
        assert "x:Object" in signature  # Should use default type

    def test_create_full_signature_with_string_parameters(self) -> None:
        """Test creating signature with string parameters."""
        formatter = ConcreteTableFormatter()
        method = {
            "parameters": ["param1", "param2"],  # String parameters
            "return_type": "void",
            "is_static": False,
        }

        signature = formatter._create_full_signature(method)
        assert "(param1, param2):void" in signature

    def test_convert_visibility_public(self) -> None:
        """Test visibility conversion for public."""
        formatter = ConcreteTableFormatter()
        assert formatter._convert_visibility("public") == "+"

    def test_convert_visibility_private(self) -> None:
        """Test visibility conversion for private."""
        formatter = ConcreteTableFormatter()
        assert formatter._convert_visibility("private") == "-"

    def test_convert_visibility_protected(self) -> None:
        """Test visibility conversion for protected."""
        formatter = ConcreteTableFormatter()
        assert formatter._convert_visibility("protected") == "#"

    def test_convert_visibility_package(self) -> None:
        """Test visibility conversion for package."""
        formatter = ConcreteTableFormatter()
        assert formatter._convert_visibility("package") == "~"

    def test_convert_visibility_unknown(self) -> None:
        """Test visibility conversion for unknown visibility."""
        formatter = ConcreteTableFormatter()
        assert formatter._convert_visibility("custom") == "custom"

    def test_extract_doc_summary_empty(self) -> None:
        """Test extracting summary from empty documentation."""
        formatter = ConcreteTableFormatter()
        assert formatter._extract_doc_summary("") == "-"
        assert formatter._extract_doc_summary(None) == "-"  # type: ignore

    def test_extract_doc_summary_simple(self) -> None:
        """Test extracting summary from simple documentation."""
        formatter = ConcreteTableFormatter()
        javadoc = "/** Simple documentation */"
        result = formatter._extract_doc_summary(javadoc)
        assert result == "Simple documentation"

    def test_extract_doc_summary_multiline(self) -> None:
        """Test extracting summary from multiline documentation."""
        formatter = ConcreteTableFormatter()
        javadoc = """/**
         * First line of documentation
         * Second line
         */"""
        result = formatter._extract_doc_summary(javadoc)
        assert result == "First line of documentation"

    def test_extract_doc_summary_long_text(self) -> None:
        """Test extracting summary from long documentation (truncation)."""
        formatter = ConcreteTableFormatter()
        javadoc = "/** " + "x" * 100 + " */"
        result = formatter._extract_doc_summary(javadoc)
        assert len(result) == 50
        assert result.endswith("...")

    def test_extract_doc_summary_with_pipe_chars(self) -> None:
        """Test extracting summary with pipe characters (escaped for tables)."""
        formatter = ConcreteTableFormatter()
        javadoc = "/** Documentation | with | pipes */"
        result = formatter._extract_doc_summary(javadoc)
        assert "\\|" in result
        assert "|" not in result or result.count("|") < 3  # Pipes should be escaped

    def test_extract_doc_summary_with_newlines(self) -> None:
        """Test extracting summary replaces newlines with spaces."""
        formatter = ConcreteTableFormatter()
        javadoc = "/** Line 1\nLine 2 */"
        result = formatter._extract_doc_summary(javadoc)
        assert "\n" not in result
        assert " " in result

    def test_clean_csv_text_empty(self) -> None:
        """Test cleaning empty CSV text."""
        formatter = ConcreteTableFormatter()
        assert formatter._clean_csv_text("") == ""
        assert formatter._clean_csv_text(None) == ""  # type: ignore

    def test_clean_csv_text_simple(self) -> None:
        """Test cleaning simple CSV text."""
        formatter = ConcreteTableFormatter()
        result = formatter._clean_csv_text("Simple text")
        assert result == "Simple text"

    def test_clean_csv_text_with_newlines(self) -> None:
        """Test cleaning CSV text with various newlines."""
        formatter = ConcreteTableFormatter()
        text = "Line 1\r\nLine 2\rLine 3\nLine 4"
        result = formatter._clean_csv_text(text)
        assert "\n" not in result
        assert "\r" not in result
        assert result == "Line 1 Line 2 Line 3 Line 4"

    def test_clean_csv_text_with_multiple_spaces(self) -> None:
        """Test cleaning CSV text with multiple spaces."""
        formatter = ConcreteTableFormatter()
        text = "Text    with    multiple    spaces"
        result = formatter._clean_csv_text(text)
        assert result == "Text with multiple spaces"

    def test_format_structure_applies_platform_newlines_for_non_csv(self) -> None:
        """Test format_structure applies platform newlines for non-CSV formats."""
        formatter = ConcreteTableFormatter(format_type="full")

        with patch.object(formatter, "_convert_to_platform_newlines") as mock_convert:
            mock_convert.return_value = "Converted"
            formatter.format_structure({})

            # Should call conversion for non-CSV
            mock_convert.assert_called_once()


class TestBaseTableFormatterEdgeCases:
    """Test edge cases for BaseTableFormatter."""

    def test_create_full_signature_empty_parameters(self) -> None:
        """Test creating signature with empty parameters list."""
        formatter = ConcreteTableFormatter()
        method = {"parameters": [], "return_type": "int"}
        signature = formatter._create_full_signature(method)
        assert signature == "():int"

    def test_create_full_signature_missing_return_type(self) -> None:
        """Test creating signature with missing return type."""
        formatter = ConcreteTableFormatter()
        method = {"parameters": []}
        signature = formatter._create_full_signature(method)
        assert "void" in signature

    def test_cannot_instantiate_base_table_formatter_without_abstract_methods(
        self,
    ) -> None:
        """Test that BaseTableFormatter requires abstract methods."""

        class IncompleteTableFormatter(BaseTableFormatter):
            pass

        with pytest.raises(TypeError):
            IncompleteTableFormatter()  # type: ignore


@pytest.mark.parametrize(
    "formatter_cls",
    [
        JavaScriptTableFormatter,
        KotlinTableFormatter,
        CSharpTableFormatter,
        GoTableFormatter,
        RustTableFormatter,
        PHPTableFormatter,
        RubyTableFormatter,
        BashTableFormatter,
    ],
)
def test_signatures_lists_functions_for_languages_without_a_dedicated_table(
    formatter_cls: type[BaseTableFormatter],
) -> None:
    """Issue #1968：这八种语言的 --table signatures 必须列出函数，不能报不支持。"""
    formatter = formatter_cls()
    text = formatter.format_table(
        {
            "file_path": "sample",
            "functions": [
                {
                    "name": "Execute",
                    "parameters": ["c"],
                    "return_type": "error",
                    "line_range": {"start": 10, "end": 12},
                }
            ],
        },
        "signatures",
    )
    assert "Execute" in text
    assert "10-12" in text


def test_signatures_keep_a_multiline_return_type_on_one_line() -> None:
    """Issue #1968：多行返回类型压成一行，目录仍是一行一个函数。"""
    text = RustTableFormatter().format_table(
        {
            "functions": [
                {
                    "name": "pair",
                    "parameters": [],
                    "return_type": "(\n    i32,\n    i32\n)",
                    "line_range": {"start": 1, "end": 4},
                }
            ]
        },
        "signatures",
    )
    row = next(line for line in text.splitlines() if "pair" in line)
    assert row == "  pair →( i32, i32 )(0p) 1-4"
