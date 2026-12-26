"""#1376：test_ast_cache_index_project 行为组；测试主体保留，中文文档和 UTF-8 修正单独校验。"""

from unittest.mock import patch

import pytest

import tests.unit._ast_cache_helpers as _fixtures
from tests.unit._ast_cache_helpers import (
    _BACKFILL_ROUTES,
    _run_backfill_with_route_result,
)
from tree_sitter_analyzer.ast_cache import (
    ASTCache,
)

tmp_project = _fixtures.tmp_project
cache = _fixtures.cache
engine = _fixtures.engine
method_project = _fixtures.method_project


class TestIndexProject:
    def test_index_project(self, cache):
        result = cache.index_project()
        # #1625：增量运行改由捕获的候选快照驱动，total_files 计入快照中的全部
        # 候选条目（main.py、util.js 与不受支持的 readme.md），重新钉为 3。
        assert result["total_files"] == 3
        assert result["indexed"] == 2

    def test_index_project_language_filter_indexes_only_matching(self, cache):
        """#1018：language_filter 只遍历指定语言的文件。夹具项目包含 main.py 和 util.js；readme.md 的扩展名不受支持，不计入数量。language_filter=python 时只索引一个 .py 文件，.js 在解析前被跳过，且被排除语言不会产生解析错误。"""
        result = cache.index_project(language_filter="python")
        assert result["indexed"] == 1
        assert result["skipped"] == 1
        assert result["errors"] == 0

    def test_index_project_cached(self, cache):
        cache.index_project()
        result = cache.index_project()
        assert result["cached"] == 2

    def test_index_project_reindexes_stale_extractor_version(self, engine):
        engine.index_project(workers=0)
        conn = engine._get_conn()
        conn.execute("UPDATE ast_index SET extractor_version = 0")
        conn.commit()

        result = engine.index_project(workers=0)

        assert result["indexed"] == 2
        assert result["cached"] == 0

    def test_index_project_force(self, cache):
        cache.index_project()
        result = cache.index_project(force=True)
        assert result["indexed"] == 2

    def test_force_rebuild_skips_per_file_resolution_invalidation(self, cache):
        """全量重建已先清空全部边，不能再为每个文件扫描逐步增长的边表。"""
        with patch(
            "tree_sitter_analyzer.cache.write._reset_incoming_edge_resolutions"
        ) as reset:
            result = cache.index_project(force=True, workers=0)

        assert result["indexed"] == 2
        reset.assert_not_called()

    def test_force_rebuild_does_not_delete_each_file_after_clear(self, engine):
        """#1993：强制清表后，每个文件不再分别删除旧路径和路径号的边。"""
        engine.index_project(workers=0)
        conn = engine.get_conn()
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            result = engine.index_project(force=True, workers=0)
        finally:
            conn.set_trace_callback(None)
        assert result["indexed"] == 2
        assert [
            sql for sql in statements if sql.startswith("DELETE FROM edges WHERE ")
        ] == []

    def test_force_rebuild_defers_indexes_until_after_last_batch(self, cache):
        """#1993：装入期间保留唯一约束和认证所需的部分索引，发布前恢复查询索引。"""
        from tree_sitter_analyzer import ast_cache

        def indexes(conn):
            return {r[1] for r in conn.execute("PRAGMA index_list(edges)")}

        original = ast_cache._commit_index_results
        observed = []

        def record(conn, *args, **kwargs):
            original(conn, *args, **kwargs)
            observed.append(indexes(conn))

        with patch.object(ast_cache, "_commit_index_results", record):
            result = cache.index_project(force=True, workers=0)
        assert result["indexed"] == 2
        retained = {
            "sqlite_autoindex_edges_1",
            "idx_edges_callee_symbol",
            "idx_edges_resolved_target",
        }
        assert observed == [retained]
        assert indexes(cache.get_conn()) == retained | {
            "idx_edges_navigation",
            "idx_edges_target_kind",
            "idx_edges_callee_name",
            "idx_edges_caller_name",
            "idx_edges_file_path",
            "idx_edges_resolved",
        }

    def test_batch_budget_measures_every_payload_once(self, cache, monkeypatch):
        """#1993：不能每收到一行就重新计算队列里已有行的长度。"""
        from tree_sitter_analyzer.cache import extraction

        original = extraction._worker_index_file
        measured = []

        class Result(dict):
            def get(self, key, default=None):
                if key == "structure_json":
                    measured.append(self["rel_path"])
                return super().get(key, default)

        monkeypatch.setattr(
            extraction, "_worker_index_file", lambda args: Result(original(args))
        )
        assert cache.index_project(workers=0)["indexed"] == 2
        assert sorted(measured) == ["src/main.py", "src/util.js"]

    @pytest.mark.parametrize(
        ("row_limit", "length_limit", "expected"),
        [(3, 100_000, [3, 2]), (5, 32_768, [2, 2, 1]), (5, 16_383, [1] * 5)],
    )
    def test_commit_boundaries_span_worker_chunks(
        self, tmp_path, monkeypatch, row_limit, length_limit, expected
    ):
        """#1993：跨工作块精确触及上限、首行超限以及最后一批都按到达顺序提交。"""
        from tree_sitter_analyzer import ast_cache
        from tree_sitter_analyzer.cache import helpers, worker_pool

        for i in range(5):
            (tmp_path / f"m{i}.py").write_text("def f(): pass\n", encoding="utf-8")
        received = []
        committed = []
        original = ast_cache._commit_index_results

        def deliver(ctx, workers, initializer, func, args, *, on_chunk, **kwargs):
            rows = [func(item) for item in reversed(args)]
            received.extend(row["rel_path"] for row in rows)
            keys = ("symbols_json", "call_edges_json", "structure_json", "imports_json")
            # JSON 末尾空格不改变数据，每行恰好占 16,384 个字符。
            for row in rows:
                for key in keys:
                    row[key] = row[key].ljust(4096)
            on_chunk(rows[:1])
            on_chunk(rows[1:])
            return []

        def record(conn, rows, *args, **kwargs):
            committed.append((kwargs["done_before"], [row["rel_path"] for row in rows]))
            original(conn, rows, *args, **kwargs)

        monkeypatch.setattr(helpers, "_COMMIT_BATCH_SIZE", row_limit)
        monkeypatch.setattr(helpers, "_COMMIT_BATCH_BYTES", length_limit)
        monkeypatch.setattr(worker_pool, "run_pool", deliver)
        monkeypatch.setattr(ast_cache, "_commit_index_results", record)
        cache = _fixtures.legacy_cache(str(tmp_path))
        try:
            assert cache.index_project(workers=2)["indexed"] == 5
        finally:
            cache.close()
        assert [len(paths) for _, paths in committed] == expected
        assert [start for start, _ in committed] == [
            sum(expected[:i]) for i in range(len(expected))
        ]
        assert [path for _, paths in committed for path in paths] == received

    def test_cold_build_skips_the_incoming_edge_query(self, cache):
        """#1993：空库的首次索引在提交循环里没有带解析的边，入边查询必然空手而归。

        每个文件在删旧符号前、插新符号后各登记一次，但都不做入边查询。
        """
        from tree_sitter_analyzer.cache import write

        original = write._reset_incoming_edge_resolutions
        incoming_seen: list[bool] = []

        def spy(conn, rel_path, *, incoming=True):
            incoming_seen.append(incoming)
            return original(conn, rel_path, incoming=incoming)

        with patch.object(write, "_reset_incoming_edge_resolutions", spy):
            result = cache.index_project(workers=0)

        assert result["indexed"] == 2
        assert incoming_seen == [False, False, False, False]

    def test_cold_commit_loop_never_resolves_call_edges(self, cache):
        """#1993 整轮跳过的前提：提交循环只写未解析的边，解析在循环之后。"""
        from tree_sitter_analyzer import ast_cache
        from tree_sitter_analyzer.cache import write as _write

        original = ast_cache._commit_index_results
        resolved = (
            "SELECT count(*) FROM edges WHERE callee_resolution != 'unknown' "
            "OR callee_resolved_file != ''"
        )

        def spy(conn, results, *args, **kwargs):
            original(conn, results, *args, **kwargs)
            if _write._table_exists(conn, "edges"):
                assert conn.execute(resolved).fetchone()[0] == 0

        with patch.object(ast_cache, "_commit_index_results", spy):
            result = cache.index_project(workers=0)

        assert result["indexed"] == 2

    def test_warm_build_keeps_per_file_resolution_invalidation(self, tmp_project):
        """#1993：库里已有带解析的边时，改动文件仍要撤销受影响的解析。"""
        src = tmp_project / "src"
        (src / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8"
        )
        (src / "caller.py").write_text(
            "from calc import add\n\nadd(1, 2)\n", encoding="utf-8"
        )
        cache = ASTCache(str(tmp_project))
        cache.index_project(workers=0)
        resolved = (
            "SELECT count(*) FROM edges WHERE kind = 'calls' AND callee_name = 'add' "
            "AND (callee_resolution != 'unknown' OR callee_resolved_file != '')"
        )
        assert cache._get_conn().execute(resolved).fetchone()[0] == 1
        (src / "calc.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8"
        )

        from tree_sitter_analyzer.cache import write

        original = write._reset_incoming_edge_resolutions
        incoming_seen: list[bool] = []

        def spy(conn, rel_path, *, incoming=True):
            incoming_seen.append(incoming)
            return original(conn, rel_path, incoming=incoming)

        with patch.object(write, "_reset_incoming_edge_resolutions", spy):
            result = cache.index_project(workers=0)

        assert result["indexed"] == 1
        assert incoming_seen == [True, True]
        cache.close()

    def test_index_project_max_files(self, cache):
        result = cache.index_project(max_files=1)
        # #1625：快照驱动后上限如实标为截断，只索引一个文件（截断时不推断删除）。
        assert (result["indexed"], result["truncated_by_max_files"]) == (1, True)

    def test_index_project_workers_field_in_stats(self, cache):
        """PERF-4：统计中包含最终生效的 worker 数量。"""
        result = cache.index_project(workers=0)
        assert "workers" in result
        assert result["workers"] == 0

    def test_auto_workers_start_at_64_candidates(self, monkeypatch):
        """只有能够摊薄 spawn 开销时才启动自动进程池。"""
        # 2026-07-15 基准：Windows 上 50 个文件串行耗时 5.77 秒，自动并行耗时 9.55 秒。
        monkeypatch.delenv("TSA_INDEX_WORKERS", raising=False)
        monkeypatch.setattr("tree_sitter_analyzer.ast_cache.os.cpu_count", lambda: 8)

        assert ASTCache._resolve_worker_count(None, list(range(63))) == 0
        # One worker per 64 files (at least 2): spawn start-up is paid per worker.
        assert ASTCache._resolve_worker_count(None, list(range(64))) == 2
        assert ASTCache._resolve_worker_count(None, list(range(213))) == 3
        # Capped at cpu_count - 1.
        assert ASTCache._resolve_worker_count(None, list(range(1191))) == 7

    def test_explicit_worker_counts_are_not_scaled(self, monkeypatch):
        monkeypatch.delenv("TSA_INDEX_WORKERS", raising=False)
        assert ASTCache._resolve_worker_count(12, list(range(64))) == 12
        monkeypatch.setenv("TSA_INDEX_WORKERS", "9")
        assert ASTCache._resolve_worker_count(None, list(range(64))) == 9

    def test_index_project_serial_and_parallel_agree(self, tmp_project):
        """PERF-4 正确性：并行和串行路径必须产生相同的索引数量和 SQLite 内容。"""
        from tree_sitter_analyzer.ast_cache import ASTCache

        db_serial = tmp_project / "ser.db"
        db_parallel = tmp_project / "par.db"
        for db in (db_serial, db_parallel):
            if db.exists():
                db.unlink()

        serial_cache = ASTCache(str(tmp_project), db_path=str(db_serial))
        serial_result = serial_cache.index_project(workers=0)

        parallel_cache = ASTCache(str(tmp_project), db_path=str(db_parallel))
        # 两个 worker 足以覆盖 spawn 和 IPC 路径。
        parallel_result = parallel_cache.index_project(workers=2)

        assert serial_result["indexed"] == parallel_result["indexed"]
        assert serial_result["errors"] == parallel_result["errors"]

        # 比较真实的行集合：文件、content_hash 和
        # symbols 数据都必须一致；这里在进程内执行以避免启动 worker。
        serial_conn = serial_cache._get_conn()
        parallel_conn = parallel_cache._get_conn()
        s_rows = sorted(
            tuple(r)
            for r in serial_conn.execute(
                "SELECT file_path, content_hash, language FROM ast_index"
            ).fetchall()
        )
        p_rows = sorted(
            tuple(r)
            for r in parallel_conn.execute(
                "SELECT file_path, content_hash, language FROM ast_index"
            ).fetchall()
        )
        assert s_rows == p_rows

        symbol_sql = (
            "SELECT name, kind, file_path, language, line, end_line "
            "FROM ast_symbol_rows ORDER BY file_path, name, kind, line"
        )
        assert [tuple(r) for r in serial_conn.execute(symbol_sql).fetchall()] == [
            tuple(r) for r in parallel_conn.execute(symbol_sql).fetchall()
        ]

        # B1.3：CALLS 行位于统一的 edges 表；file_path 表示
        # 调用方文件，等同于旧 caller_file；callee_line 表示调用位置。
        edge_sql = (
            "SELECT caller_name, file_path AS caller_file, caller_line, callee_name, "
            "callee_full, callee_line, file_path, language "
            "FROM edges WHERE kind = 'calls' "
            "ORDER BY file_path, caller_name, callee_name, callee_line"
        )
        assert [tuple(r) for r in serial_conn.execute(edge_sql).fetchall()] == [
            tuple(r) for r in parallel_conn.execute(edge_sql).fetchall()
        ]

    def test_index_project_env_workers_override(self, cache, monkeypatch):
        """PERF-4：TSA_INDEX_WORKERS 环境变量覆盖 workers keyword 参数。"""
        monkeypatch.setenv("TSA_INDEX_WORKERS", "0")
        # 显式传入 workers=4；环境变量优先并强制串行。
        result = cache.index_project(workers=4)
        assert result["workers"] == 0

    def test_index_project_tolerates_knowledge_graph_build_failure(
        self, cache, monkeypatch
    ):
        monkeypatch.setattr(
            "tree_sitter_analyzer.knowledge_graph.builder.KnowledgeGraphBuilder.build",
            lambda self: (_ for _ in ()).throw(RuntimeError("graph failed")),
        )

        result = cache.index_project(workers=0)

        assert result["indexed"] == 2
        assert "knowledge_graph" not in result

    def test_index_project_reports_unresolved_reference_backfill(
        self, engine, monkeypatch
    ):
        monkeypatch.setattr(
            engine,
            "_run_unresolved_refs_backfill",
            lambda: {"resolved": 3, "remaining": 1},
        )

        result = engine.index_project(workers=0)

        assert result["unresolved_refs_backfill"] == {
            "resolved": 3,
            "remaining": 1,
        }

    def test_index_project_omits_empty_unresolved_backfill(self, engine, monkeypatch):
        monkeypatch.setattr(engine, "_run_unresolved_refs_backfill", lambda: None)

        result = engine.index_project(workers=0)

        assert result["indexed"] == 2
        assert result["unresolved_refs_backfill"] is None
        assert result["backfill_errors"] == 1

    def test_index_project_tolerates_unresolved_backfill_failure(
        self, engine, monkeypatch
    ):
        def fail_unresolved_backfill():
            raise RuntimeError("unresolved failed")

        monkeypatch.setattr(
            engine,
            "_run_unresolved_refs_backfill",
            fail_unresolved_backfill,
        )

        result = engine.index_project(workers=0)

        assert result["indexed"] == 2
        assert "unresolved_refs_backfill" not in result
        assert result["backfill_errors"] == 1
        manifest_count = (
            engine.get_conn()
            .execute("SELECT COUNT(*) FROM ast_index_snapshot_manifest")
            .fetchone()[0]
        )
        assert manifest_count == 0

    def test_index_project_tolerates_resolution_convergence_failure(
        self, cache, monkeypatch
    ):
        def fail_mark_resolution_converged(conn):
            raise RuntimeError("convergence failed")

        monkeypatch.setattr(
            "tree_sitter_analyzer.cache.unresolved.mark_resolution_converged",
            fail_mark_resolution_converged,
        )

        result = cache.index_project(workers=0)

        assert result["indexed"] == 2
        assert "knowledge_graph" not in result

    def test_index_project_skips_activation_by_default(self, cache, monkeypatch):
        """大型仓库的暖缓存构建默认不能逐文件运行 git history。"""
        monkeypatch.delenv("TSA_INDEX_ACTIVATION", raising=False)
        with patch(
            "tree_sitter_analyzer.git_activation.compute_symbol_activation"
        ) as compute:
            result = cache.index_project(workers=0)

        assert result["activation_enabled"] is False
        compute.assert_not_called()
        conn = cache._get_conn()
        activation_rows = conn.execute(
            "SELECT COUNT(*) FROM ast_symbol_activation"
        ).fetchone()[0]
        assert activation_rows == 0

    def test_index_project_activation_opt_in_via_argument(self, cache, monkeypatch):
        monkeypatch.delenv("TSA_INDEX_ACTIVATION", raising=False)
        with patch(
            "tree_sitter_analyzer.git_activation.compute_symbol_activation",
            return_value=[],
        ) as compute:
            result = cache.index_project(workers=0, include_activation=True)

        assert result["activation_enabled"] is True
        assert compute.called

    def test_index_project_activation_opt_in_via_env(self, cache, monkeypatch):
        monkeypatch.setenv("TSA_INDEX_ACTIVATION", "1")
        with patch(
            "tree_sitter_analyzer.git_activation.compute_symbol_activation",
            return_value=[],
        ) as compute:
            result = cache.index_project(workers=0)

        assert result["activation_enabled"] is True
        assert compute.called


@pytest.mark.parametrize(("route", "key"), _BACKFILL_ROUTES)
def test_backfill_returned_errors_fail_certification(cache, monkeypatch, route, key):
    diagnostic = {"errors": 2, "detail": route}
    stats, converged = _run_backfill_with_route_result(
        cache, monkeypatch, route, diagnostic
    )

    assert stats[key] == diagnostic
    assert stats["backfill_errors"] == 1
    converged.assert_not_called()


@pytest.mark.parametrize(("route", "key"), _BACKFILL_ROUTES)
def test_backfill_none_fails_certification_and_is_preserved(
    cache, monkeypatch, route, key
):
    stats, converged = _run_backfill_with_route_result(cache, monkeypatch, route, None)

    assert key in stats
    assert stats[key] is None
    assert stats["backfill_errors"] == 1
    converged.assert_not_called()


@pytest.mark.parametrize(("route", "key"), _BACKFILL_ROUTES)
def test_backfill_nonmapping_fails_certification_and_is_preserved(
    cache, monkeypatch, route, key
):
    stats, converged = _run_backfill_with_route_result(
        cache, monkeypatch, route, ["unexpected"]
    )

    assert stats[key] == ["unexpected"]
    assert stats["backfill_errors"] == 1
    converged.assert_not_called()


@pytest.mark.parametrize(("route", "key"), _BACKFILL_ROUTES)
def test_backfill_exception_fails_certification(cache, monkeypatch, route, key):
    def fail():
        raise RuntimeError(route)

    for method, _key in _BACKFILL_ROUTES:
        monkeypatch.setattr(cache, method, lambda: {"errors": 0})
    monkeypatch.setattr(cache, route, fail)
    from tree_sitter_analyzer.cache.indexer import post_index_backfill

    stats = {}
    with patch(
        "tree_sitter_analyzer.cache.unresolved.mark_resolution_converged"
    ) as converged:
        post_index_backfill(cache, stats)

    assert key not in stats
    assert stats["backfill_errors"] == 1
    converged.assert_not_called()


_DELETION_PROJECT = {
    "target.py": "def target():\n    return 1\n",
    "caller_a.py": "from target import target\n\n\ndef use_a():\n    return target()\n",
    "caller_b.py": "from target import target\n\n\ndef use_b():\n    return target()\n",
    "other.py": "def other():\n    return 2\n",
}


async def _published_deletion_project(root):
    """#1625：四个文件的已认证项目；caller_b.py 调用 target.py 中的 target。"""
    from tree_sitter_analyzer.mcp.tools.index_facade import build_index_facade

    for rel, text in _DELETION_PROJECT.items():
        (root / rel).write_text(text, encoding="utf-8")
    full = await build_index_facade(str(root)).execute(
        {"action": "full", "mode": "full", "max_files": 50}
    )
    assert (full["success"], full["published"]) == (True, True)


async def _refresh_and_status(root, action="cache"):
    """执行公开增量刷新，再以全新 facade 读取 status（不复用进程内缓存）。"""
    from tree_sitter_analyzer.mcp.tools.index_facade import build_index_facade

    arguments = {"action": action}
    if action == "cache":
        arguments["mode"] = "index"
    refreshed = await build_index_facade(str(root)).execute(arguments)
    status = await build_index_facade(str(root)).execute({"action": "status"})
    return refreshed, status


async def _callers_of_target(root):
    from tree_sitter_analyzer.mcp.tools.nav_facade import build_nav_facade

    return await build_nav_facade(str(root)).execute(
        {"action": "callers", "symbol": "target"}
    )


class TestIncrementalRefreshPurgesDeletedFiles:
    """#1625：增量刷新必须清除已从磁盘删除的文件，而不是永远停在 SOURCE_INDEX_MISMATCH。"""

    @pytest.mark.asyncio
    async def test_status_file_count_drops_by_deleted_files(self, tmp_path):
        await _published_deletion_project(tmp_path)
        (tmp_path / "caller_b.py").unlink()
        (tmp_path / "other.py").unlink()

        _refreshed, status = await _refresh_and_status(tmp_path)

        assert (status["total_files"], status["completeness"]) == (2, "complete")

    @pytest.mark.asyncio
    async def test_deleted_file_is_no_longer_a_caller(self, tmp_path):
        await _published_deletion_project(tmp_path)
        (tmp_path / "caller_b.py").unlink()
        (tmp_path / "other.py").unlink()
        await _refresh_and_status(tmp_path)

        callers = await _callers_of_target(tmp_path)

        assert [(c["name"], c["file"]) for c in callers["callers"]] == [
            ("use_a", "caller_a.py")
        ]
        assert callers["source_evidence"]["reason"] == "SOURCE_REVALIDATION_SCOPED"

    @pytest.mark.asyncio
    async def test_refresh_reply_reports_removed_files(self, tmp_path):
        await _published_deletion_project(tmp_path)
        (tmp_path / "caller_b.py").unlink()
        (tmp_path / "other.py").unlink()

        refreshed, _status = await _refresh_and_status(tmp_path)

        assert (refreshed["removed"], refreshed["removed_files"]) == (
            2,
            ["caller_b.py", "other.py"],
        )
        assert refreshed["summary_line"].endswith("removed=2")

    @pytest.mark.asyncio
    async def test_rename_purges_old_path_and_indexes_new_one(self, tmp_path):
        await _published_deletion_project(tmp_path)
        (tmp_path / "caller_b.py").rename(tmp_path / "caller_c.py")

        refreshed, status = await _refresh_and_status(tmp_path)
        callers = await _callers_of_target(tmp_path)

        assert (refreshed["removed_files"], status["total_files"]) == (
            ["caller_b.py"],
            4,
        )
        assert [(c["name"], c["file"]) for c in callers["callers"]] == [
            ("use_a", "caller_a.py"),
            ("use_b", "caller_c.py"),
        ]

    @pytest.mark.asyncio
    async def test_sync_route_also_purges_deleted_files(self, tmp_path):
        await _published_deletion_project(tmp_path)
        (tmp_path / "caller_b.py").unlink()
        (tmp_path / "other.py").unlink()

        _refreshed, status = await _refresh_and_status(tmp_path, action="sync")

        assert (status["total_files"], status["completeness"]) == (2, "complete")

    @pytest.mark.asyncio
    async def test_language_scoped_refresh_points_to_force(self, tmp_path):
        from tree_sitter_analyzer.mcp.tools.ast_cache_index_view import (
            FORCE_REFRESH_STEP,
        )
        from tree_sitter_analyzer.mcp.tools.index_facade import build_index_facade

        await _published_deletion_project(tmp_path)
        (tmp_path / "caller_b.py").unlink()

        refreshed = await build_index_facade(str(tmp_path)).execute(
            {"action": "cache", "mode": "index", "language": "python"}
        )

        assert (refreshed["removed"], refreshed["agent_summary"]["next_step"]) == (
            None,
            FORCE_REFRESH_STEP,
        )


def test_certified_converged_noop_index_skips_the_backfills(engine):
    """认证通过 + 已收敛 + 无变化：回填重算的是同样的边，直接跳过。"""
    from tree_sitter_analyzer.cache.indexer import post_index_backfill

    engine.index_project(workers=0)
    stats: dict = {"indexed": 0, "cached": 2}

    post_index_backfill(engine, stats)

    assert (stats["backfill_skipped"], stats["backfill_errors"]) == (
        "CERTIFIED_CONVERGED",
        0,
    )
    assert "synapse_backfill" not in stats


def test_a_changed_file_still_runs_the_backfills(engine):
    """有文件变化时照旧回填：这是调用图自愈的唯一入口。"""
    from tree_sitter_analyzer.cache.indexer import post_index_backfill

    engine.index_project(workers=0)
    stats: dict = {"indexed": 1}

    post_index_backfill(engine, stats)

    assert "backfill_skipped" not in stats
    assert "backfill_errors" in stats


def test_a_converged_stable_failure_record_skips_the_backfills(engine, monkeypatch):
    """只差已记录稳定失败（#1671/#1735）时同样可跳过：内容确实收敛过。"""
    import tree_sitter_analyzer.cache.stable_failures as stable_failures
    from tree_sitter_analyzer.cache.indexer import post_index_backfill

    monkeypatch.setattr(
        stable_failures,
        "converged_except_stable_failures",
        lambda conn, parent=None: True,
    )
    # 夹具本身是可认证的；把认证分支关掉，专门验证第二条证据。
    monkeypatch.setattr(
        "tree_sitter_analyzer.cache.indexer._resolution_is_certified",
        lambda cache, conn: False,
    )
    engine.index_project(workers=0)
    stats: dict = {"indexed": 0}

    post_index_backfill(engine, stats)

    assert (stats["backfill_skipped"], stats["backfill_errors"]) == (
        "CONVERGED_STABLE_FAILURES",
        0,
    )


def test_without_any_convergence_evidence_the_backfills_run(engine, monkeypatch):
    """既没认证也没收敛记录时照旧回填（#1253 自愈路径）。"""
    import tree_sitter_analyzer.cache.stable_failures as stable_failures
    from tree_sitter_analyzer.cache.indexer import post_index_backfill

    monkeypatch.setattr(
        stable_failures,
        "converged_except_stable_failures",
        lambda conn, parent=None: False,
    )
    monkeypatch.setattr(
        "tree_sitter_analyzer.cache.indexer._resolution_is_certified",
        lambda cache, conn: False,
    )
    engine.index_project(workers=0)
    stats: dict = {"indexed": 0}

    post_index_backfill(engine, stats)

    assert "backfill_skipped" not in stats
    assert "backfill_errors" in stats


def test_zero_change_fast_path_hint_points_at_one_force_run():
    """缺记录的零变化运行 → 提示一次 force 即可进入快路径。"""
    from tree_sitter_analyzer.cache.zero_change_hint import (
        zero_change_fast_path_hint,
    )

    hint = zero_change_fast_path_hint({"indexed": 0, "errors": 3})

    assert hint is not None
    assert "--ast-cache-force" in hint
    assert "9.08 s" in hint and "0.72-0.86 s" in hint


def test_zero_change_fast_path_hint_stays_silent_when_it_does_not_apply():
    from tree_sitter_analyzer.cache.zero_change_hint import (
        zero_change_fast_path_hint,
    )

    assert (
        zero_change_fast_path_hint(
            {"indexed": 0, "errors": 3, "backfill_skipped": "CERTIFIED_CONVERGED"}
        ),
        zero_change_fast_path_hint({"indexed": 5, "errors": 3}),
        zero_change_fast_path_hint({"indexed": 0, "errors": 0}),
        zero_change_fast_path_hint(
            {"indexed": 0, "errors": 3, "stable_failures_recorded": 3}
        ),
    ) == (None, None, None, None)


def test_a_ladybug_invalidation_failure_does_not_block_a_full_rebuild(
    engine, monkeypatch
):
    """镜像失效失败只记日志：强制重建照常完成。"""

    def _explode(*args, **kwargs):
        raise RuntimeError("mirror unavailable")

    # 该名字在 runner 内部以局部 import 使用，patch 到 indexer 才是真正生效的位置。
    import tree_sitter_analyzer.cache.indexer as indexer_module

    monkeypatch.setattr(indexer_module, "_invalidate_ladybug", _explode)

    result = engine.index_project(force=True, workers=0)

    assert (result["indexed"], result["errors"]) == (2, 0)


def test_an_unreadable_convergence_record_means_the_backfills_run(engine, monkeypatch):
    """读收敛记录抛异常时按「判断不了」处理：照旧回填，不让异常冒到索引。"""
    import tree_sitter_analyzer.cache.stable_failures as stable_failures
    from tree_sitter_analyzer.cache.indexer import _noop_skip_reason

    def _explode(*args, **kwargs):
        raise RuntimeError("record unreadable")

    monkeypatch.setattr(
        "tree_sitter_analyzer.cache.indexer._resolution_is_certified",
        lambda cache, conn: False,
    )
    monkeypatch.setattr(stable_failures, "converged_except_stable_failures", _explode)

    assert _noop_skip_reason(engine, engine._get_conn()) is None


def test_an_unreadable_call_graph_marker_means_not_certified(engine, monkeypatch):
    """读取调用图标记抛异常 → 视为未认证（照旧回填），不冒泡。"""
    from tree_sitter_analyzer.cache import indexer as indexer_module

    def _explode(*args, **kwargs):
        raise RuntimeError("marker unreadable")

    monkeypatch.setattr(engine, "call_graph_built", _explode)

    assert indexer_module._resolution_is_certified(engine, engine._get_conn()) is False


def _record_db(path):
    import sqlite3

    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE ast_cache_metadata (key TEXT PRIMARY KEY, value TEXT)")
    return conn


def test_a_zero_change_generation_inherits_the_parent_record(tmp_path):
    """零变化世代继承父版本记录：内容没变，记录的 (文件,摘要,原因) 仍成立。"""
    from tree_sitter_analyzer.cache import stable_failures

    root = str(tmp_path)
    parent_conn = _record_db(tmp_path / "parent.db")
    assert stable_failures.issue_record(
        parent_conn,
        project_root=root,
        scope="full",
        extractor_version=stable_failures.current_extractor_version(),
        failures=(
            stable_failures.StableFailure(
                "a.lua", "a" * 64, "LUA grammar not installed"
            ),
        ),
    )
    child_conn = _record_db(tmp_path / "child.db")

    inherited = stable_failures.inherit_record(
        child_conn,
        tmp_path / "parent.db",
        project_root=root,
        scope="full",
        extractor_version=stable_failures.current_extractor_version(),
    )

    record = stable_failures.read_record(child_conn)
    assert (len(inherited or ()), record is not None) == (1, True)
    assert [failure.file for failure in record.failures] == ["a.lua"]


def test_inheritance_needs_a_converged_parent_record(tmp_path):
    """父版本没有记录 / 版本不符时绝不继承。"""
    from tree_sitter_analyzer.cache import stable_failures

    root = str(tmp_path)
    empty_parent = _record_db(tmp_path / "empty.db")
    child = _record_db(tmp_path / "child.db")

    inherited = stable_failures.inherit_record(
        child,
        tmp_path / "empty.db",
        project_root=root,
        scope="full",
        extractor_version=stable_failures.current_extractor_version(),
    )

    assert (inherited, stable_failures.read_record(child)) == (None, None)
    assert stable_failures.read_record(empty_parent) is None


def test_only_a_zero_change_run_may_inherit_the_record():
    from tree_sitter_analyzer.cache.index_project_runner import _is_zero_change_run

    assert (
        _is_zero_change_run({"indexed": 0, "removed": 0, "backfill_errors": 0}),
        _is_zero_change_run({"indexed": 1}),
        _is_zero_change_run({"indexed": 0, "removed": 2}),
        _is_zero_change_run({"indexed": 0, "changed_during_run": 1}),
        _is_zero_change_run({"indexed": 0, "backfill_errors": 1}),
    ) == (True, False, False, False, False)


def test_the_runner_records_how_many_failures_it_inherited(monkeypatch, tmp_path):
    """零变化运行继承成功时，统计里要能看到继承条数。"""
    import sqlite3

    import tree_sitter_analyzer.cache.index_project_runner as runner
    import tree_sitter_analyzer.cache.stable_failures as stable_failures

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE ast_cache_metadata (key TEXT PRIMARY KEY, value TEXT)")
    cache = type("C", (), {"project_root": str(tmp_path)})()
    monkeypatch.setattr(stable_failures, "issue_after_run", lambda *a, **k: False)
    monkeypatch.setattr(
        stable_failures,
        "inherit_record",
        lambda *a, **k: (stable_failures.StableFailure("a.lua", "a" * 64, "lua"),),
    )
    stats: dict = {"indexed": 0, "removed": 0, "backfill_errors": 0}

    runner._issue_stable_failure_record(
        cache,
        conn,
        stats,
        None,
        "full",
        converged=True,
        stamped=False,
    )

    assert stats["stable_failures_inherited"] == 1


def test_the_runner_surfaces_the_zero_change_hint(monkeypatch, tmp_path):
    """没有记录、也没有可继承的记录时，响应里要出现那条可执行提示。"""
    import sqlite3

    import tree_sitter_analyzer.cache.index_project_runner as runner
    import tree_sitter_analyzer.cache.stable_failures as stable_failures

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE ast_cache_metadata (key TEXT PRIMARY KEY, value TEXT)")
    cache = type("C", (), {"project_root": str(tmp_path)})()
    monkeypatch.setattr(stable_failures, "issue_after_run", lambda *a, **k: False)
    monkeypatch.setattr(stable_failures, "inherit_record", lambda *a, **k: None)
    stats: dict = {"indexed": 0, "removed": 0, "backfill_errors": 0, "errors": 3}

    runner._issue_stable_failure_record(
        cache, conn, stats, None, "full", converged=True, stamped=False
    )

    assert "--ast-cache-force" in stats["zero_change_hint"]


def test_inheritance_refuses_a_record_from_another_root_or_scope(tmp_path):
    """父记录绑定项目根与 scope：不一致时绝不继承。"""
    from tree_sitter_analyzer.cache import stable_failures

    parent_conn = _record_db(tmp_path / "parent.db")
    assert stable_failures.issue_record(
        parent_conn,
        project_root=str(tmp_path),
        scope="full",
        extractor_version=stable_failures.current_extractor_version(),
        failures=(stable_failures.StableFailure("a.lua", "a" * 64, "lua"),),
    )
    child = _record_db(tmp_path / "child.db")

    inherited = stable_failures.inherit_record(
        child,
        tmp_path / "parent.db",
        project_root=str(tmp_path),
        scope="language:python",
        extractor_version=stable_failures.current_extractor_version(),
    )

    assert (inherited, stable_failures.read_record(child)) == (None, None)


def test_inheritance_refuses_a_record_from_another_extractor_version(tmp_path):
    """extractor 版本不一致时绝不继承：旧记录不能代表新提取器的结果。"""
    from tree_sitter_analyzer.cache import stable_failures

    parent_conn = _record_db(tmp_path / "parent.db")
    assert stable_failures.issue_record(
        parent_conn,
        project_root=str(tmp_path),
        scope="full",
        extractor_version=stable_failures.current_extractor_version() - 1,
        failures=(stable_failures.StableFailure("a.lua", "a" * 64, "lua"),),
    )
    child = _record_db(tmp_path / "child.db")

    inherited = stable_failures.inherit_record(
        child,
        tmp_path / "parent.db",
        project_root=str(tmp_path),
        scope="full",
        extractor_version=stable_failures.current_extractor_version(),
    )

    assert (inherited, stable_failures.read_record(child)) == (None, None)


def test_inheritance_needs_a_metadata_table_to_write_into(tmp_path):
    """子库没有控制表时无法签发：返回 None，而不是假装继承成功。"""
    import sqlite3

    from tree_sitter_analyzer.cache import stable_failures

    parent_conn = _record_db(tmp_path / "parent.db")
    assert stable_failures.issue_record(
        parent_conn,
        project_root=str(tmp_path),
        scope="full",
        extractor_version=stable_failures.current_extractor_version(),
        failures=(stable_failures.StableFailure("a.lua", "a" * 64, "lua"),),
    )
    bare = sqlite3.connect(":memory:")

    inherited = stable_failures.inherit_record(
        bare,
        tmp_path / "parent.db",
        project_root=str(tmp_path),
        scope="full",
        extractor_version=stable_failures.current_extractor_version(),
    )

    assert inherited is None
