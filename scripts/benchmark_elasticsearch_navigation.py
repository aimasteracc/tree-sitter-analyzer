"""复测已建库的 Elasticsearch 一跳查询。仅在独立 Linux 测试副本上逐出数据库页。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

from scripts.verify_elasticsearch_dispatch import EXPECTED, HASHES, REVISION, verify
from tree_sitter_analyzer.cache.generation_routing import resolve_index_location
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.resident import navigation


def _cli(root: Path, name: str, *, cold: bool) -> tuple[float, dict[str, Any]]:
    env = dict(os.environ, TSA_RESIDENT="off" if cold else "first-use")
    argv = [
        sys.executable,
        "-m",
        "tree_sitter_analyzer",
        "--project-root",
        str(root),
        "--callers",
        f"IndicesService.{name}",
        "--format",
        "json",
    ]
    started = time.perf_counter()
    proc = subprocess.run(argv, capture_output=True, env=env, check=True, timeout=180)
    elapsed = (time.perf_counter() - started) * 1000
    answer = json.loads(proc.stdout)
    verify(name, answer)
    return elapsed, answer


def _evidence(answer: dict[str, Any]) -> dict[str, Any]:
    return {
        key: answer.get(key)
        for key in (
            "answer_etag",
            "callers",
            "caller_count",
            "completeness",
            "completeness_reasons",
            "stale",
            "java_dispatch_sites",
            "java_dispatch_sites_truncated",
            "unresolved_sites",
            "name_only_sites",
        )
    }


def _stats(samples: list[float]) -> dict[str, Any]:
    return {
        "median_ms": statistics.median(samples),
        "p95_ms": sorted(samples)[math.ceil(0.95 * len(samples)) - 1],
        "max_ms": max(samples),
        "samples_ms": samples,
    }


async def run(root: Path, samples: int) -> dict[str, Any]:
    import resource

    for path, expected in HASHES.items():
        if hashlib.sha256((root / path).read_bytes()).hexdigest() != expected:
            raise ValueError(f"源码与 {REVISION} 不一致，检查 {path}")
    location = resolve_index_location(str(root))
    if not location.published:
        raise ValueError("需要已发布的全仓索引")
    cold = {}
    reference = {}
    for name in ("createIndex", "createShard"):
        with location.path.open("rb") as db:
            os.posix_fadvise(db.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        cold[name], answer = _cli(root, name, cold=True)
        reference[name] = _evidence(answer)
    host = navigation.Host()
    tool = CodeGraphCallersTool(str(root))

    async def pair(method: str) -> tuple[float, float]:
        started = time.perf_counter()
        result = await tool.execute(
            {"function_name": f"IndicesService.{method}", "output_format": "json"}
        )
        mcp_ms = (time.perf_counter() - started) * 1000
        verify(method, result)
        cli_ms, remote = await asyncio.to_thread(_cli, root, method, cold=False)
        evidence = _evidence(result)
        if evidence != _evidence(remote) or evidence != reference.setdefault(
            method, evidence
        ):
            raise ValueError(f"{method} 的调用证据或指纹不一致")
        return mcp_ms, cli_ms

    try:
        with patch.object(navigation, "_respond", wraps=navigation._respond) as respond:
            host.bind(str(root))
            if host._root != str(root):
                raise RuntimeError("无法独占此项目的常驻服务")
            for name in EXPECTED:
                await pair(name)
            pairs = [await pair("createShard") for _ in range(samples)]
            if respond.call_count != len(EXPECTED) + samples:
                raise RuntimeError("部分 CLI 查询未经过当前常驻服务")
    finally:
        host.close()
    if resolve_index_location(str(root)).path != location.path:
        raise RuntimeError("复测期间索引发生换代")
    return {
        "revision": REVISION,
        "index_bytes": location.path.stat().st_size,
        "cold_cli_after_db_evict_request_ms": cold,
        "hot_symbol": "IndicesService.createShard",
        "mcp_in_process": _stats([p[0] for p in pairs]),
        "cli_resident": _stats([p[1] for p in pairs]),
        "server_responses": respond.call_count,
        "peak_process_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
        "etags": {name: data["answer_etag"] for name, data in reference.items()},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--samples", type=int, default=20)
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or args.samples < 20:
        parser.error("仅支持 Linux，热测至少 20 对")
    with patch.dict(os.environ, TSA_RESIDENT="first-use"):
        print(json.dumps(asyncio.run(run(args.root.resolve(), args.samples)), indent=2))
