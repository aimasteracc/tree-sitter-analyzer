"""派工入口工作流的约定（.github/workflows/tsa-lead-handoff.yml，#2165）。

只读取工作流文件做静态检查：不访问网络、不调用模型、不写仓库、不接触凭据。
门禁脚本本身的用例在 tests/unit/test_tsa_lead_handoff.py。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "tsa-lead-handoff.yml"
ACTION_SHA = "bbf0250c9672175517039bce8e01e0ec1dfc7b23"
# 去重时要按作者 id 与类型判断在办记录，所以取评论时必须连作者一起取。
COMMENT_FIELDS = (
    "'.[] | {body, user: {id: .user.id, login: .user.login, type: .user.type}}'"
)


def _workflow() -> dict[Any, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _steps() -> list[dict[str, Any]]:
    return [step for job in _workflow()["jobs"].values() for step in job["steps"]]


def _claude_step() -> dict[str, Any]:
    (step,) = [s for s in _steps() if s.get("uses", "").startswith("anthropics/")]
    return step


def test_workflow_triggers_only_on_created_comments() -> None:
    workflow = _workflow()
    # PyYAML 把裸的 on 读成 True。
    assert workflow.get("on", workflow.get(True)) == {
        "issue_comment": {"types": ["created"]}
    }


def test_workflow_grants_no_default_permissions() -> None:
    assert _workflow()["permissions"] == {}


def test_workflow_stays_off_unless_the_mode_variable_opts_in() -> None:
    jobs = _workflow()["jobs"]
    assert {name: job["if"] for name, job in jobs.items()} == {
        "gate": "(vars.TSA_LEAD_HANDOFF_MODE == 'dry-run' || vars.TSA_LEAD_HANDOFF_MODE == 'live') && startsWith(github.event.comment.body, '<!-- tsa-lead:dispatch:')",
        "live": "vars.TSA_LEAD_HANDOFF_MODE == 'live' && needs.gate.outputs.accept == 'true'",
    }


def test_gate_job_is_read_only_and_secret_free() -> None:
    gate = _workflow()["jobs"]["gate"]
    assert gate["permissions"] == {
        "contents": "read",
        "issues": "read",
        "pull-requests": "read",
    }
    assert "secrets." not in yaml.safe_dump(gate)


def test_live_job_runs_one_dispatch_at_a_time() -> None:
    live = _workflow()["jobs"]["live"]
    assert live["concurrency"] == {
        "group": "tsa-lead-handoff",
        "cancel-in-progress": False,
    }


def test_every_job_has_a_timeout() -> None:
    jobs = _workflow()["jobs"]
    assert {name: job["timeout-minutes"] for name, job in jobs.items()} == {
        "gate": 5,
        "live": 60,
    }


def test_workflow_never_references_the_separately_billed_key() -> None:
    assert "ANTHROPIC_API_KEY" not in WORKFLOW.read_text(encoding="utf-8")


def test_workflow_pins_every_action_by_commit_sha() -> None:
    uses = [step["uses"] for step in _steps() if "uses" in step]
    assert [
        u for u in uses if not re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u)
    ] == []


def test_live_job_uses_the_reviewed_claude_action_commit() -> None:
    assert _claude_step()["uses"] == f"anthropics/claude-code-action@{ACTION_SHA}"


def test_live_job_authenticates_with_the_subscription_token_only() -> None:
    inputs = _claude_step()["with"]
    assert sorted(inputs) == [
        "base_branch",
        "claude_args",
        "claude_code_oauth_token",
        "github_token",
        "prompt",
    ]
    assert inputs["claude_code_oauth_token"] == "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}"


def test_live_job_caps_turns_and_denies_unlisted_tools() -> None:
    args = _claude_step()["with"]["claude_args"].split()
    flags = {args[i]: args[i + 1] for i in (0, 2)}
    assert flags == {"--max-turns": "60", "--permission-mode": "default"}


def test_live_job_pushes_only_the_dispatch_branch() -> None:
    args = _claude_step()["with"]["claude_args"]
    assert re.findall(r"Bash\(git push[^)]*\)", args) == [
        "Bash(git push -u origin ${{ needs.gate.outputs.branch }})"
    ]


def test_live_job_allows_only_the_required_patch_coverage_script() -> None:
    # PR #2169 Codex 评审：AGENTS.md 要求推送前跑补丁覆盖率检查；直接运行的脚本只放这一个。
    args = _claude_step()["with"]["claude_args"]
    assert re.findall(r"Bash\(uv run python [^)]*\)", args) == [
        "Bash(uv run python -m tree_sitter_analyzer:*)",
        "Bash(uv run python scripts/check_patch_coverage.py --base origin/develop:*)",
    ]


def test_run_steps_never_interpolate_expressions() -> None:
    assert [s["name"] for s in _steps() if "${{" in s.get("run", "")] == []


def test_live_job_reports_a_failure_once_without_retry() -> None:
    last = _workflow()["jobs"]["live"]["steps"][-1]
    assert (last["if"], "<!-- tsa-claude:report:%s -->" in last["run"]) == (
        "failure()",
        True,
    )


def test_claude_runs_only_after_the_in_lock_recheck_accepts() -> None:
    # 锁内复查（--prompt 那一次判定）拒绝时，不调用模型。
    assert _claude_step()["if"] == "steps.recheck.outputs.accept == 'true'"


def test_both_fact_fetches_keep_each_comments_author() -> None:
    fetches = [
        s["name"] for s in _steps() if "/comments?per_page=100" in s.get("run", "")
    ]
    keeping = [s["name"] for s in _steps() if COMMENT_FIELDS in s.get("run", "")]
    assert (fetches, keeping) == (
        ["Fetch dedup facts (read-only)", "Re-fetch dedup facts inside the lock"],
        ["Fetch dedup facts (read-only)", "Re-fetch dedup facts inside the lock"],
    )
