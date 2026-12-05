"""Hyphae recursive-descent parser.

Grammar (mirrors mycelium RFC-0003, MVP subset)::

    SelectorList := Selector (',' Selector)*
    Selector     := SimpleSelector ((WS | '>' | '~') SimpleSelector)*
    SimpleSelector := Base Attribute* PseudoClass*
    Base         := HASH | DOT | STAR
    Attribute    := '[' IDENT '=' value ']'
    PseudoClass  := COLON ('(' PseudoArg ')')?
    PseudoArg    := NUMBER | IDENT(path) | SelectorList
"""

from __future__ import annotations

from typing import Any

from .ast import (
    AttributeSelector,
    Combined,
    PseudoClass,
    SelectorList,
    SimpleSelector,
)
from .lexer import Token, tokenize

_BASE_TOKENS = frozenset({"HASH", "DOT", "STAR"})
_COMBINATORS = {"GT": ">", "TILDE": "~"}


_MAX_DEPTH_QUANTIFIER = 50


class HyphaeSyntaxError(ValueError):
    """Raised when a Hyphae selector string is malformed."""


class _Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self._tokens = tokens
        self._pos = 0

    def _peek(self) -> Token:
        return self._tokens[self._pos]

    def _advance(self) -> Token:
        tok = self._tokens[self._pos]
        self._pos += 1
        return tok

    def _expect(self, type_: str) -> Token:
        tok = self._peek()
        if tok.type != type_:
            raise HyphaeSyntaxError(f"expected {type_}, got {tok.type}")
        return self._advance()

    def _skip_ws(self) -> None:
        while self._peek().type == "WS":
            self._advance()

    # -- entry ---------------------------------------------------------------
    def parse(self) -> SelectorList:
        """用显式栈解析。伪类参数里的选择器不再占用 Python 调用栈。"""
        ret: list[Any] = [None]
        stack: list[tuple[Any, ...]] = [("list", 0, [])]
        while stack:
            frame = stack.pop()
            op = frame[0]
            if op == "list":
                self._step_list(stack, frame, ret)
            elif op == "selector":
                stack.append(("selector_left",))
                stack.append(("simple",))
            elif op == "selector_left":
                stack.append(("selector_next", ret[0]))
            elif op == "selector_next":
                left = frame[1]
                combinator = self._next_combinator()
                if combinator is None:
                    ret[0] = left
                    continue
                stack.append(("selector_right", left, combinator))
                stack.append(("simple",))
            elif op == "selector_right":
                left, combinator = frame[1], frame[2]
                stack.append(
                    (
                        "selector_next",
                        Combined(left=left, combinator=combinator, right=ret[0]),
                    )
                )
            elif op == "simple":
                stack.append(("simple_loop", self._read_base(), [], []))
            elif op == "simple_got_pseudo":
                _, base, attributes, pseudos = frame
                pseudos.append(ret[0])
                stack.append(("simple_loop", base, attributes, pseudos))
            elif op == "simple_loop":
                self._step_simple(stack, frame, ret)
            elif op == "pseudo":
                self._step_pseudo(stack, frame)
            elif op == "pseudo_after_arg":
                self._skip_ws()
                self._expect("RPAREN")
                stack.append(("pseudo_quant", frame[1], ret[0]))
            elif op == "pseudo_quant":
                ret[0] = self._finish_pseudo(frame[1], frame[2])
            elif op == "arg":
                self._step_arg(stack, ret)
        result = ret[0]
        if not isinstance(result, SelectorList):
            raise HyphaeSyntaxError("selector list did not parse")
        return result

    def _next_combinator(self) -> str | None:
        """Return the combinator joining the current and next simple selector.

        ``>`` / ``~`` are explicit; a WS followed by another base is a descendant
        combinator; a WS followed by ``,``/``)``/EOF is decorative and consumed.
        """
        tok = self._peek()
        if tok.type in _COMBINATORS:
            self._advance()
            self._skip_ws()
            return _COMBINATORS[tok.type]
        if tok.type == "WS":
            # Look past the whitespace.
            save = self._pos
            self._skip_ws()
            nxt = self._peek()
            if nxt.type in _BASE_TOKENS:
                return " "  # descendant
            if nxt.type in _COMBINATORS:
                comb = _COMBINATORS[nxt.type]
                self._advance()
                self._skip_ws()
                return comb
            # Decorative whitespace (before comma / close / EOF).
            self._pos = save
            return None
        return None

    def _read_base(self) -> tuple[str, str]:
        tok = self._peek()
        if tok.type == "HASH":
            self._advance()
            return ("name", tok.value)
        if tok.type == "DOT":
            self._advance()
            return ("kind", tok.value)
        if tok.type == "STAR":
            self._advance()
            return ("universal", "")
        raise HyphaeSyntaxError(f"expected a base selector, got {tok.type}")

    def _step_list(
        self,
        stack: list[tuple[Any, ...]],
        frame: tuple[Any, ...],
        ret: list[Any],
    ) -> None:
        phase, selectors = frame[1], frame[2]
        if phase == 0:
            self._skip_ws()
            stack.append(("list", 1, selectors))
            stack.append(("selector",))
            return
        if phase == 1:
            selectors.append(ret[0])
            stack.append(("list", 2, selectors))
            return
        self._skip_ws()
        if self._peek().type == "COMMA":
            self._advance()
            self._skip_ws()
            stack.append(("list", 1, selectors))
            stack.append(("selector",))
            return
        if self._peek().type not in {"EOF", "RPAREN"}:
            raise HyphaeSyntaxError(f"unexpected trailing {self._peek().type}")
        ret[0] = SelectorList(tuple(selectors))

    def _step_simple(
        self,
        stack: list[tuple[Any, ...]],
        frame: tuple[Any, ...],
        ret: list[Any],
    ) -> None:
        _, base, attributes, pseudos = frame
        token_type = self._peek().type
        if token_type == "LBRACKET":
            attributes.append(self._parse_attribute())
            stack.append(("simple_loop", base, attributes, pseudos))
            return
        if token_type == "COLON":
            stack.append(("simple_got_pseudo", base, attributes, pseudos))
            stack.append(("pseudo",))
            return
        ret[0] = SimpleSelector(
            base=base,
            attributes=tuple(attributes),
            pseudo_classes=tuple(pseudos),
        )

    def _step_pseudo(self, stack: list[tuple[Any, ...]], frame: tuple[Any, ...]) -> None:
        del frame
        colon = self._expect("COLON")
        if self._peek().type == "LPAREN":
            self._advance()
            self._skip_ws()
            stack.append(("pseudo_after_arg", colon.value))
            stack.append(("arg",))
            return
        stack.append(("pseudo_quant", colon.value, None))

    def _step_arg(self, stack: list[tuple[Any, ...]], ret: list[Any]) -> None:
        tok = self._peek()
        if tok.type == "NUMBER":
            self._advance()
            ret[0] = int(tok.value)
            return
        if tok.type == "IDENT":
            self._advance()
            ret[0] = tok.value
            return
        stack.append(("list", 0, []))

    def _finish_pseudo(self, name: str, arg: SelectorList | int | str | None) -> PseudoClass:
        depth_min: int | None = None
        depth_max: int | None = None
        if self._peek().type == "LBRACE":
            self._advance()
            self._skip_ws()
            n_tok = self._expect("NUMBER")
            depth_min = min(int(n_tok.value), _MAX_DEPTH_QUANTIFIER)
            depth_max = depth_min
            self._skip_ws()
            if self._peek().type == "COMMA":
                self._advance()
                self._skip_ws()
                m_tok = self._expect("NUMBER")
                depth_max = min(int(m_tok.value), _MAX_DEPTH_QUANTIFIER)
            self._skip_ws()
            self._expect("RBRACE")
        return PseudoClass(name=name, arg=arg, depth_min=depth_min, depth_max=depth_max)

    # -- simple selector -----------------------------------------------------
    def _parse_attribute(self) -> AttributeSelector:
        self._expect("LBRACKET")
        name_tok = self._peek()
        if name_tok.type != "IDENT":
            raise HyphaeSyntaxError(
                f"attribute name must be IDENT, got {name_tok.type}"
            )
        self._advance()
        self._expect("EQ")
        value = self._read_value_text()
        self._expect("RBRACKET")
        return AttributeSelector(name=name_tok.value, value=value)

    def _read_value_text(self) -> str:
        """Read an attribute value: IDENT path, or a #name / .kind literal."""
        tok = self._peek()
        if tok.type == "IDENT":
            self._advance()
            return tok.value
        if tok.type in {"HASH", "DOT"}:
            self._advance()
            return tok.value
        if tok.type == "NUMBER":
            self._advance()
            return tok.value
        raise HyphaeSyntaxError(f"attribute value expected, got {tok.type}")


def parse(text: str) -> SelectorList:
    """Parse a Hyphae selector string into a :class:`SelectorList`."""
    return _Parser(tokenize(text)).parse()
