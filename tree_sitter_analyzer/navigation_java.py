"""一跳导航的 Java 类型目录与按文件加载的继承证据。"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from . import navigation_java_inputs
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
        self.packages: dict[str, str] | None = None
        self.context: JavaResolverContext | None = None
        self.loaded: set[str] = set()
        self.inputs: navigation_java_inputs.Manifest = {}

    def directory(self, conn: sqlite3.Connection) -> None:
        """全局只取类型名，基类与方法位置在实际访问文件时填充。"""
        for path, name in conn.execute(
            "SELECT a.file_path,r.name FROM ast_index a JOIN ast_symbol_rows r "
            "ON a.file_path=r.file_path WHERE r.kind='class' AND a.language='java' "
            "ORDER BY a.rowid,r.id"
        ):
            self.index.classes.setdefault(path, {})[name] = []

    def register(self, path: str, payload: dict[str, Any]) -> None:
        collect_anonymous(self.anonymous, path, payload)
        for symbol in payload.get("symbols", []):
            if symbol.get("kind") == "class" and symbol.get("name"):
                self.index.register_class(path, str(symbol["name"]), symbol)

    def bind(
        self,
        conn: sqlite3.Connection,
        definitions: dict[str, list[FunctionRef]] | None,
        pending: dict[str, list[dict[str, Any]]] | None = None,
    ) -> tuple[_java_typed.JavaTypeIndex, JavaResolverContext]:
        if self.context is None:
            _, self.context = _java_typed.load_java_call_context(
                conn, declarations=self.index, packages=self.packages
            )
        ctx = self.context

        def prepare(path: str) -> None:
            if path in self.loaded:
                return
            projected = navigation_java_inputs.read_file(conn, self.inputs.get(path))
            imports = [
                ImportEntry(
                    file_path=path,
                    language="java",
                    module_path=str(module or ""),
                    local_name=str(local or ""),
                    is_star=bool(star),
                    line=int(line or 0),
                )
                for module, local, star, line in (
                    projected[1]
                    if projected is not None
                    else conn.execute(
                        "SELECT module_path, local_name, is_star, line FROM ast_imports "
                        "WHERE file_path = ? AND language = 'java' ORDER BY id",
                        (path,),
                    )
                )
            ]
            positions = {
                (name, line): symbol_id
                for name, line, symbol_id in (
                    projected[2]
                    if projected is not None
                    else conn.execute(
                        "SELECT name, line, id FROM ast_symbol_rows WHERE file_path = ? "
                        "AND kind IN ('method', 'function')",
                        (path,),
                    )
                )
            }
            methods: dict[_java_typed.ClassKey, dict[str, list[tuple[int, int]]]] = {}
            # 继承证据跨名称共享。必须读齐访问文件的所有方法，不能用首个视图的子集。
            if definitions is None:
                symbols = (
                    projected[0] if projected is not None else (pending or {}).get(path)
                )
                if symbols is None:
                    raw = conn.execute(
                        "SELECT symbols_json FROM ast_index WHERE file_path = ?",
                        (path,),
                    ).fetchone()
                    if raw is None:
                        return
                    symbols = json.loads(raw[0]).get("symbols", [])
                for symbol in symbols:
                    if symbol.get("kind") == "class" and symbol.get("name"):
                        self.index.register_class(path, str(symbol["name"]), symbol)
                entries = [
                    (s.get("class"), s.get("name"), s.get("line", 0))
                    for s in symbols
                    if s.get("kind") in ("method", "function")
                ]
            else:
                entries = [
                    (ref.receiver, ref.name, ref.start_line)
                    for ref in definitions.get(path, [])
                ]
            for receiver, name, line in entries:
                symbol_id = positions.get((name, line))
                if receiver and name and symbol_id is not None:
                    methods.setdefault((path, receiver), {}).setdefault(
                        name, []
                    ).append((line, symbol_id))
            _collect_import_maps(ctx, path, imports)
            self.index.methods.update(methods)
            self.loaded.add(path)

        return replace(self.index, prepare_file=prepare), ctx
