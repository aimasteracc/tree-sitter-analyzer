"""用临时 Java 项目分开测量空库全建与源码不变的增量同步。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path

from tree_sitter_analyzer.cache.generation_routing import resolve_index_location


def _file(i: int) -> str:
    return f"g{i // 100}/C{i}.java"


def _generate(root: Path, count: int, calls: int) -> None:
    for i in range(count):
        path = root / _file(i)
        path.parent.mkdir(exist_ok=True)
        targets = ((i - j - 1) % count for j in range(calls))
        body = " + ".join(f"g{v // 100}.C{v}.step{v}(x)" for v in targets)
        path.write_text(
            f"package g{i // 100};\npublic class C{i} {{\n"
            f"  public static int step{i}(int x) {{ return {body}; }}\n}}\n",
            encoding="utf-8",
        )


def _expected(count: int, calls: int) -> Iterable[tuple[str, ...]]:
    """每个方法调用环上前面的若干个方法，按数据库文本列的顺序枚举。"""
    for i in sorted(range(count), key=_file):
        targets = (v % count for v in range(i - calls, i))
        for v in sorted(targets, key=str):
            yield _file(i), f"step{i}", f"step{v}", "project", _file(v)


def _digest(rows: Iterable[tuple[str, ...]]) -> str:
    digest = hashlib.sha256()
    for row in rows:
        digest.update((json.dumps(row) + "\n").encode())
    return digest.hexdigest()


def _measure(root: Path, mode: str, count: int, expected: str) -> None:
    command = [
        sys.executable,
        "-m",
        "tree_sitter_analyzer",
        "--project-root",
        str(root),
        "--full-index",
        "--full-index-mode",
        mode,
        "--full-index-max-files",
        str(count + 10),
        "--format",
        "json",
    ]
    print(json.dumps({"started": mode}), flush=True)
    start = time.perf_counter()
    process = subprocess.run(
        command,
        env=dict(os.environ, TSA_RESIDENT="off"),
        capture_output=True,
        timeout=1800,
    )
    elapsed = time.perf_counter() - start
    if process.returncode:
        sys.stderr.buffer.write(process.stderr)
        process.check_returncode()
    result = json.loads(process.stdout)
    location = resolve_index_location(str(root))
    if not (
        result["success"]
        and result["published"]
        and result["scope_complete"]
        and result["certification_errors"] == 0
        and result["total_files"] == count
        and location.published
        and location.selector
        and result["generation_id"] == location.selector.generation_id
    ):
        raise RuntimeError(f"{mode} 的文件范围、发布版本或认证异常")
    with closing(sqlite3.connect(location.path.as_uri() + "?mode=ro", uri=True)) as db:
        observed = _digest(
            db.execute(
                "SELECT file_path,caller_name,callee_name,callee_resolution,"
                "callee_resolved_file FROM edges WHERE kind='calls' ORDER BY 1,2,3,4,5"
            )
        )
    if observed != expected:
        raise RuntimeError(f"{mode} 的调用关系不符合独立预期")
    print(
        json.dumps(
            {
                "mode": mode,
                "seconds": elapsed,
                "files_per_second": count / elapsed,
                "index_bytes": location.path.stat().st_size,
                "symbols": result["total_symbols"],
                "calls_digest": observed,
            }
        ),
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, required=True)
    parser.add_argument("--calls", type=int, default=3)
    args = parser.parse_args()
    if not 0 < args.calls < args.files:
        parser.error("每个文件的调用数必须为正数且小于文件数")
    print(
        json.dumps(
            {
                "corpus": "synthetic-java-ring",
                "platform": platform.platform(),
                "python": platform.python_version(),
                "cpus": os.cpu_count(),
                "files": args.files,
                "calls_per_file": args.calls,
            }
        ),
        flush=True,
    )
    with tempfile.TemporaryDirectory(prefix="tsa-cold-") as folder:
        root = Path(folder).resolve()
        _generate(root, args.files, args.calls)
        expected = _digest(_expected(args.files, args.calls))
        for mode in ("full", "incremental"):
            _measure(root, mode, args.files, expected)


if __name__ == "__main__":
    main()
