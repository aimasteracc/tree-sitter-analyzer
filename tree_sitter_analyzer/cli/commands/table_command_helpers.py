"""Helpers for table command data conversion."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ...constants import (
    ELEMENT_TYPE_CLASS,
    ELEMENT_TYPE_FUNCTION,
    ELEMENT_TYPE_IMPORT,
    ELEMENT_TYPE_PACKAGE,
    ELEMENT_TYPE_SQL_FUNCTION,
    ELEMENT_TYPE_SQL_INDEX,
    ELEMENT_TYPE_SQL_PROCEDURE,
    ELEMENT_TYPE_SQL_TABLE,
    ELEMENT_TYPE_SQL_TRIGGER,
    ELEMENT_TYPE_SQL_VIEW,
    ELEMENT_TYPE_VARIABLE,
    get_element_type,
)

TYPE_SUFFIX_LANGUAGES = {
    "python",
    "rust",
    "kotlin",
    "swift",
    "typescript",
    "ts",
    "scala",
    # JS has no type annotations; routing through the suffix path preserves
    # destructuring patterns (e.g. { x, y }) without mangling (#745).
    "javascript",
    "js",
    # Ruby has no type annotations; routing through the suffix path prevents
    # rfind-based mangling of default-valued params (`permissions = []` → #768).
    "ruby",
    "rb",
}

# Go params are name-before-type with a space separator and no colon:
# "n int64", "config *Config", "numbers ...int".
GO_LANGUAGES = {"go"}

PACKAGED_LANGUAGES = {"java", "kotlin", "scala", "csharp", "cpp", "c++"}
STRUCTURE_SQL_ELEMENT_TYPES = {
    ELEMENT_TYPE_SQL_TABLE,
    ELEMENT_TYPE_SQL_VIEW,
    ELEMENT_TYPE_SQL_PROCEDURE,
    ELEMENT_TYPE_SQL_FUNCTION,
    ELEMENT_TYPE_SQL_TRIGGER,
    ELEMENT_TYPE_SQL_INDEX,
}


@dataclass(frozen=True)
class StructureConverters:
    """Callable adapters used to preserve TableCommand conversion behavior."""

    class_element: Callable[[Any, int, str], dict[str, Any]]
    function_element: Callable[[Any, str], dict[str, Any]]
    variable_element: Callable[[Any, str], dict[str, Any]]
    import_element: Callable[[Any], dict[str, Any]]
    sql_element: Callable[[Any, str], dict[str, Any]]


def get_default_package_name(language: str) -> str:
    """Return the default package name for language-specific table output."""
    return "unknown" if language.lower() in PACKAGED_LANGUAGES else ""


def resolve_structure_package_name(analysis_result: Any, language: str) -> str:
    """Resolve the package name for table formatter structure output."""
    package_obj = getattr(analysis_result, "package", None)
    if package_obj and hasattr(package_obj, "name"):
        return str(package_obj.name)
    return get_default_package_name(language)


def collect_structure_elements(
    analysis_result: Any,
    language: str,
    package_name: str,
    converters: StructureConverters,
    report_error: Callable[[str], None],
) -> tuple[
    str,
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Collect classes, methods, fields, and imports for table structure output."""
    classes: list[dict[str, Any]] = []
    methods: list[dict[str, Any]] = []
    fields: list[dict[str, Any]] = []
    imports: list[dict[str, Any]] = []

    for index, element in enumerate(analysis_result.elements):
        try:
            package_name = _append_structure_element(
                element,
                index,
                language,
                package_name,
                converters,
                classes,
                methods,
                fields,
                imports,
            )
        except Exception as element_error:
            report_error(f"ERROR: Element {index} processing failed: {element_error}")

    return package_name, classes, methods, fields, imports


def build_structure_format(
    analysis_result: Any,
    package_name: str,
    classes: list[dict[str, Any]],
    methods: list[dict[str, Any]],
    fields: list[dict[str, Any]],
    imports: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the final table formatter structure payload."""
    return {
        "file_path": analysis_result.file_path,
        "language": analysis_result.language,
        "line_count": analysis_result.line_count,
        "package": {"name": package_name},
        "classes": classes,
        "methods": methods,
        "fields": fields,
        "imports": imports,
        "statistics": {
            "method_count": len(methods),
            "field_count": len(fields),
            "class_count": len(classes),
            "import_count": len(imports),
        },
    }


def process_parameters(params: Any, language: str) -> list[dict[str, str]]:
    """Process parameters based on language syntax."""
    if isinstance(params, str):
        return _process_string_parameters(params)
    if isinstance(params, list):
        return [_process_single_parameter(param, language) for param in params]
    return []


def _append_structure_element(
    element: Any,
    index: int,
    language: str,
    package_name: str,
    converters: StructureConverters,
    classes: list[dict[str, Any]],
    methods: list[dict[str, Any]],
    fields: list[dict[str, Any]],
    imports: list[dict[str, Any]],
) -> str:
    """Append one parsed element to the matching table structure collection."""
    element_type = get_element_type(element)
    if element_type == ELEMENT_TYPE_PACKAGE:
        return str(getattr(element, "name", None))
    if element_type == ELEMENT_TYPE_CLASS:
        classes.append(converters.class_element(element, index, language))
    elif element_type == ELEMENT_TYPE_FUNCTION:
        methods.append(converters.function_element(element, language))
    elif element_type == ELEMENT_TYPE_VARIABLE:
        fields.append(converters.variable_element(element, language))
    elif element_type == ELEMENT_TYPE_IMPORT:
        imports.append(converters.import_element(element))
    elif element_type in STRUCTURE_SQL_ELEMENT_TYPES:
        methods.append(converters.sql_element(element, language))
    return package_name


def _process_string_parameters(params: str) -> list[dict[str, str]]:
    """Split comma-delimited parameter text into Any-typed names."""
    if not params.strip():
        return []
    param_names = [param.strip() for param in params.split(",") if param.strip()]
    return [{"name": name, "type": "Any"} for name in param_names]


def _process_single_parameter(param: Any, language: str) -> dict[str, str]:
    """Process one parameter item from parser output."""
    if isinstance(param, dict):
        return param
    if not isinstance(param, str):
        return {"name": str(param), "type": "Any"}

    stripped = param.strip()
    lang = language.lower()
    if lang in GO_LANGUAGES:
        return _process_go_parameter(stripped)
    if lang in TYPE_SUFFIX_LANGUAGES:
        return _process_type_suffix_parameter(stripped)
    return _process_type_prefix_parameter(stripped)


def _process_go_parameter(param: str) -> dict[str, str]:
    """Process a Go parameter string: name-before-type, space-separated.

    Go syntax: ``n int64``, ``config *Config``, ``numbers ...int``.
    The name is the first whitespace-delimited token; everything after
    the first space is the type (handles multi-word types like ``[]byte``).
    """
    first_space = param.find(" ")
    if first_space == -1:
        # No space — bare name with no type (unnamed parameter or type-only)
        return {"name": param, "type": "Any"}
    name = param[:first_space].strip()
    param_type = param[first_space + 1 :].strip()
    if not name or not param_type:
        return {"name": param, "type": "Any"}
    return {"name": name, "type": param_type}


def _process_type_suffix_parameter(param: str) -> dict[str, str]:
    """Process name-first parameter syntax, such as Python or TypeScript."""
    # Strip `= default` when the `=` appears before any type annotation (`:`).
    # This handles Ruby `permissions = []` → name="permissions" (#768) and
    # Python bare-name defaults like `limit = 10`.
    colon_idx = param.find(":")
    eq_idx = param.find("=")
    if eq_idx != -1 and (colon_idx == -1 or eq_idx < colon_idx):
        param = param[:eq_idx].strip()
    if ":" not in param:
        return {"name": param, "type": "Any"}
    name, param_type = param.split(":", 1)
    return {"name": name.strip(), "type": param_type.strip() or "Any"}


def _process_type_prefix_parameter(param: str) -> dict[str, str]:
    """Process type-first parameter syntax, such as Java."""
    # JS-style object destructuring arrives here for non-JS languages that share
    # parameter-string processing; no type-prefix language uses { at the start
    # of a parameter string, so this guard is universally safe (#745).
    # NOTE: [ is intentionally NOT guarded — C# attributes ([FromBody], etc.)
    # and C++ attributes ([[maybe_unused]]) must be parsed as type-prefix strings.
    if param.startswith("{"):
        return {"name": param, "type": ""}
    last_space_idx = param.rfind(" ")
    if last_space_idx == -1:
        return {"name": param, "type": "Any"}

    param_type = param[:last_space_idx].strip()
    param_name = param[last_space_idx + 1 :].strip()
    if not param_type or not param_name:
        return {"name": param, "type": "Any"}
    return {"name": param_name, "type": param_type}


def _tree_is_only_an_error(root: Any) -> bool:
    """整棵树没有成功的构造，只剩错误或注释。"""
    saw_error = False
    for child in getattr(root, "children", []) or []:
        kind = getattr(child, "type", "")
        if getattr(child, "is_missing", False) or kind == "ERROR":
            saw_error = True
            continue
        if "comment" in kind:
            continue
        return False
    return saw_error and bool(getattr(root, "has_error", False))


def parse_error_notice(source_code: str, language: str) -> str:
    """#1976：文件本身没解析出任何构造时，表格正文要写出 parse error。

    语法树里夹杂的 ERROR 节点不够：CSS/SQL 样例仍能抽出表格，不能当成整文件语法错误。
    """
    if not isinstance(source_code, str) or not source_code or not language:
        return ""
    from ...core.parser import Parser

    parsed = Parser().parse_code(source_code, language)
    tree = parsed.tree
    root = getattr(tree, "root_node", None) if tree is not None else None
    if root is not None and _tree_is_only_an_error(root):
        return "Parse error: the file has a syntax error.\n"
    return ""
