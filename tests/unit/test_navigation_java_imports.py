"""Java 一跳导入的读取范围与混合项目的语言边界。"""

from unittest.mock import Mock

from tree_sitter_analyzer import navigation_graph as nav
from tree_sitter_analyzer.ast_cache import ASTCache


def _index(root):
    cache = ASTCache(str(root))
    try:
        cache.index_project(workers=0)
    finally:
        cache.close()


def test_java_one_hop_uses_typed_imports_without_raw_blobs(tmp_path, monkeypatch):
    """直接构造接收者只需要类型证据，不读按文件存储的大块导入文本。"""

    (tmp_path / "Item.java").write_text(
        "package model;\npublic class Item { public void touch() {} }\n"
    )
    (tmp_path / "Use.java").write_text(
        "package app;\nimport model.Item;\nclass Use { void start(){ new Item().touch(); } }\n"
    )
    _index(tmp_path)
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    cache = ASTCache(str(tmp_path))
    queries = []
    try:
        cache.get_conn().set_trace_callback(queries.append)
        graph = nav.relation_graph(str(tmp_path), cache, "touch")
        assert [r["name"] for r in graph.callers_of("touch")] == ["start"]
        assert [q for q in queries if "SELECT imports_json FROM ast_index" in q] == []
    finally:
        cache.close()


def test_one_hop_preserves_python_imports_in_mixed_project(tmp_path, monkeypatch):
    """混合项目仍需加载 Python 的模块别名。"""

    (tmp_path / "lib.py").write_text("def target(): pass\n")
    (tmp_path / "client.py").write_text("from lib import target\ndef run(): target()\n")
    (tmp_path / "Use.java").write_text("class Use { void call(){ target(); } }\n")
    _index(tmp_path)
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    cache = ASTCache(str(tmp_path))

    read_imports = Mock(wraps=cache.get_imports)
    monkeypatch.setattr(cache, "get_imports", read_imports)
    try:
        assert (
            cache.get_conn()
            .execute(
                "SELECT count(*) FROM edges WHERE file_path='Use.java' AND callee_resolved_file='lib.py'"
            )
            .fetchone()[0]
            == 0
        )
        graph = nav.relation_graph(str(tmp_path), cache, "target")
        assert [r["name"] for r in graph.callers_of("target", "lib.py")] == ["run"]
        read_imports.assert_called_once_with()
    finally:
        cache.close()
