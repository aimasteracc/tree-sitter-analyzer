"""文件级失效依据 Java 匿名类的成员归属。"""

import json

import pytest

from tree_sitter_analyzer.cache.backfill_scope import _surface


def surface(spans, lines=(5, 10), **extra):
    symbols = [
        {"name": name, "line": line, "kind": "function"}
        for name, line in zip(("first", "last"), lines, strict=True)
    ]
    payload = {"symbols": symbols, "java_anonymous": spans, **extra}
    return _surface(("java", json.dumps(payload), "[]"))


def span(start=5, end=10, base="Base"):
    return {"base": base, "line": start, "end_line": end}


def test_nested_spans_keep_inclusive_membership():
    original = surface([span(), span(10, 10, "Nested")])
    assert original == surface([span(7, 12), span(12, 12, "Nested")], (7, 12))
    assert original != surface([span(), span(9, 9, "Nested")])
    assert original != surface([span(), span(10, 10, "Other")])
    assert original != surface([span(), span(10, 10, "Nested")], (10, 5))


def test_crossing_either_boundary_changes_membership():
    original = surface([span()])
    assert original != surface([span(6, 10)])
    assert original != surface([span(5, 9)])
    assert original != surface([span()], (4, 11))
    assert original != surface([dict(span(), extra=True)])


@pytest.mark.parametrize("flag", ["syntax_error", "truncated_depth"])
def test_incomplete_extraction_keeps_absolute_evidence(flag):
    assert surface([span()], **{flag: True}) != surface(
        [span(6, 11)], (6, 11), **{flag: True}
    )


def test_invalid_coordinates_keep_raw_evidence():
    assert surface([span(9, 3)]) != surface([span(10, 4)])
    assert surface([span()], (None, 10)) != surface([span(6, 11)], (None, 11))


def test_unrelated_declaration_does_not_widen_the_file():
    def flags(prefix):
        method = {"name": "hook", "kind": "method", "line": 8}
        payload = {"symbols": prefix + [method], "java_anonymous": [span()]}
        return _surface(("java", json.dumps(payload), "[]")).items["@flags"]

    assert flags([]) == flags([{"name": "other", "kind": "method", "line": 3}])
