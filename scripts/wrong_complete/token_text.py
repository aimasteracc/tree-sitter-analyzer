"""C 系语言（Java / TypeScript / JavaScript）源码的纯文本预处理。

``code_view`` 把注释与字符串内容替换为空格（保留引号与换行），使后续正则
只看到代码 token，行号保持不变。``class_spans`` 用花括号配对找出类体区间。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_CLASS_HEADER = re.compile(
    r"\b(?:class|interface|enum|record)\s+([A-Za-z_$][\w$]*)"
    r"(?:\s*<[^{]*?>)?"
    r"(?:\s+extends\s+([^{]*?))?"
    r"(?:\s+implements\s+([^{]*?))?\s*\{"
)


def code_view(text: str) -> str:
    """去掉注释与字符串内容，长度与换行不变。"""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif ch == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(_blank(text[i:j]))
            i = j
        elif ch in "\"'`":
            j = _string_end(text, i, ch)
            out.append(ch + _blank(text[i + 1 : j - 1]) + (ch if j - 1 > i else ""))
            i = j
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _blank(chunk: str) -> str:
    return "".join("\n" if c == "\n" else " " for c in chunk)


def _string_end(text: str, start: int, quote: str) -> int:
    """字符串字面量结束后的下标（含结束引号）；单/双引号不跨行。"""
    i = start + 1
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == quote:
            return i + 1
        if c == "\n" and quote != "`":
            return i
        i += 1
    return len(text)


def brace_span_end(text: str, line: int) -> int:
    """从第 ``line`` 行开始的定义体（花括号配对）结束行；找不到时返回 ``line``。

    TS / JS 的 ``callers`` 行可能不带 ``end_line``，评分器用它补出调用方区间
    （与 dogfood ``bare_sweep.py`` 的 ``span_end`` 同一规则，但先去掉注释与字符串）。
    定义体的起点见 ``_body_start``（2026-12-27 #2181 夜间 zod 的 checkArrayGuards：参数的
    对象类型 ``guards: { ... }`` 曾被当成函数体）。
    """
    code = code_view(text)
    start = 0
    for _ in range(max(line - 1, 0)):
        start = code.find("\n", start) + 1
        if start == 0:
            return line
    body = _body_start(code, start)
    if body is None:
        return line
    depth = 0
    for index in range(body, len(code)):
        if code[index] == "{":
            depth += 1
        elif code[index] == "}":
            depth -= 1
            if depth == 0:
                return line_of(code, index)
    return line


def _body_start(code: str, start: int) -> int | None:
    """``start`` 之后定义体的 ``{`` 的下标；找不到时为 ``None``。

    圆括号与泛型尖括号里的花括号（参数的对象类型、解构、默认值、
    ``<T extends { n: 1 }>``）不是定义体：体是第一个不在这两种括号里的 ``{``。
    例外是箭头函数体：紧跟 ``=>`` 的 ``{`` 也是体，使 ``.check((p) => {`` 这样写在调用
    实参里的箭头函数以自己的体为区间；但箭头的参数前面是 ``=`` 时，它是默认值
    （``f(cb = () => {}) {``），它的体不是要找的体。
    已知的限制：返回类型直接写成对象类型（``): { a: T } {``）时停在返回类型上；
    默认值是 ``async`` 箭头函数（``cb = async () => {}``）时停在它的体上。
    """
    opened: list[str] = []  # 每个未闭合的 ``(`` 前面的非空白字符
    angles = 0
    tail = ""  # 最近两个非空白字符
    before_params = ""  # 最近一组箭头参数（括号组或名字）前面的非空白字符
    for index in range(start, len(code)):
        ch = code[index]
        if ch == "(":
            opened.append(tail[-1:])
        elif ch == ")" and opened:
            before_params = opened.pop()
        elif _is_name(ch) and not _ends_with_name(tail):
            before_params = tail[-1:]
        elif ch == "<" and not opened and _ends_with_name(tail):
            # 圆括号外、名字后的 ``<`` 是泛型参数表；圆括号里的 ``<`` 可能是比较
            # （默认值 ``x = 1 < 2``），那里的花括号本来就不算定义体，不必区分。
            angles += 1
        elif ch == ">" and not opened and angles and tail[-1:] != "=":
            angles -= 1
        elif ch == "{" and (
            (not opened and angles == 0) or (tail == "=>" and before_params != "=")
        ):
            return index
        if not ch.isspace():
            tail = (tail + ch)[-2:]
    return None


def _is_name(ch: str) -> bool:
    """名字的一部分：字母、数字、``_``、``$``。"""
    return ch.isalnum() or ch in ("_", "$")


def _ends_with_name(tail: str) -> bool:
    """最近的非空白字符是否是名字的一部分。"""
    return bool(tail) and _is_name(tail[-1])


def line_of(text: str, offset: int) -> int:
    """偏移 → 1 起始行号。"""
    return text.count("\n", 0, offset) + 1


@dataclass(frozen=True)
class ClassSpan:
    """一个类 / 接口体的位置与直接父类型名。"""

    name: str
    start: int
    end: int
    supers: tuple[str, ...]


def _type_names(clause: str | None) -> tuple[str, ...]:
    if not clause:
        return ()
    without_generics = re.sub(r"<[^<>]*>", "", re.sub(r"<[^<>]*>", "", clause))
    return tuple(
        part.strip().split(".")[-1]
        for part in without_generics.split(",")
        if part.strip()
    )


def class_spans(code: str) -> list[ClassSpan]:
    """``code``（已去注释字符串）里的类体区间。"""
    spans: list[ClassSpan] = []
    for match in _CLASS_HEADER.finditer(code):
        open_at = match.end() - 1
        depth = 0
        end = len(code)
        for j in range(open_at, len(code)):
            if code[j] == "{":
                depth += 1
            elif code[j] == "}":
                depth -= 1
                if depth == 0:
                    end = j
                    break
        supers = _type_names(match.group(2)) + _type_names(match.group(3))
        spans.append(ClassSpan(match.group(1), open_at, end, supers))
    return spans


def enclosing_class(spans: list[ClassSpan], offset: int) -> ClassSpan | None:
    """包含 ``offset`` 的最内层类。"""
    inside = [s for s in spans if s.start <= offset <= s.end]
    return max(inside, key=lambda s: s.start) if inside else None
