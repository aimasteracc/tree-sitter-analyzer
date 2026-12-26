"""供 Nanolize 固定输入，比较三种入口与两次启动返回的源码证据。"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import tree_sitter_analyzer
from tree_sitter_analyzer.knowledge_graph.server import (
    KnowledgeGraphService,
    ensure_knowledge_graph_ready,
)


def main() -> None:
    if not __debug__:
        raise RuntimeError("不能关闭断言")
    if not Path(tree_sitter_analyzer.__file__).resolve().is_relative_to(Path.cwd()):
        raise RuntimeError("载入的 TSA 不在当前归档中")
    with tempfile.TemporaryDirectory() as root:
        Path(root, "example.py").write_text(
            "def target():\n    return 1\n\ndef middle():\n    return target()\n\n"
            "def entry():\n    return middle()\n",
            encoding="utf-8",
        )

        def cli(*args: str) -> dict:
            cmd = [
                sys.executable,
                "-B",
                "-m",
                "tree_sitter_analyzer",
                "--project-root",
                root,
                *args,
                "--format",
                "json",
            ]
            reply = json.loads(subprocess.check_output(cmd, text=True))
            assert isinstance(reply, dict), reply
            assert reply["success"] is True, reply
            return reply

        cli("--knowledge-graph-index", "--knowledge-graph-backend", "sqlite")
        graphs = [
            cli("--knowledge-graph-export", "--knowledge-graph-lod", "symbol")["graph"]
        ]
        for _ in range(2):
            prepared = ensure_knowledge_graph_ready(root)
            assert prepared["success"] is True, prepared
            graphs.append(KnowledgeGraphService(root).graph(lod="symbol"))

        for graph in graphs:
            assert graph["attributes"]["truncated"] is False
            labels = {n["key"]: n["attributes"]["label"] for n in graph["nodes"]}
            rows = sorted(
                (
                    labels[e["source"]],
                    e["attributes"]["callee_name"],
                    e["attributes"]["line"],
                )
                for e in graph["edges"]
                if e["attributes"]["kind"] == "calls"
            )
            assert rows == [("entry", "middle", 8), ("middle", "target", 5)], rows
            print(json.dumps(rows))

        result = cli("--callers", "target")
        assert result["completeness"] == "complete"
        direct = [
            (c["name"], c["file"], c["call_site_line"], c["confidence_tier"])
            for c in result["callers"]
        ]
        assert direct == [("middle", "example.py", 5, "proven")], direct
        print(json.dumps(direct))


if __name__ == "__main__":
    main()
