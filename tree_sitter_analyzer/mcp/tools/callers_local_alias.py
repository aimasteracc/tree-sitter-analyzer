"""#2224：经局部变量调用的绑定方法，调用行也要点名。

``render_lines = console.render_lines`` 之后的 ``render_lines(...)`` 是裸调用。
Python 的裸调用按设计不绑定到方法（解析到 ``unknown``，也不进同名候选），而引用
扫描又会跳过带有同名调用边的 ``name(`` 位置，于是只有绑定行出现在
``non_call_reference_sites``，真正的调用行在任何字段里都没有——答复对调用沉默。

规则（只加证据，不改完整性结论）：引用行整行是一个简单的属性读取赋值
``local = a.b.<bare>``（可带注解，整行到此为止）时，``local`` 是目标方法在该函数内
的局部别名；在包含该行的最内层函数里、绑定行之后出现的每个 ``local`` 整名
（不是属性访问，也不是 ``local =`` 的重新绑定 / 关键字实参名）都按别名点名。
范围只到该函数；模块级别名、元组赋值、其他语言不在此处理。
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from typing import Any

#: 整行 ``local[: 注解] = a.b.<bare>``；``bare`` 后只能有空白。
_BINDING = r"^\s*([A-Za-z_]\w*)\s*(?::[^=\n]+)?=\s*[A-Za-z_][\w.]*\.{bare}[ \t\r]*$"
_ENCLOSING_SQL = (
    "SELECT line, end_line FROM ast_symbol_rows "
    "WHERE file_path = ? AND kind IN ('function', 'method') "
    "AND line <= ? AND end_line >= ? ORDER BY line DESC LIMIT 1"
)


def local_alias_sites(
    cache: Any, rel_path: str, text: str, bare: str, lines: Sequence[int]
) -> list[dict[str, Any]]:
    """``lines`` 中是局部别名绑定的行，其后经别名的使用行（不含 ``lines`` 已有的）。

    ``text`` 是扫描用的去注释 / 去字符串文本（行号不变，可含 ``\\r``）。读索引失败
    （``sqlite3.Error`` / ``AttributeError``）时返回 ``[]``：绑定行本身仍留在
    ``non_call_reference_sites``，答复因此仍非 ``complete``，只是少了这份额外证据。
    """
    binding = re.compile(_BINDING.format(bare=re.escape(bare)))
    source = text.split("\n")
    known = set(lines)
    found: dict[int, str] = {}
    for line in lines:
        match = binding.match(source[line - 1]) if 0 < line <= len(source) else None
        if match is None:
            continue
        local = match.group(1)
        try:
            end_line = _enclosing_end(cache, rel_path, line)
        except (sqlite3.Error, AttributeError):
            return []
        if end_line is None:
            continue
        use = re.compile(r"(?<![\w$.])" + re.escape(local) + r"(?![\w$])")
        for number in range(line + 1, min(end_line, len(source)) + 1):
            if number not in known and _uses(use, source[number - 1]):
                found.setdefault(number, local)
    return [{"file": rel_path, "line": n, "alias": found[n]} for n in sorted(found)]


def _enclosing_end(cache: Any, rel_path: str, line: int) -> int | None:
    """包含 ``line`` 的最内层函数 / 方法的结束行；模块级返回 ``None``。"""
    row = cache.get_conn().execute(_ENCLOSING_SQL, (rel_path, line, line)).fetchone()
    return None if row is None else int(row[1])


def _uses(pattern: re.Pattern[str], source_line: str) -> bool:
    """行内有 ``local`` 的使用：排除后面紧跟单个 ``=``（重新绑定 / 关键字实参名）。"""
    return any(
        not re.match(r"\s*=(?!=)", source_line[m.end() :])
        for m in pattern.finditer(source_line)
    )
