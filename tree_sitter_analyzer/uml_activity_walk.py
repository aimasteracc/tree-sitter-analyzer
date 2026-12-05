"""控制流遍历用显式栈。if、循环、try 和块不再互相调用。"""

from __future__ import annotations

from typing import Any

from .uml_activity import ActivityCFG, CFGEdge, CFGNode, _condition_text, _node_text


def _nodes(box: list[Any]) -> list[CFGNode]:
    result = box[0]
    assert isinstance(result, list)
    return result


class _CFGWalker:
    """Stateful walker that builds a CFG from a tree-sitter function body."""

    def __init__(self, function_name: str, max_nodes: int) -> None:
        self._function_name = function_name
        self._max_nodes = max_nodes
        self._nodes: list[CFGNode] = []
        self._edges: list[CFGEdge] = []
        self._counter = 0
        self._truncated = False
        # Maps source node_id → label to apply on the NEXT edge from that node.
        # Used to attach |True|/|False| labels from condition nodes: set before
        # walking a branch and consumed on the first _add_edge from that node.
        self._pending_edge_label: dict[str, str] = {}

    def _new_id(self, kind: str) -> str:
        self._counter += 1
        return f"{kind}_{self._counter}"

    def _add_node(self, label: str, kind: str) -> CFGNode | None:
        if len(self._nodes) >= self._max_nodes:
            self._truncated = True
            return None
        node = CFGNode(
            node_id=self._new_id(kind),
            label=label,
            kind=kind,
        )
        self._nodes.append(node)
        return node

    def _add_edge(self, source: CFGNode, target: CFGNode, label: str = "") -> None:
        # Consume any pending label for this source node (set by _handle_if for
        # True/False branch tagging) when no explicit label is provided.
        if not label:
            label = self._pending_edge_label.pop(source.node_id, "")
        self._edges.append(CFGEdge(source.node_id, target.node_id, label))

    def build(self, func_node: Any) -> ActivityCFG:
        """Walk function body and build the CFG. Returns ActivityCFG."""
        entry = self._add_node(self._function_name, "entry")
        if entry is None:
            return ActivityCFG(truncated=True)

        # Walk the body — body is typically a "block" child
        body_node = None
        for child in func_node.children:
            if child.type in ("block", "body"):
                body_node = child
                break
        if body_node is None:
            # No block found (e.g. single-line function): walk direct children
            body_node = func_node

        last_nodes = self._walk_body(body_node, [entry])

        # Implicit exit if any paths fall off the end
        if last_nodes:
            # Only add exit if not all paths end in a return/raise
            non_terminal = [n for n in last_nodes if n.kind not in ("return", "raise")]
            if non_terminal:
                exit_node = self._add_node("exit", "exit")
                if exit_node is not None:
                    for pred in non_terminal:
                        self._add_edge(pred, exit_node)

        return ActivityCFG(
            nodes=self._nodes,
            edges=self._edges,
            truncated=self._truncated,
        )

    def _walk_body(self, body_node: Any, incoming: list[CFGNode]) -> list[CFGNode]:
        """用显式栈走语句。返回块末尾仍活着的节点。"""
        box: list[Any] = [None]
        children = list(getattr(body_node, "children", ()))
        self._drive([("body", children, 0, list(incoming), box)])
        return _nodes(box)

    def _handle_statement(
        self, node: Any, incoming: list[CFGNode]
    ) -> list[CFGNode] | None:
        """处理一个节点。返回新的活节点；跳过时返回 None。"""
        box: list[Any] = [None]
        self._drive([("stmt", node, incoming, box)])
        result = box[0]
        assert result is None or isinstance(result, list)
        return result

    def _handle_if(self, node: Any, incoming: list[CFGNode]) -> list[CFGNode]:
        """用显式栈走 if / elif / else。"""
        box: list[Any] = [None]
        self._drive([("if", node, incoming, box)])
        return _nodes(box)

    def _handle_loop(
        self, node: Any, incoming: list[CFGNode], _kind: str
    ) -> list[CFGNode]:
        """用显式栈走循环体。节点类型已经在 node.type 上。"""
        box: list[Any] = [None]
        self._drive([("loop", node, incoming, box)])
        return _nodes(box)

    def _handle_try(self, node: Any, incoming: list[CFGNode]) -> list[CFGNode]:
        """用显式栈走 try 和 except。"""
        box: list[Any] = [None]
        self._drive([("try", node, incoming, box)])
        return _nodes(box)

    def _drive(self, stack: list[tuple[Any, ...]]) -> None:
        """if、循环、try 和块互相下降。结果写进每帧自带的盒子。"""
        while stack:
            frame = stack.pop()
            kind = frame[0]
            if kind == "body":
                self._step_body(stack, frame)
            elif kind == "body_next":
                self._step_body_next(stack, frame)
            elif kind == "stmt":
                self._step_stmt(stack, frame)
            elif kind == "if":
                self._step_if(stack, frame)
            elif kind == "if_rest":
                self._step_if_rest(stack, frame)
            elif kind == "loop":
                self._step_loop(stack, frame)
            elif kind == "label":
                for pred in frame[1]:
                    self._pending_edge_label[pred.node_id] = frame[2]
            elif kind == "loop_done":
                frame[1][0] = [frame[2]]
            elif kind == "try":
                self._step_try(stack, frame)
            elif kind == "try_child":
                self._step_try_child(stack, frame)
            elif kind == "after_extend":
                frame[1].extend(frame[2][0])

    def _step_body(self, stack: list[tuple[Any, ...]], frame: tuple[Any, ...]) -> None:
        _, children, index, current, box = frame
        if self._truncated or index >= len(children):
            box[0] = current
            return
        stmt_box: list[Any] = [None]
        stack.append(("body_next", children, index, current, box, stmt_box))
        stack.append(("stmt", children[index], current, stmt_box))

    def _step_body_next(
        self, stack: list[tuple[Any, ...]], frame: tuple[Any, ...]
    ) -> None:
        _, children, index, current, box, stmt_box = frame
        updated = stmt_box[0]
        if updated is not None:
            current = updated
        stack.append(("body", children, index + 1, current, box))

    def _step_stmt(self, stack: list[tuple[Any, ...]], frame: tuple[Any, ...]) -> None:
        _, node, incoming, box = frame
        kind = node.type
        if kind == "if_statement":
            stack.append(("if", node, incoming, box))
            return
        if kind in ("for_statement", "while_statement"):
            stack.append(("loop", node, incoming, box))
            return
        if kind == "try_statement":
            stack.append(("try", node, incoming, box))
            return
        if kind == "return_statement":
            ret = self._add_node(_node_text(node, 20), "return")
            if ret is not None:
                for pred in incoming:
                    self._add_edge(pred, ret)
            box[0] = []
            return
        if kind == "raise_statement":
            raise_node = self._add_node(_node_text(node, 20), "raise")
            if raise_node is not None:
                for pred in incoming:
                    self._add_edge(pred, raise_node)
            box[0] = []
            return
        box[0] = None

    def _step_if(self, stack: list[tuple[Any, ...]], frame: tuple[Any, ...]) -> None:
        _, node, incoming, box = frame
        cond = self._add_node(_condition_text(node), "condition")
        if cond is None:
            box[0] = incoming
            return
        for pred in incoming:
            self._add_edge(pred, cond)
        children = list(node.children)
        index = 0
        while index < len(children) and children[index].type != "block":
            index += 1
        true_live: list[CFGNode] = []
        false_live: list[CFGNode] = [cond]
        if index < len(children):
            self._pending_edge_label[cond.node_id] = "True"
            body_box: list[Any] = [None]
            stack.append(
                (
                    "if_rest",
                    children,
                    index + 1,
                    true_live,
                    false_live,
                    box,
                    body_box,
                    True,
                )
            )
            stack.append(("body", list(children[index].children), 0, [cond], body_box))
            return
        stack.append(("if_rest", children, index, true_live, false_live, box, None, False))

    def _step_if_rest(self, stack: list[tuple[Any, ...]], frame: tuple[Any, ...]) -> None:
        _, children, index, true_live, false_live, box, body_box, take_body = frame
        if take_body:
            true_live = list(body_box[0])
        while index < len(children):
            child = children[index]
            if child.type == "elif_clause":
                elif_node = self._add_node(_condition_text(child), "condition")
                if elif_node is not None:
                    for pred in false_live:
                        self._add_edge(pred, elif_node, "False")
                    blocks = [
                        sub for sub in child.children if sub.type == "block"
                    ]
                    if blocks:
                        self._schedule_clause_blocks(
                            stack,
                            blocks,
                            [elif_node],
                            "True",
                            children,
                            index + 1,
                            true_live,
                            [elif_node],
                            box,
                        )
                        return
                    false_live = [elif_node]
                index += 1
                continue
            if child.type == "else_clause":
                blocks = [sub for sub in child.children if sub.type == "block"]
                if blocks:
                    self._schedule_clause_blocks(
                        stack,
                        blocks,
                        false_live,
                        "False",
                        children,
                        index + 1,
                        true_live,
                        [],
                        box,
                    )
                    return
            index += 1
        for pred in false_live:
            if pred.kind == "condition":
                self._pending_edge_label[pred.node_id] = "False"
        box[0] = true_live + false_live

    def _schedule_clause_blocks(
        self,
        stack: list[tuple[Any, ...]],
        blocks: list[Any],
        incoming: list[CFGNode],
        label: str,
        children: list[Any],
        next_index: int,
        true_live: list[CFGNode],
        false_after: list[CFGNode],
        box: list[Any],
    ) -> None:
        """从左到右走若干个块，走完再回到 if 的剩余子节点。"""
        incoming_now = list(incoming)
        planned: list[tuple[Any, ...]] = []
        for block in blocks:
            preds = list(incoming_now)
            body_box: list[Any] = [None]
            planned.append(("label", preds, label))
            planned.append(("body", list(block.children), 0, preds, body_box))
            planned.append(("after_extend", true_live, body_box))
            if label == "False":
                incoming_now = []
        stack.append(
            ("if_rest", children, next_index, true_live, false_after, box, None, False)
        )
        stack.extend(reversed(planned))

    def _step_loop(self, stack: list[tuple[Any, ...]], frame: tuple[Any, ...]) -> None:
        _, node, incoming, box = frame
        loop_node = self._add_node(_condition_text(node), "loop")
        if loop_node is None:
            box[0] = incoming
            return
        for pred in incoming:
            self._add_edge(pred, loop_node)
        for child in node.children:
            if child.type in ("block", "body"):
                body_box: list[Any] = [None]
                stack.append(("loop_done", box, loop_node))
                stack.append(("body", list(child.children), 0, [loop_node], body_box))
                return
        box[0] = [loop_node]

    def _step_try(self, stack: list[tuple[Any, ...]], frame: tuple[Any, ...]) -> None:
        _, node, incoming, box = frame
        try_node = self._add_node("try", "try")
        if try_node is None:
            box[0] = incoming
            return
        for pred in incoming:
            self._add_edge(pred, try_node)
        stack.append(
            (
                "try_child",
                list(node.children),
                0,
                try_node,
                [],
                False,
                box,
            )
        )

    def _step_try_child(
        self, stack: list[tuple[Any, ...]], frame: tuple[Any, ...]
    ) -> None:
        _, children, index, try_node, outgoing, branches, box = frame
        if index >= len(children):
            box[0] = outgoing if branches else [try_node]
            return
        child = children[index]
        if child.type == "block":
            body_box: list[Any] = [None]
            stack.append(
                ("try_child", children, index + 1, try_node, outgoing, True, box)
            )
            stack.append(("after_extend", outgoing, body_box))
            stack.append(("body", list(child.children), 0, [try_node], body_box))
            return
        if child.type == "except_clause":
            exc_text = ""
            for subchild in child.children:
                if subchild.type not in ("except", ":", "block"):
                    exc_text = _node_text(subchild, 30)
                    break
            exc_node = self._add_node(f"except {exc_text}".strip(), "except")
            if exc_node is not None:
                self._add_edge(try_node, exc_node)
                blocks = [sub for sub in child.children if sub.type == "block"]
                if blocks:
                    planned: list[tuple[Any, ...]] = []
                    for block in blocks:
                        body_box = [None]
                        planned.append(
                            ("body", list(block.children), 0, [exc_node], body_box)
                        )
                        planned.append(("after_extend", outgoing, body_box))
                    stack.append(
                        (
                            "try_child",
                            children,
                            index + 1,
                            try_node,
                            outgoing,
                            True,
                            box,
                        )
                    )
                    stack.extend(reversed(planned))
                    return
        stack.append(
            ("try_child", children, index + 1, try_node, outgoing, branches, box)
        )
