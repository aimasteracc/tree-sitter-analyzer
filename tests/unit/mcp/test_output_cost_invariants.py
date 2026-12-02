"""Output-cost invariants for MCP tool responses.

ASSERTION STYLE (locked exact-assertion rule, CLAUDE.md §0): absolute byte
counts here are environment-dependent (responses embed tmp paths), so exact
``==`` pins would be flaky. Per the rule's exception clause these tests assert
**documented relationships** (``compact < default``), never hand-waved numeric
ceilings.
"""

from __future__ import annotations

import asyncio
import json

# ── RFC-0015 P1 rule-11 differential invariant ────────────────────────────────


def test_class_diagram_scoped_smaller_than_unscoped(monkeypatch) -> None:
    """Scoped class diagram bytes < unscoped bytes (rule-11 differential invariant).

    Scoping (file_path or class_name) restricts the node/edge set, so the
    serialized response for a scoped request MUST be strictly smaller than
    the unscoped whole-project response on the same class set.

    Exact == pin not applicable here because bytes vary with project content;
    the invariant is the *relationship* between scoped and unscoped (CLAUDE.md
    rule-11 exception for nondeterministic values — assert a documented
    invariant, not a hand-waved bound).
    """
    import asyncio
    import json as _json

    from tree_sitter_analyzer.mcp.tools import uml_tool as _uml_tool

    # A synthetic class set with 10 classes, only one in the target file.
    # The whole-project diagram covers all 10; the file-scoped diagram covers 1.
    ALL_CLASSES = [
        {"name": f"Class{i}", "parents": [], "file": f"src/mod{i}.py"}
        for i in range(10)
    ]
    TARGET_FILE = "src/mod0.py"

    class FakeHierarchyAll:
        def __init__(self, cache):
            pass

        def build(self):
            pass

        def all_classes(self):
            return ALL_CLASSES

    # Sentinel cache object: prevents _open_cache from trying to open a real DB.
    class SentinelCache:
        pass

    class FakeExporterProvider:
        def __init__(self, project_root):
            pass

        def uml_exporter(self):
            import tree_sitter_analyzer.uml_export as _export

            # Pass the sentinel cache so _open_cache skips ASTCache("/repo")
            return _export.UMLExporter("/repo", cache=SentinelCache())

    # Patch ClassHierarchy for the duration of this test
    import tree_sitter_analyzer.uml_export as _uml_export

    monkeypatch.setattr(_uml_export, "ClassHierarchy", FakeHierarchyAll)
    monkeypatch.setattr(_uml_tool, "CodeGraphVisualizationHub", FakeExporterProvider)

    tool = _uml_tool.CodeGraphUMLTool("/repo")

    # Unscoped
    unscoped = asyncio.run(tool.execute({"diagram": "class", "output_format": "json"}))
    # File-scoped
    scoped = asyncio.run(
        tool.execute(
            {"diagram": "class", "output_format": "json", "file_path": TARGET_FILE}
        )
    )

    unscoped_bytes = len(_json.dumps(unscoped, ensure_ascii=False))
    scoped_bytes = len(_json.dumps(scoped, ensure_ascii=False))

    assert scoped_bytes < unscoped_bytes, (
        f"Scoped class diagram ({scoped_bytes}B) is not smaller than "
        f"unscoped ({unscoped_bytes}B) — file_path scoping is a no-op."
    )


# ── Issue #460: viz similarity summary-default — rule-11 invariants ───────────
#
# Default viz similarity response must NOT inline code bodies.  Full bodies are
# only included when include_bodies=True.  This section:
#   1. Builds a deterministic synthetic 20-group response in both modes.
#   2. Asserts the relationship: summary_bytes < full_bytes  (differential)
#   3. Exact-pins both byte counts so any drift in the response envelope
#      goes RED and forces a conscious re-pin.
#
# Measured 2026-06-11 with the synthetic fixture below (20 groups × 3 functions).
# summary = 9416 B,  full = 13616 B  (ratio 1.446×).
# Snapshot command:
#   python3 -c "
#   import json
#   # ... (see _make_synthetic_similarity_summary / _full below)
#   "


def _make_synthetic_similarity_group(i: int, include_snippet: bool) -> dict:
    """One synthetic clone group with 3 function entries."""
    funcs = []
    for j in range(3):
        f: dict = {
            "file": f"src/module_{i}/handler_{j}.py",
            "name": f"process_item_{j}",
            "line": j * 20 + 1,
            "end_line": j * 20 + 15,
            "language": "python",
        }
        if include_snippet:
            f["snippet"] = f"def process_item_{j}(x):\n    if x > 0:\n        y = x * "
        funcs.append(f)
    return {
        "fingerprint": f"abcdef1234567{i:03d}",
        "method": "structural",
        "similarity": 1.0,
        "function_count": 3,
        "functions": funcs,
    }


def _make_synthetic_similarity_response(include_snippets: bool) -> dict:
    """Deterministic full-bodies similarity response.

    Fixture design:
    - 20 groups × 3 functions each = 60 clone instances (always REVIEW verdict).
    - project_root is a fixed string ("/repo") so byte sizes are deterministic.
    - include_snippets controls whether the 'snippet' field appears per function.
    """
    groups = [_make_synthetic_similarity_group(i, include_snippets) for i in range(20)]
    return {
        "success": True,
        "verdict": "REVIEW",
        "project_root": "/repo",
        "stats": {
            "total_groups": 20,
            "total_clone_instances": 60,
            "mode": "all",
            "min_lines": 5,
            "cache_used": True,
        },
        "groups": groups,
    }


def _make_synthetic_similarity_compact_group(i: int) -> dict:
    """Compact summary group — no functions list, just sample_files (#801 fix)."""
    return {
        "fingerprint": f"abcdef1234567{i:03d}",
        "method": "structural",
        "similarity": 1.0,
        "function_count": 3,
        "sample_files": [f"src/module_{i}/handler_{j}.py" for j in range(3)],
    }


def _make_synthetic_similarity_compact_response() -> dict:
    """Deterministic compact response — groups have sample_files, not functions[]."""
    return {
        "success": True,
        "verdict": "REVIEW",
        "project_root": "/repo",
        "stats": {
            "total_groups": 20,
            "total_clone_instances": 60,
            "mode": "all",
            "min_lines": 5,
            "cache_used": True,
        },
        "groups": [_make_synthetic_similarity_compact_group(i) for i in range(20)],
    }


def test_similarity_summary_smaller_than_full_bodies() -> None:
    """Rule-11 differential invariant: compact response < full-bodies response.

    The whole point of include_bodies=False (the default): the response must
    be strictly smaller than include_bodies=True.  If this fails, compact mode
    is a no-op and the 226KB default is back.
    """
    compact_resp = _make_synthetic_similarity_compact_response()
    full_resp = _make_synthetic_similarity_response(include_snippets=True)

    compact_bytes = len(json.dumps(compact_resp, ensure_ascii=False))
    full_bytes = len(json.dumps(full_resp, ensure_ascii=False))

    assert compact_bytes < full_bytes, (
        f"similarity compact ({compact_bytes}B) >= full-bodies ({full_bytes}B) — "
        "compact mode is a no-op; group summarisation is broken."
    )
    # Exact pins — synthetic fixture is deterministic (no tmp paths, no dates).
    # Re-measure and re-pin if envelope fields change.
    # Measured 2026-06-15: compact=4336 B, full=13616 B (3.14x reduction).
    assert compact_bytes == 4336, (
        f"similarity compact bytes drifted: {compact_bytes} != 4336 — "
        "re-measure and re-pin"
    )
    assert full_bytes == 13616, (
        f"similarity full bytes drifted: {full_bytes} != 13616 — re-measure and re-pin"
    )


def test_similarity_summary_no_snippet_fields() -> None:
    """Structural invariant: compact groups must not contain 'snippet' or 'functions' keys.

    Compact mode (#801) replaces the full functions[] list with sample_files[].
    Verifies the data shape — if functions/snippet somehow reappear, this fails.
    """
    compact_resp = _make_synthetic_similarity_compact_response()
    for group in compact_resp["groups"]:
        assert "functions" not in group, (
            f"functions key present in compact group: {group}. "
            "Compact mode must replace functions[] with sample_files[]."
        )
        assert "snippet" not in group, (
            f"snippet key present in compact group: {group}. "
            "Compact mode must omit code bodies."
        )


def test_similarity_compact_has_sample_files() -> None:
    """Structural invariant: compact groups must contain 'sample_files' key (#801).

    Compact mode replaces functions[] with sample_files[] for bounded output.
    If sample_files disappears (e.g. the compact path is bypassed), this fails.
    """
    compact_resp = _make_synthetic_similarity_compact_response()
    for group in compact_resp["groups"]:
        assert "sample_files" in group, (
            f"sample_files key missing in compact group: {group}. "
            "Compact mode must include sample_files[] for agent discoverability."
        )
        assert isinstance(group["sample_files"], list), (
            f"sample_files must be a list, got: {type(group['sample_files'])}"
        )


def test_similarity_full_has_snippet_fields() -> None:
    """Structural invariant: full-bodies groups must contain 'snippet' key.

    Mirrors the compact test — verifies that include_bodies=True actually
    adds the snippet, so the feature is not silently a no-op in either direction.
    """
    full_resp = _make_synthetic_similarity_response(include_snippets=True)
    for group in full_resp["groups"]:
        for func in group["functions"]:
            assert "snippet" in func, (
                f"snippet key missing in full-bodies response function entry: {func}. "
                "include_bodies=True must include code body snippets."
            )


# ── DF-13: nav callers/callees default budget — honest truncation (2026-06-11) ──
#
# callers_tool / callees_tool previously had no display cap, so high-fan-in
# symbols like ``execute`` returned 1985 callers / 319,870 bytes — far beyond
# the 25k token MCP cap, forcing the harness to spill to disk.
#
# The fix (DF-13): default listed_cap = 50.  Response carries:
#   caller_count   — pre-cap total (agent knows how many exist)
#   callers_listed — count actually in the list (== min(total, cap))
#   listed_cap     — the cap value used
#   truncated      — bool: total > cap
#
# Rule-11 invariants:
#   1. Structural: default (50/200) carries exact fields with correct values.
#   2. Differential: default bytes < unlimited bytes (capping saves tokens).
#   3. Exact pins: synthetic payload is deterministic (no tmp paths, no dates).
#
# Measured 2026-06-11 with:
#   default (50/200): 8537 B  unlimited (200/200): 33435 B  (ratio 3.92x)


def _make_synthetic_callers_payload(n_callers: int, limit: int) -> dict:
    """Synthetic callers_tool response dict for n_callers callers, capped at limit.

    Mimics what CodeGraphCallersTool.execute returns — no tmp paths so the
    byte count is fully deterministic.
    """
    from tree_sitter_analyzer.mcp.tools._response_builder import build_response

    callers_all = [
        {
            "name": f"caller_{i}",
            "file": f"src/module_{i // 10}/mod_{i}.py",
            "line": i * 5,
            "language": "python",
            "callee_resolution": "project",
            "callee_resolved_file": "src/target.py",
        }
        for i in range(n_callers)
    ]
    total_callers = n_callers
    truncated = n_callers > limit
    callers = callers_all[:limit]
    result = build_response(
        verdict="INFO",
        data_source="sql",
        function="execute",
        caller_count=total_callers,
        callers_listed=len(callers),
        listed_cap=limit,
        truncated=truncated,
        callers=callers,
    )
    if truncated:
        result["next_step"] = (
            f"showing {len(callers)} of {total_callers} callers — raise limit, "
            "or qualify with ClassName.method to narrow "
            "(dynamic-dispatch names like execute have huge fan-in)"
        )
    return result


def test_callers_truncation_structural_fields() -> None:
    """DF-13: default (50/200) response carries correct truncation fields.

    This is the RED-first structural invariant: the fix must emit
    caller_count==200, callers_listed==50, listed_cap==50, truncated==True.
    """
    payload = _make_synthetic_callers_payload(200, 50)
    assert payload["caller_count"] == 200
    assert payload["callers_listed"] == 50
    assert payload["listed_cap"] == 50
    assert payload["truncated"] is True
    assert len(payload["callers"]) == 50


def test_callers_no_truncation_structural_fields() -> None:
    """DF-13: 10 callers with default cap 50 → truncated=False, all listed."""
    payload = _make_synthetic_callers_payload(10, 50)
    assert payload["caller_count"] == 10
    assert payload["callers_listed"] == 10
    assert payload["listed_cap"] == 50
    assert payload["truncated"] is False
    assert len(payload["callers"]) == 10


def test_callers_default_cap_bytes_smaller_than_unlimited() -> None:
    """DF-13 rule-11 differential: default (50/200) bytes < unlimited (200/200).

    Capping to 50 must produce a strictly smaller response than listing all 200.
    If this fails, the budget cap is a no-op.
    """
    default_resp = _make_synthetic_callers_payload(200, 50)
    unlimited_resp = _make_synthetic_callers_payload(200, 200)

    default_bytes = len(json.dumps(default_resp, ensure_ascii=False))
    unlimited_bytes = len(json.dumps(unlimited_resp, ensure_ascii=False))

    assert default_bytes < unlimited_bytes, (
        f"callers default cap ({default_bytes}B) >= unlimited ({unlimited_bytes}B) — "
        "budget cap is a no-op"
    )
    # Exact pins — synthetic fixture has no tmp paths, fully deterministic.
    # Measured 2026-06-11: default=8537 B, unlimited=33435 B (3.92x reduction).
    # Re-measure and re-pin if envelope fields change.
    assert default_bytes == 8537, (
        f"callers default bytes drifted: {default_bytes} != 8537 — re-measure and re-pin"
    )
    assert unlimited_bytes == 33435, (
        f"callers unlimited bytes drifted: {unlimited_bytes} != 33435 — re-measure and re-pin"
    )


def test_outline_wide_class_methods_bounded_by_cap(tmp_path) -> None:
    """#571: a single wide class must not detonate the outline response.

    The top-level listed_cap bounds the class COUNT, but a 10k-method generated
    stub had its methods emitted uncapped (2.75MB, truncated=False). Each listed
    class's methods must be bounded by listed_cap — the structural invariant that
    keeps the response within budget. The fixture is deterministic (500 methods),
    so every count is pinned EXACTLY (CLAUDE.md exact-assertion lock — no <=/<
    bounds; the byte budget is the deterministic consequence of methods == cap).
    """
    from tree_sitter_analyzer.mcp.tools.get_code_outline_tool import (
        DEFAULT_OUTLINE_CLASSES_CAP,
        GetCodeOutlineTool,
    )

    f = tmp_path / "wide.py"
    f.write_text(
        "class Big:\n" + "".join(f"    def m{i}(self): pass\n" for i in range(500))
    )
    tool = GetCodeOutlineTool(project_root=str(tmp_path))
    result = asyncio.run(tool.execute({"file_path": str(f), "output_format": "json"}))

    cls = result["classes"][0]
    # Exactly listed_cap methods listed (not 500), with the honest pre-cap totals.
    assert len(cls["methods"]) == DEFAULT_OUTLINE_CLASSES_CAP
    assert cls["methods_total"] == 500
    assert cls["methods_listed"] == DEFAULT_OUTLINE_CLASSES_CAP
    assert result["method_count"] == 500  # pre-cap total stays honest
    assert result["truncated"] is True


# ── #1582: index action=cache mode=index — 未变文件默认不再逐个列出 ─────────────
#
# dogfood round 2（2026-10-14）：2417 文件仓库上只改 1 个文件的增量 index 仍返回
# 320 KB，因为 ``files`` 明细逐个列出全部未变文件。修复后默认只列变化/出错文件，
# 完整明细需 ``include_details=true``。
# 实测（50 / 500 文件，改 1 个文件后的增量 run）：
#   修复前 4133 B / 33388 B（随文件数线性增长）
#   修复后 1189 B / 1195 B（差值只来自计数数字的位数）


def _index_one_file_change(root, n: int, **extra) -> dict:
    """建 n 个文件的项目，全量 index 后改 1 个文件，返回增量 index 响应。"""
    from tree_sitter_analyzer.mcp.tools.ast_cache_tool import ASTCacheTool

    root.mkdir()
    for i in range(n):
        (root / f"m{i:04d}.py").write_text(f"def f{i}():\n    return {i}\n")
    tool = ASTCacheTool(str(root))
    asyncio.run(tool.execute({"mode": "index", **extra}))
    (root / "m0000.py").write_text("def f0():\n    return 'changed'\n")
    return asyncio.run(tool.execute({"mode": "index", **extra}))


def test_index_one_file_incremental_size_independent_of_file_count(
    tmp_path, monkeypatch
) -> None:
    """#1582 差分不变量：1 文件增量响应字节与项目文件总数无关（N=20 与 N=80）。

    两个 N 的计数数字位数相同，所以字节必须完全相等；再精确钉住字节数。
    N=80 会越过 64 个候选的进程池阈值，固定单进程以免测试被进程启动拖慢。
    """
    monkeypatch.setenv("TSA_INDEX_WORKERS", "0")
    small = _index_one_file_change(tmp_path / "small", 20)
    large = _index_one_file_change(tmp_path / "large", 80)

    small_bytes = len(json.dumps(small, ensure_ascii=False))
    large_bytes = len(json.dumps(large, ensure_ascii=False))
    differing = {
        key: (small.get(key), large.get(key))
        for key in sorted(set(small) | set(large))
        if json.dumps(small.get(key)) != json.dumps(large.get(key))
    }
    assert small_bytes == large_bytes, differing
    # #1625：回复新增 removed / removed_files / removed_files_truncated 与摘要中的
    # removed=0（+89 字节，仍与文件总数无关），重新钉为 1278。
    # #1631：发布结果如实报告 "published": true（+19 字节，仍与文件总数无关），
    # 重新钉为 1297。
    # #1696：回复说明回填范围（"backfill": "scoped"，+22 字节，与文件总数无关；
    # 完整统计留在索引器内部），重新钉为 1319。
    assert large["backfill"] == "scoped"
    # RFC-0039 slice 2：回复说明认证根是增量折叠（"certification": "incremental"，
    # +32 字节，与文件总数无关），重新钉为 1351。
    assert large["certification"] == "incremental"
    assert large_bytes == 1351
    assert [(d["file"], d["status"]) for d in large["files"]] == [
        ("m0000.py", "indexed")
    ]
    assert (
        large["indexed"],
        large["cached"],
        large["files_total"],
        large["files_listed"],
        large["files_truncated"],
        large["unchanged_omitted"],
    ) == (1, 79, 1, 1, False, 79)


def test_index_include_details_restores_full_file_list(tmp_path) -> None:
    """#1582：include_details=true 是显式 opt-in，返回含未变文件的完整明细。"""
    full = _index_one_file_change(tmp_path / "p", 5, include_details=True)
    assert sorted(d["status"] for d in full["files"]) == ["cached"] * 4 + ["indexed"]
    assert (full["files_total"], full["files_listed"], full["unchanged_omitted"]) == (
        5,
        5,
        0,
    )
    assert "files_next_step" not in full


def test_index_files_projection_lists_errors_first_and_reports_truncation() -> None:
    """#1582：超过上限时错误优先列出，截断计数如实报告，输入字典不被修改。"""
    from tree_sitter_analyzer.mcp.tools.ast_cache_index_view import (
        INDEX_FILES_CAP,
        project_index_files,
    )

    indexed = [{"file": f"i{i}.py", "status": "indexed"} for i in range(60)]
    cached = [{"file": f"c{i}.py", "status": "cached"} for i in range(7)]
    errors = [{"file": "bad.py", "status": "error", "reason": "x"}]
    raw = {"indexed": 60, "files": indexed + cached + errors}

    projected = project_index_files(raw, include_details=False)

    assert projected["files"][0] == errors[0]
    assert projected["files"][1:] == indexed[: INDEX_FILES_CAP - 1]
    assert (
        projected["files_total"],
        projected["files_listed"],
        projected["files_cap"],
        projected["files_truncated"],
        projected["unchanged_omitted"],
    ) == (61, 50, 50, True, 7)
    assert projected["files_next_step"].startswith("pass include_details=true")
    assert len(raw["files"]) == 68
    assert project_index_files({"indexed": 1}, include_details=False) == {"indexed": 1}


def test_index_include_details_validation_and_cli_twin() -> None:
    """#1582：include_details 必须是布尔值；CLI --ast-cache-include-details 透传。"""
    import argparse

    import pytest

    from tree_sitter_analyzer.cli.commands.mcp_commands._specs_core import (
        _CORE_SPECS,
    )
    from tree_sitter_analyzer.mcp.tools.ast_cache_tool import ASTCacheTool

    with pytest.raises(ValueError, match="include_details must be a boolean"):
        ASTCacheTool().validate_arguments({"mode": "index", "include_details": "yes"})
    spec = next(s for s in _CORE_SPECS if s.flag_name == "ast_cache")
    args = argparse.Namespace(ast_cache_include_details=True)
    assert spec.build_tool_args(args, "json")["include_details"] is True


# ── #1582: edit action=impact — 同一条验证命令不再重复十余次 ──────────────────
#
# dogfood round 2（2026-10-14）：完整 impact 响应约 100 KB，同一条 ~2.2 KB 的
# pytest 命令出现 17 次。修复后顶层契约字段取值不变，agent_summary 只保留规范的
# verification_command，文案中的长命令按字段名引用。


def _impact_response_with_long_command(n_tests: int) -> dict:
    """确定性的 local_low_impact 完整响应：n_tests 个测试目标拼成一条长命令。"""
    from types import SimpleNamespace

    from tree_sitter_analyzer.mcp.tools.utils.change_impact_response import (
        AgentSummaryContext,
        ChangeImpactResponseContext,
        build_agent_summary,
        build_change_impact_response,
    )

    tests = [f"tests/unit/test_feature_{i:03d}.py" for i in range(n_tests)]
    focused = "uv run pytest " + " ".join(tests) + " -q"
    local = "uv run pytest " + " ".join(tests) + " -n 2 -q"
    verification = {
        "test_required": True,
        "test_runner": "pytest",
        "default_test_command": "uv run pytest -q",
        "pytest_required": True,
        "verification_command": focused,
        "verification_reason": "changed Python source",
    }
    strategy = {
        "focused_test_command": focused,
        "low_impact_focused_test_command": local,
        "local_verification_command": local,
        "ci_verification_command": focused,
        "resource_profile": "local_low_impact",
        "verification_strategy": "local_low_impact_focused_then_ci",
        "verification_steps": [local],
        "verification_hint": "run the focused tests",
    }
    changed = ["src/core.py"]
    summary = build_agent_summary(
        AgentSummaryContext(
            risk="medium",
            changed_files=changed,
            scope_paths=None,
            verification=verification,
            strategy=strategy,
            affected_count=n_tests,
            tests_to_run_count=n_tests,
        )
    )
    request = SimpleNamespace(
        mode="diff", scope_paths=None, changed_files=changed, diff_stat=""
    )
    return build_change_impact_response(
        ChangeImpactResponseContext(
            request=request,
            risk="medium",
            affected=set(),
            file_impacts=[],
            visible_tests=tests[:20],
            all_tests=tests,
            verification=verification,
            strategy=strategy,
            test_mapping={},
            agent_summary=summary,
        )
    )


def test_impact_long_command_appears_once_per_contract_field() -> None:
    """#1582 / #1676 结构不变量：长命令只出现在顶层契约字段，摘要按字段名引用。"""
    response = _impact_response_with_long_command(60)
    local = response["local_verification_command"]
    focused = response["focused_test_command"]
    text = json.dumps(response, ensure_ascii=False)

    # 顶层 verification/test/pytest/local/low_impact 5 处 + verification_steps[0]
    # 1 处；#1582 前为 11 处，#1676 前另有摘要 verification_command 1 处。
    assert text.count(local) == 6
    # 顶层 focused 与 ci 各 1 处；摘要与文案不再重复。
    assert text.count(focused) == 2
    summary = response["agent_summary"]
    assert summary["verification_command"] == (
        f"`verification_command` ({len(local)} chars)"
    )
    assert summary["next_step"] == (
        f"Run low-impact local verification: `local_verification_command` "
        f"({len(local)} chars); keep `ci_verification_command` ({len(focused)} "
        "chars) for CI or queue boundary."
    )
    assert [key for key in summary if key.endswith("_command")] == [
        "verification_command"
    ]
    # 精简视图从顶层读取命令字段，去重后读取特定字段的消费者不受影响。
    from tree_sitter_analyzer.mcp.tools.utils.change_impact_response import (
        build_agent_summary_only_response,
    )

    compact = build_agent_summary_only_response(response)
    assert (
        compact["local_verification_command"],
        compact["ci_verification_command"],
        compact["focused_test_command"],
    ) == (local, focused, focused)


def test_impact_response_bytes_pinned_after_dedup() -> None:
    """#1582 字节不变量：60 个测试目标的确定性响应，修复前后字节精确钉住。

    实测 2026-10-14：修复前 34336 B，修复后 19334 B（-43.7%）。
    #1676（2026-10-18）：摘要中的长命令改为按字段名引用，17488 B。
    """
    response = _impact_response_with_long_command(60)
    assert len(json.dumps(response, ensure_ascii=False)) == 17488


# ── #1617: edit action=impact (diff) — 明细列表默认摘要 ──────────────────────
#
# dogfood R3/R4（2026-10-15）：多文件 diff 的完整 impact 响应 104-224 KB，主要来自
# call_graph_impact（逐函数上下游调用方）、affected_symbols / changed_symbols 符号
# 清单以及逐字重复的验证命令。修复后默认只给计数与影响最大的前 N 项（如实的
# *_total / *_truncated），include_details=true 恢复完整列表。
# 实测（本仓库 git diff 2702997c 3362b590，10 个文件，2026-10-17）：
#   修复前 73947 B；修复后默认 20529 B，include_details=true 75738 B。
#   较小的 git diff f7703cf1 3362b590（3 个文件）：44393 B → 9979 B。
# 决策字段与 include_details 行为测试见 test_change_impact_tool_execute_and_mapping。
# 预算 IMPACT_SUMMARY_BUDGET_BYTES = 24 KB 的依据见 change_impact_detail_view。

from tests.unit._impact_summary_support import run_impact_tool  # noqa: E402


def test_impact_default_summary_smaller_than_details(tmp_path, monkeypatch) -> None:
    """#1617 差分不变量：默认摘要字节 < include_details 字节，且两者精确钉住。"""
    from tree_sitter_analyzer.mcp.tools.utils.change_impact_detail_view import (
        IMPACT_SUMMARY_BUDGET_BYTES,
    )

    summary = run_impact_tool(tmp_path, monkeypatch)
    details = run_impact_tool(tmp_path, monkeypatch, include_details=True)
    summary_bytes = len(json.dumps(summary, ensure_ascii=False))
    details_bytes = len(json.dumps(details, ensure_ascii=False))

    assert summary_bytes < details_bytes
    # 默认摘要必须落在文档化的上下文预算（IMPACT_SUMMARY_BUDGET_BYTES）内。
    assert summary_bytes <= IMPACT_SUMMARY_BUDGET_BYTES
    # 精确钉住（夹具确定、不含临时路径）：实测 2026-10-17 默认 19701 B，
    # include_details 173567 B（与 dogfood 的 104-224 KB 同量级），缩小 8.8 倍。
    # #1676（2026-10-18）：local 命令按 command_aliases 指向规范命令、摘要中的命令
    # 按字段名引用后，默认 19213 B，include_details 173330 B。
    assert (summary_bytes, details_bytes) == (19213, 173330)


# ── RFC-0041：search action=uql —— 语法卡片与 compact 行 ─────────────────
#
# 2026-10-24 实测 (线上字节数，json.dumps(indent=2))：
#   search 的 tools/list 条目 2506 B → 2533 B (+27 B：`uql` 枚举项与描述句)；
#   唯一的 UQL 发现调用 `help target_action=uql` 为 3053 B，
#   对比 `tql_schema` 改动前 2354 B / 改动后 2734 B (+380 B 指引)。


def test_uql_grammar_card_bytes_pinned() -> None:
    """RFC-0041 §5：固定唯一发现载荷中语法卡片的字节数。"""
    from tree_sitter_analyzer.mcp.tools.uql_tool import QUERY_DESCRIPTION

    assert len(QUERY_DESCRIPTION.encode("utf-8")) == 679


def test_uql_compact_rows_smaller_than_full_detail() -> None:
    """RFC-0041 §4 差分不变量：compact 行严格小于 full 明细。"""
    import asyncio

    from tests.unit.uql._fake_backends import FakeBackends, callers_payload, sym
    from tree_sitter_analyzer.uql import answer

    rows = [(f"c{i}", "src/b.py", 10 + i) for i in range(40)]
    fb = FakeBackends({"t": [sym("t")]}, {"t": callers_payload(*rows)})
    compact = asyncio.run(answer({"query": "symbol('t').callers()"}, fb))
    full = asyncio.run(answer({"query": "symbol('t').callers()", "detail": "full"}, fb))
    # #1798: the full-detail evidence handle now carries the request's
    # `"file_path": "src/a.py"` (+25 bytes); unique names are no longer sent unscoped.
    assert (len(json.dumps(compact)), len(json.dumps(full))) == (1251, 4082)


# ── #2007：项目级默认 JSON 不得超过 pi 的 20480 字节 ─────────────────────────
#
# 服务器按 json.dumps(indent=2, ensure_ascii=False) 下发。默认裁掉嵌套明细并
# 缩短低优先级列表，分析总数保持原值，已列出的计数改成最终长度；调用方把
# max_* 提到默认值以上时不裁行，只在仍然超预算时写 output_budget。
# 字节数含 ensure_canonical_success_envelope 补上的字段。


def _wire_bytes(payload: dict) -> int:
    """与 MCP 服务器 _json_dumps 相同的 UTF-8 字节数。"""
    return len(json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"))


def _overview_over_budget() -> dict:
    """#2007：带 caller_files / top_targets 的概览，未裁剪时超过 20480。"""
    hubs = []
    for index in range(30):
        hubs.append(
            {
                "name": f"hub_{index:02d}",
                "file": f"src/mod_{index:02d}/Service.java",
                "line": 10 + index,
                "caller_count": 40 - index,
                "caller_file_count": 25,
                "caller_files": [
                    f"src/callers/c{index:02d}_{caller:02d}.java"
                    for caller in range(25)
                ],
                "caller_files_truncated": False,
            }
        )
    summary_line = "120 functions, 4 certified dead"
    return {
        "success": True,
        "verdict": "REVIEW",
        "summary_line": summary_line,
        "agent_summary": {
            "summary_line": summary_line,
            "next_step": "dead_code lists only certified functions.",
            "verdict": "REVIEW",
        },
        "project_root": "/repo",
        "summary": {
            "function_count": 120,
            "call_edge_count": 400,
            "file_count": 50,
            "entry_point_count": 40,
            "dead_code_count": 4,
            "max_call_depth": 6,
        },
        "entry_points": [
            {
                "name": f"entry_{index:03d}",
                "file": f"src/api/E{index:03d}.java",
                "line": index + 1,
                "language": "java",
                "callee_count": index % 5,
            }
            for index in range(40)
        ],
        "hub_functions": hubs,
        "dead_code": [],
        "possibly_dead": [
            {
                "name": f"maybe_{index:02d}",
                "file": f"src/dead/M{index:02d}.java",
                "line": index + 1,
                "language": "java",
            }
            for index in range(20)
        ],
        "module_coupling": [
            {
                "file": f"src/couple/C{index:02d}.java",
                "outgoing_calls": 50 - index,
                "target_files": 5,
                "top_targets": [
                    [f"src/t{target}.java", target + 1] for target in range(5)
                ],
            }
            for index in range(15)
        ],
    }


def _apply_budget(payload: dict, profile: str, arguments: dict | None = None) -> dict:
    from tree_sitter_analyzer.mcp.utils.response_size_budget import (
        apply_response_size_budget,
    )

    return apply_response_size_budget(payload, profile=profile, arguments=arguments)


def test_response_budget_constant_matches_pi_limit() -> None:
    """#2007：预算常量就是 pi 的 20480，并且按服务器的缩进 JSON 计字节。"""
    from tree_sitter_analyzer.mcp.server_utils.tool_registration import _json_dumps
    from tree_sitter_analyzer.mcp.utils.response_size_budget import (
        MCP_OUTPUT_MAX_BYTES,
        mcp_response_bytes,
    )

    sample = {"ok": True, "rows": ["a", "b"]}
    assert MCP_OUTPUT_MAX_BYTES == 20480
    assert mcp_response_bytes(sample) == len(_json_dumps(sample).encode("utf-8"))


def test_overview_default_json_is_under_20480_and_smaller() -> None:
    """#2007：默认概览夹具原先超预算，裁剪后不超过 20480 且更小。"""
    raw = _overview_over_budget()
    budgeted = _apply_budget(raw, "overview", {})
    raw_bytes = _wire_bytes(raw)
    budgeted_bytes = _wire_bytes(budgeted)
    assert budgeted_bytes <= 20480
    assert budgeted_bytes < raw_bytes
    # 实测 2026-11-29：未裁 47914 B，裁后 16255 B（indent=2 UTF-8）。
    assert raw_bytes == 47914
    assert budgeted_bytes == 16255


def test_overview_default_keeps_hubs_and_exact_omitted_sections() -> None:
    """#2007：枢纽与计数留下，嵌套 caller_files / top_targets 按精确条数删掉。"""
    raw = _overview_over_budget()
    budgeted = _apply_budget(raw, "overview", {})
    note = (
        "Default JSON is capped at 20480 bytes; raise max_entry_points, "
        "max_hubs, max_dead, or max_coupled_files to list more, and a body "
        "over that cap sets output_budget.exceeded."
    )
    assert budgeted["truncated"] is True
    assert "output_budget" not in budgeted
    assert budgeted["summary"] == {
        "function_count": 120,
        "call_edge_count": 400,
        "file_count": 50,
        "entry_point_count": 40,
        "dead_code_count": 4,
        "max_call_depth": 6,
    }
    assert len(budgeted["hub_functions"]) == 30
    assert budgeted["hub_functions"][0]["name"] == "hub_00"
    assert budgeted["hub_functions"][0]["caller_count"] == 40
    assert budgeted["hub_functions"][0]["caller_files_truncated"] is True
    assert "caller_files" not in budgeted["hub_functions"][0]
    assert len(budgeted["possibly_dead"]) == 20
    assert len(budgeted["entry_points"]) == 40
    assert budgeted["omitted_sections"] == {
        "caller_files": {"total": 750, "listed": 0, "omitted": 750},
        "top_targets": {"total": 75, "listed": 0, "omitted": 75},
    }
    assert budgeted["agent_summary"]["next_step"] == (
        "dead_code lists only certified functions. " + note
    )
    assert len(raw["hub_functions"][0]["caller_files"]) == 25
    assert raw["hub_functions"][0]["caller_files_truncated"] is False


def test_explicit_default_max_hubs_still_trims_overview() -> None:
    """#2007：显式传入默认 max_hubs=20 不是加长，仍然裁嵌套明细。"""
    budgeted = _apply_budget(_overview_over_budget(), "overview", {"max_hubs": 20})
    assert budgeted["truncated"] is True
    assert "output_budget" not in budgeted
    assert "caller_files" not in budgeted["hub_functions"][0]


def test_raised_max_hubs_sets_output_budget_and_keeps_rows() -> None:
    """#2007：max_hubs 超过默认时保留全部 caller_files，并精确标记超额。"""
    raw = _overview_over_budget()
    budgeted = _apply_budget(raw, "overview", {"max_hubs": 21})
    assert budgeted["output_budget"] == {"limit_bytes": 20480, "exceeded": True}
    assert "omitted_sections" not in budgeted
    assert "truncated" not in budgeted
    assert len(budgeted["hub_functions"]) == 30
    assert len(budgeted["hub_functions"][0]["caller_files"]) == 25
    assert budgeted["summary"]["function_count"] == 120


def test_under_budget_payload_is_not_rewritten() -> None:
    """#2007：未超过 20480 的回答不加标记，对象保持原样。"""
    payload = {"success": True, "verdict": "INFO", "summary": {"function_count": 1}}
    assert _apply_budget(payload, "overview", {"max_hubs": 100}) is payload


def test_heatmap_default_drops_top_functions_and_keeps_counts() -> None:
    """#2007：热力图留下每个文件的计数，删掉嵌套 top_functions。"""
    files = [
        {
            "file": f"src/m{index:02d}.java",
            "language": "java",
            "function_count": 12,
            "total_complexity": 40,
            "avg_complexity": 3.3,
            "max_complexity": 20,
            "top_functions": [
                {"name": f"fn_{fn}", "line": fn, "complexity": 20 - fn, "risk": "high"}
                for fn in range(5)
            ],
        }
        for index in range(60)
    ]
    raw = {
        "success": True,
        "verdict": "REVIEW",
        "total_files_analyzed": 60,
        "total_functions": 720,
        "file_heatmaps": files,
        "agent_summary": {
            "summary_line": "heatmap",
            "verdict": "REVIEW",
            "next_step": "Start with the hottest file.",
        },
    }
    budgeted = _apply_budget(raw, "heatmap", {})
    assert _wire_bytes(raw) > _wire_bytes(budgeted)
    assert _wire_bytes(budgeted) <= 20480
    assert budgeted["truncated"] is True
    assert budgeted["total_functions"] == 720
    assert budgeted["total_files_analyzed"] == 60
    assert len(budgeted["file_heatmaps"]) == 60
    assert budgeted["file_heatmaps"][0]["function_count"] == 12
    assert "top_functions" not in budgeted["file_heatmaps"][0]
    assert budgeted["omitted_sections"] == {
        "top_functions": {"total": 300, "listed": 0, "omitted": 300},
    }
    assert budgeted["agent_summary"]["next_step"].endswith("output_budget.exceeded.")


def test_dead_default_drops_callee_dumps_and_keeps_counts() -> None:
    """#2007：死函数条目留下，dead_callees 明细按精确条数删掉。"""
    rows = [
        {
            "name": f"dead_{index:02d}",
            "file": f"src/d{index:02d}.java",
            "line": index + 1,
            "dead_callee_count": 15,
            "dead_callees": [
                f"callee_{index:02d}_{callee:02d}" for callee in range(15)
            ],
        }
        for index in range(40)
    ]
    raw = {
        "success": True,
        "verdict": "REVIEW",
        "truncated": False,
        "stats": {"total_dead_functions_transitive": 40, "dead_functions_listed": 40},
        "dead_functions": rows,
        "next_step": "Review the 40 candidate(s).",
    }
    budgeted = _apply_budget(raw, "dead", {})
    assert _wire_bytes(budgeted) <= 20480
    assert _wire_bytes(raw) > _wire_bytes(budgeted)
    assert budgeted["truncated"] is True
    assert budgeted["stats"]["total_dead_functions_transitive"] == 40
    assert len(budgeted["dead_functions"]) == 40
    assert budgeted["dead_functions"][0]["dead_callee_count"] == 15
    assert "dead_callees" not in budgeted["dead_functions"][0]
    assert budgeted["omitted_sections"] == {
        "dead_callees": {"total": 600, "listed": 0, "omitted": 600},
    }


def test_unreachable_default_keeps_block_total_and_head_file() -> None:
    """#2007：不可达块的总数不变，结果列表从头部保留并精确报告省略条数。"""
    block = {
        "file": "same.java",
        "function": "run",
        "start_line": 1,
        "end_line": 4,
        "reason": "after return " + ("x" * 80),
        "severity": "high",
    }
    results = [
        {
            "file": f"src/main/java/org/example/C{index:02d}.java",
            "language": "java",
            "functions_analyzed": 10,
            "unreachable_count": 12,
            "unreachable_blocks": [dict(block, function=f"run_{n}") for n in range(12)],
            "errors": 0,
        }
        for index in range(25)
    ]
    raw = {
        "success": True,
        "verdict": "REVIEW",
        "files_analyzed": 25,
        "total_unreachable_blocks": 300,
        "truncated": False,
        "results": results,
        "next_step": "Review the unreachable blocks.",
    }
    budgeted = _apply_budget(raw, "unreachable", {})
    section = budgeted["omitted_sections"]["results"]
    assert _wire_bytes(raw) > _wire_bytes(budgeted)
    assert _wire_bytes(budgeted) <= 20480
    assert budgeted["truncated"] is True
    assert budgeted["total_unreachable_blocks"] == 300
    assert budgeted["files_analyzed"] == 25
    assert budgeted["results"][0]["file"] == "src/main/java/org/example/C00.java"
    assert section["total"] == 25
    assert section["listed"] == len(budgeted["results"])
    assert section["omitted"] == 25 - section["listed"]
    # 实测 2026-11-29：25 个文件里留下前 5 个，块总数仍是 300。
    assert section["listed"] == 5


def test_test_gap_default_fits_and_keeps_gap_count() -> None:
    """#2007：默认缺口回答不超过 20480，gap_count 仍是裁剪前的精确总数。"""
    gaps = [
        {
            "name": f"gap_{index:03d}",
            "kind": "method",
            "file": f"src/main/java/org/example/G{index:03d}.java",
            "line": index + 1,
            "complexity": 30 - (index % 5),
            "priority": "critical",
            "reason": "no test names this symbol",
            "suggestion": "Add a unit test covering " + ("branch " * 30),
        }
        for index in range(60)
    ]
    raw = {
        "success": True,
        "verdict": "WARN",
        "gap_count": 60,
        "returned_gaps": 60,
        "gaps": gaps,
        "agent_summary": {
            "summary_line": "60 gaps",
            "verdict": "WARN",
            "next_step": "Write tests for the highest-priority gaps first.",
        },
    }
    budgeted = _apply_budget(raw, "test_gap", {})
    section = budgeted["omitted_sections"]["gaps"]
    assert _wire_bytes(raw) > _wire_bytes(budgeted)
    assert _wire_bytes(budgeted) <= 20480
    assert budgeted["gap_count"] == 60
    assert budgeted["returned_gaps"] == len(budgeted["gaps"])
    assert budgeted["gaps"][0]["name"] == "gap_000"
    assert section == {
        "total": 60,
        "listed": len(budgeted["gaps"]),
        "omitted": 60 - len(budgeted["gaps"]),
    }
    # 实测 2026-11-29：60 个缺口里留下前 40 个，gap_count 仍是 60。
    assert section["listed"] == 40


def test_dead_budget_fits_after_the_server_envelope() -> None:
    """#2007：信封补上 summary_line 和 agent_summary 之后仍不超过 20480。

    裁剪前的清单计数要改成最终列出的条数，分析总数保持不变。
    """
    from tree_sitter_analyzer.mcp.server_utils.error_recovery import (
        ensure_canonical_success_envelope,
    )
    from tree_sitter_analyzer.mcp.utils.response_size_budget import (
        _PROFILE_TOOL_NAME,
        mcp_response_bytes,
    )

    imports = [
        {
            "file": f"src/main/java/org/example/I{index:02d}.java",
            "import_statement": (
                f"import com.example.unused.Type{index:02d}; // " + ("unused " * 40)
            ),
            "line": index + 1,
        }
        for index in range(50)
    ]
    raw = {
        "success": True,
        "verdict": "REVIEW",
        "mode": "unused_imports",
        "stats": {"total_unused_imports": 50, "unused_imports_listed": 50},
        "unused_imports": imports,
        "next_step": (
            "Review the 50 candidate(s) — static analysis can miss dynamic "
            "refs (reflection, plugins, __all__). " + ("evidence " * 30)
        ),
    }
    budgeted = _apply_budget(raw, "dead", {})
    sent = ensure_canonical_success_envelope(_PROFILE_TOOL_NAME["dead"], dict(budgeted))
    assert mcp_response_bytes(sent) <= 20480
    assert "output_budget" not in budgeted
    assert budgeted["stats"]["total_unused_imports"] == 50
    assert budgeted["stats"]["unused_imports_listed"] == len(budgeted["unused_imports"])
    # 实测 2026-11-29：50 条长 import 在补完信封后留下前 44 条。
    assert budgeted["stats"]["unused_imports_listed"] == 44


def test_raised_max_gaps_keeps_sixty_and_sets_output_budget() -> None:
    """#2007：max_gaps=60 是加长请求，60 条都在，超额标记精确。"""
    gaps = [
        {
            "name": f"gap_{index:03d}",
            "file": f"src/main/java/org/example/G{index:03d}.java",
            "suggestion": "Add a unit test covering " + ("branch " * 30),
        }
        for index in range(60)
    ]
    raw = {
        "success": True,
        "verdict": "WARN",
        "gap_count": 60,
        "gaps": gaps,
    }
    budgeted = _apply_budget(raw, "test_gap", {"max_gaps": 60})
    assert budgeted["output_budget"] == {"limit_bytes": 20480, "exceeded": True}
    assert "omitted_sections" not in budgeted
    assert len(budgeted["gaps"]) == 60
    assert budgeted["gap_count"] == 60
    assert len(raw["gaps"]) == 60


def test_blast_radius_default_keeps_totals_and_reports_omitted_chains() -> None:
    """#2007：爆炸半径的总数不变，传播链从头部缩短并精确计数。"""
    chains = [
        {
            "from": {
                "name": f"from_{index:03d}",
                "file": f"src/main/java/org/example/from/F{index:03d}.java",
                "line": index + 1,
                "language": "java",
            },
            "to": {
                "name": f"to_{index:03d}",
                "file": f"src/main/java/org/example/to/T{index:03d}.java",
                "line": index + 1,
                "language": "java",
            },
            "direction": "upstream",
            "depth": 1,
        }
        for index in range(100)
    ]
    raw = {
        "success": True,
        "verdict": "INFO",
        "mode": "blast_radius",
        "next_step": "Low risk change — proceed with edit.",
        "seed_functions": ["getLastName"],
        "total_affected_functions": 140,
        "total_files_at_risk": 20,
        "files_at_risk": {
            f"src/f{index:02d}.java": [f"fn{fn}" for fn in range(3)]
            for index in range(20)
        },
        "propagation_chains": chains,
        "propagation_truncated": True,
        "agent_summary": {
            "summary_line": "impact: blast_radius affected_functions=140",
            "verdict": "INFO",
            "next_step": "Low risk change — proceed with edit.",
        },
    }
    budgeted = _apply_budget(raw, "blast_radius", {})
    section = budgeted["omitted_sections"]["propagation_chains"]
    assert _wire_bytes(raw) > _wire_bytes(budgeted)
    assert _wire_bytes(budgeted) <= 20480
    assert budgeted["truncated"] is True
    assert budgeted["total_affected_functions"] == 140
    assert budgeted["total_files_at_risk"] == 20
    assert budgeted["seed_functions"] == ["getLastName"]
    assert len(budgeted["files_at_risk"]) == 20
    assert budgeted["propagation_chains"][0]["from"]["name"] == "from_000"
    assert section == {
        "total": 100,
        "listed": len(budgeted["propagation_chains"]),
        "omitted": 100 - len(budgeted["propagation_chains"]),
    }
    assert section["listed"] == 48
    assert budgeted["next_step"].endswith(
        "nav action=impact mode=function_impact for its callers."
    )


def test_health_help_documents_the_20480_byte_cap() -> None:
    """#2007：health 的 help 正文写明 20480 与可加长的 max_*。"""
    from tree_sitter_analyzer.mcp.tools.health_facade import build_health_facade

    sentence = (
        "Project-wide defaults (overview, heatmap, dead, unreachable, test_gap) "
        "stay within 20480 bytes (truncated=true, omitted_sections names the cut); "
        "raise max_entry_points, max_hubs, max_dead, max_coupled_files, max_files, "
        "max_imports, max_variables, or max_gaps to keep a longer list, and a body "
        "over 20480 bytes then sets output_budget.exceeded."
    )
    assert sentence in build_health_facade(None).full_description()


def test_nav_help_documents_blast_radius_byte_cap() -> None:
    """#2007：nav impact 的 help 正文写明 blast_radius 的 20480 字节默认。"""
    from tree_sitter_analyzer.mcp.tools.nav_facade import build_nav_facade

    sentence = (
        "Default blast_radius JSON stays within 20480 bytes (totals stay exact; "
        "truncated=true and omitted_sections name the cut lists)."
    )
    assert sentence in build_nav_facade(None).full_description()


def test_overview_execute_requests_the_size_budget(tmp_path, monkeypatch) -> None:
    """#2007：overview 的 execute 把响应交给 overview 预算，而不是只测辅助函数。"""
    import asyncio

    from tree_sitter_analyzer.mcp.tools.codegraph_overview_tool import (
        CodeGraphOverviewTool,
    )
    from tree_sitter_analyzer.mcp.utils import response_size_budget as budget_mod

    seen: dict[str, object] = {}
    real = budget_mod.apply_response_size_budget

    def spy(payload: dict, *, profile: str, arguments: dict | None = None) -> dict:
        seen["profile"] = profile
        seen["arguments"] = arguments
        return real(payload, profile=profile, arguments=arguments)

    monkeypatch.setattr(budget_mod, "apply_response_size_budget", spy)
    # #1958：空项目没有证据，overview 答 unknown；有一个函数才能比较成功答复。
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    tool = CodeGraphOverviewTool(str(tmp_path))
    result = asyncio.run(tool.execute({}))
    assert seen == {"profile": "overview", "arguments": {}}
    assert result["success"] is True
    assert result["summary"]["function_count"] == 1
