# Go receiver calls and incomplete-resolution answers

Status: intended behavior for #1969.

A call on the receiver parameter of a Go method, such as `c.ExecuteC()`
inside `func (c *Command) Execute`, resolves to the same-file method on
that receiver type. The stored callee text stays `c.ExecuteC`. The type
is `Command`. A variable whose type is not the enclosing receiver, such
as `http.Get` on a local `http`, stays unresolved. A later binding of
the same name (`c := &Other{}`, or a function literal parameter `c`)
stops the receiver type at that line. Calls before the shadow still use
the method's receiver type.

A same-file function result is also a binding. `c, _ := CreateTestContext()`
uses the result types in order, and `_` is not a name. Grouped results
such as `(a, b *Context, err error)` repeat the type once per name. The
binding lasts until its block ends, so a nested `a := NewB()` does not
type `a` after that block. A parameter or local value with the factory's
name hides the file-level function. A later factory binding of the same
name replaces the method receiver from that statement. A function defined
in another file is not bound here. The extractor version moves to 57 so an
existing index rebuilds these edges.

When the symbol exists and its only inbound evidence is an unlisted
module-level call site, an unresolved site, or a name-only site,
`--callers` uses `REVIEW`, not `NOT_FOUND`.
A defined symbol with none of that evidence stays `NOT_FOUND`.
See `docs/specs/unresolved-callers-verdict.md`. `--codegraph-impact` does not report
`risk: low` or "proceed with edit" when the only callers are name-only
matches. That risk is `unknown` and the verdict is `REVIEW`.
