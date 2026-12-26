"""grep 成本的唯一定义（RFC-0047 §1）：从 ``{path: text}`` 仿出 ``git grep`` 的标准输出。

仿的命令（在仓库根目录、对已跟踪文件运行）::

    git grep --no-color -n -w -I -F -C1 -e <name>

PR 档的夹具写在临时目录里、不是 git 仓库（``tsa_driver.py:16-22``），夜间与发布档是
真实仓库；两者都走这里的同一个定义。一个测试把本模块的输出钉成与真实 ``git grep``
逐字节相同（RFC-0047 测试 11）。

仿真的规则（git ``grep.c`` 的行为）：

* ``-F -w``：固定字符串；某一处出现的前一个字符与后一个字符都不是词字符
  （ASCII 字母、数字、下划线）或是行首 / 行尾，该行即命中。第一处出现不满足时
  继续看后面的出现（git 也会重试）。
* ``-I``：前 8000 字节里含 NUL 的文件视为二进制，跳过。
* ``-n -C1``：命中行写 ``path:N:text``，上下文行写 ``path-N-text``；同一文件里
  不相邻的两段之间、以及两个文件的输出之间写一行 ``--``。
* 文件按路径的字节序输出（git 索引顺序）；行按 ``\\n`` 切分，``\\r`` 留在行内。
* 只搜索索引里的普通文件（``regular_files``）：符号链接与子模块既不读也不跟随。

本模块**不导入** ``tree_sitter_analyzer``。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

#: git 判二进制只看前 8000 字节里有没有 NUL（``buffer_is_binary``）。
_BINARY_PROBE_BYTES = 8000
#: ``-C1``：命中行前后各一行上下文。
_CONTEXT = 1
#: 段与段之间的分隔行（``--no-color`` 时不着色）。
_SEPARATOR = "--"
#: git grep 搜索的索引项模式：普通文件与可执行文件（``builtin/grep.c`` 的 ``grep_cache`` 跳过
#: ``!S_ISREG`` 的项，即 120000 符号链接与 160000 子模块）。
_REGULAR_MODES = frozenset({b"100644", b"100755"})


@dataclass(frozen=True)
class GrepCost:
    """一个裸名的 grep 成本（RFC-0047 §1 的 ``grep.*`` 字段）。

    ``bytes`` 是 grep 成本的**下界**：不含智能体为判别命中而读文件的字节。
    """

    hit_lines: int
    true_lines: int
    noise_lines: int
    bytes: int


def regular_files(ls_files_stage: bytes) -> list[str]:
    """``git ls-files -s -z`` 的输出 → git grep 会搜索的路径（索引顺序）。

    每项是 ``<mode> <object> <stage>\\t<path>``；只留模式为普通文件的项。符号链接不跟随：
    读链接会读到目标文件（文件链接）或读不了（目录链接），git grep 两者都不搜。
    """
    paths = []
    for entry in ls_files_stage.split(b"\0"):
        meta, _tab, path = entry.partition(b"\t")
        if meta.split(b" ", 1)[0] in _REGULAR_MODES:
            paths.append(path.decode("utf-8"))
    return paths


def _word_char(ch: str) -> bool:
    """git 的 ``word_char``：ASCII 字母、数字或下划线（非 ASCII 字节都不是）。"""
    return ch.isascii() and (ch.isalnum() or ch == "_")


def is_word_hit(line: str, name: str) -> bool:
    """``-F -w``：``line`` 里是否有一处 ``name`` 两侧都在词边界上。"""
    start = line.find(name)
    while start != -1:
        end = start + len(name)
        before = start == 0 or not _word_char(line[start - 1])
        after = end == len(line) or not _word_char(line[end])
        if before and after:
            return True
        start = line.find(name, start + 1)
    return False


def _lines(text: str) -> list[str]:
    """按 ``\\n`` 切行；结尾的换行不产生空行，没有结尾换行的最后一行照样算一行。"""
    if not text:
        return []
    parts = text.split("\n")
    return parts[:-1] if text.endswith("\n") else parts


def _is_binary(text: str) -> bool:
    return b"\0" in text.encode("utf-8")[:_BINARY_PROBE_BYTES]


def _file_hits(
    files: Mapping[str, str], name: str
) -> list[tuple[str, list[str], list[int]]]:
    """按 git 输出顺序：``(path, 行列表, 命中行号)``，只含有命中的文本文件。"""
    if not name:
        raise ValueError("grep needs a non-empty name")
    out: list[tuple[str, list[str], list[int]]] = []
    for path in sorted(files, key=lambda p: p.encode("utf-8")):
        text = files[path]
        if _is_binary(text):
            continue
        lines = _lines(text)
        hits = [n for n, line in enumerate(lines, 1) if is_word_hit(line, name)]
        if hits:
            out.append((path, lines, hits))
    return out


def grep_output(files: Mapping[str, str], name: str) -> str:
    """``git grep --no-color -n -w -I -F -C1 -e <name>`` 的标准输出文本。"""
    out: list[str] = []
    for path, lines, hits in _file_hits(files, name):
        hit_set = frozenset(hits)
        shown = sorted(
            {
                n
                for hit in hits
                for n in range(
                    max(1, hit - _CONTEXT), min(len(lines), hit + _CONTEXT) + 1
                )
            }
        )
        previous = 0
        for n in shown:
            first_of_later_file = previous == 0 and bool(out)
            if first_of_later_file or (previous and n > previous + 1):
                out.append(_SEPARATOR)
            sign = ":" if n in hit_set else "-"
            out.append(f"{path}{sign}{n}{sign}{lines[n - 1]}")
            previous = n
    return "".join(f"{line}\n" for line in out)


def hit_keys(files: Mapping[str, str], name: str) -> frozenset[tuple[str, int]]:
    """全部命中行 ``(path, line)``。"""
    return frozenset(
        (path, n) for path, _lines_, hits in _file_hits(files, name) for n in hits
    )


def grep_cost(
    files: Mapping[str, str],
    name: str,
    may_call: Iterable[tuple[str, int]],
    own_definition: Iterable[tuple[str, int]],
) -> GrepCost:
    """一个裸名的 grep 成本。

    ``may_call`` 是判定器的可能调用点 ``(file, line)``；``own_definition`` 是目标
    自身的定义行（不算噪声）。噪声行 = 命中行 − 真实行 − 自身定义行（集合差，
    同一行不会被减两次）。
    """
    hits = hit_keys(files, name)
    true = hits & frozenset(may_call)
    noise = hits - true - frozenset(own_definition)
    return GrepCost(
        hit_lines=len(hits),
        true_lines=len(true),
        noise_lines=len(noise),
        bytes=len(grep_output(files, name).encode("utf-8")),
    )
