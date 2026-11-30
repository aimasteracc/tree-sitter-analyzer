"""读取并校验语料清单。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MANIFEST = REPO_ROOT / "corpus" / "real_world" / "manifest.json"
DEFAULT_CACHE = REPO_ROOT / ".cache" / "tsa-real-world-corpus"

DOGFOOD_LANGUAGES = frozenset(
    {
        "c",
        "cpp",
        "csharp",
        "go",
        "java",
        "javascript",
        "kotlin",
        "php",
        "python",
        "ruby",
        "rust",
        "scala",
        "swift",
        "typescript",
    }
)


class ManifestError(ValueError):
    """清单不符合门禁契约。"""


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    """读清单并补上缺省的 exclude / subdir。"""
    manifest_path = path or DEFAULT_MANIFEST
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ManifestError("manifest must be an object")
    data = _inline_check_files(manifest_path, data)
    validate_manifest(data)
    projects = []
    for project in data["projects"]:
        item = dict(project)
        item.setdefault("exclude", [])
        item.setdefault("subdir", None)
        projects.append(item)
    data["projects"] = projects
    return data


def validate_manifest(data: dict[str, Any]) -> None:
    """清单不合法时抛出 ManifestError。"""
    projects = data.get("projects")
    checks = data.get("checks")
    if not isinstance(projects, list) or not projects:
        raise ManifestError("projects must be a non-empty list")
    if not isinstance(checks, list) or not checks:
        raise ManifestError("checks must be a non-empty list")
    for key in ("query_budget_seconds", "index_budget_seconds", "fetch_budget_seconds"):
        if not isinstance(data.get(key), int) or isinstance(data.get(key), bool):
            raise ManifestError(f"{key} must be an int")
    ids: list[str] = []
    languages: set[str] = set()
    for project in projects:
        _require_project(project)
        ids.append(project["id"])
        languages.add(project["language"])
    if len(ids) != len(set(ids)):
        raise ManifestError("duplicate project id")
    if languages != DOGFOOD_LANGUAGES:
        raise ManifestError(f"languages {sorted(languages)} != dogfood set")
    known = set(ids)
    seen_checks: set[str] = set()
    for check in checks:
        _require_check(check, known)
        if check["id"] in seen_checks:
            raise ManifestError(f"duplicate check id {check['id']}")
        seen_checks.add(check["id"])


def _inline_check_files(manifest_path: Path, data: dict[str, Any]) -> dict[str, Any]:
    """把 check_files 里的检查并进 checks，保持文件短于 500 行。"""
    files = data.get("check_files")
    if not files:
        return data
    if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
        raise ManifestError("check_files must be a list of paths")
    merged: list[Any] = list(data.get("checks") or [])
    for rel in files:
        payload = json.loads((manifest_path.parent / rel).read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            raise ManifestError(f"{rel} must be a list of checks")
        merged.extend(payload)
    data["checks"] = merged
    return data


def analysis_root(checkout: Path, project: dict[str, Any]) -> Path:
    """项目根，或清单里的可选子目录。"""
    subdir = project.get("subdir")
    if subdir:
        return checkout / str(subdir)
    return checkout


def _require_project(project: Any) -> None:
    if not isinstance(project, dict):
        raise ManifestError("project must be an object")
    for key in ("id", "language", "repo", "commit"):
        if not isinstance(project.get(key), str) or not project[key]:
            raise ManifestError(f"project missing {key}")
    commit = project["commit"]
    if len(commit) != 40 or any(ch not in "0123456789abcdef" for ch in commit):
        raise ManifestError(f"commit must be a full sha: {project['id']}")
    if not project["repo"].startswith("https://"):
        raise ManifestError(f"repo must be an https URL: {project['id']}")
    exclude = project.get("exclude", [])
    if not isinstance(exclude, list) or not all(
        isinstance(item, str) for item in exclude
    ):
        raise ManifestError(f"exclude must be a list of strings: {project['id']}")


def _require_check(check: Any, projects: set[str]) -> None:
    if not isinstance(check, dict):
        raise ManifestError("check must be an object")
    if not isinstance(check.get("id"), str) or not check["id"]:
        raise ManifestError("check missing id")
    if check.get("kind") not in {"index", "cli", "module", "mcp"}:
        raise ManifestError(f"unknown kind on {check.get('id')}")
    if not isinstance(check.get("issue"), str) or not check["issue"]:
        raise ManifestError(f"check missing issue: {check.get('id')}")
    project = check.get("project")
    if project is not None and project not in projects:
        raise ManifestError(f"unknown project on {check['id']}: {project}")
    expect = check.get("expect", {})
    if not isinstance(expect, dict):
        raise ManifestError(f"expect must be an object: {check['id']}")
