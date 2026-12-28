"""#1835: the certification walk runs its per-entry system calls concurrently.

A fresh process pays the certified capture before its first ``nav callers``:
four pathname walks, each one ``lstat`` + metadata-change-time probe per source
file, plus a content read of every file on the first walk. Run one after the
other, these calls were most of the cold first query on a ~1.2k-file project.
The walk now spreads directories (and chunks of large directories) over a small
thread pool. These tests pin that it stays concurrent and that it still gives
the same rows and the same verdicts as a one-worker walk.
"""

from __future__ import annotations

import os
import random
import threading
import time
from pathlib import Path

import pytest

import tree_sitter_analyzer.portable_source_snapshot as portable
from tree_sitter_analyzer.index_source_scope import make_source_scope_descriptor
from tree_sitter_analyzer.source_hash_cache import SOURCE_HASHES


def _inventory(
    root: Path, deadline: float = float("inf"), *, roots: tuple[str, ...] = (".",)
):
    scope = make_source_scope_descriptor(roots=roots)
    return portable._portable_inventory(str(root), scope, deadline)


def _sized(info: os.stat_result, size: int) -> os.stat_result:
    values, attributes = info.__reduce__()[1]
    sized = list(values)
    sized[6] = size
    return os.stat_result(sized, attributes)


def _cold_until_listed(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """#1993：模拟 Windows 冷目录：被列出之前 lstat 报大小 0，之后报 4096。"""
    real_lstat, real_scandir = os.lstat, os.scandir
    listed: set[Path] = set()

    def listing(path):
        listed.add(Path(path))
        return real_scandir(path)

    def cold_then_warm(path):
        info = real_lstat(path)
        if Path(path) != target:
            return info
        return _sized(info, 4096 if target in listed else 0)

    monkeypatch.setattr(portable.os, "scandir", listing)
    monkeypatch.setattr(portable.os, "lstat", cold_then_warm)


def _tree(root: Path, *, directories: int, files: int, seed: int = 1835) -> None:
    rng = random.Random(seed)
    paths = [root]
    for index in range(directories):
        parent = rng.choice(paths)
        child = parent / f"d{index}"
        child.mkdir()
        paths.append(child)
    for index in range(files):
        folder = rng.choice(paths)
        suffix = rng.choice((".py", ".py", ".ts", ".txt", ".md"))
        (folder / f"f{index}{suffix}").write_text(f"value_{index} = {index}\n")


@pytest.fixture(autouse=True)
def _fresh_hash_cache():
    SOURCE_HASHES.clear()
    yield
    SOURCE_HASHES.clear()


def test_walk_stats_entries_of_different_directories_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(6):
        folder = tmp_path / f"pkg{index}"
        folder.mkdir()
        (folder / "module.py").write_text("x = 1\n")
    real_lstat = os.lstat
    lock = threading.Lock()
    running = 0
    peak = 0

    def slow_lstat(path):
        nonlocal running, peak
        if not str(path).endswith(".py"):
            return real_lstat(path)
        with lock:
            running += 1
            peak = max(peak, running)
        try:
            time.sleep(0.05)
            return real_lstat(path)
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(portable, "_WALK_WORKERS", 4)
    monkeypatch.setattr(portable.os, "lstat", slow_lstat)

    rows, unsafe = _inventory(tmp_path)

    assert unsafe is None
    assert {row[0] for row in rows} == {f"pkg{i}/module.py" for i in range(6)}
    # Six 50 ms lstat calls in six directories on four workers overlap unless
    # the walk runs them one after another.
    assert peak > 1, "serialised lstat"  # ratchet: nondeterministic thread overlap


def test_large_directory_is_split_into_concurrent_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(12):
        (tmp_path / f"m{index}.py").write_text(f"v = {index}\n")
    seen_threads: set[int] = set()
    real_lstat = os.lstat
    lock = threading.Lock()

    def recording_lstat(path):
        if str(path).endswith(".py"):
            with lock:
                seen_threads.add(threading.get_ident())
            time.sleep(0.02)
        return real_lstat(path)

    monkeypatch.setattr(portable, "_WALK_WORKERS", 4)
    monkeypatch.setattr(portable, "_WALK_CHUNK", 3)
    monkeypatch.setattr(portable.os, "lstat", recording_lstat)

    rows, unsafe = _inventory(tmp_path)

    assert unsafe is None
    assert len(rows) == 12
    assert len(seen_threads) > 1  # ratchet: nondeterministic thread assignment


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_concurrent_walk_matches_a_single_worker_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    _tree(tmp_path, directories=40, files=150, seed=seed)
    monkeypatch.setattr(portable, "_WALK_CHUNK", 4)
    monkeypatch.setattr(portable, "_WALK_WORKERS", 8)
    concurrent = _inventory(tmp_path)
    SOURCE_HASHES.clear()
    monkeypatch.setattr(portable, "_WALK_WORKERS", 1)
    single = _inventory(tmp_path)

    expected = {
        (Path(folder) / name).relative_to(tmp_path).as_posix()
        for folder, _dirs, names in os.walk(tmp_path)
        for name in names
        if name.endswith((".py", ".ts"))
    }
    assert concurrent == single
    assert concurrent[1] is None
    assert {row[0] for row in concurrent[0]} == expected


def test_byte_budget_is_shared_by_all_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each file fits the budget on its own; together they exceed it.
    for index in range(4):
        folder = tmp_path / f"p{index}"
        folder.mkdir()
        (folder / "big.py").write_text("x" * 100 + "\n")
    monkeypatch.setattr(portable, "_SOURCE_BYTE_BUDGET", 250)

    with pytest.raises(OverflowError):
        _inventory(tmp_path)


def test_entry_budget_is_shared_by_all_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(4):
        folder = tmp_path / f"p{index}"
        folder.mkdir()
        (folder / "a.py").write_text("a = 1\n")
    # 4 directories + 4 files = 8 entries.
    monkeypatch.setattr(portable, "_SOURCE_ENTRY_BUDGET", 7)

    with pytest.raises(OverflowError):
        _inventory(tmp_path)


def test_supported_file_limit_counts_across_workers(tmp_path: Path) -> None:
    for index in range(5):
        folder = tmp_path / f"p{index}"
        folder.mkdir()
        (folder / "a.py").write_text("a = 1\n")
    scope = portable.SourceScopeDescriptor((".",), False, (), 4)

    with pytest.raises(OverflowError):
        portable._portable_inventory(str(tmp_path), scope, float("inf"))


def test_entry_that_vanishes_mid_walk_stops_the_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(4):
        folder = tmp_path / f"p{index}"
        folder.mkdir()
        (folder / "a.py").write_text("a = 1\n")
    real_lstat = os.lstat

    def vanishing(path):
        if Path(path).parent.name == "p2" and str(path).endswith(".py"):
            raise FileNotFoundError(path)
        return real_lstat(path)

    monkeypatch.setattr(portable.os, "lstat", vanishing)

    assert _inventory(tmp_path) == (frozenset(), "walk_oserror")


def test_directory_changed_during_the_walk_is_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A directory whose identity differs at the end of the walk is unsafe,
    # exactly as when it was re-checked right after its own scan.
    target = tmp_path / "pkg"
    target.mkdir()
    (target / "a.py").write_text("a = 1\n")
    real_lstat = os.lstat
    reads = 0

    def changing(path):
        nonlocal reads
        info = real_lstat(path)
        if Path(path) == target:
            reads += 1
            if reads >= 3:  # discovered, scanned, then the end-of-walk re-check
                # #1993：目录大小不再算身份；目录项增删会改 mtime，用它模拟变化。
                values, attributes = info.__reduce__()[1]
                changed = dict(attributes, st_mtime_ns=info.st_mtime_ns + 1)
                return os.stat_result(values, changed)
        return info

    monkeypatch.setattr(portable.os, "lstat", changing)

    rows, unsafe = _inventory(tmp_path)

    assert unsafe == "dir_identity_changed"
    assert {row[0] for row in rows} == {"pkg/a.py"}


def test_directory_size_settling_after_its_listing_is_not_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #1993：Windows 11 上，近期未打开的目录 lstat 报大小 0，枚举它之后报真实
    # 索引大小；内容没有变化（Elasticsearch 实测 13,099 个目录中 3,380 个如此）。
    target = tmp_path / "pkg"
    target.mkdir()
    (target / "a.py").write_text("a = 1\n")
    _cold_until_listed(monkeypatch, target)

    rows, unsafe = _inventory(tmp_path)

    assert (unsafe, {row[0] for row in rows}) == (None, {"pkg/a.py"})


def test_entry_added_behind_a_size_only_change_is_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #2198 评审（#1993）：只差大小时要复核目录项；扫描后新增 b.py、mtime 等
    # 其余身份字段被恢复、大小 4096 → 8192，也不能把只含 a.py 的清单认证为最新。
    target = tmp_path / "pkg"
    target.mkdir()
    (target / "a.py").write_text("a = 1\n")
    real_lstat = os.lstat
    seen: list[os.stat_result] = []

    def restored_identity(path):
        info = real_lstat(path)
        if Path(path) != target:
            return info
        if len(seen) < 2:  # discovered, then scanned
            seen.append(_sized(info, 4096))
            return seen[-1]
        (target / "b.py").write_text("b = 2\n")
        return _sized(seen[-1], 8192)

    monkeypatch.setattr(portable.os, "lstat", restored_identity)

    rows, unsafe = _inventory(tmp_path)

    assert (unsafe, {row[0] for row in rows}) == ("dir_identity_changed", {"pkg/a.py"})


def test_directory_that_cannot_be_relisted_after_a_size_change_is_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #2198（#1993）：只差大小时要重新列出目录项；列不出（目录已删除或无权读取）
    # 时无法确认内容未变，不能认证。
    target = tmp_path / "pkg"
    target.mkdir()
    (target / "a.py").write_text("a = 1\n")
    _cold_until_listed(monkeypatch, target)
    cold_listing = os.scandir
    listings = 0

    def unreadable_on_relist(path):
        nonlocal listings
        if Path(path) == target:
            listings += 1
            if listings > 1:
                raise PermissionError(path)
        return cold_listing(path)

    monkeypatch.setattr(portable.os, "scandir", unreadable_on_relist)

    rows, unsafe = _inventory(tmp_path)

    assert (unsafe, {row[0] for row in rows}) == ("dir_identity_changed", {"pkg/a.py"})


@pytest.mark.parametrize(("root", "expected"), [("src", "src/a.py"), (".", "a.py")])
def test_scope_root_size_settling_after_its_listing_is_not_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: str, expected: str
) -> None:
    # #1993：范围根（"." 时也是项目根）同样在只差大小时按目录项复核。
    target = tmp_path / root
    target.mkdir(exist_ok=True)
    (target / "a.py").write_text("a = 1\n")
    _cold_until_listed(monkeypatch, target)

    rows, unsafe = _inventory(tmp_path, roots=(root,))

    assert (unsafe, {row[0] for row in rows}) == (None, {expected})


def test_expired_deadline_cancels_the_walk(tmp_path: Path) -> None:
    _tree(tmp_path, directories=10, files=30)

    assert _inventory(tmp_path, deadline=-1.0) == (frozenset(), "walk_oserror")


def test_flag_reason_does_not_depend_on_completion_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a", "b"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "x.py").write_text("x = 1\n")

    def unclean_or_clean(_fd, path, *args):
        if Path(path).parent.name == "a":
            return "marker", "<unsafe>", False
        return "marker", "digest", True

    monkeypatch.setattr(portable, "hash_source_at", unclean_or_clean)
    reasons = set()
    for _ in range(5):
        reasons.add(_inventory(tmp_path)[1])

    assert reasons == {"hash_unclean"}
