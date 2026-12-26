"""#2170：以真实索引验证星图的调用边与位置。"""

from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.request import urlopen

import pytest

from tree_sitter_analyzer.knowledge_graph.server import (
    KnowledgeGraphService,
    _make_handler,
    ensure_knowledge_graph_ready,
)
from tree_sitter_analyzer.knowledge_graph.stores import LadybugKnowledgeGraphStore


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    # 与定义行错开，防止以调用行拼出的占位 ID 进入路径。
    (tmp_path / "a.py").write_text(
        "def target():\n    return 1\n\n"
        "def middle():\n    target()\n    return target()\n\n"
        "def entry():\n    return middle()\n\n"
        "def loop():\n    return loop()\n\n"
        "def unknown(x):\n    return x.dynamic()\n",
        encoding="utf-8",
    )
    (tmp_path / "b.py").write_text(
        "def target(): return 2\ndef other(): return target()\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        LadybugKnowledgeGraphStore, "available", staticmethod(lambda: False)
    )
    ensure_knowledge_graph_ready(str(tmp_path))
    return str(tmp_path)


def _trace(project: str, node: str = "a.py:target:1", **options: Any) -> dict[str, Any]:
    from tree_sitter_analyzer.knowledge_graph.trace import call_trace

    return call_trace(project, node, **options)


def test_two_hops_through_http_include_both_sites_and_only_bound_calls(
    project: str,
) -> None:
    service = KnowledgeGraphService(project)
    with ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service)) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            path = "/api/trace?id=a.py:target:1&direction=upstream&depth=2"
            with urlopen(
                f"http://127.0.0.1:{server.server_port}{path}", timeout=5
            ) as r:
                graph = json.load(r)
        finally:
            server.shutdown()
            thread.join(timeout=2)
    assert graph["attributes"]["focus"] == "a.py:target:1"
    assert {n["key"]: n["attributes"]["distance"] for n in graph["nodes"]} == {
        "a.py:entry:8": 2,
        "a.py:middle:4": 1,
        "a.py:target:1": 0,
    }
    assert sorted(
        (e["source"], e["target"], e["attributes"]["line"], e["attributes"]["kind"])
        for e in graph["edges"]
    ) == [
        ("a.py:entry:8", "a.py:middle:4", 9, "calls"),
        ("a.py:middle:4", "a.py:target:1", 5, "calls"),
        ("a.py:middle:4", "a.py:target:1", 6, "calls"),
    ]
    assert {e["attributes"]["confidence_tier"] for e in graph["edges"]} == {"proven"}
    assert graph["stats"]["completeness"] == "unknown"
    assert graph["attributes"]["truncated"] is False


@pytest.mark.parametrize(
    ("direction", "sites"),
    [("downstream", [5, 6]), ("upstream", [9]), ("both", [5, 6, 9])],
)
def test_walk_keeps_direction_and_each_site_once(
    project: str, direction: str, sites: list[int]
) -> None:
    graph = _trace(project, "a.py:middle:4", direction=direction, depth=6)
    assert sorted(e["attributes"]["line"] for e in graph["edges"]) == sites


def test_depth_one_does_not_expand_a_second_layer(project: str) -> None:
    graph = _trace(project, depth=1)
    assert [n["key"] for n in graph["nodes"]] == ["a.py:middle:4", "a.py:target:1"]


def test_self_call_is_not_an_infinite_frontier(project: str) -> None:
    graph = _trace(project, "a.py:loop:11", direction="both", depth=6)
    assert [(e["source"], e["target"]) for e in graph["edges"]] == [
        ("a.py:loop:11", "a.py:loop:11")
    ]


@pytest.mark.parametrize("options", [{"max_nodes": 2}, {"max_edges": 2}])
def test_cap_discloses_omitted_hop_without_dangling_nodes(
    project: str, options: dict[str, int]
) -> None:
    graph = _trace(project, **options)
    assert graph["attributes"]["truncated"] is True
    assert graph["stats"]["export_truncated"] is True
    assert [n["key"] for n in graph["nodes"]] == ["a.py:middle:4", "a.py:target:1"]
    assert sorted(e["attributes"]["line"] for e in graph["edges"]) == [5, 6]


def test_exact_fit_is_not_truncation(project: str) -> None:
    graph = _trace(project, max_nodes=3, max_edges=3)
    assert graph["attributes"]["truncated"] is False


def test_unresolved_receiver_is_not_a_definition(project: str) -> None:
    graph = _trace(project, "a.py:unknown:14", direction="downstream")
    assert graph["edges"] == []
    assert graph["stats"]["unbound_sites"] == 1
    assert graph["stats"]["completeness"] == "unknown"


def test_call_site_placeholder_cannot_impersonate_a_definition(project: str) -> None:
    with pytest.raises(ValueError, match="definition"):
        _trace(project, "a.py:target:5")


@pytest.mark.parametrize("options", [{"direction": "typo"}, {"depth": 7}, {"depth": 0}])
def test_reject_invalid_trace_request(project: str, options: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="direction|depth"):
        _trace(project, **options)


def test_search_returns_definitions_instead_of_call_sites(project: str) -> None:
    service = KnowledgeGraphService(project)
    with ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service)) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            path = "/api/definitions?q=target"
            with urlopen(
                f"http://127.0.0.1:{server.server_port}{path}", timeout=5
            ) as r:
                result = json.load(r)
        finally:
            server.shutdown()
            thread.join(timeout=2)
    assert [n["id"] for n in result["matches"]] == ["a.py:target:1", "b.py:target:1"]


def test_scan_budget_applies_to_unresolved_rows(project: str, tmp_path: Path) -> None:
    (tmp_path / "unbound.py").write_text(
        "def busy(x):\n" + "    x.missing()\n" * 5, encoding="utf-8"
    )
    ensure_knowledge_graph_ready(project)
    graph = _trace(project, "unbound.py:busy:1", direction="downstream", max_edges=1)
    assert graph["attributes"]["truncated"] is True
    assert graph["stats"]["unbound_sites"] == 4
    assert graph["edges"] == []


def test_both_does_not_turn_a_shared_dependency_into_a_caller(
    tmp_path: Path, project: str
) -> None:
    (tmp_path / "fork.py").write_text(
        "def shared(): pass\ndef left(): shared()\ndef right(): shared()\n",
        encoding="utf-8",
    )
    ensure_knowledge_graph_ready(project)
    graph = _trace(project, "fork.py:left:2", direction="both", depth=2)
    assert [(e["source"], e["target"]) for e in graph["edges"]] == [
        ("fork.py:left:2", "fork.py:shared:1")
    ]


def test_java_same_line_calls_keep_distinct_columns(
    tmp_path: Path, project: str
) -> None:
    (tmp_path / "Demo.java").write_text(
        "class Demo {\n"
        "    int leaf() { return 1; }\n"
        "    int use() { return leaf() + leaf(); }\n"
        "}\n",
        encoding="utf-8",
    )
    ensure_knowledge_graph_ready(project)
    graph = _trace(project, "Demo.java:leaf:2", depth=1)
    assert sorted(
        (e["attributes"]["line"], e["attributes"]["callee_column"])
        for e in graph["edges"]
    ) == [(3, 24), (3, 33)]
