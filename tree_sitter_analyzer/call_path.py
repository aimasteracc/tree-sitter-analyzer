#!/usr/bin/env python3
"""
Call Path Finder — BFS-based execution path discovery between two functions.

Finds all call chains from a source function to a target function using
the SQL-backed unified ``edges`` table (CALLS rows).  This is distinct from
callers (all X that call Y) and callees (all Y that X calls) — it
answers "how does execution reach from A to B?"

Two backends:
  - SQL-native: queries the ``edges`` table directly — O(k) per hop
  - In-memory: builds a :class:`CallGraph` and walks ``_callees`` / ``_callers`` maps
"""

from __future__ import annotations

import sqlite3
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .call_path_hops import (  # noqa: F401 -- re-exported
    _backward_hop,
    _bwd_hop,
    _bwd_state,
    _fwd_hop,
    _fwd_state,
    _graph_bwd_hop,
    _graph_bwd_state,
    _graph_fwd_hop,
    _graph_fwd_state,
    _resolution,
)
from .utils import setup_logger

logger = setup_logger(__name__)

# #1967：大图上的默认搜索必须自己停下来。最短层结束、节点数、耗时、
# 以及无文件约束的扇出，任一到达即停止。
_NODE_BUDGET = 20_000
_TIME_BUDGET_S = 5.0
_NAME_ONLY_FANOUT = 256


class _SearchBudget:
    """一次路径搜索的停止条件。reason 为空表示没有触达预算。"""

    def __init__(
        self,
        node_budget: int = _NODE_BUDGET,
        time_budget_s: float = _TIME_BUDGET_S,
        clock: Callable[[], float] | None = None,
        started: float | None = None,
    ) -> None:
        self.node_budget = node_budget
        self.time_budget_s = time_budget_s
        self.clock = clock or time.monotonic
        self.started = self.clock() if started is None else started
        self.visited = 0
        self.truncated = False
        self.reason = ""

    def hit(self, reason: str) -> None:
        self.truncated = True
        if not self.reason:
            self.reason = reason

    def note_visit(self) -> bool:
        self.visited += 1
        if self.visited > self.node_budget:
            self.hit("node_budget")
            return True
        return False

    def exhausted(self) -> bool:
        if self.visited > self.node_budget:
            self.hit("node_budget")
            return True
        if self.clock() - self.started >= self.time_budget_s:
            self.hit("time_budget")
            return True
        return False


def _cap_name_only(
    rows: list[Any], current_file: str | None, budget: _SearchBudget
) -> list[Any]:
    """无文件约束的展开最多保留固定条边，避免一个名字撑爆前沿。"""
    if current_file or len(rows) <= _NAME_ONLY_FANOUT:
        return rows
    budget.hit("name_only_fanout")
    return rows[:_NAME_ONLY_FANOUT]


# ---------------------------------------------------------------------------
# Unified edge-table SELECTs (B1.2)
#
# CALLS rows now live in the single ``edges`` table.  Real columns carry
# caller_name/callee_name/file_path; the remaining scalars (caller_line,
# callee_resolved_file) are read from the metadata JSON blob.  ``file_path`` is
# the caller's file (== legacy ``ast_call_edges.caller_file``), and ``line`` is
# the call-site line (== legacy ``callee_line``).  Aliases preserve the exact
# dict keys the BFS code downstream expects, so behaviour is unchanged.
# ---------------------------------------------------------------------------

_FORWARD_EDGE_SELECT = (
    "SELECT caller_name, file_path AS caller_file, callee_name, "
    "line AS callee_line, "
    "json_extract(metadata, '$.callee_resolved_file') AS callee_resolved_file, "
    "file_path "
    "FROM edges "
)

_BACKWARD_EDGE_SELECT = (
    "SELECT caller_name, file_path AS caller_file, "
    "json_extract(metadata, '$.caller_line') AS caller_line, "
    "line AS call_site_line, "
    "callee_name, "
    "json_extract(metadata, '$.callee_resolved_file') AS callee_resolved_file, "
    "file_path "
    "FROM edges "
)

# ---------------------------------------------------------------------------
# Shared target-matching predicate
# ---------------------------------------------------------------------------


def _target_match(
    name: str,
    file_: str | None,
    target: tuple[str, str | None],
) -> bool:
    """Return True when (name, file_) matches the target (name, file) pair."""
    target_name, target_file = target
    if name != target_name:
        return False
    if target_file and file_ and file_ != target_file:
        return False
    return True


def _lookup_in_visited(
    state: tuple[str, str | None],
    visited: dict[tuple[str, str | None], list[dict[str, Any]]],
) -> tuple[bool, list[dict[str, Any]]]:
    """Lookup *state* in *visited*, also accepting a name-only (file=None) wildcard.

    #797: bidirectional BFS stores visited nodes keyed by (name, file).  When
    the caller did not specify a target file the backward frontier is seeded
    with (target, None), but the forward frontier discovers the same node as
    (target, resolved_file).  An exact dict lookup then misses the intersection.
    This helper checks both the exact key and the name-only key so that a
    missing file acts as a wildcard (i.e. any file matches when the other side
    has no file constraint).

    Only the (name, None) wildcard is checked — a state with a concrete file
    never wildcards against another concrete file, so cross-file false matches
    cannot occur.
    """
    if state in visited:
        return True, visited[state]
    # Wildcard: if visited has an entry with no file constraint for this name,
    # treat it as a match regardless of our resolved file.
    if state[1] is not None:
        name_only = (state[0], None)
        if name_only in visited:
            return True, visited[name_only]
    return False, []


def _store_tail(
    tails: dict[tuple[str, str | None], list[list[dict[str, Any]]]],
    state: tuple[str, str | None],
    path: list[dict[str, Any]],
) -> str:
    """记下到达 state 的一条路径。

    first 是第一次到达，可以继续展开。alt 是另一条等长路径，只记录不展开。
    ignore 是更长的重复到达。
    """
    stored = tails.get(state)
    if stored is None:
        tails[state] = [path]
        return "first"
    if stored and len(path) == len(stored[0]):
        signature = _path_signature(path)
        if all(_path_signature(item) != signature for item in stored):
            stored.append(path)
            return "alt"
    return "ignore"


def _tails_for(
    state: tuple[str, str | None],
    tails: dict[tuple[str, str | None], list[list[dict[str, Any]]]],
) -> list[list[dict[str, Any]]]:
    """取出 state 的等长路径，缺文件时按名字通配。"""
    if state in tails:
        return tails[state]
    if state[1] is not None:
        wildcard = tails.get((state[0], None))
        if wildcard is not None:
            return wildcard
    return []


def _append_meetings(
    new_path: list[dict[str, Any]],
    other_tails: list[list[dict[str, Any]]],
    paths: list[CallChain],
    seen_paths: set[tuple[tuple[str, str, str, str], ...]],
    max_paths: int,
) -> None:
    for tail in other_tails:
        if len(paths) >= max_paths:
            return
        full_path = new_path + tail
        signature = _path_signature(full_path)
        if signature not in seen_paths:
            seen_paths.add(signature)
            paths.append(_make_chain(full_path))


# ---------------------------------------------------------------------------
# Generic BFS engines
# ---------------------------------------------------------------------------


def _bfs_sql_core(
    conn: sqlite3.Connection,
    start_name: str,
    start_file: str | None,
    target_key: tuple[str, str | None],
    max_depth: int,
    max_paths: int,
    query_fn: Callable,
    state_fn: Callable,
    hop_fn: Callable,
    prepend: bool,
    budget: _SearchBudget | None = None,
) -> list[Any]:
    """单向 BFS。找到最短层后不再向更深处扩展，并遵守节点/时间/扇出预算。"""
    budget = budget or _SearchBudget()
    queue: deque[tuple[str, str | None, list[dict[str, Any]]]] = deque(
        [(start_name, start_file, [])]
    )
    visited: set[tuple[str, str | None]] = {(start_name, start_file)}
    budget.note_visit()
    paths: list[Any] = []
    shortest: int | None = None
    while queue and len(paths) < max_paths and not budget.exhausted():
        current_name, current_file, path = queue.popleft()
        if len(path) >= max_depth:
            continue
        if shortest is not None and len(path) >= shortest:
            continue
        rows = _cap_name_only(
            list(query_fn(conn, current_name, current_file)),
            current_file,
            budget,
        )
        for row in rows:
            if len(paths) >= max_paths or budget.exhausted():
                break
            hop = hop_fn(current_name, current_file, row)
            new_path = [hop] + path if prepend else path + [hop]
            state = state_fn(row)
            if _target_match(state[0], state[1], target_key):
                paths.append(_make_chain(new_path))
                if shortest is None or len(new_path) < shortest:
                    shortest = len(new_path)
            elif state not in visited and (
                shortest is None or len(new_path) < shortest
            ):
                visited.add(state)
                if budget.note_visit():
                    break
                queue.append((*state, new_path))
    return paths


def _bfs_graph_core(
    get_neighbors: Callable,
    start_name: str,
    start_file: str | None,
    target_key: tuple[str, str | None],
    max_depth: int,
    max_paths: int,
    paths: list[Any],
    state_fn: Callable,
    hop_fn: Callable,
    prepend: bool,
    budget: _SearchBudget | None = None,
) -> None:
    """内存图上的单向 BFS，停止规则与 SQL 路径相同。"""
    budget = budget or _SearchBudget()
    queue: deque[tuple[str, str | None, list[dict[str, Any]]]] = deque(
        [(start_name, start_file, [])]
    )
    visited: set[tuple[str, str | None]] = {(start_name, start_file)}
    budget.note_visit()
    shortest: int | None = None
    while queue and len(paths) < max_paths and not budget.exhausted():
        current_name, current_file, path = queue.popleft()
        if len(path) >= max_depth:
            continue
        if shortest is not None and len(path) >= shortest:
            continue
        neighbors = _cap_name_only(
            list(get_neighbors(current_name, current_file)),
            current_file,
            budget,
        )
        for neighbor in neighbors:
            if len(paths) >= max_paths or budget.exhausted():
                break
            hop = hop_fn(current_name, current_file, neighbor)
            new_path = [hop] + path if prepend else path + [hop]
            state = state_fn(neighbor)
            if _target_match(state[0], state[1], target_key):
                paths.append(_make_chain(new_path))
                if shortest is None or len(new_path) < shortest:
                    shortest = len(new_path)
            elif state not in visited and (
                shortest is None or len(new_path) < shortest
            ):
                visited.add(state)
                if budget.note_visit():
                    break
                queue.append((*state, new_path))


@dataclass
class CallChain:
    """A single call chain from source to target."""

    hops: list[dict[str, Any]] = field(default_factory=list)
    total_hops: int = 0
    files_crossed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "hops": self.hops,
            "total_hops": self.total_hops,
            "files_crossed": self.files_crossed,
        }


@dataclass
class CallPathResult:
    """Result of a call path search."""

    source: str
    target: str
    paths: list[CallChain] = field(default_factory=list)
    data_source: str = "unknown"
    truncated: bool = False
    truncation_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "path_count": len(self.paths),
            "truncated": self.truncated,
            "truncation_reason": self.truncation_reason,
            "data_source": self.data_source,
            "paths": [p.to_dict() for p in self.paths],
        }


def _files_in_chain(hops: list[dict[str, Any]]) -> int:
    seen: set[str] = set()
    for hop in hops:
        f = hop.get("file", "")
        if f:
            seen.add(f)
    return len(seen)


def _make_chain(path: list[dict[str, Any]]) -> CallChain:
    """Construct a CallChain from a hop list."""
    return CallChain(
        hops=path, total_hops=len(path), files_crossed=_files_in_chain(path)
    )


def _path_signature(
    path: list[dict[str, Any]],
) -> tuple[tuple[str, str, str, str], ...]:
    """Stable signature for a hop list, used to dedup equivalent paths.

    #968: the signature must incorporate each node's file identity, not just the
    bare symbol name.  Two genuinely distinct chains that differ only by the file
    of an intermediate node — e.g. ``s -> pkg1.py:worker -> t`` vs
    ``s -> pkg2.py:worker -> t`` — share the same ``(caller, callee)`` name pairs
    and would otherwise collapse to one signature, silently dropping a real path.
    Including ``caller_file`` / ``callee_file`` keeps distinct-by-file chains
    while still deduping genuinely identical ones.
    """
    return tuple(
        (
            hop.get("caller", ""),
            hop.get("caller_file", ""),
            hop.get("callee", ""),
            hop.get("callee_file", ""),
        )
        for hop in path
    )


class CallPathFinder:
    """Find execution paths between two functions via BFS on call edges.

    Parameters
    ----------
    project_root : str
        Root directory of the project to analyse.
    cache : ASTCache | None
        Optional pre-built cache.  When *None* the finder will attempt
        to open one on first query; if that also fails it falls back
        to an in-memory :class:`CallGraph`.
    """

    def __init__(self, project_root: str, cache: Any | None = None) -> None:
        self._project_root = project_root
        self._cache = cache
        self._data_source = "unknown"
        self.node_budget = _NODE_BUDGET
        self.time_budget_s = _TIME_BUDGET_S
        self._clock: Callable[[], float] = time.monotonic

    def _new_budget(self) -> _SearchBudget:
        clock = self._clock
        return _SearchBudget(
            node_budget=self.node_budget,
            time_budget_s=self.time_budget_s,
            clock=clock,
            started=clock(),
        )

    @staticmethod
    def _pack_result(
        source: str,
        target: str,
        paths: list[CallChain],
        max_paths: int,
        budget: _SearchBudget,
    ) -> CallPathResult:
        kept = paths[:max_paths]
        return CallPathResult(
            source=source,
            target=target,
            paths=kept,
            truncated=budget.truncated or len(paths) >= max_paths,
            truncation_reason=budget.reason,
        )

    def _try_get_cache(self) -> Any:
        if self._cache is not None:
            return self._cache
        try:
            from .ast_cache import ASTCache

            cache = ASTCache(self._project_root)
            if cache.has_call_edges() or cache.get_stats().get("total_files", 0) > 0:
                self._cache = cache
                return cache
            cache.close()
        except Exception:
            pass
        return None

    def find_path(
        self,
        source_function: str,
        target_function: str,
        source_file: str | None = None,
        target_file: str | None = None,
        max_depth: int = 10,
        max_paths: int = 5,
        direction: str = "forward",
    ) -> CallPathResult:
        """Find call paths from *source_function* to *target_function*.

        Parameters
        ----------
        source_function : str
            Name of the starting function.
        target_function : str
            Name of the destination function.
        source_file : str | None
            Optional file to disambiguate the source function.
        target_file : str | None
            Optional file to disambiguate the target function.
        max_depth : int
            Maximum BFS depth (default 10).
        max_paths : int
            Maximum number of paths to return (default 5).
        direction : str
            ``"forward"`` (follow callees from source),
            ``"backward"`` (follow callers from target),
            or ``"bidirectional"`` (BFS from both ends, meet in middle).
        """
        cache = self._try_get_cache()
        if cache is not None and cache.has_call_edges():
            if direction == "bidirectional":
                result = self._bidirectional_sql(
                    cache,
                    source_function,
                    target_function,
                    source_file,
                    target_file,
                    max_depth,
                    max_paths,
                )
            elif direction == "backward":
                result = self._bfs_sql_backward(
                    cache,
                    source_function,
                    target_function,
                    source_file,
                    target_file,
                    max_depth,
                    max_paths,
                )
            else:
                result = self._bfs_sql_forward(
                    cache,
                    source_function,
                    target_function,
                    source_file,
                    target_file,
                    max_depth,
                    max_paths,
                )
            result.data_source = "sql"
            return result

        return self._fallback_graph(
            source_function,
            target_function,
            source_file,
            target_file,
            max_depth,
            max_paths,
            direction,
        )

    def _bfs_sql_forward(
        self,
        cache: Any,
        source_function: str,
        target_function: str,
        source_file: str | None,
        target_file: str | None,
        max_depth: int,
        max_paths: int,
    ) -> CallPathResult:
        budget = self._new_budget()
        paths = _bfs_sql_core(
            cache.get_conn(),
            source_function,
            source_file,
            (target_function, target_file),
            max_depth,
            max_paths,
            self._query_forward_edges,
            _fwd_state,
            _fwd_hop,
            prepend=False,
            budget=budget,
        )
        return self._pack_result(
            source_function, target_function, paths, max_paths, budget
        )

    def _bfs_sql_backward(
        self,
        cache: Any,
        source_function: str,
        target_function: str,
        source_file: str | None,
        target_file: str | None,
        max_depth: int,
        max_paths: int,
    ) -> CallPathResult:
        budget = self._new_budget()
        paths = _bfs_sql_core(
            cache.get_conn(),
            target_function,
            target_file,
            (source_function, source_file),
            max_depth,
            max_paths,
            self._query_backward_edges,
            _bwd_state,
            _bwd_hop,
            prepend=True,
            budget=budget,
        )
        return self._pack_result(
            source_function, target_function, paths, max_paths, budget
        )

    def _bidirectional_sql(
        self,
        cache: Any,
        source_function: str,
        target_function: str,
        source_file: str | None,
        target_file: str | None,
        max_depth: int,
        max_paths: int,
    ) -> CallPathResult:
        conn = cache.get_conn()
        forward_tails: dict[tuple[str, str | None], list[list[dict[str, Any]]]] = {
            (source_function, source_file): [[]],
        }
        backward_tails: dict[tuple[str, str | None], list[list[dict[str, Any]]]] = {
            (target_function, target_file): [[]],
        }
        forward_queue: deque[tuple[str, str | None]] = deque(
            [(source_function, source_file)]
        )
        backward_queue: deque[tuple[str, str | None]] = deque(
            [(target_function, target_file)]
        )
        paths: list[CallChain] = []
        # #951: dedup paths by their hop signature so a meeting node discovered
        # by both the forward and backward pass in the same round is recorded once.
        seen_paths: set[tuple[tuple[str, str, str, str], ...]] = set()
        depth = 0
        half_depth = max(1, max_depth // 2)
        budget = self._new_budget()
        budget.note_visit()
        budget.note_visit()
        while forward_queue or backward_queue:
            # #1967：最短层已经有路径时不再向下搜；预算用尽同样停止。
            if depth >= half_depth or len(paths) >= max_paths or budget.exhausted():
                break
            next_forward: deque[tuple[str, str | None]] = deque()
            while forward_queue and len(paths) < max_paths and not budget.exhausted():
                current_name, current_file = forward_queue.popleft()
                rows = _cap_name_only(
                    self._query_forward_edges(conn, current_name, current_file),
                    current_file,
                    budget,
                )
                for row in rows:
                    if len(paths) >= max_paths or budget.exhausted():
                        break
                    callee_name = row["callee_name"]
                    # #735: definition file, not call-site file.
                    callee_file = row.get("callee_resolved_file") or ""
                    state = (callee_name, callee_file or None)
                    # #968: when current_file is unknown (e.g. the source seed had
                    # no file), fall back to the row's caller_file (file_path is the
                    # call-site/caller file).  This keeps the caller_file consistent
                    # with what the backward pass resolves for the same node, so the
                    # file-aware path signature dedups a chain found by both passes
                    # instead of treating "" vs the resolved file as two paths.
                    caller_file = current_file or row.get("caller_file") or ""
                    hop = {
                        "caller": current_name,
                        "caller_file": caller_file,
                        "callee": callee_name,
                        "callee_file": callee_file,
                        "line": row.get("callee_line", 0),
                        "call_site_line": row.get("callee_line", 0),
                        "callee_resolution": _resolution(row),
                    }
                    parents = forward_tails.get((current_name, current_file), [[]])
                    parent_path = parents[0] if parents else []
                    new_path = parent_path + [hop]
                    # 等长的另一条前缀也要留下，但不能再次展开。
                    kind = _store_tail(forward_tails, state, new_path)
                    if kind == "ignore":
                        continue
                    if kind == "first" and budget.note_visit():
                        break
                    other = _tails_for(state, backward_tails)
                    if other:
                        # 会合点在正向半轮出现时，把每一条等长尾巴都接上。
                        _append_meetings(new_path, other, paths, seen_paths, max_paths)
                        continue
                    if kind == "first":
                        next_forward.append(state)
            forward_queue = next_forward
            # 正向半轮已经有路径时，反向半轮只会得到更长的路径。
            if paths:
                break
            next_backward: deque[tuple[str, str | None]] = deque()
            while backward_queue and len(paths) < max_paths and not budget.exhausted():
                current_name, current_file = backward_queue.popleft()
                rows = _cap_name_only(
                    self._query_backward_edges(conn, current_name, current_file),
                    current_file,
                    budget,
                )
                for row in rows:
                    if len(paths) >= max_paths or budget.exhausted():
                        break
                    caller_name = row["caller_name"]
                    caller_file = row["caller_file"]
                    state = (caller_name, caller_file or None)
                    # #735: callee_resolved_file is the definition file of
                    # current_name; use it when target_file was not provided.
                    callee_def_file = (
                        row.get("callee_resolved_file") or current_file or ""
                    )
                    hop = _backward_hop(row, current_name, callee_def_file)
                    parents = backward_tails.get((current_name, current_file), [[]])
                    parent_path = parents[0] if parents else []
                    new_path = [hop] + list(parent_path)
                    kind = _store_tail(backward_tails, state, new_path)
                    if kind == "ignore":
                        continue
                    if kind == "first" and budget.note_visit():
                        break
                    other = _tails_for(state, forward_tails)
                    if other:
                        for forward_path in other:
                            if len(paths) >= max_paths:
                                break
                            _append_meetings(
                                forward_path, [new_path], paths, seen_paths, max_paths
                            )
                        continue
                    if kind == "first":
                        next_backward.append(state)
            backward_queue = next_backward
            depth += 1
            if paths:
                break
        return self._pack_result(
            source_function, target_function, paths, max_paths, budget
        )

    @staticmethod
    def _query_forward_edges(
        conn: sqlite3.Connection,
        caller_name: str,
        caller_file: str | None,
    ) -> list[dict[str, Any]]:
        try:
            if caller_file:
                rows = conn.execute(
                    _FORWARD_EDGE_SELECT
                    + "WHERE kind = 'calls' AND caller_name = ? AND file_path = ?",
                    (caller_name, caller_file),
                ).fetchall()
                # #734: intermediate nodes use callee_resolved_file || file_path
                # as their "file" — file_path is the *caller-side* file, but the
                # node's outgoing edges are stored under its *definition* file.
                # When the file-filtered query returns nothing, retry without the
                # filter so cross-file chains are not silently dead-ended.
                if not rows:
                    rows = conn.execute(
                        _FORWARD_EDGE_SELECT
                        + "WHERE kind = 'calls' AND caller_name = ? LIMIT ?",
                        (caller_name, _NAME_ONLY_FANOUT + 1),
                    ).fetchall()
            else:
                rows = conn.execute(
                    _FORWARD_EDGE_SELECT
                    + "WHERE kind = 'calls' AND caller_name = ? LIMIT ?",
                    (caller_name, _NAME_ONLY_FANOUT + 1),
                ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return []

    @staticmethod
    def _query_backward_edges(
        conn: sqlite3.Connection,
        callee_name: str,
        callee_file: str | None,
    ) -> list[dict[str, Any]]:
        try:
            if callee_file:
                rows = conn.execute(
                    _BACKWARD_EDGE_SELECT + "WHERE kind = 'calls' AND callee_name = ? "
                    "AND json_extract(metadata, '$.callee_resolved_file') = ?",
                    (callee_name, callee_file),
                ).fetchall()
                if not rows:
                    rows = conn.execute(
                        _BACKWARD_EDGE_SELECT
                        + "WHERE kind = 'calls' AND callee_name = ? "
                        "AND file_path = ?",
                        (callee_name, callee_file),
                    ).fetchall()
            else:
                rows = conn.execute(
                    _BACKWARD_EDGE_SELECT
                    + "WHERE kind = 'calls' AND callee_name = ? LIMIT ?",
                    (callee_name, _NAME_ONLY_FANOUT + 1),
                ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return []

    def _fallback_graph(
        self,
        source_function: str,
        target_function: str,
        source_file: str | None,
        target_file: str | None,
        max_depth: int,
        max_paths: int,
        direction: str,
    ) -> CallPathResult:
        try:
            from .call_graph import CallGraph

            graph = CallGraph(self._project_root)
            graph.build()
            self._data_source = "parse"
        except Exception as exc:
            logger.debug("fallback CallGraph build failed: %s", exc)
            return CallPathResult(
                source=source_function,
                target=target_function,
                data_source="error",
            )

        paths: list[CallChain] = []
        budget = self._new_budget()
        if direction in ("forward", "bidirectional"):
            self._bfs_graph_forward(
                graph,
                source_function,
                target_function,
                source_file,
                target_file,
                max_depth,
                max_paths,
                paths,
                budget=budget,
            )
        # #968: reconcile the backward pass.  The original gate (#797/#951) skipped
        # backward the moment forward found ANY path — but ``_bfs_graph_core`` marks
        # intermediate states visited within one direction, so the forward pass can
        # return only ONE chain through a shared meeting node and miss other,
        # genuinely-distinct chains.  The gate's real intent was to avoid DUPLICATE
        # paths, not to drop distinct ones.  So for bidirectional we now ALSO run
        # the backward pass when there's still room for more paths, collect its
        # chains separately, and merge only those whose (file-aware) signature is
        # not already present — adding distinct chains while the signature dedup
        # prevents the duplicate inflation the gate was added to fix.  A pure
        # backward search still runs backward unconditionally (forward never ran).
        if direction == "backward":
            self._bfs_graph_backward(
                graph,
                source_function,
                target_function,
                source_file,
                target_file,
                max_depth,
                max_paths,
                paths,
                budget=budget,
            )
        elif direction == "bidirectional" and len(paths) < max_paths:
            backward_paths: list[CallChain] = []
            self._bfs_graph_backward(
                graph,
                source_function,
                target_function,
                source_file,
                target_file,
                max_depth,
                max_paths,
                backward_paths,
                budget=budget,
            )
            seen = {_path_signature(p.hops) for p in paths}
            for chain in backward_paths:
                if len(paths) >= max_paths:
                    break
                sig = _path_signature(chain.hops)
                if sig not in seen:
                    seen.add(sig)
                    paths.append(chain)
        result = self._pack_result(
            source_function, target_function, paths, max_paths, budget
        )
        result.data_source = "parse"
        return result

    @staticmethod
    def _bfs_graph_forward(
        graph: Any,
        source_function: str,
        target_function: str,
        source_file: str | None,
        target_file: str | None,
        max_depth: int,
        max_paths: int,
        paths: list[CallChain],
        budget: _SearchBudget | None = None,
    ) -> None:
        _bfs_graph_core(
            graph.callees_of,
            source_function,
            source_file,
            (target_function, target_file),
            max_depth,
            max_paths,
            paths,
            _graph_fwd_state,
            _graph_fwd_hop,
            prepend=False,
            budget=budget,
        )

    @staticmethod
    def _bfs_graph_backward(
        graph: Any,
        source_function: str,
        target_function: str,
        source_file: str | None,
        target_file: str | None,
        max_depth: int,
        max_paths: int,
        paths: list[CallChain],
        budget: _SearchBudget | None = None,
    ) -> None:
        _bfs_graph_core(
            graph.callers_of,
            target_function,
            target_file,
            (source_function, source_file),
            max_depth,
            max_paths,
            paths,
            _graph_bwd_state,
            _graph_bwd_hop,
            prepend=True,
            budget=budget,
        )
