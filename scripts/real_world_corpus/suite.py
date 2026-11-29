"""把清单、缓存和断言串成一次门禁运行。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from scripts.real_world_corpus.evaluate import evaluate
from scripts.real_world_corpus.execute import (
    McpPool,
    analyzer_argv,
    index_args,
    run_command,
)
from scripts.real_world_corpus.fetch import CheckoutError, ensure_checkout
from scripts.real_world_corpus.manifest import analysis_root, load_manifest

_SKIP_PARTS = {".git", "node_modules", "target", ".cache"}


def run_suite(
    manifest_path: Path,
    cache_root: Path,
    report_path: Path,
    *,
    only: list[str],
    python: str,
) -> int:
    """跑选定检查并写报告。有失败返回 1。"""
    manifest = load_manifest(manifest_path)
    projects = {project["id"]: project for project in manifest["projects"]}
    try:
        checks = select_checks(manifest["checks"], only)
    except SelectorError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    query_budget = float(manifest["query_budget_seconds"])
    index_budget = float(manifest["index_budget_seconds"])
    fetch_budget = float(manifest["fetch_budget_seconds"])
    checked: dict[str, Path] = {}
    failed_checkout: dict[str, str] = {}
    pool = McpPool(python)
    rows: list[dict[str, Any]] = []
    try:
        with tempfile.TemporaryDirectory(prefix="tsa-corpus-") as temporary:
            for check in checks:
                print(f"RUN {check['id']}", flush=True)
                rows.append(
                    _run_check(
                        check,
                        projects=projects,
                        cache_root=cache_root,
                        checked=checked,
                        failed_checkout=failed_checkout,
                        fetch_budget=fetch_budget,
                        query_budget=query_budget,
                        index_budget=index_budget,
                        python=python,
                        pool=pool,
                        temporary=Path(temporary),
                    )
                )
    finally:
        pool.close()
    passed, failed = _write_report(report_path, rows)
    for row in rows:
        mark = "PASS" if row["status"] == "pass" else "FAIL"
        detail = "; ".join(row["reasons"])
        print(f"{mark} {row['id']} {detail}".rstrip(), flush=True)
    print(f"{passed} passed, {failed} failed", flush=True)
    _step_summary(rows)
    return 0 if failed == 0 else 1


class SelectorError(ValueError):
    """``--only`` 里有清单中不存在的检查或项目。"""


def select_checks(
    checks: list[dict[str, Any]], only: list[str]
) -> list[dict[str, Any]]:
    """按检查 id 或项目 id 过滤，并保留这些项目的索引。"""
    if not only:
        return checks
    known = {check["id"] for check in checks}
    known.update(check.get("project") for check in checks if check.get("project"))
    unknown = [item for item in only if item not in known]
    if unknown:
        raise SelectorError("unknown selector: " + ", ".join(unknown))
    wanted = set(only)
    projects = {
        check.get("project")
        for check in checks
        if check["id"] in wanted or check.get("project") in wanted
    }
    chosen: set[str] = set()
    for check in checks:
        if check["id"] in wanted or check.get("project") in wanted:
            chosen.add(check["id"])
        elif check["kind"] == "index" and check.get("project") in projects:
            chosen.add(check["id"])
    return [check for check in checks if check["id"] in chosen]


def resolve_files(root: Path, check: dict[str, Any]) -> tuple[list[str], str | None]:
    """定位检查要分析的文件。找不到时返回原因。"""
    explicit = check.get("file")
    if isinstance(explicit, str):
        if not (root / explicit).is_file():
            return [], f"file not found: {explicit}"
        return [explicit], None
    pattern = check.get("file_glob")
    if not isinstance(pattern, str):
        return [], None
    matches = [
        path
        for path in sorted(root.glob(pattern))
        if path.is_file()
        and not any(part in _SKIP_PARTS for part in path.relative_to(root).parts)
    ]
    if not matches:
        return [], f"file not found: {pattern}"
    return [matches[0].relative_to(root).as_posix()], None


def _run_check(
    check: dict[str, Any],
    *,
    projects: dict[str, dict[str, Any]],
    cache_root: Path,
    checked: dict[str, Path],
    failed_checkout: dict[str, str],
    fetch_budget: float,
    query_budget: float,
    index_budget: float,
    python: str,
    pool: McpPool,
    temporary: Path,
) -> dict[str, Any]:
    project_id = check.get("project")
    root, setup_error = _root_for(
        check,
        project_id,
        projects,
        cache_root,
        checked,
        failed_checkout,
        fetch_budget,
        temporary,
    )
    if setup_error:
        return _row(check, [setup_error], None)
    assert root is not None
    files, missing = resolve_files(root, check)
    if missing:
        return _row(check, [missing], None)
    budget = index_budget if check["kind"] == "index" else query_budget
    if check["kind"] == "mcp":
        client = pool.client(project_id or check["id"], root)
        if client.handshake_error:
            return _row(
                check, [f"mcp handshake failed: {client.handshake_error}"], None
            )
        result = client.call(
            str(check["tool"]), dict(check.get("arguments") or {}), budget
        )
    else:
        argv = _argv(
            check, files, python, projects.get(project_id) if project_id else None
        )
        result = run_command(argv, root, budget)
    reasons = evaluate(result, dict(check.get("expect") or {}))
    return _row(check, reasons, result.elapsed_seconds)


def _root_for(
    check: dict[str, Any],
    project_id: str | None,
    projects: dict[str, dict[str, Any]],
    cache_root: Path,
    checked: dict[str, Path],
    failed_checkout: dict[str, str],
    fetch_budget: float,
    temporary: Path,
) -> tuple[Path | None, str | None]:
    fixture = check.get("fixture")
    if isinstance(fixture, dict):
        root = temporary / str(check["id"])
        root.mkdir(parents=True, exist_ok=True)
        (root / str(fixture["name"])).write_text(str(fixture["text"]), encoding="utf-8")
        return root, None
    if project_id is None:
        root = temporary / str(check["id"])
        root.mkdir(parents=True, exist_ok=True)
        return root, None
    if project_id in failed_checkout:
        return None, failed_checkout[project_id]
    project = projects[project_id]
    try:
        if project_id not in checked:
            checked[project_id] = ensure_checkout(
                project, cache_root, timeout=fetch_budget
            )
    except CheckoutError as exc:
        failed_checkout[project_id] = str(exc)
        return None, str(exc)
    return analysis_root(checked[project_id], project), None


def _argv(
    check: dict[str, Any],
    files: list[str],
    python: str,
    project: dict[str, Any] | None,
) -> list[str]:
    if check["kind"] == "index":
        exclude = list(project.get("exclude") or []) if project else []
        return analyzer_argv(python, [*files, *index_args(exclude)])
    extra = list(check.get("argv") or [])
    if check["kind"] == "module":
        return [python, "-m", str(check["module"]), *extra]
    wants_table = "--table" in extra or any(
        item.startswith("--table=") for item in extra
    )
    return analyzer_argv(python, [*files, *extra], json_output=not wants_table)


def _row(
    check: dict[str, Any], reasons: list[str], elapsed: float | None
) -> dict[str, Any]:
    return {
        "id": check["id"],
        "project": check.get("project"),
        "issue": check["issue"],
        "status": "pass" if not reasons else "fail",
        "reasons": reasons,
        "elapsed_seconds": None if elapsed is None else round(elapsed, 3),
    }


def _write_report(path: Path, rows: list[dict[str, Any]]) -> tuple[int, int]:
    passed = sum(1 for row in rows if row["status"] == "pass")
    failed = len(rows) - passed
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"passed": passed, "failed": failed, "checks": rows},
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    return passed, failed


def _step_summary(rows: list[dict[str, Any]]) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary:
        return
    lines = ["| check | status | reason |", "|---|---|---|"]
    for row in rows:
        reason = "; ".join(row["reasons"]).replace("|", "/")
        lines.append(f"| `{row['id']}` | {row['status']} | {reason} |")
    with Path(summary).open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
