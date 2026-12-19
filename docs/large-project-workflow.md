# Working in a large Java repository

Start at the project root with TSA and the Java grammar installed. The
examples use [Spring Framework at fd5db19](https://github.com/spring-projects/spring-framework/tree/fd5db19a18adc89b37b1c0be89d0167698660b5b).
Use a class and path from your own checkout when working elsewhere.

## Find one class without building an index

~~~sh
tree-sitter-analyzer --text-search "class DispatcherServlet extends" --text-search-limit 2 --format json
tree-sitter-analyzer spring-webmvc/src/main/java/org/springframework/web/servlet/DispatcherServlet.java --structure --format json
~~~

Check that the search completed and inspect any skipped files. The display
limit bounds the returned hits. Counting matches can still require visiting
the whole search scope. The second command reads just the selected file.

## Check an index before relying on it

For repeated navigation, build once in a stable checkout. A full rebuild
can take time and needs space for the new generation.

~~~sh
tree-sitter-analyzer --full-index --full-index-mode full --format json
tree-sitter-analyzer --codegraph-status --codegraph-status-no-lag --format json
tree-sitter-analyzer --symbol-search DispatcherServlet --format json
~~~

Check publication, then look for `snapshot_completeness=complete` on status
and `source_evidence.freshness=fresh` on the query. A complete snapshot
describes the selected scope. Compare the Java count in `by_language` from
the full build with the tracked inventory and inspect any differences.

~~~sh
git ls-files -- '*.java' | wc -l
git ls-files -- '*DispatcherServlet.java'
~~~

Ignore rules, generated sources and untracked files can change the counts.
Matching totals alone cannot establish path coverage. If a status read
reports `INDEX_SNAPSHOT_CAPACITY`, return to live text and file structure.
A zero count in an unavailable snapshot does not establish an empty project.

## Run repeated searches in one MCP session

The default MCP server starts loading the snapshot and call graph in the
background. If that competes with a build or a test runner, add
`TSA_RESIDENT` to the existing server environment and restart the server.

~~~json
{
  "env": {
    "TREE_SITTER_PROJECT_ROOT": "/absolute/path/to/your/project",
    "TSA_RESIDENT": "first-use"
  }
}
~~~

This defers work until requested. The first query may take longer. The
setting does not raise snapshot capacity or cap total process memory.
Keep the same server running and call `search` with the following arguments
twice. Check freshness and the returned path on each request.

~~~json
{"action": "symbol", "query": "DispatcherServlet"}
~~~

To restore background loading, remove `TSA_RESIDENT` and restart. One-shot
CLI processes cannot share an in-memory snapshot across invocations.

## Help improve large-project support

A useful report includes the TSA version, OS, public revision or small
reproduction, exact command, first and repeated timings, peak memory,
freshness and skipped files. Remove private paths and source text before
sharing. [Report a reproducible issue](https://github.com/aimasteracc/tree-sitter-analyzer/issues/new)
or [sponsor maintenance](https://github.com/sponsors/aimasteracc) to support
work on large-repository tests, memory use and cross-platform reliability.
