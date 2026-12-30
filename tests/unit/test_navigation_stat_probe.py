"""#2081：只用临时文件和模拟请求校验诊断口径。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import navigation_stat_probe as probe


def test_probe_counts_repeats_and_failures_without_exposing_paths(tmp_path: Path):
    original = os.stat

    async def execute(project: str, request: Path) -> bytes:
        for _ in range(2):
            os.stat(request)
        os.stat(request)
        try:
            os.stat(request / "missing")
        except FileNotFoundError:
            return b"ok"
        raise AssertionError("缺失文件的错误被吞掉")

    async def run() -> dict[str, Any]:
        records: list[dict[str, Any]] = []
        with probe.measure(records, instrumented=True):
            assert await probe.navigation._execute("root", tmp_path) == b"ok"
        assert len(records) == 1
        return records[0]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(probe.navigation, "_execute", execute)
        record = asyncio.run(run())
    assert os.stat is original
    assert record["unique_paths"] == 2
    assert sorted(row["calls"] for row in record["sites"]) == [1, 1, 2]
    assert sum(row["errors"] for row in record["sites"]) == 1
    assert all(row["unique_paths"] == 1 for row in record["sites"])
    assert all(0 <= row["stat_ns"] <= record["host_ns"] for row in record["sites"])
    assert str(tmp_path) not in json.dumps(record)


def test_control_and_exception_restore_original_functions(tmp_path, monkeypatch):
    original = os.stat

    async def execute(project: str, request: Path) -> bytes:
        if project == "fail":
            raise ValueError("interrupted")
        assert os.stat is original
        return b"ok"

    monkeypatch.setattr(probe.navigation, "_execute", execute)
    records: list[dict[str, Any]] = []
    with probe.measure(records, instrumented=False):
        assert asyncio.run(probe.navigation._execute("ok", tmp_path)) == b"ok"
    assert len(records) == 1
    assert set(records[0]) == {"instrumented", "host_ns"}
    assert records[0]["instrumented"] is False
    with pytest.raises(ValueError, match="interrupted"):
        with probe.measure(records, instrumented=True):
            asyncio.run(probe.navigation._execute("fail", tmp_path))
    assert probe.navigation._execute is execute
    assert os.stat is original
    assert len(records) == 1


def _local_host(tmp_path, monkeypatch):
    host = SimpleNamespace(_root=None)
    host.bind = lambda root: setattr(host, "_root", root)
    host.close = lambda: setattr(host, "_root", None)
    monkeypatch.setattr(probe.navigation, "Host", lambda: host)
    monkeypatch.setattr(probe, "HASHES", {})
    location = SimpleNamespace(published=True, path=tmp_path / "index.db")
    monkeypatch.setattr(probe, "resolve_index_location", lambda root: location)
    return host


def test_pairs_keep_slow_samples_and_reject_evidence_drift(tmp_path, monkeypatch):
    host = _local_host(tmp_path, monkeypatch)
    answers = ["baseline"] * 5 + ["baseline", "changed"]
    observed: list[bool] = []

    async def sample(root, enabled):
        observed.append(enabled)
        return {"host_ns": len(observed) ** 3}, {"answer_etag": answers.pop(0)}

    monkeypatch.setattr(probe, "_sample", sample)
    rows = asyncio.run(probe.run(tmp_path, 2))
    assert observed == [False, False, True, True, False]
    assert [row["pair"] for row in rows] == [1, 1, 2, 2]
    assert [row["host_ns"] for row in rows] == [8, 27, 64, 125]
    assert host._root is None
    with pytest.raises(ValueError, match="调用证据"):
        asyncio.run(probe.run(tmp_path, 1))
    assert host._root is None


def _serve_answers(monkeypatch, answer):
    async def execute(project: str, request: Path) -> bytes:
        return json.dumps(answer()).encode()

    def cli(root, name, *, cold):
        assert name == "createShard" and cold is False
        reply = asyncio.run(probe.navigation._execute(str(root), root / "request"))
        return 1.0, json.loads(reply)

    monkeypatch.setattr(probe.navigation, "_execute", execute)
    monkeypatch.setattr(probe.bench, "_cli", cli)


@pytest.mark.parametrize(
    "tag, source, message",
    [
        (None, {"freshness": "unknown", "reason": "scoped"}, "answer_etag"),
        (" ", {"freshness": "unknown", "reason": "scoped"}, "answer_etag"),
        ("same", None, "新鲜度"),
        ("same", {"freshness": "unknown"}, "新鲜度"),
        ("same", {"reason": "scoped"}, "新鲜度"),
    ],
)
def test_incomplete_warmup_cannot_validate_a_pair(
    tmp_path, monkeypatch, tag, source, message
):
    host = _local_host(tmp_path, monkeypatch)
    answer = {"callers": [], "source_evidence": source}
    if tag is not None:
        answer["answer_etag"] = tag
    _serve_answers(monkeypatch, lambda: answer)
    with pytest.raises(ValueError, match=message):
        asyncio.run(probe.run(tmp_path, 1))
    assert host._root is None


def test_sample_rejects_only_a_change_of_scope_reason(tmp_path, monkeypatch):
    # 两轮各一次预热和一对查询。仅第二轮的插桩请求失去范围证据。
    host = _local_host(tmp_path, monkeypatch)
    reasons = ["SOURCE_REVALIDATION_SCOPED"] * 5 + ["SOURCE_SCOPE_UNKNOWN"]

    def answer():
        return {
            "answer_etag": "same",
            "callers": [{"name": "unchanged"}],
            "source_evidence": {"freshness": "unknown", "reason": reasons.pop(0)},
        }

    _serve_answers(monkeypatch, answer)
    rows = asyncio.run(probe.run(tmp_path, 1))
    assert [row["instrumented"] for row in rows] == [False, True]
    assert host._root is None
    with pytest.raises(ValueError, match="调用证据"):
        asyncio.run(probe.run(tmp_path, 1))
    assert reasons == []
    assert host._root is None
