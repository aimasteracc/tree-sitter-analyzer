# Latency of large relation freshness checks

An empty resolved list triggers a read of all indexed source stamps before
TSA can assess absence. On the pinned Elasticsearch tree (29,908 files)
the Linux warm createShard probe spent most of its time waiting on workers.
The median with serial stat calls was 213 ms versus 582 ms with eight
workers over six interleaved probes each. All answers matched.

## Acceptance

- Standalone Linux requests with at least 4,096 paths can read in short
  serial batches while stat is cheap. If three consecutive 32-path batches
  exceed 8 microseconds per path on average, hand the remaining paths to the existing parallel reader.
  Treat this threshold as a scheduling heuristic. Reevaluate on every request.
- Preserve small queries, existing Windows and macOS scheduling, UQL query
  scope, deadlines and stale or unknown outcomes. No cross-request stamp cache.
  Preserve input order, missing paths, duplicates and one stat per input.
- Use a fake clock and count work in CI. Check fast, slow, changing latency, isolated scheduling pauses,
  missing files, a second read after mutation and unchanged parallel behavior.
  On the pinned tree compare answers including the etag and report wall times
  separately. Do not infer results for other platforms from the Linux run.
