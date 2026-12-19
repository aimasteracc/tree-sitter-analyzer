"""Spring Framework 的合法包名与默认构建目录重名。"""

import os
import time
from pathlib import Path

import pytest

from tests.unit._ast_cache_helpers import _OsProxy
from tree_sitter_analyzer import index_candidate_walker as walker
from tree_sitter_analyzer.cache import indexer
from tree_sitter_analyzer.constants import EXCLUDE_DIRS
from tree_sitter_analyzer.file_watcher_polling import _entries
from tree_sitter_analyzer.index_source_scope import make_source_scope_descriptor
from tree_sitter_analyzer.index_source_snapshot import capture_current_source_snapshot
from tree_sitter_analyzer.portable_source_snapshot import (
    capture_portable_source_snapshot,
)
from tree_sitter_analyzer.project_graph import DependencyGraph, iter_graph_source_files
from tree_sitter_analyzer.text_search import TextSearchRequest, search_text

PACKAGES = {
    "spring-aop/src/main/java/org/springframework/aop/target/Proxy.java",
    "spring-orm/src/main/java/org/springframework/orm/jpa/vendor/Adapter.java",
    "buildSrc/src/test/java/org/springframework/build/Tool.java",
}
OUTPUTS = {
    "spring-aop/target/src/main/java/Generated.java",
    "buildSrc/build/Generated.java",
    "src/main/javascript/org/build/Bundled.java",
    "src/main/java/org/.hidden/Hidden.java",
    "othersrc/test/java/org/vendor/Dependency.java",
}


@pytest.fixture
def project(tmp_path):
    for rel in PACKAGES | OUTPUTS:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"class {path.stem} {{}}\n")
    return str(tmp_path)


def _relative(root, files):
    return {Path(path).relative_to(root).as_posix() for path in files}


@pytest.mark.parametrize("portable", [False, True])
def test_inventory_matches_indexer_and_portable_discovery(
    project, portable, monkeypatch
):
    if portable:
        monkeypatch.setattr(walker, "os", _OsProxy(name="nt"))
    files = walker.walk_candidate_entries(
        project,
        excluded_dir_names=EXCLUDE_DIRS,
        entry_budget=200,
        path_byte_budget=100000,
        discovery_seconds=10,
        budget_error="budget",
    )
    assert _relative(project, files) == PACKAGES
    assert _relative(project, indexer._walk_source_files(project)) == PACKAGES
    if portable:
        monkeypatch.setattr(indexer, "os", _OsProxy(name="nt"))
    assert (
        indexer._bounded_selected_supported_paths(project, 20, None, None) == PACKAGES
    )


def test_snapshot_uses_same_java_scope_and_respects_explicit_exclusions(project):
    excluded = "spring-orm/*"
    scope = make_source_scope_descriptor(exclude_patterns=(excluded,))
    captures = [capture_portable_source_snapshot]
    if os.name == "posix" and os.path.exists("/dev/fd"):
        captures.append(capture_current_source_snapshot)
    for capture in captures:
        view = capture(project, scope, deadline=time.monotonic() + 10)
        assert view.state == "exact"
        assert {row[0] for row in view.rows} == {
            p for p in PACKAGES if not p.startswith("spring-orm/")
        }


def test_watcher_and_graph_observe_package_edits(project):
    files = (path for kind, path, _ in _entries(project) if kind == "file")
    assert _relative(project, files) == PACKAGES
    graph_files = iter_graph_source_files(Path(project), {".java"}, EXCLUDE_DIRS)
    assert _relative(project, graph_files) == PACKAGES
    graph = DependencyGraph(project)
    path = Path(project) / sorted(PACKAGES)[0]
    assert not graph.is_excluded(path)
    key = graph._cache_key_for(project)
    path.write_text("class NewName {}\n")
    assert key is not None and graph._cache_key_for(project) != key


def test_live_text_preserves_gitignore(project):
    (Path(project) / ".gitignore").write_text("/spring-aop/\n")
    req = TextSearchRequest(project, ".", "class", "smart", False, ("*.java",), ())
    found = {hit.file for hit in search_text(req).hits}
    assert found == {p for p in PACKAGES if not p.startswith("spring-aop/")}
