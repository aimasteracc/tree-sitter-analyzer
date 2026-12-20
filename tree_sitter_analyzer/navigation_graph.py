"""One-hop relation views for large indexes (#2081).

Keep definition lookup global. Only resolve rows that can enter or leave a
requested name. Never put a partial view in the whole-graph memo or on disk.
"""

from __future__ import annotations

import sqlite3
import threading
from collections import OrderedDict, defaultdict
from pathlib import Path
from typing import Any

from . import call_graph_snapshot_inputs
from .cache import graph_input_rows
from .cache.generation_routing import resolve_index_location
from .cached_reexport_binding import PackageReexportBinder
from .call_graph import (
    CachedCallGraph,
    _cyclic_gc_paused,
    _index_file_stamp,
    _resolve_edge,
)
from .call_graph_self_dispatch import SubclassIndex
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


def _extra_names(conn: sqlite3.Connection) -> dict[str, list[int]]:
    """Find exceptions to the callee_name index once, without reading all edge objects.

    A renamed import can bind to the original spelling. A full call can also
    end in another name, or be a constructor whose type is stored separately.
    Both receiver splitters end in the last segment for identifier queries.
    """
    rows = conn.execute(
        """SELECT id, callee_name, callee_full,
           CASE WHEN callee_resolution = 'project' AND instr(metadata, 'import_alias') > 0
                THEN json_extract(metadata, '$.import_alias.name') END AS renamed
           FROM edges WHERE +kind = 'calls' AND (
              (callee_resolution = 'project' AND instr(metadata, 'import_alias') > 0)
              OR instr(callee_name, '.') > 0
              OR (callee_full LIKE 'new %' AND trim(callee_name) <> callee_name)
              OR (callee_full <> '' AND callee_full IS NOT callee_name
                  AND substr(callee_full, -length(callee_name)-1) IS NOT '.' || callee_name
                  AND callee_full IS NOT 'new ' || callee_name)
           )"""
    )
    result: dict[str, list[int]] = defaultdict(list)
    for row_id, name, full, alias in rows:
        for other in {
            alias,
            (full or name or "").rsplit(".", 1)[-1],
            (name or "").strip(),
        }:
            if other and other != name:
                result[other].append(row_id)
    return result


class _Index:
    """Connection-free, shared definitions and a bounded set of resolved views."""

    def __init__(self, root: str, cache: Any) -> None:
        self.definitions = CachedCallGraph(root)
        conn = cache.get_conn()
        # Overloads are grouped within a file. Decode one file at a time.
        for row in conn.execute(graph_input_rows.FUNCTION_ROWS_SQL):
            entries = graph_input_rows.FunctionRows([tuple(row)]).to_functions()
            self.definitions._index_function_entries(drop_overload_stubs(entries))
        self.java_context: tuple[Any, Any] | None = None
        self.imports = cache.get_imports()
        self.extras = _extra_names(conn)
        self.views: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def view(self, root: str, cache: Any, name: str) -> CachedCallGraph:
        graph = CachedCallGraph(root, fallback=False)
        if name in self.views:
            self.views.move_to_end(name)
            graph._adopt_state(self.views[name])
            return graph
        graph._functions = self.definitions._functions
        graph._func_by_file = self.definitions._func_by_file
        graph._func_by_name = self.definitions._func_by_name
        graph._func_by_qualified = self.definitions._func_by_qualified
        rows = graph_input_rows.read_call_edge_rows_matching(
            cache.get_conn(),
            [
                ("caller_name", [name]),
                ("callee_name", [name]),
                ("id", self.extras.get(name, [])),
            ],
        )
        # The caller owns the connection. Never retain it on a returned graph.
        graph._cache = cache
        try:
            resolver = graph._make_edge_resolver(
                self.imports, PackageReexportBinder(cache), SubclassIndex(cache)
            )
            # Java class/method and import maps are immutable index data. Only
            # share a successful load, never a resolver bound to a connection.
            if self.java_context is not None:
                resolver._java_call_context = self.java_context
                resolver._java_call_context_loaded = True
            records = [
                _resolve_edge(graph._func_by_name, resolver, edge)
                for edge in graph_input_rows.iter_edges(rows)
            ]
            self.java_context = resolver._java_call_context
            resolver.release_memos()
        finally:
            graph._cache = None
            graph._hierarchy_loader = None
        graph._apply_edge_records(records)
        graph._built = True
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
    """A name-scoped graph only for single-hop callers and callees."""
    global _current
    name = function.rsplit(".", 1)[-1]
    if not root or cache is None or not name.isidentifier() or not large_index(root):
        return None
    with _LOCK, _cyclic_gc_paused():
        identity = _identity(cache)
        key = (root, identity)
        if identity is not None and _current is not None and _current[0] == key:
            index = _current[1]
        else:
            _current = None
            index = _Index(root, cache)
        # A literal dotted definition can also match a qualified lookup.
        if name != function and function in index.definitions._func_by_name:
            return None
        graph = index.view(root, cache, name)
        if identity is not None:
            if _identity(cache) != identity:
                _current = None
                return None
            _current = (key, index)
        return graph
