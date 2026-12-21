"""在同一索引快照内核对 Kotlin 的类型、继承与签名。"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from ..cached_annotated_binding import ANNOTATED_RECEIVER


class _Types:
    def __init__(self, conn: Any) -> None:
        aliases: set[str] = set()
        self.files: dict[str, Any] = {}
        self.extensions: set[tuple[str, str]] = set()
        self.owners: dict[str, list[str]] = defaultdict(list)
        for path, raw in conn.execute(
            "SELECT file_path,symbols_json FROM ast_index WHERE language='kotlin'"
        ):
            payload = json.loads(raw)
            info = payload.get("kotlin_types")
            if info:
                self.files[path] = info
                aliases.update(info.get("aliases", ()))
                self.extensions.update((m, t) for m, t in info["extensions"])
            for sym in payload["symbols"]:
                if sym["kind"] == "class":
                    self.owners[sym["name"]].append(path)

        # 别名和扩展可能不在同一文件。未展开的别名不能用来排除竞争目标。
        self.extensions |= {(m, "Any") for m, t in self.extensions if t in aliases}

    def owner(self, path: str, name: str) -> str | None:
        info = self.files.get(path)
        paths = self.owners.get(name, [])
        if not info or info["blocked"] or name in info["imports"] or len(paths) != 1:
            return None
        other = self.files.get(paths[0])
        if (
            not other
            or other["blocked"]
            or other["package"] != info["package"]
            or name not in other["types"]
        ):
            return None
        return paths[0]

    def unambiguous(self, path: str, name: str, method: str) -> bool:
        pending = [(path, name)]
        visited = set()
        while pending:
            file, cls = pending.pop()
            if (
                cls in visited
                or (method, cls) in self.extensions
                or (method, "Any") in self.extensions
            ):
                return False
            visited.add(cls)
            info = self.files[file]
            for base in info["types"][cls]["parents"]:
                if (
                    info["imports"].get(base) == "java.io.Closeable"
                    and method != "close"
                ):
                    continue
                owner = self.owner(file, base)
                if not owner or method in self.files[owner]["types"][base]["methods"]:
                    return False
                pending.append((owner, base))
        return True


def _matches(signature: dict[str, Any], arguments: list[str]) -> bool:
    params = signature["params"]
    supplied = set()
    for index, arg in enumerate(arguments):
        if index >= len(params) or (arg and arg not in params):
            return False
        supplied.add(arg or params[index])
    return len(supplied) == len(arguments) and set(params) <= supplied.union(
        signature["optional"]
    )


def resolve_kotlin_receiver(
    hint: dict[str, Any], method: str, caller: str, ctx: Any
) -> Any:
    from . import ResolvedCallee

    if method in {"equals", "hashCode", "toString"} or not ctx.cache:
        return None
    types = getattr(ctx, "_kotlin_types", None)
    if types is None:
        types = ctx._kotlin_types = _Types(ctx.cache.get_conn())
    name = hint["type"]
    path = types.owner(caller, name)
    if not path or method in types.files[caller]["imports"]:
        return None
    sig = types.files[path]["types"][name]["methods"].get(method)
    if (
        not sig
        or not _matches(sig, hint["arguments"])
        or not types.unambiguous(path, name, method)
    ):
        return None
    ids = (
        ctx.cache.get_conn()
        .execute(
            "SELECT id FROM ast_symbol_rows WHERE file_path=? AND kind='method' AND name=? AND line=?",
            (path, method, sig["line"]),
        )
        .fetchall()
    )
    if len(ids) != 1:
        return None
    binding = {
        "source": hint["source"],
        "type": name,
        "type_file": path,
        "owner": name,
        "line": sig["line"],
        "confidence": 0.8,
    }
    return ResolvedCallee(ids[0][0], ANNOTATED_RECEIVER, path, binding=binding)
