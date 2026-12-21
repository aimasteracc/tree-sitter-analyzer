"""大索引的一跳调用关系视图（#2081）。

按名称登记定义，只解析能进入或离开查询名称的边。局部视图不进全图缓存，也不落盘。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import OrderedDict, defaultdict
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from . import call_graph_snapshot_inputs, navigation_index
from .cache import graph_input_rows
from .cache.generation_routing import resolve_index_location
from .cache.helpers import _build_function_entry
from .cached_edge_resolution import _split_qualifier
from .cached_reexport_binding import PackageReexportBinder
from .call_graph import (
    CachedCallGraph,
    _cyclic_gc_paused,
    _index_file_stamp,
    _resolve_edge,
)
from .call_graph_self_dispatch import SubclassIndex, collect_anonymous
from .graph.edge_store import NAVIGATION_FILTER
from .navigation_java import JavaNavigation
from .overload_stubs import drop_overload_stubs

MIN_INDEX_BYTES = 256 * 1024 * 1024
_MAX_VIEWS = 4
_LOCK = threading.Lock()


def large_index(root: str | None) -> bool:
    if not root:
        return False
    try:
        return Path(resolve_index_location(root).path).stat().st_size >= MIN_INDEX_BYTES
    except (OSError, ValueError):
        return False


def _extra_names(
    conn: sqlite3.Connection,
    relations: list[tuple[str, str]],
    extends: list[tuple[str, str]],
) -> dict[str, list[int]]:
    """一次找出仅凭被调名索引会遗漏的行，无需展开全部调用边。

    改名导入按原名绑定，完整调用的末段也可能与记录的名字不同。
    构造器另按类型名匹配。查询名限标识符，两种接收者拆分规则的结果都取末段。
    """
    rows = conn.execute(
        """SELECT id, callee_name, callee_full,
           CASE WHEN callee_resolution = 'project' AND instr(metadata, 'import_alias') > 0
                THEN json_extract(metadata, '$.import_alias.name') END AS renamed, kind, source_node_id, target_node_id
           FROM edges WHERE """
        + NAVIGATION_FILTER
        + " ORDER BY rowid"  # nosec B608 — 仅拼接固定索引谓词。
    )
    result: dict[str, list[int]] = defaultdict(list)
    for row_id, name, full, alias, kind, source, target in rows:
        if kind != "calls":
            relations.append((source, target))
            if kind == "extends":
                extends.append(relations[-1])
            continue
        for other in {
            alias,
            (full or name or "").rsplit(".", 1)[-1],
            (name or "").strip(),
        }:
            if other and other != name:
                result[other].append(row_id)
    return result


def _names(edges: list[dict[str, Any]], name: str) -> set[str] | None:
    """Java 一跳解析可能访问的名字。其他语言仍保留跨名扫描和嵌套定义。"""
    names = {name}
    for edge in edges:
        if edge["language"] != "java" or not edge["caller_file"].endswith(".java"):
            return None
        short = edge["callee_name"] or ""
        full = edge["callee_full"] or short
        names.update(
            (
                edge["caller_name"],
                short,
                short.strip(),
                full.rsplit(".", 1)[-1],
                _split_qualifier(full)[1],
                edge["import_alias_name"],
            )
        )
    return {n for n in names if n}


def _has_projection(conn: sqlite3.Connection) -> bool:
    """只有文件投影与已登记版本及行数相符才用名称索引。旧库保留原路径。"""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='ast_symbol_projection_state'"
    ).fetchone():
        return False
    return (
        conn.execute(
            """SELECT 1 FROM ast_index a LEFT JOIN ast_symbol_projection_state s
           ON s.file_path=a.file_path WHERE s.content_hash IS NOT a.content_hash
           OR s.symbol_count IS NOT (SELECT count(*) FROM ast_symbol_rows r
           WHERE r.file_path=a.file_path) LIMIT 1"""
        ).fetchone()
        is None
    )


def _definition_rows(
    conn: sqlite3.Connection,
    names: set[str],
    files: dict[str, int],
    include_anonymous: bool,
) -> Iterator[Any]:
    """由名称索引定位文件，按原始文件顺序逐个解码，保持同名候选优先级。"""
    paths: set[str] = set()
    keys = list(names)
    for start in range(0, len(keys), 500):
        chunk = keys[start : start + 500]
        marks = ",".join("?" * len(chunk))
        paths.update(
            row[0]
            for row in conn.execute(
                "SELECT file_path FROM ast_symbol_rows WHERE kind IN ('function','method') "  # nosec B608
                f"AND name IN ({marks})",
                chunk,
            )
            if row[0] in files
        )
    if include_anonymous:
        # 首次建立匿名类目录时只读一遍同时命中名称与匿名类的文件。
        # 强制按行号顺序流式扫描，避免 OR 多索引计划在内存里排序所有命中的 JSON。
        yield from conn.execute(
            graph_input_rows.FUNCTION_ROWS_SQL
            + " NOT INDEXED WHERE rowid IN (SELECT value FROM json_each(?)) OR "
            "(language='java' AND instr(symbols_json, 'java_anonymous')>0) ORDER BY rowid",
            (json.dumps([files[path] for path in paths]),),
        )
        return
    for path in sorted(paths, key=files.__getitem__):
        yield conn.execute(
            graph_input_rows.FUNCTION_ROWS_SQL + " WHERE file_path = ?", (path,)
        ).fetchone()


class _Index:
    """共享类型与文件目录，各视图单独保留实际访问的定义。"""

    def __init__(self, root: str, cache: Any) -> None:
        self.definitions = CachedCallGraph(root)
        self.java = JavaNavigation()
        self.relations: list[tuple[str, str]] = []
        self.extends: list[tuple[str, str]] = []
        self.views: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.files: dict[str, int] = {}
        self.projected: bool | None = None
        self.full = False
        self.anonymous_ready = False
        self.children: dict[str, set[str]] | None = None
        self.binding: Any = None
        conn = cache.get_conn()
        self.directory = navigation_index.read(
            root,
            conn,
            certified_copy=call_graph_snapshot_inputs.snapshot_key(cache) is not None,
        )
        if self.directory is None:
            self.extras = _extra_names(conn, self.relations, self.extends)
        else:
            self.extras = self.directory.extras
            self.relations = self.directory.relations
            self.children = self.directory.children
            self.java = self.directory.java
            self.binding = self.directory.binding
            self.files = {path: i for i, (path, _) in enumerate(self.directory.files)}
            self.projected = self.anonymous_ready = True

    def _register(
        self,
        graph: CachedCallGraph,
        conn: sqlite3.Connection,
        names: set[str] | None,
        callers: set[str],
        pending: dict[str, list[dict[str, Any]]],
    ) -> None:
        if names is not None and self.directory is not None:
            graph._index_function_refs(self.directory.definitions(names))
            return
        if self.full and names is None:
            graph._functions = self.definitions._functions
            graph._func_by_file = self.definitions._func_by_file
            graph._func_by_name = self.definitions._func_by_name
            graph._func_by_qualified = self.definitions._func_by_qualified
            return
        if names is not None:
            if not self.files:
                self.files = dict(
                    conn.execute(
                        "SELECT a.file_path,a.rowid FROM ast_index a WHERE EXISTS (SELECT 1 "
                        "FROM ast_symbol_rows r WHERE r.file_path=a.file_path AND "
                        "r.kind IN ('method','function')) ORDER BY a.rowid"
                    )
                )
                self.java.directory(conn)
            rows = _definition_rows(conn, names, self.files, not self.anonymous_ready)
        else:
            self.java = JavaNavigation()
            rows = iter(conn.execute(graph_input_rows.FUNCTION_ROWS_SQL))
        # 限制本次请求暂留的调用文件原始符号量，避免高扇入查询固定全部语法树。
        budget = 4 * 1024 * 1024
        for path, raw, language in rows:
            payload = json.loads(raw)
            if language == "java":
                if names is None:
                    self.java.register(path, payload)
                else:
                    if not self.anonymous_ready:
                        collect_anonymous(self.java.anonymous, path, payload)
                    if path in callers and len(raw) <= budget:
                        pending[path] = payload.get("symbols", [])
                        budget -= len(raw)
            entries = [
                _build_function_entry(symbol, path, language)
                for symbol in payload.get("symbols", [])
                if symbol.get("kind") in graph_input_rows._FUNCTION_KINDS
                and (names is None or symbol["name"] in names)
            ]
            if entries:
                graph._index_function_entries(drop_overload_stubs(entries))
        if names is None:
            self.directory = None
            self.full = True
            self.definitions._functions = graph._functions
            self.definitions._func_by_file = graph._func_by_file
            self.definitions._func_by_name = graph._func_by_name
            self.definitions._func_by_qualified = graph._func_by_qualified

    def view(self, root: str, cache: Any, name: str) -> CachedCallGraph:
        graph = CachedCallGraph(root, fallback=False)
        if name in self.views:
            self.views.move_to_end(name)
            graph._adopt_state(self.views[name])
            return graph
        conn = cache.get_conn()
        columns: list[tuple[str, list[Any]]] = [
            ("caller_name", [name]),
            ("callee_name", [name]),
        ]
        columns.append(("id", list(self.extras.get(name, ()))))
        rows = graph_input_rows.read_call_edge_rows_matching(conn, columns)
        edges = list(graph_input_rows.iter_edges(rows))
        names = _names(edges, name)
        if names is not None:
            if self.projected is None:
                self.projected = _has_projection(conn)
            if not self.projected or self.full:
                names = None
        callers = {edge["caller_file"] for edge in edges}
        pending: dict[str, list[dict[str, Any]]] = {}
        self._register(graph, conn, names, callers, pending)
        # _names 仅对纯 Java 边返回集合。其包和类型导入由 JavaNavigation 按需读取。
        # 混合语言仍需全量导入，供模块与别名解析。
        imports = cache.get_imports() if names is None else {}
        # 连接归调用方所有，返回的图不保留连接。
        graph._cache = cache
        try:
            subclasses = SubclassIndex(cache)
            subclasses._anonymous = self.java.anonymous
            subclasses.relations = self.relations
            subclasses._children = self.children
            binder = PackageReexportBinder(cache)
            binder.extends = self.extends
            if self.binding is not None:
                binder._index = self.binding
                binder._loaded = True
            resolver = graph._make_edge_resolver(
                imports,
                binder,
                subclasses,
                hierarchy_base=self.directory.hierarchy if self.directory else None,
                definition_files=set(self.files) if names is not None else None,
            )
            resolver.java_context_loader = lambda: self.java.bind(
                conn, graph._func_by_file if names is None else None, pending
            )
            records = [
                _resolve_edge(graph._func_by_name, resolver, edge) for edge in edges
            ]
            self.anonymous_ready = True
            self.children = subclasses._children
            self.binding = binder._index
            resolver.release_memos()
        finally:
            graph._cache = None
            graph._hierarchy_loader = None
        graph._apply_edge_records(records)
        graph._built = True
        graph._navigation_evidence = {}
        self.views[name] = graph._export_state()
        if len(self.views) > _MAX_VIEWS:
            self.views.popitem(last=False)
        return graph


_current: tuple[object, _Index] | None = None


def _identity(cache: Any) -> object:
    return call_graph_snapshot_inputs.snapshot_key(cache) or _index_file_stamp(cache)


def relation_graph(
    root: str | None, cache: Any, function: str
) -> CachedCallGraph | None:
    """按名称取局部图，仅用于单次查询一跳调用方或被调用方。"""
    global _current
    name = function.rsplit(".", 1)[-1]
    if not root or cache is None or not name.isidentifier() or not large_index(root):
        return None
    with _LOCK, _cyclic_gc_paused():
        # 这一跳可能跨数百个文件。限制已发布库的读连接，避免目录之外
        # 再常驻 64 MiB 页缓存和至多 256 MiB 映射页。每次请求可能换连接。
        if getattr(cache, "_read_only", False) is True:
            conn = cache.get_conn()
            conn.execute("PRAGMA mmap_size=0")
            conn.execute("PRAGMA cache_size=-8192")
        identity = _identity(cache)
        key = (root, identity)
        if identity is not None and _current is not None and _current[0] == key:
            index = _current[1]
        else:
            _current = None
            from . import navigation_read_ahead

            # 让同名边的随机读与目录载入重叠。工作线程不接触原连接。
            with ExitStack() as stack:
                navigation_read_ahead.submit(stack, cache, name)
                index = _Index(root, cache)
        # 名称本身带点的定义也能命中限定名，此时交由全图处理。
        graph = index.view(root, cache, name)
        if name != function and (
            function in graph._func_by_name
            or (
                not index.full
                and cache.get_conn()
                .execute(
                    "SELECT 1 FROM ast_symbol_rows WHERE name=? AND kind IN ('function','method') LIMIT 1",
                    (function,),
                )
                .fetchone()
                is not None
            )
        ):
            return None
        if identity is not None:
            if _identity(cache) != identity:
                _current = None
                return None
            _current = (key, index)
        if index.directory is not None and getattr(cache, "_read_only", False) is True:
            graph._navigation_calls = index.directory.call_inputs
        return graph
