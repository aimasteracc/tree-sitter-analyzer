"""22 种语言的手写夹具。

导航语言共用一条调用链，方便对照：

    main/Main 调用 alpha 与 metric
    alpha 调用 beta 与 helper
    beta、metric、Holder.same（或 C 的 static same）调用 helper
    use_box 通过接收者调用 same（动态）
    unused 与 测量（若该语言能写下这个标识符）没有调用者
    app 文件里的 caller 跨文件调用 alpha

标注是函数名集合，由 oracle 再扫一遍源码锁定，避免手写行号漂移。
"""

from __future__ import annotations

from multilang_eval.fixture_bodies import _method_call, _methods, _use_box_params

UNICODE = "测量"

# dead_code_entries._KNOWN_ENTRY_PATTERNS 里认 main/Main 的语言。
# C# 的入口名是 Main，其余是 main。这里不导入分析器，避免夹具依赖产品代码。
ENTRY_FUNCTION = {
    "python": "main",
    "javascript": "main",
    "typescript": "main",
    "java": "main",
    "go": "main",
    "c": "main",
    "cpp": "main",
    "rust": "main",
    "csharp": "Main",
    "kotlin": "main",
    "swift": "main",
}


def _py(name: str, body: str, params: str = "x") -> str:
    lines = "\n".join(f"    {line}" for line in body.splitlines())
    return f"def {name}({params}):\n{lines}\n"


def _ruby(name: str, body: str, params: str = "x") -> str:
    lines = "\n".join(f"  {line}" for line in body.splitlines())
    args = f"({params})" if params else ""
    return f"def {name}{args}\n{lines}\nend\n"


def _bash(name: str, body: str) -> str:
    lines = "\n".join(f"    {line}" for line in body.splitlines())
    return f"{name}() {{\n{lines}\n}}\n"


def _lua(name: str, body: str, params: str = "x") -> str:
    lines = "\n".join(f"    {line}" for line in body.splitlines())
    return f"local function {name}({params})\n{lines}\nend\n"


def _brace(language: str, name: str, body: str, params: str) -> str:
    lines = "\n".join(f"    {line}" for line in body.splitlines())
    if language == "go":
        return f"func {name}({params}) int {{\n{lines}\n}}\n"
    if language == "rust":
        return f"fn {name}({params}) -> i32 {{\n{lines}\n}}\n"
    if language == "php":
        return f"function {name}({params}): int {{\n{lines}\n}}\n"
    if language == "kotlin":
        return f"fun {name}({params}): Int {{\n{lines}\n}}\n"
    if language == "scala":
        return f"def {name}({params}): Int = {{\n{lines}\n}}\n"
    if language == "swift":
        return f"func {name}({params}) -> Int {{\n{lines}\n}}\n"
    if language in {"javascript", "typescript"}:
        ret = ": number" if language == "typescript" else ""
        return f"function {name}({params}){ret} {{\n{lines}\n}}\n"
    if language == "java":
        return f"public static int {name}({params}) {{\n{lines}\n}}\n"
    if language == "csharp":
        return f"public static int {name}({params}) {{\n{lines}\n}}\n"
    if language in {"c", "cpp"}:
        return f"int {name}({params}) {{\n{lines}\n}}\n"
    raise KeyError(language)


def _params(language: str, entry: bool = False) -> str:
    if language == "go":
        return "" if entry else "x int"
    if language == "rust":
        return "" if entry else "x: i32"
    if language == "kotlin":
        return "" if entry else "x: Int"
    if language == "scala":
        return "" if entry else "x: Int"
    if language == "swift":
        return "" if entry else "_ x: Int"
    if language == "typescript":
        return "" if entry else "x: number"
    if language in {"java", "csharp", "c", "cpp"}:
        if entry and language == "c":
            return "void"
        if entry and language == "cpp":
            return "void"
        if entry:
            return ""
        return "int x"
    if language == "php":
        return "" if entry else "int $x"
    return "" if entry else "x"


def _call(language: str, name: str, arg: str) -> str:
    if language == "bash":
        return f"{name} {arg}"
    if language == "php":
        return f"return {name}({arg});"
    if language == "rust":
        return f"return {name}({arg});"
    if language in {"python", "ruby", "lua", "go", "kotlin", "scala", "swift"}:
        return f"return {name}({arg})"
    return f"return {name}({arg});"


def _statement(language: str, name: str, arg: str) -> str:
    """函数体里靠前的调用。Lua 只允许 return 出现在最后一条语句。"""
    if language == "lua":
        return f"{name}({arg})"
    return _call(language, name, arg)


def _arg(language: str, value: str) -> str:
    if language == "php":
        return value
    if language == "bash":
        return value
    return value


def _lib_body(language: str, *, methods: bool, unicode: bool, entry: str) -> str:
    p = _params(language)
    ep = _params(language, entry=True)
    blocks = [
        _emit(language, "helper", _ret_const(language, "x + 1"), p),
        _emit(language, "beta", _call(language, "helper", "x"), p),
        _emit(
            language,
            "alpha",
            _statement(language, "beta", "x") + "\n" + _call(language, "helper", "x"),
            p,
        ),
        _emit(language, "unused", _ret_const(language, "x"), p),
        _emit(language, "metric", _call(language, "helper", "1"), p),
    ]
    if methods:
        blocks.append(_methods(language))
        blocks.append(
            _emit(
                language,
                "use_box",
                _method_call(language),
                _use_box_params(language),
            )
        )
    elif language == "c":
        blocks.append("static int same(void) {\n    return helper(1);\n}\n")
    if unicode:
        blocks.append(_emit(language, UNICODE, _call(language, "helper", _value(language, "1")), p))
    if language == "go":
        # Go 的 main 不能带返回值；调用写成语句，避免 func main() int。
        blocks.append("func main() {\n    alpha(1)\n    metric(2)\n}\n")
    elif language == "rust":
        blocks.append("fn main() {\n    let _ = alpha(1);\n    let _ = metric(2);\n}\n")
    else:
        blocks.append(
            _emit(
                language,
                entry,
                _statement(language, "alpha", "1") + "\n" + _call(language, "metric", "2"),
                ep,
            )
        )
    needle = f"NEEDLE_{language.upper()}"
    return _wrap(language, "\n".join(blocks), needle, lib=True)


def _app_body(language: str) -> str:
    p = _params(language, entry=True)
    call = _call(language, "alpha", _value(language, "1"))
    if language == "java":
        call = "return Lib.alpha(1);"
    elif language == "csharp":
        call = "return Lib.alpha(1);"
    text = _emit(language, "caller", call, p)
    if language == "c":
        text += "\nstatic int same(void) {\n    return 0;\n}\n\nstatic int use_same(void) {\n    return same();\n}\n"
    return _wrap(language, text, needle="", lib=False)


def _value(language: str, number: str) -> str:
    if language == "php":
        return number
    if language == "bash":
        return number
    return number


def _ret_const(language: str, expr: str) -> str:
    if language == "rust":
        return f"return {expr};"
    if language in {"python", "ruby", "lua", "go", "kotlin", "scala", "swift"}:
        return f"return {expr}"
    if language == "bash":
        return f'echo "{expr}"'
    return f"return {expr};"


def _emit(language: str, name: str, body: str, params: str) -> str:
    if language == "python":
        return _py(name, body, params or "")
    if language == "ruby":
        return _ruby(name, body, params)
    if language == "bash":
        return _bash(name, body)
    if language == "lua":
        return _lua(name, body, params or "")
    return _brace(language, name, body, params)


def _wrap(language: str, body: str, needle: str, *, lib: bool) -> str:
    note = f"NEEDLE_{language.upper()}" if needle else ""
    if language == "python":
        header = f'"""{note}"""\n\n' if note else ""
        return header + body
    if language == "ruby":
        header = f"# {note}\n" if note else ""
        return header + body
    if language == "bash":
        header = "#!/usr/bin/env bash\n" + (f"# {note}\n" if note else "")
        return header + body
    if language == "lua":
        header = f"-- {note}\n" if note else ""
        return header + body
    if language == "php":
        header = "<?php\n" + (f"// {note}\n" if note else "")
        return header + body
    if language == "go":
        header = "package main\n\n" + (f"// {note}\n" if note else "")
        return header + body
    if language == "java":
        header = "package demo;\n\n" + (f"// {note}\n" if note else "")
        klass = "Lib" if lib else "App"
        return header + f"public class {klass} {{\n{body}}}\n"
    if language == "csharp":
        header = "namespace Demo;\n\n" + (f"// {note}\n" if note else "")
        klass = "Lib" if lib else "App"
        return header + f"public class {klass} {{\n{body}}}\n"
    if language == "scala":
        header = "package demo\n\n" + (f"// {note}\n" if note else "")
        obj = "Lib" if lib else "App"
        return header + f"object {obj} {{\n{body}}}\n"
    if language == "kotlin" and not lib:
        header = "package demo\n\n"
        return header + f"object App {{\n{body}}}\n"
    if language == "kotlin" and lib:
        header = "package demo\n\n" + (f"// {note}\n" if note else "")
        return header + body
    if language in {"javascript", "typescript", "c", "cpp", "rust", "swift"}:
        header = f"// {note}\n" if note else ""
        return header + body
    return body


_METHOD_LANGS = {
    "python",
    "ruby",
    "javascript",
    "typescript",
    "java",
    "csharp",
    "cpp",
    "go",
    "rust",
    "kotlin",
    "scala",
    "swift",
    "php",
}
_UNICODE_LANGS = _METHOD_LANGS | {"lua", "c"}
# C 的标识符在语法上通常不接受非 ASCII，预检失败就从结果里记 parse_error。
# lua 同理。先放进源码，预检会给出结论。


def _direct(language: str, *, methods: bool, unicode: bool, entry: str) -> dict[str, list[str]]:
    helper = ["alpha", "beta", "metric"]
    if methods or language == "c":
        helper.append("same")
    if unicode:
        helper.append(UNICODE)
    # use_box 在同一文件里写了 same(...)；C 的 use_same 调用的是另一个文件里的 static same。
    same = ["use_box"] if methods else []
    return {
        "helper": sorted(helper),
        "beta": ["alpha"],
        "alpha": sorted({entry, "caller"}),
        "metric": [entry],
        "unused": [],
        "same": same,
    }


def navigation_specs() -> dict[str, dict[str, object]]:
    """每种导航语言一份夹具与直接调用标注。"""
    specs: dict[str, dict[str, object]] = {}
    languages = [
        "python",
        "javascript",
        "typescript",
        "java",
        "csharp",
        "go",
        "rust",
        "c",
        "cpp",
        "php",
        "ruby",
        "kotlin",
        "swift",
        "scala",
        "bash",
        "lua",
    ]
    for language in languages:
        methods = language in _METHOD_LANGS
        unicode = language in _UNICODE_LANGS and language not in {"c", "cpp", "bash"}
        entry = ENTRY_FUNCTION.get(language, "main")
        lib = _lib_body(language, methods=methods, unicode=unicode, entry=entry)
        app = _app_body(language)
        specs[language] = {
            "files": {"lib": lib, "app": app},
            "direct": _direct(language, methods=methods, unicode=unicode, entry=entry),
            "dynamic_caller": {"same": "use_box"} if methods else {},
            "decoy_false_caller": {"same": "use_same"} if language == "c" else {},
            "unicode_symbol": UNICODE if unicode else None,
            "entry_function": entry if language in ENTRY_FUNCTION else None,
            "needle": f"NEEDLE_{language.upper()}",
            "navigation": True,
        }
    return specs


def markup_specs() -> dict[str, dict[str, object]]:
    """数据/标记语言：没有调用图也可检查结构、搜索和「不要假装有调用者」。"""
    return {
        "html": {
            "files": {
                "page": "<!DOCTYPE html>\n<html><body>\n<h1 id=\"title\">NEEDLE_HTML</h1>\n<p class=\"unused\">spare</p>\n</body></html>\n",
            },
            "needle": "NEEDLE_HTML",
            "symbols": ["title"],
            "navigation": False,
        },
        "css": {
            "files": {
                "site": "/* NEEDLE_CSS */\n.title { color: #111111; }\n.unused { color: #222222; }\n",
            },
            "needle": "NEEDLE_CSS",
            "symbols": ["title", "unused"],
            "navigation": False,
        },
        "json": {
            "files": {
                "data": '{\n  "needle": "NEEDLE_JSON",\n  "helper": {"beta": 1},\n  "unused": false\n}\n',
            },
            "needle": "NEEDLE_JSON",
            "symbols": ["helper", "unused"],
            "navigation": False,
        },
        "yaml": {
            "files": {
                "data": "needle: NEEDLE_YAML\nhelper:\n  beta: 1\nunused: false\n",
            },
            "needle": "NEEDLE_YAML",
            "symbols": ["helper", "unused"],
            "navigation": False,
        },
        "markdown": {
            "files": {
                "doc": "# Helper\n\nNEEDLE_MARKDOWN\n\n## Unused\n\nspare\n",
            },
            "needle": "NEEDLE_MARKDOWN",
            "symbols": ["Helper", "Unused"],
            "navigation": False,
        },
        "sql": {
            "files": {
                "schema": (
                    "-- NEEDLE_SQL\n"
                    "CREATE TABLE orders (\n  id INTEGER PRIMARY KEY,\n  total INTEGER\n);\n"
                    "CREATE VIEW order_totals AS SELECT id, total FROM orders;\n"
                    "CREATE TABLE unused_audit (\n  id INTEGER\n);\n"
                ),
            },
            "needle": "NEEDLE_SQL",
            "symbols": ["orders", "order_totals", "unused_audit"],
            "navigation": False,
        },
    }


def all_specs() -> dict[str, dict[str, object]]:
    """导航夹具与标记夹具合并。键是插件语言名。"""
    merged = navigation_specs()
    merged.update(markup_specs())
    return merged
