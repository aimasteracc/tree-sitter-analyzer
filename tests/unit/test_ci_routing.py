from __future__ import annotations

import subprocess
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


def _route_job() -> dict:
    workflow = yaml.safe_load(
        (PROJECT_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    return workflow["jobs"]["route"]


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


def test_develop_push_waits_for_further_merges_before_routing() -> None:
    """窗口内的新推送经 concurrency 取消等待中的运行，只让最后一次整体验证。"""
    steps = _route_job()["steps"]

    assert steps[0] == {
        "name": "Wait for further develop merges",
        "if": DEVELOP_PUSH,
        "run": "sleep 720",
    }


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
