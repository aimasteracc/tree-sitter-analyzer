"""把 Rust 的公开再导出追到定义所在的模块（#2076）。

``pub extern crate grep_printer as printer`` 让 ``grep::printer`` 指向另一个
crate。``pub use crate::color::default_color_specs`` 让这个名字出现在 crate
根上，定义仍在 ``color.rs``。限定名要顺着这两跳走到定义文件，而不是停在
再导出的模块上。私有 ``use`` 不是再导出。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .qualified_callee import QualifiedDef, RustModule

#: 再导出链的上限。超过就停，避免 ``pub use`` 互相指向时一直走。
_MAX_HOPS = 8

ReexportKey = tuple[str, tuple[str, ...], str]
ReexportMap = dict[ReexportKey, str]


def parse_rust_reexport(statement: str) -> dict[str, str]:
    """公开再导出的本地名 → 路径。私有 ``use`` 返回空。"""
    from .qualified_callee import parse_rust_use

    text = statement.strip()
    if text.startswith("pub("):
        close = text.find(")")
        text = text[close + 1 :].strip() if close >= 0 else ""
    elif text.startswith("pub "):
        text = text[4:].strip()
    else:
        return {}
    if text.startswith("extern crate "):
        body = text[len("extern crate ") :].strip().rstrip(";").strip()
        name, _, alias = body.partition(" as ")
        local = (alias or name).strip()
        target = name.strip()
        if local and target:
            return {local: target}
        return {}
    if text.startswith("use "):
        return parse_rust_use(text)
    return {}


def absolute_rust_path(path: str, module: RustModule) -> str:
    """把 ``crate`` / ``self`` / ``super`` 收成 ``crate名::模块::名字``。"""
    segments = [part for part in path.split("::") if part]
    if not segments:
        return ""
    head, *tail = segments
    if head == "crate":
        prefix: tuple[str, ...] = (module.crate,)
    elif head == "self":
        prefix = (module.crate, *module.parts)
    elif head == "super":
        parts = list(module.parts)
        index = 0
        pending = [head, *tail]
        while index < len(pending) and pending[index] == "super":
            if not parts:
                return ""
            parts.pop()
            index += 1
        prefix = (module.crate, *parts)
        tail = pending[index:]
    else:
        return path
    return "::".join(part for part in (*prefix, *tail) if part)


def index_rust_reexports(
    statements_by_file: dict[str, list[str]], modules: dict[str, RustModule]
) -> ReexportMap:
    """每个模块上的公开再导出。键是 ``(crate, 模块路径, 本地名)``。"""
    found: ReexportMap = {}
    for file_path, statements in statements_by_file.items():
        module = modules.get(file_path)
        if module is None:
            continue
        for statement in statements:
            for local, target in parse_rust_reexport(statement).items():
                absolute = absolute_rust_path(target, module)
                if absolute:
                    found.setdefault((module.crate, module.parts, local), absolute)
    return found


def reexported_rust_file(
    path: str,
    caller_file: str,
    modules: dict[str, RustModule],
    definitions: list[QualifiedDef],
    reexports: ReexportMap,
) -> str | None:
    """沿再导出落到的定义文件。

    ``None`` 表示这条路径没有离开字面模块（调用方继续原来的解析）。
    空串表示再导出落到了模块，但同名定义不止一个。
    """
    from .qualified_callee import _resolve_rust_module

    if not reexports or "::" not in path:
        return None
    landed = _land(path, caller_file, modules, reexports)
    if landed is None:
        return None
    module, name = landed
    owner, _, simple = path.rpartition("::")
    literal = _resolve_rust_module(owner, caller_file, modules)
    if literal is not None and literal == module and name == simple:
        return None
    files = {
        item.file
        for item in definitions
        if item.name == name
        and item.language == "rust"
        and modules.get(item.file) == module
    }
    if len(files) == 1:
        return next(iter(files))
    if files:
        return ""
    return None


def _land(
    path: str,
    caller_file: str,
    modules: dict[str, RustModule],
    reexports: ReexportMap,
) -> tuple[RustModule, str] | None:
    """沿再导出走到定义模块。跳数有上限，用循环而不是函数互相调用。"""
    from .qualified_callee import RustModule

    seen: set[str] = set()
    current = path
    for _hop in range(_MAX_HOPS + 1):
        if current in seen:
            return None
        seen.add(current)
        segments = [part for part in current.split("::") if part]
        if len(segments) < 2:
            return None
        located = _anchor(segments, caller_file, modules)
        if located is None:
            return None
        crate, parts, rest = located
        redirected: str | None = None
        while rest:
            if len(rest) == 1:
                name = rest[0]
                target = reexports.get((crate, parts, name))
                if not target:
                    return RustModule(crate, parts), name
                redirected = target
                break
            target = reexports.get((crate, parts, rest[0]))
            if target:
                redirected = f"{target}::{'::'.join(rest[1:])}"
                break
            parts = parts + (rest[0],)
            rest = rest[1:]
        if redirected is None:
            return None
        current = redirected
    return None


def _anchor(
    segments: list[str], caller_file: str, modules: dict[str, RustModule]
) -> tuple[str, tuple[str, ...], list[str]] | None:
    head = segments[0]
    here = modules.get(caller_file)
    if head in ("crate", "self", "super"):
        if here is None:
            return None
        if head == "crate":
            return here.crate, (), segments[1:]
        if head == "self":
            return here.crate, here.parts, segments[1:]
        parts = list(here.parts)
        index = 0
        while index < len(segments) and segments[index] == "super":
            if not parts:
                return None
            parts.pop()
            index += 1
        return here.crate, tuple(parts), segments[index:]
    if any(item.crate == head for item in modules.values()):
        return head, (), segments[1:]
    return None
