"""Elasticsearch 导航延迟汇总脚本的行为测试。

脚本只读工作流写下的 JSON（建库、机器、每轮基准结果），输出 Markdown：
每轮一行、合并一行、按规格逐项判定。建库失败时不给出任何查询数字。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.elasticsearch_navigation_summary import main, nearest_rank_p95, render

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MACHINE = {
    "cpu_model": "AMD EPYC 7763 64-Core Processor",
    "nproc": 4,
    "mem_total_mib": 15990,
    "disk_mount": "/",
    "disk_total_bytes": 72 * 1024**3,
    "disk_avail_bytes": 50 * 1024**3,
}
MACHINE_LINE = (
    "- 机器：AMD EPYC 7763 64-Core Processor，4 个逻辑核，内存 15,990 MiB，"
    "工作盘 / 可用 50.0 GiB，共 72.0 GiB"
)
RSS_NOTE = "（GNU time；取已回收进程中最大的一个，不是总和）"
HEADER = [
    "## Elasticsearch 导航延迟测量",
    "",
    "测量口径见 docs/specs/navigation-latency.md。"
    "目标未达标不会让作业失败；建库或某轮运行失败会。",
    "",
    MACHINE_LINE,
]
BUILD_OK = {
    "exit_code": 0,
    "elapsed_s": 12345.678,
    "timeout_s": 18000,
    "max_rss_kib": 2786752,
}


def _answer(callers: int, dispatch: int) -> dict[str, Any]:
    """答案投影中汇总要读的两项：调用方总数与可能分派点列表（#2081）。"""
    return {
        "caller_count": callers,
        "java_dispatch_sites": [
            {"file": "IndicesClusterStateService.java", "line": 900 + k}
            for k in range(dispatch)
        ],
    }


ANSWERS = {
    "createShard": _answer(0, 1),
    "createIndex": _answer(1, 1),
    "removeIndex": _answer(1, 5),
}


def _round(
    cold: tuple[float, float],
    cli: tuple[list[float], float],
    mcp: tuple[list[float], float],
    peak: float,
) -> dict[str, Any]:
    """按 benchmark_elasticsearch_navigation.run() 的返回形状造一轮结果。

    每组样本的 P95 由测试手算后直接写入，不调用被测模块。
    汇总不读 revision，这里不写完整的 40 位提交号，以免被密钥扫描误报。
    答案投影只保留汇总要读的字段；汇总不读原始证据 ``evidence``，这里不写。
    """
    return {
        "revision": "pinned-elasticsearch-revision",
        "index_bytes": 5917614080,
        "cold_cli_after_db_evict_request_ms": {
            "createIndex": cold[0],
            "createShard": cold[1],
        },
        "hot_symbol": "IndicesService.createShard",
        "mcp_in_process": {
            "median_ms": 0.0,
            "p95_ms": mcp[1],
            "max_ms": max(mcp[0]),
            "samples_ms": mcp[0],
        },
        "cli_resident": {
            "median_ms": 0.0,
            "p95_ms": cli[1],
            "max_ms": max(cli[0]),
            "samples_ms": cli[0],
        },
        "server_responses": 23,
        "peak_process_mib": peak,
        "etags": {"createIndex": "etag-a", "createShard": "etag-b"},
        "answers": ANSWERS,
    }


def _series(start: float) -> list[float]:
    """20 个连续整数毫秒值；最近秩 P95 是第 19 个，即 start + 18。"""
    return [start + k for k in range(20)]


# 第 1 轮：CLI 100..119（P95 118），MCP 40..59（P95 58）。
ROUND_1 = _round((1200.0, 900.0), (_series(100.0), 118.0), (_series(40.0), 58.0), 300.0)
# 第 2 轮：CLI 200..219（P95 218），MCP 10..29（P95 28）。
ROUND_2 = _round((1500.0, 800.0), (_series(200.0), 218.0), (_series(10.0), 28.0), 310.5)


def _write(directory: Path, name: str, payload: object) -> None:
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


def _results(
    tmp_path: Path,
    build: dict[str, Any] | None = None,
    rounds: dict[int, dict[str, Any]] | None = None,
) -> Path:
    _write(tmp_path, "machine.json", MACHINE)
    if build is not None:
        _write(tmp_path, "build.json", build)
    for index, payload in (rounds or {}).items():
        _write(tmp_path, f"round-{index}.json", payload)
    return tmp_path


def _line(text: str, prefix: str) -> str:
    """取以 prefix 开头的唯一一行，找不到或不唯一都让测试失败。"""
    matches = [line for line in text.splitlines() if line.startswith(prefix)]
    assert len(matches) == 1, (prefix, matches)
    return matches[0]


def _verdicts(text: str) -> list[str]:
    _, _, tail = text.partition("### 判定（对照 docs/specs/navigation-latency.md）\n\n")
    return tail.splitlines()


def _answers_table(text: str) -> list[str]:
    """取“每个方法的答案”一节的表格行；没有这一节时为空列表。"""
    _, _, tail = text.partition("### 每个方法的答案\n\n")
    table, _, _ = tail.partition("\n\n")
    return table.splitlines()


def test_p95_uses_the_benchmark_nearest_rank_rule() -> None:
    # 与 benchmark 的 _stats 相同：sorted(samples)[ceil(0.95 * n) - 1]。
    assert nearest_rank_p95([float(v) for v in range(20, 0, -1)]) == 19.0


def test_round_row_reports_the_benchmark_values(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: ROUND_1, 2: ROUND_2}), 2)
    assert _line(text, "| 1 |") == (
        "| 1 | 1.200 | 0.900 | 118.0 | 58.0 | 300.0 | 5,917,614,080 |"
    )


def test_pooled_row_uses_all_samples_not_the_largest_round_p95(tmp_path: Path) -> None:
    # 合并 40 个样本的第 38 个：CLI 217（不是两轮最大的 218），MCP 57。
    text = render(_results(tmp_path, BUILD_OK, {1: ROUND_1, 2: ROUND_2}), 2)
    assert _line(text, "| 合并") == (
        "| 合并（2/2 轮有效） | 1.500 | 0.900 | 217.0 | 57.0 | 310.5 | — |"
    )


def test_notes_count_cold_runs_and_name_the_sample_sizes(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: ROUND_1, 2: ROUND_2}), 2)
    assert [
        _line(text, "- 冷查询共"),
        _line(text, "- 合并行"),
        _line(text, "- 峰值是"),
    ] == [
        "- 冷查询共 4 次，4 次低于 10 s，最大 1.500 s。",
        "- 合并行的冷查询列取各方法最大值；P95 取全部样本"
        "（CLI 40 个，MCP 40 个）的最近秩 P95。",
        "- 峰值是基准进程自身的 ru_maxrss（RUSAGE_SELF，最大常驻集）。"
        "该进程在进程内托管常驻服务和 MCP 工具，不含 CLI 子进程。",
    ]


def test_successful_build_line_reports_time_exit_code_and_rss(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: ROUND_1}), 1)
    assert _line(text, "- 建库") == (
        f"- 建库：成功，退出码 0，用时 12,345.678 s，最大单进程 RSS 2,721.4 MiB{RSS_NOTE}"
    )


def test_machine_line_reports_cpu_cores_memory_and_disk(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: ROUND_1}), 1)
    assert _line(text, "- 机器") == MACHINE_LINE


def test_verdicts_when_every_target_is_met(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: ROUND_1, 2: ROUND_2}), 2)
    assert _verdicts(text) == [
        "- 冷查询每次 < 10,000 ms：达标（4/4 次）",
        "- CLI 常驻 P95 ≤ 500 ms：达标（合并 217.0 ms）",
        "- MCP 进程内 P95 ≤ 500 ms：达标（合并 57.0 ms）",
        "- 峰值 ≤ 512 MiB：达标（最大 310.5 MiB）",
    ]


def test_cold_run_of_exactly_ten_seconds_misses_the_target(tmp_path: Path) -> None:
    slow = _round(
        (10000.0, 900.0), (_series(100.0), 118.0), (_series(40.0), 58.0), 300.0
    )
    text = render(_results(tmp_path, BUILD_OK, {1: slow}), 1)
    assert _verdicts(text)[0] == "- 冷查询每次 < 10,000 ms：未达标（1/2 次）"


def test_hot_p95_of_exactly_500_ms_meets_the_target(tmp_path: Path) -> None:
    edge = _round((1200.0, 900.0), ([500.0] * 20, 500.0), ([500.0] * 20, 500.0), 300.0)
    text = render(_results(tmp_path, BUILD_OK, {1: edge}), 1)
    assert _verdicts(text)[1:3] == [
        "- CLI 常驻 P95 ≤ 500 ms：达标（合并 500.0 ms）",
        "- MCP 进程内 P95 ≤ 500 ms：达标（合并 500.0 ms）",
    ]


def test_hot_tables_and_verdicts_preserve_small_overruns(tmp_path: Path) -> None:
    edge = _round(
        (1200.0, 900.0),
        ([500.04] * 20, 500.04),
        ([500.000001] * 20, 500.000001),
        300.0,
    )
    text = render(_results(tmp_path, BUILD_OK, {1: edge}), 1)
    for prefix in ("| 1 |", "| 合并"):
        assert _line(text, prefix).split(" | ")[3:5] == ["500.04", "500.000001"]
    assert _verdicts(text)[1:3] == [
        "- CLI 常驻 P95 ≤ 500 ms：未达标（合并 500.04 ms）",
        "- MCP 进程内 P95 ≤ 500 ms：未达标（合并 500.000001 ms）",
    ]


def test_mcp_p95_above_500_ms_misses_the_target(tmp_path: Path) -> None:
    slow = _round(
        (1200.0, 900.0), (_series(100.0), 118.0), (_series(600.0), 618.0), 300.0
    )
    text = render(_results(tmp_path, BUILD_OK, {1: slow}), 1)
    assert _verdicts(text)[2] == "- MCP 进程内 P95 ≤ 500 ms：未达标（合并 618.0 ms）"


@pytest.mark.parametrize(
    ("peak", "expected"),
    [
        (512.0, "- 峰值 ≤ 512 MiB：达标（最大 512.0 MiB）"),
        (512.5, "- 峰值 ≤ 512 MiB：未达标（最大 512.5 MiB）"),
    ],
    ids=["at-limit", "over-limit"],
)
def test_peak_verdict_uses_an_inclusive_512_mib_limit(
    tmp_path: Path, peak: float, expected: str
) -> None:
    edge = _round((1200.0, 900.0), (_series(100.0), 118.0), (_series(40.0), 58.0), peak)
    text = render(_results(tmp_path, BUILD_OK, {1: edge}), 1)
    assert _verdicts(text)[3] == expected


def test_failed_build_renders_no_query_numbers(tmp_path: Path) -> None:
    build = {
        "exit_code": 1,
        "elapsed_s": 120.5,
        "timeout_s": 18000,
        "max_rss_kib": 831488,
    }
    # 即使目录里有轮次文件，建库失败时也不能把它们当作本次结果。
    text = render(_results(tmp_path, build, {1: ROUND_1}), 3)
    assert text.splitlines() == [
        *HEADER,
        f"- 建库：失败，退出码 1，用时 120.500 s，最大单进程 RSS 812.0 MiB{RSS_NOTE}"
        "。没有可用索引，未测量查询。",
    ]


def test_timed_out_build_is_reported_as_a_timeout(tmp_path: Path) -> None:
    build = {
        "exit_code": 124,
        "elapsed_s": 18000.4,
        "timeout_s": 18000,
        "max_rss_kib": None,
    }
    text = render(_results(tmp_path, build), 3)
    assert text.splitlines() == [
        *HEADER,
        "- 建库：超时（预算 18,000 s），退出码 124，用时 18,000.400 s，"
        "最大单进程 RSS 未知。没有可用索引，未测量查询。",
    ]


def test_missing_build_record_renders_no_query_numbers(tmp_path: Path) -> None:
    text = render(_results(tmp_path), 3)
    assert text.splitlines() == [
        *HEADER,
        "- 建库：缺少 build.json，建库未运行。未测量查询。",
    ]


def test_missing_round_file_is_listed_as_a_failed_round(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: ROUND_1}), 2)
    assert _line(text, "| 2 |") == "| 2 | 失败：缺少 round-2.json | — | — | — | — | — |"


def test_unparsable_round_file_is_listed_as_a_failed_round(tmp_path: Path) -> None:
    results = _results(tmp_path, BUILD_OK)
    (results / "round-1.json").write_text(
        "Traceback (most recent call last)", encoding="utf-8"
    )
    text = render(results, 1)
    assert (
        _line(text, "| 1 |")
        == "| 1 | 失败：round-1.json 无法解析 | — | — | — | — | — |"
    )


def test_round_without_samples_is_listed_as_a_failed_round(tmp_path: Path) -> None:
    broken = dict(ROUND_1, cli_resident={"p95_ms": 1.0, "samples_ms": []})
    text = render(_results(tmp_path, BUILD_OK, {1: broken}), 1)
    assert _line(text, "| 1 |") == (
        "| 1 | 失败：round-1.json 缺少字段或类型不符 | — | — | — | — | — |"
    )


def test_answers_table_counts_callers_and_dispatch_sites_per_method_and_round(
    tmp_path: Path,
) -> None:
    # #2081：每轮写下三个方法的答案投影，汇总按方法列出调用方总数与可能分派点数。
    later = dict(ROUND_2, answers={**ANSWERS, "createShard": _answer(2, 1)})
    text = render(_results(tmp_path, BUILD_OK, {1: ROUND_1, 2: later}), 2)
    assert _answers_table(text) == [
        "| 方法 | 轮 | 调用方总数 | 可能分派点 |",
        "|---|---:|---:|---:|",
        "| createIndex | 1 | 1 | 1 |",
        "| createIndex | 2 | 1 | 1 |",
        "| createShard | 1 | 0 | 1 |",
        "| createShard | 2 | 2 | 1 |",
        "| removeIndex | 1 | 1 | 5 |",
        "| removeIndex | 2 | 1 | 5 |",
    ]


def test_round_without_answers_is_listed_as_a_failed_round(tmp_path: Path) -> None:
    broken = {key: value for key, value in ROUND_1.items() if key != "answers"}
    text = render(_results(tmp_path, BUILD_OK, {1: broken}), 1)
    assert _line(text, "| 1 |") == (
        "| 1 | 失败：round-1.json 缺少字段或类型不符 | — | — | — | — | — |"
    )


def test_no_valid_round_renders_no_answers_table(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK), 2)
    assert _answers_table(text) == []


def test_partial_rounds_are_flagged_after_the_verdicts(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: ROUND_1}), 3)
    assert _verdicts(text)[4] == "- 只有 1/3 轮有效，判定只覆盖有效轮次。"


def test_no_valid_round_gives_no_verdict(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK), 2)
    assert _verdicts(text) == ["- 无有效轮次，不作判定。"]


def test_main_exits_zero_when_a_target_is_missed(tmp_path: Path) -> None:
    slow = _round(
        (25000.0, 900.0), (_series(900.0), 918.0), (_series(40.0), 58.0), 700.0
    )
    results = _results(tmp_path, BUILD_OK, {1: slow})
    assert main([str(results), "--rounds", "1"]) == 0


def test_main_prints_the_rendered_markdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    results = _results(tmp_path, BUILD_OK, {1: ROUND_1})
    main([str(results), "--rounds", "1"])
    assert capsys.readouterr().out == render(results, 1) + "\n"


COLD_MS = {
    "interpreter": 40.0,
    "client": 210.0,
    "index_open": 150.0,
    "query": 850.0,
    "serialize": 12.5,
    "other": 137.5,
    "total": 1400.0,
}
RESIDENT_KEYS = (
    "interpreter client ipc server_query server_serialize output other total".split()
)
GAP_KEY = "evicted_minus_rerun_execute_ms"  # #2180：不叫首次读盘
SHARD_MS = dict(COLD_MS, index_open=None, total=2400.0)  # #2180 Codex P2：认证被排除


def _cold(evicted: dict[str, float], gap: float, read: int | None) -> dict[str, Any]:
    """一个方法的冷查询分项中汇总要读的字段。"""
    return {"evicted_ms": evicted, GAP_KEY: gap, "evicted_read_bytes": read}


def _phases(gap: float, base: int, shard_read: int | None) -> dict[str, Any]:
    """benchmark run() 写下的分项中汇总要读的字段（#2081）。
    常驻样本第 i 个阶段为 100 i + base + k，k = 0..9。"""
    return {
        "cold": {
            "createIndex": _cold(COLD_MS, gap, 8192),
            "createShard": _cold(SHARD_MS, gap / 2, shard_read),
        },
        "resident_cli_ms": [
            {key: float(100 * i + base + k) for i, key in enumerate(RESIDENT_KEYS)}
            for k in range(10)
        ],
    }


PROBED_1 = dict(ROUND_1, phases=_phases(600.0, 0, None))  # #2180：读盘计数器缺失
PROBED_2 = dict(ROUND_2, phases=_phases(-800.0, 10, 0))  # #2180：复跑更慢、零字节
COLD_INTRO = (
    "冷查询（请求逐出数据库页后的探针运行）。execute 耗时差是请求逐出后与复跑的"
    " execute 耗时差，带符号，不归因为读盘；首次物理读盘耗时未验证："
)


def _phase_section(text: str) -> list[str]:
    """取“分项耗时”一节的行，到下一节为止。"""
    _, _, tail = text.partition("### 分项耗时（ms）\n\n")
    return tail.partition("\n\n### ")[0].splitlines()


def _table_after(text: str, intro: str) -> list[str]:
    """取紧跟 intro 的表格行。"""
    return text.partition(intro + "\n\n")[2].partition("\n\n")[0].splitlines()


def test_cold_phase_table_lists_each_method_and_round(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: PROBED_1, 2: PROBED_2}), 2)
    cold = "40.0 | 210.0 | 150.0 | 850.0 | 12.5 | 137.5"
    assert _table_after(text, COLD_INTRO) == [
        "| 方法 | 轮 | 解释器启动 | 客户端启动 | 索引打开 | 查询 | 序列化 | 其余 "
        "| 合计 | execute 耗时差 | 读盘字节 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        f"| createIndex | 1 | {cold} | 1,400.0 | 600.0 | 8,192 |",
        f"| createIndex | 2 | {cold} | 1,400.0 | -800.0 | 8,192 |",
        "| createShard | 1 | 40.0 | 210.0 | 跳过 | 850.0 | 12.5 | 137.5 | 2,400.0 | 300.0 | 不可用 |",
        "| createShard | 2 | 40.0 | 210.0 | 跳过 | 850.0 | 12.5 | 137.5 | 2,400.0 | -400.0 | 0 |",
    ]


def test_resident_phase_table_pools_every_probe_sample(tmp_path: Path) -> None:
    # 两轮各 10 个样本合并为 0..19（再加 100 i）：中位数 9.5，最近秩 P95 18，最大 19。
    text = render(_results(tmp_path, BUILD_OK, {1: PROBED_1, 2: PROBED_2}), 2)
    assert _table_after(text, "常驻 CLI（合并 20 次探针运行）：") == [
        "| 阶段 | 中位数 | P95 | 最大 |",
        "|---|---:|---:|---:|",
        "| 解释器启动 | 9.5 | 18.0 | 19.0 |",
        "| 客户端启动 | 109.5 | 118.0 | 119.0 |",
        "| IPC | 209.5 | 218.0 | 219.0 |",
        "| 服务端查询 | 309.5 | 318.0 | 319.0 |",
        "| 服务端序列化 | 409.5 | 418.0 | 419.0 |",
        "| 客户端输出 | 509.5 | 518.0 | 519.0 |",
        "| 其余 | 609.5 | 618.0 | 619.0 |",
        "| 合计 | 709.5 | 718.0 | 719.0 |",
    ]


def test_phase_section_keeps_probe_runs_out_of_the_verdicts(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: PROBED_1}), 1)
    assert _phase_section(text)[0] == (
        "- 分项来自与正式样本分开的探针运行，不参与判定。"
        "口径见 docs/specs/navigation-latency.md 的“分项口径（#2081）”。"
    )


def test_rounds_without_phases_are_named(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: PROBED_1, 2: ROUND_2}), 2)
    assert _phase_section(text)[1] == "- 第 2 轮没有分项数据。"


def test_old_rounds_render_only_the_phase_notes(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: ROUND_1, 2: ROUND_2}), 2)
    assert _phase_section(text)[1:] == ["- 第 1、2 轮没有分项数据。"]


def test_malformed_phases_fail_the_round(tmp_path: Path) -> None:
    broken = dict(ROUND_1, phases={"cold": {}, "resident_cli_ms": []})
    text = render(_results(tmp_path, BUILD_OK, {1: broken}), 1)
    assert _line(text, "| 1 |") == (
        "| 1 | 失败：round-1.json 缺少字段或类型不符 | — | — | — | — | — |"
    )


def test_module_does_not_import_tree_sitter_analyzer() -> None:
    # 汇总步骤在 if: always() 下运行，环境可能没有装好，脚本只能依赖标准库。
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import scripts.elasticsearch_navigation_summary; "
        "print(sorted(m for m in sys.modules "
        "if m.partition('.')[0] == 'tree_sitter_analyzer'))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(PROJECT_ROOT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    assert result.stdout == "[]\n"


def _observed(row: dict[str, Any], start: float = 100.0) -> dict[str, Any]:
    return dict(
        row,
        mcp_stdio={"samples_ms": _series(start)},
        cold_io={
            "createIndex": {"pages_before": 0, "pages_after": 155, "read_bytes": 4096},
            "createShard": {"pages_before": 2, "pages_after": 33, "read_bytes": None},
        },
    )


def test_cold_page_evidence_does_not_imply_a_physical_disk_read(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: _observed(ROUND_1)}), 1)
    assert (
        _line(text, "| createIndex | 1 | 0 |")
        == "| createIndex | 1 | 0 | 155 | 4,096 | 已观测 |"
    )
    assert (
        _line(text, "| createShard | 1 | 2 |")
        == "| createShard | 1 | 2 | 33 | 不可用 | 未验证 |"
    )


@pytest.mark.parametrize(
    "before,after,read",
    [(None, 1, 42), (0, None, 42), (1, 1, 42), (0, 0, 42), (0, 1, None), (0, 1, 0)],
)
def test_missing_or_inconclusive_cold_sample_stays_unverified(
    tmp_path: Path, before, after, read
) -> None:
    row = _observed(ROUND_1)
    row["cold_io"]["createIndex"] = {
        "pages_before": before,
        "pages_after": after,
        "read_bytes": read,
    }
    text = render(_results(tmp_path, BUILD_OK, {1: row}), 1)
    assert len([line for line in text.splitlines() if line.endswith("未验证 |")]) == 2


def test_stdio_all_samples_pooled_separately_from_in_process(tmp_path: Path) -> None:
    rows = {1: _observed(ROUND_1), 2: _observed(ROUND_2, 500)}
    text = render(_results(tmp_path, BUILD_OK, rows), 2)
    assert (
        _line(text, "- MCP stdio")
        == "- MCP stdio 热查询 P95 ≤ 500 ms：未达标（40 个样本，517.0 ms）。"
    )


def test_missing_stdio_round_has_no_passing_verdict(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: _observed(ROUND_1), 2: ROUND_2}), 2)
    assert _line(text, "- MCP stdio") == "- MCP stdio 数据不全（1/2 轮），不作判定。"


@pytest.mark.parametrize("invalid", ["samples", "missing", "negative", "nan"])
def test_invalid_transport_fields_fail_the_round(tmp_path: Path, invalid: str) -> None:
    row = _observed(ROUND_1)
    if invalid == "samples":
        row["mcp_stdio"]["samples_ms"].pop()
    elif invalid == "missing":
        del row["cold_io"]
    elif invalid == "negative":
        row["cold_io"]["createIndex"]["read_bytes"] = -1
    else:
        row["mcp_stdio"]["samples_ms"][0] = float("nan")
    text = render(_results(tmp_path, BUILD_OK, {1: row}), 1)
    assert _line(text, "| 1 |") == (
        "| 1 | 失败：round-1.json 缺少字段或类型不符 | — | — | — | — | — |"
    )


def test_stdio_p95_includes_500ms_boundary(tmp_path: Path) -> None:
    text = render(_results(tmp_path, BUILD_OK, {1: _observed(ROUND_1, 482)}), 1)
    assert (
        _line(text, "- MCP stdio")
        == "- MCP stdio 热查询 P95 ≤ 500 ms：达标（20 个样本，500.0 ms）。"
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        (500.00, "达标（20 个样本，500.0 ms）。"),
        (500.04, "未达标（20 个样本，500.04 ms）。"),
        (500.000001, "未达标（20 个样本，500.000001 ms）。"),
    ],
)
def test_stdio_verdict_exposes_values_that_round_to_the_limit(
    tmp_path: Path, value: float, expected: str
) -> None:
    """#2081、PR #2184：显示精度不能掩盖超限。"""
    row = _observed(ROUND_1)
    row["mcp_stdio"]["samples_ms"] = [value] * 20
    text = render(_results(tmp_path, BUILD_OK, {1: row}), 1)
    assert _line(text, "- MCP stdio") == "- MCP stdio 热查询 P95 ≤ 500 ms：" + expected


@pytest.mark.parametrize("observed_index", [1, 2])
def test_mixed_rounds_keep_both_original_series_without_claiming_stdio_pass(
    tmp_path: Path, observed_index: int
) -> None:
    rows = {1: ROUND_1, 2: ROUND_2}
    rows[observed_index] = _observed(rows[observed_index])
    text = render(_results(tmp_path, BUILD_OK, rows), 2)
    assert _line(text, "- MCP stdio") == "- MCP stdio 数据不全（1/2 轮），不作判定。"
    assert _line(text, "| 合并") == (
        "| 合并（2/2 轮有效） | 1.500 | 0.900 | 217.0 | 57.0 | 310.5 | — |"
    )
    assert _line(text, f"| createIndex | {observed_index} | 0 |") == (
        f"| createIndex | {observed_index} | 0 | 155 | 4,096 | 已观测 |"
    )
