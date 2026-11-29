# MCP client mistakes set isError

Status: intended behavior for #2010 (follow-up to #1976).

An MCP `tools/call` for an unknown tool, an unknown action, or a
misspelled parameter sets `isError: true`. That includes the JSON
envelope the facade returns (`unknown action`, `unsupported arguments`)
and the MCP 2.x `tools/call` adapter, which does not go through the
1.x request-handler wrapper.

A successful payload that only contains those words stays
`isError: false`. A schema-valid call that fails because a path does
not exist also stays `isError: false`.
