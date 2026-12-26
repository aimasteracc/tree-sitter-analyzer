# RFC-0048: Graph Studio 与可重放的代码变更验证

- **Status**: draft
- **Author(s)**: TSA contributors
- **Created**: 2026-12-26
- **Last updated**: 2026-12-26
- **Tracking issue**: #2170
- **Affected source paths**:
  - `tree_sitter_analyzer/knowledge_graph/`
  - `tree_sitter_analyzer/mcp/tools/knowledge_graph_tool.py`
  - `tests/unit/test_knowledge_graph.py`
  - `tests/unit/test_graph_studio_trace.py`

## Summary

开发者在 Graph Studio 选择函数后能逐层查看调用方，打开每个调用点并辨认证据缺口。
Codex、Claude Code 和 Nanolize 通过现有 CLI 或 MCP 查询 TSA。
人和工具用可比对的符号身份、调用位置和验证结果审查同一次变更。

## Motivation

69f76a6 的浏览器只在已下载的边上计算影响，初始加载一层时把高亮调到六层也补不出第二层。
本仓 `graph/edge_store.py` 中 `_bfs_call_edges` 在 945 和 946 行调用
`parse_node_id`，后者定义在 796 行。按调用位置连接定义会断链，按名字合并会错接重载。
无变化时启动服务仍构建全图做摘要，SQLite 回退随后再构建一次。

## Detailed design

### 一份索引，多个使用者

1. 启动仍同步索引。复用有效的 LadybugDB 镜像或由 SQLite 查询后端构建一次快照。
   普通知识图索引命令继续返回摘要。后续再消除 SQLite 总览本身的常驻全图。
2. 新增本地只读 `GET /api/trace?id=...&direction=upstream&depth=2`。
   `id` 是带路径和定义行的符号 ID。方向为 upstream、downstream、both，
   深度 1 至 6。两种总览后端均从同一次 TSA SQLite 索引读取追踪证据。
   只沿 calls 扩展，永远以调用者为 source。每个定义最多展开一次。
   保留多处调用、环和自调用。限制取行、节点和边，超限时报告 truncated。
   连不上唯一声明的候选不能变成确定路径。展示范围局限于请求的方向与深度。
3. 输出沿用 Graphology，节点有距离，边有调用位置、来源和置信层级。
   区分预算截断、无法绑定、未核验新鲜度、没有匹配。禁止从空图推出安全可改。
   索引快照视图不能自行颁发 RFC-0040 完整性证明。
   新请求替代旧请求，迟到的结果不得覆盖当前视图。动画只呈现实际返回的边。
4. 搜索同名函数时由用户选择文件和定义行。追踪页与一般邻域、文件和 UML 视图并存。
   从调用点可回到调用方。关联测试、实际执行、通过和未验证分别记录。

### 与 Nanolize 的三层协作

- **改善 TSA**。在隔离的同版本工作区先冻结可执行行为，再让候选实现接受相同检查。
  对删边、改行号、漏报截断分别设置负对照。缩减代码或输入体积不得牺牲行为。
- **供 Nanolize 使用**。先用可选的外部检查调用 TSA 的 JSON CLI，固定解释器和工具版本，
  只比较稳定字段。验证检查可被变异击穿后再评估与 CodeGraph 并行的适配器。
  不把外部检查称为原生替换。TSA 的安装和启动不要求 Nanolize、模型或网络。
- **内化验证方法**。沿用 RFC-0047 的真值和回归计分，比较增量更新、完整重建和客户端投影。
  失败时保留输入版本、查询、证据差异、未验证项与复现命令。先证实行为一致，再比较成本。

### 交付与性能

分开提交启动修正、调用星图、检查适配。记录空库建库、已有索引启动到可交互、
单次展开端到端 P95、服务和浏览器各自的内存。先在 TSA 自仓，再在固定版本 Elasticsearch
复测，记录机器、冷暖状态、样本数和结果指纹。#2081 的一跳导航延迟不能代替浏览器指标。
复用 #1993 的增量索引，在代码变动、换库或超时后不得继续显示已核验标记。

## Three-Surface impact (CLI ↔ MCP parity)

不增改 CLI 参数、MCP 注册或 SQLite schema。比对 `--callers` 与 `nav action=callers` 的
已绑定调用点。多层影响和相关测试使用 `--uql` / `search action=uql`。
图上仅有已绑定子集时标出范围，不能把截断结果回传成完整的工具答复。

## Drawbacks

保守绑定会漏掉动态调用。总览的旧快照与新索引可能不同步。
外部工具的行为基线只能覆盖已选择的行为，且执行检查需在可信隔离环境中进行。

## Alternatives

前端遍历当前画布成本低，但无法补齐未下载的边。全仓一次下发会把索引规模转嫁给浏览器。

## Prior art

[Nanolize](https://github.com/NVlabs/nanolize/tree/1b8111569a59b7724fa32d254f68d874301b0a79)
的能力树与冻结检查供交互和验证流程参考。TSA 星图按静态源码证据绘制。

## Test plan (RED-first)

先复现未加载的第二跳、同名异文件、两处调用被合并、环、混入 contains、资源截断和重复构图。
用最小 Python 仓验证查询，用本仓两层路径核对文件与行号。浏览器检查重选、清除和键盘搜索。
离线检查对照原始实现、候选实现和刻意破坏调用位置的副本。

## Acceptance criteria

- [ ] 无变化且镜像可用时全图构建零次，SQLite 模式一次。变更后仍能查到新内容。
- [ ] 两层调用、环、调用点、未知状态、截断、重名和方向有可执行断言。
- [ ] 真实浏览器可搜索、追踪、定位、退出；静态导出与现有工具契约不变。
- [ ] 同一冻结检查通过基线与候选，拒绝故意破坏的候选。
- [ ] 在固定 Elasticsearch 语料独立测量启动、展开和内存，核对答案。
- [ ] 增量与重建差分、PR 影响与相关测试标注可复核，并更新 API 文档。

## Deferred

3D 自由旋转、工具事件回放、自动重写和原生替换外部索引均独立评估。
回放仅记录获准展示的工具事件与证据，不采集模型内部推理。

## Open questions

哪些动态绑定可升级为可证明的边？首次全仓总览何时可完全按需提供？
