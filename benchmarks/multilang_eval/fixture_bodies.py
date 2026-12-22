"""各语言的方法体。和夹具拼装分开，避免单文件超过 500 行。"""

from __future__ import annotations


def _methods(language: str) -> str:
    from multilang_eval.fixture_specs import _call, _value

    call = _call(language, "helper", _value(language, "1"))
    if language == "python":
        return (
            "class Holder:\n"
            "    def same(self):\n"
            f"        {call}\n\n"
            "class Other:\n"
            "    def same(self):\n"
            "        return 0\n"
        )
    if language == "ruby":
        return (
            "class Holder\n"
            "  def same\n"
            f"    {call}\n"
            "  end\n"
            "end\n"
            "class Other\n"
            "  def same\n"
            "    0\n"
            "  end\n"
            "end\n"
        )
    if language == "rust":
        return (
            "struct Holder;\n"
            "impl Holder {\n"
            "    fn same(&self) -> i32 {\n"
            f"        {call}\n"
            "    }\n"
            "}\n"
            "struct Other;\n"
            "impl Other {\n"
            "    fn same(&self) -> i32 {\n"
            "        0\n"
            "    }\n"
            "}\n"
        )
    if language == "go":
        return (
            "type holder struct{}\n\n"
            "func (h holder) same() int {\n"
            f"    {call}\n"
            "}\n\n"
            "type other struct{}\n\n"
            "func (o other) same() int {\n"
            "    return 0\n"
            "}\n"
        )
    if language == "scala":
        return (
            "class Holder {\n"
            "  def same(): Int = {\n"
            f"    {call}\n"
            "  }\n"
            "}\n"
            "class Other {\n"
            "  def same(): Int = {\n"
            "    0\n"
            "  }\n"
            "}\n"
        )
    if language == "kotlin":
        return (
            "class Holder {\n"
            "    fun same(): Int {\n"
            f"        {call}\n"
            "    }\n"
            "}\n"
            "class Other {\n"
            "    fun same(): Int {\n"
            "        return 0\n"
            "    }\n"
            "}\n"
        )
    if language == "swift":
        return (
            "class Holder {\n"
            "    func same() -> Int {\n"
            f"        {call}\n"
            "    }\n"
            "}\n"
            "class Other {\n"
            "    func same() -> Int {\n"
            "        return 0\n"
            "    }\n"
            "}\n"
        )
    if language == "java":
        return (
            "public static class Holder {\n"
            "    public int same() {\n"
            f"        {call}\n"
            "    }\n"
            "}\n"
            "public static class Other {\n"
            "    public int same() {\n"
            "        return 0;\n"
            "    }\n"
            "}\n"
        )
    if language == "csharp":
        return (
            "public class Holder {\n"
            "    public int same() {\n"
            f"        {call}\n"
            "    }\n"
            "}\n"
            "public class Other {\n"
            "    public int same() {\n"
            "        return 0;\n"
            "    }\n"
            "}\n"
        )
    if language == "php":
        return (
            "class Holder {\n"
            "    public function same(): int {\n"
            f"        {call}\n"
            "    }\n"
            "}\n"
            "class Other {\n"
            "    public function same(): int {\n"
            "        return 0;\n"
            "    }\n"
            "}\n"
        )
    if language == "cpp":
        return (
            "class Holder {\n"
            "public:\n"
            "    int same() {\n"
            f"        {call}\n"
            "    }\n"
            "};\n"
            "class Other {\n"
            "public:\n"
            "    int same() {\n"
            "        return 0;\n"
            "    }\n"
            "};\n"
        )
    if language in {"javascript", "typescript"}:
        ret = ": number" if language == "typescript" else ""
        return (
            "class Holder {\n"
            f"    same(){ret} {{\n"
            f"        {call}\n"
            "    }\n"
            "}\n"
            "class Other {\n"
            f"    same(){ret} {{\n"
            "        return 0;\n"
            "    }\n"
            "}\n"
        )
    return ""


def _method_call(language: str) -> str:
    if language == "php":
        return "return $box->same();"
    if language == "rust":
        return "return box.same();"
    if language in {"python", "ruby", "lua", "go", "kotlin", "scala", "swift"}:
        return "return box.same()"
    return "return box.same();"


def _use_box_params(language: str) -> str:
    if language == "go":
        return "box holder"
    if language == "rust":
        return "box: &Holder"
    if language == "kotlin":
        return "box: Holder"
    if language == "scala":
        return "box: Holder"
    if language == "swift":
        return "_ box: Holder"
    if language == "typescript":
        return "box: Holder"
    if language in {"java", "csharp", "cpp"}:
        return "Holder box"
    if language == "php":
        return "Holder $box"
    return "box"


