# JavaScript member assignments are signatures

Status: intended behavior for #2011.

A top-level assignment whose left side is a member and whose right side
is a function or arrow is a signature:

- `app.handle = function handle(req, res, next) {}` → `handle`
- `res.send = function(body) {}` → `send`
- `app.init = () => {}` → `init`

The name is the property, including when the function is anonymous.
`parent_class` stays empty. These are not class methods.

`X.prototype.m = function` stays on the prototype extractor and is not
recorded a second time. The scan is the existing top-level pass
(program children, and one level inside `export_statement`).
