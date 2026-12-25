"""对已建库的 Elasticsearch 运行固定源码真值检查，详见 docs/specs/java-dispatch-evidence.md。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool

REVISION = "12601b3ce75eb0533b61f739c003a8cbd6ac2991"
BASE = "server/src/main/java/org/elasticsearch/"
SERVICE = BASE + "indices/IndicesService.java"
CLUSTER = BASE + "indices/cluster/IndicesClusterStateService.java"
ALIASES = BASE + "cluster/metadata/MetadataIndexAliasesService.java"
HASHES = {
    SERVICE: "88360b64a03d1b5497d8bf104d94bc5972242d870b2dffba878c0c271c8f9e50",
    CLUSTER: "a6a721b524d5171ded8e813e3f18b41097fb5c8a957358f836e08562cb45c992",
    ALIASES: "e420ba38c87ff2bec108baa7cccec19303a5413931380762000aba037086364e",
}
# 人工标注：字段静态类型见 136 行，构造器传入实现见 166、182、223 行。
# 正例只表示经接口可能分派。两个直接调用按所在函数核对，不把它们计入候选。
EXPECTED = {
    "createShard": (1475, {900: "createShardWhenLockAvailable"}),
    "createIndex": (1411, {717: "createIndicesAndUpdateShards"}),
    "removeIndex": (
        1445,
        {
            353: "doApplyClusterState",
            454: "deleteIndices",
            558: "removeIndicesAndShards",
            725: "createIndicesAndUpdateShards",
            780: "updateIndices",
        },
    ),
}
DIRECT = {"createIndex": "validateFilter", "removeIndex": "applyAliasActions"}


def verify(method: str, answer: dict[str, Any]) -> None:
    declaration, calls = EXPECTED[method]
    candidates = answer.get("java_dispatch_sites", [])
    observed = {
        (s["line"], s["caller"], s["static_target"], s["declaration_line"])
        for s in candidates
        if s["file"] == CLUSTER and s["declaration_file"] == CLUSTER
    }
    expected = {
        (
            line,
            f"IndicesClusterStateService.{caller}",
            f"AllocatedIndices.{method}",
            declaration,
        )
        for line, caller in calls.items()
    }
    if observed != expected or answer.get("java_dispatch_sites_truncated") is not False:
        raise ValueError(f"{method}: expected {expected}, observed {observed}")
    direct = {(c["file"], c["name"]) for c in answer["callers"]}
    if method in DIRECT and (ALIASES, DIRECT[method]) not in direct:
        raise ValueError(f"{method}: missing direct caller")
    if any((CLUSTER, caller) in direct for caller in calls.values()):
        raise ValueError(f"{method}: possible dispatch promoted to direct")
    # 991 行的 indexService 为 IndexService，与 IndicesService 不同。
    if method == "createShard" and (
        any(s["file"] == SERVICE and s["line"] == 991 for s in candidates)
        or (SERVICE, "createShard") in direct
    ):
        raise ValueError("unrelated receiver at IndicesService.java:991")
    if answer["completeness"] == "complete" or answer.get("stale"):
        raise ValueError(f"{method}: invalid evidence state")


async def run(root: Path) -> None:
    for path, digest in HASHES.items():
        if hashlib.sha256((root / path).read_bytes()).hexdigest() != digest:
            raise ValueError(f"Expected Elasticsearch {REVISION} LF source for {path}")
    tool = CodeGraphCallersTool(str(root))
    for method in EXPECTED:
        result = await tool.execute(
            {"function_name": f"IndicesService.{method}", "output_format": "json"}
        )
        verify(method, result)
        print(
            json.dumps(
                {
                    "method": method,
                    "verified_dispatch": len(EXPECTED[method][1]),
                    "resolved": result["caller_count"],
                    "completeness": result["completeness"],
                }
            )
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    asyncio.run(run(parser.parse_args().root.resolve()))
