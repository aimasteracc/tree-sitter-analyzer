"""大仓库读取预算的启动配置、错误证据和降级提示。"""

import json
import os
import subprocess
import sys

import pytest

from tree_sitter_analyzer import index_snapshot
from tree_sitter_analyzer.api.pulse_evidence import PulseSourceError


@pytest.mark.parametrize(
    ("size", "deadline", "mib", "seconds"),
    [
        ("2304", "180", 2304, 180),
        ("4096", "300", 4096, 300),
        ("4097", "301", 512, 60),
        ("0", "59", 512, 60),
        ("+600", "NaN", 512, 60),
        ("9" * 5000, "90.0", 512, 60),
    ],
)
def test_process_snapshot_budgets(size, deadline, mib, seconds):
    code = """
import json
from tree_sitter_analyzer import index_snapshot as owner
print(json.dumps([owner._MAX_CHARGED_BYTES,
                  owner._BACKUP_BYTE_BUDGET + owner._SNAPSHOT_OVERHEAD_BYTES,
                  owner._CERTIFICATION_DEADLINE_SECONDS]))
"""
    env = dict(
        os.environ,
        TSA_INDEX_SNAPSHOT_MIB=size,
        TSA_INDEX_CERTIFICATION_SECONDS=deadline,
    )
    values = subprocess.check_output([sys.executable, "-c", code], env=env, timeout=20)
    assert json.loads(values) == [mib * 1024**2, mib * 1024**2, seconds]


@pytest.mark.parametrize("reason", ["INDEX_SNAPSHOT_CAPACITY", "INDEX_BACKUP_BUDGET"])
def test_capacity_advice_does_not_promise_fresh_source(reason):
    error = PulseSourceError(reason, capture_phase=True)
    assert error.evidence()["freshness"] == "unknown"
    assert reason in error.next_step()
    assert "TSA_INDEX_SNAPSHOT_MIB" in error.next_step()
    assert "60 s" not in error.next_step()


def test_status_reports_unavailable_counts_instead_of_implying_empty_index(
    tmp_path, monkeypatch
):
    from tree_sitter_analyzer.index_status_response import build_index_status_response

    monkeypatch.setattr(
        index_snapshot,
        "_capture_existing_snapshot",
        lambda *args, **kwargs: index_snapshot._unknown("INDEX_SNAPSHOT_CAPACITY"),
    )
    result = build_index_status_response(str(tmp_path), "json", include_lag=False)
    assert result["snapshot_id"] is None
    assert result["completeness"] == "unknown"
    assert "TSA_INDEX_SNAPSHOT_MIB" in result["hint"]
    assert "0 files" not in result["agent_summary"]["summary_line"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(" 600 ", 600), ("4096", 4096), ("4097", 512), ("-600", 512), ("６００", 512)],
)
def test_integer_limits_require_ascii_decimal(monkeypatch, raw, expected):
    from tree_sitter_analyzer.index_snapshot_limits import _bounded_int

    monkeypatch.setenv("TSA_INDEX_SNAPSHOT_MIB", raw)
    assert _bounded_int("TSA_INDEX_SNAPSHOT_MIB", 512, 4096) == expected


@pytest.mark.parametrize("reason", ["INDEX_SNAPSHOT_CAPACITY", "INDEX_BACKUP_BUDGET"])
def test_status_capacity_is_not_a_missing_index(tmp_path, monkeypatch, reason):
    from tree_sitter_analyzer.index_status_response import build_index_status_response

    monkeypatch.setattr(
        index_snapshot,
        "_capture_existing_snapshot",
        lambda *args, **kwargs: index_snapshot._unknown(reason),
    )
    result = build_index_status_response(str(tmp_path), "json", include_lag=False)
    assert result["indexed"] is None
    assert result["index_state"] == "snapshot_capacity_exceeded"
    assert (
        result["total_files"]
        is result["total_symbols"]
        is result["total_edges"]
        is None
    )
    assert result["snapshot_id"] is None
    assert result["completeness"] == "unknown"
    assert result["oracle_reason"] == reason
    assert "Do not rebuild" in result["agent_summary"]["next_step"]
