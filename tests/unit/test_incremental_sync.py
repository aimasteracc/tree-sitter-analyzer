"""Tests for incremental sync engine (incremental_sync module)."""

import json
import os
import sqlite3
import sys
import time
from dataclasses import replace
from unittest.mock import patch

import pytest

from tests.unit._ast_cache_helpers import engine_cache
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.incremental_sync import IncrementalSync
from tree_sitter_analyzer.index_source_snapshot import make_source_scope_descriptor
from tree_sitter_analyzer.indexing_snapshot import (
    IndexCandidateSnapshot,
    IndexSnapshotEntry,
    build_index_candidate_snapshot,
)

requires_posix_fd = pytest.mark.skipif(os.name != "posix", reason="GH-1253")


@pytest.fixture
def project(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.py").write_text("def hello():\n    pass\n")
    (src / "util.py").write_text("def add(a, b):\n    return a + b\n")
    (src / "helper.js").write_text("function foo() { return 1; }\n")
    return tmp_path


@pytest.fixture
def cache(project):
    c = engine_cache(project)
    yield c
    c.close()


@pytest.fixture
def sync(cache):
    return IncrementalSync(cache)


def _python_language(path: str) -> str | None:
    return "python" if path.endswith(".py") else None


def _snapshot(tmp_path, *paths) -> IndexCandidateSnapshot:
    return build_index_candidate_snapshot(
        str(tmp_path),
        max_files=10,
        exclude_patterns=frozenset(),
        walk_fn=lambda _root: tuple(str(path) for path in paths),
        language_fn=_python_language,
    )


class TestSyncFromScratch:
    def test_sync_indexes_all_new_files(self, sync, project):
        result = sync.sync()
        assert result.new_files == 3
        assert result.updated_files == 0
        assert result.deleted_files == 0
        assert result.unchanged_files == 0

    def test_sync_populates_cache(self, sync, cache, project):
        sync.sync()
        stats = cache.get_stats()
        assert stats["total_files"] == 3

    def test_sync_details_list(self, sync, project):
        result = sync.sync()
        assert len(result.details) == 3
        for d in result.details:
            assert d["action"] == "indexed"
            assert "file" in d


class TestSyncNoChanges:
    def test_sync_unchanged_after_initial_index(self, sync, cache):
        sync.sync()
        result = sync.sync()
        assert result.new_files == 0
        assert result.updated_files == 0
        assert result.deleted_files == 0
        assert result.unchanged_files == 3


class TestSyncModifiedFile:
    def test_detects_modified_file(self, sync, cache, project):
        sync.sync()
        time.sleep(0.05)
        main_py = project / "src" / "main.py"
        main_py.write_text("def goodbye():\n    pass\n")
        os.utime(str(main_py), times=None)
        result = sync.sync()
        assert result.updated_files == 1
        assert any("main.py" in d["file"] for d in result.details)

    def test_reindexes_modified_content(self, sync, cache, project):
        sync.sync()
        time.sleep(0.05)
        main_py = project / "src" / "main.py"
        main_py.write_text("def goodbye():\n    pass\n")
        os.utime(str(main_py), times=None)
        sync.sync()
        lookup = cache.lookup(str(main_py))
        syms = lookup["symbols"]["symbols"]
        names = [s["name"] for s in syms]
        assert "goodbye" in names
        assert "hello" not in names

    def test_bulk_reindex_runs_synapse_backfill_once(self, sync, cache, project):
        sync.sync()
        (project / "src" / "main.py").write_text("def changed():\n    return 1\n")
        (project / "src" / "util.py").write_text("def changed_too():\n    return 2\n")

        with patch.object(
            cache,
            "_run_synapse_backfill",
            return_value={"resolved": 0, "errors": 0},
        ) as backfill:
            result = sync.sync()

        assert result.updated_files == 2
        assert backfill.call_count == 1
        assert cache.call_graph_built() is True


class TestSyncDeletedFile:
    def test_detects_deleted_file(self, sync, cache, project):
        sync.sync()
        (project / "src" / "helper.js").unlink()
        result = sync.sync()
        assert result.deleted_files == 1
        assert any("helper.js" in d["file"] for d in result.details)

    def test_removes_deleted_from_cache(self, sync, cache, project):
        sync.sync()
        helper = project / "src" / "helper.js"
        helper.unlink()
        sync.sync()
        assert cache.lookup(str(helper)) is None

    def test_complete_deletion_sync_restores_graph_marker(self, sync, cache, project):
        sync.sync()
        (project / "src" / "helper.js").unlink()

        with patch.object(
            cache,
            "_run_synapse_backfill",
            return_value={"resolved": 0, "errors": 0},
        ):
            sync.sync()

        assert cache.call_graph_built() is True

    def test_deletion_sync_backfill_error_keeps_graph_incomplete(
        self, sync, cache, project
    ):
        sync.sync()
        (project / "src" / "helper.js").unlink()

        with patch.object(
            cache,
            "_run_synapse_backfill",
            return_value={"resolved": 0, "errors": 1},
        ):
            result = sync.sync()

        assert (
            result.backfill_errors,
            result.to_dict()["completeness"],
            cache.call_graph_built(),
        ) == (1, "incomplete", False)

    def test_deletion_sync_indeterminate_backfill_keeps_graph_incomplete(
        self, sync, cache, project
    ):
        sync.sync()
        (project / "src" / "helper.js").unlink()

        with patch.object(cache, "_run_synapse_backfill", return_value=None):
            sync.sync()

        assert cache.call_graph_built() is False


def test_candidate_less_sync_is_operational_but_not_authoritative(tmp_path):
    # PR #1253 review 3762603012: a live walk cannot certify complete scope.
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    cache = engine_cache(tmp_path)
    try:
        result = IncrementalSync(cache).sync()
        indexed = cache.lookup(str(path)) is not None
        graph_built = cache.call_graph_built()
    finally:
        cache.close()

    assert (
        result.new_files,
        result.errors,
        result.to_dict()["completeness"],
        indexed,
        graph_built,
    ) == (1, 0, "incomplete", True, True)


def test_noop_sync_repairs_incomplete_backfill_state(tmp_path):
    # PR #1172 review 2026-07-27: a no-op retry certified a failed backfill.
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    cache = ASTCache(str(tmp_path))
    sync = IncrementalSync(cache)

    try:
        with patch.object(
            cache,
            "_run_synapse_backfill",
            return_value={"resolved": 0, "errors": 1},
        ):
            sync.sync()
        sync.sync()
        graph_built = cache.call_graph_built()
    finally:
        cache.close()

    assert graph_built is True


def test_fully_cached_legacy_marker_repairs_complete_pipeline(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    cache = engine_cache(tmp_path)
    cache.index_file(str(path))
    conn = cache.get_conn()
    conn.execute(
        "UPDATE ast_call_graph_state SET built = 1, pipeline_version = 1 WHERE id = 1"
    )
    conn.execute("DELETE FROM ast_call_graph_state WHERE id = 2")
    conn.commit()

    try:
        with (
            patch.object(
                cache, "backfill_cross_file_edges", return_value={"errors": 0}
            ) as cross,
            patch.object(
                cache, "_run_synapse_backfill", return_value={"errors": 0}
            ) as synapse,
            patch.object(
                cache, "_run_unresolved_refs_backfill", return_value={"errors": 0}
            ) as unresolved,
        ):
            IncrementalSync(cache).sync()
        marker = conn.execute(
            "SELECT id, built, pipeline_version FROM ast_call_graph_state"
        ).fetchall()
    finally:
        cache.close()

    assert (cross.call_count, synapse.call_count, unresolved.call_count) == (1, 1, 1)
    assert [tuple(row) for row in marker] == [(1, 1, 2)]


class TestSyncNewFile:
    def test_detects_new_file(self, sync, cache, project):
        sync.sync()
        (project / "src" / "new_module.py").write_text("def fresh():\n    pass\n")
        result = sync.sync()
        assert result.new_files == 1
        assert any("new_module.py" in d["file"] for d in result.details)


def test_snapshot_mutation_during_backfill_is_invalidated(tmp_path):
    # PR #1172/#1350：真实 backfill 后的变化必须撤销认证，不发布未实现的 partial_at 历史。
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    snapshot = _snapshot(tmp_path, path)
    cache = engine_cache(tmp_path)
    conn = cache.get_conn()
    columns = [
        tuple(row)
        for row in conn.execute("PRAGMA table_info(ast_index_snapshot_manifest)")
    ]
    backfill = cache._run_synapse_backfill

    def backfill_then_mutate():
        result = backfill()
        path.write_text("value = 200\n")
        return result

    try:
        with patch.object(
            cache, "_run_synapse_backfill", side_effect=backfill_then_mutate
        ):
            result = IncrementalSync(cache).sync(
                max_files=10, candidate_snapshot=snapshot
            )
        outcome = (
            result.changed_during_run_files,
            result.processed,
            cache.lookup(str(path)),
            cache.call_graph_built(),
        )
        assert [
            tuple(row)
            for row in conn.execute("PRAGMA table_info(ast_index_snapshot_manifest)")
        ] == columns
        assert (
            conn.execute("SELECT COUNT(*) FROM ast_index_snapshot_manifest").fetchone()[
                0
            ]
            == 0
        )
        assert conn.in_transaction is False
    finally:
        cache.close()

    assert outcome == (["app.py"], 0, None, False)


def test_deleted_target_cannot_be_reresolved_from_cached_context(tmp_path):
    # PR #1253 thread 3761514123: resolver snapshots must not resurrect deletions.
    from tree_sitter_analyzer.synapse_resolver import build_resolver_context

    target = tmp_path / "target.py"
    caller = tmp_path / "caller.py"
    target.write_text("def target():\n    return 1\n")
    caller.write_text(
        "from target import target\n\ndef caller():\n    return target()\n"
    )
    cache = engine_cache(tmp_path)
    cache.index_project(workers=0)
    conn = cache.get_conn()
    before = conn.execute(
        "SELECT callee_resolution, callee_resolved_file FROM edges "
        "WHERE kind = 'calls' AND file_path = 'caller.py'"
    ).fetchone()
    build_resolver_context(cache)
    target.unlink()

    try:
        result = IncrementalSync(cache).sync()
        after = conn.execute(
            "SELECT callee_resolution, callee_resolved_file, callee_symbol_id "
            "FROM edges WHERE kind = 'calls' AND file_path = 'caller.py'"
        ).fetchone()
        marker_current = cache.call_graph_built()
    finally:
        cache.close()

    assert (
        tuple(before),
        result.deleted_files,
        tuple(after),
        marker_current,
    ) == (("project", "target.py"), 1, ("external", "", None), True)


def test_late_deletion_keeps_marker_incomplete_until_callee_retarget(tmp_path):
    # PR #1253 review 3757240531: post-pipeline deletion cannot be certified.
    from tree_sitter_analyzer.cache.callgraph_state import clear_call_graph_built_strict

    primary = tmp_path / "a.py"
    fallback = tmp_path / "b.py"
    caller = tmp_path / "caller.py"
    primary.write_text("def target():\n    return 1\n")
    fallback.write_text("def target():\n    return 2\n")
    caller.write_text("def caller():\n    return target()\n")
    cache = engine_cache(tmp_path)
    cache.index_project(workers=0)
    clear_call_graph_built_strict(cache.get_conn())
    snapshot = _snapshot(tmp_path, primary, fallback, caller)
    real_unresolved = cache._run_unresolved_refs_backfill

    def delete_after_pipeline() -> dict:
        primary.unlink()
        return real_unresolved()

    try:
        with patch.object(
            cache,
            "_run_unresolved_refs_backfill",
            side_effect=delete_after_pipeline,
        ):
            raced = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
            )
        raced_edge = (
            cache.get_conn()
            .execute(
                "SELECT callee_resolution, callee_resolved_file FROM edges "
                "WHERE file_path = 'caller.py' AND kind = 'calls'"
            )
            .fetchone()
        )
        raced_marker = cache.call_graph_built()
        IncrementalSync(cache).sync()
        repaired_edge = (
            cache.get_conn()
            .execute(
                "SELECT callee_resolution, callee_resolved_file FROM edges "
                "WHERE file_path = 'caller.py' AND kind = 'calls'"
            )
            .fetchone()
        )
        repaired_marker = cache.call_graph_built()
    finally:
        cache.close()

    assert (
        raced.changed_during_run_files,
        tuple(raced_edge),
        raced_marker,
        tuple(repaired_edge),
        repaired_marker,
    ) == (["a.py"], ("unknown", ""), False, ("project", "b.py"), True)


def test_empty_incremental_scan_keeps_graph_incomplete(tmp_path):
    # PR #1172: zero live candidates are not a complete call graph.
    cache = engine_cache(tmp_path)
    try:
        result = IncrementalSync(cache).sync()
        outcome = (result.scanned, cache.call_graph_built())
    finally:
        cache.close()

    assert outcome == (0, False)


class TestSyncMixedChanges:
    def test_handles_mixed_changes(self, sync, cache, project):
        sync.sync()
        (project / "src" / "new_module.py").write_text("def fresh():\n    pass\n")
        (project / "src" / "helper.js").unlink()
        time.sleep(0.05)
        main_py = project / "src" / "main.py"
        main_py.write_text("def updated():\n    pass\n")
        os.utime(str(main_py), times=None)
        result = sync.sync()
        assert result.new_files == 1
        assert result.deleted_files == 1
        assert result.updated_files == 1


class TestSyncMaxFiles:
    def test_respects_max_files(self, sync, cache, project):
        (project / "src" / "extra1.py").write_text("x = 1\n")
        (project / "src" / "extra2.py").write_text("y = 2\n")
        result = sync.sync(max_files=2)
        assert result.scanned == 2
        assert result.truncated_by_max_files is True
        assert result.to_dict()["truncated_by_max_files"] is True

    def test_truncated_scan_does_not_delete_unseen_indexed_files(self, sync, cache):
        # Incident 2026-07-26: capped scans invalidated live files beyond the cap.
        sync.sync()

        result = sync.sync(max_files=1)

        assert result.deleted_files == 0
        assert cache.get_stats()["total_files"] == 3

    def test_zero_limit_is_rejected_without_deleting_existing_index(self, sync, cache):
        # Issue #1169: zero is invalid, and validation must precede mutations.
        sync.sync()

        with pytest.raises(ValueError, match="max_files must be a positive integer"):
            sync.sync(max_files=0)

        assert cache.get_stats()["total_files"] == 3

    def test_truncated_scan_defers_real_deletion_until_complete_scan(
        self, sync, cache, project
    ):
        # Incident 2026-07-26: incomplete scans could not distinguish unseen/deleted.
        sync.sync()
        (project / "src" / "helper.js").unlink()

        truncated = sync.sync(max_files=1)

        assert truncated.deleted_files == 0
        assert cache.get_stats()["total_files"] == 3

        complete = sync.sync()
        assert complete.deleted_files == 1
        assert cache.get_stats()["total_files"] == 2


class TestSyncExcludePatterns:
    def test_excluded_new_file_is_not_indexed(self, sync, cache):
        # Incident 2026-07-26: full-index sync ignored the requested scope.
        result = sync.sync(exclude_patterns=frozenset({"src/helper.js"}))

        assert result.scanned == 2
        assert result.new_files == 2
        assert cache.get_stats()["total_files"] == 2
        assert {detail["file"] for detail in result.details} == {
            "src/main.py",
            "src/util.py",
        }

    def test_excluded_source_is_outside_the_certified_scope(self, sync, cache):
        # #1697：与项目索引同一语义（``_candidate_paths_are_exact`` 只比较选中
        # 的路径，#1253）：被排除的文件不在范围内，不使调用图不完整。
        sync.sync(exclude_patterns=frozenset({"src/helper.js"}))

        assert cache.call_graph_built() is True
        assert cache.get_stats()["total_files"] == 2

    def test_excluded_cached_file_leaves_the_scope(self, sync, cache, project):
        # #1697：旧范围留下的行在新范围外，按删除处理（与候选快照路径相同）；
        # 源码本身仍在磁盘上。
        sync.sync()

        result = sync.sync(exclude_patterns=frozenset({"src/helper.js"}))

        assert result.deleted_files == 1
        assert cache.get_stats()["total_files"] == 2
        assert (project / "src" / "helper.js").exists()

    def test_deleted_excluded_file_is_removed_after_complete_scan(
        self, sync, cache, project
    ):
        # Incident 2026-07-26: exclusions must not hide real deletions forever.
        sync.sync()
        (project / "src" / "helper.js").unlink()

        result = sync.sync(exclude_patterns=frozenset({"src/helper.js"}))

        assert result.deleted_files == 1
        assert cache.get_stats()["total_files"] == 2

    def test_excluded_file_consumes_the_shared_file_limit(self, sync, cache, project):
        # Incident 2026-07-26: AST and sync phases counted scoped files differently.
        excluded = project / "src" / "helper.js"
        included = project / "src" / "main.py"
        with patch(
            "tree_sitter_analyzer.incremental_sync._walk_source_files",
            return_value=iter([str(excluded), str(included)]),
        ):
            sync.sync(
                max_files=1,
                exclude_patterns=frozenset({"src/helper.js"}),
            )

        assert cache.get_stats()["total_files"] == 0


class TestSyncCallback:
    def test_callback_receives_details(self, sync, cache, project):
        received = []
        sync.sync(callback=lambda d: received.append(d))
        assert len(received) == 3


class TestGetChanges:
    def test_get_changes_empty(self, sync, project):
        changes = sync.get_changes()
        assert len(changes["new"]) == 3
        assert len(changes["modified"]) == 0
        assert len(changes["deleted"]) == 0

    def test_get_changes_after_index(self, sync, cache, project):
        sync.sync()
        changes = sync.get_changes()
        assert len(changes["new"]) == 0
        assert len(changes["modified"]) == 0
        assert len(changes["deleted"]) == 0

    def test_get_changes_detects_modification(self, sync, cache, project):
        sync.sync()
        time.sleep(0.05)
        main_py = project / "src" / "main.py"
        main_py.write_text("def changed():\n    pass\n")
        os.utime(str(main_py), times=None)
        changes = sync.get_changes()
        assert len(changes["modified"]) == 1

    def test_get_changes_detects_deletion(self, sync, cache, project):
        sync.sync()
        (project / "src" / "helper.js").unlink()
        changes = sync.get_changes()
        assert len(changes["deleted"]) == 1

    def test_get_changes_detects_new_file(self, sync, cache, project):
        sync.sync()
        (project / "src" / "brand_new.py").write_text("z = 3\n")
        changes = sync.get_changes()
        assert len(changes["new"]) == 1


class TestSyncResultDict:
    def test_to_dict_keys(self, sync, project):
        result = sync.sync()
        d = result.to_dict()
        assert "scanned" in d
        assert "new_files" in d
        assert "updated_files" in d
        assert "deleted_files" in d
        assert "unchanged_files" in d
        assert "errors" in d
        assert "details" in d


class TestContentHashComparison:
    @pytest.mark.skipif(
        sys.platform == "win32", reason="Windows path drift — tracked separately"
    )
    def test_mtime_only_change_not_reindexed(self, sync, cache, project):
        sync.sync()
        main_py = project / "src" / "main.py"
        main_py.read_text()
        os.utime(str(main_py), times=None)
        result = sync.sync()
        assert result.updated_files == 0


class TestReturnedErrorDetails:
    """Incident 2026-07-26: returned parse failures must keep their reason."""

    def test_new_file_error_result_preserves_reason(self, sync, cache):
        with patch.object(
            cache,
            "index_file",
            return_value={
                "status": "error",
                "reason": "Swift grammar not installed",
            },
        ):
            detail = sync._index_new_file(
                "src/bad.swift",
                "/project/src/bad.swift",
                cache.get_conn(),
            )

        assert detail == {
            "file": "src/bad.swift",
            "considered": "indexed",
            "action": "indexed",
            "status": "error",
            "reason": "Swift grammar not installed",
        }

    def test_modified_file_error_result_preserves_reason(self, sync, cache):
        with (
            patch.object(cache, "invalidate"),
            patch.object(
                cache,
                "index_file",
                return_value={
                    "status": "error",
                    "reason": "LUA grammar not installed",
                },
            ),
        ):
            detail = sync._reindex_modified(
                "src/bad.lua",
                "/project/src/bad.lua",
                cache.get_conn(),
            )

        assert detail == {
            "file": "src/bad.lua",
            "considered": "updated",
            "action": "updated",
            "status": "error",
            "reason": "LUA grammar not installed",
        }

    def test_public_sync_attributes_returned_error_and_continues(
        self, sync, cache, project
    ):
        bad_file = project / "src" / "bad.swift"
        bad_file.write_text("func broken() {}\n")
        original_index_file = cache.index_file

        def index_file(path):
            if path == str(bad_file):
                return {
                    "status": "error",
                    "reason": "Swift grammar not installed",
                }
            return original_index_file(path)

        with patch.object(cache, "index_file", side_effect=index_file):
            result = sync.sync()

        assert result.errors == 1
        assert result.new_files == 4
        assert [d for d in result.details if d.get("status") == "error"] == [
            {
                "file": "src/bad.swift",
                "considered": "indexed",
                "action": "indexed",
                "status": "error",
                "reason": "Swift grammar not installed",
            }
        ]


class TestRecursionErrorHandling:
    """Issue #805: RecursionError from deeply-nested AST must not abort sync."""

    def test_recursion_error_in_one_file_does_not_abort_sync(self, project, cache):
        """A RecursionError in index_file must be caught per-file; sibling files
        must still be indexed and the error count must equal exactly 1."""
        src = project / "src"
        # pathological.py triggers RecursionError; good.py must still be indexed.
        (src / "pathological.py").write_text("x = 1\n")
        (src / "good.py").write_text("def ok(): pass\n")

        original_index_file = cache.index_file

        def _boom_on_pathological(path, language=None):
            if "pathological" in path:
                raise RecursionError("maximum recursion depth exceeded")
            return original_index_file(path, language)

        sync = IncrementalSync(cache)
        with patch.object(cache, "index_file", side_effect=_boom_on_pathological):
            result = sync.sync()

        # Exactly 1 file must have errored — not more, not less.
        assert result.errors == 1
        # The total new-file attempts includes all files; the pathological one
        # is counted as an attempt but ends in error.
        # good.py (+ the original 3 fixtures) must have been attempted and
        # succeeded; the pathological file must appear in details as an error.
        error_details = [d for d in result.details if d.get("status") == "error"]
        assert len(error_details) == 1
        assert "pathological" in error_details[0]["file"]
        # The error detail must carry exception type and message (Issue #806).
        assert "RecursionError" in error_details[0].get("error_type", "")
        assert error_details[0].get("error_message") != ""

    def test_recursion_error_detail_has_file_attribution(self, project, cache):
        """Error envelope must contain file path (Issue #806 partial fix)."""
        src = project / "src"
        (src / "deep_nest.py").write_text("y = 2\n")

        original_index_file = cache.index_file

        def _boom(path, language=None):
            if "deep_nest" in path:
                raise RecursionError("max depth")
            return original_index_file(path, language)

        sync = IncrementalSync(cache)
        with patch.object(cache, "index_file", side_effect=_boom):
            result = sync.sync()

        error_details = [d for d in result.details if d.get("status") == "error"]
        assert len(error_details) == 1
        detail = error_details[0]
        assert "deep_nest" in detail["file"]
        assert detail.get("error_type") == "RecursionError"

    def test_recursion_error_is_a_stable_failure(self, project, cache):
        # #1991：同一字节上的 RecursionError 是稳定单文件失败，允许发布其余文件。
        from tree_sitter_analyzer.cache.publication_policy import (
            FAILURE_KIND,
            STABLE,
            publishable_sync,
        )

        src = project / "src"
        (src / "deep.py").write_text("x = 1\n", encoding="utf-8")
        original_index_file = cache.index_file

        def _boom(path, language=None):
            if str(path).endswith("deep.py"):
                raise RecursionError("maximum recursion depth exceeded")
            return original_index_file(path, language)

        sync = IncrementalSync(cache)
        with patch.object(cache, "index_file", side_effect=_boom):
            result = sync.sync()

        detail = next(item for item in result.details if item.get("status") == "error")
        assert detail[FAILURE_KIND] == STABLE
        assert detail["error_type"] == "RecursionError"
        assert detail["file"] == "src/deep.py"
        assert publishable_sync(result, permanent_cleanup=False) is True

    def test_value_error_is_not_a_stable_failure(self, project, cache):
        # #1991：ValueError 仍是临时失败，不能按稳定失败发布。
        from tree_sitter_analyzer.cache.publication_policy import (
            FAILURE_KIND,
            publishable_sync,
        )

        src = project / "src"
        (src / "bad.py").write_text("x = 1\n", encoding="utf-8")
        original_index_file = cache.index_file

        def _boom(path, language=None):
            if str(path).endswith("bad.py"):
                raise ValueError("transient")
            return original_index_file(path, language)

        sync = IncrementalSync(cache)
        with patch.object(cache, "index_file", side_effect=_boom):
            result = sync.sync()

        detail = next(item for item in result.details if item.get("status") == "error")
        assert FAILURE_KIND not in detail
        assert publishable_sync(result, permanent_cleanup=False) is False


class TestAnyExceptionDoesNotAbortSync:
    """Issue #806: non-RecursionError per-file exceptions must not abort the whole sync."""

    def test_value_error_in_one_file_does_not_abort_sync(self, project, cache):
        """A ValueError in index_file must be caught; sibling files must still be indexed."""
        src = project / "src"
        (src / "bad.py").write_text("x = 1\n")
        (src / "good.py").write_text("def ok(): pass\n")

        original_index_file = cache.index_file

        def _boom_on_bad(path, language=None):
            if "bad.py" in path:
                raise ValueError("unexpected content")
            return original_index_file(path, language)

        sync = IncrementalSync(cache)
        with patch.object(cache, "index_file", side_effect=_boom_on_bad):
            result = sync.sync()

        assert result.errors == 1
        error_details = [d for d in result.details if d.get("status") == "error"]
        assert len(error_details) == 1
        assert "bad.py" in error_details[0]["file"]
        assert error_details[0].get("error_type") == "ValueError"
        assert error_details[0].get("error_message") == "unexpected content"

    def test_os_error_in_one_file_does_not_abort_sync(self, project, cache):
        """An OSError in index_file must be caught; remaining files still indexed."""
        src = project / "src"
        (src / "unreadable.py").write_text("y = 2\n")

        original_index_file = cache.index_file

        def _boom_os(path, language=None):
            if "unreadable" in path:
                raise OSError("permission denied")
            return original_index_file(path, language)

        sync = IncrementalSync(cache)
        with patch.object(cache, "index_file", side_effect=_boom_os):
            result = sync.sync()

        assert result.errors == 1
        error_details = [d for d in result.details if d.get("status") == "error"]
        assert len(error_details) == 1
        assert "unreadable" in error_details[0]["file"]
        assert error_details[0].get("error_type") == "OSError"


class TestSavepointRollbackOnPartialWrite:
    """Issue #886: savepoint must roll back partial ast_index writes on mid-write failure.

    Scenario: index_file inserts into ast_index then raises before conn.commit().
    Without a savepoint, the outer sync's final commit picks up the partial row —
    the file then appears as "unchanged" on the next sync, hiding missing symbols.
    """

    def test_partial_write_rolled_back_so_next_sync_treats_file_as_new(
        self, project, cache
    ):
        src = project / "src"
        (src / "flaky.py").write_text("def boom(): pass\n")

        original_write_imports = cache._write_imports_for_file

        def _fail_after_ast_index(conn, rel_path, language, imports):
            if "flaky.py" in rel_path:
                # Simulate failure AFTER ast_index INSERT but BEFORE conn.commit().
                raise RuntimeError("simulated mid-write failure")
            return original_write_imports(conn, rel_path, language, imports)

        sync = IncrementalSync(cache)
        with patch.object(
            cache, "_write_imports_for_file", side_effect=_fail_after_ast_index
        ):
            result = sync.sync()

        assert (result.errors, result.to_dict()["completeness"]) == (1, "incomplete")

        # #886: savepoint must have rolled back the partial ast_index row so
        # the file does NOT silently appear unchanged on the next sync.
        conn = cache.get_conn()
        row = conn.execute(
            "SELECT file_path FROM ast_index WHERE file_path LIKE '%flaky.py'",
        ).fetchone()
        assert row is None, (
            "ast_index must have no row for flaky.py after a mid-write rollback"
        )

    def test_second_sync_reindexes_file_after_savepoint_rollback(self, project, cache):
        src = project / "src"
        (src / "fragile.py").write_text("def ok(): pass\n")

        original_write_imports = cache._write_imports_for_file
        call_count = {"n": 0}

        def _fail_once(conn, rel_path, language, imports):
            if "fragile.py" in rel_path and call_count["n"] == 0:
                call_count["n"] += 1
                raise RuntimeError("first attempt fails")
            return original_write_imports(conn, rel_path, language, imports)

        sync = IncrementalSync(cache)
        with patch.object(cache, "_write_imports_for_file", side_effect=_fail_once):
            first_result = sync.sync()

        assert first_result.errors == 1

        # Second sync must index fragile.py as NEW (not see it as unchanged).
        second_result = sync.sync()
        new_file_names = [
            d["file"] for d in second_result.details if d.get("considered") == "indexed"
        ]
        assert any("fragile.py" in f for f in new_file_names), (
            f"fragile.py must be re-indexed as new on second sync; got {new_file_names}"
        )


class TestFailedFileCleanup:
    """Issue #886: both failed indexing paths remove partial FTS-backed rows."""

    @staticmethod
    def _cache_and_connection(fts5_available: bool):
        from unittest.mock import MagicMock

        conn = sqlite3.connect(":memory:")
        for table in ("ast_index", "ast_symbol_rows", "ast_symbols_fts"):
            conn.execute(f"CREATE TABLE {table}(file_path TEXT)")
            conn.execute(f"INSERT INTO {table} VALUES ('src/flaky.py')")
        cache = MagicMock(fts5_available=fts5_available)
        cache.index_file.side_effect = RuntimeError("partial write")
        return cache, conn

    @pytest.mark.parametrize(
        ("fts5_available", "expected_counts"),
        [(True, (0, 0, 0)), (False, (0, 0, 1))],
    )
    def test_new_file_failure_cleans_partial_rows(
        self, fts5_available, expected_counts
    ):
        cache, conn = self._cache_and_connection(fts5_available)
        detail = IncrementalSync(cache)._index_new_file(
            "src/flaky.py", "/repo/src/flaky.py", conn
        )
        counts = tuple(
            conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("ast_index", "ast_symbol_rows", "ast_symbols_fts")
        )
        conn.close()
        assert (detail["status"], counts) == ("error", expected_counts)

    @pytest.mark.parametrize(
        ("fts5_available", "expected_counts"),
        [(True, (0, 0, 0)), (False, (0, 0, 1))],
    )
    def test_modified_file_failure_cleans_partial_rows(
        self, fts5_available, expected_counts
    ):
        cache, conn = self._cache_and_connection(fts5_available)
        detail = IncrementalSync(cache)._reindex_modified(
            "src/flaky.py", "/repo/src/flaky.py", conn
        )
        counts = tuple(
            conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("ast_index", "ast_symbol_rows", "ast_symbols_fts")
        )
        conn.close()
        assert (detail["status"], counts) == ("error", expected_counts)

    @pytest.mark.parametrize("method_name", ["_index_new_file", "_reindex_modified"])
    def test_failure_removes_external_fts_terms_and_docsize(
        self, tmp_path, method_name
    ):
        # PR #1253 thread 3760178975: FTS delete must precede external content.
        from unittest.mock import patch

        source = tmp_path / "flaky.py"
        source.write_text("def residue():\n    return 1\n")
        cache = engine_cache(tmp_path)
        cache.index_file(str(source))
        conn = cache.get_conn()
        sync = IncrementalSync(cache)
        with patch.object(cache, "index_file", side_effect=RuntimeError("partial")):
            detail = getattr(sync, method_name)("flaky.py", str(source), conn)
        residue = conn.execute(
            "SELECT COUNT(*) FROM ast_symbols_fts WHERE ast_symbols_fts MATCH 'residue'"
        ).fetchone()[0]
        docsize = conn.execute(
            "SELECT COUNT(*) FROM ast_symbols_fts_docsize"
        ).fetchone()[0]
        ordinary = conn.execute("SELECT COUNT(*) FROM ast_symbol_rows").fetchone()[0]
        cache.close()

        assert (detail["status"], residue, docsize, ordinary) == ("error", 0, 0, 0)


def test_incremental_sync_accepts_explicit_source_scope(tmp_path):
    first = tmp_path / "a.py"
    first.write_text("a = 1\n")
    scope = make_source_scope_descriptor(
        no_default_excludes=True, certification_max_files=10
    )
    cache = ASTCache(str(tmp_path))
    try:
        result = IncrementalSync(cache).sync(max_files=10, source_scope=scope)
    finally:
        cache.close()

    assert result.new_files == 1


def test_incremental_sync_preserves_snapshot_candidate_order(tmp_path):
    first = tmp_path / "z.py"
    second = tmp_path / "a.py"
    first.write_text("z = 1\n")
    second.write_text("a = 1\n")
    snapshot = _snapshot(tmp_path, first, second)
    cache = engine_cache(tmp_path)
    seen: list[str] = []
    original = cache.index_file

    def record(path: str, language: str | None = None):
        seen.append(os.path.basename(path))
        return original(path, language)

    try:
        with patch.object(cache, "index_file", side_effect=record):
            result = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
            )
    finally:
        cache.close()

    assert result.processed == 2
    assert seen == ["z.py", "a.py"]


def test_incremental_sync_snapshot_error_clears_graph_complete_marker(tmp_path):
    # PR #1172 review 2026-07-27: discovery errors must invalidate an old marker.
    from tree_sitter_analyzer.cache.callgraph_state import mark_call_graph_built

    missing = tmp_path / "missing.py"
    snapshot = IndexCandidateSnapshot(
        project_root=os.path.abspath(tmp_path),
        max_files=10,
        entries=(
            IndexSnapshotEntry(
                abs_path=str(missing),
                rel_path="missing.py",
                language="python",
                decision="error",
                reason="stat failed",
            ),
        ),
        present_paths=frozenset({"missing.py"}),
        discovered=1,
        selected=0,
        excluded=0,
        skipped=0,
        errors=1,
        limited=0,
    )
    cache = engine_cache(tmp_path)
    mark_call_graph_built(cache.get_conn())

    try:
        result = IncrementalSync(cache).sync(
            max_files=10,
            candidate_snapshot=snapshot,
        )
        graph_built = cache.call_graph_built()
    finally:
        cache.close()

    assert result.errors == 0
    assert graph_built is False


def test_incremental_sync_reports_mutation_during_processing(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    snapshot = _snapshot(tmp_path, path)
    cache = engine_cache(tmp_path)
    original = cache.index_file
    callback_details: list[dict] = []

    def index_then_mutate(file_path: str, language: str | None = None):
        indexed = original(file_path, language)
        path.write_text("value = 200\n")
        return indexed

    try:
        with patch.object(cache, "index_file", side_effect=index_then_mutate):
            result = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
                callback=callback_details.append,
            )
    finally:
        cache.close()

    assert result.changed_during_run == 1
    assert result.changed_during_run_files == ["app.py"]
    assert result.processed == 0
    assert result.details == [
        {
            "file": "app.py",
            "considered": "skipped",
            "action": "skipped",
            "status": "skipped",
            "reason": "file changed after candidate snapshot",
        }
    ]
    assert callback_details[-1]["reason"] == "file changed after candidate snapshot"


def test_late_reclassification_preserves_other_file_details(tmp_path):
    # PR #1172 review 2026-07-27: reclassification left duplicate file details.
    first = tmp_path / "a.py"
    second = tmp_path / "b.py"
    first.write_text("a = 1\n")
    second.write_text("b = 1\n")
    snapshot = _snapshot(tmp_path, first, second)
    cache = engine_cache(tmp_path)
    original = cache.index_file

    def mutate_first_after_second(file_path: str, language: str | None = None):
        indexed = original(file_path, language)
        if file_path == str(second):
            first.write_text("a = 200\n")
        return indexed

    try:
        with patch.object(cache, "index_file", side_effect=mutate_first_after_second):
            result = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
            )
    finally:
        cache.close()

    assert result.changed_during_run_files == ["a.py"]
    assert result.details == [
        {
            "file": "b.py",
            "considered": "indexed",
            "action": "indexed",
            "status": "indexed",
        },
        {
            "file": "a.py",
            "considered": "skipped",
            "action": "skipped",
            "status": "skipped",
            "reason": "file changed after candidate snapshot",
        },
    ]


def test_incremental_sync_rolls_back_mutation_during_processing(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("import os\n\ndef before():\n    return os.getcwd()\n")
    snapshot = _snapshot(tmp_path, path)
    cache = engine_cache(tmp_path)
    original = cache.index_file

    def index_then_mutate(file_path: str, language: str | None = None):
        indexed = original(file_path, language)
        path.write_text("def after():\n    return 2\n")
        return indexed

    try:
        with patch.object(cache, "index_file", side_effect=index_then_mutate):
            IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
            )
        conn = cache.get_conn()
        counts = {
            table: conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE file_path = ?",
                ("app.py",),
            ).fetchone()[0]
            for table in (
                "ast_index",
                "ast_symbol_rows",
                "ast_symbols_fts",
                "ast_imports",
                "ast_symbol_activation",
                "edges",
            )
        }
    finally:
        cache.close()

    assert counts == {
        "ast_index": 0,
        "ast_symbol_rows": 0,
        "ast_symbols_fts": 0,
        "ast_imports": 0,
        "ast_symbol_activation": 0,
        "edges": 0,
    }


def test_incremental_sync_detects_late_mutation_without_callback(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    snapshot = _snapshot(tmp_path, path)
    cache = engine_cache(tmp_path)
    original = cache.index_file

    def index_then_mutate(file_path: str, language: str | None = None):
        indexed = original(file_path, language)
        path.write_text("value = 200\n")
        return indexed

    try:
        with patch.object(cache, "index_file", side_effect=index_then_mutate):
            result = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
            )
    finally:
        cache.close()

    assert result.changed_during_run_files == ["app.py"]


def test_incremental_sync_reports_preexisting_snapshot_change_to_callback(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    snapshot = _snapshot(tmp_path, path)
    path.unlink()
    cache = engine_cache(tmp_path)
    callback_details: list[dict] = []

    try:
        result = IncrementalSync(cache).sync(
            max_files=10,
            candidate_snapshot=snapshot,
            callback=callback_details.append,
        )
    finally:
        cache.close()

    assert result.changed_during_run == 1
    assert result.processed == 0
    assert result.deleted_files == 1
    assert callback_details == [
        {
            "file": "app.py",
            "considered": "deleted",
            "action": "deleted",
        }
    ]


def test_preexisting_snapshot_modification_is_only_reported_as_skipped(tmp_path):
    # PR #1253 review 3754914626: selected mutations are not scope deletions.
    path = tmp_path / "app.py"
    path.write_text("import os\n\ndef before():\n    return os.getcwd()\n")
    cache = engine_cache(tmp_path)
    cache.index_file(str(path))
    snapshot = _snapshot(tmp_path, path)
    path.write_text("def after():\n    return 2\n")
    callback_details: list[dict] = []

    try:
        with (
            patch.object(
                cache,
                "_run_synapse_backfill",
                return_value={"resolved": 0, "errors": 0},
            ) as synapse_backfill,
            patch.object(
                cache,
                "_run_unresolved_refs_backfill",
                return_value={"resolved": 0, "errors": 0},
            ) as refs_backfill,
        ):
            result = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
                callback=callback_details.append,
            )
        conn = cache.get_conn()
        counts = {
            table: conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE file_path = ?",
                ("app.py",),
            ).fetchone()[0]
            for table in (
                "ast_index",
                "ast_symbol_rows",
                "ast_symbols_fts",
                "ast_imports",
                "ast_symbol_activation",
                "edges",
            )
        }
    finally:
        cache.close()

    expected_detail = {
        "file": "app.py",
        "considered": "skipped",
        "action": "skipped",
        "status": "skipped",
        "reason": "file changed after candidate snapshot",
    }
    assert (
        result.deleted_files,
        result.details,
        callback_details,
        synapse_backfill.call_count,
        refs_backfill.call_count,
    ) == (0, [expected_detail], [expected_detail], 1, 1)
    assert counts == {
        "ast_index": 0,
        "ast_symbol_rows": 0,
        "ast_symbols_fts": 0,
        "ast_imports": 0,
        "ast_symbol_activation": 0,
        "edges": 0,
    }


def test_candidate_snapshot_prunes_cached_row_outside_selected_scope(tmp_path):
    # PR #1253 review 3754914626: genuine out-of-scope rows remain deletions.
    selected = tmp_path / "selected.py"
    outside = tmp_path / "outside.py"
    selected.write_text("selected = True\n")
    outside.write_text("outside = True\n")
    cache = engine_cache(tmp_path)
    cache.index_file(str(selected))
    cache.index_file(str(outside))
    snapshot = _snapshot(tmp_path, selected)

    try:
        result = IncrementalSync(cache).sync(
            max_files=10,
            candidate_snapshot=snapshot,
        )
        remaining = cache.lookup(str(outside))
    finally:
        cache.close()

    assert (result.deleted_files, remaining) == (1, None)


def test_preexisting_snapshot_deletion_runs_backfills_and_restores_marker(tmp_path):
    # PR #1253 review 3755143808: an unlinked selected path is a deletion.
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    cache = engine_cache(tmp_path)
    cache.index_file(str(path))
    mirror = tmp_path / ".ast-cache" / "knowledge-graph.lbug"
    mirror.write_text("stale mirror", encoding="utf-8")
    snapshot = _snapshot(tmp_path, path)
    path.unlink()
    callback_details: list[dict] = []

    try:
        with (
            patch.object(
                cache,
                "_run_synapse_backfill",
                return_value={"resolved": 0, "errors": 0},
            ) as synapse_backfill,
            patch.object(
                cache,
                "_run_unresolved_refs_backfill",
                return_value={"resolved": 0, "errors": 0},
            ) as refs_backfill,
        ):
            result = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
                callback=callback_details.append,
            )
        cached = cache.lookup(str(path))
        graph_built = cache.call_graph_built()
        mirror_exists = mirror.exists()
    finally:
        cache.close()

    expected_detail = {
        "file": "app.py",
        "considered": "deleted",
        "action": "deleted",
    }
    assert (
        result.deleted_files,
        result.details,
        callback_details,
        synapse_backfill.call_count,
        refs_backfill.call_count,
        cached,
        graph_built,
        result.to_dict()["completeness"],
        mirror_exists,
    ) == (
        1,
        [expected_detail],
        [expected_detail],
        1,
        1,
        None,
        False,
        "incomplete",
        False,
    )


def test_deletion_mirror_cleanup_failure_rejects_certification(tmp_path, monkeypatch):
    # Codex review 3764611251: stale deleted nodes must fail the certified epoch.
    import tree_sitter_analyzer.cache.indexer as indexer

    path = tmp_path / "app.py"
    path.write_text("value = 1\n", encoding="utf-8")
    cache = engine_cache(tmp_path)
    cache.index_file(str(path))
    path.unlink()
    snapshot = _snapshot(tmp_path)
    monkeypatch.setattr(
        indexer,
        "_invalidate_ladybug",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("cleanup denied")),
    )
    try:
        result = IncrementalSync(cache).sync(max_files=10, candidate_snapshot=snapshot)
        remaining = cache.lookup(str(path))
        manifest_count = (
            cache.get_conn()
            .execute("SELECT COUNT(*) FROM ast_index_snapshot_manifest")
            .fetchone()[0]
        )
    finally:
        cache.close()
    assert (
        result.deleted_files,
        result.errors,
        result.to_dict()["completeness"],
        result.details,
        remaining,
        manifest_count,
    ) == (
        1,
        1,
        "incomplete",
        [
            {
                "file": "",
                "status": "error",
                "reason": "LADYBUG_MIRROR_INVALIDATION_FAILED",
                "error_type": "OSError",
                "error_message": "cleanup denied",
            },
            {"file": "app.py", "considered": "deleted", "action": "deleted"},
        ],
        None,
        0,
    )


def test_custom_db_deletion_does_not_mutate_project_mirror(tmp_path, monkeypatch):
    import tree_sitter_analyzer.cache.indexer as indexer

    project = tmp_path / "project"
    project.mkdir()
    path = project / "app.py"
    path.write_text("value = 1\n", encoding="utf-8")
    cache = ASTCache(str(project), db_path=str(tmp_path / "external" / "index.db"))
    cache.index_file(str(path))
    mirror = project / ".ast-cache" / "knowledge-graph.lbug"
    mirror.parent.mkdir()
    mirror.write_text("other owner", encoding="utf-8")
    path.unlink()
    snapshot = _snapshot(project)
    monkeypatch.setattr(
        indexer,
        "_invalidate_ladybug",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("must not run")),
    )
    try:
        result = IncrementalSync(cache).sync(max_files=10, candidate_snapshot=snapshot)
    finally:
        cache.close()
    assert (
        result.deleted_files,
        result.errors,
        result.to_dict()["completeness"],
        mirror.read_text(encoding="utf-8"),
    ) == (1, 0, "complete", "other owner")


def test_preexisting_snapshot_mutation_removes_ladybug_mirror(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    cache = engine_cache(tmp_path)
    cache.index_file(str(path))
    snapshot = _snapshot(tmp_path, path)
    mirror = tmp_path / ".ast-cache" / "knowledge-graph.lbug"
    mirror.write_text("stale")
    path.write_text("value = 200\n")

    try:
        IncrementalSync(cache).sync(
            max_files=10,
            candidate_snapshot=snapshot,
        )
        mirror_exists = mirror.exists()
    finally:
        cache.close()

    assert mirror_exists is False


def test_incremental_sync_rejects_snapshot_root_mismatch(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    snapshot = _snapshot(tmp_path, path)
    other = tmp_path / "other"
    other.mkdir()
    other_cache = ASTCache(str(other))

    try:
        with pytest.raises(ValueError, match="different project root"):
            IncrementalSync(other_cache)._scan_disk_files(
                10,
                candidate_snapshot=snapshot,
            )
    finally:
        other_cache.close()


def test_incremental_sync_rejects_snapshot_limit_mismatch(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    snapshot = _snapshot(tmp_path, path)
    cache = ASTCache(str(tmp_path))

    try:
        with pytest.raises(ValueError, match="different max_files"):
            IncrementalSync(cache)._scan_disk_files(
                11,
                candidate_snapshot=snapshot,
            )
    finally:
        cache.close()


def test_incremental_sync_rejects_selected_entry_without_fingerprint(tmp_path):
    snapshot = IndexCandidateSnapshot(
        project_root=os.path.abspath(tmp_path),
        max_files=10,
        entries=(
            IndexSnapshotEntry(
                abs_path=str(tmp_path / "bad.py"),
                rel_path="bad.py",
                language="python",
                decision="selected",
            ),
        ),
        present_paths=frozenset({"bad.py"}),
        discovered=1,
        selected=1,
        excluded=0,
        skipped=0,
        errors=0,
        limited=0,
    )
    cache = ASTCache(str(tmp_path))

    try:
        with pytest.raises(ValueError, match="lacks fingerprint"):
            IncrementalSync(cache)._scan_disk_files(
                10,
                candidate_snapshot=snapshot,
            )
    finally:
        cache.close()


def test_incremental_sync_ignores_file_that_disappears_during_live_scan(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    cache = ASTCache(str(tmp_path))

    try:
        with (
            patch(
                "tree_sitter_analyzer.incremental_sync._walk_source_files",
                return_value=iter((str(path),)),
            ),
            patch(
                "tree_sitter_analyzer.incremental_sync.os.stat",
                side_effect=OSError("file disappeared"),
            ),
        ):
            disk_files, present_paths, truncated, changed = IncrementalSync(
                cache
            )._scan_disk_files(10)
    finally:
        cache.close()

    assert disk_files == {}
    assert present_paths == {"app.py"}
    assert truncated is False
    assert changed == []


def test_late_new_file_mutation_rolls_back_new_counter(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    snapshot = _snapshot(tmp_path, path)
    cache = engine_cache(tmp_path)
    original = cache.index_file

    def index_then_mutate(file_path: str, language: str | None = None):
        indexed = original(file_path, language)
        path.write_text("value = 200\n")
        return indexed

    try:
        with patch.object(cache, "index_file", side_effect=index_then_mutate):
            result = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
            )
    finally:
        cache.close()

    assert result.new_files == 0


def test_late_disappearance_reclassifies_index_error_as_snapshot_change(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    snapshot = _snapshot(tmp_path, path)
    cache = engine_cache(tmp_path)
    original = cache.index_file

    def disappear_before_index(file_path: str, language: str | None = None):
        path.unlink()
        return original(file_path, language)

    try:
        with patch.object(cache, "index_file", side_effect=disappear_before_index):
            result = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
            )
    finally:
        cache.close()

    assert result.errors == 0
    assert result.new_files == 0
    assert result.deleted_files == 1
    assert result.changed_during_run_files == ["app.py"]
    assert result.details == [
        {
            "file": "app.py",
            "considered": "deleted",
            "action": "deleted",
        }
    ]


def test_late_updated_file_mutation_rolls_back_updated_counter(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    cache = engine_cache(tmp_path)
    cache.index_file(str(path))
    path.write_text("value = 2\n")
    snapshot = _snapshot(tmp_path, path)
    original = cache.index_file

    def index_then_mutate(file_path: str, language: str | None = None):
        indexed = original(file_path, language)
        path.write_text("value = 300\n")
        return indexed

    try:
        with patch.object(cache, "index_file", side_effect=index_then_mutate):
            result = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=snapshot,
            )
    finally:
        cache.close()

    assert result.updated_files == 0


def test_late_unchanged_file_mutation_rolls_back_unchanged_counter(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    cache = engine_cache(tmp_path)
    cache.index_file(str(path))
    snapshot = _snapshot(tmp_path, path)

    def unchanged_then_mutate(*_args):
        path.write_text("value = 200\n")
        return False

    try:
        sync = IncrementalSync(cache)
        with patch.object(sync, "_file_changed", side_effect=unchanged_then_mutate):
            result = sync.sync(
                max_files=10,
                candidate_snapshot=snapshot,
            )
    finally:
        cache.close()

    assert result.unchanged_files == 0


def test_late_mutation_unresolves_edges_from_other_files(tmp_path):
    target = tmp_path / "target.py"
    caller = tmp_path / "caller.py"
    target.write_text("def target():\n    return 1\n")
    caller.write_text(
        "from target import target\n\ndef caller():\n    return target()\n"
    )
    cache = engine_cache(tmp_path)
    cache.index_project(workers=0)
    snapshot = _snapshot(tmp_path, target, caller)
    sync = IncrementalSync(cache)
    real_file_changed = sync._file_changed
    conn = cache.get_conn()
    before = conn.execute(
        "SELECT callee_resolved_file FROM edges "
        "WHERE kind = 'calls' AND file_path = 'caller.py' "
        "AND callee_name = 'target'"
    ).fetchone()

    def unchanged_then_mutate(disk_info, indexed_info, rel_path):
        if rel_path == "target.py":
            target.write_text("def target():\n    return 200\n")
            return False
        return real_file_changed(disk_info, indexed_info, rel_path)

    try:
        with patch.object(sync, "_file_changed", side_effect=unchanged_then_mutate):
            sync.sync(max_files=10, candidate_snapshot=snapshot)
        after = conn.execute(
            "SELECT callee_resolution, callee_resolved_file, "
            "callee_symbol_id, metadata FROM edges "
            "WHERE kind = 'calls' AND file_path = 'caller.py' "
            "AND callee_name = 'target'"
        ).fetchone()
    finally:
        cache.close()

    metadata = json.loads(after["metadata"])
    assert (
        before["callee_resolved_file"],
        after["callee_resolution"],
        after["callee_resolved_file"],
        after["callee_symbol_id"],
        # #1671 / #1993：撤销后的元数据与新提取的未解析边同形。
        # 解析键和列上已有的默认值都不进 JSON。
        metadata.get("callee_resolution", "absent"),
        metadata.get("callee_resolved_file", "absent"),
        metadata.get("callee_symbol_id", "absent"),
    ) == ("target.py", "external", "", None, "absent", "absent", "absent")


def test_new_file_cleanup_failure_preserves_original_index_error():
    # Issue #886: failed best-effort cleanup cannot replace the parse failure.
    class FailingCache:
        fts5_available = False

        @staticmethod
        def index_file(_path):
            raise RuntimeError("parse failed")

    class FailingConnection:
        @staticmethod
        def execute(*_args):
            raise sqlite3.OperationalError("cleanup failed")

    result = IncrementalSync(FailingCache())._index_new_file(
        "app.py",
        "/workspace/app.py",
        FailingConnection(),  # type: ignore[arg-type]
    )

    assert (result["status"], result["error_message"]) == ("error", "parse failed")


def test_modified_file_cleanup_failure_preserves_original_index_error():
    # Issue #886: modified-file cleanup has the same best-effort contract.
    class FailingCache:
        fts5_available = False

        @staticmethod
        def invalidate(_path):
            return None

        @staticmethod
        def index_file(_path):
            raise RuntimeError("parse failed")

    class FailingConnection:
        @staticmethod
        def execute(*_args):
            raise sqlite3.OperationalError("cleanup failed")

    result = IncrementalSync(FailingCache())._reindex_modified(
        "app.py",
        "/workspace/app.py",
        FailingConnection(),  # type: ignore[arg-type]
    )

    assert (result["status"], result["error_message"]) == ("error", "parse failed")


@requires_posix_fd
def test_incremental_stamp_failure_does_not_delete_manifest(tmp_path):
    # PR #1253 review 3755736546: the stamper exclusively owns failed-epoch cleanup.
    import tree_sitter_analyzer.index_snapshot_schema as schema

    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    cache = engine_cache(tmp_path)
    cache.index_project(workers=0)
    snapshot = _snapshot(tmp_path, path)
    schema.stamp_full_index_manifest(cache.get_conn(), str(tmp_path))
    before = (
        cache.get_conn()
        .execute("SELECT index_fingerprint FROM ast_index_snapshot_manifest")
        .fetchone()[0]
    )

    try:
        with patch.object(
            schema,
            "stamp_full_index_manifest",
            side_effect=RuntimeError("busy"),
        ) as stamp:
            result = IncrementalSync(cache).sync(
                max_files=10, candidate_snapshot=snapshot
            )
        after = (
            cache.get_conn()
            .execute("SELECT index_fingerprint FROM ast_index_snapshot_manifest")
            .fetchone()[0]
        )
        graph_built = cache.call_graph_built()
    finally:
        cache.close()

    assert (
        stamp.call_count,
        after,
        result.errors,
        result.manifest_certification_failed,
        result.scope_complete,
        result.details[-1]["reason"],
        graph_built,
    ) == (
        1,
        before,
        1,
        True,
        False,
        "INDEX_MANIFEST_CERTIFICATION_FAILED",
        False,
    )


def test_marker_certification_failure_is_one_incomplete_backfill(tmp_path):
    # PR #1253 review 3761093585: every marker failure must fail closed once.
    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    cache = ASTCache(str(tmp_path))
    try:
        with patch(
            "tree_sitter_analyzer.cache.callgraph_state.mark_call_graph_built_strict",
            side_effect=RuntimeError("marker unavailable"),
        ):
            result = IncrementalSync(cache).sync()
        manifest_count = (
            cache.get_conn()
            .execute("SELECT count(*) FROM ast_index_snapshot_manifest")
            .fetchone()[0]
        )
    finally:
        cache.close()

    assert (
        result.backfill_errors,
        result.errors,
        result.scope_complete,
        result.details[-1]["reason"],
        manifest_count,
    ) == (1, 0, False, "CALL_GRAPH_MARKER_CERTIFICATION_FAILED", 0)


@requires_posix_fd
def test_incremental_scan_rejects_invalid_materialized_snapshot(tmp_path):
    # PR #1253: a frozen path alone cannot authorize incremental replay.
    from tree_sitter_analyzer.indexing_candidate_materialization import (
        release_index_candidate_snapshot,
    )

    path = tmp_path / "app.py"
    path.write_text("value = 1\n", encoding="utf-8")
    snapshot = build_index_candidate_snapshot(
        str(tmp_path),
        max_files=10,
        exclude_patterns=frozenset(),
        walk_fn=lambda _root: (str(path),),
        language_fn=_python_language,
        materialize=True,
    )
    tampered = replace(
        snapshot,
        entries=(
            replace(
                snapshot.selected_entries[0], frozen_path=str(tmp_path / "missing")
            ),
        ),
    )
    cache = ASTCache(str(tmp_path))
    try:
        with pytest.raises(ValueError, match="INDEX_CANDIDATE_FROZEN_EVIDENCE_INVALID"):
            IncrementalSync(cache)._scan_disk_files(
                10, frozenset(), candidate_snapshot=tampered
            )
    finally:
        cache.close()
        release_index_candidate_snapshot(snapshot)


@requires_posix_fd
def test_incremental_scan_rejects_changed_materialized_cache_hierarchy(
    tmp_path, monkeypatch
):
    import tree_sitter_analyzer.indexing_candidate_materialization as materialization
    from tree_sitter_analyzer.indexing_candidate_materialization import (
        release_index_candidate_snapshot,
    )

    path = tmp_path / "app.py"
    path.write_text("value = 1\n", encoding="utf-8")
    snapshot = build_index_candidate_snapshot(
        str(tmp_path),
        max_files=10,
        exclude_patterns=frozenset(),
        walk_fn=lambda _root: (str(path),),
        language_fn=_python_language,
        materialize=True,
    )
    cache = ASTCache(str(tmp_path))
    monkeypatch.setattr(
        materialization, "index_candidate_cache_hierarchy_is_current", lambda *_a: False
    )
    try:
        with pytest.raises(ValueError, match="INDEX_CACHE_HIERARCHY_CHANGED"):
            IncrementalSync(cache)._scan_disk_files(
                10, frozenset(), candidate_snapshot=snapshot
            )
    finally:
        cache.close()
        release_index_candidate_snapshot(snapshot)


@requires_posix_fd
def test_frozen_incremental_read_gets_fresh_per_file_deadline(tmp_path, monkeypatch):
    # PR #1253 thread 3763790625: capture age cannot expire a later repair read.
    import tree_sitter_analyzer.incremental_sync as sync_module

    path = tmp_path / "app.py"
    path.write_text("value = 1\n")
    snapshot = build_index_candidate_snapshot(
        str(tmp_path),
        max_files=10,
        exclude_patterns=frozenset(),
        walk_fn=lambda _root: (str(path),),
        language_fn=_python_language,
        materialize=True,
    )
    observed = []
    cache = ASTCache(str(tmp_path))
    sync = IncrementalSync(cache)
    info = {
        "abs_path": str(path),
        "source_path": snapshot.selected_entries[0].frozen_path,
        "language": "python",
        "fingerprint": snapshot.selected_entries[0].fingerprint,
        "frozen_identity": snapshot.selected_entries[0].frozen_identity,
    }
    monkeypatch.setattr(sync_module.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(
        cache,
        "index_file",
        lambda *_args, **kwargs: (
            observed.append(kwargs["_frozen_deadline"]) or {"status": "indexed"}
        ),
    )
    try:
        result = sync._index_logical_file(info)
    finally:
        cache.close()
        from tree_sitter_analyzer.indexing_candidate_materialization import (
            release_index_candidate_snapshot,
        )

        release_index_candidate_snapshot(snapshot)

    assert (observed, result) == ([135.0], {"status": "indexed"})


@requires_posix_fd
def test_frozen_incremental_uses_logical_key_and_language(tmp_path):
    # PR #1253 review 3761093594: opaque extensionless evidence is not a cache key.
    from tree_sitter_analyzer.indexing_candidate_materialization import (
        release_index_candidate_snapshot,
    )

    path = tmp_path / "app.py"
    path.write_text("def frozen_symbol():\n    return 1\n")
    snapshot = build_index_candidate_snapshot(
        str(tmp_path),
        max_files=10,
        exclude_patterns=frozenset(),
        walk_fn=lambda _root: (str(path),),
        language_fn=_python_language,
        materialize=True,
    )
    frozen_path = snapshot.selected_entries[0].frozen_path
    assert frozen_path is not None
    path.write_text("def later_live_symbol():\n    return 2\n")
    cache = engine_cache(tmp_path)
    try:
        result = IncrementalSync(cache).sync(
            max_files=10,
            candidate_snapshot=snapshot,
            certify_manifest=False,
        )
        row = (
            cache.get_conn()
            .execute("SELECT file_path, language FROM ast_index")
            .fetchone()
        )
        names = [
            symbol["name"] for symbol in cache.lookup(str(path))["symbols"]["symbols"]
        ]
    finally:
        cache.close()
        release_index_candidate_snapshot(snapshot)

    assert (
        os.path.splitext(frozen_path)[1],
        tuple(row),
        names,
        result.new_files,
    ) == ("", ("app.py", "python"), ["frozen_symbol"], 1)


def test_modified_base_rebuilds_resolved_hierarchy_edge(tmp_path):
    # PR #1172 review 2026-07-27: incremental sync deleted but never rebuilt it.
    base = tmp_path / "base.py"
    child = tmp_path / "child.py"
    base.write_text("class Base:\n    marker = 1\n")
    child.write_text("from base import Base\n\nclass Child(Base):\n    pass\n")
    cache = ASTCache(str(tmp_path))
    cache.index_project(workers=0)
    base.write_text("class Base:\n    marker = 200\n")

    try:
        IncrementalSync(cache).sync()
        from tree_sitter_analyzer.graph.path_ids import decode_node_id

        conn = cache.get_conn()
        targets = [
            decode_node_id(conn, str(row["target_node_id"]))
            for row in conn.execute(
                "SELECT target_node_id FROM edges "
                "WHERE kind = 'extends' AND file_path = 'child.py' "
                "ORDER BY target_node_id"
            ).fetchall()
        ]
    finally:
        cache.close()

    # #1275 (dogfood F4): the resolved edge replaces the generic placeholder,
    # so exactly one EXTENDS edge survives the re-resolution.
    assert targets == ["base.py:Base:1"]


@requires_posix_fd
def test_candidate_hash_detects_equal_size_and_mtime_change(tmp_path):
    # PR #1253 review 3763401195: candidate evidence outranks equal metadata.
    path = tmp_path / "app.py"
    path.write_text("def old():\n    return 1\n")
    original_stat = path.stat()
    cache = ASTCache(str(tmp_path))
    cache.index_file(str(path))
    path.write_text("def new():\n    return 2\n")
    os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    snapshot = _snapshot(tmp_path, path)

    try:
        result = IncrementalSync(cache).sync(
            max_files=10,
            candidate_snapshot=snapshot,
            certify_manifest=False,
        )
        cached_hash = (
            cache.get_conn()
            .execute("SELECT content_hash FROM ast_index WHERE file_path = 'app.py'")
            .fetchone()[0]
        )
    finally:
        cache.close()

    expected_hash = snapshot.selected_entries[0].fingerprint.content_hash
    assert (
        result.updated_files,
        result.unchanged_files,
        cached_hash,
    ) == (1, 0, expected_hash)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_legacy_sync_detects_equal_size_and_mtime_change(tmp_path, newline):
    """无冻结内容摘要时也须核验真实源码；换行格式不能引起重复解析。"""
    # 2026-09-08 实测：等长等 mtime 保存曾复用旧索引和旧语法树。
    path = tmp_path / "app.py"
    path.write_bytes(f"def old():{newline}    return 1{newline}".encode())
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_file(str(path))
        before = path.stat()
        path.write_bytes(f"def new():{newline}    return 2{newline}".encode())
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        result = IncrementalSync(cache).sync()
        names = cache.get_conn().execute("SELECT name FROM ast_symbol_rows").fetchall()
        assert (
            result.updated_files,
            result.unchanged_files,
            [row[0] for row in names],
        ) == (1, 0, ["new"])
        repeated = IncrementalSync(cache).sync()
        assert (repeated.updated_files, repeated.unchanged_files) == (0, 1)
    finally:
        cache.close()


def test_file_changed_fails_closed_when_rehash_becomes_unreadable(
    tmp_path, monkeypatch
):
    # PR #1253: a metadata change plus read failure cannot be treated as cached.
    import tree_sitter_analyzer.incremental_sync_support as sync_support
    from tree_sitter_analyzer.incremental_sync import IncrementalSync

    source = tmp_path / "sample.py"
    source.write_text("x = 1\n")
    monkeypatch.setattr(
        sync_support,
        "file_content_hash",
        lambda _path: (_ for _ in ()).throw(PermissionError()),
    )
    changed = IncrementalSync(object())._file_changed(
        {"file_size": 6, "mtime_ns": 2, "abs_path": str(source)},
        {"file_size": 6, "mtime_ns": 1, "content_hash": "old"},
        "sample.py",
    )

    assert changed is True


def test_transactional_deleted_scope_failure_rolls_back(monkeypatch):
    # PR #1253: a failed stale-row deletion cannot commit a partial prune.
    from types import SimpleNamespace

    import tree_sitter_analyzer.cache.write as cache_write
    from tree_sitter_analyzer.incremental_sync import IncrementalSync, SyncResult

    conn = sqlite3.connect(":memory:")
    cache = SimpleNamespace(
        get_conn=lambda: conn,
        fts5_available=False,
    )
    monkeypatch.setattr(
        cache_write,
        "discard_file_rows",
        lambda *_args: (_ for _ in ()).throw(sqlite3.OperationalError("delete failed")),
    )

    with pytest.raises(sqlite3.OperationalError, match="delete failed"):
        IncrementalSync(cache)._invalidate_deleted_files(
            {"stale.py"}, SyncResult(), None
        )
    transaction_open = conn.in_transaction
    conn.close()

    assert transaction_open is False


def test_windows_scan_normalizes_only_platform_separators(sync, project, monkeypatch):
    # PR #1253 review thread 1266: sync inventory uses Windows slash canonicalization.
    import tree_sitter_analyzer.incremental_sync as sync_module

    source = project / "src" / "main.py"
    from types import SimpleNamespace

    monkeypatch.setattr(
        sync_module,
        "os",
        SimpleNamespace(
            name="nt",
            path=SimpleNamespace(relpath=lambda *_args: "src\\main.py"),
            stat=os.stat,
        ),
    )
    monkeypatch.setattr(sync_module, "_walk_source_files", lambda _root: (str(source),))
    disk_files, present, truncated, changed = sync._scan_disk_files(10, frozenset())

    assert (set(disk_files), present, truncated, changed) == (
        {"src/main.py"},
        {"src/main.py"},
        False,
        [],
    )


def test_windows_change_scan_normalizes_only_platform_separators(
    sync, project, monkeypatch
):
    # PR #1253 review thread 1266: change reporting matches sync path keys.
    import tree_sitter_analyzer.incremental_sync as sync_module

    source = project / "src" / "main.py"
    from types import SimpleNamespace

    monkeypatch.setattr(
        sync_module,
        "os",
        SimpleNamespace(
            name="nt",
            path=SimpleNamespace(relpath=lambda *_args: "src\\main.py"),
            stat=os.stat,
        ),
    )
    monkeypatch.setattr(sync_module, "_walk_source_files", lambda _root: (str(source),))

    assert sync.get_changes()["new"] == ["src/main.py"]


def test_get_changes_normalizes_windows_relative_paths(monkeypatch, tmp_path):
    # PR #1253: platform spelling is normalized before set classification.
    import tree_sitter_analyzer.incremental_sync_support as support

    source = tmp_path / "sample.py"
    source.write_text("value = 1\n")
    cache = ASTCache(str(tmp_path))
    try:
        monkeypatch.setattr(support.os, "name", "nt")
        changes = support.get_changes(
            cache,
            lambda *_args: False,
            lambda _root: [str(source)],
        )
    finally:
        cache.close()
    assert changes == {
        "new": ["sample.py"],
        "modified": [],
        "deleted": [],
    }


def test_get_changes_ignores_disappeared_walk_entry(tmp_path):
    # PR #1253: a scan race is omitted rather than aborting reconciliation.
    import tree_sitter_analyzer.incremental_sync_support as support

    cache = ASTCache(str(tmp_path))
    try:
        changes = support.get_changes(
            cache,
            lambda *_args: False,
            lambda _root: [str(tmp_path / "disappeared.py")],
        )
    finally:
        cache.close()
    assert changes == {"new": [], "modified": [], "deleted": []}


def test_truncated_unchanged_snapshot_clears_global_certification(tmp_path):
    # PR #1253 thread 3759606798: a cached prefix cannot retain global evidence.
    from tree_sitter_analyzer.cache.callgraph_state import mark_call_graph_built

    first = tmp_path / "a.py"
    second = tmp_path / "b.py"
    first.write_text("a = 1\n")
    second.write_text("b = 2\n")
    snapshot = build_index_candidate_snapshot(
        str(tmp_path),
        max_files=1,
        exclude_patterns=frozenset(),
        walk_fn=lambda _root: (str(first), str(second)),
        language_fn=_python_language,
    )
    cache = engine_cache(tmp_path)
    cache.index_file(str(first))
    conn = cache.get_conn()
    mark_call_graph_built(conn)
    conn.execute(
        "INSERT INTO ast_index_snapshot_manifest VALUES (1, ?, ?, ?, 1, '{}', 2)",
        (os.path.realpath(tmp_path), "sha256:" + "1" * 64, "sha256:" + "2" * 64),
    )
    conn.commit()

    result = IncrementalSync(cache).sync(max_files=1, candidate_snapshot=snapshot)
    evidence = conn.execute(
        "SELECT COUNT(*) FROM ast_index_snapshot_manifest"
    ).fetchone()[0]
    graph_built = cache.call_graph_built()
    cache.close()

    assert (
        result.unchanged_files,
        result.new_files,
        result.truncated_by_max_files,
        result.to_dict()["completeness"],
        evidence,
        graph_built,
    ) == (1, 0, True, "incomplete", 0, False)


@pytest.mark.parametrize("operation", ["cached", "update", "delete", "reset"])
def test_real_file_certification_lifecycle(tmp_path, operation):
    # PR #1350：从真实 index_file 行出发，验证缓存、替换、删除和重新认证的持久状态。
    path = tmp_path / "app.py"
    path.write_text("def original(): return 1\n", encoding="utf-8")
    cache = engine_cache(tmp_path)
    try:
        with patch("time.time", return_value=1000):
            assert cache.index_file(str(path))["status"] == "indexed"
        conn = cache.get_conn()
        assert [
            tuple(r)
            for r in conn.execute("SELECT file_path, certified_at FROM ast_index")
        ] == [("app.py", 1000)]
        with patch("time.time", return_value=2000):
            if operation == "update":
                path.write_text("def replacement(): return 22\n", encoding="utf-8")
                assert cache.index_file(str(path))["status"] == "indexed"
            elif operation == "delete":
                path.unlink()
                result = IncrementalSync(cache).sync(
                    max_files=10, candidate_snapshot=_snapshot(tmp_path)
                )
                assert result.deleted_files == 1
            elif operation == "reset":
                conn.execute("UPDATE ast_index SET certified_at=NULL")
                conn.commit()
                result = IncrementalSync(cache).sync(
                    max_files=10, candidate_snapshot=_snapshot(tmp_path, path)
                )
                assert (result.unchanged_files, result.errors) == (1, 0)
            else:
                assert cache.index_file(str(path))["status"] == "cached"
        expected = (
            []
            if operation == "delete"
            else [("app.py", 1000 if operation == "cached" else 2000)]
        )
        assert [
            tuple(r)
            for r in conn.execute("SELECT file_path, certified_at FROM ast_index")
        ] == expected
        assert [r[0] for r in conn.execute("SELECT name FROM ast_symbol_rows")] == (
            []
            if operation == "delete"
            else ["replacement" if operation == "update" else "original"]
        )
        assert conn.in_transaction is False
    finally:
        cache.close()


def test_certification_write_denial_cannot_report_complete(tmp_path):
    # PR #1350：真实 SQLite 拒绝认证字段更新时，必须撤销全局认证并报告错误。
    path = tmp_path / "app.py"
    path.write_text("def original(): return 1\n", encoding="utf-8")
    cache = engine_cache(tmp_path)
    try:
        cache.index_file(str(path))
        conn = cache.get_conn()
        conn.execute("UPDATE ast_index SET certified_at=NULL")
        conn.commit()
        denied = []

        def authorize(action, table, column, _database, _trigger):
            if action == sqlite3.SQLITE_UPDATE and (table, column) == (
                "ast_index",
                "certified_at",
            ):
                denied.append((table, column))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorize)
        try:
            result = IncrementalSync(cache).sync(
                max_files=10, candidate_snapshot=_snapshot(tmp_path, path)
            )
        finally:
            # 2026-09-09: Python 3.10 不支持用 None 撤销授权回调，恢复明确允许。
            conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        assert denied == [("ast_index", "certified_at")]
        assert (
            result.errors,
            result.to_dict()["completeness"],
            cache.call_graph_built(),
        ) == (1, "incomplete", False)
        assert [d["reason"] for d in result.details if d.get("status") == "error"] == [
            "FILE_CERTIFICATION_FAILED"
        ]
        assert conn.execute("SELECT certified_at FROM ast_index").fetchone()[0] is None
        assert (
            conn.execute("SELECT COUNT(*) FROM ast_index_snapshot_manifest").fetchone()[
                0
            ]
            == 0
        )
        assert conn.in_transaction is False
    finally:
        cache.close()


def test_failed_file_write_rolls_back_its_certification_only(tmp_path):
    # PR #1350：在真实边写入处 ABORT，失败文件的行和认证必须消失，邻居仍可认证。
    good, bad = tmp_path / "good.py", tmp_path / "bad.py"
    good.write_text("def good(): return 1\n", encoding="utf-8")
    bad.write_text("def old_bad(): return 1\n", encoding="utf-8")
    cache = engine_cache(tmp_path)
    try:
        cache.index_file(str(good))
        cache.index_file(str(bad))
        conn = cache.get_conn()
        conn.execute(
            "CREATE TRIGGER deny_bad_edges BEFORE INSERT ON edges WHEN NEW.file_path='bad.py' BEGIN SELECT RAISE(ABORT, 'edge write denied'); END"
        )
        conn.commit()
        # #1718：未变的邻居保留原认证时间（只有新增/更新/NULL 文件盖本轮时间）。
        good_certified = conn.execute(
            "SELECT certified_at FROM ast_index WHERE file_path='good.py'"
        ).fetchone()[0]
        assert good_certified is not None
        bad.write_text("def replacement_bad(): return good()\n", encoding="utf-8")
        with patch("time.time", return_value=2000):
            result = IncrementalSync(cache).sync(
                max_files=10, candidate_snapshot=_snapshot(tmp_path, good, bad)
            )
        assert (
            result.errors,
            result.to_dict()["completeness"],
            cache.call_graph_built(),
        ) == (1, "incomplete", False)
        assert [
            (d["file"], d["error_type"], d["error_message"])
            for d in result.details
            if d["status"] == "error"
        ] == [("bad.py", "IntegrityError", "edge write denied")]
        assert [
            tuple(r)
            for r in conn.execute("SELECT file_path, certified_at FROM ast_index")
        ] == [("good.py", good_certified)]
        for table in ("ast_symbol_rows", "ast_symbol_projection_state", "edges"):
            assert (
                conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE file_path='bad.py'"
                ).fetchone()[0]
                == 0
            )
        assert conn.in_transaction is False
    finally:
        cache.close()


def test_late_source_mutation_resets_certification_through_sync(tmp_path):
    # PR #1350：公开 callback 中的真实源变化必须撤销该文件，而非只修改测试自造 SQL。
    good, bad = tmp_path / "good.py", tmp_path / "bad.py"
    good.write_text("def good(): return 1\n", encoding="utf-8")
    bad.write_text("def original(): return 1\n", encoding="utf-8")
    cache = engine_cache(tmp_path)
    try:
        cache.index_file(str(good))
        cache.index_file(str(bad))
        bad.write_text("def updated(): return 22\n", encoding="utf-8")
        # #1718：未变的邻居保留原认证时间。
        good_certified = (
            cache.get_conn()
            .execute("SELECT certified_at FROM ast_index WHERE file_path='good.py'")
            .fetchone()[0]
        )
        assert good_certified is not None

        def mutate(detail):
            if detail["file"] == "bad.py" and detail["status"] == "indexed":
                bad.write_text("def newer(): return 333\n", encoding="utf-8")

        with patch("time.time", return_value=2000):
            result = IncrementalSync(cache).sync(
                max_files=10,
                candidate_snapshot=_snapshot(tmp_path, good, bad),
                callback=mutate,
            )
        conn = cache.get_conn()
        assert (
            result.changed_during_run_files,
            result.errors,
            cache.call_graph_built(),
        ) == (["bad.py"], 0, False)
        assert result.to_dict()["completeness"] == "incomplete"
        assert [
            tuple(r)
            for r in conn.execute("SELECT file_path, certified_at FROM ast_index")
        ] == [("good.py", good_certified)]
        assert (
            conn.execute("SELECT COUNT(*) FROM ast_index_snapshot_manifest").fetchone()[
                0
            ]
            == 0
        )
        assert conn.in_transaction is False
    finally:
        cache.close()


@pytest.mark.parametrize("truncated", [False, True])
def test_failed_file_certification_reset_denial_rolls_back(tmp_path, truncated):
    # PR #1350：真实文件写失败后，撤销 reset 权限必须报告失败，不能遗留未提交事务。
    good, bad, unseen = (
        tmp_path / name for name in ("a_good.py", "b_bad.py", "z_unseen.py")
    )
    good.write_text("def good(): return 1\n", encoding="utf-8")
    cache = engine_cache(tmp_path)
    try:
        with patch("time.time", return_value=1000):
            cache.index_file(str(good))
        bad.write_text("def bad(): return 2\n", encoding="utf-8")
        if truncated:
            unseen.write_text("def unseen(): return 3\n", encoding="utf-8")
        conn = cache.get_conn()
        conn.execute(
            "CREATE TEMP TRIGGER fail_bad_symbol BEFORE INSERT ON ast_symbol_rows WHEN NEW.file_path='b_bad.py' BEGIN SELECT abs(-9223372036854775808); END"
        )
        conn.commit()
        updates = []

        def authorize(action, table, column, _database, _trigger):
            if action == sqlite3.SQLITE_UPDATE and (table, column) == (
                "ast_index",
                "certified_at",
            ):
                updates.append((table, column))
                if len(updates) == 3:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        snapshot = build_index_candidate_snapshot(
            str(tmp_path),
            max_files=2,
            exclude_patterns=frozenset(),
            walk_fn=lambda _: map(
                str, [good, bad, unseen] if truncated else [good, bad]
            ),
            language_fn=_python_language,
        )
        conn.set_authorizer(authorize)
        try:
            with (
                patch("time.time", return_value=2000),
                pytest.raises(sqlite3.DatabaseError, match="not authorized"),
            ):
                IncrementalSync(cache).sync(max_files=2, candidate_snapshot=snapshot)
        finally:
            # 2026-09-09: Python 3.10 不支持用 None 撤销授权回调，恢复明确允许。
            conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        assert len(updates) == 3
        assert conn.in_transaction is False
        assert [
            tuple(r)
            for r in conn.execute("SELECT file_path, certified_at FROM ast_index")
        ] == [("a_good.py", 1000)]  # #1718：未变文件保留原认证时间
        # 完整扫描的 reset 位于提交之后；只回滚当前事务，不撤销已提交的正常邻居。
        assert cache.call_graph_built() is False
    finally:
        cache.close()


def test_encoding_rehash_rejects_source_over_index_byte_limit(tmp_path, monkeypatch):
    """#1405：编码检测不能让增量重哈希越过共享单文件上限。"""
    import tree_sitter_analyzer.indexing_snapshot as snapshot
    from tree_sitter_analyzer.incremental_sync_support import file_content_hash

    path = tmp_path / "app.py"
    path.write_bytes(b"xx")
    monkeypatch.setattr(snapshot, "_INDEX_SOURCE_BYTE_LIMIT", 1)
    with pytest.raises(OSError, match="source exceeds indexing byte limit"):
        file_content_hash(str(path))


def test_unchanged_content_refreshes_indexed_metadata(tmp_path):
    """#1405：纯元数据保存仍更新索引元数据，且不重新解析相同内容。"""
    path = tmp_path / "app.py"
    path.write_text("def saved(): return 1\n", encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    try:
        cache.index_file(str(path))
        before = path.stat()
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        result = IncrementalSync(cache).sync()
        row = (
            cache.get_conn()
            .execute(
                "SELECT mtime_ns, file_size FROM ast_index WHERE file_path = 'app.py'"
            )
            .fetchone()
        )
        assert tuple(row) == (path.stat().st_mtime_ns, path.stat().st_size)
        assert (result.updated_files, result.unchanged_files) == (0, 1)
    finally:
        cache.close()


@requires_posix_fd
@pytest.mark.parametrize("replacement", ["symlink", "fifo", "oversized"])
def test_candidate_unsafe_replacement_invalidates_existing_rows(tmp_path, replacement):
    # #1405：候选拒绝路径后必须清除旧 AST，不能仅撤销认证。
    from tree_sitter_analyzer.file_watcher import FileWatcherDaemon

    path = tmp_path / "a.py"
    path.write_text("def old(): pass\n", encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    watcher = FileWatcherDaemon(cache)
    try:
        assert watcher.trigger_sync()["new_files"] == 1
        path.unlink()
        if replacement == "symlink":
            path.symlink_to(tmp_path / "missing.py")
        elif replacement == "fifo":
            os.mkfifo(path)
        else:
            with path.open("wb") as source:
                source.truncate(64 * 1024 * 1024 + 1)
        result = watcher.trigger_sync()
        assert cache.get_stats()["total_files"] == 0
        assert result["completeness"] == "incomplete"
        assert result["changed_during_run_files"] == ["a.py"]
    finally:
        watcher.stop()
        cache.close()


@requires_posix_fd
@pytest.mark.parametrize("failure", ["unreadable", "deadline"])
def test_transient_candidate_failure_preserves_index_rows(
    tmp_path, monkeypatch, failure
):
    # #1405：暂时无法认证不能当作永久拒绝并删除已有 AST。
    import tree_sitter_analyzer.indexing_snapshot as snapshot_owner
    from tree_sitter_analyzer.file_watcher import FileWatcherDaemon
    from tree_sitter_analyzer.source_oracle import SourceOracleError

    path = tmp_path / "a.py"
    path.write_text("def old(): pass\n", encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    watcher = FileWatcherDaemon(cache)
    try:
        assert watcher.trigger_sync()["new_files"] == 1
        old_row = cache.lookup(str(path))
        path.write_text("def saved(): pass\n", encoding="utf-8")

        def reject(*_args):
            if failure == "deadline":
                raise SourceOracleError("DIFF_SNAPSHOT_TIMEOUT")
            raise OSError("temporarily unreadable")

        with monkeypatch.context() as patcher:
            patcher.setattr(snapshot_owner, "_capture_candidate_fingerprint", reject)
            result = watcher.trigger_sync()
        assert result["completeness"] == "incomplete"
        assert cache.get_stats()["total_files"] == 1
        assert cache.lookup(str(path)) == old_row
        assert result["changed_during_run_files"] == []
        assert watcher.trigger_sync()["updated_files"] == 1
    finally:
        watcher.stop()
        cache.close()


@pytest.mark.parametrize("pause_at", ["capture", "commit"])
@pytest.mark.parametrize("sharing", ["watcher", "cache", "database"])
def test_watcher_serializes_capture_through_index_commit(
    tmp_path, monkeypatch, pause_at, sharing
):
    # #1405：后一个同步不能在前一个提交之前捕获候选，避免旧快照覆盖新索引。
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import tree_sitter_analyzer.indexing_snapshot as snapshot_owner
    from tree_sitter_analyzer.file_watcher import FileWatcherDaemon

    (tmp_path / "a.py").write_text("def saved(): pass\n", encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    watcher = FileWatcherDaemon(cache)
    entered, release, overlap, attempted = (threading.Event() for _ in range(4))
    original = snapshot_owner.build_index_candidate_snapshot
    original_sync = watcher._sync.sync
    second_cache = ASTCache(str(tmp_path)) if sharing == "database" else cache
    second_watcher = (
        watcher if sharing == "watcher" else FileWatcherDaemon(second_cache)
    )

    def capture(*args, **kwargs):
        if entered.is_set():
            overlap.set()
        elif pause_at == "capture":
            entered.set()
            assert release.wait(3)
        return original(*args, **kwargs)

    def commit(*args, **kwargs):
        if pause_at == "commit" and not entered.is_set():
            entered.set()
            assert release.wait(3)
        return original_sync(*args, **kwargs)

    def second_sync():
        attempted.set()
        return second_watcher.trigger_sync()

    monkeypatch.setattr(snapshot_owner, "build_index_candidate_snapshot", capture)
    monkeypatch.setattr(watcher._sync, "sync", commit)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(watcher.trigger_sync)
            try:
                assert entered.wait(3)
                second = pool.submit(second_sync)
                assert attempted.wait(3)
                assert overlap.wait(0.2) is False
            finally:
                release.set()
            # Windows 全量 runner 在并行磁盘负载下曾需要约 15 秒；事件断言仍保留 3 秒死锁门槛。
            assert first.result(timeout=20)["new_files"] == 1
            assert second.result(timeout=20)["unchanged_files"] == 1
        assert cache.get_stats()["total_files"] == 1
    finally:
        release.set()
        watcher.stop()
        second_watcher.stop()
        second_cache.close()
        cache.close()


def test_watcher_stop_retains_active_timer_ownership(tmp_path, monkeypatch):
    # #1405：停止轮询不代表后台写入结束，超时后仍须保留线程所有权。
    import threading

    from tree_sitter_analyzer.file_watcher import FileWatcherDaemon

    cache = ASTCache(str(tmp_path))
    watcher = FileWatcherDaemon(cache, debounce=0)
    entered, release = threading.Event(), threading.Event()

    def sync():
        entered.set()
        assert release.wait(3)
        return {}

    monkeypatch.setattr(watcher, "_perform_sync", sync)
    try:
        watcher._request_sync()
        assert entered.wait(3)
        watcher._request_sync()
        watcher.stop(timeout=0)
        assert watcher.is_running() is True
        watcher.start()
        assert watcher._thread is None
        release.set()
        watcher.stop(timeout=3)
        assert watcher.is_running() is False
        watcher._request_sync()
        assert watcher.is_running() is False
    finally:
        release.set()
        watcher.stop(timeout=3)
        cache.close()


@requires_posix_fd
@pytest.mark.parametrize(
    "failure", ["candidate", "exception", "file_result", "backfill", "manifest"]
)
def test_watcher_retries_transient_capture_without_another_event(
    tmp_path, monkeypatch, failure
):
    # #1405：唯一一次保存通知遇到暂时读失败后，后台必须自行恢复新索引。
    import threading

    import tree_sitter_analyzer.index_snapshot_schema as manifest_owner
    import tree_sitter_analyzer.indexing_snapshot as snapshot_owner
    from tree_sitter_analyzer.file_watcher import FileWatcherDaemon

    path = tmp_path / "a.py"
    path.write_text("def old(): pass\n", encoding="utf-8")
    cache = ASTCache(str(tmp_path))
    recovered = threading.Event()
    results = []

    def on_sync(result):
        results.append(result)
        if result.get("completeness") == "complete":
            recovered.set()

    watcher = FileWatcherDaemon(cache, poll_interval=1, debounce=0, on_sync=on_sync)
    target = {
        "candidate": "_capture_candidate_fingerprint",
        "exception": "build_index_candidate_snapshot",
        "file_result": "index_file",
        "backfill": "backfill_cross_file_edges",
        "manifest": "stamp_full_index_manifest",
    }[failure]
    owner = {
        "file_result": ASTCache,
        "backfill": ASTCache,
        "manifest": manifest_owner,
    }.get(failure, snapshot_owner)
    original = getattr(owner, target)
    attempts = []

    def capture(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            if failure == "file_result":
                return {
                    "file": "a.py",
                    "status": "error",
                    "reason": "temporary read failure",
                }
            if failure == "backfill":
                return {"errors": 1}
            raise OSError("temporarily unreadable")
        return original(*args, **kwargs)

    try:
        assert watcher.trigger_sync()["new_files"] == 1
        path.write_text("def saved(): pass\n", encoding="utf-8")
        monkeypatch.setattr(owner, target, capture)
        watcher._enqueue(str(path))
        assert recovered.wait(4)
        if failure == "exception":
            assert results[0] == {"error": "temporarily unreadable"}
        else:
            assert results[0]["completeness"] == "incomplete"
        assert len(results) == 2
        assert results[-1]["completeness"] == "complete"
        # 失败的私有版本不发布，重试仍从旧版本重新处理该文件。
        assert results[-1]["updated_files"] == 1
        assert [s["name"] for s in cache.lookup(str(path))["symbols"]["symbols"]] == [
            "saved"
        ]
        assert watcher.get_stats()["events_processed"] == 1
    finally:
        watcher.stop(timeout=3)
        cache.close()


def test_watcher_retry_backoff_preserves_pending_file_notification(
    tmp_path, monkeypatch
):
    # #1405：持续故障按上限退避，但不能把已有文件通知推迟到重试间隔。
    from unittest.mock import Mock

    from tree_sitter_analyzer.file_watcher import FileWatcherDaemon

    cache = ASTCache(str(tmp_path))
    watcher = FileWatcherDaemon(cache, debounce=0.2)
    scheduled = []

    def timer(delay, callback):
        scheduled.append((delay, callback))
        return Mock(is_alive=lambda: False)

    monkeypatch.setattr("tree_sitter_analyzer.file_watcher.threading.Timer", timer)
    monkeypatch.setattr(watcher, "is_running", lambda: True)
    monkeypatch.setattr(watcher, "_do_sync", lambda: {})
    try:
        for _ in range(7):
            watcher._request_sync(retry=True)
            scheduled[-1][1]()
        assert [delay for delay, _ in scheduled] == [5, 10, 20, 40, 60, 60, 60]
        watcher._enqueue("a.py")
        watcher._request_sync(retry=True)
        assert [delay for delay, _ in scheduled] == [5, 10, 20, 40, 60, 60, 60, 0.2]
        assert watcher.get_stats()["events_processed"] == 1
    finally:
        watcher.stop()
        cache.close()


def test_watcher_does_not_retry_permanently_oversized_source(tmp_path):
    # #1405：永久超过字节上限不能启动无意义的后台重试。
    # 2026-09-09：直接观察重试请求，避免把首轮同步未结束误判成已安排重试。
    from tree_sitter_analyzer.file_watcher import FileWatcherDaemon

    with (tmp_path / "a.py").open("wb") as source:
        source.truncate(64 * 1024 * 1024 + 1)
    cache = ASTCache(str(tmp_path))
    watcher = FileWatcherDaemon(cache, debounce=0)
    try:
        with patch.object(watcher, "_request_sync") as request_sync:
            result = watcher.trigger_sync()
        request_sync.assert_not_called()
        assert result["completeness"] == "incomplete"
    finally:
        watcher.stop(timeout=3)
        cache.close()


@pytest.mark.parametrize("persistent", [False, True])
def test_polling_retries_expired_fingerprint_without_starving_followers(
    tmp_path, monkeypatch, persistent
):
    # #1405：片尾失败的文件获得一次新切片预算，持续失败也不能挡住后续文件。
    import stat
    from types import SimpleNamespace

    import tree_sitter_analyzer.file_watcher_polling as polling

    paths = [str(tmp_path / name) for name in ("a.py", "b.py", "c.py")]
    clock = [0.0]
    attempts = []
    errors = []
    scan = polling.PollingScanner(str(tmp_path), lambda: errors.append(True))
    scan.snapshot.update(dict.fromkeys(paths, ("old",)))
    info = SimpleNamespace(st_mode=stat.S_IFREG, st_size=1)
    monkeypatch.setattr(polling, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(
        polling, "_entries", lambda _root: (("file", path, info) for path in paths)
    )

    def fingerprint(path, deadline):
        attempts.append(path)
        if path == paths[1] and (persistent or deadline - clock[0] < 0.5):
            clock[0] = deadline + 0.01
            raise OSError("deadline exceeded")
        clock[0] += 0.9 if path == paths[0] else 0.1
        return ("new",)

    monkeypatch.setattr(scan, "_fingerprint", fingerprint)
    try:
        assert scan.scan() == [paths[0]]
        second = scan.scan()
        assert second == ([] if persistent else paths[1:])
        if persistent:
            assert scan.scan() == [paths[2]]
        assert attempts == [paths[0], paths[1], paths[1], paths[2]]
        assert scan.snapshot[paths[1]] == (("old",) if persistent else ("new",))
        assert scan.in_progress is False
        assert len(errors) == (2 if persistent else 1)
    finally:
        scan.close()
