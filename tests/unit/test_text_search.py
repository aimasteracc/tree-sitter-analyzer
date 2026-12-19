from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tree_sitter_analyzer.text_search import (
    TextSearchError,
    TextSearchRequest,
    search_text,
    search_text_bounded,
)


def _request(project, **overrides):
    values = {
        "project_root": str(project),
        "root": ".",
        "query": "needle",
        "case_mode": "smart",
        "word_match": False,
        "include_globs": (),
        "exclude_globs": (),
        "timeout": 5.0,
    }
    values.update(overrides)
    return TextSearchRequest(**values)


def test_native_text_search_returns_deterministic_live_rows(tmp_path) -> None:
    (tmp_path / "z.txt").write_text("needle twice needle\n", encoding="utf-8")
    (tmp_path / "a.py").write_bytes(b"zero\rNeedle\rneedle\n")
    (tmp_path / ".secret.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (tmp_path / "ignored.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "binary.py").write_bytes(b"needle\n\x00tail")
    if os.name != "nt":
        os.symlink(tmp_path / "a.py", tmp_path / "linked.py")

    report = search_text(_request(tmp_path))

    assert [(hit.file, hit.line, hit.column, hit.text) for hit in report.hits] == [
        ("a.py", 2, 1, "Needle"),
        ("a.py", 3, 1, "needle"),
        ("z.txt", 1, 1, "needle twice needle"),
    ]
    assert report.total_count == 3
    assert report.file_count == 2
    assert report.scan_complete is True
    assert report.binary_files_skipped == 1


@pytest.mark.parametrize(
    ("case_mode", "query", "expected"),
    [
        ("smart", "needle", [1, 2]),
        ("smart", "Needle", [1]),
        ("sensitive", "needle", [2]),
        ("insensitive", "Needle", [1, 2]),
    ],
)
def test_text_search_case_modes_are_exact(
    tmp_path, case_mode: str, query: str, expected: list[int]
) -> None:
    (tmp_path / "case.py").write_text("Needle\nneedle\n", encoding="utf-8")

    report = search_text(_request(tmp_path, case_mode=case_mode, query=query))

    assert [hit.line for hit in report.hits] == expected


def test_text_search_word_and_glob_filters_are_exact(tmp_path) -> None:
    (tmp_path / "keep.py").write_text("needles\nneedle\n", encoding="utf-8")
    (tmp_path / "drop.txt").write_text("needle\n", encoding="utf-8")

    report = search_text(
        _request(
            tmp_path,
            word_match=True,
            include_globs=("*.py",),
            exclude_globs=("other.py",),
        )
    )

    assert [(hit.file, hit.line) for hit in report.hits] == [("keep.py", 2)]


def test_text_search_subroot_preserves_project_ignore_rules(tmp_path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    (tmp_path / ".gitignore").write_text("src/ignored.py\n", encoding="utf-8")
    (source / "kept.py").write_text("needle\n", encoding="utf-8")
    (source / "ignored.py").write_text("needle\n", encoding="utf-8")

    report = search_text(_request(tmp_path, root="src"))

    assert [hit.file for hit in report.hits] == ["src/kept.py"]


def test_text_search_subroot_does_not_charge_entries_outside_scope(
    tmp_path, monkeypatch
) -> None:
    from tree_sitter_analyzer import text_search

    source = tmp_path / "src"
    source.mkdir()
    (source / "kept.py").write_text("needle\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    for number in range(5):
        (outside / f"noise-{number}.txt").write_text("noise\n", encoding="utf-8")
    monkeypatch.setattr(text_search, "_MAX_ENTRIES", 1)

    report = search_text(_request(tmp_path, root="src"))

    assert [(hit.file, hit.line) for hit in report.hits] == [("src/kept.py", 1)]


def test_text_search_budget_failure_never_returns_partial_results(
    tmp_path, monkeypatch
) -> None:
    from tree_sitter_analyzer import text_search

    (tmp_path / "a.py").write_text("needle\n", encoding="utf-8")
    monkeypatch.setattr(text_search, "_MAX_TOTAL_BYTES", 1)

    with pytest.raises(TextSearchError, match="SOURCE_SCAN_BUDGET_EXCEEDED"):
        search_text(_request(tmp_path))


class _RecordingReader:
    """Fake batch reader: records reads and the single end-of-scan verify."""

    instances: list[_RecordingReader] = []

    def __init__(self, root: str, *, deadline: float) -> None:
        self.root = root
        self.reads: list[str] = []
        self.verified = 0
        _RecordingReader.instances.append(self)

    def read(self, relative: str, *, limit: int):
        self.reads.append(relative)
        return SimpleNamespace(
            kind="file", data=(Path(self.root) / relative).read_bytes()
        )

    def verify(self) -> None:
        self.verified += 1

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None


def test_shared_admission_streams_with_bounded_read_ahead(
    tmp_path, monkeypatch
) -> None:
    # #1783: reads run ahead of the consumer on a bounded pool, so memory stays
    # bounded by the read-ahead window and output keeps discovery order.
    from tree_sitter_analyzer import text_search

    files = [tmp_path / f"f{number:02d}.py" for number in range(40)]
    for path in files:
        path.write_bytes(path.name.encode())
    monkeypatch.setattr(
        text_search,
        "walk_candidate_entries",
        lambda *_args, **_kwargs: iter(str(path) for path in files),
    )
    _RecordingReader.instances.clear()
    monkeypatch.setattr(text_search, "SourceBatchReader", _RecordingReader)
    iterator = text_search._admitted_sources(
        _request(tmp_path), tmp_path, tmp_path, time.monotonic() + 5
    )

    assert _RecordingReader.instances == []
    first = next(iterator)
    (reader,) = _RecordingReader.instances
    assert first.file == "f00.py"
    assert first.data == b"f00.py"
    assert len(reader.reads) <= text_search._READ_AHEAD
    assert reader.verified == 0
    rest = [source.file for source in iterator]
    assert rest == [path.name for path in files[1:]]
    assert reader.verified == 1


def test_isolated_worker_preserves_unicode_and_complete_counts(tmp_path) -> None:
    (tmp_path / "日本語.py").write_text("针 needle\nneedle\n", encoding="utf-8")

    report = search_text_bounded(_request(tmp_path))

    assert report.total_count == 2
    assert [hit.file for hit in report.hits] == ["日本語.py", "日本語.py"]


_JAVA_SOURCE = (
    "package p;\n\npublic class A {\n"
    "    public void markAllocationIdAsInSync(String id, long checkpoint) {}\n"
    "}\n"
)
_OVERSIZED_BYTES = 11 * 1024 * 1024


def _write_java_source(project: Path) -> None:
    source = project / "src"
    source.mkdir()
    (source / "A.java").write_text(_JAVA_SOURCE, encoding="utf-8")


def _write_oversized_vocab(project: Path) -> None:
    # 稀疏文件：stat 大小超过 10 MiB，但通过测试时不应被读入内存。
    blob = project / "big.vocab.json"
    with blob.open("wb") as handle:
        handle.seek(_OVERSIZED_BYTES - 1)
        handle.write(b"\n")


def test_oversized_vocab_does_not_drop_the_java_match(tmp_path) -> None:
    # #1995: 一个超限的非源码文件不能让整次检索返回 results:[]。
    from tree_sitter_analyzer.mcp.tools.text_search_tool import TextSearchTool

    _write_java_source(tmp_path)
    _write_oversized_vocab(tmp_path)

    result = asyncio.run(
        TextSearchTool(str(tmp_path)).execute({"query": "markAllocationIdAsInSync"})
    )

    assert result["success"] is True
    assert result["total_count"] == 1
    assert [(row["file"], row["line"]) for row in result["results"]] == [
        ("src/A.java", 4)
    ]


def test_oversized_vocab_is_named_in_skipped_files(tmp_path) -> None:
    # #1995: 跳过的文件必须留下路径和原因，答案才诚实。
    from tree_sitter_analyzer.mcp.tools.text_search_tool import TextSearchTool

    _write_java_source(tmp_path)
    _write_oversized_vocab(tmp_path)

    result = asyncio.run(
        TextSearchTool(str(tmp_path)).execute({"query": "markAllocationIdAsInSync"})
    )

    assert result["skipped_files"] == [
        {"file": "big.vocab.json", "reason": "SOURCE_FILE_BUDGET_EXCEEDED"}
    ]


def test_oversized_file_is_skipped_before_read(tmp_path, monkeypatch) -> None:
    # #1995: 按 stat 大小在读取前跳过，不把超限文件读进内存。
    from tree_sitter_analyzer import text_search

    _write_java_source(tmp_path)
    _write_oversized_vocab(tmp_path)
    _RecordingReader.instances.clear()
    monkeypatch.setattr(text_search, "SourceBatchReader", _RecordingReader)

    search_text(_request(tmp_path, query="markAllocationIdAsInSync"))

    (reader,) = _RecordingReader.instances
    assert reader.reads == ["src/A.java"]


def _exclude_pattern(kind: str, root: Path) -> str:
    if kind == "printed":
        return "big.vocab.json"
    if kind == "dot-slash":
        return "./big.vocab.json"
    return str((root / "big.vocab.json").resolve())


@pytest.mark.parametrize("kind", ["printed", "dot-slash", "absolute"])
def test_exclude_globs_accept_printed_and_normalized_paths(tmp_path, kind: str) -> None:
    # #1995: exclude_globs 接受 budget.file 印出的路径，以及 ./ 与项目内绝对路径。
    _write_java_source(tmp_path)
    _write_oversized_vocab(tmp_path)

    report = search_text(
        _request(
            tmp_path,
            query="markAllocationIdAsInSync",
            exclude_globs=(_exclude_pattern(kind, tmp_path),),
        )
    )

    assert report.total_count == 1
    assert report.skipped_files == ()


def test_bare_basename_excludes_only_the_root_file(tmp_path) -> None:
    # #1995: 裸文件名只排除项目根上的同名文件，不排除嵌套路径。
    (tmp_path / "A.java").write_text(_JAVA_SOURCE, encoding="utf-8")
    _write_java_source(tmp_path)

    report = search_text(
        _request(
            tmp_path,
            query="markAllocationIdAsInSync",
            exclude_globs=("A.java",),
        )
    )

    assert [hit.file for hit in report.hits] == ["src/A.java"]
    assert report.total_count == 1


def test_unmatched_exclude_glob_explains_bare_basename(tmp_path) -> None:
    # #1995: 模式没有命中任何文件时，next_step 说明裸文件名只排除根文件。
    from tree_sitter_analyzer.mcp.tools.text_search_tool import TextSearchTool

    _write_java_source(tmp_path)

    result = asyncio.run(
        TextSearchTool(str(tmp_path)).execute(
            {
                "query": "markAllocationIdAsInSync",
                "exclude_globs": ["A.java"],
            }
        )
    )

    assert result["next_step"] == (
        "exclude_globs [A.java] matched no file; "
        "a bare basename excludes only a root-level file. "
        "Use structure action=read for bounded surrounding context."
    )


def test_exclude_globs_string_requires_a_list(tmp_path) -> None:
    # #1995: 传入字符串而不是列表时，错误必须点名 exclude_globs 并要求列表。
    from tree_sitter_analyzer.mcp.tools.text_search_tool import TextSearchTool

    result = asyncio.run(
        TextSearchTool(str(tmp_path)).execute(
            {
                "query": "markAllocationIdAsInSync",
                "exclude_globs": "big.vocab.json",
            }
        )
    )

    assert result["error_code"] == "INVALID_ARGUMENT"
    assert result["error"] == "exclude_globs requires a list"
    assert result["next_step"] == "exclude_globs requires a list"
    assert result["results"] == []


def test_read_capacity_skip_keeps_other_matches(tmp_path, monkeypatch) -> None:
    # #1995: 读取触达单文件硬上限时跳过该文件，不中止其余命中。
    from tree_sitter_analyzer import text_search
    from tree_sitter_analyzer.source_oracle import SourceOracleError

    (tmp_path / "big.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "small.py").write_text("needle\n", encoding="utf-8")

    class _CapacityReader:
        def __init__(self, root: str, *, deadline: float) -> None:
            self.root = root

        def read(self, relative: str, *, limit: int):
            if relative == "big.py":
                raise SourceOracleError("DIFF_SNAPSHOT_CAPACITY")
            return SimpleNamespace(
                kind="file", data=(Path(self.root) / relative).read_bytes()
            )

        def verify(self) -> None:
            return None

        def __enter__(self) -> _CapacityReader:
            return self

        def __exit__(self, *_exc) -> None:
            return None

    monkeypatch.setattr(text_search, "SourceBatchReader", _CapacityReader)

    report = search_text(_request(tmp_path))

    assert [(hit.file, hit.line) for hit in report.hits] == [("small.py", 1)]
    assert [(item.file, item.reason) for item in report.skipped_files] == [
        ("big.py", "SOURCE_FILE_BUDGET_EXCEEDED")
    ]


def test_absolute_exclusion_spares_the_scope_relative_twin(tmp_path) -> None:
    # 本 PR 的 Codex 评审：绝对路径的 exclude 归一后只排除它指向的项目文件，
    # 不能因为 scope 相对名相同而把 src/A.py 也排掉。
    source = tmp_path / "src"
    source.mkdir()
    (tmp_path / "A.py").write_text("needle\n", encoding="utf-8")
    (source / "A.py").write_text("needle\n", encoding="utf-8")

    report = search_text(
        _request(tmp_path, root="src", exclude_globs=(str(tmp_path / "A.py"),))
    )

    assert [hit.file for hit in report.hits] == ["src/A.py"]


def test_absolute_exclusion_still_excludes_the_named_file(tmp_path) -> None:
    # 本 PR 的 Codex 评审：指向 scope 内文件的绝对路径照常排除。
    source = tmp_path / "src"
    source.mkdir()
    (source / "A.py").write_text("needle\n", encoding="utf-8")

    report = search_text(
        _request(tmp_path, root="src", exclude_globs=(str(source / "A.py"),))
    )

    assert report.hits == ()


def test_no_hit_guidance_names_the_skipped_files(tmp_path) -> None:
    # 本 PR 的 Codex 评审：有文件因超限没被搜索时，不能断言匹配行不存在。
    from tree_sitter_analyzer.mcp.tools.text_search_tool import TextSearchTool

    _write_oversized_vocab(tmp_path)

    result = asyncio.run(
        TextSearchTool(str(tmp_path)).execute({"query": "markAllocationIdAsInSync"})
    )

    assert result["verdict"] == "NOT_FOUND"
    assert result["next_step"] == (
        "No matching line in the 0 file(s) searched; "
        "skipped_files were not searched: big.vocab.json. "
        "Absence is not established for them; narrow root/globs to files within "
        "the per-file limit or read them in bounded pieces."
    )


def test_fast_reads_follow_platform_dispatch_policy(tmp_path, monkeypatch):
    import threading

    from tree_sitter_analyzer import text_search

    owner = threading.get_ident()
    callers = []
    original = text_search._read_admitted

    def record(*args):
        callers.append(threading.get_ident())
        return original(*args)

    count = text_search._READ_AHEAD + 3
    for n in range(count):
        (tmp_path / f"{n:02}.txt").write_bytes(b"needle\n")
    monkeypatch.setattr(text_search, "_read_admitted", record)
    report = search_text(_request(tmp_path))
    assert callers.count(owner) == (3 if os.name == "posix" else 0)
    assert report.files_scanned == report.total_count == count
    assert [h.file for h in report.hits] == [f"{n:02}.txt" for n in range(count)]


def test_slow_reads_resume_pool_and_keep_exceptions_in_order(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from tree_sitter_analyzer import _text_search_reads as reads

    owner = threading.get_ident()
    clock = [0.0]
    monkeypatch.setattr(reads, "perf_counter", lambda: clock[0])
    schedule = reads.ReadSchedule(0, local=True)

    def read(path):
        if path == "bad":
            raise FileNotFoundError(path)
        clock[0] += 0.05 if path == "slow" else 0.0
        return threading.get_ident()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = schedule.submit(pool, read, "bad")
        with pytest.raises(FileNotFoundError):
            pending.result()
        for name in ("slow", "slow", "fast", "slow", "slow", "slow"):
            assert schedule.submit(pool, read, name).result() == owner
        assert schedule.submit(pool, read, "next").result() != owner


def test_high_latency_platform_keeps_overlapping_reads():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from tree_sitter_analyzer._text_search_reads import ReadSchedule

    schedule = ReadSchedule(0, local=False)
    owner = threading.get_ident()
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert (
            schedule.submit(pool, lambda _: threading.get_ident(), "a").result()
            != owner
        )


def test_transient_slow_reads_only_dispatch_a_bounded_window(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from tree_sitter_analyzer import _text_search_reads as reads

    owner = threading.get_ident()
    clock = [0.0]
    monkeypatch.setattr(reads, "perf_counter", lambda: clock[0])
    schedule = reads.ReadSchedule(0, local=True)

    def read(path):
        if path == "slow":
            clock[0] += 0.005
        return threading.get_ident()

    with ThreadPoolExecutor(max_workers=1) as pool:
        for _ in range(2):
            for _ in range(3):
                assert schedule.submit(pool, read, "slow").result() == owner
            for _ in range(256):
                assert schedule.submit(pool, read, "fast").result() != owner
            assert schedule.submit(pool, read, "fast").result() == owner
