"""#2224：``local_alias_sites`` 直接按源码判定局部别名的生存期与作用域。

经索引、经 callers 答复的端到端情形在 ``test_callers_absence.py``；这里只测本模块
对 Python 名字绑定与解析规则（语言参考“执行模型” §4.2）的判定。
"""

from __future__ import annotations

import sys

import pytest

from tree_sitter_analyzer.mcp.tools.callers_local_alias import local_alias_sites


def _alias_sites_of(source: str, line: int = 2) -> list[dict]:
    """第 ``line`` 行是绑定行（扫描已列出的引用行）；源码没有注释与字符串，直接当扫描文本。"""
    return local_alias_sites("pkg/m.py", source, source, "render_lines", [line])


def test_deeper_rebinding_does_not_hide_the_alias_in_an_intermediate_function() -> None:
    # Issue #2224（Codex P2）：更深一层函数自己的 `rl = 2` 不是 wrapper 的绑定，
    # wrapper 里第 5 行经别名的调用仍要点名；更深一层里的读取（第 9 行）不点名。
    source = (
        "def wrapped(console):\n"
        "    rl = console.render_lines\n\n"
        "    def wrapper():\n"
        "        result = rl(1)\n\n"
        "        def unrelated():\n"
        "            rl = 2\n"
        "            return rl\n\n"
        "        return result, unrelated\n\n"
        "    return wrapper\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 5, "alias": "rl"}]


def test_match_capture_ends_the_alias_lifetime() -> None:
    # Issue #2224（Codex P2）：`case {"callback": rl}` 把 `rl` 改绑为捕获值，
    # 第 6 行的 `rl(1)` 不再是目标方法。
    source = (
        "def matched(console, value):\n"
        "    rl = console.render_lines\n"
        "    first = rl(0)\n"
        "    match value:\n"
        '        case {"callback": rl}:\n'
        "            return first, rl(1)\n"
        "    return first\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 3, "alias": "rl"}]


def test_deep_expression_does_not_exhaust_the_walker() -> None:
    # Issue #2224（Codex P2）：1,100 项的加法链是合法源码，遍历不得抛 RecursionError。
    source = (
        "def deep(console):\n"
        "    rl = console.render_lines\n"
        "    return rl(1)" + " + 1" * 1100 + "\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 3, "alias": "rl"}]


def test_definition_time_expressions_of_a_shadowing_function_are_named() -> None:
    # Issue #2224（Codex P2）：`inner` 的形参遮蔽别名，但装饰器（第 4 行）与默认值
    # （第 5 行）在外层求值，仍要点名；函数体里的 `rl(2)`（第 6 行）是形参，不点名。
    source = (
        "def outer(console):\n"
        "    rl = console.render_lines\n\n"
        "    @rl(0)\n"
        "    def inner(rl=rl(1)):\n"
        "        return rl(2)\n\n"
        "    return inner\n"
    )

    assert _alias_sites_of(source) == [
        {"file": "pkg/m.py", "line": 4, "alias": "rl"},
        {"file": "pkg/m.py", "line": 5, "alias": "rl"},
    ]


def _walk_visits(monkeypatch, functions: int) -> int:
    """``functions`` 个各自绑定并调用别名的小函数：统计遍历语法树给出的节点数。"""
    import ast

    source = "".join(
        f"def f{i}(console):\n    rl = console.render_lines\n    return rl(1)\n\n\n"
        for i in range(functions)
    )
    visits = 0
    walk, children = ast.walk, ast.iter_child_nodes

    def counted(function):
        def wrapper(node):
            nonlocal visits
            for child in function(node):
                visits += 1
                yield child

        return wrapper

    with monkeypatch.context() as patch:
        patch.setattr(ast, "walk", counted(walk))
        patch.setattr(ast, "iter_child_nodes", counted(children))
        sites = local_alias_sites(
            "pkg/m.py",
            source,
            source,
            "render_lines",
            [2 + 5 * i for i in range(functions)],
        )
    assert len(sites) == functions
    return visits


def test_alias_enrichment_work_grows_linearly_with_the_file(monkeypatch) -> None:
    # Issue #2224（Codex P2）：每个绑定行不得重新遍历整个文件——函数数每多 10 个，
    # 遍历的节点数增加同样多（线性），而不是越来越多（平方）。
    ten, twenty, thirty = (_walk_visits(monkeypatch, n) for n in (10, 20, 30))

    assert twenty - ten == thirty - twenty


@pytest.mark.parametrize(
    "rebinding",
    [
        "    rl = items\n",
        "    rl += 1\n",
        "    (rl := items)\n",
        "    for rl in items:\n        pass\n",
        "    with items as rl:\n        pass\n",
        "    del rl\n",
        "    def rl():\n        pass\n",
        "    class rl:\n        pass\n",
        "    try:\n        pass\n    except Exception as rl:\n        pass\n",
        "    import os as rl\n",
        "    match items:\n        case [*rl]:\n            pass\n",
        "    match items:\n        case {**rl}:\n            pass\n",
        "    def swap():\n        nonlocal rl\n        rl = items\n",
        # PR #2226 Codex P2：分开写的多条 nonlocal 声明，每一条都要算（两种先后顺序）。
        "    def swap():\n        nonlocal first\n        nonlocal rl\n        rl = items\n",
        "    def swap():\n        nonlocal rl\n        nonlocal first\n        rl = items\n",
        "    [(rl := item) for item in items]\n",
    ],
)
def test_every_rebinding_form_ends_the_alias_lifetime(rebinding) -> None:
    # Issue #2224：模块说明里列出的每种改绑都结束别名的生存期，之后的 `rl(1)` 不点名。
    source = (
        "def f(console, items):\n"
        "    rl = console.render_lines\n"
        "    first = rl(0)\n" + rebinding + "    return first, rl(1)\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 3, "alias": "rl"}]


def _rebound_on_line_4(rebinding: str) -> str:
    """第 2 行绑定、第 3 行经别名调用、第 4 行起是改绑（及同一行的读取）。"""
    return (
        "def f(console, items, other):\n"
        "    rl = console.render_lines\n"
        "    first = rl(0)\n" + rebinding + "    return first\n"
    )


@pytest.mark.parametrize(
    "rebinding",
    [
        "    rl = other; rl(2)\n",
        "    del rl; rl(2)\n",
        "    import os as rl; rl(2)\n",
        "    (rl := other) and rl(2)\n",
        "    for rl in items: rl(2)\n",
        "    with items as rl: rl(2)\n",
        "    def rl(): return rl(2)\n",
        "    try:\n        pass\n    except Exception as rl: rl(2)\n",
        "    match items:\n        case rl if rl(2):\n            pass\n",
    ],
)
def test_read_after_a_same_line_rebinding_is_not_named(rebinding) -> None:
    # PR #2226 负责人评审 8301500398：新绑定生效之后、与改绑同一行的读取读到的是新值，
    # 不点名；只剩第 3 行。
    source = _rebound_on_line_4(rebinding)

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 3, "alias": "rl"}]


@pytest.mark.parametrize(
    "rebinding",
    [
        "    rl = rl(2)\n",
        "    rl += rl(2)\n",
        "    (rl := rl(2))\n",
        "    for rl in rl(2): pass\n",
        "    with rl(2) as rl: pass\n",
        "    def rl(x=rl(2)): pass\n",
        "    class rl(rl(2)): pass\n",
        "    class rl: x = rl(2)\n",
    ],
)
def test_read_evaluated_before_the_rebinding_takes_effect_is_named(rebinding) -> None:
    # PR #2226 负责人评审 8301500398：改绑语句里先于新绑定求值的读取（右侧、迭代对象、
    # 上下文表达式、默认值、基类、类体）读到的仍是别名，第 4 行点名。
    source = _rebound_on_line_4(rebinding)

    assert _alias_sites_of(source) == [
        {"file": "pkg/m.py", "line": 3, "alias": "rl"},
        {"file": "pkg/m.py", "line": 4, "alias": "rl"},
    ]


def test_read_in_a_multiline_rebinding_right_side_is_named() -> None:
    # Issue #2224（Codex P2 5121487588）：右侧先于改绑求值，跨行的第 4 行读到的仍是别名，
    # 点名；改绑之后的第 6 行不点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    rl = (\n"
        "        rl(1)\n"
        "    )\n"
        "    return rl(2)\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 4, "alias": "rl"}]


def test_annotated_binding_starts_an_alias() -> None:
    # Issue #2224：带注解的绑定 `rl: object = console.render_lines` 同样是别名，第 3 行点名。
    source = (
        "def f(console):\n    rl: object = console.render_lines\n    return rl(1)\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 3, "alias": "rl"}]


def test_line_already_listed_is_not_repeated() -> None:
    # Issue #2224：引用扫描已列出的行（第 3 行）不再作为别名使用重复给出。
    source = "def f(console):\n    rl = console.render_lines\n    return rl(1)\n"

    assert local_alias_sites("pkg/m.py", source, source, "render_lines", [2, 3]) == []


def test_binding_after_a_nested_function_belongs_to_the_enclosing_function() -> None:
    # Issue #2224：绑定行在已结束的内层函数 g 之后，属于外层函数 f，第 5 行点名。
    source = (
        "def f(console):\n"
        "    def g():\n"
        "        pass\n"
        "    rl = console.render_lines\n"
        "    return rl(1)\n"
    )

    assert _alias_sites_of(source, line=4) == [
        {"file": "pkg/m.py", "line": 5, "alias": "rl"}
    ]


def test_lambda_parameter_shadows_the_alias_but_its_default_does_not() -> None:
    # Issue #2224：lambda 的同名形参遮蔽别名（第 4 行不点名）；默认值在外层求值（第 3 行点名）。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    key = lambda rl=rl(1): (\n"
        "        rl(2)\n"
        "    )\n"
        "    return key\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 3, "alias": "rl"}]


def test_comprehension_variable_shadows_the_alias_but_its_first_iterable_does_not() -> (
    None
):
    # Issue #2224：推导式的 `for rl` 遮蔽别名（第 4 行不点名）；第一个迭代对象在外层
    # 求值（第 5 行点名）。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    return [\n"
        "        rl(0)\n"
        "        for rl in rl(1)\n"
        "    ]\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 5, "alias": "rl"}]


@pytest.mark.parametrize(
    "binding",
    [
        "        rl = items\n",
        "        def rl():\n            pass\n",
        "        class rl:\n            pass\n",
        "        try:\n            pass\n        except Exception as rl:\n            pass\n",
        "        import os as rl\n",
        "        for rl in items:\n            pass\n",
        "        with items as rl:\n            pass\n",
        "        match items:\n            case [*rl]:\n                pass\n",
    ],
)
def test_every_binding_form_in_an_inner_function_shadows_the_alias(binding) -> None:
    # Issue #2224：内层函数 g 里任何一种对 `rl` 的绑定都让 `rl` 成为 g 自己的局部名，
    # g 里的 `rl()` 不点名。
    source = (
        "def f(console, items):\n"
        "    rl = console.render_lines\n"
        "    def g():\n" + binding + "        return rl()\n"
        "    return g\n"
    )

    assert _alias_sites_of(source) == []


def test_walrus_inside_a_lambda_binds_the_lambda_not_the_function() -> None:
    # Issue #2224：推导式里 lambda 中的海象赋值绑定在 lambda（PEP 572），g 不绑定 `rl`，
    # g 里第 5 行读到的仍是外层别名。
    source = (
        "def f(console, items):\n"
        "    rl = console.render_lines\n"
        "    def g():\n"
        "        [(lambda: (rl := 1)) for _ in items]\n"
        "        return rl(0)\n"
        "    return g\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 5, "alias": "rl"}]


def test_module_level_binding_is_not_followed() -> None:
    # Issue #2224：范围只到绑定所在的函数，模块级别名不点名其使用。
    source = "import x\nrl = x.render_lines\nrl(1)\n"

    assert _alias_sites_of(source) == []


def test_unparsable_source_adds_no_alias_sites() -> None:
    # Issue #2224：源码无法解析时不加证据（绑定行本身仍由引用扫描列出）。
    source = "def f(console):\n    rl = console.render_lines\n    rl(1\n"

    assert _alias_sites_of(source) == []


def test_annotation_only_statement_keeps_the_alias() -> None:
    # Issue #2224（Codex P2）：`rl: object` 只加注解、不改绑，第 4 行的 `rl(1)` 仍调用目标方法。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    rl: object\n"
        "    return rl(1)\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 4, "alias": "rl"}]


def test_annotation_only_in_inner_function_shadows_the_alias() -> None:
    # Issue #2224：内层函数里的 `rl: int` 让 `rl` 成为它自己的局部名，第 5 行不点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n\n"
        "    def g():\n"
        "        rl: int\n"
        "        return rl\n\n"
        "    return g\n"
    )

    assert _alias_sites_of(source) == []


def test_global_declaration_in_inner_function_shadows_the_alias() -> None:
    # Issue #2224：`global rl` 让内层函数读模块级的 `rl`，不是外层别名，第 6 行不点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n\n"
        "    def g():\n"
        "        global rl\n"
        "        return rl(1)\n\n"
        "    return g\n"
    )

    assert _alias_sites_of(source) == []


@pytest.mark.parametrize(
    "declarations",
    [
        "        global other\n        global rl\n",
        "        global rl\n        global other\n",
    ],
)
def test_each_separate_global_declaration_shadows_the_alias(declarations) -> None:
    # PR #2226 Codex P2：`global other` 与 `global rl` 分两条写时，两条都要算；
    # 内层函数的 `rl(1)`（第 6 行）读模块级的 `rl`，不点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    def g():\n" + declarations + "        return rl(1)\n"
        "    return g\n"
    )

    assert _alias_sites_of(source) == []


def test_binding_in_a_class_body_is_not_a_function_local_alias() -> None:
    # PR #2226 Codex P2：函数里嵌套的类体中的 `rl = console.render_lines` 是类属性，
    # 不是函数的局部变量：方法里（第 5 行）和函数里（第 6 行）的 `rl(...)` 都不点名。
    source = (
        "def f(console):\n"
        "    class Panel:\n"
        "        rl = console.render_lines\n"
        "        def draw(self):\n"
        "            return rl(1)\n"
        "    return Panel, rl(2)\n"
    )

    assert _alias_sites_of(source, line=3) == []


@pytest.mark.skipif(
    sys.version_info < (3, 12), reason="type parameters need 3.12 (#2224)"
)
def test_type_parameter_of_inner_function_shadows_the_alias() -> None:
    # Issue #2224：`def g[rl]()` 的类型形参遮蔽别名，第 5 行不点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n\n"
        "    def g[rl]():\n"
        "        return rl\n\n"
        "    return g\n"
    )

    assert _alias_sites_of(source) == []


@pytest.mark.skipif(
    sys.version_info < (3, 12), reason="type statements need 3.12 (#2224)"
)
def test_type_statement_ends_the_alias_lifetime() -> None:
    # Issue #2224：`type rl = int` 改绑 `rl`，之后的 `rl(1)` 不点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    first = rl(0)\n"
        "    type rl = int\n"
        "    return first, rl(1)\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 3, "alias": "rl"}]


def test_walrus_in_comprehension_of_inner_function_shadows_the_alias() -> None:
    # Issue #2224：推导式里的 `rl := item` 绑定在 g（PEP 572），不是外层别名的改绑：
    # g 里的第 5 行不点名，外层第 6 行仍点名。
    source = (
        "def f(console, items):\n"
        "    rl = console.render_lines\n"
        "    def g():\n"
        "        [(rl := item) for item in items]\n"
        "        return rl(0)\n"
        "    return g, rl(1)\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 6, "alias": "rl"}]


@pytest.mark.parametrize(
    "definition",
    [
        "        def child(arg=(rl := other)): return arg\n",
        "        def child(*, arg=(rl := other)): return arg\n",
        "        @(rl := other)\n        def child(): pass\n",
        "        child = lambda arg=(rl := other): arg\n",
        "        class Child((rl := other)): pass\n",
    ],
    ids=["default", "keyword_default", "decorator", "lambda_default", "class_base"],
)
def test_walrus_in_definition_time_part_of_nested_definition_binds_in_g(
    definition,
) -> None:
    # Issue #2224（Codex P2 5121487594）：g 里嵌套定义的默认值、装饰器、基类在 g 中求值，
    # 其中的 `rl := other` 让 `rl` 成为 g 的局部名字：g 里的读取不点名，外层最后一行仍点名。
    source = (
        "def f(console, other):\n"
        "    rl = console.render_lines\n"
        "    def g():\n"
        f"{definition}"
        "        return rl(0)\n"
        "    return g, rl(1)\n"
    )
    last = source.count("\n")

    assert _alias_sites_of(source) == [
        {"file": "pkg/m.py", "line": last, "alias": "rl"}
    ]


@pytest.mark.parametrize(
    ("scope", "line"),
    [
        ("        def draw(self):\n            return rl(1)\n", 6),
        ("        draw = lambda self: rl(1)\n", 5),
        ("        drawn = [rl(item) for item in ()]\n", 5),
        ("        drawn = {item: rl(item) for item in ()}\n", 5),
    ],
)
def test_class_binding_does_not_hide_the_alias_from_scopes_in_its_body(
    scope, line
) -> None:
    # Issue #2224：类体里的 `rl = None` 只在类体内可见；类体中的函数、lambda、推导式
    # 读到的仍是外层别名，其中的 `rl(...)` 行点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    class Panel:\n"
        "        rl = None\n" + scope + "    return Panel\n"
    )

    assert _alias_sites_of(source) == [
        {"file": "pkg/m.py", "line": line, "alias": "rl"}
    ]


def test_nested_class_that_binds_the_name_still_passes_the_alias_to_its_methods() -> (
    None
):
    # Issue #2224：绑定 `rl` 的类里再嵌套一个也绑定 `rl` 的类，其方法读到的仍是外层别名，
    # 第 8 行点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    class Panel:\n"
        "        rl = None\n"
        "        class Inner:\n"
        "            rl = None\n"
        "            def draw(self):\n"
        "                return rl(1)\n"
        "    return Panel\n"
    )

    assert _alias_sites_of(source) == [{"file": "pkg/m.py", "line": 8, "alias": "rl"}]


@pytest.mark.skipif(
    sys.version_info < (3, 12), reason="type parameters need 3.12 (#2224)"
)
def test_method_type_parameter_in_a_binding_class_shadows_the_alias() -> None:
    # Issue #2224：绑定 `rl` 的类体中，方法 `draw[rl]` 的类型形参遮蔽外层别名，第 6 行不点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    class Panel:\n"
        "        rl = None\n"
        "        def draw[rl](self):\n"
        "            return rl\n"
        "    return Panel\n"
    )

    assert _alias_sites_of(source) == []


def test_default_in_class_that_binds_the_name_reads_the_class_variable() -> None:
    # Issue #2224：绑定 `rl` 的类体里，方法的默认值在类体中求值，读到的是 `rl = None`，不点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    class Panel:\n"
        "        rl = None\n"
        "        def draw(self, fn=rl):\n"
        "            return fn\n"
        "    return Panel\n"
    )

    assert _alias_sites_of(source) == []


@pytest.mark.skipif(
    sys.version_info < (3, 12), reason="type parameters need 3.12 (#2224)"
)
def test_decorator_and_defaults_of_a_generic_function_read_the_alias() -> None:
    # Issue #2224：同名类型形参 `def g[rl]` 下，装饰器（第 3 行）与默认值（第 5、6 行）
    # 在外层求值（语言参考“泛型函数”：注解在类型形参的作用域里，默认值与装饰器不在），
    # 点名；注解（第 7、8 行）读到的是类型形参，不点名。
    source = (
        "def f(console, deco):\n"
        "    rl = console.render_lines\n"
        "    @deco(rl)\n"
        "    def g[rl](\n"
        "        fn=rl,\n"
        "        *, key=rl,\n"
        "        other: rl = None,\n"
        "    ) -> rl:\n"
        "        return fn\n"
        "    return g\n"
    )

    assert _alias_sites_of(source) == [
        {"file": "pkg/m.py", "line": line, "alias": "rl"} for line in (3, 5, 6)
    ]


@pytest.mark.skipif(
    sys.version_info < (3, 12), reason="type statements need 3.12 (#2224)"
)
def test_type_statement_with_same_name_type_parameter_is_not_the_alias() -> None:
    # Issue #2224：`type Pair[rl] = tuple[rl, rl]` 的值里 `rl` 是类型形参，不点名。
    source = (
        "def f(console):\n"
        "    rl = console.render_lines\n"
        "    type Pair[rl] = tuple[rl, rl]\n"
        "    return Pair\n"
    )

    assert _alias_sites_of(source) == []
