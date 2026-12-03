"""把结果 JSON 收成一份按语言、按工具分栏的记分卡。"""

from __future__ import annotations

from typing import Any


def _num(value: Any, digits: int = 3) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _scaled(value: Any, factor: float) -> float | None:
    """缺测保持 None。0 是测到的值，不能和缺测写成同一个数。"""
    if value is None:
        return None
    return float(value) * factor


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.1f}%"


def render(document: dict[str, Any]) -> str:
    """生成 Markdown。缺测的格子留空，不把没跑的语言写成 0。"""
    lines = [
        "# TSA multi-language evaluation",
        "",
        f"- Commit: `{document.get('commit')}`",
        f"- Machine: {document.get('machine')}",
        f"- Python: {document.get('python')}",
        "- Token estimate: response bytes / 4 (tokens_bytes_div_4), not a tokenizer count.",
        "",
        "## Fixture scorecard",
        "",
        "| Language | Tier | Cold index s | RSS MiB | Warm p50 ms | Warm p95 ms | Precision | Recall | Trust | Lies | Claims | Exact | Silent wrong | Resp bytes | Grep+read bytes | Bytes / correct caller |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in document.get("languages") or []:
        callers = row.get("callers") or {}
        lines.append(
            "| "
            + " | ".join(
                [
                    str(row.get("language")),
                    str(row.get("tier")),
                    _num(row.get("cold_index_seconds")),
                    _num(_scaled(row.get("index_rss_bytes"), 1 / (1024 * 1024)), 1),
                    _num(_scaled(row.get("warm_p50_seconds"), 1000), 1),
                    _num(_scaled(row.get("warm_p95_seconds"), 1000), 1),
                    _pct(callers.get("precision")),
                    _pct(callers.get("recall")),
                    _pct(callers.get("trust_score")),
                    str(callers.get("lies", "—")),
                    str(callers.get("complete_claims", "—")),
                    str(callers.get("exact_queries", "—")),
                    str(callers.get("silent_wrongs", "—")),
                    str(row.get("response_bytes", "—")),
                    str(row.get("baseline_bytes", "—")),
                    _num(row.get("bytes_per_correct_caller"), 1),
                ]
            )
            + " |"
        )
    lines.extend(["", "## Other tools on the same fixtures", ""])
    lines.append(
        "| Language | Callees exact | Symbol search | Text search | Dead: unused listed | Dead: live listed | Plan rename | Parse errors |"
    )
    lines.append("|---|---|---|---|---|---|---|---|")
    for row in document.get("languages") or []:
        lines.append(
            "| {language} | {callees} | {symbol} | {text} | {dead_unused} | {dead_live} | {rename} | {parse} |".format(
                language=row.get("language"),
                callees=row.get("callees_exact"),
                symbol=row.get("symbol_search_hit"),
                text=row.get("text_search_hit"),
                dead_unused=row.get("dead_unused_listed"),
                dead_live=row.get("dead_live_listed"),
                rename=row.get("plan_rename"),
                parse=row.get("parse_errors"),
            )
        )
    lines.extend(["", "## Adversarial", ""])
    lines.append("| Language | Check | Pass | Detail |")
    lines.append("|---|---|---|---|")
    for row in document.get("adversarial") or []:
        lines.append(
            f"| {row.get('language')} | {row.get('kind')} | {row.get('pass')} | {row.get('detail', '')} |"
        )
    lines.extend(
        [
            "",
            "## Pinned repositories",
            "",
            "Agreement is one intra-file function against an independent regex scan. "
            "A caller in another file stays in `unverified_extra`. "
            "`confirmed_misses` counts names that scan found when TSA said `complete` and left them out. "
            "A line is a confirmed false caller only when the reported line and the next 40 lines do not contain the call.",
            "",
        ]
    )
    lines.append(
        "| Repo | Language | Commit | Cold index s | RSS MiB | Warm p50 ms | Agreement | Confirmed misses | Confirmed false callers | Resp bytes |"
    )
    lines.append("|---|---|---|---:|---:|---:|---|---:|---:|---:|")
    for row in document.get("repos") or []:
        lines.append(
            "| {id} | {language} | `{commit}` | {seconds} | {rss} | {p50} | {agreement} | {misses} | {false} | {bytes} |".format(
                id=row.get("id"),
                language=row.get("language"),
                commit=str(row.get("commit", ""))[:12],
                seconds=_num(row.get("cold_index_seconds")),
                rss=_num(_scaled(row.get("index_rss_bytes"), 1 / (1024 * 1024)), 1),
                p50=_num(_scaled(row.get("warm_p50_seconds"), 1000), 1),
                agreement=row.get("agreement"),
                misses=row.get("confirmed_misses"),
                false=row.get("confirmed_false_callers"),
                bytes=row.get("response_bytes"),
            )
        )
    lines.append("")
    return "\n".join(lines)
