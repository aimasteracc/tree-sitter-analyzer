"""本地 Linux 大目录的成员变化通知。每个观察者用一个非阻塞描述符。"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import BinaryIO

from .walk_evidence_store import Evidence

# 只监听目录本身、条目增删、移动、属性变化。源码和规则文件内容仍逐次校验。
_MEMBERSHIP = 0x00000FC4
_ONLYDIR_NOFOLLOW = 0x03000000


def mount_id(root: str) -> bytes | None:
    """限制在已知本地文件系统。嵌套挂载和无法识别的路径始终用逐项校验。"""
    if sys.platform != "linux" or os.path.realpath(root) != root:
        return None
    try:
        table = Path("/proc/self/mountinfo").read_bytes()
        chosen = b""
        longest = 0
        for line in table.splitlines():
            left, right = line.split(b" - ", 1)
            path = os.fsdecode(left.split()[4])
            if "\\" in path or path.startswith(root + "/"):
                return None
            if len(path) > longest and (
                path == root or root.startswith(path.rstrip("/") + "/")
            ):
                chosen = right.split()[0]
                longest = len(path)
        return table if chosen in {b"ext4", b"xfs", b"btrfs"} else None
    except (OSError, ValueError, IndexError):
        return None


class DirectoryWatch:
    """仅在安装完全部观察点且同步复核通过后，才允许复用同一份遍历证据。"""

    def __init__(self, stream: BinaryIO, evidence: Evidence, mount: bytes):
        self.stream = stream
        self.evidence = evidence
        self.mount = mount
        self.pid = os.getpid()
        self.fixed = (evidence[0],) + tuple(
            pair for pair in evidence[1:] if not stat.S_ISDIR(pair[1][0])
        )

    def quiet(self) -> bool:
        # fork 后不能消费父进程的通知。任何事件（包括溢出和观察点失效）均须重查。
        if self.pid != os.getpid():
            return False
        try:
            return self.stream.read(4096) is None
        except OSError:
            return False

    @classmethod
    def install(cls, evidence: Evidence, mount: bytes) -> DirectoryWatch | None:
        try:
            import ctypes

            libc = ctypes.CDLL(None)
            add = libc.inotify_add_watch
            add.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
            fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if fd < 0:
                return None
        except (ImportError, OSError, AttributeError):
            return None
        stream = os.fdopen(fd, "rb", buffering=0)
        root, key = evidence[0]
        mask = _MEMBERSHIP | _ONLYDIR_NOFOLLOW
        for path, entry in evidence:
            if not stat.S_ISDIR(entry[0]):
                continue
            if (
                entry[5] != key[5]
                or not (path == root or path.startswith(root + "/"))
                or add(fd, os.fsencode(path), mask) < 0
            ):
                stream.close()
                return None
        return cls(stream, evidence, mount)
