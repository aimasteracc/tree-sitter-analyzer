"""#1993 测量专用：给建库各段计时（只在测量分支使用，不进产品代码）。

build_cost.py 在 plan["timing"] 为真时把本目录放进 PYTHONPATH，并为每次建库设置
TSA_TIMING_DIR。只在命令行带 --full-index 的进程里生效；问询进程不受影响。

结果写到 $TSA_TIMING_DIR/timing-<pid>.json：
- totals：每个目标的调用次数、累计秒数（含内部调用）、最大单次；
- events：单次 ≥20 ms 的调用（相对进程开始的时刻、时长、嵌套深度）；
- missing / errors：找不到或导入失败的目标（改名时能看出来，不会静默漏测）。
"""

from __future__ import annotations

import atexit
import functools
import importlib
import inspect
import json
import os
import sys
import threading
import time
from typing import Any

T0 = time.perf_counter()
MIN_EVENT_SECONDS = 0.02

TARGETS = (
    # 总流程与版本存储
    "tree_sitter_analyzer.cache.generation_indexing:run_full_index",
    "tree_sitter_analyzer.cache.generation_store:GenerationStore.capture",
    "tree_sitter_analyzer.cache.generation_store:GenerationStore.begin",
    "tree_sitter_analyzer.cache.generation_store:GenerationStore.seal",
    "tree_sitter_analyzer.cache.generation_store:GenerationStore.publish",
    "tree_sitter_analyzer.cache.generation_store:GenerationStore._verify_directories",
    # 建库工具的各阶段
    "tree_sitter_analyzer.mcp.tools.full_index_tool:CodeGraphFullIndexTool._build_candidate_snapshot",
    "tree_sitter_analyzer.mcp.tools.full_index_tool:CodeGraphFullIndexTool._execute_in_place",
    "tree_sitter_analyzer.mcp.tools.full_index_tool:CodeGraphFullIndexTool._phase_ast_cache",
    "tree_sitter_analyzer.mcp.tools.full_index_tool:CodeGraphFullIndexTool._phase_incremental_sync",
    "tree_sitter_analyzer.mcp.tools.full_index_tool:CodeGraphFullIndexTool._phase_fts5_stats",
    "tree_sitter_analyzer.mcp.tools.full_index_tool:CodeGraphFullIndexTool._phase_synapse",
    "tree_sitter_analyzer.mcp.tools.full_index_tool:CodeGraphFullIndexTool._phase_call_edge_stats",
    "tree_sitter_analyzer.mcp.tools.full_index_tool:CodeGraphFullIndexTool._collect_final_stats",
    # 源码指纹与候选快照
    "tree_sitter_analyzer.indexing_snapshot:_capture_candidate_fingerprint",
    "tree_sitter_analyzer.source_oracle:safe_workspace_path",
    "tree_sitter_analyzer.indexing_candidate_materialization:release_index_candidate_snapshot",
    "tree_sitter_analyzer.mcp.utils.auto_index_guard:mark_dirty",
    # 索引缓存与回填
    "tree_sitter_analyzer.ast_cache:ASTCache.__init__",
    "tree_sitter_analyzer.ast_cache:ASTCache.index_project",
    "tree_sitter_analyzer.ast_cache:ASTCache.backfill_cross_file_edges",
    "tree_sitter_analyzer.ast_cache:ASTCache._run_synapse_backfill",
    "tree_sitter_analyzer.ast_cache:ASTCache._run_unresolved_refs_backfill",
    "tree_sitter_analyzer.ast_cache:ASTCache.get_stats",
    "tree_sitter_analyzer.ast_cache:ASTCache._adopt_published_generation",
    "tree_sitter_analyzer.ast_cache:ASTCache.close",
    "tree_sitter_analyzer.incremental_sync:IncrementalSync.sync",
    "tree_sitter_analyzer.cache.indexer:post_index_backfill",
    "tree_sitter_analyzer.cache.indexer:_post_index_backfill",
    "tree_sitter_analyzer.cache.import_specifier_edges:resolve_import_specifier_edges",
    "tree_sitter_analyzer.cache.backfill_scope:decide",
    "tree_sitter_analyzer.cache.backfill_scope:_edge_counts",
    "tree_sitter_analyzer.cache.generation_noop_precheck:unchanged_before_build",
    # 认证（脏组跟踪、认证根、清单盖章）
    "tree_sitter_analyzer.cache.certification_tracking:arm",
    "tree_sitter_analyzer.cache.certification_tracking:commitment",
    "tree_sitter_analyzer.index_snapshot_schema:stamp_full_index_manifest",
    "tree_sitter_analyzer.index_snapshot_schema:index_fingerprint",
    "tree_sitter_analyzer.index_source_snapshot:recorded_source_rows",
    "tree_sitter_analyzer.index_source_snapshot:inventory_fingerprint",
    "tree_sitter_analyzer.index_source_snapshot:capture_current_source_snapshot",
    "tree_sitter_analyzer.index_certification_tree:store_leaves",
    "tree_sitter_analyzer.navigation_index:prepare_private",
    "tree_sitter_analyzer.cache.stable_failures:issue_after_stamp",
    # 发布之后
    "tree_sitter_analyzer.call_graph_warm:after_publish",
)

_lock = threading.Lock()
_local = threading.local()
_totals: dict[str, list[float]] = {}
_events: list[dict[str, Any]] = []
_status: dict[str, Any] = {"patched": {}, "missing": [], "errors": {}}


def _enabled() -> bool:
    argv = getattr(sys, "orig_argv", None) or sys.argv
    return bool(os.environ.get("TSA_TIMING_DIR")) and "--full-index" in argv


def _enter() -> tuple[float, int]:
    depth = getattr(_local, "depth", 0)
    _local.depth = depth + 1
    return time.perf_counter(), depth


def _leave(name: str, start: float, depth: int) -> None:
    seconds = time.perf_counter() - start
    _local.depth = depth
    with _lock:
        total = _totals.setdefault(name, [0, 0.0, 0.0])
        total[0] += 1
        total[1] += seconds
        total[2] = max(total[2], seconds)
        if seconds >= MIN_EVENT_SECONDS:
            _events.append(
                {
                    "name": name,
                    "at": round(start - T0, 3),
                    "seconds": round(seconds, 3),
                    "depth": depth,
                    "thread": threading.current_thread().name,
                }
            )
    if name.endswith(":run_full_index"):
        _dump()


def _wrap(name: str, fn: Any) -> Any:
    if inspect.iscoroutinefunction(fn):

        async def timed_async(*args: Any, **kwargs: Any) -> Any:
            start, depth = _enter()
            try:
                return await fn(*args, **kwargs)
            finally:
                _leave(name, start, depth)

        return functools.wraps(fn)(timed_async)

    def timed(*args: Any, **kwargs: Any) -> Any:
        start, depth = _enter()
        try:
            return fn(*args, **kwargs)
        finally:
            _leave(name, start, depth)

    return functools.wraps(fn)(timed)


def _replace_everywhere(original: Any, wrapped: Any) -> int:
    """把已加载模块里对原函数的引用（含 from x import f 的绑定）都换成计时版本。"""
    replaced = 0
    for module_name, module in list(sys.modules.items()):
        if module is None or not module_name.startswith("tree_sitter_analyzer"):
            continue
        namespace = getattr(module, "__dict__", None)
        if not namespace:
            continue
        for key, value in list(namespace.items()):
            if value is original:
                namespace[key] = wrapped
                replaced += 1
    return replaced


def _patch(target: str) -> None:
    module_name, _, attr_path = target.partition(":")
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 — 测量不得让建库失败
        _status["errors"][target] = f"{type(exc).__name__}: {exc}"[:300]
        return
    owner_name, _, attr = attr_path.rpartition(".")
    if owner_name:
        owner = getattr(module, owner_name, None)
        raw = None if owner is None else inspect.getattr_static(owner, attr, None)
        if owner is None or not inspect.isfunction(raw):
            _status["missing"].append(target)
            return
        setattr(owner, attr, _wrap(target, raw))
        _status["patched"][target] = 1
        return
    original = getattr(module, attr, None)
    if not inspect.isfunction(original):
        _status["missing"].append(target)
        return
    _status["patched"][target] = _replace_everywhere(original, _wrap(target, original))


def _dump() -> None:
    directory = os.environ.get("TSA_TIMING_DIR")
    if not directory:
        return
    with _lock:
        payload = {
            "pid": os.getpid(),
            "argv": list(getattr(sys, "orig_argv", None) or sys.argv),
            "seconds_since_start": round(time.perf_counter() - T0, 3),
            "import_seconds": _status.get("import_seconds"),
            "patched": dict(_status["patched"]),
            "missing": list(_status["missing"]),
            "errors": dict(_status["errors"]),
            "totals": {
                name: {"calls": int(v[0]), "seconds": round(v[1], 3), "max": round(v[2], 3)}
                for name, v in sorted(_totals.items())
            },
            "events": list(_events),
        }
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"timing-{os.getpid()}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)


if _enabled():
    _started = time.perf_counter()
    for _target in TARGETS:
        _patch(_target)
    _status["import_seconds"] = round(time.perf_counter() - _started, 3)
    atexit.register(_dump)
