"""change-impact 逐文件校验索引依赖图的行为测试（Issue #1591）。"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
from itertools import pairwise
from pathlib import Path

import pytest

from tests.unit._ast_cache_helpers import legacy_cache
from tree_sitter_analyzer.cache.schema import CURRENT_SCHEMA_VERSION
from tree_sitter_analyzer.core.parser import Parser
from tree_sitter_analyzer.mcp.tools.utils import change_impact_analysis as analysis
from tree_sitter_analyzer.mcp.tools.utils import change_impact_index_graph as ig
from tree_sitter_analyzer.mcp.tools.utils.change_impact_cached_graph import (
    CachedDependencyGraph,
)
from tree_sitter_analyzer.project_graph import DependencyGraph

_FIXTURE = {
    "pkg/__init__.py": "",
    "pkg/sub.py": "VALUE = 1\n",
    "pkg/b.py": "def helper():\n    return 1\n",
    "pkg/a.py": (
        "from .b import helper\n"
        "from . import sub as alias\n"
        "import pkg.sub as dotted\n\n\n"
        "def run():\n    return helper() + alias.VALUE + dotted.VALUE\n"
    ),
    "pkg/selfref.py": "import pkg.selfref\n",
    "pkg/dyn.py": (
        "import importlib\n\nfrom .b import helper\n\n"
        "loader = importlib.import_module\nmod = loader('pkg.sub')\n"
    ),
    "web/util.js": "export const x = 1;\n",
    "web/app.js": "import { x } from './util';\nconst y = require('./util');\n",
    "tests/test_b.py": (
        "from pkg.b import helper\n\n\ndef test_helper():\n    assert helper() == 1\n"
    ),
    "tests/test_sub.py": (
        "from pkg import sub\n\n\ndef test_value():\n    assert sub.VALUE == 1\n"
    ),
}
_EDITED = "pkg/b.py"


def _write_fixture(root: Path) -> None:
    for rel, text in _FIXTURE.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _index_project(root: Path) -> None:
    cache = legacy_cache(str(root))
    try:
        cache.index_project(max_files=50)
    finally:
        cache.close()


def _edit(root: Path) -> None:
    (root / _EDITED).write_text("def helper():\n    return 2\n", encoding="utf-8")


def _git_commit(root: Path) -> None:
    for command in (
        ["git", "init", "-q"],
        ["git", "add", "."],
        [
            "git",
            "-c",
            "user.name=TSA Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "baseline",
        ],
    ):
        subprocess.run(command, cwd=root, check=True, capture_output=True)


@pytest.fixture
def indexed_edited(tmp_path: Path) -> Path:
    _write_fixture(tmp_path)
    _index_project(tmp_path)
    _edit(tmp_path)
    return tmp_path


@pytest.fixture
def git_indexed_edited(tmp_path: Path) -> Path:
    # 先提交再建索引，索引库不进入 git，diff 只包含被编辑文件。
    _write_fixture(tmp_path)
    _git_commit(tmp_path)
    _index_project(tmp_path)
    _edit(tmp_path)
    return tmp_path


def test_indexed_impact_graph_parses_only_the_edited_file(indexed_edited, monkeypatch):
    # Issue #1591：已索引项目只改一个文件时，导入图只能完整解析这个文件，
    # 也不能再为全量内容缓存键重读整个项目。
    parsed: list[str] = []
    original = Parser.parse_file

    def counting_parse(self, file_path, language):
        parsed.append(Path(file_path).relative_to(indexed_edited).as_posix())
        return original(self, file_path, language)

    key_calls: list[str] = []
    monkeypatch.setattr(Parser, "parse_file", counting_parse)
    monkeypatch.setattr(
        DependencyGraph,
        "_cache_key_for",
        staticmethod(lambda root: key_calls.append(root)),
    )
    graph = analysis._load_dependency_graph(str(indexed_edited))
    # os.walk 顺序随平台而异，按路径排序后精确比对。
    assert sorted(parsed) == [_EDITED, "pkg/dyn.py"]
    assert key_calls == []
    assert graph.dependents_of(_EDITED) == ["pkg/a.py", "pkg/dyn.py", "tests/test_b.py"]


def test_verified_index_graph_matches_source_graph(indexed_edited):
    # Issue #1591：索引证据与源码重建的节点、边（含 #1557 子模块边与自导入边）完全一致。
    verified = ig.load_verified_index_graph(str(indexed_edited))
    source = DependencyGraph(str(indexed_edited))
    assert (verified.nodes(), verified.edges()) == (source.nodes(), source.edges())


def test_verified_index_graph_reports_evidence_counts(indexed_edited):
    # Issue #1591：被编辑文件与动态加载文件从源码解析，其余 8 个文件复用索引。
    graph = ig.load_verified_index_graph(str(indexed_edited))
    assert ig.dependency_graph_provenance(graph) == {
        "source": "index+source",
        "index_files": 8,
        "source_files": 2,
    }


def test_impact_output_identical_to_source_build(git_indexed_edited, monkeypatch):
    # Issue #1591：测试计划、验证命令与 call_graph_impact 与源码重建逐字相同。
    from tree_sitter_analyzer.mcp.tools.change_impact_tool import ChangeImpactTool

    # 两次运行都不自动同步索引，保证二者看到同一份索引状态。
    monkeypatch.setattr(analysis, "_ensure_ast_cache", lambda *_args: None)
    tool = ChangeImpactTool(str(git_indexed_edited))
    args = {"mode": "diff", "output_format": "json"}
    indexed = asyncio.run(tool.execute(args))
    monkeypatch.setattr(analysis, "load_verified_index_graph", lambda _root: None)
    rebuilt = asyncio.run(tool.execute(args))
    assert indexed.pop("dependency_graph")["source"] == "index+source"
    assert rebuilt.pop("dependency_graph")["source"] == "source"
    assert indexed == rebuilt
    assert indexed["tests_to_run"] == ["tests/test_b.py"]


def test_compact_impact_reports_graph_source(git_indexed_edited):
    # Issue #1591：默认紧凑输出同样如实说明导入图证据来源。
    from tree_sitter_analyzer.mcp.tools.change_impact_tool import ChangeImpactTool

    result = asyncio.run(
        ChangeImpactTool(str(git_indexed_edited)).execute(
            {"mode": "diff", "output_format": "json", "agent_summary_only": True}
        )
    )
    assert result["dependency_graph"] == {
        "source": "index+source",
        "index_files": 8,
        "source_files": 2,
    }


def test_load_dependency_graph_rebuilds_from_source_without_index(tmp_path):
    _write_fixture(tmp_path)
    graph = analysis._load_dependency_graph(str(tmp_path))
    assert ig.dependency_graph_provenance(graph) == {
        "source": "source",
        "index_files": 0,
        "source_files": 10,
    }


def test_load_dependency_graph_falls_back_when_index_graph_raises(
    indexed_edited, monkeypatch
):
    def broken(_root):
        raise RuntimeError("boom")

    monkeypatch.setattr(analysis, "load_verified_index_graph", broken)
    graph = analysis._load_dependency_graph(str(indexed_edited))
    assert ig.dependency_graph_provenance(graph)["source"] == "source"


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("none", ("unavailable", 0)),
        ("certified", ("certified_index", 2)),
        ("double", ("unknown", 0)),
    ],
)
def test_provenance_labels_non_verified_graphs(tmp_path, kind, expected):
    graph = {
        "none": None,
        "certified": CachedDependencyGraph(str(tmp_path), {"a.py", "b.py"}),
        "double": object(),
    }[kind]
    source, index_files = expected
    assert ig.dependency_graph_provenance(graph) == {
        "source": source,
        "index_files": index_files,
        "source_files": 0,
    }


def test_unmodified_index_uses_index_for_every_file(tmp_path):
    (tmp_path / "a.py").write_text("import b\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("value = 1\n", encoding="utf-8")
    _index_project(tmp_path)
    graph = ig.load_verified_index_graph(str(tmp_path))
    assert ig.dependency_graph_provenance(graph) == {
        "source": "index",
        "index_files": 2,
        "source_files": 0,
    }


def test_preserved_mtime_rewrite_is_reparsed(tmp_path):
    # Issue #1591：等长、等 mtime 的改写必须由内容哈希发现，不能沿用旧索引行。
    importer = tmp_path / "a.py"
    importer.write_text("import b\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("value = 2\n", encoding="utf-8")
    _index_project(tmp_path)
    before = importer.stat()
    importer.write_text("import c\n", encoding="utf-8")
    os.utime(importer, ns=(before.st_atime_ns, before.st_mtime_ns))
    graph = ig.load_verified_index_graph(str(tmp_path))
    assert graph.dependencies_of("a.py") == ["c.py"]


def test_unreadable_source_is_treated_as_changed(indexed_edited, monkeypatch):
    def unreadable(_path):
        raise OSError("gone")

    monkeypatch.setattr(ig, "file_content_hash", unreadable)
    graph = ig.load_verified_index_graph(str(indexed_edited))
    assert ig.dependency_graph_provenance(graph)["source_files"] == 10


def test_verified_graph_requires_project_root():
    assert ig.load_verified_index_graph(None) is None


def test_verified_graph_requires_index(tmp_path):
    _write_fixture(tmp_path)
    assert ig.load_verified_index_graph(str(tmp_path)) is None


@pytest.mark.parametrize("version", [1, CURRENT_SCHEMA_VERSION + 1])
def test_verified_graph_rejects_incompatible_schema(indexed_edited, version):
    conn = sqlite3.connect(indexed_edited / ".ast-cache" / "index.db")
    try:
        conn.execute("DELETE FROM ast_schema_version")
        conn.execute(
            "INSERT INTO ast_schema_version(version, applied_at, description) "
            "VALUES (?, 0, 'test')",
            (version,),
        )
        conn.commit()
    finally:
        conn.close()
    assert ig.load_verified_index_graph(str(indexed_edited)) is None


def test_verified_graph_rejects_unreadable_index(indexed_edited, monkeypatch):
    def broken_connect(*_args, **_kwargs):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(ig.sqlite3, "connect", broken_connect)
    assert ig.load_verified_index_graph(str(indexed_edited)) is None


def test_index_row_imports_skip_empty_text():
    row = {"imports_json": '[{"text": ""}, "from .b import helper"]'}
    imports = ig._imports_from_index_row(Parser(), row, "python")
    assert [imp["module_name"] for imp in imports] == [".b"]


def test_query_helper_includes_only_importing_parent_test(tmp_path):
    """2026-12-20：通过所属模块暴露的快照适配器漏选了生命周期测试。"""
    source = "pkg/index_snapshot_query.py"
    parent = "pkg/index_snapshot.py"
    exact = "tests/test_index_snapshot.py"
    direct = "tests/test_caller.py"
    other = "other/index_snapshot.py"
    partial = "pkg/index_snap.py"
    graph = CachedDependencyGraph(
        str(tmp_path), {source, parent, other, partial, direct, exact}
    )
    graph.add_edge(direct, source)
    for module in (parent, other, partial):
        graph.add_edge(module, source)
    graph.add_edge(exact, parent)
    graph.add_edge("tests/test_index_snapshot_stats.py", parent)
    graph.add_edge("other/tests/test_index_snapshot.py", other)
    graph.add_edge("tests/test_index_snap.py", partial)

    path = source.replace("/", "\\")
    reasons = {}
    mapping, tests = analysis._build_test_plan([path], graph, True, reasons=reasons)
    assert tests == [direct, exact]
    assert mapping[path] == [analysis.AUTO_DISCOVER_TEST_HINT, direct, exact]
    assert reasons == {
        path: {
            direct: {"reason": "direct_import"},
            exact: {"reason": "indirect_import", "via": parent},
        }
    }


@pytest.mark.parametrize("suffix", ["py", "ts"])
def test_parent_requires_both_python_and_test_import(tmp_path, suffix):
    """仅同名或跨语言的模块不应扩大测试选择。"""
    source = f"pkg/orders_query.{suffix}"
    parent = "pkg/orders.py"
    test = "tests/test_orders.py"
    graph = CachedDependencyGraph(str(tmp_path), {source, parent, test})
    graph.add_edge(parent, source)
    if suffix == "ts":
        graph.add_edge(test, parent)
    assert analysis._add_importer_tests({source: []}, graph) == {source: []}


_OUTPUT = "pkg/render/output.py"
_SUITE = "tests/unit/render/test_render_output.py"
_OTHER = "tests/unit/storage/test_file_output_manager.py"


@pytest.mark.parametrize("indexed", [False, True])
def test_scoped_suite_separates_shared_word_from_real_imports(tmp_path, indexed):
    # 2026-12-22：UQL 输出改动误选文件输出测试，却漏掉通过工具入口使用它的测试。
    files = {
        "pkg/__init__.py": "",
        "pkg/render/__init__.py": "from .output import show\n",
        _OUTPUT: "def show():\n    return 1\n",
        "pkg/render_api.py": "from pkg.render.output import show\n",
        "pkg/file_output_manager.py": "def save():\n    return 2\n",
        _SUITE: "from pkg.render.output import show\n",
        _OTHER: "from pkg.file_output_manager import save\n",
        "tests/test_output_manager.py": "from pkg.file_output_manager import save\n",
        "tests/test_surface.py": "from pkg.render.output import show\n",
        "tests/test_render_api.py": "from pkg.render_api import show\n",
        "tests/integration/test_output_cost.py": "from pkg.render import show\n",
    }
    for name, body in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    if indexed:
        _index_project(tmp_path)
        graph = ig.load_verified_index_graph(str(tmp_path))
    else:
        graph = DependencyGraph(str(tmp_path))
    assert graph is not None
    reasons = {}
    mapping, selected = analysis._build_test_plan(
        [_OUTPUT], graph, True, reasons=reasons
    )
    expected = [
        "tests/integration/test_output_cost.py",
        "tests/test_render_api.py",
        "tests/test_surface.py",
        _SUITE,
    ]
    assert mapping == {_OUTPUT: expected}
    assert selected == expected
    assert analysis._build_test_plan([_OUTPUT], graph, True) == (mapping, selected)
    assert reasons == {
        _OUTPUT: {
            "tests/integration/test_output_cost.py": {
                "reason": "indirect_import",
                "via": "pkg/render/__init__.py",
            },
            "tests/test_render_api.py": {
                "reason": "indirect_import",
                "via": "pkg/render_api.py",
            },
            "tests/test_surface.py": {"reason": "direct_import"},
            _SUITE: {"reason": "direct_import"},
        }
    }


def test_scoped_selection_keeps_exact_plural_local_and_changed_tests(tmp_path):
    local = "tests/unit/render/test_output_layout.py"
    exact = "tests/test_output.py"
    plural = "tests/test_outputs.py"
    importer = "tests/integration/test_foreign_output.py"
    nodes = {_OUTPUT, _SUITE, _OTHER, local, exact, plural, importer}
    graph = CachedDependencyGraph(str(tmp_path), nodes)
    graph.add_edge(_SUITE, _OUTPUT)
    graph.add_edge(importer, _OUTPUT)
    source = _OUTPUT.replace("/", "\\")
    reasons = {}
    mapping, selected = analysis._build_test_plan(
        [source, _OTHER], graph, True, reasons=reasons
    )
    assert mapping[source] == sorted([_SUITE, local, exact, plural, importer])
    assert mapping[_OTHER] == [_OTHER]
    assert selected == sorted(nodes - {_OUTPUT})
    assert reasons == {
        source: {
            _SUITE: {"reason": "direct_import"},
            importer: {"reason": "direct_import"},
            local: {"reason": "subsystem"},
            exact: {"reason": "exact_name"},
            plural: {"reason": "plural_name"},
        },
        _OTHER: {_OTHER: {"reason": "changed_test"}},
    }


@pytest.mark.parametrize(
    ("source", "suite", "imported"),
    [
        (_OUTPUT, _SUITE, False),
        (_OUTPUT, "tests/unit/test_render_output.py", True),
        (_OUTPUT, "tests/unit/render/test_output_layout.py", True),
        (
            "pkg/render/file_output.py",
            "tests/unit/render/test_render_file_output.py",
            True,
        ),
        ("pkg/render/output.js", "tests/unit/render/test_render_output.js", True),
    ],
)
def test_keep_variants_without_all_scope_evidence(tmp_path, source, suite, imported):
    graph = CachedDependencyGraph(str(tmp_path), {source, suite, _OTHER})
    if imported:
        graph.add_edge(suite, source)
    assert analysis._build_test_plan([source], graph, True)[1] == sorted(
        [suite, _OTHER]
    )


def test_new_facade_targets_require_exact_name_and_both_edges(tmp_path):
    api = "pkg/render_api.py"
    sibling = "pkg/render_admin.py"
    prefix = "pkg/renderer_ui.py"
    test = "tests/test_render_api.py"
    clients = {
        test: api,
        "tests/test_render_api_extra.py": api,
        "tests/test_unrelated.py": api,
        "tests/test_render_admin.py": sibling,
        "tests/test_renderer_ui.py": prefix,
        "packages/foreign/tests/test_render_api.py": api,
    }
    graph = CachedDependencyGraph(
        str(tmp_path), {_OUTPUT, _SUITE, api, sibling, prefix, *clients}
    )
    for module in (_SUITE, api, prefix):
        graph.add_edge(module, _OUTPUT)
    for client, module in clients.items():
        graph.add_edge(client, module)
    assert analysis._build_test_plan([_OUTPUT], graph, True)[1] == [test, _SUITE]


def test_top_level_package_does_not_establish_a_subsystem(tmp_path):
    # 2026-12-22：顶层包不是子系统，复用文件名匹配时的完整节点集合。
    source = "render/output.py"
    graph = CachedDependencyGraph(
        str(tmp_path), {source, "render/__init__.py", _SUITE, _OTHER}
    )
    graph.add_edge(_SUITE, source)
    assert analysis._build_test_plan([source], graph, True)[1] == [_SUITE, _OTHER]


def test_qualified_suite_does_not_drop_explicit_module_family(tmp_path):
    source = "tree_sitter_analyzer/cache/output.py"
    suite = "tests/unit/cache/test_cache_output.py"
    family = "tests/test_ast_cache.py"
    variant = "tests/test_ast_cache_output.py"
    graph = CachedDependencyGraph(
        str(tmp_path), {source, suite, family, variant, _OTHER}
    )
    graph.add_edge(suite, source)
    reasons = {}
    assert analysis._build_test_plan([source], graph, True, reasons=reasons)[1] == [
        family,
        variant,
        suite,
    ]
    assert reasons[source] == {
        family: {"reason": "module_family"},
        variant: {"reason": "module_family"},
        suite: {"reason": "direct_import"},
    }


def test_reasons_are_per_source_and_skip_hints(tmp_path):
    """2026-12-23：合并测试列表时保留每个改动的独立理由，不能为提示编造测试。"""
    graph = CachedDependencyGraph(str(tmp_path), {_OUTPUT, _OTHER})
    reasons = {}
    sources = [_OUTPUT, _OTHER, "docs/guide.md", "pkg/absent.py"]
    mapping, selected = analysis._build_test_plan(sources, graph, True, reasons=reasons)
    assert selected == [_OTHER]
    assert mapping["docs/guide.md"] == [analysis.DOCS_ONLY_TEST_HINT]
    assert mapping["pkg/absent.py"] == [analysis.AUTO_DISCOVER_TEST_HINT]
    assert reasons == {
        _OUTPUT: {_OTHER: {"reason": "name_variant"}},
        _OTHER: {_OTHER: {"reason": "changed_test"}},
    }


def test_indirect_reason_uses_stable_path_without_extra_walk(tmp_path, monkeypatch):
    """同一测试有两个中间入口时，复用筛选时查到的边并按路径破除平局。"""
    a, z = "pkg/a.py", "pkg/z.py"
    graph = CachedDependencyGraph(str(tmp_path), {_OUTPUT, _SUITE, _OTHER, a, z})
    for module in (_SUITE, z, a):
        graph.add_edge(module, _OUTPUT)
    queries = []

    def dependencies(test):
        queries.append(test)
        return [z, a]

    monkeypatch.setattr(graph, "dependencies_of", dependencies)
    reasons = {}
    analysis._build_test_plan([_OUTPUT], graph, True, reasons=reasons)
    assert queries == [_OTHER]
    assert reasons[_OUTPUT][_OTHER] == {"reason": "indirect_import", "via": a}


def test_direct_import_takes_priority_over_a_matching_facade(tmp_path):
    """同名入口和直接边都成立时，不把绕路说明成推荐的必要条件。"""
    api = "pkg/render_api.py"
    test = "tests/test_render_api.py"
    graph = CachedDependencyGraph(str(tmp_path), {_OUTPUT, _SUITE, api, test})
    for module in (_SUITE, api, test):
        graph.add_edge(module, _OUTPUT)
    graph.add_edge(test, api)
    reasons = {}
    analysis._build_test_plan([_OUTPUT], graph, True, reasons=reasons)
    assert reasons[_OUTPUT][test] == {"reason": "direct_import"}


@pytest.mark.parametrize("mode", ["diff", "pr"])
def test_detailed_impact_explains_selection_without_changing_commands(
    git_indexed_edited, monkeypatch, mode
):
    """明细沿用真实映射与命令，只有显式开启的响应才携带依据。"""
    from tree_sitter_analyzer.mcp.tools import change_impact_tool as tool

    monkeypatch.setattr(analysis, "_ensure_ast_cache", lambda *_args: None)
    args = {"mode": mode, "output_format": "json"}
    if mode == "pr":
        monkeypatch.setattr(tool, "check_gh_available", lambda: True)
        monkeypatch.setattr(tool, "fetch_pr_changed_files", lambda _: [_EDITED])
        monkeypatch.setattr(tool, "fetch_pr_diff_stat", lambda _: "")
        args["pr_url"] = "https://github.com/o/r/pull/1"
    impact = tool.ChangeImpactTool(str(git_indexed_edited))
    regular = asyncio.run(impact.execute(args))
    details = asyncio.run(impact.execute({**args, "include_details": True}))
    assert "test_reasons" not in regular
    assert details["test_reasons"] == {
        _EDITED: {"tests/test_b.py": {"reason": "direct_import"}}
    }
    for key in ("test_mapping", "tests_to_run", "verification_command"):
        assert details[key] == regular[key]
    for flag in ({"agent_summary_only": True}, {"include_tests": False}):
        result = asyncio.run(impact.execute({**args, "include_details": True, **flag}))
        assert result["success"] is True
        assert "test_reasons" not in result


def test_detailed_test_only_reasons_need_no_graph(tmp_path):
    """直接改动的测试本身就是依据，保持快路径。"""
    request = analysis.ChangeImpactRequest(
        mode="diff",
        changed_files=[_SUITE],
        diff_stat="",
        project_root=str(tmp_path),
        include_tests=True,
        include_details=True,
    )
    result = analysis._build_change_impact_result(request)
    assert result["analysis_fast_path"] == "test_only"
    assert result["test_reasons"] == {_SUITE: {_SUITE: {"reason": "changed_test"}}}


_PRIVATE = "pkg/parts/_analysis.py"
_PACKAGE = "pkg/parts/__init__.py"
_BUILDER = "pkg/builder.py"
_BUILDER_TEST = "tests/test_builder.py"
_PACKAGE_REASON = {"reason": "package_import", "via": _BUILDER, "package": _PACKAGE}


@pytest.mark.parametrize("indexed", [False, True])
def test_package_import_uses_real_edges_for_exact_and_variant_tests(tmp_path, indexed):
    """2026-12-23：私有参数模块经子包导出，构建器的集成和选项测试曾漏选。"""
    integration = "tests/test_builder_integration.py"
    options = "tests/test_builder_options.py"
    files = {
        "pkg/__init__.py": "",
        _PRIVATE: "def register(): pass\n",
        _PACKAGE: "from ._analysis import register\n",
        _BUILDER: "from pkg.parts import register\n",
        _BUILDER_TEST: "import pkg.builder\n",
        integration: "from pkg.builder import register\n",
        options: "import pkg.builder as cli, pkg.extra as extra, os as system\n",
        "pkg/extra.py": "",
        "cli.py": "",
        "extra.py": "",
        "os.py": "",
        "system.py": "",
        "tests/test_builder_ratchet.py": "import sys\n",
        "tests/test_builderaux.py": "import pkg.builder\n",
    }
    for name, body in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    if indexed:
        _index_project(tmp_path)
        graph = ig.load_verified_index_graph(str(tmp_path))
    else:
        graph = DependencyGraph(str(tmp_path))
    assert graph is not None
    expected = [_BUILDER_TEST, integration, options]
    assert set(graph.dependents_of(_PRIVATE)) == {_PACKAGE}
    assert set(graph.dependents_of(_PACKAGE)) == {_BUILDER}
    assert set(graph.dependents_of(_BUILDER)) == {*expected, "tests/test_builderaux.py"}
    assert set(graph.dependencies_of(options)) == {_BUILDER, "pkg/extra.py"}
    reasons = {}
    plan = analysis._build_test_plan([_PRIVATE], graph, True, reasons=reasons)
    assert plan[1] == expected
    assert reasons == {_PRIVATE: dict.fromkeys(expected, _PACKAGE_REASON)}
    assert analysis._build_test_plan([_PRIVATE], graph, True) == plan


def test_package_import_preserves_existing_tests_and_stronger_reasons(tmp_path):
    """只计算上级公开入口，保留同名、直接及两条边的依据，改动键保持原分隔符。"""
    suite = "tests/parts/test_parts__analysis.py"
    exact = "tests/test_analysis.py"
    direct = "tests/test_builder_direct.py"
    indirect = "tests/test_builder_analysis.py"
    ignored = {"pkg/_internal.py", "pkg/runner_test.py", "other/entry.py"}
    nodes = {
        _PRIVATE,
        _PACKAGE,
        _BUILDER,
        _BUILDER_TEST,
        suite,
        exact,
        direct,
        indirect,
    }
    graph = CachedDependencyGraph(str(tmp_path), nodes | ignored)
    graph.add_edge(_PACKAGE, _PRIVATE)
    for module in (_BUILDER, *ignored):
        graph.add_edge(module, _PACKAGE)
    for test in (direct, indirect, _BUILDER_TEST):
        graph.add_edge(test, _BUILDER)
    graph.add_edge(suite, _PRIVATE)
    graph.add_edge(direct, _PRIVATE)
    graph.add_edge(indirect, _PACKAGE)
    source = _PRIVATE.replace("/", "\\")
    expected = sorted([suite, exact, direct, indirect, _BUILDER_TEST])
    reasons = {}
    plan = analysis._build_test_plan([source], graph, True, reasons=reasons)
    assert plan == ({source: expected}, expected)
    assert analysis._build_test_plan([source], graph, True) == plan
    assert reasons == {
        source: {
            _BUILDER_TEST: _PACKAGE_REASON,
            suite: {"reason": "direct_import"},
            direct: {"reason": "direct_import"},
            indirect: {"reason": "indirect_import", "via": _PACKAGE},
            exact: {"reason": "exact_name"},
        }
    }


@pytest.mark.parametrize("missing", [0, 1, 2])
def test_package_import_requires_each_edge(tmp_path, missing):
    """任意一条直接边换成两跳都不能扩大推荐。"""
    chain = [_BUILDER_TEST, _BUILDER, _PACKAGE, _PRIVATE]
    chain.insert(missing + 1, "other/bridge.py")
    graph = CachedDependencyGraph(str(tmp_path), set(chain))
    for caller, callee in pairwise(chain):
        graph.add_edge(caller, callee)
    assert analysis._build_test_plan([_PRIVATE], graph, True)[1] == []


@pytest.mark.parametrize(
    ("source", "package", "entry", "test"),
    [
        ("pkg/parts/analysis.py", _PACKAGE, _BUILDER, _BUILDER_TEST),
        ("pkg/parts/__analysis.py", _PACKAGE, _BUILDER, _BUILDER_TEST),
        ("pkg/parts/_analysis.ts", _PACKAGE, _BUILDER, _BUILDER_TEST),
        (_PRIVATE, "pkg/parts/exports.py", _BUILDER, _BUILDER_TEST),
        (_PRIVATE, "pkg/other/__init__.py", _BUILDER, _BUILDER_TEST),
        (_PRIVATE, _PACKAGE, "pkg/_builder.py", "tests/test__builder.py"),
        (_PRIVATE, _PACKAGE, "pkg/runner_test.py", "tests/test_runner_test.py"),
        (_PRIVATE, _PACKAGE, "other/builder.py", _BUILDER_TEST),
        (_PRIVATE, _PACKAGE, _BUILDER, "packages/other/tests/test_builder.py"),
        (_PRIVATE, _PACKAGE, _BUILDER, "tests/test_builders.py"),
        (_PRIVATE, _PACKAGE, _BUILDER, "tests/test_builder_.py"),
    ],
)
def test_package_import_rejects_ineligible_paths(
    tmp_path, source, package, entry, test
):
    """三条边齐全也必须满足每个路径的角色与包边界。"""
    graph = CachedDependencyGraph(str(tmp_path), {source, package, entry, test})
    graph.add_edge(package, source)
    graph.add_edge(entry, package)
    graph.add_edge(test, entry)
    assert analysis._build_test_plan([source], graph, True)[1] == []


def test_package_import_rejects_ambiguous_entry_before_matching_tests(tmp_path):
    """两个公开入口共享同一子包，即使只有一方有匹配测试也不能任选一个。"""
    other = "pkg/factory.py"
    graph = CachedDependencyGraph(
        str(tmp_path), {_PRIVATE, _PACKAGE, _BUILDER, other, _BUILDER_TEST}
    )
    graph.add_edge(_PACKAGE, _PRIVATE)
    graph.add_edge(other, _PACKAGE)
    graph.add_edge(_BUILDER, _PACKAGE)
    graph.add_edge(_BUILDER_TEST, _BUILDER)
    assert analysis._build_test_plan([_PRIVATE], graph, True)[1] == []
