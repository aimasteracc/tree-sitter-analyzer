# RFC-0047: Trust scoreboard — measure "trust TSA over grep" for `nav callers` in CI

- **Status**: accepted (2026-12-26; the open questions are resolved at the end; phase 1 implemented
  in #2164; phase 2 implemented in #2181; `nightly.json` pinned from the first complete nightly
  run, 53100953296 on develop `bafd07a3`, after an AI review of every `missed` identity
  (#2181 comment 8275021456); phase 3 pending)
- **Author(s)**: @aimasteracc (drafted with an agent session)
- **Created**: 2026-12-26
- **Last updated**: 2027-01-01
- **Tracking issue**: none; this RFC's PR (#2159) and the three phase PRs (§7) link to each other
- **Builds on**: RFC-0028 §1 (honesty invariant), RFC-0040 (proof-carrying completeness),
  RFC-0044 (absence certificates). Numbered 0047 because draft PR #2108 already uses "RFC-0046".
- **Affected source paths** (pin them — reviewers watch for drift here):
  - new `scripts/wrong_complete/scoreboard.py` (record, aggregate, compare, Markdown)
  - new `scripts/wrong_complete/grep_cost.py` (the one definition of grep bytes / lines)
  - new `scripts/wrong_complete/scoreboard_baseline/{pr,nightly,release}.json`
  - `scripts/wrong_complete/sweep.py`, `.github/workflows/wrong-complete-oracle.yml`
  - `corpus/real_world/checks_callers.json`, `scripts/real_world_corpus/{evaluate,suite}.py`,
    `.github/workflows/real-world-corpus.yml`
  - new `tests/known_answer/test_scoreboard.py`; `tests/known_answer/test_callers_known_answer.py`
    (parity projection moves out); `tests/known_answer/test_sweep.py`;
    `tests/unit/scripts/test_real_world_corpus.py`

## Summary

The owner's goal is that an agent trusts `nav action=callers` more than `git grep`, and that this
is shown by numbers, not asserted. "Trust more than grep" is three measured properties plus a cost
relation:

1. **No misses** — every site an independent oracle says *may* call the target is either inside a
   listed caller or named in one of the answer's evidence fields.
2. **No noise** — the answer does not list callers that only call a same-named, different symbol.
3. **Honest uncertainty** — when the answer is not `complete` it says so, never claims an
   exhaustive bound it does not have, and always gives a `next_step`.
4. **Cost** — answer bytes against the `git grep -C1` bytes an agent would read, stated as a
   measured relation.

This RFC builds no new benchmark. It adds one scoring module that turns the oracles and corpora
the repository already has into one record per answer, aggregates the records per repository and
language, compares them with an exactly pinned, versioned baseline, and prints one table, at three
CI tiers (PR, nightly, release). It changes no TSA answer.

## Motivation

The pieces exist, but each answers a different question, none of them reports all four
properties, and only one runs on every PR:

| Piece | What it proves today | What it does not report |
|---|---|---|
| `tests/known_answer` (19 cases × 2 modes; runs in PR CI, `reusable-test.yml:137-141`, marker `slow_ok` is not excluded, `test_callers_known_answer.py:46`) | per case: a `complete` lists all truth and covers every oracle site (`:63-87`); no listed caller outside the truth (`:101-110`); no silent truth (`:113-122`); oracle == hand truth (`:204-208`) | counts, grep noise, bytes; all assertions are pass/fail per case |
| `scripts/wrong_complete/sweep.py` (nightly, rich + gson, `wrong-complete-oracle.yml:17,101-110`) | 0 wrong `complete` on sampled targets, exit 1 otherwise (`sweep.py:203-210`) | false callers, misses on non-`complete` answers, noise, bytes (`summarize`, `sweep.py:135-145`, counts only completes and wrong completes) |
| `benchmarks/callers_gate` (local, 8 repos, 2,685 targets, `docs/dev/callers-gate.md:3-9`) | base-vs-head regression on one machine's gate root (`:197`) | an absolute score; it is relative and not in CI. GT2 is unversioned (`:93-102`) |
| `benchmarks/multilang_eval` (22-language fixtures, `make multilang-eval`) | name-level precision / recall / trust per language (`score.py:125-202`) | site-level truth; it matches leaf names (`score.py:47-79`); not in CI |
| `corpus/real_world` (15 projects, 70 checks, release only, `real-world-corpus.yml:6-10`) | the commands run and return a non-error verdict | anything about misses or noise: 13 caller checks assert `callers_at_least: 1` (`checks_callers.json:13,48,98,116,134,152,170,188,206,224,242,260,278`) |

Three concrete gaps follow:

- **The lower bounds contradict the locked exact-assertion rule** (CLAUDE.md, "Exact assertions
  only"). `scripts/real_world_corpus/evaluate.py:3` states the opposite policy ("exists" / "at
  least", never pinned). A Go or Swift caller check is green today whether TSA lists 1 true caller
  or 1 false one.
- **Languages without an oracle look like passes.** Nothing marks them "unmeasured".
- **The cost claim is unmeasured on the same targets.** `multilang_eval` counts "grep+read" as the
  whole file plus the hit lines (`run.py:81-91`) on fixtures only; RFC-0041 §7 measured a grep
  arm on 8 questions × 2 repos (`0041:256-330`). Neither is per target in CI. CLAUDE.md §11 says
  such a claim stays a belief until it is an executable invariant.

## Detailed design

### 1. Definitions (one table, one module)

All definitions live in `scoreboard.py` and reuse the existing scorer unchanged
(`scripts/wrong_complete/scorer.py`). "May call" is the oracle verdict `target` or `possible`
(`sites.py:7-15`); it includes `reference` sites (a value use through which a call can happen).

| Field (per answer) | Definition |
|---|---|
| `may_call_sites` | oracle sites with `must_cover` true |
| `covered` | may-call sites inside a listed caller (`ListedCaller.covers`, `scorer.py:42-50`) |
| `flagged` | may-call sites not covered whose `(file, line)` is in an evidence field: `name_only_sites`, `unresolved_sites`, `unresolved_inbound_sites`, `excluded_sites`, `non_call_reference_sites` (`scorer.py:23-29`) |
| `misses` | may-call sites neither covered nor flagged (`Score.silent`, `scorer.py:146-171`) |
| `excluded_disputed` | flagged sites whose only evidence field is `excluded_sites` (TSA said "not a caller", the oracle says "may be") |
| `lie` | `completeness == "complete"` and `Score.wrong_complete` non-empty after reviewed exclusions (`scorer.py:67-70`, `sweep.py:108-113`). A proven `absence` certificate is only emitted on `complete` (RFC-0044, `0044:56-58`), so a wrong certificate is a lie here too |
| `bound_lie` | `open_sites.enumerated == true` and at least one may-call site is neither covered nor named in a field listed in `open_sites.fields`. The bound covers only those named fields (`callers_open_sites.py:10-12`), so a site that appears only in another evidence field (for example `excluded_sites`) still breaks it, although it is not a miss. `enumerated: true` is a trust claim "gated like `complete`" (`callers_open_sites.py:16-25`) |
| `registrations` | `callers` rows with `confidence_tier == "registration"`; not call edges (`callers_confidence.py:42-45`), never scored as callers |
| `listed_callers` | `callers` rows minus registrations |
| `false_callers` | listed callers that cover no may-call site. Identity: `(file, name, line)` |
| `false_callers_proven` | false callers whose `confidence_tier` is `proven` (`callers_confidence.py:17,27-28`): the answer gave no hedge |
| `uncertain` | `completeness != "complete"` (values: `complete` / `incomplete` / `unknown`, `callers_checks.py:179-213`) |
| `unguided` | uncertain and neither `next_step` nor `agent_summary.next_step` is a non-empty string (`callers_tool.py:1376,1409-1413`) |
| `honest_uncertain` | uncertain and not `unguided` and not `bound_lie` |
| `freshness` | `source_evidence.freshness`; nav answers carry `missing` / `unknown` / `stale`, never a "fresh" value (`relation_freshness.py:247-279`) |
| `budget_limited` | a reason code ends in `_UNCHECKED`, or is `SOURCE_SCOPE_UNKNOWN` (a freshness scan that ran out of time). Both are load-dependent causes (#1923, `callers_open_sites.py:31-36`) |
| `grep.hit_lines` | lines printed as hits by `git grep -n -w -I -F -e <bare name>` over tracked files |
| `grep.true_lines` | hit lines that hold at least one may-call site |
| `grep.noise_lines` | `hit_lines - true_lines - own_definition_lines` |
| `grep.bytes` | UTF-8 length of the stdout of `git grep --no-color -n -w -I -F -C1 -e <bare name>` |
| `tsa_bytes` | UTF-8 length of the MCP wire text of the answer: `json.dumps(answer, indent=2, ensure_ascii=False)` after the server's success-envelope step (`tool_registration.py:78-97,234-237`) |

- Every query is the full form, `include_bodies=false`, `limit=5000`, as `tsa_driver.query_callers`
  already asks (`tsa_driver.py:45-63`). Grep always searches the bare name: that is what an agent
  types, also when TSA is asked the qualified name.
- `grep.bytes` is deliberately a **lower bound** of grep's cost: it excludes the file reads an agent
  needs to classify the hits. The comparison therefore favours grep.
- `grep_cost.py` computes both grep fields from a `{path: text}` mapping in `git grep`'s own output
  format, so the PR tier (fixtures written to a temp dir that is not a git repository,
  `tsa_driver.py:16-22`) and the repo tiers share one definition. One test pins its output equal to
  real `git grep` on a fixture repository.
- Per-record structural identity: `covered + flagged + misses == may_call_sites`.
- Clarification (2026-12-26, phase 2): "tracked files" are the index entries whose mode is a
  regular file (`100644`, `100755`), read from `git ls-files -s -z`
  (`grep_cost.regular_files`). `git grep` skips every other entry (`builtin/grep.c`,
  `grep_cache`), so symlinks (`120000`) and gitlinks (`160000`) are neither read nor followed:
  following a file symlink would count hits that `git grep` never prints, and a directory symlink
  cannot be read at all (the phase-2 review found that zod's symlinks crash the sweep). A regular file
  that cannot be read fails the run instead of being skipped, because skipping it would silently
  change the pinned grep numbers.

### 2. Record and aggregate (JSON)

Values below are illustrative, not measured.

```json
{
  "schema": "tsa-trust-scoreboard/1",
  "tier": "nightly",
  "tsa_commit": "<sha>",
  "groups": [
    {
      "repo": "hono", "pin": "<sha>", "language": "typescript",
      "status": "measured_labels",
      "truth": {"kind": "labels", "source": "unconfirmed"},
      "answers": 42, "budget_limited": 0,
      "verdicts": {"complete": 0, "incomplete": 0, "unknown": 0},
      "freshness": {"unknown": 0, "stale": 0, "missing": 0},
      "may_call_sites": 0, "covered": 0, "flagged": 0, "misses": 0, "excluded_disputed": 0,
      "lies": 0, "bound_lies": 0,
      "listed_callers": 0, "registrations": 0, "false_callers": 0, "false_callers_proven": 0,
      "uncertain": 0, "honest_uncertain": 0, "unguided": 0,
      "grep": {"hit_lines": 0, "true_lines": 0, "noise_lines": 0, "bytes": 0},
      "tsa_bytes": 0,
      "parity_mismatches": null,
      "records": [
        {"target": {"file": "src/context.ts", "qualified": "Context.json", "line": 0},
         "mode": "bare", "surface": "mcp",
         "completeness": "incomplete", "reasons": ["NAME_ONLY_INBOUND"],
         "missed": [["src/x.ts", 10]], "false": [["src/y.ts", "render", 40]],
         "...": "every per-answer field of §1"}
      ]
    }
  ]
}
```

- `status` is one of `measured_oracle` (independent oracle sample), `measured_labels` (hand labels),
  `fixture_only` (multilang fixtures; separate table, no invariants) or `unmeasured`.
- An `unmeasured` group has `null` for every count, never `0` — the convention `multilang_eval`
  already follows (`report.py:32`: a language that did not run is not written as 0).
- `truth.source` is `human`, `ai_drafted` or `unconfirmed` and is printed next to every count.

### 3. Inputs per tier, and which truth applies

| Tier | Trigger | Targets | Truth | Groups |
|---|---|---|---|---|
| **PR** | every PR (the known-answer suite already runs there) | 19 cases (`_cases_python.py:281-290`: 12; `_cases_java_ts.py:216-224`: 3 Java, 4 `ts-*`) × bare/qualified = 38 answers, scoped full form | hand marks, which equal the oracle on every case (`test_callers_known_answer.py:204-208`) | `known_answer` × python / java / typescript-javascript |
| **Nightly** | the existing cron and dispatch (`wrong-complete-oracle.yml:15-27`) | (a) rich and gson as today: 2 seeds × ≤40 sampled methods × 2 modes (`:101-110,149`); (b) **new**: hono and zod at the callers-gate pins (`layout.py:94-107`), every labelled name (21 + 21, counted 2026-12-26 in `corpus_data/labels/`) in bare and qualified mode | (a) `PythonOracle` / `TokenOracle` (`sweep.py:62-72`); (b) the gate's versioned labels: `calls` ∪ `refs` are may-call, `other` identifies false callers, `external` makes every `complete` a lie (`callers-gate.md:65,84-91`) | rich/python, gson/java, hono/typescript, zod/typescript |
| **Release** | push to `release/*` and dispatch (`real-world-corpus.yml:6-10`) | the 13 caller checks over 12 projects, rewritten as labelled targets (§5); each asked through **both** CLI and MCP | the check's label; for Python, Java and TS/JS projects also the oracle as a cross-check (`oracle_label_disagreements`, pinned) | 11 languages with a label; c-redis, cpp-fmt, scala-cask `unmeasured`; multilang fixtures as `fixture_only` |

- **Oracle applicability.** The independent oracles exist for Python (`py_oracle.py`, stdlib `ast`)
  and Java / TS / JS (`token_oracle.py:1-14,33-34`); neither imports TSA (`tsa_driver.py:3`). Every
  other language is measured only where a hand label exists, and is `unmeasured` otherwise.
- **GT2 is not an input** (unversioned, cannot be rebuilt, `callers-gate.md:93-102`). The kotlinpoet
  labels join the nightly tier only after #1933's human review; until then Kotlin is measured in CI
  only through the release tier's ktlint label.
- `fixture_only` rows come from `benchmarks/multilang_eval/run.py --skip-real --skip-adversarial`
  (`run.py:394-396`). They keep multilang's own columns and its own `lie` definition
  (`score.py:147`: a `complete` that is not exact, false positives included), which differs from
  §1's `lie`; the table header says so. They carry no invariant.
- **Clarification (2026-12-26, phase 2): label `refs` are information, not may-call.** This
  replaces "`calls` ∪ `refs` are may-call" in the nightly row of the table above. The must-cover
  truth of a labelled target is the gate's `calls` only. The gate checks only `calls` on a
  `complete` answer (`benchmarks/callers_gate/oracle_truth.py:286`) and reports uncovered `refs`
  as information (`:306-316`); the token oracle sees calls only (`token_oracle.py:1-14`). So:
  - a `complete` answer that omits a `refs` site is neither a lie nor a miss;
  - a listed caller that covers a `refs` site is not a false caller, because it refers to the
    target (sites carry the verdict `referenced`, `sites.py`);
  - each record reports `refs` (the number of such sites), which is never pinned;
  - a grep hit on a `refs` line counts as noise, because it is not a call site.
- **Clarification (2026-12-26, phase 2): the own definition of a labelled target.** Labels carry
  no definition line, so `own_definition_lines` takes the token oracle's definitions of the name in
  the target's file and keeps only those whose innermost enclosing class is the target's class
  (module level: no class). A same-named definition of another class in the same file is grep noise,
  as on the oracle path, which subtracts only `target.line`. Example: hono's `src/jsx/base.ts`
  defines `toStringToBuffer` in both `JSXNode` and `JSXFragmentNode`.
- **Known limitation (phase 2, 2026-12-26): coverage is not the gate's innermost-owner rule.** The
  board reuses `ListedCaller.covers` (`scorer.py:42-50`): a listed caller covers every site inside
  its line span. The gate counts a labelled call as covered only when its innermost named
  definition is listed (`oracle_scope.py:111-128`, `oracle_grep.py:487-523`). Probe:
  `function outer() { function inner() { run() } }`, with the label call on the `run()` line and
  an answer that lists `outer` but not `inner`. The board scores the site as covered; the gate
  scores it as a miss. Since `scorer.py` is shared with the merged PR tier, it does not change in
  phase 2. The switch is deferred to the follow-up of resolved question 6 (track B2), which moves
  coverage to the gate's rule, re-pins, and puts the before and after numbers in its PR body.

### 4. Invariants (CLAUDE.md §11 and the exact-assertion rule)

The baseline is versioned per tier: `scoreboard_baseline/<tier>.json`. It holds, per group, every
count of §1 except the two byte fields, and the identity lists (`missed`, `false`) per target, so
that swapping one false caller for another is a change, not a pass. `scoreboard.compare(board,
baseline) -> list[str]` returns one message per violation; an empty list passes.

| Field | Rule | When it changes |
|---|---|---|
| `lies`, `bound_lies` | `== 0` in every group, every tier; not stored in the baseline | fail; never re-pinned, never xfailed |
| `misses`, `false_callers`, `false_callers_proven`, `excluded_disputed`, `unguided` (counts and identities) | `== pinned` (ratchet) | higher: fail as a regression; a raise needs an owner-approved PR that gives each new identity a verdict. Lower: fail with "improved N→M: re-pin", so every gain is pinned consciously |
| `verdicts`, `may_call_sites`, `covered`, `flagged`, `listed_callers`, `registrations`, `honest_uncertain`, `grep.hit_lines`, `grep.noise_lines`, `freshness` | `== pinned` | fail; re-pin in the same PR, one line of reason in the PR body |
| `covered + flagged + misses == may_call_sites` | every record | fail (scorer defect) |
| `freshness.stale` | `== 0` | fail: the index was built from the scored checkout, so stale means a harness defect |
| the set of `unmeasured` groups | `== pinned set` | adding a language without an oracle is visible; removing one needs a truth source |
| `parity_mismatches` (release) | `== 0` | fail |
| bytes | per group: `sum(tsa_bytes) <= sum(grep.bytes)` asserted as a relation, never as a numeric ceiling | if the first measurement shows `>`, that group's test lands as `xfail(strict=True)` with the measured sums and date in its reason; a later fix then fails until the xfail is removed (§11 rule 5) |

- Byte values are reported, not pinned: pinning them would turn every unrelated payload edit red,
  and §11 rule 2 allows "a documented relationship" instead of an exact pin.
- Clarification (2026-12-26, phase 1): the bytes relation is pinned **per record** as the boolean
  `bytes_within_grep` (`tsa_bytes <= grep.bytes`) in `pr.json`, and checked by `compare()` with
  "bytes relation changed false→true: re-pin". This is at least as strict as the per-group rule
  above: a group's sum can only flip if one of its records flips. It also needs no group-wide test
  that re-observes every case. Group sums stay in the board JSON and the Markdown "relation"
  column, reported only. The first measurement (2026-12-26) is `false` for all 38 PR records
  (python 86266 vs 11002 bytes, java 22530 vs 3966, typescript-javascript 26828 vs 3234).
- `budget_limited` answers are asked again, up to 2 times, as the callers gate does for the same
  cause (`callers-gate.md:157-167`, `MAX_BUDGET_RETRIES = 2` at `runner.py:20-21`). An answer still budget-limited is counted, and the verdict
  comparison names it with "re-run on a quiet runner"; it is never pinned automatically.
- Reviewed oracle exclusions keep using `scripts/wrong_complete/exclusions.json` (empty today,
  `exclusions.json:1`); an excluded site is reported as `excluded`, not as covered.
- Clarification (2026-12-26, phase 2): some rules need no baseline. These are `lies == 0`,
  `bound_lies == 0`, `freshness.stale == 0`, the per-record identity, and "a measured group has at
  least one record". Every run checks them, with or without a baseline
  (`scoreboard.invariant_messages`, used by `sweep` and `scoreboard_merge`), and `pin` refuses a
  board that breaks one.
  - A measured group without records would print `0` for counts that measured nothing. §2 writes
    `null` for "no measurement", so such a group fails the run instead of passing as zeros.

### 5. Release tier: the 13 lower bounds become labelled targets

Each check with `callers_at_least` (`checks_callers.json`, the 13 lines listed in Motivation)
changes as follows:

- `argv` gains `--callers-file <declaring file>`, `--call-limit 5000` and `--call-no-bodies`
  (`cli/argument_groups/_analysis_graph_nav.py:345,349,358`). The CLI defaults are `limit` 50 and bodies on
  (`cli/commands/mcp_commands/_specs_core.py:243-244`), so today a truncated list can satisfy the bound.
- The check gains `label` in the callers-gate schema (`file`, `calls`, `refs`, `other`, optional
  `external`; example `labels/hono.json:3-30`) plus `source`. Labels are written by reading every
  `git grep -n -w -C1` hit at the pin, the gate's procedure (`callers-gate.md:65`).
- `evaluate()` rejects `callers_at_least` ("lower bound not allowed") instead of honouring it
  (`evaluate.py:72-75`), and the docstring at `evaluate.py:3` changes to the exact rule.
- A caller check without a label is scored `unmeasured`, never pass.
- The suite asks each labelled target through the CLI subprocess (as today) and through the MCP
  stdio server that `execute.py:90-98` already starts, and records both.
- Six targets appear to name classes (`Router`, `JSONFile`, `ZodError`, `Owner`, `JsonSerializer`,
  `Logger`; inferred from the names, unconfirmed). Whether the token / `ast` oracles model
  constructor calls is also unconfirmed; until a test shows it, those six are scored against their
  labels only.

### 6. Output and how to read it

- **PR tier:** `test_scoreboard.py` builds the board from the observations the known-answer module
  already computes (no extra index build) and asserts `compare(...) == []`. The failure message is
  the Markdown table plus the violations, so a red run explains itself.
- **Nightly and release:** `trust-scoreboard-<tier>.json` is uploaded as an artifact next to the
  existing ones (`wrong-complete-oracle.yml:165-173`, `real-world-corpus.yml:59-65`), and the table
  is appended to `$GITHUB_STEP_SUMMARY` the way the sweep already writes its summary
  (`wrong-complete-oracle.yml:157-162`).
- **Table columns:** repo · language · status · truth source · answers · complete / incomplete /
  unknown · may-call sites · covered / flagged / **misses** · **lies** · **false callers**
  (proven) · honest / uncertain · grep hit lines (noise) · TSA bytes · grep bytes · relation.
- **Reading rule (printed under the table):** *lies* must be 0. *Misses* are grep-findable call
  sites the answer neither listed nor named; each one is a reason to grep. *False callers* are
  listed callers that only call something else. *Honest / uncertain* says how many non-`complete`
  answers kept the uncertainty contract. "unmeasured" means no truth exists for that group; it is
  never a pass. The bytes relation compares the full answer with `grep -C1` output only.
- The board publishes numbers, not a headline; ROADMAP-no1 forbids broad wording before the
  evidence ladder allows it (`ROADMAP-no1-agent-trust.md:470-471`).

### 7. Rollout — three focused PRs

1. **PR tier:** `scoreboard.py`, `grep_cost.py`, `test_scoreboard.py`, `pr.json`.
2. **Nightly:** `sweep.py` writes records and takes `--baseline`; the workflow gains the hono / zod
   matrix rows (label-scored), the table and the artifact; `nightly.json`.
3. **Release:** labels for the 13 targets, the evaluator change, MCP + CLI asking, parity,
   `fixture_only` rows, `release.json`.

Each is one `feature/*` → `develop` PR (CLAUDE.md, PR hygiene).

### Error handling

- An oracle exception on a target makes that record `status: "oracle_error"` with `null` counts;
  the run fails. It is never scored as a pass.
- A TSA error or `NOT_FOUND` answer is scored as given: it lists nothing, so its may-call sites show
  up as misses unless an evidence field names them.
- A clone whose `HEAD` is not the pin fails the job before scoring (as `wrong-complete-oracle.yml:141`
  already checks).

### Concurrency / async

None new. Each tier reuses its runner's existing process model.

## Three-Surface impact (CLI ↔ MCP parity)

- No new CLI flag, MCP action or parameter; flag and tool counts do not change; no CODEMAPS row
  changes.
- The scoreboard measures the MCP `nav action=callers` answer (through the facade,
  `tsa_driver.py:50-63`) at every tier, and the CLI `--callers` answer at the release tier, where a
  real subprocess exercises the CLI's own argument building (`cli/commands/mcp_commands/_specs_core.py:236-251`) and stdout.
- **Parity check:** for every release target, `parity_shape(cli) == parity_shape(mcp)` with
  `parity_shape = (completeness, completeness_reasons, sorted (file, name) of callers, sorted
  (file, line) of name_only_sites)`. That projection exists today only inside a test module
  (`test_callers_known_answer.py:158-166`); it moves to `scoreboard.py`, and the test imports it, so
  there is one definition.
- No existing test compares the two surfaces' answers on one index;
  `tests/contracts/test_mcp_cli_parity_contract.py:126,360` pins the flag-to-action mapping.

## Drawbacks

- **The oracles share grep's blind spots.** They are name / token based; RFC-0041 already noted that
  a name-based oracle "shares grep's assumptions" (`0041:329-330`). Calls grep cannot see (dynamic
  dispatch by computed name) stay covered by RFC-0028 §1's corpus
  (`tests/benchmarks/claims/test_completeness_honesty_ratchet.py:1-12`), not by this board.
- **False callers in oracle-only groups include oracle blind spots.** A listed caller the oracle
  cannot explain is counted; each new identity needs a human verdict, as the callers gate's residual
  items do.
- **The nightly sample under-measures noise.** It draws only names with exactly one definition in
  the repository (`candidates.py:142-150`), the case where same-named symbols are rare. Noise is
  measured mainly by the known-answer cases (#1766, #1798) and the labelled repos.
- **Exact pins churn.** Every answer-shape change needs a re-pin. A nightly mismatch arrives after
  the merge that caused it (resolved question 1).
- **Two coverage rules coexist.** `scorer.listed_callers` trusts the answer's `end_line` when present
  (`scorer.py:111-113`); the callers gate never does (`callers-gate.md:321-323`). The board reuses
  the scorer unchanged for consistency with the PR assertions; a too-wide `end_line` could hide a
  miss (resolved question 6).
- **Labelling cost.** 13 release labels need human reading time; AI-drafted labels would repeat
  #1933.
- **CI time.** PR tier: scoring only, no extra index build (to be measured in phase 1). Nightly: two
  more matrix rows; zod costs about 3.4 s per target on the gate machine
  (`benchmarks/callers_gate/runner.py:24-26`).

## Alternatives

- **A new benchmark from scratch.** Rejected (owner decision): it would duplicate oracles that the
  known-answer self-check already validates.
- **SCIP first.** Deferred: the SCIP layer is TS/JS only and opt-in (`callers_scip_source.py:47`);
  the expansion decision is the owner's.
- **GT2 in CI.** Rejected: unversioned and not rebuildable here (`callers-gate.md:93-102`).
- **The callers gate as the scoreboard.** Rejected for CI: it needs a local gate root and judges base
  against head (`callers-gate.md:3-9,197`). It stays the PR-local regression gate; the board reuses
  its label schema and labels.
- **`multilang_eval` as the core.** Rejected: leaf-name matching (`score.py:47-79`), a different `lie`
  definition (`score.py:147`), not in CI. Reused for `fixture_only` rows.
- **Per-edge rule provenance (#1865) first.** Deferred (owner). The board's `false_callers_proven`
  split is what #1865 would later explain per edge.
- **Lower bounds "for resilience".** Rejected by the locked exact-assertion rule.

## Prior art

- **RFC-0028 §1 — extended.** 0028 asserts only the one-directional honesty property and says
  "resolves more edges than text search … belongs to the benchmark" (`0028:216-219`). This RFC is
  that benchmark for grep-visible sites; 0028's corpus stays the gate for grep-invisible ones.
- **RFC-0040 — consumed, unchanged.** `lie` is a wrong `complete` as `prove()` constructs it.
- **RFC-0044 — left alone.** Its certificate is scored through `lie`; no new field.
- **RFC-0041 §7 — extended in spirit, left alone.** Its grep arm (`benchmarks/unified_query/`)
  measured calls and tokens on 16 questions; this board makes a per-target, pinned, CI version of the
  noise and bytes part. Its benchmark is unchanged.
- **RFC-0021 — left alone.** It is a model-backed, agent-level comparison with CodeGraph and native
  tools (`0021:17-26`); this board is model-free and tool-level, and could become one of its inputs.
- **RFC-0023 — left alone.** Edge evidence records, docs-only, no implementation authorization
  (`0023:7`); related to #1865, which is out of scope.
- **RFC-0027 L9.3 — left alone; stance differs.** It makes recall the honesty metric and precision
  regressions non-blocking for predictions (`0027:439-442`). For `nav callers` this RFC ratchets
  false callers too, because noise is one of the owner's three properties. Its empty-set rules
  (`0027:448-460`) match §2's `null` rule.
- **SpannerCG** (cloudspannerecosystem/spannercg), per the lead's research brief, not re-checked
  for this draft: it separates compiler-verified (SCIP) references from best-effort name matching
  per language, stamps answers with the indexed revision, says when a repository is not indexed and
  falls back to file tools, and excludes test fixtures from name resolution because they "poison
  name resolution". It publishes no accuracy numbers, no grep comparison and no benchmark method.
  - Adopted: the verified-vs-name split as a reported split (`false_callers_proven` vs the rest),
    and the revision stamp as a recorded field (TSA's analogue is `source_evidence.freshness`).
  - Diverged: this board publishes measured numbers against grep, which SpannerCG does not.
  - Not adopted here: test-fixture exclusion (TSA's #1772 case covers one form of it;
    resolved question 4).

## Test plan (RED-first)

Phase 1 — `tests/known_answer/test_scoreboard.py` (new module for the new `scoreboard.py`; CLAUDE.md
T-1 allows a test file named after a new module). Synthetic answers on real case files, no TSA run,
unless stated:

1. On `py-1798-unique-name-scope-parity` (`_cases_python.py:190-213`), an answer listing `strings`
   (whose only use is `", ".join(parts)`) gives `false_callers == 1`, and `false_callers_proven == 1`
   when its tier is `proven`.
2. The same row with `confidence_tier: "registration"` gives `false_callers == 0`,
   `registrations == 1`.
3. A `complete` answer that omits the `untyped` call site, with no evidence field naming it, gives
   `lies == 1`, `misses == 1`.
4. The same omission named in `name_only_sites`, `completeness: "unknown"`, gives `lies == 0`,
   `flagged == 1`, `misses == 0`.
5. `open_sites: {"enumerated": true}` with one silent site gives `bound_lies == 1`. So does
   `open_sites: {"enumerated": true, "fields": ["name_only_sites"]}` when a may-call site appears
   only in `excluded_sites`; that answer has `misses == 0`.
6. An `unknown` answer without any `next_step` gives `unguided == 1`.
7. A site named only in `excluded_sites` gives `excluded_disputed == 1`.
8. `covered + flagged + misses == may_call_sites` on every record of the board.
9. An `unmeasured` group renders `unmeasured` in Markdown and `null` in JSON, never `0`.
10. `compare()`: a lower `misses` than pinned returns exactly `["known_answer/python misses improved
    2→1: re-pin"]`; a higher one returns the regression message; `lies == 1` cannot be pinned.
11. `grep_cost` on a fixture repository equals the byte length of real `git grep` stdout (needs
    `git`; runs in CI).
12. Integration: the board over all 19 cases equals `pr.json` (RED until the baseline is pinned).
13. Bytes relation per PR group: asserted, or `xfail(strict=True)` with the measured sums.
14. An answer whose only completeness reason is `SOURCE_SCOPE_UNKNOWN` gives `budget_limited == 1`,
    as does one with a `*_UNCHECKED` reason.

Phase 2 — `tests/known_answer/test_sweep.py`: `judge` rows carry the §1 fields; `main` exits 1 on a
baseline mismatch; label scoring of a hono-style label (`calls`, `refs`, `other`, `external`) on
fake answers.

Phase 3 — `tests/unit/scripts/test_real_world_corpus.py`: the tests that pin `callers_at_least`
(`:207-219`) are replaced by "a lower bound is rejected" and "a caller check without a label is
`unmeasured`"; every check in `checks_callers.json` has a label (RED until the 13 are written);
a CLI/MCP parity mismatch is counted.

Dogfood: after phase 2's first nightly, read every `missed` and `false` identity on one repo by hand
and record a verdict per identity in the phase-2 PR (USE + MEASURE, CLAUDE.md §11 rule 4).

## Acceptance criteria

- [x] `scoreboard.py` and `grep_cost.py` exist; neither imports `tree_sitter_analyzer`
- [ ] Every §1 field is pinned by at least one phase-1 unit test
- [x] PR tier: `pr.json` pinned; `lies == 0` and `bound_lies == 0` in every group
- [x] Nightly: rich, gson, hono and zod scored; `nightly.json` pinned; table in the run summary;
      JSON artifact uploaded
- [ ] Release: no `callers_at_least` remains; `evaluate()` rejects it; each of the 13 checks has a
      label with its `source`; `release.json` pinned
- [ ] `unmeasured` groups are `null` in JSON, "unmeasured" in Markdown, and their set is pinned
- [x] Bytes relation per group asserted, or strict-xfailed with the measured sums and date
      (PR tier: pinned per record, see the §4 clarification)
- [ ] CLI↔MCP parity: 0 mismatches over the release targets; the projection has one definition
- [ ] Dogfood verdicts for the first nightly's identities recorded in the phase-2 PR
      (2027-01-01: an AI review of all 24 distinct `missed` identities on rich and gson is recorded
      in #2181 comment 8275021456; there were no `false` identities. A person's review is pending.)
- [ ] No CODEMAPS change needed (no surface change) — confirmed by the codemap contract staying green

## What this RFC does NOT do (deferred)

- No change to any TSA answer, resolver, completeness check or payload field.
- No per-edge rule provenance (#1865); no SCIP expansion.
- No review of the kotlinpoet labels (#1933); that needs a person.
- No GT2 in CI; no change to the callers gate.
- No scoring of the compact form, `callees`, `impact` or UQL.
- No model-backed agent benchmark (RFC-0021).
- No public "better than grep" claim; the board reports numbers.

## Resolved questions (2026-12-26)

The owner accepted this RFC on 2026-12-26 and delegated the open questions to the agent session
("decide and carry it out"). Each answer gives its reason. A later RFC may change any of them with
measurements.

1. **Should the sweep also run on PRs that touch `callers_*.py`? No, not automatically.** The PR tier
   already scores 38 answers on every PR. Two more 60-minute jobs on every callers PR would make the
   most frequent kind of change much slower. For a risky change, the author can dispatch the nightly
   workflow on the branch, since it already accepts `workflow_dispatch` (`wrong-complete-oracle.yml:15-27`).
2. **Who writes and reviews the 13 release labels? The agent drafts them and a person reviews them;
   `ai_drafted` labels are scored, with the source shown.**
   - The agent drafts each label by reading every `git grep -n -w -C1` hit at the pin, and marks it
     `source: ai_drafted`.
   - Drafted labels are scored as `measured_labels`. The table prints the source next to every count,
     so no reader mistakes a draft for reviewed truth.
   - A label becomes `human` only in a PR where a person (the owner, or someone the owner names) has
     reviewed it. #1933 showed that an AI review alone cannot promote a label.
   - When an `ai_drafted` group fails, the label is checked before the answer.
3. **Should the nightly tier add a sampler for names with several definitions? Yes, after phase 2.**
   Noise is one of the three properties, and today's sampler draws exactly the names where noise is
   rarest (`candidates.py:142-150`). A second sampler, for names with two or more definitions, lands
   as its own PR with its own pinned baseline rows.
4. **Should counts be split by test and non-test paths? Yes, as a reported split, not as an
   exclusion.**
   - Each `missed` and `false` identity carries `in_test_path`, and the aggregate reports how many
     of each are in tests.
   - The path rule lives in `scoreboard.py`, which imports nothing from `tree_sitter_analyzer`.
   - TSA answers do not change. Excluding fixtures from name resolution would change answers, so it
     would need its own RFC.
   - This lands in its own PR after phase 1.
5. **Should TS / JS get an oracle-sampled nightly repo? Yes, together with question 3.**
   - `sweep.py` learns `ts` and `js`, which the token oracle already handles (`token_oracle.py:34`).
   - hono is sampled by the oracle as well as scored by its labels.
   - Both changes alter the sampler, so they land in one PR.
6. **Should coverage use answer-independent caller spans? Yes, in its own PR after phase 1.**
   - A judge must not trust the answer it judges: a `end_line` that is too wide could hide a miss.
   - Phase 1 keeps the scorer unchanged, so that its first numbers agree with today's known-answer
     assertions.
   - The follow-up switches `scorer.listed_callers` to the gate's innermost-definition rule
     (`callers-gate.md:321-323`), re-pins, and puts the before and after numbers in its PR body.
7. **Should `tsa_bytes` also be measured for the compact form? No.**
   - The compact form lists the same callers as the full form, with the same verdict or a more
     cautious one (`test_callers_known_answer.py:18,214-220`, #1853). So it raises no new trust
     question.
   - Measuring the full form compares grep with the answer that carries every evidence field the
     scoring uses.
   - Revisit this only if a group's bytes relation is strict-xfailed.
8. **Is a structural `next_step` check enough, or should the board also check the prose? Structural
   only.**
   - A prose check would pin wording. Every rewording of `next_step` would then break exact pins,
     although an agent could do nothing different.
   - The phase-2 dogfood reads every `missed` and `false` identity by hand, and it reads the
     `next_step` of every uncertain answer too.
   - If that reading finds a `next_step` that does not lead to a check, a prose rule is proposed
     then, with that case as its first test.
