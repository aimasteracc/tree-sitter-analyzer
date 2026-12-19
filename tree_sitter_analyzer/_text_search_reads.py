"""按单次扫描的读取延迟选择执行线程。文件准入、认证和预算仍由调用方负责。"""

from __future__ import annotations

import os
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from time import perf_counter
from typing import TypeVar

_T = TypeVar("_T")
# 连续三次达到毫秒级，才暂时把读取交回线程池，避免一次调度抖动改变整次扫描。
_SLOW_SECONDS = 0.002
_SLOW_STREAK = 3
_RETRY_AFTER_FILES = 256


class ReadSchedule:
    """首个窗口统一预读。POSIX 随后直接读，Windows 保持并发以隐藏首次打开延迟。"""

    def __init__(self, window: int, *, local: bool = os.name == "posix") -> None:
        self._window = window
        self._local = local
        self._slow = 0

    def submit(
        self, pool: ThreadPoolExecutor, read: Callable[[str], _T], path: str
    ) -> Future[_T]:
        if self._window:
            self._window -= 1
            return pool.submit(read, path)
        if not self._local:
            return pool.submit(read, path)

        # 直接读取也在队列原位置交付异常，保留较早路径的失败优先级和跳过语义。
        future: Future[_T] = Future()
        start = perf_counter()
        try:
            future.set_result(read(path))
        except Exception as exc:
            future.set_exception(exc)
        elapsed = perf_counter() - start
        self._slow = self._slow + 1 if elapsed >= _SLOW_SECONDS else 0
        if self._slow >= _SLOW_STREAK:
            # 短时抖动不应让余下所有本地文件都承担跨线程调度成本。
            self._window = _RETRY_AFTER_FILES
            self._slow = 0
        return future
