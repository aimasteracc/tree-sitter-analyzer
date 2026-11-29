"""Java 类型引用边：类型位置、对象创建、类字面量。

#2002：这些用法不是调用边。索引时写入 ``references``，查询走索引，
不在查询时扫整仓源码。
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

# 与 synapse Java 包行的 local_name 相同，避免另建一列。
_PACKAGE_MARKER = "\x00package"
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TYPE_REF_KEY = "java_type_refs"
_CHUNK = 900
# 占位符只有 ``?``，类名通过参数绑定。
_REF_PREFIX = (
    "SELECT file_path, callee_name, metadata FROM edges "
    "WHERE kind = 'references' AND callee_name IN ("
)
_REF_SUFFIX = ") AND file_path != ?"
_BODY_NODES = frozenset(
    {"class_body", "interface_body", "enum_body", "constructor_body"}
)


def collect_java_type_references(tree: Any, source: str) -> list[dict[str, Any]]:
    """收集一棵 Java 语法树上的类型引用。

    类名声明是 ``identifier``，因此每个 ``type_identifier`` 都是使用点。
    ``reference_kind`` 为 ``type`` / ``object_creation`` / ``class_literal``。
    """
    root = getattr(tree, "root_node", None)
    if root is None:
        return []
    found: list[dict[str, Any]] = []
    stack = [root]
    while stack:
        node = stack.pop()
        children = getattr(node, "children", None) or []
        stack.extend(reversed(children))
        if getattr(node, "type", None) != "type_identifier":
            continue
        if _declared_type_parameter(node):
            continue
        name = _text(node, source)
        if name in _type_parameter_names(node, source):
            continue
        if not _NAME.match(name):
            continue
        point = getattr(node, "start_point", None)
        if point is None:
            continue
        found.append(
            {
                "name": name,
                "line": int(point[0]) + 1,
                "column": int(point[1]),
                "reference_kind": _reference_kind(node),
                "enclosing": _enclosing(node, source),
                "qualifier": _qualifier(node, source),
            }
        )
    return found


def store_java_type_references(symbols: dict[str, Any], tree: Any, source: str) -> None:
    """把类型引用挂到符号 JSON，供写边时读取。"""
    refs = collect_java_type_references(tree, source)
    if refs:
        symbols[_TYPE_REF_KEY] = refs


def reference_edges(rel_path: str, symbols: dict[str, Any]) -> list[Any]:
    """由 ``java_type_refs`` 生成 ``references`` 边。同一行的不同列不合并。"""
    refs = symbols.get(_TYPE_REF_KEY) or []
    if not refs:
        return []
    from .graph.edge_store import Edge, EdgeKind, class_node, symbol_node

    edges: list[Any] = []
    for ref in refs:
        name = str(ref.get("name") or "")
        if not name:
            continue
        line = int(ref.get("line") or 0)
        column = int(ref.get("column") or 0)
        kind = str(ref.get("reference_kind") or "type")
        edges.append(
            Edge(
                symbol_node(rel_path, f"r{column}", line),
                class_node(name),
                EdgeKind.REFERENCES,
                line,
                metadata={
                    "language": "java",
                    "caller_line": line,
                    "callee_name": name,
                    "callee_full": _callee_full(kind, name),
                    "reference_kind": kind,
                    "column": column,
                    "enclosing": str(ref.get("enclosing") or ""),
                    "qualifier": str(ref.get("qualifier") or ""),
                    "callee_resolution": "unknown",
                    "callee_resolved_file": "",
                },
            )
        )
    return edges


def load_reference_sites(conn: sqlite3.Connection, symbol: str) -> list[dict[str, Any]]:
    """按简单名读取已索引的 Java 类型引用。"""
    rows = conn.execute(
        "SELECT file_path, caller_line, line, callee_name, language, metadata "
        "FROM edges WHERE kind = 'references' AND callee_name = ?",
        (symbol,),
    ).fetchall()
    sites: list[dict[str, Any]] = []
    for row in rows:
        meta = _meta(row["metadata"])
        kind = str(meta.get("reference_kind") or "type")
        line = int(row["caller_line"] or row["line"] or 0)
        sites.append(
            {
                "file": str(row["file_path"] or ""),
                "line": line,
                "column": int(meta.get("column") or 0),
                "name": str(row["callee_name"] or symbol),
                "enclosing": str(meta.get("enclosing") or ""),
                "reference_type": kind,
                "qualifier": str(meta.get("qualifier") or ""),
                "language": str(row["language"] or meta.get("language") or "java"),
            }
        )
    sites.sort(
        key=lambda item: (
            item["file"],
            item["line"],
            item["column"],
            item["reference_type"],
        )
    )
    return sites


def resolved_reference_files(
    conn: sqlite3.Connection, def_file: str, class_names: list[str]
) -> list[str]:
    """其它文件里、能解析到 ``def_file`` 中类的类型引用所在文件。

    定义文件本身不算依赖。未解析的简单名不回退成全库同名匹配。
    """
    names = [name for name in class_names if name]
    if not names:
        return []
    try:
        rows = _reference_rows(conn, names, def_file)
    except sqlite3.OperationalError:
        return []
    owners: dict[str, dict[str, str]] = {}
    packages: dict[str, str] = {}
    files: set[str] = set()
    for row in rows:
        name = str(row["callee_name"] or "")
        ref_file = str(row["file_path"] or "")
        if not name or not ref_file:
            continue
        if name not in owners:
            owners[name] = _unique_owners(conn, name, packages)
        qualifier = str(_meta(row["metadata"]).get("qualifier") or "")
        if _resolves(conn, ref_file, name, qualifier, def_file, owners[name], packages):
            files.add(ref_file)
    return sorted(files)


def merge_lineage_references(
    references: list[dict[str, Any]], project_root: str, symbol: str
) -> list[dict[str, Any]]:
    """把索引中的类型引用并进 lineage，并去掉已被对象创建边覆盖的 ``new`` 调用点。"""
    bare = symbol.rsplit(".", 1)[-1]
    try:
        from .ast_cache import ASTCache
        from .cache.fingerprint import is_ast_index_stale

        # 与 _enrich_references_with_callers 相同：过期索引不并入缓存引用。
        if is_ast_index_stale(project_root):
            return references
        cache = ASTCache(project_root)
    except (OSError, sqlite3.Error, ValueError):
        return references
    try:
        sites = load_reference_sites(cache.get_conn(), bare)
    except sqlite3.OperationalError:
        return references
    finally:
        cache.close()
    if not sites:
        return references
    creation_lines = {
        (site["file"], site["line"])
        for site in sites
        if site["reference_type"] == "object_creation"
    }
    kept: list[dict[str, Any]] = []
    for ref in references:
        line = int(ref.get("start_line") or 0)
        covered = (ref.get("file"), line) in creation_lines
        if ref.get("type") == "call_site" and covered:
            # #2002：new 已由 object_creation 引用表示，避免和调用边各算一次。
            continue
        kept.append(ref)
    seen = {
        (
            ref.get("file"),
            int(ref.get("start_line") or 0),
            ref.get("type"),
            int(ref.get("column") or -1),
        )
        for ref in kept
    }
    for site in sites:
        key = (site["file"], site["line"], site["reference_type"], site["column"])
        if key in seen:
            continue
        seen.add(key)
        kept.append(
            {
                "name": site["enclosing"] or site["name"],
                "type": site["reference_type"],
                "file": site["file"],
                "start_line": site["line"],
                "end_line": site["line"],
                "column": site["column"],
                "role": "reference",
            }
        )
    return kept


def _reference_kind(node: Any) -> str:
    """区分普通类型、``new`` 的构造类型，以及 ``X.class``。"""
    current = getattr(node, "parent", None)
    while current is not None:
        if current.type == "class_literal":
            return "class_literal"
        if current.type in _BODY_NODES:
            return "type"
        if current.type == "object_creation_expression":
            type_node = current.child_by_field_name("type")
            if (
                type_node is not None
                and _contains(type_node, node)
                and not _in_type_arguments(node, type_node)
            ):
                return "object_creation"
            return "type"
        current = getattr(current, "parent", None)
    return "type"


_TYPE_PARAM_OWNERS = frozenset(
    {
        "class_declaration",
        "interface_declaration",
        "record_declaration",
        "method_declaration",
        "constructor_declaration",
    }
)


def _type_parameter_names(node: Any, source: str) -> set[str]:
    """外层类和方法声明的类型参数名。这些使用点不是具体类引用。"""
    names: set[str] = set()
    current = getattr(node, "parent", None)
    while current is not None:
        if getattr(current, "type", None) in _TYPE_PARAM_OWNERS:
            params = current.child_by_field_name("type_parameters")
            for child in getattr(params, "children", None) or []:
                if getattr(child, "type", None) != "type_parameter":
                    continue
                name_node = child.child_by_field_name("name")
                if name_node is None:
                    # tree-sitter-java 的类型参数名没有 name 字段，取第一个类型标识。
                    for grandchild in getattr(child, "children", None) or []:
                        if getattr(grandchild, "type", None) == "type_identifier":
                            name_node = grandchild
                            break
                if name_node is None:
                    continue
                text = _text(name_node, source)
                if text:
                    names.add(text)
        current = getattr(current, "parent", None)
    return names


def _declared_type_parameter(node: Any) -> bool:
    parent = getattr(node, "parent", None)
    return parent is not None and parent.type == "type_parameter"


def _contains(root: Any, node: Any) -> bool:
    current = node
    while current is not None:
        if current == root:
            return True
        current = getattr(current, "parent", None)
    return False


def _in_type_arguments(node: Any, stop: Any) -> bool:
    current = getattr(node, "parent", None)
    while current is not None and current != stop:
        if current.type == "type_arguments":
            return True
        current = getattr(current, "parent", None)
    return False


def _enclosing(node: Any, source: str) -> str:
    current = getattr(node, "parent", None)
    while current is not None:
        if current.type in {"method_declaration", "constructor_declaration"}:
            name = current.child_by_field_name("name")
            if name is not None:
                return _text(name, source)
        current = getattr(current, "parent", None)
    return ""


def _qualifier(node: Any, source: str) -> str:
    parent = getattr(node, "parent", None)
    if parent is None or parent.type != "scoped_type_identifier":
        return ""
    scope = parent.child_by_field_name("scope")
    if scope is None:
        return ""
    return _text(scope, source)


def _callee_full(kind: str, name: str) -> str:
    if kind == "object_creation":
        return f"new {name}"
    if kind == "class_literal":
        return f"{name}.class"
    return name


def _text(node: Any, source: str) -> str:
    """按 tree-sitter 的 UTF-8 字节偏移取文本，不能用 Python 字符下标。"""
    start = getattr(node, "start_byte", None)
    end = getattr(node, "end_byte", None)
    if isinstance(start, int) and isinstance(end, int) and 0 <= start <= end:
        if isinstance(source, str):
            raw = source.encode("utf-8")
            return raw[start:end].decode("utf-8", errors="replace")
        if isinstance(source, (bytes, bytearray)):
            return bytes(source[start:end]).decode("utf-8", errors="replace")
    raw = getattr(node, "text", None)
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        return raw
    return ""


def _meta(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        loaded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _reference_rows(
    conn: sqlite3.Connection, names: list[str], def_file: str
) -> list[Any]:
    rows: list[Any] = []
    for start in range(0, len(names), _CHUNK):
        part = names[start : start + _CHUNK]
        placeholders = ",".join("?" * len(part))
        # 占位符只有 ?，前后是固定 SQL，类名走参数绑定（B608）。
        rows.extend(
            conn.execute(
                _REF_PREFIX + placeholders + _REF_SUFFIX,
                (*part, def_file),
            ).fetchall()
        )
    return rows


def _unique_owners(
    conn: sqlite3.Connection, name: str, packages: dict[str, str]
) -> dict[str, str]:
    """同一包里唯一的同名类。重名则该包不建立绑定。"""
    try:
        class_rows = conn.execute(
            "SELECT file_path FROM ast_symbol_rows WHERE name = ? AND kind = 'class'",
            (name,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    by_package: dict[str, list[str]] = {}
    for row in class_rows:
        file_path = str(row["file_path"] or "")
        if not file_path:
            continue
        package = _java_package(conn, file_path, packages)
        by_package.setdefault(package, []).append(file_path)
    return {
        package: files[0] for package, files in by_package.items() if len(files) == 1
    }


def _resolves(
    conn: sqlite3.Connection,
    ref_file: str,
    name: str,
    qualifier: str,
    def_file: str,
    owners: dict[str, str],
    packages: dict[str, str],
) -> bool:
    if qualifier:
        return owners.get(qualifier) == def_file
    explicit = _explicit_package(conn, ref_file, name)
    if explicit is not None:
        return owners.get(explicit) == def_file
    own = _java_package(conn, ref_file, packages)
    own_owner = owners.get(own)
    if own_owner is not None:
        return own_owner == def_file
    starred = [
        owners[package]
        for package in _star_packages(conn, ref_file)
        if package in owners
    ]
    return len(starred) == 1 and starred[0] == def_file


def _java_package(
    conn: sqlite3.Connection, file_path: str, packages: dict[str, str]
) -> str:
    cached = packages.get(file_path)
    if cached is not None:
        return cached
    try:
        row = conn.execute(
            "SELECT module_path FROM ast_imports "
            "WHERE file_path = ? AND local_name = ?",
            (file_path, _PACKAGE_MARKER),
        ).fetchone()
    except sqlite3.OperationalError:
        packages[file_path] = ""
        return ""
    package = str(row["module_path"]) if row is not None else ""
    packages[file_path] = package
    return package


def _explicit_package(
    conn: sqlite3.Connection, file_path: str, name: str
) -> str | None:
    try:
        row = conn.execute(
            "SELECT module_path FROM ast_imports "
            "WHERE file_path = ? AND local_name = ? AND is_star = 0",
            (file_path, name),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    module = str(row["module_path"] or "")
    suffix = "." + name
    if module.endswith(suffix):
        return module[: -len(suffix)]
    return None


def _star_packages(conn: sqlite3.Connection, file_path: str) -> list[str]:
    try:
        rows = conn.execute(
            "SELECT module_path FROM ast_imports WHERE file_path = ? AND is_star = 1",
            (file_path,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [str(row["module_path"]) for row in rows if row["module_path"]]
