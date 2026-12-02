"""真实仓库回归门禁的清单、拉取和断言。"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from scripts.real_world_corpus.evaluate import CommandResult, evaluate, parse_payload
from scripts.real_world_corpus.execute import _mcp_result
from scripts.real_world_corpus.fetch import CheckoutError, ensure_checkout, fetch_argv
from scripts.real_world_corpus.manifest import (
    DOGFOOD_LANGUAGES,
    ManifestError,
    analysis_root,
    load_manifest,
)
from scripts.real_world_corpus.suite import (
    SelectorError,
    _argv,
    resolve_files,
    select_checks,
)

ROOT = Path(__file__).resolve().parents[3]
SHA = "a" * 40


def _result(**overrides: object) -> CommandResult:
    base: dict[str, object] = {
        "exit_code": 0,
        "stdout": "{}",
        "stderr": "",
        "elapsed_seconds": 0.1,
        "timed_out": False,
        "payload": {},
        "budget_seconds": 30.0,
        "is_error": None,
    }
    base.update(overrides)
    return CommandResult(**base)  # type: ignore[arg-type]


def test_manifest_covers_the_dogfood_languages() -> None:
    manifest = load_manifest()
    found = {project["language"] for project in manifest["projects"]}
    assert found == DOGFOOD_LANGUAGES


def test_manifest_budgets_match_the_spec() -> None:
    manifest = load_manifest()
    assert manifest["query_budget_seconds"] == 30
    assert manifest["index_budget_seconds"] == 600
    assert manifest["fetch_budget_seconds"] == 600


def test_every_pin_is_a_full_commit_sha() -> None:
    manifest = load_manifest()
    bad = [
        project["id"]
        for project in manifest["projects"]
        if len(project["commit"]) != 40
        or any(ch not in "0123456789abcdef" for ch in project["commit"])
    ]
    assert bad == []


def test_redis_and_fmt_keep_their_exclude_patterns() -> None:
    manifest = load_manifest()
    by_id = {project["id"]: project for project in manifest["projects"]}
    assert by_id["c-redis"]["exclude"] == ["deps/**"]
    assert by_id["cpp-fmt"]["exclude"] == ["test/gtest/**"]
    assert by_id["go-gin"]["exclude"] == []
    assert by_id["go-gin"]["subdir"] is None


def test_issue_checks_from_the_dogfood_are_present() -> None:
    manifest = load_manifest()
    issues = {check["issue"] for check in manifest["checks"]}
    required = {
        "1967",
        "1968",
        "1969",
        "1970",
        "1971",
        "1972",
        "1973",
        "1976",
        "2009",
        "2010",
        "2011",
        "2012",
        "2013",
        "2014",
        "2015",
        "2016",
        "1988",
    }
    assert required <= issues
    assert issues <= required | {"report"}


def test_each_language_has_a_signatures_check() -> None:
    manifest = load_manifest()
    by_id = {project["id"]: project["language"] for project in manifest["projects"]}
    covered = {
        by_id[check["project"]]
        for check in manifest["checks"]
        if "signatures" in (check.get("argv") or [])
    }
    assert covered == DOGFOOD_LANGUAGES


def test_invalid_manifest_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "query_budget_seconds": 30,
                "index_budget_seconds": 600,
                "fetch_budget_seconds": 600,
                "projects": [],
                "checks": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="projects"):
        load_manifest(path)


def test_fetch_argv_is_a_depth_one_pinned_fetch() -> None:
    assert fetch_argv(SHA) == ["git", "fetch", "--depth", "1", "origin", SHA]


def test_cached_checkout_does_not_fetch(tmp_path: Path) -> None:
    project = {"id": "go-gin", "repo": "https://example.com/gin.git", "commit": SHA}
    dest = tmp_path / "go-gin"
    dest.mkdir()
    (dest / ".git").mkdir()
    calls: list[list[str]] = []

    def runner(
        cwd: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del timeout
        calls.append(argv)
        assert cwd == dest
        return subprocess.CompletedProcess(argv, 0, SHA + "\n", "")

    got = ensure_checkout(project, tmp_path, runner=runner, timeout=600)
    assert got == dest
    assert calls == [["git", "rev-parse", "HEAD"]]


def test_missing_checkout_fetches_the_pinned_commit(tmp_path: Path) -> None:
    project = {"id": "go-gin", "repo": "https://example.com/gin.git", "commit": SHA}
    calls: list[list[str]] = []
    ready = {"head": False}

    def runner(
        cwd: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del timeout
        calls.append(list(argv))
        if argv == ["git", "init"]:
            (cwd / ".git").mkdir()
        if argv[:2] == ["git", "checkout"]:
            ready["head"] = True
        if argv == ["git", "rev-parse", "HEAD"]:
            if ready["head"]:
                return subprocess.CompletedProcess(argv, 0, SHA + "\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "no head")
        return subprocess.CompletedProcess(argv, 0, "", "")

    got = ensure_checkout(project, tmp_path, runner=runner)
    assert got == tmp_path / "go-gin"
    assert fetch_argv(SHA) in calls
    assert ["git", "checkout", "--force", "FETCH_HEAD"] in calls


def test_checkout_rejects_a_different_head(tmp_path: Path) -> None:
    project = {"id": "go-gin", "repo": "https://example.com/gin.git", "commit": SHA}

    def runner(
        cwd: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del timeout
        if argv == ["git", "init"]:
            (cwd / ".git").mkdir()
        if argv == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(argv, 0, "b" * 40 + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(CheckoutError, match="HEAD"):
        ensure_checkout(project, tmp_path, runner=runner)


def test_analysis_root_uses_an_optional_subdir(tmp_path: Path) -> None:
    assert analysis_root(tmp_path, {"subdir": "src"}) == tmp_path / "src"
    assert analysis_root(tmp_path, {"subdir": None}) == tmp_path


def test_callers_below_minimum_fails() -> None:
    result = _result(payload={"caller_count": 0, "verdict": "OK"})
    assert evaluate(result, {"callers_at_least": 1}) == ["callers below minimum"]


def test_callers_at_least_one_passes_when_one_exists() -> None:
    result = _result(payload={"caller_count": 1, "verdict": "OK"})
    assert evaluate(result, {"callers_at_least": 1}) == []


def test_caller_list_counts_when_caller_count_is_absent() -> None:
    result = _result(payload={"callers": [{"name": "a"}, {"name": "b"}]})
    assert evaluate(result, {"callers_at_least": 1}) == []


def test_not_found_verdict_fails() -> None:
    result = _result(payload={"verdict": "NOT_FOUND", "caller_count": 0})
    assert evaluate(result, {"verdict_not_in": ["NOT_FOUND", "ERROR"]}) == [
        "verdict NOT_FOUND"
    ]


def test_error_verdict_fails_safe_to_edit() -> None:
    result = _result(
        payload={"verdict": "ERROR"},
        stdout="fails to parse (tree-sitter reported syntax errors)",
    )
    assert evaluate(
        result,
        {"verdict_not_in": ["ERROR"], "phrases_absent": ["fails to parse"]},
    ) == ["verdict ERROR", "forbidden phrase: fails to parse"]


def test_missing_signature_name_fails() -> None:
    result = _result(payload={"elements": [{"name": "logerror"}]})
    assert evaluate(result, {"names_present": ["handle"]}) == ["missing name: handle"]


def test_signature_name_passes_on_exact_name() -> None:
    result = _result(payload={"elements": [{"name": "handle"}, {"name": "use"}]})
    assert evaluate(result, {"names_present": ["handle", "use"]}) == []


def test_echoed_query_is_not_a_symbol_hit() -> None:
    payload = {
        "query": "processCommand",
        "verdict": "NOT_FOUND",
        "results": [],
        "success": True,
    }
    result = _result(payload=payload, stdout=json.dumps(payload))
    assert evaluate(result, {"names_present": ["processCommand"]}) == [
        "missing name: processCommand"
    ]


def test_result_entry_name_still_counts() -> None:
    payload = {
        "query": "processCommand",
        "results": [{"name": "processCommand"}],
    }
    result = _result(payload=payload, stdout=json.dumps(payload))
    assert evaluate(result, {"names_present": ["processCommand"]}) == []


def test_text_signature_output_still_matches_a_name() -> None:
    result = _result(payload=None, stdout="handle(req, res)\n")
    assert evaluate(result, {"names_present": ["handle"]}) == []


def test_name_prefix_does_not_count() -> None:
    result = _result(
        payload={"elements": [{"name": "handleError"}]},
        stdout='{"name": "handleError"}',
    )
    assert evaluate(result, {"names_present": ["handle"]}) == ["missing name: handle"]


def test_completeness_must_match_the_top_level_value() -> None:
    result = _result(payload={"success": True, "completeness": "complete"})
    assert evaluate(result, {"completeness": "incomplete"}) == [
        "completeness complete"
    ]


def test_missing_completeness_is_reported() -> None:
    result = _result(payload={"success": True})
    assert evaluate(result, {"completeness": "incomplete"}) == ["completeness None"]


def test_scope_reason_can_remain_on_an_incomplete_search() -> None:
    """#2014：CONSTRAINED_INDEX_SCOPE 留在 source_evidence.reason 时，搜索仍然算通过。"""
    payload = {
        "success": True,
        "completeness": "incomplete",
        "source_evidence": {"reason": "CONSTRAINED_INDEX_SCOPE"},
        "results": [{"name": "processCommand"}],
    }
    result = _result(payload=payload, stdout=json.dumps(payload))
    assert (
        evaluate(
            result,
            {
                "exit_code": 0,
                "success": True,
                "completeness": "incomplete",
                "phrases_absent": ["source evidence unavailable"],
                "names_present": ["processCommand"],
            },
        )
        == []
    )


def test_symbol_search_checks_expect_incomplete_scope() -> None:
    manifest = load_manifest()
    by_id = {check["id"]: check["expect"] for check in manifest["checks"]}
    for check_id in ("redis-symbol-process", "fmt-symbol-format"):
        expect = by_id[check_id]
        assert expect["success"] is True
        assert expect["completeness"] == "incomplete"
        assert expect["phrases_absent"] == ["source evidence unavailable"]
        assert "CONSTRAINED_INDEX_SCOPE" not in expect["phrases_absent"]


def test_constrained_scope_phrase_fails() -> None:
    result = _result(
        stdout="ERROR: CONSTRAINED_INDEX_SCOPE", payload={"success": False}
    )
    assert evaluate(result, {"phrases_absent": ["CONSTRAINED_INDEX_SCOPE"]}) == [
        "forbidden phrase: CONSTRAINED_INDEX_SCOPE"
    ]


def test_symbol_not_found_phrase_fails_case_insensitively() -> None:
    result = _result(stdout="error: Symbol not found: Owner", payload={})
    assert evaluate(result, {"phrases_absent": ["symbol not found:"]}) == [
        "forbidden phrase: symbol not found:"
    ]


def test_changed_count_must_equal_zero() -> None:
    result = _result(payload={"changed_count": 1})
    assert evaluate(result, {"field_equals": {"changed_count": 0}}) == [
        "changed_count mismatch"
    ]


def test_changed_count_zero_passes() -> None:
    result = _result(payload={"changed_count": 0})
    assert evaluate(result, {"field_equals": {"changed_count": 0}}) == []


def test_traceback_is_a_crash() -> None:
    result = _result(stderr="Traceback (most recent call last)\nValueError")
    assert evaluate(result, {}) == ["python traceback"]


def test_over_budget_fails() -> None:
    result = _result(elapsed_seconds=31.0, budget_seconds=30.0)
    assert evaluate(result, {}) == ["exceeded time budget"]


def test_is_error_true_is_required_for_a_bad_call() -> None:
    result = _result(is_error=False)
    assert evaluate(result, {"is_error": True}) == ["isError is false"]


def test_jsonrpc_error_does_not_count_as_is_error() -> None:
    result = _mcp_result(
        {"error": {"code": -32603, "message": "boom"}},
        "",
        0.1,
        30.0,
    )
    assert result.protocol_error is True
    assert result.is_error is None
    assert evaluate(result, {"is_error": True}) == ["jsonrpc error"]


def test_tool_result_is_error_still_passes() -> None:
    result = _mcp_result(
        {"result": {"isError": True, "content": [{"text": "{}"}]}},
        "",
        0.1,
        30.0,
    )
    assert result.protocol_error is False
    assert evaluate(result, {"is_error": True}) == []


def test_is_error_false_passes_for_a_missing_path() -> None:
    result = _result(is_error=False, payload={"success": False})
    assert evaluate(result, {"is_error": False}) == []


def test_parse_payload_skips_a_log_preamble() -> None:
    payload = parse_payload('ready\n{"success": true, "caller_count": 2}\n')
    assert payload == {"success": True, "caller_count": 2}


def test_unknown_selector_is_an_error() -> None:
    checks = [{"id": "index-go-gin", "project": "go-gin", "kind": "index"}]
    with pytest.raises(SelectorError) as caught:
        select_checks(checks, ["go-gni"])
    assert str(caught.value) == "unknown selector: go-gni"


def test_mixed_unknown_selector_is_an_error() -> None:
    checks = [{"id": "gin-callers-next", "project": "go-gin", "kind": "cli"}]
    with pytest.raises(SelectorError) as caught:
        select_checks(checks, ["gin-callers-next", "go-gni"])
    assert str(caught.value) == "unknown selector: go-gni"


def test_table_checks_do_not_force_json_format() -> None:
    argv = _argv(
        {"kind": "cli", "argv": ["--table", "signatures"]},
        ["lib/application.js"],
        "python",
        None,
    )
    assert "--format" not in argv
    assert argv[-3:] == ["lib/application.js", "--table", "signatures"]


def test_caller_checks_still_force_json_format() -> None:
    argv = _argv(
        {"kind": "cli", "argv": ["--callers", "Next"]},
        [],
        "python",
        None,
    )
    assert argv[:5] == ["python", "-m", "tree_sitter_analyzer", "--format", "json"]


def test_select_checks_keeps_the_project_index() -> None:
    checks = [
        {"id": "index-go-gin", "project": "go-gin", "kind": "index"},
        {"id": "gin-callers-next", "project": "go-gin", "kind": "cli"},
        {"id": "index-c-redis", "project": "c-redis", "kind": "index"},
    ]
    chosen = [item["id"] for item in select_checks(checks, ["gin-callers-next"])]
    assert chosen == ["index-go-gin", "gin-callers-next"]


def test_resolve_files_reports_a_missing_path(tmp_path: Path) -> None:
    files, reason = resolve_files(tmp_path, {"file": "src/object.c"})
    assert files == []
    assert reason == "file not found: src/object.c"


def test_resolve_files_uses_the_first_sorted_glob(tmp_path: Path) -> None:
    (tmp_path / "b.kt").write_text("class B\n", encoding="utf-8")
    (tmp_path / "a.kt").write_text("class A\n", encoding="utf-8")
    files, reason = resolve_files(tmp_path, {"file_glob": "*.kt"})
    assert reason is None
    assert files == ["a.kt"]


def test_resolve_files_skips_vendor_dirs_inside_the_checkout(tmp_path: Path) -> None:
    # 检出目录本身常放在名为 .cache 的父目录下，不能把父路径当成要跳过的依赖目录。
    root = tmp_path / ".cache" / "project"
    (root / "lib").mkdir(parents=True)
    (root / "lib" / "app.rb").write_text("class App\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "skip.rb").write_text("x\n", encoding="utf-8")
    files, reason = resolve_files(root, {"file_glob": "**/*.rb"})
    assert reason is None
    assert files == ["lib/app.rb"]


def test_workflow_is_release_and_manual_only() -> None:
    text = (ROOT / ".github" / "workflows" / "real-world-corpus.yml").read_text(
        encoding="utf-8"
    )
    body = re.search(r"(?ms)^on:\n(?P<body>.*?)(?=^permissions:)", text)
    assert body is not None
    triggers = body.group("body")
    assert "release/*" in triggers
    assert "workflow_dispatch:" in triggers
    assert "pull_request:" not in triggers
    assert "schedule:" not in triggers
    assert "make real-world-corpus" in text


def test_default_ci_does_not_run_the_corpus() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    routing = (ROOT / "config" / "ci-routing.yml").read_text(encoding="utf-8")
    assert "real-world-corpus" not in ci
    assert "real-world-corpus" not in routing


def test_gitflow_requires_the_corpus_gate_before_tagging() -> None:
    for name in ("GITFLOW.md", "GITFLOW_zh.md", "GITFLOW_ja.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "make real-world-corpus" in text
        assert ".github/workflows/real-world-corpus.yml" in text
        assert text.index("make real-world-corpus") < text.index("git tag -a v1.0.0")


def test_agents_release_flow_mentions_the_gate_before_the_tag() -> None:
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert text.index("real-world-corpus.yml") < text.index("tag `v<X.Y.Z>`")


def test_readme_does_not_publish_the_corpus() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "real-world-corpus" not in readme
    assert "real_world_corpus" not in readme


def test_make_target_invokes_the_module() -> None:
    text = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "real-world-corpus:" in text
    assert "python -m scripts.real_world_corpus" in text
