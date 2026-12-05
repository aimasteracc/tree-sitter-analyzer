"""限定名被调解析（#2076）。

新模块 ``qualified_callee`` 的行为测试。索引接线仍在 ``test_cross_file_resolver``。
"""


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
