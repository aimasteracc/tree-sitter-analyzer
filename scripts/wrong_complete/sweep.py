"""夜间真实仓库扫描：抽样目标 → TSA 全量索引 → 两种模式查询 → 独立判定器评分。

移植自 dogfood r10-r12 的 ``bare_sweep.py`` / ``audit_complete.py``。任何**未被
已审查排除项覆盖**的错误 ``complete``（判定器的 ``target`` / ``possible`` 点没有被
已列出的调用方覆盖）都让进程以退出码 1 结束。

RFC-0047 阶段 2（夜间档）：每个答复另带一条 §1 记录（``row[mode]["record"]``），一个
仓库的记录合成记分板的一组（``--group-out``），并与基线里的同一组逐项比较
（``--baseline``）。hono / zod 不抽样，按 callers 门禁的版本化标注逐个评分
（``--labels``，见 ``gate_labels.py``）。不靠基线的规则（谎报、过期、逐条身份等式、已测量的组
须有记录）没有基线也让进程以 1 结束。

用法::

    uv run python -m scripts.wrong_complete.sweep --repo /tmp/rich --lang py \\
        --seed 20261024 --seed 20261101 --count 40 --out scores-rich.json \\
        [--exclusions scripts/wrong_complete/exclusions.json --label rich] \\
        [--group-out group-rich.json --baseline <scoreboard_baseline/nightly.json>]
    uv run python -m scripts.wrong_complete.sweep --repo /tmp/hono --lang ts \\
        --labels hono --out scores-hono.json --group-out group-hono.json
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from scripts.wrong_complete import gate_labels
from scripts.wrong_complete import scoreboard as sb
from scripts.wrong_complete.candidates import (
    Candidate,
    grep_call_lines,
    sample,
    tracked_files,
)
from scripts.wrong_complete.grep_cost import GrepCost, grep_cost
from scripts.wrong_complete.py_model import Project
from scripts.wrong_complete.py_oracle import PythonOracle
from scripts.wrong_complete.scorer import score
from scripts.wrong_complete.sites import Site, Target
from scripts.wrong_complete.token_oracle import JAVA_SUFFIXES, TokenCorpus, TokenOracle

MODES = ("bare", "qualified")
#: 真实仓库的索引文件上限（远大于 pinned 仓库的文件数）。
REPO_MAX_FILES = 20000
DEFAULT_SEED = 20261024
#: ``--lang`` → 记分板的组：语言名、状态、真值种类（RFC-0047 §2-3）。
GROUPS = {
    "py": ("python", sb.MEASURED_ORACLE, "oracle"),
    "java": ("java", sb.MEASURED_ORACLE, "oracle"),
    "ts": ("typescript", sb.MEASURED_LABELS, "labels"),
}
#: 判定器的输出与门禁标注都没有记录经人确认（RFC-0047 §2 的 ``truth.source``）。
TRUTH_SOURCE = "unconfirmed"

Exclusions = Mapping[tuple[str, str, str, int], str]


@dataclasses.dataclass(frozen=True)
class Cost:
    """一个目标的成本（RFC-0047 §1）：grep 只搜裸名，答复字节按模式各量一次。"""

    grep: GrepCost
    tsa_bytes: Mapping[str, int]


@dataclasses.dataclass(frozen=True)
class _Job:
    """一个要提问的目标：每种模式的提问名、真值点、自身定义行、是否 external。"""

    candidate: Candidate
    names: Mapping[str, str]
    sites: Sequence[Site]
    own_definition: Sequence[tuple[str, int]]
    external: bool = False


class LazySources(Mapping[str, str]):
    """按需读取仓库文件的只读映射（评分器补调用方区间时用）。

    ``files`` 只含索引里的普通文件（``tracked_files``）。这样的文件读不了时 ``OSError``
    原样抛出、整次扫描失败：跳过它会悄悄改变要钉住的 grep 数字，而读不了说明检出本身坏了。
    ``keep_newlines`` 为真时不转换行尾：量 grep 成本要与 git grep 一样保留 ``\\r``。
    """

    def __init__(
        self, repo: Path, files: list[str], *, keep_newlines: bool = False
    ) -> None:
        self.repo = repo
        self.files = files
        self._known = frozenset(files)
        self._newline = "" if keep_newlines else None
        self._cache: dict[str, str] = {}

    def __getitem__(self, key: str) -> str:
        if key not in self._cache:
            if key not in self._known:
                raise KeyError(key)
            with (self.repo / key).open(
                encoding="utf-8", errors="replace", newline=self._newline
            ) as handle:
                self._cache[key] = handle.read()
        return self._cache[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.files)

    def __len__(self) -> int:
        return len(self.files)


def build_oracle(
    lang: str, sources: Mapping[str, str]
) -> Callable[[Target], list[Site]]:
    """语言 → ``target -> sites``（项目模型只构建一次）。"""
    if lang == "py":
        project = Project({p: sources[p] for p in sources if p.endswith(".py")})
        return lambda target: PythonOracle(project, target).run()
    corpus = TokenCorpus(
        {p: sources[p] for p in sources if p.endswith(JAVA_SUFFIXES)}, JAVA_SUFFIXES
    )
    return lambda target: TokenOracle(corpus, target).run()


def load_exclusions(
    path: Path | None, label: str
) -> dict[tuple[str, str, str, int], str]:
    """已审查排除项：``(label, 限定名, file, line)`` → 理由。"""
    if path is None or not path.exists():
        return {}
    rows = json.loads(path.read_text(encoding="utf-8"))
    return {
        (row["repo"], row["target"], row["file"], int(row["line"])): row["reason"]
        for row in rows
        if row["repo"] == label
    }


def case_id(target: Target) -> str:
    """记分板记录的用例键：定义文件 + 限定名（同一组内唯一）。"""
    return f"{target.file}::{target.qualified}"


def reviewed(
    sites: Sequence[Site], exclusions: Exclusions, label: str, target: Target
) -> list[Site]:
    """去掉已审查排除的点：它们经人审过不是可能调用点（RFC-0047 §4）。"""
    return [
        s for s in sites if (label, target.qualified, s.file, s.line) not in exclusions
    ]


def judge(
    candidate: Candidate,
    answers: Mapping[str, Mapping[str, Any]],
    sites: list[Site],
    sources: Mapping[str, str],
    exclusions: Exclusions,
    label: str,
    cost: Cost,
    *,
    external: bool = False,
) -> dict[str, Any]:
    """一个目标两种模式的评分记录；``wrong`` 为未被排除的错误 complete 点。

    每种模式另带 RFC-0047 §1 的记录 ``record``：真值去掉已审查的排除点；标注为
    ``external`` 时任何 ``complete`` 都是谎报（``callers-gate.md:84-91``）。
    """
    target = candidate.target
    truth = reviewed(sites, exclusions, label, target)
    row: dict[str, Any] = {
        "target": target.qualified,
        "file": target.file,
        "line": target.line,
        "grep_call_lines": candidate.call_lines,
        "oracle_must_cover": sum(1 for s in sites if s.must_cover),
    }
    for mode in MODES:
        answer = answers[mode]
        result = score(answer, sites, sources)
        wrong = [
            s
            for s in result.wrong_complete
            if (label, target.qualified, s.file, s.line) not in exclusions
        ]
        record = sb.score_answer(
            answer,
            truth,
            sources,
            case=case_id(target),
            target=target,
            mode=mode,
            grep=cost.grep,
            tsa_bytes=cost.tsa_bytes[mode],
        )
        if external and record.completeness == "complete":
            record = dataclasses.replace(record, lie=True)
        row[mode] = {
            "completeness": answer.get("completeness"),
            "reasons": answer.get("completeness_reasons"),
            "listed": len(result.listed),
            "evidenced": len(result.evidenced),
            "silent": len(result.silent),
            "excluded": len(result.wrong_complete) - len(wrong),
            "wrong": [
                {
                    "file": s.file,
                    "line": s.line,
                    "verdict": s.verdict,
                    "reason": s.reason,
                    "caller": s.caller,
                }
                for s in wrong
            ],
            "record": sb.record_json(record),
        }
    return row


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """按模式汇总：样本数、complete 数、错误 complete 目标数与点数。"""
    out: dict[str, Any] = {"n": len(rows)}
    for mode in MODES:
        out[mode] = {
            "complete": sum(1 for r in rows if r[mode]["completeness"] == "complete"),
            "wrong_complete_targets": sum(1 for r in rows if r[mode]["wrong"]),
            "wrong_complete_sites": sum(len(r[mode]["wrong"]) for r in rows),
            "excluded_sites": sum(r[mode]["excluded"] for r in rows),
        }
    return out


def build_group(
    label: str, lang: str, rows: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """一个仓库的记分板组（RFC-0047 §2）：记录按行、再按模式排列。"""
    language, status, truth = GROUPS[lang]
    group = sb.Group(
        repo=label,
        language=language,
        status=status,
        truth_kind=truth,
        truth_source=TRUTH_SOURCE,
    )
    return sb.group_json(group, [row[mode]["record"] for row in rows for mode in MODES])


async def settle(
    answer: Mapping[str, Any], ask: Callable[[], Awaitable[Mapping[str, Any]]]
) -> Mapping[str, Any]:
    """预算受限就再问，最多 ``sb.MAX_BUDGET_RETRIES`` 次；仍受限就用最后一次的答复。"""
    for _attempt in range(sb.MAX_BUDGET_RETRIES):
        if not sb.is_budget_limited(answer):
            break
        answer = await ask()
    return answer


def _oracle_jobs(
    repo: Path, args: argparse.Namespace, sources: LazySources
) -> list[_Job]:
    """按种子抽样（同一目标被两个种子抽中只评一次），真值来自独立判定器。"""
    oracle = build_oracle(args.lang, sources)
    picked: dict[Target, Candidate] = {}
    for seed in args.seed:
        for candidate in sample(repo, args.lang, seed, args.count, sources.files):
            picked.setdefault(candidate.target, candidate)
    return [
        _Job(
            c,
            {"bare": c.target.name, "qualified": c.target.qualified},
            oracle(c.target),
            [(c.target.file, c.target.line)],
        )
        for c in picked.values()
    ]


def _label_jobs(name: str, sources: LazySources) -> list[_Job]:
    """门禁标注过的每个目标（不抽样），真值来自标注（RFC-0047 §3）。"""
    texts = dict(sources)
    jobs = []
    for item in gate_labels.load(name):
        target = item.target
        own = gate_labels.own_definition_lines(target.file, texts[target.file], target)
        jobs.append(
            _Job(
                Candidate(target, grep_call_lines(texts, target)),
                item.names,
                gate_labels.label_sites(item.label),
                own,
                item.external,
            )
        )
    return jobs


async def _score(
    repo: Path,
    job: _Job,
    sources: LazySources,
    exclusions: Exclusions,
    label: str,
    grep_sources: LazySources,
) -> dict[str, Any]:
    """两种模式各问一次（预算受限再问），量成本并评分。grep 成本按保留行尾的读法量。"""
    from scripts.wrong_complete.tsa_driver import (
        callers_arguments,
        query_callers,
        wire_bytes,
    )

    target = job.candidate.target
    answers: dict[str, Mapping[str, Any]] = {}
    for mode in MODES:

        async def ask(name: str = job.names[mode]) -> Mapping[str, Any]:
            return await query_callers(repo, name, target.file)

        answers[mode] = await settle(await ask(), ask)
    truth = reviewed(job.sites, exclusions, label, target)
    may_call = [s.key() for s in truth if s.must_cover]
    cost = Cost(
        grep_cost(grep_sources, target.name, may_call, job.own_definition),
        {
            mode: wire_bytes(
                answers[mode], callers_arguments(job.names[mode], target.file)
            )
            for mode in MODES
        },
    )
    sites = list(job.sites)
    return judge(
        job.candidate,
        answers,
        sites,
        sources,
        exclusions,
        label,
        cost,
        external=job.external,
    )


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    from scripts.wrong_complete.tsa_driver import index_project

    repo = Path(args.repo).resolve()
    started = time.perf_counter()
    sources = LazySources(repo, tracked_files(repo))
    if args.labels:
        jobs = _label_jobs(args.labels, sources)
    else:
        jobs = _oracle_jobs(repo, args, sources)
    indexed = await index_project(repo, max_files=REPO_MAX_FILES)
    index_seconds = round(time.perf_counter() - started, 1)
    exclusions = load_exclusions(
        Path(args.exclusions) if args.exclusions else None, args.label
    )
    grep_sources = LazySources(repo, sources.files, keep_newlines=True)
    rows = [
        await _score(repo, job, sources, exclusions, args.label, grep_sources)
        for job in jobs
    ]
    return {
        "label": args.label,
        "repo": str(repo),
        "lang": args.lang,
        "seeds": None if args.labels else args.seed,
        "labels": args.labels,
        "indexed_files": indexed.get("files_indexed") or indexed.get("indexed_files"),
        "index_seconds": index_seconds,
        "wall_seconds": round(time.perf_counter() - started, 1),
        "summary": summarize(rows),
        "rows": rows,
        "group": build_group(args.label, args.lang, rows),
    }


def baseline_messages(group: Mapping[str, Any], path: Path) -> list[str]:
    """与基线里的同一组逐项比较（RFC-0047 §4）；其余组由各自的矩阵作业比较。"""
    baseline = json.loads(path.read_text(encoding="utf-8"))
    label = (group["repo"], group["language"])
    mine = [
        g for g in baseline.get("groups") or [] if (g["repo"], g["language"]) == label
    ]
    return sb.compare_json({"groups": [group]}, {**baseline, "groups": mine})


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--lang", choices=tuple(GROUPS), required=True)
    parser.add_argument(
        "--seed", type=int, action="append", help=f"可重复；缺省 {DEFAULT_SEED}"
    )
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--out", required=True)
    parser.add_argument("--label", default="")
    parser.add_argument("--exclusions", default=None)
    parser.add_argument(
        "--labels",
        choices=gate_labels.LABEL_REPOS,
        default=None,
        help="按 callers 门禁的版本化标注评分该仓库的已标注目标（不抽样；与 --lang ts 一起）",
    )
    parser.add_argument("--group-out", default=None, help="写出本仓库的记分板组")
    parser.add_argument(
        "--baseline",
        default=None,
        help="scoreboard_baseline/nightly.json：比较其中本组",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行入口；有未排除的错误 complete、违反不靠基线的规则或基线违例时返回 1。"""
    parser = _parser()
    args = parser.parse_args(argv)
    if (args.lang == "ts") != (args.labels is not None):
        # RFC-0047 resolved question 5：TS 的判定器抽样另起 PR，本阶段 TS 只按标注评分。
        parser.error("--labels and --lang ts go together")
    args.label = args.label or Path(args.repo).name
    args.seed = args.seed or [DEFAULT_SEED]
    report = asyncio.run(_run(args))
    Path(args.out).write_text(
        json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8"
    )
    print(
        json.dumps({"label": report["label"], **report["summary"]}, ensure_ascii=False)
    )
    wrong = sum(report["summary"][mode]["wrong_complete_sites"] for mode in MODES)
    for row in report["rows"]:
        for mode in MODES:
            for site in row[mode]["wrong"]:
                print(
                    f"WRONG COMPLETE {mode} {row['target']} ({row['file']}) misses {site['file']}:{site['line']} [{site['verdict']}/{site['reason']}]"
                )
    group = report["group"]
    if args.group_out:
        Path(args.group_out).write_text(
            json.dumps(group, indent=1, ensure_ascii=False), encoding="utf-8"
        )
    # 有基线时不靠基线的规则由比较报出（不在基线里的组本身就是违例）；没有基线时单独检查：
    # 谎报、过期、逐条身份等式、已测量的组须有记录（RFC-0047 §4）。
    if args.baseline:
        messages = baseline_messages(group, Path(args.baseline))
    else:
        messages = sb.invariant_messages(group)
    for message in messages:
        print(f"SCOREBOARD {message}")
    return 1 if wrong or messages else 0


if __name__ == "__main__":
    sys.exit(main())
