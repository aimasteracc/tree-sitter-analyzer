# test-map names a type instead of saying it is missing

Status: intended behavior for #2016.

`--test-map` answers which tests exercise a function or method.
`resolve_targets` only returns functions. A class, interface, struct,
enum, trait, record, or object is still an indexed symbol.

When that name is indexed as one of those kinds, the answer is
`success: false`, `verdict: ERROR`, and an error that names the kind:

`test-map reads a function or method; Owner is a class. Pass a method name.`

It does not say `symbol not found`. A name that is not indexed still
says `symbol not found`. Qualified names (`Owner.pet`) are unchanged:
they are function targets, not type names.
