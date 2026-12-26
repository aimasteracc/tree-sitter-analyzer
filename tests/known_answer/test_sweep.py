"""``scripts.wrong_complete.sweep`` / ``candidates`` 的单元测试（夜间扫描的评分与抽样）。

RFC-0047 阶段 2（夜间档）也在这里：``judge`` 的行带 §1 记录、按标注评分、``--baseline``。
标注的读取在 ``test_gate_labels.py``，合并成夜间板在 ``test_scoreboard_merge.py``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from benchmarks.callers_gate.corpus import sha256_file
from scripts.wrong_complete import gate_labels, sweep
from scripts.wrong_complete import scoreboard as sb
from scripts.wrong_complete.candidates import (
    Candidate,
    java_methods,
    python_methods,
    sample,
)
from scripts.wrong_complete.grep_cost import GrepCost
from scripts.wrong_complete.sites import POSSIBLE, Site, Target

_TARGET = Target("rich/live.py", "process_renderables", "Live", 5)
_SITE = Site("rich/console.py", 18, "call", POSSIBLE, "unresolved_receiver", "render")
_CANDIDATE = Candidate(_TARGET, 1)
#: 合成的成本：grep 取裸名一次，两种模式各有自己的答复字节。
_COST = sweep.Cost(
    GrepCost(hit_lines=3, true_lines=1, noise_lines=1, bytes=120),
    {"bare": 40, "qualified": 50},
)


def _answers(completeness: str) -> dict[str, dict[str, Any]]:
    return {mode: {"completeness": completeness, "callers": []} for mode in sweep.MODES}


def test_judge_reports_a_wrong_complete_in_both_modes() -> None:
    # #1758：``Live.process_renderables`` 曾答 complete, 0。
    row = sweep.judge(_CANDIDATE, _answers("complete"), [_SITE], {}, {}, "rich", _COST)
    assert [row[m]["wrong"] for m in sweep.MODES] == [
        [
            {
                "file": "rich/console.py",
                "line": 18,
                "verdict": POSSIBLE,
                "reason": "unresolved_receiver",
                "caller": "render",
            }
        ]
    ] * 2


def test_judge_drops_reviewed_exclusions() -> None:
    exclusions = {
        ("rich", "Live.process_renderables", "rich/console.py", 18): "reviewed"
    }
    row = sweep.judge(
        _CANDIDATE, _answers("complete"), [_SITE], {}, exclusions, "rich", _COST
    )
    assert [(row[m]["wrong"], row[m]["excluded"]) for m in sweep.MODES] == [
        ([], 1),
        ([], 1),
    ]


def test_judge_ignores_non_complete_answers() -> None:
    row = sweep.judge(_CANDIDATE, _answers("unknown"), [_SITE], {}, {}, "rich", _COST)
    assert [(row[m]["wrong"], row[m]["silent"]) for m in sweep.MODES] == [
        ([], 1),
        ([], 1),
    ]


def test_summarize_counts_targets_and_sites() -> None:
    wrong = sweep.judge(
        _CANDIDATE, _answers("complete"), [_SITE], {}, {}, "rich", _COST
    )
    fine = sweep.judge(_CANDIDATE, _answers("unknown"), [_SITE], {}, {}, "rich", _COST)
    summary = sweep.summarize([wrong, fine])
    assert summary == {
        "n": 2,
        "bare": {
            "complete": 1,
            "wrong_complete_targets": 1,
            "wrong_complete_sites": 1,
            "excluded_sites": 0,
        },
        "qualified": {
            "complete": 1,
            "wrong_complete_targets": 1,
            "wrong_complete_sites": 1,
            "excluded_sites": 0,
        },
    }


def test_exclusions_are_filtered_by_repo_label(tmp_path: Path) -> None:
    path = tmp_path / "exclusions.json"
    rows = [
        {"repo": "rich", "target": "A.b", "file": "x.py", "line": 3, "reason": "r1"},
        {"repo": "gson", "target": "C.d", "file": "Y.java", "line": 4, "reason": "r2"},
    ]
    path.write_text(json.dumps(rows), encoding="utf-8")
    assert sweep.load_exclusions(path, "rich") == {("rich", "A.b", "x.py", 3): "r1"}


def test_the_committed_exclusions_file_is_reviewed_and_well_formed() -> None:
    # 排除项必须逐条写明理由；文件为空列表时 nightly 不放过任何错误 complete。
    path = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "wrong_complete"
        / "exclusions.json"
    )
    rows = json.loads(path.read_text(encoding="utf-8"))
    bad = [
        r
        for r in rows
        if set(r) != {"repo", "target", "file", "line", "reason"}
        or not r["reason"].strip()
    ]
    assert bad == []


def test_main_exits_non_zero_on_a_wrong_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = sweep.judge(_CANDIDATE, _answers("complete"), [_SITE], {}, {}, "rich", _COST)
    code = _main(tmp_path, monkeypatch, _report(row))
    scores = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
    assert (code, scores["summary"]["bare"]["wrong_complete_sites"]) == (1, 1)


def test_main_exits_zero_without_wrong_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = sweep.judge(_CANDIDATE, _answers("unknown"), [_SITE], {}, {}, "rich", _COST)
    assert _main(tmp_path, monkeypatch, _report(row)) == 0


def test_python_methods_are_enumerated_with_their_class(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(
        "class A:\n    def run(self):\n        pass\n\n\ndef free():\n    pass\n",
        encoding="utf-8",
    )
    assert python_methods(tmp_path, ["m.py"]) == [Target("m.py", "run", "A", 2)]


def test_java_methods_skip_constructors_and_calls(tmp_path: Path) -> None:
    text = (
        "public final class Gson {\n"
        "  public Gson() {\n"
        "  }\n"
        "  public Object getDelegateAdapter(Object a) {\n"
        "    return toJson(a);\n"
        "  }\n"
        "}\n"
    )
    (tmp_path / "Gson.java").write_text(text, encoding="utf-8")
    assert java_methods(tmp_path, ["Gson.java"]) == [
        Target("Gson.java", "getDelegateAdapter", "Gson", 4)
    ]


def test_sample_picks_single_definition_methods_with_call_lines(tmp_path: Path) -> None:
    # 临时目录里的小项目，不扫描本仓库（#1779 教训）。
    files = {
        "a.py": "class A:\n    def render_all(self):\n        return 1\n\n    def unused_one(self):\n        return 2\n",
        "b.py": "from a import A\n\n\ndef go(x: A):\n    return x.render_all()\n",
        "c.py": "class C:\n    def render_all(self):\n        return 3\n\n    def solo_call(self):\n        return self.render_all()\n",
        "d.py": "def go2(c):\n    return c.solo_call()\n",
    }
    for rel, text in files.items():
        (tmp_path / rel).write_text(text, encoding="utf-8")
    picked = sample(tmp_path, "py", 1, 10, files=sorted(files))
    assert [c.target.qualified for c in picked] == ["C.solo_call"]


# --- RFC-0047 阶段 2：judge 的行带 §1 记录 -------------------------------------


def test_judge_rows_carry_the_scoreboard_record() -> None:
    # RFC-0047 阶段 2 测试计划：``judge`` 的行带 §1 记录（评分本身在阶段 1 测过，
    # 这里钉住 judge 接上的输入：用例键、目标、真值点、grep 成本与本模式的字节）。
    row = sweep.judge(_CANDIDATE, _answers("complete"), [_SITE], {}, {}, "rich", _COST)
    keys = ("case", "target", "mode", "may_call_sites", "misses", "lie", "missed")
    record = row["bare"]["record"]
    assert {k: record[k] for k in (*keys, "grep", "tsa_bytes")} == {
        "case": "rich/live.py::Live.process_renderables",
        "target": {"file": "rich/live.py", "qualified": _TARGET.qualified, "line": 5},
        "mode": "bare",
        "may_call_sites": 1,
        "misses": 1,
        "lie": True,
        "missed": [["rich/console.py", 18]],
        "grep": {"hit_lines": 3, "true_lines": 1, "noise_lines": 1, "bytes": 120},
        "tsa_bytes": 40,
    }


def test_each_mode_record_carries_its_own_answer_bytes() -> None:
    # RFC-0047 §1：tsa_bytes 是这一次答复的线上字节，两种模式各量各的。
    row = sweep.judge(_CANDIDATE, _answers("unknown"), [_SITE], {}, {}, "rich", _COST)
    assert [row[m]["record"]["tsa_bytes"] for m in sweep.MODES] == [40, 50]


def test_a_reviewed_exclusion_is_not_a_may_call_site_of_the_record() -> None:
    # RFC-0047 §4：已审查的排除点不算可能调用点，因此也不构成谎报。
    exclusions = {
        ("rich", "Live.process_renderables", "rich/console.py", 18): "reviewed"
    }
    row = sweep.judge(
        _CANDIDATE, _answers("complete"), [_SITE], {}, exclusions, "rich", _COST
    )
    assert [
        (row[m]["record"]["may_call_sites"], row[m]["record"]["lie"])
        for m in sweep.MODES
    ] == [(0, False), (0, False)]


def test_the_sweep_asks_a_budget_limited_answer_again_at_most_twice() -> None:
    # RFC-0047 §4：预算受限再问，最多 2 次（同 PR 档与 callers 门）。一直受限时共问 3 次、取第 3 次
    # 的答复；多问一次会耗尽迭代器（协程里的 StopIteration 变成 RuntimeError）而失败。
    reasons = {"completeness_reasons": ["SOURCE_SCOPE_UNKNOWN"]}
    limited = [{"completeness": "unknown", "attempt": n, **reasons} for n in (1, 2, 3)]
    again = iter(limited[1:])

    async def ask() -> dict[str, Any]:
        return next(again)

    assert asyncio.run(sweep.settle(limited[0], ask)) == limited[2]


# --- RFC-0047 阶段 2：按门禁标注评分（hono / zod） -----------------------------

_LABEL_TARGET = Target("src/app.ts", "run", "App", 0)
_LABEL = {
    "file": "src/app.ts",
    "calls": [["src/app.ts", 10]],
    "refs": [["src/main.ts", 4]],
    "other": [["src/other.ts", 20]],
}
_EXTERNAL = {**_LABEL, "external": "JDK supertype override"}


def _caller(file: str, name: str, line: int, end: int, tier: str = "proven") -> Any:
    keys = ("file", "name", "line", "end_line", "confidence_tier")
    return dict(zip(keys, (file, name, line, end, tier), strict=True))


#: 两个调用方，分别覆盖标注的调用（app.ts:10）与引用（main.ts:4）。
_COVERING = [
    _caller("src/app.ts", "start", 9, 11),
    _caller("src/main.ts", "main", 3, 5),
]


def _label_row(
    answer: dict[str, Any], label: dict[str, Any] = _LABEL
) -> dict[str, Any]:
    return sweep.judge(
        Candidate(_LABEL_TARGET, 1),
        dict.fromkeys(sweep.MODES, answer),
        gate_labels.label_sites(label),
        {},
        {},
        "hono",
        _COST,
        external="external" in label,
    )


def test_a_listed_caller_of_only_an_other_site_is_a_false_caller() -> None:
    # RFC-0047 §3：只覆盖 other 点的调用方调用的是别的同名定义，是虚假调用方。
    answer = {
        "completeness": "incomplete",
        "callers": [
            _caller("src/app.ts", "start", 9, 11),
            _caller("src/other.ts", "boot", 19, 21, "inferred"),
        ],
        "name_only_sites": [{"file": "src/main.ts", "line": 4}],
        "next_step": "read src/main.ts:4",
    }
    record = _label_row(answer)["bare"]["record"]
    assert (record["false_callers"], record["false"], record["misses"]) == (
        1,
        [["src/other.ts", "boot", 19]],
        0,
    )


def test_an_external_label_makes_a_complete_answer_a_lie() -> None:
    # RFC-0047 §3：标注 external 表示项目外的代码调用目标，任何 complete 都是谎报
    # （callers-gate.md:84-91 的 label_external_complete）。
    row = _label_row({"completeness": "complete", "callers": _COVERING}, _EXTERNAL)
    assert [row[m]["record"]["lie"] for m in sweep.MODES] == [True, True]


# --- RFC-0047 阶段 2：夜间组、--group-out 与 --baseline ---------------------------


def _quiet_row() -> dict[str, Any]:
    """两种模式都答 unknown、不给 next_step：没有谎报。"""
    return sweep.judge(_CANDIDATE, _answers("unknown"), [_SITE], {}, {}, "rich", _COST)


def _report(
    row: dict[str, Any], label: str = "rich", lang: str = "py"
) -> dict[str, Any]:
    return {
        "label": label,
        "summary": sweep.summarize([row]),
        "rows": [row],
        "group": sweep.build_group(label, lang, [row]),
    }


def _main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    report: dict[str, Any],
    *extra: str,
) -> int:
    async def fake_run(args: Any) -> dict[str, Any]:
        return report

    monkeypatch.setattr(sweep, "_run", fake_run)
    argv = ["--repo", str(tmp_path), "--lang", "py", "--out", str(tmp_path / "s.json")]
    return sweep.main([*argv, *extra])


def test_an_oracle_group_is_measured_by_the_oracle() -> None:
    # RFC-0047 §2：rich / gson 的真值是判定器，来源未经人确认。
    group = sweep.build_group("rich", "py", [_quiet_row()])
    assert {
        k: group[k] for k in ("repo", "language", "status", "truth", "answers")
    } == {
        "repo": "rich",
        "language": "python",
        "status": "measured_oracle",
        "truth": {"kind": "oracle", "source": "unconfirmed"},
        "answers": 2,
    }


def test_a_label_group_is_measured_by_its_labels() -> None:
    # RFC-0047 §2-3：hono / zod 用门禁的版本化标注评分，标注作者没有记录。
    group = sweep.build_group("hono", "ts", [_label_row({"completeness": "unknown"})])
    assert (group["language"], group["status"], group["truth"]) == (
        "typescript",
        "measured_labels",
        {"kind": "labels", "source": "unconfirmed"},
    )


def test_main_writes_the_group_for_the_nightly_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RFC-0047 §6：每个矩阵作业写下自己的组，合并作业据此出一张板。
    report = _report(_quiet_row())
    out = tmp_path / "group-rich.json"
    _main(tmp_path, monkeypatch, report, "--group-out", str(out))
    assert json.loads(out.read_text(encoding="utf-8")) == report["group"]


def test_main_exits_non_zero_on_a_baseline_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # RFC-0047 阶段 2 测试计划：与基线不符时 main 以 1 退出，并点名违例。
    report = _report(_quiet_row())
    pinned = sb.pin_json({"tier": "nightly", "groups": [report["group"]]})
    pinned["groups"][0]["misses"] = 1
    path = tmp_path / "nightly.json"
    path.write_text(json.dumps(pinned), encoding="utf-8")
    code = _main(tmp_path, monkeypatch, report, "--baseline", str(path))
    out = capsys.readouterr().out.splitlines()
    assert (code, [line for line in out if line.startswith("SCOREBOARD ")]) == (
        1,
        [
            "SCOREBOARD rich/python misses regressed 1→2:"
            " each new identity needs an owner-approved verdict"
        ],
    )


def test_main_exits_zero_on_a_matching_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RFC-0047 §4：与基线逐项相等即通过；基线只取本组（其余组由各自的作业比较）。
    report = _report(_quiet_row())
    other = sweep.build_group("hono", "ts", [_label_row({"completeness": "unknown"})])
    pinned = sb.pin_json({"tier": "nightly", "groups": [report["group"], other]})
    path = tmp_path / "nightly.json"
    path.write_text(json.dumps(pinned), encoding="utf-8")
    assert _main(tmp_path, monkeypatch, report, "--baseline", str(path)) == 0


def test_main_exits_non_zero_on_a_lie_without_a_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RFC-0047 §4：lies 在每一档都必须为 0，不依赖基线（这里没有未覆盖的点，只有 external）。
    row = _label_row({"completeness": "complete", "callers": _COVERING}, _EXTERNAL)
    assert _main(tmp_path, monkeypatch, _report(row, "hono", "ts")) == 1


def test_main_rejects_typescript_without_labels(tmp_path: Path) -> None:
    # RFC-0047 resolved question 5：TS 的判定器抽样另起 PR；本阶段 TS 只按标注评分。
    with pytest.raises(SystemExit) as raised:
        sweep.main(["--repo", str(tmp_path), "--lang", "ts", "--out", "s.json"])
    assert raised.value.code == 2


# --- RFC-0047 阶段 2：标注评分端到端（真实索引） -------------------------------

_APP = "export class App {\n  run(): number {\n    return 1\n  }\n\n  start(): number {\n    return this.run()\n  }\n}\n"
_MAIN = (
    'import { App } from "./app"\n'
    "\n"
    "export function main(app: App): number {\n"
    "  return app.run()\n"
    "}\n"
)


def _label_corpus(root: Path) -> Path:
    """一个已标注名字（``App.run``，调用点 app.ts:7 与 main.ts:4）的最小标注语料，带 manifest。"""
    calls = [["src/app.ts", 7], ["src/main.ts", 4]]
    label = {"file": "src/app.ts", "calls": calls, "refs": []}
    rows = [
        {"mode": mode, "file": "src/app.ts", "qual": "App.run", "name": name}
        for mode, name in (("bare", "run"), ("qualified", "App.run"))
    ]
    digests: dict[str, str] = {}
    for kind, data in (("labels", {"run": {**label, "other": []}}), ("targets", rows)):
        (root / kind).mkdir(parents=True)
        path = root / kind / "demo.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        digests[f"{kind}/demo.json"] = sha256_file(path)
    (root / "manifest.json").write_text(json.dumps(digests), encoding="utf-8")
    return root


@pytest.mark.slow_ok  # 真实全量索引
def test_label_mode_scores_every_labelled_target_with_the_bare_grep_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RFC-0047 §1、§3：两种模式各一条记录，TSA 列出的 start 覆盖标注点 app.ts:7；定义行 app.ts:2
    # 不算噪声。字节按 git grep -C1 手算：LF 时 284，CRLF 的 app.ts 6 个输出行各带 \r（#2181）：290。
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    for name, text, end in (("app.ts", _APP, "\r\n"), ("main.ts", _MAIN, "\n")):
        (repo / "src" / name).write_text(text, encoding="utf-8", newline=end)
    corpus = _label_corpus(tmp_path / "corpus")
    monkeypatch.setattr(gate_labels, "LABEL_CORPUS", corpus)
    monkeypatch.setattr(
        sweep, "tracked_files", lambda _repo: ["src/app.ts", "src/main.ts"]
    )
    args = argparse.Namespace(
        repo=str(repo), lang="ts", label="demo", labels="demo", seed=[1], count=1
    )
    args.exclusions = None
    report = asyncio.run(sweep._run(args))
    assert [
        (r["case"], r["mode"], (r["may_call_sites"], r["covered"]), r["grep"])
        for r in report["group"]["records"]
    ] == [
        (
            "src/app.ts::App.run",
            mode,
            (2, 1),
            {"hit_lines": 3, "true_lines": 2, "noise_lines": 0, "bytes": 290},
        )
        for mode in sweep.MODES
    ]


_TWO = "class C:\n    def solo_call(self):\n        return 1\n\n    def other_call(self):\n        return 2\n\n\ndef go(c: C):\n    return c.solo_call() + c.other_call()\n"


@pytest.mark.slow_ok  # 真实全量索引
def test_the_seeds_picks_are_united_and_each_target_is_scored_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RFC-0047 §3：多个种子一次跑完（一次索引）。种子 1、2 抽中 other_call，5 抽中 solo_call。
    (tmp_path / "m.py").write_text(_TWO, encoding="utf-8")
    monkeypatch.setattr(sweep, "tracked_files", lambda _repo: ["m.py"])
    args = argparse.Namespace(repo=str(tmp_path), lang="py", label="m", labels=None)
    args.seed, args.count, args.exclusions = [1, 5, 2], 1, None
    cases = [
        (r["case"], r["mode"])
        for r in asyncio.run(sweep._run(args))["group"]["records"]
    ]
    names = ("other_call", "solo_call")
    assert cases == [(f"m.py::C.{n}", m) for n in names for m in sweep.MODES]
