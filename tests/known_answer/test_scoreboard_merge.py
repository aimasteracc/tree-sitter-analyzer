"""``scripts/wrong_complete/scoreboard_merge.py`` 的测试（RFC-0047 阶段 2，夜间档）。

夜间工作流的每个矩阵作业写下自己的组（``sweep --group-out``），合并作业把它们合成
一张板：上传 ``trust-scoreboard-nightly.json``、把表格写进运行摘要、与
``scoreboard_baseline/nightly.json`` 比较，并写出供人工审阅后提交的 pin。
按 CLAUDE.md T-1 以所测的新模块命名。组用 ``_scoreboard_answers`` 的合成答复构建。
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.wrong_complete import scoreboard as sb
from scripts.wrong_complete import scoreboard_merge as merge
from tests.known_answer._scoreboard_answers import BOUND, group, record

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
    out = tmp_path / "trust-scoreboard-nightly.json"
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


def test_merge_prints_the_table_of_the_board(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # RFC-0047 §6：表格追加到运行摘要（工作流把标准输出写进 $GITHUB_STEP_SUMMARY）。
    _code, board = _merge(tmp_path, _groups_dir(tmp_path, _group("rich", "python")))
    assert capsys.readouterr().out.startswith(sb.render_json(board))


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


def test_merge_never_pins_a_board_with_a_lie(tmp_path: Path) -> None:
    # RFC-0047 §4：lies 永不进入基线；合并作业也因此失败。
    pin = tmp_path / "nightly-pin.json"
    groups = _groups_dir(tmp_path, _group("hono", "typescript", _LIE))
    code, _board = _merge(tmp_path, groups, "--pin-out", str(pin))
    assert (code, pin.exists()) == (1, False)


@pytest.mark.slow_ok  # 新的解释器进程
def test_the_merge_does_not_import_tree_sitter_analyzer() -> None:
    # 合并作业用系统自带的 python3 运行，不安装项目依赖（RFC-0047 验收标准 1 的同一要求）。
    probe = (
        "import sys\n"
        "import scripts.wrong_complete.scoreboard_merge\n"
        "print(sorted(m for m in sys.modules"
        " if m.split('.')[0] == 'tree_sitter_analyzer'))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "[]"
