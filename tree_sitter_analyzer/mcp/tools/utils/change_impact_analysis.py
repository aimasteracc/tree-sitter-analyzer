"""Change-impact analysis helpers shared by MCP and CLI entry points."""

from __future__ import annotations

import logging
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tree_sitter_analyzer.cache.generation_routing import resolve_index_path

from ....constants import GRAPH_SOURCE_EXTS
from ....project_graph import BlastRadius, DependencyGraph
from .call_graph_impact import compute_call_graph_impact
from .change_impact_cached_graph import load_cached_dependency_graph
from .change_impact_command_refs import command_ref
from .change_impact_git import _path_is_excluded
from .change_impact_index_graph import (
    dependency_graph_provenance,
    load_verified_index_graph,
)
from .change_impact_path_refs import path_reference_tests
from .change_impact_response import (
    LARGE_DIRTY_DIFF_THRESHOLD,
    AgentSummaryContext,
    ChangeImpactResponseContext,
    build_agent_summary,
    build_change_impact_response,
    build_no_changes_result,
)
from .change_impact_response import (
    build_agent_summary_only_response as build_agent_summary_only_response,
)
from .change_impact_verification import (
    AUTO_DISCOVER_TEST_HINT,
    DOCS_ONLY_TEST_HINT,
    _build_verification_plan,
    _is_docs_only_change,
)
from .constraint_violation_query import (
    constraint_risk_factor,
    verdict_from_violations,
    violations_for_files,
)
from .test_discovery_stems import (
    module_stem_for_path,
    raw_module_stem_for_path,
    raw_test_file_subject_stem,
    related_stem_matches,
    related_test_stems_for_path,
    source_subsystem_stems,
    test_file_subject_stem,
    test_path_is_unscoped,
    test_path_subsystem_affinity_rank,
    test_paths_have_compatible_package_scope,
    unique_package_entry,
)
from .verification_command import (
    DefaultTestCommand,
    build_test_commands,
    detect_default_test_command,
    join_verification_steps,
)

logger = logging.getLogger(__name__)

TESTS_TO_RUN_DISPLAY_LIMIT = 30
FOCUSED_TEST_COMMAND_LIMIT = 20
RESOURCE_PROFILE_DEFAULT = "default"
RESOURCE_PROFILE_LOCAL_LOW_IMPACT = "local_low_impact"
TEST_DIRS = {"tests/", "test/", "spec/", "__tests__/"}
TEST_SUFFIXES = (
    "_test.py",
    "_test.js",
    "_test.ts",
    "Test.java",
    ".test.py",
    ".test.js",
    ".test.ts",
    "_spec.py",
    "_spec.js",
)


@dataclass(frozen=True)
class ChangeImpactRequest:
    """Inputs needed to build a change-impact response."""

    mode: str
    changed_files: list[str]
    diff_stat: str
    project_root: str | None
    include_tests: bool
    scope_paths: list[str] | None = None
    agent_summary_only: bool = False
    resource_profile: str = RESOURCE_PROFILE_DEFAULT
    read_only: bool = False
    pr_url: str = ""
    include_details: bool = False

    @property
    def explain_tests(self) -> bool:
        """只有明确请求测试明细时才收集依据。"""
        return (
            self.include_details and self.include_tests and not self.agent_summary_only
        )


def _find_test_files(
    changed_files: list[str],
    graph_nodes: set[str],
) -> dict[str, list[str]]:
    """Map changed files to related test files using stem matching."""
    test_files = {
        node
        for node in graph_nodes
        if _is_runnable_test_file(node, TEST_DIRS, TEST_SUFFIXES)
    }
    known_paths = graph_nodes | set(changed_files)

    mapping: dict[str, list[str]] = {}
    for changed_file in changed_files:
        # #1971：工具目录不是用户改动，也不能按文件名去配测试。
        if _path_is_excluded(changed_file):
            continue
        if _is_docs_only_change(changed_file):
            mapping[changed_file] = [DOCS_ONLY_TEST_HINT]
            continue

        related = [
            test_file
            for test_file in sorted(test_files)
            if _test_file_matches_change(test_file, changed_file)
        ]
        family_related = [
            test_file
            for test_file in related
            if not _test_file_has_direct_stem_match(test_file, changed_file)
            and test_paths_have_compatible_package_scope(test_file, changed_file)
        ]
        direct_related = [
            test_file
            for test_file in related
            if _test_file_has_direct_stem_match(test_file, changed_file)
            and test_paths_have_compatible_package_scope(test_file, changed_file)
        ]
        raw_direct_related = [
            test_file
            for test_file in direct_related
            if _test_file_has_raw_direct_stem_match(test_file, changed_file)
        ]
        if raw_direct_related and _has_case_only_path_collision(
            changed_file,
            known_paths,
        ):
            direct_related = raw_direct_related
        has_named_subsystem = bool(source_subsystem_stems(changed_file, graph_nodes))
        retained_direct = [
            test_file
            for test_file in direct_related
            if test_path_is_unscoped(test_file) or not has_named_subsystem
        ]
        cross_layer_direct_variants = [
            test_file
            for test_file in direct_related
            if test_file_subject_stem(test_file) != module_stem_for_path(changed_file)
        ]
        scoped_direct = _most_specific_affinity_matches(
            direct_related,
            changed_file,
        )
        selected_direct = sorted(
            set(retained_direct) | set(cross_layer_direct_variants) | set(scoped_direct)
        )
        if not selected_direct and direct_related:
            # All filename matches belong to another named subsystem. Only in
            # that ambiguous case, search the available tests by source-path
            # affinity instead of adding subsystem stems unconditionally.
            # Any recognized direct filename may only be replaced by an
            # independently established module-family candidate. A path or
            # scope-bearing filename alone is weaker evidence.
            affinity_fallback = _most_specific_affinity_matches(
                family_related,
                changed_file,
            )
            selected_direct = (
                affinity_fallback
                if 0 < len(affinity_fallback) <= FOCUSED_TEST_COMMAND_LIMIT
                else direct_related
            )
        # Derived module-family matches deliberately span surfaces such as CLI,
        # core, and MCP. Preserve them, while disambiguating the independent
        # direct-stem candidate set.
        selected = sorted(set(family_related) | set(selected_direct))
        mapping[changed_file] = selected or [AUTO_DISCOVER_TEST_HINT]

    return mapping


def _most_specific_affinity_matches(
    test_files: list[str],
    changed_file: str,
) -> list[str]:
    """Return affinity matches for the nearest matching source subsystem."""
    ranked = [
        (rank, test_file)
        for test_file in test_files
        if (rank := test_path_subsystem_affinity_rank(test_file, changed_file))
        is not None
    ]
    if not ranked:
        return []
    best_rank = min(rank for rank, _test_file in ranked)
    return [test_file for rank, test_file in ranked if rank == best_rank]


def _has_case_only_path_collision(
    changed_file: str,
    graph_nodes: set[str],
) -> bool:
    """Return whether another graph path differs only by filesystem case."""
    normalized_change = changed_file.replace("\\", "/")
    folded_change = normalized_change.casefold()
    return any(
        normalized_node != normalized_change
        and normalized_node.casefold() == folded_change
        for node in graph_nodes
        if (normalized_node := node.replace("\\", "/"))
    )


def _test_file_matches_change(test_file: str, changed_file: str) -> bool:
    """Return True when a test filename appears related to a changed file."""
    if _test_file_has_direct_stem_match(test_file, changed_file):
        return True
    test_stem = Path(test_file).stem
    return any(
        related_stem_matches(test_stem, related_stem)
        for related_stem in related_test_stems_for_path(changed_file)
    )


def _test_file_has_direct_stem_match(test_file: str, changed_file: str) -> bool:
    """Return whether the test filename directly names the changed module."""
    normalized_test = test_file.replace("\\", "/")
    normalized_change = changed_file.replace("\\", "/")
    if normalized_test == normalized_change:
        return True

    changed_stem = module_stem_for_path(normalized_change)
    test_stem = test_file_subject_stem(normalized_test)
    plural_stems = _pluralized_module_stems(changed_stem)
    return f"_{changed_stem}_" in f"_{test_stem}_" or test_stem in plural_stems


def _test_file_has_raw_direct_stem_match(
    test_file: str,
    changed_file: str,
) -> bool:
    """Return whether a test directly names a module without case folding."""
    normalized_test = test_file.replace("\\", "/")
    normalized_change = changed_file.replace("\\", "/")
    if normalized_test == normalized_change:
        return True

    changed_stem = raw_module_stem_for_path(normalized_change)
    test_stem = raw_test_file_subject_stem(normalized_test)
    plural_stems = _pluralized_module_stems(changed_stem)
    return f"_{changed_stem}_" in f"_{test_stem}_" or test_stem in plural_stems


def _pluralized_module_stems(stem: str) -> tuple[str, ...]:
    """Return accepted conventional plurals for an exact test subject."""
    irregular_plurals = {
        "analysis": "analyses",
        "axis": "axes",
        "basis": "bases",
        "child": "children",
        "crisis": "crises",
        "diagnosis": "diagnoses",
        "hypothesis": "hypotheses",
        "index": "indices",
        "matrix": "matrices",
        "person": "people",
        "synthesis": "syntheses",
        "thesis": "theses",
        "vertex": "vertices",
    }
    prefix, separator, subject = stem.rpartition("_")
    irregular = irregular_plurals.get(subject)
    plurals: list[str] = []
    if irregular is not None:
        plurals.append(f"{prefix}{separator}{irregular}")
    if stem.endswith("zz"):
        regular = f"{stem}es"
    elif subject == "quiz":
        regular = f"{stem}zes"
    elif stem.endswith("z"):
        regular = f"{stem}es"
    elif stem.endswith(("s", "x", "ch", "sh")):
        regular = f"{stem}es"
    elif len(stem) > 1 and stem.endswith("y") and stem[-2] not in "aeiou":
        regular = f"{stem[:-1]}ies"
    else:
        regular = f"{stem}s"
    plurals.append(regular)
    return tuple(dict.fromkeys(plurals))


def _is_runnable_test_file(
    path: str,
    test_dirs: set[str],
    test_suffixes: tuple[str, ...],
) -> bool:
    """Return True for files that are intended to be direct pytest targets."""
    normalized = path.replace("\\", "/")
    name = Path(normalized).name
    if name in {"conftest.py", "__init__.py"}:
        return False
    in_test_dir = any(
        normalized.startswith(directory) or f"/{directory}" in normalized
        for directory in test_dirs
    )
    has_java_test_suffix = name.endswith("Test.java")
    path_parts = Path(normalized).parts[:-1]
    in_java_test_source_set = any(
        part.lower() == "src"
        and index + 1 < len(path_parts)
        and (
            path_parts[index + 1].lower() in {"it", "test"}
            or path_parts[index + 1].endswith("Test")
        )
        for index, part in enumerate(path_parts)
    )
    return (
        (in_test_dir and name.startswith("test_"))
        or (
            name.endswith(test_suffixes)
            and (not has_java_test_suffix or in_test_dir or in_java_test_source_set)
        )
        or (in_test_dir and (".test." in name or ".spec." in name))
    )


def _assess_risk(
    changed_files: list[str],
    affected: set[str],
    graph: Any,
) -> str:
    """Assess change risk level based on blast radius size."""
    if not changed_files:
        return "none"
    total_affected = len(affected)
    if total_affected <= 2:
        return "low"
    if total_affected <= 8:
        return "medium"
    return "high"


def _file_impact_dict(changed_file: str, graph: Any, fwd: set[str]) -> dict[str, Any]:
    """Build one file-impact row for _build_file_impacts."""
    return {
        "file": changed_file,
        "direct_dependents": sorted(graph.dependents_of(changed_file))[:20],
        "total_affected": len(fwd),
    }


def _build_file_impacts(
    changed_files: list[str],
    graph: Any | None,
) -> tuple[set[str], list[dict[str, Any]]]:
    """Build per-file impact rows and the total affected file set."""
    if graph is None:
        return set(), [{"file": changed_file} for changed_file in changed_files]

    affected: set[str] = set()
    file_impacts: list[dict[str, Any]] = []
    blast = BlastRadius(graph)
    for changed_file in changed_files:
        fwd = blast.forward(changed_file)
        affected.update(fwd)
        file_impacts.append(_file_impact_dict(changed_file, graph, fwd))

    return affected, file_impacts


_TestReasons = dict[str, dict[str, dict[str, str]]]


def _build_test_plan(
    changed_files: list[str],
    graph: Any | None,
    include_tests: bool,
    *,
    reasons: _TestReasons | None = None,
    project_root: str | None = None,
) -> tuple[dict[str, list[str]], list[str]]:
    """构建映射和去重测试列表，按需在去重前保留每条映射的依据。"""
    if not include_tests or graph is None:
        return {}, []

    nodes = set(graph.nodes())
    test_mapping = _add_importer_tests(
        _find_test_files(changed_files, nodes),
        graph,
        known_paths=nodes,
        reasons=reasons,
    )
    if project_root is not None:
        test_mapping = _add_path_reference_tests(
            test_mapping, nodes, project_root, reasons
        )
    tests_to_run = sorted(
        {
            test_path
            for tests in test_mapping.values()
            for test_path in tests
            if not test_path.startswith("(")
        }
    )
    return test_mapping, tests_to_run


def _add_path_reference_tests(
    mapping: dict[str, list[str]],
    nodes: set[str],
    project_root: str,
    reasons: _TestReasons | None,
) -> dict[str, list[str]]:
    """#2203：并入按静态路径读取被改文件的测试；导入证据的说明优先。"""
    changed = [
        path for path, tests in mapping.items() if DOCS_ONLY_TEST_HINT not in tests
    ]
    tests = [
        node for node in nodes if _is_runnable_test_file(node, TEST_DIRS, TEST_SUFFIXES)
    ]
    found = path_reference_tests(project_root, changed, tests)
    if reasons is not None:
        for path, readers in found.items():
            reasons[path] = {
                **{test: {"reason": "path_reference"} for test in readers},
                **reasons.get(path, {}),
            }
    return {
        path: sorted(set(selected) | set(found.get(path, ())))
        for path, selected in mapping.items()
    }


def _qualified_suite_scope(
    source: Path, tests: list[str], importers: set[str], known_paths: set[str] | None
) -> str | None:
    """单词模块只有同时具备镜像目录、限定测试名和直接导入证据时才能收窄。"""
    scope = source.parent.name
    if "_" in module_stem_for_path(source) or not importers:
        return None
    if scope not in source_subsystem_stems(source, known_paths):
        return None
    suite = (scope, f"test_{scope}_{source.stem}.py")
    matched = any(Path(t).parts[-2:] == suite for t in tests if t in importers)
    return scope if matched else None


def _exact_importer_tests(
    module: str, source: str, graph: Any, via: dict[str, str] | None
) -> set[str]:
    """仅选择直接导入中间模块、文件名精确对应且包范围兼容的测试。"""
    expected = f"test_{Path(module).stem}.py"
    tests = set()
    for candidate in graph.dependents_of(module):
        test = candidate.replace("\\", "/")
        if (
            Path(test).name == expected
            and _is_runnable_test_change(test)
            and test_paths_have_compatible_package_scope(test, source)
        ):
            tests.add(test)
            if via is not None:
                via[test] = min(module, via.get(test, module))
    return tests


def _scoped_test_candidates(
    source: str,
    tests: list[str],
    direct: set[str],
    scope: str,
    graph: Any,
    via: dict[str, str] | None,
) -> set[str]:
    """消除跨子系统的单词碰撞，保留已有模块族和经一层入口到达源码的候选。"""
    stem = module_stem_for_path(source)
    exact = {stem, *_pluralized_module_stems(stem)}
    families = related_test_stems_for_path(source)
    selected = set()
    for test in tests:
        if (
            test in direct
            or not test.endswith(".py")
            or test_file_subject_stem(test) in exact
            or test_path_subsystem_affinity_rank(test, source) is not None
            or any(related_stem_matches(Path(test).stem, family) for family in families)
        ):
            selected.add(test)
            continue
        # 普通请求沿用首条命中即停止的行为，明细在同一次查询中选出稳定的中间路径。
        matches = (
            path
            for dep in graph.dependencies_of(test)
            if (path := dep.replace("\\", "/")) in direct
        )
        match = next(matches, None) if via is None else min(matches, default=None)
        if match is not None:
            selected.add(test)
            if via is not None:
                via[test] = match

    # 例如 render_api.py 导入 render/output.py，仅追到直接导入该入口的同名测试。
    for module in direct:
        path = Path(module)
        if (
            path.suffix != ".py"
            or not path.stem.startswith(f"{scope}_")
            or _is_runnable_test_change(module)
            or not test_paths_have_compatible_package_scope(module, source)
        ):
            continue
        selected.update(_exact_importer_tests(module, source, graph, via))
    return selected


def _package_import_routes(source: str, direct: set[str], graph: Any) -> dict[str, str]:
    """只沿私有模块、包初始化文件、唯一上级入口的连续导入边查找入口测试。"""
    path = Path(source)
    if not path.stem.startswith("_") or path.stem.startswith("__"):
        return {}
    package = path.with_name("__init__.py").as_posix()
    if package not in direct:
        return {}
    modules = {
        item.replace("\\", "/")
        for item in graph.dependents_of(package)
        if not _is_runnable_test_change(item)
    }
    entry = unique_package_entry(source, modules)
    if entry is None:
        return {}
    expected = f"test_{Path(entry).stem}"
    routes = {}
    for candidate in graph.dependents_of(entry):
        test = candidate.replace("\\", "/")
        name = Path(test)
        if (
            name.suffix == ".py"
            and (
                name.stem == expected
                or (
                    name.stem.startswith(expected + "_")
                    and len(name.stem) > len(expected) + 1
                )
            )
            and _is_runnable_test_change(test)
            and test_paths_have_compatible_package_scope(test, source)
        ):
            routes[test] = entry
    return routes


def _test_reason(
    source: str,
    test: str,
    direct: set[str],
    via: dict[str, str],
    scoped: bool,
    package_routes: dict[str, str],
) -> dict[str, str]:
    """只解释最终选中的路径，导入证据优先于文件名启发式。"""
    test = test.replace("\\", "/")
    if test == source:
        return {"reason": "changed_test"}
    if test in direct:
        return {"reason": "direct_import"}
    if test in via:
        return {"reason": "indirect_import", "via": via[test]}
    if test in package_routes:
        return {
            "reason": "package_import",
            "via": package_routes[test],
            "package": Path(source).with_name("__init__.py").as_posix(),
        }
    stem = module_stem_for_path(source)
    subject = test_file_subject_stem(test)
    if subject == stem:
        return {"reason": "exact_name"}
    if subject in _pluralized_module_stems(stem):
        return {"reason": "plural_name"}
    if not _test_file_has_direct_stem_match(test, source):
        return {"reason": "module_family"}
    if scoped and test.endswith(".py"):
        # 限定范围已过滤纯同词变体。能留下的非精确名要么匹配子系统，要么属于模块族。
        if test_path_subsystem_affinity_rank(test, source) is not None:
            return {"reason": "subsystem"}
        return {"reason": "module_family"}
    return {"reason": "name_variant"}


def _add_importer_tests(
    mapping: dict[str, list[str]],
    graph: Any,
    *,
    known_paths: set[str] | None = None,
    reasons: _TestReasons | None = None,
) -> dict[str, list[str]]:
    """把直接导入和同目录父模块的测试证据并入映射（Issue #1557）。

    仅有明确归属的单词模块会收窄同词变体。直接导入、同目录父模块测试和自动
    发现提示始终保留。查询前统一为依赖图使用的 POSIX 路径。
    """
    merged: dict[str, list[str]] = {}
    for changed_file, tests in mapping.items():
        if DOCS_ONLY_TEST_HINT in tests:
            merged[changed_file] = tests
            continue
        source = changed_file.replace("\\", "/")
        direct = {path.replace("\\", "/") for path in graph.dependents_of(source)}
        importers = {
            path
            for path in direct
            if _is_runnable_test_file(path, TEST_DIRS, TEST_SUFFIXES)
        }
        candidates = set(tests)
        via: dict[str, str] | None = {} if reasons is not None else None
        package_routes: dict[str, str] = {}
        scope = None
        # 同目录的 foo.py 导入 foo_query.py 时，只补直接导入 foo.py 的
        # test_foo.py。按完整分词查找，避免遍历所有间接依赖。
        if source.endswith(".py"):
            helper = Path(source)
            scope = _qualified_suite_scope(helper, tests, importers, known_paths)
            if scope is not None:
                candidates = _scoped_test_candidates(
                    source, tests, direct, scope, graph, via
                )
            parts = helper.stem.split("_")
            for end in range(1, len(parts)):
                stem = "_".join(parts[:end])
                parent = helper.with_name(f"{stem}.py").as_posix()
                if not stem or parent not in direct:
                    continue
                importers.update(_exact_importer_tests(parent, source, graph, via))
            package_routes = _package_import_routes(source, direct, graph)
            importers.update(package_routes)
        merged[changed_file] = sorted(candidates | importers)
        if reasons is not None and via is not None:
            entries = {
                test: _test_reason(
                    source, test, direct, via, scope is not None, package_routes
                )
                for test in merged[changed_file]
                if not test.startswith("(")
            }
            if entries:
                reasons[changed_file] = entries
    return merged


def _is_runnable_test_change(path: str) -> bool:
    """Return True when a changed path is itself a direct test target."""
    return _is_runnable_test_file(path, TEST_DIRS, TEST_SUFFIXES)


def _is_test_only_change_set(changed_files: list[str]) -> bool:
    """Return True when every changed file is a runnable test file."""
    return bool(changed_files) and all(
        _is_runnable_test_change(path) for path in changed_files
    )


def _load_dependency_graph(project_root: str | None) -> Any | None:
    """Build the dependency graph, returning None when analysis is unavailable."""
    cached = load_cached_dependency_graph(project_root)
    if cached is not None:
        return cached
    try:
        # Issue #1591：逐文件校验索引证据，避免每次从源码完整重建导入图。
        verified = load_verified_index_graph(project_root)
    except Exception:
        logger.debug("verified index graph failed; rebuilding", exc_info=True)
        verified = None
    if verified is not None:
        return verified
    try:
        return DependencyGraph(project_root or ".")
    except Exception:
        return None


def _build_test_only_change_impact_result(
    request: ChangeImpactRequest,
) -> dict[str, Any]:
    """Build a fast change-impact response for test-only edits.

    Runnable test files are already the exact verification targets. Avoid
    walking the whole dependency graph, building a call graph, or syncing the
    AST cache when the diff cannot alter runtime dependency edges.
    """
    tests_to_run = sorted(dict.fromkeys(request.changed_files))
    test_mapping = {path: [path] for path in tests_to_run}
    default_test_command = detect_default_test_command(request.project_root)
    verification = _build_verification_plan(
        request.changed_files,
        tests_to_run,
        test_mapping,
        default_test_command,
    )
    strategy = _build_verification_strategy(
        changed_count=len(request.changed_files),
        tests_to_run=tests_to_run,
        verification=verification,
        resource_profile=request.resource_profile,
    )
    agent_summary = build_agent_summary(
        AgentSummaryContext(
            risk="low",
            changed_files=request.changed_files,
            scope_paths=request.scope_paths,
            verification=verification,
            strategy=strategy,
            affected_count=0,
            tests_to_run_count=len(tests_to_run),
        )
    )
    result = build_change_impact_response(
        ChangeImpactResponseContext(
            request=request,
            risk="low",
            affected=set(),
            file_impacts=[
                {
                    "file": path,
                    "direct_dependents": [],
                    "total_affected": 0,
                    "test_only": True,
                }
                for path in request.changed_files
            ],
            visible_tests=tests_to_run[:TESTS_TO_RUN_DISPLAY_LIMIT],
            all_tests=tests_to_run,
            verification=verification,
            strategy=strategy,
            test_mapping=test_mapping,
            agent_summary=agent_summary,
        )
    )
    result["analysis_fast_path"] = "test_only"
    if request.explain_tests:
        result["test_reasons"] = {
            path: {path: {"reason": "changed_test"}} for path in tests_to_run
        }
    return result


def _build_verification_strategy(
    *,
    changed_count: int,
    tests_to_run: list[str],
    verification: dict[str, Any],
    resource_profile: str = RESOURCE_PROFILE_DEFAULT,
) -> dict[str, Any]:
    """Build an action-oriented verification strategy for agents."""
    default_command = DefaultTestCommand(
        verification["test_runner"],
        verification["default_test_command"],
        verification.get("_pytest_marker"),
        verification.get("_pytest_config_root"),
    )
    # 展示长度不能改变验证集合；每个子进程使用有界批次。
    focused_steps = (
        build_test_commands(default_command, tests_to_run)
        if verification["test_required"] and tests_to_run
        else []
    )
    focused_command = join_verification_steps(focused_steps)
    final_command = verification["verification_command"]

    steps, strategy, hint = _select_verification_path(
        verification=verification,
        focused_command=focused_command,
        final_command=final_command,
    )
    if focused_steps and steps[0] == focused_command:
        steps = [*focused_steps, *steps[1:]]
    hint = _append_large_dirty_hint(hint, changed_count)

    strategy_payload = {
        "focused_test_command": focused_command,
        "verification_strategy": strategy,
        "verification_steps": steps,
        "verification_hint": hint,
    }
    if resource_profile == RESOURCE_PROFILE_LOCAL_LOW_IMPACT:
        return _with_local_low_impact_profile(
            strategy_payload,
            verification=verification,
            focused_command=focused_command,
            focused_steps=focused_steps,
            final_command=final_command,
        )
    return strategy_payload


def _with_local_low_impact_profile(
    strategy: dict[str, Any],
    *,
    verification: dict[str, Any],
    focused_command: str,
    focused_steps: list[str],
    final_command: str,
) -> dict[str, Any]:
    """Attach local low-impact pytest commands while preserving CI intent."""
    if not verification["test_required"] or verification["test_runner"] != "pytest":
        return strategy

    # 本地降载只调整每一步的资源参数，不得遗漏默认门禁或已知测试。
    local_steps = [
        _low_impact_pytest_command(command)
        for command in strategy["verification_steps"]
    ]
    local_command = join_verification_steps(local_steps)
    final_command = join_verification_steps(strategy["verification_steps"])
    label = (
        "local_low_impact_focused_then_ci"
        if focused_command and focused_command != final_command
        else "local_low_impact_then_ci"
    )
    # #1617：长命令按字段名引用，不在提示文案里整段重复 ci_verification_command。
    hint = (
        "Run the low-impact local verification command while iterating; "
        f"keep {command_ref('ci_verification_command', final_command)} as the CI "
        "or queue-boundary verification command."
    )
    return {
        **strategy,
        "resource_profile": RESOURCE_PROFILE_LOCAL_LOW_IMPACT,
        "low_impact_focused_test_command": (
            join_verification_steps(
                [_low_impact_pytest_command(step) for step in focused_steps]
            )
        ),
        "local_verification_command": local_command,
        "ci_verification_command": final_command,
        "verification_strategy": label,
        "verification_steps": local_steps,
        "verification_hint": hint,
    }


def _low_impact_pytest_command(command: str) -> str:
    """Rewrite a pytest command so it is friendlier to an interactive machine."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return command

    prefix: list[str]
    rest: list[str]
    if parts[:3] == ["uv", "run", "pytest"]:
        prefix = parts[:3]
        rest = parts[3:]
    elif parts and parts[0].endswith("pytest"):
        prefix = parts[:1]
        rest = parts[1:]
    else:
        return command

    normalized_rest = _drop_pytest_quiet_and_worker_flags(rest)
    # nice(1) is POSIX-only; skip the prefix on Windows to keep commands runnable.
    nice_prefix = [] if sys.platform == "win32" else ["nice", "-n", "15"]
    return shlex.join([*nice_prefix, *prefix, *normalized_rest, "-n", "2", "-q"])


def _drop_pytest_quiet_and_worker_flags(parts: list[str]) -> list[str]:
    """Remove command-level pytest quiet/xdist flags before applying local caps."""
    normalized: list[str] = []
    skip_next = False
    for part in parts:
        if skip_next:
            skip_next = False
            continue
        if part == "-q":
            continue
        if part in {"-n", "--numprocesses"}:
            skip_next = True
            continue
        if part.startswith("-n=") or part.startswith("--numprocesses="):
            continue
        normalized.append(part)
    return normalized


def _select_verification_path(
    *,
    verification: dict[str, Any],
    focused_command: str,
    final_command: str,
) -> tuple[list[str], str, str]:
    """Choose verification steps, strategy label, and hint text."""
    if not verification["test_required"]:
        return (
            ["git diff --check"],
            "docs_only",
            "Docs-only diff; skip pytest unless code changes are added.",
        )
    if focused_command and focused_command != final_command:
        return (
            [focused_command, final_command],
            "focused_then_default",
            "Run focused tests while iterating; run the default suite once at the "
            "queue boundary because unmapped runtime changes remain.",
        )
    return (
        [final_command],
        "single_command",
        "Run the recommended verification command for this diff.",
    )


def _append_large_dirty_hint(hint: str, changed_count: int) -> str:
    """Append large-diff guidance without obscuring the primary hint."""
    if changed_count > LARGE_DIRTY_DIFF_THRESHOLD:
        return (
            f"{hint} Large dirty worktree detected ({changed_count} changed files); "
            "avoid rerunning the default suite after every tiny edit."
        )
    return hint


def _ensure_ast_cache(
    project_root: str | None,
    changed_files: list[str],
) -> Any | None:
    """Return an open ASTCache, auto-indexing if the cache is empty or stale.

    Returns None when project_root is None or indexing fails entirely.
    The caller is responsible for calling cache.close() when done.
    """
    if not project_root or not changed_files:
        return None
    try:
        from ....ast_cache import ASTCache

        cache = ASTCache(project_root)
        stats = cache.get_stats()
        if stats.get("total_files", 0) == 0:
            cache.index_project(max_files=2000)
        else:
            from ....incremental_sync import IncrementalSync

            sync = IncrementalSync(cache)
            changes = sync.get_changes()
            if changes["new"] or changes["modified"] or changes["deleted"]:
                sync.sync(max_files=2000)
        return cache
    except Exception:
        logger.debug("AST cache auto-index failed", exc_info=True)
        return None


def _symbol_dict(s: dict[str, Any]) -> dict[str, Any]:
    """Build a compact symbol dict for cache-enrichment output."""
    name = s.get("name") or s.get("text", "")
    return {"name": name, "kind": s.get("kind", "unknown"), "line": s.get("line", 0)}


def _file_symbol_dict(rel: str, symbols: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the enriched file entry for _enrich_with_cache_symbols."""
    valid = [s for s in symbols if s.get("name") or s.get("text")]
    return {
        "file": rel,
        "symbol_count": len(symbols),
        "symbols": [_symbol_dict(s) for s in valid][:50],
    }


def _affected_symbol_dict(rel: str, s: dict[str, Any]) -> dict[str, Any]:
    """Build one result entry for _find_affected_symbols."""
    name = s.get("name") or s.get("text", "")
    return {
        "file": rel,
        "name": name,
        "kind": s.get("kind", "unknown"),
        "line": s.get("line", 0),
    }


def _inject_cs_into_impact(
    fi: dict[str, Any], changed_symbols: list[dict[str, Any]]
) -> None:
    """Inject changed-symbol metadata into a file-impact row (in-place)."""
    rel = fi.get("file", "")
    for cs in changed_symbols:
        if cs["file"] == rel:
            fi["symbols"] = cs["symbols"][:10]
            fi["symbol_count"] = cs["symbol_count"]
            return


def _hot_zone_factor(row: Any) -> dict[str, Any]:
    """Build one hot-zone risk-factor dict from a hot-rows query result."""
    reason = (
        f"hot zone: {row['file_path']} "
        f"symbol_id={row['symbol_id']} "
        f"modified {row['mod_count_30d']} times in 30 days"
    )
    return {
        "factor": "hot_zone",
        "reason": reason,
        "severity": "warn",
        "mod_count_30d": int(row["mod_count_30d"]),
        "file_path": row["file_path"],
    }


def _class_result_dict(
    file_path: str, language: str, class_dict: dict[str, Any]
) -> dict[str, Any]:
    """Build one semantic-classification result entry."""
    return {
        "file": file_path,
        "language": language,
        "change_count": len(class_dict.get("classifications", [])),
        **class_dict,
    }


def _enrich_with_cache_symbols(
    changed_files: list[str],
    cache: Any,
) -> list[dict[str, Any]]:
    """Enrich changed files with symbol-level detail from the AST cache.

    Returns a list of dicts, one per changed file that has indexed symbols,
    with keys: file, symbols (list of {name, kind, line}), symbol_count.
    """
    if cache is None:
        return []
    conn = cache.get_conn()
    enriched: list[dict[str, Any]] = []
    for rel in changed_files:
        try:
            row = conn.execute(
                "SELECT symbols_json FROM ast_index WHERE file_path = ?",
                (rel,),
            ).fetchone()
        except Exception:
            continue
        if row is None:
            continue
        try:
            import json

            sym_data = json.loads(row["symbols_json"])
        except Exception:
            continue
        symbols = sym_data.get("symbols", [])
        if not symbols:
            continue
        enriched.append(_file_symbol_dict(rel, symbols))
    return enriched


def _find_affected_symbols(
    affected_files: set[str],
    cache: Any,
) -> list[dict[str, Any]]:
    """Look up top-level symbols in affected (dependent) files.

    Returns a list of {file, name, kind} for each file that has symbols
    indexed in the cache.  Limited to 200 entries to keep the response small.
    """
    if cache is None or not affected_files:
        return []
    conn = cache.get_conn()
    results: list[dict[str, Any]] = []
    for rel in sorted(affected_files):
        try:
            row = conn.execute(
                "SELECT symbols_json FROM ast_index WHERE file_path = ?",
                (rel,),
            ).fetchone()
        except Exception:
            continue
        if row is None:
            continue
        try:
            import json

            sym_data = json.loads(row["symbols_json"])
        except Exception:
            continue
        for s in sym_data.get("symbols", []):
            name = s.get("name") or s.get("text", "")
            if name and s.get("kind") in (
                "function",
                "class",
                "method",
                "variable",
            ):
                results.append(_affected_symbol_dict(rel, s))
                if len(results) >= 200:
                    return results
    return results


def _build_change_impact_result(request: ChangeImpactRequest) -> dict[str, Any]:
    """Build the full change-impact response for changed files."""
    if _is_test_only_change_set(request.changed_files):
        return _build_test_only_change_impact_result(request)

    reasons: _TestReasons | None = {} if request.explain_tests else None
    # 仅实时工作区的纯文档摘要可跳过构图。完整报告、混合改动及快照读取
    # 仍走原路径；后面的热度、文档漂移与约束检查必须照常执行。
    docs_summary = (
        request.mode == "diff"
        and request.agent_summary_only
        and not request.read_only
        and bool(request.changed_files)
        and all(
            _is_docs_only_change(path)
            and Path(path).suffix.lower() not in GRAPH_SOURCE_EXTS
            for path in request.changed_files
        )
    )
    if docs_summary:
        affected: set[str] = set()
        file_impacts: list[dict[str, Any]] = [
            {"file": path} for path in request.changed_files
        ]
        risk = "low"
        test_mapping = (
            _find_test_files(request.changed_files, set())
            if request.include_tests
            else {}
        )
        all_tests: list[str] = []
        provenance: dict[str, Any] = {
            "source": "skipped_docs_only",
            "index_files": 0,
            "source_files": 0,
        }
    else:
        graph = _load_dependency_graph(request.project_root)
        affected, file_impacts = _build_file_impacts(request.changed_files, graph)
        risk = (
            _assess_risk(request.changed_files, affected, graph) if graph else "unknown"
        )
        test_mapping, all_tests = _build_test_plan(
            request.changed_files,
            graph,
            request.include_tests,
            reasons=reasons,
            project_root=request.project_root,
        )
        provenance = dependency_graph_provenance(graph)
    default_test_command = detect_default_test_command(request.project_root)
    verification = _build_verification_plan(
        request.changed_files,
        all_tests,
        test_mapping,
        default_test_command,
    )
    strategy = _build_verification_strategy(
        changed_count=len(request.changed_files),
        tests_to_run=all_tests,
        verification=verification,
        resource_profile=request.resource_profile,
    )
    visible_tests = all_tests[:TESTS_TO_RUN_DISPLAY_LIMIT]

    call_graph_data: dict[str, Any] | None = None
    if (
        not docs_summary
        and request.project_root
        and request.changed_files
        and not request.read_only
    ):
        cg_result = compute_call_graph_impact(
            request.project_root,
            request.changed_files,
            allow_full_scan=not request.agent_summary_only,
        )
        if cg_result is not None:
            call_graph_data = cg_result.to_dict()
            if call_graph_data.get("high_risk_functions") and risk == "low":
                risk = "medium"

    agent_summary = build_agent_summary(
        AgentSummaryContext(
            risk=risk,
            changed_files=request.changed_files,
            scope_paths=request.scope_paths,
            verification=verification,
            strategy=strategy,
            affected_count=len(affected),
            tests_to_run_count=len(all_tests),
        )
    )

    result = build_change_impact_response(
        ChangeImpactResponseContext(
            request=request,
            risk=risk,
            affected=affected,
            file_impacts=file_impacts,
            visible_tests=visible_tests,
            all_tests=all_tests,
            verification=verification,
            strategy=strategy,
            test_mapping=test_mapping,
            agent_summary=agent_summary,
        )
    )
    # Issue #1591：如实说明导入图证据来自索引、源码重建还是不可用。
    result["dependency_graph"] = provenance
    if reasons:
        result["test_reasons"] = reasons

    if call_graph_data is not None:
        result["call_graph_impact"] = call_graph_data

    # Read temporal hot-zone risk BEFORE the auto-index re-runs — that
    # path would call ``_write_activation_for_file`` for any modified
    # source file and overwrite seeded rows. The verdict bump needs the
    # CURRENT activation state, not the freshly-recomputed one.
    result = _attach_hot_zone_risk(result, request)

    result = _attach_doc_drift_hints(result, request.changed_files)

    if request.agent_summary_only:
        return _attach_constraint_violations(result, request, affected)

    cache = (
        None
        if request.read_only
        else _ensure_ast_cache(request.project_root, request.changed_files)
    )
    try:
        changed_symbols = _enrich_with_cache_symbols(request.changed_files, cache)
        if changed_symbols:
            result["changed_symbols"] = changed_symbols
            total_syms = sum(f["symbol_count"] for f in changed_symbols)
            result["changed_symbol_count"] = total_syms
            for fi in file_impacts:
                _inject_cs_into_impact(fi, changed_symbols)
        affected_symbols = _find_affected_symbols(affected, cache)
        if affected_symbols:
            result["affected_symbols"] = affected_symbols
            result["affected_symbol_count"] = len(affected_symbols)
    except Exception:
        logger.debug("AST cache enrichment failed", exc_info=True)
    finally:
        if cache is not None:
            try:
                cache.close()
            except Exception:
                pass

    return _attach_constraint_violations(result, request, affected)


# Per Feature 2 spec — symbols modified >= this many times in 30 days are
# flagged as hot zones, which forces verdict at least CAUTION.
_HOT_ZONE_THRESHOLD = 5


def _attach_hot_zone_risk(
    result: dict[str, Any],
    request: ChangeImpactRequest,
) -> dict[str, Any]:
    """用已计算的改动文件热度追加风险因子，未完成或缺失证据单独保留诊断。

    只有可信次数达到阈值才按既有规则提升 CAUTION；pending、disabled 和未知
    状态不能利用遗留次数升级风险，也不能被描述为已证明无热点。
    """
    if not request.changed_files or not request.project_root:
        result.setdefault("risk_factors", result.get("risk_factors", []))
        return result

    hot_rows, diagnostic = _hot_zone_symbols_for_files(
        request.project_root, request.changed_files
    )
    result["activation_diagnostic"] = diagnostic
    # 调用方始终提供 agent_summary；精简响应必须保留同一不可用原因。
    result["agent_summary"]["activation_diagnostic"] = diagnostic
    existing_factors = list(result.get("risk_factors", []) or [])
    if not hot_rows:
        result["risk_factors"] = existing_factors
        return result

    for row in hot_rows:
        existing_factors.append(_hot_zone_factor(row))
    result["risk_factors"] = existing_factors
    # Bump verdict — CAUTION wins over INFO / REVIEW. UNSAFE may later
    # win via constraint-violation escalation; we never downgrade.
    current = result.get("verdict", "INFO")
    if current not in ("CAUTION", "UNSAFE"):
        result["verdict"] = "CAUTION"
        summary = result.get("agent_summary")
        if isinstance(summary, dict):
            summary["verdict"] = "CAUTION"
    return result


def _hot_zone_symbols_for_files(
    project_root: str,
    changed_files: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """仅读取改动文件的已计算热度，同时区分正常无热点与不可用证据。"""
    db_path = resolve_index_path(project_root)
    if not db_path.is_file():
        return [], {"available": False, "reason": "ACTIVATION_INDEX_MISSING"}

    placeholders = ",".join(["?"] * len(changed_files))
    # 占位符只由问号组成，所有文件名仍经绑定参数传入。
    sql = (
        "SELECT symbol_id, file_path, mod_count_30d, activation_state "  # nosec B608
        "FROM ast_symbol_activation "
        f"WHERE file_path IN ({placeholders}) "
        "ORDER BY mod_count_30d DESC"
    )
    import sqlite3

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10
        )
        conn.row_factory = sqlite3.Row
        rows = conn.execute(sql, changed_files).fetchall()
        hot: list[dict[str, Any]] = []
        unavailable: set[str] = set()
        seen: set[str] = set()
        for row in rows:
            seen.add(row["file_path"])
            count = row["mod_count_30d"]
            if (
                row["activation_state"] != "computed"
                or type(count) is not int
                or count < 0
            ):
                unavailable.add(row["file_path"])
            elif count >= _HOT_ZONE_THRESHOLD:
                hot.append(dict(row))
        if unavailable:
            return hot, {
                "available": False,
                "reason": "ACTIVATION_NOT_COMPUTED",
                "files": sorted(unavailable | (set(changed_files) - seen)),
            }
        if missing := set(changed_files) - seen:
            return hot, {
                "available": False,
                "reason": "ACTIVATION_ROWS_MISSING",
                "files": sorted(missing),
            }
        return hot, {"available": True, "reason": None}
    except sqlite3.DatabaseError as exc:
        logger.debug("hot zone lookup failed: %s", exc)
        return [], {
            "available": False,
            "reason": "ACTIVATION_INDEX_UNAVAILABLE",
            "error": str(exc),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


_CLI_SURFACE_FILES = frozenset(
    {
        "tree_sitter_analyzer/cli_main.py",
        "tree_sitter_analyzer/cli/argument_parser_builder.py",
        "tree_sitter_analyzer/mcp/_tool_registry.py",
    }
)
# Directories that, when any .py file changes, indicate CLI surface edits.
_CLI_SURFACE_PREFIXES = ("tree_sitter_analyzer/cli/argument_groups/",)
# Files that contribute to facade-actions.md generation but live outside mcp/tools/.
_FACADE_DOC_FILES = frozenset(
    {
        "tree_sitter_analyzer/mcp/facade_map.py",
        "tree_sitter_analyzer/mcp/_tool_registry.py",
    }
)
_FACADE_TOOL_PREFIX = "tree_sitter_analyzer/mcp/tools/"
_FACADE_TOOL_EXCLUDE = frozenset(
    {
        "tree_sitter_analyzer/mcp/tools/utils",
        "tree_sitter_analyzer/mcp/tools/__pycache__",
    }
)


def _attach_doc_drift_hints(
    result: dict[str, Any],
    changed_files: list[str],
) -> dict[str, Any]:
    """Append deterministic doc-drift verification steps for known CLI/MCP surfaces.

    Resolves Issue #732: when CLI argument registration or facade action
    parameters change, change-impact must surface the follow-up obligations:
    - cli_main.py / argument_groups/*.py / _tool_registry.py → README count contracts
    - mcp/tools/*.py / facade_map.py / _tool_registry.py → facade-actions.md regen
    """
    normalized = [f.replace("\\", "/") for f in changed_files]
    cli_changed = any(
        f in _CLI_SURFACE_FILES
        or any(f.startswith(pfx) and f.endswith(".py") for pfx in _CLI_SURFACE_PREFIXES)
        for f in normalized
    )
    facade_changed = any(
        f in _FACADE_DOC_FILES
        or (
            f.startswith(_FACADE_TOOL_PREFIX)
            and not any(f.startswith(ex) for ex in _FACADE_TOOL_EXCLUDE)
            and f.endswith(".py")
        )
        for f in normalized
    )

    extra_steps: list[str] = []
    if cli_changed:
        extra_steps.append(
            "uv run pytest tests/governance/test_postmortem_guards.py::test_readme_counts_match_registry -x"
        )
    if facade_changed:
        extra_steps.append(
            "uv run python scripts/generate_facade_actions_doc.py && "
            "uv run pytest tests/unit/docs/test_facade_actions_doc_drift.py -x"
        )

    if not extra_steps:
        return result

    result["doc_drift_checks"] = extra_steps
    # Append to the top-level verification_steps list that agents consume.
    # (verification_strategy is a string label, not a nested dict.)
    steps = result.get("verification_steps") or []
    result["verification_steps"] = list(steps) + extra_steps
    return result


def _attach_constraint_violations(
    result: dict[str, Any],
    request: ChangeImpactRequest,
    affected: set[str],
) -> dict[str, Any]:
    """Decorate the change-impact result with persisted constraint violations.

    Two effects (per Feature 3 spec):

    1. Always add a ``constraint_violations`` field (possibly empty)
       so agent callers can branch on its presence rather than catching
       KeyError. Cheap to compute on a fresh repo: the lookup short-
       circuits when the DB doesn't exist.

    2. When error-severity violations touch the diff (caller_file or
       callee_file is in changed_files OR the affected blast radius),
       promote the verdict to UNSAFE. Warn-only → CAUTION. "Diff says
       SAFE but constraints say UNSAFE" is the failure mode the spec
       explicitly cannot ship.
    """
    candidate_files = set(request.changed_files) | set(affected or set())
    if not candidate_files:
        result.setdefault("constraint_violations", [])
        return result

    rows = violations_for_files(request.project_root, candidate_files)
    cv_payload = [constraint_risk_factor(r) for r in rows]
    result["constraint_violations"] = cv_payload

    new_verdict = verdict_from_violations(rows)
    if new_verdict is not None:
        result["verdict"] = new_verdict
        summary = result.get("agent_summary")
        if isinstance(summary, dict):
            summary["verdict"] = new_verdict
    return result


_build_no_changes_result = build_no_changes_result
_build_agent_summary = build_agent_summary
_build_change_impact_response = build_change_impact_response


def _classify_changed_files(
    changed_files: list[str],
    project_root: str | None,
) -> list[dict[str, Any]]:
    """Run semantic_classify over a list of changed files; best-effort.

    Used by change_impact to attach a per-file semantic_change summary when
    callers opt in. Returns an empty list when:
      - no files provided
      - project_root is None (we need it to git-show old sources)
      - any individual file fails to classify (we skip, don't raise)

    Each result row mirrors the SemanticClassifyTool response shape so
    downstream agents can branch on the same keys (dominant_category,
    risk_level, change_count).
    """
    if not changed_files or not project_root:
        return []

    try:
        from ....ast_diff import ASTDiffer
        from ....project_graph import _language_from_ext
        from ....semantic_change_classifier import SemanticChangeClassifier
    except Exception:
        # If any of the required modules can't be imported (e.g. in a
        # bare-minimum install), degrade silently to "no semantic data".
        return []

    differ = ASTDiffer()
    results: list[dict[str, Any]] = []
    for file_path in changed_files:
        language = _language_from_ext(file_path) or ""
        if not language:
            continue
        try:
            import subprocess  # nosec B404 - fixed git command

            old_proc = subprocess.run(  # nosec B603,B607
                ["git", "show", f"HEAD:{file_path}"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                cwd=project_root,
            )
            old_source = old_proc.stdout if old_proc.returncode == 0 else ""
            new_path = Path(project_root) / file_path
            if new_path.is_file():
                new_source = new_path.read_text("utf-8", "replace")
            else:
                new_source = ""
            diff = differ.diff_strings(
                old_source=old_source,
                new_source=new_source,
                language=language,
                old_file=file_path,
                new_file=file_path,
            )
            classification = SemanticChangeClassifier(file_path=file_path).classify(
                diff
            )
            class_dict = classification.to_dict()
            results.append(_class_result_dict(file_path, language, class_dict))
        except Exception:
            # One bad file should not poison the whole batch.
            continue
    return results
