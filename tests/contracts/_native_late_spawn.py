"""通过单行 PID 通知父进程，验证清理宽限期内启动的独立孙进程。"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

from _test_native_qualification_helpers import pid_is_live


def assert_late_spawn_cleanup(tmp_path: Path, iterations: int) -> None:
    from native_qualification_lib import run

    observed: list[tuple[int, bool, bool]] = []
    for iteration in range(iterations):
        grandchild_pid_path = tmp_path / f"late-grandchild-{iteration}.pid"
        # 孙进程可能在写入中途被清理，仍用原子替换避免读到半个 PID。
        grandchild = (
            "import os,pathlib,time;"
            f"t=pathlib.Path({str(grandchild_pid_path)!r}+'.tmp');"
            "t.write_text(str(os.getpid()));"
            f"os.replace(t,{str(grandchild_pid_path)!r});"
            "time.sleep(60)"
        )
        # 安装信号处理后立即通知。父进程读到一行即可退出，不等子进程结束。
        child = (
            "import os,signal,subprocess,sys,time;"
            "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
            "print(os.getpid(),flush=True);time.sleep(0.25);"
            f"subprocess.Popen([sys.executable,'-c',{grandchild!r}],"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
            "start_new_session=True);"
            "time.sleep(60)"
        )
        parent = (
            "import subprocess,sys;"
            f"child=subprocess.Popen([sys.executable,'-c',{child!r}],"
            "stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True);"
            "sys.stdout.buffer.write(child.stdout.readline())"
        )
        # 就绪等待沿用运行器的总超时；提前退出、超时和清理失败都必须判失败。
        rc, out, _, _ = run(
            [sys.executable, "-c", parent],
            cwd=tmp_path,
            env=dict(os.environ),
            timeout=5,
        )
        # 只接受一条完整的正整数通知，避免把中途截断的输出当作另一个进程。
        if rc != 0 or not re.fullmatch(rb"[1-9][0-9]*\n", out):
            raise AssertionError(f"子进程就绪或清理失败，rc={rc}")
        child_pid = int(out)
        # 等待晚启动的孙进程发布 PID，避免把尚未写入误判为已清理。
        appear_by = time.monotonic() + 1
        while not grandchild_pid_path.exists() and time.monotonic() < appear_by:
            time.sleep(0.01)
        grandchild_pid = (
            int(grandchild_pid_path.read_text())
            if grandchild_pid_path.exists()
            else None
        )

        def _live(pid: int | None) -> bool:
            return pid is not None and pid_is_live(pid)

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and (
            _live(child_pid) or _live(grandchild_pid)
        ):
            time.sleep(0.01)
        observed.append((rc, _live(child_pid), _live(grandchild_pid)))
    assert observed == [(0, False, False)] * iterations
