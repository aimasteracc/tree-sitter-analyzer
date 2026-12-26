"""共同项目根下的 Java 静态重载，核对持久化的目标与增量失效。"""

from __future__ import annotations

from contextlib import closing

import pytest

from tests.unit._ast_cache_helpers import engine_cache
from tree_sitter_analyzer.call_graph import CachedCallGraph
from tree_sitter_analyzer.synapse_resolver import ResolvedCallee, ResolverContext
from tree_sitter_analyzer.synapse_resolver._java_context import JavaResolverContext
from tree_sitter_analyzer.synapse_resolver._java_resolution import resolve_java_callee
from tree_sitter_analyzer.synapse_resolver._java_typed import resolve_static_overload

_ZERO = "public static void load() {}"
_ONE = "public static void load(@Nullable Map<String, Integer> input) {}"
_USE = """package client;
import api.Loader;
class Use {
  void empty() { Loader.load(/* empty */); }
  void one() { Loader.load(/* x */ build(1, 2)); }
  void qualified() { api.Loader.load(null); }
}
"""


def _project(root, methods, use=_USE):
    target = root / "framework/Loader.java"
    client = root / "boot/Use.java"
    for path in (client, target):
        path.parent.mkdir(parents=True, exist_ok=True)
    client.write_text(use, encoding="utf-8")
    target.write_text(
        "package api;\npublic class Loader {\n" + "\n".join(methods) + "\n}\n",
        encoding="utf-8",
    )
    return target


def _edges(cache, *, force=False):
    result = cache.index_project(workers=0, force=force)
    assert result["errors"] == 0
    return [
        tuple(row)
        for row in cache.get_conn().execute(
            "SELECT e.caller_name, e.callee_resolved_file, s.line, "
            "json_extract(e.metadata,'$.java_static_method_line') "
            "FROM edges e LEFT JOIN ast_symbol_rows s ON s.id=e.callee_symbol_id "
            "WHERE e.kind='calls' AND e.callee_name='load' ORDER BY e.caller_name"
        )
    ]


@pytest.mark.parametrize("reverse", [False, True])
def test_joint_index_binds_actual_overload_and_separate_root_isolated(
    tmp_path, reverse
):
    methods = [_ZERO, _ONE]
    if reverse:
        methods.reverse()
    _project(tmp_path, methods)
    with closing(engine_cache(tmp_path / "boot")) as boot:
        assert _edges(boot) == [
            (name, "", None, None) for name in ("empty", "one", "qualified")
        ]
    with closing(engine_cache(tmp_path)) as joint:
        zero, one = (4, 3) if reverse else (3, 4)
        assert _edges(joint) == [
            ("empty", "framework/Loader.java", zero, zero),
            ("one", "framework/Loader.java", one, one),
            ("qualified", "framework/Loader.java", one, one),
        ]


@pytest.mark.parametrize(
    "other",
    [
        "public static void load(String text) {}",
        "public static void load(Object... rest) {}",
        "public void load(Integer value) {}",
    ],
)
def test_ambiguous_overloads_never_take_first_symbol(tmp_path, other):
    _project(tmp_path, [_ONE, other])
    with closing(engine_cache(tmp_path)) as cache:
        assert _edges(cache) == [
            (name, "framework/Loader.java", None, None)
            for name in ("empty", "one", "qualified")
        ]


def test_incremental_replaces_then_forgets_old_target(tmp_path):
    target = _project(tmp_path, [_ZERO, _ONE])
    with closing(engine_cache(tmp_path)) as cache:
        assert _edges(cache)[1][2:] == (4, 4)
        target.write_text(
            "package api;\npublic class Loader {\n" + _ONE + "\n" + _ZERO + "\n}",
            encoding="utf-8",
        )
        assert _edges(cache)[1][2:] == (3, 3)
        target.write_text(
            "package api;\npublic class Loader {\n"
            + _ONE
            + "\npublic static void load(String name) {}\n}",
            encoding="utf-8",
        )
        after = _edges(cache)
        assert after[1][2:] == (None, None)
        assert after == _edges(cache, force=True)


@pytest.mark.parametrize(
    "use",
    [
        _USE.replace("import api.Loader;", "import api.*;"),
        _USE.replace("void one()", "void one(Other Loader)"),
        _USE.replace("Loader.load(/* x */ build(1, 2))", "Loader.load(1, 2)"),
        _USE.replace("import api.Loader;", "import api.Loader;\nimport other.Loader;"),
    ],
)
def test_only_supported_qualified_calls_gain_evidence(tmp_path, use):
    _project(tmp_path, [_ZERO, _ONE], use)
    with closing(engine_cache(tmp_path)) as cache:
        assert _edges(cache)[1][2:] == (None, None)


@pytest.mark.parametrize(
    "declaration",
    [
        "class Use extends Base { void run() { Loader.load(); } }",
        "class Use implements HasField { void run() { Loader.load(); } }",
        "class Use extends Base { class Inner { void run() { Loader.load(); } } }",
        "class Use { Base b = new Base() { void run() { Loader.load(); } }; }",
        "class Use extends Base { int n = Loader.load(); }",
    ],
)
def test_inherited_field_is_not_an_imported_class(tmp_path, declaration):
    _project(
        tmp_path, [_ZERO, _ONE], "package client;\nimport api.Loader;\n" + declaration
    )
    (tmp_path / "boot/Base.java").write_text(
        "package client;\nclass Base { Other Loader; }\n"
        "interface HasField { Other Loader = new Other(); }\n"
        "class Other { int load() { return 1; } }\n",
        encoding="utf-8",
    )
    with closing(engine_cache(tmp_path)) as cache:
        rows = _edges(cache)
        assert len(rows) == 1
        assert rows[0][2:] == (None, None)


def test_known_ancestor_retains_evidence_until_a_field_shadows_it(tmp_path):
    _project(
        tmp_path, [_ZERO, _ONE], _USE.replace("class Use", "class Use extends Middle")
    )
    parent = tmp_path / "boot/Base.java"
    middle = tmp_path / "boot/Middle.java"
    middle.write_text("package client;\nclass Middle extends Base {}", encoding="utf-8")
    parent.write_text("package client;\nclass Base { int value; }", encoding="utf-8")
    with closing(engine_cache(tmp_path)) as cache:
        assert _edges(cache)[0][2:] == (3, 3)
        parent.write_text(
            "package client;\nclass Base { Other Loader; }", encoding="utf-8"
        )
        after = _edges(cache)
        assert after[0][2:] == (None, None)
        assert after == _edges(cache, force=True)
        parent.unlink()
        assert _edges(cache)[0][2:] == (None, None)


def test_same_package_and_local_static_calls_reach_their_own_overload(tmp_path):
    _project(
        tmp_path,
        [
            "public static void load() { load(null); }",
            _ONE,
            "public static void fromHere() { load(); }",
            "}",
            "class Other { static void fromElsewhere() { load(null); }",
        ],
        use="package api;\nclass Use { void samePackage() { Loader.load(); } }",
    )
    with closing(engine_cache(tmp_path)) as cache:
        target = "framework/Loader.java"
        assert _edges(cache) == [
            ("fromElsewhere", target, None, None),
            ("fromHere", target, 3, 3),
            ("load", target, 4, 4),
            ("samePackage", target, 3, 3),
        ]
        graph = CachedCallGraph(str(tmp_path), cache, fallback=False)
        assert {
            (caller.name, callee.start_line)
            for caller, callee, _ in graph.call_edges()
            if callee.name == "load"
        } == {("load", 4), ("fromHere", 3), ("samePackage", 3)}


def test_duplicated_type_in_two_roots_is_not_an_overload_proof(tmp_path):
    target = _project(tmp_path, [_ZERO, _ONE])
    copy = tmp_path / "second/Loader.java"
    copy.parent.mkdir()
    copy.write_bytes(target.read_bytes())
    with closing(engine_cache(tmp_path)) as cache:
        assert [(row[0], *row[2:]) for row in _edges(cache)] == [
            (name, None, None) for name in ("empty", "one", "qualified")
        ]


@pytest.mark.parametrize("metadata", ["{", "[]", '{"argument_count":false}', "{}"])
def test_corrupt_or_missing_call_evidence_keeps_only_file(metadata):
    target = ResolvedCallee(None, "project", "framework/Loader.java")
    assert (
        resolve_static_overload(
            ResolverContext("", None), {"metadata": metadata}, target
        )
        is target
    )


def test_inherited_and_same_line_overloads_do_not_claim_declaration_identity(tmp_path):
    path = _project(tmp_path, [_ZERO, _ONE])
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "class Loader", "class Loader extends Parent"
        ),
        encoding="utf-8",
    )
    with closing(engine_cache(tmp_path)) as cache:
        assert _edges(cache)[0][2:] == (None, None)
        path.write_text(
            "package api;\npublic class Loader {\n" + _ZERO + " " + _ONE + "\n}",
            encoding="utf-8",
        )
        assert _edges(cache)[0][2:] == (None, None)


def test_this_receiver_cannot_be_upgraded_from_local_file_evidence(tmp_path):
    _project(tmp_path, [_ZERO, _ONE, "void local() { this.load(); }"])
    with closing(engine_cache(tmp_path)) as cache:
        assert _edges(cache)[1] == ("local", "framework/Loader.java", None, None)


def test_local_resolution_ignores_fields_and_rejects_foreign_file():
    ctx = JavaResolverContext(
        file_symbols={"A.java": [("load", "variable", 1), ("load", "method", 2)]}
    )
    assert resolve_java_callee("load", "load", "A.java", ctx) == (2, "local", "A.java")
    target = ResolvedCallee(None, "local", "B.java")
    row = {
        "caller_file": "A.java",
        "callee_full": "load",
        "metadata": '{"argument_count":0}',
    }
    assert resolve_static_overload(ResolverContext("", None), row, target) is target


def test_unknown_or_ambiguous_parent_cannot_prove_a_class_receiver(tmp_path):
    _project(
        tmp_path, [_ZERO, _ONE], _USE.replace("class Use", "class Use extends Base")
    )
    with closing(engine_cache(tmp_path)) as cache:
        assert _edges(cache)[0][2:] == (None, None)
        parent = tmp_path / "boot/Base.java"
        parent.write_text("package client;\nclass Base {}", encoding="utf-8")
        assert _edges(cache)[0][2:] == (3, 3)
        duplicate = tmp_path / "framework/Base.java"
        duplicate.write_bytes(parent.read_bytes())
        assert _edges(cache)[0][2:] == (None, None)
        assert _edges(cache) == _edges(cache, force=True)


@pytest.mark.parametrize(
    "marker",
    [
        "java.util.EventListener",
        "java.io.Serializable",
        "java.lang.Cloneable",
        "other.EventListener",
    ],
)
def test_only_identified_platform_markers_end_field_lookup(tmp_path, marker):
    _project(
        tmp_path,
        [_ZERO, _ONE],
        _USE.replace("class Use", "class Use implements Listener"),
    )
    (tmp_path / "boot/Listener.java").write_text(
        f"package client;\nimport {marker};\ninterface Listener extends {marker.rsplit('.', 1)[1]} {{}}",
        encoding="utf-8",
    )
    with closing(engine_cache(tmp_path)) as cache:
        expected = (3, 3) if marker.startswith("java.") else (None, None)
        assert _edges(cache)[0][2:] == expected


def test_cyclic_ancestry_is_not_receiver_evidence(tmp_path):
    _project(
        tmp_path, [_ZERO, _ONE], _USE.replace("class Use", "class Use extends Base")
    )
    (tmp_path / "boot/Base.java").write_text(
        "package client;\nclass Base extends Use {}", encoding="utf-8"
    )
    with closing(engine_cache(tmp_path)) as cache:
        assert _edges(cache)[0][2:] == (None, None)


def test_shared_interface_is_not_a_cycle(tmp_path):
    _project(
        tmp_path, [_ZERO, _ONE], _USE.replace("class Use", "class Use implements A, B")
    )
    (tmp_path / "boot/Interfaces.java").write_text(
        "package client;\ninterface A extends Common {}\ninterface B extends Common {}\ninterface Common {}",
        encoding="utf-8",
    )
    with closing(engine_cache(tmp_path)) as cache:
        assert _edges(cache)[0][2:] == (3, 3)


@pytest.mark.parametrize(
    "member",
    [
        "static class Loader { static int load(int n) { return n; } }",
        "interface Loader { static int load(int n) { return n; } }",
        "enum Loader { VALUE; static int load(int n) { return n; } }",
    ],
)
def test_member_type_prevents_imported_overload_proof(tmp_path, member):
    _project(
        tmp_path,
        [_ZERO, _ONE],
        "package client;\nimport api.Loader;\nclass Use {\n"
        + member
        + "\nvoid run() { Loader.load(1); }\n}",
    )
    with closing(engine_cache(tmp_path)) as cache:
        rows = _edges(cache)
        assert len(rows) == 1
        assert rows[0][2:] == (None, None)


@pytest.mark.parametrize(
    "code",
    [
        "enum Use { Loader; void load() {} void run() { Loader.load(); } }",
        "enum Use { INSTANCE; Other Loader; void run() { Loader.load(); } }",
        "record Use(Other Loader) { void run() { Loader.load(); } }",
        "class Use { void run(Object x) { if (x instanceof Other Loader) Loader.load(); } }",
        "class Use { void run() { try (Other Loader = open()) { Loader.load(); } } }",
        "class Use<Loader extends Other> { void run() { Loader.load(); } }",
        "class Use { <Loader extends Other> void run() { Loader.load(); } }",
        "class Use { void run(Object x) { switch (x) { case Other Loader -> Loader.load(); default -> {} } } }",
    ],
)
def test_lexical_shadowing_blocks_class_binding(tmp_path, code):
    _project(tmp_path, [_ZERO, _ONE], "package client;\nimport api.Loader;\n" + code)
    with closing(engine_cache(tmp_path)) as cache:
        rows = _edges(cache)
        assert len(rows) == 1
        assert rows[0][2:] == (None, None)


@pytest.mark.parametrize("reverse", [True, False])
def test_same_line_member_declaration_must_not_steal_symbol_id(tmp_path, reverse):
    pair = [_ZERO, "static class Nested { void load(String s) {} }"]
    if reverse:
        pair.reverse()
    _project(tmp_path, [" ".join(pair), _ONE])
    with closing(engine_cache(tmp_path)) as cache:
        rows = _edges(cache)
        assert rows[0][2:] == (None, None)
        assert (
            cache.get_conn()
            .execute(
                "SELECT callee_symbol_id FROM edges WHERE kind='calls' AND caller_name='empty'"
            )
            .fetchone()[0]
            is None
        )


@pytest.mark.parametrize(
    "owner",
    ["enum Use implements HasField { INSTANCE;", "record Use() implements HasField {"],
)
def test_interface_field_changes_invalidate_enclosing_type(tmp_path, owner):
    _project(
        tmp_path,
        [_ZERO, _ONE],
        "package client;\nimport api.Loader;\n"
        + owner
        + "\n void run() { Loader.load(); }\n}",
    )
    parent = tmp_path / "boot/HasField.java"
    empty = "package client;\ninterface HasField {}"
    shadow = "package client;\ninterface HasField { Other Loader = new Other(); }"
    parent.write_text(shadow, encoding="utf-8")
    with closing(engine_cache(tmp_path)) as cache:
        for code, expected in [
            (shadow, (None, None)),
            (empty, (3, 3)),
            (shadow, (None, None)),
        ]:
            parent.write_text(code, encoding="utf-8")
            rows = _edges(cache)
            assert rows[0][2:] == expected
            assert rows == _edges(cache, force=True)


def test_local_class_captures_enclosing_parameter(tmp_path):
    _project(
        tmp_path,
        [_ZERO, _ONE],
        "package client;\nimport api.Loader;\nclass Use { void run(Other Loader) { class Local { void inner(){ Loader.load(); } } } }",
    )
    with closing(engine_cache(tmp_path)) as cache:
        assert _edges(cache)[0][2:] == (None, None)


@pytest.mark.parametrize(
    "statement, expected",
    [
        ("import static other.Holder.*;", (None, None, None)),
        ("import static /* comment */ other.Holder.*;", (None, None, None)),
        ("import static other.Holder.api;", (3, 4, None)),
        ("import static other.Holder.Loader;", (None, None, 4)),
        ("import static other.Holder.another;", (3, 4, 4)),
        ("import java.util.*;", (3, 4, 4)),
    ],
)
def test_static_import_can_hide_receiver_head(tmp_path, statement, expected):
    _project(
        tmp_path, [_ZERO, _ONE], _USE.replace("class Use", statement + "\nclass Use")
    )
    (tmp_path / "boot/Holder.java").write_text(
        "package other;\npublic class Holder { public static Other Loader; }",
        encoding="utf-8",
    )
    with closing(engine_cache(tmp_path)) as cache:
        rows = _edges(cache)
        assert tuple(row[3] for row in rows) == expected
        assert tuple(row[2] for row in rows) == expected
        assert rows == _edges(cache, force=True)
