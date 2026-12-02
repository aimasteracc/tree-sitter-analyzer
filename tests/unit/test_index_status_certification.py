"""Exact behavioral tests for the index snapshot owner."""

from __future__ import annotations

import os
import sqlite3
from contextlib import nullcontext

import pytest

from tests.unit._ast_cache_helpers import legacy_cache
from tree_sitter_analyzer.mcp.tools.codegraph_status_tool import CodeGraphStatusTool

requires_posix_snapshot = pytest.mark.skipif(os.name != "posix", reason="GH-1253")


@requires_posix_snapshot
class TestAuthoritativeSnapshotOracle:
    @pytest.fixture(autouse=True)
    def _close_snapshot_capabilities(self):
        yield
        from tree_sitter_analyzer.index_snapshot import REGISTRY

        REGISTRY.close_all()

    @staticmethod
    def _certified_cache(root):
        from tree_sitter_analyzer.ast_cache import ASTCache
        from tree_sitter_analyzer.index_snapshot import stamp_full_index_manifest

        source = root / "sample.py"
        source.write_text("def answer():\n    return 42\n")
        cache = ASTCache(str(root))
        cache.index_file(str(source))
        stamp_full_index_manifest(cache.get_conn(), str(root))
        cache.close()

    def test_exact_paths_without_strict_marker_preserve_stale_manifest(
        self, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace

        import tree_sitter_analyzer.cache.indexer as indexer
        import tree_sitter_analyzer.index_snapshot_schema as schema
        from tree_sitter_analyzer.index_source_snapshot import (
            make_source_scope_descriptor,
        )

        source = tmp_path / "sample.py"
        source.write_text("value = 1\n")
        cache = legacy_cache(str(tmp_path))
        cache.index_file(str(source))
        conn = cache.get_conn()
        conn.execute("DELETE FROM ast_call_graph_state")
        conn.execute(
            "INSERT INTO ast_index_snapshot_manifest VALUES "
            "(1, 'root', 'source', 'index', 1, '{}', 2)"
        )
        conn.commit()
        candidate = SimpleNamespace(
            selected_entries=(SimpleNamespace(rel_path="sample.py"),),
            limited=0,
            errors=0,
        )
        stats = {"errors": 0, "changed_during_run": 0, "backfill_errors": 0}
        monkeypatch.setattr(
            schema,
            "stamp_full_index_manifest",
            lambda *_args: pytest.fail("strict-marker stamp was called"),
        )

        indexer._update_authoritative_manifest(
            cache, candidate, stats, make_source_scope_descriptor()
        )
        count = conn.execute(
            "SELECT COUNT(*) FROM ast_index_snapshot_manifest"
        ).fetchone()[0]
        cache.close()

        assert (stats["manifest_warning"], count) == ("CALL_GRAPH_INCOMPLETE", 1)

    def test_indexer_stamp_failure_only_records_warning(self, tmp_path, monkeypatch):
        # PR #1253 Codex thread 3763183155: retain manifest, revoke marker, commit.
        from types import SimpleNamespace

        import tree_sitter_analyzer.cache.indexer as indexer
        import tree_sitter_analyzer.index_snapshot_schema as schema
        from tree_sitter_analyzer.cache.callgraph_state import mark_call_graph_built
        from tree_sitter_analyzer.index_source_snapshot import (
            make_source_scope_descriptor,
        )

        source = tmp_path / "sample.py"
        source.write_text("value = 1\n")
        cache = legacy_cache(str(tmp_path))
        cache.index_file(str(source))
        conn = cache.get_conn()
        mark_call_graph_built(conn)
        conn.execute(
            "INSERT INTO ast_index_snapshot_manifest VALUES "
            "(1, 'root', 'source', 'later', 1, '{}', 2)"
        )
        conn.commit()
        candidate = SimpleNamespace(
            selected_entries=(SimpleNamespace(rel_path="sample.py"),),
            limited=0,
            errors=0,
        )
        stats = {"errors": 0, "changed_during_run": 0, "backfill_errors": 0}
        monkeypatch.setattr(
            schema,
            "stamp_full_index_manifest",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("busy")),
        )

        indexer._update_authoritative_manifest(
            cache, candidate, stats, make_source_scope_descriptor()
        )
        manifest = conn.execute(
            "SELECT index_fingerprint FROM ast_index_snapshot_manifest"
        ).fetchone()[0]
        marker_rows = conn.execute(
            "SELECT id, built, pipeline_version FROM ast_call_graph_state ORDER BY id"
        ).fetchall()
        cache.close()

        assert (
            stats["manifest_warning"],
            stats["certification_error"],
            manifest,
            [tuple(row) for row in marker_rows],
        ) == (
            "INDEX_MANIFEST_CERTIFICATION_FAILED",
            "RuntimeError: busy",
            "later",
            [(1, 0, 0), (2, 0, 0)],
        )

    def test_portable_full_index_stamps_manifest(self, tmp_path, monkeypatch):
        # PR #1254 review 3769193895: the normal producer publishes on Windows.
        import tree_sitter_analyzer.cache.indexer as indexer
        import tree_sitter_analyzer.index_snapshot_schema as schema
        from tree_sitter_analyzer.ast_cache import ASTCache

        real_os = indexer.os

        class PortableOS:
            name = "nt"
            path = real_os.path

            def __getattr__(self, name):
                return getattr(real_os, name)

        portable_os = PortableOS()
        monkeypatch.setattr(indexer, "os", portable_os)
        monkeypatch.setattr(schema, "os", portable_os)
        source = tmp_path / "sample.py"
        source.write_text("value = 1\n")
        cache = ASTCache(str(tmp_path))
        try:
            result = cache.index_project(workers=0, force=True)
            row = (
                cache.get_conn()
                .execute(
                    "SELECT file_count, manifest_version "
                    "FROM ast_index_snapshot_manifest"
                )
                .fetchone()
            )
        finally:
            cache.close()

        assert (result["errors"], result.get("manifest_warning")) == (0, None)
        assert tuple(row) == (1, 3)  # RFC-0039：manifest v3

    def test_manifest_stamp_portable_path_reaches_call_graph_gate(
        self, tmp_path, monkeypatch
    ):
        # PR #1254 review 3769193895: pathname platforms are producer-capable.
        import tree_sitter_analyzer.index_snapshot_schema as schema

        class PortableOS:
            name = "nt"
            path = schema.os.path

        monkeypatch.setattr(schema, "os", PortableOS())
        cache = legacy_cache(str(tmp_path))
        try:
            with pytest.raises(
                sqlite3.OperationalError, match="^CALL_GRAPH_INCOMPLETE$"
            ):
                schema.stamp_full_index_manifest(cache.get_conn(), str(tmp_path))
        finally:
            cache.close()

    def test_manifest_stamp_rejects_missing_call_graph_marker(self, tmp_path):
        import tree_sitter_analyzer.index_snapshot_schema as schema

        cache = legacy_cache(str(tmp_path))
        try:
            with pytest.raises(
                sqlite3.OperationalError, match="^CALL_GRAPH_INCOMPLETE$"
            ):
                schema.stamp_full_index_manifest(cache.get_conn(), str(tmp_path))
            count = int(
                cache.get_conn()
                .execute("SELECT COUNT(*) FROM ast_index_snapshot_manifest")
                .fetchone()[0]
            )
        finally:
            cache.close()

        assert count == 0


@requires_posix_snapshot
@pytest.mark.asyncio
async def test_final_pinned_path_identity_mismatch_is_concurrent_writer(
    tmp_path, monkeypatch
):
    import tree_sitter_analyzer.index_snapshot as owner

    source = tmp_path / "sample.py"
    source.write_text("value = 1\n")
    cache = legacy_cache(str(tmp_path))
    cache.index_file(str(source))
    owner.stamp_full_index_manifest(cache.get_conn(), str(tmp_path))
    cache.close()
    matches = iter((True, False))
    monkeypatch.setattr(
        owner, "_path_matches_pinned_database", lambda *_args: next(matches)
    )

    result = await CodeGraphStatusTool(str(tmp_path)).execute({"output_format": "json"})
    assert result["oracle_reason"] == "CONCURRENT_WRITER"
    assert result["hint"].endswith("Do NOT start another index operation.")
    assert result["agent_summary"]["next_step"] == result["hint"]


@pytest.mark.asyncio
@requires_posix_snapshot
async def test_replaced_root_hierarchy_is_concurrent_writer(tmp_path, monkeypatch):
    # PR #1253 thread 3758212507: reject an orphaned pinned root at publication.
    import tree_sitter_analyzer.index_snapshot as owner

    source = tmp_path / "sample.py"
    source.write_text("value = 1\n")
    cache = legacy_cache(str(tmp_path))
    cache.index_file(str(source))
    owner.stamp_full_index_manifest(cache.get_conn(), str(tmp_path))
    cache.close()
    monkeypatch.setattr(
        owner, "_hierarchy_matches_pinned_database", lambda *_args: False
    )

    result = await CodeGraphStatusTool(str(tmp_path)).execute({"output_format": "json"})

    assert result["oracle_reason"] == "CONCURRENT_WRITER"


@pytest.mark.asyncio
@requires_posix_snapshot
async def test_bounded_stats_runtime_failure_returns_stable_envelope(
    tmp_path, monkeypatch
):
    # PR #1253: bounded fallback exhaustion must not escape the MCP handler.
    import tree_sitter_analyzer.index_snapshot as owner

    snapshot = owner.IndexSnapshot(
        "idxsnap_test",
        "source",
        "index",
        "generation",
        "complete",
        None,
        str(tmp_path),
        1,
    )
    monkeypatch.setattr(
        owner,
        "lease_existing_snapshot",
        lambda _root, **_kwargs: nullcontext(snapshot),
    )
    monkeypatch.setattr(
        owner,
        "read_snapshot_stats",
        lambda *_args: (_ for _ in ()).throw(
            RuntimeError("INDEX_SYMBOL_FALLBACK_BUDGET")
        ),
    )

    result = await CodeGraphStatusTool(str(tmp_path)).execute({"output_format": "json"})

    assert (result["completeness"], result["oracle_reason"]) == (
        "unknown",
        "SNAPSHOT_READ_FAILED",
    )


@pytest.mark.asyncio
@requires_posix_snapshot
async def test_malformed_stats_schema_returns_stable_envelope(tmp_path, monkeypatch):
    # PR #1253 review thread 3755591659: SQLite schema errors never escape MCP.
    import tree_sitter_analyzer.index_snapshot as owner

    snapshot = owner.IndexSnapshot(
        "idxsnap_test",
        "source",
        "index",
        "generation",
        "complete",
        None,
        str(tmp_path),
        1,
    )
    monkeypatch.setattr(
        owner,
        "lease_existing_snapshot",
        lambda _root, **_kwargs: nullcontext(snapshot),
    )
    monkeypatch.setattr(
        owner,
        "read_snapshot_stats",
        lambda *_args: (_ for _ in ()).throw(
            sqlite3.OperationalError("no such column")
        ),
    )

    result = await CodeGraphStatusTool(str(tmp_path)).execute({"output_format": "json"})

    assert (
        result["completeness"],
        result["oracle_reason"],
        result["total_symbols"],
    ) == (
        "unknown",
        "SNAPSHOT_READ_FAILED",
        0,
    )


@requires_posix_snapshot
@pytest.mark.parametrize(
    ("marker_id", "built"),
    [("1", 1), (1, "1"), (1, float("inf")), (1, float("nan"))],
)
@pytest.mark.asyncio
async def test_call_graph_marker_requires_exact_sqlite_integers(
    tmp_path, marker_id, built
):
    # PR #1253 thread 3756001905: coercible and non-finite markers fail closed.
    from tree_sitter_analyzer.index_snapshot_schema import stamp_full_index_manifest

    source = tmp_path / "sample.py"
    source.write_text("value = 1\n")
    cache = legacy_cache(str(tmp_path))
    cache.index_file(str(source))
    stamp_full_index_manifest(cache.get_conn(), str(tmp_path))
    conn = cache.get_conn()
    conn.execute("DROP TABLE ast_call_graph_state")
    conn.execute("CREATE TABLE ast_call_graph_state(id, built, built_at)")
    conn.execute(
        "INSERT INTO ast_call_graph_state VALUES (?, ?, 0)", (marker_id, built)
    )
    conn.commit()
    cache.close()

    result = await CodeGraphStatusTool(str(tmp_path)).execute({"output_format": "json"})

    assert (result["snapshot_completeness"], result["oracle_reason"]) == (
        "partial",
        "CALL_GRAPH_INCOMPLETE",
    )


def test_collect_final_stats_without_stamp_preserves_existing_manifest(tmp_path):
    # PR #1253 thread 3756001890: stats collection is never a cleanup writer.
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    cache = legacy_cache(str(tmp_path))
    conn = cache.get_conn()
    conn.execute(
        "INSERT INTO ast_index_snapshot_manifest VALUES "
        "(1, 'old', 'source', 'index', 0, '{}', 2)"
    )
    conn.commit()
    cache.close()

    CodeGraphFullIndexTool(str(tmp_path))._collect_final_stats(stamp_manifest=False)

    conn = sqlite3.connect(tmp_path / ".ast-cache" / "index.db")
    row = conn.execute(
        "SELECT canonical_root FROM ast_index_snapshot_manifest WHERE singleton=1"
    ).fetchone()
    conn.close()
    assert row == ("old",)


def test_module_exports_exact_focused_surface() -> None:
    from tree_sitter_analyzer import index_status_certification

    assert index_status_certification.__all__ == ["build_index_status_response"]


def test_status_capture_uses_the_certification_deadline(monkeypatch, tmp_path):
    # Issue #1562: after a 2412-file index on Windows, `index action=status`
    # answered total_files=0 with INDEX_SNAPSHOT_DEADLINE. The source capture
    # alone took 9.6 s of the 10 s capture deadline, so the stats read that
    # shares it ran out. Status must use the 60 s certification deadline #1561
    # gave search/pulse/resolve.
    from contextlib import contextmanager

    from tree_sitter_analyzer import index_snapshot, index_status_response

    seen: list[float | None] = []

    @contextmanager
    def fake_lease(_root, *, deadline=None):
        seen.append(deadline)
        yield index_snapshot.IndexSnapshot(
            None, None, None, None, "unknown", "MISSING_INDEX", None, 0
        )

    monkeypatch.setattr(index_snapshot, "_clock", lambda: 100.0)
    monkeypatch.setattr(index_snapshot, "lease_existing_snapshot", fake_lease)
    index_status_response.build_index_status_response(
        str(tmp_path), "json", include_lag=False
    )
    assert seen == [160.0]
