"""把 Java 同名候选中有声明类型与继承链证据的调用点单独列出。"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from typing import Any

from ...navigation_java import JavaNavigation
from ...synapse_resolver._java_context import JavaResolverContext
from ...synapse_resolver._java_imports import _PACKAGE_MARKER
from ...synapse_resolver._java_typed import ClassKey, resolve_type
from . import callers_java_overrides as overrides
from .callers_java_supertypes import _NOT_OVERRIDABLE, _modifiers
from .callers_name_only import SITES_CAP
from .evidence_file_cache import FILE_CACHE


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
            # 全限定名查末段，Outer.Inner 还需要在当前文件的导入表中定位 Outer。
            raw = parent.partition("<")[0].strip()
            for simple in dict.fromkeys(
                (raw.rpartition(".")[2], raw.partition(".")[0])
            ):
                # 一元加号使 SQLite 按文件查导入，避免每次遍历全仓的包标记。
                rows = conn.execute(
                    "SELECT r.file_path, p.module_path FROM ast_symbol_rows r "
                    "LEFT JOIN ast_imports p ON p.file_path=r.file_path AND +p.local_name=? "
                    "WHERE r.kind='class' AND r.name=? AND r.file_path LIKE '%.java' LIMIT 33",
                    (_PACKAGE_MARKER, simple),
                ).fetchall()
                if len(rows) > 32:
                    return set()
                unique: dict[str, str | None] = {}
                for candidate, package in rows:
                    fqn = f"{package}.{simple}" if package else simple
                    unique[fqn] = None if fqn in unique else candidate
                for fqn, base_file in unique.items():
                    if base_file:
                        index.classes.setdefault(base_file, {}).setdefault(simple, [])
                        ctx.fqn_to_file[fqn] = base_file
            outer = resolve_type(raw.partition(".")[0], path, ctx, index)
            if outer and "." in raw:
                index.methods_for(outer)
            base = resolve_type(parent, path, ctx, index)
            if base and base not in seen:
                seen.add(base)
                queue.append(base)
    return seen - {target}


def _virtual(graph: Any, slot: str, root: str, path: str, line: int, name: str) -> bool:
    """索引不含修饰符。按当前源码内容复用解析结果，每个视图最多记两处，读不到就不提升。"""
    text = FILE_CACHE.read_text(os.path.join(root, path))
    if text is None:
        return False
    memo = getattr(graph, "_navigation_evidence", None)
    key = (path, line, name, hashlib.sha256(text.encode("utf-8")).digest())
    if isinstance(memo, dict) and memo.get(slot) == key:
        return True
    parsed = overrides._parse(text)
    node = overrides._method_at(parsed, line, name) if parsed else None
    if not parsed or not node or _modifiers(parsed.source, node) & _NOT_OVERRIDABLE:
        return False
    if isinstance(memo, dict):
        memo[slot] = key
    return True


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
        memo = getattr(graph, "_navigation_evidence", None)
        target = (refs[0].file_path, owner)
        saved = memo.get("java_ancestors") if isinstance(memo, dict) else None
        if saved and saved[0] == (target, method):
            parents = saved[1]
        else:
            parents = _ancestors(cache.get_conn(), target, method)
            if not parents:
                return []
            if isinstance(memo, dict):
                memo["java_ancestors"] = ((target, method), frozenset(parents))
        root = cache.project_root
        if not _virtual(
            graph, "java_impl", root, refs[0].file_path, refs[0].start_line, method
        ):
            return []
        verified: dict[tuple[str, int], bool] = {}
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
            if not binding or (binding["type_file"], binding["type"]) not in parents:
                continue
            position = decl.file_path, decl.start_line
            if position not in verified:
                verified[position] = _virtual(
                    graph, "java_decl", root, *position, method
                )
            if not verified[position]:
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
