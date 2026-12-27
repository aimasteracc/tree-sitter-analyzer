# 被调方查询的同长改写检查（#2183 后续）

调用方查询已在 `callers-scoped-freshness.md` 中核对源码内容。被调方查询
（CLI `--callees`、MCP `nav action=callees`）和 UQL 的 `callees()` 阶段仍只比较
戳记。用户等长改写已有文件并还原 mtime 后，索引、认证快照和 MCP 会话都未刷新，
这两个入口仍给出旧的被调方列表。旧标签也会命中。

## 反例

固定 #2081 的 Java 用例。`ClusterStateService.applyState` 中
`indices.removeIndex(name);` 改为等长的 `indices.createIndex(name);`，并恢复原 mtime。

修复前（`f083e80f` 实测）：

- 被调方仍是 `removeIndex`。
- 证据是 `unknown` / `SOURCE_REVALIDATION_SCOPED`，标签不变。
- 携带原标签重问返回 `unchanged`。
- UQL `symbol('applyState').callees()` 的阶段原因只有 `CALLEES_COVERAGE_UNREPORTED`。

## 验收

1. 被调方答复复核答案涉及文件的源码摘要：目标声明文件和各被调方所在文件，与调用方
   查询使用同一个 `relation_source_evidence(verify_content=True)`。不读无关文件，
   不把整个项目重新散列。
2. 差异得到证明时，CLI 和 MCP 都给出：
   - `stale`、`SOURCE_INDEX_MISMATCH`、`WARN`；
   - 点名变更文件的刷新命令；
   - 新标签。

   无条件请求、携带原标签和携带过期答案自己标签的请求，都返回完整答复，
   不返回 `unchanged`。
3. 无法安全读取、超出预算或索引不可读，且尚未证明差异时，报告
   `SOURCE_SCOPE_UNKNOWN`。这时标签相同也不能复用，必须返回完整答复。
   被调方查询本身不声明完整性，这条路径也不得把未知提升为 `complete`。
4. 恢复原文后重新判定。原标签重新命中 `unchanged`，证据回到
   `SOURCE_REVALIDATION_SCOPED`。
5. 增量刷新后的被调方答复与同一源码独立全量重建的答复逐项相同。
   被调方从 `removeIndex` 变为 `createIndex`。
6. UQL 的 `callees()` 阶段沿用生产者的新鲜度原因：
   - 过期时加入 `SOURCE_INDEX_MISMATCH`；
   - 无法复核时加入 `SOURCE_SCOPE_UNKNOWN`；
   - 阶段不会因此变成 `complete`。

## 不在本项范围

- 未入索引的文件、跨语言新增调用、全仓一致性：局部复核通过只报告范围有限。
- 普通调用方请求漏掉未绑定文件里的首次调用：另一分支处理，见 #2183 `review-v4`。
- `codegraph context`：只留只读复现，不改它的入口。
- Windows 没有常驻 CLI（`resident/navigation.py` 在非 POSIX 返回 `None`）。
  独立 CLI 与长驻 stdio MCP 会话用同一个被调方工具，两者都可在 Windows 上实测。
  POSIX 的常驻 CLI 另测。
