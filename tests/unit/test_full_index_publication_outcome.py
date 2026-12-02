"""``index action=full`` 的答复如实反映是否发布（#1674）。

已发布且可用的索引（只缺可选语法的文件）返回 ``success: true`` / ``WARN``；
未发布的运行返回带 ``error``、``error_code`` 与 ``next_step`` 的类型化失败，
而不是没有 ``error`` 字段、被信封补成 ``error_type: internal`` 的 ``success: false``。
"""

from pathlib import Path

import pytest

from tree_sitter_analyzer.mcp.server_utils.error_recovery import (
    ensure_canonical_error_envelope,
)


@pytest.fixture
def project_root(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "main.py").write_text(
        "def hello(): return 1\ndef goodbye(): return hello()\n", encoding="utf-8"
    )
    return str(tmp_path)


def _without_swift_grammar(monkeypatch):
    """让 Swift 语法表现为未安装（与 test_generation_indexing 相同的做法）。"""
    import tree_sitter_analyzer.core.parser as parser_module
    from tree_sitter_analyzer.language_loader import LanguageLoader

    installed = parser_module.is_grammar_installed
    monkeypatch.setattr(
        parser_module,
        "is_grammar_installed",
        lambda language: language != "swift" and installed(language),
    )
    available = LanguageLoader.is_language_available
    load = LanguageLoader.load_language
    monkeypatch.setattr(
        LanguageLoader,
        "is_language_available",
        lambda self, language: language != "swift" and available(self, language),
    )
    monkeypatch.setattr(
        LanguageLoader,
        "load_language",
        lambda self, language: None if language == "swift" else load(self, language),
    )


async def _full_index(project_root):
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    return await CodeGraphFullIndexTool(project_root).execute({"mode": "full"})


@pytest.mark.asyncio
async def test_published_index_missing_only_optional_grammars_is_a_success(
    project_root, monkeypatch
):
    (Path(project_root) / "src" / "greet.swift").write_text(
        'func greet() -> String { return "hi" }\n', encoding="utf-8"
    )
    _without_swift_grammar(monkeypatch)
    result = await _full_index(project_root)

    assert result["published"] is True
    assert result["success"] is True
    assert result["verdict"] == "WARN"
    assert result["agent_summary"]["verdict"] == "WARN"
    assert result["completeness"] == "incomplete"
    assert result["scope_complete"] is False
    assert "error" not in result
    assert "error_type" not in result
    assert result["skipped_files"] == [
        {
            "file": "src/greet.swift",
            "reason": (
                "Swift grammar not installed — ships with the core install; "
                "pip install -U tree-sitter-analyzer or "
                "uv tool upgrade tree-sitter-analyzer"
            ),
        }
    ]
    assert result["skipped_files_total"] == 1


@pytest.mark.asyncio
async def test_unpublished_run_returns_a_typed_error(project_root, monkeypatch):
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    def failing_phase(self, *args, **kwargs):
        return {"status": "error", "error": "RuntimeError: boom", "processed": 0}

    monkeypatch.setattr(CodeGraphFullIndexTool, "_phase_ast_cache", failing_phase)
    result = await _full_index(project_root)

    assert result["published"] is False
    assert result["success"] is False
    assert result["verdict"] == "ERROR"
    assert result["agent_summary"]["verdict"] == "ERROR"
    assert result["error_code"] == "INDEX_RUN_FAILED"
    assert result["error_type"] == "index_not_published"
    # 后续阶段可能继发报错；首个原因必须是真正失败的阶段。
    assert result["error"].startswith(
        "index not published: INDEX_RUN_FAILED (phase ast_cache: RuntimeError: boom"
    )
    assert result["next_step"].startswith("Nothing was published")
    assert result["agent_summary"]["next_step"] == result["next_step"]


@pytest.mark.asyncio
async def test_aborted_snapshot_handoff_reuses_the_admission_code(
    project_root, monkeypatch
):
    from tree_sitter_analyzer.cache.admission import ADMISSION_CODES
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    def aborted_handoff(self, *args, **kwargs):
        # 快照交接校验失败时 ast_cache 阶段的形状（与平台无关地复现该分支）。
        return {
            "status": "ok",
            "processed": 0,
            "abort_remaining_phases": True,
            "snapshot_handoff_error": "INDEX_CACHE_HIERARCHY_CHANGED",
        }

    monkeypatch.setattr(CodeGraphFullIndexTool, "_phase_ast_cache", aborted_handoff)
    result = await _full_index(project_root)

    assert (result["success"], result["published"], result["verdict"]) == (
        False,
        False,
        "ERROR",
    )
    assert result["error_code"] == "INDEX_CANDIDATE_SUPERSEDED"
    assert result["cause_code"] == "INDEX_CACHE_HIERARCHY_CHANGED"
    assert result["retryable"] is True
    assert (
        result["next_step"] == ADMISSION_CODES["INDEX_CANDIDATE_SUPERSEDED"].next_step
    )
    assert "INDEX_CACHE_HIERARCHY_CHANGED" in result["error"]


def test_error_envelope_keeps_the_tools_own_next_step():
    response = {
        "success": False,
        "verdict": "ERROR",
        "error": "Candidate discovery failed: INDEX_GENERATION_SOURCE_HASH_BUDGET_EXCEEDED",
        "error_code": "INDEX_GENERATION_SOURCE_HASH_BUDGET_EXCEEDED",
        "error_type": "index_not_published",
        "next_step": "Nothing was published: retry the same index call.",
    }
    shaped = ensure_canonical_error_envelope(
        "index", response, arguments={"mode": "full"}
    )

    assert shaped["agent_summary"]["next_step"] == (
        "Nothing was published: retry the same index call."
    )
    assert (
        shaped["recovery_hint"] == "Nothing was published: retry the same index call."
    )
    assert shaped["error_type"] == "index_not_published"
    assert "internal" not in shaped["summary_line"]


def test_truncated_run_that_reaches_the_publisher_names_the_cap():
    # #1990：截断运行若仍进入发布器，error 必须点名上限，而不是 errors 为 0 的阶段错误。
    from tree_sitter_analyzer.mcp.tools.full_index_outcome import unpublished_result

    message = "discovered 2 files, which exceeds --full-index-max-files 1"
    result = unpublished_result(
        {
            "phases": {
                "incremental_sync": {
                    "status": "error",
                    "errors": 0,
                    "error_details": [],
                    "error_details_total": 0,
                }
            },
            "candidate_snapshot": {
                "truncated_by_max_files": True,
                "discovered": 2,
                "max_files": 1,
                "selected": 1,
            },
        }
    )

    assert result["error"] == f"index not published: INDEX_RUN_FAILED ({message})"
    assert result["next_step"] == (
        "Nothing was published and the active index (if any) is unchanged. "
        f"{message}. Re-run with a larger --full-index-max-files."
    )


@pytest.mark.asyncio
async def test_full_index_fails_before_indexing_when_candidates_exceed_the_cap(
    tmp_path, monkeypatch
):
    # #1990：候选数超过上限时，在建库和索引之前失败，并点名发现数、上限和开关。
    from tree_sitter_analyzer.cli.commands.codegraph_index_commands import (
        _exit_code_for,
    )
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    (tmp_path / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")

    async def _indexing_started(*_args, **_kwargs):
        raise AssertionError("indexing started")

    monkeypatch.setattr(CodeGraphFullIndexTool, "_execute_in_place", _indexing_started)
    result = await CodeGraphFullIndexTool(str(tmp_path)).execute({"max_files": 1})
    message = "discovered 2 files, which exceeds --full-index-max-files 1"

    assert result["success"] is False
    assert result["published"] is False
    assert result["error_code"] == "INDEX_MAX_FILES_EXCEEDED"
    assert result["error"] == message
    assert result["next_step"] == (
        "Nothing was indexed and the active index was not changed. "
        "Re-run index action=full with --full-index-max-files "
        "set to at least 2. Discovered 2 files; the cap is 1."
    )
    assert result["phases"] == {}
    assert _exit_code_for(result) == 1


@pytest.mark.asyncio
async def test_over_cap_rerun_refuses_before_allocating_a_private_generation(
    tmp_path, monkeypatch
):
    # #1990 / 本 PR 的 Codex 评审（Finding 2）：已有发布版本时，超上限的重跑必须在
    # ``store.begin()``（复制整份已发布库）之前拒绝，而不是建库之后才拒绝。
    from tree_sitter_analyzer.cache.generation_store import GenerationStore
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    (tmp_path / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    tool = CodeGraphFullIndexTool(str(tmp_path))
    first = await tool.execute({"max_files": 2})
    assert first["published"] is True

    begins: list[str] = []

    def begin(self, candidate):
        begins.append(str(self.root))
        return original(self, candidate)

    original = GenerationStore.begin
    monkeypatch.setattr(GenerationStore, "begin", begin)
    (tmp_path / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    second = await tool.execute({"max_files": 1})

    assert second["error_code"] == "INDEX_MAX_FILES_EXCEEDED"
    assert begins == []


@pytest.mark.asyncio
async def test_recursion_error_publishes_the_other_files(tmp_path, monkeypatch):
    # #1991：一个文件的 RecursionError 不撤销其余健康文件的发布。
    from tree_sitter_analyzer.ast_cache import ASTCache
    from tree_sitter_analyzer.core.parser import Parser
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    monkeypatch.setenv("TSA_INDEX_WORKERS", "1")
    (tmp_path / "good.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (tmp_path / "deep.py").write_text("x = 1\n", encoding="utf-8")
    original = Parser.parse_code

    def parse_code(self, source_code, language, filename=None, *args, **kwargs):
        if filename is not None and str(filename).endswith("deep.py"):
            raise RecursionError("maximum recursion depth exceeded")
        return original(self, source_code, language, filename, *args, **kwargs)

    monkeypatch.setattr(Parser, "parse_code", parse_code)
    result = await CodeGraphFullIndexTool(str(tmp_path)).execute({"max_files": 10})
    cache = ASTCache(str(tmp_path))
    try:
        paths = {
            str(row["file_path"])
            for row in cache.get_conn().execute("SELECT file_path FROM ast_index")
        }
    finally:
        cache.close()
    details = result["phases"]["incremental_sync"]["error_details"]

    assert result["published"] is True
    assert result["completeness"] == "incomplete"
    assert paths == {"good.py"}
    assert details[0]["file"] == "deep.py"
    assert details[0]["failure_kind"] == "stable"
    assert len(details) == 1


@pytest.mark.asyncio
async def test_only_file_recursion_error_publishes_a_named_stable_failure(
    tmp_path, monkeypatch
):
    # #1991：唯一文件递归失败时仍保留具名稳定失败，不无记录地删掉这一代。
    from tree_sitter_analyzer.core.parser import Parser
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    monkeypatch.setenv("TSA_INDEX_WORKERS", "1")
    (tmp_path / "deep.py").write_text("x = 1\n", encoding="utf-8")

    def parse_code(self, source_code, language, filename=None, *args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(Parser, "parse_code", parse_code)
    result = await CodeGraphFullIndexTool(str(tmp_path)).execute({"max_files": 10})
    detail = result["phases"]["incremental_sync"]["error_details"][0]

    assert result["published"] is True
    assert result["stable_failures_only"] is True
    assert result["completeness"] == "incomplete"
    assert result["total_files"] == 0
    assert "error_code" not in result
    assert detail["file"] == "deep.py"
    assert detail["failure_kind"] == "stable"


@pytest.mark.asyncio
async def test_certification_failure_names_the_failed_check(tmp_path, monkeypatch):
    # #1992：认证失败必须点名失败的检查和字段，不能只有匿名计数。
    import sqlite3

    import tree_sitter_analyzer.index_snapshot_schema as schema
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    (tmp_path / "keep.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    message = (
        "SOURCE_CHANGED:state=candidate:reason=CANDIDATE_ROWS_DIFFER:"
        "rows_current=2:rows_recorded=1"
    )
    monkeypatch.setattr(
        schema,
        "stamp_full_index_manifest",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError(message)
        ),
    )
    result = await CodeGraphFullIndexTool(str(tmp_path)).execute({"max_files": 10})

    assert result["published"] is False
    assert result["error_code"] == "INDEX_RUN_FAILED"
    assert result["certification_error_details"] == [
        {
            "check": "SOURCE_CHANGED",
            "error_type": "OperationalError",
            "message": message,
            "fields": {
                "state": "candidate",
                "reason": "CANDIDATE_ROWS_DIFFER",
                "rows_current": "2",
                "rows_recorded": "1",
            },
        }
    ]
    assert result["error"] == (
        "index not published: INDEX_RUN_FAILED "
        f"(INDEX_MANIFEST_CERTIFICATION_FAILED (OperationalError: {message}))"
    )
    assert result["next_step"] == (
        "Nothing was published and the active index (if any) is unchanged. "
        "This index run is not certified: the snapshot manifest could not "
        "be stamped, so the call-graph marker was revoked. Do NOT trust "
        "--callers, --callees, --change-impact or any graph query from this "
        "run. Re-index (--full-index) and confirm verdict is INFO before "
        "relying on graph answers. "
        f"Failed certification check: OperationalError: {message}."
    )


@pytest.mark.asyncio
async def test_excluded_file_alone_still_certifies(tmp_path):
    # #1992：只排除一个文件时认证仍应成功；排除本身不是失败原因。
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    (tmp_path / "keep.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (tmp_path / "drop.py").write_text("def drop():\n    return 2\n", encoding="utf-8")
    result = await CodeGraphFullIndexTool(str(tmp_path)).execute(
        {"max_files": 10, "exclude_patterns": ["drop.py"]}
    )

    assert result["published"] is True
    assert result["scope_complete"] is True
    assert result["certification_errors"] == 0
    assert result["manifest_certification_failed"] is False
    assert result["candidate_snapshot"]["excluded"] == 1
    assert result["candidate_snapshot"]["truncated_by_max_files"] is False
