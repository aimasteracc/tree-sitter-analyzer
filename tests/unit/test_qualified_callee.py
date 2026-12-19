"""限定名被调解析（#2076）。

新模块 ``qualified_callee`` 的行为测试。索引接线仍在 ``test_cross_file_resolver``。
"""

import pytest

from tree_sitter_analyzer import qualified_callee as qc
from tree_sitter_analyzer import qualified_reexport as qr


def test_qualified_type_method_matches_the_defining_file() -> None:
    # #2076：``Type::method`` 对到该类的定义，而不是另一个同名方法。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        resolve_qualified_file,
    )

    found = resolve_qualified_file(
        "Foo::bar",
        "src/main.rs",
        language="rust",
        definitions=[
            QualifiedDef("bar", "src/foo.rs", "rust", owner="Foo"),
            QualifiedDef("bar", "src/other.rs", "rust", owner="Other"),
        ],
        rust_modules={},
        aliases={},
        includes=set(),
    )
    assert found == "src/foo.rs"


def test_cpp_namespace_function_matches_the_namespace() -> None:
    # #2076：``ns::func`` 对到命名空间里的自由函数。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        resolve_qualified_file,
    )

    found = resolve_qualified_file(
        "fmt::format",
        "test/app.cc",
        language="cpp",
        definitions=[
            QualifiedDef("format", "include/fmt/format.h", "cpp", namespace="fmt")
        ],
        rust_modules={},
        aliases={},
        includes=set(),
    )
    assert found == "include/fmt/format.h"


def test_ambiguous_qualified_name_stays_unresolved() -> None:
    # #2076：同名定义不止一个时不猜。截断后的裸名曾经会接到其中一个。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        resolve_qualified_file,
    )

    found = resolve_qualified_file(
        "Buf::size",
        "app.cpp",
        language="cpp",
        definitions=[
            QualifiedDef("size", "a.h", "cpp", owner="Buf"),
            QualifiedDef("size", "b.h", "cpp", owner="Buf"),
        ],
        rust_modules={},
        aliases={},
        includes=set(),
    )
    assert found == ""


def test_included_header_matches_a_namespace_function() -> None:
    # #2076：``fmt::format`` 的命名空间来自宏，定义在被 include 的 fmt/format.h。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        resolve_qualified_file,
    )

    found = resolve_qualified_file(
        "fmt::format",
        "test/app.cc",
        language="cpp",
        definitions=[
            QualifiedDef("format", "include/fmt/format.h", "cpp"),
            QualifiedDef("format", "test/format-test.cc", "cpp"),
        ],
        rust_modules={},
        aliases={},
        includes={"include/fmt/format.h"},
    )
    assert found == "include/fmt/format.h"


def test_included_header_without_the_namespace_directory_stays_unresolved() -> None:
    # #2076：仅仅同名、又被 include，但路径里没有这段命名空间，不能接上。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        resolve_qualified_file,
    )

    found = resolve_qualified_file(
        "fmt::format",
        "test/app.cc",
        language="cpp",
        definitions=[QualifiedDef("format", "test/format-test.cc", "cpp")],
        rust_modules={},
        aliases={},
        includes={"test/format-test.cc"},
    )
    assert found == ""


def test_std_qualified_call_stays_unresolved() -> None:
    # #2076：``std::`` 是外部库，即使项目里有同名定义也不填文件。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        resolve_qualified_file,
    )

    found = resolve_qualified_file(
        "std::move",
        "app.cpp",
        language="cpp",
        definitions=[QualifiedDef("move", "src/util.cpp", "cpp")],
        rust_modules={},
        aliases={},
        includes=set(),
    )
    assert found == ""


def test_qualified_path_does_not_bind_the_same_name_in_another_crate() -> None:
    # #2076：``grep::cli::resolve_binary`` 不能接到 grep-cli crate 里的同名函数。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        RustModule,
        resolve_qualified_file,
    )

    found = resolve_qualified_file(
        "grep::cli::resolve_binary",
        "crates/core/search.rs",
        language="rust",
        definitions=[
            QualifiedDef("resolve_binary", "crates/cli/src/decompress.rs", "rust")
        ],
        rust_modules={
            "crates/grep/src/lib.rs": RustModule("grep", ()),
            "crates/core/search.rs": RustModule("ripgrep", ("search",)),
            "crates/cli/src/decompress.rs": RustModule("grep_cli", ("decompress",)),
        },
        aliases={},
        includes=set(),
    )
    assert found == ""


def test_bin_path_is_the_rust_module_root(tmp_path) -> None:
    # #2076：``path = "crates/core/main.rs"`` 时，``crate::messages`` 对应 crates/core/messages.rs。
    from tree_sitter_analyzer.qualified_callee import discover_rust_crates

    root = tmp_path / "ws"
    core = root / "crates" / "core"
    core.mkdir(parents=True)
    (root / "Cargo.toml").write_text(
        '[package]\nname = "ripgrep"\n[[bin]]\npath = "crates/core/main.rs"\nname = "rg"\n'
    )
    (core / "main.rs").write_text("fn main() {}\n")
    (core / "messages.rs").write_text("pub fn set_messages() {}\n")
    modules = discover_rust_crates(
        str(root),
        ["crates/core/main.rs", "crates/core/messages.rs"],
    )
    assert modules["crates/core/messages.rs"].parts == ("messages",)
    assert modules["crates/core/messages.rs"].crate == "ripgrep"


def test_external_rust_crate_does_not_fall_back_to_a_unique_project_name() -> None:
    # #2076：``bstr::concat`` 不能因为项目里恰好只有一个 concat 就接到它。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        resolve_qualified_file,
    )

    found = resolve_qualified_file(
        "bstr::concat",
        "src/main.rs",
        language="rust",
        definitions=[QualifiedDef("concat", "src/literal.rs", "rust")],
        rust_modules={},
        aliases={},
        includes=set(),
    )
    assert found == ""


def test_use_alias_resolves_to_the_crate_path() -> None:
    # #2076：``use crate::inner::value`` 之后的裸名 ``value`` 走到 inner.rs。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        RustModule,
        resolve_qualified_file,
    )

    modules = {
        "src/lib.rs": RustModule("demo", ()),
        "src/inner.rs": RustModule("demo", ("inner",)),
    }
    found = resolve_qualified_file(
        "value",
        "src/lib.rs",
        language="rust",
        definitions=[QualifiedDef("value", "src/inner.rs", "rust")],
        rust_modules=modules,
        aliases={"value": "crate::inner::value"},
        includes=set(),
    )
    assert found == "src/inner.rs"


def test_crate_path_matches_the_module_file() -> None:
    # #2076：``crate::inner::value`` 对到模块 inner，而不是别的 value。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        RustModule,
        resolve_qualified_file,
    )

    modules = {
        "src/lib.rs": RustModule("demo", ()),
        "src/inner.rs": RustModule("demo", ("inner",)),
        "src/other.rs": RustModule("demo", ("other",)),
    }
    found = resolve_qualified_file(
        "crate::inner::value",
        "src/lib.rs",
        language="rust",
        definitions=[
            QualifiedDef("value", "src/inner.rs", "rust"),
            QualifiedDef("value", "src/other.rs", "rust"),
        ],
        rust_modules=modules,
        aliases={},
        includes=set(),
    )
    assert found == "src/inner.rs"


def test_reexport_chain_resolves_to_the_defining_file() -> None:
    # #2076：``grep::printer::default_color_specs`` 经
    # ``pub extern crate grep_printer as printer`` 和
    # ``pub use crate::color::default_color_specs`` 落到 color.rs。
    # 另一个 crate 里的同名函数不能被选中。
    from tree_sitter_analyzer.qualified_callee import (
        QualifiedDef,
        RustModule,
        resolve_qualified_file,
    )
    from tree_sitter_analyzer.qualified_reexport import index_rust_reexports

    modules = {
        "crates/grep/src/lib.rs": RustModule("grep", ()),
        "crates/printer/src/lib.rs": RustModule("grep_printer", ()),
        "crates/printer/src/color.rs": RustModule("grep_printer", ("color",)),
        "crates/other/src/lib.rs": RustModule("other", ()),
    }
    reexports = index_rust_reexports(
        {
            "crates/grep/src/lib.rs": ["pub extern crate grep_printer as printer;"],
            "crates/printer/src/lib.rs": [
                "pub use crate::{\n"
                "    color::{ColorError, ColorSpecs, UserColorSpec, default_color_specs},\n"
                "};"
            ],
        },
        modules,
    )
    found = resolve_qualified_file(
        "grep::printer::default_color_specs",
        "crates/core/src/flags/hiargs.rs",
        language="rust",
        definitions=[
            QualifiedDef("default_color_specs", "crates/printer/src/color.rs", "rust"),
            QualifiedDef("default_color_specs", "crates/other/src/lib.rs", "rust"),
        ],
        rust_modules=modules,
        aliases={},
        includes=set(),
        reexports=reexports,
    )
    assert found == "crates/printer/src/color.rs"


def test_rust_use_group_records_each_imported_name() -> None:
    # #2076：``use crate::escape::{escape, escape_os}`` 两个名字都要留。
    from tree_sitter_analyzer.qualified_callee import parse_rust_use

    assert parse_rust_use("use crate::escape::{escape, escape_os};") == {
        "escape": "crate::escape::escape",
        "escape_os": "crate::escape::escape_os",
    }


def _resolve(name, definitions, *, lang="rust", caller="main", **options):
    return qc.resolve_qualified_file(
        name,
        caller,
        language=lang,
        definitions=definitions,
        rust_modules=options.pop("rust_modules", {}),
        aliases=options.pop("aliases", {}),
        includes=options.pop("includes", set()),
        **options,
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("bare", None),
        ("alias", None),
        ("core::build", ""),
        ("X::build::<u8>", "maker"),
        ("::build", ""),
        ("X::", ""),
        ("Self::build", "main"),
        ("Self::missing", ""),
        ("Maker::<Vec<u8>>::build::<String>", "maker"),
        ("X::build", "maker"),
    ],
)
def test_rust_owner_alias_and_nested_generics(name, expected):
    """#2076：裸名、外部库、本地 Self 和泛型调用有不同的回退语义。"""
    definitions = [
        qc.QualifiedDef("build", "main", "rust"),
        qc.QualifiedDef("build", "maker", "rust", "Maker"),
        qc.QualifiedDef("build", "wrong", "cpp", "Maker"),
    ]
    assert (
        _resolve(name, definitions, aliases={"X": "Maker", "alias": "bare"}) == expected
    )


@pytest.mark.parametrize(
    ("owner", "expected"),
    [
        ("crate::shared", "shared"),
        ("self", "main"),
        ("super", "parent"),
        ("super::super::shared", "shared"),
        ("other", "other"),
        ("missing", ""),
    ],
)
def test_module_search_is_relative_to_the_call_site(owner, expected):
    modules = {
        "main": qc.RustModule("app", ("a", "b")),
        "parent": qc.RustModule("app", ("a",)),
        "shared": qc.RustModule("app", ("shared",)),
        "other": qc.RustModule("other", ()),
    }
    defs = [qc.QualifiedDef("go", file, "rust") for file in modules]
    assert _resolve(owner + "::go", defs, rust_modules=modules) == expected


def test_relative_module_requires_an_indexed_caller():
    assert _resolve("crate::go", []) == ""


@pytest.mark.parametrize(
    ("name", "caller", "headers", "expected"),
    [
        ("pkg::Box::go", "main", set(), "pkg.h"),
        ("other::Box::go", "main", set(), "other.h"),
        ("Box::go", "main", {"other.h"}, "other.h"),
        ("Box::go", "pkg.h", set(), "pkg.h"),
        ("Box::go", "main", set(), ""),
        ("deep::Free::go", "main", set(), "free.h"),
    ],
)
def test_cpp_member_ambiguity_depends_on_scope_and_includes(
    name, caller, headers, expected
):
    defs = [
        qc.QualifiedDef("go", "pkg.h", "cpp", "Box<T>", "pkg"),
        qc.QualifiedDef("go", "other.h", "cpp", "Box", "other"),
        qc.QualifiedDef("go", "free.h", "cpp", "Free"),
    ]
    assert _resolve(name, defs, lang="cpp", caller=caller, includes=headers) == expected


def test_namespace_header_prefers_local_function_and_rejects_wrong_scope():
    defs = [
        qc.QualifiedDef("go", "fmt.h", "c"),
        qc.QualifiedDef("go", "fmt/one.h", "cpp"),
        qc.QualifiedDef("go", "fmt/two.h", "cpp", namespace="other"),
        qc.QualifiedDef("go", "fmt/unused.h", "cpp"),
        qc.QualifiedDef("go", "fmt/box.h", "cpp", "Other"),
    ]
    assert (
        _resolve(
            "fmt::go",
            defs,
            lang="cpp",
            caller="fmt.h",
            includes={"fmt/one.h", "fmt/two.h"},
        )
        == "fmt.h"
    )
    assert _resolve("fmt::go", defs, lang="cpp", includes={"fmt/two.h"}) == ""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("pub(crate) use crate::a::b as x;", {"x": "crate::a::b"}),
        (
            "pub use crate::{x, a::{y, z}, *};",
            {"x": "crate::x", "y": "crate::a::y", "z": "crate::a::z"},
        ),
        ("use foo::{bad;", {}),
        ("use foo::{x,};", {"x": "foo::x"}),
        ("use ;", {}),
        ("fn main() {}", {}),
    ],
)
def test_import_tree_parsing(text, expected):
    assert qc.parse_rust_use(text) == expected


def test_crate_discovery_skips_unowned_files_and_reuses_nearest_package(tmp_path):
    source = tmp_path / "pkg" / "src"
    source.mkdir(parents=True)
    (tmp_path / "pkg" / "Cargo.toml").write_text(
        "[workspace]\n[package]\nversion='0.1.0'\nname = 'my-lib'\n[lib]\npath='src/lib.rs'\n",
        encoding="utf-8",
    )
    files = ["pkg/src/lib.rs", "pkg/src/net/mod.rs", "pkg/src/net/io.rs", "other.rs"]
    assert qc.discover_rust_crates(str(tmp_path), files) == {
        files[0]: qc.RustModule("my_lib", ()),
        files[1]: qc.RustModule("my_lib", ("net",)),
        files[2]: qc.RustModule("my_lib", ("net", "io")),
    }


def test_unavailable_or_incomplete_cargo_manifest(tmp_path):
    cargo = tmp_path / "Cargo.toml"
    assert qc._package_name(str(cargo)) == ""
    assert qc._declared_roots(str(tmp_path)) == []
    cargo.write_text("[workspace]\nmembers=[]\n", encoding="utf-8")
    assert qc._package_name(str(cargo)) == ""
    assert qc.rust_module_of("src/no-extension", "demo", "") == qc.RustModule(
        "demo", ()
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("use crate::x;", {}),
        ("pub(crate) use self::a as b;", {"b": "self::a"}),
        ("pub extern crate core;", {"core": "core"}),
        ("pub extern crate ;", {}),
        ("pub fn helper() {}", {}),
        ("pub(broken", {}),
    ],
)
def test_public_exports_and_private_imports_are_distinct(text, expected):
    assert qr.parse_rust_reexport(text) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("::", ""),
        ("crate::f", "lib::f"),
        ("self::f", "lib::a::b::f"),
        ("super::super::f", "lib::f"),
        ("other::f", "other::f"),
    ],
)
def test_absolute_reexport_paths(path, expected):
    assert qr.absolute_rust_path(path, qc.RustModule("lib", ("a", "b"))) == expected


@pytest.mark.parametrize(
    "path",
    ["self::alias", "crate::inner::alias", "lib::inner::alias", "super::inner::alias"],
)
def test_reexport_relative_anchors_and_ambiguous_destinations(path):
    modules = {
        "main": qc.RustModule("lib", ("inner",)),
        "def": qc.RustModule("lib", ("source",)),
    }
    exports = qr.index_rust_reexports(
        {
            "main": ["pub use super::source::f as alias;"],
            "ignored": ["pub use other::f;"],
        },
        modules,
    )
    defs = [qc.QualifiedDef("f", "def", "rust")]
    assert _resolve(path, defs, rust_modules=modules, reexports=exports) == "def"
    modules["dup"] = modules["def"]
    defs.append(qc.QualifiedDef("f", "dup", "rust"))
    assert _resolve(path, defs, rust_modules=modules, reexports=exports) == ""


@pytest.mark.parametrize(
    "path",
    [
        "lib::cycle",
        "lib::a",
        "lib::absent",
        "outside::x",
        "bare",
        "::",
        "super::super",
        "lib::empty",
    ],
)
def test_missing_cyclic_and_overlong_reexports_are_bounded(path):
    modules = {"main": qc.RustModule("lib", ())}
    exports = {("lib", (), "cycle"): "lib::cycle", ("lib", (), "empty"): "lib::missing"}
    exports.update({("lib", (), chr(i)): "lib::" + chr(i + 1) for i in range(97, 108)})
    assert qr.reexported_rust_file(path, "main", modules, [], exports) is None
    assert (
        qr.reexported_rust_file("self::unknown", "missing", modules, [], exports)
        is None
    )


def test_reexport_lookup_preserves_local_owner_resolution():
    assert (
        _resolve(
            "Box::go",
            [qc.QualifiedDef("go", "boxed.rs", "rust", "Box")],
            reexports={("other", (), "x"): "other::impls::x"},
        )
        == "boxed.rs"
    )


def test_super_must_not_escape_the_crate_root():
    """#2076：根模块没有父模块，不能悄悄把 super 当作当前 crate。"""
    root = qc.RustModule("app", ())
    modules = {"main": root}
    defs = [qc.QualifiedDef("go", "main", "rust")]
    assert _resolve("super::go", defs, rust_modules=modules) == ""
    assert qr.index_rust_reexports({"main": ["pub use super::go;"]}, modules) == {}
    assert (
        qr.reexported_rust_file(
            "super::x", "main", modules, defs, {("app", (), "x"): "app::go"}
        )
        is None
    )


def test_invalid_groups_and_unclosed_generics_do_not_invent_a_target():
    assert qc.parse_rust_use("use crate::a::{b}broken;") == {}
    assert qc.parse_rust_use("use crate::a::{{b,c}};") == {
        "b": "crate::a::b",
        "c": "crate::a::c",
    }
    assert (
        _resolve("Box::go::<u8", [qc.QualifiedDef("go", "box.rs", "rust", "Box")]) == ""
    )


def test_cpp_header_lookup_rejects_global_prefix():
    assert _resolve("::unknown::go", [], lang="cpp") == ""


def test_crate_search_stops_at_filesystem_root(tmp_path):
    assert qc._crate_for(str(tmp_path), str(tmp_path.anchor), {}) == ("", "")


def test_sibling_binary_does_not_own_the_library(tmp_path):
    (tmp_path / "Cargo.toml").write_text(
        "[package]\nname='app'\n[[bin]]\npath='tools/main.rs'\n",
        encoding="utf-8",
    )
    assert qc.discover_rust_crates(str(tmp_path), ["src/lib.rs"]) == {
        "src/lib.rs": qc.RustModule("app", ())
    }


def test_reexport_cannot_end_at_an_ancestor_without_a_name():
    """#2076：两级 super 回到根以后没有目标名，不能推断文件。"""
    modules = {"main": qc.RustModule("app", ("a", "b"))}
    aliases = {("app", (), "go"): "app::shared::go"}
    assert qr.reexported_rust_file("super::super", "main", modules, [], aliases) is None
