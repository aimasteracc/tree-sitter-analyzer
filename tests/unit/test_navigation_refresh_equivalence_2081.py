"""#2081 第 2 项：索引导航的答案与同一源码的完整重建逐项对照（差分门）。

被测路径与 Elasticsearch 相同：大索引的一跳视图（``navigation_graph``；这里把
``MIN_INDEX_BYTES`` 降到 1 字节）在增量刷新（``--full-index`` 的增量模式）之后回答
``callers``，分别经 CLI（``--callers``）与 MCP（``nav action=callers``）取得。

基准：把同一份源码复制到新目录，强制全量重建，再用全图回答。从不拿 CLI 与 MCP
互相对照来判断对错。

四种状态：原始、同长编辑（字节数与 mtime 都不变）、新增文件、降级回退。降级回退
用 ``callers_tool._certification_ruled_out`` 排除认证读：Elasticsearch 实测走的就是
这条未认证回退（见 4b77f609）。逐项比较调用点、候选、顺序与完整性，比较项的
精确清单见 ``tests/unit/_navigation_oracle_diff.py``。

反例：增量刷新不生效时，CLI 与 MCP 给出同一个旧答案，检查仍须失败并列出差异。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.unit._navigation_oracle_diff import (
    HEADER,
    check_against_oracle,
    navigation_differences,
)
from tree_sitter_analyzer import (
    call_graph_memo,
    call_graph_snapshot_inputs,
    index_snapshot,
    navigation_graph,
)
from tree_sitter_analyzer.cli.commands import mcp_commands
from tree_sitter_analyzer.cli_main import create_argument_parser
from tree_sitter_analyzer.mcp.tools import callers_tool, certification_timeouts
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool
from tree_sitter_analyzer.mcp.tools.nav_facade import build_nav_facade

# 每个状态做一次真实建库、一次增量刷新和一次强制全量重建（基准）。
pytestmark = pytest.mark.slow_ok

P = "src/main/java/org/example/indices/"
SERVICE = P + "IndicesService.java"
CLUSTER = P + "ClusterStateService.java"
# 仿照 Elasticsearch 的 IndicesClusterStateService：字段的静态类型是接口，
# 构造器传入实现；经字段的调用只是可能分派（候选），经实现类型的调用是确定调用方。
_FILES = {
    P + "AllocatedIndices.java": (
        "package org.example.indices;\n\npublic interface AllocatedIndices {\n"
        "  void createIndex(String name);\n\n  void removeIndex(String name);\n}\n"
    ),
    SERVICE: (
        "package org.example.indices;\n\n"
        "public class IndicesService implements AllocatedIndices {\n"
        "  @Override\n  public void createIndex(String name) {}\n\n"
        "  @Override\n  public void removeIndex(String name) {}\n}\n"
    ),
    CLUSTER: (
        "package org.example.indices;\n\npublic class ClusterStateService {\n"
        "  private final AllocatedIndices indices;\n\n"
        "  ClusterStateService(IndicesService service) {\n"
        "    this.indices = service;\n  }\n\n"
        "  void applyState(String name) {\n    indices.removeIndex(name);\n  }\n\n"
        "  void updateIndices(String name) {\n    indices.createIndex(name);\n  }\n}\n"
    ),
    P + "AliasService.java": (
        "package org.example.indices;\n\npublic class AliasService {\n"
        "  void applyAliases(IndicesService service, String name) {\n"
        "    service.removeIndex(name);\n  }\n}\n"
    ),
}
# 同长编辑：两个方法名等长，字节数不变；mtime 也恢复成编辑前的值。
_OLD_CALL = b"indices.removeIndex(name);"
_NEW_CALL = b"indices.createIndex(name);"
_NEW_FILE = (
    P + "ShardService.java",
    "package org.example.indices;\n\npublic class ShardService {\n"
    "  void closeShard(AllocatedIndices indices, String name) {\n"
    "    indices.removeIndex(name);\n  }\n\n"
    "  void openShard(IndicesService service, String name) {\n"
    "    service.createIndex(name);\n  }\n}\n",
)
_QUERIES = ("IndicesService.removeIndex", "IndicesService.createIndex")
_SURFACES = ("cli", "mcp")
_STATES = ("original", "same_length_edit", "new_file", "degraded_fallback")
_AN_HOUR_NS = 3600 * 1_000_000_000

# --------------------------------------------------------------------------- #
# 状态：建库、预热、改动、刷新、提问，再求基准
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _State:
    answers: dict[tuple[str, str], dict[str, Any]]
    oracle: dict[str, dict[str, Any]]
    certified_reads: list[bool]
    subject_views: list[bool]
    oracle_views: list[bool]


def _write_project(root: Path) -> None:
    for relative, text in _FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    # 移出竞争窗口：只看大小与 mtime 的检测会把同长编辑当成未变。
    stamp = time.time_ns() - _AN_HOUR_NS
    for path in sorted(root.rglob("*"), reverse=True):
        os.utime(path, ns=(stamp, stamp))


def _full_index(root: Path, mode: str) -> dict[str, Any]:
    return asyncio.run(
        CodeGraphFullIndexTool(str(root)).execute({"mode": mode, "max_files": 50})
    )


def _refresh(root: Path) -> None:
    _full_index(root, "incremental")


def _no_refresh(root: Path) -> None:
    """反例：增量刷新不生效，索引保留旧答案。"""


def _rewrite_same_length(path: Path) -> None:
    before = path.stat()
    data = path.read_bytes()
    assert data.count(_OLD_CALL) == 1
    path.write_bytes(data.replace(_OLD_CALL, _NEW_CALL))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def _change(root: Path, state: str) -> None:
    if state in ("same_length_edit", "degraded_fallback"):
        _rewrite_same_length(root / CLUSTER)
    if state in ("new_file", "degraded_fallback"):
        relative, text = _NEW_FILE
        (root / relative).write_bytes(text.encode("utf-8"))


def _cli(root: Path, query: str) -> dict[str, Any]:
    args = create_argument_parser().parse_args(
        ["--project-root", str(root), "--callers", query, "--callers-file", SERVICE]
        + ["--call-no-bodies", "--format", "json"]
    )
    printed: list[dict[str, Any]] = []
    code = mcp_commands.handle_mcp_commands(
        args, printed.append, pytest.fail, lambda: "json"
    )
    assert (code, len(printed)) == (0, 1), printed
    return printed[0]


def _ask(root: Path, facade: Any) -> dict[tuple[str, str], dict[str, Any]]:
    answers = {}
    for query in _QUERIES:
        answers["cli", query] = _cli(root, query)
        answers["mcp", query] = asyncio.run(
            facade.execute(
                {
                    "action": "callers",
                    "function_name": query,
                    "file_path": SERVICE,
                    "include_bodies": False,
                }
            )
        )
    return answers


def _clear_memos() -> None:
    call_graph_memo.clear()
    call_graph_snapshot_inputs.clear()
    certification_timeouts.clear()


def _spy(patch: pytest.MonkeyPatch) -> tuple[list[bool], list[bool]]:
    """记下每次认证读是否拿到快照，以及每次一跳视图是否建成。"""
    reads: list[bool] = []
    views: list[bool] = []
    certified = index_snapshot.certified_index_read
    relation = navigation_graph.relation_graph

    @contextlib.contextmanager
    def read(project_root: str) -> Iterator[Any]:
        with certified(project_root) as owner:
            reads.append(owner is not None)
            yield owner

    def view(root: str | None, cache: Any, function: str) -> Any:
        graph = relation(root, cache, function)
        views.append(graph is not None)
        return graph

    patch.setattr(index_snapshot, "certified_index_read", read)
    patch.setattr(navigation_graph, "relation_graph", view)
    return reads, views


def _oracle(source: Path, target: Path) -> dict[str, dict[str, Any]]:
    """同一份源码在新目录强制全量重建，再用全图（不走一跳视图）回答。"""
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(".ast-cache"))
    _clear_memos()
    assert _full_index(target, "full")["published"] is True
    return {
        query: asyncio.run(
            CodeGraphCallersTool(str(target)).execute(
                {"function_name": query, "file_path": SERVICE, "include_bodies": False}
            )
        )
        for query in _QUERIES
    }


def _build(base: Path, state: str, refresh: Callable[[Path], None]) -> _State:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(certification_timeouts.DIR_ENV, str(base / "timeouts"))
        _clear_memos()
        reads, views = _spy(patch)
        patch.setattr(navigation_graph, "MIN_INDEX_BYTES", 1)
        ruled_out = callers_tool._certification_ruled_out
        if state == "degraded_fallback":
            patch.setattr(callers_tool, "_certification_ruled_out", lambda _root: True)
        root = base / "subject"
        _write_project(root)
        assert _full_index(root, "full")["published"] is True
        facade = build_nav_facade(str(root))
        _ask(root, facade)  # 预热：如同一直在跑的会话
        _change(root, state)
        refresh(root)
        reads.clear()
        views.clear()
        answers = _ask(root, facade)
        subject_reads, subject_views = list(reads), list(views)
        # 基准与降级无关：恢复认证判定，并改用全图。
        patch.setattr(callers_tool, "_certification_ruled_out", ruled_out)
        patch.setattr(navigation_graph, "MIN_INDEX_BYTES", 2**62)
        views.clear()
        oracle = _oracle(root, base / "oracle")
        _clear_memos()
        return _State(answers, oracle, subject_reads, subject_views, list(views))


@pytest.fixture(scope="module")
def states(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str], _State]:
    built: dict[str, _State] = {}

    def get(state: str) -> _State:
        if state not in built:
            built[state] = _build(tmp_path_factory.mktemp(state), state, _refresh)
        return built[state]

    return get


def _visible(state: _State, query: str) -> dict[str, dict[str, Any]]:
    """每个入口对 ``query`` 的确定调用点与分派候选（名字与行号，按答案顺序）。"""
    return {
        surface: {
            "call_sites": [
                (c["receiver"], c["name"], c["call_site_line"])
                for c in state.answers[surface, query]["callers"]
            ],
            "dispatch": [
                (s["caller"], s["line"])
                for s in state.answers[surface, query].get("java_dispatch_sites") or []
            ],
        }
        for surface in _SURFACES
    }


def _on_both(expected: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return dict.fromkeys(_SURFACES, expected)


# --------------------------------------------------------------------------- #
# 差分门
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("state", _STATES)
def test_indexed_navigation_equals_the_full_rebuild(states, state: str) -> None:
    # #2081：CLI 与 MCP 的每个答案都与同一源码的完整重建逐项相同。
    check_against_oracle(states(state).answers, states(state).oracle)


def test_same_length_edit_drops_the_old_call(states) -> None:
    # #2081：同长编辑后，applyState 不再经接口调用 removeIndex。
    assert _visible(states("same_length_edit"), _QUERIES[0]) == _on_both(
        {"call_sites": [("AliasService", "applyAliases", 5)], "dispatch": []}
    )


def test_same_length_edit_shows_the_new_call(states) -> None:
    # #2081：同长编辑后，applyState 经接口调用 createIndex，成为可能分派的候选。
    assert _visible(states("same_length_edit"), _QUERIES[1]) == _on_both(
        {
            "call_sites": [],
            "dispatch": [
                ("ClusterStateService.applyState", 11),
                ("ClusterStateService.updateIndices", 15),
            ],
        }
    )


def test_new_file_candidate_is_visible(states) -> None:
    # #2081：新文件中经接口的调用出现在 removeIndex 的候选里。
    assert _visible(states("new_file"), _QUERIES[0]) == _on_both(
        {
            "call_sites": [("AliasService", "applyAliases", 5)],
            "dispatch": [
                ("ClusterStateService.applyState", 11),
                ("ShardService.closeShard", 5),
            ],
        }
    )


def test_new_file_caller_is_visible(states) -> None:
    # #2081：新文件中经实现类型的调用是 createIndex 的确定调用方。
    assert _visible(states("new_file"), _QUERIES[1]) == _on_both(
        {
            "call_sites": [("ShardService", "openShard", 9)],
            "dispatch": [("ClusterStateService.updateIndices", 15)],
        }
    )


def test_degraded_fallback_never_enters_the_certified_read(states) -> None:
    # #2081：降级状态的答案全部来自未认证回退（认证读一次也没进入）。
    assert states("degraded_fallback").certified_reads == []


def test_other_states_answer_from_the_certified_read(states) -> None:
    # #2081：其余状态每次认证读都拿到快照，降级状态确实走了另一条路径。
    assert {state: set(states(state).certified_reads) for state in _STATES[:3]} == {
        state: {True} for state in _STATES[:3]
    }


def test_subject_uses_the_one_hop_view_and_the_oracle_does_not(states) -> None:
    # #2081：被测答案都来自一跳视图（Elasticsearch 的路径），基准都来自全图。
    assert {
        state: (set(states(state).subject_views), set(states(state).oracle_views))
        for state in _STATES
    } == {state: ({True}, {False}) for state in _STATES}


def test_checker_reports_an_order_only_difference() -> None:
    # #2081：元素相同、顺序不同也是差异，单列为 order。
    first, second = {"name": "a"}, {"name": "b"}
    assert navigation_differences(
        {"callers": [first, second]}, {"callers": [second, first]}
    ) == {
        "call_sites": {"order": {"answer": [first, second], "oracle": [second, first]}}
    }


def _site(caller: str, file: str, line: int) -> dict[str, Any]:
    return {"caller": caller, "file": file, "line": line}


def _dispatch(
    site: dict[str, Any], method: str, line: int, source: str
) -> dict[str, Any]:
    return {
        **site,
        "declaration_file": P + "AllocatedIndices.java",
        "declaration_line": line,
        "receiver_type": "AllocatedIndices",
        "static_target": f"AllocatedIndices.{method}",
        "type_source": source,
    }


_APPLY_STATE = _site("ClusterStateService.applyState", CLUSTER, 11)
_CLOSE_SHARD = _site("ShardService.closeShard", _NEW_FILE[0], 5)
_OPEN_SHARD = {
    "call_site_line": 9,
    "callee_resolution": "project",
    "callee_resolved_file": SERVICE,
    "confidence": 0.8,
    "confidence_tier": "inferred",
    "end_line": 10,
    "file": _NEW_FILE[0],
    "language": "java",
    "line": 8,
    "name": "openShard",
    "receiver": "ShardService",
    "receiver_type": "IndicesService",
    "resolution_kind": "annotated_receiver",
    "type_source": "param",
}
#: 旧答案与基准的差异：旧调用（applyState → removeIndex）只在答案里；改后的调用
#: （applyState → createIndex）与新文件的候选、调用方只在基准里，完整性随之不同。
_STALE_DIFFERENCES = {
    "IndicesService.removeIndex": {
        "dispatch_candidates": {
            "only_in_answer": [_dispatch(_APPLY_STATE, "removeIndex", 6, "field")],
            "only_in_oracle": [_dispatch(_CLOSE_SHARD, "removeIndex", 6, "param")],
        },
        "name_only_candidates": {
            "only_in_answer": [_APPLY_STATE],
            "only_in_oracle": [_CLOSE_SHARD],
        },
    },
    "IndicesService.createIndex": {
        "call_sites": {"only_in_oracle": [_OPEN_SHARD]},
        "completeness": {
            "caller_count": {"answer": 0, "oracle": 1},
            "completeness": {"answer": "unknown", "oracle": "incomplete"},
            "java_dispatch_sites_total": {"answer": 1, "oracle": 2},
            "name_only_sites_total": {"answer": 1, "oracle": 2},
        },
        "dispatch_candidates": {
            "only_in_oracle": [_dispatch(_APPLY_STATE, "createIndex", 4, "field")]
        },
        "name_only_candidates": {"only_in_oracle": [_APPLY_STATE]},
    },
}


def test_stale_answer_shared_by_cli_and_mcp_still_fails(tmp_path: Path) -> None:
    # #2081 反例：增量刷新不生效，CLI 与 MCP 给出同一个旧答案；检查仍须失败并列出差异。
    # 用降级回退的两种改动：各平台都走同一条未认证路径，旧答案只取决于索引。
    stale = _build(tmp_path, "degraded_fallback", _no_refresh)
    # 前提：两个入口的旧答案彼此相同，互相对照发现不了问题。
    assert {
        query: navigation_differences(
            stale.answers["cli", query], stale.answers["mcp", query]
        )
        for query in _QUERIES
    } == {query: {} for query in _QUERIES}
    with pytest.raises(AssertionError) as caught:
        check_against_oracle(stale.answers, stale.oracle)
    assert json.loads(str(caught.value).removeprefix(HEADER)) == {
        f"{surface} {query}": _STALE_DIFFERENCES[query]
        for surface in _SURFACES
        for query in _QUERIES
    }
