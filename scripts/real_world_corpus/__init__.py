"""发布前真实仓库回归门禁。"""

from __future__ import annotations

from scripts.real_world_corpus.evaluate import CommandResult, evaluate, parse_payload
from scripts.real_world_corpus.fetch import ensure_checkout, fetch_argv
from scripts.real_world_corpus.manifest import load_manifest

__all__ = [
    "CommandResult",
    "ensure_checkout",
    "evaluate",
    "fetch_argv",
    "load_manifest",
    "parse_payload",
]
