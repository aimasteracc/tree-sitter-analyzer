#!/usr/bin/env python3
"""Tests for cross-file call edge backfill and resolved callee persistence."""

import pytest

from tests.unit._ast_cache_helpers import legacy_cache
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.cross_file_resolver import ResolvedEdge


@pytest.fixture
def multi_file_project(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()

    (project / "services.py").write_text(
        "from models import User\n"
        "from utils import format_user, validate_input\n"
        "\n"
        "class UserService:\n"
        "    def get_user(self, user_id):\n"
        "        user = self._find_user(user_id)\n"
        "        return format_user(user)\n"
        "\n"
        "    def _find_user(self, user_id):\n"
        "        return User(user_id)\n"
        "\n"
        "def handle_request(request):\n"
        "    svc = UserService()\n"
        "    user = svc.get_user(1)\n"
        "    return user\n"
    )

    (project / "utils.py").write_text(
        "def format_user(user):\n"
        "    return str(user)\n"
        "\n"
        "def validate_input(data):\n"
        "    return bool(data)\n"
    )

    (project / "models.py").write_text(
        "class User:\n"
        "    def __init__(self, name):\n"
        "        self.name = name\n"
        "\n"
        "    def display(self):\n"
        "        return self.name\n"
    )

    (project / "main.py").write_text(
        "from services import handle_request\n"
        "\n"
        "def main():\n"
        "    result = handle_request({})\n"
        "    print(result)\n"
    )

    cache = legacy_cache(str(project))
    cache.index_project(max_files=100)
    yield project, cache
    cache.close()


class TestBackfillCrossFileEdges:
    def test_backfill_returns_stats(self, multi_file_project):
        _project, cache = multi_file_project
        result = cache.backfill_cross_file_edges()
        assert "total" in result
        assert "resolved" in result
        assert "unchanged" in result
        assert "errors" in result
        # index_project already backfilled, so this second pass is a no-op:
        # all 9 call edges are visited, none newly resolved.
        assert result["total"] == 9
        assert result["resolved"] == 0
        assert result["unchanged"] == 9
        assert result["errors"] == 0

    def test_backfill_writes_resolved_file(self, multi_file_project):
        _project, cache = multi_file_project
        cache.backfill_cross_file_edges()
        conn = cache._get_conn()
        rows = conn.execute(
            "SELECT callee_name, callee_resolved_file FROM edges "
            "WHERE kind = 'calls' AND callee_resolved_file != ''"
        ).fetchall()
        assert len(rows) == 6
        resolved_names = {r["callee_name"] for r in rows}
        assert "format_user" in resolved_names or "handle_request" in resolved_names

    def test_backfill_does_not_overwrite_a_stronger_resolved_edge(
        self, multi_file_project, monkeypatch
    ):
        """弱文件候选不能拆散强解析器已经认证的文件与符号身份。"""
        _project, cache = multi_file_project
        conn = cache._get_conn()
        row = conn.execute(
            "SELECT id, file_path, caller_name, caller_line, callee_name, "
            "callee_line, callee_resolved_file, callee_symbol_id FROM edges "
            "WHERE kind = 'calls' AND callee_resolution IN ('local', 'project') "
            "AND callee_symbol_id IS NOT NULL LIMIT 1"
        ).fetchone()
        assert row is not None
        original = (row["callee_resolved_file"], row["callee_symbol_id"])
        conn.execute(
            "UPDATE edges SET callee_line = caller_line WHERE id = ?", (row["id"],)
        )

        proposal = ResolvedEdge(
            caller_name=row["caller_name"],
            caller_file=row["file_path"],
            caller_line=row["caller_line"],
            callee_name=row["callee_name"],
            callee_file=row["file_path"],
            callee_line=row["caller_line"],
            callee_resolved_file="wrong.py",
            confidence=1.0,
        )
        monkeypatch.setattr(
            "tree_sitter_analyzer.cross_file_resolver.CrossFileResolver.resolve_call_edges",
            lambda _self, **_kwargs: [proposal],
        )

        cache.backfill_cross_file_edges()
        after = conn.execute(
            "SELECT callee_resolved_file, callee_symbol_id FROM edges WHERE id = ?",
            (row["id"],),
        ).fetchone()

        assert tuple(after) == original

    def test_backfill_matches_the_call_site_line(self, multi_file_project, monkeypatch):
        """调用者起始行与调用点行不同，回填仍须更新精确的调用边。"""
        _project, cache = multi_file_project
        conn = cache._get_conn()
        row = conn.execute(
            "SELECT id, file_path, caller_name, caller_line, callee_name, callee_line "
            "FROM edges WHERE kind = 'calls' AND caller_line != callee_line LIMIT 1"
        ).fetchone()
        assert row is not None
        conn.execute(
            "UPDATE edges SET callee_resolution = 'unknown', "
            "callee_resolved_file = '', callee_symbol_id = NULL WHERE id = ?",
            (row["id"],),
        )
        proposal = ResolvedEdge(
            caller_name=row["caller_name"],
            caller_file=row["file_path"],
            caller_line=row["caller_line"],
            callee_name=row["callee_name"],
            callee_file=row["file_path"],
            callee_line=row["callee_line"],
            callee_resolved_file="resolved.py",
            confidence=1.0,
        )
        monkeypatch.setattr(
            "tree_sitter_analyzer.cross_file_resolver.CrossFileResolver.resolve_call_edges",
            lambda _self, **_kwargs: [proposal],
        )

        cache.backfill_cross_file_edges()
        after = conn.execute(
            "SELECT callee_resolved_file FROM edges WHERE id = ?", (row["id"],)
        ).fetchone()

        assert after["callee_resolved_file"] == "resolved.py"

    def test_backfill_does_not_smear_another_callee_on_the_same_line(
        self, multi_file_project, monkeypatch
    ):
        # #2076：同一行两个调用不能共用一个 callee_resolved_file。
        _project, cache = multi_file_project
        conn = cache._get_conn()
        row = conn.execute(
            "SELECT id, source_node_id, target_node_id, kind, line, file_path, "
            "caller_name, caller_line, callee_name, callee_line "
            "FROM edges WHERE kind = 'calls' LIMIT 1"
        ).fetchone()
        assert row is not None
        conn.execute(
            "INSERT INTO edges ("
            "source_node_id, target_node_id, kind, line, file_path, caller_name, "
            "caller_line, callee_name, callee_line, callee_resolution"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'unknown')",
            (
                row["source_node_id"],
                row["target_node_id"] + "#other",
                row["kind"],
                row["line"],
                row["file_path"],
                row["caller_name"],
                row["caller_line"],
                "other_call",
                row["callee_line"],
            ),
        )
        conn.execute(
            "UPDATE edges SET callee_resolution = 'unknown', "
            "callee_resolved_file = '', callee_symbol_id = NULL WHERE id = ?",
            (row["id"],),
        )
        proposal = ResolvedEdge(
            caller_name=row["caller_name"],
            caller_file=row["file_path"],
            caller_line=row["caller_line"],
            callee_name=row["callee_name"],
            callee_file=row["file_path"],
            callee_line=row["callee_line"],
            callee_resolved_file="resolved.py",
            confidence=1.0,
        )
        monkeypatch.setattr(
            "tree_sitter_analyzer.cross_file_resolver.CrossFileResolver.resolve_call_edges",
            lambda _self, **_kwargs: [proposal],
        )

        cache.backfill_cross_file_edges()
        other = conn.execute(
            "SELECT callee_resolved_file FROM edges WHERE callee_name = 'other_call'"
        ).fetchone()

        assert other["callee_resolved_file"] == ""

    def test_cross_file_stats_after_backfill(self, multi_file_project):
        _project, cache = multi_file_project
        cache.backfill_cross_file_edges()
        stats = cache.get_cross_file_stats()
        # 9 call edges; 6 resolve to a file, 3 of those land in another file
        assert stats["total"] == 9
        assert stats["resolved"] == 6
        assert stats["cross_file"] == 3
        assert "pct" in stats

    def test_query_callers_uses_resolved_file(self, multi_file_project):
        _project, cache = multi_file_project
        cache.backfill_cross_file_edges()
        callers = cache.query_callers("format_user")
        if callers:
            for c in callers:
                assert "callee_file" in c
                assert c["callee_file"] != ""

    def test_query_callees_uses_resolved_file(self, multi_file_project):
        _project, cache = multi_file_project
        cache.backfill_cross_file_edges()
        callees = cache.query_callees("get_user", caller_file="services.py")
        if callees:
            for c in callees:
                assert "callee_file" in c

    def test_index_project_auto_backfill(self, tmp_path):
        project = tmp_path / "proj2"
        project.mkdir()

        (project / "a.py").write_text(
            "from b import helper\ndef main():\n    return helper()\n"
        )
        (project / "b.py").write_text("def helper():\n    return 42\n")

        cache = ASTCache(str(project))
        stats = cache.index_project(max_files=100)
        assert "cross_file_backfill" in stats
        bf = stats["cross_file_backfill"]
        # single call edge: main -> helper
        assert bf["total"] == 1
        cache.close()


class TestCrossFileStats:
    def test_stats_with_empty_cache(self, tmp_path):
        project = tmp_path / "empty_proj"
        project.mkdir()
        cache = ASTCache(str(project))
        stats = cache.get_cross_file_stats()
        assert stats["total"] == 0
        assert stats["pct"] == 0.0
        cache.close()

    def test_stats_after_indexing(self, multi_file_project):
        _project, cache = multi_file_project
        stats = cache.get_cross_file_stats()
        assert stats["total"] == 9
