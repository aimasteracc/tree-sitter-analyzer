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


def test_pairs_keep_slow_samples_and_reject_evidence_drift(tmp_path, monkeypatch):
    host = SimpleNamespace(_root=None)
    host.bind = lambda root: setattr(host, "_root", root)
    host.close = lambda: setattr(host, "_root", None)
    monkeypatch.setattr(probe.navigation, "Host", lambda: host)
    monkeypatch.setattr(probe, "HASHES", {})
    location = SimpleNamespace(published=True, path=tmp_path / "index.db")
    monkeypatch.setattr(probe, "resolve_index_location", lambda root: location)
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
