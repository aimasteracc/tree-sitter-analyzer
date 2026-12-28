"""change_impact_path_refs：按路径读取被改文件的测试也是它的依赖（#2203）。"""

from __future__ import annotations

import pytest

from tree_sitter_analyzer.mcp.tools.utils.change_impact_path_refs import (
    path_reference_tests,
)

SOURCE = "pkg/mcp/server.py"
READER = "tests/test_reader.py"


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
    ],
    ids=["slash_join", "literal", "os_path_join", "path_call", "joinpath", "path_args"],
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
    ],
    ids=["bare_name", "other_directory", "dynamic_segment", "longer_name"],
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


def test_result_keys_keep_the_caller_spelling(tmp_path) -> None:
    root = _project(tmp_path, 'SAMPLE = "pkg/mcp/server.py"\n')
    windows_spelling = "pkg\\mcp\\server.py"
    assert path_reference_tests(root, [windows_spelling], [READER]) == {
        windows_spelling: [READER]
    }


def test_change_impact_selects_the_test_reading_the_changed_file(
    tmp_path, monkeypatch
) -> None:
    # Issue #2203: 只按导入和文件名选测时，按路径读取被改文件的测试会被漏掉。
    from tree_sitter_analyzer.mcp.tools.utils import change_impact_analysis as ci

    root = _project(tmp_path, 'SAMPLE = ROOT / "pkg" / "mcp" / "server.py"\n')
    nodes = [SOURCE, READER]

    class FakeGraph:
        def nodes(self):
            return nodes

        def all_nodes(self):
            return frozenset(nodes)

        def dependents_of(self, file_rel):
            return []

        def dependencies_of(self, file_rel):
            return []

        def has_node(self, file_rel):
            return file_rel in nodes

    monkeypatch.setattr(ci, "_load_dependency_graph", lambda _: FakeGraph())
    result = ci._build_change_impact_result(
        ci.ChangeImpactRequest(
            mode="diff",
            changed_files=[SOURCE],
            diff_stat=f"{SOURCE} | 1 +",
            project_root=root,
            include_tests=True,
            read_only=True,
        )
    )

    assert result["tests_to_run"] == [READER]
