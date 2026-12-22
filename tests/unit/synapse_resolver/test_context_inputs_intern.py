"""``_context_inputs._add_symbols``：只有字符串才驻留，非字符串输入原样保留。"""

from __future__ import annotations

import sys

from tree_sitter_analyzer.synapse_resolver._context_inputs import _add_symbols


def test_add_symbols_keeps_non_string_inputs_as_given() -> None:
    file_symbols: dict = {}
    global_name_table: dict = {}
    line_idx: dict = {}
    line_keys: dict = {}
    path, kind = sys.intern("pkg/a.py"), sys.intern("function")
    _add_symbols(
        [(1, "helper", kind, path, 3), (2, "run", None, None, None)],
        file_symbols,
        global_name_table,
        line_idx,
        line_keys,
    )
    assert file_symbols == {
        "pkg/a.py": [("helper", "function", 1)],
        None: [("run", None, 2)],
    }
    assert global_name_table == {"helper": [("pkg/a.py", 1)], "run": [(None, 2)]}
    assert line_idx == {("pkg/a.py", "helper", 3): 1, (None, "run", None): 2}
    assert line_keys == {
        "pkg/a.py": [("pkg/a.py", "helper", 3)],
        None: [(None, "run", None)],
    }
