#!/usr/bin/env python3
"""
HTML Formatter

Specialized formatter for HTML/CSS code elements including MarkupElement and StyleElement.
Provides HTML-specific formatting with element classification and hierarchy display.
"""

import json
from typing import Any

from ..models import CodeElement, MarkupElement, StyleElement
from ._formatter_interface import IFormatter
from ._html_classification_helpers import classify_html_elements
from ._html_formatter_helpers import (
    element_to_dict,
    format_element_tree,
    format_markup_elements,
    format_other_elements,
    format_style_elements,
)
from ._html_json_formatter_helpers import build_html_json_result
from .base_formatter import BaseFormatter


class HtmlFormatter(BaseFormatter, IFormatter):
    """HTML-specific formatter for MarkupElement and StyleElement"""

    def __init__(self) -> None:
        """Initialize HTML formatter"""
        pass

    @staticmethod
    def get_format_name() -> str:
        return "html"

    def format(self, elements: list[CodeElement]) -> str:
        """Format HTML elements with hierarchy and classification"""
        if not elements:
            return "No HTML elements found."

        lines = ["# HTML Structure Analysis", ""]
        groups = classify_html_elements(
            elements,
            self._dict_to_markup_element,
            self._dict_to_style_element,
            self._element_to_dict,
        )

        if groups.markup_elements:
            lines.extend(self._format_markup_elements(groups.markup_elements))
        if groups.style_elements:
            lines.extend(self._format_style_elements(groups.style_elements))
        if groups.other_elements:
            lines.extend(self._format_other_elements(groups.other_elements))

        return "\n".join(lines)

    def format_summary(self, analysis_result: dict[str, Any]) -> str:
        """Format summary output for HTML elements"""
        elements = analysis_result.get("elements", [])
        if not elements:
            return "No HTML elements found."

        markup_count = sum(1 for e in elements if isinstance(e, MarkupElement))
        style_count = sum(1 for e in elements if isinstance(e, StyleElement))
        other_count = len(elements) - markup_count - style_count

        lines = []
        lines.append("# HTML Analysis Summary")
        lines.append("")
        lines.append(f"**Total Elements:** {len(elements)}")
        lines.append(f"- Markup Elements: {markup_count}")
        lines.append(f"- Style Elements: {style_count}")
        lines.append(f"- Other Elements: {other_count}")

        return "\n".join(lines)

    def format_structure(self, analysis_result: dict[str, Any]) -> str:
        """Format structure analysis output"""
        elements = analysis_result.get("elements", [])
        return self.format(elements)

    def format_advanced(
        self, analysis_result: dict[str, Any], output_format: str = "json"
    ) -> str:
        """Format advanced analysis output"""
        elements = analysis_result.get("elements", [])

        if output_format == "json":
            formatter = HtmlJsonFormatter()
            return formatter.format(elements)
        else:
            return self.format(elements)

    def format_analysis_result(
        self, analysis_result: Any, table_type: str = "full"
    ) -> str:
        """Format AnalysisResult directly for HTML files."""
        # Extract elements from AnalysisResult object
        if hasattr(analysis_result, "elements"):
            elements = analysis_result.elements
        else:
            elements = []

        if table_type == "json":
            formatter: IFormatter = HtmlJsonFormatter()
            return formatter.format(elements)
        else:
            # Default to full format
            return self.format(elements)

    def format_table(
        self, analysis_result: dict[str, Any], table_type: str = "full"
    ) -> str:
        """Format table output"""
        elements = analysis_result.get("elements", [])

        if table_type == "json":
            json_formatter = HtmlJsonFormatter()
            return json_formatter.format(elements)
        else:
            # Default to full format
            return self.format(elements)

    def _format_markup_elements(self, elements: list[MarkupElement]) -> list[str]:
        """Format MarkupElement list with hierarchy"""
        return format_markup_elements(elements)

    def _format_element_tree(self, element: MarkupElement, depth: int) -> list[str]:
        """Format element tree hierarchy"""
        return format_element_tree(element, depth)

    def _format_style_elements(self, elements: list[StyleElement]) -> list[str]:
        """Format StyleElement list"""
        return format_style_elements(elements)

    def _format_other_elements(self, elements: list) -> list[str]:
        """Format other code elements"""
        return format_other_elements(elements)

    def _dict_to_markup_element(self, data: dict) -> Any:
        """Convert dictionary to MarkupElement-like object"""

        # Create a mock MarkupElement-like object
        class MockMarkupElement:
            def __init__(self, data: dict[str, Any]) -> None:
                self.name = data.get("name", "unknown")
                self.tag_name = data.get("tag_name", data.get("name", "unknown"))
                self.element_class = data.get("element_class", "unknown")
                self.start_line = data.get("start_line", 0)
                self.end_line = data.get("end_line", 0)
                self.attributes = data.get("attributes", {})
                self.children: list[MockMarkupElement] = []
                self.parent = None
                self.language = data.get("language", "html")

        return MockMarkupElement(data)

    def _dict_to_style_element(self, data: dict) -> Any:
        """Convert dictionary to StyleElement-like object"""

        # Create a mock StyleElement-like object
        class MockStyleElement:
            def __init__(self, data: dict[str, Any]) -> None:
                self.name = data.get("name", "unknown")
                self.selector = data.get("selector", data.get("name", "unknown"))
                self.element_class = data.get("element_class", "unknown")
                self.start_line = data.get("start_line", 0)
                self.end_line = data.get("end_line", 0)
                self.properties = data.get("properties", {})
                self.language = data.get("language", "css")

        return MockStyleElement(data)

    def _element_to_dict(self, element: CodeElement) -> dict[str, Any]:
        """Convert generic CodeElement to dictionary"""
        return element_to_dict(element)


class HtmlJsonFormatter(IFormatter):
    """JSON formatter specifically for HTML elements"""

    @staticmethod
    def get_format_name() -> str:
        return "html_json"

    def format(self, elements: list[CodeElement]) -> str:
        """Format HTML elements as JSON with hierarchy"""
        result = build_html_json_result(
            elements,
            self._markup_to_dict,
            self._style_to_dict,
            self._element_to_dict,
        )
        return json.dumps(result, indent=2, ensure_ascii=False)

    def _markup_to_dict(self, element: MarkupElement) -> dict[str, Any]:
        """把标记元素转成字典。子节点先算完，再装进父节点。"""
        results: list[dict[str, Any]] = []
        pending: list[tuple[MarkupElement, int | None]] = [(element, None)]
        while pending:
            current, count = pending.pop()
            if count is None:
                pending.append((current, len(current.children)))
                for child in reversed(current.children):
                    pending.append((child, None))
                continue
            children = results[-count:] if count else []
            if count:
                del results[-count:]
            results.append(
                {
                    "name": current.name,
                    "tag_name": current.tag_name,
                    "element_class": current.element_class,
                    "start_line": current.start_line,
                    "end_line": current.end_line,
                    "attributes": current.attributes,
                    "children_count": count,
                    "children": children,
                    "language": current.language,
                }
            )
        return results[-1]

    def _style_to_dict(self, element: StyleElement) -> dict[str, Any]:
        """Convert StyleElement to dictionary"""
        return {
            "name": element.name,
            "selector": element.selector,
            "element_class": element.element_class,
            "start_line": element.start_line,
            "end_line": element.end_line,
            "properties": element.properties,
            "language": element.language,
        }

    def _element_to_dict(self, element: CodeElement) -> dict[str, Any]:
        """Convert generic CodeElement to dictionary"""
        return {
            "name": element.name,
            "type": getattr(element, "element_type", "unknown"),
            "start_line": element.start_line,
            "end_line": element.end_line,
            "language": element.language,
        }


# HTML formatters are registered via formatter_registry.py
# to avoid duplicate registration warnings
