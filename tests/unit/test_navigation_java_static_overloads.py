"""Java 静态重载必须绑定到索引已经证明的声明行。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from tree_sitter_analyzer import navigation_graph as nav
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.cache import graph_input_rows
from tree_sitter_analyzer.cached_edge_resolution import CachedEdgeResolver
from tree_sitter_analyzer.call_graph import CachedCallGraph, FunctionRef
from tree_sitter_analyzer.graph.edge_store import EdgeStore
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

_FILE = "framework/Loader.java"
_METHOD = "forDefaultResourceLocation"
_NAME = f"Loader.{_METHOD}"


@pytest.mark.asyncio
async def test_static_overloads_full_graph_and_one_hop(tmp_path, monkeypatch):
    root = str(tmp_path)
    (tmp_path / "framework").mkdir()
    (tmp_path / "boot").mkdir()
    (tmp_path / _FILE).write_text(
        "package framework;\npublic class Loader {\n"
        "  public static void forDefaultResourceLocation() {}\n"
        "  public static void forDefaultResourceLocation(ClassLoader cl) {}\n"
        "  public static void choose(String s) {}\n"
        "  public static void choose(ClassLoader cl) {}\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "boot/Use.java").write_text(
        "package boot;\nimport framework.Loader;\npublic class Use {\n"
        "  void zero() { Loader.forDefaultResourceLocation(); }\n"
        "  void one(ClassLoader cl) { Loader.forDefaultResourceLocation(cl); }\n"
        "  void ambiguous(String s) { Loader.choose(s); }\n}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    result = await CodeGraphFullIndexTool(root).execute({"mode": "full"})
    assert result["published"], result
    with closing(ASTCache(root)) as cache:
        for graph in (
            CachedCallGraph(root, cache, fallback=False),
            nav.relation_graph(root, cache, _NAME),
        ):
            assert {
                (caller.name, callee.start_line, line)
                for caller, callee, line in graph.call_edges()
                if callee.name == _METHOD
            } == {("zero", 3, 4), ("one", 4, 5)}
            assert [ref.start_line for ref in graph.resolve_targets(_NAME, _FILE)] == [
                3,
                4,
            ]
    tool = CodeGraphCallersTool(root)
    for scope in ({}, {"file_path": _FILE}):
        answer = await tool.execute({"function_name": _NAME, **scope})
        assert {(c["name"], c["call_site_line"]) for c in answer["callers"]} == {
            ("zero", 4),
            ("one", 5),
        }
        assert answer["name_only_inbound"] == 0
    uncertain = await tool.execute({"function_name": "Loader.choose"})
    assert uncertain["caller_count"] == 0
    assert uncertain["name_only_inbound"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", [False, True])
async def test_wrapped_java_call_is_not_an_extra_reference(tmp_path, reference):
    (tmp_path / "Loader.java").write_text(
        "package api;\npublic class Loader {\n"
        "  public static void load() {}\n"
        "  public static void load(ClassLoader cl) {}\n}\n",
        encoding="utf-8",
    )
    extra = "  Runnable callback = Loader::load;\n" if reference else ""
    (tmp_path / "Use.java").write_text(
        "package api;\nclass Use {\n  void start() { Loader\n    .load(); }\n"
        + extra
        + "}\n",
        encoding="utf-8",
    )
    root = str(tmp_path)
    assert (await CodeGraphFullIndexTool(root).execute({"mode": "full"}))["published"]
    result = await CodeGraphCallersTool(root).execute({"function_name": "Loader.load"})
    assert [(c["name"], c["call_site_line"]) for c in result["callers"]] == [
        ("start", 4)
    ]
    assert result["non_call_reference_sites"] == (
        [{"file": "Use.java", "line": 5}] if reference else []
    )
    assert result["completeness"] == ("incomplete" if reference else "complete")


def test_static_line_only_for_positive_java_project_evidence():
    with closing(sqlite3.connect(":memory:")) as conn:
        EdgeStore(conn)
        for i, (lang, resolution, line) in enumerate(
            [
                ("java", "project", 3),
                ("java", "project", 0),
                ("java", "project", True),
                ("java", "project", "3"),
                ("java", "unknown", 3),
                ("python", "project", 3),
            ]
        ):
            conn.execute(
                "INSERT INTO edges(source_node_id,target_node_id,kind,language,"
                "callee_resolution,metadata) VALUES('src',?,'calls',?,?,?)",
                (
                    str(i),
                    lang,
                    resolution,
                    json.dumps({"java_static_method_line": line}),
                ),
            )
        rows = graph_input_rows.read_call_edge_rows(conn).to_dicts()
        assert [row["java_static_method_line"] for row in rows] == [3] + [None] * 5


def test_qualified_call_site_uses_both_owner_and_definition_path():
    caller = FunctionRef("boot/Use.java", "load", 2, "java", "Use")
    edges = [
        (caller, FunctionRef("other/Loader.java", _METHOD, 3, "java", "Loader"), 7),
        (caller, FunctionRef(_FILE, _METHOD, 9, "java", "Other"), 8),
        (caller, FunctionRef(_FILE, _METHOD, 4, "java", "Loader"), 10),
    ]
    rows = CodeGraphCallersTool._attach_call_site_lines(
        None,
        [caller.to_dict()],
        _NAME,
        _FILE,
        graph=SimpleNamespace(call_edges=lambda: edges),
    )
    assert rows[0]["call_site_line"] == 10


def test_only_exact_proven_overload_becomes_certain():
    refs = [FunctionRef(_FILE, _METHOD, line, "java", "Loader") for line in (3, 4)]
    resolver = CachedEdgeResolver(
        functions_by_name={_METHOD: refs},
        functions_by_file={_FILE: refs},
        file_import_map={},
        memoize=True,
    )
    edge = {
        "language": "java",
        "callee_name": _METHOD,
        "callee_full": _NAME,
        "callee_resolution": "project",
        "callee_resolved_file": _FILE,
    }
    for line, full_name in [(3, _NAME), (4, _NAME), (4, f"framework.{_NAME}")]:
        result = resolver.resolve(
            dict(edge, callee_full=full_name, java_static_method_line=line),
            "boot/Use.java",
        )
        assert result.certain == [refs[line - 3]]
        assert result.possible == []
    for changes in (
        {},
        {"java_static_method_line": 99},
        {"java_static_method_line": 3, "callee_full": f"obj.{_METHOD}"},
        {"java_static_method_line": 3, "callee_resolution": "local"},
    ):
        result = resolver.resolve({**edge, **changes}, "boot/Use.java")
        assert result.certain == []
        assert result.possible == refs

    # 所有者文件里已经没有该方法时，单独一条旧行号不能恢复目标。
    stale = dict(
        edge,
        callee_full=_METHOD,
        callee_resolution="local",
        callee_resolved_file="boot/Use.java",
        java_static_method_line=3,
    )
    assert resolver.resolve(stale, "boot/Use.java", "Use").certain == []
