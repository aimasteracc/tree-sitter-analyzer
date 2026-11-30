#!/usr/bin/env python3
"""``nav`` facade — Wave B consolidation of code-navigation inner tools.

Folds eight navigation capabilities (plus two scope-discriminated actions)
behind one ``action`` parameter:

============  =============================================  ==========================
action        inner / route                                  scope/notes
============  =============================================  ==========================
navigate      ``codegraph_navigate``                         symbol go-to-definition
call_path     ``codegraph_call_path``                        BFS path between functions
xref          ``codegraph_xref``                             cross-reference lookup
resolve       ``codegraph_resolve``                          symbol resolver
lineage       ``symbol_lineage``                             class/function lineage
impact        ``codegraph_impact``                           blast-radius / risk
trace         ``trace_impact``                               impact trace
test_map      BESPOKE — RFC-0014 Phase B                    test-file callers of symbol
co_change     BESPOKE — RFC-0014 Phase C                    git-history co-change coupling
callers       BESPOKE — scope=point → callers_tool (R4)     point = direct callers
              BESPOKE — scope=graph → call_graph mode=callers
callees       BESPOKE — scope=point → callees_tool (R4)     point = direct callees
              BESPOKE — scope=graph → call_graph mode=callees
============  =============================================  ==========================

R4 (PRD §0 Errata): ``callers``/``callees`` are scope-discriminated.
  - ``scope=point`` (default) → ``codegraph_callers``/``codegraph_callees`` for
    direct 1-hop lookup (fast, ``function_name`` required).
  - ``scope=graph`` → ``codegraph_call_graph mode=callers|callees`` for full
    traversal (BFS, ``function_name`` required for callers/callees modes).

Both callers/callees closures read ``scope`` BEFORE the framework strips it,
and they are registered via ``register_bespoke_inner`` (G3) so project-root
rebinds propagate correctly.

R3: ``symbol`` → ``function_name`` normalization is applied automatically by
``FacadeTool._project_args`` for action_map routes, and defensively by
``FacadeTool._clean_bespoke_args`` for bespoke routes — so callers passing
``symbol=`` instead of ``function_name=`` are handled transparently.

All nav actions are read-only; a single honest ``readOnlyHint=True`` is valid
(unlike ``edit``/``project`` facades that span mutating actions).
"""

from __future__ import annotations

from typing import Any

from ... import read_existing_access as read_access
from ...call_graph_binding import RefIdentity, ref_identity
from ...constants import JS_TS_MODULE_EXTS
from ...module_scope_caller import is_module_caller
from . import callers_compact, callers_confidence
from .facade_tool import FacadeTool
from .nav_facade_help import (
    CALLERS_POINT_KEYS,
    CONTEXT_KEYS,
    GRAPH_RELATION_KEYS,
    POINT_RELATION_KEYS,
    register_nav_help_schemas,
)
from .nav_uql_hints import (
    CallerFollowUps,
    append_next_step,
    hint_after_callers,
    hint_after_test_map,
)

# RFC-0014 Phase B: cap for test_map test_functions list (matches _MAX_LISTED).
_MAX_TEST_MAP = 50


def _is_pytest_collectible(name: str) -> bool:
    """Return True only for pytest-collectible function/method names.

    pytest collects functions and methods whose name starts with ``test_``
    (case-sensitive). Private helpers (``_run``, ``_helper``, etc.) and
    non-prefixed utilities are not collected by pytest even when they appear
    inside test files.

    This filter is intentionally narrow: ``name.startswith("test_")`` is the
    exact rule pytest uses for both module-level functions and class methods.
    """
    return name.startswith("test_")


def _is_python_file(file_path: str) -> bool:
    """True for Python source files (where the pytest ``test_`` rule applies)."""
    return file_path.endswith(".py")


def _is_go_test_func(name: str) -> bool:
    """True for Go test entry points: ``TestXxx``/``BenchmarkXxx``/``ExampleXxx``/``FuzzXxx``.

    ``go test`` runs only top-level functions whose name starts with one of
    these four prefixes followed by an uppercase letter (or nothing, e.g.
    ``Example``). A bare ``Test`` with no suffix is also valid. Helpers like
    ``setupServer`` are NOT run directly by ``go test`` and must walk up.
    """
    for prefix in ("Test", "Benchmark", "Example", "Fuzz"):
        if name.startswith(prefix):
            rest = name[len(prefix) :]
            # ``TestFoo`` (uppercase suffix) or bare ``Test``/``Example`` are
            # collected; ``Testing``-style lowercase suffixes are not test funcs
            # per the gotest convention (suffix must start uppercase or be empty).
            if rest == "" or rest[0].isupper() or not rest[0].isalpha():
                return True
    return False


def _is_js_test_func(name: str) -> bool:
    """Heuristic for JS/TS test functions inside a test file.

    JS/TS test runners (jest/vitest/mocha) register cases via ``test(...)`` /
    ``it(...)`` callbacks whose recorded name is the spec description (e.g.
    ``renders correctly``) rather than a function identifier. The call graph
    surfaces those descriptions as the caller ``name``. We treat any name that
    is NOT a plain private-helper identifier as a test entry point: i.e. accept
    unless it looks like a bare ``_helper``/``camelCaseHelper`` identifier.
    A name containing whitespace is a spec description → always a test.
    """
    if " " in name:
        return True
    # ``test``/``it``/``should``/``when`` prefixed identifiers are test-like.
    lowered = name.lower()
    if lowered.startswith(("test", "it", "should", "when", "describe")):
        return True
    # A bare identifier (e.g. ``setup``, ``_helper``, ``mountComponent``) is a
    # helper, not a test entry point → defer to the walk-up.
    return False


def _is_java_test_method(name: str) -> bool:
    """Heuristic for JUnit test methods (annotation-based, no name rule).

    JUnit identifies tests by the ``@Test`` annotation, not by name, so there
    is no reliable name convention. We accept the common BDD-style prefixes
    (``test*``/``should*``/``when*``) AND any other public (non-underscore)
    method as a reasonable heuristic — JUnit test methods are public and the
    call graph only surfaces methods physically inside the test file. A private
    helper (leading underscore — rare in Java but possible in generated code)
    defers to the walk-up.

    NOTE (lead, correct if wrong): chose "accept any public method" over a
    strict prefix list because @Test names are arbitrary (``shouldHandleFoo``,
    ``rendersOnInit``); a strict list would drop valid tests. Underscore-leading
    names are the only ones treated as helpers.
    """
    return not name.startswith("_")


def _is_collectible_caller(file_path: str, name: str, language: str = "") -> bool:
    """Decide whether a test-file caller is an accepted test entry point.

    The pytest ``test_`` name rule is Python-specific. Other languages use
    different conventions, so applying the pytest filter to them drops valid
    cross-language test callers — but accepting EVERY function in a non-Python
    test file over-accepts helpers (e.g. a Go ``setupServer`` that ``go test``
    never runs directly), bypassing the 1-hop walk-up (Bug #807 follow-up).

    Per-language convention:
      - Python: pytest ``test_`` prefix (module funcs and methods).
      - Go: ``TestXxx``/``BenchmarkXxx``/``ExampleXxx``/``FuzzXxx``.
      - JS/TS: spec descriptions / ``test``/``it``/``should``/``when`` names.
      - Java/JUnit: any public (non-underscore) method (annotation-based).
      - Unknown language: accept (no convention to apply).

    A caller that does NOT match its language convention is treated as a
    non-collectible helper, so the caller code applies the SAME 1-hop walk-up
    used for Python helpers to find the convention-matching test above it.

    #1622：``<module>`` 伪调用方是测试文件的模块作用域调用点，导入（收集）该
    文件时就会执行，因此运行该文件的任何测试都覆盖它——视为可收集的入口。
    """
    if is_module_caller(name):
        return True
    if _is_python_file(file_path):
        return _is_pytest_collectible(name)
    lang = (language or "").lower()
    if lang == "go" or file_path.endswith(".go"):
        return _is_go_test_func(name)
    if lang in ("javascript", "typescript", "js", "ts", "jsx", "tsx") or (
        file_path.endswith(JS_TS_MODULE_EXTS)
    ):
        return _is_js_test_func(name)
    if lang == "java" or file_path.endswith(".java"):
        return _is_java_test_method(name)
    # Unknown language with no recognised convention → accept the caller.
    return True


def _callers_arg_error(
    answer_format: Any, include_unconfirmed: Any, order: Any
) -> dict[str, Any] | None:
    """#1853 / #1854: the first invalid presentation argument of action=callers."""
    return (
        callers_compact.invalid_format(answer_format)
        or callers_compact.invalid_include_unconfirmed(include_unconfirmed)
        or (None if order is None else callers_confidence.invalid_order(order))
    )


def _test_map_next_step(
    test_files: list[str],
    *,
    listed_function_count: int,
    unique_function_count: int,
    truncated: bool,
    project_root: str | None = None,
) -> str:
    """Build an honest next step for ``nav action=test_map``.

    The result carries every test file but caps ``test_functions``. Recommend
    per-file pytest runs so agents do not mistake a capped function preview for
    the complete verification surface. Maven/Gradle 项目改用构建文件对应的命令，
    不再写 pytest（#1999）。
    """
    from .utils.verification_command import (
        agent_test_command,
        detect_default_test_command,
    )

    if detect_default_test_command(project_root).runner == "pytest":
        return _pytest_test_map_next_step(
            test_files,
            listed_function_count=listed_function_count,
            unique_function_count=unique_function_count,
            truncated=truncated,
        )

    command = agent_test_command(project_root)
    if not test_files:
        return (
            "No test coverage found via call-graph edges. "
            f"Consider running {command} to detect coverage."
        )
    if truncated:
        return (
            f"Run tests: {command}. Listed {listed_function_count} of "
            f"{unique_function_count} test function(s); test_files contains the "
            "complete file-level surface."
        )
    return f"Run tests: {command}. Covers {unique_function_count} test function(s)."


def _pytest_test_map_next_step(
    test_files: list[str],
    *,
    listed_function_count: int,
    unique_function_count: int,
    truncated: bool,
) -> str:
    """Python 项目保持逐文件 pytest 提示。"""
    if not test_files:
        return (
            "No test coverage found via call-graph edges. "
            "Consider running pytest --cov to detect coverage."
        )

    command = f"pytest {' '.join(test_files)}"
    if truncated:
        return (
            f"Run per-file tests: {command}. Listed {listed_function_count} of "
            f"{unique_function_count} test function(s); test_files contains the "
            "complete file-level surface."
        )
    return (
        f"Run per-file tests: {command}. Covers {unique_function_count} "
        "test function(s)."
    )


_NAV_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_NAV_DESCRIPTION = (
    "Code-intelligence (codegraph-compatible) navigation facade "
    "(multi-hop: search action=uql). "
    "Covers codegraph_navigate, codegraph_callers, codegraph_callees, "
    "codegraph_call_path, codegraph_xref, codegraph_impact, codegraph_context, "
    "codegraph_trace, and symbol lineage/resolve in one tool. "
    "START HERE for any 'how does X work' / trace / call-flow / "
    "understand-a-class question: call action=context FIRST (ONE call composes "
    "definition + callers + callees + code for a task), then action=callee_tree "
    "or caller_tree for the FULL traversal tree in ONE call. These replace many "
    "search/navigate/Read round-trips — do NOT loop search or per-symbol "
    "navigate; reach for the tree/context actions instead.\n"
    "Pick a capability via `action`:\n"
    "- action=navigate — go-to-definition / symbol navigation "
    "(codegraph_navigate equivalent). "
    "Params: symbol (required), mode (full|references|callers|callees).\n"
    "- action=call_path — BFS execution path between two functions "
    "('how does A reach B?', codegraph_call_path equivalent). "
    "Params: source_function, target_function, source_file, target_file, "
    "direction (forward|backward|bidirectional), max_depth, max_paths.\n"
    "- action=xref — cross-reference lookup (who uses this symbol or file, "
    "codegraph_xref equivalent). "
    "Params: symbol, mode (symbol|file), file_path.\n"
    "- action=resolve — go-to-definition + find-all-references for a symbol. "
    "Params: symbol (required), mode (resolve|references), output_format.\n"
    "- action=lineage — class/function inheritance and override lineage. "
    "Params: symbol (required), output_format.\n"
    "- action=impact — blast-radius / risk scoring for a function or set of "
    "functions (codegraph_impact equivalent). "
    "Risk score computed from PRODUCTION edges only; tests bucket "
    "(test_callers_count, test_callees_count) always present. "
    "Default blast_radius JSON stays within 20480 bytes (totals stay exact; "
    "truncated=true and omitted_sections name the cut lists). "
    "Params: mode (function_impact|blast_radius|risk_score), "
    "function_name, function_names, file_path, depth, "
    "include_tests (bool, default false — when true adds "
    "test_caller_files/test_callee_files to tests bucket).\n"
    "- action=trace — full impact trace from a symbol outward "
    "(codegraph_trace equivalent). "
    "Params: symbol (required), output_format.\n"
    "- action=context — one-call focused context for a task/symbol: composes "
    "search + definition + callers + callees in a single capped response "
    "(codegraph_context equivalent). "
    "Params: task (required — natural-language description or symbol name), "
    "max_nodes, max_code_blocks, access_mode, snapshot_id, "
    "source_generation, output_format.\n"
    "- action=callers — who calls a function (codegraph_callers equivalent).\n"
    "  scope=point (default) → direct 1-hop callers (fast). "
    "Params: function_name/symbol (required), file_path, include_bodies, output_format, "
    "format (verbose|compact). format=compact → one line per caller "
    "(name  file:line  resolution_kind) + one verdict line "
    "(complete | incomplete (reasons) | unknown (reasons)), same RFC-0040 verdict "
    "as the full answer, ~20x fewer tokens (median). Each caller has "
    "confidence_tier (proven|registration|inferred|unconfirmed_receiver); "
    "order=confidence puts proven first; compact folds unconfirmed_receiver into "
    "a count (include_unconfirmed=true lists them). unknown + "
    "open_sites.enumerated=true: those k sites are all that block complete; "
    "read them instead of grepping.\n"
    "  scope=graph → full call-graph traversal (callers mode). "
    "Params: function_name/symbol (required), file_path, depth, output_format.\n"
    "  Best for ONE hop. If the next question is about those callers (their "
    "tests, which are untested, another hop, a path filter), ask it as one "
    "search action=uql query, e.g. \"symbol('X').callers().tests()\" — one "
    "call instead of one per caller, with per-stage completeness.\n"
    "- action=callees — what a function calls (codegraph_callees equivalent).\n"
    "  scope=point (default) → direct 1-hop callees (fast). "
    "Params: function_name/symbol (required), file_path, include_bodies, output_format.\n"
    "  scope=graph → full call-graph traversal (callees mode). "
    "Params: function_name/symbol (required), file_path, depth, output_format.\n"
    "- action=callee_tree — depth-limited NESTED tree of everything a function "
    "transitively calls, in ONE call (no per-node iteration). Prefer this over "
    "looping action=callees. Params: symbol (required), file_path, max_depth "
    "(default 3, cap 10), max_nodes (default 150), output_format.\n"
    "- action=caller_tree — depth-limited NESTED tree of everything that "
    "transitively calls a function (blast radius), in ONE call. Params: symbol "
    "(required), file_path, max_depth, max_nodes, output_format. Makes no "
    "completeness claim; for an impact set with tests, files and completeness "
    "use search action=uql query=\"symbol('X').impact()\".\n"
    "- action=test_map — which tests exercise a function (test-file callers, by "
    "file and test function name). Use BEFORE editing to know the test surface. "
    "Returns test_files (sorted, deduplicated), test_functions in "
    "'file::fn' format (paste directly into pytest), edge_count (raw call edges "
    "across all resolved targets), unique_function_count (post-dedup; truncated "
    "is keyed to this), truncated flag (cap=50 unique functions). "
    "Params: symbol (required), file_path, output_format. One symbol, fast, "
    "no completeness claim; for the tests of every caller of X use search "
    "action=uql query=\"symbol('X').callers().tests()\" instead of a test_map "
    "per caller.\n"
    "- action=co_change — git-history temporal coupling: files that historically "
    "change together with a file or symbol (lift-ranked). Use BEFORE editing to "
    "find implicit coupling that the call graph cannot see (config+code, "
    "schema+handler, proto+generated stub). Params: symbol or file_path (one "
    "required), max_commits (default 500), min_shared (default 3), "
    "max_results (default 20), output_format.\n"
    "- action=pulse — 1-query complete context for one symbol: callers, "
    "callees, git heat, imports, siblings, comments. Params: file (required), "
    "symbol (required), format (skeletal|compact|verbose), token_budget, "
    "max_callers, max_callees, max_siblings, max_comments.\n"
    "- action=pulse_batch — action=pulse for multiple {file, symbol} targets "
    "in one call. Params: targets (required array of {file, symbol}), format "
    "(skeletal|compact), token_budget_per_symbol, max_symbols."
)


def _index_generation_id(project_root: str | None) -> str:
    """活动索引世代 id；读不到返回空串（此时不提供 304 语义）。"""
    if not project_root:
        return ""
    try:
        from ...cache.generation_routing import resolve_index_location

        selector = resolve_index_location(str(project_root)).selector
        return str(getattr(selector, "generation_id", "") or "")
    except Exception:  # noqa: BLE001 — 读不到就不承诺 unchanged
        return ""


def _relation_delta(previous: Any, current: list[str]) -> dict[str, Any] | None:
    """两个「file::name」列表的差集；``previous`` 不是列表时返回 None。

    #1746 同源做法：增量只描述差集，调用方负责把截断状态一起呈现。
    """
    if not isinstance(previous, list):
        return None
    before = {str(entry) for entry in previous if isinstance(entry, str)}
    after = {str(entry) for entry in current}
    return {
        "added": sorted(after - before),
        "removed": sorted(before - after),
        "unchanged_count": len(before & after),
    }


def _test_map_etag(result: dict[str, Any], generation: str) -> str:
    """test_map 答案的指纹（含索引世代：同一世代 + 同一内容才敢说没变）。"""
    import hashlib
    import json

    payload = {
        "symbol": result.get("symbol"),
        "generation": generation,
        "test_files": result.get("test_files") or [],
        "test_functions": result.get("test_functions") or [],
        "edge_count": result.get("edge_count"),
        "unique_function_count": result.get("unique_function_count"),
        "truncated": bool(result.get("truncated", False)),
        # The whole answer is content: a changed name-only list or absence
        # certificate must not be reported {unchanged: true}.
        "name_only_test_functions": result.get("name_only_test_functions") or [],
        "absence": result.get("absence"),
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    ).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _indexed_owner_kind(project_root: str | None, symbol: str) -> str | None:
    """已索引的类型名。test-map 只回答函数，不能把类型说成不存在。"""
    if not project_root or not symbol or "." in symbol:
        return None
    import sqlite3

    from ...ast_cache import ASTCache
    from .callers_target import _OWNER_KINDS

    marks = ",".join("?" * len(_OWNER_KINDS))
    try:
        cache = ASTCache(project_root)
        row = (
            cache.get_conn()
            .execute(
                "SELECT kind FROM ast_symbol_rows "  # nosec B608
                f"WHERE name = ? AND kind IN ({marks}) LIMIT 1",
                (symbol, *_OWNER_KINDS),
            )
            .fetchone()
        )
    except (sqlite3.Error, AttributeError, OSError):
        return None
    if row is None:
        return None
    return str(row[0])


def build_nav_facade(project_root: str | None = None) -> FacadeTool:
    """Construct the ``nav`` facade wired to live inner tool instances.

    Imports are inlined to keep cold-start cost off the import path for callers
    that don't build the facade (matches the lazy-import convention used across
    the tool registry).
    """
    from ...utils.test_detection import is_test_file
    from ._call_tree_tool import CodeGraphCalleeTreeTool, CodeGraphCallerTreeTool
    from .call_graph_tool import CodeGraphCallTool
    from .call_path_tool import CodeGraphCallPathTool
    from .callees_tool import CodeGraphCalleesTool
    from .callers_tool import CodeGraphCallersTool
    from .codegraph_context_tool import CodeGraphContextTool
    from .codegraph_impact_tool import CodeGraphImpactTool
    from .codegraph_navigate_tool import CodeGraphNavigateTool
    from .codegraph_xref_tool import CodeGraphXRefTool
    from .pulse_tool import PulseBatchTool, PulseTool
    from .symbol_lineage_tool import SymbolLineageTool
    from .symbol_resolve_tool import CodeGraphSymbolResolveTool
    from .trace_impact_tool import TraceImpactTool

    # R4 bespoke inners — scope-discriminated callers/callees
    # ``scope`` is a facade control key that the framework strips BEFORE
    # projecting args to an inner schema.  Because we need to READ scope
    # to choose the inner, we use bespoke closures that receive the full
    # cleaned-args dict (control keys minus ``action`` stripped, R3 copy
    # applied) and inspect ``scope`` themselves.
    # All four instances are registered via ``register_bespoke_inner``
    # (called after facade construction below) so G3 rebind reaches them.

    callers_point = CodeGraphCallersTool(project_root)
    callers_graph = CodeGraphCallTool(project_root)
    callees_point = CodeGraphCalleesTool(project_root)
    callees_graph = CodeGraphCallTool(project_root)
    context_inner = CodeGraphContextTool(project_root)
    # RFC-0014 Phase B: impact_inner shares its CachedCallGraph with test_map
    # so no second index build is needed when both actions are called per session.
    impact_inner = CodeGraphImpactTool(project_root)
    # RFC-0041 采用：识别 "callers 之后逐个追问其调用方" 的序列，提示改用 uql。
    follow_ups = CallerFollowUps()

    async def _context_route(args: dict[str, Any]) -> Any:
        """Bespoke context route: normalize symbol/query → task (fix ③).

        ``CodeGraphContextTool`` requires ``task`` (a natural-language string).
        The nav description exposes ``symbol``/``query`` as convenience aliases
        because callers naturally think in symbol names. This bespoke closure
        applies the normalization BEFORE delegating to the inner so callers
        passing ``symbol="MyClass"`` or ``query="execute"`` don't trip the
        ``ValueError: task is required`` guard.
        Resolution order: explicit ``task`` > ``symbol`` > ``query``.
        """
        # Build the projected args set that context inner accepts.
        # RFC-0006: include_graph added for progressive disclosure opt-in.
        context_args: dict[str, Any] = {
            k: v for k, v in args.items() if k in CONTEXT_KEYS
        }
        # Normalize: if ``task`` not provided, fall back to ``symbol`` or ``query``.
        if not context_args.get("task"):
            fallback = args.get("symbol") or args.get("query")
            if fallback:
                context_args["task"] = str(fallback)
        return await context_inner.execute(context_args)

    async def _callers_route(args: dict[str, Any]) -> Any:
        """R4: scope=point → direct callers; scope=graph → call-graph traversal.

        #1853: ``format=compact`` projects the full scope=point answer to one
        line per caller plus one verdict line; the default stays the full answer.
        #1854: compact asks for ``order=confidence`` and folds unconfirmed-receiver
        callers unless ``include_unconfirmed`` is true.
        """
        scope = args.pop("scope", "point")
        answer_format = args.pop("format", callers_compact.VERBOSE_FORMAT)
        include_unconfirmed = args.pop(callers_compact.INCLUDE_UNCONFIRMED, False)
        arg_error = _callers_arg_error(
            answer_format, include_unconfirmed, args.get("order")
        )
        if arg_error is not None:
            return arg_error
        compact = answer_format == callers_compact.COMPACT_FORMAT
        if scope == "graph" and compact:
            return callers_compact.compact_scope_error()
        if scope == "graph":
            # Inject mode=callers for the call-graph inner; project to its schema.
            graph_args = {k: v for k, v in args.items() if k in GRAPH_RELATION_KEYS}
            graph_args["mode"] = "callers"
            return await callers_graph.execute(graph_args)
        # scope=point (default): use the dedicated callers tool.
        # limit is forwarded so callers=point honours the budget cap.
        point_args = {k: v for k, v in args.items() if k in CALLERS_POINT_KEYS}
        if compact:
            # Bodies never reach a compact answer; skip reading them unless asked.
            point_args.setdefault("include_bodies", False)
            # The limit cut keeps the most confident callers on the page.
            point_args.setdefault("order", callers_confidence.ORDER_CONFIDENCE)
        symbol = point_args.get("function_name")
        source = follow_ups.source_of(symbol)
        result = await callers_point.execute(point_args)
        follow_ups.record(symbol, result)
        hint = hint_after_callers(source) if source is not None else None
        if compact:
            return callers_compact.with_hint(
                callers_compact.compact_callers(
                    result, include_unconfirmed=include_unconfirmed
                ),
                hint,
            )
        return append_next_step(result, hint)

    async def _callees_route(args: dict[str, Any]) -> Any:
        """R4: scope=point → direct callees; scope=graph → call-graph traversal."""
        scope = args.pop("scope", "point")
        if scope == "graph":
            graph_args = {k: v for k, v in args.items() if k in GRAPH_RELATION_KEYS}
            graph_args["mode"] = "callees"
            return await callees_graph.execute(graph_args)
        # limit is forwarded so callees=point honours the budget cap.
        point_args = {k: v for k, v in args.items() if k in POINT_RELATION_KEYS}
        return await callees_point.execute(point_args)

    async def _test_map_route(args: dict[str, Any]) -> Any:
        """RFC-0014 Phase B: which tests exercise a function?

        Reuses impact_inner's CachedCallGraph so no second index build is
        needed. Filters caller_refs_of to test-file callers only (reuses
        is_test_file from Phase A — no duplication of classification logic).

        Algorithm:
          1. resolve_targets(symbol, file_path) → targets
          2. For each target: caller_refs_of(target) → filter is_test_file
          3. Collect (file_path, name) pairs; format as "file::name"
          4. Sort; deduplicate files; cap at _MAX_TEST_MAP with truncated flag

        符号不存在时 success=False 且 error 含 “symbol not found”。
        已索引的类、结构体等类型不是函数：说明种类，不说符号不存在。
        """
        symbol: str | None = args.get("symbol") or args.get("function_name")
        file_path: str | None = args.get("file_path")
        requested_etag = str(args.get("if_none_match") or "").strip()
        previous_entries = args.get("previous_entries")
        if isinstance(previous_entries, str):
            from ..utils.format_helper import apply_output_format_to_response

            return apply_output_format_to_response(
                {
                    "success": False,
                    "verdict": "ERROR",
                    "error_code": "INVALID_ARGUMENT",
                    "error": "previous_entries must be a JSON array of test entries",
                    "next_step": "Pass the test_functions array from a previous answer.",
                },
                args.get("output_format", "json"),
            )

        if not symbol:
            return {
                "success": False,
                "error": "symbol is required for action=test_map",
            }

        try:
            graph = impact_inner.get_call_graph()
            graph.build()
        except Exception as exc:  # nosec B110
            return {
                "success": False,
                "error": f"call graph unavailable: {exc}",
            }

        targets = graph.resolve_targets(symbol, file_path)
        if not targets:
            kind = _indexed_owner_kind(
                getattr(impact_inner, "project_root", None), symbol
            )
            if kind:
                return {
                    "success": False,
                    "verdict": "ERROR",
                    "error": (
                        f"test-map reads a function or method; {symbol} is a {kind}. "
                        "Pass a method name."
                    ),
                    "symbol": symbol,
                    "symbol_kind": kind,
                }
            return {
                "success": False,
                "error": f"symbol not found: {symbol}",
            }

        # Collect all test caller refs across all resolved targets.
        seen_qualified: set[str] = set()
        test_funcs: list[str] = []  # "file::name" strings, pre-dedup
        test_file_set: set[str] = set()
        total_edge_count = 0
        # Per-(target, test) coverage edges already counted, so a test that is
        # both a direct caller AND (via a helper) a walk-up parent of the SAME
        # target is not double-counted — while a DIFFERENT target sharing the
        # same test still counts its own genuine coverage edge (P2 undercount).
        # #1619：目标按身份（文件、名字、定义行）区分，同名嵌套函数不合并。
        counted_edges: set[tuple[RefIdentity, str]] = set()
        # Non-collectible helpers (Python ``_run``, Go ``setupServer``, …) in
        # test files, paired with the target they were reached from, for a
        # deferred one-hop walk-up after all direct callers are known (#807).
        helper_refs: list[tuple[Any, Any, bool]] = []

        def _add_to_set(file_path: str, name: str) -> None:
            key = f"{file_path}::{name}"
            if key not in seen_qualified:
                seen_qualified.add(key)
                test_funcs.append(key)
                test_file_set.add(file_path)

        # #1559：测试选择过近似——仅凭同名匹配到达的测试也收录，并单独列出。
        certain_keys: set[str] = set()
        name_only_keys: set[str] = set()

        def _record_edge(
            target: Any, file_path: str, name: str, name_only: bool = False
        ) -> None:
            """Count one (target → test) coverage edge, deduped per target."""
            nonlocal total_edge_count
            (name_only_keys if name_only else certain_keys).add(f"{file_path}::{name}")
            edge_key = (ref_identity(target), f"{file_path}::{name}")
            if edge_key in counted_edges:
                return
            counted_edges.add(edge_key)
            total_edge_count += 1
            _add_to_set(file_path, name)

        def _test_callers(ref: Any) -> list[tuple[Any, bool]]:
            possible = list(graph.possible_caller_refs_of(ref))
            certain = [(c, False) for c in graph.caller_refs_of(ref)]
            return [*certain, *((c, True) for c in possible)]

        for target in targets:
            for ref, ref_name_only in _test_callers(target):
                if not is_test_file(ref.file_path):
                    continue
                if _is_collectible_caller(
                    ref.file_path, ref.name, getattr(ref, "language", "")
                ):
                    _record_edge(target, ref.file_path, ref.name, ref_name_only)
                else:
                    helper_refs.append((target, ref, ref_name_only))

        # Bug #807: a direct caller in a test file whose name does not match the
        # language test convention (e.g. a Python ``_run`` helper or a Go
        # ``setupServer``) hides the real test entry point. Walk up ONE hop to
        # the convention-matching test that calls the helper. The walk is capped
        # at a single hop to avoid cost blowups.
        #
        # P2 undercount fix: edge_count counts genuine (target, helper→test)
        # coverage edges. When ONE test function reaches TWO targets via a shared
        # helper, both edges are counted (each keyed by its own target) even
        # though the test appears once in test_functions. _record_edge dedupes
        # only per (target, test) — mirroring the direct-caller path which counts
        # a raw edge per (target, caller) pair before deduping the function set.
        for target, helper, helper_name_only in helper_refs:
            for parent, parent_name_only in _test_callers(helper):
                if not is_test_file(parent.file_path):
                    continue
                if not _is_collectible_caller(
                    parent.file_path, parent.name, getattr(parent, "language", "")
                ):
                    continue
                _record_edge(
                    target,
                    parent.file_path,
                    parent.name,
                    helper_name_only or parent_name_only,
                )

        test_funcs_sorted = sorted(test_funcs)
        test_files_sorted = sorted(test_file_set)
        unique_function_count = len(test_funcs_sorted)
        truncated = unique_function_count > _MAX_TEST_MAP
        capped = test_funcs_sorted[:_MAX_TEST_MAP]

        output_format: str = args.get("output_format", "json")

        result: dict = {
            "success": True,
            "symbol": symbol,
            "test_files": test_files_sorted,
            "test_functions": capped,
            "edge_count": total_edge_count,
            "name_only_test_functions": sorted(name_only_keys - certain_keys)[
                :_MAX_TEST_MAP
            ],
            "unique_function_count": unique_function_count,
            "truncated": truncated,
            "agent_summary": {
                "next_step": _test_map_next_step(
                    test_files_sorted,
                    listed_function_count=len(capped),
                    unique_function_count=unique_function_count,
                    truncated=truncated,
                    project_root=project_root,
                ),
            },
        }
        # RFC-0044 `untested`, honestly scoped: zero direct test-call edges (plus
        # one helper hop) and zero name-only candidates. That does NOT prove "no
        # test exercises it" — a test can reach it through a non-test caller, or
        # through a call site the graph left unresolved — so it is only `possible`.
        if (
            not test_files_sorted
            and not result["name_only_test_functions"]
            and total_edge_count == 0
        ):
            result["absence"] = {
                "kind": "untested",
                "confidence": "possible",
                "evidence": [
                    {
                        "kind": "no_direct_test_caller",
                        "detail": (
                            f"{len(targets)} resolved target(s), 0 direct test call "
                            "edges (one helper hop followed), 0 name-only "
                            "candidates; indirect coverage through non-test callers "
                            "and unresolved call sites were not checked"
                        ),
                    }
                ],
                "next_step": (
                    "No test calls this symbol directly. It may still be exercised "
                    "indirectly through its callers: check `nav action=callers` and "
                    "their tests (or a coverage run) before treating it as untested."
                ),
            }

        source = follow_ups.source_of(symbol)
        if source is not None:
            result = append_next_step(result, hint_after_test_map(source))

        from ..utils.format_helper import apply_output_format_to_response

        generation = _index_generation_id(project_root)
        result["answer_etag"] = _test_map_etag(result, generation)
        # A capped list cannot tell a removed test from one beyond the cap: no
        # delta for a truncated answer — send it in full.
        delta = (
            None
            if result["truncated"]
            else _relation_delta(previous_entries, result.get("test_functions") or [])
        )
        if delta is not None:
            # 增量只描述差集；截断/去重后的总数必须一并带出，避免把子集当全部。
            return apply_output_format_to_response(
                {
                    "success": True,
                    "verdict": "INFO",
                    "symbol": symbol,
                    "answer_etag": result["answer_etag"],
                    "truncated": result["truncated"],
                    "unique_function_count": result["unique_function_count"],
                    "delta": delta,
                    "agent_summary": {
                        "summary_line": (
                            f"test_map: {symbol!r} delta +{len(delta['added'])} "
                            f"-{len(delta['removed'])} "
                            f"={delta['unchanged_count']} unchanged"
                        ),
                        "next_step": (
                            "Apply the added/removed tests; unchanged entries do "
                            "not need to be re-read."
                        ),
                    },
                },
                output_format,
            )
        if requested_etag and generation and requested_etag == result["answer_etag"]:
            # 同一索引世代 + 同一内容指纹：答案不可能变，回最小载荷。
            return apply_output_format_to_response(
                {
                    "success": True,
                    "verdict": "INFO",
                    "unchanged": True,
                    "answer_etag": requested_etag,
                    "symbol": symbol,
                    "agent_summary": {
                        "summary_line": f"test_map: {symbol!r} unchanged (etag match)",
                        "next_step": (
                            "Reuse the previous answer; the index generation and "
                            "the tests are unchanged."
                        ),
                    },
                },
                output_format,
            )
        return apply_output_format_to_response(result, output_format)

    async def _co_change_route(args: dict[str, Any]) -> Any:
        """RFC-0014 Phase C: git-history co-change coupling.

        Returns files that historically change together with the target file,
        ranked by true association lift P(A^B)/(P(A)*P(B)).

        Resolves symbol -> defining file when symbol= is given instead of
        file_path=. Runs _compute_co_change in a thread executor (subprocess
        I/O). Results are cached per (project_root, target_file, HEAD).

        Error handling: returns success=True with empty list when git is
        unavailable — never raises an error envelope.
        """
        import asyncio

        from .utils.co_change import _compute_co_change

        symbol: str | None = args.get("symbol") or args.get("function_name")
        file_path: str | None = args.get("file_path")

        if not symbol and not file_path:
            return {
                "success": False,
                "error": "co_change requires symbol or file_path (one is required)",
            }

        # Resolve symbol -> defining file via call graph when file_path not given.
        target_file = file_path
        if not target_file and symbol:
            try:
                graph = impact_inner.get_call_graph()
                graph.build()
                targets = graph.resolve_targets(symbol, None)
                if targets:
                    target_file = targets[0].file_path
            except Exception:  # nosec B110
                pass
        if not target_file:
            # Fall back to symbol as a file path (co_change for a file by name).
            target_file = symbol or ""

        max_commits: int = int(args.get("max_commits", 500))
        min_shared: int = int(args.get("min_shared", 3))
        max_results: int = int(args.get("max_results", 20))
        proj_root: str = project_root or ""

        loop = asyncio.get_running_loop()
        co_result = await loop.run_in_executor(
            None,
            _compute_co_change,
            proj_root,
            target_file,
            max_commits,
            min_shared,
            max_results,
        )

        output_format: str = args.get("output_format", "json")

        from ..utils.format_helper import apply_output_format_to_response

        return apply_output_format_to_response(co_result, output_format)

    facade = FacadeTool(
        facade_name="nav",
        action_map={
            "navigate": CodeGraphNavigateTool(project_root),
            "call_path": CodeGraphCallPathTool(project_root),
            "xref": CodeGraphXRefTool(project_root),
            "resolve": CodeGraphSymbolResolveTool(project_root),
            "lineage": SymbolLineageTool(project_root),
            "impact": CodeGraphImpactTool(project_root),
            "trace": TraceImpactTool(project_root),
            # Tree primitives (mycelium RFC-0020/0021 parity): one call →
            # depth-limited NESTED tree, so the agent stops iterating
            # callees/callers per node (the IndexShard dogfood loss root cause).
            "callee_tree": CodeGraphCalleeTreeTool(project_root),
            "caller_tree": CodeGraphCallerTreeTool(project_root),
            # Pulse API — 1-query symbol context for AI agents, replacing
            # 10-20 individual tool calls.
            "pulse": PulseTool(project_root),
            "pulse_batch": PulseBatchTool(project_root),
        },
        bespoke_map={
            # Composed one-call context (search + node + callers + callees).
            # Bespoke so we can normalize symbol/query → task before delegating
            # to CodeGraphContextTool (which requires ``task``). Moved from
            # action_map so the normalization closure fires on every call.
            "context": _context_route,
            "callers": _callers_route,
            "callees": _callees_route,
            # RFC-0014 Phase B: test_map — which tests exercise a function.
            "test_map": _test_map_route,
            # RFC-0014 Phase C: co_change — git-history co-change coupling.
            "co_change": _co_change_route,
        },
        description=_NAV_DESCRIPTION,
        annotations=_NAV_ANNOTATIONS,
        project_root=project_root,
        **read_access.index_capability_facade_configuration("context"),
    )

    # G3: register all bespoke inners so set_project_path reaches them.
    facade.register_bespoke_inner(context_inner)
    facade.register_bespoke_inner(callers_point)
    facade.register_bespoke_inner(callers_graph)
    facade.register_bespoke_inner(callees_point)
    facade.register_bespoke_inner(callees_graph)
    # RFC-0014 Phase B: impact_inner holds the shared CachedCallGraph.
    facade.register_bespoke_inner(impact_inner)
    register_nav_help_schemas(facade, callers_point, callees_point, context_inner)

    return facade
