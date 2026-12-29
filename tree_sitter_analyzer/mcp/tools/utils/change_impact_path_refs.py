"""按路径读取被改文件的测试，也是该文件的依赖（#2203）。

测试常把仓库里的源文件当作样本数据，用 ``ROOT / "pkg" / "mod.py"``、
``"pkg/mod.py"``、``os.path.join(ROOT, "pkg", "mod.py")``、
``Path(ROOT, "pkg", "mod.py")``、``ROOT.joinpath("pkg", "mod.py")``，
或它们的混合（``ROOT.joinpath("pkg") / "mod.py"``）定位。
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
        elif isinstance(node, ast.expr) and _path_parts(node) is not None:
            yield from _literal_runs(_path_segments(node))


def _path_parts(node: ast.AST) -> list[ast.expr] | None:
    """按顺序拼成路径的子表达式；不是路径拼接时为 ``None``。

    ``a / b``；``os.path.join(a, b)`` 与 ``Path(a, b)`` 的参数；``a.joinpath(b, c)``
    的接收者与参数。``"/".join(...)`` 这类字符串方法只看参数，不把接收者当路径段。
    """
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return [node.left, node.right]
    if isinstance(node, ast.Call):
        name = _callee_name(node.func)
        if name == "joinpath" and isinstance(node.func, ast.Attribute):
            return [node.func.value, *node.args]
        if name in _PATH_CALLS:
            return list(node.args)
    return None


def _path_segments(node: ast.expr) -> list[str | None]:
    """把嵌套的路径拼接展开成有序的路径段；不是字面量的段记为 ``None``。

    ``ROOT.joinpath("pkg", "mcp") / "server.py"`` 展开成
    ``[None, "pkg", "mcp", "server.py"]``。用显式栈，不随嵌套深度递归（#2075）。
    """
    segments: list[str | None] = []
    stack: list[ast.expr] = [node]
    while stack:
        current = stack.pop()
        parts = _path_parts(current)
        if parts is not None:
            stack.extend(reversed(parts))
        elif isinstance(current, ast.Constant) and isinstance(current.value, str):
            segments.append(current.value)
        else:
            segments.append(None)
    return segments


def _literal_runs(segments: Sequence[str | None]) -> Iterator[str]:
    """连续的字面量路径段各拼成一条路径；变量段把它们隔开。"""
    run: list[str] = []
    for segment in segments:
        if segment is None:
            if run:
                yield "/".join(run)
            run = []
        else:
            run.append(segment)
    if run:
        yield "/".join(run)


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
