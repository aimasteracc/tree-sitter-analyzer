"""按路径读取被改文件的测试，也是该文件的依赖（#2203）。

测试常把仓库里的源文件当作样本数据，用 ``ROOT / "pkg" / "mod.py"``、
``"pkg/mod.py"``、``os.path.join(ROOT, "pkg", "mod.py")``、
``Path(ROOT, "pkg", "mod.py")`` 或 ``ROOT.joinpath("pkg", "mod.py")`` 定位。
导入图看不到这种依赖，只按导入和文件名
选测会漏掉这些测试，按选择验证就成了假绿。

只认能静态读出、至少含一层目录的路径：单独的文件名太常见，不能作为证据。
含变量的路径段不猜测，只取其中连续的字面量。
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path, PurePosixPath

_PATH_TYPES = frozenset(
    {"Path", "PurePath", "PosixPath", "PurePosixPath", "WindowsPath", "PureWindowsPath"}
)
# 参数按顺序拼成路径的调用：``os.path.join``、``joinpath`` 和多参数的 Path 构造。
_PATH_CALLS = _PATH_TYPES | {"join", "joinpath"}


def path_reference_tests(
    project_root: str,
    changed_files: Sequence[str],
    test_files: Iterable[str],
) -> dict[str, list[str]]:
    """被改文件（保持调用方写法）-> 以静态路径指向它的 Python 测试文件。"""
    targets = {_normalize(path): path for path in changed_files}
    names = {PurePosixPath(path).name for path in targets}
    found: dict[str, set[str]] = {}
    for test in sorted(test_files):
        refs = _static_paths_in(Path(project_root) / test, names)
        for normalized, original in targets.items():
            if any(_names_file(ref, normalized) for ref in refs):
                found.setdefault(original, set()).add(test)
    return {changed: sorted(tests) for changed, tests in found.items()}


def _static_paths_in(test_path: Path, names: set[str]) -> set[str]:
    """测试源码中能静态读出的路径；不含任何被改文件名的文件不解析。

    把原始字节交给 ``ast.parse``，按文件自己的 BOM 或 PEP 263 声明解码
    （docs/AI_LESSONS.md，PR #2190）。
    """
    if test_path.suffix != ".py":
        return set()
    try:
        raw = test_path.read_bytes()
    except OSError:
        return set()
    if not any(name.encode("utf-8") in raw for name in names):
        return set()
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, UnicodeDecodeError):
        return set()
    return set(_static_paths(tree))


def _static_paths(tree: ast.AST) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            yield from _literal_runs(_division_operands(node))
        elif isinstance(node, ast.Call) and _callee_name(node.func) in _PATH_CALLS:
            yield from _literal_runs(node.args)


def _division_operands(node: ast.expr) -> list[ast.expr]:
    """``a / b / c`` 左结合，展开成 ``[a, b, c]``；用循环，不随链长递归（#2075）。"""
    rights: list[ast.expr] = []
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        rights.append(node.right)
        node = node.left
    return [node, *reversed(rights)]


def _literal_runs(parts: Sequence[ast.expr]) -> Iterator[str]:
    """连续的字面量路径段各拼成一条路径；变量段把它们隔开。"""
    run: list[str] = []
    for part in parts:
        segment = _literal_segment(part)
        if segment is None:
            if run:
                yield "/".join(run)
            run = []
        else:
            run.append(segment)
    if run:
        yield "/".join(run)


def _literal_segment(node: ast.expr) -> str | None:
    """字面量路径段；``Path(Path("a"))`` 逐层剥开，用循环（#2075）。"""
    while (
        isinstance(node, ast.Call)
        and _callee_name(node.func) in _PATH_TYPES
        and len(node.args) == 1
        and not node.keywords
    ):
        node = node.args[0]
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _callee_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _normalize(path: str) -> str:
    parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
    return "/".join(parts)


def _names_file(ref: str, changed: str) -> bool:
    """``ref`` 至少两段，且与被改文件相同或是它在目录边界上的后缀。"""
    normalized = _normalize(ref)
    if "/" not in normalized:
        return False
    return changed == normalized or changed.endswith("/" + normalized)
