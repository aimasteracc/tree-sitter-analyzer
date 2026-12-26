<!-- Generated: 2026-05-22; doc-code re-sync: 2026-08-19 -->
# CLI Codemap

Six installed console-script entry points; the main analyzer and its aliases dispatch through `cli_main.py`.

本机 POSIX 上，MCP 完成初始化后，同一用户、项目根和分析器源码指纹的
`--callers`、`--callees` 自动交给该进程执行。每次请求仍检查索引版本。
没有可用服务时照常在 CLI 进程内执行。可用 `TSA_RESIDENT=off` 显式关闭，
或用 `TSA_RESIDENT=first-use` 延后预热。详见[共享常驻调用图](../specs/shared-resident-navigation.md)。

## Task → Command（先看这张表）

| 任务 | 命令（`--format json` 可加在任意一条上） |
|---|---|
| 找字面量（grep 的替代；零索引） | `--text-search "<literal>"` |
| 找符号定义（含类/方法） | `--symbol-resolve "<symbol>"` |
| 谁调用了它 | `--callers "<symbol>"` |
| 哪些测试覆盖它 | `--test-map "<symbol>"` |
| 改动的测试选择与影响面 | `--change-impact` |
| 文件结构大纲 | `--outline <file>` |
| 类层级（子类/父类/树） | `--class-hierarchy --class-hierarchy-mode subclasses --class-hierarchy-class <Class>` |
| 多跳问题（callers + tests 一次问完） | `--uql "symbol('<symbol>').callers().tests()"` |
| 建索引（图查询的前置） | `--ast-cache --ast-cache-mode index` |
| 只问「有没有变」（≈400 B 的 304） | `--callers "<symbol>" --if-none-match "<answer_etag>"` |
| 只问「变在哪」（增量） | `--callers "<symbol>" --previous-entries-json '<上一轮 callers[]>'` |
| 花一次调用前先问价/问前置 | `--capabilities` · `--capabilities nav.callers` |
| 文件 / 项目健康度 | `--file-health <file>` · `--project-health` |
| 编辑前风险评估 | `--safe-to-edit <file>` |
| 首次接入（暖索引 + 写 agent 配置） | `--setup` |

`--capabilities search.uql` 返回该动作的 MCP 参数模板。将 `example.query` 中的
`<symbol>` 替换为目标符号，再交给 `search` 或作为 CLI 的 `--uql` 参数。
`index_present` 只表示能读到文件记录。要确认索引是否完整，请用 `--codegraph-status`。

两类答案的前置条件不同，选命令前先看这一行：

- **instant tier**（`--text-search` / `--outline` / `--structure`）：零索引，冷仓库也能立刻作答。
- **indexed tier**（`--callers` / `--test-map` / `--class-hierarchy` / `--uql` / `--change-impact` 的图部分）：
  需要先建索引。没有索引时它们会返回 `WARN` + `INDEX_MISSING` + 建索引命令，而不是假装「没有答案」——
  `--callers`/`--call-graph` 在源文件超过 200 时直接拒答，不会静默现场解析整个仓库。

同义入口只保留一个名字；`--symbol-search` 是 BM25 符号检索（**不是**字面量检索），`--text-search` 才是。

`--callers` 的条目同时给两个行号：`line` 是**调用方函数的定义行**（配合 `end_line` 表示函数范围），
`call_site_line` 是**调用发生的那一行**（grep 语义）。要跳到调用现场用后者；模块级调用点
（`<module>`）的 `line` 本来就是调用行，因此没有 `call_site_line`。

响应还带 `answer_etag`（`sha256:…`）：同一索引上重复提问得到同一 etag，作用域源码变化会改变它。
agent 可以按 etag 判断「上一轮的答案还能不能用」，避免重复读取同样的 15 KB。

**增量重问（agent 的主循环）**：同一会话里反复问同一个符号时，不要每次重读 15 KB。

```text
第 1 次   --callers X                              → 保存 answer_etag 与 callers[]
第 N 次   --callers X --previous-entries-json …    → {delta:{added,removed,unchanged_count}} + 完整性证据
只查变化  --callers X --if-none-match <etag>       → {unchanged:true}（命中且未过期才给）
```

任何 stale / 不完整状态都会让这两个捷径失效并回完整答案——ETag 是承诺，不是猜测。

**空答案是带证明的**：`callers` / `test_map` 的空结果会带 `absence`
（`unreferenced` / `entry_point`（仅 console script 精确指向该模块文件）为 `proven`；
`untested` 只是 `possible`（只看直接测试调用方）；证据不全或 stale 时是
`unknown` + `possible` 并点名开放站点）。shebang / `__main__.py` 不构成任何证明。
`NOT_FOUND` 不携带 `absence`。`expires_when.reusable_without_reask` 为 `false`
（世代未知）时不得免问复用，用 `--if-none-match` 重问。

## Entry Points

| Command | Handler | Purpose |
|---|---|---|
| `tree-sitter-analyzer` | `resident.client:main` | Main analysis CLI |
| `tree-sitter-analyzer-mcp` | `mcp.server:main_sync` | MCP stdio server |
| `tree-sitter-analyzer-doctor` | `cli_main:main_doctor` | Main CLI with `--doctor` |
| `code-analyzer` | `resident.client:main` | Main CLI alias |
| `java-analyzer` | `resident.client:main` | Main CLI alias |
| `miswire-audit` | `miswire_audit:main` | Standalone terminal audit; optional Markdown card |

The main analysis CLI and MCP use JSON; TOON has been removed. The standalone `miswire-audit` report is human-readable.

## Command Modules

```
cli/commands/
├── base_command.py             ← shared file-path / output-format args
├── default_command.py          ← no-flag default behavior
├── advanced_command.py         ← --table / --summary / --filter
├── partial_read_command.py     ← --partial-read --start-line N --end-line M
├── query_command.py            ← --query-key, --filter, --output-format
├── structure_command.py        ← --table full
├── summary_command.py          ← --summary
├── table_command.py            ← table rendering helpers
├── mcp_commands/               ← MCP-equivalent CLI flags (parity contract; package)
└── codegraph_index_commands.py ← cache commands: autoindex / full-index / incremental-sync / metrics / knowledge graph index
```

## Flag → Tool Mapping

The MCP/CLI parity contract requires that every MCP tool has a CLI flag. The mapping is
enforced by `tests/unit/cli/test_mcp_commands.py`.

`mcp_commands/__init__.py` 的 `_TOOL_MODULES` 将工具类名映射到实现模块。
分发器只导入选中的工具。新增命令需同时维护命令规格和映射，默认参数应从轻量模块取得。

Categories of CLI surface:

### Structural Analysis
- `--table full|signatures` — full structural AST table (compact/csv removed as useless, 2026-09-06)
- `--summary` — one-screen summary
- `--partial-read --start-line N --end-line M` — extract range

### Querying
- `--query-key methods|classes|imports|...` — predefined queries
- `--filter "public=true"` — field filter
- `--query-string "(method_declaration) @m"` — raw tree-sitter query
- `--text-search QUERY` — bounded no-index live literal search; scope with `--text-search-root`, choose case mode or whole-word matching, and filter paths with repeatable include/exclude globs. MCP twin: `search action=text`

### Project-Level
- `--overview` — snapshot
- `--project-health [--project-health-scan-max-files N]` — health-score distribution; N is the unindexed scan budget (default 500), distinct from the detail-list `--max-files`
- `--smart-context` / `smart-context FILE` — SMART workflow context
- `--change-impact` — blast radius (`--change-impact-resource-profile local_low_impact` emits nice/xdist-capped local pytest commands plus the original CI command); it preserves the legacy live-analysis route and never enables frozen capture implicitly.
- Frozen workspace/staged snapshot capture is an explicit same-process MCP argument (`capture_diff_snapshot=true`); `edit action=release_snapshot` closes its ID+lease in that long-lived process. RFC-0022 Phase 0 IDs are process-local and intentionally have no cross-process CLI flag (`--diff-snapshot-id` remains absent); one-shot orchestration is Phase A-gated, while legacy CLI file/string/git-ref modes remain distinct.
- `--call-graph` — caller/callee graph

### Code Quality
- `--check-constraints [--constraints-read-only]` — evaluate architecture constraints; read-only mode forwards `persist=false` and never updates violation rows
- `--code-patterns` — smell detection
- `--refactor` — concrete refactor recipes
- `--rename SYMBOL --rename-new-name NAME [--rename-mode preview|apply]` — published v1.29.5 rename; default preview, explicit apply writes source
- `FILE --unreachable-code [--unreachable-code-mode file|project]` — statement-level reachability; project options `--unreachable-code-include-tests`, `--unreachable-code-max-files N`
- `--detect-middleware [--detect-middleware-mode all|summary|lookup]` — middleware chains with `--detect-middleware-framework` and `--detect-middleware-url-prefix`
  - Apply the framework filter in all three modes. Summary counts include only the selected framework. Lookup intersects the framework and URL prefix.
  - Run `tree-sitter-analyzer --detect-middleware --detect-middleware-mode summary --detect-middleware-framework flask --format json` from the project root. The equivalent MCP call is `health` with `{"action":"middleware","mode":"summary","framework":"flask"}`.
  - Each call reflects current files, including additions and removals. Python files without candidate hooks or settings skip parsing. Only AST matches count, so examples in strings and comments do not qualify.
- `--outline` — hierarchical outline (package → class → method, no bodies)
- `--safe-to-edit` — edit risk verdict
- `--file-health` — per-file score
- `--symbol-lineage NAME` — symbol history
- `--refactor-queue [--refactor-queue-top-n N]` — top-N prioritized refactor queue (RFC-0027 §L8): files ranked by `(1 - health/100) * log(1 + churn_30d) * (dead_ratio + 0.1)`, the formula that previously lived only in `.claude/skills/tsa-refactor-queue/SKILL.md`. Each row carries grade, weakest dimension, 30-day churn, dead-symbol count and a concrete action (`split` / `delete dead` / `extract`). Reports `CHURN_UNAVAILABLE` rather than a queue of zeros when the selected AST index has no churn. MCP twin: `health action=refactor_queue`
- `--plan-rename SYMBOL --plan-rename-to NEW_NAME` — minimal edit set for a project-wide rename (RFC-0027 §L8): every definition and reference site an AST-aware rename would touch, plus `files_affected`. **PREVIEW ONLY** — it never writes, and `mode`/`dry_run`/`apply`/`write`/`force` are rejected with `PLAN_RENAME_IS_PREVIEW_ONLY` rather than honoured. MCP twin: `edit action=plan_rename`
- `--verify-plan DESCRIPTOR` — 重新分析并核对完整计划摘要后，顺序执行有界测试批次；计划变化时不启动测试。MCP twin: `edit action=verify`
- `--mutation-probe TEST_NODE_ID --mutation-probe-to FILE:LINENO [--mutation-probe-timeout SECONDS]` — on-demand query: does this test constrain this code? (RFC-0029). Applies one AST mutation at the given source line **in memory** (never writes to disk), runs only the named test in isolation, and returns `constrains` / `does_not_constrain` / `unknown`. Fail-closed: `unknown` on any uncertainty; `constrains` only on `AssertionError`. MCP twin: `edit action=mutation_probe`
- `--self-health` — self-proprioception (RFC-0025 Layer 5): per-`(tool, action)` p50/p95 latency by tier (cold/warm/cached), invocation counts, in-process analysis-cache hit rate, and on-disk AST-index state (selected AST index presence/size/indexed-file count; its hit rate is `null` — that index keeps no hit/miss counters). Scope is the **current process**; a fresh CLI run reports `NO_OBSERVATIONS` (never a fabricated `0.0`). MCP twin: `health action=self`. Durable numbers: `scripts/measure_self_health_baseline.py` → `docs/baselines/rfc0025-l5-latency-<axis>-e0.json`

### Discovery
- `--project-card` — the project card (RFC-0027 §L7): purpose from the README, top code languages, entry points, key config files, and per-module descriptions of the top-level structure. Persistent — built once into `.tree-sitter-cache/project-index.json` and recalled instantly. MCP twin: `project action=card`
- `--detect-routes` — framework route detection

### Cache & Index
- `--ast-cache --ast-cache-mode index|stats|lookup|search|sync|changes|watch_start|watch_stop|watch_status|invalidate` — AST cache ops (project index default cap: 20k files)
- `--ast-cache-include-activation` — opt in to slower temporal git activation during project indexing
- `--ast-cache-include-details` — list every per-file index detail incl. unchanged files (default: counts + at most 50 changed/errored files, #1582)
- `--autoindex [--autoindex-mode status|warm|reset]` — transparent auto-index
- `--full-index [--full-index-mode full|incremental]` — one-shot complete index (default cap: 20k files)
- `--full-index-include-activation` — opt in to temporal git activation during full-index rebuilds
- `--incremental-sync [--incremental-sync-mode sync|changes|status]` — content-hash diff re-index (SHA-256)
- `--knowledge-graph-index [--knowledge-graph-index-mode build|update|status]` — refresh the canonical SQLite code+docs index and optionally materialize LadybugDB; `--knowledge-graph-backend auto|sqlite|ladybug` defaults to LadybugDB when installed and SQLite otherwise; update mode scans the full project safely; `--knowledge-graph-max-nodes 0 --knowledge-graph-max-edges 0` means uncapped materialization
- `--knowledge-graph-serve` — start a local interactive browser service over the materialized knowledge graph; node clicks fetch callers/callees/imports/inheritance/doc links on demand
- `--knowledge-graph-export --knowledge-graph-export-format uml --knowledge-graph-uml-kind class|package|component|sequence` — Mermaid UML exports from the materialized knowledge graph
- `--codegraph-status [--codegraph-status-no-lag]` — index health at-a-glance (CodeGraph parity)
- `--codegraph-metrics` — aggregated cache/call-graph/complexity/health dashboard
- `--parser-readiness` — pre-flight checks

### CodeGraph parity (cross-file intelligence from pre-indexed AST cache)
- `--codegraph-context TASK` — one-call architecture context: entry points, graph, and source blocks
- `--callers SYMBOL` / `--callees SYMBOL` — bidirectional call tracking; add `--call-no-bodies` to return coordinates and metadata without inline source bodies
- `--call-path FROM TO` — BFS path between two functions
- `--symbol-resolve` — go-to-definition / find-all-references
- `--ast-path FILE:LINE` — "what is at file:line?"
- `--symbol-search QUERY` — FTS5 symbol search
- `--codegraph-explore QUERY` — bulk-fetch N related symbols + relmap (CodeGraph parity)
- `--codegraph-query CHAIN` — jQuery-style chained graph query (`semantic('auth handler').has(callees=True, name='auth').uml(direction='TD').answer(compact=True)`)
- `--codegraph-query-compact` — trim duplicate source payloads and empty relationship fields in chained query answers
- `--affected FILE [FILE...]` — list test files transitively affected by changes (CodeGraph parity; closes the last CLI surface gap)
- `--dead-code [--dead-code-max-files N]` — transitive dead functions / unused imports; N is the unindexed scan budget (default 500)
- `--codegraph-overview [--codegraph-overview-max-files N]` — entry points, hubs, dead code, coupling; N is the unindexed scan budget (default 500)
- `--doc-sync` — scan markdown docs for stale file-path references (add `--doc-sync-patterns GLOB...` to scope)
- `--class-hierarchy` / `--dependency-matrix` / `--import-graph` — structural
- `--class-inspect CLASS_NAME` — list all methods defined directly on a class with override detection (`is_override`, `overrides_from`)
- `--codegraph-xref` — multi-dimension cross-reference
- `--codegraph-complexity-heatmap` — cyclomatic complexity heatmap
- `--codegraph-sitemap` — hierarchical project code map
- `--codegraph-visualize` — Mermaid flowchart export, or Graphology/Sigma.js JSON with `--codegraph-visualize-format sigma`
- `--knowledge-graph-export` — Graphology/Sigma.js JSON, standalone HTML viewer, Mermaid UML, raw JSON, or summary export of code files, Markdown docs, symbols, and relationships with `--knowledge-graph-lod package|file|symbol|docs`
- `--uml class|package|component|sequence` — UML-style Mermaid diagram export
- `--code-similarity` — AST-structural clone detection
- `--pr-review diff|staged|branch|pr` — AST diff + semantic classify +
  blast-radius PR review (`pr` mode takes `--pr-review-url URL`)

### Info
- `--show-supported-languages`
- `--list-skills`
- `--list-queries`

## Output Format Selection

`--format json` (global machine-readable envelope):

| Format | Default for | Notes |
|---|---|---|
| `json` | All outputs | jq-pipe friendly, human-readable |
| `text` | `--output-format text` | human-readable output for legacy text paths |
| `table` | `--table` flag | Box-drawing chars, terminal only |

`--format` is intentionally narrower than `--output-format` and `--table`:
use `--format json` for agent envelopes, `--output-format text` for the
remaining human-readable text paths, and `--table full|signatures`
for table rendering. There is no global `--format yaml` mode.

## File Output

Large payloads use `mcp/utils/file_output_factory.py`:
- MCP tools accept `output_file` as an **argument** (not a CLI flag; the main CLI has none)
- `TREE_SITTER_OUTPUT_PATH` env var — auto-spill threshold

## Verification Commands

After any code edit, agents should run the per-change verification command surfaced by
`--change-impact`:

```bash
uv run python -m tree_sitter_analyzer --change-impact --format json
# → look at verification_command (agent_summary.verification_command names it
#   by field when it is longer than 200 characters, #1676)
```

To see why a test was selected, add `--change-impact-include-details` and
look up `test_reasons[changed_path][test_path]`. For `indirect_import`, follow
`via` from the test to the intermediate file that imports the changed module.
The [selection rules](../specs/change-impact-test-precision.md) distinguish
import evidence from filename matches. Neither proves runtime coverage.

The command is tailored to the change: `pytest <specific tests>`, `mypy <touched module>`,
or `git diff --check` for non-code edits.
For explicit pytest targets, a known project exclusion such as `not slow` is
lifted for the `e2e`, `slow`, and `full_language` tiers. Network, benchmark, and
unknown exclusions remain in force. Unsupported or ambiguous configuration
keeps its original selection policy; the default quick gate stays unchanged.
For interactive agent work on a user's machine, add
`--change-impact-resource-profile local_low_impact`; the local
`verification_command` is capped with `nice -n 15` and `pytest -n 2`, while
`ci_verification_command` keeps the original broader command for CI or a queue
boundary.

## See Also

- [`docs/cli-reference.md`](../cli-reference.md) — Full CLI reference (378 unique flags total — this codemap is intentionally categorical, not exhaustive)
- [`docs/CODEMAPS/mcp-tools.md`](./mcp-tools.md) — MCP-side counterpart
- [`tests/unit/cli/test_mcp_commands.py`](../../tests/unit/cli/test_mcp_commands.py) — Parity contract tests
- [`scripts/codemap-sync-check.sh`](../../scripts/codemap-sync-check.sh) — pre-commit gate that blocks a change to the CLI **flag surface** (any `cli/**/*.py`, compared as a set) without a `cli.md` update
