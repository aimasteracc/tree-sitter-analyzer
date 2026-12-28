"""#1993：调用方等长改名且恢复 mtime 后，增量答案须与强制重建一致。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.unit import test_navigation_refresh_equivalence_2081 as nav
from tests.unit._navigation_oracle_diff import (
    check_against_oracle,
    navigation_differences,
)
from tree_sitter_analyzer import navigation_graph
from tree_sitter_analyzer.mcp.tools.certification_timeouts import DIR_ENV
from tree_sitter_analyzer.mcp.tools.nav_facade import build_nav_facade


def _rename_caller(path: Path) -> None:
    before = path.stat()
    data = path.read_bytes()
    assert data.count(b"applyAliases") == 1
    path.write_bytes(data.replace(b"applyAliases", b"applyIndexes"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert path.read_bytes() != data


@pytest.mark.slow_ok
def test_renamed_caller_matches_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "subject"
    nav._write_project(root)
    relative, text = nav._NEW_FILE
    (root / relative).write_bytes(text.encode("utf-8"))
    monkeypatch.setenv(DIR_ENV, str(tmp_path / "timeouts"))
    nav._clear_memos()
    events = nav._spy(monkeypatch)
    monkeypatch.setattr(navigation_graph, "MIN_INDEX_BYTES", 1)
    try:
        assert nav._full_index(root, "full")["published"] is True
        facade = build_nav_facade(str(root))
        before, _, _ = nav._ask(root, facade, events)
        _rename_caller(root / nav.P / "AliasService.java")
        assert nav._full_index(root, "incremental")["published"] is True
        answers, _, views = nav._ask(root, facade, events)
        assert views == dict.fromkeys(nav._KEYS, [True])

        # 基准不复用被测索引或一跳视图。
        monkeypatch.setattr(navigation_graph, "MIN_INDEX_BYTES", 2**62)
        oracle, oracle_views = nav._oracle(root, tmp_path / "oracle", events)
        assert oracle_views == dict.fromkeys(nav._QUERIES, [False])
    finally:
        nav._clear_memos()

    check_against_oracle(answers, oracle)
    for key in nav._KEYS:
        expected = oracle[key[1]]["source_evidence"]
        actual = answers[key]["source_evidence"]
        assert actual["freshness"] == expected["freshness"]
        assert actual["reason"] == expected["reason"]

    # 负对照必须命中同一调用行的新旧名称，单有时间戳或诊断差异不算。
    target = "IndicesService.removeIndex"
    for surface in nav._SURFACES:
        diff = navigation_differences(before[surface, target], oracle[target])
        sites = diff["call_sites"]
        for side, name in (
            ("only_in_answer", "applyAliases"),
            ("only_in_oracle", "applyIndexes"),
        ):
            assert [
                (row["receiver"], row["name"], row["call_site_line"])
                for row in sites[side]
            ] == [("AliasService", name, 5)]
