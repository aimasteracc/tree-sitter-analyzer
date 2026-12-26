"""#2183：相同源码的两份索引即使物理行序相反，截断后的首项也应相同。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from tests.unit import test_navigation_refresh_equivalence_2081 as nav
from tests.unit._navigation_oracle_diff import navigation_differences
from tree_sitter_analyzer import navigation_graph
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.cli.commands import mcp_commands
from tree_sitter_analyzer.cli_main import create_argument_parser
from tree_sitter_analyzer.mcp.tools.nav_facade import build_nav_facade

_QUERY = "IndicesService.removeIndex"
_SHORT = nav.P + "ZRegistry.java"
_LONG = nav.P + "RenamedAliasService.java"


def _publish(root, first, second):
    """先写一个调用方，再改名引入另一个，避免依赖底层文件系统的遍历顺序。"""
    nav._write_project(root)
    alias = root / (nav.P + "AliasService.java")
    original = alias.read_text(encoding="utf-8")
    shard, text = nav._NEW_FILE
    (root / shard).write_text(text, encoding="utf-8")

    def write(relative):
        (root / relative).write_text(
            original.replace("AliasService", Path(relative).stem), encoding="utf-8"
        )

    write(first)
    assert nav._full_index(root, "full")["published"] is True
    facade = build_nav_facade(str(root))
    assert nav._mcp(facade, _QUERY)["caller_count"] == 2
    alias.rename(root / second)
    write(second)
    assert nav._full_index(root, "incremental")["published"] is True
    (root / shard).unlink()
    assert nav._full_index(root, "incremental")["published"] is True
    cache = ASTCache(str(root))
    try:
        rows = cache.get_conn().execute(
            "SELECT file_path FROM edges WHERE kind='calls' AND callee_name='removeIndex' "
            "AND caller_name='applyAliases' ORDER BY id"
        )
        assert [row[0] for row in rows] == [first, second]
    finally:
        cache.close()
    return facade


def _cli_page(root):
    args = create_argument_parser().parse_args(
        [
            "--project-root",
            str(root),
            "--callers",
            _QUERY,
            "--callers-file",
            nav.SERVICE,
        ]
        + ["--call-limit", "1", "--call-no-bodies", "--format", "json"]
    )
    output = []
    code = mcp_commands.handle_mcp_commands(
        args, output.append, pytest.fail, lambda: "json"
    )
    assert (code, len(output)) == (0, 1)
    return output[0]


@pytest.mark.slow_ok  # 两份相反写入顺序的索引、强制重建和真实导航入口。
def test_rename_delete_and_rebuild_keep_the_same_page(tmp_path, monkeypatch):
    events = nav._spy(monkeypatch)
    roots = [tmp_path / "left", tmp_path / "right"]
    facades = [_publish(roots[0], _SHORT, _LONG), _publish(roots[1], _LONG, _SHORT)]
    monkeypatch.setattr(navigation_graph, "MIN_INDEX_BYTES", 2**62)
    oracle, views = nav._oracle(roots[0], tmp_path / "rebuilt", events)
    assert views[_QUERY] == [False]
    reference = oracle[_QUERY]
    for minimum, expected_view in [(1, True), (2**62, False)]:
        monkeypatch.setattr(navigation_graph, "MIN_INDEX_BYTES", minimum)
        nav._clear_memos()
        for root, facade in zip(roots, facades, strict=True):
            for ask, target in [(nav._cli, root), (nav._mcp, facade)]:
                answer, _, used = nav._observe(events, ask, target, _QUERY)
                assert used == [expected_view]
                assert navigation_differences(answer, reference) == {}
            bare = asyncio.run(
                facade.execute(
                    {
                        "action": "callers",
                        "function_name": "removeIndex",
                        "include_bodies": False,
                    }
                )
            )
            assert bare["data_source"] == "sql"
            assert [c["file"] for c in bare["callers"]] == [_SHORT, nav.CLUSTER, _LONG]
            page = _cli_page(root)
            ranked = asyncio.run(
                facade.execute(
                    {
                        "action": "callers",
                        **nav._args(_QUERY),
                        "limit": 1,
                        "order": "confidence",
                    }
                )
            )
            for result in (page, ranked):
                assert (result["caller_count"], result["truncated"]) == (2, True)
                assert [c["file"] for c in result["callers"]] == [_SHORT]
                assert result["callers"] == reference["callers"][:1]
    nav._clear_memos()


def test_stable_order_keeps_same_file_and_frozen_answers():
    from tree_sitter_analyzer.call_graph_binding import caller_file_key

    rows = [
        {"file": path, "line": line}
        for path, line in [
            ("z/x.py", 1),
            ("a/apple.py", 2),
            ("a/z.py", 9),
            ("a/y.py", 5),
            ("a/z.py", 3),
        ]
    ]
    assert [row["line"] for row in sorted(rows, key=caller_file_key)] == [5, 9, 3, 2, 1]
    frozen = (
        Path(__file__).resolve().parents[2]
        / "scripts/elasticsearch_navigation_frozen.json"
    )
    for answer in json.loads(frozen.read_text(encoding="utf-8")).values():
        assert sorted(answer["callers"], key=caller_file_key) == answer["callers"]
