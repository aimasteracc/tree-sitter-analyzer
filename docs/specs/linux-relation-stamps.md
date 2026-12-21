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

## 只读索引中用于否定检查的静态输入

在 Elasticsearch 上，createShard 没有已证实的调用方。热查询仍反复读取
29,908 行索引基线、排序并拼接文件名。可以单独复用这一步。每次查询保留原来的
目录检查、文件 stat、时间预算、摘要回退和变更列表上限。磁盘上的当前状态不进入缓存。

- 只接受已发布的只读索引，以项目根和当前连接对应的主库、WAL 与日志证据为键。
  文件过新、身份不明、读前后证据不一致时不填充。证据改变时重读。单进程至多一份，
  对行数和路径总长度设限，不保留数据库句柄。
- 首次查询后改动、删除或恢复源码，即使索引键不变也必须看到真实状态。
  新版本换库、未发布的可写库和禁用证据时不得沿用旧输入。
- 计数实际 SQL，比较启用与关闭复用的调用关系、完整性和过期判定。分开记录
  常驻工具、独立 CLI 的延迟与内存。这只复用固定版本的输入，跨版本仍重新核对。

Elasticsearch 12601b3，29,908 个文件，IndicesService.createShard，Linux。
同一常驻进程内交替启用和关闭静态输入复用，每轮交换先后次序，两组各预热两轮，
随后各 20 轮，每轮一次进程内 MCP 工具调用和一次独立 CLI 访问常驻服务。
P95 取第 19 个样本。下表为单机观察，不能作为跨环境承诺。

|入口|P50 毫秒，关闭 → 启用|P95 毫秒，关闭 → 启用|
|---|---:|---:|
|MCP|407 → 343|940 → 563|
|CLI|642 → 555|1054 → 971|

启用组包括预热共 44 次复核，43 次命中。常驻进程峰值约 229 MiB。
两组的确定调用方、分派证据、待查站点和完整性一致。临时编辑源码后两个入口
连续两次报告过期，恢复后答案与编辑前一致。两个入口的 P95 都仍高于 500 毫秒。
