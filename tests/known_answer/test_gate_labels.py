"""``scripts/wrong_complete/gate_labels.py`` 的测试（RFC-0047 阶段 2，夜间档的标注真值）。

门禁的版本化标注（``benchmarks/callers_gate/corpus_data/labels/``）转换成判定器的
``Site``，并按门禁的 ``label_for`` 配上 ``targets/`` 里两种模式的提问。按 CLAUDE.md T-1
以所测的新模块命名。用标注评分答复的测试在 ``test_sweep.py``（``judge``）。
"""

from __future__ import annotations

from scripts.wrong_complete import gate_labels
from scripts.wrong_complete.sites import OTHER, TARGET, Site, Target

_TARGET = Target("src/app.ts", "run", "App", 0)
_LABEL = {
    "file": "src/app.ts",
    "calls": [["src/app.ts", 10]],
    "refs": [["src/main.ts", 4]],
    "other": [["src/other.ts", 20]],
    "patterns": ["this.m() in own class"],
}


def test_label_sites_make_calls_and_refs_may_call_and_other_not() -> None:
    # RFC-0047 §3：calls ∪ refs 是可能调用点；other 是别的同名定义的调用（callers-gate.md:65）。
    assert gate_labels.label_sites(_LABEL) == [
        Site("src/app.ts", 10, "call", TARGET, "label_call", ""),
        Site("src/main.ts", 4, "reference", TARGET, "label_ref", ""),
        Site("src/other.ts", 20, "call", OTHER, "label_other", ""),
    ]


def test_label_targets_pair_both_modes_of_each_labelled_definition() -> None:
    # RFC-0047 §3：逐个已标注的名字、两种模式提问；标注与目标同文件才算（门禁的 label_for）。
    rows = [
        {
            "mode": "qualified",
            "file": "src/app.ts",
            "qual": "App.run",
            "name": "App.run",
        },
        {"mode": "bare", "file": "src/app.ts", "qual": "App.run", "name": "run"},
        {"mode": "bare", "file": "adapters/app.ts", "qual": "App.run", "name": "run"},
        {"mode": "bare", "file": "src/zap.ts", "qual": "zap", "name": "zap"},
    ]
    labels = {"_note": "hand labels", "run": _LABEL}
    assert gate_labels.label_targets(rows, labels) == [
        gate_labels.Labelled(_TARGET, {"qualified": "App.run", "bare": "run"}, _LABEL)
    ]


def test_own_definition_lines_find_the_method_header_in_the_label_file() -> None:
    # RFC-0047 §1：grep 噪声行不含目标自身的定义行；标注不带行号，按 token 判定器的定义规则找。
    text = "export class App {\n  run(): number {\n    return 1\n  }\n}\n"
    assert gate_labels.own_definition_lines("src/app.ts", text, _TARGET) == [
        ("src/app.ts", 2)
    ]


def test_a_file_outside_the_token_languages_has_no_own_definition_lines() -> None:
    # token 判定器只认 C 系文件；别的文件不扣定义行，grep 噪声按全部非真实命中计。
    text = "class App:\n    def run(self):\n        return 1\n"
    assert gate_labels.own_definition_lines("src/app.py", text, _TARGET) == []


def test_the_versioned_labels_ask_86_answers_over_hono_and_zod() -> None:
    # RFC-0047 §3：hono 21 个标注名（其中一个对应两个限定名，共 22 个目标）、zod 21 个，
    # 两种模式各问一次：44 + 42 个答复（2026-12-26 数 corpus_data/ 得出）。
    counts = [
        len(gate_labels.load(name)) * len(gate_labels.MODES) for name in ("hono", "zod")
    ]
    assert counts == [44, 42]
