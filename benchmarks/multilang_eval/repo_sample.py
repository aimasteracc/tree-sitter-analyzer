"""钉死提交的公开仓库：冷索引、热查询，以及一道文件内调用与独立扫描是否一致。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from multilang_eval.oracle import definition_name, direct_callers
from multilang_eval.score import listed_names, percentile
from multilang_eval.session import McpSession, run_index
from scripts.real_world_corpus.fetch import ensure_checkout

_ROOT = Path(__file__).resolve().parents[2]
_PYTHON = str(_ROOT / ".venv" / "bin" / "python")
_BUDGET = 30.0
_CALL_WINDOW = 40


def _query(session: McpSession, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return session.call(tool, arguments, _BUDGET)


def evaluate_repo(project: dict[str, Any], *, cache: Path, warm: int) -> dict[str, Any]:
    language = str(project["language"])
    row: dict[str, Any] = {
        "id": project["id"],
        "language": language,
        "commit": project["commit"],
        "repo": project["repo"],
    }
    try:
        checkout = ensure_checkout(project, cache, timeout=180)
    except (OSError, RuntimeError) as exc:
        row["error"] = str(exc)
        return row
    indexed = run_index(
        _PYTHON,
        checkout,
        timeout=240,
        exclude=list(project.get("exclude") or []),
    )
    row["cold_index_seconds"] = indexed["seconds"]
    row["index_rss_bytes"] = indexed["rss_bytes"]
    row["index_timed_out"] = indexed["timed_out"]
    if indexed["timed_out"] or indexed["exit_code"] not in {0, None}:
        row["index_exit"] = indexed["exit_code"]
        row["index_error"] = indexed["stderr_tail"] or indexed.get("stdout_tail") or ""
        return row
    sample = _pick_sample(checkout, language)
    session = McpSession(_PYTHON, checkout)
    try:
        if sample is None:
            row["agreement"] = "no_intra_file_sample"
            return row
        rel, symbol, expected = sample
        samples: list[float] = []
        last: dict[str, Any] | None = None
        for _ in range(warm):
            last = _query(
                session,
                "nav",
                {"action": "callers", "symbol": symbol, "file_path": rel, "output_format": "json"},
            )
            samples.append(float(last["seconds"]))
        row["sample"] = {"file": rel, "symbol": symbol, "oracle_callers": expected}
        row["warm_p50_seconds"] = percentile(samples[1:], 0.50)
        row["warm_p95_seconds"] = percentile(samples[1:], 0.95)
        row["response_bytes"] = int((last or {}).get("bytes") or 0)
        reported = set(listed_names((last or {}).get("payload"), "callers"))
        completeness = ((last or {}).get("payload") or {}).get("completeness")
        missing = sorted(set(expected) - reported)
        extra = sorted(reported - set(expected))
        row["agreement"] = reported == set(expected)
        row["completeness"] = completeness
        row["confirmed_misses"] = len(missing) if completeness == "complete" else 0
        row["missing_when_complete"] = missing if completeness == "complete" else []
        row["unverified_extra"] = extra
        row["confirmed_false_callers"] = _confirmed_false(
            checkout, (last or {}).get("payload"), symbol, set(expected)
        )
    finally:
        session.close()
    return row


def _pick_sample(root: Path, language: str) -> tuple[str, str, list[str]] | None:
    suffixes = {
        "python": [".py"],
        "javascript": [".js"],
        "typescript": [".ts"],
        "java": [".java"],
        "csharp": [".cs"],
        "go": [".go"],
        "rust": [".rs"],
        "c": [".c"],
        "cpp": [".cpp", ".cc"],
        "php": [".php"],
        "ruby": [".rb"],
        "kotlin": [".kt"],
        "swift": [".swift"],
        "scala": [".scala"],
        "bash": [".bash", ".sh"],
        "lua": [".lua"],
    }
    chosen = suffixes.get(language)
    if not chosen:
        return None
    skip = {".git", "node_modules", "vendor", "testdata", "deps", "target", "dist"}
    paths: list[Path] = []
    for suffix in chosen:
        paths.extend(root.rglob(f"*{suffix}"))
    for path in sorted(paths):
        if any(part in skip for part in path.parts):
            continue
        if path.stat().st_size > 40_000:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        names = [
            definition_name(line, language)
            for line in text.splitlines()
        ]
        names = [name for name in names if name and name not in {"main", "Main", "if", "for"}]
        one = {str(path.relative_to(root)): text}
        for name in names:
            callers = direct_callers(one, language, name)
            if 1 <= len(callers) <= 5 and name not in callers:
                return str(path.relative_to(root)), name, callers
    return None


def _confirmed_false(
    root: Path, payload: dict[str, Any] | None, symbol: str, expected: set[str]
) -> int:
    """报告的调用者若带着行号，而该行附近没有这次调用，计为证实的假阳性。"""
    if not payload:
        return 0
    confirmed = 0
    items = payload.get("callers")
    if not isinstance(items, list):
        return 0
    pattern = re.compile(rf"(?<![\w]){re.escape(symbol)}\s*\(")
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("caller") or "")
        leaf = name.split(".")[-1].split("::")[-1]
        if leaf in expected:
            continue
        rel = item.get("file") or item.get("file_path")
        line = item.get("line")
        if not isinstance(rel, str) or not isinstance(line, int):
            continue
        path = root / rel
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            continue
        # 行号经常落在定义行，调用在函数体靠后的位置。
        chunk = "\n".join(lines[max(0, line - 2) : line + _CALL_WINDOW])
        if symbol not in chunk and not pattern.search(chunk):
            confirmed += 1
    return confirmed

