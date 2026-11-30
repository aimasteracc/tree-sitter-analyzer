# Constructor calls are call edges

Status: intended behavior for #2013.

`new Foo()` is a call whose name is the simple type name and whose
receiver is empty. This already held for JavaScript and TypeScript.
It now holds for Java, C#, and PHP:

- `new Foo()` → `Foo`
- `new pkg.Bar(1)` / `new Ns.Bar(1)` / `new \Bar\Baz(1)` → `Bar` or `Baz`
- `new java.util.ArrayList<String>()` → `ArrayList`

Type arguments are not part of the name. Java uses `type_arguments`.
C# uses `type_argument_list`. `new Container<Widget>()` is `Container`,
not `Widget`.

The node is `object_creation_expression`. Java and C# read the `type`
field. PHP has no field; the type is the `name` or `qualified_name`
child.

The stored full name is `new Foo`, not `Foo`. A same-named free
function stays unbound. The call is not a caller of that function.

For C#, `new Type(...)` binds the constructor whose class and name are
both `Type` and whose parameter count equals the argument count
(#2030). The same file wins. Otherwise the project must contain exactly
one constructor of that arity. Two overloads with the same arity stay
unresolved. A qualified type such as `new System.Text.StringBuilder()`
stays unresolved, so a project type of the same simple name is not a
caller. Java and PHP stay unbound.

An unresolved `new` still has `exclusion_reason` `construction`, so it
does not make every method in the file look unresolved. A resolved
constructor call is a caller of that constructor.
