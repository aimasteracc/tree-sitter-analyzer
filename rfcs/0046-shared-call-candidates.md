# RFC-0046 — Share repeated call candidates without changing reachability

- **Status**: draft
- **Author(s)**: TSA contributors
- **Created**: 2026-12-20
- **Last updated**: 2026-12-20
- **Tracking issue**: [#2081](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2081)
- **Affected source paths**
  - `tree_sitter_analyzer/call_graph_store.py`
  - `tree_sitter_analyzer/call_graph_possible.py`
  - `tree_sitter_analyzer/call_graph.py`
  - `tests/unit/test_shared_call_candidates.py`

## Summary and motivation

A cold process reconstructs both directions of every ambiguous call before
answering a one-hop query. Issue #2081 reports 423,559,220 candidates across
1,341,045 call sites in Elasticsearch but only 80,074 different candidate
lists. A single method name can expand to millions of references. Keep
ordered lists once per graph and link each call site to its list.

## Detailed design

1. In graph-memo format 1, pool equal ordered tuples of encoded references
   during save. Marshal version 4 already retains shared tuple references.
   Decode a shared tuple once per load. Keep all bounds checks, including
   negative indices, and the full value form for references outside the table.
   Old unshared tuples remain readable. There is no SQLite migration.
2. Within one graph, group wide lists by ordered reference identity. Two
   references with the same path, name and start line can have different
   receivers or end lines. FunctionRef equality alone loses that evidence.
   Keep actual call sites in input order and preserve the candidate order
   and multiplicity at each site. Keep narrow lists inexpensive.
3. In the forward direction, concatenate the requested caller's lists.
   In reverse, look up the lists containing the requested target, then merge
   their site streams by ordinal. A duplicate target in one list contributes
   the site twice. The public possible-caller query still removes certain
   callers, deduplicates and sorts. Exact edges, binding evidence, source
   lines and completeness checks follow the existing code paths.
4. Each build owns its groups. Incremental replay builds new indexes from
   the merged records. No mutation of a prior generation or process-wide
   pool is allowed. An invalid memo is a miss and follows normal resolution.

## Three-Surface impact (CLI ↔ MCP parity)

Compare CLI `--callers` and `--callees`, MCP `nav` actions `callers` and
`callees`, and Python graph reads against the same fixture. Check identity,
order, reasons and completeness. Keep existing flags, actions, return shapes
and budgets. Never promote a name-only candidate into an exact call.

## Drawbacks and alternatives

Merging many interleaved groups shifts work to the queried target. A graph
of mostly unique short lists can consume more memory. Report both shapes.
Indexing by bare name alone loses receiver exclusions and overload evidence.
Pooling only on disk still rebuilds every reference in both directions.

## Prior art

The persisted result path in #1675 already separates resolution from replay.
The incremental path in #1723 replays the same records. RFC-0042 describes
resident reuse, which leaves the first process build exposed to this cost.

## Test plan (RED-first)

Start with distinct equal candidate lists. Require shared round trips, a
bounded number of target insertions for repeated lists, and exact equality
to an eager reference in both directions. Include interleaving, duplicates,
equal references with different receivers, mixed precise and possible
targets, corrupt indices and incremental refresh. Compare cold and resident
queries on a pinned repository before making any end-to-end latency claim.

## Acceptance criteria

- [ ] Shared lists survive a memo round trip. Corrupt indices still fail closed.
- [ ] Eager and grouped reads agree on order, duplicates and certainty.
- [ ] Incremental rebuild, cold replay and resident snapshot tests pass.
- [ ] CLI↔MCP parity and completeness tests pass.
- [ ] Record memo bytes, construction time, peak memory and cold query time
      on the same pinned corpus, including a low-reuse control.
- [ ] Update the affected code map with the final representation.

## Deferred and open questions

This proposal leaves schema 19, the experimental CALLS segment and the
resolver unchanged. How much sharing remains after receiver exclusions on
real Java projects? Which list lengths justify grouping on small repositories?
