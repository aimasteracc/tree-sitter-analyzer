"""Synapse call-edge resolution helpers for ASTCache.

Functions extracted from ast_cache.py to reduce its line count.
ASTCache delegates to these via thin wrapper methods.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    pass

from ..graph.edge_metadata import compact_metadata

logger = logging.getLogger(__name__)


def _resolve_indexed_callee(
    conn: sqlite3.Connection, row: Any, ctx: Any, resolve: Any
) -> Any:
    """利用持久化定义行补足 self/cls 的类身份，不把同名调用者交给名字猜测。"""
    caller_file = row["caller_file"]
    name = row["callee_name"]
    annotated = _resolve_annotated(row, ctx)
    if annotated is not None:
        return annotated
    if ctx.file_languages.get(caller_file) == "go":
        typed = _resolve_go_typed_receiver(row, ctx)
        if typed is not None:
            return typed
    is_python = ctx.file_languages.get(caller_file) == "python"
    if is_python:
        attribute = _resolve_module_attribute(row, ctx)
        if attribute is not None:
            return attribute
    if is_python and row["callee_full"] in (f"self.{name}", f"cls.{name}"):
        owner = _owner_class(conn, row, ctx)
        if owner is not None:
            from ..synapse_resolver import ResolvedCallee

            target = ctx.file_class_methods.get(caller_file, {})[owner].get(name)
            return (
                ResolvedCallee(target, "local", caller_file)
                if target is not None
                else ResolvedCallee(None, "unknown", "")
            )
    if is_python and row["callee_full"] == f"super().{name}":
        inherited = _resolve_super(conn, row, ctx)
        if inherited is not None:
            return inherited
    if ctx.file_languages.get(caller_file) == "csharp" and str(
        row["callee_full"] or ""
    ).lstrip().startswith("new "):
        # #2030：构造调用按实参个数绑定，不能落到同名自由函数。
        from ..synapse_resolver.languages.csharp import resolve_csharp_construction

        lang = ctx.lang_context("csharp")
        if lang is not None:
            return resolve_csharp_construction(row, lang)
    result = resolve(name, caller_file, ctx, row["callee_full"], row["caller_name"])
    if (
        ctx.file_languages.get(caller_file) == "java"
        and result.resolution in ("project", "local")
        and result.callee_symbol_id is None
    ):
        from ..synapse_resolver._java_typed import resolve_static_overload

        return resolve_static_overload(ctx, row, result)
    return result


def _owner_class(conn: sqlite3.Connection, row: Any, ctx: Any) -> str | None:
    """调用方方法所属的类名（按持久化定义行确认）；无法唯一确定时为 None。"""
    caller_file = row["caller_file"]
    callers = conn.execute(
        "SELECT id FROM ast_symbol_rows WHERE file_path=? AND name=? AND line=? "
        "AND kind IN ('function','method') LIMIT 2",
        (caller_file, row["caller_name"], row["caller_line"]),
    ).fetchall()
    if len(callers) != 1:
        return None
    owners = [
        class_name
        for class_name, methods in ctx.file_class_methods.get(caller_file, {}).items()
        if methods.get(row["caller_name"]) == callers[0][0]
    ]
    return owners[0] if len(owners) == 1 else None


def _resolve_super(conn: sqlite3.Connection, row: Any, ctx: Any) -> Any:
    """#1699：``super().m()`` 解析到外围类 C3 MRO 中、外围类之后最近的 ``m``。"""
    owner = _owner_class(conn, row, ctx)
    if owner is None:
        return None
    from ..synapse_resolver import ResolvedCallee
    from ..synapse_resolver._annotated import linearize

    order = linearize((row["caller_file"], owner), ctx)
    if order is None:
        return None
    for file_path, class_name in order[1:]:
        target = ctx.file_class_methods.get(file_path, {}).get(class_name, {})
        if row["callee_name"] in target:
            return ResolvedCallee(target[row["callee_name"]], "project", file_path)
    return None


def _go_directory(file_path: str) -> str:
    normalized = str(file_path or "").replace("\\", "/")
    if "/" not in normalized:
        return ""
    return normalized.rsplit("/", 1)[0]


def _load_go_facts(ctx: Any) -> None:
    """一次读出 Go 文件的包名，以及无接收者函数的返回类型。"""
    if getattr(ctx, "_go_facts_loaded", False):
        return
    packages: dict[str, str] = {}
    results: dict[str, dict[str, list[list[str]]]] = {}
    cache = getattr(ctx, "cache", None)
    conn = None
    if cache is not None:
        try:
            conn = cache.get_conn()
        except (AttributeError, sqlite3.Error, TypeError):
            conn = None
    if conn is not None:
        try:
            rows = conn.execute("SELECT file_path, symbols_json FROM ast_index")
        except (sqlite3.Error, AttributeError, TypeError):
            rows = []
        languages = getattr(ctx, "file_languages", {}) or {}
        for row in rows:
            file_path = str(row["file_path"])
            if languages.get(file_path) != "go":
                continue
            try:
                payload = json.loads(row["symbols_json"] or "{}")
            except (TypeError, ValueError):
                continue
            package = payload.get("go_package")
            if isinstance(package, str) and package:
                packages[file_path] = package
            for symbol in payload.get("symbols") or []:
                # 方法与函数可以同名。裸调用只对应没有接收者的函数。
                if symbol.get("kind") != "function" or symbol.get("class"):
                    continue
                name = symbol.get("name")
                values = symbol.get("go_results")
                if (
                    isinstance(name, str)
                    and name
                    and isinstance(values, list)
                    and values
                    and all(isinstance(item, str) for item in values)
                ):
                    results.setdefault(file_path, {}).setdefault(name, []).append(
                        values
                    )
    ctx._go_packages = packages
    ctx._go_result_index = results
    ctx._go_facts_loaded = True


def _go_result_index(ctx: Any) -> dict[str, dict[str, list[list[str]]]]:
    """文件 → 函数名 → 各次声明的返回类型列表。一个上下文只读一次。"""
    _load_go_facts(ctx)
    cached = getattr(ctx, "_go_result_index", None)
    return cached if isinstance(cached, dict) else {}


def _same_go_package(ctx: Any, left: str, right: str) -> bool:
    """同一文件，或同目录且 package 子句相同。foo 与 foo_test 不算同一个包。"""
    if left == right:
        return True
    if _go_directory(left) != _go_directory(right):
        return False
    _load_go_facts(ctx)
    packages = getattr(ctx, "_go_packages", {}) or {}
    left_package = packages.get(left)
    return bool(left_package) and left_package == packages.get(right)


def _go_package_result(
    ctx: Any, caller_file: str, factory: str, index: int
) -> str | None:
    """同包里这个函数的第 index 个返回类型。说法不一致就不猜。"""
    found: list[str] = []
    for file_path, functions in _go_result_index(ctx).items():
        if not _same_go_package(ctx, caller_file, file_path):
            continue
        for values in functions.get(factory, ()):
            if index < len(values):
                found.append(values[index])
    unique = set(found)
    if len(unique) == 1:
        return found[0]
    return None


def _go_package_method(
    ctx: Any, caller_file: str, receiver_type: str, method: str
) -> Any:
    """同包里，这个类型上唯一的同名方法。"""
    from ..synapse_resolver import ResolvedCallee

    languages = getattr(ctx, "file_languages", {}) or {}
    found: list[tuple[str, int]] = []
    for file_path, classes in ctx.file_class_methods.items():
        if languages.get(file_path) != "go":
            continue
        if not _same_go_package(ctx, caller_file, file_path):
            continue
        target = classes.get(receiver_type, {}).get(method)
        if target is not None:
            found.append((file_path, int(target)))
    if len(found) != 1:
        return None
    file_path, target = found[0]
    kind = "local" if file_path == caller_file else "project"
    return ResolvedCallee(target, kind, file_path)


def _resolve_go_typed_receiver(row: Any, ctx: Any) -> Any:
    """#1969 / #2029：Go 调用带接收者类型时，绑定同包该类型上的同名方法。"""
    metadata = _row_value(row, "metadata")
    try:
        parsed = json.loads(metadata) if metadata else {}
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    receiver_type = parsed.get("receiver_type")
    if not isinstance(receiver_type, str) or not receiver_type:
        factory = parsed.get("receiver_factory")
        index = parsed.get("receiver_result_index")
        if isinstance(factory, str) and factory and isinstance(index, int):
            receiver_type = _go_package_result(ctx, row["caller_file"], factory, index)
    if not isinstance(receiver_type, str) or not receiver_type:
        return None
    return _go_package_method(
        ctx, row["caller_file"], receiver_type, row["callee_name"]
    )


def _resolve_module_attribute(row: Any, ctx: Any) -> Any:
    """#1705：`owner._f()` 经模块 `owner` 的再导出绑定解析到真实定义。"""
    callee_full = str(_row_value(row, "callee_full") or "")
    if "." not in callee_full:
        return None
    from ..synapse_resolver import ResolvedCallee
    from ..synapse_resolver._module_attrs import resolve_module_attribute

    found = resolve_module_attribute(
        callee_full,
        row["caller_file"],
        int(_row_value(row, "caller_line") or 0),
        int(_row_value(row, "line") or 0),
        ctx,
    )
    if found is None:
        return None
    symbol, defining_file, alias = found
    return ResolvedCallee(symbol, "project", defining_file, alias=alias)


def _resolve_annotated(row: Any, ctx: Any) -> Any:
    """RFC-0038：调用点带接收者类型线索时，先按注解所指的类解析。

    #1743：Java 的线索是接收者的声明类型（形参 / 局部 / 字段）。
    """
    language = ctx.file_languages.get(row["caller_file"])
    if language not in ("python", "java", "kotlin"):
        return None
    from ..synapse_resolver._annotated import (
        receiver_hint_from_metadata,
        resolve_annotated_receiver,
    )

    hint = receiver_hint_from_metadata(_row_value(row, "metadata"))
    if hint is None:
        return None
    if language == "kotlin":
        from ..synapse_resolver._kotlin_typed import resolve_kotlin_receiver

        return resolve_kotlin_receiver(
            hint, row["callee_name"], row["caller_file"], ctx
        )
    if language == "java":
        from ..synapse_resolver._java_typed import resolve_java_typed_receiver

        return resolve_java_typed_receiver(
            hint,
            row["callee_name"],
            row["caller_file"],
            ctx,
            int(_row_value(row, "line") or 0),
            str(_row_value(row, "callee_full") or ""),
        )
    return resolve_annotated_receiver(
        hint, row["callee_name"], row["caller_file"], row["caller_name"] or "", ctx
    )


def _row_value(row: Any, key: str) -> Any:
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def _update_params(resolved: Any, row: Any) -> tuple[Any, ...]:
    """UPDATE 参数：带绑定的解析同时把 ``receiver_binding`` 写入 metadata。

    #1670：经改名导入的解析同样把 ``import_alias`` 写入 metadata。
    """
    metadata = None  # COALESCE keeps the stored metadata
    binding = getattr(resolved, "binding", None)
    alias = getattr(resolved, "alias", None)
    static_line = getattr(resolved, "java_static_method_line", None)
    if binding or alias or static_line:
        stored = _row_value(row, "metadata")
        try:
            parsed = json.loads(stored) if stored else {}
        except (TypeError, ValueError):
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        if binding:
            parsed["receiver_binding"] = binding
        if alias:
            parsed["import_alias"] = alias
        if static_line:
            parsed["java_static_method_line"] = static_line
        # 解析结果在列上，JSON 只留绑定与别名（#1993）。
        metadata = compact_metadata(parsed)
    return (
        resolved.callee_symbol_id,
        resolved.resolution,
        resolved.resolved_file,
        metadata,
        row["id"],
    )


_UPDATE_RESOLUTION_SQL = (
    "UPDATE edges "
    "SET callee_symbol_id = ?, callee_resolution = ?, "
    "callee_resolved_file = ?, metadata = COALESCE(?, metadata) WHERE id = ?"
)


def resolve_call_edges_for_file(
    cache: Any,
    conn: sqlite3.Connection,
    rel_path: str,
) -> None:
    """Resolve Synapse call-edge columns for ``rel_path`` (skipped when disabled)."""
    try:
        from ..synapse_resolver import (
            build_resolver_context,
            is_enabled,
            resolve_callee,
        )
    except Exception as exc:  # pragma: no cover
        logger.debug("synapse_resolver import failed: %s", exc)
        return
    if not is_enabled():
        return
    try:
        ctx = build_resolver_context(cache)
    except Exception as exc:  # pragma: no cover
        logger.debug("build_resolver_context failed: %s", exc)
        return
    try:
        rows = conn.execute(
            "SELECT id, line, caller_name, caller_line, file_path AS caller_file, callee_name, "
            "callee_full, metadata FROM edges WHERE kind = 'calls' AND file_path = ?",
            (rel_path,),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        logger.debug("call_edge select failed for %s: %s", rel_path, exc)
        return
    for row in rows:
        try:
            resolved = _resolve_indexed_callee(conn, row, ctx, resolve_callee)
        except Exception as exc:  # pragma: no cover
            logger.debug("resolve_callee crashed on %s: %s", row["callee_name"], exc)
            continue
        try:
            conn.execute(_UPDATE_RESOLUTION_SQL, _update_params(resolved, row))
        except sqlite3.OperationalError as exc:
            logger.debug("call_edge update failed for id=%s: %s", row["id"], exc)
            return


def run_synapse_backfill(cache: Any, conn: sqlite3.Connection) -> dict[str, int] | None:
    """Re-resolve unresolved call edges; return None only on indeterminate failure."""
    empty_stats = {"total": 0, "resolved": 0, "unchanged": 0, "errors": 0}
    try:
        from ..synapse_resolver import (
            build_resolver_context,
            is_enabled,
            resolve_callee,
        )
    except Exception as exc:
        logger.debug("synapse_resolver import failed: %s", exc)
        return None
    if not is_enabled():
        return empty_stats
    from .backfill_scope import current, pending_edges

    scope = current(conn)
    try:
        # Re-scan only edges that are still genuinely unresolved. ``external``
        # and ``stdlib`` are *terminal* resolutions (target lives outside the
        # project, no resolved_file by design) — re-selecting them on every
        # backfill is the unknown-> rescan loop B3 is meant to break.
        # 分批取出：冷索引上未解析边可能是全部调用边，一次 fetchall 会把父进程堆顶起来。
        pending = pending_edges(
            conn,
            "SELECT id, line, caller_name, caller_line, file_path AS caller_file, callee_name, "
            "callee_full, metadata FROM edges "
            "WHERE kind = 'calls' AND ("
            "callee_resolution = 'unknown' "
            "OR (callee_resolved_file = '' "
            "    AND callee_resolution NOT IN ('external', 'stdlib')))",
            scope,
            include_ids=False,
        )
    except sqlite3.OperationalError as exc:
        logger.debug("synapse backfill select failed: %s", exc)
        return None
    ctx: Any = None
    total = resolved = unchanged = errors = 0
    saw_row = False
    while True:
        rows = pending.fetchmany(8192)
        if not rows:
            break
        if scope is not None:
            # #1696：只重新解析依赖范围内的未解析边；范围外的边输入未变，结果不变。
            rows = [
                row
                for row in rows
                if scope.covers(
                    str(row["caller_file"]), str(row["callee_name"] or ""), None
                )
            ]
        if not rows:
            continue
        saw_row = True
        if ctx is None:
            try:
                ctx = build_resolver_context(cache)
            except Exception as exc:
                logger.debug("build_resolver_context failed in backfill: %s", exc)
                return None
        total += len(rows)
        updates: list[tuple[Any, ...]] = []
        for row in rows:
            try:
                result = _resolve_indexed_callee(conn, row, ctx, resolve_callee)
            except Exception as exc:
                logger.debug("resolve_callee failed in backfill: %s", exc)
                errors += 1
                continue
            if result.resolution == "unknown" and not result.resolved_file:
                unchanged += 1
                continue
            updates.append(_update_params(result, row))
        if updates:
            try:
                conn.executemany(_UPDATE_RESOLUTION_SQL, updates)
                resolved += len(updates)
            except sqlite3.OperationalError as exc:
                logger.debug("synapse backfill update failed: %s", exc)
                errors += len(updates)
    if not saw_row:
        return empty_stats
    try:
        conn.commit()
    except sqlite3.OperationalError:
        pass
    return {
        "total": total,
        "resolved": resolved,
        "unchanged": unchanged,
        "errors": errors,
    }
