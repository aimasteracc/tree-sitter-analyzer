"""Source-analysis, health, change, and dependency argument groups."""

from __future__ import annotations

import argparse

from ...constants import EDIT_KINDS
from ...indexing_limits import parse_index_max_files
from ._analysis_codegraph import _add_mcp_codegraph_map_options
from ._analysis_graph_nav import _add_mcp_graph_nav_options


def _add_analysis_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--capabilities",
        nargs="?",
        const="",
        default=None,
        metavar="ACTION",
        help=(
            "Machine-readable planning manifest: every facade action with its "
            "tier (instant/indexed), preconditions, cost class and a minimal "
            "example (JSON; see tree_sitter_analyzer/capabilities.py). Pass "
            "FACADE.ACTION (e.g. nav.callers) to preflight one action: same "
            "entry plus whether its precondition is currently met."
        ),
    )
    """Add source-analysis options."""
    parser.add_argument(
        "--advanced", action="store_true", help="Use advanced analysis features"
    )
    parser.add_argument(
        "--summary",
        nargs="?",
        const="classes,methods",
        help="Display summary of specified element types (default: classes,methods)",
    )
    parser.add_argument(
        "--structure",
        action="store_true",
        help=(
            "Output detailed structure information in JSON format. "
            "For the richer MCP-equivalent outline schema (nested methods under "
            "classes, params, return_type, is_constructor, is_static, extends, "
            "implements), use --outline FILE instead."
        ),
    )
    parser.add_argument(
        "--statistics",
        action="store_true",
        help="Display only statistical information (requires --query-key or --advanced)",
    )
    parser.add_argument(
        "--language",
        help="Explicitly specify language (auto-detected from extension if omitted)",
    )


def _add_mcp_health_options(parser: argparse.ArgumentParser) -> None:
    """Add project and file health MCP mirror flags."""
    parser.add_argument(
        "--check-scale",
        metavar="FILE",
        help=(
            "Structural metrics for a single file: line count, method/class/"
            "field/import counts, complexity estimate. "
            "Use this FIRST when sizing an unknown file (health action=scale parity)."
        ),
    )
    parser.add_argument(
        "--file-health",
        action="store_true",
        help="Score a single file's health (A-F grade, 7 dimensions, signal, smells)",
    )
    parser.add_argument(
        "--project-health",
        action="store_true",
        help="Score project files up to the default 500-file scan budget: grade distribution, worst files, refactoring targets",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=30,
        help="Project health: maximum detailed files to include (default: 30)",
    )
    parser.add_argument(
        "--project-health-scan-max-files",
        type=int,
        default=500,
        help=(
            "Max source files --project-health scores when no AST index exists "
            "(default: 500). Raising it is not time-bounded"
        ),
    )
    parser.add_argument(
        "--overview",
        action="store_true",
        help="Project portrait: language distribution, file counts, health summary",
    )
    # RFC-0027 §L7: CLI parity for project action=card.
    parser.add_argument(
        "--project-card",
        action="store_true",
        dest="project_card",
        help=(
            "Project card: purpose from the README, top code languages, entry "
            "points, key config files, and per-module descriptions of the "
            "top-level structure. Persistent — built once, recalled instantly. "
            "CLI parity for: project action=card."
        ),
    )
    # RFC-0027 §L8: CLI parity for health action=refactor_queue.
    parser.add_argument(
        "--refactor-queue",
        action="store_true",
        dest="refactor_queue",
        help=(
            "Top-N prioritized refactor queue ranked by "
            "(1 - health/100) * log(1 + churn_30d) * (dead_ratio + 0.1). "
            "Each row carries grade, weakest dimension, churn, dead symbols "
            "and a concrete action. Reports CHURN_UNAVAILABLE rather than a "
            "queue of zeros when the AST index has no churn. "
            "CLI parity for: health action=refactor_queue."
        ),
    )
    parser.add_argument(
        "--refactor-queue-top-n",
        type=int,
        default=5,
        metavar="N",
        help="Number of rows for --refactor-queue (default: 5, max: 50).",
    )
    parser.add_argument(
        "--safe-to-edit",
        action="store_true",
        help="Edit risk assessment: risk level, downstream deps, test proximity",
    )
    parser.add_argument(
        "--edit-type",
        default="refactor",
        choices=list(EDIT_KINDS),
        help="Planned edit type for --safe-to-edit risk scoring (default: refactor)",
    )


def _add_mcp_hotspot_options(parser: argparse.ArgumentParser) -> None:
    """Add --hotspot and related flags (RFC-0028)."""
    parser.add_argument(
        "--hotspot",
        action="store_true",
        dest="hotspot",
        help=(
            "Rank files by hotspot_score = Ca x MaxCC. "
            "Identifies files that are both highly coupled (many dependents) "
            "and structurally complex — the highest-value refactoring targets."
        ),
    )
    parser.add_argument(
        "--hotspot-top-n",
        type=int,
        default=20,
        dest="hotspot_top_n",
        metavar="N",
        help="Limit ranking to top N files before pagination (default: 20, max: 200)",
    )
    parser.add_argument(
        "--hotspot-show-alias-diff",
        action="store_true",
        dest="hotspot_show_alias_diff",
        help="Include alias_gap_summary showing files where ca_alias > ca_raw",
    )
    parser.add_argument(
        "--trace-from",
        metavar="ENTRY_PATH",
        dest="trace_from",
        default=None,
        help=(
            "--hotspot: restrict scoring to files reachable via BFS from ENTRY_PATH. "
            "Combine with --depth to control traversal depth (default: 3, max: 5)."
        ),
    )
    parser.add_argument(
        "--depth",
        type=int,
        default=3,
        dest="depth",
        help="BFS depth for --trace-from (default: 3, capped at 5)",
    )
    parser.add_argument(
        "--page",
        type=int,
        default=1,
        dest="page",
        help="Pagination: 1-indexed page number (default: 1)",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=20,
        dest="page_size",
        help="Pagination: results per page (default: 20, max: 100)",
    )


def _add_mcp_change_options(parser: argparse.ArgumentParser) -> None:
    """Add change-impact MCP mirror flags."""
    parser.add_argument(
        "--change-impact",
        action="store_true",
        help="Analyze git diff impact: affected files, tests to run, risk level",
    )
    parser.add_argument(
        "--change-impact-mode",
        default="diff",
        choices=["diff", "staged", "branch", "pr"],
        help="Change-impact source: diff=unstaged, staged=index, branch=HEAD~1..HEAD, pr=from GitHub PR",
    )
    parser.add_argument(
        "--pr-url",
        default="",
        metavar="URL",
        help="GitHub PR URL for change-impact analysis (e.g. https://github.com/owner/repo/pull/123)",
    )
    parser.add_argument(
        "--change-impact-scope",
        nargs="+",
        default=[],
        metavar="PATH",
        help="Limit --change-impact to one or more pathspecs for the current edit queue",
    )
    parser.add_argument(
        "--change-impact-scope-mode",
        default="report",
        choices=["report", "strict"],
        help=(
            "How out-of-scope dirty files are surfaced with "
            "--change-impact-scope: report=list them (default), "
            "strict=mute the list so a large dirty worktree cannot bury the "
            "scoped result (an honest count is still kept)"
        ),
    )
    parser.add_argument(
        "--change-impact-resource-profile",
        default="default",
        choices=["default", "local_low_impact"],
        help=(
            "Verification command resource profile: default preserves existing "
            "commands; local_low_impact emits nice/xdist-capped local pytest "
            "commands and keeps the original CI command separate"
        ),
    )
    parser.add_argument(
        "--change-impact-no-tests",
        dest="change_impact_include_tests",
        action="store_false",
        default=True,
        help="Skip related test discovery for --change-impact",
    )
    parser.add_argument(
        "--agent-summary-only",
        action="store_true",
        default=True,
        help=(
            "For --change-impact only (requires --change-impact): output only "
            "the compact agent decision surface (now the DEFAULT — pass "
            "--change-impact-full to opt out of trimming)."
        ),
    )
    parser.add_argument(
        "--change-impact-full",
        action="store_true",
        default=False,
        help=(
            "Emit the full --change-impact envelope (default since "
            "v1.12: trimmed agent-summary). Its detail lists are summarized "
            "to counts plus the top most-impacted items; add "
            "--change-impact-include-details for the complete lists (#1617)."
        ),
    )
    parser.add_argument(
        "--change-impact-include-details",
        action="store_true",
        default=False,
        help=(
            "Emit the full --change-impact envelope with the complete "
            "call_graph_impact / affected_symbols / changed_symbols / "
            "affected_files lists, test_reasons for each recommendation, "
            "and every command field (implies "
            "--change-impact-full)."
        ),
    )
    parser.add_argument(
        "--change-impact-fail-on-risk",
        nargs="?",
        const="review",
        default=None,
        metavar="THRESHOLD",
        choices=["review", "caution", "unsafe"],
        help=(
            "Exit 1 when change-impact verdict reaches THRESHOLD or higher "
            "(review | caution | unsafe). Omitting THRESHOLD defaults to "
            "review. Does not change the output — only the exit code."
        ),
    )


def _add_mcp_analysis_options(parser: argparse.ArgumentParser) -> None:
    """Add dependency, refactor, and context MCP mirror flags."""
    parser.add_argument(
        "--parser-readiness",
        action="store_true",
        help="Advise next language parser/plugin work from local parser readiness signals",
    )
    parser.add_argument(
        "--parser-readiness-language",
        help="Language to inspect for --parser-readiness (also accepts parser-readiness LANGUAGE)",
    )
    parser.add_argument(
        "--parser-readiness-include-supported",
        action="store_true",
        help="Include already supported languages in --parser-readiness output",
    )
    parser.add_argument(
        "--dependencies",
        nargs="?",
        const="summary",
        choices=["summary", "file_deps", "blast_radius", "cycles", "full"],
        help=(
            "Dependency graph analysis "
            "(summary, file_deps, blast_radius, cycles; full aliases summary)"
        ),
    )
    parser.add_argument(
        "--refactor",
        action="store_true",
        help="Refactoring suggestions: extraction plans with line ranges",
    )
    # RFC-0027 §L8: CLI parity for edit action=plan_rename. Preview-only —
    # there is deliberately no --apply companion flag.
    parser.add_argument(
        "--verify-plan",
        metavar="DESCRIPTOR",
        help="Rebuild and execute a bound verification plan (edit action=verify).",
    )
    parser.add_argument(
        "--plan-rename",
        metavar="SYMBOL",
        help=(
            "Minimal edit set for renaming SYMBOL project-wide: every "
            "definition and reference site an AST-aware rename would touch. "
            "PREVIEW ONLY — never writes. Requires --plan-rename-to. "
            "CLI parity for: edit action=plan_rename."
        ),
    )
    parser.add_argument(
        "--plan-rename-to",
        metavar="NEW_NAME",
        help="The proposed new name for --plan-rename.",
    )
    parser.add_argument(
        "--outline",
        nargs="?",
        const="__POSITIONAL__",
        metavar="FILE",
        help=(
            "Rich MCP-equivalent outline for FILE: nested methods under classes "
            "with params, return_type, is_constructor, is_static, extends, "
            "implements, and honest-truncation fields. "
            "JSON to stdout; exit 0 on success, 1 on error. "
            "(structure action=structure parity with the full MCP schema)"
        ),
    )
    parser.add_argument(
        "--outline-listed-cap",
        type=int,
        default=50,
        metavar="N",
        help=(
            "Maximum number of classes (and top-level functions) to list in "
            "--outline output (default: 50). Pre-cap totals are always present."
        ),
    )
    parser.add_argument(
        "--smart-context",
        action="store_true",
        help="One-call file profile: health, exports, structure, deps, edit risk",
    )
    parser.add_argument(
        "--symbol-lineage",
        metavar="SYMBOL",
        help="Trace symbol lineage: definitions, callers, downstream impact, risk",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=3,
        help="Max dependency graph depth for --symbol-lineage (1-5, default: 3)",
    )
    parser.add_argument(
        "--code-patterns",
        action="store_true",
        help="Detect anti-patterns, code smells, and security issues in a file",
    )
    # Pulse API / TQL / semantic — nervous-system PR facade-action CLI parity.
    parser.add_argument(
        "--pulse",
        metavar="SYMBOL",
        type=str,
        help=(
            "1-query complete context for one symbol: callers, callees, git "
            "heat, imports, siblings, comments. Requires a file path "
            "positional argument. CLI parity for: nav action=pulse."
        ),
    )
    parser.add_argument(
        "--pulse-batch",
        metavar="TARGETS_JSON",
        type=str,
        help=(
            "action=pulse for multiple {file, symbol} targets in one call. "
            "TARGETS_JSON is a JSON array of {file, symbol} objects. "
            "CLI parity for: nav action=pulse_batch."
        ),
    )
    parser.add_argument(
        "--project-schema",
        action="store_true",
        help=(
            "Index statistics: languages, symbol count, edge count, index "
            "age, available pulse fields, Hyphae pseudo-classes. "
            "CLI parity for: index action=schema."
        ),
    )
    parser.add_argument(
        "--tql-schema",
        action="store_true",
        help=(
            "Full TQL (Temporal Query Language / extended Hyphae) DSL "
            "reference. CLI parity for: search action=tql_schema."
        ),
    )
    parser.add_argument(
        "--tql",
        metavar="SELECTOR",
        type=str,
        help=(
            "Execute a TQL (extended Hyphae) selector over the indexed "
            "symbol graph. CLI parity for: search action=tql_execute."
        ),
    )
    # RFC-0041: unified, evidence-carrying query language.
    parser.add_argument(
        "--uql",
        metavar="QUERY",
        type=str,
        help=(
            "Unified query (RFC-0041): select -> relate (callers/tests/impact/"
            "callees) -> filter -> take in one call, with per-stage "
            "completeness, e.g. \"symbol('parse').callers().tests()\". "
            "CLI parity for: search action=uql."
        ),
    )
    parser.add_argument(
        "--uql-limit",
        metavar="N",
        type=int,
        default=50,
        help="Rows per page for --uql (1-500, default 50).",
    )
    parser.add_argument(
        "--uql-cursor",
        metavar="CURSOR",
        type=str,
        default=None,
        help="page.next_cursor from a previous --uql page of the same query.",
    )
    parser.add_argument(
        "--uql-detail",
        choices=["compact", "full"],
        default="compact",
        help="--uql output detail: compact (default) or full (rows + provenance).",
    )
    parser.add_argument(
        "--semantic-neighbors",
        metavar="QUERY",
        type=str,
        help=(
            "Find symbols semantically similar to a natural-language query "
            "via vector embeddings. CLI parity for: search action=semantic."
        ),
    )
    parser.add_argument(
        "--call-graph",
        nargs="?",
        const="summary",
        choices=["summary", "callers", "callees", "chain", "all_functions"],
        help="Function-level call graph analysis (CodeGraph parity)",
    )
    parser.add_argument(
        "--call-graph-function",
        help="Target function name for --call-graph callers/callees/chain modes",
    )
    parser.add_argument(
        "--call-graph-file",
        help="File path to disambiguate for --call-graph",
    )
    parser.add_argument(
        "--call-graph-depth",
        type=int,
        default=5,
        help="Max depth for --call-graph chain mode (default: 5)",
    )
    parser.add_argument(
        "--ast-cache",
        action="store_true",
        help="Pre-indexed AST cache (CodeGraph parity). Index project for instant re-analysis",
    )
    parser.add_argument(
        "--ast-cache-mode",
        choices=[
            "index",
            "lookup",
            "search",
            "sync",
            "changes",
            "watch_start",
            "watch_stop",
            "watch_status",
            "stats",
            "invalidate",
        ],
        default="stats",
        help="AST cache operation mode (default: stats)",
    )
    parser.add_argument(
        "--ast-cache-query",
        help="Symbol search query for --ast-cache search mode",
    )
    parser.add_argument(
        "--ast-cache-language",
        help="Language filter for --ast-cache search mode",
    )
    parser.add_argument(
        "--ast-cache-max-files",
        type=parse_index_max_files,
        default=20_000,
        help=(
            "Positive max files to index or sync with --ast-cache; "
            "zero is invalid (default: 20000)"
        ),
    )
    parser.add_argument(
        "--ast-cache-force",
        action="store_true",
        help="Force full re-index with --ast-cache",
    )
    parser.add_argument(
        "--ast-cache-include-activation",
        action="store_true",
        help=(
            "Compute temporal git activation during project indexing "
            "(slower; default keeps warm-cache indexing fast)"
        ),
    )
    parser.add_argument(
        "--ast-cache-include-details",
        action="store_true",
        help=(
            "List every per-file detail for --ast-cache index, including "
            "unchanged files (default: counts + at most 50 changed/errored files)"
        ),
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help=(
            "Run the file watcher for auto-sync until Ctrl-C (shortcut for "
            "--ast-cache --ast-cache-mode watch_start)"
        ),
    )
    parser.add_argument(
        "--watch-poll-interval",
        type=float,
        default=5.0,
        help="Poll interval in seconds for --watch (default: 5.0)",
    )
    parser.add_argument(
        "--watch-backend",
        choices=["poll", "watchdog"],
        default="poll",
        help="File watcher backend for --watch (default: poll)",
    )
    # Feature 4 (Homeostasis) — health-grade watching daemon. Reuses the
    # --watch infra but fires alerts when a file's grade drops or crosses
    # below threshold instead of just re-indexing.
    parser.add_argument(
        "--watch-health",
        action="store_true",
        help="Start a daemon that watches health grades and alerts on degradation",
    )
    parser.add_argument(
        "--threshold-grade",
        choices=["A", "B", "C", "D", "F"],
        default="C",
        help="Alert threshold grade for --watch-health (default: C)",
    )
    parser.add_argument(
        "--watch-interval",
        type=int,
        default=300,
        help="Polling interval in seconds for --watch-health (default: 300)",
    )
    parser.add_argument(
        "--watch-debounce",
        type=float,
        default=5.0,
        help="Debounce window in seconds for --watch-health (default: 5)",
    )
    parser.add_argument(
        "--notify-channel",
        default="stdout",
        help="Comma-separated alert channels: stdout|file|webhook (default: stdout)",
    )
    parser.add_argument(
        "--notify-file",
        type=str,
        default=None,
        help="JSONL log path when --notify-channel includes 'file'",
    )
    parser.add_argument(
        "--notify-webhook",
        type=str,
        default=None,
        help="Webhook URL when --notify-channel includes 'webhook' (post-MVP)",
    )
    parser.add_argument(
        "--on-degradation",
        type=str,
        default=None,
        help="Shell-command template fired on grade drop; tokens: {file} {grade} {previous_grade} {delta_score} {recommendation} {timestamp_iso}",
    )
    parser.add_argument(
        "--watch-cooldown",
        type=float,
        default=120.0,
        help="Per-file cooldown seconds between alerts for --watch-health (default: 120)",
    )
    parser.add_argument(
        "--history-keep",
        type=int,
        default=50,
        help="Number of history entries kept per file in health_score_history (default: 50)",
    )
    parser.add_argument(
        "--min-grade",
        default="D",
        choices=["A", "B", "C", "D", "F"],
        help="Minimum grade for --project-health detail list (default: D)",
    )
    parser.add_argument(
        "--rename", metavar="SYMBOL", help="Preview an AST-aware symbol rename"
    )
    parser.add_argument(
        "--rename-new-name", metavar="NAME", help="Replacement name for --rename"
    )
    parser.add_argument(
        "--rename-mode",
        choices=["preview", "apply"],
        default="preview",
        help="Rename mode (default: preview; apply writes files)",
    )
    parser.add_argument(
        "--unreachable-code", action="store_true", help="Detect unreachable statements"
    )
    parser.add_argument(
        "--unreachable-code-mode", choices=["file", "project"], default="file"
    )
    parser.add_argument("--unreachable-code-include-tests", action="store_true")
    parser.add_argument("--unreachable-code-max-files", type=int, default=500)
    parser.add_argument(
        "--detect-middleware",
        action="store_true",
        help="Detect middleware and interceptor chains",
    )
    parser.add_argument(
        "--detect-middleware-mode", choices=["all", "summary", "lookup"], default="all"
    )
    parser.add_argument(
        "--detect-middleware-url-prefix", help="URL prefix for middleware lookup"
    )
    parser.add_argument(
        "--detect-middleware-framework",
        choices=["all", "flask", "django", "fastapi", "express", "spring"],
        default="all",
    )
    parser.add_argument(
        "--detect-routes",
        action="store_true",
        help="Detect HTTP routes (Flask, Django, FastAPI, Express, Spring) — CodeGraph parity",
    )
    parser.add_argument(
        "--detect-routes-mode",
        choices=["all", "summary", "lookup", "prefix", "file"],
        default="summary",
        help="Mode for --detect-routes (default: summary)",
    )
    parser.add_argument(
        "--detect-routes-url",
        help="URL or prefix for --detect-routes lookup/prefix modes",
    )
    parser.add_argument(
        "--detect-routes-file",
        help="File path for --detect-routes file mode",
    )
    parser.add_argument(
        "--detect-routes-framework",
        choices=["flask", "django", "fastapi", "express", "spring", "all"],
        default="all",
        help="Framework filter for --detect-routes (default: all)",
    )
    parser.add_argument(
        "--ast-diff",
        action="store_true",
        help="Structural AST diff — tree-level code change understanding",
    )
    parser.add_argument(
        "--ast-diff-mode",
        choices=["diff_files", "diff_strings", "diff_git"],
        default="diff_files",
        help="AST diff mode (default: diff_files)",
    )
    parser.add_argument(
        "--ast-diff-old-file",
        help="Path to old file version for --ast-diff diff_files mode",
    )
    parser.add_argument(
        "--ast-diff-new-file",
        help="Path to new file version for --ast-diff diff_files mode",
    )
    parser.add_argument(
        "--ast-diff-old-source",
        help="Old source code string for --ast-diff diff_strings mode",
    )
    parser.add_argument(
        "--ast-diff-new-source",
        help="New source code string for --ast-diff diff_strings mode",
    )
    parser.add_argument(
        "--ast-diff-file",
        help="File path for --ast-diff diff_git mode",
    )
    parser.add_argument(
        "--ast-diff-old-ref",
        default="HEAD~1",
        help="Old git ref for --ast-diff diff_git mode (default: HEAD~1)",
    )
    parser.add_argument(
        "--ast-diff-new-ref",
        default="HEAD",
        help="New git ref for --ast-diff diff_git mode (default: HEAD)",
    )
    parser.add_argument(
        "--ast-diff-language",
        help="Language override for --ast-diff (auto-detected from file extension if omitted)",
    )
    parser.add_argument(
        "--ast-diff-include-bodies",
        action="store_true",
        default=False,
        help=(
            "Include full recursive AST children in each hunk node. "
            "Off by default (compact summaries only). "
            "A 32 KB budget is enforced; excess triggers children_truncated flag."
        ),
    )
    # AST-path, codegraph-navigate/explore/query, callers, call-path, import-graph,
    # dead-code, doc-sync, symbol-search, code-similarity —
    # extracted to _analysis_graph_nav.py to keep this file under 500 lines.
    _add_mcp_graph_nav_options(parser)
    # Sitemap, xref, complexity, symbol-search, class-hierarchy, visualize, UML —
    # extracted to _analysis_codegraph.py to keep this file under 500 lines.
    _add_mcp_codegraph_map_options(parser)
