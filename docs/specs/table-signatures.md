# Table signatures for every language formatter

Status: intended behavior for #1968.

`FILE --table signatures` is a top-task command. It prints a compact
directory: one line per function or method, `name →return(Np) start-end`.
A return type or receiver that spans several source lines is collapsed to
single spaces so the row stays one line.

Languages with their own signatures table (Python, TypeScript, Java) keep
that table. Every other table formatter renders the same directory from
`functions`, `methods`, and methods nested on `classes`. The command does
not exit with "signatures format not supported".
