"""Tests for tree_sitter_analyzer.cli.commands.codegraph_index_commands.

Covers payload builders, helpers, and dispatcher error paths via mocking.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tree_sitter_analyzer.cli.commands.codegraph_index_commands import (
    _autoindex_payload,
    _exit_code_for,
    _full_index_payload,
    _incremental_sync_payload,
    _knowledge_graph_index_payload,
    _knowledge_graph_serve_payload,
    _metrics_payload,
    _print,
    _project_root,
    run_autoindex,
    run_codegraph_metrics,
    run_full_index,
    run_incremental_sync,
    run_knowledge_graph_index,
    run_knowledge_graph_serve,
)


def _args(**kwargs: object) -> SimpleNamespace:
    return SimpleNamespace(**kwargs)


# ---------------------------------------------------------------------------
# _project_root
# ---------------------------------------------------------------------------


class TestProjectRoot:
    def test_returns_project_root_attr(self):
        args = _args(project_root="/srv/myproject")
        assert _project_root(args) == "/srv/myproject"

    def test_falls_back_to_cwd_when_none(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        args = _args(project_root=None)
        result = _project_root(args)
        assert result  # truthy, some cwd

    def test_falls_back_to_cwd_when_missing(self, monkeypatch):
        args = _args()
        result = _project_root(args)
        assert result  # truthy


# ---------------------------------------------------------------------------
# _exit_code_for
# ---------------------------------------------------------------------------


class TestExitCodeFor:
    def test_returns_0_on_success(self):
        assert _exit_code_for({"success": True}) == 0

    def test_returns_1_on_failure(self):
        assert _exit_code_for({"success": False}) == 1

    def test_returns_1_when_key_missing(self):
        assert _exit_code_for({}) == 1


# ---------------------------------------------------------------------------
# _print
# ---------------------------------------------------------------------------


class TestPrint:
    def test_json_format_prints_json(self, capsys):
        _print({"key": "value", "success": True}, "json")
        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert parsed["key"] == "value"


# ---------------------------------------------------------------------------
# Payload builders
# ---------------------------------------------------------------------------


class TestAutoindexPayload:
    def test_default_values(self):
        args = _args()
        payload = _autoindex_payload(args, "json")
        assert payload["mode"] == "status"
        assert payload["max_files"] == 20_000
        assert payload["output_format"] == "json"

    def test_custom_mode(self):
        args = _args(autoindex_mode="check")
        payload = _autoindex_payload(args, "toon")
        assert payload["mode"] == "check"
        assert payload["output_format"] == "toon"

    def test_empty_mode_falls_back_to_status(self):
        args = _args(autoindex_mode="")
        payload = _autoindex_payload(args, "json")
        assert payload["mode"] == "status"

    def test_zero_max_files_is_rejected(self):
        with pytest.raises(ValueError, match="max_files must be a positive integer"):
            _autoindex_payload(_args(autoindex_max_files=0), "json")


class TestFullIndexPayload:
    def test_default_values(self):
        args = _args()
        payload = _full_index_payload(args, "json")
        assert payload["mode"] == "incremental"
        assert payload["max_files"] == 20_000
        assert payload["include_activation"] is False
        assert payload["output_format"] == "json"

    def test_include_activation_true(self):
        args = _args(full_index_include_activation=True)
        payload = _full_index_payload(args, "json")
        assert payload["include_activation"] is True

    def test_zero_max_files_is_rejected(self):
        with pytest.raises(ValueError, match="max_files must be a positive integer"):
            _full_index_payload(_args(full_index_max_files=0), "json")


class TestIncrementalSyncPayload:
    def test_default_values(self):
        args = _args()
        payload = _incremental_sync_payload(args, "json")
        assert payload["mode"] == "sync"
        assert payload["max_files"] == 20_000

    def test_custom_mode(self):
        args = _args(incremental_sync_mode="check")
        payload = _incremental_sync_payload(args, "toon")
        assert payload["mode"] == "check"

    def test_zero_max_files_is_rejected(self):
        with pytest.raises(ValueError, match="max_files must be a positive integer"):
            _incremental_sync_payload(_args(incremental_sync_max_files=0), "json")


class TestKnowledgeGraphIndexPayload:
    def test_default_values(self):
        args = _args()
        payload = _knowledge_graph_index_payload(args, "json")
        assert payload["mode"] == "update"
        assert payload["backend"] == "auto"
        assert payload["max_files"] == 1_000_000
        assert payload["max_nodes"] == 0
        assert payload["max_edges"] == 0
        assert payload["include_docs"] is True
        assert payload["output_format"] == "json"

    def test_custom_values(self):
        args = _args(
            knowledge_graph_index_mode="build",
            knowledge_graph_backend="ladybug",
            knowledge_graph_max_files=123,
            knowledge_graph_max_nodes=456,
            knowledge_graph_max_edges=789,
            knowledge_graph_no_docs=True,
        )
        payload = _knowledge_graph_index_payload(args, "toon")
        assert payload["mode"] == "build"
        assert payload["backend"] == "ladybug"
        assert payload["max_files"] == 123
        assert payload["max_nodes"] == 456
        assert payload["max_edges"] == 789
        assert payload["include_docs"] is False
        assert payload["output_format"] == "toon"

    def test_zero_max_files_is_rejected(self):
        with pytest.raises(ValueError, match="max_files must be a positive integer"):
            _knowledge_graph_index_payload(
                _args(knowledge_graph_max_files=0),
                "json",
            )


class TestMetricsPayload:
    def test_no_sections(self):
        args = _args()
        payload = _metrics_payload(args, "json")
        assert "sections" not in payload
        assert payload["output_format"] == "json"

    def test_with_sections(self):
        args = _args(codegraph_metrics_sections=["summary", "files"])
        payload = _metrics_payload(args, "json")
        assert payload["sections"] == ["summary", "files"]


# ---------------------------------------------------------------------------
# Dispatcher run_autoindex — error paths
# ---------------------------------------------------------------------------


_AUTOINDEX_CLS = "tree_sitter_analyzer.mcp.tools.auto_index_tool.CodeGraphAutoIndexTool"
_FULLINDEX_CLS = "tree_sitter_analyzer.mcp.tools.full_index_tool.CodeGraphFullIndexTool"
_INCSYNC_CLS = (
    "tree_sitter_analyzer.mcp.tools.incremental_sync_tool.CodeGraphIncrementalSyncTool"
)
_METRICS_CLS = (
    "tree_sitter_analyzer.mcp.tools.codegraph_metrics_tool.CodeGraphMetricsTool"
)
_KNOWLEDGE_INDEX_CLS = (
    "tree_sitter_analyzer.mcp.tools.knowledge_graph_tool.CodeGraphKnowledgeIndexTool"
)
_KNOWLEDGE_SERVE = "tree_sitter_analyzer.knowledge_graph.server.serve_knowledge_graph"
_OUTPUT_FMT = (
    "tree_sitter_analyzer.cli.commands.codegraph_index_commands._output_format"
)


class TestRunAutoindex:
    def test_import_error_returns_1(self, tmp_path):
        """Module absent from sys.modules → import failure → return 1."""
        args = _args(project_root=str(tmp_path))
        errors: list[str] = []
        with patch.dict(
            "sys.modules",
            {"tree_sitter_analyzer.mcp.tools.auto_index_tool": None},
        ):
            code = run_autoindex(args, errors.append)
        assert code == 1
        assert any("import" in e.lower() or "failed" in e.lower() for e in errors)

    def test_execute_failure_returns_1(self, tmp_path):
        args = _args(
            project_root=str(tmp_path), autoindex_mode="status", autoindex_max_files=10
        )
        errors: list[str] = []

        mock_tool = MagicMock()
        mock_tool.execute = AsyncMock(side_effect=RuntimeError("tool boom"))

        with patch(_AUTOINDEX_CLS, return_value=mock_tool):
            code = run_autoindex(args, errors.append)
        assert code == 1
        assert any("failed" in e for e in errors)

    def test_success_returns_0(self, tmp_path, capsys):
        args = _args(
            project_root=str(tmp_path), autoindex_mode="status", autoindex_max_files=10
        )
        mock_tool = MagicMock()
        mock_tool.execute = AsyncMock(
            return_value={"success": True, "toon_content": "ok"}
        )

        with patch(_AUTOINDEX_CLS, return_value=mock_tool):
            with patch(_OUTPUT_FMT, return_value="toon"):
                code = run_autoindex(args, lambda e: None)
        assert code == 0


# ---------------------------------------------------------------------------
# run_full_index
# ---------------------------------------------------------------------------


class TestRunFullIndex:
    def test_execute_failure_returns_1(self, tmp_path):
        args = _args(project_root=str(tmp_path))
        mock_tool = MagicMock()
        mock_tool.execute = AsyncMock(side_effect=RuntimeError("full fail"))

        errors: list[str] = []
        with patch(_FULLINDEX_CLS, return_value=mock_tool):
            code = run_full_index(args, errors.append)
        assert code == 1

    def test_success_returns_0(self, tmp_path, capsys):
        args = _args(project_root=str(tmp_path))
        mock_tool = MagicMock()
        mock_tool.execute = AsyncMock(
            return_value={"success": True, "toon_content": "ok"}
        )

        with patch(_FULLINDEX_CLS, return_value=mock_tool):
            with patch(_OUTPUT_FMT, return_value="toon"):
                code = run_full_index(args, lambda e: None)
        assert code == 0


# ---------------------------------------------------------------------------
# run_incremental_sync
# ---------------------------------------------------------------------------


class TestRunIncrementalSync:
    def test_execute_failure_returns_1(self, tmp_path):
        args = _args(project_root=str(tmp_path))
        mock_tool = MagicMock()
        mock_tool.execute = AsyncMock(side_effect=RuntimeError("sync fail"))

        errors: list[str] = []
        with patch(_INCSYNC_CLS, return_value=mock_tool):
            code = run_incremental_sync(args, errors.append)
        assert code == 1

    def test_success_returns_0(self, tmp_path):
        args = _args(project_root=str(tmp_path))
        mock_tool = MagicMock()
        mock_tool.execute = AsyncMock(
            return_value={"success": True, "toon_content": "ok"}
        )

        with patch(_INCSYNC_CLS, return_value=mock_tool):
            with patch(_OUTPUT_FMT, return_value="toon"):
                code = run_incremental_sync(args, lambda e: None)
        assert code == 0


# ---------------------------------------------------------------------------
# run_knowledge_graph_index
# ---------------------------------------------------------------------------


class TestRunKnowledgeGraphIndex:
    def test_execute_failure_returns_1(self, tmp_path):
        args = _args(project_root=str(tmp_path))
        mock_tool = MagicMock()
        mock_tool.execute = AsyncMock(side_effect=RuntimeError("kg fail"))

        errors: list[str] = []
        with patch(_KNOWLEDGE_INDEX_CLS, return_value=mock_tool):
            code = run_knowledge_graph_index(args, errors.append)
        assert code == 1
        assert errors == ["--knowledge-graph-index failed: kg fail"]

    def test_success_returns_0(self, tmp_path, capsys):
        args = _args(project_root=str(tmp_path), knowledge_graph_backend="sqlite")
        mock_tool = MagicMock()
        mock_tool.execute = AsyncMock(
            return_value={"success": True, "toon_content": "kg ok"}
        )

        with patch(_KNOWLEDGE_INDEX_CLS, return_value=mock_tool):
            with patch(_OUTPUT_FMT, return_value="toon"):
                code = run_knowledge_graph_index(args, lambda e: None)
        out = capsys.readouterr().out
        assert code == 0
        assert "kg ok" in out


# ---------------------------------------------------------------------------
# run_knowledge_graph_serve
# ---------------------------------------------------------------------------


class TestRunKnowledgeGraphServe:
    def test_payload_defaults(self, tmp_path):
        args = _args(project_root=str(tmp_path))
        payload = _knowledge_graph_serve_payload(args)
        assert payload == {
            "project_root": str(tmp_path),
            "host": "127.0.0.1",
            "port": 8765,
            "open_browser": True,
        }

    def test_payload_custom_values(self, tmp_path):
        args = _args(
            project_root=str(tmp_path),
            knowledge_graph_host="0.0.0.0",
            knowledge_graph_port=9001,
            knowledge_graph_no_browser=True,
        )
        payload = _knowledge_graph_serve_payload(args)
        assert payload == {
            "project_root": str(tmp_path),
            "host": "0.0.0.0",
            "port": 9001,
            "open_browser": False,
        }

    def test_success_returns_0(self, tmp_path):
        args = _args(project_root=str(tmp_path))
        with patch(_KNOWLEDGE_SERVE) as serve:
            code = run_knowledge_graph_serve(args, lambda e: None)
        assert code == 0
        serve.assert_called_once_with(
            project_root=str(tmp_path),
            host="127.0.0.1",
            port=8765,
            open_browser=True,
        )

    def test_execute_failure_returns_1(self, tmp_path):
        args = _args(project_root=str(tmp_path))
        errors: list[str] = []
        with patch(_KNOWLEDGE_SERVE, side_effect=RuntimeError("serve fail")):
            code = run_knowledge_graph_serve(args, errors.append)
        assert code == 1
        assert errors == ["--knowledge-graph-serve failed: serve fail"]


# ---------------------------------------------------------------------------
# run_codegraph_metrics
# ---------------------------------------------------------------------------


class TestRunCodegraphMetrics:
    def test_execute_failure_returns_1(self, tmp_path):
        args = _args(project_root=str(tmp_path))
        mock_tool = MagicMock()
        mock_tool.execute = AsyncMock(side_effect=RuntimeError("metrics fail"))

        errors: list[str] = []
        with patch(_METRICS_CLS, return_value=mock_tool):
            code = run_codegraph_metrics(args, errors.append)
        assert code == 1

    def test_success_with_sections(self, tmp_path, capsys):
        args = _args(project_root=str(tmp_path), codegraph_metrics_sections=["summary"])
        mock_tool = MagicMock()
        mock_tool.execute = AsyncMock(
            return_value={"success": True, "toon_content": "metrics ok"}
        )

        with patch(_METRICS_CLS, return_value=mock_tool):
            with patch(_OUTPUT_FMT, return_value="toon"):
                code = run_codegraph_metrics(args, lambda e: None)
        out = capsys.readouterr().out
        assert code == 0
        assert "metrics ok" in out


def _progress_prefixes(marks: list[int], total: int) -> tuple[int, list[str]]:
    import io
    import time

    from tree_sitter_analyzer.cache.helpers import IndexProgress

    stream = io.StringIO()
    progress = IndexProgress("extract", total, stream=stream, started=time.monotonic())
    for done in marks:
        progress.update(done)
    lines = stream.getvalue().splitlines()
    return progress.writes, [line.split(", elapsed ", 1)[0] for line in lines]


def test_full_index_progress_on_stderr_json_on_stdout(tmp_path, capsys):
    # Issue #1993: 多文件索引把进度写到 stderr，最终 JSON 仍从 stdout 解析。
    (tmp_path / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    args = _args(
        project_root=str(tmp_path),
        full_index_mode="incremental",
        full_index_max_files=20,
    )
    code = run_full_index(args, lambda _message: None)
    out, err = capsys.readouterr()
    progress = [line for line in err.splitlines() if line.startswith("full-index:")]
    assert code == 0
    assert json.loads(out)["success"] is True
    assert "full-index:" not in out
    assert [line.split(", elapsed ", 1)[0] for line in progress] == [
        # 每个阶段先报告规模（#1993），再在最后一个文件报告一次。分批提交后
        # 写入进度在提取之前就建立（#2071），所以它的开头行排在最前。
        "full-index: write 0/2 files",
        "full-index: extract 0/2 files",
        "full-index: extract 2/2 files",
        "full-index: write 2/2 files",
    ]


def test_index_progress_emits_one_line_per_stride():
    # Issue #1993: 每 100 个文件恰好一行；250 个文件是 3 次，不是 250 次。
    from tree_sitter_analyzer.cache.helpers import INDEX_PROGRESS_STRIDE

    assert INDEX_PROGRESS_STRIDE == 100
    writes, prefixes = _progress_prefixes(list(range(1, 251)), 250)
    assert writes == 3
    assert prefixes == [
        "full-index: extract 0/250 files",
        "full-index: extract 100/250 files",
        "full-index: extract 200/250 files",
        "full-index: extract 250/250 files",
    ]


def test_index_progress_chunk_jumps_stay_on_the_stride():
    # Issue #1993: 并行分块跨过步长时仍按步长各报一行，不按块刷屏。
    writes, prefixes = _progress_prefixes(list(range(8, 249, 8)) + [250], 250)
    assert writes == 3
    assert prefixes == [
        "full-index: extract 0/250 files",
        "full-index: extract 104/250 files",
        "full-index: extract 200/250 files",
        "full-index: extract 250/250 files",
    ]


def test_index_progress_announces_the_total_before_the_first_mark():
    # Issue #1993：开跑就报告文件总数，不用等到第 100 个文件。
    import io

    from tree_sitter_analyzer.cache.helpers import IndexProgress

    stream = io.StringIO()
    progress = IndexProgress("extract", 29_907, stream=stream, started=0.0)

    assert stream.getvalue().splitlines() == ["full-index: extract 0/29907 files"]
    assert progress.writes == 0


def test_index_progress_estimates_the_rest_of_the_phase_from_the_second_mark(
    monkeypatch,
):
    # Issue #1993：第二个刻度起、已用时不少于 1 秒，才按当前速率给出本阶段剩余时间。
    import io
    import types

    from tree_sitter_analyzer.cache import helpers
    from tree_sitter_analyzer.cache.helpers import IndexProgress

    clock = iter([0.4, 1.2, 2.4, 3.6])
    # 只替换 helpers 模块看到的时间，不动进程里其他调用方。
    monkeypatch.setattr(
        helpers, "time", types.SimpleNamespace(monotonic=lambda: next(clock))
    )
    stream = io.StringIO()
    progress = IndexProgress("write", 1_000, stream=stream, started=0.0)

    progress.update(100)
    progress.update(200)
    progress.update(300)
    progress.update(1_000)

    assert stream.getvalue().splitlines() == [
        "full-index: write 0/1000 files",
        "full-index: write 100/1000 files, elapsed 0.4s",
        # 1.2 秒写 200 个：剩 800 个约 4.8 秒。
        "full-index: write 200/1000 files, elapsed 1.2s, about 5s left in this phase at this rate",
        "full-index: write 300/1000 files, elapsed 2.4s, about 6s left in this phase at this rate",
        # 最后一个刻度没有剩余，不给出估算。
        "full-index: write 1000/1000 files, elapsed 3.6s",
    ]
    assert progress.writes == 4


def test_full_index_write_progress_spans_every_commit_batch(
    tmp_path, capsys, monkeypatch
):
    # Issue #1993 / #2071：分批提交后 write 进度仍是整轮一条线，不能每批各报一次 0/N。
    from tree_sitter_analyzer.cache import helpers

    for index in range(7):
        (tmp_path / f"m{index}.py").write_text(
            f"def f{index}():\n    return {index}\n", encoding="utf-8"
        )
    monkeypatch.setattr(helpers, "_COMMIT_BATCH_SIZE", 2)
    args = _args(project_root=str(tmp_path), full_index_max_files=20)
    monkeypatch.setenv("TSA_INDEX_WORKERS", "0")

    code = run_full_index(args, lambda _message: None)

    out, err = capsys.readouterr()
    write = [
        line.split(", elapsed ", 1)[0]
        for line in err.splitlines()
        if line.startswith("full-index: write")
    ]
    assert code == 0
    assert json.loads(out)["success"] is True
    assert write == ["full-index: write 0/7 files", "full-index: write 7/7 files"]


def test_index_progress_finish_skips_a_mark_already_reported():
    # 最后一次刻度已经写过同一完成数时，收尾不再重复一行。
    import io

    from tree_sitter_analyzer.cache.helpers import IndexProgress

    stream = io.StringIO()
    progress = IndexProgress("write", 10, stream=stream, started=0.0, stride=10)

    assert progress.update(10) is True
    assert progress.finish(10) is False


def test_index_progress_finish_reports_a_count_between_strides():
    # 收尾时完成数还没到下一个刻度，也要写出这一次。
    import io

    from tree_sitter_analyzer.cache.helpers import IndexProgress

    stream = io.StringIO()
    progress = IndexProgress("write", 10, stream=stream, started=0.0, stride=10)

    assert progress.finish(4) is True
    assert "full-index: write 4/10 files" in stream.getvalue()
