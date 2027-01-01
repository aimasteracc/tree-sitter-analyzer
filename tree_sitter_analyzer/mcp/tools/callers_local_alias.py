"""#2224：经局部变量调用的绑定方法，调用行也要点名。

``render_lines = console.render_lines`` 之后的 ``render_lines(...)`` 是裸调用。
Python 的裸调用按设计不绑定到方法（解析到 ``unknown``，也不进同名候选），而引用
扫描又会跳过带有同名调用边的 ``name(`` 位置，于是只有绑定行出现在
``non_call_reference_sites``，真正的调用行在任何字段里都没有——答复对调用沉默。

规则（只加证据，不改完整性结论）：引用行是函数体内的简单赋值
``local = <表达式>.<bare>``（可带注解）时，``local`` 是目标方法在该函数内的局部
别名。按 Python 语法树点名别名的读取：

* 生存期：从绑定行之后，到同一作用域里第一次改绑 ``local`` 的那一行为止
  （赋值、``for`` / ``with`` 目标、``del``、同名的 ``def`` / ``class``、``except ... as``、
  ``import ... as``）；改绑那一行的读取仍算（``rl = rl(x)``）。
* 作用域：内层函数、lambda、推导式、类体若自己绑定 ``local``（同名形参或赋值），
  其中的读取指的是它自己的变量，不点名；不绑定的内层作用域读到的是外层别名，照常点名。

范围只到绑定所在的函数；模块级别名、元组赋值、其他语言不在此处理。源码无法解析时
不点名：绑定行本身仍留在 ``non_call_reference_sites``，答复仍非 ``complete``。
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator, Sequence
from typing import Any

#: 预筛（在去注释 / 去字符串的扫描文本上）：整行 ``local[: 注解] = a.b.<bare>``。
#: 只有命中预筛的文件才解析语法树；是否真是别名绑定由语法树决定。
_BINDING = r"^\s*([A-Za-z_]\w*)\s*(?::[^=\n]+)?=\s*[A-Za-z_][\w.]*\.{bare}[ \t\r]*$"
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
#: 自成作用域的节点：其中对 ``local`` 的绑定不影响外层别名。
_SCOPES = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.Lambda,
    ast.ClassDef,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)


def local_alias_sites(
    rel_path: str, source: str, text: str, bare: str, lines: Sequence[int]
) -> list[dict[str, Any]]:
    """``lines`` 中是局部别名绑定的行，其后经别名的读取行（不含 ``lines`` 已有的）。

    ``source`` 是文件原文（解析语法树用）；``text`` 是扫描用的去注释 / 去字符串文本
    （行号不变，只用于预筛）。
    """
    binding = re.compile(_BINDING.format(bare=re.escape(bare)))
    stripped = text.split("\n")
    candidates = [
        line
        for line in lines
        if 0 < line <= len(stripped) and binding.match(stripped[line - 1])
    ]
    if not candidates:
        return []
    try:
        tree = ast.parse(source.removeprefix("\ufeff"))
    except (SyntaxError, ValueError):
        return []
    known = set(lines)
    found: dict[int, str] = {}
    for line in candidates:
        alias = _alias_uses(tree, line, bare)
        if alias is None:
            continue
        local, uses = alias
        for number in uses:
            if number not in known:
                found.setdefault(number, local)
    return [{"file": rel_path, "line": n, "alias": found[n]} for n in sorted(found)]


def _alias_uses(tree: ast.AST, line: int, bare: str) -> tuple[str, list[int]] | None:
    """``line`` 上的别名名字及其生存期内的读取行；该行不是别名绑定时为 None。"""
    function = _innermost_function(tree, line)
    if function is None:
        return None
    statement = next(
        (
            node
            for node in ast.walk(function)
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.lineno == line
        ),
        None,
    )
    local = _bound_name(statement, bare)
    if local is None:
        return None
    nodes = list(_scope_nodes(function, local))
    end = min(
        (_line(node) for node in nodes if _line(node) > line and _rebinds(node, local)),
        default=function.end_lineno or line,
    )
    uses = {
        node.lineno
        for node in nodes
        if isinstance(node, ast.Name)
        and node.id == local
        and isinstance(node.ctx, ast.Load)
        and line < node.lineno <= end
    }
    return local, sorted(uses)


def _innermost_function(
    tree: ast.AST, line: int
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    best: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, _FUNCTIONS) and node.lineno <= line <= (
            node.end_lineno or node.lineno
        ):
            if best is None or node.lineno > best.lineno:
                best = node
    return best


def _bound_name(statement: ast.AST | None, bare: str) -> str | None:
    """``local = <表达式>.<bare>`` 的 ``local``；别的形状为 None。"""
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target, value = statement.targets[0], statement.value
    elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
        target, value = statement.target, statement.value
    else:
        return None
    if isinstance(target, ast.Name) and isinstance(value, ast.Attribute):
        return target.id if value.attr == bare else None
    return None


def _scope_nodes(node: ast.AST, local: str) -> Iterator[ast.AST]:
    """``node`` 之下看得到外层 ``local`` 的节点：自己绑定 ``local`` 的内层作用域只给出
    作用域节点本身（它的名字可能改绑 ``local``），不进入其内部。"""
    for child in ast.iter_child_nodes(node):
        yield child
        if not (isinstance(child, _SCOPES) and _binds(child, local)):
            yield from _scope_nodes(child, local)


def _binds(scope: ast.AST, local: str) -> bool:
    """内层作用域自己绑定 ``local``：同名形参，或其中任何对 ``local`` 的写入。"""
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        arguments = scope.args
        params = [
            *arguments.posonlyargs,
            *arguments.args,
            *arguments.kwonlyargs,
            *(p for p in (arguments.vararg, arguments.kwarg) if p is not None),
        ]
        if any(param.arg == local for param in params):
            return True
    return any(_rebinds(node, local) for node in ast.walk(scope) if node is not scope)


def _rebinds(node: ast.AST, local: str) -> bool:
    """``node`` 把名字 ``local`` 绑定到别的对象。"""
    if isinstance(node, ast.Name):
        return node.id == local and isinstance(node.ctx, (ast.Store, ast.Del))
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name == local
    if isinstance(node, ast.ExceptHandler):
        return node.name == local
    if isinstance(node, ast.alias):
        return (node.asname or node.name.partition(".")[0]) == local
    return False


def _line(node: ast.AST) -> int:
    return int(getattr(node, "lineno", 0) or 0)
