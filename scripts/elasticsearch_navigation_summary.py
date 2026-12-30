"""汇总 Elasticsearch 导航延迟的 CI 测量结果，输出 Markdown（#2081、#1993）。

只读工作流写下的 JSON：``build.json``（建库耗时、退出码、最大 RSS）、
``machine.json``（机器事实）和 ``round-<i>.json``（每轮
``scripts/benchmark_elasticsearch_navigation.py`` 的 ``run()`` 结果）。
口径见 ``docs/specs/navigation-latency.md``。

本模块只用标准库，不导入 ``tree_sitter_analyzer``：汇总步骤在 ``if: always()``
下运行，此时项目环境可能没有装好。目标未达标仍以 0 退出，这是测量，不是门禁。
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

COLD_LIMIT_MS = 10_000.0
HOT_P95_LIMIT_MS = 500.0
PEAK_LIMIT_MIB = 512.0
SPEC = "docs/specs/navigation-latency.md"
EMPTY = "—"
RSS_NOTE = "（GNU time；取已回收进程中最大的一个，不是总和）"
#: 冷查询分项的键与列名，口径见规格的“分项口径（#2081）”。
COLD_PHASES = (
    ("interpreter", "解释器启动"),
    ("client", "客户端启动"),
    ("index_open", "索引打开"),
    ("query", "查询"),
    ("serialize", "序列化"),
    ("other", "其余"),
    ("total", "合计"),
)
#: 常驻 CLI 分项的键与行名。
RESIDENT_PHASES = (
    ("interpreter", "解释器启动"),
    ("client", "客户端启动"),
    ("ipc", "IPC"),
    ("server_query", "服务端查询"),
    ("server_serialize", "服务端序列化"),
    ("output", "客户端输出"),
    ("other", "其余"),
    ("total", "合计"),
)


@dataclass(frozen=True)
class Machine:
    """工作流记录的机器事实。"""

    cpu_model: str
    nproc: int
    mem_total_mib: int
    disk_mount: str
    disk_total_bytes: int
    disk_avail_bytes: int


@dataclass(frozen=True)
class Build:
    """一次空库建库的结果。``max_rss_kib`` 为 None 表示 GNU time 没有给出读数。"""

    exit_code: int
    elapsed_s: float
    timeout_s: float
    max_rss_kib: int | None

    @property
    def timed_out(self) -> bool:
        """失败且耗时达到预算即为超时：timeout 返回 124，强杀后返回 137。"""
        return self.exit_code != 0 and self.elapsed_s >= self.timeout_s


@dataclass(frozen=True)
class Phases:
    """一轮探针运行的分项（毫秒，#2081）。"""

    #: （方法名，逐出后冷查询一行的数值格），按结果中的顺序。
    cold: tuple[tuple[str, tuple[str, ...]], ...]
    #: 常驻 CLI 每次探针运行的各项。
    resident: tuple[dict[str, float], ...]


@dataclass(frozen=True)
class Round:
    """一轮基准结果中汇总要用的字段。"""

    index: int
    create_index_ms: float
    create_shard_ms: float
    cli_p95_ms: float
    mcp_p95_ms: float
    cli_samples_ms: tuple[float, ...]
    mcp_samples_ms: tuple[float, ...]
    peak_mib: float
    index_bytes: int
    #: 每个方法的（方法名，调用方总数，可能分派点数），按结果中的顺序（#2081）。
    answers: tuple[tuple[str, int, int], ...]
    #: 探针分项；结果里没有这一项（旧结果）时为 None。
    phases: Phases | None
    stdio_samples_ms: tuple[float, ...]
    cold_io: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class RoundFailure:
    """没有可用结果的一轮，``reason`` 说明原因。"""

    index: int
    reason: str


def nearest_rank_p95(samples: Sequence[float]) -> float:
    """最近秩 P95，与 benchmark 的 ``_stats`` 同一规则。"""
    return sorted(samples)[math.ceil(0.95 * len(samples)) - 1]


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _samples(value: Any) -> tuple[float, ...]:
    samples = tuple(float(item) for item in value)
    if not samples:
        raise ValueError("空样本")
    return samples


def _answers(value: Any) -> tuple[tuple[str, int, int], ...]:
    """从答案投影中取每个方法的调用方总数与可能分派点数。"""
    if not isinstance(value, dict) or not value:
        raise ValueError("缺少答案投影")
    return tuple(
        (str(name), int(answer["caller_count"]), len(answer["java_dispatch_sites"]))
        for name, answer in value.items()
    )


def _cold_cells(item: Any) -> tuple[str, ...]:
    """冷查询一行的数值格：逐出后的各项、execute 耗时差（带符号）与读盘字节。
    分项为 None 表示这一步没有发生（认证被排除时的索引打开），记“跳过”。"""
    read, cold = item["evicted_read_bytes"], item["evicted_ms"]
    return (
        *(
            "跳过" if cold[key] is None else f"{float(cold[key]):,.1f}"
            for key, _ in COLD_PHASES
        ),
        f"{float(item['evicted_minus_rerun_execute_ms']):,.1f}",
        "不可用" if read is None else f"{int(read):,}",
    )


def _phases(value: Any) -> Phases | None:
    """读探针分项。没有这一项时为 None；字段不全时抛错，整轮记为失败。"""
    if value is None:
        return None
    cold = tuple((str(name), _cold_cells(item)) for name, item in value["cold"].items())
    resident = tuple(
        {key: float(sample[key]) for key, _ in RESIDENT_PHASES}
        for sample in value["resident_cli_ms"]
    )
    if not cold or not resident:
        raise ValueError("分项为空")
    return Phases(cold, resident)


def load_machine(path: Path) -> Machine | str:
    """读机器事实；读不到时返回原因。"""
    if not path.is_file():
        return f"缺少 {path.name}"
    try:
        data = _read_json(path)
        return Machine(
            cpu_model=str(data["cpu_model"]),
            nproc=int(data["nproc"]),
            mem_total_mib=int(data["mem_total_mib"]),
            disk_mount=str(data["disk_mount"]),
            disk_total_bytes=int(data["disk_total_bytes"]),
            disk_avail_bytes=int(data["disk_avail_bytes"]),
        )
    except (ValueError, KeyError, TypeError):
        return f"{path.name} 无法解析"


def load_build(path: Path) -> Build | str:
    """读建库结果；读不到时返回原因。"""
    if not path.is_file():
        return f"缺少 {path.name}，建库未运行"
    try:
        data = _read_json(path)
        rss = data["max_rss_kib"]
        return Build(
            exit_code=int(data["exit_code"]),
            elapsed_s=float(data["elapsed_s"]),
            timeout_s=float(data["timeout_s"]),
            max_rss_kib=None if rss is None else int(rss),
        )
    except (ValueError, KeyError, TypeError):
        return f"{path.name} 无法解析"


def _observations(
    data: dict[str, Any], index: int
) -> tuple[tuple[float, ...], tuple[tuple[str, ...], ...]]:
    """旧产物不补零。新产物缺样本或字段时整轮无效。"""
    if "mcp_stdio" not in data and "cold_io" not in data:
        return (), ()
    samples = _samples(data["mcp_stdio"]["samples_ms"])
    if len(samples) != len(data["mcp_in_process"]["samples_ms"]) or any(
        not math.isfinite(value) or value < 0 for value in samples
    ):
        raise ValueError("stdio 样本数量或耗时无效")
    rows = []
    for method in ("createIndex", "createShard"):
        item = data["cold_io"][method]
        values = (item["pages_before"], item["pages_after"], item["read_bytes"])
        if any(
            value is not None and (type(value) is not int or value < 0)
            for value in values
        ):
            raise ValueError("冷查询计数无效")
        before, after, read = values
        observed = before == 0 and after and read
        rows.append(
            (
                method,
                str(index),
                *("不可用" if v is None else f"{v:,}" for v in values),
                "已观测" if observed else "未验证",
            )
        )
    return samples, tuple(rows)


def load_round(path: Path, index: int) -> Round | RoundFailure:
    """读一轮结果。文件缺失、不是 JSON 或字段不全都记为失败轮，不中止汇总。"""
    if not path.is_file():
        return RoundFailure(index, f"缺少 {path.name}")
    try:
        data = _read_json(path)
    except (ValueError, UnicodeDecodeError):
        return RoundFailure(index, f"{path.name} 无法解析")
    try:
        cold = data["cold_cli_after_db_evict_request_ms"]
        cli = data["cli_resident"]
        mcp = data["mcp_in_process"]
        stdio, cold_io = _observations(data, index)
        return Round(
            index=index,
            create_index_ms=float(cold["createIndex"]),
            create_shard_ms=float(cold["createShard"]),
            cli_p95_ms=float(cli["p95_ms"]),
            mcp_p95_ms=float(mcp["p95_ms"]),
            cli_samples_ms=_samples(cli["samples_ms"]),
            mcp_samples_ms=_samples(mcp["samples_ms"]),
            peak_mib=float(data["peak_process_mib"]),
            index_bytes=int(data["index_bytes"]),
            answers=_answers(data["answers"]),
            phases=_phases(data.get("phases")),
            stdio_samples_ms=stdio,
            cold_io=cold_io,
        )
    except (ValueError, KeyError, TypeError):
        return RoundFailure(index, f"{path.name} 缺少字段或类型不符")


def _machine_line(machine: Machine | str) -> str:
    if isinstance(machine, str):
        return f"- 机器：{machine}"
    gib = 1024**3
    return (
        f"- 机器：{machine.cpu_model}，{machine.nproc} 个逻辑核，"
        f"内存 {machine.mem_total_mib:,} MiB，工作盘 {machine.disk_mount} "
        f"可用 {machine.disk_avail_bytes / gib:.1f} GiB，"
        f"共 {machine.disk_total_bytes / gib:.1f} GiB"
    )


def _build_line(build: Build) -> str:
    if build.exit_code == 0:
        status = "成功"
    elif build.timed_out:
        status = f"超时（预算 {build.timeout_s:,.0f} s）"
    else:
        status = "失败"
    if build.max_rss_kib is None:
        rss = "最大单进程 RSS 未知"
    else:
        rss = f"最大单进程 RSS {build.max_rss_kib / 1024:,.1f} MiB{RSS_NOTE}"
    line = f"- 建库：{status}，退出码 {build.exit_code}，用时 {build.elapsed_s:,.3f} s，{rss}"
    if build.exit_code != 0:
        line += "。没有可用索引，未测量查询。"
    return line


def _row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _hot_p95_text(p95: float) -> str:
    """仅当一位小数会掩盖超限时，显示可回读的精度。"""
    shown = f"{p95:,.1f}"
    if p95 > HOT_P95_LIMIT_MS and shown == f"{HOT_P95_LIMIT_MS:,.1f}":
        return str(p95)
    return shown


def _round_row(outcome: Round | RoundFailure) -> str:
    if isinstance(outcome, RoundFailure):
        return _row([str(outcome.index), f"失败：{outcome.reason}", *[EMPTY] * 5])
    return _row(
        [
            str(outcome.index),
            f"{outcome.create_index_ms / 1000:,.3f}",
            f"{outcome.create_shard_ms / 1000:,.3f}",
            _hot_p95_text(outcome.cli_p95_ms),
            _hot_p95_text(outcome.mcp_p95_ms),
            f"{outcome.peak_mib:,.1f}",
            f"{outcome.index_bytes:,}",
        ]
    )


@dataclass(frozen=True)
class Pooled:
    """有效轮次合并后的读数。"""

    cold_ms: tuple[float, ...]
    create_index_max_ms: float
    create_shard_max_ms: float
    cli_samples: int
    mcp_samples: int
    cli_p95_ms: float
    mcp_p95_ms: float
    peak_max_mib: float


def pool(rounds: Sequence[Round]) -> Pooled:
    """合并有效轮次：冷查询取全部读数，P95 取全部样本，峰值取最大。"""
    cli = [sample for item in rounds for sample in item.cli_samples_ms]
    mcp = [sample for item in rounds for sample in item.mcp_samples_ms]
    return Pooled(
        cold_ms=tuple(
            value
            for item in rounds
            for value in (item.create_index_ms, item.create_shard_ms)
        ),
        create_index_max_ms=max(item.create_index_ms for item in rounds),
        create_shard_max_ms=max(item.create_shard_ms for item in rounds),
        cli_samples=len(cli),
        mcp_samples=len(mcp),
        cli_p95_ms=nearest_rank_p95(cli),
        mcp_p95_ms=nearest_rank_p95(mcp),
        peak_max_mib=max(item.peak_mib for item in rounds),
    )


def _verdict(met: bool) -> str:
    return "达标" if met else "未达标"


def _pooled_section(pooled: Pooled, valid: int, expected: int) -> list[str]:
    under = sum(1 for value in pooled.cold_ms if value < COLD_LIMIT_MS)
    total = len(pooled.cold_ms)
    lines = [
        _row(
            [
                f"合并（{valid}/{expected} 轮有效）",
                f"{pooled.create_index_max_ms / 1000:,.3f}",
                f"{pooled.create_shard_max_ms / 1000:,.3f}",
                _hot_p95_text(pooled.cli_p95_ms),
                _hot_p95_text(pooled.mcp_p95_ms),
                f"{pooled.peak_max_mib:,.1f}",
                EMPTY,
            ]
        ),
        "",
        f"- 冷查询共 {total} 次，{under} 次低于 10 s，"
        f"最大 {max(pooled.cold_ms) / 1000:,.3f} s。",
        "- 合并行的冷查询列取各方法最大值；P95 取全部样本"
        f"（CLI {pooled.cli_samples} 个，MCP {pooled.mcp_samples} 个）的最近秩 P95。",
        "- 峰值是基准进程自身的 ru_maxrss（RUSAGE_SELF，最大常驻集）。"
        "该进程在进程内托管常驻服务和 MCP 工具，不含 CLI 子进程。",
        "",
        f"### 判定（对照 {SPEC}）",
        "",
        f"- 冷查询每次 < {COLD_LIMIT_MS:,.0f} ms：{_verdict(under == total)}"
        f"（{under}/{total} 次）",
        f"- CLI 常驻 P95 ≤ {HOT_P95_LIMIT_MS:,.0f} ms："
        f"{_verdict(pooled.cli_p95_ms <= HOT_P95_LIMIT_MS)}"
        f"（合并 {_hot_p95_text(pooled.cli_p95_ms)} ms）",
        f"- MCP 进程内 P95 ≤ {HOT_P95_LIMIT_MS:,.0f} ms："
        f"{_verdict(pooled.mcp_p95_ms <= HOT_P95_LIMIT_MS)}"
        f"（合并 {_hot_p95_text(pooled.mcp_p95_ms)} ms）",
        f"- 峰值 ≤ {PEAK_LIMIT_MIB:,.0f} MiB："
        f"{_verdict(pooled.peak_max_mib <= PEAK_LIMIT_MIB)}"
        f"（最大 {pooled.peak_max_mib:,.1f} MiB）",
    ]
    if valid < expected:
        lines.append(f"- 只有 {valid}/{expected} 轮有效，判定只覆盖有效轮次。")
    return lines


def _answers_section(rounds: Sequence[Round]) -> list[str]:
    """有效轮次中每个方法的调用方总数与可能分派点数，按方法、轮次排序。"""
    if not rounds:
        return []
    rows = sorted(
        (name, item.index, callers, dispatch)
        for item in rounds
        for name, callers, dispatch in item.answers
    )
    return [
        "",
        "### 每个方法的答案",
        "",
        _row(["方法", "轮", "调用方总数", "可能分派点"]),
        "|---|---:|---:|---:|",
        *(
            _row([name, str(index), str(callers), str(dispatch)])
            for name, index, callers, dispatch in rows
        ),
    ]


def _spread(values: Sequence[float]) -> tuple[float, float, float]:
    """中位数、最近秩 P95 与最大值。"""
    return statistics.median(values), nearest_rank_p95(values), max(values)


def _phases_section(rounds: Sequence[Round]) -> list[str]:
    """探针分项（#2081）：冷查询逐方法逐轮一行，常驻 CLI 合并全部探针样本。"""
    if not rounds:
        return []
    lines = [
        "",
        "### 分项耗时（ms）",
        "",
        "- 分项来自与正式样本分开的探针运行，不参与判定。"
        f"口径见 {SPEC} 的“分项口径（#2081）”。",
    ]
    if missing := [str(item.index) for item in rounds if item.phases is None]:
        lines.append(f"- 第 {'、'.join(missing)} 轮没有分项数据。")
    probed = [(item.index, item.phases) for item in rounds if item.phases is not None]
    if not probed:
        return lines
    cold = sorted((name, i, cells) for i, item in probed for name, cells in item.cold)
    samples = [sample for _, item in probed for sample in item.resident]
    return [
        *lines,
        "",
        "冷查询（请求逐出数据库页后的探针运行）。execute 耗时差是请求逐出后与复跑的"
        " execute 耗时差，带符号，不归因为读盘；首次物理读盘耗时未验证：",
        "",
        _row(
            ["方法", "轮", *(label for _, label in COLD_PHASES)]
            + ["execute 耗时差", "读盘字节"]
        ),
        "|---|" + "---:|" * (len(COLD_PHASES) + 3),
        *(_row([name, str(index), *cells]) for name, index, cells in cold),
        "",
        f"常驻 CLI（合并 {len(samples)} 次探针运行）：",
        "",
        _row(["阶段", "中位数", "P95", "最大"]),
        "|---|---:|---:|---:|",
        *(
            _row([label, *(f"{v:,.1f}" for v in _spread([s[key] for s in samples]))])
            for key, label in RESIDENT_PHASES
        ),
    ]


def _transport_section(rounds: Sequence[Round], expected: int) -> list[str]:
    """单列正式冷查询的页缓存证据与 stdio 的端到端热样本。"""
    observed = [r for r in rounds if r.stdio_samples_ms]
    if not observed:
        return []
    if len(observed) != expected:
        verdict = f"- MCP stdio 数据不全（{len(observed)}/{expected} 轮），不作判定。"
    else:
        samples = [value for r in observed for value in r.stdio_samples_ms]
        p95 = nearest_rank_p95(samples)
        shown = _hot_p95_text(p95)
        verdict = (
            f"- MCP stdio 热查询 P95 ≤ {HOT_P95_LIMIT_MS:,.0f} ms："
            f"{_verdict(p95 <= HOT_P95_LIMIT_MS)}（{len(samples)} 个样本，{shown} ms）。"
        )
    return [
        "",
        "### 正式冷查询的页缓存证据与标准流",
        "",
        verdict,
        "- 仅当查询前索引驻留页数为零、查询后有驻留页且确有存储读取时记为已观测。"
        "读取字节包含其他文件，物理介质缓存状态未验证。独立 stdio 服务不计入原宿主峰值。",
        "",
        _row(
            ["方法", "轮", "查询前驻留页", "查询后驻留页", "读取字节", "冷页与存储读取"]
        ),
        "|---|---:|---:|---:|---:|---|",
        *(_row(cells) for r in observed for cells in r.cold_io),
    ]


def _rounds_section(results_dir: Path, expected: int) -> list[str]:
    outcomes = [
        load_round(results_dir / f"round-{index}.json", index)
        for index in range(1, expected + 1)
    ]
    valid = [outcome for outcome in outcomes if isinstance(outcome, Round)]
    lines = [
        *_answers_section(valid),
        *_transport_section(valid, expected),
        *_phases_section(valid),
        "",
        "### 每轮",
        "",
        _row(
            [
                "轮",
                "createIndex 冷查询 s",
                "createShard 冷查询 s",
                "CLI P95 ms",
                "MCP P95 ms",
                "峰值 MiB",
                "索引字节",
            ]
        ),
        "|---:|---:|---:|---:|---:|---:|---:|",
        *(_round_row(outcome) for outcome in outcomes),
    ]
    if not valid:
        return [*lines, "", f"### 判定（对照 {SPEC}）", "", "- 无有效轮次，不作判定。"]
    return [*lines, *_pooled_section(pool(valid), len(valid), expected)]


def render(results_dir: Path, expected_rounds: int) -> str:
    """把结果目录渲染成 Markdown。建库未成功时只报告建库，不给出查询数字。"""
    lines = [
        "## Elasticsearch 导航延迟测量",
        "",
        f"测量口径见 {SPEC}。目标未达标不会让作业失败；建库或某轮运行失败会。",
        "",
        _machine_line(load_machine(results_dir / "machine.json")),
    ]
    build = load_build(results_dir / "build.json")
    if isinstance(build, str):
        return "\n".join([*lines, f"- 建库：{build}。未测量查询。"])
    lines.append(_build_line(build))
    if build.exit_code != 0:
        return "\n".join(lines)
    return "\n".join([*lines, *_rounds_section(results_dir, expected_rounds)])


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("轮数必须是正整数")
    return number


def main(argv: Sequence[str] | None = None) -> int:
    """打印汇总。目标未达标也返回 0。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results_dir", type=Path, help="工作流写结果 JSON 的目录")
    parser.add_argument("--rounds", type=_positive, default=3, help="计划运行的轮数")
    args = parser.parse_args(argv)
    print(render(args.results_dir, args.rounds))
    return 0


if __name__ == "__main__":
    sys.exit(main())
