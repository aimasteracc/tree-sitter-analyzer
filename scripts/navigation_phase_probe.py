"""在子进程里给一次 TSA 命令行请求分段计时（#2081）。

用法：``python -m scripts.navigation_phase_probe OUT -- <tree_sitter_analyzer 参数>``。
口径见 docs/specs/navigation-latency.md 的“分项口径（#2081）”。

只用标准库。模块的第一条语句记下单调时钟，之后才导入其余模块与被测包。
被测函数在所属模块执行完的那一刻换成计时版本，``from x import y`` 取到的也是
计时版本，导入成本仍留在原来的阶段。标准输出、返回码与 ``SystemExit`` 不变，
计时结果写到 OUT。
"""

from __future__ import annotations

import time

STARTED_NS = time.monotonic_ns()

import contextlib  # noqa: E402
import functools  # noqa: E402
import importlib.abc  # noqa: E402
import json  # noqa: E402
import runpy  # noqa: E402
import sys  # noqa: E402
from collections.abc import Callable, Iterator, Mapping, Sequence  # noqa: E402
from importlib.machinery import ModuleSpec  # noqa: E402
from pathlib import Path  # noqa: E402
from types import ModuleType  # noqa: E402
from typing import Any  # noqa: E402

#: （属性路径，事件名，计时方式）。call 计一次调用，async 计到 await 结束，
#: enter 只计上下文管理器的进入，when_true 只在返回真值时记一次调用。
Target = tuple[str, str, str]

#: 被测模块 → 要计时的函数。认证被排除时 callers 工具不调用
#: certified_index_read，靠 certification_ruled_out 标记与插桩缺失区分（#2180）。
TARGETS: dict[str, tuple[Target, ...]] = {
    "tree_sitter_analyzer.mcp.tools.callers_tool": (
        ("CodeGraphCallersTool.execute", "execute", "async"),
        ("_certification_ruled_out", "certification_ruled_out", "when_true"),
    ),
    "tree_sitter_analyzer.index_snapshot": (
        ("certified_index_read", "index_open", "enter"),
    ),
    "tree_sitter_analyzer.output_manager": (("output_json", "output_json", "call"),),
    "tree_sitter_analyzer.resident.navigation": (("query", "resident_query", "call"),),
}


def read_bytes(path: Path = Path("/proc/self/io")) -> int | None:
    """本进程从存储层实际读入的字节（Linux 的 read_bytes）；读不到时为 None。"""
    try:
        with path.open(encoding="ascii") as stream:
            for line in stream:
                key, _, value = line.partition(":")
                if key == "read_bytes":
                    return int(value)
    except OSError:
        return None
    return None


class Recorder:
    """按完成顺序记下事件。时钟与读盘计数可注入，测试才能钉住确切的值。"""

    def __init__(
        self,
        clock: Callable[[], int] = time.monotonic_ns,
        io: Callable[[], int | None] = read_bytes,
    ) -> None:
        self.clock = clock
        self.io = io
        self.events: list[dict[str, Any]] = []

    def stamp(self) -> tuple[int, int | None]:
        return self.clock(), self.io()

    def record(self, name: str, started: tuple[int, int | None]) -> None:
        ended = self.stamp()
        self.events.append(
            {
                "name": name,
                "start_ns": started[0],
                "end_ns": ended[0],
                "read_bytes_start": started[1],
                "read_bytes_end": ended[1],
            }
        )

    def timed(self, func: Callable[..., Any], name: str, kind: str) -> Any:
        """返回计时版本的 ``func``，参数、返回值与异常都不变。"""
        if kind == "async":

            @functools.wraps(func)
            async def awaited(*args: Any, **kwargs: Any) -> Any:
                started = self.stamp()
                try:
                    return await func(*args, **kwargs)
                finally:
                    self.record(name, started)

            return awaited
        if kind == "enter":

            @functools.wraps(func)
            @contextlib.contextmanager
            def entered(*args: Any, **kwargs: Any) -> Iterator[Any]:
                started = self.stamp()
                with func(*args, **kwargs) as value:
                    self.record(name, started)
                    yield value

            return entered
        if kind == "when_true":

            @functools.wraps(func)
            def flagged(*args: Any, **kwargs: Any) -> Any:
                started = self.stamp()
                result = func(*args, **kwargs)
                if result:
                    self.record(name, started)
                return result

            return flagged

        @functools.wraps(func)
        def called(*args: Any, **kwargs: Any) -> Any:
            started = self.stamp()
            try:
                return func(*args, **kwargs)
            finally:
                self.record(name, started)

        return called

    def patch(self, module: ModuleType, targets: Sequence[Target]) -> None:
        """把 ``module`` 里列出的函数换成计时版本。属性路径可以经过类。"""
        for path, name, kind in targets:
            *owners, attribute = path.split(".")
            owner = functools.reduce(getattr, owners, module)
            setattr(owner, attribute, self.timed(getattr(owner, attribute), name, kind))


class _Loader(importlib.abc.Loader):
    """先执行原加载器，再换上计时版本；其余属性交给原加载器。"""

    def __init__(self, inner: Any, after: Callable[[ModuleType], None]) -> None:
        self._inner = inner
        self._after = after

    def create_module(self, spec: ModuleSpec) -> ModuleType | None:
        created: ModuleType | None = self._inner.create_module(spec)
        return created

    def exec_module(self, module: ModuleType) -> None:
        self._inner.exec_module(module)
        self._after(module)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class Finder(importlib.abc.MetaPathFinder):
    """只处理 ``targets`` 里的模块：由其余查找器找到它，再换上包装的加载器。"""

    def __init__(
        self, recorder: Recorder, targets: Mapping[str, Sequence[Target]]
    ) -> None:
        self._recorder = recorder
        self._targets = targets

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        targets = self._targets.get(fullname)
        if targets is None:
            return None
        for finder in sys.meta_path:
            find = getattr(finder, "find_spec", None)
            if finder is self or find is None:
                continue
            spec: ModuleSpec | None = find(fullname, path, target)
            if spec is None:
                continue
            if spec.loader is not None:
                spec.loader = _Loader(
                    spec.loader, lambda module: self._recorder.patch(module, targets)
                )
            return spec
        return None


def run(
    out: Path,
    args: Sequence[str],
    *,
    module: str = "tree_sitter_analyzer",
    recorder: Recorder | None = None,
    targets: Mapping[str, Sequence[Target]] = TARGETS,
    started_ns: int = STARTED_NS,
) -> None:
    """像 ``python -m module args`` 一样运行，结束时把计时写到 ``out``。

    ``SystemExit`` 与其他异常原样向外传播；结果在 finally 里写出，异常退出也留下记录。
    """
    recorder = recorder or Recorder()
    finder = Finder(recorder, targets)
    sys.meta_path.insert(0, finder)
    sys.argv = [module, *args]
    read_bytes_start = recorder.io()
    try:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    finally:
        # 先刷新标准输出，写出答复的成本留在探针窗口内。
        sys.stdout.flush()
        finished_ns, read_bytes_end = recorder.stamp()
        sys.meta_path.remove(finder)
        record = {
            "started_ns": started_ns,
            "finished_ns": finished_ns,
            "read_bytes_start": read_bytes_start,
            "read_bytes_end": read_bytes_end,
            "events": recorder.events,
        }
        out.write_text(json.dumps(record), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> None:
    """解析 ``OUT -- 参数``，其余交给 :func:`run`。"""
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2 or argv[1] != "--":
        raise SystemExit(
            "用法：python -m scripts.navigation_phase_probe OUT -- <tree_sitter_analyzer 参数>"
        )
    run(Path(argv[0]), argv[2:])


if __name__ == "__main__":
    main()
