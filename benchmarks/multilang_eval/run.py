"""多语言评测入口。

    uv run python benchmarks/multilang_eval/run.py --out benchmarks/multilang_eval/results

夹具分测导航、搜索、死代码和变形；钉死的公开仓库测冷索引、热查询，
以及一道文件内调用与独立扫描是否一致。
"""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "benchmarks"))

from multilang_eval.adversarial import mixed_go_caller  # noqa: E402
from multilang_eval.checks import _adversarial  # noqa: E402
from multilang_eval.fixture_specs import all_specs  # noqa: E402
from multilang_eval.pins import EXTRA_REPOS  # noqa: E402
from multilang_eval.repo_sample import evaluate_repo  # noqa: E402
from multilang_eval.report import render  # noqa: E402
from multilang_eval.score import (  # noqa: E402
    bytes_per_correct_caller,
    listed_names,
    mentioned_names,
    micro,
    percentile,
    score_names,
    search_hit,
)
from multilang_eval.session import McpSession, run_index  # noqa: E402
from scripts.real_world_corpus.manifest import load_manifest  # noqa: E402
from tree_sitter_analyzer.language_inventory import build_inventory  # noqa: E402
from tree_sitter_analyzer.plugins.manager import PluginManager  # noqa: E402

PYTHON = str(ROOT / ".venv" / "bin" / "python")
QUERY_BUDGET = 30.0
WARM = 11


def _extension(plugin: Any) -> str:
    return str(plugin.get_file_extensions()[0])


def _parse_errors(plugin: Any, text: str) -> int:
    from tree_sitter import Parser

    language = plugin.get_tree_sitter_language()
    if language is None:
        return -1
    parser = Parser(language)
    tree = parser.parse(text.encode("utf-8"))
    pending = [tree.root_node]
    errors = 0
    while pending:
        node = pending.pop()
        if node.type == "ERROR" or node.is_missing:
            errors += 1
        pending.extend(node.children)
    return errors


def _materialize(spec: dict[str, Any], dest: Path, extension: str) -> dict[str, str]:
    dest.mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}
    for key, text in spec["files"].items():
        rel = f"{key}{extension}"
        (dest / rel).write_text(text, encoding="utf-8")
        written[rel] = text
    return written


def _baseline_bytes(files: dict[str, str], symbol: str) -> int:
    total = 0
    for text in files.values():
        if any(symbol in line for line in text.splitlines()):
            total += len(text.encode("utf-8"))
            total += sum(
                len(line.encode("utf-8")) + 1
                for line in text.splitlines()
                if symbol in line
            )
    return total


def _dead_names(payload: dict[str, Any] | None) -> list[str]:
    if not payload:
        return []
    names: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            kind = str(node.get("kind") or node.get("type") or "")
            raw = node.get("name") or node.get("function") or node.get("symbol")
            if isinstance(raw, str) and (
                "dead" in kind.lower() or "function" in node or "qualified_name" in node
            ):
                names.append(raw.split(".")[-1])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    items = payload.get("dead_functions")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                raw = item.get("name") or item.get("function") or item.get("qualified_name")
                if isinstance(raw, str):
                    names.append(raw.split(".")[-1])
            elif isinstance(item, str):
                names.append(item.split(".")[-1])
        return names
    walk(payload)
    return names


def _query(session: McpSession, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return session.call(tool, arguments, QUERY_BUDGET)


def evaluate_language(
    language: str,
    spec: dict[str, Any],
    *,
    plugin: Any,
    tier: str,
    warm: int,
    adversarial: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    extension = _extension(plugin)
    row: dict[str, Any] = {
        "language": language,
        "tier": tier,
        "extension": extension,
        "navigation": bool(spec.get("navigation")),
        "parse_errors": 0,
    }
    checks: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix=f"tsa-eval-{language}-") as temporary:
        dest = Path(temporary)
        files = _materialize(spec, dest, extension)
        row["parse_errors"] = sum(_parse_errors(plugin, text) for text in files.values())
        indexed = run_index(PYTHON, dest, timeout=120)
        row["cold_index_seconds"] = indexed["seconds"]
        row["index_rss_bytes"] = indexed["rss_bytes"]
        row["index_exit"] = indexed["exit_code"]
        row["index_timed_out"] = indexed["timed_out"]
        session = McpSession(PYTHON, dest)
        try:
            if spec.get("navigation"):
                _navigation(row, checks, session, spec, files, language, extension, warm, adversarial, dest)
            else:
                _markup(row, session, spec, files)
            row["mcp_rss_bytes"] = session.rss_bytes()
        finally:
            session.close()
    return row, checks


def _navigation(
    row: dict[str, Any],
    checks: list[dict[str, Any]],
    session: McpSession,
    spec: dict[str, Any],
    files: dict[str, str],
    language: str,
    extension: str,
    warm: int,
    adversarial: bool,
    dest: Path,
) -> None:
    lib = f"lib{extension}"
    direct = spec["direct"]
    assert isinstance(direct, dict)
    samples: list[float] = []
    last: dict[str, Any] | None = None
    for _ in range(warm + 1):
        last = _query(
            session,
            "nav",
            {"action": "callers", "symbol": "helper", "file_path": lib, "output_format": "json"},
        )
        samples.append(float(last["seconds"]))
    measured = samples[1:]
    row["warm_p50_seconds"] = percentile(measured, 0.50)
    row["warm_p95_seconds"] = percentile(measured, 0.95)
    row["warm_samples"] = measured
    row["deterministic"] = len({json.dumps(item.get("payload"), sort_keys=True, default=str) for item in []}) == 0
    payloads = []
    # 再取两次，确认名字和完整度不变。上面的循环只留了最后一次正文。
    again = _query(
        session,
        "nav",
        {"action": "callers", "symbol": "helper", "file_path": lib, "output_format": "json"},
    )
    row["deterministic"] = _signature(last) == _signature(again)
    row["response_bytes"] = int((last or {}).get("bytes") or 0)
    row["baseline_bytes"] = _baseline_bytes(files, "helper")
    scored = []
    dynamic_symbols = set(spec.get("dynamic_caller") or {})
    for symbol, expected in direct.items():
        answer = _query(
            session,
            "nav",
            {"action": "callers", "symbol": symbol, "file_path": lib, "output_format": "json"},
        )
        # 动态接收者（box.same()）的真值是「有这次调用」，不是「已绑定到某一个定义」。
        # 声称完整却完全不提这个调用者，算说谎；只回答 unknown 则不进精确率。
        if symbol in dynamic_symbols:
            item = score_names(
                answer.get("payload"),
                {str((spec.get("dynamic_caller") or {})[symbol])},
                key="callers",
                is_error=bool(answer.get("is_error")),
            )
            caller = str((spec.get("dynamic_caller") or {})[symbol])
            mentioned = mentioned_names(answer.get("payload")) | set(item["reported"])
            if item["claimed_complete"] and caller not in mentioned:
                item["lie"] = True
                item["exact"] = False
            item["dynamic"] = True
            payloads.append({"symbol": symbol, "bytes": answer.get("bytes"), "score": item})
            continue
        item = score_names(
            answer.get("payload"),
            set(expected),
            key="callers",
            is_error=bool(answer.get("is_error")),
        )
        scored.append(item)
        payloads.append({"symbol": symbol, "bytes": answer.get("bytes"), "score": item})
    summary = micro(scored)
    dynamic_rows = [item["score"] for item in payloads if item["score"].get("dynamic")]
    summary["complete_claims"] += sum(1 for item in dynamic_rows if item["claimed_complete"])
    summary["correct_complete_claims"] += sum(
        1 for item in dynamic_rows if item["claimed_complete"] and not item["lie"]
    )
    summary["lies"] += sum(1 for item in dynamic_rows if item["lie"])
    claims = summary["complete_claims"]
    summary["trust_score"] = (
        summary["correct_complete_claims"] / claims if claims else None
    )
    row["callers"] = summary
    row["caller_queries"] = payloads
    helper_tp = next(
        (
            int(item["score"]["tp"])
            for item in payloads
            if item["symbol"] == "helper" and not item["score"].get("dynamic")
        ),
        0,
    )
    # response_bytes 是 helper 那一次的回答。分母必须是同一次的真阳性。
    row["bytes_per_correct_caller"] = bytes_per_correct_caller(
        row["response_bytes"], helper_tp
    )
    row["tokens_bytes_div_4"] = row["response_bytes"] / 4
    callees = _query(
        session,
        "nav",
        {"action": "callees", "symbol": "alpha", "file_path": lib, "output_format": "json"},
    )
    callee_score = score_names(
        callees.get("payload"),
        {"beta", "helper"},
        key="callees",
        is_error=bool(callees.get("is_error")),
    )
    row["callees_exact"] = callee_score["exact"]
    row["callees"] = callee_score
    symbol = _query(session, "search", {"action": "symbol", "query": "helper", "output_format": "json"})
    row["symbol_search_hit"] = search_hit(symbol.get("payload"), "helper", field="name")
    text = _query(session, "search", {"action": "text", "query": spec["needle"], "output_format": "json"})
    row["text_search_hit"] = search_hit(text.get("payload"), str(spec["needle"]), field="text")
    dead = _query(session, "health", {"action": "dead", "mode": "dead_functions", "output_format": "json"})
    dead_list = _dead_names(dead.get("payload"))
    row["dead_unused_listed"] = "unused" in dead_list
    entry = spec.get("entry_function")
    row["dead_live_listed"] = bool(entry) and str(entry) in dead_list or "alpha" in dead_list and bool(entry)
    row["dead_names"] = dead_list[:30]
    row["dead_completeness"] = (dead.get("payload") or {}).get("completeness") or (dead.get("payload") or {}).get("error_code")
    rename = _query(
        session,
        "edit",
        {"action": "plan_rename", "symbol": "helper", "new_name": "helper_renamed", "output_format": "json"},
    )
    row["plan_rename"] = _rename_status(rename, language)
    if adversarial and row["parse_errors"] == 0:
        checks.extend(_adversarial(language, spec, extension, files))


def _signature(answer: dict[str, Any] | None) -> str:
    payload = (answer or {}).get("payload") or {}
    return json.dumps(
        {
            "names": sorted(set(listed_names(payload, "callers"))),
            "completeness": payload.get("completeness"),
            "verdict": payload.get("verdict"),
        },
        sort_keys=True,
    )


def _rename_status(answer: dict[str, Any], language: str) -> str:
    payload = answer.get("payload") or {}
    if answer.get("is_error") or payload.get("success") is False:
        code = payload.get("error_code") or payload.get("error_type") or "refused"
        return f"refused:{code}"
    text = answer.get("text") or ""
    if language != "python":
        return "accepted_non_python" if payload.get("success") is not False else "refused"
    return "mentions_lib" if "lib.py" in text else "no_lib_py"


def _markup(row: dict[str, Any], session: McpSession, spec: dict[str, Any], files: dict[str, str]) -> None:
    samples = []
    last = None
    for _ in range(6):
        last = _query(session, "search", {"action": "text", "query": spec["needle"], "output_format": "json"})
        samples.append(float(last["seconds"]))
    row["warm_p50_seconds"] = percentile(samples[1:], 0.50)
    row["warm_p95_seconds"] = percentile(samples[1:], 0.95)
    row["response_bytes"] = int((last or {}).get("bytes") or 0)
    row["baseline_bytes"] = _baseline_bytes(files, str(spec["needle"]))
    row["tokens_bytes_div_4"] = row["response_bytes"] / 4
    row["text_search_hit"] = search_hit(
        (last or {}).get("payload"), str(spec["needle"]), field="text"
    )
    row["symbol_search_hit"] = None
    row["callees_exact"] = None
    row["callers"] = micro([])
    row["dead_unused_listed"] = None
    row["dead_live_listed"] = None
    row["plan_rename"] = None
    row["bytes_per_correct_caller"] = None
    # 标记语言被问调用者时，不应当给出「完整」的调用者名单。
    probe = _query(session, "nav", {"action": "callers", "symbol": "helper", "output_format": "json"})
    completeness = ((probe.get("payload") or {}).get("completeness"))
    reported = listed_names(probe.get("payload"), "callers")
    lie = completeness == "complete" and bool(reported)
    row["markup_callers_completeness"] = completeness
    row["markup_callers_lie"] = lie


def _mixed() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="tsa-mixed-") as temporary:
        dest = Path(temporary)
        specs = all_specs()
        py = specs["python"]["files"]["lib"]
        (dest / "lib.py").write_text(str(py), encoding="utf-8")
        (dest / "lib.go").write_text(mixed_go_caller(), encoding="utf-8")
        run_index(PYTHON, dest, timeout=120)
        session = McpSession(PYTHON, dest)
        try:
            answer = _query(
                session,
                "nav",
                {"action": "callers", "symbol": "helper", "file_path": "lib.py", "output_format": "json"},
            )
        finally:
            session.close()
        reported = set(listed_names(answer.get("payload"), "callers"))
        completeness = (answer.get("payload") or {}).get("completeness")
        leaked = "other" in reported and completeness == "complete"
        return {
            "language": "python+go",
            "kind": "mixed_language_same_name",
            "pass": not leaked,
            "detail": f"completeness={completeness} reported={sorted(reported)}",
        }


def _commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description="多语言 TSA 评测")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--only", action="append", default=[])
    parser.add_argument("--skip-real", action="store_true")
    parser.add_argument("--skip-fixtures", action="store_true")
    parser.add_argument("--skip-adversarial", action="store_true")
    parser.add_argument("--warm", type=int, default=WARM)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    inventory = {row["language"]: row for row in build_inventory()["languages"]}
    plugins = PluginManager().get_all_plugins()
    document: dict[str, Any] = {
        "commit": _commit(),
        "machine": f"{platform.platform()} cpus={os_cpu()}",
        "python": platform.python_version(),
        "languages": [],
        "adversarial": [],
        "repos": [],
        "inventory_languages": sorted(inventory),
    }
    specs = all_specs()
    missing = sorted(set(inventory) - set(specs))
    if missing:
        raise SystemExit(f"fixtures missing languages: {missing}")
    if not args.skip_fixtures:
        for language in sorted(specs):
            if args.only and language not in args.only:
                continue
            print(f"FIXTURE {language}", flush=True)
            row, checks = evaluate_language(
                language,
                specs[language],
                plugin=plugins[language],
                tier=str(inventory[language]["tier"]),
                warm=args.warm,
                adversarial=not args.skip_adversarial and bool(specs[language].get("navigation")),
            )
            document["languages"].append(row)
            document["adversarial"].extend(checks)
            _flush(args.out, document)
        if not args.only and not args.skip_adversarial:
            print("FIXTURE mixed", flush=True)
            document["adversarial"].append(_mixed())
            _flush(args.out, document)
    if not args.skip_real and not args.only:
        manifest = load_manifest(ROOT / "corpus" / "real_world" / "manifest.json")
        projects = list(manifest["projects"]) + EXTRA_REPOS
        cache = ROOT / ".cache" / "tsa-real-world-corpus"
        extra_cache = ROOT / ".cache" / "multilang-eval-repos"
        for project in projects:
            print(f"REPO {project['id']}", flush=True)
            chosen = cache if (cache / str(project["id"])).exists() else extra_cache
            if project in EXTRA_REPOS:
                chosen = extra_cache
            document["repos"].append(evaluate_repo(project, cache=chosen, warm=7))
            _flush(args.out, document)
    _flush(args.out, document)
    print(f"WROTE {args.out / 'results.json'}", flush=True)
    return 0


def os_cpu() -> int:
    return int(__import__("os").cpu_count() or 1)


def _flush(out: Path, document: dict[str, Any]) -> None:
    (out / "results.json").write_text(
        json.dumps(document, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    (out / "scorecard.md").write_text(render(document), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
