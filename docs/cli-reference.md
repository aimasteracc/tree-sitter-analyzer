# CLI Reference

Complete command-line interface reference for Tree-sitter Analyzer.

## Table of Contents

- [Basic Usage](#basic-usage)
- [Code Structure Analysis](#code-structure-analysis)
- [Query and Filter Commands](#query-and-filter-commands)
- [File System Operations](#file-system-operations)
- [Information Commands](#information-commands)
- [SQL Cross-Platform Commands](#sql-cross-platform-commands)
- [Output Formats](#output-formats)
- [Filter Syntax](#filter-syntax)

## Basic Usage

```bash
uv run tree-sitter-analyzer <file_path> [options]
```

### Agent Workflow Pack

Agents can ask for a ready-to-run SMART workflow command pack before opening a
new queue item:

```bash
uv run tree-sitter-analyzer agent-workflow --format json
uv run tree-sitter-analyzer agent-workflow tree_sitter_analyzer/cli_main.py --format json
```

The JSON and TOON responses include `current_phase`, `phase_order`,
`current_step`, and `recommended_commands`, so agents can tell whether they
should start at project setup (`set`) or jump directly to targeted file analysis
(`analyze`) for an existing queue head. JSON mode also includes per-step
`handoff` metadata (`to`, `condition`, `goal`, `transition_command`) so callers
can assert exact queue transitions. TOON includes a compact `handoffs:` section
with one readable rule per step.

When a target path is supplied, `agent_summary.queue_ledger_command` gives the
scoped `change-impact` command that reports current-queue and out-of-scope dirty
counts.

When the `set` phase is chosen, the pack now also recommends
`agent-skills --format json` and `parser-readiness --format json` so the first
queue cycle starts with skill availability and language-plugin readiness checked
before file mapping.

### Agent Skills Inventory

Project-local skills under `.agents/skills` can be inspected through the same
CLI surface as code-analysis tools. The inventory reports each skill's trigger
text, read order, support files, scripts, context needs, side effects, and gaps
such as missing completion or acceptance guidance. It also returns a
`validation` summary with `status`, blocking/caution/optional gap counts, and
the next metadata fix:

```bash
uv run tree-sitter-analyzer agent-skills --format json
uv run tree-sitter-analyzer agent-skills --format toon
uv run tree-sitter-analyzer --agent-skills --agent-skills-root .agents/skills --format json
```

### Parser Readiness Advisor

Language roadmap work can be inspected before writing a new plugin. The parser
readiness advisor compares local parser dependencies, plugin entry points,
loader mappings, tests, golden masters, and installed parser-package artifacts
such as package version, project/maintenance URLs, binding ABI, parser semantic
version, packaged `grammar.json`, and scanner files:

```bash
uv run tree-sitter-analyzer parser-readiness --format json
uv run tree-sitter-analyzer parser-readiness swift --format json
uv run tree-sitter-analyzer --parser-readiness --parser-readiness-include-supported --format toon
```

### Agent-Friendly MCP Aliases

These aliases are equivalent to the flag-based MCP mirror commands and exist so
agents can call tools in the same order they think about the workflow:

```bash
uv run tree-sitter-analyzer agent-skills --format json
uv run tree-sitter-analyzer parser-readiness swift --format json
uv run tree-sitter-analyzer file-health tree_sitter_analyzer/cli_main.py --format json
uv run tree-sitter-analyzer safe-to-edit tree_sitter_analyzer/cli_main.py --edit-type refactor --format json
uv run tree-sitter-analyzer refactor tree_sitter_analyzer/cli_main.py --format json
uv run tree-sitter-analyzer smart-context tree_sitter_analyzer/cli_main.py --format json
uv run tree-sitter-analyzer change-impact --agent-summary-only --format json
uv run tree-sitter-analyzer change-impact --change-impact-mode staged --change-impact-no-tests --format json
uv run tree-sitter-analyzer change-impact --change-impact-scope tree_sitter_analyzer/cli_main.py --agent-summary-only --format json
uv run tree-sitter-analyzer project-health --max-files 5 --format json
uv run tree-sitter-analyzer --dependencies summary --format json
uv run tree-sitter-analyzer tree_sitter_analyzer/cli_main.py --dependencies file_deps --format json
```

Use `project-health --max-files <n>` when working inside a noisy repository.
It limits detailed file rows, top targets, and the agent backlog so the next
queue head stays compact and intentional.

Project-index commands use one stricter limit contract:
`--ast-cache-max-files`, `--autoindex-max-files`, `--full-index-max-files`,
`--incremental-sync-max-files`, and `--knowledge-graph-max-files` accept only a
positive integer. Omitting the option selects its documented default; zero,
negative values, and booleans are invalid. Zero never means “unlimited” or
“process no files.”

`--full-index` evaluates that limit and all exclude patterns once, then shares
one immutable candidate ordering between its AST and incremental-sync phases.
Its JSON result reports reconciled discovery/selection/processing counts and
warns with `changed_during_run` details when a selected file changes while the
operation is in progress.

Progress goes to stderr. Each phase (extract, write) reports its file count when
it starts and then one line every 100 files with the elapsed time; once two marks
and at least one second have passed, each line also carries the estimated time
left in that phase at the current rate. It is an estimate for that phase only:
the backfill, the full-text index and the certification run after the last line.

The index cache lives in `.ast-cache/` inside the project. The first time TSA
creates it in a git working tree, it appends `.tsa/`, `.ast-cache/` and
`.tree-sitter-cache/` to `.git/info/exclude` (local to the clone; no tracked file
changes), so the caches do not show up in `git status`. `--setup` writes the same
entries.

`file-health` JSON and TOON responses include an `agent_summary` with the weakest
dimension and score plus the first actionable smell, its line, symbol, and detail
when those can be inferred, so an agent can jump straight to the right function
before deciding whether to invoke `refactor`.

Scoped `change-impact` responses include a `queue_ledger` with scoped changed
counts, out-of-scope dirty counts, short previews, and a compact handoff string.
Use it when the working tree is noisy and the current queue is only a few paths.

### Global Options

| Option | Description |
|--------|-------------|
| `--help` | Show help message |
| `--show-supported-languages` | Show supported languages |
| `--language <lang>` | Specify programming language (auto-detected by default) |
| `--output-format <format>` | Output format: `json`, `text` |

## Code Structure Analysis

### Summary Analysis

```bash
# Quick summary (file scale and overview)
uv run tree-sitter-analyzer examples/BigService.java --summary
```

### Structure Analysis

```bash
# Detailed structure (all elements)
uv run tree-sitter-analyzer examples/BigService.java --structure
```

### Advanced Analysis

```bash
# Advanced analysis with complexity metrics
uv run tree-sitter-analyzer examples/BigService.java --advanced

# With JSON output
uv run tree-sitter-analyzer examples/BigService.java --advanced --output-format json

# With text output
uv run tree-sitter-analyzer examples/BigService.java --advanced --output-format text
```

### Table Output

```bash
# Full table (comprehensive)
uv run tree-sitter-analyzer examples/BigService.java --table full

# Compact table (abbreviated)
uv run tree-sitter-analyzer examples/BigService.java --table compact

# CSV format (machine-readable)
uv run tree-sitter-analyzer examples/BigService.java --table csv
```

### Partial Code Extraction

```bash
# Extract specific line range
uv run tree-sitter-analyzer examples/BigService.java --partial-read --start-line 93 --end-line 106

# Extract from start line to end of file
uv run tree-sitter-analyzer examples/BigService.java --partial-read --start-line 100
```

### Language-Specific Examples

#### HTML/CSS Analysis

```bash
# HTML analysis
uv run tree-sitter-analyzer examples/comprehensive_sample.html --table full
uv run tree-sitter-analyzer examples/comprehensive_sample.html --structure

# CSS analysis
uv run tree-sitter-analyzer examples/comprehensive_sample.css --table full
uv run tree-sitter-analyzer examples/comprehensive_sample.css --advanced --output-format text
```

#### SQL Database Analysis

```bash
# Full table output
uv run tree-sitter-analyzer examples/sample_database.sql --table full

# Compact summary
uv run tree-sitter-analyzer examples/sample_database.sql --table compact

# CSV for export
uv run tree-sitter-analyzer examples/sample_database.sql --table csv

# Advanced text analysis
uv run tree-sitter-analyzer examples/sample_database.sql --advanced --output-format text
```

#### Markdown Analysis

```bash
# Analyze markdown structure
uv run tree-sitter-analyzer docs/README.md --table full

# View document structure
uv run tree-sitter-analyzer docs/README.md --structure
```

## Query and Filter Commands

### Query Specific Elements

```bash
# Query methods
uv run tree-sitter-analyzer examples/BigService.java --query-key methods

# Query classes
uv run tree-sitter-analyzer examples/BigService.java --query-key classes

# Query functions (for Python, JavaScript)
uv run tree-sitter-analyzer examples/sample.py --query-key functions

# Query imports
uv run tree-sitter-analyzer examples/BigService.java --query-key imports
```

### Filter Query Results

```bash
# Find specific method by name
uv run tree-sitter-analyzer examples/BigService.java --query-key methods --filter "name=main"

# Pattern matching (wildcard)
uv run tree-sitter-analyzer examples/BigService.java --query-key methods --filter "name=~auth*"

# Find public methods with no parameters
uv run tree-sitter-analyzer examples/BigService.java --query-key methods --filter "params=0,public=true"

# Find static methods
uv run tree-sitter-analyzer examples/BigService.java --query-key methods --filter "static=true"
```

### View Filter Help

```bash
uv run tree-sitter-analyzer --filter-help
```

> **⚠️ Note:** `--table` and `--query-key` are mutually exclusive. Use `--query-key` with `--filter` for filtering.

## Search and Discovery

TSA does not install or wrap fd/ripgrep. Use the native no-index text action for current literal text, or build the project index and use symbol/graph/AST queries for structural discovery. The text action returns deterministic live-source coordinates, complete counts before display truncation, and explicit scan evidence.

```bash
uv run tree-sitter-analyzer --full-index --format json
uv run tree-sitter-analyzer --text-search "exact literal" --text-search-root src --format json
uv run tree-sitter-analyzer --symbol-search UserService --format json
uv run tree-sitter-analyzer --codegraph-sitemap --codegraph-sitemap-mode flat --format json
uv run tree-sitter-analyzer --trace-impact --trace-impact-symbol authenticate --format json
```

The text action scans the whole admitted scope within a 30 s budget (worker start-up
is not counted). A file over the per-file byte budget is skipped by size before it
is read, named in `skipped_files` with the reason, and the rest of the search
continues; when nothing else matches, `next_step` names the skipped files instead of
claiming that the line is absent, and an absolute `exclude_globs` path only excludes
the file it names (it is never matched against a sub-root's relative names). If the
total scan budget is exceeded (`time`, `total_bytes`, `matches`,
`entries` or `path_bytes`) it returns `success: false`, `scan_complete: false` and
empty `results`; it never returns that partial scan as a result or as `NOT_FOUND`.
The `budget` field names the limit that was hit with its `limit` and `unit`, and
`scan_progress` shows how far the scan got (`files_scanned`, `candidates_discovered`,
`bytes_scanned`, `elapsed_seconds`). `exclude_globs` is a list of patterns matched
against the project-relative path (a leading `./` or an absolute path inside the
project is normalized first). A bare basename excludes only a root-level file.

## Information Commands

### Help and Version

```bash
# Show help
uv run tree-sitter-analyzer --help

# Show supported languages
uv run tree-sitter-analyzer --show-supported-languages
```

### Language Support Information

```bash
# List supported query keys
uv run tree-sitter-analyzer --list-queries

# Show supported languages
uv run tree-sitter-analyzer --show-supported-languages

# Show supported file extensions
uv run tree-sitter-analyzer --show-supported-extensions

# Show common queries for each language
uv run tree-sitter-analyzer --show-common-queries

# Show query language support matrix
uv run tree-sitter-analyzer --show-query-languages
```

## SQL Cross-Platform Commands

```bash
# Show current platform SQL parsing capabilities
uv run tree-sitter-analyzer --sql-platform-info

# Record a custom SQL parsing profile
uv run tree-sitter-analyzer --record-sql-profile

# Compare two SQL profiles
uv run tree-sitter-analyzer --compare-sql-profiles windows-3.13 linux-3.10
```

## Output Formats

### JSON Output

```bash
# Code analysis to JSON
uv run tree-sitter-analyzer examples/sample.py --advanced --output-format json

# Structured source query to JSON
uv run tree-sitter-analyzer examples/sample.py --query-key functions --output-format json
```

### Text Output

```bash
# Human-readable text output
uv run tree-sitter-analyzer examples/sample.py --advanced --output-format text
```

### Table Formats

| Format | Description | Use Case |
|--------|-------------|----------|
| `full` | Comprehensive table with all details | Detailed analysis |
| `compact` | Abbreviated summary | Quick overview |
| `csv` | Comma-separated values | Export to spreadsheet |

## Filter Syntax

### Exact Match

```bash
--filter "name=main"          # Method named exactly "main"
--filter "visibility=public"  # Public visibility
--filter "params=2"           # Methods with 2 parameters
```

### Pattern Match (Wildcard)

```bash
--filter "name=~get*"         # Names starting with "get"
--filter "name=~*Service"     # Names ending with "Service"
--filter "name=~*auth*"       # Names containing "auth"
```

### Boolean Filters

```bash
--filter "public=true"        # Public methods
--filter "static=true"        # Static methods
--filter "async=true"         # Async methods
```

### Compound Filters

```bash
# Multiple conditions (AND)
--filter "public=true,static=true"

# Combine with pattern
--filter "name=~get*,public=true"

# Multiple conditions
--filter "params=0,public=true,static=false"
```

### Available Filter Fields

| Field | Description | Example |
|-------|-------------|---------|
| `name` | Element name | `name=main`, `name=~get*` |
| `visibility` | Visibility modifier | `visibility=public` |
| `public` | Is public | `public=true` |
| `private` | Is private | `private=true` |
| `protected` | Is protected | `protected=true` |
| `static` | Is static | `static=true` |
| `async` | Is async | `async=true` |
| `params` | Parameter count | `params=2`, `params=0` |

## Security Notes

Tree-sitter Analyzer enforces security boundaries:

- Files outside the project directory are inaccessible
- Path traversal attacks are automatically prevented
- Invalid parameter combinations are rejected with clear error messages

```bash
# ✅ Allowed: File within project
uv run tree-sitter-analyzer examples/BigService.java --advanced

# ❌ Denied: File outside project boundary
# uv run tree-sitter-analyzer /etc/passwd --advanced
# Error: Access denied - file outside project boundary
```

## Examples

### Complete Workflow Example

```bash
# 1. Build the index and discover a symbol
uv run tree-sitter-analyzer --full-index --format json
uv run tree-sitter-analyzer --symbol-search UserService --format json

# 2. Analyze the selected file
uv run tree-sitter-analyzer src/UserService.java --summary

# 3. Get detailed structure
uv run tree-sitter-analyzer src/UserService.java --table full

# 4. Extract specific method
uv run tree-sitter-analyzer src/UserService.java --query-key methods --filter "name=authenticate"
```

### Token-Optimized Analysis (for large files)

```bash
# 1. Check file scale first
uv run tree-sitter-analyzer large_file.java --summary

# 2. If large, use compact format
uv run tree-sitter-analyzer large_file.java --table compact

# 3. Query specific elements instead of full analysis
uv run tree-sitter-analyzer large_file.java --query-key methods --filter "public=true"

# 4. Extract only the lines you need
uv run tree-sitter-analyzer large_file.java --partial-read --start-line 100 --end-line 150
```

### Constraint evaluation

`--check-constraints` evaluates the project architecture rules. Add
`--constraints-read-only` to forward `persist=false`, opening an existing cache
read-only and leaving its schema and violation rows unchanged.
