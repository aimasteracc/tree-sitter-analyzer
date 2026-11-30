"""Contract tests split from the former agent workflow monolith."""
# ruff: noqa: F401

from __future__ import annotations

import ast
import configparser
import re
import subprocess
from pathlib import Path

import pytest

try:
    import tomllib  # Python 3.11+ stdlib
except ImportError:  # Python 3.10 — fall back to the tomli back-port
    import tomli as tomllib
from hypothesis import settings as hypothesis_settings

from tree_sitter_analyzer.cli_main import create_argument_parser
from tree_sitter_analyzer.mcp.server import _create_tool_registry

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_t1_pure_migration_exception_is_narrow_and_user_authorized() -> None:
    """#1376：文档只允许受控纯迁移，不能放开任意插件或覆盖率碎片测试。"""
    text = (PROJECT_ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    section = text.split("### T-1:", 1)[1].split("### T-2:", 1)[0]
    for required in (
        "ADD to the existing `test_{plugin}.py` file. Do NOT create new files.",
        "Controlled pure-migration exception (user-approved; tracked: #1376)",
        "A tracking issue explicitly authorizes the migration.",
        "No original test cases are added, removed, duplicated, or weakened",
        "names, parameters, fixture scopes, markers, and helper dependencies",
        "exact before/after collected nodeid mappings",
        "including class methods\n  and parameter IDs",
        "AST comparisons and negative mutation probes",
        "never assertion or\n  test-input data",
        "Existing explicit encoding values must not change",
        "Every migrated target and new Python module must be at most 500 lines",
        "Update live references and verification-family",
        "New behavior must still go into the corresponding existing behavior module",
        "not permission to create arbitrary new language-plugin or MCP-tool test",
    ):
        assert required in section, required
    for pattern in (
        "*_comprehensive*.py",
        "*_edge_cases*.py",
        "*_coverage_boost*.py",
        "*_coverage*.py",
        "*_extended*.py",
        "*_optimized*.py",
    ):
        assert pattern in section, pattern


def test_agent_facing_docs_do_not_recommend_bare_pytest() -> None:
    """Agent docs should route pytest through uv for consistent environments."""
    bare_pytest_command = re.compile(r"^(?:\$\s+)?pytest(?:\s|$)")
    bare_pytest_code_span = re.compile(r"`pytest(?:\s[^`]*)?`")
    paths = [
        PROJECT_ROOT / "AGENTS.md",
        PROJECT_ROOT / "CLAUDE.md",
        PROJECT_ROOT / "docs" / "TESTING.md",
        PROJECT_ROOT / "docs" / "developer_guide.md",
    ]
    bare_pytest_lines = [
        f"{path.relative_to(PROJECT_ROOT)}:{line_number}:{line}"
        for path in paths
        for line_number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        )
        if bare_pytest_command.match(line.strip()) or bare_pytest_code_span.search(line)
    ]

    assert bare_pytest_lines == []


def test_agent_docs_require_change_impact_verification_command() -> None:
    """Future agents should follow change-impact's verification command."""
    docs = {
        "AGENTS.md": (PROJECT_ROOT / "AGENTS.md").read_text(encoding="utf-8"),
        "CLAUDE.md": (PROJECT_ROOT / "CLAUDE.md").read_text(encoding="utf-8"),
    }

    for path, text in docs.items():
        assert "verification_command" in text, path
        assert "pytest_required" in text, path
        assert "--change-impact --format json" in text, path


def test_agent_docs_require_local_patch_coverage_gate() -> None:
    """Future agents should pass local patch coverage before Codecov sees a PR."""
    script = PROJECT_ROOT / "scripts" / "check_patch_coverage.py"
    agents_text = (PROJECT_ROOT / "AGENTS.md").read_text(encoding="utf-8")

    assert script.exists(), "scripts/check_patch_coverage.py must exist"
    assert "check_patch_coverage.py" in agents_text
    assert "--cov=tree_sitter_analyzer" in agents_text
    assert "--cov-report=json" in agents_text
    assert "Codecov" in agents_text


def test_agent_docs_require_dogfood_feedback_memory_loop() -> None:
    """Agents should use TSA feedback and preserve reusable findings in memory."""
    agents_text = (PROJECT_ROOT / "AGENTS.md").read_text(encoding="utf-8")

    assert "Agent Dogfood Feedback Loop" in agents_text
    assert "tree_sitter_analyzer --change-impact --format json" in agents_text
    assert "memory_store" in agents_text
    assert "tsa/agent-feedback" in agents_text
    assert "tools_used" in agents_text
    assert "verification" in agents_text


def test_warning_prone_python_api_patterns_are_blocked() -> None:
    """Keep future agents from reintroducing known Python 3.14 warning sources."""
    blocked_patterns = {
        "asyncio.iscoroutinefunction(": "use inspect.iscoroutinefunction()",
        "datetime.utcnow(": "use datetime.now(UTC)",
        "lang_obj.query(": "use tree_sitter.Query(language, query)",
        "yaml_language.query(": "use tree_sitter.Query(language, query)",
        "language.query(": "use tree_sitter.Query(language, query)",
    }

    grep_command = ["git", "grep", "-n", "-F"]
    for pattern in blocked_patterns:
        grep_command.extend(["-e", pattern])
    grep_command.extend(["--", "tree_sitter_analyzer"])
    result = subprocess.run(
        grep_command,
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode in {0, 1}, result.stderr

    violations = result.stdout.splitlines()
    untracked = subprocess.run(
        [
            "git",
            "ls-files",
            "--others",
            "--exclude-standard",
            "--",
            "tree_sitter_analyzer",
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    for rel in untracked.stdout.splitlines():
        path = PROJECT_ROOT / rel
        if path.suffix != ".py":
            continue
        text = path.read_text(encoding="utf-8")
        for pattern, replacement in blocked_patterns.items():
            if pattern in text:
                violations.append(f"{rel} matches {pattern}; {replacement}")

    assert violations == []


def _load_codemap_surface():
    """Import scripts/codemap_surface.py, the gate's static surface extractor."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "codemap_surface", PROJECT_ROOT / "scripts" / "codemap_surface.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_codemap_sync_gate_sees_every_registered_mcp_tool() -> None:
    """The gate's static extractor must see the registry exactly, not approximately.

    A ``count > 0`` self-check is not a guarantee: a tree whose only match is a
    stale docstring mention passes it while the detector is functionally dead.
    Exact set equality is the guarantee.
    """
    cs = _load_codemap_surface()
    static_names = cs.extract_mcp_names(
        (PROJECT_ROOT / cs.MCP_REGISTRY).read_text(encoding="utf-8")
    )
    runtime_names = {name for name, _ in _create_tool_registry(str(PROJECT_ROOT))[0]}

    assert static_names == runtime_names


def test_codemap_sync_gate_sees_every_cli_flag() -> None:
    """Every option string the real parser exposes must be visible to the gate.

    argparse synthesises ``-h``/``--help`` with no defining source line, so those
    are the only permitted difference.
    """
    cs = _load_codemap_surface()
    static_flags: set[str] = set()
    for path in sorted((PROJECT_ROOT / cs.CLI_PREFIX).rglob("*.py")):
        static_flags |= cs.extract_cli_flags(path.read_text(encoding="utf-8"))
    runtime_flags = {
        s for a in create_argument_parser()._actions for s in a.option_strings
    }

    assert runtime_flags - static_flags == set(cs.ARGPARSE_IMPLICIT_FLAGS)


def test_codemap_sync_gate_watches_the_whole_cli_flag_surface() -> None:
    """Zero add_argument flags under cli/** may fall outside the watched filter.

    Before the gate repair, 82 of 405 add_argument calls were unwatched: the
    installed console scripts and main-parser flags, all documented
    entry points in docs/CODEMAPS/cli.md. Coverage, not count, is the invariant
    that would have caught that.
    """
    cs = _load_codemap_surface()
    watched_root = (PROJECT_ROOT / cs.CLI_PREFIX).resolve()
    unwatched: list[str] = []
    for path in sorted((PROJECT_ROOT / "tree_sitter_analyzer" / "cli").rglob("*.py")):
        if path.resolve().is_relative_to(watched_root):
            continue
        if cs.extract_cli_flags(path.read_text(encoding="utf-8")):
            unwatched.append(str(path.relative_to(PROJECT_ROOT)))

    assert unwatched == []


def test_cli_codemap_flag_count_matches_the_real_parser() -> None:
    """docs/CODEMAPS/cli.md's flag count is the CI net for a CLI-side gate bypass.

    AGENTS.md claims a CI safety net exists behind the local escape hatch. That was
    true for mcp-tools.md and false for cli.md, which had no CI check at all, so a
    CLI-side bypass was unrecoverable. This is that net. The codemap drifted to 295
    against a real 324 while the gate was dead.
    """
    codemap = (PROJECT_ROOT / "docs" / "CODEMAPS" / "cli.md").read_text(
        encoding="utf-8"
    )
    match = re.search(r"\((\d+) unique flags total", codemap)
    assert match is not None, "docs/CODEMAPS/cli.md must state '(N unique flags total'"
    documented = int(match.group(1))

    actual = len(
        {
            s
            for a in create_argument_parser()._actions
            for s in a.option_strings
            if s.startswith("--")
        }
    )

    assert documented == actual


# --- AI Lessons mandate ----------------------------------------------------
#
# AGENTS.md states the mandate; these tests are what make it more than prose:
# the file must be on the discovery path, every entry must carry the three
# sections, and every guardrail must name an artifact that still exists.

_LESSONS_PATH = PROJECT_ROOT / "docs" / "AI_LESSONS.md"

#: 合并资源生命周期、认证读取、索引遍历、信任路线图、约束容量与验证选择教训，只读连接不等于只读文件教训，以及导航图须绑定索引身份教训后实测为 23 条；#1631 版本保留上限教训后为 25 条；#1998 浅层扫描与下一步动作教训后为 40 条；#2006 scale 注解字典（外部贡献 #2020）后为 41 条；#2006 scale 注解字典后为 42 条；#1958 无证据的死代码答复后为 43 条；#2003 爆炸半径只算已解析调用方后为 44 条；#2007 默认响应体预算后为 45 条；#2005 门面参数纠偏与目录校验后为 46 条；#2053 依赖图超时须确定性判定后为 47 条；#2029 Go 跨文件工厂返回值绑定后为 48 条；新增教训时必须同步更新。
_LESSON_ENTRY_COUNT = 48

_LESSON_SECTIONS = ("### Context", "### Lessons learned", "### Required guardrail")
_LESSON_TITLE = re.compile(r"^## \d{4}-\d{2} — \S")


def _lesson_entries() -> dict[str, str]:
    """Split AI_LESSONS.md into ``{heading: body}``, in file order."""
    text = _LESSONS_PATH.read_text(encoding="utf-8")
    entries: dict[str, str] = {}
    for chunk in text.split("\n## ")[1:]:
        heading, _, body = chunk.partition("\n")
        entries[heading.strip()] = body
    return entries


def _referenced_paths(section: str) -> set[str]:
    """Repository paths a section names in backticks.

    Only tokens that address a file are kept: no whitespace, so a shell command
    such as ``python scripts/foo.py`` is not mistaken for one path, and either a
    separator or a file extension, so ``AGENTS.md`` counts while ``export`` does
    not.
    """
    found: set[str] = set()
    for token in re.findall(r"`([^`]+)`", section):
        if any(character.isspace() for character in token):
            continue
        if token.startswith(("-", "http", "$")):
            continue
        if "/" not in token and "." not in token:
            continue
        found.add(token.split("::")[0].split(":")[0].strip())
    return found


def test_agents_md_routes_agents_to_the_lessons_file() -> None:
    """The file existing is not the same as the file being read."""
    agents = (PROJECT_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "docs/AI_LESSONS.md" in agents, (
        "AGENTS.md does not link docs/AI_LESSONS.md, so an agent following the "
        "discovery path never learns the lessons were recorded"
    )
    assert "## AI Lessons Mandate" in agents, (
        "AGENTS.md links the lessons file but states no mandate for writing one"
    )


def test_the_lesson_survey_is_not_vacuous() -> None:
    """A parser that found nothing would make the checks below vacuous."""
    entries = _lesson_entries()
    assert len(entries) == _LESSON_ENTRY_COUNT, (
        f"expected {_LESSON_ENTRY_COUNT} lesson entries, parsed {len(entries)}; "
        "update this constant when a lesson is added, otherwise the entry parser "
        "no longer matches the file"
    )
    for heading in entries:
        assert _LESSON_TITLE.match(f"## {heading}"), (
            f"lesson heading {heading!r} is not 'YYYY-MM — Title'"
        )


def test_every_lesson_entry_is_structured() -> None:
    """Each entry states what happened, what it taught, and what prevents it."""
    offenders: list[str] = []
    for heading, body in _lesson_entries().items():
        missing = [section for section in _LESSON_SECTIONS if section not in body]
        if missing:
            offenders.append(f"{heading}: missing {', '.join(missing)}")
            continue
        positions = [body.index(section) for section in _LESSON_SECTIONS]
        if positions != sorted(positions):
            offenders.append(f"{heading}: sections are out of order")
    assert offenders == [], (
        "these lessons are anecdote-shaped rather than reusable — a lesson "
        "without a stated guardrail is the form that gets ignored:\n  "
        + "\n  ".join(offenders)
    )


def test_every_guardrail_names_a_live_artifact() -> None:
    """A guardrail citing a path that no longer exists protects nothing."""
    dead: list[str] = []
    undocumented: list[str] = []
    for heading, body in _lesson_entries().items():
        guardrail = body.split("### Required guardrail", 1)[1]
        paths = _referenced_paths(guardrail)
        if not paths:
            undocumented.append(heading)
        for path in sorted(paths):
            target = PROJECT_ROOT / path
            # A glob is how a lesson names a whole surface; it still has to
            # match something, or the guardrail reads as coverage of a set that
            # no longer exists.
            alive = (
                bool(list(PROJECT_ROOT.glob(path))) if "*" in path else target.exists()
            )
            if not alive:
                dead.append(f"{heading} -> {path}")
    assert undocumented == [], (
        "these lessons name no artifact as their guardrail, so nothing enforces "
        "them:\n  " + "\n  ".join(undocumented)
    )
    assert dead == [], (
        "these guardrails cite paths that do not exist; the lesson now reads as "
        "protection while protecting nothing:\n  " + "\n  ".join(dead)
    )
