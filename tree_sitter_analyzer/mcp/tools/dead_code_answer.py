"""死代码相关入口的带证据答案（#1958）。

只有分析过函数、并且调用方证据能够认证候选时，“没有死代码”才成立。
范围内 0 个函数（根目录不对、``path`` 匹配不到、只有测试文件），
或者证据无法认证任何候选（没有索引、认证预算在认证到任何候选之前耗尽）时，
答案是 ``unknown``（``success: false``、``error_code: INSUFFICIENT_EVIDENCE``），
并给出能产生证据的 CLI 与 MCP 命令。有证据的答案写明覆盖了多少函数和文件。
契约与 ``--unreachable-code``（#1955）相同。

本模块只读取计数；哪些候选算死代码仍由 #1941 的认证决定
（:mod:`.dead_code_certify`）。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ...dead_code_entries import _is_test_file
from .dead_code_certify import CERTIFY_BUDGET_SECONDS

STATUS_FOUND = "dead_code_found"
STATUS_NONE_FOUND = "none_found"
STATUS_UNKNOWN = "unknown"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

#: ``unknown`` 答案的机器可读原因。
NO_FUNCTIONS = "NO_FUNCTIONS"
EMPTY_SCOPE = "EMPTY_SCOPE"
TESTS_ONLY = "TESTS_ONLY"
NO_INDEX = "NO_INDEX"
CERTIFICATION_BUDGET = "CERTIFICATION_BUDGET"

_DEAD_CLI = "tree-sitter-analyzer --dead-code"
_OVERVIEW_CLI = "tree-sitter-analyzer --codegraph-overview"
_PREFIXES_NAMED = 5


@dataclass(frozen=True)
class ScopeEvidence:
    """这个答案能谈论多少函数。"""

    project_functions: int
    functions_in_scope: int
    files_in_scope: int
    test_functions_in_scope: int
    indexed: bool
    path: str | None = None
    include_tests: bool = False
    #: 持有可分析函数的 ``(前缀, 函数数)``，从多到少。
    #: 当前范围有函数时取 ``path`` 下一层，否则取项目顶层。
    prefixes: tuple[tuple[str, int], ...] = ()

    def to_stats(self) -> dict[str, Any]:
        return {
            "functions_in_scope": self.functions_in_scope,
            "files_in_scope": self.files_in_scope,
            "test_functions_in_scope": self.test_functions_in_scope,
            "index_used": self.indexed,
        }


@dataclass(frozen=True)
class CertCounts:
    """调用方认证对范围内候选做了什么。"""

    candidates: int
    certified: int
    unchecked: int


def under_path(file_path: str, path: str) -> bool:
    """``file_path`` 等于 ``path`` 或位于其下时为真，按完整路径段匹配。

    两侧都用正斜杠；忽略末尾斜杠，去掉开头的 ``./``，``.``（或空）表示整个项目。
    因此 ``a/m`` 不匹配 ``a/mcp/x.py``，而 ``./pkg`` 匹配 ``pkg/x.py``。
    """
    f = file_path.replace("\\", "/")
    p = _norm(path)
    if p == "":
        return True
    return f == p or f.startswith(p + "/")


def _norm(path: str) -> str:
    p = path.replace("\\", "/").strip()
    if p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    return "" if p == "." else p


def scope_evidence(
    function_files: Mapping[str, int],
    *,
    path: str | None,
    include_tests: bool,
    indexed: bool,
) -> ScopeEvidence:
    """按 ``{文件: 函数数}`` 统计范围内的函数。"""
    in_scope = {
        f: n for f, n in function_files.items() if path is None or under_path(f, path)
    }
    tests = {f for f in in_scope if not include_tests and _is_test_file(f)}
    analyzed = {f: n for f, n in in_scope.items() if f not in tests and n}
    if analyzed:
        prefixes = _prefixes(analyzed, _norm(path or ""))
    else:
        project = {
            f: n
            for f, n in function_files.items()
            if n and (include_tests or not _is_test_file(f))
        }
        prefixes = _prefixes(project, "")
    return ScopeEvidence(
        project_functions=sum(function_files.values()),
        functions_in_scope=sum(analyzed.values()),
        files_in_scope=len(analyzed),
        test_functions_in_scope=sum(in_scope[f] for f in tests),
        indexed=indexed,
        path=path,
        include_tests=include_tests,
        prefixes=prefixes,
    )


def _prefixes(files: Mapping[str, int], base: str) -> tuple[tuple[str, int], ...]:
    depth = len(base.split("/")) if base else 0
    counts: Counter[str] = Counter()
    for file_path, n in files.items():
        parts = file_path.replace("\\", "/").split("/")
        # 直接位于 ``base`` 下的文件用自身路径作为前缀。
        counts["/".join(parts[: depth + 1])] += n
    return tuple(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def evidence_sentence(ev: ScopeEvidence) -> str:
    return f"{ev.functions_in_scope} function(s) in {ev.files_in_scope} file(s)"


def no_dead_code_step(
    ev: ScopeEvidence, *, dead_visible: bool, not_certified: int
) -> str:
    """零条已认证死代码时的首句。

    有未认证候选时不能写成已经证明没有死代码。#1958 仍把原因放在
    possibly_dead，这里只改首句，不把答案改成 unknown。
    """
    # 文案赋给 next_step 再返回：采集器只认赋给 next_step 的字面量，
    # 直接 return 会让这些提示从 routability 门里消失（同 #2045 的 Codex 评审）。
    if not dead_visible:
        next_step = "No unused imports or unreferenced variables found in scope."
        return next_step
    if not_certified:
        next_step = (
            f"No certified dead function among {evidence_sentence(ev)} in scope. "
            "This is not proof that the project has no dead code."
        )
        return next_step
    next_step = f"No dead code found among {evidence_sentence(ev)} in scope."
    return next_step


def insufficient_evidence(
    ev: ScopeEvidence, counts: CertCounts, root: str, *, surface: str = "dead"
) -> tuple[str, str] | None:
    """没有证据时返回 ``(原因, next_step)``，否则 ``None``。"""
    if ev.project_functions == 0:
        return NO_FUNCTIONS, _no_functions(root, surface)
    if ev.functions_in_scope == 0:
        if ev.test_functions_in_scope:
            return TESTS_ONLY, _tests_only(ev, root)
        return EMPTY_SCOPE, _empty_scope(ev, root)
    if counts.candidates and not counts.certified:
        if not ev.indexed:
            return NO_INDEX, _no_index(counts, root, surface)
        if counts.unchecked:
            return CERTIFICATION_BUDGET, _budget(ev, counts, root)
    return None


def overview_dead_answer(
    ev: ScopeEvidence, counts: CertCounts, root: str, certified_status: str
) -> tuple[str, str, str | None]:
    """供 codegraph_overview 使用的 ``(状态, next_step, 原因)``。"""
    found = insufficient_evidence(ev, counts, root, surface="overview")
    if found is not None:
        cause, step = found
        return STATUS_UNKNOWN, step, cause
    if counts.certified:
        step = f"{counts.certified} certified dead of {evidence_sentence(ev)} analyzed."
    else:
        step = f"No certified dead code among {evidence_sentence(ev)} analyzed."
    return certified_status, step, None


def mark_unknown(response: dict[str, Any], cause: str, next_step: str) -> None:
    """就地把 ``response`` 改成 ``INSUFFICIENT_EVIDENCE`` 答案。"""
    response.update(
        {
            "success": False,
            "status": STATUS_UNKNOWN,
            # 失败只允许 ERROR / NOT_FOUND，而 NOT_FOUND 会被读成
            # “没有死代码”——正是要避免的误读。
            "verdict": "ERROR",
            "error_code": INSUFFICIENT_EVIDENCE,
            "insufficient_evidence_reason": cause,
            "error": (
                f"{INSUFFICIENT_EVIDENCE} ({cause}): the dead-code evidence is "
                "insufficient, so this is not a 'no dead code' answer."
            ),
            "next_step": next_step,
        }
    )


def _rerun(surface: str, root: str) -> str:
    if surface == "overview":
        return (
            f'`{_OVERVIEW_CLI} --project-root "{root}"` (MCP: `health action=overview`)'
        )
    return f'`{_DEAD_CLI} --project-root "{root}"` (MCP: `health action=dead`)'


def _no_functions(root: str, surface: str) -> str:
    cli = _OVERVIEW_CLI if surface == "overview" else _DEAD_CLI
    action = "overview" if surface == "overview" else "dead"
    return (
        f"0 functions found under {root}: no supported source file defines a "
        "function there (wrong root, or an unsupported language). Point the "
        f'analysis at the source tree: `{cli} --project-root "<source dir>"` '
        f"(MCP: `set_project_path` to the source dir, then `health action={action}`)."
    )


def _path_flags(ev: ScopeEvidence) -> tuple[str, str]:
    if ev.path is None:
        return "", ""
    return f' --dead-code-path "{ev.path}"', f' path="{ev.path}"'


def _tests_only(ev: ScopeEvidence, root: str) -> str:
    where = f"under path {ev.path!r}" if ev.path is not None else f"under {root}"
    cli_path, mcp_path = _path_flags(ev)
    return (
        f"All {ev.test_functions_in_scope} function(s) {where} are in test files, "
        "which count as entry points (never dead) unless analyzed as code. "
        f"Include them: `{_DEAD_CLI} --dead-code-include-tests{cli_path} "
        f'--project-root "{root}"` (MCP: `health action=dead '
        f"include_test_files=true{mcp_path}`)."
    )


def _empty_scope(ev: ScopeEvidence, root: str) -> str:
    head = (
        f"No function is defined under path {ev.path!r} "
        f"({ev.project_functions} function(s) in the project; path is "
        "project-relative and matched on whole segments)."
    )
    if not ev.prefixes:
        return (
            f"{head} The project's functions are all in test files: "
            f'`{_DEAD_CLI} --dead-code-include-tests --project-root "{root}"` '
            "(MCP: `health action=dead include_test_files=true`)."
        )
    named = ", ".join(f"{p} ({n})" for p, n in ev.prefixes[:_PREFIXES_NAMED])
    best = ev.prefixes[0][0]
    return (
        f"{head} Prefixes that hold functions: {named}. Re-run on one: "
        f'`{_DEAD_CLI} --dead-code-path "{best}" --project-root "{root}"` '
        f'(MCP: `health action=dead path="{best}"`).'
    )


def _no_index(counts: CertCounts, root: str, surface: str) -> str:
    return (
        f"The project has no index, so the callers evidence could not certify "
        f"any of the {counts.candidates} candidate(s) (possibly_dead names the "
        "open evidence for each). Build the index: "
        f'`tree-sitter-analyzer --full-index --project-root "{root}"` '
        f"(MCP: `index action=full`), then re-run {_rerun(surface, root)}."
    )


def _budget(ev: ScopeEvidence, counts: CertCounts, root: str) -> str:
    best = ev.prefixes[0][0] if ev.prefixes else (ev.path or ".")
    return (
        f"The {CERTIFY_BUDGET_SECONDS:g}s certification budget ran out: "
        f"{counts.unchecked} of {counts.candidates} candidate(s) were not checked "
        "and none was certified. Narrow the scope: "
        f'`{_DEAD_CLI} --dead-code-path "{best}" --project-root "{root}"` '
        f'(MCP: `health action=dead path="{best}"`).'
    )
