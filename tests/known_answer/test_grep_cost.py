"""``scripts/wrong_complete/grep_cost.py`` 的测试：grep 成本的唯一定义（RFC-0047 §1、测试 11）。

纯函数测试用真实用例 py-1798 的文件；测试 11 在 ``tmp_path`` 里建一个 git 仓库，把仿出的
输出与真实 ``git grep`` 逐字节比较（需要 git，CI 判定）。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from scripts.wrong_complete.candidates import tracked_files
from scripts.wrong_complete.grep_cost import (
    GrepCost,
    grep_cost,
    grep_output,
    regular_files,
)
from scripts.wrong_complete.sweep import LazySources
from tests.known_answer._scoreboard_answers import JOIN, SITES

_JOIN_GREP = (
    "rich/render.py-6-def bound(lines):\n"
    "rich/render.py:7:    return Text().join(lines)  # gt listed\n"
    "rich/render.py-8-\n"
    "--\n"
    "rich/render.py-10-def untyped(text, lines):\n"
    "rich/render.py:11:    return text.join(lines)  # gt\n"
    "rich/render.py-12-\n"
    "--\n"
    "rich/render.py-14-def strings(parts):\n"
    'rich/render.py:15:    return ", ".join(parts)\n'
    "rich/render.py-16-\n"
    "--\n"
    "rich/render.py-18-def paths(root):\n"
    'rich/render.py:19:    return os.path.join(root, "x")\n'
    "--\n"
    "rich/text.py-1-class Text:\n"
    "rich/text.py:2:    def join(self, lines):  # target\n"
    "rich/text.py-3-        return lines\n"
)


def test_grep_output_emulates_git_grep_with_one_line_of_context() -> None:
    # RFC-0047 §1：git grep --no-color -n -w -I -F -C1 -e join 的输出格式。
    assert grep_output(JOIN.files, "join") == _JOIN_GREP


def test_grep_cost_splits_hit_lines_into_true_and_noise() -> None:
    # RFC-0047 §1：5 个命中行 = 2 个可能调用 + 1 个目标自身定义 + 2 个噪声。
    may_call = {site.key() for site in SITES if site.must_cover}
    cost = grep_cost(JOIN.files, "join", may_call, {(JOIN.target.file, 2)})
    assert cost == GrepCost(
        hit_lines=5,
        true_lines=2,
        noise_lines=2,
        bytes=len(_JOIN_GREP.encode("utf-8")),
    )


#: ``git ls-files -s -z``：普通文件、可执行文件、文件符号链接、目录符号链接、子模块各一项。
_STAGE = b"".join(
    f"{mode} {'0' * 40} 0\t{path}\0".encode()
    for mode, path in (
        ("100644", "src/a.ts"),
        ("100755", "bin/run.sh"),
        ("120000", "src/link.ts"),
        ("120000", "src/linkdir"),
        ("160000", "vendor/sub"),
    )
)


def test_git_grep_searches_only_regular_index_entries() -> None:
    # 2026-12-26 夜间档评审（RFC-0047 阶段 2）：zod 的符号链接让扫描崩溃。git grep 只搜模式为
    # 100644 / 100755 的索引项（builtin/grep.c 的 grep_cache），链接与子模块既不读也不跟随。
    assert regular_files(_STAGE) == ["src/a.ts", "bin/run.sh"]


def test_the_sweep_reads_cost_sources_with_their_crlf_kept(tmp_path: Path) -> None:
    # 2026-12-27 #2181 Codex P2：git grep 原样输出行里的 \r；量成本时若把 \r\n 读成 \n，
    # CRLF 文件的 grep 字节会少算（每个输出行少 1 字节）。
    (tmp_path / "a.py").write_bytes(b"x = join(1)\r\ny = 2\r\n")
    files = LazySources(tmp_path, ["a.py"], keep_newlines=True)
    assert grep_output(files, "join") == "a.py:1:x = join(1)\r\na.py-2-y = 2\r\n"


#: 覆盖 -w 词边界、行首行尾、无结尾换行、相邻命中合并、-I 跳过二进制、CRLF 行尾。
_GIT_FIXTURE = {
    "a.py": "join\nx = rejoin(1)\ny = join_all()\nz = a.join(b)\n\n\nlast.join()",
    "b/c.py": "def join():\n    pass\n",
    "bin.dat": "join\0binary\n",
    "crlf.py": "x = join(1)\r\ny = 2\r\n",
    "d.txt": "nothing here\n",
    "e.py": "join\njoin\nfoo\nbar\nrejoin join\n",
}
#: 只进索引的链接（模式、路径、链接目标）：不建真实链接，Windows 上也能跑。
_INDEX_LINKS = (
    ("120000", "link.py", b"a.py"),
    ("120000", "linkdir", b"b"),
    ("160000", "sub", b"sub"),
)


def _git(root: Path, env: dict[str, str], *args: str, data: bytes = b"") -> bytes:
    done = subprocess.run(
        ["git", *args], cwd=root, env=env, input=data, check=True, capture_output=True
    )
    return done.stdout


def _real_git_grep(root: Path, name: str, *, links: bool = False) -> bytes:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"}
    for rel, text in _GIT_FIXTURE.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *args], cwd=root, env=env, check=True)
    for mode, rel, target in _INDEX_LINKS if links else ():
        blob = _git(root, env, "hash-object", "-w", "--stdin", data=target)
        info = f"{mode},{blob.decode('ascii').strip()},{rel}"
        _git(root, env, "update-index", "--add", "--cacheinfo", info)
    grep = ["grep", "--no-color", "-n", "-w", "-I", "-F", "-C1", "-e", name]
    return subprocess.run(
        ["git", *grep], cwd=root, env=env, check=True, capture_output=True
    ).stdout


@pytest.mark.slow_ok  # 真实 git 子进程
def test_grep_cost_bytes_equal_real_git_grep_stdout(tmp_path: Path) -> None:
    # RFC-0047 测试 11：一处定义，用真实 git grep 钉住（需要 git；CI 判定）。
    real = _real_git_grep(tmp_path, "join")
    assert grep_cost(_GIT_FIXTURE, "join", (), ()).bytes == len(real)


@pytest.mark.slow_ok  # 真实 git 子进程
def test_grep_output_equals_real_git_grep_stdout(tmp_path: Path) -> None:
    # RFC-0047 测试 11：逐字节相同，失败时直接看出差在哪一行。
    real = _real_git_grep(tmp_path, "join")
    assert grep_output(_GIT_FIXTURE, "join") == real.decode("utf-8")


@pytest.mark.slow_ok  # 真实 git 子进程
def test_the_swept_files_give_real_git_grep_output_beside_links(tmp_path: Path) -> None:
    # 2026-12-26 夜间档评审：扫描读入的文件（tracked_files）与 git grep 搜索的是同一集合，
    # 索引里有文件 / 目录符号链接与子模块时仍逐字节相同（需要 git；CI 判定）。读法与扫描量成本时
    # 相同（保留 CRLF，2026-12-27 #2181 Codex P2）。
    real = _real_git_grep(tmp_path, "join", links=True)
    files = LazySources(tmp_path, tracked_files(tmp_path), keep_newlines=True)
    assert grep_output(files, "join") == real.decode("utf-8")
