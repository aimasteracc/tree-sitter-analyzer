"""``scripts/wrong_complete/scoreboard_merge.py`` 的测试（RFC-0047 阶段 2，夜间档）。

夜间工作流的每个矩阵作业写下自己的组（``sweep --group-out``），合并作业把它们合成
一张板：上传 ``trust-scoreboard-nightly.json``、把表格写进运行摘要、与
``scoreboard_baseline/nightly.json`` 比较，并写出供人工审阅后提交的 pin。
按 CLAUDE.md T-1 以所测的新模块命名。组用 ``_scoreboard_answers`` 的合成答复构建。
"""

from __future__ import annotations

import dataclasses
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.wrong_complete import scoreboard as sb
from scripts.wrong_complete import scoreboard_merge as merge
from tests.known_answer._scoreboard_answers import BOUND, JOIN, group, record

#: 列出 ``bound`` 的 incomplete 答复：漏掉一个点，但没有谎报。
_HONEST = record({"completeness": "incomplete", "callers": [BOUND]})
#: 同样漏掉一个点却答 complete：谎报（RFC-0047 测试 3）。
_LIE = record({"completeness": "complete", "callers": [BOUND]})


def _group(repo: str, language: str, scored: sb.Record = _HONEST) -> dict[str, Any]:
    return sb.group_json(
        dataclasses.replace(group(scored), repo=repo, language=language)
    )


def _groups_dir(tmp_path: Path, *groups: dict[str, Any]) -> Path:
    # 文件按传入顺序编号：板上的顺序来自组名排序，而不是目录列举的顺序。
    directory = tmp_path / "groups"
    directory.mkdir()
    for index, item in enumerate(groups):
        path = directory / f"group-{index}.json"
        path.write_text(json.dumps(item), encoding="utf-8")
    return directory


def _merge(tmp_path: Path, directory: Path, *extra: str) -> tuple[int, dict[str, Any]]:
    # --expect 必填；测试没指定时，要求的组就是目录里已有的组（缺组由专门的用例测）。
    out = tmp_path / "trust-scoreboard-nightly.json"
    if "--expect" not in extra:
        repos = [g["repo"] for g in merge.load_groups(directory)]
        extra = ("--expect", *repos, *extra)
    code = merge.main([str(directory), "--out", str(out), *extra])
    return code, json.loads(out.read_text(encoding="utf-8"))


def test_merge_puts_every_group_on_one_nightly_board(tmp_path: Path) -> None:
    # RFC-0047 §6：夜间档一张板、一个 artifact，组按名字排序，记下被测 TSA 的提交。
    groups = _groups_dir(tmp_path, _group("rich", "python"), _group("gson", "java"))
    _code, board = _merge(tmp_path, groups, "--tsa-commit", "abc123")
    assert (
        board["schema"],
        board["tier"],
        board["tsa_commit"],
        [g["repo"] for g in board["groups"]],
    ) == ("tsa-trust-scoreboard/1", "nightly", "abc123", ["gson", "rich"])


#: ``_HONEST`` 一组的表格，逐格手算：2 个可能调用点，列出的 bound 覆盖 1 个，漏掉 untyped
#: （第 11 行）；incomplete 且没有 next_step，所以 0 / 1 个诚实；grep 与字节都是 0。
_TABLE = (
    "| repo | language | status | truth source | answers"
    " | complete / incomplete / unknown | may-call sites"
    " | covered / flagged / **misses** | **lies** | **false callers** (proven)"
    " | honest / uncertain | grep hit lines (noise) | TSA bytes | grep bytes"
    " | relation |\n" + "| --- " * 15 + "|\n"
    "| rich | python | measured_oracle | unconfirmed | 1 | 0 / 1 / 0 | 2"
    " | 1 / 0 / 1 | 0 | 0 (0) | 0 / 1 | 0 (0) | 0 | 0 | TSA <= grep |\n"
)


def test_merge_prints_the_table_of_the_board(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # RFC-0047 §6：表格追加到运行摘要（工作流把标准输出写进 $GITHUB_STEP_SUMMARY），逐字钉住。
    _merge(tmp_path, _groups_dir(tmp_path, _group("rich", "python")))
    assert capsys.readouterr().out == (
        f"{_TABLE}\n{sb.READING_RULE}\n\nMissed and false identities:\n"
        f"- rich/python {JOIN.case_id}/bare missed rich/render.py:11\n"
    )


def test_merge_writes_a_pin_that_its_own_board_passes(tmp_path: Path) -> None:
    # RFC-0047 §4：首次钉住 nightly.json 用的就是这份 pin（人工审过之后提交）。
    pin = tmp_path / "nightly-pin.json"
    groups = _groups_dir(tmp_path, _group("rich", "python"))
    _code, board = _merge(tmp_path, groups, "--pin-out", str(pin))
    assert sb.compare_json(board, json.loads(pin.read_text(encoding="utf-8"))) == []


def test_merge_fails_when_a_pinned_group_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # RFC-0047 §4：基线里的组缺席（例如某个矩阵作业没写出组）即失败。
    rich, hono = _group("rich", "python"), _group("hono", "typescript")
    path = tmp_path / "nightly.json"
    pinned = sb.pin_json({"tier": "nightly", "groups": [rich, hono]})
    path.write_text(json.dumps(pinned), encoding="utf-8")
    code, _board = _merge(
        tmp_path, _groups_dir(tmp_path, rich), "--baseline", str(path)
    )
    out = capsys.readouterr().out.splitlines()
    assert (code, [line for line in out if line.startswith("SCOREBOARD ")]) == (
        1,
        ["SCOREBOARD hono/typescript: pinned group missing from the board"],
    )


def test_merge_fails_and_never_pins_when_an_expected_group_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 2026-12-27 #2181 Codex P2：钉住 nightly.json 之前没有基线可比，某个扫描作业没写出组时，
    # 合并照样出板、写 pin，悄悄漏掉那个仓库。要求的组由 --expect 给出，不依赖基线。
    pin = tmp_path / "nightly-pin.json"
    groups = _groups_dir(tmp_path, _group("rich", "python"))
    code, _board = _merge(
        tmp_path, groups, "--expect", "rich", "zod", "--pin-out", str(pin)
    )
    out = capsys.readouterr().out.splitlines()
    assert (code, [line for line in out if line.startswith("SCOREBOARD ")]) == (
        1,
        ["SCOREBOARD zod: expected group missing from the board (no group written)"],
    )


def test_merge_refuses_to_run_without_the_expected_groups(tmp_path: Path) -> None:
    # 2026-12-27 #2181 Codex P2（第二次）：--expect 可省略时，空目录照样以 0 退出并写出
    # groups 为空的 pin。要求的组必须给出，缺了参数就拒绝运行（argparse 退出码 2）。
    out = tmp_path / "trust-scoreboard-nightly.json"
    with pytest.raises(SystemExit) as raised:
        merge.main([str(_groups_dir(tmp_path)), "--out", str(out)])
    assert raised.value.code == 2


def test_merge_writes_no_pin_when_an_expected_group_is_missing(tmp_path: Path) -> None:
    # 2026-12-27 #2181 Codex P2：缺了组的板不能成为基线候选。
    pin = tmp_path / "nightly-pin.json"
    groups = _groups_dir(tmp_path, _group("rich", "python"))
    _merge(tmp_path, groups, "--expect", "rich", "zod", "--pin-out", str(pin))
    assert pin.exists() is False


_WORKFLOW = (
    Path(__file__).resolve().parents[2] / ".github/workflows/wrong-complete-oracle.yml"
)


def test_the_workflow_expects_exactly_the_swept_repositories() -> None:
    # 2026-12-27 #2181 Codex P2：--expect 与扫描矩阵的 label 是同一组仓库；矩阵加了仓库而
    # --expect 没跟上，那个仓库缺席时又不会被发现。
    text = _WORKFLOW.read_text(encoding="utf-8")
    labels = sorted(re.findall(r"^\s+- label: (\S+)$", text, re.MULTILINE))
    expect = re.search(r"--expect ([a-z ]+)", text)
    assert (labels, sorted(expect.group(1).split()) if expect else None) == (
        ["gson", "hono", "rich", "zod"],
        ["gson", "hono", "rich", "zod"],
    )


def test_merge_never_pins_a_board_with_a_lie(tmp_path: Path) -> None:
    # RFC-0047 §4：lies 永不进入基线；合并作业也因此失败。
    pin = tmp_path / "nightly-pin.json"
    groups = _groups_dir(tmp_path, _group("hono", "typescript", _LIE))
    code, _board = _merge(tmp_path, groups, "--pin-out", str(pin))
    assert (code, pin.exists()) == (1, False)


def _rule_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], item: dict[str, Any]
) -> tuple[int, list[str], bool]:
    """没有基线的合并：退出码、SCOREBOARD 消息、是否写出了 pin。"""
    pin = tmp_path / "nightly-pin.json"
    code, _board = _merge(tmp_path, _groups_dir(tmp_path, item), "--pin-out", str(pin))
    out = capsys.readouterr().out.splitlines()
    return code, [line for line in out if line.startswith("SCOREBOARD ")], pin.exists()


def test_merge_fails_and_never_pins_a_stale_answer_without_a_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 2026-12-26 夜间档评审：§4 的 freshness.stale == 0 不依赖基线，每一档都成立。
    stale = record(
        {
            "completeness": "incomplete",
            "callers": [BOUND],
            "source_evidence": {"freshness": "stale"},
        }
    )
    assert _rule_failure(tmp_path, capsys, _group("rich", "python", stale)) == (
        1,
        [
            "SCOREBOARD rich/python freshness.stale == 1: must be 0"
            " (the index was built from the scored checkout: harness defect)"
        ],
        False,
    )


def test_merge_fails_and_never_pins_sites_that_do_not_add_up(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 2026-12-26 夜间档评审：结构恒等式（测试 8）不依赖基线，不成立即评分器缺陷。
    broken = _group("rich", "python", dataclasses.replace(_HONEST, covered=2))
    assert _rule_failure(tmp_path, capsys, broken) == (
        1,
        [
            f"SCOREBOARD rich/python {JOIN.case_id}/bare: covered 2 + flagged 0"
            " + misses 1 != may_call_sites 2 (scorer defect)"
        ],
        False,
    )


def test_merge_fails_and_never_pins_a_measured_group_without_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 2026-12-26 夜间档评审：已测量的组没有记录时计数全是 0，那不是测量（§2：应为 null）。
    empty = sb.group_json(dataclasses.replace(group(), repo="rich", language="python"))
    assert _rule_failure(tmp_path, capsys, empty) == (
        1,
        ["SCOREBOARD rich/python: measured group has no records: nothing was measured"],
        False,
    )


@pytest.mark.slow_ok  # 新的解释器进程
def test_the_merge_imports_only_the_standard_library() -> None:
    # 合并作业用系统自带的 python3 运行，不安装项目依赖（RFC-0047 §6）：导入合并模块时新加载的
    # 顶层模块只能是标准库（sys.stdlib_module_names）与本仓库的 scripts 包。
    probe = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "import scripts.wrong_complete.scoreboard_merge\n"
        "new = {m.split('.')[0] for m in set(sys.modules) - before}\n"
        "print(sorted(new - set(sys.stdlib_module_names) - {'scripts'}))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "[]"
