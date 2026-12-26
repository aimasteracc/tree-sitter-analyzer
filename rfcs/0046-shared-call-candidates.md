# RFC-0046 — Share repeated call candidates without changing reachability

- **Status**: implemented (2026-12-26, PRs #2115, #2116)
- **Author(s)**: TSA contributors
- **Created**: 2026-12-20
- **Last updated**: 2026-12-26
- **Tracking issue**: [#2081](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2081)
- **Affected source paths**
  - `tree_sitter_analyzer/call_graph_store.py`
  - `tree_sitter_analyzer/call_graph_possible.py`
  - `tree_sitter_analyzer/call_graph.py`
  - `tree_sitter_analyzer/call_graph_memo.py`
  - `tree_sitter_analyzer/call_graph_incremental.py`
  - `tests/unit/test_shared_call_candidates.py`
  - `tests/unit/test_call_graph_memo_budget.py`
  - `tests/unit/test_call_graph_memo.py`
  - `tests/unit/test_call_graph_store.py`
  - `tests/unit/test_incremental_call_graph_1723.py`
  - `tests/unit/test_call_graph_warm_1708.py`
  - `tests/integration/test_resident_snapshot_memo.py`
  - `tests/integration/test_resident_identity.py`
  - `tests/integration/test_resident_lease_renewal.py`

## Summary and motivation

The original cold graph path reconstructed both directions of every ambiguous
call before answering a one-hop query. Issue #2081 reports 423,559,220 candidates across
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
   receivers, end lines or languages. FunctionRef equality alone loses that evidence.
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
   The private consumer `call_graph_incremental._callers_into` must still
   discover callers through possible edges when a target definition changes.
   Editing or deleting a possible target, or adding a same-name definition,
   must invalidate every affected resolution record, with the rebuilt graph
   matching a fresh build.
5. Account for the stored representation in `call_graph_memo.estimate_state_bytes`.
   Count the unique candidate groups, site records and lookup-index entries
   without expanding the eager caller/candidate product. Shared containers
   must not become opaque single elements or be charged repeatedly through
   aliases. Test narrow unique lists as well as wide repeated lists.
   Keep the existing multi-project eviction policy: the newest single root
   may exceed its budget, and eviction only removes memo ownership. An
   in-flight request retaining an older graph must keep its complete state.
   This estimator is a budget model; validate its new representation against
   measured retained memory before carrying forward its conservative-bound claim.

## Three-Surface impact (CLI ↔ MCP parity)

Compare CLI `--callers` and `--callees`, MCP `nav` actions `callers` and
`callees`, and Python graph reads against the same fixture. Check identity,
receiver, language, line ranges, order, binding evidence, reasons,
completeness and freshness. Include edits before and after index refresh.
Keep existing flags, actions, return shapes and budgets. Never promote a
name-only candidate into an exact call.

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

The automated checks below exercise each lifetime separately.

| Path | Required negative case and oracle |
| --- | --- |
| Disk memo round trip | Shared and old unshared records yield the same ordered references; corrupt indices cause a miss, never an empty successful answer. |
| Same-process memo | Adding call sites or groups changes the exact documented budget count; shared aliases count once and estimation never invokes eager neighbor expansion. |
| Multi-project retention | Known fixture sizes cross the configured budget and evict the expected root; a held old graph still returns its original answer. Preserve the single-root exception. |
| Incremental replay | Change or delete a possible-only target and add a same-name definition; compare both complete internal sequences and public answers with a fresh build. |
| Resident snapshots | Publish while an old reader is active, then acquire the new identity. Check the old answer remains valid for its pinned state and new reads use the new state. |
| CLI and MCP | Compare exact and possible edges, evidence and uncertainty on cold, memo-hit and resident paths; stale source must keep the existing stale/unknown behavior. |

Pin exact deterministic operation counts once the representation is selected.
The prototype's loose hash-call ceiling is exploratory, not an acceptable
regression assertion under `CLAUDE.md`. Counting must distinguish unique groups
from call sites, so a per-site expansion cannot hide below an arbitrary ceiling.

## Implementation review on develop

[PR #2115](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2115) added
format-1 tuple sharing. [PR #2116](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2116)
added shared adjacency and the budget and invalidation changes. Both landed on
`develop` after the v3.2.0 branch was cut. The measurements below describe the
earlier prototypes. The [architecture map](../docs/CODEMAPS/architecture.md)
documents the implemented selection rule. Lists have at least 16 entries and
verified repeats must cover at least one quarter of all candidate slots.

On 2026-12-22, at [65e62b6f](https://github.com/aimasteracc/tree-sitter-analyzer/commit/65e62b6ffa70dcff8f66170b817e88bdc8216758),
the following checks passed on Linux x86-64 with CPython 3.12.16.

- The disk tests cover a new process, legacy tuples and rejection of negative
  and overflowing group indices. The adjacency tests check ordered references,
  duplicate sites and separate certain edges. Hashing the 64 targets shared by
  500 sites takes exactly 64 calls in the instrumented build.
- The budget test forbids eager neighbor reads during estimation. With a test
  charge of 1 MiB per element, a 90 MiB limit evicts the 65-element root and
  retains the newest 99-element root. An existing reader can still query both
  directions of the evicted graph. These counts test policy. Actual retained
  memory needs a separate measurement.
- Moving, removing or adding a possible definition inside an existing file
  produced the same ordered state and public graph answers as a fresh build.
  The resident test retained both original call sites across a publication.
  The new reader saw zero sites and a complete answer after refresh.
- The 19-file fixture described below was repeated with 18 classes in
  `t0.py` through `t17.py` and both `helper` and `invoke` in `caller.py`.
  A fresh CLI process per request and one stdio MCP session ran with
  `TSA_RESIDENT=off`. All 12 pairs agreed after removing only the top-level
  `language` and `summary_line` fields. All three stale requests included
  `SOURCE_INDEX_MISMATCH`. Refresh changed the count of ambiguous sites
  from two to zero. This checks answer parity without timing the resident path.

Reproduce the automated checks (496 passed) from the repository root.

```bash
uv run pytest -q -m "not network and not benchmark and not e2e" \
  tests/unit/test_call_graph_store.py tests/unit/test_call_graph_memo_budget.py \
  tests/unit/test_call_graph_memo.py tests/unit/test_shared_call_candidates.py \
  tests/unit/test_incremental_call_graph_1723.py tests/unit/test_call_graph_warm_1708.py \
  tests/integration/test_resident_snapshot_memo.py tests/integration/test_resident_identity.py \
  tests/integration/test_resident_lease_renewal.py tests/contracts/test_mcp_cli_parity_contract.py \
  tests/known_answer/test_callers_known_answer.py
```

## Measurements on develop, 2026-12-22

TSA `65e62b6f`, CPython 3.12.16, Linux x86-64, Xeon Platinum 8573C,
nine shared virtual CPUs. Both datasets used the full-index flags in the
Spring recipe below. The published Spring index covered 9,713 files and
240,740 symbols in 201.635 s. The control covered 17 files in 1.392 s.
Both had zero certification errors. Exclude indexing time from all rows.

For the low-reuse control, create `c0.py` through `c15.py`. In each file
define class `C<i>` with 256 methods `def route<j>(self): pass` for j from
0 through 255. In `sites.py`, define 256 functions `invoke<j>(obj)`, each
containing one `obj.route<j>()`. All 256 wide lists are distinct. Query
`route0` here and `doDispatch` on Spring at `fd5db19a18adc89b37b1c0be89d0167698660b5b`.

### Full graph

For each pair, set `call_graph_store.DIR_NAME` to an empty slot for the
first process and reuse it in a second process. Construct
`CachedCallGraph(root, cache=ASTCache(root), fallback=False, persist=True)`.
Time `build()` separately. First answer measures from the beginning of the
Python script, including imports, through `callers_of` and
`possible_callers_of`. It excludes interpreter startup. Require a miss and
save in the first process and a disk hit and decode in the second. OS page
cache was uncontrolled. Run Spring A, control A, Spring B, control B.

After garbage collection, read VmRSS and time 20 more queries per process.
Each opens a fresh cache and graph on the same root. Require identical
answers and identity of the in-memory reverse adjacency. Use the 19th
ordered duration for P95. Peak is process `ru_maxrss` through those queries.

| Corpus and phase | Build (s) | First answer (s) | Peak (KiB) | RSS after GC (KiB) | Warm P95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Spring A build | 28.011 | 28.276 | 1,227,516 | 978,208 | 319.33 |
| Spring A replay | 4.303 | 4.513 | 994,000 | 790,108 | 309.32 |
| Spring B build | 25.314 | 25.507 | 1,202,668 | 973,864 | 396.10 |
| Spring B replay | 4.725 | 4.937 | 992,944 | 788,200 | 314.87 |
| Control A build | 0.062 | 0.240 | 39,140 | 36,916 | 1.92 |
| Control A replay | 0.024 | 0.198 | 37,448 | 35,580 | 1.98 |
| Control B build | 0.071 | 0.286 | 39,088 | 36,864 | 2.54 |
| Control B replay | 0.026 | 0.209 | 37,452 | 35,580 | 1.87 |

Spring used `CandidateSites`, returned `DispatcherServlet.doService` and
wrote 27,768,530 bytes per memo. The control kept eager adjacency, returned
one name-only caller and wrote 25,685 bytes. Replaying the full Spring graph
still retained over 750 MiB. A fast in-process lookup alone cannot justify
retaining this graph in a host with a 512 MiB target.

### Indexed one-hop queries

Use the host and evidence comparisons in
`scripts/benchmark_elasticsearch_navigation.py` with the corpus and
expected answers above. Pass `DispatcherServlet.doDispatch` or `C0.route0`
directly to both surfaces. Before each round, request database page eviction
with `POSIX_FADV_DONTNEED`. This is advisory. Keep the same index and
evidence files across rounds. Time one new CLI process with the resident
service disabled, then start a host, warm up once and alternate 20 pairs.
Every CLI request after warm-up must reach that host. MCP measures tool
execution in-process. The CLI includes interpreter startup and IPC.

| Dataset | New CLI (s) | Warm CLI P95 (ms) | Warm MCP P95 (ms) | Host peak (MiB) |
| --- | ---: | ---: | ---: | ---: |
| Spring 1 | 26.045 | 584.96 | 353.76 | 118.98 |
| Spring 2 | 2.560 | 583.32 | 373.75 | 118.86 |
| Spring 3 | 1.973 | 461.68 | 336.69 | 118.89 |
| Control | 0.651 | 89.06 | 19.59 | 45.83 |

All pairs agreed on evidence, including the Spring override uncertainty.
Across 60 warm Spring pairs, CLI P95 was 583.32 ms and MCP P95 was
361.96 ms. Six CLI requests exceeded 500 ms. Retain the slow first round.
The measurements complete the data collection for this RFC. The cold and
warm CLI targets remain open under #2081, whose reference corpus is
Elasticsearch. These single-symbol observations cannot establish a speedup.

To isolate file evidence, repeat just the new CLI process with the same
Spring index. Save the original evidence directory and restore it after the
experiment. Before each trial, start from an empty directory and copy back
the named subset of the same `vocab-*.bin` and `walk-*.bin` files. Keep
all other caches and request database page eviction as above. In order,
the results in seconds were both 2.112, walk only 5.241, vocabulary only
2.679, neither 6.160, neither 5.350, vocabulary only 2.569, walk only 5.337
and both 2.048. All eight retained identical callers, answer ETag and
completeness reasons. The vocabulary explains part of the startup cost.
These trials did not reproduce the full 26-second first request.

## Exploratory replay on Spring Framework

The [measurement branch](https://github.com/aimasteracc/tree-sitter-analyzer/commit/15bb3d53bd55e273c6a42414401be65688ba9a0c)
implements a prototype. The benchmark ran before a comment-only translation.
The baseline tree was identical to develop at `0069b18f`. Both used CPython
3.12.16 on Linux. Other validation jobs shared the machine. The results cover
one symbol on one repository and do not establish an SLA.

Use Spring Framework at `fd5db19a18adc89b37b1c0be89d0167698660b5b` in a
fresh directory. Set `TSA_INDEX_SNAPSHOT_MIB=2304` and
`TSA_INDEX_CERTIFICATION_SECONDS=180`. Build one baseline index with
`--full-index --full-index-mode full --full-index-max-files 15000` (9,713 files).
Alternate the two Python environments, baseline first, for four pairs.
From that directory, start a fresh process for each invocation of
`python -I -m tree_sitter_analyzer --callers doDispatch --format json`.
Keep the same index directory throughout. The graph cache key includes
the source fingerprint, so each build creates a separate memo on first use.

| Observation | Baseline | Prototype |
| --- | ---: | ---: |
| First invocation, seconds | 73.350 | 78.259 |
| Subsequent invocations, seconds | 24.750, 23.429, 27.763 | 20.147, 18.935, 19.038 |
| Median of those three, seconds | 24.750 | 19.038 |
| Graph memo, bytes | 84,069,043 | 28,392,009 |

All eight parsed JSON objects matched. The result retained one caller,
`incomplete` and `OVERRIDE_DISPATCH`. The prototype reduced the memo by 66.2%
and the median replay time by 23.1%. First use took 4.9 seconds longer in
this single pair. Repeat first-use measurements and test a low-reuse
workload before considering adoption. The Elasticsearch case remains open.

## Follow-up experiments for review

The original prototype above remains unchanged. Two experimental commits on
`294a2424` isolate [format-1 memo sharing](https://github.com/aimasteracc/tree-sitter-analyzer/commit/271009b1dcb60dffe85331406f69ab2f0707c5de)
and [grouped adjacency plus budget accounting](https://github.com/aimasteracc/tree-sitter-analyzer/commit/eea8c91bdf837e78a73901ddcc86662e55efd55c).
Both experiments predate the implementation review above.

### Fresh-process Spring measurements

Use the Spring revision, index, query and configuration above, on Linux with
CPython 3.12.16 and a Xeon Platinum 8573C. For each pair, set
`call_graph_store.DIR_NAME` to an empty temporary directory name under
`.ast-cache` before calling `cli_main.main()`. Reuse that name in the second
process. Require a save on first use and a decode on replay. Time the processes
with a monotonic clock and record Linux `ru_maxrss` in KiB. The order was
baseline, disk, disk, baseline, both, both. The runner was shared and the OS
page cache was uncontrolled.

| Build | First use (s) | Replay (s) | First peak (KiB) | Replay peak (KiB) | Memo bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| Baseline | 48.819 / 50.332 | 11.738 / 12.705 | 2,135,708 / 2,077,328 | 1,461,888 / 1,462,496 | 84,069,043 |
| Disk | 70.582 / 37.740 | 11.838 / 11.551 | 2,184,672 / 2,066,900 | 1,391,488 / 1,393,972 | 28,392,009 |
| Both | 47.792 / 34.526 | 10.745 / 8.655 | 1,940,392 / 1,938,524 | 1,249,960 / 1,251,484 | 28,392,009 |

All twelve parsed answers matched, including the override uncertainty. The disk
change alone accounts for the 66.2% smaller memo. Two pairs per build cannot
establish an end-to-end speedup. These runs exclude an earlier development
pair where a source edit changed the fingerprint between processes and forced
a second save. Resident latency and Elasticsearch remain unmeasured here.

### Adjacency controls

Preallocate 2,064 distinct Java references. For one caller build 2,000 possible
sites with separate lists. Repeat the first 64 targets at every site, or use a
sliding window of 64 starting at each site ordinal. For the narrow control use
one distinct target per site. Start `tracemalloc` before creating the records,
apply them, drop the input list and collect garbage. Retained bytes isolate the
two adjacency maps. The peak includes temporary construction and input records.

| Shape | Baseline retained / peak bytes | Both retained / peak bytes |
| --- | ---: | ---: |
| Repeated wide | 2,115,968 / 3,589,204 | 202,532 / 1,490,412 |
| Sliding wide | 2,295,360 / 3,768,636 | 2,295,504 / 3,785,340 |
| Narrow | 266,136 / 731,412 | 266,280 / 731,668 |

Grouping every wide list pushed the sliding control to 8,456,408 peak bytes.
The revised probe holds at most 256 samples and requires an identity-ordered
repeat of width at least 16. A miss keeps eager indexes. A single hit can still
enable grouping across a mostly unique graph. The mixed control below tests that risk.

Across five untraced builds the median repeated-wide construction took 8.55 ms
before and 5.80 ms after. Sliding construction rose from 10.82 to 12.22 ms.
Reading all 2,000 callers of target 32 cost 6.3 vs 34.4 microseconds per call
(median of five batches of 50). Reconstructing ordered answers has a read cost.

### Mixed control and provisional selection rule

Repeat just the first window of the sliding control and drop the last window
to keep 2,000 sites. That one duplicate raised the traced peak from 3,768,644
bytes on the baseline to 8,452,528 bytes at `eea8c91b`.
The [follow-up probe](https://github.com/aimasteracc/tree-sitter-analyzer/commit/e35c355f4736d00f9e3fecd7603c8d70e6753148)
only enables grouping when verified repeats of wide lists cover at least a
quarter of all possible target slots. First occurrences contribute nothing to
the numerator. Narrow lists still count in the denominator. This experimental
threshold kept the mixed peak at 3,785,348 bytes and the repeated-wide retained
size at 202,532 bytes. Tests pin one repeat among four, five and 2,000 sites.

One additional instrumented Spring pair with this rule selected grouping on
both paths for 527,207 records. First use took 84.399 s with other validation
running. Replay took 10.851 s. Peak RSS was 2,010,024 and 1,254,252 KiB
respectively. Both answers matched the baseline and the memo stayed at
28,392,009 bytes. Repeat on a dedicated runner before choosing a threshold.

### Correctness checks on the experimental branches

- Three sites sharing 16 targets charge 65 budget elements across the two
  maps. A second group with the same site count raises that to 99. An old
  graph remains readable after eviction. Moving, adding and deleting candidate
  definitions inside existing files produced the same results as fresh builds.
- A 19-file Python fixture used 18 classes defining `broadcast`, a direct call
  to `helper` and two calls to `obj.broadcast()` inside `invoke`. Compare
  `--callers broadcast --callers-file t0.py`, scoped callers of `helper` and
  scoped callees of `invoke` with the corresponding stdio MCP `nav` requests.
  On first query, repeat, removal of both ambiguous calls before reindexing,
  and after reindexing, all 12 pairs matched except the presentation fields
  `language` and `summary_line`. Both surfaces reported two name-only sites
  and zero certain callers initially, then `SOURCE_INDEX_MISMATCH` while stale.

## Acceptance criteria

- [x] Shared lists survive a memo round trip. Corrupt indices still fail closed.
- [x] Eager and grouped reads agree on order, duplicates and certainty.
- [x] Shared-container accounting covers the stored groups, sites and indexes
      without eager expansion. Multi-project eviction and the existing
      single-root exception pass with exact fixture counts.
- [x] Possible-target edits, deletions and new same-name definitions produce
      invalidation of every affected record and the same ordered edges and
      public answers as a fresh build.
- [x] An in-flight old reader remains valid across memo eviction and a new
      publication. A new reader observes the new identity and source state.
- [x] Incremental rebuild, cold replay and resident snapshot tests pass.
- [x] CLI↔MCP parity and completeness tests pass.
- [x] Record memo bytes, construction time, peak memory and cold query time
      on the same pinned corpus, including a low-reuse control.
- [x] Separate first memo construction, fresh-process replay and resident
      query measurements. Record hardware, versions and cache conditions.
- [x] Update the affected code map with the final representation.

## Deferred and open questions

This proposal leaves schema 19, the experimental CALLS segment and the
resolver unchanged. How much sharing remains after receiver exclusions on
real Java projects? Which list lengths justify grouping on small repositories?
