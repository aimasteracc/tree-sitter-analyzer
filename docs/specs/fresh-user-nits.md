# Fresh-user nits (#1976)

Four CLI/MCP answers from the v3.1.3 install test disagree with the result the caller can act on.

## Contract

1. An MCP `tools/call` for an unknown tool, an unknown action, or a misspelled parameter sets `isError: true`. A schema-valid call that fails because a path does not exist keeps `isError: false` and the JSON envelope.
2. `--partial-read` rejects a path containing `../` with the same `Directory traversal not allowed` rule as `--table`.
3. `safe-to-edit`'s `risk_level` names the same severity as the final `verdict`. `UNSAFE` is `dangerous`, not `caution`.
4. `--table full` on a file tree-sitter cannot parse cleanly includes the words `parse error` in the text output.

## Tests

Failing tests live in the existing partial-read, table, MCP latency, and safe-to-edit suites.
