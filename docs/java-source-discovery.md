# Java packages that share names with output directories

Index discovery, snapshot validation, dependency graph traversal, polling
and live text search must recognize Java packages named `target`, `build`
or `vendor` under the conventional source roots src/main/java and
src/test/java, including multi-module projects. An exact sequence of
path components is required. Build and dependency trees outside those
roots retain their usual exclusions. Explicit ignore rules and scope
patterns still apply. No new symlink traversal is allowed.

Run a full index refresh after updating TSA. A complete snapshot is
relative to the selected source scope. Check important packages against
the tracked source inventory when evaluating coverage.
