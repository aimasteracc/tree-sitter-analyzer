# Fresh-user nits (#1976)

Four CLI/MCP answers from the v3.1.3 install test disagree with the result the caller can act on.

## Contract

1. An MCP `tools/call` for an unknown tool, an unknown action, or a misspelled parameter sets `isError: true`. The check reads the `error` field of a failed JSON envelope. A successful payload that happens to contain the same words keeps `isError: false`. A schema-valid call that fails because a path does not exist also keeps `isError: false`.
2. `--partial-read` rejects a path containing `../` with the same `Directory traversal not allowed` rule as `--table`.
3. `safe-to-edit`'s `risk_level` names the same severity as the final `verdict`. `UNSAFE` is `dangerous`, not `caution`.
4. `--table full` on a file whose parse tree has no successful construct includes the words `parse error` in the text output. A file that still yields a table keeps that table even if the grammar recorded an ERROR node. When the analysis result has no source text, the fallback read detects the file encoding, so a non-UTF-8 file still renders.

## Tests

Failing tests live in the existing partial-read, table, MCP latency, and safe-to-edit suites.
