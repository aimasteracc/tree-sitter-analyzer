"""``scripts/wrong_complete/grep_cost.py`` 的测试：grep 成本的唯一定义（RFC-0047 §1、测试 11）。

纯函数测试用真实用例 py-1798 的文件；测试 11 在 ``tmp_path`` 里建一个 git 仓库，把仿出的
输出与真实 ``git grep`` 逐字节比较（需要 git，CI 判定）。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from scripts.wrong_complete.grep_cost import GrepCost, grep_cost, grep_output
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


#: 覆盖 -w 词边界、行首行尾、无结尾换行、相邻命中合并、-I 跳过二进制。
_GIT_FIXTURE = {
    "a.py": "join\nx = rejoin(1)\ny = join_all()\nz = a.join(b)\n\n\nlast.join()",
    "b/c.py": "def join():\n    pass\n",
    "bin.dat": "join\0binary\n",
    "d.txt": "nothing here\n",
    "e.py": "join\njoin\nfoo\nbar\nrejoin join\n",
}


def _real_git_grep(root: Path, name: str) -> bytes:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"}
    for rel, text in _GIT_FIXTURE.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *args], cwd=root, env=env, check=True)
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
