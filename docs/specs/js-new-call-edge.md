# JavaScript and TypeScript `new` is a call edge

Status: intended behavior for #1970.

`new Foo()` and `new Foo` are `new_expression` nodes. They are call edges
whose callee is the constructor expression (`Foo`, or `Bar` in `new pkg.Bar()`).

`--callers Foo` lists those construction sites. A symbol that exists is not
reported as `NOT_FOUND` merely because the only references are constructions.
