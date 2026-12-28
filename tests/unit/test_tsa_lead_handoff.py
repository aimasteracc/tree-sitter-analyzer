"""派工入口门禁的判定与命令行（scripts/tsa_lead_handoff.py，#2165）。

用例只用本地构造的事件和事实：不访问网络、不调用模型、不写仓库、不接触凭据。
工作流文件的约定在 tests/unit/test_tsa_lead_handoff_workflow.py。
"""

from __future__ import annotations

import copy
import dataclasses
import json
import re
from pathlib import Path
from typing import Any

import pytest

from scripts.tsa_lead_handoff import (
    Decision,
    Existing,
    build_prompt,
    decide,
    existing_from_facts,
    main,
)

REPO = "aimasteracc/tree-sitter-analyzer"
DISPATCH = "<!-- tsa-lead:dispatch:v1 issue=2165 version=1 -->"
BRANCH = "feature/tsa-lead-2165-v1"
ACK_ID = "dispatch:2165:v1"
ACK = f"<!-- tsa-claude:ack:{ACK_ID} -->\r\n已收到派工。"
# 用 gh api users/<login> 查到的账号（2026-12-26）：维护者与发 ack 的 Actions 机器人。
MAINTAINER = {"id": 190050735, "login": "aimasteracc", "type": "User"}
ACTIONS_BOT = {"id": 41898282, "login": "github-actions[bot]", "type": "Bot"}

# 按 GitHub issue_comment（created）webhook 的字段构造；网页发的评论以 \r\n 换行。
BASE_EVENT: dict[str, Any] = {
    "action": "created",
    "issue": {
        "number": 2165,
        "state": "open",
        "title": "ci: let a maintainer hand off a single TSA task to Claude Code",
        "body": "## 目标\r\n\r\n维护者在 GitHub 指定一项任务。\r\n\r\n## 验收\r\n\r\n- [ ] 有正例。",
        "user": MAINTAINER.copy(),
        "author_association": "OWNER",
    },
    "comment": {
        "id": 8088650080,
        "body": DISPATCH + "\r\n请按 Issue 正文开发，只做这一项。",
        "user": MAINTAINER.copy(),
        "author_association": "OWNER",
        "performed_via_github_app": None,
    },
    "repository": {"id": 1028849208, "full_name": REPO, "default_branch": "main"},
    "sender": MAINTAINER.copy(),
}
ACCEPTED = Decision(
    accept=True,
    reason="accepted",
    issue=2165,
    version=1,
    ack_id=ACK_ID,
    branch=BRANCH,
    via_app="none",
)
NO_FACTS: dict[str, list[Any]] = {"refs": [], "pulls": [], "comments": []}


def _event(**sections: dict[str, Any] | str) -> dict[str, Any]:
    """在基准事件上改一处：dict 并入同名字段，字符串直接替换。"""
    event = copy.deepcopy(BASE_EVENT)
    for key, value in sections.items():
        if isinstance(value, dict):
            event[key].update(value)
        else:
            event[key] = value
    return event


def _rejected(reason: str) -> Decision:
    return Decision(accept=False, reason=reason, via_app="none")


def _duplicate(reason: str) -> Decision:
    return dataclasses.replace(ACCEPTED, accept=False, reason=reason)


def _decide(event: dict[str, Any]) -> Decision:
    return decide(event, repo=REPO, existing=Existing())


# ---- 判定：正例 -------------------------------------------------------------


def test_accepts_maintainer_dispatch_on_open_issue() -> None:
    assert _decide(_event()) == ACCEPTED


def test_withholds_acceptance_until_dedup_facts_are_checked() -> None:
    assert decide(_event(), repo=REPO) == _duplicate("dedup-unchecked")


# ---- 判定：每种拒绝 ---------------------------------------------------------


def test_rejects_edited_comment() -> None:
    assert _decide(_event(action="edited")) == _rejected("not-created")


def test_rejects_deleted_comment() -> None:
    assert _decide(_event(action="deleted")) == _rejected("not-created")


def test_rejects_event_from_another_repository() -> None:
    event = _event(repository={"full_name": "someone/fork-of-tsa"})
    assert _decide(event) == _rejected("repo-mismatch")


@pytest.mark.parametrize(
    ("section", "reason"),
    [
        ("repository", "repo-mismatch"),
        ("sender", "not-maintainer"),
        ("comment", "not-maintainer"),
        ("issue", "issue-not-maintainer"),
    ],
)
@pytest.mark.parametrize(
    "variant", ["missing", "wrong", "text", "float", "bool", "null"]
)
def test_requires_each_numeric_id_before_dedup(
    section: str, reason: str, variant: str
) -> None:
    event = _event()
    actor = event[section]
    if section in ("comment", "issue"):
        actor = actor["user"]
    original = actor.pop("id")
    if variant != "missing":
        actor["id"] = {
            "wrong": original + 1,
            "text": str(original),
            "float": float(original),
            "bool": True,
            "null": None,
        }[variant]
    assert decide(event, repo=REPO) == _rejected(reason)
    assert _decide(event) == _rejected(reason)


@pytest.mark.parametrize(
    ("section", "reason"),
    [
        ("sender", "not-maintainer"),
        ("comment", "not-maintainer"),
        ("issue", "issue-not-maintainer"),
    ],
)
def test_rejects_wrong_login_with_correct_id(section: str, reason: str) -> None:
    event = _event()
    user = event["sender"] if section == "sender" else event[section]["user"]
    user["login"] = "collaborator"
    assert decide(event, repo=REPO) == _rejected(reason)
    assert _decide(event) == _rejected(reason)


def test_rejects_bot_author() -> None:
    event = _event(comment={"user": {"login": "aimasteracc", "type": "Bot"}})
    assert _decide(event) == _rejected("bot")


def test_rejects_bot_sender() -> None:
    event = _event(sender={"login": "aimasteracc", "type": "Bot"})
    assert _decide(event) == _rejected("bot")


def test_rejects_external_contributor() -> None:
    event = _event(
        comment={
            "user": {"login": "contributor", "type": "User"},
            "author_association": "CONTRIBUTOR",
        },
        sender={"login": "contributor", "type": "User"},
    )
    assert _decide(event) == _rejected("not-maintainer")


def test_rejects_maintainer_sender_on_someone_elses_comment() -> None:
    event = _event(comment={"user": {"login": "collaborator", "type": "User"}})
    assert _decide(event) == _rejected("not-maintainer")


def test_rejects_non_owner_association() -> None:
    assert _decide(_event(comment={"author_association": "COLLABORATOR"})) == (
        _rejected("not-owner")
    )


def test_rejects_comment_on_pull_request_including_forks() -> None:
    pull = {"url": f"https://api.github.com/repos/{REPO}/pulls/2164"}
    assert _decide(_event(issue={"pull_request": pull})) == _rejected("pull-request")


def test_rejects_issue_opened_by_someone_else() -> None:
    event = _event(issue={"user": {"login": "contributor", "type": "User"}})
    assert _decide(event) == _rejected("issue-not-maintainer")


def test_rejects_closed_issue() -> None:
    assert _decide(_event(issue={"state": "closed"})) == _rejected("issue-closed")


def test_rejects_marker_not_on_first_line() -> None:
    event = _event(comment={"body": "请开始。\r\n" + DISPATCH})
    assert _decide(event) == _rejected("marker-not-first-line")


def test_rejects_ordinary_discussion() -> None:
    event = _event(comment={"body": "这个方案看起来可以。"})
    assert _decide(event) == _rejected("no-marker")


def test_rejects_marker_for_another_issue() -> None:
    body = "<!-- tsa-lead:dispatch:v1 issue=1993 version=1 -->"
    assert _decide(_event(comment={"body": body})) == _rejected("issue-mismatch")


@pytest.mark.parametrize(
    "head",
    [
        "<!-- tsa-lead:dispatch:v1 issue=2165 version=0 -->",
        "<!-- tsa-lead:dispatch:v1 issue=02165 version=1 -->",
        "<!-- tsa-lead:dispatch:v1 issue=2165 -->",
        "<!-- tsa-lead:dispatch:v2 issue=2165 version=1 -->",
        "<!-- tsa-lead:dispatch:v1 issue=2165 version=1 --> 现在开始",
        " <!-- tsa-lead:dispatch:v1 issue=2165 version=1 -->",
    ],
)
def test_rejects_malformed_marker(head: str) -> None:
    assert _decide(_event(comment={"body": head})) == _rejected("malformed-marker")


def test_rejects_lead_handoff_note() -> None:
    event = _event(comment={"body": "<!-- tsa-lead:1993:baseline-v1 -->\r\n交接。"})
    assert _decide(event) == _rejected("lead-note")


def test_rejects_claude_reply() -> None:
    body = f"<!-- tsa-claude:report:{ACK_ID} -->\r\n{DISPATCH}"
    assert _decide(_event(comment={"body": body})) == _rejected("claude-reply")


# ---- 判定：去重 -------------------------------------------------------------


def test_rejects_when_branch_exists() -> None:
    decision = decide(_event(), repo=REPO, existing=Existing(branch=True))
    assert decision == _duplicate("branch-exists")


def test_rejects_when_pull_request_exists() -> None:
    decision = decide(_event(), repo=REPO, existing=Existing(pull_request=True))
    assert decision == _duplicate("pull-request-exists")


def test_rejects_when_ack_exists() -> None:
    decision = decide(_event(), repo=REPO, existing=Existing(ack=True))
    assert decision == _duplicate("ack-exists")


@pytest.mark.parametrize(
    ("ref", "found"),
    [(f"refs/heads/{BRANCH}", True), (f"refs/heads/{BRANCH}0", False)],
)
def test_branch_fact_needs_the_exact_ref(ref: str, found: bool) -> None:
    facts = dict(NO_FACTS, refs=[{"ref": ref}])
    assert existing_from_facts(facts, branch=BRANCH, ack_id=ACK_ID) == Existing(
        branch=found
    )


def test_pull_request_fact_matches_head_ref_in_any_state() -> None:
    facts = dict(NO_FACTS, pulls=[{"state": "closed", "head": {"ref": BRANCH}}])
    assert existing_from_facts(facts, branch=BRANCH, ack_id=ACK_ID) == Existing(
        pull_request=True
    )


@pytest.mark.parametrize(
    ("body", "found"),
    [
        (f"<!-- tsa-claude:ack:{ACK_ID} -->\r\n已收到。", True),
        (f"已收到。\r\n<!-- tsa-claude:ack:{ACK_ID} -->", False),
        (f"<!-- tsa-claude:report:{ACK_ID} -->", False),
    ],
)
def test_ack_fact_reads_only_the_first_line(body: str, found: bool) -> None:
    facts = dict(NO_FACTS, comments=[{"body": body, "user": MAINTAINER}])
    assert existing_from_facts(facts, branch=BRANCH, ack_id=ACK_ID) == Existing(
        ack=found
    )


def _decide_after_ack_by(user: object) -> Decision:
    """没有分支和 PR，只有一条在办记录（作者为 user）时的判定。"""
    facts = dict(NO_FACTS, comments=[{"body": ACK, "user": user}])
    existing = existing_from_facts(facts, branch=BRANCH, ack_id=ACK_ID)
    return decide(_event(), repo=REPO, existing=existing)


def test_outside_users_ack_text_does_not_block_the_dispatch() -> None:
    # PR #2169 评审：外人照抄 ack 文字，不能挡住维护者的派工。
    outsider = {"id": 1234567, "login": "outsider", "type": "User"}
    assert _decide_after_ack_by(outsider) == ACCEPTED


def test_maintainers_ack_blocks_the_dispatch() -> None:
    assert _decide_after_ack_by(MAINTAINER) == _duplicate("ack-exists")


def test_actions_bots_ack_blocks_the_dispatch() -> None:
    assert _decide_after_ack_by(ACTIONS_BOT) == _duplicate("ack-exists")


def test_ack_with_spoofed_maintainer_login_does_not_block() -> None:
    spoof = {"id": 7654321, "login": "aimasteracc", "type": "User"}
    assert _decide_after_ack_by(spoof) == ACCEPTED


def test_ack_without_a_user_object_does_not_block() -> None:
    assert _decide_after_ack_by(None) == ACCEPTED


def test_malformed_facts_raise() -> None:
    with pytest.raises(ValueError, match="pulls"):
        existing_from_facts(
            dict(NO_FACTS, pulls={"message": "Not Found"}), branch=BRANCH, ack_id=ACK_ID
        )


# ---- 判定：记录 performed_via_github_app（只记录，不作条件）-----------------


def test_records_the_app_slug() -> None:
    event = _event(
        comment={"performed_via_github_app": {"slug": "chatgpt-codex-connector"}}
    )
    assert _decide(event).via_app == "chatgpt-codex-connector"


def test_records_an_absent_app_field() -> None:
    event = _event()
    del event["comment"]["performed_via_github_app"]
    assert _decide(event).via_app == "absent"


# ---- 提示词 -----------------------------------------------------------------


def test_prompt_quotes_issue_and_dispatch_with_unix_newlines() -> None:
    lines = build_prompt(BASE_EVENT, ACCEPTED, REPO).split("\n")
    body = lines.index("## Issue #2165 正文")
    dispatch = lines.index("## 派工评论（范围与验收的一部分）")
    assert lines[body + 1 : body + 8] == [
        "## 目标",
        "",
        "维护者在 GitHub 指定一项任务。",
        "",
        "## 验收",
        "",
        "- [ ] 有正例。",
    ]
    assert lines[dispatch + 1 : dispatch + 3] == [
        DISPATCH,
        "请按 Issue 正文开发，只做这一项。",
    ]


@pytest.mark.parametrize(
    "line",
    [
        f"2. 在已检出的 develop 上建分支：`git checkout -b {BRANCH}`，只在这个分支上提交。",
        # PR #2169 Codex 评审：AGENTS.md 要求改 Python 源码时推送前跑补丁覆盖率检查。
        "4. 提交前运行 `uv run ruff check`、`uv run ruff format --check`、相关测试和 `uv run python -m tree_sitter_analyzer --change-impact --format json`；`pytest_required` 为 true 时运行它给出的 verification_command。改了 Python 源码时，按 AGENTS.md 用 `--cov=tree_sitter_analyzer --cov-report=json` 跑相关测试，再运行 `uv run python scripts/check_patch_coverage.py --base origin/develop --coverage-json coverage.json`，不得新增未覆盖的可执行行。",
        f"5. 推送：`git push -u origin {BRANCH}`。",
        f'6. 开 PR：`gh pr create --base develop --head {BRANCH} --title "[TSA-Lead] <标题>" --body-file <文件>`。标题保留 `[TSA-Lead]`，正文写 `Refs #2165`。',
        f"9. 结束时（完成或停止）在 Issue #2165 发一条评论：`gh issue comment 2165 --body-file <文件>`。第一行必须恰好是 `<!-- tsa-claude:report:{ACK_ID} -->`，然后列出提交（sha 与标题）、验证证据（运行过的命令与结果）和遗留项。",
    ],
)
def test_prompt_pins_branch_pr_and_report(line: str) -> None:
    assert line in build_prompt(BASE_EVENT, ACCEPTED, REPO).split("\n")


# ---- 命令行 -----------------------------------------------------------------


def _run_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *extra: str,
    facts: dict[str, Any] | None = None,
) -> int:
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(BASE_EVENT), encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output.txt"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    argv = ["--event", str(event_path), "--repo", REPO, *extra]
    if facts is not None:
        (tmp_path / "facts.json").write_text(json.dumps(facts), encoding="utf-8")
        argv += ["--facts", str(tmp_path / "facts.json")]
    return main(argv)


def test_cli_writes_the_decision_to_github_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _run_cli(tmp_path, monkeypatch, facts=NO_FACTS) == 0
    assert (tmp_path / "output.txt").read_text(encoding="utf-8").splitlines() == [
        "accept=true",
        "reason=accepted",
        "issue=2165",
        "version=1",
        f"branch={BRANCH}",
        f"ack_id={ACK_ID}",
        "via_app=none",
    ]


def test_cli_without_facts_does_not_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_cli(tmp_path, monkeypatch)
    lines = (tmp_path / "output.txt").read_text(encoding="utf-8").splitlines()
    assert lines[:2] == ["accept=false", "reason=dedup-unchecked"]


def test_cli_passes_the_prompt_between_a_random_delimiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_cli(tmp_path, monkeypatch, "--prompt", facts=NO_FACTS)
    lines = (tmp_path / "output.txt").read_text(encoding="utf-8").split("\n")
    start = next(i for i, line in enumerate(lines) if line.startswith("prompt<<"))
    delimiter = lines[start].removeprefix("prompt<<")
    end = lines.index(delimiter, start + 1)
    assert re.fullmatch(r"TSA_PROMPT_[0-9a-f]{32}", delimiter) is not None
    assert "\n".join(lines[start + 1 : end]) == build_prompt(BASE_EVENT, ACCEPTED, REPO)


def test_cli_appends_the_decision_to_the_step_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_cli(tmp_path, monkeypatch, facts=NO_FACTS)
    assert (tmp_path / "summary.md").read_text(encoding="utf-8") == (
        "### TSA 负责人派工门禁\n\n"
        "| accept | reason | issue | version | branch | ack_id | via_app |\n"
        "|---|---|---|---|---|---|---|\n"
        f"| true | accepted | 2165 | 1 | {BRANCH} | {ACK_ID} | none |\n\n"
    )


def test_cli_fails_closed_on_malformed_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _run_cli(tmp_path, monkeypatch, facts=dict(NO_FACTS, refs={})) == 2
    assert (tmp_path / "output.txt").exists() is False


def test_cli_recheck_rejects_a_trusted_ack_that_appeared_inside_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # live 作业锁内复查（带 --prompt 的第二次判定）：拒绝且不输出提示词，模型不会被调用。
    facts = dict(NO_FACTS, comments=[{"body": ACK, "user": ACTIONS_BOT}])
    code = _run_cli(tmp_path, monkeypatch, "--prompt", facts=facts)
    lines = (tmp_path / "output.txt").read_text(encoding="utf-8").splitlines()
    assert (code, lines) == (
        0,
        [
            "accept=false",
            "reason=ack-exists",
            "issue=2165",
            "version=1",
            f"branch={BRANCH}",
            f"ack_id={ACK_ID}",
            "via_app=none",
        ],
    )
