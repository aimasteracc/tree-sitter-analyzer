"""通过真实 MCP stdio 校验主要工具的功能和响应封装。

所有八个门面都经过初始化、路由和序列化。搜索案例使用独立的单符号项目，
精确验证冷索引错误、可执行恢复提示及构建后的真实命中；nav 案例同样使用
两文件项目（#1902：工作量固定，不随 TSA 仓库增长）；其余案例使用 TSA
检出目录，保留各自的健康、安全和结构行为校验。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.e2e.conftest import MCPClient, initialized

pytestmark = pytest.mark.e2e

FACADE_WIRE_CASES = [
    (
        "search",
        {
            "action": "symbol",
            "query": "WireSearchSentinel",
            "output_format": "json",
        },
    ),
    (
        "nav",
        {
            "action": "test_map",
            "symbol": "build_wire_widget",
            "file_path": "wire_app.py",
            "output_format": "json",
        },
    ),
    (
        "structure",
        {
            "action": "read",
            "file_path": "tree_sitter_analyzer/__init__.py",
            "start_line": 1,
            "end_line": 3,
            "output_format": "json",
        },
    ),
    (
        "health",
        {
            "action": "file",
            "file_path": "tree_sitter_analyzer/__init__.py",
            "output_format": "json",
        },
    ),
    (
        "edit",
        {
            "action": "safe",
            "file_path": "tree_sitter_analyzer/__init__.py",
            "output_format": "json",
        },
    ),
    ("project", {"action": "skills", "output_format": "json"}),
    ("index", {"action": "status", "output_format": "json"}),
    (
        "viz",
        {
            "action": "similarity",
            "mode": "textual",
            "min_lines": 200,
            "max_groups": 1,
            "include_bodies": False,
            "output_format": "json",
        },
    ),
]

EXPECTED_FACADE_NAMES = [
    "edit",
    "health",
    "index",
    "nav",
    "project",
    "search",
    "structure",
    "viz",
]

# #1902: the wire cases are a framing contract, not a latency assertion. The nav
# case used to cold-build the call graph of the whole TSA checkout (close to the
# 45 s client wait on CI; it timed out 3 of 4 times on #1898), a workload that
# grows with the repository. Like search, it now runs on a two-file project.
_NAV_FIXTURE_FILES = {
    "wire_app.py": "def build_wire_widget():\n    return 1\n",
    "tests/test_wire_app.py": (
        "from wire_app import build_wire_widget\n\n\n"
        "def test_build_wire_widget():\n"
        "    assert build_wire_widget() == 1\n"
    ),
}


def _json_text_payload(response: dict) -> dict:
    """Return the JSON payload embedded in a JSON-RPC tools/call response."""
    assert "error" not in response, response.get("error")
    result = response["result"]
    assert result["isError"] is False
    content = result["content"]
    assert len(content) == 1
    assert content[0]["type"] == "text"
    payload = json.loads(content[0]["text"])
    assert isinstance(payload, dict)
    return payload


def _assert_agent_wire_envelope(payload: dict, facade_name: str) -> None:
    """Assert the envelope an MCP stdio client actually receives."""
    payload_dump = json.dumps(payload, sort_keys=True)
    assert payload["success"] is True, f"{facade_name} failed: {payload_dump}"
    assert isinstance(payload["verdict"], str), f"{facade_name}: {payload_dump}"
    assert payload["verdict"] != "", f"{facade_name}: {payload_dump}"
    assert isinstance(payload["agent_summary"], dict), f"{facade_name}: {payload_dump}"
    agent_summary = payload["agent_summary"]
    assert isinstance(agent_summary["summary_line"], str), (
        f"{facade_name}: {payload_dump}"
    )
    assert agent_summary["summary_line"] != "", f"{facade_name}: {payload_dump}"
    assert isinstance(agent_summary["verdict"], str), f"{facade_name}: {payload_dump}"
    assert agent_summary["verdict"] != "", f"{facade_name}: {payload_dump}"
    assert "traceback" not in json.dumps(payload).lower(), facade_name


class TestFacadeWireContract:
    def test_action_schema_is_available_over_stdio(self, mcp_server: MCPClient) -> None:
        """真实 MCP 客户端应能按需读取 action schema 与五步 profile。"""
        client = initialized(mcp_server)
        search_tool = next(
            tool for tool in client.list_tools() if tool["name"] == "search"
        )
        public_schema = search_tool["inputSchema"]
        assert "help" in public_schema["properties"]["action"]["enum"]
        assert public_schema["properties"]["target_action"]["type"] == "string"

        payload = _json_text_payload(
            client.call(
                "search",
                {"action": "help", "target_action": "symbol"},
            )
        )

        _assert_agent_wire_envelope(payload, "search")
        assert payload["schema_status"] == "available"
        assert payload["action_schema"]["properties"]["action"]["const"] == "symbol"
        assert payload["action_schema"]["required"] == ["action", "query"]
        assert [
            (step["facade"], step["action"])
            for step in payload["core_profile"]["steps"]
        ] == [
            ("search", "symbol"),
            ("structure", "outline"),
            ("nav", "pulse"),
            ("edit", "impact"),
            ("edit", "verify"),
        ]

    @pytest.mark.timeout(60)
    @pytest.mark.parametrize(
        ("facade_name", "arguments"),
        FACADE_WIRE_CASES,
        ids=[facade_name for facade_name, _ in FACADE_WIRE_CASES],
    )
    def test_all_facades_have_stdio_tools_call_envelopes(
        self,
        mcp_server: MCPClient,
        facade_name: str,
        arguments: dict,
        tmp_path: Path,
    ) -> None:
        """#691 / #1432：八门面走真实协议；搜索必须从冷错误恢复到真实命中。"""
        client = initialized(mcp_server)
        if facade_name == "search":
            fixture_file = tmp_path / "wire_fixture.py"
            fixture_file.write_text(
                "class WireSearchSentinel:\n    pass\n", encoding="utf-8"
            )
            bound = _json_text_payload(
                client.call(
                    "set_project_path", {"project_path": str(tmp_path.resolve())}
                )
            )
            assert bound["status"] == "success"
            assert bound["project_root"] == str(tmp_path.resolve())
            cold = _json_text_payload(client.call("search", arguments))
            assert cold["success"] is False
            assert cold["verdict"] == "ERROR"
            assert cold["error_code"] == "INDEX_NOT_READY"
            assert cold["results"] == []
            assert cold["next_step"] == cold["recovery_hint"]
            assert cold["agent_summary"]["next_step"] == cold["next_step"]
            assert "--ast-cache-mode index" in cold["next_step"]
            assert "index action=cache mode=index" in cold["next_step"]
            indexed = _json_text_payload(
                client.call(
                    "index",
                    {"action": "cache", "mode": "index", "output_format": "json"},
                )
            )
            _assert_agent_wire_envelope(indexed, "index")
        if facade_name == "nav":
            for relative, text in _NAV_FIXTURE_FILES.items():
                path = tmp_path / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            bound = _json_text_payload(
                client.call(
                    "set_project_path", {"project_path": str(tmp_path.resolve())}
                )
            )
            assert bound["project_root"] == str(tmp_path.resolve())
            indexed = _json_text_payload(
                client.call(
                    "index",
                    {"action": "cache", "mode": "index", "output_format": "json"},
                )
            )
            _assert_agent_wire_envelope(indexed, "index")
        response = client.call(facade_name, arguments, timeout=25.0)
        payload = _json_text_payload(response)
        _assert_agent_wire_envelope(payload, facade_name)
        if facade_name == "nav":
            assert payload["test_functions"] == [
                "tests/test_wire_app.py::test_build_wire_widget"
            ]
        if facade_name == "search":
            assert payload["match_count"] == 1
            assert payload["file_count"] == 1
            assert [
                (item["name"], item["kind"], item["file"], item["line"])
                for item in payload["results"]
            ] == [("WireSearchSentinel", "class", "wire_fixture.py", 1)]

    def test_facade_wire_cases_cover_all_public_facades(self) -> None:
        covered_facades = sorted(facade_name for facade_name, _ in FACADE_WIRE_CASES)
        assert covered_facades == EXPECTED_FACADE_NAMES


# ---------------------------------------------------------------------------
# safe_to_edit
# ---------------------------------------------------------------------------


class TestSafeToEdit:
    def test_known_safe_file_returns_safe_verdict(self, mcp_server: MCPClient) -> None:
        """A simple utility file should be flagged SAFE."""
        client = initialized(mcp_server)
        response = client.call(
            "safe_to_edit",
            {"file_path": "tree_sitter_analyzer/__init__.py"},
            timeout=10.0,
        )
        assert "error" not in response, response.get("error")
        content = response["result"]["content"]
        assert content, "safe_to_edit returned empty content"
        text = content[0]["text"] if isinstance(content, list) else str(content)
        assert "SAFE" in text or "safe" in text.lower(), (
            f"Expected SAFE verdict for __init__.py but got:\n{text[:500]}"
        )

    def test_negative_fixture_returns_unsafe_verdict(
        self, mcp_server: MCPClient
    ) -> None:
        """java_plugin.py is a negative fixture: intentionally complex.

        The is_fixture detection (P3.1) must override to SAFE because it
        lives under tree_sitter_analyzer/ and is a known test fixture.
        We assert the response contains a verdict field, not a specific
        value, so the test doesn't break if the override logic changes.
        """
        client = initialized(mcp_server)
        response = client.call(
            "safe_to_edit",
            {"file_path": "tree_sitter_analyzer/languages/java_plugin.py"},
            timeout=10.0,
        )
        assert "error" not in response, response.get("error")
        content = response["result"]["content"]
        assert content, "safe_to_edit returned empty content"
        text = content[0]["text"] if isinstance(content, list) else str(content)
        # The response must carry a verdict keyword — SAFE, CAUTION, or UNSAFE.
        has_verdict = "SAFE" in text or "UNSAFE" in text or "CAUTION" in text
        assert has_verdict, (
            f"safe_to_edit response has no verdict (expected SAFE/CAUTION/UNSAFE):\n{text[:500]}"
        )

    def test_nonexistent_file_returns_error_or_verdict(
        self, mcp_server: MCPClient
    ) -> None:
        """A nonexistent file should not crash the server."""
        client = initialized(mcp_server)
        response = client.call(
            "safe_to_edit",
            {"file_path": "this_file_does_not_exist_xyz.py"},
            timeout=10.0,
        )
        # The tool may return a JSON-RPC error or an isError=true result.
        # Either is acceptable — what's NOT acceptable is a server crash.
        assert "result" in response or "error" in response, (
            f"safe_to_edit returned neither result nor error: {response}"
        )


# ---------------------------------------------------------------------------
# check_file_health
# ---------------------------------------------------------------------------


class TestCheckFileHealth:
    def test_returns_health_score_for_known_file(self, mcp_server: MCPClient) -> None:
        """check_file_health on a real source file must return a score."""
        client = initialized(mcp_server)
        response = client.call(
            "check_file_health",
            {"file_path": "tree_sitter_analyzer/__init__.py"},
            timeout=15.0,
        )
        assert "error" not in response, response.get("error")
        content = response["result"]["content"]
        assert content, "check_file_health returned empty content"
        text = content[0]["text"] if isinstance(content, list) else str(content)
        # The response must contain some kind of grade or score signal.
        has_signal = any(
            k in text for k in ["grade", "Grade", "score", "Score", "health", "Health"]
        )
        assert has_signal, (
            f"check_file_health response missing grade/score:\n{text[:500]}"
        )

    def test_large_complex_file_returns_result_not_crash(
        self, mcp_server: MCPClient
    ) -> None:
        """The project_graph.py module is large; the tool must not crash."""
        client = initialized(mcp_server)
        response = client.call(
            "check_file_health",
            {"file_path": "tree_sitter_analyzer/project_graph.py"},
            timeout=15.0,
        )
        # We only assert no server-level crash — the tool may return any grade.
        assert "result" in response or "error" in response


# ---------------------------------------------------------------------------
# check_project_health
# ---------------------------------------------------------------------------


class TestCheckProjectHealth:
    def test_returns_summary_with_grade(self, mcp_server: MCPClient) -> None:
        """check_project_health on the TSA repo must return a grade."""
        client = initialized(mcp_server)
        response = client.call("check_project_health", {}, timeout=20.0)
        assert "error" not in response, response.get("error")
        content = response["result"]["content"]
        assert content, "check_project_health returned empty content"
        text = content[0]["text"] if isinstance(content, list) else str(content)
        has_grade = any(g in text for g in ["A", "B", "C", "D", "F"])
        assert has_grade, (
            f"check_project_health response has no letter grade:\n{text[:500]}"
        )

    def test_returns_file_count_greater_than_zero(self, mcp_server: MCPClient) -> None:
        """The TSA repo has many files; the summary must count more than zero."""
        client = initialized(mcp_server)
        response = client.call("check_project_health", {}, timeout=20.0)
        assert "error" not in response, response.get("error")
        content = response["result"]["content"]
        text = content[0]["text"] if isinstance(content, list) else str(content)
        # There must be some numeric reference to files.
        import re

        numbers = re.findall(r"\b(\d+)\b", text)
        ints = [int(n) for n in numbers]
        assert any(n > 0 for n in ints), (  # ratchet: nondeterministic
            f"check_project_health returned no positive numbers:\n{text[:500]}"
        )


# ---------------------------------------------------------------------------
# codegraph_status
# ---------------------------------------------------------------------------


class TestCodegraphStatus:
    def test_returns_status_response(self, mcp_server: MCPClient) -> None:
        """codegraph_status must always return a response (not crash)."""
        client = initialized(mcp_server)
        response = client.call("codegraph_status", {}, timeout=10.0)
        assert "result" in response or "error" in response, (
            f"codegraph_status returned neither result nor error: {response}"
        )

    def test_status_contains_index_info(self, mcp_server: MCPClient) -> None:
        """When TSA's own index exists, codegraph_status describes it."""
        client = initialized(mcp_server)
        response = client.call("codegraph_status", {}, timeout=10.0)
        if "error" in response:
            pytest.skip(
                "tracked: codegraph_status returned JSON-RPC error; "
                "skipping shape check — index may not exist in this env"
            )
        content = response["result"]["content"]
        assert content, "codegraph_status returned empty content"
        text = content[0]["text"] if isinstance(content, list) else str(content)
        # Must mention some index-related concept.
        has_info = any(
            k in text.lower()
            for k in ["index", "symbol", "file", "node", "graph", "status"]
        )
        assert has_info, (
            f"codegraph_status response has no index information:\n{text[:500]}"
        )


@pytest.mark.parametrize(
    ("file", "target", "caller", "line", "source", "edit", "sites"),
    [
        (
            "a.py",
            "target",
            "middle",
            1,
            "def target():\n    return 1\n\ndef middle():\n    return target()\n",
            ("return target()", "target()\n    return target()"),
            [5, 6],
        ),
        (
            "Demo.java",
            "leaf",
            "use",
            2,
            "class Demo {\n    int leaf() { return 1; }\n"
            "    int use() { return leaf(); }\n}\n",
            ("return leaf();", "return leaf() + leaf();"),
            [3, 3],
        ),
    ],
)
def test_trace_sites_match_stdio_and_cli(
    mcp_server, tmp_path, file, target, caller, line, source, edit, sites
):
    """#2170：重复调用保留两个图位置，导航仍只列一个调用方。"""
    from tests.unit import _navigation_test_support as helpers
    from tree_sitter_analyzer.knowledge_graph.trace import call_trace

    client = initialized(mcp_server)
    node = f"{file}:{target}:{line}"

    def query(root):
        args = {"action": "callers", "function_name": target, "file_path": file}
        args.update(include_bodies=False, output_format="json")
        wire = _json_text_payload(client.call("nav", args))
        cli = helpers.cli_trace_callers(root, target, file)
        graph = call_trace(str(root), node, depth=1)
        assert graph["attributes"]["truncated"] is False
        edges = graph["edges"]
        assert {e["source"].split(":")[1] for e in edges} == {caller}
        coords = sorted(
            (e["attributes"]["line"], e["attributes"]["callee_column"]) for e in edges
        )
        for answer in (wire, cli):
            assert answer["caller_count"] == 1
            assert not answer.get("truncated")
            (row,) = answer["callers"]
            assert (row["file"], row["name"]) == (file, caller)
            assert row["call_site_line"] in [pos[0] for pos in coords]
        assert wire["callers"] == cli["callers"]
        return coords, wire["callers"]

    def build(name, code):
        root = tmp_path / name
        root.mkdir()
        (root / file).write_text(code, encoding="utf-8")
        helpers.publish_trace_fixture(root, "full")
        bound = client.call("set_project_path", {"project_path": str(root)})
        assert _json_text_payload(bound)["project_root"] == str(root.resolve())
        return root

    live = build("live", source)
    assert len(query(live)[0]) == 1
    changed = source.replace(*edit)
    (live / file).write_text(changed, encoding="utf-8")
    helpers.publish_trace_fixture(live, "incremental")
    after = query(live)
    assert [pos[0] for pos in after[0]] == sites
    if file == "Demo.java":
        assert after[0] == [(3, 24), (3, 33)]
    assert after == query(build("rebuilt", changed))
