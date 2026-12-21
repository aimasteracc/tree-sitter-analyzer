"""把 Java 同名候选中有声明类型与继承链证据的调用点单独列出。"""

from __future__ import annotations

import sqlite3
from typing import Any

from ...navigation_java import JavaNavigation
from ...synapse_resolver._java_context import JavaResolverContext
from ...synapse_resolver._java_typed import ClassKey, resolve_type
from .callers_name_only import SITES_CAP


def _ancestors(
    conn: sqlite3.Connection, target: ClassKey, method: str
) -> set[ClassKey]:
    """只查本次涉及的基类。歧义、过深或不完整的路径不能提升候选。"""
    nav = JavaNavigation()
    nav.context = JavaResolverContext()
    index, ctx = nav.bind(conn, None)
    seen = {target}
    queue = [target]
    budget = 32
    for path, name in queue:
        methods = index.methods_for((path, name))
        if len(methods.get(method, ())) > 1:
            return set()
        for parent in index.classes.get(path, {}).get(name, []):
            budget -= 1
            if budget < 0:
                return set()
            head = parent.partition(".")[0]
            rows = conn.execute(
                "SELECT file_path FROM ast_symbol_rows WHERE kind='class' "
                "AND name=? AND file_path LIKE '%.java' LIMIT 2",
                (head,),
            ).fetchall()
            if len(rows) != 1:
                continue
            base_file = rows[0][0]
            index.methods_for((base_file, head))
            package = ctx.file_package.get(base_file, "")
            ctx.fqn_to_file[f"{package}.{head}" if package else head] = base_file
            base = resolve_type(parent, path, ctx, index)
            if base and base not in seen:
                seen.add(base)
                queue.append(base)
    return seen - {target}


def dispatch_sites(
    graph: Any,
    cache: Any,
    name: str,
    file_path: str | None,
    sites: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """仅交叉核对同一个调用行、已绑定声明和查询实现类的祖先。"""
    owner, _, method = name.rpartition(".")
    locations = {
        (s["file"], s["line"], s["caller"])
        for s in sites
        if s["file"].endswith(".java")
    }
    if not owner or not locations:
        return []
    try:
        refs = [
            ref
            for ref in graph.resolve_targets(name, file_path)
            if ref.receiver == owner and (not file_path or ref.file_path == file_path)
        ]
        if len(refs) != 1 or not refs[0].file_path.endswith(".java"):
            return []
        parents = _ancestors(cache.get_conn(), (refs[0].file_path, owner), method)
        if not parents:
            return []
        matches = {}
        for caller, decl, line in graph.call_edges():
            if decl.name != method or (decl.file_path, decl.receiver) not in parents:
                continue
            label = (
                f"{caller.receiver}.{caller.name}" if caller.receiver else caller.name
            )
            key = caller.file_path, line, label
            if key not in locations:
                continue
            binding = graph.edge_binding(caller, decl)
            if not binding or binding["type"] != decl.receiver:
                continue
            matches[key + (decl.file_path, decl.start_line)] = {
                "file": caller.file_path,
                "line": line,
                "caller": label,
                "static_target": f"{decl.receiver}.{method}",
                "declaration_file": decl.file_path,
                "declaration_line": decl.start_line,
                "receiver_type": binding["type"],
                "type_source": binding["source"],
            }
        return [matches[k] for k in sorted(matches)]
    except (sqlite3.Error, AttributeError, ValueError, TypeError, KeyError):
        return []


def attach_dispatch(result: dict[str, Any], sites: list[dict[str, Any]]) -> None:
    """不改变确定调用方、完整性和缺席证明。"""
    if not sites or result.get("stale"):
        return
    result.update(
        java_dispatch_sites=sites[:SITES_CAP],
        java_dispatch_sites_total=len(sites),
        java_dispatch_sites_truncated=len(sites) > SITES_CAP,
    )
    summary = result["agent_summary"]
    summary["summary_line"] += f" (possible Java dispatch sites: {len(sites)})"
    reminder = "Review java_dispatch_sites for possible runtime targets. "
    summary["next_step"] = reminder + summary["next_step"]
    result["next_step"] = reminder + result.get("next_step", "")
