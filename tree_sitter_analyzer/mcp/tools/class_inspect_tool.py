#!/usr/bin/env python3
"""
Class Inspect MCP Tool — full class contract inspection.

Reports for a single class:
- extends: direct base class names
- fields: class-level attributes and self.* instance attributes (with visibility)
- methods: direct class-body functions only (closures excluded), with visibility
           and override detection
- inherited_methods: 项目内整条父类链上的方法（同名取最近定义）

Visibility convention (Python):
  __name (dunder)  → private
  _name            → protected
  name             → public
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from typing import Any

from ...ast_cache import ASTCache
from ...class_hierarchy import ClassHierarchy
from ...utils import setup_logger
from .base_tool import BaseMCPTool

logger = setup_logger(__name__)

# Regex patterns for Python field extraction from source text
# Class-level attribute: <identifier>: ... = ... OR <UPPER_IDENT> = ... at class body
_CLS_ATTR_RE = re.compile(
    r"^    ([A-Za-z_]\w*)(?:\s*:\s*[^=\n]+)?\s*=\s*",
    re.MULTILINE,
)
# Instance attribute in __init__: self.<name> = ...
_SELF_ATTR_RE = re.compile(
    r"^\s+self\.([A-Za-z_]\w*)\s*=\s*",
    re.MULTILINE,
)


def _compute_visibility(name: str) -> str:
    """Derive Python visibility from name convention.

    __name (two leading underscores, no trailing)  → private
    _name  (one leading underscore)                → protected
    otherwise                                      → public

    Note: dunder methods (__init__, __str__) are considered public by
    Python convention, even though they start with double underscores on
    both sides. We treat them as public here because they ARE part of the
    public interface.
    """
    if name.startswith("__") and name.endswith("__"):
        # dunder / special method — public by Python convention
        return "public"
    if name.startswith("__"):
        return "private"
    if name.startswith("_"):
        return "protected"
    return "public"


def _filter_closures(
    raw_methods: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Remove closures — functions whose line range is fully contained within
    another method's line range in the same file.

    Algorithm: for each method m, if there exists another method `outer`
    (same file) where outer.line <= m.line and outer.end_line >= m.end_line
    and outer != m, then m is a closure/nested function and is excluded.
    """
    result: list[dict[str, Any]] = []
    for i, m in enumerate(raw_methods):
        m_file = m["file"]
        m_start = m["line"]
        m_end = m["end_line"]
        is_closure = False
        for j, outer in enumerate(raw_methods):
            if i == j:
                continue
            if outer["file"] != m_file:
                continue
            # m is fully inside outer
            if outer["line"] <= m_start and outer["end_line"] >= m_end:
                is_closure = True
                break
        if not is_closure:
            result.append(m)
    return result


def _extract_fields_from_source(
    source: str,
    class_name: str,
    class_start: int,
    class_end: int,
) -> list[dict[str, Any]]:
    """Extract class-level and instance attributes from source text.

    Scans the class body (lines class_start..class_end) for:
    1. Class-level assignments at 4-space indent: ``name = ...``
    2. Self-assignments anywhere in the class body: ``self.name = ...``
       (not just __init__ — e.g. BaseMCPTool delegates its attribute
       writes to ``_apply_project_root``, the very repro of issue #455)

    Returns a list of field dicts: {name, line, visibility, kind}
    where kind is "class" or "instance".
    """
    lines = source.splitlines()
    class_lines = lines[class_start - 1 : class_end]

    fields: list[dict[str, Any]] = []
    seen: set[str] = set()

    # 1. Class-level attributes: lines at indent == 4, assignment, not starting with def/class/@
    for rel_i, line in enumerate(class_lines):
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if indent != 4:
            continue
        if (
            stripped.startswith("def ")
            or stripped.startswith("class ")
            or stripped.startswith("@")
        ):
            continue
        if stripped.startswith("#"):
            continue
        # Match: name = ... / name: type = ... / annotation-only name: type
        # (dataclass / Pydantic required fields have no default value)
        m = re.match(
            r"([A-Za-z_]\w*)(?:\s*:\s*[^=\n]+?)?\s*=\s*[^=]", stripped
        ) or re.match(r"([A-Za-z_]\w*)\s*:\s*[^=\n]+$", stripped)
        if m and not m.group(1).startswith("__"):
            # Skip dunder class attributes (likely __slots__, __doc__ etc)
            attr_name = m.group(1)
            if attr_name not in seen:
                seen.add(attr_name)
                abs_line = class_start + rel_i
                fields.append(
                    {
                        "name": attr_name,
                        "line": abs_line,
                        "visibility": _compute_visibility(attr_name),
                        "kind": "class",
                    }
                )

    # 2. Instance attributes: self.x = ... anywhere in the class body
    # (annotated assignments ``self.x: T = ...`` included)
    for rel_i, line in enumerate(class_lines):
        m = re.match(r"\s+self\.([A-Za-z_]\w*)(?:\s*:\s*[^=\n]+)?\s*=\s*", line)
        if m:
            attr_name = m.group(1)
            if attr_name not in seen:
                seen.add(attr_name)
                abs_line = class_start + rel_i
                fields.append(
                    {
                        "name": attr_name,
                        "line": abs_line,
                        "visibility": _compute_visibility(attr_name),
                        "kind": "instance",
                    }
                )

    fields.sort(key=lambda f: f["line"])
    return fields


_JAVA_FIELD_RE = re.compile(
    r"^(?:(?P<mods>(?:(?:public|protected|private|static|final|transient|"
    r"volatile|synchronized|native|strictfp)\s+)+))?"
    r"(?P<type>[\w.]+(?:\s*<[^;]*>)?(?:\s*\[\s*\])*)"
    r"\s+(?P<name>[A-Za-z_$][\w$]*)"
    r"\s*(?:=.*)?;\s*$"
)
_JAVA_OVERRIDE_RE = re.compile(r"@(?:java\.lang\.)?Override\b")


def _java_code_of_line(line: str) -> str:
    """一行的代码部分：去掉 ``//`` 和单行 ``/* */`` 注释，字符串与字符字面量只留引号。

    注释和字符串里的 ``//``、``;``、``{``、``@Override`` 都不是代码（本 PR 的
    Codex 评审）。跨行的块注释和文本块不在这里处理。
    """
    out: list[str] = []
    quote: str | None = None
    escaped = False
    index = 0
    length = len(line)
    while index < length:
        ch = line[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                out.append(quote)
                quote = None
            index += 1
            continue
        if line.startswith("//", index):
            break
        if line.startswith("/*", index):
            end = line.find("*/", index + 2)
            if end == -1:
                break
            out.append(" ")
            index = end + 2
            continue
        if ch in "\"'":
            quote = ch
        out.append(ch)
        index += 1
    return "".join(out)


def _java_signature_text(
    source_lines: list[str], start_line: int, end_line: int
) -> str:
    """方法从 start_line 起到方法体 ``{``（或 ``;``）为止的声明文本，已去掉注释和字符串内容。"""
    last = min(len(source_lines), max(start_line, end_line))
    parts: list[str] = []
    paren = 0
    for line in source_lines[start_line - 1 : last]:
        for ch in _java_code_of_line(line):
            if ch == "(":
                paren += 1
            elif ch == ")":
                paren = max(0, paren - 1)
            elif paren == 0 and ch in "{;":
                return "".join(parts)
            parts.append(ch)
        parts.append(" ")
    return "".join(parts)


def _java_method_has_override(
    source_lines: list[str], start_line: int, end_line: int
) -> bool:
    """声明头带 @Override 就是覆写，不要求父方法已经进索引。

    只看方法体之前的声明头：方法体里匿名类的 @Override、注释或字符串里的
    ``@Override`` 都不算在当前方法头上。
    """
    if start_line <= 0:
        return False
    signature = _java_signature_text(source_lines, start_line, end_line)
    return bool(_JAVA_OVERRIDE_RE.search(signature))


def _c3_merge(sequences: list[list[str]]) -> list[str] | None:
    """C3 合并；没有合法表头（层次不一致）时返回 None。"""
    merged: list[str] = []
    pending = [list(sequence) for sequence in sequences if sequence]
    while pending:
        for sequence in pending:
            head = sequence[0]
            if not any(head in other[1:] for other in pending):
                break
        else:
            return None
        merged.append(head)
        pending = [
            [item for item in sequence if item != head]
            for sequence in pending
            if any(item != head for item in sequence)
        ]
    return merged


def _declared_bases(classes: Any, name: str, file: str | None) -> list[str]:
    """类在声明里列出的基类，保持声明顺序。

    边存储把父类名排序后放进 ``ClassHierarchy._parent_map``，声明顺序只剩
    ``ClassInfo.parents`` 还保留；同名类按文件区分，分不出时取第一个。
    """
    infos = classes.get(name) or []
    for info in infos:
        if file and info.file == file:
            return list(info.parents)
    return list(infos[0].parents) if infos else []


def _c3_ancestor_names(
    bases_of: Callable[[str], list[str]],
    is_known: Callable[[str], bool],
    class_name: str,
) -> list[str] | None:
    """项目内已知类的 C3 线性化祖先顺序（不含自己）。

    索引外的基类当作叶子：它没有已索引的方法，只参与排序。层次不一致或成环时
    返回 None，由调用方退回广度优先顺序。
    """
    linearized: dict[str, list[str] | None] = {}

    def resolved_bases(name: str) -> list[str]:
        return [
            parent if is_known(parent) else parent.rsplit(".", 1)[-1]
            for parent in bases_of(name)
        ]

    def linearize(name: str, stack: tuple[str, ...]) -> list[str] | None:
        """完整线性化 ``[name, *ancestors]``。索外类是叶子，环用显式栈判。"""
        frames: list[list[Any]] = []

        def start(current: str, chain: tuple[str, ...]) -> list[str] | None | object:
            if current in linearized:
                return linearized[current]
            if not is_known(current):
                return [current]
            if current in chain:
                return None
            frames.append(
                [current, chain, resolved_bases(current), 0, []]
            )
            return _PENDING

        _PENDING = object()
        started = start(name, stack)
        if started is not _PENDING:
            return started  # type: ignore[return-value]
        while frames:
            current, chain, bases, index, sequences = frames[-1]
            if index >= len(bases):
                frames.pop()
                if any(sequence is None for sequence in sequences):
                    merged = None
                else:
                    merged = _c3_merge(
                        [list(sequence) for sequence in sequences if sequence is not None]
                        + [bases]
                    )
                linearized[current] = None if merged is None else [current] + merged
                if not frames:
                    return linearized[current]
                frames[-1][4].append(linearized[current])
                frames[-1][3] += 1
                continue
            child = start(bases[index], chain + (current,))
            if child is _PENDING:
                continue
            sequences.append(child)
            frames[-1][3] += 1
        return linearized.get(name)

    order = linearize(class_name, ())
    return None if order is None else order[1:]


def _java_brace_delta(line: str) -> int:
    """统计一行里不在字符串或行注释中的花括号增减。"""
    delta = 0
    quote: str | None = None
    escaped = False
    index = 0
    while index < len(line):
        ch = line[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            index += 1
            continue
        if line.startswith("//", index):
            break
        if ch in "\"'":
            quote = ch
        elif ch == "{":
            delta += 1
        elif ch == "}":
            delta -= 1
        index += 1
    return delta


def _drop_leading_annotations(text: str) -> str:
    """去掉字段声明前面的 Java 注解。"""
    rest = text.strip()
    while rest.startswith("@"):
        end = 1
        while end < len(rest) and (rest[end].isalnum() or rest[end] in "._$"):
            end += 1
        if end == 1:
            break
        if end < len(rest) and rest[end] == "(":
            depth = 0
            closed = False
            for index in range(end, len(rest)):
                ch = rest[index]
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        end = index + 1
                        closed = True
                        break
            if not closed:
                break
        rest = rest[end:].strip()
    return rest


def _java_visibility(mods: str) -> str:
    if re.search(r"\bprivate\b", mods):
        return "private"
    if re.search(r"\bprotected\b", mods):
        return "protected"
    if re.search(r"\bpublic\b", mods):
        return "public"
    return "package"


def _java_field_dict(line: str, abs_line: int) -> dict[str, Any] | None:
    # 注释和字符串里的 // 不是注释边界；初始化字符串里的 ; 由正则的 .* 吸收。
    code = _drop_leading_annotations(_java_code_of_line(line).strip())
    match = _JAVA_FIELD_RE.match(code)
    if match is None:
        return None
    mods = match.group("mods") or ""
    return {
        "name": match.group("name"),
        "type": " ".join(match.group("type").split()),
        "line": abs_line,
        "visibility": _java_visibility(mods),
        "kind": "class" if re.search(r"\bstatic\b", mods) else "instance",
    }


def _extract_java_fields_from_source(
    source: str,
    class_start: int,
    class_end: int,
) -> list[dict[str, Any]]:
    """提取 Java 类体一层的字段，不把方法里的局部变量算进去。"""
    lines = source.splitlines()
    class_lines = lines[class_start - 1 : class_end]
    fields: list[dict[str, Any]] = []
    seen: set[str] = set()
    depth = 0
    for rel_i, line in enumerate(class_lines):
        if depth == 1:
            field = _java_field_dict(line, class_start + rel_i)
            if field is not None and field["name"] not in seen:
                seen.add(field["name"])
                fields.append(field)
        depth += _java_brace_delta(line)
    return fields


def _methods_declared_by(
    rows: list[Any], ancestor_names: set[str]
) -> dict[str, list[str]]:
    """按源码行序收集各类已索引方法，同类同名只留第一次。"""
    grouped: dict[str, list[tuple[int, int, str]]] = {}
    for row in rows:
        try:
            symbols = json.loads(row["symbols_json"])
        except (json.JSONDecodeError, TypeError, KeyError):
            continue
        for sym in symbols.get("symbols", []):
            if sym.get("kind") not in ("function", "method"):
                continue
            owner = sym.get("class")
            if owner not in ancestor_names:
                continue
            bucket = grouped.setdefault(owner, [])
            bucket.append(
                (int(sym.get("line") or 0), len(bucket), str(sym.get("name") or ""))
            )
    ordered: dict[str, list[str]] = {}
    for owner, items in grouped.items():
        names: list[str] = []
        seen: set[str] = set()
        for _line, _index, name in sorted(items):
            if not name or name in seen:
                continue
            seen.add(name)
            names.append(name)
        ordered[owner] = names
    return ordered


# Decorator patterns that mark a method as abstract in Python.
_ABSTRACTMETHOD_PATTERN = re.compile(r"^\s*@(?:abc\.)?abstractmethod\s*$")


def _is_method_abstract(source_lines: list[str], def_line_1indexed: int) -> bool:
    """Return True if the line immediately before *def_line_1indexed* is ``@abstractmethod``.

    *def_line_1indexed* is the 1-based line number of the ``def`` keyword.
    Looks at the preceding line (and up to 3 lines back to handle stacked
    decorators like ``@property`` + ``@abstractmethod``).

    Falls back to False when the line is out of range or no match is found.
    """
    # Convert to 0-based index
    def_idx = def_line_1indexed - 1
    # Scan up to 4 preceding lines (covers stacked decorators)
    for offset in range(1, 5):
        check_idx = def_idx - offset
        if check_idx < 0:
            break
        line = source_lines[check_idx]
        stripped = line.strip()
        # Blank lines and comments may sit between stacked decorators and the
        # def (Codex P2 on #665) — skip them, keep scanning upward.
        if not stripped or stripped.startswith("#"):
            continue
        if _ABSTRACTMETHOD_PATTERN.match(line):
            return True
        # A non-decorator, non-blank, non-comment line ends the decorator block.
        if not stripped.startswith("@"):
            break
    return False


def _read_source_lines(file_path: str, project_root: str) -> list[str]:
    """Read and return source lines for *file_path*, resolved against *project_root*.

    Returns [] on any IO error so callers can safely fall back.
    """
    abs_path = (
        file_path if os.path.isabs(file_path) else os.path.join(project_root, file_path)
    )
    try:
        with open(abs_path, encoding="utf-8", errors="replace") as fh:
            return fh.readlines()
    except OSError:
        return []


class ClassInspectTool(BaseMCPTool):
    """Inspect a single class: fields, methods (no closures), visibility, extends."""

    def get_tool_definition(self) -> dict[str, Any]:
        return {
            "name": "codegraph_class_inspect",
            "description": (
                "Detailed class inspection: fields (class-level + instance), "
                "methods (direct only — closures excluded), visibility for each, "
                "base classes (extends), and inherited methods from the full "
                "in-project ancestor chain when resolvable. "
                "Requires ast_cache index to be built first."
            ),
            "inputSchema": self.get_tool_schema(),
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        }

    def get_tool_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "class_name": {
                    "type": "string",
                    "description": "Name of the class to inspect",
                },
                "output_format": {
                    "type": "string",
                    "enum": ["json"],
                    "description": "Output format: JSON.",
                    "default": "json",
                },
            },
            "required": ["class_name"],
            "additionalProperties": False,
        }

    def validate_arguments(self, arguments: dict[str, Any]) -> bool:
        if not arguments.get("class_name"):
            raise ValueError("class_name is required")
        return True

    def _get_cache(self) -> ASTCache:
        if not self.project_root:
            raise ValueError("Project root not set. Call set_project_path first.")
        return ASTCache(self.project_root)

    def _collect_class_info(
        self, cache: ASTCache, class_name: str
    ) -> dict[str, Any] | None:
        """Return the raw class symbol dict for class_name (first match)."""
        try:
            conn = cache.get_conn()
            rows = conn.execute(
                "SELECT file_path, symbols_json FROM ast_index ORDER BY file_path"
            ).fetchall()
        except Exception:
            return None

        for row in rows:
            try:
                symbols = json.loads(row["symbols_json"])
            except (json.JSONDecodeError, TypeError):
                continue
            for sym in symbols.get("symbols", []):
                if sym.get("kind") == "class" and sym.get("name") == class_name:
                    return {
                        "file": row["file_path"],
                        "line": sym.get("line", 0),
                        "end_line": sym.get("end_line", 0),
                        "parents": sym.get("parents", []),
                    }
        return None

    def _collect_raw_methods(
        self,
        cache: ASTCache,
        class_name: str,
        file_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return method/function symbols whose enclosing class is class_name.

        When *file_path* is given only symbols from that file are returned,
        preventing same-named classes in different files from being merged
        (issue #660).

        This includes closures — caller is responsible for filtering via
        :func:`_filter_closures`.
        """
        try:
            conn = cache.get_conn()
            rows = conn.execute(
                "SELECT file_path, symbols_json FROM ast_index ORDER BY file_path"
            ).fetchall()
        except Exception:
            return []

        methods: list[dict[str, Any]] = []
        for row in rows:
            # When a file_path scope is requested, skip other files.
            if file_path is not None and row["file_path"] != file_path:
                continue
            try:
                symbols = json.loads(row["symbols_json"])
            except (json.JSONDecodeError, TypeError):
                continue
            for sym in symbols.get("symbols", []):
                if sym.get("kind") not in ("function", "method"):
                    continue
                if sym.get("class") != class_name:
                    continue
                methods.append(
                    {
                        "name": sym.get("name", ""),
                        "line": sym.get("line", 0),
                        "end_line": sym.get("end_line", 0),
                        "file": row["file_path"],
                    }
                )
        methods.sort(key=lambda m: (m["file"], m["line"]))
        return methods

    def _parent_method_names(
        self, hierarchy: ClassHierarchy, class_name: str, cache: ASTCache
    ) -> set[str]:
        """Collect method names defined in any ancestor of class_name."""
        ancestors = hierarchy.superclasses_of(class_name)
        ancestor_names = {a["name"] for a in ancestors}
        if not ancestor_names:
            return set()

        try:
            conn = cache.get_conn()
            rows = conn.execute("SELECT symbols_json FROM ast_index").fetchall()
        except Exception:
            return set()

        parent_methods: set[str] = set()
        for row in rows:
            try:
                symbols = json.loads(row["symbols_json"])
            except (json.JSONDecodeError, TypeError):
                continue
            for sym in symbols.get("symbols", []):
                if sym.get("kind") not in ("function", "method"):
                    continue
                if sym.get("class") in ancestor_names:
                    parent_methods.add(sym["name"])
        return parent_methods

    def _ancestor_names(
        self,
        hierarchy: ClassHierarchy,
        class_name: str,
        python: bool,
        class_file: str | None = None,
    ) -> list[str]:
        """祖先类名顺序。Python 按 C3 MRO，其他语言沿用层次给的广度优先顺序。

        广度优先不是 Python 的方法解析顺序：``Child(Left, Right)``、``Left(Root)``
        时 ``Child.run`` 来自 ``Root``，广度优先却先遇到 ``Right``（本 PR 的 Codex 评审）。
        """
        ancestors = hierarchy.superclasses_of(class_name)
        names = [str(ancestor["name"]) for ancestor in ancestors]
        if not python or not names:
            return names
        classes = hierarchy._classes  # noqa: SLF001
        files = {str(ancestor["name"]): ancestor.get("file") for ancestor in ancestors}
        files[class_name] = class_file
        ordered = _c3_ancestor_names(
            lambda name: _declared_bases(classes, name, files.get(name)),
            lambda name: name in classes,
            class_name,
        )
        if ordered is None:
            return names
        position = {name: index for index, name in enumerate(ordered)}
        return sorted(names, key=lambda name: position.get(name, len(position)))

    def _find_override_source(
        self,
        hierarchy: ClassHierarchy,
        class_name: str,
        method_name: str,
        cache: ASTCache,
        python: bool = False,
        class_file: str | None = None,
    ) -> str | None:
        """Return the name of the ancestor class that first defines method_name."""
        ancestor_names = self._ancestor_names(hierarchy, class_name, python, class_file)
        if not ancestor_names:
            return None

        try:
            conn = cache.get_conn()
            rows = conn.execute("SELECT symbols_json FROM ast_index").fetchall()
        except Exception:
            return None

        ancestor_methods: dict[str, set[str]] = {}
        for row in rows:
            try:
                symbols = json.loads(row["symbols_json"])
            except (json.JSONDecodeError, TypeError):
                continue
            for sym in symbols.get("symbols", []):
                if sym.get("kind") not in ("function", "method"):
                    continue
                cls = sym.get("class")
                if cls in ancestor_names:
                    ancestor_methods.setdefault(cls, set()).add(sym["name"])

        for ancestor in ancestor_names:
            if method_name in ancestor_methods.get(ancestor, set()):
                return str(ancestor)
        return None

    def _collect_fields(
        self,
        cache: ASTCache,
        class_info: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Extract class-level and instance fields by scanning source.

        Falls back to [] when the file cannot be read.
        """
        file_path: str = class_info["file"]
        class_start: int = class_info["line"]
        class_end: int = class_info["end_line"]

        # Resolve to absolute path
        project_root = self.project_root or ""
        abs_path = (
            file_path
            if os.path.isabs(file_path)
            else os.path.join(project_root, file_path)
        )

        try:
            source = open(abs_path, encoding="utf-8", errors="replace").read()
        except OSError:
            return []

        if abs_path.endswith(".java"):
            return _extract_java_fields_from_source(source, class_start, class_end)
        return _extract_fields_from_source(
            source, class_info.get("name", ""), class_start, class_end
        )

    def _collect_inherited_methods(
        self,
        hierarchy: ClassHierarchy,
        class_name: str,
        cache: ASTCache,
        python: bool = False,
        class_file: str | None = None,
    ) -> dict[str, Any]:
        """收集项目内整条父类链上的方法。同名只保留最近的定义。"""
        ancestors = hierarchy.superclasses_of(class_name)
        if not ancestors:
            return {"available": False, "reason": "no ancestors found in index"}

        try:
            conn = cache.get_conn()
            rows = conn.execute("SELECT symbols_json FROM ast_index").fetchall()
        except Exception:
            return {"available": False, "reason": "cache query failed"}

        ancestor_names = self._ancestor_names(hierarchy, class_name, python, class_file)
        methods_by_class = _methods_declared_by(rows, set(ancestor_names))
        inherited: list[dict[str, Any]] = []
        seen: set[str] = set()
        for ancestor_name in ancestor_names:
            for method_name in methods_by_class.get(ancestor_name, []):
                if method_name in seen:
                    continue
                seen.add(method_name)
                inherited.append({"name": method_name, "defined_in": ancestor_name})

        if not inherited:
            nearest = ancestor_names[0]
            return {
                "available": False,
                "reason": (
                    f"ancestor '{nearest}' found in hierarchy but has no "
                    "indexed methods (external library or unindexed file)"
                ),
            }

        return {"available": True, "methods": inherited}

    async def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.validate_arguments(arguments)

        class_name: str = arguments["class_name"]
        output_format: str = arguments.get("output_format", "json")

        cache = self._get_cache()
        hierarchy = ClassHierarchy(cache)
        hierarchy.build()

        # Check the class is known
        if class_name not in hierarchy._classes:  # noqa: SLF001
            not_found: dict[str, Any] = {
                "success": True,
                "verdict": "NOT_FOUND",
                "class_name": class_name,
                "message": f"Class '{class_name}' not found in AST index.",
                "methods": [],
                "method_count": 0,
                "fields": [],
                "extends": [],
            }
            from ..utils.format_helper import apply_output_format_to_response

            return apply_output_format_to_response(not_found, output_format)

        # Collect class metadata (parents, file, line range)
        class_info = self._collect_class_info(cache, class_name)
        extends: list[str] = class_info["parents"] if class_info else []

        # Scope method collection to the same file as the class definition
        # to prevent same-named classes across files from being merged (#660).
        class_file: str | None = class_info["file"] if class_info else None

        # Collect all raw method symbols, then filter closures
        raw_methods = self._collect_raw_methods(cache, class_name, file_path=class_file)
        direct_methods = _filter_closures(raw_methods)

        # Read source once for is_abstract detection (falls back to [] on IO error)
        project_root = self.project_root or ""
        source_lines: list[str] = (
            _read_source_lines(class_file, project_root) if class_file else []
        )

        # 覆写：父类已索引的同名方法，或 Java 声明上的 @Override。
        parent_method_names = self._parent_method_names(hierarchy, class_name, cache)
        java_file = bool(class_file and class_file.endswith(".java"))
        # Python 的同名方法按 C3 MRO 取最近的定义。
        python_file = bool(class_file and class_file.endswith(".py"))

        methods: list[dict[str, Any]] = []
        for m in direct_methods:
            annotated_override = bool(
                java_file
                and source_lines
                and _java_method_has_override(source_lines, m["line"], m["end_line"])
            )
            is_override = m["name"] in parent_method_names or annotated_override
            is_abstract = (
                _is_method_abstract(source_lines, m["line"]) if source_lines else False
            )
            entry: dict[str, Any] = {
                "name": m["name"],
                "line": m["line"],
                "end_line": m["end_line"],
                "file": m["file"],
                "visibility": _compute_visibility(m["name"]),
                "is_override": is_override,
                "is_abstract": is_abstract,
            }
            if is_override:
                src = self._find_override_source(
                    hierarchy,
                    class_name,
                    m["name"],
                    cache,
                    python=python_file,
                    class_file=class_file,
                )
                if src:
                    entry["overrides_from"] = src
            methods.append(entry)

        # Fields
        fields: list[dict[str, Any]] = []
        if class_info:
            class_info["name"] = class_name
            fields = self._collect_fields(cache, class_info)

        # Inherited members
        inherited_result = self._collect_inherited_methods(
            hierarchy, class_name, cache, python=python_file, class_file=class_file
        )

        response: dict[str, Any] = {
            "success": True,
            "verdict": "INFO",
            "class": class_name,
            "extends": extends,
            "method_count": len(methods),
            "methods": methods,
            "fields": fields,
        }

        if inherited_result.get("available"):
            response["inherited_methods"] = inherited_result["methods"]
        else:
            response["inherited"] = {
                "available": False,
                "reason": inherited_result.get("reason", "unknown"),
            }

        from ..utils.format_helper import apply_output_format_to_response

        return apply_output_format_to_response(response, output_format)
