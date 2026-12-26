"""``scripts/wrong_complete/gate_labels.py`` 的测试（RFC-0047 阶段 2，夜间档的标注真值）。

门禁的版本化标注（``benchmarks/callers_gate/corpus_data/labels/``）转换成判定器的
``Site``，并按门禁的 ``label_for`` 配上 ``targets/`` 里两种模式的提问。按 CLAUDE.md T-1
以所测的新模块命名。用标注评分答复的测试在 ``test_sweep.py``（``judge``）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.callers_gate.corpus import CorpusError, sha256_file
from scripts.wrong_complete import gate_labels
from scripts.wrong_complete.sites import OTHER, REFERENCED, TARGET, Site, Target
from tests.known_answer._scoreboard_answers import BOUND, RENDER, record, row

_TARGET = Target("src/app.ts", "run", "App", 0)
_LABEL = {
    "file": "src/app.ts",
    "calls": [["src/app.ts", 10]],
    "refs": [["src/main.ts", 4]],
    "other": [["src/other.ts", 20]],
    "patterns": ["this.m() in own class"],
}


def test_label_sites_make_calls_may_call_and_refs_information_only() -> None:
    # 2026-12-26 夜间档评审：同门禁（oracle_truth.py:286,306-316），只有 calls 必须覆盖；
    # refs 只报告；other 是别的同名定义的调用（callers-gate.md:65）。
    assert gate_labels.label_sites(_LABEL) == [
        Site("src/app.ts", 10, "call", TARGET, "label_call", ""),
        Site("src/main.ts", 4, "reference", REFERENCED, "label_ref", ""),
        Site("src/other.ts", 20, "call", OTHER, "label_other", ""),
    ]


def test_a_complete_answer_omitting_a_labelled_ref_is_not_a_lie() -> None:
    # 2026-12-26 夜间档评审：门禁对 complete 只查 calls（oracle_truth.py:286），漏掉 refs 的
    # complete 既不是谎报也不是漏报。用 py-1798 的文件：第 15 行标成 refs。
    label = {"calls": [[RENDER, 7], [RENDER, 11]], "refs": [[RENDER, 15]]}
    answer = {"completeness": "complete", "callers": [BOUND, row("untyped", 10, 11)]}
    scored = record(answer, gate_labels.label_sites(label))
    assert (scored.lie, scored.misses) == (False, 0)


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


def test_own_definition_lines_skip_a_same_named_method_of_another_class() -> None:
    # 2026-12-26 夜间档评审：同文件里别的类的同名定义是噪声，不是目标自身的定义行（判定器
    # 路径也只扣 target.line，sweep.py:271）；hono 的 src/jsx/base.ts 就有两个 toStringToBuffer。
    text = (
        "export class Other {\n  run(): number {\n    return 0\n  }\n}\n"
        "export class App {\n  run(): number {\n    return 1\n  }\n}\n"
    )
    assert gate_labels.own_definition_lines("src/app.ts", text, _TARGET) == [
        ("src/app.ts", 7)
    ]


def test_own_definition_lines_of_a_function_skip_same_named_methods() -> None:
    # 2026-12-26 夜间档评审：模块级目标（无外层类）只扣不在任何类里的定义行。
    text = "export function run() {\n  return 1\n}\nclass App {\n  run() {}\n}\n"
    target = Target("src/app.ts", "run", None, 0)
    assert gate_labels.own_definition_lines("src/app.ts", text, target) == [
        ("src/app.ts", 1)
    ]


def test_a_file_outside_the_token_languages_has_no_own_definition_lines() -> None:
    # token 判定器只认 C 系文件；别的文件不扣定义行，grep 噪声按全部非真实命中计。
    text = "class App:\n    def run(self):\n        return 1\n"
    assert gate_labels.own_definition_lines("src/app.py", text, _TARGET) == []


def _corpus(root: Path, manifest: dict[str, str]) -> None:
    """``root`` 下一份 demo 标注语料；``manifest`` 的值为空串时写入真实的 sha256。"""
    for kind, data in (("labels", {}), ("targets", [])):
        (root / kind).mkdir()
        (root / kind / "demo.json").write_text(json.dumps(data), encoding="utf-8")
    digests = {
        rel: digest or sha256_file(root / rel) for rel, digest in manifest.items()
    }
    (root / "manifest.json").write_text(json.dumps(digests), encoding="utf-8")


def test_load_refuses_a_label_file_that_differs_from_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 2026-12-26 夜间档评审：标注按门禁的 manifest 校验 sha256 后才读（corpus.versioned_manifest）。
    _corpus(tmp_path, {"labels/demo.json": "0" * 64, "targets/demo.json": ""})
    monkeypatch.setattr(gate_labels, "LABEL_CORPUS", tmp_path)
    with pytest.raises(CorpusError) as raised:
        gate_labels.load("demo")
    assert str(raised.value) == (
        f"versioned corpus file changed: {tmp_path / 'labels' / 'demo.json'}"
    )


def test_load_refuses_a_label_file_missing_from_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 2026-12-26 夜间档评审：manifest 没有列出的文件未经校验，同样不读（失败即关闭）。
    _corpus(tmp_path, {"targets/demo.json": ""})
    monkeypatch.setattr(gate_labels, "LABEL_CORPUS", tmp_path)
    with pytest.raises(CorpusError) as raised:
        gate_labels.load("demo")
    assert str(raised.value) == "labels/demo.json is not in the corpus manifest"


def test_the_versioned_labels_ask_86_answers_over_hono_and_zod() -> None:
    # RFC-0047 §3：hono 21 个标注名（其中一个对应两个限定名，共 22 个目标）、zod 21 个，
    # 两种模式各问一次：44 + 42 个答复（2026-12-26 数 corpus_data/ 得出）。
    counts = [
        len(gate_labels.load(name)) * len(gate_labels.MODES) for name in ("hono", "zod")
    ]
    assert counts == [44, 42]
