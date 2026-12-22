"""生成索引的最后一次全遍历可供首个新进程复核。"""

import os

import pytest

from tree_sitter_analyzer.cache import generation_store as gs
from tree_sitter_analyzer.constants import EXCLUDE_DIRS
from tree_sitter_analyzer.mcp.tools import project_walk_cache as walks
from tree_sitter_analyzer.mcp.tools import unindexed_sources as sources


def _read(root):
    def miss(_):
        raise AssertionError("已发布且未改变的遍历不应重新执行")

    return walks.ProjectWalkCache(persist=True).walk(
        str(root),
        (frozenset(EXCLUDE_DIRS), sources._ENTRY_BUDGET, sources._PATH_BYTE_BUDGET),
        "",
        miss,
    )


def test_publication_seeds_one_verified_walk(tmp_path, monkeypatch):
    monkeypatch.setenv("TSA_EVIDENCE_STORE", "on")
    monkeypatch.setattr(gs, "_RECORD_WALK_MIN", 1, raising=False)
    monkeypatch.setattr(walks, "RACY_WINDOW_NS", 0)
    root = tmp_path / "source"
    root.mkdir()
    (root / ".ast-cache").mkdir()
    source = root / "a.py"
    source.write_text("def target(): pass\n")
    extra = root / "settings.json"
    extra.write_text("{}")
    store = gs.GenerationStore(str(root), str(tmp_path / "storage"))
    store.sync()
    recorded = _read(root)
    assert str(source) in recorded and str(extra) in recorded
    (root / "added.py").touch()
    os.utime(root, ns=(1, 1))
    with pytest.raises(AssertionError, match="重新执行"):
        _read(root)

    def fail(*_args):
        raise OSError("no space")

    monkeypatch.setattr(walks.walk_evidence_store, "save", fail)
    source.write_text("def next_target(): pass\n")
    before = store.active_selector()
    store.sync()
    assert store.active_selector() != before


def test_abandoned_or_racy_walk_cannot_seed(tmp_path, monkeypatch):
    from tree_sitter_analyzer.indexing_snapshot import PublicationWalk

    monkeypatch.setenv("TSA_EVIDENCE_STORE", "on")
    writes = []
    monkeypatch.setattr(
        walks.walk_evidence_store, "save", lambda *args: writes.append(args)
    )
    walk = PublicationWalk()
    stream = iter(walk.record(iter(["a.py", "b.py"])))
    assert next(stream) == "a.py"
    walk.save(str(tmp_path))
    assert writes == []
    assert list(stream) == ["b.py"]
    walk.directories.append("")
    monkeypatch.setattr(walks, "RACY_WINDOW_NS", 10**20)
    walk.save(str(tmp_path))
    assert writes == []
