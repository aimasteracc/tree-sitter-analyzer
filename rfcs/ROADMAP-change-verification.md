# TSA 代码关系与变更验证平台路线图

**让 AI 在修改代码前理解影响，在修改后提供验证证据，让开发者能沿着每条关系回到源码，判断哪些风险还没有验证。**

产品目标和验收顺序见本文。当前任务、认领和实测记录见 [#2170](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2170)。
[Graph Studio 设计草案](0048-graph-studio-evidence.md)记录接口边界，[可信变更路线图](ROADMAP-no1-agent-trust.md)说明如何用真实任务衡量价值。
本文不改变接口、存储格式或发布条件。

## 五个阶段

| 阶段 | 优先级 | 开发者要能回答的问题 | 交付判断 |
| --- | --- | --- | --- |
| 1 · 大型仓库性能与可靠性 | P0 | 这个答案属于哪个版本？改完一个文件后还能信吗？ | 固定 Elasticsearch 全仓核对冷、热查询与内存。增量结果与独立重建等价，过期或无法核实的证据明确标注。 |
| 2 · Graph Studio 动态星图 | P0 | 谁调用了它？具体在哪一行？ | 按需逐层展开上下游，点边回到调用点。区分重名、未绑定、缺失和裁剪。通过首屏与交互验收。 |
| 3 · PR 影响分析与测试地图 | P1 | 这次修改影响谁？哪些测试该跑、跑过、还没跑？ | 用一个真实 TSA PR 从差异追到受影响模块、候选测试、实际结果和未验证风险。 |
| 4 · Nanolize 深度融合 | P1 | 重构是否改变了行为？检查真的能发现错误吗？ | 冻结基线，可重放差异，用故意破坏的样本验证检查有效，把稳定检查纳入 TSA。 |
| 5 · AI Agent 开发生态 | P1 | 人能复查 Agent 作判断时依据的证据吗？ | 在相同代码和索引版本上，CLI、MCP 与星图能复核同一条关系、测试结果和证据缺口。 |

阶段 1 和 2 并行推进。阶段 4 的外部检查从第一阶段即可使用。**P0 收敛后的首个产品交付是阶段 3 的 PR 审查场景**。
优先完成二维星图。只有在同一审查任务上能比较定位耗时、误读和内存时，才评估 3D。

## 架构重构要消除哪些重复工作

- **重复启动和构图。** 在支持的 POSIX 环境，CLI 的调用查询复用同项目的常驻 MCP 服务。
  大库一跳查询按需读取调用边和定义，轻量导航目录随索引分代发布。多跳、批量及回退路径单独验证。
  见 [#2118](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2118)、[#2120](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2120)、[#2125](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2125)。
- **修改一个文件就重复做全仓工作。** 借鉴 Rattle，按依赖读数据，内容相同的目录块跳过写入，跨建库阶段保留增量认证。
  [#2137](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2137) 仍要重算有序目录和摘要。
  [#2168](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2168) 之后继续用重建对照检查实际重算范围。
- **三个入口各自解释关系。** 用同一索引分代、符号身份和源码位置核对结果。区分定义行和调用行、唯一调用方数和调用点数。
  SQLite 保持权威来源。[存储设计 #2074](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2074) 和
  [CALLS 双写实验 #2079](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2079) 保持独立。
  先验证漏写检测、跨进程失效、损坏回退、答案等价和内存，再决定是否切换读路径。

## 阶段 1 和 2 的共同验收

以 [Elasticsearch 固定版本和索引记录](https://github.com/aimasteracc/tree-sitter-analyzer/issues/1993#issuecomment-8106925090)
为参照。记录 TSA 提交或完整候选树、平台、负载、索引分代、样本和答案指纹。单列空库首次建库。
保留慢轮、失败及无法验证的条件。候选版本之间不得拼接成绩来宣称同一版本通过。

| 指标 | 产品目标 | 复测口径 |
| --- | ---: | --- |
| 已建索引磁盘冷启动 | ≤ 10 秒 | 遵循[导航实测规格](../docs/specs/navigation-latency.md)更严格的逐次判定。三轮分别对 `createIndex` 和 `createShard` 启动新进程，每次均须低于 10 秒。记录逐出请求后的驻留页、查询后的驻留页及存储读取增量，不能由缓存逐出请求推断物理盘冷态。 |
| CLI 热查询 P95 | ≤ 500 ms | 含客户端启动、进程间通信和接收答复。 |
| MCP 热查询 P95 | ≤ 500 ms | 真实 stdio 会话预热后计请求到响应解码。进程内工具计时另列。 |
| 常驻服务内存 | ≤ 512 MiB | 记录查询宿主 RSS 与峰值。独立 stdio 服务、建库进程和浏览器分别报告。 |
| 星图可见首屏 | ≤ 10 秒 | 从服务启动到总览和文件树有内容、再等两个绘制帧。说明是否含启动同步，另报服务就绪与 HTTP 时间。 |
| 星图展开 P95 | ≤ 500 ms | 固定同一符号和方向，测非空两层展开至绘制完成。记录动画模式、节点、调用点、裁剪和指纹。 |

查询入口各自按三轮、每轮 20 次热查询报告分轮和合并最近秩 P95。浏览器另测五次启动、每次十次展开。
每个入口都要核对答案。空画布、少返回关系或跳过新鲜度检查均不能作为性能优化。

- [ ] [#2183 新鲜度](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2183) 覆盖同长且恢复时间戳的修改、首次引用、读失败和源码恢复。普通与条件请求对照，检查旧标签、调用方和被调用方，保留检查范围。
- [ ] [#2081 查询](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2081) 在同一候选上复核冻结答案、完整性、冷页证据和全部热样本。定位最慢一轮，保留原始记录。
- [ ] [#1993 建库](https://github.com/aimasteracc/tree-sitter-analyzer/issues/1993) 同机比较空库、无变化、仅更新时间戳、单文件修改、改名、删除与独立强制重建。报告实际重解析数、认证与发布、分代、耗时、内存和空间。
- [ ] [#2170 星图](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2170) 验证文件、类、方法和函数间切换、逐层路径高亮、重名消歧、环、多个调用点和源码返回。展开应补取画布外的边，超限应标明范围。

## 阶段 3 的第一条验收用例

**审查一份真实的 TSA PR。** 开发者点选一个改动的方法，看到调用路径和受影响的模块。
Agent 解释每个候选测试与改动的关系。两者都能查到当前提交的运行结果，识别未覆盖的风险。

| 步骤 | 星图和 Agent 共用的证据 | 能推翻错误结论的反例 |
| --- | --- | --- |
| 选定变更 | PR 的 base、head、差异行、文件、所属符号和定义范围。删除查旧版本，新增查新版本。 | 同名方法在另一个类里，不能只按名字连边。 |
| 追踪影响 | 按上游路径列出调用方和模块。点开每条边显示文件、调用位置和绑定依据。 | 同一个方法调用两次，应保留两个调用位置。图被裁剪时仍显示范围限制。 |
| 推荐测试 | 每个候选测试有一条可追溯的关联理由。列出没有匹配测试的路径。 | 静态可达不能证明测试执行过，更不能证明执行覆盖了该行。 |
| 核对执行 | 以提交和测试标识匹配运行记录，分别展示通过、失败、跳过、未执行和证据不足。 | 新提交不能沿用旧提交的绿色结果。缺少运行记录时保留未知。 |
| 汇总风险 | 同屏展示受影响模块、失败测试、未验证路径及可打开的证据。 | 无调用、无测试、索引过期或结果截断须能区分，不能从空列表推断合并安全。 |

先用 [#2170 的双调用点样例](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2170)校准粒度。
在记录的版本中，`_bfs_call_edges` 在 945 和 946 行调用 `parse_node_id`。
验收应得到一个调用方、两个调用点，两个位置都能返回源码。真实 PR 还须走完上表的测试与风险步骤。

## 阶段 4 和 5 的验证与回放

1. **用 Nanolize 改善 TSA。** 冻结基线，用同样的输入检查候选。故意移动调用行、删除调用边、漏报裁剪，逐项确认检查会失败，还原后应通过。
2. **让 Nanolize 使用 TSA。** 从可选的 JSON CLI 外部检查开始，验证 MCP 对照，再评估原生适配。TSA 本地核心查询保持独立运行。
3. **把方法纳入 TSA。** 将稳定的反例、增量与重建差分、跨入口复核变成可重复的测试。保留造成差异的版本、查询、输入和证据。
4. **让开发者复查 Agent 的结论。** 修改前保存影响范围，修改后关联相同版本的实际测试。Graph Studio 可回放获准记录的工具输入、结果和源码位置。
   换版、换库、证据过期或不可读时，提示重新核验。仅展示获准公开的证据。

## 交付记录 · 2026-12-27

以下是按 [develop 的核对基线](https://github.com/aimasteracc/tree-sitter-analyzer/commit/f083e80fa4fb23a23b1bca2fcc54e695cbd3a29a) 整理的阶段快照。
下表列出历史结果，下一次验收应引用新提交和原始样本。

| 范围 | 已有证据 | 仍须区分 |
| --- | --- | --- |
| 设计、启动和星图 | [#2171](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2171)、[#2172](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2172)、[#2175](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2175) 已合入。二维上下游追踪可定位逐个调用点。 | RFC-0048 仍为草案。测试地图尚待交付。 |
| SQLite 按需加载 | Claude Code 在 [#2178](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2178) 交付默认总览、文件树与状态查询。[#2176 验收](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2176#issuecomment-8105747329)三轮完整构图均为 0 次，任务已关闭。 | TSA 自仓的 HTTP 复核不能替代浏览器首屏。[#2170](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2170) 中 28.23 秒是按需加载前的 SQLite 单轮初始化时间。 |
| 行为校验 | [#2173](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2173) 已合入可选外部检查。行号偏移已能检出，删边和漏报裁剪在本地反例中检出。 | [#2170](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2170) 记录的 Python 11 组、Java 4 组在各入口内增量与重建一致。跨入口须区分调用方与调用点，这 15 组未测 MCP stdio。尚无原生集成结论。 |
| 新鲜度和建库 | [#2185](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2185)、[#2186](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2186) 已合入。Claude Code [已认领被调用方复核](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2183#issuecomment-8108550012)，[已报告小仓对照和全仓启动](https://github.com/aimasteracc/tree-sitter-analyzer/issues/1993#issuecomment-8108537015)。 | 等待同机全仓结果。Windows 验证不覆盖 [#2187](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2187) 的 POSIX 输入冻结路径。 |

**两组候选实测，分别判断。** 固定 Elasticsearch `12601b3c` 已建索引，Linux x86-64、AMD EPYC 9V74、9 个共享 vCPU、Python 3.12.16。

- [查询候选 #2194 · 7b41d913](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2081#issuecomment-8108279111) 的三轮冻结答案相符。冷查询 5/6 达标，最慢 11.734 秒，**冷启动未通过**。CLI 和 MCP stdio 热查询 P95 分别为 357.495 和 252.701 ms，查询宿主峰值 292.766 MiB，独立 stdio 进程另计。
- [星图候选 #2192 · e2b981d4](https://github.com/aimasteracc/tree-sitter-analyzer/pull/2192#issuecomment-8107802518) 在 Chromium 158 预启动、跳过启动同步、查询前数据库驻留页为零的条件下，5 次首屏中位 7.828 秒、最慢 8.007 秒。50 次热展开 P95 为 400.7 ms，服务峰值 203.5 MiB。此结果只覆盖该 Linux 浏览器场景。

## 分工与交接

| 角色 | 责任 |
| --- | --- |
| 产品负责人 | 确定优先级、产品边界和验收目标。 |
| 技术统筹 | 维护架构和路线图，拆分任务，协调跨仓实测，汇总独立验收结论。 |
| Claude Code | 在 GitHub 认领独立研发任务，在单独分支提交规格、失败测试、实现与实测证据。 |
| Codex | 负责星图性能和 Elasticsearch 对照，参与实现和交叉审查。自己实现的改动由另一方独立核验。 |
| GitHub Actions | 记录对应提交的自动检查。跨平台 CI 与真实仓库实测分别报告。 |

**接续工作时**，先查 [#2170](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2170) 和关联任务最新回复，再看目标分支和提交。
区分待认领、已认领、已提交、已合并和已验收，避免重复派工。每次交接写明范围、负责人、基准提交、要推翻的错误结果和验收证据。

每项改动按 SDD 写明行为与边界，按 TDD 先复现失败，再做最小实现。
用 TSA 自身分析改动影响，在自仓验证后再跑固定外部样本。遵循 [GitFlow](../GITFLOW.md)，单项分支通过 PR 进入 `develop`。
阶段变更时更新本文，记录对应 Issue、提交、证据链接、未通过项和下一步。公开记录只保留可复核的项目事实。
