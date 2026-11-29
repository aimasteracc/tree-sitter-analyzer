# Partial syntax errors stay analyzable

Status: intended behavior for #2012.

`--table full` reports a syntax error only when the tree has no
successful construct: every child is an error, a missing node, or a
comment. A file that still contains a function or type is analyzed,
even when tree-sitter also recorded an `ERROR` node.

`--safe-to-edit`, `--file-health`, and smart context use
`is_file_unanalyzable`, which is that predicate (`tree_is_only_an_error`
in `core/parser.py`). A wholly broken file still returns the syntax
error envelope. A null-byte false positive stays accepted.

`is_file_parse_broken` stays strict: any `has_error` is still true.
Outline and structure tools keep warning on a partial error. They do
not turn the file into a hard syntax-error stop.
