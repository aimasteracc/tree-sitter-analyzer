# 丢弃探针的原始记录

这些文件是设计稿第 6 节那次端到端探针的档案，不是实现，也不要打进工作树。

- `probe-baseline.json`：每组数对应的提交、语料、调用计数差的算术。
- `probe-segment.patch`：从 `stash@{0}`（`perf/compact-call-segment-e359`）导出的未提交探针。补丁 import 了 `tree_sitter_analyzer.graph.call_segment`，但 **没有** `graph/call_segment.py`。stash 里也没有这个文件。补丁不完整，不能应用，也不要补写那个缺失模块。补丁里把递归上限调到 10000，那条路已经被评审否掉。
- `probe-sql-evidence.txt`：复测库上 AllocationDecider、`::` 的 597、碰撞组 669,817、兄弟行 1,334 的 SQL 和原始输出。第二轮库已经不在磁盘上。
- `probe-name-lists.json`：旧的 40+40+40 名字。阶段 1 验收改用全表多重集合和分层样本，这份名单只留作当时查询的索引。
- `probe-segment.summary.json`、`probe-segment.run.txt`、`probe-segment.tool.json`：后一版段探针（存了 hint，并在 `finish()` 去重）的原始摘要、运行日志和工具 JSON。日志用 `.txt`，因为仓库忽略 `*.log`。
- `probe-sqlite-samecode.summary.json`、`probe-sqlite-samecode.run.txt`、`probe-sqlite-samecode.tool.json`：同一份代码、环境变量关闭的 SQLite 复测。

前一版（未存 hint、未去重）的原始日志没有留下，设计稿第 6 节表的第一列是唯一记录。段目录在 SQLite 复测删掉 `.ast-cache` 时消失，收起后的段行数没有记下来。`es-api-before.json` 是 #2071 的 `#fid` 路径样本，逐字段不能当基线，没有放进本目录。
