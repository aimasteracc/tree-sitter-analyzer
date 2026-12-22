"""持久化目录须保持原始导航答案和定义顺序（#2081）。"""

import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tree_sitter_analyzer import navigation_graph as nav
from tree_sitter_analyzer.ast_cache import ASTCache
from tree_sitter_analyzer.mcp.tools.callees_tool import CodeGraphCalleesTool
from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool
from tree_sitter_analyzer.mcp.tools.incremental_sync_tool import (
    CodeGraphIncrementalSyncTool,
)


@pytest.mark.asyncio
async def test_published_navigation(tmp_path, monkeypatch):
    root = str(tmp_path)
    (tmp_path / "Main.java").write_text(
        "package app; class Base { void target() {} } "
        "class Main extends Base { void start() { target(); } void unrelated() {} }"
    )
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    result = await CodeGraphFullIndexTool(root).execute({"mode": "full"})
    assert result["success"], result
    location = nav.resolve_index_location(root)
    with closing(
        sqlite3.connect(location.path.as_uri() + "?mode=ro", uri=True)
    ) as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='navigation_index'"
        ).fetchone() == (1,)

    async def answers():
        return [
            await tool(root).execute({"function_name": name})
            for tool, name in (
                (CodeGraphCallersTool, "Base.target"),
                (CodeGraphCalleesTool, "Main.start"),
            )
        ]

    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 10**12)
    expected = await answers()
    assert expected[0]["callers"]
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(nav, "_extra_names", lambda *_: pytest.fail("global scan"))
    monkeypatch.setattr(
        nav, "_has_projection", lambda *_: pytest.fail("projection scan")
    )
    cache = ASTCache(root)
    try:
        graph = nav.relation_graph(root, cache, "Base.target")
        assert cache.get_conn().execute("PRAGMA cache_size").fetchone()[0] == -8192
        mapped = cache.get_conn().execute("PRAGMA mmap_size").fetchone()
        if mapped is not None:
            assert mapped[0] == 0
        assert [(f.name, f.receiver) for f in graph._functions] == [
            ("target", "Base"),
            ("start", "Main"),
        ]
        assert await answers() == expected
    finally:
        cache.close()


def test_invalid_directory_is_ignored(tmp_path, monkeypatch):
    from tree_sitter_analyzer import navigation_index as directory

    root = str(tmp_path)
    db = tmp_path / "candidate.db"
    location = nav.resolve_index_location(root)
    with closing(sqlite3.connect(db)) as conn:
        assert directory.read(root, conn) is None
        directory.prepare_private(root, conn)
        monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 0)
        directory.prepare(conn, "one")
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == []
        selected = replace(
            location, published=True, selector=SimpleNamespace(generation_id="one")
        )
        monkeypatch.setattr(directory, "resolve_index_location", lambda _: selected)
        assert directory.read(root, conn) is None
        selected = replace(location, verify=lambda: None)
        directory.prepare_private(root, conn)
        selected = replace(
            selected,
            path=db,
            published=True,
            selector=SimpleNamespace(generation_id="one"),
        )
        assert directory.read(root, conn) is None
        monkeypatch.setattr(nav, "_has_projection", lambda _: True)
        monkeypatch.setattr(
            directory, "_blocks", lambda _: [("files", []), ("types", {})]
        )
        conn.execute(
            "CREATE TABLE ast_imports(is_star, alias_of, local_name, language, file_path)"
        )
        conn.execute(
            "CREATE TABLE ast_index(file_path, mtime_ns, file_size, content_hash)"
        )
        directory.prepare(conn, "other")
        assert directory.read(root, conn) is None
        directory.prepare(conn, "one")
        conn.execute("DELETE FROM navigation_index WHERE id=1")
        assert directory.read(root, conn) is None
        conn.rollback()
        conn.execute("UPDATE navigation_index SET data='not JSON' WHERE id=0")
        assert directory.read(root, conn) is None
        conn.rollback()

        def fail(_):
            yield "files", []
            raise sqlite3.OperationalError("write failed")

        monkeypatch.setattr(directory, "_blocks", fail)
        directory.prepare(conn, "two")
        assert conn.execute(
            "SELECT label FROM navigation_index ORDER BY id"
        ).fetchall() == [("one",), ("files",), ("types",)]


@pytest.mark.asyncio
async def test_anonymous_and_mixed_views(tmp_path, monkeypatch):
    root = str(tmp_path)
    (tmp_path / "Marker.java").write_text("interface Marker {}")
    (tmp_path / "Job.java").write_text(
        "class Job { void entry() { Runnable r = new Runnable() { public void run() { work(); } }; } void work() {} }"
    )
    (tmp_path / "lib.py").write_text(
        "class Parent:\n    def base(self): pass\n"
        "class Child(Parent, Exception): pass\n"
        "def target(): pass\ndef start(): target()\n"
    )
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    result = await CodeGraphFullIndexTool(root).execute({"mode": "full"})
    assert result["success"], result
    cache = ASTCache(root)
    try:
        index = nav._Index(root, cache)
        from tree_sitter_analyzer.class_mro import load_hierarchy

        expected = load_hierarchy(cache.get_conn())
        assert sorted(k.name for k in expected.parents) == ["Child", "Parent"]
        assert index.directory.hierarchy == expected
        assert list(index.java.anonymous) == ["Runnable"]
        assert "Marker.java" in index.java.index.classes
        assert "Marker.java" not in index.files
        assert [f.name for f in index.view(root, cache, "work")._functions] == [
            "run",
            "work",
        ]
        assert not index.full
        index.view(root, cache, "target")
        assert index.full
        assert index.directory is None
        assert (
            index.view(root, cache, "entry")._functions is index.definitions._functions
        )
    finally:
        cache.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", ["incremental", "sync"])
async def test_directory_is_covered_by_manifest_after_refresh(
    tmp_path, monkeypatch, refresh
):
    import time

    from tree_sitter_analyzer.index_certification_tree import certification_root

    root = str(tmp_path.resolve())
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    monkeypatch.setattr(nav.navigation_index, "_CHUNK_BYTES", 16)

    for mode in ("full", refresh):
        (tmp_path / "X.java").write_text("class X { void method_" + mode + "() {} }")
        tool = (
            CodeGraphIncrementalSyncTool if mode == "sync" else CodeGraphFullIndexTool
        )
        result = await tool(root).execute({"mode": mode})
        if mode == "sync":
            assert result["published"] is True, result
            assert result["completeness"] == "complete"
        else:
            assert result["scope_complete"], result
        location = nav.resolve_index_location(root)
        with closing(
            sqlite3.connect(location.path.as_uri() + "?mode=ro", uri=True)
        ) as conn:
            expected = conn.execute(
                "SELECT index_fingerprint FROM ast_index_snapshot_manifest"
            ).fetchone()[0]
            assert (
                certification_root(conn, root, deadline=time.monotonic() + 20)
                == expected
            )
            assert conn.execute(
                "SELECT max(length(data)) FROM navigation_index WHERE id>0"
            ).fetchone() == (16,)
            index = nav.navigation_index.read(root, conn)
            assert index is not None
            assert [
                ref.name
                for ref in index.definitions(
                    {"method_full", "method_incremental", "method_sync"}
                )
            ] == ["method_" + mode]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_sync_directory_unchanged_or_rolled_back(tmp_path, monkeypatch, fail):
    """独立同步换代时旧表不能冒充新目录，保存点回滚后照常使用主库。"""
    root = str(tmp_path.resolve())
    path = tmp_path / "X.java"
    path.write_text("class X { void oldName() {} }")
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    assert (await CodeGraphFullIndexTool(root).execute({"mode": "full"}))["success"]
    parent = nav.resolve_index_location(root).selector.generation_id
    if fail:
        path.write_text("class X { void newName() {} }")

        def interrupted(_):
            yield "files", []
            raise sqlite3.OperationalError("interrupted")

        monkeypatch.setattr(nav.navigation_index, "_blocks", interrupted)
    result = await CodeGraphIncrementalSyncTool(root).execute({"mode": "sync"})
    assert result["published"] is True, result
    assert result["updated_files"] == int(fail)
    current = nav.resolve_index_location(root)
    assert current.selector.generation_id != parent
    with closing(sqlite3.connect(current.path.as_uri() + "?mode=ro", uri=True)) as conn:
        header = conn.execute(
            "SELECT label FROM navigation_index WHERE id=0"
        ).fetchone()
        directory = nav.navigation_index.read(root, conn)
        if fail:
            assert header == (parent,)
            assert directory is None
            assert conn.execute(
                "SELECT name FROM ast_symbol_rows WHERE name IN ('oldName', 'newName')"
            ).fetchall() == [("newName",)]
        else:
            assert header == (current.selector.generation_id,)
            assert [ref.name for ref in directory.definitions({"oldName"})] == [
                "oldName"
            ]


@pytest.mark.asyncio
async def test_sparse_alias_indexes_preserve_real_aliases(tmp_path, monkeypatch):
    from tree_sitter_analyzer.graph import alias_edges

    root = str(tmp_path)
    (tmp_path / "a.py").write_text("def target(): pass\n")
    (tmp_path / "b.py").write_text("from a import target as run\ndef start(): run()\n")
    (tmp_path / "Main.java").write_text("import java.util.List; class Main {}")
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    result = await CodeGraphFullIndexTool(root).execute({"mode": "full"})
    assert result["scope_complete"], result
    location = nav.resolve_index_location(root)
    with closing(
        sqlite3.connect(location.path.as_uri() + "?mode=ro", uri=True)
    ) as conn:
        assert alias_edges._alias_local_names(conn, "target") == ["run"]
        assert alias_edges._compute_alias_import_buckets(conn) == {"target": ["run"]}
        for sql, index in [
            (alias_edges._ALIAS_IMPORTS_ALL_SQL, "tsa_nav_alias"),
            (alias_edges._ES_FANOUT_SQL, "tsa_nav_es"),
            (
                "SELECT file_path, mtime_ns, file_size, content_hash FROM ast_index",
                "tsa_nav_stamps",
            ),
        ]:
            plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
            assert any(index in step for step in plan), plan


def test_directory_writes_in_ordered_bounded_batches(tmp_path, monkeypatch):
    """有变更跟踪触发器时，逐行执行 SQL 会重复开启语句事务。"""
    import json

    monkeypatch.setattr(nav, "_has_projection", lambda _: True)
    blocks = [(f"f:{i}", [i]) for i in range(257)]
    monkeypatch.setattr(nav.navigation_index, "_blocks", lambda _: iter(blocks))
    with closing(sqlite3.connect(tmp_path / "directory.db")) as conn:
        conn.execute(
            "CREATE TABLE ast_imports(is_star,alias_of,local_name,language,file_path)"
        )
        conn.execute(
            "CREATE TABLE ast_index(file_path,mtime_ns,file_size,content_hash)"
        )
        statements = []
        conn.set_trace_callback(statements.append)
        nav.navigation_index.prepare(conn, "parent")
        conn.set_trace_callback(None)
        inserts = [
            s
            for s in statements
            if s.startswith("INSERT INTO navigation_index(id,label,data)")
        ]
        # 最后一条写入文本表头，不含二进制数据片。
        assert [sql.lower().count("x'") for sql in inserts] == [128, 128, 1, 0]

        def contents():
            return [
                (name, json.loads(data))
                for name, data in conn.execute(
                    "SELECT label,data FROM navigation_index WHERE id>0 ORDER BY id"
                )
            ]

        assert contents() == blocks
        conn.execute(
            "CREATE TRIGGER interrupted BEFORE INSERT ON navigation_index "
            "WHEN NEW.label='f:129' BEGIN SELECT RAISE(ABORT, 'stop'); END"
        )
        original = blocks.copy()
        blocks.clear()
        nav.navigation_index.prepare(conn, "empty")
        assert contents() == original
        blocks.extend(original)
        blocks[0] = ("new", [99])
        blocks[129] = ("f:129", [999])
        nav.navigation_index.prepare(conn, "candidate")
        assert contents() == original
        assert conn.execute(
            "SELECT label FROM navigation_index WHERE id=0"
        ).fetchone() == ("parent",)


def _directory_db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE ast_imports(is_star,alias_of,local_name,language,file_path);
        CREATE TABLE ast_index(file_path,mtime_ns,file_size,content_hash);
    """
    )
    return conn


def _directory_rows(conn):
    return conn.execute(
        "SELECT id,label,data FROM navigation_index ORDER BY id"
    ).fetchall()


def test_directory_propagates_only_changed_chunks(monkeypatch):
    """#2081：相同内容换代只写表头，跨批的变动按行传播。"""
    directory = nav.navigation_index
    monkeypatch.setattr(nav, "_has_projection", lambda _: True)
    blocks = [(f"f:{i}", [i]) for i in range(260)]
    monkeypatch.setattr(directory, "_blocks", lambda _: iter(blocks))
    with closing(_directory_db()) as conn:
        directory.prepare(conn, "parent")
        parent = _directory_rows(conn)
        assert len(parent) == 261
        before = conn.total_changes
        directory.prepare(conn, "next")
        assert _directory_rows(conn) == [(0, "next", parent[0][2]), *parent[1:]]
        assert conn.total_changes - before == 1
        blocks[127] = ("f:renamed", [127])
        blocks[128] = ("f:128", [999])
        before = conn.total_changes
        directory.prepare(conn, "edited")
        with closing(_directory_db()) as clean:
            directory.prepare(clean, "edited")
            assert _directory_rows(conn) == _directory_rows(clean)
        assert conn.total_changes - before == 3


def test_directory_repairs_inherited_gaps_and_resized_chunks(monkeypatch):
    """#2081：缺片、越界行和损坏的父代数据都不能沿用，即使表头摘要没变。"""
    directory = nav.navigation_index
    monkeypatch.setattr(nav, "_has_projection", lambda _: True)
    monkeypatch.setattr(directory, "_CHUNK_BYTES", 4)
    blocks = [("files", ["abcdefghijk"]), ("f:last", [7])]
    monkeypatch.setattr(directory, "_blocks", lambda _: iter(blocks))
    with closing(_directory_db()) as conn:
        directory.prepare(conn, "base")
        conn.executescript(
            """
            DELETE FROM navigation_index WHERE id=2;
            INSERT INTO navigation_index VALUES(-1, 'bad', X'11');
            UPDATE navigation_index SET data=NULL WHERE id=1;
            UPDATE navigation_index SET label=NULL WHERE id=4;
        """
        )
        for generation, value in (
            ("repair", "abcdefghijk"),
            ("short", "a"),
            ("long", "x" * 35),
        ):
            blocks[0] = ("files", [value])
            directory.prepare(conn, generation)
            with closing(_directory_db()) as clean:
                directory.prepare(clean, generation)
                expected = _directory_rows(clean)
                assert expected[0][1] == generation
                assert expected[-1][1:] == ("f:last", b"[7]")
                assert _directory_rows(conn) == expected


def test_failed_header_restores_replaced_and_trimmed_chunks(monkeypatch):
    """#2081：表头写入失败时，本轮覆盖与截尾都必须回滚。"""
    directory = nav.navigation_index
    monkeypatch.setattr(nav, "_has_projection", lambda _: True)
    blocks = [("files", ["a"]), ("f:old", [1])]
    monkeypatch.setattr(directory, "_blocks", lambda _: iter(blocks))
    with closing(_directory_db()) as conn:
        directory.prepare(conn, "parent")
        expected = _directory_rows(conn)
        assert [row[1] for row in expected] == ["parent", "files", "f:old"]
        conn.execute(
            "CREATE TRIGGER reject_header BEFORE INSERT ON navigation_index "
            "WHEN NEW.id=0 BEGIN SELECT RAISE(ABORT,'stop'); END"
        )
        blocks[:] = [("files", ["b"])]
        directory.prepare(conn, "failed")
        assert _directory_rows(conn) == expected


@pytest.mark.asyncio
async def test_java_file_slices_are_lazy_and_verified(tmp_path, monkeypatch):
    """应仅读命中路径。损坏的投影不能让父类方法消失。"""
    monkeypatch.setattr(nav, "MIN_INDEX_BYTES", 1)
    for name, source in {
        "Main": "class Main extends Base { void run(){ target(); } }",
        "Base": "class Base { void target(){} }",
        "Unused": "class Unused { void unrelated(){} }",
    }.items():
        (tmp_path / f"{name}.java").write_text("package app; " + source)
    root = str(tmp_path)
    result = await CodeGraphFullIndexTool(root).execute({"mode": "full"})
    assert result["success"], result
    db = nav.resolve_index_location(root).path
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        statements = []
        conn.set_trace_callback(statements.append)
        directory = nav.navigation_index.read(root, conn)
        assert directory is not None
        assert not any("FROM navigation_java_inputs" in q for q in statements)
        index, ctx = directory.java.bind(conn, None)
        from tree_sitter_analyzer.synapse_resolver import _java_typed

        def lookup(index, ctx):
            return _java_typed.java_inherited_method(
                index, ctx, "Main.java", "Main", "target"
            )

        assert lookup(index, ctx) == ("Base.java", "Base", 1)
        assert sum("FROM navigation_java_inputs" in q for q in statements) == 2
        assert not any("SELECT symbols_json FROM ast_index" in q for q in statements)
        assert not any("FROM ast_symbol_rows" in q for q in statements)
        assert "Main" in directory.children["Base"]
        assert any(key.startswith("g:") for key in directory.postings)
        assert "Unused.java" not in directory.java.loaded
        conn.execute(
            "CREATE TEMP TABLE navigation_java_inputs(id INTEGER PRIMARY KEY, data BLOB)"
        )
        conn.execute(
            "INSERT INTO temp.navigation_java_inputs SELECT id, x'00' FROM main.navigation_java_inputs"
        )
        again = nav.navigation_index.read(root, conn)
        statements.clear()
        assert lookup(*again.java.bind(conn, None)) == ("Base.java", "Base", 1)
        assert sum("SELECT symbols_json FROM ast_index" in q for q in statements) == 2


def test_java_projection_limits_and_unavailable_storage(monkeypatch):
    import hashlib

    from tree_sitter_analyzer import navigation_java_inputs as inputs

    monkeypatch.setattr(inputs, "_BATCH", 1)
    with closing(sqlite3.connect(":memory:")) as conn:
        assert inputs.read_file(conn, (1, "missing")) is None
        conn.execute(
            "CREATE TABLE ast_imports(id, file_path, module_path, local_name, "
            "is_star, line, language)"
        )
        conn.execute("CREATE TABLE ast_symbol_rows(id, file_path, name, line, kind)")
        writer = inputs.JavaInputs(conn)
        writer.add("A.java", [{"kind": "class", "name": "A"}])
        stored = writer.finish()
        entry = stored["A.java"]
        assert inputs.read_file(conn, entry) == (
            [{"kind": "class", "name": "A"}],
            [],
            [],
        )
        monkeypatch.setattr(inputs, "_MAX_BYTES", 8)
        assert inputs.read_file(conn, entry) is None
        conn.execute("UPDATE navigation_java_inputs SET data=?", (b"bad",))
        assert inputs.read_file(conn, (1, hashlib.sha256(b"bad").hexdigest())) is None
        replacement = inputs.JavaInputs(conn)
        replacement.add("Large.java", [{"kind": "class", "name": "Large"}])
        assert replacement.finish() == {}
        assert (
            conn.execute("SELECT COUNT(*) FROM navigation_java_inputs").fetchone()[0]
            == 0
        )


def test_version_three_directory_still_accepts_raw_inputs():
    blocks = dict.fromkeys(
        "files extras relations exports classes bases parents methods".split(), b"[]"
    )
    blocks.update(dict.fromkeys("modules packages types anonymous".split(), b"{}"))
    blocks.update({"files": b'[["A.java","java"]]', "f:legacy": b"[[0,0,10,11,null]]"})
    directory = nav.navigation_index.Directory(blocks)
    assert [ref.name for ref in directory.definitions({"legacy"})] == ["legacy"]
    assert directory.java.inputs == {}
    assert list(directory.definitions({"missing"})) == []


def test_subclass_query_fallback_cannot_publish_an_empty_projection():
    from tree_sitter_analyzer.call_graph_self_dispatch import SubclassIndex

    with closing(sqlite3.connect(":memory:")) as conn:
        subclasses = SubclassIndex(SimpleNamespace(get_conn=lambda: conn))
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            subclasses.build_children()
        assert subclasses.evidence() == {}
