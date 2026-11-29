# Constructor calls are call edges

Status: intended behavior for #2013.

`new Foo()` is a call whose name is the simple type name and whose
receiver is empty. This already held for JavaScript and TypeScript.
It now holds for Java, C#, and PHP:

- `new Foo()` → `Foo`
- `new pkg.Bar(1)` / `new Ns.Bar(1)` / `new \Bar\Baz(1)` → `Bar` or `Baz`
- `new java.util.ArrayList<String>()` → `ArrayList`

Type arguments are not part of the name. The node is
`object_creation_expression`. Java and C# read the `type` field. PHP
has no field; the type is the `name` or `qualified_name` child.
