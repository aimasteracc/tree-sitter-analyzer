"""PR 档信任记分板（RFC-0047 阶段 1）：由已知答案语料的观测构建记录，并可重钉基线。

每个用例的两种模式（裸名 / 限定名）各一条记录，答复取自已知答案断言共用的观测
（``conftest.py`` 的 ``observed``，不另建索引）。真值是独立判定器的调用点，它与手写
标记逐点一致（``test_callers_known_answer.py`` 的自检）。

``tsa_bytes`` 在这里量：``scripts/wrong_complete/scoreboard.py`` 不导入
``tree_sitter_analyzer``，所以服务器的成功信封步骤在测试一侧运行。

打印表格；``--write`` 重钉 ``scripts/wrong_complete/scoreboard_baseline/pr.json``::

    uv run python -m tests.known_answer._scoreboard_pr [--write]
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from scripts.wrong_complete import scoreboard as sb
from scripts.wrong_complete.grep_cost import grep_cost
from scripts.wrong_complete.tsa_driver import query_callers
from tests.known_answer._cases import MODES, Case
from tests.known_answer._cases_java_ts import JAVA_TS_CASES
from tests.known_answer._cases_python import PYTHON_CASES
from tests.known_answer._runner import Observation, observe

CASES: tuple[Case, ...] = (*PYTHON_CASES, *JAVA_TS_CASES)
LANGUAGES = ("python", "java", "typescript-javascript")
BASELINE_PATH = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "wrong_complete"
    / "scoreboard_baseline"
    / "pr.json"
)
_REPO = "known_answer"
_TIER = "pr"
#: 真值是判定器的调用点；手写标记的作者（人或智能体）没有记录，所以来源写 unconfirmed。
_TRUTH = ("oracle", "unconfirmed")
#: 预算受限的答复最多再问几次（RFC-0047 §4，同 ``benchmarks/callers_gate/runner.py:20-21``）。
MAX_BUDGET_RETRIES = 2

#: 再问一种模式的提问函数（模式 → 答复）。
Ask = Callable[[str], Mapping[str, Any]]


def language(case: Case) -> str:
    """用例所属的组（按目标定义文件的后缀）。"""
    suffix = Path(case.target.file).suffix
    return {".py": "python", ".java": "java"}.get(suffix, "typescript-javascript")


def nav_arguments(case: Case, mode: str) -> dict[str, Any]:
    """MCP 客户端为这次提问发出的 ``nav`` 参数（同 ``tsa_driver.query_callers``）。"""
    return {
        "action": "callers",
        "function_name": case.query_name(mode),
        "include_bodies": False,
        "limit": 5000,
        "file_path": case.target.file,
    }


def wire_bytes(answer: Mapping[str, Any], arguments: Mapping[str, Any]) -> int:
    """MCP 线上文本的 UTF-8 字节数：成功信封之后的 ``json.dumps(indent=2)``。

    ``tsa_driver.query_callers`` 返回 facade 的原始答复（信封之前）；服务器在
    ``mcp/server_utils/tool_registration.py:78-97`` 补上信封，再按 ``:234-237``
    序列化。信封函数会原地修改答复，所以先深拷贝，观测本身不变。
    """
    from tree_sitter_analyzer.mcp.server_utils.error_recovery import (
        ensure_canonical_success_envelope,
    )
    from tree_sitter_analyzer.mcp.utils.response_size_budget import (
        mcp_response_bytes,
    )

    sent = ensure_canonical_success_envelope(
        "nav", copy.deepcopy(dict(answer)), arguments=dict(arguments)
    )
    return mcp_response_bytes(sent)


def _ask_index(obs: Observation) -> Ask:
    """在观测已建好的索引上，用同样的参数再问一次（``tsa_driver.query_callers``）。"""

    def ask(mode: str) -> Mapping[str, Any]:
        if obs.root is None:
            raise ValueError(f"{obs.case.case_id}: no index root to ask again")
        query = query_callers(obs.root, obs.case.query_name(mode), obs.case.target.file)
        return asyncio.run(query)

    return ask


def _settled(answer: Mapping[str, Any], mode: str, ask: Ask) -> Mapping[str, Any]:
    """预算受限就再问，最多 ``MAX_BUDGET_RETRIES`` 次；仍受限就用最后一次的答复。"""
    for _attempt in range(MAX_BUDGET_RETRIES):
        if not sb.is_budget_limited(answer):
            break
        answer = ask(mode)
    return answer


def case_records(obs: Observation, ask: Ask | None = None) -> tuple[sb.Record, ...]:
    """一个用例两种模式的记录；grep 总是搜裸名（智能体输入的就是它）。

    ``ask`` 默认在观测的索引上再问；测试传入假的提问函数。
    """
    case = obs.case
    target = case.target
    may_call = [site.key() for site in obs.sites if site.must_cover]
    grep = grep_cost(
        case.files, case.target_name, may_call, [(target.file, target.line)]
    )
    again = _ask_index(obs) if ask is None else ask
    answers = {mode: _settled(obs.answers[mode], mode, again) for mode in MODES}
    return tuple(
        sb.score_answer(
            answers[mode],
            obs.sites,
            case.files,
            case=case.case_id,
            target=target,
            mode=mode,
            grep=grep,
            tsa_bytes=wire_bytes(answers[mode], nav_arguments(case, mode)),
        )
        for mode in MODES
    )


def board(observations: Iterable[Observation]) -> sb.Board:
    """PR 档的板：每种语言一组（只含给出的观测），组按 ``LANGUAGES`` 排序。"""
    by_language: dict[str, list[sb.Record]] = {}
    for obs in observations:
        by_language.setdefault(language(obs.case), []).extend(case_records(obs))
    groups = tuple(
        sb.Group(
            repo=_REPO,
            language=name,
            status=sb.MEASURED_ORACLE,
            truth_kind=_TRUTH[0],
            truth_source=_TRUTH[1],
            records=tuple(by_language[name]),
        )
        for name in LANGUAGES
        if name in by_language
    )
    return sb.Board(tier=_TIER, groups=groups)


def main(argv: list[str] | None = None) -> int:
    """观测全部用例（每个用例一个临时目录），打印表格；``--write`` 时重钉基线。

    评分在临时目录关闭之前进行：预算受限的答复要在原索引上再问。
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="re-pin pr.json")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        observations = [
            observe(case, Path(tmp) / case.case_id.replace("-", "_")) for case in CASES
        ]
        full = board(observations)
    print(sb.render_markdown(full))
    if args.write:
        BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(sb.pin(full), indent=2, ensure_ascii=False) + "\n"
        BASELINE_PATH.write_text(text, encoding="utf-8", newline="\n")
        print(f"pinned {BASELINE_PATH}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
