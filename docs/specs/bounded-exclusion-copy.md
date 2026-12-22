# Bound copy work for repeated callers queries

## Problem

On Elasticsearch at 12601b3ce75eb0533b61f739c003a8cbd6ac2991 the one-hop
view for IndicesService.createIndex holds 14,575 excluded sites. Each warm
query recursively copies every site to expose at most 20. Sorting also
classifies the same file repeatedly.

## Contract

- Keep the original full detached copy when publishing facts to a view.
  On a hit only the internal exclusion rows can be shared read-only.
  Filtering and optional SCIP merge new lists and inspect all exclusions.
  Detach the bounded public sample recursively, including nested bindings.
- Keep all reason counts, stable ordering, totals, completeness and answer
  etag unchanged. Open sites remain isolated. Failed reads retry and a
  change in scope or generation must miss. Never reuse source decisions on the basis of index identity alone.
- Classify a normalized path only once per sort. No process-wide cache.

## Acceptance

Exercise the public tool mutating nested results on both misses and hits.
Count copies of excluded rows on hits and check that hidden rows are never
copied. Verify full reason counts, order, fresh reads after replacement,
and identical ranking of repeated paths. Compare the same pinned queries
on both versions in new processes and through the CLI and MCP transports.
Timing is observational. CI asserts work bounds and answer equality.

Keep at most one successful import ranking, call-line map and Java
ancestor set in each generation-bound view. Keys include the queried
scope. Retry failed reads, retain no database handles and continue
checking the current Java declaration text on every request.
