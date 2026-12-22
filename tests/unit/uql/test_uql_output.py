"""RFC-0041 §4：有界的 compact 输出、分页与续页句柄。"""

from __future__ import annotations

import asyncio
import json

import pytest

from tests.unit.uql._fake_backends import FakeBackends, callers_payload, sym
from tree_sitter_analyzer.uql import answer
from tree_sitter_analyzer.uql.output import canonical, encode_cursor, query_digest
from tree_sitter_analyzer.uql.parser import parse_query


def _answer(args: dict, fb: FakeBackends) -> dict:
    return asyncio.run(answer(args, fb))


def _five_callers(**kw) -> FakeBackends:
    rows = [(f"c{i}", "src/b.py", 10 + i) for i in range(5)]
    return FakeBackends({"t": [sym("t")]}, {"t": callers_payload(*rows)}, **kw)


Q = "symbol('t').callers()"


def _key(text: str) -> str:
    return canonical(parse_query(text).value)  # type: ignore[union-attr]


def test_compact_rows_are_file_line_name_strings() -> None:
    out = _answer({"query": Q}, _five_callers())
    assert out["results"]["callers"][:2] == ["src/b.py:10 c0", "src/b.py:11 c1"]


def test_class_qualified_label() -> None:
    fb = FakeBackends({"m": [sym("m", **{"class": "Cls"})]})
    out = _answer({"query": "symbol('m')"}, fb)
    assert out["results"]["symbol"] == ["src/a.py:1 Cls.m"]


def test_first_page_is_bounded_and_returns_a_cursor() -> None:
    out = _answer({"query": Q, "limit": 4}, _five_callers())
    assert (
        out["page"]["returned"],
        out["page"]["total"],
        out["page"]["next_cursor"],
    ) == (
        4,
        6,
        encode_cursor(_key(Q), 4, "gen-1"),
    )


def test_pages_concatenate_to_the_whole_answer() -> None:
    fb = _five_callers()
    first = _answer({"query": Q, "limit": 4}, fb)
    second = _answer(
        {"query": Q, "limit": 4, "cursor": first["page"]["next_cursor"]}, fb
    )
    rows = [r for page in (first, second) for g in page["results"].values() for r in g]
    whole = _answer({"query": Q, "limit": 50}, fb)
    assert rows == [r for g in whole["results"].values() for r in g]


def test_last_page_has_no_cursor() -> None:
    fb = _five_callers()
    first = _answer({"query": Q, "limit": 4}, fb)
    second = _answer(
        {"query": Q, "limit": 4, "cursor": first["page"]["next_cursor"]}, fb
    )
    assert second["page"]["next_cursor"] is None


def test_paging_does_not_change_completeness() -> None:
    out = _answer({"query": Q, "limit": 1}, _five_callers())
    assert out["completeness"] == "complete"


def test_cursor_from_another_query_is_rejected() -> None:
    cursor = encode_cursor(_key("symbol('other')"), 1, "gen-1")
    out = _answer({"query": Q, "cursor": cursor}, _five_callers())
    assert out["error_code"] == "UQL_INVALID_CURSOR"


def test_malformed_cursor_is_rejected() -> None:
    out = _answer({"query": Q, "cursor": "uql1:!!!"}, _five_callers())
    assert out["error_code"] == "UQL_INVALID_CURSOR"


def test_cursor_from_another_generation_is_stale() -> None:
    cursor = encode_cursor(_key(Q), 2, "gen-0")
    out = _answer({"query": Q, "cursor": cursor}, _five_callers())
    assert out["error_code"] == "UQL_STALE_CURSOR"


def test_unverifiable_generation_downgrades_continuation_pages() -> None:
    fb = _five_callers(generation=None)
    cursor = encode_cursor(_key(Q), 2, None)
    out = _answer({"query": Q, "cursor": cursor}, fb)
    assert (out["completeness"], out["completeness_reasons"]) == (
        "incomplete",
        ["page:CURSOR_GENERATION_UNVERIFIED"],
    )


def test_evidence_handles_only_for_non_complete_inputs() -> None:
    fb = FakeBackends(
        {"t": [sym("t")]},
        {
            "t": callers_payload(
                ("a", "src/b.py", 2), completeness="unknown", reasons=("X",)
            )
        },
    )
    out = _answer({"query": Q}, fb)
    assert out["evidence"] == [
        {
            "stage": "callers",
            # #1798: a unique name is sent with its file (the unscoped workaround is gone).
            "nav": {
                "action": "callers",
                "function_name": "t",
                "file_path": "src/a.py",
            },
            "r": ["X"],
        }
    ]


def test_complete_answer_carries_no_evidence_block() -> None:
    assert "evidence" not in _answer({"query": Q}, _five_callers())


def test_full_detail_returns_structured_rows_with_provenance() -> None:
    out = _answer({"query": Q, "detail": "full"}, _five_callers())
    assert out["results"]["callers"][0] == {
        "name": "c0",
        "file": "src/b.py",
        "line": 10,
        "depth": 1,
        "via": "src/a.py:1:t",
    }


def test_compact_is_smaller_than_full() -> None:
    fb = _five_callers()
    compact = json.dumps(_answer({"query": Q}, fb))
    full = json.dumps(_answer({"query": Q, "detail": "full"}, fb))
    assert len(compact) < len(full)


def test_invalid_limit_is_typed_tool_argument_error() -> None:
    out = _answer({"query": Q, "limit": 0}, _five_callers())
    assert out["error_code"] == "UQL_INVALID_TOOL_ARGUMENT"


def test_parse_error_payload_keeps_fixed_query() -> None:
    out = _answer({"query": "symbol('t') | callers()"}, _five_callers())
    assert (out["success"], out["error_detail"]["fixed_query"]) == (
        False,
        "symbol('t').callers()",
    )


def test_cursor_is_bound_to_the_ir_not_the_spelling() -> None:
    # #1801 上的 Codex P2：answer 缓存按 IR 共享同一条目，因此一种写法产生的
    # 游标必须能续接另一种写法。
    fb = _five_callers()
    first = _answer({"query": "symbol('t').callers()", "limit": 4}, fb)
    out = _answer(
        {"query": 'symbol("t").callers()', "cursor": first["page"]["next_cursor"]}, fb
    )
    assert (out["success"], out["page"]["offset"]) == (True, 4)


@pytest.mark.parametrize(
    "payload",
    [b"[1]", b'{"q": "x"}'],
)
def test_cursor_with_wrong_payload_shape_is_rejected(payload: bytes) -> None:
    import base64

    cursor = "uql1:" + base64.urlsafe_b64encode(payload).decode().rstrip("=")
    out = _answer({"query": Q, "cursor": cursor}, _five_callers())
    assert out["error_code"] == "UQL_INVALID_CURSOR"


def test_cursor_with_negative_offset_is_rejected() -> None:
    import base64
    import json as _json

    body = _json.dumps({"q": query_digest(_key(Q)), "o": -1, "g": None}).encode()
    cursor = "uql1:" + base64.urlsafe_b64encode(body).decode().rstrip("=")
    out = _answer({"query": Q, "cursor": cursor}, _five_callers())
    assert out["error_code"] == "UQL_INVALID_CURSOR"


def test_cursor_with_non_string_generation_is_rejected() -> None:
    import base64
    import json as _json

    body = _json.dumps({"q": query_digest(_key(Q)), "o": 1, "g": 5}).encode()
    cursor = "uql1:" + base64.urlsafe_b64encode(body).decode().rstrip("=")
    out = _answer({"query": Q, "cursor": cursor}, _five_callers())
    assert out["error_code"] == "UQL_INVALID_CURSOR"


def test_cursor_past_the_end_is_rejected() -> None:
    out = _answer(
        {"query": Q, "cursor": encode_cursor(_key(Q), 99, "gen-1")}, _five_callers()
    )
    assert out["error_code"] == "UQL_INVALID_CURSOR"


def test_integral_float_limit_is_accepted() -> None:
    out = _answer({"query": Q, "limit": 2.0}, _five_callers())
    assert out["page"]["returned"] == 2


def test_unknown_detail_level_is_a_typed_tool_error() -> None:
    out = _answer({"query": Q, "detail": "verbose"}, _five_callers())
    assert out["error_code"] == "UQL_INVALID_TOOL_ARGUMENT"


def test_full_detail_reports_class_and_indexed_files() -> None:
    fb = FakeBackends({"m": [sym("m", **{"class": "Cls"})]})
    out = _answer({"query": "symbol('m')", "detail": "full"}, fb)
    assert (out["results"]["symbol"][0]["class"], out["indexed_files"]) == ("Cls", 10)


def test_impact_output_splits_callers_tests_and_files() -> None:
    fb = FakeBackends(
        {"t": [sym("t")]},
        {
            "t": callers_payload(("a", "src/b.py", 2)),
            "a": callers_payload(("test_a", "tests/test_b.py", 4)),
        },
    )
    out = _answer({"query": "symbol('t').impact()"}, fb)
    assert (out["results"]["impact"], out["results"]["impact.tests"], out["files"]) == (
        ["src/b.py:2 a"],
        ["tests/test_b.py:4 test_a"],
        ["src/a.py", "src/b.py", "tests/test_b.py"],
    )


def test_unproven_selector_stage_carries_a_note() -> None:
    fb = FakeBackends(selection=[sym("a")])
    out = _answer({"query": ".function:calls(#t)"}, fb)
    assert out["stages"][0]["note"] == (
        "unproven predicates: :calls. :calls reads call edges without a coverage "
        "proof; symbol('X').callers() answers the same question with nav-callers "
        "completeness."
    )


def test_evidence_handles_are_capped_at_three() -> None:
    gap_payload = callers_payload(completeness="unknown", reasons=("X",))
    rows = [(f"c{i}", "src/b.py", i + 1) for i in range(5)]
    callers = {"t": callers_payload(*rows)} | {f"c{i}": gap_payload for i in range(5)}
    fb = FakeBackends({"t": [sym("t")]}, callers)
    out = _answer({"query": "symbol('t').callers().callers()"}, fb)
    assert len(out["evidence"]) == 3


def test_symbol_absence_names_the_fix_instead_of_a_census() -> None:
    """dogfood 2026-11-09（P1-2）：不存在符号必须是 unknown + 可执行 next_step。

    修复前：``NOT_FOUND`` + ``complete`` + ``next_step="Answer is complete for
    every stage."``，agent 会据此收工。
    """
    out = _answer({"query": "symbol('missing_name').callers()"}, FakeBackends())
    assert (out["success"], out["verdict"], out["completeness"]) == (
        True,
        "NOT_FOUND",
        "unknown",
    )
    assert out["completeness_reasons"] == ["symbol:SYMBOL_NOT_DEFINED"]
    assert out["agent_summary"]["next_step"] == (
        "No indexed definition for missing_name: check spelling or qualify as "
        "Class.method; refresh the index (index action=cache mode=index) if the "
        "source changed, then retry."
    )


def test_an_empty_callers_stage_adds_an_absence_hint() -> None:
    """空 callers + stage 覆盖完整 → 提示（possible），并指向能签发证书的命令。"""
    fb = FakeBackends({"t": [sym("t")]}, {"t": callers_payload()})

    payload = _answer({"query": Q}, fb)

    hint = payload["absence_hint"]
    assert (hint["kind"], hint["confidence"]) == ("possibly_unreferenced", "possible")
    assert "callers=0" in hint["detail"]
    assert "nav action=callers" in hint["next_step"]


def test_an_incomplete_callers_stage_gets_no_absence_hint() -> None:
    """stage 覆盖不完整时不给提示：空结果可能只是没查到。"""
    fb = FakeBackends(
        {"t": [sym("t")]},
        {"t": callers_payload(completeness="unknown", reasons=("UNRESOLVED_INBOUND",))},
    )

    payload = _answer({"query": Q}, fb)

    assert "absence_hint" not in payload


def test_a_trailing_non_relation_stage_gets_no_absence_hint() -> None:
    """末尾是 take/sort 时不提示：缺席问的是关系 stage 本身。"""
    fb = FakeBackends({"t": [sym("t")]}, {"t": callers_payload()})

    payload = _answer({"query": "symbol('t').callers().take(3)"}, fb)

    assert "absence_hint" not in payload


def test_answer_etag_is_stable_across_volatile_fields() -> None:
    """§12.1 的 UQL 半边：指纹只认内容与世代，不认耗时等易变字段。"""
    from tree_sitter_analyzer.uql.output import answer_etag

    base = _answer({"query": Q}, _five_callers())
    noisy = {**base, "elapsed_ms": 12}

    assert (
        answer_etag(base, "gen-1") == answer_etag(noisy, "gen-1"),
        answer_etag(base, "gen-1") != answer_etag(base, "gen-2"),
    ) == (True, True)


def _uncertain_tests() -> FakeBackends:
    return FakeBackends(
        {"t": [sym("t")]},
        {
            "t": callers_payload(
                ("wrap", "src/w.py", 1), ("test_t", "tests/test_t.py", 2)
            ),
            "wrap": callers_payload(
                completeness="unknown", reasons=("NON_CALL_REFERENCES",)
            ),
        },
    )


def _test_query_tool():
    from tree_sitter_analyzer.mcp.tools.uql_tool import UqlTool

    tool = UqlTool(None)
    tool._backends = _uncertain_tests()
    return tool


def test_compact_etag_does_not_hide_full_test_evidence() -> None:
    # 2026-12-22：总行数未变时，简版指纹曾让追查 unknown 的详细请求只收到 unchanged。
    tool = _test_query_tool()
    args = {"query": Q + ".tests()"}
    compact = asyncio.run(tool.execute(args))
    full = asyncio.run(
        tool.execute(
            {**args, "detail": "full", "if_none_match": compact["answer_etag"]}
        )
    )

    assert full.get("unchanged", False) is False
    assert full["completeness_reasons"] == ["tests:NON_CALL_REFERENCES"]
    assert full["stages"][-1]["inputs"][0]["nav"] == compact["evidence"][0]["nav"]


def test_full_test_gap_points_to_the_available_navigation_request() -> None:
    out = _answer({"query": Q + ".tests()", "detail": "full"}, _uncertain_tests())
    assert "stages[].inputs[].nav" in out["agent_summary"]["next_step"]


def test_page_etag_does_not_hide_the_next_page() -> None:
    tool = _test_query_tool()
    args = {"query": Q + ".tests()", "limit": 2}
    first = asyncio.run(tool.execute(args))
    second = asyncio.run(
        tool.execute(
            {
                **args,
                "cursor": first["page"]["next_cursor"],
                "if_none_match": first["answer_etag"],
            }
        )
    )
    assert second.get("results", {}).get("tests") == ["tests/test_t.py:2 test_t"]


@pytest.mark.parametrize("change", ["row", "status", "reason", "proof"])
def test_equal_totals_do_not_mask_a_changed_test_answer(change: str) -> None:
    from tree_sitter_analyzer.uql.output import answer_etag

    fb = _uncertain_tests()
    args = {"query": Q + ".tests()", "detail": "full"}
    before = _answer(args, fb)
    if change == "row":
        fb.callers_map["t"]["callers"][1]["name"] = "test_other"
    elif change == "status":
        fb.callers_map["wrap"] = callers_payload()
    elif change == "reason":
        fb.callers_map["wrap"]["completeness_reasons"] = [
            "UNRESOLVED_IN_DECLARING_FILE"
        ]
    else:
        fb.callers_map["wrap"]["completeness_checks"] = {"required": 13, "checked": 11}
    after = _answer(args, fb)
    assert before["page"]["total"] == after["page"]["total"] == 4
    assert answer_etag(before, "gen-1") != answer_etag(after, "gen-1")


def test_repeated_invalid_cursor_still_returns_the_typed_error() -> None:
    tool = _test_query_tool()
    args = {"query": Q + ".tests()", "cursor": "broken"}
    error = asyncio.run(tool.execute(args))
    retried = asyncio.run(tool.execute({**args, "if_none_match": error["answer_etag"]}))
    assert (retried["success"], retried.get("error_code")) == (
        False,
        "UQL_INVALID_CURSOR",
    )


def test_uql_if_none_match_returns_a_minimal_unchanged_answer(tmp_path) -> None:
    """命中同一指纹时只回最小载荷；过期指纹回完整答案（临时项目，世代稳定）。"""
    import asyncio

    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool
    from tree_sitter_analyzer.mcp.tools.uql_tool import UqlTool

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text(
        "def a():\n    return 1\n\n\ndef b():\n    return a()\n", encoding="utf-8"
    )
    asyncio.run(
        CodeGraphFullIndexTool(str(tmp_path)).execute({"mode": "full", "max_files": 20})
    )

    async def run():
        tool = UqlTool(str(tmp_path))
        query = "symbol('a').callers()"
        first = await tool.execute({"query": query, "output_format": "json"})
        hit = await tool.execute(
            {
                "query": query,
                "output_format": "json",
                "if_none_match": first["answer_etag"],
            }
        )
        stale = await tool.execute(
            {
                "query": query,
                "output_format": "json",
                "if_none_match": "sha256:deadbeef",
            }
        )
        return first, hit, stale

    first, hit, stale = asyncio.run(run())

    assert (first["answer_etag"].startswith("sha256:"), hit["unchanged"]) == (
        True,
        True,
    )
    assert set(hit) == {
        "success",
        "unchanged",
        "answer_etag",
        "query",
        "index_generation",
    }
    assert "unchanged" not in stale
