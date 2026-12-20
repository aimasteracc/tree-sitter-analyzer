"""一跳导航的 Java 类型目录与按文件加载的继承证据。"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .call_graph_self_dispatch import collect_anonymous
from .synapse_resolver import _java_typed
from .synapse_resolver._imports import ImportEntry
from .synapse_resolver._java_context import JavaResolverContext, _collect_import_maps

if TYPE_CHECKING:
    from .call_graph import FunctionRef


class JavaNavigation:
    """共享已读文件的证据，文件读取器仅在单次解析中存活。"""

    def __init__(self) -> None:
        self.index = _java_typed.JavaTypeIndex()
        self.anonymous: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
        self.context: JavaResolverContext | None = None
        self.loaded: set[str] = set()

    def register(self, path: str, payload: dict[str, Any]) -> None:
        collect_anonymous(self.anonymous, path, payload)
        for symbol in payload.get("symbols", []):
            if symbol.get("kind") == "class" and symbol.get("name"):
                self.index.register_class(path, str(symbol["name"]), symbol)

    def bind(
        self, conn: sqlite3.Connection, definitions: dict[str, list[FunctionRef]]
    ) -> tuple[_java_typed.JavaTypeIndex, JavaResolverContext]:
        if self.context is None:
            _, self.context = _java_typed.load_java_call_context(
                conn, declarations=self.index
            )
        ctx = self.context

        def prepare(path: str) -> None:
            if path in self.loaded:
                return
            imports = [
                ImportEntry(
                    file_path=path,
                    language="java",
                    module_path=str(module or ""),
                    local_name=str(local or ""),
                    is_star=bool(star),
                    line=int(line or 0),
                )
                for module, local, star, line in conn.execute(
                    "SELECT module_path, local_name, is_star, line FROM ast_imports "
                    "WHERE file_path = ? AND language = 'java' ORDER BY id",
                    (path,),
                )
            ]
            positions = {
                (name, line): symbol_id
                for name, line, symbol_id in conn.execute(
                    "SELECT name, line, id FROM ast_symbol_rows WHERE file_path = ? "
                    "AND kind IN ('method', 'function')",
                    (path,),
                )
            }
            methods: dict[_java_typed.ClassKey, dict[str, list[tuple[int, int]]]] = {}
            for ref in definitions.get(path, []):
                symbol_id = positions.get((ref.name, ref.start_line))
                if ref.receiver and symbol_id is not None:
                    methods.setdefault((path, ref.receiver), {}).setdefault(
                        ref.name, []
                    ).append((ref.start_line, symbol_id))
            _collect_import_maps(ctx, path, imports)
            self.index.methods.update(methods)
            self.loaded.add(path)

        return replace(self.index, prepare_file=prepare), ctx
