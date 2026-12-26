"""Discovery honors the ignore files that define a project's first-party sources.

GH-1449: discovery pruned only ``EXCLUDE_DIRS`` plus hidden names, so a
gitignored build directory such as tsc's ``lib/`` was indexed as source. The
indexer and the candidate walker now consult one rule matcher, so this file
pins the matcher's own contract and then proves both discovery paths obey it.
"""

from __future__ import annotations

import builtins
import errno
import os

import pytest

from tests.unit._ast_cache_helpers import _OsProxy
from tree_sitter_analyzer.cache.indexer import _walk_source_files
from tree_sitter_analyzer.ignore_rules import is_gitignored, load_ignore_rules
from tree_sitter_analyzer.index_candidate_walker import walk_candidate_entries

_DEFAULTS = {
    "excluded_dir_names": frozenset(),
    "entry_budget": 100,
    "path_byte_budget": 10_000,
    "discovery_seconds": 5.0,
    "budget_error": "DISCOVERY_LIMIT",
}

_posix_only = pytest.mark.skipif(
    os.name != "posix", reason="#1449：依赖 POSIX 符号链接或权限语义"
)


def _write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _indexed(root):
    return sorted(
        os.path.relpath(value, str(root)) for value in _walk_source_files(str(root))
    )


def _walked(root):
    return sorted(
        os.path.relpath(value, str(root))
        for value in walk_candidate_entries(str(root), **_DEFAULTS)
    )


def _select_path_fallback(walker, monkeypatch):
    # Patch the walker's own view of ``os``: patching the process-global
    # ``os.name`` makes pathlib build a WindowsPath while pytest reports.
    monkeypatch.setattr(walker, "os", _OsProxy(name="nt"))


# --- Rule matcher contract -------------------------------------------------


def test_later_rule_file_overrides_an_earlier_one(tmp_path):
    # Precedence is per rule file, not per pattern: a negation in .ignore
    # re-includes a path that .gitignore dropped.
    _write(tmp_path, ".gitignore", "*.log\n")
    _write(tmp_path, ".ignore", "!keep.log\n")

    rules = load_ignore_rules(str(tmp_path), "", [])

    assert is_gitignored("drop.log", rules, directory=False) is True
    assert is_gitignored("keep.log", rules, directory=False) is False


def test_rules_do_not_reach_outside_the_directory_that_declared_them(tmp_path):
    # A rule file governs its own directory and everything below it. A path that
    # never passes through that directory must not be matched by its patterns.
    _write(tmp_path, "pkg/.gitignore", "out/\n")

    rules = load_ignore_rules(str(tmp_path), "pkg", [])

    assert is_gitignored("pkg/out", rules, directory=True) is True
    assert is_gitignored("src/main.py", rules, directory=False) is False


def test_the_empty_relative_path_is_the_walk_root(tmp_path):
    # The walk root is never a discovery candidate, even under a catch-all rule.
    _write(tmp_path, ".gitignore", "*\n")

    rules = load_ignore_rules(str(tmp_path), "", [])

    assert is_gitignored("", rules, directory=False) is False
    assert is_gitignored("anything.py", rules, directory=False) is True


@_posix_only
def test_unreadable_rule_file_is_skipped_rather_than_fatal(tmp_path):
    # An ignore file that cannot be read must degrade to "no rules here"; a
    # discovery pass is not allowed to fail because of one unreadable file.
    _write(tmp_path, ".gitignore", "*.log\n")
    (tmp_path / "drop.log").write_text("x\n", encoding="utf-8")
    ignore_file = tmp_path / ".gitignore"
    ignore_file.chmod(0o000)
    try:
        try:
            ignore_file.read_text(encoding="utf-8")
        except OSError:
            pass
        else:
            pytest.skip("the test user can read a 0o000 file")

        rules = load_ignore_rules(str(tmp_path), "", [])
    finally:
        ignore_file.chmod(0o600)

    assert rules == []
    assert is_gitignored("drop.log", rules, directory=False) is False


def test_rule_file_read_failure_skips_only_that_file(tmp_path, monkeypatch):
    # Exhausted descriptors and I/O errors reach the same handler as EACCES.
    _write(tmp_path, ".gitignore", "*.log\n")
    _write(tmp_path, ".ignore", "*.tmp\n")
    real_open = builtins.open

    def flaky_open(file, *args, **kwargs):
        if os.path.basename(os.fspath(file)) == ".gitignore":
            raise OSError(errno.EMFILE, "Too many open files")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    rules = load_ignore_rules(str(tmp_path), "", [])

    assert is_gitignored("drop.log", rules, directory=False) is False
    assert is_gitignored("scratch.tmp", rules, directory=False) is True


@_posix_only
def test_symlinked_rule_file_is_skipped(tmp_path):
    # A symlinked rule file can point outside the project, so it is not followed.
    real = tmp_path / "shared-ignore"
    real.write_text("*.log\n", encoding="utf-8")
    (tmp_path / ".gitignore").symlink_to(real)

    rules = load_ignore_rules(str(tmp_path), "", [])

    assert rules == []


# --- Indexer discovery -----------------------------------------------------


def test_indexer_prunes_a_gitignored_build_directory(tmp_path):
    # The GH-1449 regression: tsc emits lib/, .gitignore names it, and the
    # build output must not be indexed as first-party source.
    _write(tmp_path, ".gitignore", "lib/\ndist/\n")
    _write(tmp_path, "src/index.ts", "export const a = 1\n")
    _write(tmp_path, "lib/index.js", "var a = 1\n")
    _write(tmp_path, "dist/index.js", "var a = 1\n")

    assert _indexed(tmp_path) == [os.path.join("src", "index.ts")]


def test_indexer_keeps_lib_when_the_project_does_not_ignore_it(tmp_path):
    # Ruby and Python keep first-party sources under lib/, so the walk follows
    # the project's rules instead of hardcoding an ecosystem directory name.
    _write(tmp_path, ".gitignore", "build/\n")
    _write(tmp_path, "lib/thing.rb", "def thing; end\n")

    assert os.path.join("lib", "thing.rb") in _indexed(tmp_path)


def test_indexer_skips_a_gitignored_file(tmp_path):
    _write(tmp_path, ".gitignore", "generated.py\n")
    _write(tmp_path, "generated.py", "value = 1\n")
    _write(tmp_path, "handwritten.py", "value = 2\n")

    assert _indexed(tmp_path) == ["handwritten.py"]


def test_indexer_applies_a_nested_gitignore_below_its_directory(tmp_path):
    _write(tmp_path, "pkg/.gitignore", "out/\n")
    _write(tmp_path, "pkg/src.js", "var s = 1\n")
    _write(tmp_path, "pkg/out/generated.js", "var g = 1\n")

    indexed = _indexed(tmp_path)

    assert os.path.join("pkg", "src.js") in indexed
    assert os.path.join("pkg", "out", "generated.js") not in indexed


@_posix_only
def test_indexer_yields_a_source_named_directory_symlink(tmp_path):
    # A directory symlink whose name carries a source extension is a candidate;
    # os.walk does not descend it, so the link itself stands in for the tree.
    target = tmp_path / "source_dir"
    _write(target, "hidden.py", "value = 1\n")
    (tmp_path / "alias.py").symlink_to(target, target_is_directory=True)

    assert _indexed(tmp_path) == [
        "alias.py",
        os.path.join("source_dir", "hidden.py"),
    ]


@_posix_only
def test_indexer_skips_a_gitignored_directory_symlink(tmp_path):
    target = tmp_path / "source_dir"
    _write(target, "hidden.py", "value = 1\n")
    (tmp_path / "alias.py").symlink_to(target, target_is_directory=True)
    _write(tmp_path, ".gitignore", "alias.py\n")

    assert _indexed(tmp_path) == [os.path.join("source_dir", "hidden.py")]


# --- Candidate walker fallback path ----------------------------------------


def test_path_fallback_skips_a_gitignored_file(tmp_path, monkeypatch):
    import tree_sitter_analyzer.index_candidate_walker as walker

    _write(tmp_path, ".gitignore", "generated.py\n")
    _write(tmp_path, "generated.py", "value = 1\n")
    _write(tmp_path, "handwritten.py", "value = 2\n")

    _select_path_fallback(walker, monkeypatch)
    walked = _walked(tmp_path)

    assert "handwritten.py" in walked
    assert "generated.py" not in walked


def test_path_fallback_descends_into_a_kept_directory(tmp_path, monkeypatch):
    import tree_sitter_analyzer.index_candidate_walker as walker

    _write(tmp_path, ".gitignore", "lib/\n")
    _write(tmp_path, "pkg/inner.js", "var i = 1\n")
    _write(tmp_path, "lib/index.js", "var a = 1\n")

    _select_path_fallback(walker, monkeypatch)
    walked = _walked(tmp_path)

    assert os.path.join("pkg", "inner.js") in walked
    assert os.path.join("lib", "index.js") not in walked


@pytest.fixture(
    params=["portable"]
    + (["posix"] if os.name == "posix" and os.path.exists("/dev/fd") else [])
)
def capture(request, tmp_path):
    """可移植路径在每台机器上都要测，有描述符支持时再核对原生路径。"""
    from tree_sitter_analyzer.index_source_scope import make_source_scope_descriptor
    from tree_sitter_analyzer.index_source_snapshot import (
        capture_current_source_snapshot,
    )
    from tree_sitter_analyzer.portable_source_snapshot import (
        capture_portable_source_snapshot,
    )

    reader = (
        capture_current_source_snapshot
        if request.param == "posix"
        else capture_portable_source_snapshot
    )

    def read(**scope):
        return reader(
            str(tmp_path), make_source_scope_descriptor(**scope), deadline=float("inf")
        )

    return read


def test_certification_replays_discovery_ignore_rules(tmp_path, capture):
    """2026-12-22：忽略目录、文件和反选项与候选扫描一致，忽略项不占名额。"""
    _write(tmp_path, ".gitignore", "docs/internal/\n*.tmp.py\n")
    _write(tmp_path, "docs/internal/bench.py", "pass\n")
    _write(tmp_path, "pkg/.ignore", "!keep.tmp.py\n*.js\n")
    _write(tmp_path, "pkg/deep/.rgignore", "!kept.js\n")
    for name in (
        "pkg/keep.tmp.py",
        "pkg/drop.tmp.py",
        "pkg/deep/drop.js",
        "pkg/deep/kept.js",
        "other/drop.tmp.py",
        "main.py",
    ):
        _write(tmp_path, name, "x = 1\n")
    expected = {"pkg/keep.tmp.py", "pkg/deep/kept.js", "main.py"}
    assert {p.replace(os.sep, "/") for p in _indexed(tmp_path)} == expected
    assert {
        p.replace(os.sep, "/") for p in _walked(tmp_path) if p.endswith((".py", ".js"))
    } == expected
    view = capture(certification_max_files=3)
    assert (view.state, {r[0] for r in view.rows}) == ("exact", expected)


def test_certification_inherits_rules_above_scope_and_keeps_explicit_excludes(
    tmp_path, capture
):
    """指定子树时仍遵循祖先规则，反选不能越过显式排除。"""
    _write(tmp_path, ".gitignore", "*.py\ncache/\n")
    _write(tmp_path, "pkg/.ignore", "!src/keep.py\n!src/omit.py\n")
    for path in (
        "pkg/src/keep.py",
        "pkg/src/drop.py",
        "pkg/src/omit.py",
        "cache/src/other.js",
    ):
        _write(tmp_path, path, "x = 1\n")
    view = capture(roots=("pkg/src", "cache/src"), exclude_patterns=("*/omit.py",))
    assert (view.state, [r[0] for r in view.rows]) == ("exact", ["pkg/src/keep.py"])


def test_certification_refreshes_rules_without_metadata_cache(tmp_path, capture):
    """同尺寸改写应改变已认证的集合，不能沿用旧规则。"""
    for name in ("a.py", "b.py"):
        _write(tmp_path, name, "x = 1\n")
    _write(tmp_path, ".ignore", "a.py\n")
    first = capture()
    _write(tmp_path, ".ignore", "b.py\n")
    second = capture()
    assert [[r[0] for r in view.rows] for view in (first, second)] == [
        ["b.py"],
        ["a.py"],
    ]


def test_ignore_change_between_inventory_passes_is_unsafe(
    tmp_path, capture, monkeypatch
):
    """认证期间取消忽略，不能把第一遍的空清单当作精确答案。"""
    from tree_sitter_analyzer import source_oracle

    _write(tmp_path, "generated.py", "x = 1\n")
    _write(tmp_path, ".gitignore", "generated.py\n")
    read = source_oracle.safe_index_source_path

    def unignore(*args, **kwargs):
        result = read(*args, **kwargs)
        _write(tmp_path, ".gitignore", "")
        return result

    monkeypatch.setattr(source_oracle, "safe_index_source_path", unignore)
    assert capture().state == "unsafe"


def test_ignore_rewrite_after_second_read_invalidates_snapshot(
    tmp_path, capture, monkeypatch
):
    """#2147：第二遍读取规则后原地改写不会改变父目录身份。"""
    from tree_sitter_analyzer import source_oracle

    _write(tmp_path, "main.py", "x = 1\n")
    _write(tmp_path, "generated.py", "x = 2\n")
    _write(tmp_path, ".ignore", "generated.py\n")
    read = source_oracle.safe_index_source_path
    reads = 0

    def rewrite_after_read(root, path, **kwargs):
        nonlocal reads
        result = read(root, path, **kwargs)
        if path == ".ignore":
            reads += 1
            if reads == 2:
                _write(tmp_path, ".ignore", "")
        return result

    monkeypatch.setattr(source_oracle, "safe_index_source_path", rewrite_after_read)
    assert (capture().state, reads) == ("unsafe", 2)
    assert sorted(path for path, _, _ in capture().rows) == ["generated.py", "main.py"]


@_posix_only
def test_snapshot_skips_symlinked_ignore_file(tmp_path, capture):
    """规则文件不得借链接隐藏应当认证的源码。"""
    _write(tmp_path, "rules.txt", "*.py\n")
    (tmp_path / ".ignore").symlink_to(tmp_path / "rules.txt")
    _write(tmp_path, "real.py", "x = 1\n")
    view = capture()
    assert (view.state, [row[0] for row in view.rows]) == ("exact", ["real.py"])


def test_rule_reads_share_the_walk_capacity(tmp_path):
    """各级规则共同消耗本遍的额度，不能逐目录重置。"""
    from tree_sitter_analyzer.ignore_rules import SnapshotIgnoreRules

    _write(tmp_path, ".ignore", "a\n")
    _write(tmp_path, "src/.ignore", "b\n")
    replay = SnapshotIgnoreRules(str(tmp_path), float("inf"), 3)
    with pytest.raises(OverflowError):
        replay.for_directory("src")


def test_rule_read_expires_with_the_snapshot(tmp_path):
    """读取已有规则必须受本轮截止时间约束。"""
    from tree_sitter_analyzer.ignore_rules import SnapshotIgnoreRules

    _write(tmp_path, ".ignore", "*.js\n")
    with pytest.raises(TimeoutError):
        SnapshotIgnoreRules(str(tmp_path), -1, 100).for_directory("")


def test_rule_revalidation_respects_scan_deadline(tmp_path):
    """#2147：复核规则不能重置认证的时间预算。"""
    from tree_sitter_analyzer.ignore_rules import SnapshotIgnoreRules

    _write(tmp_path, ".ignore", "*.py\n")
    rules = SnapshotIgnoreRules(str(tmp_path), float("inf"), 100)
    rules.for_directory("")
    rules.deadline = -1
    with pytest.raises(TimeoutError):
        rules.revalidate()


def test_rule_disappearing_after_admission_is_not_an_empty_rule(tmp_path, monkeypatch):
    """规则已经被发现，打开时消失则拒绝本次认证。"""
    from tree_sitter_analyzer import source_oracle
    from tree_sitter_analyzer.ignore_rules import SnapshotIgnoreRules

    _write(tmp_path, ".ignore", "*.py\n")
    read = source_oracle.safe_index_source_path

    def remove(*args, **kwargs):
        (tmp_path / ".ignore").unlink()
        return read(*args, **kwargs)

    monkeypatch.setattr(source_oracle, "safe_index_source_path", remove)
    with pytest.raises(OSError, match="ignore rule changed"):
        SnapshotIgnoreRules(str(tmp_path), float("inf"), 100).for_directory("")


def test_unreadable_rule_cannot_certify_a_partial_scope(tmp_path, monkeypatch):
    """捕获异常时拒绝沿用不完整的规则集。"""
    from tree_sitter_analyzer import source_oracle
    from tree_sitter_analyzer.ignore_rules import SnapshotIgnoreRules

    _write(tmp_path, ".ignore", "*.py\n")

    def unavailable(*args, **kwargs):
        raise source_oracle.SourceOracleError("DIFF_SNAPSHOT_UNSAFE_PATH")

    monkeypatch.setattr(source_oracle, "safe_index_source_path", unavailable)
    with pytest.raises(OSError, match="ignore rule unavailable"):
        SnapshotIgnoreRules(str(tmp_path), float("inf"), 100).for_directory("")


def test_invalid_rule_does_not_escape_the_snapshot_boundary(tmp_path, capture):
    """损坏的模式不能产生精确结果或把解析异常抛给工具调用者。"""
    _write(tmp_path, ".ignore", "!\n")
    result = capture()
    assert (result.state, result.reason) == ("unknown", "SOURCE_SCOPE_UNREADABLE")


@pytest.mark.asyncio
async def test_default_index_certifies_only_discovered_files(tmp_path):
    """2026-12-22：默认建库与独立只读认证都要通过，取消忽略后旧认证立即失效。"""
    from tree_sitter_analyzer.mcp.tools.codegraph_status_tool import CodeGraphStatusTool
    from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

    _write(tmp_path, ".gitignore", "docs/internal/\n")
    _write(tmp_path, "docs/internal/bench.py", "def bench(): pass\n")
    _write(tmp_path, "main.py", "def run(): pass\n")
    result = await CodeGraphFullIndexTool(str(tmp_path)).execute({"mode": "full"})
    assert (result["published"], result["total_files"]) == (True, 1)
    tool = CodeGraphStatusTool(str(tmp_path))
    status = await tool.execute({"access_mode": "read_existing"})
    assert status["completeness"] == "complete"
    _write(tmp_path, ".gitignore", "")
    changed = await tool.execute({"access_mode": "read_existing"})
    assert changed["completeness"] == "incomplete"
