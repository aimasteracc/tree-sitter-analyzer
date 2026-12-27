"""复测已建库的 Elasticsearch 一跳查询。仅在独立 Linux 测试副本上逐出数据库页。"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import hashlib
import json
import math
import mmap
import os
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from scripts.navigation_phase_probe import read_bytes
from scripts.verify_elasticsearch_dispatch import EXPECTED, HASHES, REVISION, verify
from tree_sitter_analyzer.cache.generation_routing import resolve_index_location
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.resident import navigation

#: 冻结比较时去掉的非语义字段（#2081、#1993）。答案任一层级的同名键都去掉，
#: 其余字段全部参与比较。耗时字段（``*_ms``）只在结果顶层，不在答案证据里，无须列出。
NON_SEMANTIC_FIELDS = frozenset(
    {
        # 答案指纹：由其余字段和调用方源码摘要算出。算法或任一被覆盖字段变了它就变，
        # 本身是哈希，无法审阅；它覆盖的语义字段已逐项比较。
        "answer_etag",
        # 内联的调用方源码：只是呈现。内联条数、行数上限或截断方式变了它就变，
        # 调用关系不变。
        "body",
    }
)

#: 先后有语义、按原序比较的列表（PR #2167 负责人评审）：callers 的先后是排名，
#: 排序会让冷查询、CLI、MCP 一起改变的排名躲过冻结。其余列表是调用点集合，统一排序。
ORDERED_FIELDS = frozenset({"callers"})


#: 探针子进程以仓库根为工作目录，``-m scripts.navigation_phase_probe`` 才能找到探针。
REPO = Path(__file__).resolve().parents[1]


def _arguments(root: Path, name: str) -> list[str]:
    """CLI 参数，正式运行与探针运行共用。"""
    return [
        "--project-root",
        str(root),
        "--callers",
        f"IndicesService.{name}",
        "--format",
        "json",
    ]


def _env(*, cold: bool) -> dict[str, str]:
    return dict(os.environ, TSA_RESIDENT="off" if cold else "first-use")


def _evict(path: Path) -> None:
    """请求操作系统逐出数据库页。只是建议，不清除全机缓存。"""
    with path.open("rb") as db:
        os.posix_fadvise(db.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def resident_pages(path: Path) -> int | None:
    """逐段查询 Linux 页缓存。只取映射首地址，不读取文件内容。"""
    if not sys.platform.startswith("linux"):
        return None
    try:
        mincore = ctypes.CDLL(None).mincore
        mincore.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p)
        chunk = 64 * 1024 * 1024
        with path.open("rb") as db:
            size = os.fstat(db.fileno()).st_size
            if not size:
                return None
            resident = 0
            for offset in range(0, size, chunk):
                length = min(chunk, size - offset)
                pages = (length + mmap.PAGESIZE - 1) // mmap.PAGESIZE
                vector = (ctypes.c_ubyte * pages)()
                # 私有映射仅用于获取地址，不向文件写入，也不预取页面。
                with mmap.mmap(
                    db.fileno(), length, access=mmap.ACCESS_COPY, offset=offset
                ) as view:
                    address = ctypes.addressof(ctypes.c_char.from_buffer(view))
                    if mincore(address, length, vector) != 0:
                        return None
                    resident += sum(flag & 1 for flag in vector)
            return resident
    except (AttributeError, OSError, ValueError, OverflowError, MemoryError):
        return None


def _cold_cli(
    root: Path, db: Path, name: str
) -> tuple[float, dict[str, Any], dict[str, int | None]]:
    """仅包住这次正式调用。Linux 计数包含已回收子进程的所有文件读取。"""
    _evict(db)
    before = resident_pages(db)
    start = read_bytes()
    elapsed, answer = _cli(root, name, cold=True)
    end = read_bytes()
    return (
        elapsed,
        answer,
        {
            "pages_before": before,
            "pages_after": resident_pages(db),
            "read_bytes": None
            if start is None or end is None or end < start
            else end - start,
        },
    )


def _cli(root: Path, name: str, *, cold: bool) -> tuple[float, dict[str, Any]]:
    argv = [sys.executable, "-m", "tree_sitter_analyzer", *_arguments(root, name)]
    started = time.perf_counter()
    proc = subprocess.run(
        argv, capture_output=True, env=_env(cold=cold), check=True, timeout=180
    )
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
            "unresolved_sites_total",
            "name_only_sites",
            "name_only_sites_total",
        )
    }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _order(item: Any) -> tuple[str, int, str]:
    """列表排序键：条目按文件、行号，其余按规范 JSON 文本。"""
    if isinstance(item, dict):
        line = item.get("line")
        file = str(item.get("file") or "")
        return file, line if isinstance(line, int) else -1, _canonical(item)
    return "", -1, _canonical(item)


def _strip(value: Any, *, ordered: bool = False) -> Any:
    if isinstance(value, dict):
        return projection(value)
    if isinstance(value, list):
        items = [_strip(item) for item in value]
        return items if ordered else sorted(items, key=_order)
    return value


def projection(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """冻结比较用的视图（#2081、#1993）：逐层去掉 NON_SEMANTIC_FIELDS，其余原样保留。

    ORDERED_FIELDS 里的列表保留原序；其余列表的先后只是排序策略，统一排序。
    重复条目保留。缺失记成的 None 保持 None，不改写成空列表或 False。
    """
    return {
        key: _strip(value, ordered=key in ORDERED_FIELDS)
        for key, value in sorted(evidence.items())
        if key not in NON_SEMANTIC_FIELDS
    }


def answer_record(reference: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    """结果中的答案部分：``evidence`` 是原始证据，供审阅；``answers`` 是比较用的投影。"""
    return {
        "answers": {name: projection(reference[name]) for name in EXPECTED},
        "evidence": {name: reference[name] for name in EXPECTED},
    }


def _field_changes(method: str, field: str, frozen: Any, observed: Any) -> list[str]:
    """两侧都是列表时按多重集合点名增减的条目；条目相同只是先后不同（只会出现在
    ORDERED_FIELDS 里）时报告第一个不同的位置；否则报告新旧两个值。"""
    where = f"{method}.{field}"
    if frozen == observed:
        return []
    if not (isinstance(frozen, list) and isinstance(observed, list)):
        return [f"{where}: {_canonical(frozen)} -> {_canonical(observed)}"]
    before = Counter(map(_canonical, frozen))
    after = Counter(map(_canonical, observed))
    added = sorted((after - before).elements())
    removed = sorted((before - after).elements())
    if not added and not removed:
        index = next(
            i
            for i, pair in enumerate(zip(frozen, observed, strict=True))
            if pair[0] != pair[1]
        )
        return [
            f"{where} order differs at index {index}: "
            f"{_canonical(frozen[index])} -> {_canonical(observed[index])}"
        ]
    return [f"{where} added: {row}" for row in added] + [
        f"{where} removed: {row}" for row in removed
    ]


def diff_projection(
    frozen: Mapping[str, Any], observed: Mapping[str, Any]
) -> list[str]:
    """逐方法、逐字段比较冻结答案与本次答案。空列表表示一致。"""
    changes = [
        f"{name} answer removed" for name in sorted(frozen.keys() - observed.keys())
    ]
    changes += [
        f"{name} answer added" for name in sorted(observed.keys() - frozen.keys())
    ]
    for name in sorted(frozen.keys() & observed.keys()):
        for field in sorted(frozen[name].keys() | observed[name].keys()):
            changes += _field_changes(
                name, field, frozen[name].get(field), observed[name].get(field)
            )
    return changes


def _probe(
    root: Path, name: str, *, cold: bool, reference: Mapping[str, Any]
) -> dict[str, Any]:
    """用探针运行一次 CLI，返回原始记录（#2081）。答案证据须与正式答案一致。"""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "phases.json"
        argv = [
            sys.executable,
            "-m",
            "scripts.navigation_phase_probe",
            str(out),
            "--",
            *_arguments(root, name),
        ]
        spawned = time.monotonic_ns()
        proc = subprocess.run(
            argv,
            capture_output=True,
            env=_env(cold=cold),
            check=True,
            timeout=180,
            cwd=REPO,
        )
        exited = time.monotonic_ns()
        record = json.loads(out.read_text(encoding="utf-8"))
    answer = json.loads(proc.stdout)
    verify(name, answer)
    if _evidence(answer) != reference:
        raise ValueError(f"{name} 的探针答案与正式答案不一致")
    return {"spawned_ns": spawned, "exited_ns": exited, **record}


def _event(record: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """取名为 ``name`` 的唯一事件。缺失或重复都报错，不猜用哪一个。"""
    events: list[Mapping[str, Any]] = record["events"]
    matches = [event for event in events if event["name"] == name]
    if len(matches) != 1:
        raise ValueError(f"探针事件 {name} 应恰有 1 个，实际 {len(matches)} 个")
    return matches[0]


def _span(record: Mapping[str, Any], name: str) -> int:
    event = _event(record, name)
    return int(event["end_ns"] - event["start_ns"])


def _with_rest(record: Mapping[str, Any], phases: dict[str, int]) -> dict[str, float]:
    """补上“其余”（合计减去各项）与“合计”，纳秒换成毫秒。"""
    total = record["exited_ns"] - record["spawned_ns"]
    parts = {**phases, "other": total - sum(phases.values()), "total": total}
    return {name: value / 1e6 for name, value in parts.items()}


def _index_open(record: Mapping[str, Any]) -> int | None:
    """索引打开的耗时；认证被排除、没有这一步时为 None（跳过）。

    只有同时记下 certification_ruled_out 才算合法跳过（#2180 Codex P2）；
    缺 index_open 又没有这个标记，是插桩缺失，照常报错。重复的也报错。
    """
    names = [event["name"] for event in record["events"]]
    if "index_open" not in names and "certification_ruled_out" in names:
        return None
    return _span(record, "index_open")


def cold_phases(record: Mapping[str, Any]) -> dict[str, float | None]:
    """一次冷查询探针运行的分项（毫秒）。口径见规格的“分项口径（#2081）”。"""
    execute = _event(record, "execute")
    opened = _index_open(record)
    phases = _with_rest(
        record,
        {
            "interpreter": record["started_ns"] - record["spawned_ns"],
            "client": execute["start_ns"] - record["started_ns"],
            "index_open": opened or 0,
            "query": _span(record, "execute") - (opened or 0),
            "serialize": _span(record, "output_json"),
        },
    )
    return {**phases, "index_open": None} if opened is None else {**phases}


def cold_record(evicted: Mapping[str, Any], warm: Mapping[str, Any]) -> dict[str, Any]:
    """请求逐出后与紧接着复跑的一对探针运行。

    耗时差是两次 execute 耗时之差，带符号（复跑更慢时为负），不归因为读盘：
    逐出只是请求，首次物理读盘耗时未验证。读盘字节读不到计数器时为 None。
    """
    execute = _event(evicted, "execute")
    start, end = execute["read_bytes_start"], execute["read_bytes_end"]
    gap_ns = _span(evicted, "execute") - _span(warm, "execute")
    return {
        "evicted_ms": cold_phases(evicted),
        "warm_ms": cold_phases(warm),
        "evicted_minus_rerun_execute_ms": gap_ns / 1e6,
        "evicted_read_bytes": None if start is None or end is None else end - start,
    }


def resident_phases(
    record: Mapping[str, Any], host: Mapping[str, int]
) -> dict[str, float]:
    """一次常驻 CLI 探针运行的分项（毫秒）。``host`` 是服务端 ``_execute`` 与
    工具 ``execute`` 的耗时（纳秒），由基准进程记下。"""
    query = _event(record, "resident_query")
    return _with_rest(
        record,
        {
            "interpreter": record["started_ns"] - record["spawned_ns"],
            "client": query["start_ns"] - record["started_ns"],
            "ipc": _span(record, "resident_query") - host["execute_ns"],
            "server_query": host["tool_ns"],
            "server_serialize": host["execute_ns"] - host["tool_ns"],
            "output": record["finished_ns"] - query["end_ns"],
        },
    )


async def _probe_resident(
    root: Path, samples: int, reference: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """常驻 CLI 的探针运行。服务端在本进程内，这里给 ``_execute`` 与工具计时。"""
    served: list[dict[str, int]] = []
    tool_ns: list[int] = []
    execute, tool = navigation._execute, CodeGraphCallersTool.execute

    async def timed_execute(project: str, request: Path) -> bytes:
        started = time.monotonic_ns()
        answer = await execute(project, request)
        elapsed = time.monotonic_ns() - started
        served.append({"execute_ns": elapsed, "tool_ns": tool_ns.pop()})
        return answer

    async def timed_tool(
        self: CodeGraphCallersTool, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        started = time.monotonic_ns()
        try:
            return await tool(self, arguments)
        finally:
            tool_ns.append(time.monotonic_ns() - started)

    records: list[dict[str, Any]] = []
    with (
        patch.object(navigation, "_execute", timed_execute),
        patch.object(CodeGraphCallersTool, "execute", timed_tool),
    ):
        for _ in range(samples):
            record = await asyncio.to_thread(
                _probe, root, "createShard", cold=False, reference=reference
            )
            if len(served) != len(records) + 1:
                raise RuntimeError("探针查询未经过当前常驻服务")
            records.append({**record, "host": served[-1]})
    return records


def _stats(samples: list[float]) -> dict[str, Any]:
    return {
        "median_ms": statistics.median(samples),
        "p95_ms": sorted(samples)[math.ceil(0.95 * len(samples)) - 1],
        "max_ms": max(samples),
        "samples_ms": samples,
    }


async def _stdio_series(
    session: Any, samples: int, reference: Mapping[str, Any]
) -> dict[str, Any]:
    """同一会话的每次调用都核对原始证据。只统计预热后的 createShard。"""

    async def ask(name: str) -> float:
        args = {
            "action": "callers",
            "function_name": f"IndicesService.{name}",
            "output_format": "json",
        }
        started = time.perf_counter()
        reply = await session.call_tool("nav", args)
        if reply.isError or len(reply.content) != 1 or reply.content[0].type != "text":
            raise ValueError(f"{name} 的 MCP stdio 协议错误")
        answer = json.loads(reply.content[0].text)
        elapsed = (time.perf_counter() - started) * 1000
        if not isinstance(answer, dict) or answer.get("success") is not True:
            raise ValueError(f"{name} 的 MCP stdio 答案错误")
        if _evidence(answer) != reference[name]:
            raise ValueError(f"{name} 的 MCP stdio 证据与正式答案不一致")
        return elapsed

    for name in reference:
        await ask(name)
    return _stats([await ask("createShard") for _ in range(samples)])


async def _stdio_samples(
    root: Path, samples: int, reference: Mapping[str, Any]
) -> dict[str, Any]:
    """在原宿主关闭且记录峰值后才加载 SDK、启动真实 MCP 服务。"""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tree_sitter_analyzer.mcp.server", "--project-root", str(root)],
        cwd=str(REPO),
        env={"TSA_RESIDENT": "first-use"},
    )
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(
            reader, writer, read_timeout_seconds=timedelta(seconds=180)
        ) as session,
    ):
        await session.initialize()
        return await _stdio_series(session, samples, reference)


async def run(root: Path, samples: int) -> dict[str, Any]:
    import resource

    for path, expected in HASHES.items():
        if hashlib.sha256((root / path).read_bytes()).hexdigest() != expected:
            raise ValueError(f"源码与 {REVISION} 不一致，检查 {path}")
    location = resolve_index_location(str(root))
    if not location.published:
        raise ValueError("需要已发布的全仓索引")
    cold = {}
    cold_io = {}
    reference = {}
    for name in ("createIndex", "createShard"):
        cold[name], answer, cold_io[name] = _cold_cli(root, location.path, name)
        reference[name] = _evidence(answer)
    # 探针运行在正式冷查询之后，不改变正式读数（#2081）。
    probed: dict[str, dict[str, Any]] = {}
    for name in ("createIndex", "createShard"):
        _evict(location.path)
        evicted = _probe(root, name, cold=True, reference=reference[name])
        warm = _probe(root, name, cold=True, reference=reference[name])
        probed[name] = {"evicted": evicted, "warm": warm}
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
        # 峰值是进程的历史最高值。在探针运行前读取，正式读数才与加探针前相同（#2081）。
        peak_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        # 正式热样本已计数完毕，探针运行不计入 server_responses。
        resident = await _probe_resident(root, samples, reference["createShard"])
    finally:
        host.close()
    stdio = await _stdio_samples(root, samples, reference)
    if resolve_index_location(str(root)).path != location.path:
        raise RuntimeError("复测期间索引发生换代")
    return {
        "revision": REVISION,
        "index_bytes": location.path.stat().st_size,
        "cold_cli_after_db_evict_request_ms": cold,
        "hot_symbol": "IndicesService.createShard",
        "cold_io": cold_io,
        "mcp_stdio": stdio,
        "mcp_in_process": _stats([p[0] for p in pairs]),
        "cli_resident": _stats([p[1] for p in pairs]),
        "server_responses": respond.call_count,
        "peak_process_mib": peak_mib,
        "etags": {name: data["answer_etag"] for name, data in reference.items()},
        # 分项来自上面的探针运行，不参与判定（#2081）。
        "phases": {
            "cold": {
                name: cold_record(pair["evicted"], pair["warm"])
                for name, pair in probed.items()
            },
            "resident_cli_ms": [resident_phases(r, r["host"]) for r in resident],
        },
        "phase_probes": {"cold": probed, "resident_cli": resident},
        # 三个方法的答案均已在 CLI、MCP 与首次查询之间核对一致。
        **answer_record(reference),
    }


def build_parser() -> argparse.ArgumentParser:
    """命令行只读冻结文件，没有写入或更新它的选项：基线由人工审阅后提交。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument(
        "--frozen",
        type=Path,
        help="人工审过的答案投影，形状同结果中的 answers；任一方法不同即失败",
    )
    return parser


if __name__ == "__main__":
    parser = build_parser()
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or args.samples < 20:
        parser.error("仅支持 Linux，热测至少 20 对")
    # 先读冻结文件，路径或内容有误时不必等完整复测。
    frozen = (
        json.loads(args.frozen.read_text(encoding="utf-8")) if args.frozen else None
    )
    with patch.dict(os.environ, TSA_RESIDENT="first-use"):
        result = asyncio.run(run(args.root.resolve(), args.samples))
    print(json.dumps(result, indent=2))
    if frozen is not None and (changes := diff_projection(frozen, result["answers"])):
        sys.exit("答案与冻结文件不一致：\n" + "\n".join(changes))
