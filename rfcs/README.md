# tree-sitter-analyzer RFCs

> Substantial changes to tree-sitter-analyzer (TSA) go through a Request for
> Comments (RFC) process. This directory holds them. Modeled on the sibling
> [mycelium](https://github.com/aimasteracc/mycelium) RFC process, adapted for
> TSA's Python / MCP stack.

## Why RFCs

TSA is built spec-driven and TDD-style. Before code, there is a contract. The
RFC is that contract — and, as we learned the hard way, **a spec reviewed
before implementation catches architecture-level dead-ends** (e.g. "this
design can't get a session object") that a loose `docs/*.md` would not.

## What needs an RFC

| Class of change | RFC required? |
|---|---|
| Bug fix | ❌ Issue + PR is enough |
| Internal refactor, no API/MCP impact | ❌ |
| New CLI flag / MCP action (behavior change) | 🟡 Lightweight RFC |
| Public API or MCP facade/tool addition | ✅ Yes |
| Public API / MCP surface change or removal | ✅ Yes |
| ast_cache schema change | ✅ Yes — with migration plan + schema version |
| New language plugin | ❌ Issue (follow the plugin contract) |
| Performance/SLA change | ✅ Yes |
| Cross-surface (CLI↔MCP) parity change | ✅ Yes |
| Locked design-decision change (TOON default, project_root, …) | ✅ Yes — needs explicit user approval (see CLAUDE.md) |

## Lifecycle

```
1. Draft         — copy 0000-template.md → NNNN-title.md, PR to develop
2. Discussion    — comments on the PR (Codex review included — never ignored)
3. FCP           — Final Comment Period, kicked off by a maintainer
4. Outcome       — Accepted | Rejected | Withdrawn
5. Implementation — tracking issue, one PR per phase, TDD
6. Shipped       — Status → 'shipped' / 'implemented' when impl merges; flip the
                   §"Acceptance criteria" checkboxes as each lands
```

After merge, RFCs are immutable except for status updates and clarifications.
To change an accepted RFC, write a new RFC that supersedes it (note the
supersede in both).

## Status values

`draft` → `accepted` → `implemented` (or `rejected` / `withdrawn` / `superseded`).
Put the status + the PR/version that shipped it on the RFC's `Status` line.

## Numbering

Zero-padded 4 digits, monotonic. `0000` is the template. Pick the next free
number; if two RFCs collide on a number in flight, the later-merged one renames.

## Index

| RFC | Title | Status |
|---|---|---|
| [0001](0001-reactive-push.md) | Reactive push — virtual-DOM last mile | implemented |
| [0002](0002-callee-resolution.md) | Callee resolution — bare names to resolved symbols | implemented |
| [0003](0003-coverage-aware-test-gap.md) | Coverage-aware test-gap analysis — consume coverage.json, graph-enrich gaps | implemented |
| [0004](0004-stdlib-method-resolution.md) | Stdlib method resolution — classify bare stdlib method names | implemented |
| [0005](0005-external-method-resolution.md) | External-library method resolution — classify bare external method names | implemented |
| [0006](0006-context-progressive-disclosure.md) | Context progressive disclosure — lean nav context, opt-in graph | implemented |
| [0007](0007-builtin-method-resolution.md) | Builtin method resolution — classify qualified-builtin method calls | implemented |
| [0008](0008-multilang-method-classification.md) | Multi-language method classification — beyond Python | implemented (Python+Java; Go/JS/TS/C++/Rust via RFC-0010 #346-#350) |
| [0009](0009-nav-context-self-sufficiency.md) | nav context self-sufficiency — answer in one call | accepted (A/B/C implemented #330/#331/#333; measured turn-drop pending) |
| [0010](0010-resolver-language-registry.md) | Resolver language registry — scale the correctness moat to N languages | implemented (foundation #345; first wave go/js/ts/cpp/rust #346-#350) |
| [0011](0011-miswire-audit.md) | Mis-Wire Audit — the run-on-your-repo correctness demo | accepted (console entrypoint shipped; CLI subcommand + pre-seed + README surgery tracked) |
| 0012 | Eliminate TOON/JSON metadata duplication in MCP responses | removed (97274bdd) |
| [0013](0013-facade-dropped-param-visibility.md) | Facade dropped-parameter visibility — `ignored_params` surface | superseded by RFC-0036 |
| [0014](0014-instant-edit-safety.md) | Instant edit safety — test-noise partition, test-map, and co-change | accepted (Phase A #461; Phase B #463; Phase C #466; integration test + DF-16 dogfood deferred) |
| [0015](0015-instant-uml-family.md) | Instant UML family — scoping fixes + activity/state diagrams | implemented (Phase 1 #462; P2-A #472; P2-B #475; v1.23.0) |
| [0016](0016-semantic-symbol-search.md) | Semantic symbol search via sqlite-vec in `.ast-cache` | rejected (data-driven; pilot NO-GO at deployment scale, #517) |
| [0017](0017-test-effectiveness-mutation-and-value-invariants.md) | Test effectiveness — mutation scoring, value invariants, outside-the-loop authorship | accepted (owner 2026-06-14; phase 1 = mutation baseline) |
| 0018 | Correct TOON wire + envelope normalization — the real token win | removed (97274bdd) |
| [0019](0019-complexity-single-source-of-truth.md) | Cyclomatic complexity — one source of truth | accepted (#1099, #1101, #1102 shipped via the extractor; RFC dispatcher/shared-definition criteria open) |
| [0020](0020-sqlite-canonical-knowledge-graph.md) | SQLite-canonical knowledge graph | draft |
| [0021](0021-real-world-competitive-benchmark.md) | Real-world competitive benchmark | draft |
| [0022](0022-task-outcome-apis.md) | Static task outcomes by primitive orchestration | draft |
| [0023](0023-edge-evidence-confidence-freshness.md) | Edge evidence, confidence, and freshness | draft |
| [0024](0024-default-dependency-split.md) | Default dependency split, descriptive post-hoc baseline | draft |
| [0025](0025-instant-causal-proprioception.md) | Instant causal proprioception for agent change intelligence | draft |
| [0026](0026-no1-010b-agent-change-outcome-benchmark.md) | NO1-010B agent change-outcome benchmark (VCSR) | draft |
| [0027](0027-agent-secretary-and-calibration.md) | Secretary layer — instant answers, comprehension, calibrated learning | draft |
| [0028](0028-measuring-claimed-properties.md) | Measuring the properties we already claim (honesty invariants) | draft |
| [0029](0029-does-this-test-constrain-this-code.md) | "Does this test constrain this code?" — interactive mutation query | draft (impl merged #1327; 11/18 AC verified 2026-10-13) |
| [0030](0030-pulse-source-evidence.md) | Pulse source-version evidence | draft (impl merged #1404; 2/7 AC verified 2026-10-13) |
| [0031](0031-bounded-verification-execution.md) | Bounded verification command and plan replay | draft (impl merged #1407; 2/7 AC verified 2026-10-13) |
| [0032](0032-index-writer-ownership.md) | Index writer ownership and obsolete-candidate fencing | accepted (revision 1, 2026-10-14; tracked #1554) |
| [0033](0033-native-search-independence.md) | Native search independence | accepted |
| [0034](0034-optional-search-backend-qualification.md) | Optional search backend qualification | draft |
| [0035](0035-trusted-reactive-feedback.md) | Trusted reactive feedback | implemented (#1492) |
| [0036](0036-agent-native-core-workflow.md) | Agent-native core workflow | draft |
| [0037](0037-live-text-search-action.md) | Live text search action | implemented (#1531, v2.2.0) |
| [0038](0038-annotated-receiver-resolution.md) | Annotated receiver resolution | draft (#1618) |
| [0039](0039-incremental-index-certification.md) | Incremental index certification | accepted (owner 2026-10-20; tracked #1718) |
| [0040](0040-proof-carrying-completeness.md) | Proof-carrying completeness for nav callers | draft (implemented with this RFC) |
| [0041](0041-unified-evidence-carrying-query-language.md) | Unified, evidence-carrying query language (`search action=uql`) | draft |
| [0042](0042-resident-callers-substrate.md) | Resident call graph and check substrate for `nav callers` / `callees` | draft (#1855) |
| [0043](0043-warm-callers-after-resident-graph.md) | Warm `nav callers` after the resident graph — measured cost and next steps | draft (#1855; opt-in prototype) |
| [0044](0044-absence-certificates.md) | Absence certificates — answer "it is not there" with proof | implemented (#1939) |
| [0045](0045-backfill-retry-budget.md) | Retry budget for the self-healing backfill pass | superseded (record lifecycle fixed it) |
| [0046](0046-shared-call-candidates.md) | Share repeated call candidates without changing reachability | implemented (#2115, #2116) |
| [0047](0047-trust-scoreboard.md) | Trust scoreboard — measure "trust TSA over grep" for `nav callers` in CI | accepted (2026-12-26; phase 1 next) |
| [0048](0048-graph-studio-evidence.md) | Graph Studio call traces and reproducible change verification | draft (#2170) |

## Roadmap

- [ROADMAP-change-verification.md](ROADMAP-change-verification.md) — the five delivery phases for Graph Studio, PR impact and shared verification evidence, with acceptance criteria and links to [#2170](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2170).
- [ROADMAP-no1-agent-trust.md](ROADMAP-no1-agent-trust.md) — active No.1 program: trusted Agent change intelligence, evidence gates, team topology, and 90-day task ledger. Its real production canary remains bounded E0; E1 is a separate qualification and E0–E3 emit no public claim.
- [ROADMAP-beyond-codegraph.md](ROADMAP-beyond-codegraph.md) — historical strategy and completed correctness-moat work.
- [ROADMAP-agent-native-workbench.md](ROADMAP-agent-native-workbench.md) — five-step Agent core workflow, trust-first milestones, and executable qualification gates.
