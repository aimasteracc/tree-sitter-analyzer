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
  ``import ... as``、``match`` 的捕获）；改绑那一行的读取仍算（``rl = rl(x)``）。
* 作用域：内层函数、lambda、推导式、类体若在它自己这一层绑定 ``local``（同名形参或
  赋值；更深一层函数里的赋值不算），其中的读取指的是它自己的变量，不点名；不绑定的
  内层作用域读到的是外层别名，照常点名。

判定不看控制流：生存期按行序止于第一次改绑（分支里的改绑之后也不再点名）；
``nonlocal`` / ``global`` 声明与推导式里的海象赋值不作特别处理。这些情形多列或少列的
只是证据，完整性结论不受影响。

范围只到绑定所在的函数；模块级别名、元组赋值、其他语言不在此处理。源码无法解析时
不点名：绑定行本身仍留在 ``non_call_reference_sites``，答复仍非 ``complete``。
"""

from __future__ import annotations

import ast
import bisect
import re
from collections.abc import Iterator, Sequence
from typing import Any

#: 预筛（在去注释 / 去字符串的扫描文本上）：整行 ``local[: 注解] = a.b.<bare>``。
#: 只有命中预筛的文件才解析语法树；是否真是别名绑定由语法树决定。
_BINDING = r"^\s*([A-Za-z_]\w*)\s*(?::[^=\n]+)?=\s*[A-Za-z_][\w.]*\.{bare}[ \t\r]*$"
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_Function = ast.FunctionDef | ast.AsyncFunctionDef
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
    except (SyntaxError, ValueError, RecursionError):
        return []
    # 整个文件只遍历一次：每个绑定行只看包含它的那个函数。
    functions = sorted(
        (node for node in ast.walk(tree) if isinstance(node, _FUNCTIONS)),
        key=lambda node: node.lineno,
    )
    starts = [function.lineno for function in functions]
    known = set(lines)
    found: dict[int, str] = {}
    for line in candidates:
        function = _innermost_function(functions, starts, line)
        alias = None if function is None else _alias_uses(function, line, bare)
        if alias is None:
            continue
        local, uses = alias
        for number in uses:
            if number not in known:
                found.setdefault(number, local)
    return [{"file": rel_path, "line": n, "alias": found[n]} for n in sorted(found)]


def _alias_uses(
    function: _Function, line: int, bare: str
) -> tuple[str, list[int]] | None:
    """``line`` 上的别名名字及其生存期内的读取行；该行不是别名绑定时为 None。"""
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
    functions: Sequence[_Function], starts: Sequence[int], line: int
) -> _Function | None:
    """包含 ``line`` 的最内层函数。

    包含它的函数一层套一层，最内层的起始行最大；所以在起始行不超过 ``line`` 的函数里
    从后往前找，第一个覆盖 ``line`` 的就是它。"""
    for index in range(bisect.bisect_right(starts, line) - 1, -1, -1):
        function = functions[index]
        if (function.end_lineno or function.lineno) >= line:
            return function
    return None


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


def _scope_nodes(root: ast.AST, local: str) -> list[ast.AST]:
    """``root`` 之下看得到外层 ``local`` 的节点：自己绑定 ``local`` 的内层作用域只给出
    作用域节点本身（它的名字可能改绑 ``local``）和定义时在外层求值的部分，不进入其内部。

    用显式栈遍历：合法源码里很深的表达式（上千项的加法链）不会耗尽调用栈。"""
    found: list[ast.AST] = []
    stack = list(ast.iter_child_nodes(root))
    while stack:
        node = stack.pop()
        found.append(node)
        if isinstance(node, _SCOPES) and _binds(node, local):
            stack.extend(_outer_parts(node))
        else:
            stack.extend(ast.iter_child_nodes(node))
    return found


def _outer_parts(scope: ast.AST) -> list[ast.AST]:
    """内层作用域里定义时在外层求值的部分：装饰器、默认值、注解、基类与关键字、
    推导式的第一个迭代器。"""
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        arguments = scope.args
        parts: list[ast.AST] = [
            *arguments.defaults,
            *(d for d in arguments.kw_defaults if d is not None),
        ]
        if isinstance(scope, ast.Lambda):
            return parts
        annotations = [p.annotation for p in _params(arguments) if p.annotation]
        returns = [scope.returns] if scope.returns is not None else []
        return [*scope.decorator_list, *parts, *annotations, *returns]
    if isinstance(scope, ast.ClassDef):
        keywords = [keyword.value for keyword in scope.keywords]
        return [*scope.decorator_list, *scope.bases, *keywords]
    if isinstance(scope, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        return [scope.generators[0].iter]
    return []


def _params(arguments: ast.arguments) -> list[ast.arg]:
    return [
        *arguments.posonlyargs,
        *arguments.args,
        *arguments.kwonlyargs,
        *(p for p in (arguments.vararg, arguments.kwarg) if p is not None),
    ]


def _own_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    """``scope`` 自己这一层作用域的节点：更内层的作用域只给出节点本身（它的名字属于
    ``scope``），不进入其内部——那里的绑定是它自己的。"""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _binds(scope: ast.AST, local: str) -> bool:
    """内层作用域自己绑定 ``local``：同名形参，或它自己这一层对 ``local`` 的写入。"""
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        if any(param.arg == local for param in _params(scope.args)):
            return True
    return any(_rebinds(node, local) for node in _own_nodes(scope))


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
    if isinstance(node, (ast.MatchAs, ast.MatchStar)):
        return node.name == local
    if isinstance(node, ast.MatchMapping):
        return node.rest == local
    return False


def _line(node: ast.AST) -> int:
    return int(getattr(node, "lineno", 0) or 0)
