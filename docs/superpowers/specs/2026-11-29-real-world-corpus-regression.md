# Real-world corpus regression gate

**Status:** implemented (same change)
**Date:** 2026-11-29

## Problem

The v3.1.4 / v3.1.5 fixes came from one dogfood pass over well-known
repositories (the attached report, issues #1967–#1976 and #2009–#2016).
That pass was not rerunnable. A later release can regress caller edges,
signatures, safe-to-edit, symbol search, test-map, or MCP `isError`
while the unit suite stays green.

## Contract

1. `corpus/real_world/manifest.json` lists each dogfood project: repository
   URL, pinned full commit (`commit`), optional `subdir`, optional
   `exclude` globs. Languages covered are the report's pipeline set plus
   Scala (`index_admitted`): Python (psf/requests), JavaScript (express),
   TypeScript (zod and lowdb), Go (gin), Rust (ripgrep), Java
   (spring-petclinic), C# (Newtonsoft.Json), C (redis), C++ (fmt), Ruby
   (sinatra), PHP (monolog), Kotlin (ktlint), Swift (Alamofire), Scala
   (cask). Python is requests; the report did not pin Flask.
2. Checkout is `git init` (once) then `git fetch --depth 1 origin <commit>`
   and `git checkout --force FETCH_HEAD`. A cache whose `HEAD` is already
   that commit is reused. Default cache: `.cache/tsa-real-world-corpus`
   (already gitignored). Override with `TSA_CORPUS_CACHE`.
3. The suite is not part of pull-request CI or the bounded `pytest -q`
   gate. It runs from `make real-world-corpus` and from
   `.github/workflows/real-world-corpus.yml` on push to `release/*` and
   `workflow_dispatch` only.
4. GitFlow release docs require this workflow to be green before the
   version tag (and therefore before merging `release/*` into `main`,
   because that is when the tag is cut).
5. Corpus assertions are presence and at-least checks (a name is listed,
   at least one caller, a verdict is not `NOT_FOUND` / `ERROR`, a phrase
   is absent). Exact caller totals are not the contract: the pinned tree
   is fixed, but a resolver improvement may add edges. This is an
   owner-approved exception to the exact-count ratchet for this suite
   only. Harness tests pin the evaluator's pass/fail reasons with `==`.
6. No README quantitative claim. The suite is not described in README.
   Budgets live only in the manifest (`query_budget_seconds`,
   `index_budget_seconds`, `fetch_budget_seconds`).

## Checks

Issues #1974 (demo version string) and #1975 (uv floor / shallow-clone
docs) are repository-doc fixes. They are not re-checked by cloning
third-party trees.

| Issue | Behavior the suite locks |
|---|---|
| #1967 | Default `--call-path` on gin and redis returns inside the query budget, no traceback |
| #1968 | `--table signatures` on each corpus language, plus redis `scripts/build.sh`, does not report `signatures format not supported`. These checks do not pass `--format json`, because that flag overrides `--table` |
| #1969 | gin `--callers JSON` finds callers; `--codegraph-impact Next` does not say low risk |
| #1970 | `new` counts: lowdb `JSONFile`, zod `ZodError`, express `Router` have callers |
| #1971 | requests `--change-impact` after index has `changed_count` 0 |
| #1972 | MCP `nav` `navigate` / `lineage` accept `function_name=Next` on gin |
| #1973 | `miswire-audit` on lowdb does not print the withdrawn "cleaner" claim |
| #1976 | Path escape is rejected; `x=` reports a parse error |
| #2009 | gin `--callers Next` finds at least one caller |
| #2010 | MCP unknown tool, unknown action, and a misspelled parameter set `isError` true; a missing path stays false |
| #2011 | express signatures include `handle` / `use` / `init` and `send` / `json` |
| #2012 | redis `src/object.c`, fmt `src/fmt.cc`, Newtonsoft `JsonConvert.cs`: `--safe-to-edit` and `--file-health` are not `ERROR` and do not say the file fails to parse |
| #2013 | `new Owner` / `new JsonSerializer` / `new Logger` are caller edges |
| #2014 | `--symbol-search` still finds `processCommand` (redis) and `format` (fmt) as a result entry after the exclude pattern. Search succeeds with `completeness=incomplete`. `source_evidence.reason` may stay `CONSTRAINED_INDEX_SCOPE`. The check fails on `source evidence unavailable`, not on that reason. The echoed `query` field does not count |
| #2015 | gin `--callers Next` is not `NOT_FOUND` |
| #2016 | `--test-map` on `Owner`, `JSONFile`, and `IndentationRule` does not say `symbol not found:` |

Scala is indexed and outlined only. An empty call graph there is the
documented `index_admitted` boundary, not a failing check.

A product failure fails the command (`exit 1`) and is listed. This change
does not patch product code to make a check pass.

## How to run

```bash
make real-world-corpus
```

Optional: `--only <check-id>`, `--cache`, `--report`. `--only` may be
repeated and also matches a project id (that project's index is
included). An unknown selector exits 1 and runs nothing. MCP checks
require `isError` on the tool result; a JSON-RPC error does not satisfy
`isError: true`.

## Harness tests

`tests/unit/scripts/test_real_world_corpus.py` covers manifest shape,
the shallow fetch argv, cache reuse, evaluator decisions, the workflow
trigger, and the GitFlow wording. It does not clone anything.
