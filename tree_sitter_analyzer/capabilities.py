"""机器可读的能力清单（agent 的规划面，dogfood §12.4）。

help 是给人读的；agent 规划需要的是：**有哪些动作、前置条件是什么、大概花多少、
最小可用调用长什么样**。本模块从注册表派生这份清单，一次给出 8 个 facade 的
全部 action，不读索引、不扫源码，可在任何回合便宜地调用。
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

#: 零索引即可作答的 action（instant tier）；其余需要先建索引。
_INSTANT_ACTIONS: frozenset[str] = frozenset(
    {
        "text",  # search: 原生字面量检索（grep 替代）
        "symbol",  # search: BM25 符号检索（无索引时退化）
        "outline",  # structure: 单文件大纲
        "analyze",  # structure: 结构分析
        "signatures",  # structure: 签名列表
        "ast_path",  # structure: AST 路径
        "read",  # structure: 局部读取
        "explore",  # structure: 文件探索
        "sitemap",  # structure: 目录地图
        "file",  # health: 单文件健康度
        "scale",  # health: 规模检查
        "patterns",  # health: 模式统计
        "imports",  # health: 导入清单
        "help",  # 所有 facade: 自描述 schema
    }
)

#: 会创建/修复索引的动作：它们的前置条件不是「已有索引」，否则 bootstrap 循环。
_NO_PREREQUISITE_ACTIONS: frozenset[str] = frozenset(
    {"build", "full", "update", "cache", "rebuild"}
)

# 只列出动作选择器之外的参数。同名动作可能需要不同的参数，如 nav.impact 和 edit.impact。
_EXAMPLE_ARGS: dict[str, dict[str, Any]] = {
    "search.chain": {"query": "search('<symbol>').callers(depth=1)"},
    "search.query": {"file_path": "<file>", "query_key": "functions"},
    "search.select": {"selector": ".function"},
    "search.semantic": {"query": "<query>"},
    "search.subscribe": {"selector": "#<symbol>"},
    "search.symbol": {"query": "<symbol>"},
    "search.text": {"query": "<literal>"},
    "search.tql_execute": {"selector": ".function"},
    "search.unsubscribe": {"sub_id": "<sub_id>"},
    "search.uql": {"query": "symbol('<symbol>').callers().tests()"},
    "nav.call_path": {"source_function": "<source>", "target_function": "<target>"},
    "nav.callee_tree": {"symbol": "<symbol>"},
    "nav.callees": {"function_name": "<symbol>"},
    "nav.caller_tree": {"symbol": "<symbol>"},
    "nav.callers": {"function_name": "<symbol>"},
    "nav.co_change": {"symbol": "<symbol>"},
    "nav.context": {"task": "<task>"},
    "nav.impact": {"mode": "function_impact", "function_name": "<symbol>"},
    "nav.lineage": {"symbol": "<symbol>"},
    "nav.navigate": {"symbol": "<symbol>"},
    "nav.pulse": {"file": "<file>", "symbol": "<symbol>"},
    "nav.pulse_batch": {"targets": [{"file": "<file>", "symbol": "<symbol>"}]},
    "nav.resolve": {"symbol": "<symbol>"},
    "nav.test_map": {"symbol": "<symbol>"},
    "nav.trace": {"symbol": "<symbol>"},
    "nav.xref": {"symbol": "<symbol>"},
    "structure.analyze": {"file_path": "<file>"},
    "structure.ast_path": {"file_path": "<file>", "line": 1},
    "structure.class_detail": {"class_name": "<class>"},
    "structure.class_tree": {"mode": "tree", "class_name": "<class>"},
    "structure.explore": {"query": "<symbol>"},
    "structure.outline": {"file_path": "<file>"},
    "structure.read": {"file_path": "<file>", "start_line": 1},
    "structure.signatures": {"file_path": "<file>"},
    "health.file": {"file_path": "<file>"},
    "health.matrix": {"mode": "summary"},
    "health.patterns": {"file_path": "<file>"},
    "health.scale": {"file_path": "<file>"},
    "health.unreachable": {"file_path": "<file>"},
    "edit.ast_diff": {"old_file": "<old_file>", "new_file": "<new_file>"},
    "edit.classify": {"mode": "classify_file", "file_path": "<file>"},
    "edit.constraints": {"persist": False},
    "edit.guard": {"symbol": "<symbol>", "modification_type": "refactor"},
    "edit.impact": {"mode": "diff"},
    "edit.mutation_probe": {
        "test_node_id": "<test_node_id>",
        "code_location": "<file>:1",
    },
    "edit.plan_rename": {"symbol": "<symbol>", "new_name": "<new_name>"},
    "edit.pr": {"pr_url": "<pr_url>"},
    "edit.refactor": {"file_path": "<file>"},
    "edit.release_snapshot": {
        "diff_snapshot_id": "<diff_snapshot_id>",
        "route_lease_id": "<route_lease_id>",
    },
    "edit.rename": {"symbol": "<symbol>", "new_name": "<new_name>", "mode": "preview"},
    "edit.safe": {"file_path": "<file>"},
    "edit.verify": {"request": "<request>"},
    "project.smart": {"file_path": "<file>"},
    "index.cache": {"mode": "index"},
    "index.knowledge": {"mode": "status"},
}


def build_capability_manifest(project_root: str) -> dict[str, Any]:
    """返回 ``{tools: {name: {actions: {...}}}, tiers: {...}}`` 的规划清单。

    每个 action 条目包含：

    - ``tier``：``instant``（零索引）或 ``indexed``（需要索引）；
    - ``preconditions``：``[]`` 或 ``["index"]``；
    - ``cost_class``：与 tier 同值（保留独立字段，方便以后细化为 p50/p95）；
    - ``example``：该动作的调用模板（占位符 ``<...>``）；
    - ``self_describing``：``action=help`` 恒为真，其余为假。
    """
    import json
    from importlib.resources import files

    # scripts/generate_facade_actions_doc.py 从真实注册表生成，契约测试逐字核对。
    # 清单不依赖项目目录，保留 project_root 参数以兼容现有调用方。
    resource = files("tree_sitter_analyzer").joinpath("_capability_catalogue.json")
    catalogue = json.loads(resource.read_text(encoding="utf-8"))
    tools: dict[str, Any] = {}
    for name, definition in catalogue.items():
        actions = definition["actions"]
        entries: dict[str, Any] = {}
        for action in actions:
            tier = "instant" if action in _INSTANT_ACTIONS else "indexed"
            needs_index = tier == "indexed" and action not in _NO_PREREQUISITE_ACTIONS
            entries[action] = {
                "tier": tier,
                "preconditions": ["index"] if needs_index else [],
                "cost_class": tier,
                "example": {
                    "action": action,
                    **deepcopy(_EXAMPLE_ARGS.get(f"{name}.{action}", {})),
                },
                "self_describing": action == "help",
            }
        tools[name] = {
            "purpose": definition["purpose"],
            "actions": entries,
        }
    return {
        "tools": tools,
        "tiers": {
            "instant": sorted(_INSTANT_ACTIONS),
            "indexed": sorted(
                {
                    action
                    for tool in tools.values()
                    for action in tool["actions"]
                    if action not in _INSTANT_ACTIONS
                }
            ),
        },
    }


def preflight_action(qualified: str, project_root: str) -> dict[str, Any]:
    """单个 action 的预检：规划字段 + 当前前置条件是否满足（dogfood §12.3）。

    ``qualified`` 形如 ``nav.callers``（也接受 ``callers``，按唯一 action 解析）。
    不执行查询、不建索引：只回答「要花哪一档、现在能不能直接跑」。
    """
    manifest = build_capability_manifest(project_root)
    facade, _, action = qualified.rpartition(".")
    if facade and action:
        entry = manifest["tools"].get(facade, {}).get("actions", {}).get(action)
        label = f"{facade}.{action}"
    else:
        matches = [
            (name, candidate)
            for name, tool in manifest["tools"].items()
            for candidate in (action or qualified,)
            if candidate in tool["actions"]
        ]
        entry = None
        label = qualified
        if len(matches) == 1:
            facade = matches[0][0]
            action = qualified
            label = f"{facade}.{action}"
            entry = manifest["tools"][facade]["actions"][action]
        elif len(matches) > 1:
            return {
                "success": False,
                "verdict": "ERROR",
                "error_code": "AMBIGUOUS_ACTION",
                "error": f"{qualified!r} matches {len(matches)} facades",
                "hint": "Pass FACADE.ACTION, e.g. nav.callers.",
                "candidates": [f"{name}.{candidate}" for name, candidate in matches],
            }
    if entry is None:
        return {
            "success": False,
            "verdict": "ERROR",
            "error_code": "UNKNOWN_ACTION",
            "error": f"no such action: {label}",
            "hint": "Run --capabilities (no value) to list every facade action.",
        }
    needs_index = "index" in entry["preconditions"]
    index_present = _index_present(project_root) if needs_index else None
    return {
        "success": True,
        "verdict": "INFO",
        "action": label,
        **entry,
        "index_present": index_present,
        "precondition_met": (index_present is True) if needs_index else True,
        "agent_summary": {
            "summary_line": (
                f"{label}: {entry['tier']} tier, index "
                + (
                    "present"
                    if index_present
                    else "missing"
                    if needs_index
                    else "not needed"
                )
            ),
            "next_step": (
                "Run it directly."
                if (index_present is True or not needs_index)
                else "Build the index first: --ast-cache --ast-cache-mode index."
            ),
        },
    }


def _index_present(project_root: str) -> bool:
    """只读活动库的一条文件记录，不初始化旧库，也不推断索引完整性。"""
    import os
    import sqlite3
    from contextlib import closing

    from .cache.generation_routing import resolve_index_path

    try:
        database = resolve_index_path(project_root)
        if (
            database.is_symlink()
            or database.parent.is_symlink()
            or not database.is_file()
        ):
            return False
        # 旧库即使以 mode=ro 打开也可能创建 WAL 和共享内存。只有没有日志时
        # 才能按静态文件读取，否则可能漏掉已提交但尚未写回主库的行。
        if os.path.lexists(f"{database}-journal"):
            return False
        uri = database.as_uri() + "?mode=ro"
        if os.path.lexists(f"{database}-wal"):
            for suffix in ("-wal", "-shm"):
                sidecar = database.with_name(database.name + suffix)
                if sidecar.is_symlink() or not sidecar.is_file():
                    return False
        else:
            uri += "&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
            row = conn.execute("SELECT 1 FROM ast_index LIMIT 1").fetchone()
            return row is not None
    except (OSError, ValueError, sqlite3.Error):
        return False
