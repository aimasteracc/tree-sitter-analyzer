from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import ci_route
from scripts.ci_route import (
    files_since_verified,
    load_routing_config,
    route_changed_files,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG = load_routing_config(PROJECT_ROOT / "config" / "ci-routing.yml")
DEVELOP_PUSH = "github.event_name == 'push' && github.ref == 'refs/heads/develop'"
WAIT_JOB = "develop-batch-wait"
TRACKED = "README.md\n.github/workflows/ci.yml\ntree_sitter_analyzer/__main__.py\n"
ALL_TRACKED = [
    ".github/workflows/ci.yml",
    "README.md",
    "tree_sitter_analyzer/__main__.py",
]


class _Git:
    """按参数返回预设结果的 git，并记录调用顺序。"""

    def __init__(self, results: dict[tuple[str, ...], tuple[int, str]]) -> None:
        self.results = results
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> tuple[int, str]:
        self.calls.append(args)
        return self.results[args]


def _workflow() -> dict:
    return yaml.safe_load(
        (PROJECT_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )


def _route_job() -> dict:
    return _workflow()["jobs"]["route"]


def _bash() -> str:
    """能运行脚本的 bash；Windows 上 PATH 中的 bash 是 WSL 启动器，改用 Git for Windows。"""
    candidates = ["bash"]
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            "C:/Program Files/Git/bin/bash.exe",
            f"{local}/Programs/Git/bin/bash.exe",
        ]
    for candidate in candidates:
        try:
            probe = subprocess.run(
                [candidate, "-c", "exit 0"], capture_output=True, timeout=60
            )
        except OSError:
            continue
        if probe.returncode == 0:
            return candidate
    return ""


# 替身只记录调用：gh api 返回 FAKE_NEWER 或失败，gh run cancel 按 FAKE_CANCEL_FAIL 成败。
WAIT_STEP_FAKES = """\
gh() {
  if [[ "$1" == api ]]; then
    echo "gh api $2 $4" >> "$CALLS_LOG"
    [[ -z "${FAKE_API_FAIL:-}" ]] || return 1
    echo "$FAKE_NEWER"
    return 0
  fi
  echo "gh $*" >> "$CALLS_LOG"
  [[ -z "${FAKE_CANCEL_FAIL:-}" ]]
}
sleep() { echo "sleep $*" >> "$CALLS_LOG"; }
"""
RUNS_QUERY = (
    "gh api repos/owner/repo/actions/workflows/ci.yml/runs?branch=develop"
    '&event=push&per_page=20 [.workflow_runs[] | select(.run_number > 7 and .status != "completed")] | length'
)


def test_docs_only_change_skips_matrix_runs_docs_check() -> None:
    """A pure docs change skips the heavy Win/macOS test matrix + build, and
    runs the lightweight docs-check instead (which still validates README
    counts/structure). The slow routes stay off."""
    result = route_changed_files(["docs/guide.md", "rfcs/0004-x.md"], CONFIG)

    # Heavy jobs skipped — no point running the full matrix for prose.
    assert result["run_test_matrix"] is False
    assert result["run_build"] is False
    assert result["run_quality"] is False
    # But the cheap docs validation still runs (README count/structure safety).
    assert result["run_docs_check"] is True
    # Slow routes stay off.
    assert result["run_benchmarks"] is False
    assert result["run_sql_platform_compat"] is False
    assert result["run_regression"] is False


def test_readme_change_is_docs_only_but_docs_check_guards_counts() -> None:
    """README.md is docs-only (skips the matrix) but docs-check runs the
    README count/structure tests, so a count drift is still caught."""
    result = route_changed_files(["README.md"], CONFIG)
    assert result["run_test_matrix"] is False
    assert result["run_docs_check"] is True


def test_docs_plus_code_change_runs_full_matrix() -> None:
    """A change that touches BOTH docs and code is NOT docs-only — the full
    matrix runs (docs-only skip must be conservative)."""
    result = route_changed_files(
        ["README.md", "tree_sitter_analyzer/ast_cache.py"], CONFIG
    )
    assert result["run_test_matrix"] is True
    assert result["run_build"] is True
    assert result["run_docs_check"] is False


def test_empty_changeset_is_not_docs_only() -> None:
    """An empty changed-file list must not be misclassified as docs-only."""
    result = route_changed_files([], CONFIG)
    assert result["run_test_matrix"] is True
    assert result["run_docs_check"] is False


def test_ci_workflow_md_change_is_not_docs_only() -> None:
    """A workflow/config change that happens to be docs-shaped still forces the
    full suite (full_suite paths win over docs-only)."""
    result = route_changed_files([".github/workflows/ci.yml"], CONFIG)
    assert result["run_test_matrix"] is True
    assert result["run_docs_check"] is False


def test_sql_plugin_change_routes_sql_and_grammar() -> None:
    result = route_changed_files(
        ["tree_sitter_analyzer/languages/sql_plugin/extractor.py"], CONFIG
    )

    assert result["run_sql_platform_compat"] is True
    assert result["run_grammar_coverage"] is True


def test_workflow_change_forces_full_suite() -> None:
    result = route_changed_files([".github/workflows/ci.yml"], CONFIG)

    assert result["full_suite_required"] is True
    assert result["run_benchmarks"] is True
    assert result["run_regression"] is True
    assert result["run_sql_platform_compat"] is True


@pytest.mark.parametrize(
    "path",
    ["tree_sitter_analyzer/api/__init__.py", "tree_sitter_analyzer/api/semantic.py"],
)
def test_regression_scope_is_narrow_when_only_api_changes(path) -> None:
    # PR #1352：API package 下的入口和子模块都必须触发原 API 回归路由。
    result = route_changed_files([path], CONFIG)

    assert result["run_regression"] is True
    assert result["regression_scope"] == "api"


def test_multiple_regression_scopes_upgrade_to_all() -> None:
    result = route_changed_files(
        [
            "tree_sitter_analyzer/api/__init__.py",
            "tree_sitter_analyzer/formatters/json.py",
        ],
        CONFIG,
    )

    assert result["run_regression"] is True
    assert result["regression_scope"] == "all"


def test_lesson_inventory_keeps_the_actual_change_route() -> None:
    """独立的教训计数由文档门禁校验，不能把普通变更升级为全套平台测试。"""
    # 2026-12-26：#2178 只更新契约文件中的计数就引入了额外的 SQL 矩阵。
    inventory = PROJECT_ROOT / "docs/AI_LESSONS.count"
    assert inventory.is_file()
    lessons = ["docs/AI_LESSONS.md", inventory.relative_to(PROJECT_ROOT).as_posix()]
    assert route_changed_files(lessons, CONFIG)["run_docs_check"] is True
    for changed in (
        "tree_sitter_analyzer/knowledge_graph/server.py",
        "tree_sitter_analyzer/languages/sql_plugin/extractor.py",
        "tree_sitter_analyzer/cli_main.py",
        "tests/contracts/test_agent_docs_contract.py",
    ):
        expected = route_changed_files([changed], CONFIG)
        actual = route_changed_files([changed, *lessons], CONFIG)
        for key in expected.keys() - {"changed_count", "changed_files"}:
            assert actual[key] == expected[key], (changed, key)
    assert (
        route_changed_files(["tests/contracts/test_agent_docs_contract.py"], CONFIG)[
            "full_suite_required"
        ]
        is True
    )


def test_develop_routes_every_change_since_the_last_verified_commit() -> None:
    # Issue #2199：a34e1e74 的代码改动运行被取消后，ea0119e0 只比较本次推送的
    # README，跳过了测试矩阵；必须改为比较上次验证成功的提交。
    git = _Git(
        {
            ("merge-base", "--is-ancestor", "verified", "HEAD"): (0, ""),
            ("diff", "--name-only", "--no-renames", "verified", "HEAD"): (
                0,
                "tree_sitter_analyzer/__main__.py\nREADME.md\n",
            ),
        }
    )

    assert files_since_verified("verified", git) == (
        ["README.md", "tree_sitter_analyzer/__main__.py"],
        "since-verified",
    )


@pytest.mark.parametrize(
    ("ancestor", "diff", "reason"),
    [
        (1, 0, "verified-not-ancestor"),
        (128, 0, "verified-not-ancestor"),
        (0, 128, "diff-failed"),
    ],
)
def test_develop_without_a_comparable_verified_commit_routes_every_file(
    ancestor: int, diff: int, reason: str
) -> None:
    """无法与上次成功比较时，按全部跟踪文件路由（完整验证）。"""
    git = _Git(
        {
            ("merge-base", "--is-ancestor", "verified", "HEAD"): (ancestor, ""),
            ("diff", "--name-only", "--no-renames", "verified", "HEAD"): (diff, ""),
            ("ls-files",): (0, TRACKED),
        }
    )

    assert files_since_verified("verified", git) == (ALL_TRACKED, reason)


def test_develop_with_no_verified_run_routes_every_file() -> None:
    git = _Git({("ls-files",): (0, TRACKED)})

    assert files_since_verified("", git) == (ALL_TRACKED, "no-verified-commit")


def test_unlisted_tracked_files_fail_the_route() -> None:
    """连全部文件都列不出时停止路由，由最终门禁判失败，而不是少跑。"""
    git = _Git({("ls-files",): (128, "")})

    with pytest.raises(RuntimeError, match="git ls-files"):
        files_since_verified("", git)


def test_changed_since_cli_prints_one_path_per_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    git = _Git(
        {
            ("merge-base", "--is-ancestor", "verified", "HEAD"): (0, ""),
            ("diff", "--name-only", "--no-renames", "verified", "HEAD"): (
                0,
                "b.py\na.md\n",
            ),
        }
    )
    monkeypatch.setattr(ci_route, "_run_git", git)

    assert ci_route.main(["--changed-since", "verified"]) == 0
    assert capsys.readouterr() == (
        "a.md\nb.py\n",
        "changed-since: since-verified, 2 files\n",
    )


def test_real_git_reports_a_change_hidden_behind_a_later_docs_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #2199：1af1cd7e 的脚本与测试改动被取消，885bd3f5 只改文档却判为成功。
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout.strip()

    git("init", "-b", "develop")
    git("config", "user.name", "TSA Test")
    git("config", "user.email", "tsa@example.invalid")
    (tmp_path / "README.md").write_text("base\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "verified")
    verified = git("rev-parse", "HEAD")
    (tmp_path / "tool.py").write_text("value = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "code change whose run was cancelled")
    (tmp_path / "README.md").write_text("docs\n", encoding="utf-8")
    git("commit", "-am", "docs-only push")
    monkeypatch.chdir(tmp_path)

    assert files_since_verified(verified) == (
        ["README.md", "tool.py"],
        "since-verified",
    )


def test_develop_push_routes_from_the_last_successful_develop_run() -> None:
    job = _route_job()
    steps = {step.get("name"): step for step in job["steps"]}
    lookup = steps["Find last verified develop commit"]
    detect = steps["Detect changed files"]

    assert job["permissions"] == {"contents": "read", "actions": "read"}
    assert (lookup["id"], lookup["if"], lookup["env"]) == (
        "verified",
        DEVELOP_PUSH,
        {"GH_TOKEN": "${{ github.token }}"},
    )
    assert (
        "actions/workflows/ci.yml/runs?branch=develop&event=push&status=success"
        "&per_page=1"
    ) in lookup["run"]
    assert detect["env"] == {"VERIFIED_SHA": "${{ steps.verified.outputs.sha }}"}
    assert (
        'python3 scripts/ci_route.py --changed-since "$VERIFIED_SHA" '
        "> changed-files.txt"
    ) in detect["run"]


def test_develop_push_runs_are_queued_not_cancelled() -> None:
    # Issue #2199：被取消的 develop 运行在 100 次推送中浪费 739.1 墙钟分钟；
    # 已开始的验证跑完，新推送排队。其他事件仍取消被取代的运行。
    assert _workflow()["concurrency"]["cancel-in-progress"] == (
        "${{ github.event_name != 'push' || github.ref != 'refs/heads/develop' }}"
    )


def test_only_the_develop_push_wait_job_may_cancel_runs() -> None:
    # #2202 负责人评审 8158940443：取消权限只给 develop 推送的等待作业；PR、手动运行
    # 和其他分支的路由只读。
    jobs = _workflow()["jobs"]
    writers = [
        name
        for name, job in jobs.items()
        if (job.get("permissions") or {}).get("actions") == "write"
    ]

    assert writers == [WAIT_JOB]
    assert [step.get("if") for step in jobs[WAIT_JOB]["steps"]] == [DEVELOP_PUSH]
    assert "permissions" not in _workflow()


def test_wait_job_holds_only_the_wait_step() -> None:
    job = _workflow()["jobs"][WAIT_JOB]

    assert (job["permissions"], [step["name"] for step in job["steps"]]) == (
        {"actions": "write"},
        ["Wait for further develop merges"],
    )


def test_wait_job_is_never_skipped() -> None:
    # #2202 PR 运行 52461143610：等待作业在 PR 上被跳过后，路由成功，但所有需要路由的
    # 检查线都被连带跳过，Quality Gate 判定"已选中却跳过"。条件只能放在步骤上。
    assert "if" not in _workflow()["jobs"][WAIT_JOB]


def test_route_runs_after_the_wait_job() -> None:
    job = _route_job()

    assert (job["needs"], "if" in job) == (WAIT_JOB, False)
    assert "Wait for further develop merges" not in [
        step.get("name") for step in job["steps"]
    ]


@pytest.mark.parametrize(
    ("fakes", "calls"),
    [
        (
            {"FAKE_NEWER": "1"},
            [
                "sleep 720",
                RUNS_QUERY,
                "gh run cancel 9 --repo owner/repo",
                "sleep 600",
            ],
        ),
        ({"FAKE_NEWER": "0"}, ["sleep 720", RUNS_QUERY]),
        ({"FAKE_API_FAIL": "1"}, ["sleep 720", RUNS_QUERY]),
        (
            {"FAKE_NEWER": "1", "FAKE_CANCEL_FAIL": "1"},
            ["sleep 720", RUNS_QUERY, "gh run cancel 9 --repo owner/repo"],
        ),
    ],
    ids=["newer-run-queued", "latest-run", "lookup-failed", "cancel-failed"],
)
def test_develop_wait_cancels_only_a_superseded_run(
    tmp_path: Path, fakes: dict[str, str], calls: list[str]
) -> None:
    # Issue #2199：等待结束时有更新的 develop 运行在排队才自行取消；
    # 查询或取消失败时继续验证，步骤本身不失败。
    bash = _bash()
    assert bash, "no usable bash (Git for Windows on Windows)"
    step = next(
        step
        for step in _workflow()["jobs"][WAIT_JOB]["steps"]
        if step.get("name") == "Wait for further develop merges"
    )
    script = (
        step["run"]
        .replace("${{ github.repository }}", "owner/repo")
        .replace("${{ github.run_id }}", "9")
    )
    path = tmp_path / "step.sh"
    path.write_text(WAIT_STEP_FAKES + script, encoding="utf-8", newline="\n")
    log = tmp_path / "calls.log"
    env = {**os.environ, "RUN_NUMBER": "7", "CALLS_LOG": log.as_posix(), **fakes}

    # GitHub Actions 运行 `shell: bash` 的方式。
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-eo", "pipefail", path.as_posix()],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert (result.returncode, log.read_text(encoding="utf-8").splitlines()) == (
        0,
        calls,
    )
