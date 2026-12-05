"""把带 ``::`` 的被调名对到定义所在文件（#2076）。

只在限定名能对上外层类型、命名空间或模块时给出文件。``std::``（以及 Rust 的
``core::`` / ``alloc::``）留空。限定名对不上项目内的类型或模块时，不退回裸名，
避免把 ``log::debug`` 接到项目里另一个同名定义。裸名在本模块里没有结论，调用方
继续走原来的裸名解析。Rust 的 ``pub use`` 和 ``pub extern crate`` 会先追到
定义所在的文件（#2076）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class QualifiedDef:
    """一条函数或方法定义。``owner`` 是类名，``namespace`` 是 C++ 命名空间。"""

    name: str
    file: str
    language: str
    owner: str = ""
    namespace: str = ""


@dataclass(frozen=True)
class RustModule:
    """Rust 文件在哪个 crate、哪条模块路径上。"""

    crate: str
    parts: tuple[str, ...]


_EXTERNAL_ROOTS = frozenset({"std", "core", "alloc"})


def resolve_qualified_file(
    callee_name: str,
    caller_file: str,
    *,
    language: str,
    definitions: list[QualifiedDef],
    rust_modules: dict[str, RustModule],
    aliases: dict[str, str],
    includes: set[str],
    reexports: dict[tuple[str, tuple[str, ...], str], str] | None = None,
) -> str | None:
    """限定名的定义文件。

    ``None`` 表示这不是要在这里解析的限定名（调用方按裸名处理）。
    空串表示限定名明确无法对上项目定义，不能再按裸名去猜。
    """
    rewritten = _apply_alias(callee_name, aliases)
    path = _strip_turbofish(rewritten)
    if "::" not in path:
        # ``use`` 把裸名指到一条路径时，按那条路径解析。
        if rewritten == callee_name:
            return None
        path = rewritten
        if "::" not in path:
            return None
    if path.startswith("std::") or path == "std":
        return ""
    if language == "rust" and _external_rust(path):
        return ""
    owner, simple = path.rsplit("::", 1)
    if not simple or not owner:
        return ""
    if owner == "Self":
        # 同一文件里的方法。``Self`` 不是 crate，也不能按项目里唯一的同名函数去猜。
        if any(
            item.name == simple
            and item.file == caller_file
            and _same_language(language, item.language)
            for item in definitions
        ):
            return caller_file
        return ""
    if language == "rust":
        module_file = _rust_module_file(
            owner, simple, caller_file, rust_modules, definitions
        )
        if module_file:
            return module_file
        if reexports:
            from .qualified_reexport import reexported_rust_file

            redirected = reexported_rust_file(
                f"{owner}::{simple}",
                caller_file,
                rust_modules,
                definitions,
                reexports,
            )
            if redirected is not None:
                return redirected
    matched = _owner_files(owner, simple, language, definitions)
    if len(matched) == 1:
        return next(iter(matched))
    if caller_file in matched:
        return caller_file
    included = matched & includes
    if len(included) == 1:
        return next(iter(included))
    if matched:
        return ""
    if language in ("cpp", "c"):
        # 宏展开的命名空间（``FMT_BEGIN_NAMESPACE``）在语法树上没有
        # namespace 节点。头文件被直接 include，且路径里有这段命名空间时，
        # 同名自由函数就是这条调用的定义。
        header = _included_namespace_function(
            owner, simple, caller_file, includes, definitions
        )
        if header:
            return header
    # 路径已经指向项目里的模块、类型或命名空间，但函数不在那里：留空。
    # 不退回“全项目唯一的同名函数”，否则 ``grep::cli::resolve_binary`` 会接到
    # 另一个 crate 里碰巧同名的定义（#2076）。
    return ""


def parse_rust_use(statement: str) -> dict[str, str]:
    """``use`` 语句里的本地名 → 路径。``*`` 不记入。"""
    text = statement.strip()
    if text.startswith("pub("):
        close = text.find(")")
        text = text[close + 1 :].strip() if close >= 0 else text
    elif text.startswith("pub "):
        text = text[4:].strip()
    if not text.startswith("use "):
        return {}
    body = text[4:].strip().rstrip(";").strip()
    found: dict[str, str] = {}
    stack: list[tuple[str, str]] = [("", body)]
    while stack:
        prefix, rest = stack.pop()
        rest = rest.strip()
        if not rest:
            continue
        brace = rest.find("{")
        if brace >= 0:
            head = rest[:brace].strip().strip(":")
            group, tail = _matching_group(rest[brace:])
            if group is None:
                continue
            joined = _join_path(prefix, head)
            for part in _split_top_commas(group):
                stack.append((joined, part))
            if tail.strip():
                stack.append((prefix, tail))
            continue
        path, _, alias = rest.partition(" as ")
        path = _join_path(prefix, path.strip())
        local = (alias.strip() or path.rsplit("::", 1)[-1]).strip()
        if local and local != "*" and path:
            found[local] = path
    return found


def rust_module_of(file_path: str, crate: str, crate_root: str) -> RustModule:
    """由 crate 根目录推出模块路径。``src/lib.rs`` 是 crate 根。"""
    root = crate_root.replace("\\", "/").rstrip("/")
    relative = file_path.replace("\\", "/")
    prefix = root + "/"
    if relative.startswith(prefix):
        relative = relative[len(prefix) :]
    if relative.startswith("src/"):
        relative = relative[4:]
    parts = [part for part in relative.split("/") if part]
    if parts and parts[-1] in ("lib.rs", "main.rs", "mod.rs"):
        parts = parts[:-1]
    elif parts and parts[-1].endswith(".rs"):
        parts[-1] = parts[-1][:-3]
    else:
        parts = []
    return RustModule(crate=crate, parts=tuple(parts))


def _apply_alias(callee_name: str, aliases: dict[str, str]) -> str:
    if "::" not in callee_name:
        return aliases.get(callee_name, callee_name)
    head, _, tail = callee_name.partition("::")
    target = aliases.get(head)
    if not target:
        return callee_name
    return f"{target}::{tail}" if tail else target


def _external_rust(path: str) -> bool:
    root = path.split("::", 1)[0]
    return root in _EXTERNAL_ROOTS


def _strip_turbofish(text: str) -> str:
    """去掉 ``::<...>``，留下 ``Foo::bar``。"""
    pieces: list[str] = []
    index = 0
    while index < len(text):
        if (
            text.startswith("::", index)
            and index + 2 < len(text)
            and text[index + 2] == "<"
        ):
            depth = 0
            cursor = index + 2
            while cursor < len(text):
                if text[cursor] == "<":
                    depth += 1
                elif text[cursor] == ">":
                    depth -= 1
                    if depth == 0:
                        cursor += 1
                        break
                cursor += 1
            index = cursor
            continue
        pieces.append(text[index])
        index += 1
    return "".join(pieces)


def _owner_files(
    owner: str, simple: str, language: str, definitions: list[QualifiedDef]
) -> set[str]:
    tail = owner.split("::")[-1].split("<", 1)[0]
    found: set[str] = set()
    for item in definitions:
        if item.name != simple or not _same_language(language, item.language):
            continue
        if _owner_matches(item, owner, tail):
            found.add(item.file)
    return found


def _owner_matches(item: QualifiedDef, owner: str, tail: str) -> bool:
    class_name = item.owner.split("<", 1)[0]
    namespace = item.namespace
    if class_name:
        if class_name not in (tail, owner) and not owner.endswith("::" + class_name):
            return False
        if "::" not in owner or owner == class_name:
            return True
        prefix = owner[: owner.rfind("::")]
        if not namespace:
            return class_name == tail
        return namespace == prefix or prefix.endswith("::" + namespace)
    if namespace:
        return namespace == owner or owner.endswith("::" + namespace)
    return False


def _rust_module_file(
    owner: str,
    simple: str,
    caller_file: str,
    modules: dict[str, RustModule],
    definitions: list[QualifiedDef],
) -> str:
    module = _resolve_rust_module(owner, caller_file, modules)
    if module is None:
        return ""
    files = {
        item.file
        for item in definitions
        if item.name == simple
        and item.language == "rust"
        and modules.get(item.file) == module
    }
    if len(files) == 1:
        return next(iter(files))
    return ""


def _resolve_rust_module(
    owner: str, caller_file: str, modules: dict[str, RustModule]
) -> RustModule | None:
    here = modules.get(caller_file)
    segments = owner.split("::")
    if segments[0] in ("crate", "self", "super"):
        if here is None:
            return None
        if segments[0] == "crate":
            parts = tuple(segments[1:])
        elif segments[0] == "self":
            parts = here.parts + tuple(segments[1:])
        else:
            parts_list = list(here.parts)
            index = 0
            while index < len(segments) and segments[index] == "super":
                if parts_list:
                    parts_list.pop()
                index += 1
            parts = tuple(parts_list) + tuple(segments[index:])
        return RustModule(crate=here.crate, parts=parts)
    crate = segments[0]
    parts = tuple(segments[1:])
    if any(item.crate == crate for item in modules.values()):
        return RustModule(crate=crate, parts=parts)
    return None


def _included_namespace_function(
    owner: str,
    simple: str,
    caller_file: str,
    includes: set[str],
    definitions: list[QualifiedDef],
) -> str:
    root = owner.split("::", 1)[0]
    if not root or root == "std":
        return ""
    files: set[str] = set()
    for item in definitions:
        if (
            item.name != simple
            or item.owner
            or not _same_language("cpp", item.language)
        ):
            continue
        if item.namespace and item.namespace not in (owner, root):
            if not owner.endswith("::" + item.namespace):
                continue
        if item.file != caller_file and item.file not in includes:
            continue
        if not _path_has_namespace(item.file, root):
            continue
        files.add(item.file)
    if caller_file in files:
        return caller_file
    if len(files) == 1:
        return next(iter(files))
    return ""


def _path_has_namespace(file_path: str, namespace: str) -> bool:
    path = "/" + file_path.replace("\\", "/")
    return (
        f"/{namespace}/" in path
        or path.endswith(f"/{namespace}.h")
        or path.endswith(f"/{namespace}.hpp")
    )


def _same_language(caller: str, owner: str) -> bool:
    if caller == owner:
        return True
    return {caller, owner} <= {"c", "cpp"}


def _join_path(prefix: str, path: str) -> str:
    path = path.strip()
    if not prefix:
        return path
    if not path:
        return prefix
    return f"{prefix}::{path}"


def _matching_group(text: str) -> tuple[str | None, str]:
    """``{a, b}tail`` → (``a, b``, ``tail``)。括号不配对时第一项是 None。"""
    if not text.startswith("{"):
        return None, text
    depth = 0
    for index, char in enumerate(text):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[1:index], text[index + 1 :]
    return None, ""


def _split_top_commas(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def discover_rust_crates(project_root: str, files: list[str]) -> dict[str, RustModule]:
    """每个 Rust 文件的 crate 名和模块路径。包名来自最近的 Cargo.toml。"""
    found: dict[str, RustModule] = {}
    cache: dict[str, tuple[str, str]] = {}
    root = os.path.realpath(project_root)
    for file_path in files:
        absolute = (
            file_path if os.path.isabs(file_path) else os.path.join(root, file_path)
        )
        absolute = os.path.realpath(absolute)
        crate_name, cargo_dir = _crate_for(root, os.path.dirname(absolute), cache)
        if not crate_name:
            continue
        module_root = _module_root(absolute, cargo_dir)
        found[file_path] = rust_module_of(absolute, crate_name, module_root)
    return found


def _module_root(file_path: str, cargo_dir: str) -> str:
    """模块根目录。二进制的 ``path = "crates/core/main.rs"`` 使根目录是 ``crates/core``。"""
    best = cargo_dir
    directory = os.path.dirname(file_path).replace("\\", "/")
    for candidate in _declared_roots(cargo_dir):
        normalized = candidate.replace("\\", "/")
        if directory == normalized or directory.startswith(normalized + "/"):
            if len(normalized) > len(best.replace("\\", "/")):
                best = candidate
    return best


def _declared_roots(cargo_dir: str) -> list[str]:
    cargo = os.path.join(cargo_dir, "Cargo.toml")
    roots: list[str] = []
    section = ""
    try:
        lines = open(cargo, encoding="utf-8").read().splitlines()
    except OSError:
        lines = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            section = stripped
            continue
        if (
            stripped.startswith("path")
            and "=" in stripped
            and (section.startswith("[[bin]]") or section.startswith("[lib]"))
        ):
            value = stripped.split("=", 1)[1].strip().strip('"').strip("'")
            roots.append(os.path.dirname(os.path.join(cargo_dir, value)))
    src = os.path.join(cargo_dir, "src")
    if os.path.isdir(src):
        roots.append(src)
    return roots


def _crate_for(
    project_root: str, directory: str, cache: dict[str, tuple[str, str]]
) -> tuple[str, str]:
    current = directory.replace("\\", "/")
    root = project_root.replace("\\", "/").rstrip("/")
    while True:
        if current in cache:
            return cache[current]
        cargo = os.path.join(current, "Cargo.toml")
        if os.path.isfile(cargo):
            name = _package_name(cargo) or os.path.basename(current)
            resolved = (name.replace("-", "_"), current)
            cache[current] = resolved
            return resolved
        if current == root or current in ("", "/", "."):
            cache[current] = ("", "")
            return "", ""
        parent = os.path.dirname(current)
        if parent == current:
            cache[current] = ("", "")
            return "", ""
        current = parent


def _package_name(cargo_path: str) -> str:
    in_package = False
    try:
        lines = open(cargo_path, encoding="utf-8").read().splitlines()
    except OSError:
        return ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            in_package = stripped == "[package]"
            continue
        if in_package and stripped.startswith("name") and "=" in stripped:
            value = stripped.split("=", 1)[1].strip().strip('"').strip("'")
            return value
    return ""
