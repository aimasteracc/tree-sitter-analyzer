# Full matrix failure triage (#2086)

For each pytest invocation, the controller appends the first 25 failed or
errored reports to the GitHub job summary. Read the phase, elapsed seconds,
category and test id together. A report duration covers that phase only.
For aborted workers or missing runners, inspect Actions annotations and raw
logs. A timeout does not establish a race. Confirm races with a reproducer.
Keep the existing time budgets and treat independent failures as blocking.

## Baseline

Thirty develop push CI runs through [49387204545](https://github.com/aimasteracc/tree-sitter-analyzer/actions/runs/49387204545)
included 12 successes, 13 cancellations and 5 failures. Cancellations are
excluded from the completed success/failure denominator. The following
observations are from the failed jobs and can overlap within a run.

| Run | Evidence | Follow-up |
| --- | --- | --- |
| [49387204545](https://github.com/aimasteracc/tree-sitter-analyzer/actions/runs/49387204545) | macOS runner unavailable | Check runner acquisition before retrying. |
| [47509333763](https://github.com/aimasteracc/tree-sitter-analyzer/actions/runs/47509333763) | Budget exceeded in test_deeply_nested_calls_get_the_same_branch_context and a formatter timeout | See #2090 and #2087. |
| [47499997293](https://github.com/aimasteracc/tree-sitter-analyzer/actions/runs/47499997293) | Repeated timeout in test_performance_testing_framework during garbage collection | #2087 isolates this repeated failure. |
| [47444241344](https://github.com/aimasteracc/tree-sitter-analyzer/actions/runs/47444241344) | Windows disk exhaustion (errno 28) | Inspect free space and temporary artifacts. |
| [46955802809](https://github.com/aimasteracc/tree-sitter-analyzer/actions/runs/46955802809) | test_extra_root_sources_1738 assertion on NON_CALL_REFERENCES_UNCHECKED | Investigate independently of timing. |

Track a repeated node id separately. The installer signal race (#2084)
has its own reproducer and is outside these observed timeout counts.
