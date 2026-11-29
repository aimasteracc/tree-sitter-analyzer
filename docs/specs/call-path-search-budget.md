# Call-path search budget

Status: intended behavior for #1967.

`--call-path` (and `nav` call-path) searches the call graph with BFS. The
default depth is 10 and the default path cap is 5. On a large graph the
search must still return.

## Contract

1. Once any path is found, finish the layer that produced it (same hop count,
   up to `max_paths`) and stop. Do not walk deeper looking for longer paths.
2. Stop immediately when `max_paths` paths have been recorded.
3. Stop when either budget is exhausted, and say so:
   - node budget: 20,000 newly visited endpoints
   - time budget: 5 seconds
   - name-only fan-out: a file-unconstrained expansion keeps at most 256 edges.
     The SQL query itself stops at 257 rows, so the cap is applied before the
     full adjacency list is materialized.
   - In one bidirectional round the backward half runs only when the forward
     half found no path. A path found by the forward half is shorter than any
     path the same round's backward half could add.
   - An already visited node still keeps every other tail of that same length,
     so two shortest paths through one node are both returned. A longer repeat
     visit is ignored.
4. A budget stop sets `truncated` to true and `truncation_reason` to
   `node_budget`, `time_budget`, or `name_only_fanout`. The CLI/MCP payload
   includes that reason and a `next_step`. A finished shortest-layer search
   is not truncated.
5. A budget stop with no path is `path_status: TRUNCATED`, not a definitive
   `NO_PATH`.
