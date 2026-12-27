"""``scripts.wrong_complete.candidates`` 的单元测试（夜间扫描的目标抽样）。

前三个用例原样移自 ``test_sweep.py``（该文件已到 500 行上限）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.wrong_complete.candidates import java_methods, python_methods, sample
from scripts.wrong_complete.sites import Target


def test_python_methods_are_enumerated_with_their_class(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(
        "class A:\n    def run(self):\n        pass\n\n\ndef free():\n    pass\n",
        encoding="utf-8",
    )
    assert python_methods(tmp_path, ["m.py"]) == [Target("m.py", "run", "A", 2)]


def test_java_methods_skip_constructors_and_calls(tmp_path: Path) -> None:
    text = (
        "public final class Gson {\n"
        "  public Gson() {\n"
        "  }\n"
        "  public Object getDelegateAdapter(Object a) {\n"
        "    return toJson(a);\n"
        "  }\n"
        "}\n"
    )
    (tmp_path / "Gson.java").write_text(text, encoding="utf-8")
    assert java_methods(tmp_path, ["Gson.java"]) == [
        Target("Gson.java", "getDelegateAdapter", "Gson", 4)
    ]


def test_sample_picks_single_definition_methods_with_call_lines(tmp_path: Path) -> None:
    # 临时目录里的小项目，不扫描本仓库（#1779 教训）。
    files = {
        "a.py": "class A:\n    def render_all(self):\n        return 1\n\n    def unused_one(self):\n        return 2\n",
        "b.py": "from a import A\n\n\ndef go(x: A):\n    return x.render_all()\n",
        "c.py": "class C:\n    def render_all(self):\n        return 3\n\n    def solo_call(self):\n        return self.render_all()\n",
        "d.py": "def go2(c):\n    return c.solo_call()\n",
    }
    for rel, text in files.items():
        (tmp_path / rel).write_text(text, encoding="utf-8")
    picked = sample(tmp_path, "py", 1, 10, files=sorted(files))
    assert [c.target.qualified for c in picked] == ["C.solo_call"]


#: 方法 ``Progress.track`` 之外，模块级的函数 ``track`` 是同名的第二个定义；
#: 另有 5 个只定义一次、各被调用一次的方法。
_AMBIGUOUS = {
    "p.py": (
        "def track(x):\n    return Progress().track(x)\n\n\n"
        "class Progress:\n    def track(self, x):\n        return x\n\n"
        "    def first(self):\n        return 1\n\n    def second(self):\n        return 2\n\n"
        "    def third(self):\n        return 3\n\n    def fourth(self):\n        return 4\n\n"
        "    def fifth(self):\n        return 5\n"
    ),
    "q.py": (
        "def go(p):\n    p.first()\n    p.second()\n    p.third()\n"
        "    p.fourth()\n    return p.fifth()\n"
    ),
}


def _picks(root: Path, files: dict[str, str]) -> list[str]:
    root.mkdir(exist_ok=True)
    for rel, text in files.items():
        (root / rel).write_text(text, encoding="utf-8")
    return [c.target.qualified for c in sample(root, "py", 7, 10, files=sorted(files))]


def test_sample_skips_a_method_that_shares_its_name_with_a_module_function(
    tmp_path: Path,
) -> None:
    # PR #2181 夜间运行 52008181701：rich 的 Progress.track 与模块函数 track 同名，
    # 抽样只数类方法，把这个名字当成唯一定义；裸名提问得到两个定义的调用方并集，
    # 记分板记下 1 个假调用方（test_track）。
    assert "Progress.track" not in _picks(tmp_path, _AMBIGUOUS)


def test_skipping_a_shared_name_keeps_the_other_picks_in_order(tmp_path: Path) -> None:
    # PR #2181 夜间运行 52008181701：排除放在打乱之后，已审阅的其余目标与顺序不变，
    # 夜间基线只需重审替换进来的目标。对照项目把模块函数改名，方法与调用行完全相同。
    module = _AMBIGUOUS["p.py"].replace("def track(x)", "def helper(x)", 1)
    unambiguous = _picks(tmp_path / "b", {**_AMBIGUOUS, "p.py": module})
    expected = [name for name in unambiguous if name != "Progress.track"]
    # 对照项目抽中全部 6 个方法（含 Progress.track），比较才有意义。
    assert (_picks(tmp_path / "a", _AMBIGUOUS), len(unambiguous)) == (expected, 6)


#: 两种合法的 Python 源文件编码：UTF-8 BOM，与 PEP 263 声明的 Latin-1（含非 ASCII 字节）。
_ENCODED = {
    "utf8_bom": b"\xef\xbb\xbf",
    "pep263_latin1": b"# -*- coding: latin-1 -*-\nLABEL = 'caf\xe9'\n\n\n",
}


@pytest.mark.parametrize("prefix", _ENCODED.values(), ids=_ENCODED.keys())
def test_sample_counts_a_same_name_function_in_an_encoded_file(
    tmp_path: Path, prefix: bytes
) -> None:
    # PR #2190 评审（44f5e6b4）：按 UTF-8 文本解析时 b.py 被跳过，同名模块函数漏算，
    # Progress.track 仍被当成唯一定义。Progress.first 是对照，应照常抽中。
    files = {
        "a.py": b"class Progress:\n    def track(self, x):\n        return x\n\n"
        b"    def first(self):\n        return 1\n",
        "b.py": prefix + b"def track(x):\n    return x\n",
        "c.py": b"def go(p):\n    p.first()\n    return p.track(1)\n",
    }
    for rel, data in files.items():
        (tmp_path / rel).write_bytes(data)
    picked = sample(tmp_path, "py", 7, 10, files=sorted(files))
    assert [c.target.qualified for c in picked] == ["Progress.first"]


@pytest.mark.parametrize("prefix", _ENCODED.values(), ids=_ENCODED.keys())
def test_python_methods_read_an_encoded_file(tmp_path: Path, prefix: bytes) -> None:
    # PR #2190 评审（44f5e6b4）：方法枚举与定义计数按同一种编码规则读取源文件。
    (tmp_path / "m.py").write_bytes(
        prefix + b"class A:\n    def run(self):\n        pass\n"
    )
    line = prefix.count(b"\n") + 2
    assert python_methods(tmp_path, ["m.py"]) == [Target("m.py", "run", "A", line)]
