#!/usr/bin/env bash
# 只在可信的本地 TSA 仓库运行。检查会以当前用户权限执行两个版本的代码。
set -euo pipefail
if [[ $# != 2 || $1 != --allow-execution || -z $2 ]]; then
  echo '用法：bash verify.sh --allow-execution <可信候选 Git 引用>' >&2
  exit 2
fi
here=$(cd "$(dirname "$0")" && pwd)
cd "$(git rev-parse --show-toplevel)"
base=69f76a6bbefb48b456cdfafc7a25b42e5095ce45
candidate=$(git rev-parse --verify --end-of-options "$2^{commit}")
py=${TSA_PYTHON:-.venv/bin/python}
nano=${NANOLIZE:-nanolize}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
tree="$work/tree"
baseline="$work/baseline.json"

# 路径须一致，两个版本的文件不能混留。只导出软件包与项目配置。
materialize_tsa_snapshot() {
  mkdir "$tree"
  git archive "$1" tree_sitter_analyzer pyproject.toml | tar -x -C "$tree"
}
materialize_tsa_snapshot "$base"
"$py" - "$here/check.py" > "$work/checks.json" <<'PY'
import json, sys
from pathlib import Path
script = Path(sys.argv[1]).read_text(encoding="utf-8")
print(json.dumps([{"name": "graph-studio-lines",
    "argv": [sys.executable, "-B", "-c", script], "compare": "output", "timeout": 60}]))
PY
echo "基线 $base"
"$nano" baseline "$tree" --checks "$work/checks.json" --output "$baseline" \
  --allow-execution --json > "$work/result.json" || { cat "$work/result.json" >&2; exit 1; }
verify_nanolize_snapshot() {
  "$nano" verify "$tree" --baseline "$baseline" --allow-execution --no-repair --json > "$work/result.json"
}
# 只修改临时基线副本。要求冻结的检查能检出两个调用行号都多一行。
"$py" - "$tree/tree_sitter_analyzer/knowledge_graph/exporters.py" <<'PY'
import sys
from pathlib import Path
p = Path(sys.argv[1])
s = p.read_text(encoding="utf-8")
needle = '"line": edge.line,'
if s.count(needle) != 1:
    raise SystemExit("基线变异点不唯一")
p.write_text(s.replace(needle, '"line": edge.line + 1 if edge.line else None,'), encoding="utf-8")
PY
code=0
verify_nanolize_snapshot || code=$?
"$py" - "$work/result.json" "$code" <<'PY'
import json, sys
from pathlib import Path
report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
expected = "AssertionError: [('entry', 'middle', 9), ('middle', 'target', 6)]"
if (sys.argv[2] != "1" or report.get("status") != "regressed" or
        expected not in report["checks"][0]["current"]["stderr"]):
    raise SystemExit("负对照未按预期检出行号偏移")
print("负对照 regressed（符合预期）")
PY
rm -rf -- "$tree"
materialize_tsa_snapshot "$candidate"
echo "候选 $candidate"
verify_nanolize_snapshot || { cat "$work/result.json" >&2; exit 1; }
"$py" - "$work/result.json" <<'PY'
import json, sys
from pathlib import Path
report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if report["status"] != "checks_passed":
    raise SystemExit(report["status"])
print(report["status"], report["checks"][0]["current"]["stdout"])
PY
