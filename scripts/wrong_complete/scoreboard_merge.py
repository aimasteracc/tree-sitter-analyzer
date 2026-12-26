"""夜间档的合并作业：把各矩阵作业写下的组合成一张记分板（RFC-0047 §3、§6）。

每个 ``sweep --group-out`` 写一个 ``group-<label>.json``；这里把它们按组名排序合成
``trust-scoreboard-nightly.json``，把表格打到标准输出（工作流把它追加进运行摘要），
与 ``scoreboard_baseline/nightly.json`` 比较（基线里的组缺席也算失败），并可写出
供人工审阅后提交的 pin。只用标准库与评分模块：系统自带的 ``python3`` 即可运行。

用法::

    python3 -m scripts.wrong_complete.scoreboard_merge groups/ \\
        --out trust-scoreboard-nightly.json --tsa-commit "$GITHUB_SHA" \\
        [--baseline scripts/wrong_complete/scoreboard_baseline/nightly.json] \\
        [--pin-out nightly-pin.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from scripts.wrong_complete import scoreboard as sb

TIER = "nightly"


def load_groups(directory: Path) -> list[dict[str, Any]]:
    """``group-*.json``，按 ``repo/language`` 排序（同一张板每次顺序相同）。"""
    groups = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in directory.glob("group-*.json")
    ]
    return sorted(groups, key=lambda g: (g["repo"], g["language"]))


def board_of(groups: list[dict[str, Any]], tsa_commit: str | None) -> dict[str, Any]:
    """夜间档的板（§2 的顶层形状）。"""
    return {
        "schema": sb.SCHEMA,
        "tier": TIER,
        "tsa_commit": tsa_commit,
        "groups": groups,
    }


def lie_messages(board: dict[str, Any]) -> list[str]:
    """§4：lies 与 bound_lies 在每一档都必须为 0，不依赖基线。"""
    messages = []
    for group in board["groups"]:
        lies = (group.get("lies") or 0) + (group.get("bound_lies") or 0)
        if lies:
            label = f"{group['repo']}/{group['language']}"
            messages.append(f"{label}: {lies} lies, must be 0")
    return messages


def main(argv: list[str] | None = None) -> int:
    """命令行入口；有谎报、基线违例或无法写 pin 时返回 1。"""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("groups", help="含 group-*.json 的目录")
    parser.add_argument("--out", required=True)
    parser.add_argument("--tsa-commit", default=None)
    parser.add_argument("--baseline", default=None)
    parser.add_argument("--pin-out", default=None)
    args = parser.parse_args(argv)
    board = board_of(load_groups(Path(args.groups)), args.tsa_commit)
    Path(args.out).write_text(
        json.dumps(board, indent=1, ensure_ascii=False), encoding="utf-8"
    )
    print(sb.render_json(board))
    lies = lie_messages(board)
    # 有基线时谎报由比较报出（基线里的组要求为 0，不在基线里的组本身就是违例）。
    messages = lies
    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        messages = sb.compare_json(board, baseline)
    if args.pin_out and not lies:
        # 基线违例时也写 pin：变少的计数正要靠它重钉；但谎报永不进入基线（§4）。
        Path(args.pin_out).write_text(
            json.dumps(sb.pin_json(board), indent=1, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    for message in messages:
        print(f"SCOREBOARD {message}")
    return 1 if messages else 0


if __name__ == "__main__":
    sys.exit(main())
