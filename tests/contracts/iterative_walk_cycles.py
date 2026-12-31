"""互调环扫描。测试只比对结果，扫描本身不是测试。"""

from __future__ import annotations

import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = PROJECT_ROOT / "tree_sitter_analyzer"

# 有数字硬顶的互调。没有硬顶的树/图遍历不能进这张表。
_MUTUAL: dict[frozenset[tuple[str, str]], str] = {
    frozenset(
        {
            ("tree_sitter_analyzer/cache/_symbol_syntax.py", "_c_declarator_name"),
            (
                "tree_sitter_analyzer/cache/_symbol_syntax.py",
                "_parenthesized_c_declarator_name",
            ),
        }
    ): "声明符链在递归前检查 depth > 16",
    frozenset(
        {
            ("tree_sitter_analyzer/synapse_resolver/_java_scope.py", "_lookup"),
            ("tree_sitter_analyzer/synapse_resolver/_java_scope.py", "_lookup_qualified"),
            ("tree_sitter_analyzer/synapse_resolver/_java_scope.py", "_may_see_type"),
            ("tree_sitter_analyzer/synapse_resolver/_java_scope.py", "_supertypes_declare"),
        }
    ): "回到 _lookup 时深度加一，_lookup 在 depth > MAX_DEPTH（8）时返回 None",
    frozenset(
        {
            (
                "tree_sitter_analyzer/synapse_resolver/_javascript_object_exports.py",
                "ObjectExportResolver._local_value",
            ),
            (
                "tree_sitter_analyzer/synapse_resolver/_javascript_object_exports.py",
                "ObjectExportResolver._named_export",
            ),
        }
    ): "导入跳数在递归前检查 hops >= MAX_HOPS（4）",
    frozenset(
        {
            (
                "tree_sitter_analyzer/synapse_resolver/_es_module_binding.py",
                "EsModuleBinder.find",
            ),
            (
                "tree_sitter_analyzer/synapse_resolver/_es_module_binding.py",
                "EsModuleBinder._find",
            ),
            (
                "tree_sitter_analyzer/synapse_resolver/_es_module_binding.py",
                "EsModuleBinder._local",
            ),
        }
    ): "再导出深度在递归前检查 depth > MAX_DEPTH（16）",
    frozenset(
        {
            ("tree_sitter_analyzer/mcp/tools/callers_py_supertypes.py", "_attribute"),
            ("tree_sitter_analyzer/mcp/tools/callers_py_supertypes.py", "_import_value"),
            ("tree_sitter_analyzer/mcp/tools/callers_py_supertypes.py", "_lookup"),
            ("tree_sitter_analyzer/mcp/tools/callers_py_supertypes.py", "_module_binding"),
            ("tree_sitter_analyzer/mcp/tools/callers_py_supertypes.py", "_star_lookup"),
        }
    ): "导入链在递归前检查 hops > _HOPS_MAX（32）",
    frozenset(
        {
            (
                "tree_sitter_analyzer/mcp/tools/callers_csharp_overrides.py",
                "_Reader._closure_memo",
            ),
            (
                "tree_sitter_analyzer/mcp/tools/callers_csharp_overrides.py",
                "_Reader._nested_in_scope",
            ),
            (
                "tree_sitter_analyzer/mcp/tools/callers_csharp_overrides.py",
                "_Reader._simple",
            ),
            (
                "tree_sitter_analyzer/mcp/tools/callers_csharp_overrides.py",
                "_Reader.closure",
            ),
            (
                "tree_sitter_analyzer/mcp/tools/callers_csharp_overrides.py",
                "_Reader.direct",
            ),
            (
                "tree_sitter_analyzer/mcp/tools/callers_csharp_overrides.py",
                "_Reader.resolve",
            ),
        }
    ): "进入下一层 closure 之前检查 depth > 128",
    frozenset(
        {
            (
                "tree_sitter_analyzer/mcp/tools/callers_java_receiver_scope.py",
                "_supertype_may_be_inherited_member",
            ),
            (
                "tree_sitter_analyzer/mcp/tools/callers_java_receiver_scope.py",
                "member_may_shadow",
            ),
        }
    ): "递归前检查 depth >= _NESTING_MAX（8），每回一层加一",
}


def _index_file(relative: str, tree: ast.AST) -> dict[tuple[str, str], tuple[ast.AST, bool, str | None]]:
    found: dict[tuple[str, str], tuple[ast.AST, bool, str | None]] = {}

    def walk(
        node: ast.AST,
        prefix: list[str],
        parent_is_class: bool,
        class_qual: str | None,
        output: dict[tuple[str, str], tuple[ast.AST, bool, str | None]],
    ) -> None:
        body = node.body if isinstance(getattr(node, "body", None), list) else []
        for child in body:
            if isinstance(child, ast.ClassDef):
                walk(
                    child,
                    [*prefix, child.name],
                    True,
                    ".".join([*prefix, child.name]),
                    output,
                )
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = ".".join([*prefix, child.name])
                owner = class_qual if parent_is_class else None
                output[(relative, qual)] = (child, parent_is_class, owner)
                walk(child, [*prefix, child.name], False, owner, output)
                continue
            _index_nested(child, prefix, relative, output)

    # 递归闭包不捕获含有整棵语法树的字典。
    walk(tree, [], False, None, found)
    return found


def _index_nested(node: ast.AST, prefix: list[str], relative: str, found: dict) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual = ".".join([*prefix, child.name])
            found[(relative, qual)] = (child, False, None)
            _index_file_body(child, [*prefix, child.name], relative, found)
            continue
        if isinstance(child, ast.ClassDef):
            continue
        _index_nested(child, prefix, relative, found)


def _index_file_body(fn: ast.AST, prefix: list[str], relative: str, found: dict) -> None:
    body = fn.body if isinstance(getattr(fn, "body", None), list) else []
    for child in body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual = ".".join([*prefix, child.name])
            found[(relative, qual)] = (child, False, None)
            _index_file_body(child, [*prefix, child.name], relative, found)
        elif not isinstance(child, ast.ClassDef):
            _index_nested(child, prefix, relative, found)


def _function_facts(fn: ast.AST) -> tuple[set[str], list[ast.Call]]:
    names: set[str] = set()
    args = fn.args  # type: ignore[attr-defined]
    for group in (args.posonlyargs, args.args, args.kwonlyargs):
        names.update(arg.arg for arg in group)
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)

    # 先收齐整个作用域的绑定，再解析调用，后置赋值同样会遮蔽模块名。
    calls: list[ast.Call] = []
    pending = list(ast.iter_child_nodes(fn))
    while pending:
        node = pending.pop()
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.Call):
            calls.append(node)
        pending.extend(ast.iter_child_nodes(node))
    return names, calls


def _mutual_components() -> list[frozenset[tuple[str, str]]]:
    # _call_target 只解析同一文件的调用，因此互调环也只可能在文件内。
    found: list[frozenset[tuple[str, str]]] = []
    for file_path in PACKAGE.rglob("*.py"):
        relative = file_path.relative_to(PROJECT_ROOT).as_posix()
        found.extend(
            _file_components(relative, ast.parse(file_path.read_text(encoding="utf-8")))
        )
    return found


def _file_components(relative: str, tree: ast.Module) -> list[frozenset[tuple[str, str]]]:
    functions = _index_file(relative, tree)
    modules: dict[str, dict[str, str]] = {}
    methods: dict[tuple[str, str], dict[str, str]] = {}
    for (relative, qual), (fn, is_method, class_qual) in functions.items():
        if is_method and class_qual:
            methods.setdefault((relative, class_qual), {})[fn.name] = qual  # type: ignore[attr-defined]
        elif "." not in qual:
            modules.setdefault(relative, {})[fn.name] = qual  # type: ignore[attr-defined]
    edges: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for key, (fn, is_method, class_qual) in functions.items():
        relative = key[0]
        bound, calls = _function_facts(fn)
        nested = {
            child.name: f"{key[1]}.{child.name}"
            for child in fn.body  # type: ignore[attr-defined]
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for call in calls:
            target = _call_target(
                call, relative, bound, nested, is_method, class_qual, modules, methods
            )
            if target is not None:
                edges.setdefault(key, set()).add(target)
    return _components(list(functions), edges)


def _call_target(
    call: ast.Call,
    relative: str,
    bound: set[str],
    nested: dict[str, str],
    is_method: bool,
    class_qual: str | None,
    modules: dict[str, dict[str, str]],
    methods: dict[tuple[str, str], dict[str, str]],
) -> tuple[str, str] | None:
    func = call.func
    if isinstance(func, ast.Name):
        if func.id in bound:
            return None
        nested_qual = nested.get(func.id)
        if nested_qual:
            return relative, nested_qual
        module_qual = modules.get(relative, {}).get(func.id)
        if module_qual:
            return relative, module_qual
        return None
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in {"self", "cls"}
        and is_method
        and class_qual
    ):
        method = methods.get((relative, class_qual), {}).get(func.attr)
        if method:
            return relative, method
    return None


def _components(
    nodes: list[tuple[str, str]],
    edges: dict[tuple[str, str], set[tuple[str, str]]],
) -> list[frozenset[tuple[str, str]]]:
    index = 0
    stack: list[tuple[str, str]] = []
    on_stack: set[tuple[str, str]] = set()
    indexes: dict[tuple[str, str], int] = {}
    low: dict[tuple[str, str], int] = {}
    found: list[frozenset[tuple[str, str]]] = []

    def visit(node: tuple[str, str]) -> None:
        nonlocal index
        indexes[node] = low[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in edges.get(node, ()):
            if nxt not in indexes:
                visit(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in on_stack:
                low[node] = min(low[node], indexes[nxt])
        if low[node] == indexes[node]:
            comp: list[tuple[str, str]] = []
            while True:
                item = stack.pop()
                on_stack.remove(item)
                comp.append(item)
                if item == node:
                    break
            if len(comp) > 1:
                found.append(frozenset(comp))

    for node in nodes:
        if node not in indexes:
            visit(node)
    return found
