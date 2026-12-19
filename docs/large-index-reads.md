# Reading a large project index

A successful build means the writer published an index. A reader still has to
verify that index against the current sources. Check the result of the read
before treating a symbol location as current.

## Check an existing index

Run these commands from the project root with TSA installed.

~~~sh
tree-sitter-analyzer --codegraph-status --codegraph-status-no-lag --format json
tree-sitter-analyzer --symbol-search DispatcherServlet --format json
~~~

If status reports **INDEX_SNAPSHOT_CAPACITY** or **INDEX_BACKUP_BUDGET**,
the counts are unavailable. The zero values in the numeric fields are placeholders.
Check available memory and release unused readers before increasing any limits.
A search with unknown freshness can provide coordinates. Read the target file
before editing it.

## A bounded opt-in for larger machines

Set the environment **before starting** the CLI or MCP server. Restart an
existing server to change these values. Both settings accept decimal integers.
Invalid and out-of-range values use the defaults.

| Setting | Default | Accepted range | Scope |
| --- | ---: | ---: | --- |
| TSA_INDEX_SNAPSHOT_MIB | 512 | 512–4096 | Shared snapshot budget per process in MiB, including connection overhead |
| TSA_INDEX_CERTIFICATION_SECONDS | 60 | 60–300 | Certification deadline in seconds for status, symbol search, pulse and resolve |

For example, in a POSIX shell with sufficient spare memory for a 2 GiB index,
its private SQLite copy, verification and the rest of the process, try a
single status call with these settings.

~~~sh
TSA_INDEX_SNAPSHOT_MIB=2304 TSA_INDEX_CERTIFICATION_SECONDS=180 \
  tree-sitter-analyzer --codegraph-status --codegraph-status-no-lag --format json
~~~

Use the same settings for subsequent searches. Each process has its own
budget. Total resident memory can exceed the snapshot budget. Concurrent
servers multiply this cost. Increasing the time limit can extend the wait
for a cold read. Other limits, including caller timeouts, still apply.

A verified status has `snapshot_completeness=complete` for the selected source
scope. Check `source_evidence.freshness=fresh` on the search itself. Compare
important package paths with a separate file inventory to detect exclusions.
For a lower-memory workflow, use `--text-search` and a targeted file
`--structure` query without loading an index snapshot.
