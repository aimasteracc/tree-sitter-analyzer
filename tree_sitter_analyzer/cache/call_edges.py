"""Call-edge derivation from parsed source trees."""

from __future__ import annotations

from typing import Any

_DefinitionSpan = tuple[str, int, int, int, int, int]


def extract_call_edges(
    tree: Any,
    source_code: str,
    language: str,
) -> list[dict[str, Any]]:
    """Return ordered call edges with innermost-function attribution."""
    if tree is None:
        return []
    from ..function_extraction import walk_tree

    definitions, calls = walk_tree(tree.root_node, source_code, language)
    spans = _definition_spans(definitions)
    edges = [_edge_for_call(call, spans) for call in calls]
    if language == "java":
        # 仅同行同名冲突组需要列号。首次出现的成员也必须标记，避免依赖遍历次序。
        first: dict[tuple[int, str], int] = {}
        for index, call in enumerate(calls):
            key = (call["line"], call["name"])
            previous = first.setdefault(key, index)
            if previous != index:
                edges[previous]["callee_column"] = calls[previous]["col"] + 1
                edges[index]["callee_column"] = call["col"] + 1
    return edges


def _definition_spans(definitions: list[dict[str, Any]]) -> list[_DefinitionSpan]:
    """Preserve every definition span, including duplicate method names."""
    # Keep every span: same-named methods in different classes must not collide.
    spans: list[_DefinitionSpan] = []
    for definition in definitions:
        start_line = definition["start_line"]
        start_col = definition.get("start_col", 0)
        end_line = definition.get("end_line", start_line)
        end_col = definition.get("end_col", 0)
        spans.append(
            (
                definition["name"],
                start_line,
                start_col,
                end_line,
                end_col,
                start_line,
            )
        )
    return spans


def _edge_for_call(
    call: dict[str, Any],
    spans: list[_DefinitionSpan],
) -> dict[str, Any]:
    """Build one edge using the smallest enclosing definition span."""
    call_line = call["line"]
    call_col = call.get("col", 0)
    caller_name = ""
    caller_line = 0
    best_span: tuple[int, int] | None = None
    for name, start_line, start_col, end_line, end_col, raw_start in spans:
        after_start = (call_line, call_col) >= (start_line, start_col)
        before_end = (call_line, call_col) <= (end_line, end_col)
        if not (after_start and before_end):
            continue
        line_span = end_line - start_line
        col_span = end_col - start_col if end_line == start_line else 0
        candidate_span = (line_span, col_span)
        if best_span is None or candidate_span < best_span:
            best_span = candidate_span
            caller_name = name
            caller_line = raw_start
    callee_name = call.get("name", "")
    edge = {
        "caller_name": caller_name,
        "caller_line": caller_line,
        "callee_name": callee_name,
        "callee_full": call.get("full_name", callee_name),
        "callee_line": call_line,
        # walk_tree 为每个调用写入分支上下文（包括 unconditional），无需再次猜测缺失。
        "branch": call["branch"],
    }
    hint = call.get("receiver_hint")
    if hint is not None:
        # RFC-0038：注解给出的接收者类型线索，随边写入 metadata。
        edge["receiver_hint"] = hint
    receiver_type = call.get("receiver_type")
    if isinstance(receiver_type, str) and receiver_type:
        # #1969：Go 接收者参数的静态类型，供同文件方法解析使用。
        edge["receiver_type"] = receiver_type
    factory = call.get("receiver_factory")
    if isinstance(factory, str) and factory:
        # #2029：同包其他文件的函数返回值，索引齐了再换成接收者类型。
        edge["receiver_factory"] = factory
        edge["receiver_result_index"] = int(call.get("receiver_result_index") or 0)
    constructed = call.get("constructed_type")
    if isinstance(constructed, str) and constructed:
        # #2030：C# new 的类型路径。带点的是限定名，不能按简单名绑项目类型。
        edge["constructed_type"] = constructed
    argument_count = call.get("argument_count")
    if isinstance(argument_count, int):
        edge["argument_count"] = argument_count
    scope = call.get("kotlin_scope")
    if scope is not None:
        # #1926：Kotlin 裸调用 / this 调用可用的隐式接收者，随边写入 metadata。
        edge["kotlin_scope"] = scope
    return edge
