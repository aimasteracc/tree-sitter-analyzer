"""命令行入口：``python -m scripts.real_world_corpus``。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from scripts.real_world_corpus.manifest import (
    DEFAULT_CACHE,
    DEFAULT_MANIFEST,
    REPO_ROOT,
)
from scripts.real_world_corpus.suite import run_suite


def main(argv: list[str] | None = None) -> int:
    """跑清单里的检查，失败时返回 1。"""
    parser = argparse.ArgumentParser(description="Real-world corpus regression gate")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--cache", type=Path, default=None)
    parser.add_argument(
        "--report",
        type=Path,
        default=REPO_ROOT / "real-world-corpus-results.json",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        help="Check id or project id. Repeatable. Indexes for selected projects still run.",
    )
    args = parser.parse_args(argv)
    cache = args.cache
    if cache is None:
        override = os.environ.get("TSA_CORPUS_CACHE")
        cache = Path(override) if override else DEFAULT_CACHE
    return run_suite(
        args.manifest,
        cache,
        args.report,
        only=list(args.only),
        python=sys.executable,
    )


if __name__ == "__main__":
    sys.exit(main())
