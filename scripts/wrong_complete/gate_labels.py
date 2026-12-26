"""夜间档的标注真值（RFC-0047 §3）：callers 门禁的版本化手写标注 → 判定器的 ``Site``。

标注与目标都来自 ``benchmarks/callers_gate/corpus_data/``（``labels/<repo>.json``、
``targets/<repo>.json``），与门禁共用一份、逐字节版本化。标注的含义
（``docs/dev/callers-gate.md:65,84-91``）：

* ``calls``：本定义的调用点，是可能调用点（必须覆盖）；
* ``refs``：本定义的非调用引用，只报告、不必覆盖，同门禁（``oracle_truth.py:286`` 对
  ``complete`` 只查 calls，``:306-316`` 把 refs 记为 info；RFC-0047 §3 的 2026-12-26 澄清）；
* ``other``：别的同名定义的调用，只覆盖它们的调用方即虚假调用方；
* ``external``：项目外的代码调用目标，任何 ``complete`` 都是谎报（由 ``sweep.judge`` 判）。

标注与目标按门禁的 ``label_for`` 配对（同名且同文件），一处定义；读之前按门禁 manifest 的
sha256 校验（``corpus.versioned_manifest``）。标注不带定义行号，所以目标的 ``line`` 记 0；
grep 噪声要扣除的自身定义行按 token 判定器的定义规则、在目标的外层类里找。

本模块**不导入** ``tree_sitter_analyzer``。kotlinpoet 的标注等 #1933 人工复核后才加入。
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from benchmarks.callers_gate.corpus import CorpusError, versioned_manifest
from benchmarks.callers_gate.layout import VERSIONED_CORPUS
from benchmarks.callers_gate.oracle_truth import bare, label_for
from scripts.wrong_complete.sites import OTHER, REFERENCED, TARGET, Site, Target
from scripts.wrong_complete.token_oracle import TokenCorpus, TokenOracle, family
from scripts.wrong_complete.token_text import enclosing_class

#: 版本化语料的根目录（测试换成临时目录）。
LABEL_CORPUS = VERSIONED_CORPUS
#: 夜间档按标注评分的仓库（RFC-0047 §3）。
LABEL_REPOS = ("hono", "zod")
#: 与 ``sweep.MODES`` 相同的提问模式。
MODES = ("bare", "qualified")


@dataclass(frozen=True)
class Labelled:
    """一个已标注的目标：定义、每种模式的提问名、它的标注。"""

    target: Target
    names: Mapping[str, str]
    label: Mapping[str, Any]

    @property
    def external(self) -> bool:
        """标注说项目外的代码调用目标（``label_external_complete``）。"""
        return "external" in self.label


def label_sites(label: Mapping[str, Any]) -> list[Site]:
    """标注 → ``Site``：``calls`` 必须覆盖；``refs`` 只报告；``other`` 不必覆盖。"""
    groups = (
        ("calls", "call", TARGET, "label_call"),
        ("refs", "reference", REFERENCED, "label_ref"),
        ("other", "call", OTHER, "label_other"),
    )
    return [
        Site(file, int(line), kind, verdict, reason, "")
        for key, kind, verdict, reason in groups
        for file, line in label.get(key) or ()
    ]


def label_targets(
    rows: Sequence[Mapping[str, Any]], labels: Mapping[str, Any]
) -> list[Labelled]:
    """门禁目标行里有标注的那些，按 ``(file, qual)`` 合并两种模式，保持首次出现的顺序。"""
    found: dict[tuple[str, str], tuple[dict[str, str], Mapping[str, Any]]] = {}
    for row in rows:
        label = label_for(dict(row), dict(labels))
        if label is not None:
            names, _ = found.setdefault((row["file"], row["qual"]), ({}, label))
            names[row["mode"]] = row["name"]
    return [
        Labelled(_target(file, qual), names, label)
        for (file, qual), (names, label) in found.items()
    ]


def _target(file: str, qual: str) -> Target:
    owner, _, _name = qual.rpartition(".")
    return Target(file, bare(qual), owner or None, 0)


def own_definition_lines(file: str, text: str, target: Target) -> list[tuple[str, int]]:
    """``file`` 里目标自身的定义行（token 判定器的定义规则；非 C 系文件为空）。

    只留最内层外层类正是目标所属类的同名定义（模块级目标：不在任何类里的那些）。同文件里
    别的类的同名定义算 grep 噪声，与判定器路径只扣 ``target.line`` 一致（``_oracle_jobs``）。
    """
    suffixes = family(file)
    if suffixes is None:
        return []
    corpus = TokenCorpus({file: text}, suffixes)
    lines = text.split("\n")
    starts = list(itertools.accumulate((len(line) + 1 for line in lines), initial=0))
    name = target.name.strip("\"'")

    def owner(number: int) -> str | None:
        # 用名字在该行的位置判外层类（类头与方法写在同一行时也对）。
        at = starts[number - 1] + max(lines[number - 1].find(name), 0)
        span = enclosing_class(corpus.spans[file], at)
        return None if span is None else span.name

    found = TokenOracle(corpus, target).def_lines
    return sorted(key for key in found if owner(key[1]) == target.owner)


def load(name: str) -> list[Labelled]:
    """读版本化语料里 ``name`` 的标注与目标，配成已标注目标。

    先用门禁的同一函数按 manifest 校验全部版本化文件的 sha256（``corpus.versioned_manifest``）；
    manifest 没列出的文件也不读：被改过或未登记的标注不评分（失败即关闭）。
    """
    manifest = versioned_manifest(LABEL_CORPUS)
    data = []
    for kind in ("labels", "targets"):
        rel = f"{kind}/{name}.json"
        if rel not in manifest:
            raise CorpusError(f"{rel} is not in the corpus manifest")
        data.append(json.loads((LABEL_CORPUS / rel).read_text(encoding="utf-8")))
    labels, rows = data
    return label_targets(rows, labels)
