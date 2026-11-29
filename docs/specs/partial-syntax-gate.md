# Partial syntax errors stay analyzable

Status: intended behavior for #2012.

`--table full` reports a syntax error only when the tree has no
successful construct: every child is an error, a missing node, or a
comment. A file that still contains a function or type is analyzed,
even when tree-sitter also recorded an `ERROR` node.

`--safe-to-edit`, `--file-health`, and the other tools that call
`is_file_parse_broken` use that same predicate (`tree_is_only_an_error`
in `core/parser.py`). A wholly broken file still returns the syntax
error envelope. A null-byte false positive stays accepted.

`is_parse_broken` itself is unchanged: any `has_error` is still true.
The file-level gate is the one that matches the table.
