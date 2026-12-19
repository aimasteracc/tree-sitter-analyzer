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

## Reproduce the Spring Framework coverage check

Use a fresh checkout of [Spring Framework at fd5db19](https://github.com/spring-projects/spring-framework/tree/fd5db19a18adc89b37b1c0be89d0167698660b5b).
Run the following in its root with TSA installed. Allow several GiB of
free disk space. The comparison reads the published generation from
the build result. Keep the checkout and index unchanged during the check.

~~~sh
report=$(mktemp)
tree-sitter-analyzer --full-index --full-index-mode full --format json > "$report"
python - "$report" <<'PY'
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

result = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert result["published"] and result["scope_complete"]
db = Path(".ast-cache/index-generations/generations") / result["generation_id"] / "index.db"
paths = subprocess.check_output(["git", "ls-files", "-z", "*.java"])
tracked = set(paths.decode().strip("\0").split("\0"))
with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
    indexed = {row[0] for row in con.execute("SELECT file_path FROM ast_index WHERE language='java'")}
print(len(tracked), len(indexed), sorted(tracked - indexed), sorted(indexed - tracked))
assert len(tracked) == 9303 and tracked == indexed
PY
rm -f "$report"
tree-sitter-analyzer --text-search "class HotSwappableTargetSource implements" --text-search-limit 2 --format json
~~~

The original index covered 9,243 of the 9,303 tracked Java files. The
rebuild matched all 9,303 paths. The declaration in the `spring-aop`
module is in `src/main/java/org/springframework/aop/target/HotSwappableTargetSource.java`
at line 29. This checks file discovery for one pinned revision. It does
not measure Java call resolution or guarantee coverage of custom layouts.
