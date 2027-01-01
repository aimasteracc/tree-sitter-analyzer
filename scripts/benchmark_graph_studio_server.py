"""星图（Graph Studio）服务端计时，只读（#2170 第 6 项）。

测量口径：只量服务端——从客户端发出请求，到响应 JSON 解码完成为止。
浏览器的帧等待、布局与绘制不在范围内，输出的 ``scope`` 字段也如此声明。

只读保证：不调用 ``ensure_knowledge_graph_ready``，不建索引；没有已发布的索引分代就以退出码 2
结束，不创建任何文件，也不打开旧式未发布的索引（它会被可写打开）。运行前后各取一次索引身份（代次、路径、大小、mtime_ns），
不一致则输出 ``index_unchanged: false`` 并以退出码 3 结束。

各轮首屏在同一进程内新建服务与服务器：模块导入、SQLite 与操作系统的缓存在轮间共享，
第 1 轮之后是热态。要量冷启动，请每轮单独起进程并自行清缓存。

用法：``python -m scripts.benchmark_graph_studio_server ROOT [--rounds 3] [--repeat 10]
[--depth 2] [--symbol NAME[:LINE] ...] [--output PATH]``。结果 JSON 写到标准输出（或 ``--output``），
诊断写到标准错误。
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import platform
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

from tree_sitter_analyzer.cache.generation_routing import resolve_index_location
from tree_sitter_analyzer.knowledge_graph.builder import KnowledgeGraphBuilder
from tree_sitter_analyzer.knowledge_graph.server import (
    KnowledgeGraphService,
    _make_handler,
)

SCOPE = (
    "server-side timing only: from sending the request to the response JSON being "
    "decoded; browser frame waits, layout and paint are excluded"
)

#: 浏览器首屏的默认请求（见 static/app.js）。
FIRST_SCREEN = (
    ("files", "/api/files?" + urlencode({"q": "", "limit": 5000})),
    (
        "graph",
        "/api/graph?"
        + urlencode(
            {"lod": "symbol", "focus": "", "max_nodes": 1200, "max_edges": 3600}
        ),
    ),
    ("status", "/api/status"),
)


def percentile(values: Sequence[float], pct: float) -> float:
    """最近秩百分位：排序后取第 ceil(pct/100*n) 个。"""
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def parse_symbol(spec: str) -> tuple[str, int | None]:
    """``NAME[:LINE]`` 拆成名字与可选行号；末段不是数字时整串都是名字。"""
    name, sep, tail = spec.rpartition(":")
    if sep and name and tail.isdigit():
        return name, int(tail)
    return spec, None


def fingerprint(payload: Any) -> str:
    """规范化 JSON（键排序、紧凑分隔）的 sha256。"""
    text = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def index_identity(root: str) -> dict[str, Any]:
    """当前索引的身份：代次（非代次路由时为 None）、路径、大小、mtime_ns。"""
    location = resolve_index_location(root)
    stat = location.path.stat()
    return {
        "generation_id": location.selector.generation_id if location.selector else None,
        "path": str(location.path),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }


@contextmanager
def count_builds() -> Iterator[SimpleNamespace]:
    """统计 ``KnowledgeGraphBuilder.build`` 的调用次数；退出时还原类属性。"""
    original = KnowledgeGraphBuilder.__dict__["build"]
    counter = SimpleNamespace(count=0)

    def counted(self: KnowledgeGraphBuilder, *args: Any, **kwargs: Any) -> Any:
        counter.count += 1
        return original(self, *args, **kwargs)

    KnowledgeGraphBuilder.build = counted  # type: ignore[method-assign]
    try:
        yield counter
    finally:
        KnowledgeGraphBuilder.build = original  # type: ignore[method-assign]


@contextmanager
def serving(root: str) -> Iterator[tuple[KnowledgeGraphService, int, float]]:
    """新建服务与 127.0.0.1 随机端口的服务器；返回（服务、端口、构造毫秒数）。"""
    started = time.perf_counter()
    service = KnowledgeGraphService(root)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    open_ms = (time.perf_counter() - started) * 1000
    try:
        yield service, server.server_port, open_ms
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def timed_get(port: int, path: str) -> tuple[float, Any]:
    """毫秒数从发出请求起，到 ``json.loads`` 完成止。"""
    started = time.perf_counter()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
        if response.status != 200:
            raise RuntimeError(f"{path} -> HTTP {response.status}")
        payload = json.loads(body)
    finally:
        conn.close()
    return (time.perf_counter() - started) * 1000, payload


def first_screen_round(root: str, index: int) -> dict[str, Any]:
    """一轮首屏：全新服务与服务器，按浏览器的顺序请求三个接口。"""
    started = time.perf_counter()
    with count_builds() as builds, serving(root) as (service, port, open_ms):
        record: dict[str, Any] = {
            "round": index,
            "backend": service.backend.backend_name,
            "open_ms": open_ms,
        }
        for name, path in FIRST_SCREEN:
            ms, payload = timed_get(port, path)
            item: dict[str, Any] = {"ms": ms, "fingerprint": fingerprint(payload)}
            if name == "files":
                item["count"] = len(payload["files"])
            elif name == "graph":
                item["nodes"] = len(payload["nodes"])
                item["edges"] = len(payload["edges"])
            record[name] = item
        record["total_ms"] = (time.perf_counter() - started) * 1000
    record["full_builds"] = builds.count
    return record


def resolve_definition(
    matches: list[dict[str, Any]], line: int | None
) -> tuple[str | None, str | None, list[str]]:
    """返回（节点 ID, 未解析原因, 候选 ID）。"""
    candidates = [m["id"] for m in matches]
    chosen = (
        matches
        if line is None
        else [m for m in matches if m["metadata"].get("line") == line]
    )
    if len(chosen) == 1:
        return chosen[0]["id"], None, candidates
    if not matches:
        return None, "not_found", candidates
    if not chosen:
        return None, "no_definition_at_line", candidates
    return None, "ambiguous", candidates


def expand(root: str, spec: str, depth: int, repeat: int) -> dict[str, Any]:
    """一个符号的展开：先解析定义，再取一次首次耗时与 ``repeat`` 次热样本。"""
    name, line = parse_symbol(spec)
    with serving(root) as (_, port, _):
        definitions_ms, found = timed_get(
            port, "/api/definitions?" + urlencode({"q": name})
        )
        node_id, reason, candidates = resolve_definition(found["matches"], line)
        if found.get("truncated"):
            # 同名定义超过一页时无法确认唯一，也可能漏掉指定行的定义（#2222）。
            node_id, reason = None, "definitions_truncated"
        if node_id is None:
            return {
                "symbol": spec,
                "reason": reason,
                "candidates": candidates,
                "definitions_ms": definitions_ms,
            }
        path = "/api/trace?" + urlencode(
            {"id": node_id, "direction": "upstream", "depth": depth}
        )
        first_ms, graph = timed_get(port, path)
        first_print = fingerprint(graph)
        hot: list[float] = []
        stable = True
        for _ in range(repeat):
            ms, again = timed_get(port, path)
            hot.append(ms)
            stable = stable and fingerprint(again) == first_print
    return {
        "symbol": spec,
        "id": node_id,
        "definitions_ms": definitions_ms,
        "first_ms": first_ms,
        "hot_samples_ms": hot,
        "hot_p50_ms": percentile(hot, 50) if hot else None,
        "hot_p95_ms": percentile(hot, 95) if hot else None,
        "hot_max_ms": max(hot) if hot else None,
        "nodes": len(graph["nodes"]),
        "edges": len(graph["edges"]),
        "unbound_sites": graph["stats"]["unbound_sites"],
        "truncated": graph["attributes"]["truncated"],
        "fingerprint": first_print,
        "stable": stable,
    }


def peak_rss_bytes() -> int | None:
    """本进程的内存峰值；平台不支持时为 None。"""
    try:
        if sys.platform.startswith("linux"):
            import resource

            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        if sys.platform == "win32":
            import psutil

            return int(psutil.Process().memory_info().peak_wset)
    except (ImportError, OSError, AttributeError):
        pass
    return None


def machine_info() -> dict[str, str]:
    cpu = platform.processor()
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        for text in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if text.startswith("model name"):
                cpu = text.partition(":")[2].strip()
                break
    return {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cpu": cpu,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="星图服务端计时（只读）")
    parser.add_argument("root", help="已建好并发布索引的项目根目录")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--repeat", type=int, default=10)
    parser.add_argument("--depth", type=int, default=2)
    parser.add_argument("--symbol", action="append", default=[], metavar="NAME[:LINE]")
    parser.add_argument("--output", help="结果写到此文件，而不是标准输出")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = os.path.abspath(args.root)
    # 只接受已发布的分代：发布版本只读打开；旧式未发布的索引会被 ASTCache 可写打开（#2222）。
    location = resolve_index_location(root)
    if not (location.published and location.path.exists()):
        print(
            f"no published index generation under {root}; this script is read-only, "
            "never builds an index and does not open unpublished ones. "
            "Build and publish the index first.",
            file=sys.stderr,
        )
        return 2
    before = index_identity(root)
    rounds = [first_screen_round(root, i + 1) for i in range(args.rounds)]
    with count_builds() as expansion_builds:
        items = [expand(root, s, args.depth, args.repeat) for s in args.symbol]
    after = index_identity(root)
    unchanged = before == after
    result = {
        "scope": SCOPE,
        "project_root": root,
        "parameters": {
            "rounds": args.rounds,
            "repeat": args.repeat,
            "depth": args.depth,
            "symbols": args.symbol,
        },
        "machine": machine_info(),
        "peak_rss_bytes": peak_rss_bytes(),
        "index_before": before,
        "index_after": after,
        "index_unchanged": unchanged,
        "first_screen": {
            "rounds": rounds,
            "stable": all(
                len({r[name]["fingerprint"] for r in rounds}) == 1
                for name, _ in FIRST_SCREEN
            ),
        },
        "expansion_full_builds": expansion_builds.count,
        "expansions": [i for i in items if "reason" not in i and i["edges"] > 0],
        "empty_expansions": [i for i in items if "reason" not in i and i["edges"] == 0],
        "unresolved": [i for i in items if "reason" in i],
    }
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    if not unchanged:
        print(
            "index changed during the run; timings are not trustworthy", file=sys.stderr
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
