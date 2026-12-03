"""多语言评测夹具必须盖住每一个内置语言，并且手写标注与独立扫描一致。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "benchmarks"))

from multilang_eval.fixture_specs import all_specs  # noqa: E402
from multilang_eval.oracle import direct_callers  # noqa: E402

from tree_sitter_analyzer.language_inventory import build_inventory  # noqa: E402


def test_eval_fixtures_cover_every_builtin_language() -> None:
    inventory = {row["language"] for row in build_inventory()["languages"]}
    assert set(all_specs()) == inventory


def test_hand_labels_match_the_independent_call_scan() -> None:
    for language, spec in all_specs().items():
        direct = spec.get("direct")
        if not direct:
            continue
        files = spec["files"]
        assert isinstance(files, dict)
        assert isinstance(direct, dict)
        for symbol, expected in direct.items():
            scope = {"lib": files["lib"]} if language == "c" and symbol == "same" else files
            assert direct_callers(scope, language, symbol) == sorted(expected)


def test_module_level_call_is_not_attributed_to_the_previous_function() -> None:
    # 函数结束后的顶层调用，扫描不能把它记成上一个函数的调用。
    files = {"m": "def earlier():\n    return 1\n\nhelper()\n"}
    assert direct_callers(files, "python", "helper") == []


def test_indented_statement_after_a_function_is_not_that_function() -> None:
    # requests 的 check_compatibility 写在函数后面的 try 里，缩进大于上一个 def。
    files = {"m": "def earlier():\n    return 1\n\ntry:\n    helper()\nexcept Exception:\n    pass\n"}
    assert direct_callers(files, "python", "helper") == []
