"""已知答案语料的共享夹具。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tests.known_answer._cases import Case
from tests.known_answer._runner import Observation, observe


@pytest.fixture(scope="session")
def observed(tmp_path_factory: pytest.TempPathFactory) -> Callable[[Case], Observation]:
    """按用例缓存的观测（约 0.3-1.4 s / 用例）。

    会话级：同一 xdist worker 内，本目录各测试模块（已知答案断言、RFC-0047 记分板）
    共用一次索引，记分板不另建索引。观测是不可变数据，跨模块共享安全。
    """
    cache: dict[str, Observation] = {}

    def get(case: Case) -> Observation:
        if case.case_id not in cache:
            root = Path(tmp_path_factory.mktemp(case.case_id.replace("-", "_")[:40]))
            cache[case.case_id] = observe(case, root)
        return cache[case.case_id]

    return get
