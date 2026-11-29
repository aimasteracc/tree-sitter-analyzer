"""Unit tests for call_graph.py — FunctionRef, node_text, walk_tree."""

from pathlib import Path
from unittest.mock import MagicMock

from tree_sitter_analyzer.call_graph import (
    FunctionRef,
)
from tree_sitter_analyzer.core.parser import Parser
from tree_sitter_analyzer.function_extraction import (
    find_receiver_type_go as _find_receiver_type_go,
)
from tree_sitter_analyzer.function_extraction import (
    node_text as _node_text,
)
from tree_sitter_analyzer.function_extraction import (
    walk_tree as _walk_tree,
)

FIXTURES_DIR = Path(__file__).parent.parent / "fixtures" / "call_graph"
PY_PROJECT = FIXTURES_DIR / "python_project"


def _parse_source(source: str, language: str):
    p = Parser()
    result = p.parse_code(source, language)
    assert result.success and result.tree is not None
    return result.tree.root_node, source


# ============================================================
# FunctionRef tests
# ============================================================


class TestFunctionRef:
    def test_basic_creation(self):
        ref = FunctionRef("main.py", "foo", 10, "python")
        assert ref.file_path == "main.py"
        assert ref.name == "foo"
        assert ref.start_line == 10
        assert ref.language == "python"
        assert ref.receiver is None

    def test_creation_with_receiver(self):
        ref = FunctionRef("main.py", "method", 5, "python", receiver="MyClass")
        assert ref.receiver == "MyClass"

    def test_qualified_name_without_receiver(self):
        ref = FunctionRef("main.py", "foo", 10, "python")
        assert ref.qualified_name() == "main.py:foo"

    def test_qualified_name_with_receiver(self):
        ref = FunctionRef("main.py", "method", 5, "python", receiver="MyClass")
        assert ref.qualified_name() == "main.py:MyClass.method"

    def test_equality_same_fields(self):
        a = FunctionRef("main.py", "foo", 10, "python")
        b = FunctionRef("main.py", "foo", 10, "python")
        assert a == b

    def test_equality_different_line(self):
        a = FunctionRef("main.py", "foo", 10, "python")
        b = FunctionRef("main.py", "foo", 20, "python")
        assert a != b

    def test_equality_different_name(self):
        a = FunctionRef("main.py", "foo", 10, "python")
        b = FunctionRef("main.py", "bar", 10, "python")
        assert a != b

    def test_equality_not_functionref(self):
        ref = FunctionRef("main.py", "foo", 10, "python")
        assert ref != "not a FunctionRef"
        assert ref.__eq__("string") is NotImplemented

    def test_hash_same_equal(self):
        a = FunctionRef("main.py", "foo", 10, "python")
        b = FunctionRef("main.py", "foo", 10, "python")
        assert hash(a) == hash(b)
        assert {a, b} == {a}

    def test_hash_different(self):
        a = FunctionRef("main.py", "foo", 10, "python")
        b = FunctionRef("main.py", "bar", 10, "python")
        assert hash(a) != hash(b)

    def test_to_dict_no_receiver(self):
        ref = FunctionRef("main.py", "foo", 10, "python")
        d = ref.to_dict()
        assert d["file"] == "main.py"
        assert d["name"] == "foo"
        assert d["line"] == 10
        assert d["end_line"] == 10
        assert d["language"] == "python"
        assert "receiver" not in d

    def test_to_dict_with_receiver(self):
        ref = FunctionRef("main.py", "method", 5, "python", receiver="Cls")
        d = ref.to_dict()
        assert d["receiver"] == "Cls"

    def test_slots(self):
        ref = FunctionRef("a.py", "f", 1, "python")
        assert not hasattr(ref, "__dict__")


# ============================================================
# _node_text tests
# ============================================================


class TestNodeText:
    def test_extracts_text_from_node(self):
        source = "hello world"
        node = MagicMock()
        node.start_byte = 0
        node.end_byte = 5
        assert _node_text(node, source) == "hello"

    def test_extracts_text_from_middle(self):
        source = "hello world"
        node = MagicMock()
        node.start_byte = 6
        node.end_byte = 11
        assert _node_text(node, source) == "world"

    def test_fallback_to_text_attribute_bytes(self):
        node = MagicMock()
        node.start_byte = property(lambda s: (_ for _ in ()).throw(Exception("nope")))
        del node.start_byte
        node.text = b"fallback"
        assert _node_text(node, "source") == "fallback"

    def test_fallback_to_text_attribute_str(self):
        node = MagicMock()
        del node.start_byte
        node.text = "fallback"
        assert _node_text(node, "source") == "fallback"

    def test_fallback_to_text_attribute_unicode(self):
        node = MagicMock()
        del node.start_byte
        node.text = "日本語"
        assert _node_text(node, "src") == "日本語"


# ============================================================
# _walk_tree / _extract_recursive tests
# ============================================================


class TestWalkTree:
    def test_python_function_defs(self):
        source = "def foo():\n    pass\n\ndef bar():\n    pass\n"
        root, src = _parse_source(source, "python")
        defs, calls = _walk_tree(root, src, "python")
        assert len(defs) == 2
        names = {d["name"] for d in defs}
        assert names == {"foo", "bar"}

    def test_python_class_method(self):
        source = "class Cls:\n    def method(self):\n        pass\n"
        root, src = _parse_source(source, "python")
        defs, calls = _walk_tree(root, src, "python")
        assert len(defs) == 1
        assert defs[0]["name"] == "method"
        assert defs[0]["class"] == "Cls"

    def test_python_calls(self):
        source = "def foo():\n    bar()\n    baz(1)\n"
        root, src = _parse_source(source, "python")
        defs, calls = _walk_tree(root, src, "python")
        assert len(defs) == 1
        assert len(calls) == 2
        names = {c["name"] for c in calls}
        assert names == {"bar", "baz"}

    def test_python_method_call(self):
        source = "def foo():\n    obj.method()\n"
        root, src = _parse_source(source, "python")
        defs, calls = _walk_tree(root, src, "python")
        assert len(calls) == 1
        assert calls[0]["name"] == "method"
        assert calls[0]["receiver"] == "obj"

    def test_python_nested_class(self):
        source = "class Outer:\n    class Inner:\n        def method(self):\n            pass\n"
        root, src = _parse_source(source, "python")
        defs, calls = _walk_tree(root, src, "python")
        assert len(defs) == 1
        assert defs[0]["class"] is not None

    def test_js_function_defs(self):
        source = "function foo() { return 1; }\nfunction bar() { return 2; }\n"
        root, src = _parse_source(source, "javascript")
        defs, calls = _walk_tree(root, src, "javascript")
        assert len(defs) == 2
        names = {d["name"] for d in defs}
        assert names == {"foo", "bar"}

    def test_js_calls(self):
        source = "function main() { loadData(); processData(); }\n"
        root, src = _parse_source(source, "javascript")
        defs, calls = _walk_tree(root, src, "javascript")
        assert len(defs) == 1
        assert len(calls) == 2

    def test_js_new_expression_is_a_call_edge(self):
        """Issue #1970：构造表达式记成对类名的调用。"""
        source = "function open() { return new JSONFile('db.json'); }\n"
        root, src = _parse_source(source, "javascript")
        _defs, calls = _walk_tree(root, src, "javascript")
        assert [call["name"] for call in calls] == ["JSONFile"]

    def test_java_new_is_a_call_edge(self):
        """Issue #2013：Java new 记成对简单类名的调用。"""
        source = (
            "class Main {\n"
            "    void open() {\n"
            "        new Foo();\n"
            "        new pkg.Bar(1);\n"
            "        new java.util.ArrayList<String>();\n"
            "    }\n"
            "}\n"
        )
        root, src = _parse_source(source, "java")
        _defs, calls = _walk_tree(root, src, "java")
        assert [call["name"] for call in calls] == ["Foo", "Bar", "ArrayList"]
        assert [call["receiver"] for call in calls] == [None, None, None]

    def test_csharp_new_is_a_call_edge(self):
        """Issue #2013：C# new 记成对简单类名的调用。"""
        source = (
            "class Main {\n"
            "    void Open() {\n"
            "        new Foo();\n"
            "        new Ns.Bar(1);\n"
            "    }\n"
            "}\n"
        )
        root, src = _parse_source(source, "csharp")
        _defs, calls = _walk_tree(root, src, "csharp")
        assert [call["name"] for call in calls] == ["Foo", "Bar"]

    def test_csharp_generic_new_uses_the_constructed_type(self):
        """Issue #2013：类型参数不是被构造的类。"""
        source = (
            "class Main {\n"
            "    void Open() {\n"
            "        new Container<Widget>();\n"
            "        new Ns.Box<Item>(1);\n"
            "    }\n"
            "}\n"
        )
        root, src = _parse_source(source, "csharp")
        _defs, calls = _walk_tree(root, src, "csharp")
        assert [call["name"] for call in calls] == ["Container", "Box"]
        assert [call["full_name"] for call in calls] == ["new Container", "new Box"]

    def test_php_new_is_a_call_edge(self):
        """Issue #2013：PHP new 记成对简单类名的调用。"""
        source = "<?php\nfunction open() {\n    new Foo();\n    new \\Bar\\Baz(1);\n}\n"
        root, src = _parse_source(source, "php")
        _defs, calls = _walk_tree(root, src, "php")
        assert [call["name"] for call in calls] == ["Foo", "Baz"]

    def test_java_method_defs(self):
        source = (
            "public class Main {\n"
            "    public static void main(String[] args) {\n"
            "        foo();\n"
            "    }\n"
            "    private static void foo() {}\n"
            "}\n"
        )
        root, src = _parse_source(source, "java")
        defs, calls = _walk_tree(root, src, "java")
        assert len(defs) == 2
        names = {d["name"] for d in defs}
        assert names == {"main", "foo"}

    def test_go_function_defs(self):
        source = 'package main\n\nimport "fmt"\n\nfunc main() {\n\tfmt.Println("hi")\n}\n\nfunc helper() int { return 1 }\n'
        root, src = _parse_source(source, "go")
        defs, calls = _walk_tree(root, src, "go")
        assert len(defs) == 2
        names = {d["name"] for d in defs}
        assert "main" in names
        assert "helper" in names

    def test_go_function_result_binds_the_receiver(self):
        """Issue #2009：同一文件里，函数返回的值上的方法能绑到那个类型。"""
        source = (
            "package gin\n\n"
            "type Context struct{}\n"
            "type Engine struct{}\n\n"
            "func (c *Context) Next() {}\n\n"
            "func CreateTestContext() (c *Context, r *Engine) { return }\n\n"
            "func test() {\n"
            "\tc, _ := CreateTestContext()\n"
            "\tc.Next()\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        nxt = next(call for call in calls if call["name"] == "Next")
        assert nxt["receiver"] == "c"
        assert nxt["receiver_type"] == "Context"

    def test_go_missing_factory_keeps_the_function_name(self):
        """Issue #2029：工厂不在本文件时，边上留下函数名和返回值序号。"""
        source = (
            "package gin\n\n"
            "func test() {\n"
            "\tc, _ := CreateTestContext()\n"
            "\tc.Next()\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        nxt = next(call for call in calls if call["name"] == "Next")
        assert nxt.get("receiver_type") is None
        assert nxt["receiver_factory"] == "CreateTestContext"
        assert nxt["receiver_result_index"] == 0

    def test_go_func_literal_param_types_the_call(self):
        """Issue #2029：函数字面量的参数类型盖过外层工厂。"""
        source = (
            "package gin\n\n"
            "type Context struct{}\n"
            "func test() {\n"
            "\tc, _ := CreateTestContext()\n"
            "\t_ = func(c *Context) { c.Next() }\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        nxt = next(call for call in calls if call["name"] == "Next")
        assert nxt["receiver_type"] == "Context"
        assert "receiver_factory" not in nxt

    def test_go_local_declaration_hides_the_parameter_type(self):
        """Codex #2031：参数被局部声明挡住后，不再沿用参数类型。"""
        source = (
            "package gin\n\n"
            "type Context struct{}\n"
            "type Other struct{}\n"
            "func f(c *Context) {\n"
            "\tc := Other{}\n"
            "\tc.Next()\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        nxt = next(call for call in calls if call["name"] == "Next")
        assert nxt.get("receiver_type") is None
        assert "receiver_factory" not in nxt

    def test_go_blank_result_is_not_a_binding(self):
        """Issue #2009：空白标识符不是绑定。"""
        source = (
            "package gin\n\n"
            "type Context struct{}\n"
            "type Engine struct{}\n\n"
            "func (e *Engine) Run() {}\n\n"
            "func CreateTestContext() (c *Context, r *Engine) { return }\n\n"
            "func test() {\n"
            "\t_, r := CreateTestContext()\n"
            "\tr.Run()\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        run = next(call for call in calls if call["name"] == "Run")
        assert run["receiver_type"] == "Engine"

    def test_go_factory_rebind_replaces_the_method_receiver(self):
        """Issue #2009：重新绑定之后用工厂的返回类型，之前仍是方法接收者。"""
        source = (
            "package gin\n\n"
            "type Context struct{}\n"
            "type Engine struct{}\n\n"
            "func (c *Context) Next() {}\n"
            "func (e *Engine) Run() {}\n"
            "func CreateTestContext() (*Engine, *Context) { return }\n\n"
            "func (c *Context) Execute() {\n"
            "\tc.Next()\n"
            "\tc, _ := CreateTestContext()\n"
            "\tc.Run()\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        nxt = next(call for call in calls if call["name"] == "Next")
        run = next(call for call in calls if call["name"] == "Run")
        assert nxt["receiver_type"] == "Context"
        assert run["receiver_type"] == "Engine"

    def test_go_factory_binding_ends_with_its_block(self):
        """Codex #2025：块里的重新绑定不延伸到块后面。"""
        source = (
            "package p\n\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "func (a *A) Run() {}\n"
            "func (b *B) Run() {}\n"
            "func NewA() *A { return nil }\n"
            "func NewB() *B { return nil }\n"
            "func f() {\n"
            "\ta := NewA()\n"
            "\t{\n"
            "\t\ta := NewB()\n"
            "\t\ta.Run()\n"
            "\t}\n"
            "\ta.Run()\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        runs = [call["receiver_type"] for call in calls if call["name"] == "Run"]
        assert runs == ["B", "A"]

    def test_go_grouped_results_bind_each_name(self):
        """Codex #2025：`(a, b *Context)` 两个名字都是 Context。"""
        source = (
            "package p\n\n"
            "type Context struct{}\n"
            "func (c *Context) Next() {}\n"
            "func Create() (a, b *Context, err error) { return }\n"
            "func test() {\n"
            "\ta, b, err := Create()\n"
            "\ta.Next()\n"
            "\tb.Next()\n"
            "\t_ = err\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        nxt = [call["receiver_type"] for call in calls if call["name"] == "Next"]
        assert nxt == ["Context", "Context"]

    def test_go_parameter_shadow_hides_the_file_function(self):
        """Codex #2025：参数与文件级函数同名时，不用文件级返回类型。"""
        source = (
            "package p\n\n"
            "type Context struct{}\n"
            "func (c *Context) Next() {}\n"
            "func Create() *Context { return nil }\n"
            "func g(Create func() *Engine) {\n"
            "\tc := Create()\n"
            "\tc.Next()\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        nxt = next(call for call in calls if call["name"] == "Next")
        assert nxt.get("receiver_type") is None

    def test_go_local_value_shadow_hides_the_file_function(self):
        source = (
            "package p\n\n"
            "type Context struct{}\n"
            "func (c *Context) Next() {}\n"
            "func Create() *Context { return nil }\n"
            "func f() {\n"
            "\tCreate := func() *Engine { return nil }\n"
            "\tc := Create()\n"
            "\tc.Next()\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        nxt = next(call for call in calls if call["name"] == "Next")
        assert nxt.get("receiver_type") is None

    def test_go_method_defs_and_selector_calls(self):
        source = (
            "package main\n\n"
            "type Engine struct{}\n\n"
            "func (engine *Engine) ServeHTTP() {\n"
            "\tengine.handleHTTPRequest()\n"
            "}\n\n"
            "func (engine *Engine) handleHTTPRequest() {}\n"
        )
        root, src = _parse_source(source, "go")
        defs, calls = _walk_tree(root, src, "go")

        assert {d["name"] for d in defs} == {"ServeHTTP", "handleHTTPRequest"}
        assert len(calls) == 1
        call = calls[0]
        assert call["name"] == "handleHTTPRequest"
        assert call["full_name"] == "engine.handleHTTPRequest"
        assert call["line"] == 6
        assert call["col"] == 1
        assert call["receiver"] == "engine"
        # branch context is "unconditional" — the call is at the top level of ServeHTTP
        assert call.get("branch", {}).get("kind") == "unconditional"
        # Issue #1969：接收者参数 c/engine 的类型来自方法声明，全名仍是源码写法。
        assert call["receiver_type"] == "Engine"
        assert call["full_name"] == "engine.handleHTTPRequest"

    def test_go_shadowed_receiver_call_is_not_typed_as_the_method_receiver(self):
        # #1969 Codex P2：块里的 ``c := &Other{}`` 不能再带上 Command。
        source = (
            "package main\n\n"
            "type Command struct{}\n"
            "type Other struct{}\n\n"
            "func (c *Command) Execute() {\n"
            "\tc.ExecuteC()\n"
            "\t{\n"
            "\t\tc := &Other{}\n"
            "\t\tc.Run()\n"
            "\t}\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        run = next(call for call in calls if call["name"] == "Run")
        assert run.get("receiver_type") is None

    def test_go_receiver_call_before_shadow_keeps_the_method_type(self):
        # #1969：阴影之前的 ``c.ExecuteC()`` 仍然是 Command。
        source = (
            "package main\n\n"
            "type Command struct{}\n"
            "type Other struct{}\n\n"
            "func (c *Command) Execute() {\n"
            "\tc.ExecuteC()\n"
            "\t{\n"
            "\t\tc := &Other{}\n"
            "\t\tc.Run()\n"
            "\t}\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        execute_c = next(call for call in calls if call["name"] == "ExecuteC")
        assert execute_c["receiver_type"] == "Command"

    def test_go_function_literal_parameter_does_not_keep_the_outer_receiver_type(self):
        # #1969 Codex P2：函数字面量的同名参数不是外层接收者。
        source = (
            "package main\n\n"
            "type Command struct{}\n"
            "type Other struct{}\n\n"
            "func (c *Command) Execute() {\n"
            "\tf := func(c *Other) { c.Run() }\n"
            "\t_ = f\n"
            "}\n"
        )
        root, src = _parse_source(source, "go")
        _, calls = _walk_tree(root, src, "go")
        run = next(call for call in calls if call["name"] == "Run")
        # #2029：字面量自己的参数类型生效，外层 Command 不沿用。
        assert run.get("receiver_type") == "Other"

    def test_go_method_receiver_type_extracted(self):
        source = (
            "package main\n\n"
            "type Engine struct{}\n\n"
            "func (e *Engine) ServeHTTP() {}\n"
            "func (e Engine) Handle() {}\n"
        )
        root, src = _parse_source(source, "go")
        defs, _ = _walk_tree(root, src, "go")
        serve = next(d for d in defs if d["name"] == "ServeHTTP")
        handle = next(d for d in defs if d["name"] == "Handle")
        assert serve["class"] == "Engine"
        assert handle["class"] == "Engine"

    def test_go_function_no_receiver(self):
        source = "package main\n\nfunc helper() int { return 1 }\n"
        root, src = _parse_source(source, "go")
        defs, _ = _walk_tree(root, src, "go")
        assert defs[0]["class"] is None

    def test_find_receiver_type_go_pointer(self):
        source = "package main\n\nfunc (e *Engine) Run() {}\n"
        root, src = _parse_source(source, "go")
        method_node = None
        for child in root.children:
            if child.type == "method_declaration":
                method_node = child
                break
        assert method_node is not None
        assert _find_receiver_type_go(method_node) == "Engine"

    def test_find_receiver_type_go_generic_pointer(self):
        source = "package main\n\ntype Stack[T any] struct{}\n\nfunc (s *Stack[T]) Push() {}\n"
        root, src = _parse_source(source, "go")
        method_node = next(c for c in root.children if c.type == "method_declaration")
        assert _find_receiver_type_go(method_node) == "Stack"

    def test_find_receiver_type_go_generic_multiline_pointer(self):
        source = (
            "package main\n\n"
            "type Stack[T any] struct{}\n\n"
            "func (s *Stack[\n"
            "    T,\n"
            "]) Clear() {}\n"
        )
        root, src = _parse_source(source, "go")
        method_node = next(c for c in root.children if c.type == "method_declaration")
        assert _find_receiver_type_go(method_node) == "Stack"

    def test_find_receiver_type_go_value_receiver(self):
        source = "package main\n\nfunc (e Engine) Run() {}\n"
        root, src = _parse_source(source, "go")
        method_node = next(c for c in root.children if c.type == "method_declaration")
        assert _find_receiver_type_go(method_node) == "Engine"

    def test_find_receiver_type_go_unnamed_pointer_receiver(self):
        source = "package main\n\ntype Counter struct{}\n\nfunc (*Counter) Run() {}\n"
        root, src = _parse_source(source, "go")
        method_node = next(c for c in root.children if c.type == "method_declaration")
        assert _find_receiver_type_go(method_node) == "Counter"

    def test_find_receiver_type_go_none_for_non_method(self):
        assert _find_receiver_type_go(None) is None

    def test_find_receiver_type_go_wrong_node_type(self):
        source = "package main\n\nfunc helper() {}\n"
        root, src = _parse_source(source, "go")
        func_node = next(c for c in root.children if c.type == "function_declaration")
        assert _find_receiver_type_go(func_node) is None

    def test_c_function_defs(self):
        source = "int foo(void) { return 1; }\nint bar(void) { return foo(); }\n"
        root, src = _parse_source(source, "c")
        defs, calls = _walk_tree(root, src, "c")
        assert len(defs) == 2
        names = {d["name"] for d in defs}
        assert names == {"foo", "bar"}

    def test_c_calls(self):
        source = "int main(void) { return foo(); }\nint foo(void) { return 1; }\n"
        root, src = _parse_source(source, "c")
        defs, calls = _walk_tree(root, src, "c")
        assert len(calls) == 1
        assert calls[0]["name"] == "foo"

    def test_unsupported_language(self):
        source = "def foo():\n    pass\n"
        root, src = _parse_source(source, "python")
        defs, calls = _walk_tree(root, src, "brainfuck")
        assert defs == []
        assert calls == []

    def test_empty_source(self):
        source = "\n"
        root, src = _parse_source(source, "python")
        defs, calls = _walk_tree(root, src, "python")
        assert defs == []
        assert calls == []


def test_go_cross_file_factory_resolves_next(tmp_path: Path) -> None:
    """Issue #2029：另一个文件的 CreateTestContext 返回值上的 Next 能解析到定义。"""
    from tree_sitter_analyzer.ast_cache import ASTCache

    project = tmp_path / "gin"
    project.mkdir()
    (project / "context.go").write_text(
        "package gin\n\ntype Context struct{}\n\nfunc (c *Context) Next() {}\n",
        encoding="utf-8",
    )
    (project / "helpers.go").write_text(
        "package gin\n\nfunc CreateTestContext() (c *Context, err error) { return }\n",
        encoding="utf-8",
    )
    (project / "context_test.go").write_text(
        "package gin\n\nfunc TestNext() {\n\tc, _ := CreateTestContext()\n\tc.Next()\n}\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(project))
    try:
        cache.index_project(max_files=10)
        conn = cache.get_conn()
        row = conn.execute(
            "SELECT callee_resolution, callee_resolved_file FROM edges "
            "WHERE kind = 'calls' AND callee_name = 'Next'"
        ).fetchone()
        assert row is not None
        assert row["callee_resolution"] == "project"
        assert row["callee_resolved_file"] == "context.go"
    finally:
        cache.close()


def test_go_external_test_package_does_not_hide_next(tmp_path: Path) -> None:
    """Codex #2031：同目录的 gin_test 不是 gin，不能让 gin 里的 Next 失去调用者。"""
    from tree_sitter_analyzer.ast_cache import ASTCache

    project = tmp_path / "gin"
    project.mkdir()
    (project / "context.go").write_text(
        "package gin\n\ntype Context struct{}\n\nfunc (c *Context) Next() {}\n",
        encoding="utf-8",
    )
    (project / "helpers.go").write_text(
        "package gin\n\nfunc CreateTestContext() (c *Context, err error) { return }\n",
        encoding="utf-8",
    )
    (project / "context_test.go").write_text(
        "package gin\n\nfunc TestNext() {\n\tc, _ := CreateTestContext()\n\tc.Next()\n}\n",
        encoding="utf-8",
    )
    (project / "external_test.go").write_text(
        "package gin_test\n\ntype Context struct{}\n\n"
        "func (c *Context) Next() {}\n"
        "func CreateTestContext() (c *Context, err error) { return }\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(project))
    try:
        cache.index_project(max_files=10)
        row = cache.get_conn().execute(
            "SELECT callee_resolution, callee_resolved_file FROM edges "
            "WHERE kind = 'calls' AND callee_name = 'Next' AND caller_name = 'TestNext'"
        ).fetchone()
        assert row is not None
        assert row["callee_resolution"] == "project"
        assert row["callee_resolved_file"] == "context.go"
    finally:
        cache.close()


def test_go_method_does_not_supply_a_bare_factory_result(tmp_path: Path) -> None:
    """Codex #2031：同名方法不是裸函数调用的返回类型。"""
    from tree_sitter_analyzer.ast_cache import ASTCache

    project = tmp_path / "pkg"
    project.mkdir()
    (project / "context.go").write_text(
        "package p\n\ntype Context struct{}\n\nfunc (c *Context) Next() {}\n",
        encoding="utf-8",
    )
    (project / "helpers.go").write_text(
        "package p\n\nfunc Create() *Context { return nil }\n"
        "type Builder struct{}\nfunc (b *Builder) Create() *Builder { return b }\n",
        encoding="utf-8",
    )
    (project / "use.go").write_text(
        "package p\n\nfunc Use() {\n\tc := Create()\n\tc.Next()\n}\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(project))
    try:
        cache.index_project(max_files=10)
        row = cache.get_conn().execute(
            "SELECT callee_resolution, callee_resolved_file FROM edges "
            "WHERE kind = 'calls' AND callee_name = 'Next' AND caller_name = 'Use'"
        ).fetchone()
        assert row is not None
        assert row["callee_resolution"] == "project"
        assert row["callee_resolved_file"] == "context.go"
    finally:
        cache.close()


def test_go_factory_return_change_rebinds_next(tmp_path: Path) -> None:
    """Codex #2031：工厂返回类型变了之后，已解析的 Next 边要跟着变。"""
    from tree_sitter_analyzer.ast_cache import ASTCache

    project = tmp_path / "pkg"
    project.mkdir()
    (project / "types.go").write_text(
        "package p\n\ntype Context struct{}\n\nfunc (c *Context) Next() {}\n"
        "type Other struct{}\n\nfunc (o *Other) Next() {}\n",
        encoding="utf-8",
    )
    (project / "helpers.go").write_text(
        "package p\n\nfunc Create() *Context { return nil }\n",
        encoding="utf-8",
    )
    (project / "use.go").write_text(
        "package p\n\nfunc Use() {\n\tc := Create()\n\tc.Next()\n}\n",
        encoding="utf-8",
    )
    cache = ASTCache(str(project))
    try:
        cache.index_project(max_files=10)
        (project / "helpers.go").write_text(
            "package p\n\nfunc Create() *Other { return nil }\n",
            encoding="utf-8",
        )
        from tree_sitter_analyzer.incremental_sync import IncrementalSync

        IncrementalSync(cache).sync(max_files=10)
        row = cache.get_conn().execute(
            "SELECT s.line FROM edges e "
            "JOIN ast_symbol_rows s ON s.id = e.callee_symbol_id "
            "WHERE e.kind = 'calls' AND e.callee_name = 'Next' AND e.caller_name = 'Use'"
        ).fetchone()
        assert row is not None
        assert row["line"] == 8
    finally:
        cache.close()
