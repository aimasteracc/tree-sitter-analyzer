"""多语言评测夹具必须盖住每一个内置语言，并且手写标注与独立扫描一致。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "benchmarks"))

from multilang_eval.adversarial import (  # noqa: E402
    judge_decoy,
    judge_recursion,
    judge_rename,
)
from multilang_eval.fixture_specs import all_specs  # noqa: E402
from multilang_eval.oracle import direct_callers  # noqa: E402
from multilang_eval.report import _scaled, render  # noqa: E402
from multilang_eval.score import (  # noqa: E402
    bytes_per_correct_caller,
    is_refusal,
    search_hit,
)
from multilang_eval.session import _capture  # noqa: E402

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


def test_commented_call_is_not_a_caller() -> None:
    files = {"m": "def consumer():\n    # helper() is intentionally not called\n    return 1\n"}
    assert direct_callers(files, "python", "helper") == []


def test_string_literal_call_is_not_a_caller() -> None:
    files = {"m": 'def consumer():\n    text = "helper()"\n    return 1\n'}
    assert direct_callers(files, "python", "helper") == []


def test_bytes_per_correct_caller_uses_that_response() -> None:
    # 同一次回答的字节数只除以这次的真阳性。0 个真阳性没有比值。
    assert bytes_per_correct_caller(10, 2) == 5.0
    assert bytes_per_correct_caller(4867, 0) is None


def test_search_hit_ignores_the_echoed_query() -> None:
    echoed = {"success": True, "verdict": "NOT_FOUND", "query": "helper", "results": []}
    assert search_hit(echoed, "helper", field="name") is False


def test_search_hit_reads_a_result_entry() -> None:
    found = {
        "success": True,
        "verdict": "INFO",
        "query": "helper",
        "results": [{"name": "helper", "file": "lib.py"}],
    }
    assert search_hit(found, "helper", field="name") is True


def test_missing_payload_is_not_a_refusal() -> None:
    assert is_refusal(None, is_error=True) is False


def test_rename_without_an_answer_does_not_pass() -> None:
    assert judge_rename(None, None, {"alpha"})["pass"] is False


def test_decoy_without_an_answer_does_not_pass() -> None:
    assert judge_decoy(None, "decoy_caller")["pass"] is False


def test_recursion_without_an_answer_does_not_pass() -> None:
    assert judge_recursion(None, timed_out=False)["pass"] is False


def test_recursion_accepts_an_explicit_unknown() -> None:
    payload = {"completeness": "unknown", "callees": []}
    assert judge_recursion(payload, timed_out=False)["pass"] is True


def test_missing_latency_stays_blank() -> None:
    assert _scaled(None, 1000) is None
    assert _scaled(0, 1000) == 0.0
    text = render(
        {
            "languages": [
                {
                    "language": "php",
                    "tier": "pipeline_registered",
                    "warm_p50_seconds": None,
                    "warm_p95_seconds": None,
                    "index_rss_bytes": None,
                    "callers": {},
                }
            ],
            "repos": [
                {
                    "id": "php-monolog",
                    "language": "php",
                    "commit": "abc",
                    "warm_p50_seconds": None,
                    "index_rss_bytes": None,
                }
            ],
        }
    )
    assert "| php | pipeline_registered | — | — | — | — |" in text
    assert "| php-monolog | php | `abc` | — | — | — |" in text


def test_capture_reads_a_full_stdout_without_timing_out() -> None:
    import sys

    result = _capture(
        [sys.executable, "-c", "import sys; sys.stdout.write('x' * 100000)"],
        cwd=ROOT,
        env={"PATH": "/usr/bin"},
        timeout=5,
    )
    assert result["timed_out"] is False
    assert result["exit_code"] == 0
    assert result["stdout_bytes"] == 100000
