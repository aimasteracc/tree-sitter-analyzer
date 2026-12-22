"""Kotlin 调用者的形参和单分支类型证据。"""

from pathlib import Path

import pytest

from tree_sitter_analyzer.mcp.tools.callers_tool import CodeGraphCallersTool
from tree_sitter_analyzer.mcp.tools.full_index_tool import CodeGraphFullIndexTool

_TARGET = """package p
interface Marker {
    fun other()
}
class A : Marker {
    override fun other() {}
    fun emit(n: Int, flag: Boolean = false) {}
}
class B {
    fun emit(n: Int) {}
}
class C {
    fun emit(n: Int) {}
}
"""
_CALLS = """package p
fun send(o: Any) {
    when (o) {
        is A -> o.emit(1, flag = true)
        is B -> o.emit(2)
    }
}
fun typed(x: A) {
    x.emit(1)
}
fun uncertain(x: Any) {
    when (x) {
        !is A -> x.emit(1)
        is A, is B -> x.emit(1)
    }
}
fun hidden(x: A) {
    run { x -> x.emit(1) }
}
fun local(x: A) {
    val x = other()
    x.emit(1)
}
fun <A> generic(x: A) {
    x.emit(1)
}
"""


async def _index(root: Path, mode: str = "full") -> None:
    indexed = await CodeGraphFullIndexTool(str(root)).execute(
        {"mode": mode, "max_files": 20}
    )
    assert indexed["published"] is True, indexed


async def _answer(root: Path, name: str) -> dict:
    return await CodeGraphCallersTool(str(root)).execute(
        {"function_name": name, "include_bodies": False}
    )


@pytest.mark.asyncio
async def test_only_proven_receivers(tmp_path: Path) -> None:
    (tmp_path / "Types.kt").write_text(_TARGET)
    (tmp_path / "Calls.kt").write_text(_CALLS)
    await _index(tmp_path)
    a = await _answer(tmp_path, "A.emit")
    b = await _answer(tmp_path, "B.emit")
    c = await _answer(tmp_path, "C.emit")
    assert a["caller_count"] == 2, a
    assert a["completeness"] == "incomplete"
    assert b["caller_count"] == 1
    assert c["caller_count"] == 0
    assert c["completeness"] == "unknown"
    (tmp_path / "Types.kt").write_text(_TARGET.replace("package p", "package q"))
    await _index(tmp_path, "incremental")
    assert (await _answer(tmp_path, "A.emit"))["caller_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        "fun A.emit(n: String) {}",
        "fun <T> T.emit(n: String) {}",
        "fun Any.emit(n: String) {}",
        "fun Marker.emit(n: String) {}",
    ],
)
async def test_competing_extension(tmp_path: Path, extra: str) -> None:
    (tmp_path / "Types.kt").write_text(_TARGET + extra + "\n")
    (tmp_path / "Calls.kt").write_text('package p\nfun send(x: A) { x.emit("text") }\n')
    await _index(tmp_path)
    result = await _answer(tmp_path, "A.emit")
    assert result["caller_count"] == 0


@pytest.mark.asyncio
async def test_reject_unproven_targets(tmp_path: Path) -> None:
    (tmp_path / "Types.kt").write_text(
        """package p
class Over {
    fun emit() {}
    fun emit(n: Int) {}
}
class Hidden {
    private fun emit() {}
}
class Many {
    fun emit(vararg xs: Int) {}
}
class Parent : Missing() {
    fun emit() {}
}
class Base {
    fun emit(s: String) {}
}
class Child : Base() {
    fun emit() {}
}
class Open {
    fun emit(x: Int) {}
}
class Loop : Loop() {
    fun emit() {}
}
class Legacy {
    fun emit() {}
}
class Defaults {
    fun emit(x: Int) {}
}
"""
    )
    (tmp_path / "Alias.kt").write_text(
        "package p\nimport outside.X as Legacy\nfun imported(x: Legacy) { x.emit() }\n"
    )
    (tmp_path / "Calls.kt").write_text(
        """package p
fun over(o: Over) { o.emit() }
fun hide(o: Hidden) { o.emit() }
fun many(o: Many) { o.emit() }
fun external(o: Parent) { o.emit() }
fun inherited(o: Child) { o.emit() }
fun missing(o: Open) { o.emit() }
fun loop(o: Loop) { o.emit() }
fun wrong(o: Defaults) { o.emit(y = 1) }
fun excess(o: Defaults) { o.emit(1,2) }
fun spread(o: Defaults) { o.emit(*args) }
fun array(vararg o: Defaults) { o.emit(1) }
fun untyped(o: Any) { other.emit(1) }
fun <T> T.ext(o: Hidden) { o.emit() }
fun chain(o: Hidden) { o.other().emit() }
fun block(o: Hidden) { o.emit(1) { x } }
fun outside(o: Hidden) { fun nested(x: Hidden) { x.emit(1) } }
class Generic<T> {
    fun inside(o: T) { o.emit() }
}
"""
    )
    await _index(tmp_path)
    from tree_sitter_analyzer.ast_cache import ASTCache
    from tree_sitter_analyzer.call_graph import CachedCallGraph

    cache = ASTCache(str(tmp_path))
    try:
        graph = CachedCallGraph(str(tmp_path), cache=cache, fallback=False)
        for name in (
            "Over",
            "Hidden",
            "Many",
            "Parent",
            "Child",
            "Open",
            "Loop",
            "Legacy",
            "Defaults",
        ):
            assert graph.callers_of(name + ".emit") == [], name
    finally:
        cache.close()


def test_syntax_and_signature_guards() -> None:
    from tree_sitter_analyzer.core.parser import Parser
    from tree_sitter_analyzer.kotlin_receiver_hints import type_evidence

    def parse(src: str) -> dict:
        return type_evidence(Parser().parse_code(src, "kotlin").tree.root_node)

    assert parse("class A {")["blocked"] is True
    assert parse("import x.*\nclass A {}\n")["blocked"] is True
    assert parse("typealias S = T\n")["blocked"] is True
    assert parse("class A {\n fun T.foo() {}\n}\n")["types"]["A"]["methods"] == {
        "foo": None
    }


@pytest.mark.asyncio
async def test_closeable_and_other_member(tmp_path: Path) -> None:
    (tmp_path / "Sink.kt").write_text(
        """package p
import java.io.Closeable
class Sink : Closeable {
    override fun close() {}
    fun emit(s: String) {}
}
class Other {
    fun emit(s: String) {}
}
class Writer {
    fun write(out: Sink) {
        out.emit("value")
        out.close()
        out.toString()
    }
}
"""
    )
    await _index(tmp_path)
    assert (await _answer(tmp_path, "Sink.emit"))["caller_count"] == 1
    assert (await _answer(tmp_path, "Other.emit"))["caller_count"] == 0


def test_incomplete_index_cannot_bind() -> None:
    import json
    import sqlite3
    from types import SimpleNamespace

    from tree_sitter_analyzer.core.parser import Parser
    from tree_sitter_analyzer.kotlin_receiver_hints import type_evidence
    from tree_sitter_analyzer.synapse_resolver._kotlin_typed import (
        resolve_kotlin_receiver,
    )

    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
    CREATE TABLE ast_index(file_path, language, symbols_json);
    CREATE TABLE ast_symbol_rows(id,file_path,kind,name,line);
    INSERT INTO ast_index VALUES ('old.kt','kotlin','{"symbols":[]}');
    """
    )
    payload = {
        "symbols": [
            {"kind": "class", "name": "A"},
            {"kind": "class", "name": "Marker"},
        ],
        "kotlin_types": type_evidence(
            Parser().parse_code(_TARGET, "kotlin").tree.root_node
        ),
    }
    conn.execute(
        "INSERT INTO ast_index VALUES ('a.kt','kotlin',?)", (json.dumps(payload),)
    )
    ctx = SimpleNamespace(cache=SimpleNamespace(get_conn=lambda: conn))
    hint = {"type": "A", "arguments": [""], "source": "param"}
    assert resolve_kotlin_receiver(hint, "emit", "a.kt", ctx) is None
    conn.close()


def test_other_languages_ignore_kotlin_hints() -> None:
    from types import SimpleNamespace

    from tree_sitter_analyzer.cache.synapse import _resolve_annotated

    ctx = SimpleNamespace(file_languages={"a.ts": "typescript"})
    row = {"caller_file": "a.ts", "metadata": '{"receiver_hint":{"type":"A"}}'}
    assert _resolve_annotated(row, ctx) is None


@pytest.mark.asyncio
async def test_same_signature_stops_kotlin_propagation(
    tmp_path: Path, monkeypatch
) -> None:
    """同一行只改正文不波及接收者。加入默认值才改变外部调用的绑定。"""
    from tree_sitter_analyzer.cache import backfill_scope

    target = tmp_path / "Types.kt"
    source = "package p\nclass A {\n fun emit(n: Int) = n + 1\n}\nclass B {\n fun emit() {}\n}\n"
    target.write_text(source)
    (tmp_path / "Caller.kt").write_text("package p\nfun send(x: A) { x.emit() }\n")
    await _index(tmp_path)
    visits = []
    original = backfill_scope._kotlin_receiver_files

    def track(conn):
        files = original(conn)
        visits.append(files)
        return files

    monkeypatch.setattr(backfill_scope, "_kotlin_receiver_files", track)
    target.write_text(source.replace("+ 1", "+ 22"))
    await _index(tmp_path, "incremental")
    assert visits == []
    assert (await _answer(tmp_path, "A.emit"))["caller_count"] == 0
    target.write_text(source.replace("n: Int", "n: Int = 3"))
    await _index(tmp_path, "incremental")
    assert visits == [{"Caller.kt"}]
    assert (await _answer(tmp_path, "A.emit"))["caller_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["together", "separate", "smart_cast"])
async def test_no_false_caller_after_alias_or_cast(tmp_path: Path, alias: str) -> None:
    (tmp_path / "Types.kt").write_text(
        """package p
open class A {
    fun emit(n: Int) {}
}
class B : A() {
    fun emit(s: String) {}
}
"""
    )
    if alias == "smart_cast":
        calls = """package p
fun send(x: A) { if (x is B) x.emit("text") }
fun guard(x: A) {
    if (x !is B) return
    x.emit("text")
}
fun convert(x: A) {
    x as B
    x.emit("text")
}
fun checkType(x: A) {
    require(x is B)
    x.emit("text")
}
"""
    else:
        calls = 'package p\nfun send(x: A) { x.emit("text") }\n'
        declaration = "package p\ntypealias Alias = A\n"
        extension = "fun Alias.emit(n: String) {}\n"
        if alias == "separate":
            (tmp_path / "Extension.kt").write_text("package p\n" + extension)
        else:
            declaration += extension
        (tmp_path / "Alias.kt").write_text(declaration)
    (tmp_path / "Caller.kt").write_text(calls)
    await _index(tmp_path)
    result = await _answer(tmp_path, "A.emit")
    assert result["caller_count"] == 0, result["callers"]
