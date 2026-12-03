"""变形测试：挪行、改名、同名诱饵、递归、大文件。"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any

from multilang_eval.adversarial import (
    append_recursion,
    decoy_caller_name,
    huge_python,
    judge_decoy,
    judge_recursion,
    judge_rename,
    judge_shift,
    rename_identifier,
    shift_leading_newline,
    write_decoy,
)
from multilang_eval.score import search_hit
from multilang_eval.session import McpSession, run_index

_ROOT = Path(__file__).resolve().parents[2]
_PYTHON = str(_ROOT / ".venv" / "bin" / "python")
_BUDGET = 30.0


def _materialize(spec: dict[str, Any], dest: Path, extension: str) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    files = spec["files"]
    assert isinstance(files, dict)
    for key, text in files.items():
        (dest / f"{key}{extension}").write_text(text, encoding="utf-8")


def _query(session: McpSession, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return session.call(tool, arguments, _BUDGET)


def _adversarial(
    language: str,
    spec: dict[str, Any],
    extension: str,
    files: dict[str, str],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix=f"tsa-adv-{language}-") as temporary:
        dest = Path(temporary)
        _materialize(spec, dest, extension)
        lib = dest / f"lib{extension}"
        shift_leading_newline(lib)
        run_index(_PYTHON, dest, timeout=120)
        session = McpSession(_PYTHON, dest)
        try:
            found = _query(session, "search", {"action": "symbol", "query": "helper", "output_format": "json"})
            judged = judge_shift(files, language, found.get("payload"))
        finally:
            session.close()
        results.append({"language": language, **judged, "detail": judged.get("note") or ""})
    with tempfile.TemporaryDirectory(prefix=f"tsa-ren-{language}-") as temporary:
        dest = Path(temporary)
        _materialize(spec, dest, extension)
        rename_identifier(dest, "helper", "helper_renamed")
        run_index(_PYTHON, dest, timeout=120)
        session = McpSession(_PYTHON, dest)
        try:
            new_answer = _query(
                session,
                "nav",
                {
                    "action": "callers",
                    "symbol": "helper_renamed",
                    "file_path": f"lib{extension}",
                    "output_format": "json",
                },
            )
            old_answer = _query(
                session,
                "nav",
                {
                    "action": "callers",
                    "symbol": "helper",
                    "file_path": f"lib{extension}",
                    "output_format": "json",
                },
            )
        finally:
            session.close()
        judged = judge_rename(
            new_answer.get("payload"),
            old_answer.get("payload"),
            set(spec["direct"]["helper"]),
        )
        results.append({"language": language, **judged, "detail": ""})
    with tempfile.TemporaryDirectory(prefix=f"tsa-decoy-{language}-") as temporary:
        dest = Path(temporary)
        _materialize(spec, dest, extension)
        write_decoy(dest, language, extension)
        run_index(_PYTHON, dest, timeout=120)
        session = McpSession(_PYTHON, dest)
        try:
            answer = _query(
                session,
                "nav",
                {
                    "action": "callers",
                    "symbol": "helper",
                    "file_path": f"lib{extension}",
                    "output_format": "json",
                },
            )
        finally:
            session.close()
        judged = judge_decoy(answer.get("payload"), decoy_caller_name(dest, extension))
        results.append({"language": language, **judged, "detail": ""})
    if language != "bash":
        with tempfile.TemporaryDirectory(prefix=f"tsa-rec-{language}-") as temporary:
            dest = Path(temporary)
            _materialize(spec, dest, extension)
            append_recursion(dest / f"lib{extension}", language)
            run_index(_PYTHON, dest, timeout=120)
            session = McpSession(_PYTHON, dest)
            try:
                answer = _query(
                    session,
                    "nav",
                    {
                        "action": "callees",
                        "symbol": "rec",
                        "file_path": f"lib{extension}",
                        "output_format": "json",
                    },
                )
            finally:
                session.close()
            judged = judge_recursion(
                answer.get("payload"),
                timed_out=bool(answer.get("timed_out")),
                is_error=bool(answer.get("is_error")),
            )
            results.append({"language": language, **judged, "detail": " ".join(judged.get("callees") or [])})
    if language == "python":
        with tempfile.TemporaryDirectory(prefix="tsa-huge-") as temporary:
            dest = Path(temporary)
            _materialize(spec, dest, extension)
            huge_python(dest)
            started = time.monotonic()
            indexed = run_index(_PYTHON, dest, timeout=180)
            session = McpSession(_PYTHON, dest)
            try:
                found = _query(session, "search", {"action": "symbol", "query": "needle_fn", "output_format": "json"})
            finally:
                session.close()
            results.append(
                {
                    "language": language,
                    "kind": "huge_file",
                    "pass": search_hit(found.get("payload"), "needle_fn", field="name"),
                    "detail": f"index_s={indexed['seconds']:.3f} wall_s={time.monotonic() - started:.3f}",
                }
            )
    return results

