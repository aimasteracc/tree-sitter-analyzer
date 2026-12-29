"""change_impact_path_refs：按路径读取被改文件的测试也是它的依赖（#2203）。"""

from __future__ import annotations

import pytest

from tree_sitter_analyzer.mcp.tools.utils.change_impact_path_refs import (
    path_reference_tests,
)

SOURCE = "pkg/mcp/server.py"
READER = "tests/test_reader.py"
IMPORTER = "tests/test_importer.py"


def _project(tmp_path, body: str) -> str:
    (tmp_path / "pkg" / "mcp").mkdir(parents=True)
    (tmp_path / SOURCE).write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / READER).write_text(body, encoding="utf-8")
    return str(tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        'SAMPLE = ROOT / "pkg" / "mcp" / "server.py"\n',
        'SAMPLE = "pkg/mcp/server.py"\n',
        'SAMPLE = os.path.join(ROOT, "pkg", "mcp", "server.py")\n',
        'SAMPLE = Path("pkg/mcp") / "server.py"\n',
        'SAMPLE = ROOT.joinpath("pkg", "mcp", "server.py")\n',
        # PR #2205 Codex P2：多参数的 Path 构造同样是静态路径。
        'SAMPLE = Path(ROOT, "pkg", "mcp", "server.py")\n',
        # PR #2205 负责人评审 8158940795：joinpath 与斜杠混合拼接。
        'SAMPLE = ROOT.joinpath("pkg", "mcp") / "server.py"\n',
        'SAMPLE = (ROOT / "pkg").joinpath("mcp", "server.py")\n',
    ],
    ids=[
        "slash_join",
        "literal",
        "os_path_join",
        "path_call",
        "joinpath",
        "path_args",
        "joinpath_then_slash",
        "slash_then_joinpath",
    ],
)
def test_static_path_to_the_changed_file_selects_the_test(tmp_path, body) -> None:
    # Issue #2203: test_refactoring_suggestions_tool.py 按路径读取 mcp/server.py，
    # #2118 改了该文件，测试失败，但 change-impact 没有选中它。
    root = _project(tmp_path, body)
    assert path_reference_tests(root, [SOURCE], [READER]) == {SOURCE: [READER]}


@pytest.mark.parametrize(
    "body",
    [
        'NAME = "server.py"\n',
        'OTHER = ROOT / "other" / "server.py"\n',
        'SAMPLE = ROOT / "pkg" / name / "server.py"\n',
        'SAMPLE = "pkg/mcp/server.pyc"\n',
        "X = 1\n",
        'SAMPLE = make()(ROOT, "pkg", "mcp", "server.py")\n',
        'SAMPLE = ROOT.joinpath("pkg", name) / "server.py"\n',
        'SAMPLE = ROOT.joinpath("other", "mcp") / "server.py"\n',
    ],
    ids=[
        "bare_name",
        "other_directory",
        "dynamic_segment",
        "longer_name",
        "no_mention",
        "indirect_call",
        "mixed_dynamic_segment",
        "mixed_other_directory",
    ],
)
def test_path_that_does_not_name_the_changed_file_selects_nothing(
    tmp_path, body
) -> None:
    root = _project(tmp_path, body)
    assert path_reference_tests(root, [SOURCE], [READER]) == {}


@pytest.mark.parametrize(
    "raw",
    [
        b'\xef\xbb\xbfSAMPLE = "pkg/mcp/server.py"\n',
        b'# -*- coding: latin-1 -*-\nNAME = "caf\xe9"\nSAMPLE = "pkg/mcp/server.py"\n',
    ],
    ids=["utf8_bom", "pep263_latin1"],
)
def test_test_file_is_read_by_its_declared_encoding(tmp_path, raw) -> None:
    # docs/AI_LESSONS.md（PR #2190）：按 UTF-8 文本解析会跳过带 BOM 或其他编码声明的文件。
    root = _project(tmp_path, "")
    (tmp_path / READER).write_bytes(raw)
    assert path_reference_tests(root, [SOURCE], [READER]) == {SOURCE: [READER]}


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        ("tests/test_reader.py", b'SAMPLE = "pkg/mcp/server.py"\nif\n'),
        ("tests/test_gone.py", None),
        ("tests/data.json", b'{"sample": "pkg/mcp/server.py"}\n'),
    ],
    ids=["syntax_error", "missing", "not_python"],
)
def test_file_that_is_not_readable_python_selects_nothing(tmp_path, name, raw) -> None:
    root = _project(tmp_path, "")
    if raw is not None:
        (tmp_path / name).write_bytes(raw)
    assert path_reference_tests(root, [SOURCE], [name]) == {}


def test_result_keys_keep_the_caller_spelling(tmp_path) -> None:
    root = _project(tmp_path, 'SAMPLE = "pkg/mcp/server.py"\n')
    windows_spelling = "pkg\\mcp\\server.py"
    assert path_reference_tests(root, [windows_spelling], [READER]) == {
        windows_spelling: [READER]
    }


class _FakeGraph:
    """只含被改文件和读取它的测试；``importers`` 是导入被改文件的测试。"""

    def __init__(self, importers: list[str]) -> None:
        self._nodes = [SOURCE, READER]
        self._importers = importers

    def nodes(self):
        return self._nodes

    def all_nodes(self):
        return frozenset(self._nodes)

    def dependents_of(self, file_rel):
        return self._importers if file_rel == SOURCE else []

    def dependencies_of(self, file_rel):
        return []

    def has_node(self, file_rel):
        return file_rel in self._nodes


def _change_impact(monkeypatch, root: str, *, importers=(), details=False) -> dict:
    from tree_sitter_analyzer.mcp.tools.utils import change_impact_analysis as ci

    graph = _FakeGraph(list(importers))
    monkeypatch.setattr(ci, "_load_dependency_graph", lambda _: graph)
    return ci._build_change_impact_result(
        ci.ChangeImpactRequest(
            mode="diff",
            changed_files=[SOURCE],
            diff_stat=f"{SOURCE} | 1 +",
            project_root=root,
            include_tests=True,
            read_only=True,
            include_details=details,
        )
    )


def test_change_impact_selects_the_test_reading_the_changed_file(
    tmp_path, monkeypatch
) -> None:
    # Issue #2203: 只按导入和文件名选测时，按路径读取被改文件的测试会被漏掉。
    root = _project(tmp_path, 'SAMPLE = ROOT / "pkg" / "mcp" / "server.py"\n')
    result = _change_impact(monkeypatch, root)
    assert result["tests_to_run"] == [READER]


def test_test_reasons_name_the_path_reference(tmp_path, monkeypatch) -> None:
    root = _project(tmp_path, 'SAMPLE = ROOT / "pkg" / "mcp" / "server.py"\n')
    result = _change_impact(monkeypatch, root, details=True)
    assert result["test_reasons"] == {SOURCE: {READER: {"reason": "path_reference"}}}


def test_mixed_path_reader_is_selected_beside_an_importer(
    tmp_path, monkeypatch
) -> None:
    # PR #2205 负责人评审 8158940795：已有导入测试时，混合拼接的读取测试也须选中。
    root = _project(tmp_path, 'SAMPLE = ROOT.joinpath("pkg", "mcp") / "server.py"\n')
    (tmp_path / IMPORTER).write_text("import pkg.mcp.server\n", encoding="utf-8")
    result = _change_impact(monkeypatch, root, importers=[IMPORTER])
    assert result["tests_to_run"] == [IMPORTER, READER]


def test_import_reason_wins_over_the_path_reference(tmp_path, monkeypatch) -> None:
    root = _project(tmp_path, 'SAMPLE = ROOT / "pkg" / "mcp" / "server.py"\n')
    result = _change_impact(monkeypatch, root, importers=[READER], details=True)
    assert result["test_reasons"] == {SOURCE: {READER: {"reason": "direct_import"}}}
