"""#2183：同一接收者的调用改指另一成员，旧标签不能掩盖新目标。

后续（#2183 review-v4）：被调方查询对同一同长改写也须核对内容，见
``docs/specs/callees-source-freshness.md``。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from tests.unit import test_navigation_refresh_equivalence_2081 as nav
from tree_sitter_analyzer import navigation_graph, source_oracle
from tree_sitter_analyzer.cli.commands import mcp_commands
from tree_sitter_analyzer.cli_main import create_argument_parser
from tree_sitter_analyzer.mcp.tools import callers_absence as checks
from tree_sitter_analyzer.mcp.tools import evidence_file_cache, reference_vocab
from tree_sitter_analyzer.mcp.tools import relation_freshness as fresh
from tree_sitter_analyzer.mcp.tools.callers_agent_fields import (
    callers_delta_response,
    callers_unchanged_response,
)
from tree_sitter_analyzer.mcp.tools.nav_facade import build_nav_facade

_ALIAS = nav.P + "AliasService.java"
_OLD, _NEW = nav._QUERIES


def _query(root, facade, surface, target, tag=None, *, file_path=nav.SERVICE):
    if surface == "mcp":
        args = {"action": "callers", **nav._args(target), "file_path": file_path}
        if tag:
            args["if_none_match"] = tag
        return asyncio.run(facade.execute(args))
    argv = [
        "--project-root",
        str(root),
        "--callers",
        target,
        "--callers-file",
        file_path,
        "--call-no-bodies",
        "--format",
        "json",
    ]
    if tag:
        argv.extend(["--if-none-match", tag])
    printed = []
    code = mcp_commands.handle_mcp_commands(
        create_argument_parser().parse_args(argv),
        printed.append,
        pytest.fail,
        lambda: "json",
    )
    assert (code, len(printed)) == (0, 1)
    return printed[0]


@pytest.mark.parametrize("surface", ["cli", "mcp"])
@pytest.mark.slow_ok  # 同次测试包含两次独立发布及一跳、全图两个真实入口。
def test_redirecting_a_direct_call_invalidates_both_tags(
    tmp_path, monkeypatch, surface
):
    root = tmp_path / "live"
    nav._write_project(root)
    unrelated = root / (nav.P + "Other.java")
    unrelated.write_text("class Other { void f() {} }", encoding="utf-8")
    os.utime(unrelated, ns=(0, 0))
    assert nav._full_index(root, "full")["published"] is True
    monkeypatch.setattr(navigation_graph, "MIN_INDEX_BYTES", 1)
    nav._clear_memos()
    facade = build_nav_facade(str(root))

    def ask(name, tag=None):
        return _query(root, facade, surface, name, tag)

    warm = {q: ask(q) for q in nav._QUERIES}
    assert [warm[q]["caller_count"] for q in nav._QUERIES] == [1, 0]
    assert warm[_NEW]["java_dispatch_sites_total"] == 1
    for q, a in warm.items():
        assert ask(q, a["answer_etag"])["unchanged"] is True

    path = root / _ALIAS
    stamp = path.stat()
    original = path.read_bytes()

    def write(data):
        path.write_bytes(data)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert (path.stat().st_mtime_ns, path.stat().st_size) == (
            stamp.st_mtime_ns,
            stamp.st_size,
        )

    write(original.replace(b"removeIndex", b"createIndex"))
    assert path.read_bytes() != original
    reads = []
    safe = source_oracle.safe_index_source_path

    def track(root, path, **kwargs):
        reads.append(path)
        return safe(root, path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(source_oracle, "safe_index_source_path", track)
        for q in (_NEW, _OLD):
            tag = warm[q]["answer_etag"]
            changed = ask(q, tag)
            assert (changed.get("unchanged"), changed.get("stale")) == (None, True)
            assert changed["answer_etag"] != tag
            for response in [changed, ask(q), ask(q, changed["answer_etag"])]:
                assert response["source_evidence"]["reason"] == fresh.STALE_REASON
                assert response["verdict"] == "WARN"
                assert _ALIAS in response["next_step"]
                assert "java_dispatch_sites" not in response
                assert "callers" in response
    assert _ALIAS in reads
    assert nav.P + "Other.java" not in reads
    oracle = tmp_path / "oracle"
    shutil.copytree(root, oracle, ignore=shutil.ignore_patterns(".ast-cache"))
    assert nav._full_index(oracle, "full")["published"] is True
    monkeypatch.setattr(navigation_graph, "MIN_INDEX_BYTES", 2**62)
    assert [
        (c["file"], c["call_site_line"]) for c in nav._direct(oracle, _NEW)["callers"]
    ] == [(_ALIAS, 5)]
    write(original)
    for q, a in warm.items():
        assert ask(q, a["answer_etag"])["unchanged"] is True
    nav._clear_memos()


def test_missing_source_check_must_not_shortcut():
    result = {
        "answer_etag": "tag",
        "callers": [],
        "caller_count": 0,
        "source_evidence": {"freshness": "unknown", "reason": fresh.UNKNOWN_REASON},
    }
    assert callers_unchanged_response(result, "tag", _NEW) is None
    assert (
        callers_delta_response(
            result, [{"file": "prior.java", "name": "x", "line": 7}], _NEW
        )
        is None
    )


@pytest.mark.parametrize("surface", ["cli", "mcp"])
@pytest.mark.parametrize("nonempty", [False, True])
@pytest.mark.slow_ok  # 改写前后分别建立索引，证明新增的直接调用。
def test_new_caller_not_previously_bound_to_service(
    tmp_path, monkeypatch, nonempty, surface
):
    # 没有到目标服务的旧绑定。即使边层已有同名候选，普通和条件读取都应发现新增调用。
    root = tmp_path / "unbound"
    nav._write_project(root)
    if nonempty:
        (root / nav._NEW_FILE[0]).write_text(nav._NEW_FILE[1], encoding="utf-8")
    path = root / (nav.P + "ReportService.java")
    path.write_bytes(
        b"package org.example.indices;\n\npublic class ReportService {\n"
        b"  void report(IndicesRecords service, String name) {\n"
        b"    service.buildReport(name);\n  }\n}\n"
    )
    assert nav._full_index(root, "full")["published"] is True
    facade = build_nav_facade(str(root))
    warm = _query(root, facade, surface, _NEW)
    tag = warm["answer_etag"]
    old_tag = _query(root, facade, surface, _OLD)["answer_etag"]
    control = "ClusterStateService.updateIndices"
    other_tag = _query(root, facade, surface, control, file_path=nav.CLUSTER)[
        "answer_etag"
    ]
    assert _query(root, facade, surface, _NEW, tag)["unchanged"] is True
    assert warm["caller_count"] == int(nonempty)
    assert warm["java_dispatch_sites_total"] == 1
    stamp = path.stat()
    original = path.read_bytes()
    path.write_bytes(
        original.replace(b"IndicesRecords", b"IndicesService").replace(
            b"buildReport", b"createIndex"
        )
    )
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (
        stamp.st_size,
        stamp.st_mtime_ns,
    )
    plain = _query(root, facade, surface, _NEW)
    conditional = _query(root, facade, surface, _NEW, tag)
    for changed in (plain, conditional):
        assert (changed.get("unchanged"), changed.get("stale")) == (None, True)
        assert changed["answer_etag"] != tag
        assert changed["source_evidence"]["reason"] == fresh.STALE_REASON
        assert "ReportService.java" in changed["next_step"]
    assert plain["answer_etag"] == conditional["answer_etag"]
    assert _query(root, facade, surface, _OLD, old_tag)["unchanged"] is True
    assert (
        _query(root, facade, surface, control, other_tag, file_path=nav.CLUSTER)[
            "unchanged"
        ]
        is True
    )
    # 超出普通请求的扩展范围时，禁止把部分复核说成全部验证。
    with monkeypatch.context() as patch:
        patch.setattr(checks, "_ORDINARY_FILE_LIMIT", 4)
        scoped = _query(root, facade, surface, _NEW)
        assert scoped["source_evidence"]["freshness"] == "unknown"
        assert scoped["source_evidence"]["reason"] == fresh.SCOPED_REASON
        assert scoped["completeness"] != "complete"
        assert _query(root, facade, surface, _NEW, tag)["stale"] is True
    oracle = tmp_path / "rebuilt"
    shutil.copytree(root, oracle, ignore=shutil.ignore_patterns(".ast-cache"))
    assert nav._full_index(oracle, "full")["published"] is True
    actual = nav._direct(oracle, _NEW)
    assert actual["caller_count"] == int(nonempty) + 1
    assert (nav.P + "ReportService.java", 5) in {
        (entry["file"], entry["call_site_line"]) for entry in actual["callers"]
    }
    path.write_bytes(original)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert _query(root, facade, surface, _NEW, tag)["unchanged"] is True


def test_budget_exhausted_before_checking_previous_binding(tmp_path, monkeypatch):
    monkeypatch.setenv("TSA_EVIDENCE_STORE", "off")
    nav._write_project(tmp_path)
    assert nav._full_index(tmp_path, "full")["published"] is True
    facade = build_nav_facade(str(tmp_path))
    warm = nav._mcp(facade, _NEW)
    assert warm["source_evidence"]["reason"] == fresh.SCOPED_REASON
    monkeypatch.setattr(evidence_file_cache, "MAX_TOTAL_BYTES", 1)
    reference_vocab.clear()
    plain = _query(tmp_path, facade, "mcp", _NEW)
    assert plain["source_evidence"]["reason"] == fresh.UNKNOWN_REASON
    changed = _query(tmp_path, facade, "mcp", _NEW, warm["answer_etag"])
    assert changed["source_evidence"]["reason"] == fresh.UNKNOWN_REASON
    assert "unchanged" not in changed
    repeated = _query(tmp_path, facade, "mcp", _NEW, changed["answer_etag"])
    assert repeated["callers"] == []
    assert "unchanged" not in repeated


def test_missing_declarations_or_edge_index_cannot_confirm_reuse(tmp_path):
    with closing(sqlite3.connect(":memory:")) as conn:
        cache = SimpleNamespace(get_conn=lambda: conn)

        def verify():
            return checks.redirected_call_files(
                cache,
                str(tmp_path),
                _NEW,
                nav.SERVICE,
                checked_paths=set(),
                conditional=True,
            )

        assert verify() is None
        conn.execute(
            "CREATE TABLE ast_symbol_rows(file_path, line, language, name, kind)"
        )
        conn.execute(
            "INSERT INTO ast_symbol_rows VALUES (?,1,'java','createIndex','method')",
            (nav.SERVICE,),
        )
        assert verify() is None


def test_interrupted_check_keeps_proven_difference_only(tmp_path, monkeypatch):
    from tree_sitter_analyzer.indexing_snapshot import index_source_content_hash

    nav._write_project(tmp_path)
    with closing(sqlite3.connect(":memory:")) as conn:
        cache = SimpleNamespace(get_conn=lambda: conn)
        path = tmp_path / _ALIAS
        digest = index_source_content_hash(path.read_text(encoding="utf-8"))
        conn.execute(
            "CREATE TABLE ast_index(file_path,mtime_ns,file_size,content_hash)"
        )
        conn.execute(
            "INSERT INTO ast_index VALUES (?,?,?,?)",
            (_ALIAS, path.stat().st_mtime_ns, path.stat().st_size, digest),
        )

        def verify(*paths, seconds=5):
            return checks._changed_mentions(
                cache,
                str(tmp_path),
                list(paths),
                b"createIndex",
                time.monotonic() + seconds,
            )

        path.write_bytes(path.read_bytes().replace(b"removeIndex", b"createIndex"))
        assert verify(seconds=-1) is None
        assert verify(_ALIAS, seconds=-1) is None
        assert verify("missing.java") is None
        assert verify(_ALIAS, "missing.java") == [_ALIAS]
        monkeypatch.setattr(
            source_oracle,
            "safe_index_source_path",
            lambda *a, **k: SimpleNamespace(kind="missing", data=None),
        )
        assert verify(_ALIAS) is None


def test_no_change_time_does_not_cache_negative_mention(tmp_path, monkeypatch):
    from tree_sitter_analyzer import file_change_time

    root = str(tmp_path)
    path = tmp_path / "Old.java"
    path.write_bytes(b"service.removeIndex(null);")
    os.utime(path, ns=(0, 0))
    monkeypatch.setattr(file_change_time, "change_time_ns", lambda *_: None)
    assert (
        checks._changed_mentions(
            None, root, [path.name], b"createIndex", time.monotonic() + 5
        )
        == []
    )
    assert len(reference_vocab.for_root(root)) == 0


_APPLY = "ClusterStateService.applyState"


def _callees(root, facade, surface, tag=None):
    if surface == "mcp":
        args = {
            "action": "callees",
            "function_name": _APPLY,
            "file_path": nav.CLUSTER,
            "include_bodies": False,
        }
        if tag:
            args["if_none_match"] = tag
        return asyncio.run(facade.execute(args))
    argv = ["--project-root", str(root), "--callees", _APPLY]
    argv += ["--callees-file", nav.CLUSTER, "--call-no-bodies", "--format", "json"]
    if tag:
        argv.extend(["--if-none-match", tag])
    printed = []
    code = mcp_commands.handle_mcp_commands(
        create_argument_parser().parse_args(argv),
        printed.append,
        pytest.fail,
        lambda: "json",
    )
    assert (code, len(printed)) == (0, 1)
    return printed[0]


def _callee_names(answer):
    return [entry["name"] for entry in answer["callees"]]


def _warm_callees(root, monkeypatch, surface):
    """建库、启用一跳视图并预热一次被调方查询，如同一直在跑的会话。"""
    nav._write_project(root)
    unrelated = root / (nav.P + "Other.java")
    unrelated.write_text("class Other { void f() {} }", encoding="utf-8")
    os.utime(unrelated, ns=(0, 0))
    assert nav._full_index(root, "full")["published"] is True
    monkeypatch.setattr(navigation_graph, "MIN_INDEX_BYTES", 1)
    nav._clear_memos()
    facade = build_nav_facade(str(root))
    warm = _callees(root, facade, surface)
    assert (_callee_names(warm), warm["source_evidence"]["reason"]) == (
        ["removeIndex"],
        fresh.SCOPED_REASON,
    )
    return facade, warm


@pytest.mark.parametrize("surface", ["cli", "mcp"])
@pytest.mark.slow_ok  # 一次真实发布，改写前后各问三次。
def test_same_length_edit_marks_callees_stale(tmp_path, monkeypatch, surface):
    # #2183 review-v4：applyState 等长改写并恢复 mtime，被调方答复须报告过期。
    root = tmp_path / "live"
    facade, warm = _warm_callees(root, monkeypatch, surface)
    assert _callees(root, facade, surface, warm["answer_etag"])["unchanged"] is True
    path = root / nav.CLUSTER
    original, stamp = path.read_bytes(), path.stat()
    nav._rewrite_same_length(path)
    reads = []
    safe = source_oracle.safe_index_source_path

    def track(root, path, **kwargs):
        reads.append(path)
        return safe(root, path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(source_oracle, "safe_index_source_path", track)
        changed = _callees(root, facade, surface, warm["answer_etag"])
        assert (changed.get("unchanged"), changed.get("stale")) == (None, True)
        assert changed["answer_etag"] != warm["answer_etag"]
        plain = _callees(root, facade, surface)
        again = _callees(root, facade, surface, changed["answer_etag"])
        for response in (changed, plain, again):
            assert response["source_evidence"]["reason"] == fresh.STALE_REASON
            assert response["verdict"] == "WARN"
            assert nav.CLUSTER in response["next_step"]
            assert "callees" in response
    assert nav.CLUSTER in reads
    assert nav.P + "Other.java" not in reads
    path.write_bytes(original)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    restored = _callees(root, facade, surface, warm["answer_etag"])
    assert restored["unchanged"] is True
    nav._clear_memos()


@pytest.mark.parametrize("surface", ["cli", "mcp"])
@pytest.mark.slow_ok  # 一次真实发布，只改被调方声明文件前后各问。
def test_callee_only_edit_marks_callees_stale(tmp_path, monkeypatch, surface):
    # #2183 review-v4（#2197 负责人评审 8158934470）：调用方原样，只等长改写被调方
    # 声明文件并恢复 mtime。只复核调用方文件时，这里会把旧标签当作未变。
    root = tmp_path / "live"
    facade, warm = _warm_callees(root, monkeypatch, surface)
    # 字段的静态类型是接口，被调方绑定到接口的声明文件。
    callee_file = warm["callees"][0]["file"]
    assert callee_file == nav.P + "AllocatedIndices.java"
    path = root / callee_file
    original, stamp = path.read_bytes(), path.stat()
    assert original.count(b"removeIndex(String name)") == 1
    path.write_bytes(
        original.replace(b"removeIndex(String name)", b"removeIndex(String nome)")
    )
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (
        stamp.st_size,
        stamp.st_mtime_ns,
    )
    changed = _callees(root, facade, surface, warm["answer_etag"])
    assert (changed.get("unchanged"), changed.get("stale")) == (None, True)
    assert changed["source_evidence"]["reason"] == fresh.STALE_REASON
    assert changed["verdict"] == "WARN"
    assert callee_file in changed["next_step"]
    assert _callee_names(changed) == ["removeIndex"]
    path.write_bytes(original)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert _callees(root, facade, surface, warm["answer_etag"])["unchanged"] is True
    nav._clear_memos()


@pytest.mark.parametrize("surface", ["cli", "mcp"])
@pytest.mark.slow_ok  # 读取失败时的标签复用。
def test_unverified_callee_source_cannot_reuse_the_tag(tmp_path, monkeypatch, surface):
    # #2183 review-v4：内容读不到且未证明差异时，相同标签也不能当作未变。
    root = tmp_path / "live"
    facade, warm = _warm_callees(root, monkeypatch, surface)
    monkeypatch.setattr(
        source_oracle,
        "safe_index_source_path",
        lambda *a, **k: SimpleNamespace(kind="missing", data=None),
    )
    answer = _callees(root, facade, surface, warm["answer_etag"])
    assert "unchanged" not in answer
    assert answer["source_evidence"]["reason"] == fresh.UNKNOWN_REASON
    assert _callee_names(answer) == ["removeIndex"]
    nav._clear_memos()


@pytest.mark.slow_ok  # 一次真实发布、一次增量刷新与一次独立全量重建。
def test_refreshed_callees_equal_the_rebuild(tmp_path, monkeypatch):
    # #2183 review-v4：增量刷新后，两个入口的被调方答复与独立重建逐项相同。
    root = tmp_path / "live"
    facade, _warm = _warm_callees(root, monkeypatch, "mcp")
    nav._rewrite_same_length(root / nav.CLUSTER)
    nav._refresh(root)

    def view(answer):
        return [(c["name"], c["file"], c["line"]) for c in answer["callees"]]

    answers = {
        surface: view(_callees(root, facade, surface)) for surface in ("cli", "mcp")
    }
    oracle = tmp_path / "oracle"
    shutil.copytree(root, oracle, ignore=shutil.ignore_patterns(".ast-cache"))
    assert nav._full_index(oracle, "full")["published"] is True
    nav._clear_memos()
    rebuilt = view(_callees(oracle, build_nav_facade(str(oracle)), "mcp"))
    assert answers == {"cli": rebuilt, "mcp": rebuilt}
    assert [name for name, _file, _line in rebuilt] == ["createIndex"]
    nav._clear_memos()


def test_ordinary_lookup_uses_bounded_language_index_and_keeps_old_bindings(
    tmp_path, monkeypatch
):
    # 先检查索引键，超过范围时不能加载所有路径。缺少索引时仍应保留旧绑定的确证。
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
            CREATE TABLE ast_index(file_path, language);
            CREATE INDEX idx_ast_language ON ast_index(language);
            CREATE TABLE ast_symbol_rows(file_path, line, language, name, kind);
            INSERT INTO ast_symbol_rows VALUES ('Service.java',1,'java','createIndex','method');
            CREATE TABLE edges(file_path, kind, callee_resolved_file);
            CREATE INDEX idx_edges_resolved ON edges(callee_resolved_file);
            INSERT INTO edges VALUES ('Bound.java','calls','Service.java');
            INSERT INTO ast_index VALUES ('Bound.java','java'),('Other.py','python');
        """)
        conn.executemany(
            "INSERT INTO ast_index VALUES (?,'java')",
            [(f"F{i}.java",) for i in range(2047)],
        )
        cache = SimpleNamespace(get_conn=lambda: conn)
        checked = []
        statements = []
        conn.set_trace_callback(statements.append)

        def observe(cache, root, paths, needle, deadline):
            checked.append(paths)
            return []

        monkeypatch.setattr(checks, "_changed_mentions", observe)

        def ask(conditional=False):
            statements.clear()
            return checks.redirected_call_files(
                cache,
                str(tmp_path),
                _NEW,
                "Service.java",
                checked_paths=set(),
                conditional=conditional,
            )

        assert ask() == []
        assert len(checked[-1]) == 2048
        assert checked[-1][0] == "Bound.java"
        assert "Other.py" not in checked[-1]
        conn.execute("INSERT INTO ast_index VALUES ('Last.java','java')")
        assert ask() == []
        assert checked[-1] == ["Bound.java"]
        probes = [sql for sql in statements if "FROM ast_index" in sql]
        assert len(probes) == 1
        assert "LIMIT 1 OFFSET 2048" in probes[0]
        plan = conn.execute("EXPLAIN QUERY PLAN " + probes[0]).fetchall()
        assert any("COVERING INDEX idx_ast_language" in row[3] for row in plan)
        assert ask(conditional=True) == []
        assert len(checked[-1]) == 2049
        conn.execute("DROP INDEX idx_ast_language")
        assert ask() is None
        assert checked[-1] == ["Bound.java"]
        monkeypatch.setattr(checks, "_changed_mentions", lambda *args: ["Bound.java"])
        assert ask() == ["Bound.java"]
