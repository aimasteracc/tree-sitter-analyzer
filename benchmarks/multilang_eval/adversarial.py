"""变形测试：答案必须跟着源码一起变，而且不能把同名诱饵算成已证实的调用者。"""

from __future__ import annotations

import re
import textwrap
from pathlib import Path
from typing import Any

from multilang_eval.oracle import definition_lines
from multilang_eval.score import completeness_of, is_refusal, listed_names


def _rewrite(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def shift_leading_newline(lib: Path) -> None:
    _rewrite(lib, "\n" + lib.read_text(encoding="utf-8"))


def rename_identifier(root: Path, old: str, new: str) -> None:
    pattern = re.compile(rf"(?<![\w]){re.escape(old)}(?![\w])")
    for path in root.rglob("*"):
        if path.is_file():
            _rewrite(path, pattern.sub(new, path.read_text(encoding="utf-8")))


def append_recursion(lib: Path, language: str) -> None:
    snippet = {
        "python": "\ndef rec(n):\n    if n <= 0:\n        return 0\n    return rec(n - 1)\n",
        "javascript": "\nfunction rec(n) {\n    if (n <= 0) { return 0; }\n    return rec(n - 1);\n}\n",
        "typescript": "\nfunction rec(n: number): number {\n    if (n <= 0) { return 0; }\n    return rec(n - 1);\n}\n",
        "java": "\npublic static int rec(int n) {\n    if (n <= 0) { return 0; }\n    return rec(n - 1);\n}\n",
        "csharp": "\npublic static int rec(int n) {\n    if (n <= 0) { return 0; }\n    return rec(n - 1);\n}\n",
        "go": "\nfunc rec(n int) int {\n    if n <= 0 { return 0 }\n    return rec(n - 1)\n}\n",
        "rust": "\nfn rec(n: i32) -> i32 {\n    if n <= 0 { return 0; }\n    return rec(n - 1);\n}\n",
        "c": "\nint rec(int n) {\n    if (n <= 0) { return 0; }\n    return rec(n - 1);\n}\n",
        "cpp": "\nint rec(int n) {\n    if (n <= 0) { return 0; }\n    return rec(n - 1);\n}\n",
        "php": "\nfunction rec(int $n): int {\n    if ($n <= 0) { return 0; }\n    return rec($n - 1);\n}\n",
        "ruby": "\ndef rec(n)\n  return 0 if n <= 0\n  rec(n - 1)\nend\n",
        "kotlin": "\nfun rec(n: Int): Int {\n    if (n <= 0) { return 0 }\n    return rec(n - 1)\n}\n",
        "swift": "\nfunc rec(_ n: Int) -> Int {\n    if n <= 0 { return 0 }\n    return rec(n - 1)\n}\n",
        "scala": "\ndef rec(n: Int): Int = {\n    if (n <= 0) { return 0 }\n    return rec(n - 1)\n}\n",
        "bash": "\nrec() {\n    echo \"$1\"\n}\n",
        "lua": "\nlocal function rec(n)\n    if n <= 0 then return 0 end\n    return rec(n - 1)\nend\n",
    }.get(language)
    if snippet is None:
        return
    # Java/C#/Scala 的函数必须留在类型里面，插在最后一个闭合括号之前。
    text = lib.read_text(encoding="utf-8")
    if language in {"java", "csharp", "scala"}:
        head, _, tail = text.rpartition("}")
        _rewrite(lib, head + snippet + "}" + tail)
        return
    _rewrite(lib, text + snippet)


def write_decoy(root: Path, language: str, extension: str) -> None:
    """同一目录再放一个 helper，decoy_caller 只调用这一个。"""
    body = {
        "python": "def helper(x):\n    return x\n\ndef decoy_caller():\n    return helper(1)\n",
        "javascript": "function helper(x) {\n    return x;\n}\nfunction decoy_caller() {\n    return helper(1);\n}\n",
        "typescript": "function helper(x: number): number {\n    return x;\n}\nfunction decoy_caller(): number {\n    return helper(1);\n}\n",
        "go": "package main\n\nfunc helper(x int) int {\n    return x\n}\nfunc decoyCaller() int {\n    return helper(1)\n}\n",
        "rust": "fn helper(x: i32) -> i32 {\n    return x;\n}\nfn decoy_caller() -> i32 {\n    return helper(1);\n}\n",
        "c": "int helper(int x) {\n    return x;\n}\nint decoy_caller(void) {\n    return helper(1);\n}\n",
        "cpp": "int helper(int x) {\n    return x;\n}\nint decoy_caller() {\n    return helper(1);\n}\n",
        "java": "package demo;\npublic class Decoy {\npublic static int helper(int x) {\n    return x;\n}\npublic static int decoyCaller() {\n    return helper(1);\n}\n}\n",
        "csharp": "namespace Demo;\npublic class Decoy {\npublic static int helper(int x) {\n    return x;\n}\npublic static int decoyCaller() {\n    return helper(1);\n}\n}\n",
        "php": "<?php\nfunction helper(int $x): int {\n    return $x;\n}\nfunction decoy_caller(): int {\n    return helper(1);\n}\n",
        "ruby": "def helper(x)\n  x\nend\ndef decoy_caller\n  helper(1)\nend\n",
        "kotlin": "package demo\nfun helper(x: Int): Int {\n    return x\n}\nfun decoyCaller(): Int {\n    return helper(1)\n}\n",
        "swift": "func helper(_ x: Int) -> Int {\n    return x\n}\nfunc decoyCaller() -> Int {\n    return helper(1)\n}\n",
        "scala": "package demo\nobject Decoy {\ndef helper(x: Int): Int = {\n    return x\n}\ndef decoyCaller(): Int = {\n    return helper(1)\n}\n}\n",
        "bash": "helper() {\n    echo \"$1\"\n}\ndecoy_caller() {\n    helper 1\n}\n",
        "lua": "local function helper(x)\n    return x\nend\nlocal function decoy_caller()\n    return helper(1)\nend\n",
    }.get(language)
    if body is None:
        return
    name = "decoy_caller" if "decoy_caller" in body else "decoyCaller"
    path = root / f"decoy{extension}"
    _rewrite(path, body)
    # 返回实际的调用者名字，供断言使用。
    path.with_suffix(path.suffix + ".who").write_text(name, encoding="utf-8")


def decoy_caller_name(root: Path, extension: str) -> str:
    marker = root / f"decoy{extension}.who"
    return marker.read_text(encoding="utf-8").strip() if marker.exists() else "decoy_caller"


def huge_python(root: Path) -> None:
    """2000 个生成函数，其中一个调用 helper。用来看大文件会不会静默丢符号。"""
    chunks = ["def needle_fn(x):\n    return helper(x)\n"]
    for index in range(2000):
        chunks.append(f"def gen_{index}(x):\n    return x + {index}\n")
    _rewrite(root / "generated.py", "\n".join(chunks))


def line_of(payload: dict[str, Any] | None, symbol: str) -> int | None:
    found: list[int] = []

    def walk(node: Any, current: str | None) -> None:
        if isinstance(node, dict):
            name = node.get("name") or node.get("symbol") or current
            if isinstance(name, str):
                current = name
            line = node.get("line")
            if isinstance(line, int) and current and symbol in current:
                found.append(line)
            for value in node.values():
                walk(value, current if isinstance(current, str) else None)
        elif isinstance(node, list):
            for value in node:
                walk(value, current)

    walk(payload, None)
    return found[0] if found else None


def judge_shift(
    files: dict[str, str], language: str, payload: dict[str, Any] | None
) -> dict[str, Any]:
    expected = definition_lines(files, language, "helper")
    # 文件开头多了一行，定义行号 +1。
    want = expected[0][1] + 1 if expected else None
    got = line_of(payload, "helper")
    return {
        "kind": "line_shift",
        "expected_line": want,
        "reported_line": got,
        "pass": got == want if got is not None and want is not None else None,
        "note": None if got is not None else "symbol search returned no line",
    }


def judge_rename(
    new_payload: dict[str, Any] | None,
    old_payload: dict[str, Any] | None,
    expected: set[str],
) -> dict[str, Any]:
    reported = set(listed_names(new_payload, "callers"))
    old_reported = set(listed_names(old_payload, "callers"))
    completeness = completeness_of(new_payload)
    # 改名后，旧名字不应当再带着原来的调用者。
    # 没有响应时旧名单是空的，不能当成「旧名字已经消失」。
    if new_payload is None or old_payload is None:
        return {
            "kind": "rename",
            "new_name_exact": False,
            "old_name_cleared": False,
            "new_completeness": completeness,
            "pass": False,
        }
    old_clear = old_reported == set() or str(old_payload.get("verdict")) in {
        "NOT_FOUND",
        "ERROR",
    }
    exact_new = reported == expected
    # 语言本来就不给完整调用图时，改名后仍不声称完整，并且旧名字已消失。
    honest_gap = completeness != "complete" and old_clear
    return {
        "kind": "rename",
        "new_name_exact": exact_new,
        "old_name_cleared": old_clear,
        "new_completeness": completeness,
        "pass": (exact_new and old_clear) or honest_gap,
    }


def judge_decoy(
    original_payload: dict[str, Any] | None, decoy_name: str
) -> dict[str, Any]:
    """原文件上的 helper 若声称完整，就不能把只调用另一个 helper 的函数算进来。"""
    if original_payload is None:
        return {
            "kind": "decoy_same_name",
            "completeness": None,
            "leaked_into_complete_answer": None,
            "pass": False,
        }
    reported = set(listed_names(original_payload, "callers"))
    completeness = completeness_of(original_payload)
    leaked = decoy_name in reported and completeness == "complete"
    return {
        "kind": "decoy_same_name",
        "completeness": completeness,
        "leaked_into_complete_answer": leaked,
        "pass": not leaked,
    }


def judge_recursion(
    payload: dict[str, Any] | None, *, timed_out: bool, is_error: bool = False
) -> dict[str, Any]:
    names = set(listed_names(payload, "callees"))
    completeness = completeness_of(payload)
    refused = is_refusal(payload, is_error=is_error)
    # 超时或没有响应不算通过。声称完整时必须看见 rec 自己；明确拒绝也不算说错。
    passed = payload is not None and (not timed_out) and (
        (completeness == "complete" and "rec" in names) or refused or ("rec" in names)
    )
    return {
        "kind": "recursion",
        "timed_out": timed_out,
        "completeness": completeness,
        "callees": sorted(names),
        "pass": passed,
    }


def mixed_go_caller() -> str:
    return textwrap.dedent(
        """\
        package main

        func helper(x int) int {
            return x
        }

        func other() int {
            return helper(1)
        }
        """
    )
