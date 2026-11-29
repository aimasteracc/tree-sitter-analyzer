# Mis-wire audit output

Status: intended behavior for #1973.

`miswire-audit` is a diagnostic. It may print call-edge counts, mis-wire
counts, and rates for the repository under audit. It must not print a
competitive multiplier ("N× cleaner" or any "cleaner" sentence). That ratio
is not in `benchmarks/codegraph_compare/claim_registry.json`. The same rule
applies to the markdown card (`--card`).
