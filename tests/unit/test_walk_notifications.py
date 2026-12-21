"""目录通知只加速成员检查，通知不可用时必须完整复核。"""

import os
import sys
import time
from pathlib import Path

import pytest

from tree_sitter_analyzer.mcp.tools import project_walk_cache as walks


def _paths(root: Path):
    sub = root / "src"
    sub.mkdir()
    (sub / ".gitignore").write_text("skip\n")
    return [root, sub, sub / ".gitignore"]


def _evidence(paths):
    # 与实际缓存一样，旧目录须在竞争窗口之外。Windows 连续两次写入可落在同一时钟刻度。
    now = time.time_ns()
    old = now - walks.RACY_WINDOW_NS * 2
    for path in paths:
        os.utime(path, ns=(old, old))
    evidence = walks.ProjectWalkCache._collect(str(paths[0]), "", ["", "src"], now)
    assert evidence == tuple((str(path), walks._lstat_key(str(path))) for path in paths)
    return evidence


def test_fresh_directories_do_not_supply_fallback_evidence(tmp_path):
    paths = _paths(tmp_path)
    started = paths[1].stat().st_mtime_ns
    assert (
        walks.ProjectWalkCache._collect(str(tmp_path), "", ["", "src"], started) is None
    )


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="tracked: navigation-query-dependencies 需要 Linux 目录通知",
)
@pytest.mark.parametrize("change", ["create", "delete", "rename", "rule"])
def test_directory_events_and_rule_edits_are_visible(tmp_path, monkeypatch, change):
    paths = _paths(tmp_path)
    first = paths[1] / "before.java"
    first.write_text("class A {}")
    evidence = _evidence(paths)
    cache = walks.ProjectWalkCache()
    monkeypatch.setattr(walks, "_WATCH_MIN", 2)
    monkeypatch.setattr(walks, "_mount_id", lambda _: "local")
    checked = []
    original = walks._lstat_key

    def measure(path):
        checked.append(path)
        return original(path)

    monkeypatch.setattr(walks, "_lstat_key", measure)
    try:
        assert cache._still_valid(evidence)
        if cache._watch is None:
            pytest.skip("tracked: navigation-query-dependencies 当前容器不提供目录通知")
        checked.clear()
        assert cache._still_valid(evidence)
        assert checked == [str(paths[0]), str(paths[2])]
        if change == "create":
            (paths[1] / "next.java").write_text("class B {}")
        elif change == "delete":
            first.unlink()
        elif change == "rename":
            first.rename(paths[1] / "after.java")
        else:
            paths[2].write_text("new rule\n")
        assert not cache._still_valid(evidence)
    finally:
        cache.clear()
    assert cache._watch is None


def test_no_notification_never_hides_new_files(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    cache = walks.ProjectWalkCache()
    monkeypatch.setattr(walks, "_WATCH_MIN", 2)
    monkeypatch.setattr(walks, "_mount_id", lambda _: None)
    evidence = _evidence(paths)
    assert cache._still_valid(evidence)
    assert cache._watch is None
    (paths[1] / "new.py").touch()
    assert not cache._still_valid(evidence)


def test_watch_requires_unambiguous_local_mount(monkeypatch):
    from tree_sitter_analyzer.mcp.tools import directory_events as events

    table = b"1 2 1:1 / / rw - ext4 dev rw\n"
    monkeypatch.setattr(events.os.path, "realpath", lambda p: p)
    monkeypatch.setattr(events.sys, "platform", "win32")
    assert events.mount_id("/repo") is None
    monkeypatch.setattr(events.sys, "platform", "linux")
    monkeypatch.setattr(Path, "read_bytes", lambda _: table)
    assert events.mount_id("/repo") == table
    table += b"4 2 1:4 / /other rw - nfs host rw\n"
    assert events.mount_id("/repo") == table
    table += b"3 2 1:1 / /repo/remote rw - nfs host rw\n"
    assert events.mount_id("/repo") is None
    table = b"bad"
    assert events.mount_id("/repo") is None
    table = b"1 2 1:1 / / rw - nfs dev rw\n"
    assert events.mount_id("/repo") is None


def test_install_failure_falls_back_to_full_checks(tmp_path, monkeypatch):
    import ctypes
    from unittest.mock import Mock

    evidence = _evidence(_paths(tmp_path))
    monkeypatch.setattr(walks, "_WATCH_MIN", 2)
    monkeypatch.setattr(walks, "_mount_id", lambda _: b"local")
    cache = walks.ProjectWalkCache()
    monkeypatch.setattr(ctypes, "CDLL", lambda _: object())
    assert cache._still_valid(evidence)
    libc = Mock()
    monkeypatch.setattr(ctypes, "CDLL", lambda _: libc)
    monkeypatch.setattr(os, "O_NONBLOCK", 0, raising=False)
    monkeypatch.setattr(os, "O_CLOEXEC", 0, raising=False)
    libc.inotify_init1.return_value = -1
    assert cache._still_valid(evidence)
    libc.inotify_init1.return_value = os.open(os.devnull, os.O_RDONLY)
    libc.inotify_add_watch.return_value = -1
    (tmp_path / "src" / "B.java").touch()
    assert not cache._still_valid(evidence)
    assert cache._watch is None
    with pytest.raises(OSError):
        os.fstat(libc.inotify_init1.return_value)


def test_overflow_and_fork_cannot_reuse_watch(tmp_path):
    from unittest.mock import Mock

    stream = Mock()
    watch = walks.DirectoryWatch(stream, _evidence(_paths(tmp_path)), b"local")
    stream.read.side_effect = [b"overflow", OSError("lost")]
    assert not watch.quiet()
    assert not watch.quiet()
    watch.pid = -1
    assert not watch.quiet()
    assert stream.read.call_count == 2


def test_persisted_walk_waits_for_reuse_before_subscribing(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    cache = walks.ProjectWalkCache()
    evidence = _evidence(paths)
    stored = evidence, ("src/A.java",)
    monkeypatch.setattr(walks, "_WATCH_MIN", 2)
    monkeypatch.setattr(walks.walk_evidence_store, "load", lambda *_: stored)
    calls = []
    monkeypatch.setattr(walks, "_mount_id", lambda root: calls.append(root))
    assert cache._load_stored(str(tmp_path), "key") == stored
    assert calls == []
    assert cache._still_valid(evidence)
    assert calls == [str(tmp_path)]
    (paths[1] / "B.java").touch()
    assert cache._load_stored(str(tmp_path), "key") is None
