"""#2081：独立对照常驻 CLI 的服务端耗时和文件检查，结果不进入正式基准。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from types import FrameType
from typing import Any
from unittest.mock import patch

from scripts import benchmark_elasticsearch_navigation as bench
from scripts.verify_elasticsearch_dispatch import HASHES, REVISION
from tree_sitter_analyzer.cache.generation_routing import resolve_index_location
from tree_sitter_analyzer.resident import navigation

_PathKey = tuple[int | None, str | int]


@dataclass
class _Site:
    calls: int = 0
    errors: int = 0
    elapsed: int = 0
    paths: set[_PathKey] = field(default_factory=set)


def _site(caller: FrameType) -> str:
    """越过 pathlib 等封装，按离调用最近的 TSA 源码位置分组。"""
    frame: FrameType | None = caller
    while frame is not None:
        if frame.f_globals.get("__name__", "").startswith("tree_sitter_analyzer."):
            caller = frame
            break
        frame = frame.f_back
    module = caller.f_globals.get("__name__", "?")
    return f"{module}.{caller.f_code.co_name}:{caller.f_lineno}"


@contextmanager
def _observe_stats(record: dict[str, Any]) -> Iterator[None]:
    original = os.stat
    active: ContextVar[bool] = ContextVar("record_navigation_stats", default=False)
    sites: dict[str, _Site] = {}
    lock = Lock()

    def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if not active.get():
            return original(path, *args, **kwargs)
        site = _site(sys._getframe(1))
        raw = path if isinstance(path, int) else os.fspath(path)
        name = raw if isinstance(raw, int) else os.fsdecode(raw)
        key = (kwargs.get("dir_fd"), name)
        started = time.perf_counter_ns()
        failed = False
        try:
            return original(raw, *args, **kwargs)
        except OSError:
            failed = True
            raise
        finally:
            elapsed = time.perf_counter_ns() - started
            with lock:
                if site not in sites:
                    sites[site] = _Site()
                row = sites[site]
                row.calls += 1
                row.errors += int(failed)
                row.elapsed += elapsed
                row.paths.add(key)

    with patch.object(os, "stat", stat):
        token = active.set(True)
        try:
            yield
        finally:
            active.reset(token)
    record["unique_paths"] = len({p for row in sites.values() for p in row.paths})
    record["sites"] = [
        {
            "site": site,
            "calls": row.calls,
            "errors": row.errors,
            "unique_paths": len(row.paths),
            "stat_ns": row.elapsed,
        }
        for site, row in sorted(sites.items())
    ]


@contextmanager
def measure(records: list[dict[str, Any]], *, instrumented: bool) -> Iterator[None]:
    """仅包围本进程常驻服务的单次执行；不计客户端启动和探针汇总。"""
    execute = navigation._execute

    async def timed(root: str, request: Path) -> bytes:
        record: dict[str, Any] = {"instrumented": instrumented}
        observer = _observe_stats(record) if instrumented else nullcontext()
        with observer:
            start = time.perf_counter_ns()
            result = await execute(root, request)
            record["host_ns"] = time.perf_counter_ns() - start
        records.append(record)
        return result

    with patch.object(navigation, "_execute", timed):
        yield


async def _sample(root: Path, enabled: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with measure(records, instrumented=enabled):
        _, answer = await asyncio.to_thread(bench._cli, root, "createShard", cold=False)
    if len(records) != 1:
        raise RuntimeError("查询未恰好经过本进程常驻服务一次")
    evidence = bench._evidence(answer)
    # 缺失值在预热和后续请求中可能相等，不能据此判定证据稳定。
    tag = evidence["answer_etag"]
    source = answer.get("source_evidence")
    if not isinstance(tag, str) or not tag.strip():
        raise ValueError("常驻答复缺少有效的 answer_etag")
    if not isinstance(source, dict) or not all(
        isinstance(value, str) and value.strip()
        for value in (source.get("freshness"), source.get("reason"))
    ):
        raise ValueError("常驻答复缺少新鲜度或复核原因")
    evidence["source_evidence"] = source
    return records[0], evidence


async def run(root: Path, pairs: int) -> list[dict[str, Any]]:
    if pairs < 1:
        raise ValueError("至少需要一对样本")
    for path, expected in HASHES.items():
        if hashlib.sha256((root / path).read_bytes()).hexdigest() != expected:
            raise ValueError(f"源码与 {REVISION} 不一致")
    location = resolve_index_location(str(root))
    if not location.published:
        raise ValueError("需要已发布的索引")
    host = navigation.Host()
    rows: list[dict[str, Any]] = []
    try:
        host.bind(str(root))
        if host._root != str(root):
            raise RuntimeError("无法独占常驻服务")
        _, reference = await _sample(root, False)
        for pair in range(pairs):
            order = (True, False) if pair % 2 else (False, True)
            for enabled in order:
                row, evidence = await _sample(root, enabled)
                if evidence != reference:
                    raise ValueError(f"第 {pair + 1} 对的调用证据与预热不一致")
                rows.append({"pair": pair + 1, **row})
    finally:
        host.close()
    if resolve_index_location(str(root)).path != location.path:
        raise RuntimeError("诊断期间索引发生换代")
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--pairs", type=int, default=6)
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or args.pairs < 1:
        parser.error("仅支持 Linux，至少需要一对样本")
    with patch.dict(os.environ, TSA_RESIDENT="first-use"):
        samples = asyncio.run(run(args.root.resolve(), args.pairs))
    print(json.dumps({"revision": REVISION, "samples": samples}, indent=2))
