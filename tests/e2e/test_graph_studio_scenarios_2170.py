"""#2170：依历史结果重建的 15 步刷新场景，跨 MCP stdio、CLI 与星图 HTTP 对照。

三条链（Python 多调用点 5 步、Python 单调用点 6 步、Java 4 步）逐步推进：
每一步先把文件写入长期使用的目录并做增量发布，再把同样的文件写入全新目录并
做独立全量重建。两个目录都用三个入口查询同一个目标：

- 真实 MCP stdio 的 ``nav action=callers``；
- CLI ``--callers``；
- 星图 HTTP ``/api/trace``（上游、深度 1，读取各自目录的真实服务）。

必须同时成立（任何一条失败都是反例，不得放宽断言）：

1. 三个入口的唯一调用方一致；
2. CLI/MCP 的 ``call_site_line`` 都落在星图给出的该调用方位置之中；
3. MCP 与 CLI 的答复逐字段一致；
4. 增量更新与独立重建的摘要逐字段一致；
5. 摘要等于下方钉死的逐步期望表。

具体文件内容由本文件设计，只有“调用点个数、行号移动、定义移动、删除、清零、
恢复为字节一致”这些约束来自历史样本。
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

import pytest

from tests.e2e.conftest import MCPClient, initialized
from tests.unit import _navigation_test_support as helpers
from tree_sitter_analyzer.knowledge_graph.server import (
    KnowledgeGraphService,
    _make_handler,
)

pytestmark = pytest.mark.e2e


@dataclass(frozen=True)
class Step:
    """一步：该步完整的文件集、星图节点编号和钉死的期望摘要。"""

    name: str
    files: dict[str, str]
    node: str
    expected: dict[str, Any]


@dataclass(frozen=True)
class Chain:
    name: str
    target: str
    file: str
    steps: tuple[Step, ...]


def _expect(
    callers: list[tuple[str, str, int]],
    sites: list[tuple[str, int, int | None]],
    *,
    verdict: str = "INFO",
    completeness: str = "complete",
) -> dict[str, Any]:
    """期望摘要；星图自身不给完整性结论，固定为 unknown。"""
    return {
        "callers": callers,
        "sites": sites,
        "caller_count": len(callers),
        "verdict": verdict,
        "completeness": [completeness, "unknown"],
        "truncated": [False, False, False],
        "unbound_sites": 0,
    }


# ---- 链 A：Python 多调用点 ----
A_DEF = "def target(): return 1\n"
A_CALLER_A2 = "\ndef caller_a():\n    target()\n    return target()\n"
A_CALLER_A1 = "\ndef caller_a():\n    return target()\n"
A_B = "from a import target\n\ndef caller_b():\n    return target()\n"
A_B_EDIT = "from a import target\n\ndef caller_b():\n    x = 1\n    return target()\n"
A_C = "from a import target\n\ndef caller_c():\n    return target()\n"
A_A = "a.py"
A_SITE_A4, A_SITE_A5 = (A_A, 4, None), (A_A, 5, None)

CHAIN_A = Chain(
    "python_multi_site",
    "target",
    "a.py",
    (
        Step(
            "initial",
            {"a.py": A_DEF + A_CALLER_A2, "b.py": A_B},
            "a.py:target:1",
            _expect(
                [("a.py", "caller_a", 3), ("b.py", "caller_b", 3)],
                [A_SITE_A4, A_SITE_A5, ("b.py", 4, None)],
            ),
        ),
        Step(
            "edit",
            {"a.py": A_DEF + A_CALLER_A2, "b.py": A_B_EDIT},
            "a.py:target:1",
            _expect(
                [("a.py", "caller_a", 3), ("b.py", "caller_b", 3)],
                [A_SITE_A4, A_SITE_A5, ("b.py", 5, None)],
            ),
        ),
        Step(
            "delete",
            {"a.py": A_DEF + A_CALLER_A1, "b.py": A_B_EDIT},
            "a.py:target:1",
            _expect(
                [("a.py", "caller_a", 3), ("b.py", "caller_b", 3)],
                [A_SITE_A4, ("b.py", 5, None)],
            ),
        ),
        Step(
            "add",
            {"a.py": A_DEF + A_CALLER_A1, "b.py": A_B_EDIT, "c.py": A_C},
            "a.py:target:1",
            _expect(
                [
                    ("a.py", "caller_a", 3),
                    ("b.py", "caller_b", 3),
                    ("c.py", "caller_c", 3),
                ],
                [A_SITE_A4, ("b.py", 5, None), ("c.py", 4, None)],
            ),
        ),
        Step(
            "move_definition",
            {
                "a.py": "# header\n\n" + A_DEF + A_CALLER_A1,
                "b.py": A_B_EDIT,
                "c.py": A_C,
            },
            "a.py:target:3",
            _expect(
                [
                    ("a.py", "caller_a", 5),
                    ("b.py", "caller_b", 3),
                    ("c.py", "caller_c", 3),
                ],
                [("a.py", 6, None), ("b.py", 5, None), ("c.py", 4, None)],
            ),
        ),
    ),
)

# ---- 链 B：Python 单调用点 ----
B_T = "def target(): return 1\n"
B_U = "from t import target\n\ndef caller_one():\n    return target()\n"
B_U_EDIT = "from t import target\n\ndef caller_one():\n    x = 1\n    return target()\n"
B_U_NONE = "from t import target\n\ndef caller_one():\n    return 1\n"
B_V = "from t import target\n\ndef caller_two():\n    return target()\n"
B_ONE = [("u.py", "caller_one", 3)]

CHAIN_B = Chain(
    "python_single_site",
    "target",
    "t.py",
    (
        Step(
            "initial",
            {"t.py": B_T, "u.py": B_U},
            "t.py:target:1",
            _expect(B_ONE, [("u.py", 4, None)]),
        ),
        Step(
            "edit",
            {"t.py": B_T, "u.py": B_U_EDIT},
            "t.py:target:1",
            _expect(B_ONE, [("u.py", 5, None)]),
        ),
        Step(
            "add",
            {"t.py": B_T, "u.py": B_U_EDIT, "v.py": B_V},
            "t.py:target:1",
            _expect(
                B_ONE + [("v.py", "caller_two", 3)],
                [("u.py", 5, None), ("v.py", 4, None)],
            ),
        ),
        Step(
            "delete",
            {"t.py": B_T, "u.py": B_U_EDIT},
            "t.py:target:1",
            _expect(B_ONE, [("u.py", 5, None)]),
        ),
        Step(
            "none",
            {"t.py": B_T, "u.py": B_U_NONE},
            "t.py:target:1",
            _expect([], [], verdict="NOT_FOUND", completeness="unknown"),
        ),
        Step(
            "restore",
            {"t.py": B_T, "u.py": B_U},
            "t.py:target:1",
            _expect(B_ONE, [("u.py", 4, None)]),
        ),
    ),
)

# ---- 链 C：Java ----
C_HEAD = "class Demo {\n    int leaf() { return 1; }\n"
C_DOUBLE = C_HEAD + "    int call() { return leaf() + leaf(); }\n}\n"
C_SINGLE = C_HEAD + "    int call() { return leaf(); }\n}\n"
C_NONE = C_HEAD + "    int call() { return 1; }\n}\n"
C_ONE = [("Demo.java", "call", 3)]

CHAIN_C = Chain(
    "java_repeated_call",
    "leaf",
    "Demo.java",
    (
        Step(
            "double",
            {"Demo.java": C_DOUBLE},
            "Demo.java:leaf:2",
            _expect(C_ONE, [("Demo.java", 3, 25), ("Demo.java", 3, 34)]),
        ),
        Step(
            "single",
            {"Demo.java": C_SINGLE},
            "Demo.java:leaf:2",
            # 列号只给同一行的重复调用（cache/call_edges.py），单个调用点没有列号。
            _expect(C_ONE, [("Demo.java", 3, None)]),
        ),
        Step(
            "none",
            {"Demo.java": C_NONE},
            "Demo.java:leaf:2",
            _expect([], [], verdict="NOT_FOUND", completeness="unknown"),
        ),
        Step(
            "restore",
            {"Demo.java": C_DOUBLE},
            "Demo.java:leaf:2",
            _expect(C_ONE, [("Demo.java", 3, 25), ("Demo.java", 3, 34)]),
        ),
    ),
)


def _payload(response: dict[str, Any]) -> dict[str, Any]:
    """取出 JSON-RPC ``tools/call`` 响应里的 JSON 正文。"""
    assert "error" not in response, response.get("error")
    result = response["result"]
    assert result["isError"] is False
    (content,) = result["content"]
    assert content["type"] == "text"
    payload = json.loads(content["text"])
    assert isinstance(payload, dict)
    return payload


def _sync(root: Path, previous: dict[str, str], files: dict[str, str]) -> None:
    """让目录恰好等于 ``files``：删掉上一步有而这一步没有的文件，其余按字节写入。"""
    for name in previous.keys() - files.keys():
        (root / name).unlink()
    for name, text in files.items():
        (root / name).write_bytes(text.encode("utf-8"))


def _nav_view(answer: dict[str, Any]) -> dict[str, Any]:
    """MCP 与 CLI 共用的调用方答复摘要（只取确定性字段）。"""
    return {
        "verdict": answer["verdict"],
        "completeness": answer["completeness"],
        "truncated": answer["truncated"],
        "caller_count": answer["caller_count"],
        "callers": sorted(
            (row["file"], row["name"], row["line"], row["call_site_line"])
            for row in answer["callers"]
        ),
    }


def _graph_view(graph: dict[str, Any], node: str) -> dict[str, Any]:
    """星图追踪摘要：唯一调用方、每个调用点（含列）及截断/完整性字段。"""
    assert graph["attributes"]["focus"] == node
    assert {e["target"] for e in graph["edges"]} <= {node}
    sites = []
    for edge in graph["edges"]:
        file, name, line = edge["source"].rsplit(":", 2)
        sites.append(
            (
                file,
                name,
                int(line),
                edge["attributes"]["line"],
                edge["attributes"]["callee_column"],
            )
        )
    stats = graph["stats"]
    return {
        "callers": sorted({site[:3] for site in sites}),
        "sites": sorted(
            ((s[0], s[3], s[4]) for s in sites),
            key=lambda s: (s[0], s[1], -1 if s[2] is None else s[2]),
        ),
        "site_lines": sorted((s[:3], s[3]) for s in sites),
        "truncated": [graph["attributes"]["truncated"], stats["truncated"]],
        "completeness": stats["completeness"],
        "unbound_sites": stats["unbound_sites"],
    }


def _http_trace(root: Path, node: str) -> dict[str, Any]:
    """在该目录自己的服务上，经真实 HTTP 读取上游深度 1 的追踪。"""
    query = urlencode({"id": node, "direction": "upstream", "depth": 1})
    service = KnowledgeGraphService(str(root))
    with ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service)) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/api/trace?{query}"
            with urlopen(url, timeout=10) as response:
                return json.load(response)
        finally:
            server.shutdown()
            thread.join(timeout=2)


def _observe(client: MCPClient, root: Path, chain: Chain, step: Step) -> dict[str, Any]:
    """同一目录上三个入口各自的归一化答复。"""
    bound = _payload(client.call("set_project_path", {"project_path": str(root)}))
    assert bound["project_root"] == str(root.resolve())
    args = {"action": "callers", "function_name": chain.target}
    args.update(file_path=chain.file, include_bodies=False, output_format="json")
    return {
        "mcp": _nav_view(_payload(client.call("nav", args))),
        "cli": _nav_view(helpers.cli_trace_callers(root, chain.target, chain.file)),
        "graph": _graph_view(_http_trace(root, step.node), step.node),
    }


def _summarise(seen: dict[str, Any]) -> dict[str, Any]:
    """校验规则 1-3 后，合并成与期望表同形的摘要。"""
    mcp, cli, graph = seen["mcp"], seen["cli"], seen["graph"]
    assert mcp == cli, "规则 3：MCP 与 CLI 的调用方答复不一致"
    rows = mcp["callers"]
    unique = sorted({row[:3] for row in rows})
    assert unique == graph["callers"], "规则 1：唯一调用方与星图不一致"
    for *caller, call_site_line in rows:
        known = [line for key, line in graph["site_lines"] if key == tuple(caller)]
        assert call_site_line in known, f"规则 2：{caller} 的调用行不在星图位置 {known}"
    return {
        "callers": unique,
        "sites": graph["sites"],
        "caller_count": mcp["caller_count"],
        "verdict": mcp["verdict"],
        "completeness": [mcp["completeness"], graph["completeness"]],
        "truncated": [mcp["truncated"], *graph["truncated"]],
        "unbound_sites": graph["unbound_sites"],
    }


@pytest.mark.parametrize(
    "chain", [CHAIN_A, CHAIN_B, CHAIN_C], ids=lambda chain: chain.name
)
def test_chain_agrees_across_surfaces_and_rebuild(
    mcp_server: MCPClient, tmp_path: Path, chain: Chain
) -> None:
    """#2170：逐步增量发布与独立重建，三个入口的答复一致且等于期望表。"""
    client = initialized(mcp_server)
    live = tmp_path / "live"
    live.mkdir()
    previous: dict[str, str] = {}
    incremental, rebuilt = [], []
    for index, step in enumerate(chain.steps):
        _sync(live, previous, step.files)
        helpers.publish_trace_fixture(live, "full" if index == 0 else "incremental")
        previous = step.files
        fresh = tmp_path / f"rebuilt-{index:02d}"
        fresh.mkdir()
        _sync(fresh, {}, step.files)
        helpers.publish_trace_fixture(fresh, "full")
        incremental.append((step.name, _observe(client, live, chain, step)))
        rebuilt.append((step.name, _observe(client, fresh, chain, step)))
    assert incremental == rebuilt
    summaries = [(name, _summarise(seen)) for name, seen in incremental]
    assert summaries == [(step.name, step.expected) for step in chain.steps]
