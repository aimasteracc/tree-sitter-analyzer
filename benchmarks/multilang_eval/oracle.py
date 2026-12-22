"""与 TSA 无关的调用点标注。

只认「定义行 + 向上最近的定义」这种能对着源码核对的形状：
调用单独占一行，定义不写在调用那一行。原型（以分号结尾）不算定义。
"""

from __future__ import annotations

import re
from pathlib import Path

# 定义行。捕获组是函数名。按顺序试，命中即停。
_DEF_LINE: dict[str, tuple[str, ...]] = {
    "python": (r"^\s*(?:async\s+)?def\s+([^\d\W]\w*)\s*\(",),
    "ruby": (r"^\s*def\s+([^\d\W]\w*)\b",),
    "lua": (r"^\s*(?:local\s+)?function\s+([^\d\W]\w*)\s*\(",),
    "bash": (r"^\s*([^\d\W]\w*)\s*\(\)\s*\{?\s*$",),
    "go": (r"^\s*func\s+(?:\([^)]*\)\s*)?([^\d\W]\w*)\s*\(",),
    "rust": (r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([^\d\W]\w*)\s*\(",),
    "php": (
        r"^\s*(?:public\s+|private\s+|protected\s+|static\s+|final\s+)*function\s+([^\d\W]\w*)\s*\(",
    ),
    "kotlin": (
        r"^\s*(?:public\s+|private\s+|internal\s+|open\s+|override\s+|suspend\s+|fun\s+)*fun\s+([^\d\W]\w*)\s*\(",
    ),
    "scala": (r"^\s*(?:override\s+|private\s+|protected\s+|final\s+)*def\s+([^\d\W]\w*)\s*[\[\(]",),
    "swift": (
        r"^\s*(?:public\s+|open\s+|internal\s+|private\s+|fileprivate\s+|static\s+|final\s+|override\s+)*func\s+([^\d\W]\w*)\s*\(",
    ),
    "javascript": (
        r"^\s*(?:export\s+)?(?:async\s+)?function\s+([^\d\W]\w*)\s*\(",
        r"^\s*(?:async\s+)?([^\d\W]\w*)\s*\([^;]*\)\s*\{",
        r"""^\s*["']([^"']+)["']\s*\([^;]*\)\s*\{""",
    ),
    "typescript": (
        r"^\s*(?:export\s+)?(?:async\s+)?function\s+([^\d\W]\w*)\s*\(",
        r"^\s*(?:public\s+|private\s+|protected\s+|async\s+)?([^\d\W]\w*)\s*\([^;]*\)\s*(?::\s*[\w\[\]<>| ]+)?\s*\{",
        r"""^\s*["']([^"']+)["']\s*\([^;]*\)\s*\{""",
    ),
    "java": (
        r"^\s*(?:public\s+|private\s+|protected\s+|static\s+|final\s+|synchronized\s+)*[\w\[\]]+\s+([^\d\W]\w*)\s*\(",
    ),
    "csharp": (
        r"^\s*(?:public\s+|private\s+|protected\s+|internal\s+|static\s+|async\s+)*[\w\[\]<>?]+\s+([^\d\W]\w*)\s*\(",
    ),
    "c": (
        r"^\s*(?:static\s+)?(?:inline\s+)?(?:const\s+)?(?:unsigned\s+)?(?:int|void|char|long|short|double|float|size_t)\s+([^\d\W]\w*)\s*\(",
    ),
    "cpp": (
        r"^\s*(?:static\s+)?(?:inline\s+)?(?:virtual\s+)?(?:int|void|char|long|short|double|float|bool|auto|size_t)\s+([^\d\W]\w*)\s*\(",
    ),
}

_SKIP_DEF_KEYWORD = re.compile(
    r"^(return|if|for|while|switch|catch|else|elif|do|new|sizeof|typeof)\b"
)
_BASH_CALL = re.compile(r"^\s*([^\d\W]\w*)\b")


def definition_name(line: str, language: str) -> str | None:
    """这一行若是函数/方法定义，返回名字。"""
    stripped = line.strip()
    if not stripped or stripped.startswith(("//", "#", "--", "/*", "*")):
        return None
    if stripped.endswith(";"):
        return None
    if _SKIP_DEF_KEYWORD.match(stripped):
        return None
    for pattern in _DEF_LINE.get(language, ()):
        match = re.search(pattern, line)
        if match and match.group(1) not in {
            "if",
            "for",
            "while",
            "switch",
            "catch",
            "return",
        }:
            return match.group(1)
    return None


def _code_portion(line: str, language: str) -> str:
    """去掉本行的字符串和注释。注释里的 ``name()`` 不是调用。"""
    hash_comment = language in {"python", "ruby", "bash"}
    dash_comment = language in {"lua", "sql"}
    slash_comment = language not in {"python", "ruby", "bash", "lua"}
    out: list[str] = []
    index = 0
    limit = len(line)
    while index < limit:
        if language == "python" and line[index : index + 3] in {'"""', "'''"}:
            quote = line[index : index + 3]
            end = line.find(quote, index + 3)
            index = limit if end < 0 else end + 3
            out.append(" ")
            continue
        char = line[index]
        if char in {'"', "'", "`"}:
            index += 1
            while index < limit and line[index] != char:
                index += 2 if line[index] == "\\" else 1
            index += 1
            out.append(" ")
            continue
        if hash_comment and char == "#":
            break
        if dash_comment and line[index : index + 2] == "--":
            break
        if slash_comment and line[index : index + 2] == "//":
            break
        if slash_comment and line[index : index + 2] == "/*":
            end = line.find("*/", index + 2)
            index = limit if end < 0 else end + 2
            out.append(" ")
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _call_lines(text: str, language: str, symbol: str) -> list[tuple[int, str]]:
    """返回 (1-based 行号, 行文本)，不含定义自身，也不含注释和字符串里的同形文本。"""
    hits: list[tuple[int, str]] = []
    if language == "bash":
        def_line = re.compile(rf"^\s*{re.escape(symbol)}\s*\(\)")
        for lineno, line in enumerate(text.splitlines(), start=1):
            code = _code_portion(line, language)
            if def_line.match(code):
                continue
            match = _BASH_CALL.match(code)
            if match and match.group(1) == symbol:
                hits.append((lineno, line))
        return hits
    pattern = re.compile(rf"(?<![\w]){re.escape(symbol)}\s*\(")
    for lineno, line in enumerate(text.splitlines(), start=1):
        if definition_name(line, language) == symbol:
            continue
        if pattern.search(_code_portion(line, language)):
            hits.append((lineno, line))
    return hits


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def enclosing_name(lines: list[str], lineno: int, language: str) -> str | None:
    """包住这次调用、且尚未结束的定义。lineno 为 1-based。

    定义与调用之间若出现缩进不大于该定义的代码，说明函数已经结束
    （例如 Python 里函数后面的 ``try``）。那种调用没有函数调用者。
    """
    index = lineno - 1
    if index < 0 or index >= len(lines):
        return None
    for cursor in range(index, -1, -1):
        name = definition_name(lines[cursor], language)
        if not name:
            continue
        def_indent = _indent(lines[cursor])
        if _closed_before(lines, cursor, index, def_indent):
            continue
        return name
    return None


def _closed_before(lines: list[str], def_at: int, call_at: int, def_indent: int) -> bool:
    """定义和调用之间出现了同级或更外层的代码，则这次调用不在该定义里。"""
    for mid in range(def_at + 1, call_at + 1):
        text = lines[mid].strip()
        if not text or text.startswith(("#", "//", "--", "/*", "*")):
            continue
        if _indent(lines[mid]) <= def_indent:
            return True
    return False


def direct_callers(files: dict[str, str], language: str, symbol: str) -> list[str]:
    """所有文件里，直接调用 symbol 的函数名（排序、去重）。"""
    found: set[str] = set()
    for text in files.values():
        lines = text.splitlines()
        for lineno, _line in _call_lines(text, language, symbol):
            name = enclosing_name(lines, lineno, language)
            if name:
                found.add(name)
    return sorted(found)


def definition_lines(files: dict[str, str], language: str, symbol: str) -> list[tuple[str, int]]:
    """symbol 的定义位置 (相对路径, 1-based 行号)。"""
    spots: list[tuple[str, int]] = []
    for rel, text in files.items():
        for lineno, line in enumerate(text.splitlines(), start=1):
            if definition_name(line, language) == symbol:
                spots.append((rel, lineno))
    return spots


def caller_sites(root: Path, language: str, symbol: str, suffix: str) -> list[dict[str, object]]:
    """在真实仓库里扫一层调用点。只读、不调用 TSA。"""
    sites: list[dict[str, object]] = []
    for path in sorted(root.rglob(f"*{suffix}")):
        if any(part in {".git", "node_modules", "vendor", "testdata"} for part in path.parts):
            continue
        if path.stat().st_size > 200_000:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        lines = text.splitlines()
        rel = str(path.relative_to(root))
        for lineno, line in _call_lines(text, language, symbol):
            name = enclosing_name(lines, lineno, language)
            if name:
                sites.append(
                    {"file": rel, "line": lineno, "caller": name, "text": line.strip()}
                )
    return sites
