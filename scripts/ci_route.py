#!/usr/bin/env python3
"""Route CI jobs from changed files.

The parser deliberately supports only the tiny YAML subset used by
config/ci-routing.yml so GitHub can run this before project dependencies
are installed.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

GitRunner = Callable[..., tuple[int, str]]

DEFAULT_OUTPUTS = {
    "run_quality": True,
    "run_test_matrix": True,
    "run_build": True,
    "run_e2e_smoke": False,
    "run_regression": False,
    "run_sql_platform_compat": False,
    "run_benchmarks": False,
    "run_grammar_coverage": False,
    "upload_coverage": True,
    "full_language_once": True,
    "full_suite_required": False,
    "run_docs_check": False,
    "regression_scope": "all",
    "benchmark_scope": "all",
}


def _parse_scalar(value: str) -> Any:
    if value == "true":
        return True
    if value == "false":
        return False
    return value.strip('"')


def load_routing_config(path: Path) -> dict[str, Any]:
    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line_without_comment = raw_line.split("#", 1)[0].rstrip()
        if not line_without_comment.strip():
            continue
        indent = len(line_without_comment) - len(line_without_comment.lstrip(" "))
        text = line_without_comment.strip()

        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if text.startswith("- "):
            if not isinstance(parent, list):
                raise ValueError(f"List item without list parent: {raw_line}")
            parent.append(_parse_scalar(text[2:].strip()))
            continue

        key, sep, value = text.partition(":")
        if not sep:
            raise ValueError(f"Unsupported config line: {raw_line}")

        key = key.strip()
        value = value.strip()
        if value:
            parent[key] = _parse_scalar(value)
            continue

        next_container: Any = (
            [] if _next_meaningful_line_is_list(path, raw_line) else {}
        )
        parent[key] = next_container
        stack.append((indent, next_container))

    return root


def _next_meaningful_line_is_list(path: Path, current_line: str) -> bool:
    lines = path.read_text(encoding="utf-8").splitlines()
    try:
        start = lines.index(current_line) + 1
    except ValueError:
        return False
    current_indent = len(current_line) - len(current_line.lstrip(" "))
    for line in lines[start:]:
        stripped = line.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        if indent <= current_indent:
            return False
        return stripped.strip().startswith("- ")
    return False


def matches_any(path: str, patterns: list[str]) -> bool:
    normalized = path.strip()
    if normalized.startswith("./"):
        normalized = normalized[2:]
    return any(fnmatch.fnmatch(normalized, pattern) for pattern in patterns)


def route_changed_files(
    changed_files: list[str], config: dict[str, Any], *, force_full: bool = False
) -> dict[str, Any]:
    outputs = dict(DEFAULT_OUTPUTS)
    outputs.update(config.get("always", {}))
    reason_codes: list[str] = []

    full_suite_patterns = config.get("full_suite", [])
    if any(matches_any(path, full_suite_patterns) for path in changed_files):
        outputs["full_suite_required"] = True
        reason_codes.append("full-suite-path")

    for output_name, patterns in config.get("routes", {}).items():
        if any(matches_any(path, patterns) for path in changed_files):
            outputs[output_name] = True
            reason_codes.append(output_name)

    for scope_name, scope_config in config.get("scopes", {}).items():
        matched_scopes = [
            value
            for value, patterns in scope_config.get("values", {}).items()
            if any(matches_any(path, patterns) for path in changed_files)
        ]
        if len(matched_scopes) == 1:
            outputs[scope_name] = matched_scopes[0]
        elif len(matched_scopes) > 1:
            outputs[scope_name] = scope_config.get("default", "all")
            reason_codes.append(f"{scope_name}-multiple")

    if force_full:
        # 显式完整验证不受最后一次提交的路径或子范围限制。
        outputs["full_suite_required"] = True
        outputs["regression_scope"] = "all"
        reason_codes.append("manual-full-validation")

    if outputs["full_suite_required"]:
        for key in list(outputs):
            # run_docs_check is the LIGHTWEIGHT alternative to the full matrix —
            # never force it on a full-suite run (the matrix already covers it).
            if key.startswith("run_") and key != "run_docs_check":
                # 手动验证仅覆盖 ci.yml 已连接的检查；基准和语法资格由独立工作流执行。
                outputs[key] = not (
                    force_full and key in {"run_benchmarks", "run_grammar_coverage"}
                )
        if force_full:
            reason_codes = [
                code
                for code in reason_codes
                if code not in {"run_benchmarks", "run_grammar_coverage"}
            ]
        reason_codes.append("force-ci-routes" if force_full else "force-all-routes")

    # Docs-only short-circuit: a non-empty changeset whose files ALL match the
    # docs_only globs (and which did NOT trip full_suite) skips the heavy
    # Win/macOS test matrix + build. A lightweight docs-check still runs so
    # README count/structure drift is caught. Conservative: empty changeset or
    # any non-docs file disables the skip.
    docs_only_patterns = config.get("docs_only", [])
    if (
        docs_only_patterns
        and changed_files
        and not outputs["full_suite_required"]
        and all(matches_any(path, docs_only_patterns) for path in changed_files)
    ):
        outputs["run_quality"] = False
        outputs["run_test_matrix"] = False
        outputs["run_build"] = False
        outputs["upload_coverage"] = False
        outputs["run_docs_check"] = True
        reason_codes.append("docs-only")

    outputs["changed_count"] = len(changed_files)
    outputs["changed_files"] = changed_files
    outputs["reason_codes"] = sorted(set(reason_codes))
    return outputs


def _run_git(*args: str) -> tuple[int, str]:
    completed = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return completed.returncode, completed.stdout


def _paths(output: str) -> list[str]:
    return sorted({line.strip() for line in output.splitlines() if line.strip()})


def files_since_verified(
    verified: str, run_git: GitRunner | None = None
) -> tuple[list[str], str]:
    """列出上次验证成功的提交到 HEAD 的全部改动，并给出判定依据。

    #2199：develop 推送只比较本次推送时，被取消运行中的代码改动会被后一次
    只改文档的推送掩盖。无法比较（没有成功记录、记录不在 HEAD 的历史中、
    git 出错）时返回全部跟踪文件，按完整验证路由。
    """
    git = run_git or _run_git
    if not verified:
        reason = "no-verified-commit"
    elif git("merge-base", "--is-ancestor", verified, "HEAD")[0] != 0:
        reason = "verified-not-ancestor"
    else:
        # 重命名拆成删除和新增，两侧路径都参与路由。
        code, output = git("diff", "--name-only", "--no-renames", verified, "HEAD")
        if code == 0:
            return _paths(output), "since-verified"
        reason = "diff-failed"
    code, output = git("ls-files")
    if code != 0:
        raise RuntimeError("git ls-files failed; cannot route a full validation")
    return _paths(output), reason


def _read_changed_files(args: argparse.Namespace) -> list[str]:
    paths: list[str] = []
    for file_list in args.files:
        paths.extend(Path(file_list).read_text(encoding="utf-8").splitlines())
    paths.extend(args.paths)
    if not paths and not sys.stdin.isatty():
        paths.extend(sys.stdin.read().splitlines())
    return sorted({path.strip() for path in paths if path.strip()})


def _write_github_outputs(outputs: dict[str, Any], github_output: str) -> None:
    with Path(github_output).open("a", encoding="utf-8") as fh:
        for key, value in outputs.items():
            if isinstance(value, bool):
                rendered = "true" if value else "false"
            elif isinstance(value, (list, dict)):
                rendered = json.dumps(value, sort_keys=True)
            else:
                rendered = str(value)
            fh.write(f"{key}={rendered}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="*")
    parser.add_argument("--config", default="config/ci-routing.yml")
    parser.add_argument("--files", action="append", default=[])
    parser.add_argument("--github-output")
    parser.add_argument("--force-full", action="store_true")
    parser.add_argument(
        "--changed-since",
        metavar="SHA",
        help="print files changed since SHA (all tracked files if not comparable)",
    )
    args = parser.parse_args(argv)

    if args.changed_since is not None:
        files, reason = files_since_verified(args.changed_since)
        print(f"changed-since: {reason}, {len(files)} files", file=sys.stderr)
        sys.stdout.write("".join(f"{path}\n" for path in files))
        return 0

    config = load_routing_config(Path(args.config))
    outputs = route_changed_files(
        _read_changed_files(args), config, force_full=args.force_full
    )
    print(json.dumps(outputs, indent=2, sort_keys=True))
    if args.github_output:
        _write_github_outputs(outputs, args.github_output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
