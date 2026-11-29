# navigate and lineage accept function_name

Status: intended behavior for #1972.

`nav` actions `callers`, `callees`, `impact`, `navigate`, and `lineage`
accept either `symbol` or `function_name`. The facade copies the alias onto
the name the inner tool reads, then returns a verdict envelope. Passing
`function_name` to `navigate` or `lineage` does not raise.

The English README and the zh, ja, and es-ES translations must say the same
thing.
