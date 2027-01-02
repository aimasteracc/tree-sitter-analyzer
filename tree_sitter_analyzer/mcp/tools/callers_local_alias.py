"""#2224：经局部变量调用的绑定方法，调用行也要点名。

``render_lines = console.render_lines`` 之后的 ``render_lines(...)`` 是裸调用。
Python 的裸调用按设计不绑定到方法（解析到 ``unknown``，也不进同名候选），而引用
扫描又会跳过带有同名调用边的 ``name(`` 位置，于是只有绑定行出现在
``non_call_reference_sites``，真正的调用行在任何字段里都没有——答复对调用沉默。

规则（只加证据，不改完整性结论）：引用行是函数体内的简单赋值
``local = <表达式>.<bare>``（可带注解）时，``local`` 是目标方法在该函数内的局部
别名。按 Python 语法树点名别名的读取，依语言参考“执行模型”的名字绑定与解析规则
（§4.2）判定：

* 生存期：从绑定语句之后，到第一次改绑这个变量生效之处为止（赋值、``for`` / ``with``
  目标、``del``、同名的 ``def`` / ``class`` / ``type``、``except ... as``、
  ``import ... as``、``match`` 的捕获；还有内层 ``nonlocal`` 声明后的写入、推导式里的
  海象赋值）。按源码位置而不只按行比较：改绑语句里先于新绑定求值的读取仍算
  （``rl = rl(x)``、``for rl in rl(x)``），同一行里生效之后的读取不算
  （``rl = other; rl(x)``）。只有注解的 ``rl: T`` 不改绑。
* 作用域：内层函数、lambda、推导式、类体若自己绑定 ``local``（同名形参或类型形参、
  ``global`` 声明、它这一层的写入，含只有注解的声明、其中推导式里的海象赋值，以及其中
  嵌套定义的默认值、装饰器、基类里的海象赋值；``nonlocal`` 声明的不算），其中的读取
  指的是它自己的变量，不点名；定义时在外层求值的部分（装饰器、默认值、注解、基类、
  推导式的第一个迭代器）照常点名——有同名类型形参时只剩装饰器与函数的默认值，注解、
  基类与关键字在类型形参的作用域里（PEP 695）。类体的绑定只在类体内可见：类体中的
  函数、lambda、推导式读到的仍是外层别名，照常点名。

判定不看控制流：生存期按源码顺序止于第一次改绑（分支里、内层函数里的改绑之后也不再
点名）。
多列或少列的只是证据，完整性结论不受影响。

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
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
#: 自成作用域的节点：其中对 ``local`` 的绑定不影响外层别名。
_SCOPES = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.Lambda,
    ast.ClassDef,
    *_COMPREHENSIONS,
)
#: Python 3.12 的 ``type`` 语句；更早的版本没有这个节点。
_TYPE_ALIAS: Any = getattr(ast, "TypeAlias", None)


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
    # 只认函数自己这一层的赋值：嵌套类体里的同形赋值是类属性，不是函数的局部变量。
    statement = next(
        (
            node
            for node in _own_nodes(function)
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.lineno == line
        ),
        None,
    )
    local = _bound_name(statement, bare)
    if statement is None or local is None:
        return None
    nodes = list(_scope_nodes(function, local))
    # 按源码位置而不只按行：同一行里改绑生效之后的读取不算，改绑语句里先求值的读取算。
    start = _end(statement)
    points = (_rebinding_point(node, local) for node in nodes)
    end = min(
        (p for p in points if p is not None and p > start), default=_end(function)
    )
    uses = {
        node.lineno
        for node in nodes
        if isinstance(node, ast.Name)
        and node.id == local
        and isinstance(node.ctx, ast.Load)
        and start < _start(node) < end
    }
    return local, sorted(uses)


def _rebinding_point(node: ast.AST, local: str) -> tuple[int, int] | None:
    """``node`` 改绑 ``local`` 时新绑定生效的源码位置；不改绑时为 None。

    在这个位置之前求值的读取仍读到别名（``rl = rl(x)`` 的右侧、``for rl in rl(x)`` 的
    迭代对象），之后的读取读到新值（``rl = other; rl(x)``）。"""
    if isinstance(node, ast.AnnAssign):
        # 只有注解、没有值的 ``rl: T`` 不改绑（但仍让名字成为所在作用域的局部名）。
        rebinds = node.value is not None and _stores(node.target, local)
        return _end(node) if rebinds else None
    if isinstance(node, (ast.Assign, ast.Delete)):
        rebinds = any(_stores(target, local) for target in node.targets)
        return _end(node) if rebinds else None
    if isinstance(node, (ast.AugAssign, ast.NamedExpr)):
        return _end(node) if _stores(node.target, local) else None
    if isinstance(node, (ast.For, ast.AsyncFor)):
        # 先求值迭代对象，再绑定目标。
        return _end(node.iter) if _stores(node.target, local) else None
    if isinstance(node, (ast.With, ast.AsyncWith)):
        targets = [item.optional_vars for item in node.items if item.optional_vars]
        ends = [_end(target) for target in targets if _stores(target, local)]
        return min(ends, default=None)
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        rebinds = any(_rebinds(alias, local) for alias in node.names)
        return _end(node) if rebinds else None
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ExceptHandler)):
        # 装饰器、默认值、注解（或异常类型）先求值；函数体在调用时、处理块在绑定后才执行。
        return _start(node.body[0]) if node.name == local else None
    if isinstance(node, ast.ClassDef):
        # 基类与类体在定义时执行，类名在类体执行完后才绑定。
        return _end(node) if node.name == local else None
    if isinstance(node, (ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
        # 捕获在模式匹配成功时绑定，``if`` 守卫在其后求值。
        return _end(node) if _rebinds(node, local) else None
    if _TYPE_ALIAS is not None and isinstance(node, _TYPE_ALIAS):
        return _end(node) if node.name.id == local else None
    return None


def _stores(target: ast.AST, local: str) -> bool:
    """赋值目标（可含元组、星号、下标）里有对名字 ``local`` 的写入或删除。"""
    return any(
        isinstance(node, ast.Name)
        and node.id == local
        and isinstance(node.ctx, (ast.Store, ast.Del))
        for node in ast.walk(target)
    )


def _start(node: ast.AST) -> tuple[int, int]:
    return (int(getattr(node, "lineno", 0)), int(getattr(node, "col_offset", 0)))


def _end(node: ast.AST) -> tuple[int, int]:
    line = getattr(node, "end_lineno", None) or getattr(node, "lineno", 0)
    return (int(line), int(getattr(node, "end_col_offset", None) or 0))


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
        stack.extend(_visible_parts(node, local))
    return found


def _visible_parts(node: ast.AST, local: str) -> list[ast.AST]:
    """``node`` 的子节点里仍看得到外层 ``local`` 的部分。"""
    if _type_params_bind(node, local):
        # 同名类型形参：装饰器、函数的默认值与 ``type`` 语句的名字在外层求值，其余（注解、
        # 基类与关键字、类体与函数体）在类型形参的作用域里（PEP 695）。
        name = getattr(node, "name", None)
        named = [name] if isinstance(name, ast.AST) else []
        arguments = getattr(node, "args", None)
        defaults = (
            [*arguments.defaults, *(d for d in arguments.kw_defaults if d is not None)]
            if isinstance(arguments, ast.arguments)
            else []
        )
        return [*getattr(node, "decorator_list", ()), *defaults, *named]
    if not (isinstance(node, _SCOPES) and _binds(node, local)):
        return list(ast.iter_child_nodes(node))
    if isinstance(node, ast.ClassDef):
        return [*_outer_parts(node), *_through_class(node, local)]
    return _outer_parts(node)


def _through_class(cls: ast.ClassDef, local: str) -> list[ast.AST]:
    """类体的绑定只在类体内可见：类体中不自己绑定 ``local`` 的函数、lambda、推导式、
    嵌套类，其内部读到的仍是外层别名。它们定义时求值的部分在类体里，读到的是类变量。"""
    parts: list[ast.AST] = []
    classes = [cls]
    while classes:
        for inner in _own_nodes(classes.pop()):
            if not isinstance(inner, _SCOPES):
                continue
            if not _binds(inner, local):
                parts.extend(_inner_parts(inner))
            elif isinstance(inner, ast.ClassDef) and not _type_params_bind(
                inner, local
            ):
                classes.append(inner)
    return parts


def _inner_parts(scope: ast.AST) -> list[ast.AST]:
    """内层作用域里在它自己的作用域中求值的部分（``_outer_parts`` 以外）。"""
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return list(scope.body)
    if isinstance(scope, ast.Lambda):
        return [scope.body]
    if isinstance(scope, ast.DictComp):
        elements = [scope.key, scope.value]
    elif isinstance(scope, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        elements = [scope.elt]
    else:
        return []
    first, *rest = scope.generators
    return [*elements, first.target, *first.ifs, *rest]


def _type_params_bind(node: ast.AST, local: str) -> bool:
    """``node`` 有名为 ``local`` 的类型形参（Python 3.12 起；更早的版本没有 ``type_params``）。"""
    return any(
        getattr(p, "name", None) == local for p in getattr(node, "type_params", ())
    )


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
    if isinstance(scope, _COMPREHENSIONS):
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
    """``scope`` 自己这一层作用域的节点：更内层的作用域给出节点本身（它的名字属于
    ``scope``）和定义时在 ``scope`` 中求值的部分（装饰器、默认值、基类等），不进入其
    内部——那里的绑定是它自己的。推导式里海象赋值的目标绑定在外层（PEP 572），一并给出。"""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))
            continue
        stack.extend(_outer_parts(node))
        if isinstance(node, _COMPREHENSIONS):
            yield from _walrus_targets(node)


def _walrus_targets(comprehension: ast.AST) -> list[ast.AST]:
    """推导式（含其中嵌套的推导式）里海象赋值的目标。"""
    targets: list[ast.AST] = []
    stack = list(ast.iter_child_nodes(comprehension))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.NamedExpr):
            targets.append(node.target)
        if not isinstance(node, _SCOPES) or isinstance(node, _COMPREHENSIONS):
            stack.extend(ast.iter_child_nodes(node))
    return targets


def _binds(scope: ast.AST, local: str) -> bool:
    """内层作用域自己绑定 ``local``：同名形参或类型形参、``global`` 声明，或它自己这一层
    对 ``local`` 的写入（含只有注解的 ``rl: int`` 与其中推导式里的海象赋值）。
    ``nonlocal`` 声明的名字与外层共用：不算绑定，其中的写入作为外层的改绑结束生存期。
    推导式只由 ``for`` 目标绑定；其中的海象赋值绑定在外层，同样作为外层的改绑。"""
    own = list(_own_nodes(scope))
    if any(isinstance(node, ast.Nonlocal) and local in node.names for node in own):
        return False
    if any(isinstance(node, ast.Global) and local in node.names for node in own):
        return True
    if _type_params_bind(scope, local):
        return True
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        if any(param.arg == local for param in _params(scope.args)):
            return True
    if isinstance(scope, _COMPREHENSIONS):
        return any(
            _rebinds(node, local)
            for generator in scope.generators
            for node in ast.walk(generator.target)
        )
    return any(_rebinds(node, local) for node in own)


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
