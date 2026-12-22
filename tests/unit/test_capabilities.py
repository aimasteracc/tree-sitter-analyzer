"""机器可读能力清单（dogfood §12.4）：agent 的规划面必须自洽且完整。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from tree_sitter_analyzer.capabilities import build_capability_manifest


def test_manifest_covers_every_registered_action() -> None:
    """8 个 facade 的 94 个 action 全部出现，且每个都有规划所需的字段。"""
    manifest = build_capability_manifest(".")
    actions = {name: set(tool["actions"]) for name, tool in manifest["tools"].items()}

    assert sum(len(entries) for entries in actions.values()) == 94
    for tool in manifest["tools"].values():
        for action, entry in tool["actions"].items():
            assert entry["tier"] in {"instant", "indexed"}
            # 建索引的动作（build/full/...）是 bootstrap，不要求已有索引。
            expected = (
                ["index"]
                if entry["tier"] == "indexed"
                and action not in {"build", "full", "update", "cache", "rebuild"}
                else []
            )
            assert entry["preconditions"] == expected
            # 2026-12-22：同门面的反向查询也能通过仅检查成员资格的旧断言。
            assert entry["example"]["action"] == action
            assert entry["self_describing"] is (action == "help")


def test_known_actions_land_in_the_expected_tier() -> None:
    manifest = build_capability_manifest(".")

    assert manifest["tools"]["search"]["actions"]["text"]["tier"] == "instant"
    assert manifest["tools"]["nav"]["actions"]["callers"]["tier"] == "indexed"
    assert manifest["tools"]["index"]["actions"]["build"]["preconditions"] == []
    assert manifest["tools"]["index"]["actions"]["help"]["self_describing"] is True


def test_manifest_is_serialisable_for_planning() -> None:
    """无附加参数的动作只需选择器，整个清单可无损往返。"""
    manifest = build_capability_manifest(".")
    assert manifest["tools"]["index"]["actions"]["status"]["example"] == {
        "action": "status"
    }
    assert json.loads(json.dumps(manifest)) == manifest


@pytest.mark.slow_ok
@pytest.mark.asyncio
async def test_examples_match_live_action_schemas(tmp_path) -> None:
    """2026-12-22：只调用帮助，逐项校验示例，不能在测试中执行写操作。"""
    from jsonschema import Draft202012Validator

    from tree_sitter_analyzer.mcp._tool_registry import create_tool_registry

    tools = build_capability_manifest(".")["tools"]
    bespoke = {}
    for name, facade in create_tool_registry(str(tmp_path))[0]:
        entries = tools[name]["actions"]
        assert entries["help"]["example"] == {"action": "help"}
        for action in sorted(set(facade.action_map) | set(facade.bespoke_map)):
            example = entries[action]["example"]
            help_result = await facade.execute(
                {"action": "help", "target_action": action}
            )
            if help_result.get("error_code") == "ACTION_SCHEMA_UNAVAILABLE":
                bespoke[f"{name}.{action}"] = example
                continue
            Draft202012Validator(help_result["action_schema"]).validate(example)
            # 仅有 JSON Schema 看不到按模式生效的必填项，如 ast_path 的行号。
            if action in facade.action_map:
                inner = facade.action_map[action]
                args = json.loads(
                    json.dumps(example)
                    .replace("<symbol>", "target")
                    .replace("<new_name>", "renamed")
                    .replace("<file>", "sample.py")
                )
                assert (
                    inner.validate_arguments(facade._project_args(inner, args)) is True
                )

    assert bespoke == {
        "nav.test_map": {"action": "test_map", "symbol": "<symbol>"},
        "nav.co_change": {"action": "co_change", "symbol": "<symbol>"},
        "structure.read": {"action": "read", "file_path": "<file>", "start_line": 1},
        "structure.signatures": {"action": "signatures", "file_path": "<file>"},
        "structure.class_detail": {"action": "class_detail", "class_name": "<class>"},
        "edit.release_snapshot": {
            "action": "release_snapshot",
            "diff_snapshot_id": "<diff_snapshot_id>",
            "route_lease_id": "<route_lease_id>",
        },
    }


def test_preflight_uses_the_requested_action_template(monkeypatch) -> None:
    """2026-12-22：裸名、限定名和清单应指导同一次多跳查询。"""
    from tree_sitter_analyzer import capabilities

    monkeypatch.setattr(capabilities, "_index_present", lambda root: True)
    expected = {"action": "uql", "query": "symbol('<symbol>').callers().tests()"}
    entries = build_capability_manifest(".")["tools"]["search"]["actions"]
    assert entries["uql"]["example"] == expected
    for name in ("uql", "search.uql"):
        assert capabilities.preflight_action(name, ".")["example"] == expected


def test_pr_example_supplies_url_for_implicit_pr_mode(tmp_path) -> None:
    """#2146：门面在执行阶段才设置 PR 模式，通用参数校验没有要求网址。"""
    from tree_sitter_analyzer.capabilities import preflight_action

    expected = {"action": "pr", "pr_url": "<pr_url>"}
    assert preflight_action("edit.pr", str(tmp_path))["example"] == expected


def test_nested_examples_are_isolated_between_requests() -> None:
    """替换批量目标中的占位符不能污染下一位调用者的示例。"""

    def batch():
        return build_capability_manifest(".")["tools"]["nav"]["actions"]["pulse_batch"][
            "example"
        ]

    batch()["targets"][0]["file"] = "local.py"
    assert batch()["targets"] == [{"file": "<file>", "symbol": "<symbol>"}]


def test_cli_capabilities_flag_emits_the_manifest() -> None:
    """dogfood §12.4：`--capabilities --format json` 是 agent 的规划入口。"""
    import json
    import subprocess
    import sys
    from pathlib import Path

    project_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "tree_sitter_analyzer",
            "--capabilities",
            "--format",
            "json",
        ],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        timeout=180,
    )

    payload = json.loads(proc.stdout)
    assert (proc.returncode, len(payload["tools"])) == (0, 8)
    assert sum(len(tool["actions"]) for tool in payload["tools"].values()) == 94
    assert payload["tiers"]["instant"]


def test_preflight_reports_the_tier_and_live_precondition() -> None:
    """dogfood §12.3：预检回答「要花哪一档、现在能不能直接跑」。"""
    from tree_sitter_analyzer.capabilities import preflight_action

    indexed = preflight_action("nav.callers", ".")
    instant = preflight_action("search.text", ".")

    # 索引是否存在取决于运行环境（仓库里可能没有 .ast-cache），断言两者的
    # 一致性而不是断言某一侧的取值。
    assert indexed["tier"] == "indexed"
    assert indexed["precondition_met"] is (indexed["index_present"] is True)
    assert (instant["tier"], instant["index_present"]) == ("instant", None)
    assert instant["precondition_met"] is True


def test_preflight_rejects_unknown_and_ambiguous_actions() -> None:
    from tree_sitter_analyzer.capabilities import preflight_action

    unknown = preflight_action("nav.no_such_action", ".")
    ambiguous = preflight_action("help", ".")

    assert (unknown["success"], unknown["error_code"]) == (False, "UNKNOWN_ACTION")
    assert (ambiguous["success"], ambiguous["error_code"]) == (
        False,
        "AMBIGUOUS_ACTION",
    )
    assert len(ambiguous["candidates"]) == 8


def test_cli_capabilities_preflights_one_action() -> None:
    import json
    import subprocess
    import sys
    from pathlib import Path

    project_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "tree_sitter_analyzer",
            "--capabilities",
            "nav.callers",
            "--format",
            "json",
        ],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        timeout=180,
    )

    payload = json.loads(proc.stdout)
    assert (proc.returncode, payload["action"], payload["tier"]) == (
        0,
        "nav.callers",
        "indexed",
    )


def test_cli_preflight_dispatch_is_in_process_safe(monkeypatch) -> None:
    """进程内覆盖 dispatch 的两条分支（子进程测试不计覆盖率）。"""
    import tree_sitter_analyzer.cli_main as cli_main
    import tree_sitter_analyzer.output_manager as output_manager

    captured: list[dict] = []
    monkeypatch.setattr(output_manager, "output_json", captured.append)
    namespace = type("Args", (), {"capabilities": "nav.callers", "project_root": "."})()

    with pytest.raises(SystemExit) as excinfo:
        cli_main._emit_capability_manifest_if_requested(namespace)

    assert (excinfo.value.code, captured[0]["action"]) == (0, "nav.callers")

    full = type("Args", (), {"capabilities": "", "project_root": "."})()
    with pytest.raises(SystemExit):
        cli_main._emit_capability_manifest_if_requested(full)
    assert len(captured[1]["tools"]) == 8


def test_preflight_resolves_a_unique_bare_action_name() -> None:
    """`--capabilities callers`（唯一 facade）解析为 nav.callers。"""
    from tree_sitter_analyzer.capabilities import preflight_action

    result = preflight_action("callers", ".")

    assert (result["success"], result["action"], result["tier"]) == (
        True,
        "nav.callers",
        "indexed",
    )


def test_index_presence_is_false_when_the_cache_cannot_open(tmp_path) -> None:
    """读不到缓存时保守返回，不能修复或替换原库。"""
    from tree_sitter_analyzer.capabilities import preflight_action

    db = tmp_path / ".ast-cache" / "index.db"
    db.parent.mkdir()
    db.write_bytes(b"broken database")
    assert preflight_action("nav.callers", str(tmp_path))["index_present"] is False
    assert db.read_bytes() == b"broken database"


def test_preflight_leaves_unindexed_project_untouched(tmp_path) -> None:
    """2026-12-22：询问索引前置条件不能创建缓存或修改 Git 排除项。"""
    from tree_sitter_analyzer.capabilities import preflight_action

    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True)
    exclude.write_bytes(b"local\n")
    result = preflight_action("nav.callees", str(tmp_path))
    assert (result["index_present"], result["precondition_met"]) == (False, False)
    assert sorted(p.name for p in tmp_path.iterdir()) == [".git"]
    assert exclude.read_bytes() == b"local\n"


@pytest.mark.parametrize("populated", [False, True])
def test_preflight_reads_at_most_one_file_row(tmp_path, monkeypatch, populated) -> None:
    """2026-12-22：只用文件表判空，旧库也不能触发建表、迁移或整库统计。"""
    from tree_sitter_analyzer.capabilities import preflight_action

    db = tmp_path / ".ast-cache" / "index.db"
    db.parent.mkdir()
    connect = sqlite3.connect
    with closing(connect(db)) as conn, conn:
        conn.execute("CREATE TABLE ast_index (file_path TEXT)")
        if populated:
            conn.execute("INSERT INTO ast_index VALUES ('one.py'), ('two.py')")
    statements = []
    opened = []

    def traced(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced)
    assert preflight_action("nav.callers", str(tmp_path))["index_present"] is populated
    assert statements == ["SELECT 1 FROM ast_index LIMIT 1"]
    (reader,) = opened
    with pytest.raises(sqlite3.ProgrammingError):
        reader.execute("SELECT 1")


def test_preflight_does_not_recreate_wal_sidecars(tmp_path) -> None:
    """2026-12-22：只读连接也可能在关闭后的旧库旁新建共享内存和日志。"""
    from tree_sitter_analyzer.capabilities import preflight_action

    db = tmp_path / ".ast-cache" / "index.db"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE ast_index (file_path TEXT)")
        conn.execute("INSERT INTO ast_index VALUES ('one.py')")
    assert preflight_action("nav.callers", str(tmp_path))["index_present"] is True
    assert list(db.parent.iterdir()) == [db]


def test_preflight_sees_committed_wal_rows(tmp_path) -> None:
    """只读旧库时，不能跳过未合并进主文件的已提交记录。"""
    from tree_sitter_analyzer.capabilities import preflight_action

    db = tmp_path / ".ast-cache" / "index.db"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE ast_index (file_path TEXT)")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO ast_index VALUES ('one.py')")
        conn.commit()
        assert preflight_action("nav.callers", str(tmp_path))["index_present"] is True


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_preflight_does_not_recover_legacy_database(tmp_path, suffix) -> None:
    """缺失共享内存的日志或待恢复事务不能按静止的主文件判定。"""
    from tree_sitter_analyzer.capabilities import preflight_action

    db = tmp_path / ".ast-cache" / "index.db"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE ast_index (file_path TEXT)")
        conn.execute("INSERT INTO ast_index VALUES ('one.py')")
    log = db.with_name(db.name + suffix)
    log.write_bytes(b"pending")
    assert preflight_action("nav.callers", str(tmp_path))["index_present"] is False
    assert set(db.parent.iterdir()) == {db, log}


def test_preflight_follows_publication_and_rejects_broken_selector(tmp_path) -> None:
    """同一项目发布后立即可见，选择器损坏时不可继续沿用旧结论。"""
    from tree_sitter_analyzer.ast_cache import ASTCache
    from tree_sitter_analyzer.capabilities import preflight_action

    root = str(tmp_path)
    (tmp_path / "sample.py").write_text("value = 1\n", encoding="utf-8")
    with closing(ASTCache(root)) as cache:
        cache.index_project(max_files=10, workers=0)
    assert preflight_action("nav.callees", root)["index_present"] is True
    selector = tmp_path / ".ast-cache" / "index-generations" / "active.json"
    selector.write_bytes(b"{}")
    assert preflight_action("nav.callees", root)["index_present"] is False


def test_preflight_rejects_an_unknown_bare_action_name() -> None:
    """裸名既非唯一也非歧义（0 匹配）→ UNKNOWN_ACTION。"""
    from tree_sitter_analyzer.capabilities import preflight_action

    result = preflight_action("zzz_no_such_action", ".")

    assert (result["success"], result["error_code"]) == (False, "UNKNOWN_ACTION")


def test_planning_uses_catalogue_but_reads_index_state_live(monkeypatch, tmp_path):
    """规划不实例化工具，预检仍对当前项目读取实时索引状态。"""
    from tree_sitter_analyzer import capabilities
    from tree_sitter_analyzer.mcp import _tool_registry

    def unavailable(*args, **kwargs):
        raise AssertionError("规划时不应构造工具注册表")

    root = str(tmp_path)
    checks = []

    def present(path):
        checks.append(path)
        return len(checks) == 2

    monkeypatch.setattr(_tool_registry, "create_tool_registry", unavailable)
    monkeypatch.setattr(capabilities, "_index_present", present)
    assert len(build_capability_manifest(root)["tools"]) == 8
    assert capabilities.preflight_action("nav.callers", root)["index_present"] is False
    assert capabilities.preflight_action("search.text", root)["index_present"] is None
    assert capabilities.preflight_action("nav.callers", root)["index_present"] is True
    assert checks == [root, root]
