# 调用图存储重设计（评审稿）

状态：再评审过 `37aa1fe`。TSA推进官与智囊·CEO 采纳。REA验证官先改清单（R1–R6），改完再改成采纳。本文和阶段 1 RFC 按 R1–R6、T2、C1–C3 改过。方向不变：默认仍是一行一条边的 SQLite；阶段 1 只做 CALLS、默认关闭；排除 `tree-sitter-analyzer-rs`。仍然只有文档，没有代码，不合并。规格在 `docs/rfc-call-graph-segment-stage1.md`。

#2071 不在这个分支上，本文不合并它。本文是会议材料，不代替 RFC。按 `rfcs/README.md`，实现前可以再抄一份带编号的 `rfcs/NNNN-*.md`，规格与阶段 1 RFC 一致。

## 1. 问题

冷建 full index 把 Elasticsearch 这种仓库放不进一台 4 核 / 16 GiB 的机器还保持可认证。

现行结构是：每个调用点一行 SQLite，路径和名字以完整字符串存放，边上再挂多棵 B 树（`idx_edges_file_path`、`idx_edges_target_kind`、`sqlite_autoindex_edges_1` 等）。调用方 / 被调用方查询走这些索引。符号行、FTS、`ast_index` 里的 `symbols_json` 另外占一截，但边和边索引是大头。

两轮已经落地的优化（#2071，尚未合并）都还在这个「一行一个调用点」的结构里削浪费：少建部分二级索引、父进程不再把全部调用边物化成 Python 对象、修 lexer 的递归让索引能认证。磁盘从 10 GiB 降到 5.36 GiB，父进程峰值从 6.46 GiB 降到 2.66 GiB。目标若是再下一个数量级，这个结构本身不够。

## 2. 测量条件

下面凡是写「已测」的数，都来自同一台 VM：

- 4 个 Intel Xeon vCPU，`MemTotal` 16,387,328 kB，无交换分区
- 语料：elastic/elasticsearch `12601b3ce75eb0533b61f739c003a8cbd6ac2991`，约 29,907 个源文件
- 冷建：删掉 `.ast-cache`，源文件页缓存先预热，然后
  `--full-index --full-index-mode full --full-index-max-files 40000`
- 父进程 RSS 是 CLI 进程 `/proc/<pid>/status` 的 `VmHWM`，不含工作进程。另有一列会写明「父进程 + 子进程 RSS 峰值」
- 磁盘是 `.ast-cache` 下全部文件的字节和，不是 `du` 的块向上取整
- 不要和 Yu 的 Apple 数混在一起（那组是 develop 964 s / 4.91 GB / 10.1 GB，已认证）

「估计」会在句子里写明。没有写「估计」的数是测到的原始值。

## 3. 已测基线

| | develop `23b8b314` | #2071 第一轮 | #2071 第二轮 | 同机复测（见下） |
|---|---:|---:|---:|---:|
| wall | 534.552 s | 398.466 s | 492.274 s | 550.575 s |
| ast_cache | 478.639 s | 345.515 s | 368.408 s | 491.017 s |
| 父进程 VmHWM | 6,776,680 KiB | 5,704,148 KiB | 2,786,752 KiB | 6,729,720 KiB |
| 磁盘 | 10,880,381,139 | 9,353,142,483 | 5,756,313,811 | 10,881,056,979 |
| published | 是 | 是 | 是 | 是 |
| certified | 否 | 否 | 是 | 否 |

换算只为阅读，比较时用上面的原始值：6.46 GiB / 10.13 GiB，5.44 GiB / 8.71 GiB，2.66 GiB / 5.36 GiB，6.42 GiB / 10.13 GiB。

第二轮的冷建数来自 `9bfb9d95`。其后的 `07a98e78` 只修了 MyPy，没有重跑这组冷建。第二轮库（只读探针用）是
`index-generations/generations/9e62a0f8320d40eeb10086877f79f443/index.db`。
含 lexer：边 5,603,631，calls 2,916,093，符号 1,007,825，文件 29,908。去掉 lexer 后与上一版索引的边 / calls / 符号计数一致。

「同机复测」是这次在 develop `2af72a68` 上、环境变量关闭、再跑的一次 SQLite 冷建。它确认形状没变：仍是约 6.4 GiB / 10.1 GiB / 9 分钟，并且仍然不能认证。`errors` 为 1，唯一失败文件是
`x-pack/plugin/esql/src/main/java/org/elasticsearch/xpack/esql/parser/EsqlBaseLexer.java`，
原因 `RecursionError while extracting`。文件 29,907，calls 2,916,044，符号 1,007,585，`stable_failures_only` 为 true。

第二轮 dbstat（只读，已测）：

| 对象 | MiB |
|---|---:|
| 全库 | 5489.6 |
| 边表 + `idx_edges*` + `sqlite_autoindex_edges_1` | 3990.9 |
| 其余 | 1498.8 |

其余里面最大的是 `ast_index` 479.3 MiB。第二轮发表过的种类计数，和复测库对过之后的核对：

| 种类 | 第二轮发表数 | 核对后 |
|---|---:|---:|
| calls | 2,916,093 | 2,916,093 |
| references | 1,813,734 | 1,812,734 |
| imports | 511,869 | 511,869 |
| contains | 324,397 | 324,397 |
| extends | 38,538 | 38,538 |
| implements | （表里没写） | 复测库 0 行；第二轮没有单独计数 |

五类发表数相加是 5,604,631，比全表 5,603,631 多 1,000。复测库 generation `35d9290d770a4966b0f5e306aa7c84f1` 的 `GROUP BY kind` 在 `docs/call-graph-store-redesign/probe-sql-evidence.txt`：calls 2,916,044、references 1,812,663、imports 511,860、contains 324,367、extends 38,537、implements 0，合计 5,603,471。5,603,631 − 5,603,471 = 160，等于先前在第二轮库上量到的 lexer 边（calls 49、references 71、imports 9、contains 30、extends 1）。references 用复测数加 lexer 的 71 是 1,812,734。发表的 1,813,734 比这个数多 1,000，这一千就是全表对不上的全部。implements 不是这 1,000。lexer 的分种类 49 / 71 / 9 / 30 / 1 是在已删除的第二轮库 `9e62a0f8320d40eeb10086877f79f443` 上数的，当时的 SQL 输出没有存档。磁盘上只剩复测库，对得上的是合计差 160，不是那四条查询的原始输出。带 `receiver_binding` 的 calls 是 347,166，distinct 绑定 55,307。`import_alias` 在这批 calls 上是 0。

## 4. 目标

这些是后续实现要面对的目标，不是本文已经达成的声明。第 6 节的探针没有达成阶段 1 的内存门。1 GiB 不再写进阶段 1。

同一台机器、同一语料见第 2 节。门按阶段、按边的种类分开。

**阶段 1 的内存门写在 RFC 第 7 节，是 2,880,044 KiB。** 没有去重字典的探针是 2,890,428 KiB，比 #2071 第二轮的 2,786,752 KiB 高 103,676 KiB。去掉字典不等于过了 2,786,752 KiB 这条线。带字典的后一版是 3,559,792 KiB，更高。原计划是 1a 开工前做单变量测量，把三次的最大值写回 RFC 之后才开实现 PR。这个顺序没有发生：实现 PR 先开，RFC 第 7 节的 2,880,044 KiB 就是那份实现开关打开时三次冷建的最大值，同三次也是验收。所以「不超过写下的门」只在同一次测量上成立。这个数比 2,786,752 KiB 高 93,292 KiB。抽取、跨文件回填、Synapse、`finish()` 四段 VmHWM 仍是阶段 2 的输入，数字在 RFC 第 7 节。

**阶段 1a 双写。** 门是答案和完成语义。磁盘不设门。答案相同指全表多重集合，再加上第 7 节写明取法的分层样本。验收脚本调用完整的 `query_callers` / `query_callees` / `search_symbols`。开关打开时答案门断言 `served_from=segment`。比较候选之前，同一份代码先做两次冷的 SQLite 基线，两次的全表多重集合必须相等。计数落在 20 与 200 之间、按名字取前 40，只是第 6 节探针用过的样本，不再当门。

**阶段 1b 单写，只含 CALLS。** 单独的实现 PR，并且只在 1a 通过独立验收之后开工。才设性能门。磁盘 < 2 GiB 必须写明「仅 CALLS」。wall < 398 s 用三次冷建的最大值，不用中位数。同机噪声约 3%：develop 534.552 s 和同代码复测 550.575 s 相差 16.023 s。单次 wall 不作数。校验和的计算算进 wall，打开 generation 时的一次校验算进查询 p95（第 8 节）。certified 依赖 lexer 的迭代修复（第 7 节），并且调用行数对抽取阶段的合计，不对清单里抄回来的数（第 8 节）。

**阶段 2 候选。** 父进程 VmHWM < 1 GiB 只在四段 VmHWM 测完之后才考虑写进阶段 2 的 RFC。现在它不是门。

**全种类磁盘没有测。** 探针的 1,756,913,216 字节是 CALLS 进段、其它种类不落库。这个数不能外推成「全部种类仍低于 2 GiB」。

## 5. 四个选项

### A. 紧凑图：字符串收成 id，边是 CSR，mmap 查询

做法：路径、名字、种类各收成一次整数 id。调用边写成排序后的整数数组，正向一份、反向一份，用 delta + varint（或再 zstd）压进不可变段文件，查询时 mmap。SQLite 只留符号、FTS 和少量元数据。调用方 / 被调用方变成按下标切片，不再走 B 树。

已测的计数探针（第二轮库，只读，不是一次冷建）：

- 2,916,093 条 calls，180,458 个不同字符串
- 词表 6.7 MiB
- 6 个 uint32 的原始 id 数组 66.7 MiB（装配 4.8 s，排序 2.0 s）
- 反向 CSR（delta + varint）25.5 MiB，再 zlib 16.3 MiB，偏移 0.7 MiB
- 正向加反向大约 51 MiB，加词表 6.7 MiB
- 40 个名字只比计数：SQL p50 0.006 ms / p95 0.009 ms；CSR p50 / p95 记到小数点后三位是 0.000 ms；计数不一致 0

这 51 MiB **没有**把 `callee_full` 的源码文本和 `receiver_hint` 放进去。它是 id 数组的体积，不是「答案要和今天一样」时的段体积。下面第 6 节的丢弃探针把这些字段放进去之后，段文件是 176,795,762 字节和 198,933,869 字节。那两个数才是兼容答案形状时的已测体积。

若把全部边种类都按同样密度放进 CSR：calls 约占全部边的一半，**估计**全种类段在数百 MiB 这一档，不是数 GiB。这是按行数外推，没有为 references / imports / contains / extends 各做一份 CSR，不能当磁盘验收。

预期（写探针之前的判断，供对照）：磁盘能进 2 GiB，查询从 B 树变成切片，父进程不再为边持有数百万个 Python 对象，所以 RSS 也应该明显下降。

探针之后要改口的部分：磁盘、wall、查询、认证可以同时成立；RSS 进 1 GiB 不成立。见第 6 节。边离开 SQLite 之后，父进程还握着 Synapse 的符号上下文和跨文件解析的函数索引。那一部分在边已经不在堆上时仍然大约 2.8 GiB。

怎么验收：协议和记录项见阶段 1 RFC 第 7、8 节。对照库用同一份代码、不开新存储的冷建。#2071 把文件存成 `#fid`，逐字段不能和真实路径比。比较用排序后的多重集合。段的顺序是名字 id 序。p95 用完整的 `query_callers` / `query_callees` / `search_symbols`。第 6 节 SQLite 复测的 callers p95 是 108.359 ms；早先材料里的 0.250 ms 是更薄的查询。

停的条件见第 7 节。

### B. 聚合边：一个 (caller, callee, kind) 一行，加次数和行号列表

做法：不再每个调用点一行，而是每个 `(caller, callee, kind)` 一行，带调用次数和压缩过的行号列表。

已测（第二轮库，只读）：

- calls 2,916,093
- distinct `(caller_name, callee_name, file_path)` 1,768,229，比值 **1.649**
- 再算上 `caller_line`：1,816,705，比值 **1.605**

不是一个数量级。行数少三分之一左右，字符串和 B 树还在。单靠聚合，磁盘目标 < 2 GiB 达不到。

预期：实现简单，答案要改成「一行多行号」，查询延迟差不多，RSS 几乎不动，因为大头不是重复行。

验收：上面的 distinct 已经做完，不必再为这个否决重跑冷建。若有人仍要做原型，验收是建完后的 dbstat，而不是「行数变少」。行数变少而页数不变，算失败。

### C. 两级懒索引：冷建只有符号骨架，调用边以后再补

做法：冷建只写符号骨架和 name→file 的 postings。调用边在第一次查询或后台补上。没补完时，完成标志必须是假的。不能在边还不在的时候说索引是完整的。

已测的约束，不是一次懒索引冷建：

- 第二轮库里，边和边索引之外的页已经是 1498.8 MiB。这是 dbstat 的分页账，不是「我们跑过一次不建边的冷建，wall 是多少」。
- 认证和「调用方答案相同」都要求冷建结束时边已经在。若把推迟的工作仍算进 wall，成本回到原地，< 398 s 不会因为「先不建边」而成立。
- `published AND certified` 若定义成「范围完整且没有认证错误」，懒索引要么不认证，要么把补边算进同一次 wall。

预期：冷建 wall 和当次 RSS 会下降，下降的是还没做的那一半工作。磁盘下限仍在约 1.5 GiB 的骨架上（已测页数，不是新的计时）。查询在边补完之前必须被标成不完整，否则 agent 会把空的调用方列表当成「没有调用方」。

验收：

1. 冷建结束时如果边不在，清单状态不是 `complete`。需要某种边的工具在该种类缺席时报告不完整。一个布尔盖不住「calls 有了、references 没有」。
2. 补边完成后，用第 4 节的全表多重集合对完整 SQLite 基线。对上之前，该种类保持缺席。
3. 把补边的 wall 单独记一笔。若「冷建 + 补边」不小于 398 s，这个选项没有完成时间目标，只能作为「先给一个不完整但诚实的索引」的产品行为，不能作为性能方案。

### D. 工作进程直接写段，父进程不留解析上下文；Rust 抽取器仅在它真能抽 Java 时才考虑

两件不同的事。

父进程不攒解析结果：develop 的 `index_parallel` 把全部工作进程结果收成一个列表再提交。那是 6.46 GiB 的一部分。让父进程每收到一个文件就提交并丢掉 `symbols_json` / `call_edges_json` 等大字段，是任何新存储都要做的，否则新格式会先在父进程里用旧格式膨胀一次。

已测：丢弃探针里这样做了。边已经不在 SQLite、也不在父进程的边列表里之后，父进程 VmHWM 仍是 2,890,428 KiB。所以「父进程不持有解析 JSON」是必要的，它没有把 RSS 带进 1 GiB。剩下的堆是回填时的解析上下文，不是那 3 万个文件的 JSON。

工作进程直接写二进制行：没有单独测过。丢弃探针仍由父进程把调用收成整数数组再在 `finish()` 写成 CSR。工作进程直写能再去掉父进程里的那份数组（大约一百到两百 MiB 这一档，**估计**，按 12 个 uint32 × 300 万行）。它解决不了 2.8 GiB 的解析上下文。

Rust 抽取器：`aimasteracc/tree-sitter-analyzer-rs` 存在。公开仓库，2026-11-22 创建，默认分支 `main`，README 写明是实验性重写，Stage 0–1，不是正式发布。范围是 JSON 信封、MCP 门面分发，以及 Python 语言插件。契约测试停在 `todo!`。没有 Elasticsearch 需要的 Java 抽取。不要为这个设计把那个仓库 vendoring 进来。以后只有它真的能抽 Java，并且和现有插件的调用边逐条对过，才重新打开这个选项。

验收：把 VmHWM 按阶段拆开记。抽取阶段一条，跨文件回填一条，Synapse 一条，`finish()` 一条。若抽取阶段已经超过预算，问题在解析树，不在边存储。若抽取阶段低、Synapse 阶段高，问题在解析上下文，应进第 7 节的阶段 2，而不是再压 CSR。

## 6. 丢弃的端到端探针（不在本 PR 里）

为了不再靠猜，这次在写设计之前跑过一版端到端探针：环境变量打开时，CALLS 进 CSR，其它边种类不落库，符号仍在 `ast_symbol_rows`，工作进程结果流式提交，跨文件回填和 Synapse 按批对数组做。默认路径不打开这个变量。

探针代码没有进入本 PR，也不作为实现保留。下面的数是那次运行的原始结果，用来否决或收紧第 5 节的预期。换一台机器或换语料，这些数作废。

两版都是 published、`scope_complete` 真、`certification_errors` 0、`errors` 0、`backfill_errors` 0、文件 29,908、符号 1,007,825、`edges` 表 0 行。这个「认证通过」是缺陷：认证只看了文件范围，边表 0 行仍然 `certification_errors` 0。阶段 1 的认证必须抓住空边表，规则在第 8 节和阶段 1 RFC 第 4.3 节。

多出来的 1 个文件和 240 个符号是 `EsqlBaseLexer.java`。探针把递归上限调到 10000 才抽出这个文件。SQLite 复测没有这样做，文件数是 29,907。评审禁止用提高递归上限来过认证。前置是 #2071 的迭代遍历，单独 PR。阶段 1 的基线和候选都建在那份代码上，文件数 29,908。

| | 未存 hint、未在 finish 去重 | 存了 hint，并在 finish 按唯一键留最后一次 |
|---|---:|---:|
| wall | 300.011 s | 313.256 s |
| ast_cache | （该次摘要未单列成同名字段） | 264.256 s |
| 父进程 VmHWM | 2,890,428 KiB | 3,559,792 KiB |
| 父+子 RSS 峰值 | 2,903,172 KiB | 3,564,884 KiB |
| 磁盘 | 1,734,414,661 | 1,756,913,216 |
| 段文件 | 176,795,762 | 198,933,869 |

工具 JSON 里的经过时间是 297.515 s 和 311.19 s。表里的 wall 含进程启动到退出。父+子峰值和父进程 VmHWM 几乎相同，峰值不在工作进程上。

后一版的回填：跨文件 `total` 3,016,229、`resolved` 8,509、`unchanged` 3,007,720、`errors` 0。Synapse `total` 3,007,720、`resolved` 1,381,049、`unchanged` 1,626,671、`errors` 0。
SQLite 复测的对应数：跨文件 `total` 2,916,044、`resolved` 8,413；Synapse `total` 2,916,044、`resolved` 1,339,523。

调用计数差：3,016,229 − 2,916,044 = 100,185。第二轮库里 lexer 的 calls 是 49。剩下 100,136。收起之后的段行数没有记下来，段目录在 SQLite 复测删掉 `.ast-cache` 时消失了。因此这 100,136 **未核实**，不能写成「已经按唯一键收掉的重复行」。3,016,229 是收起前的跨文件 `total`。这 100,185 也不能写成「段比 SQLite 多十万条调用」或「差在 lexer」。原始数在 `docs/call-graph-store-redesign/probe-baseline.json`。

和同一次代码的 SQLite 冷建比查询（同一 40+40+40，完整 API，先热身再记）：

| | SQLite 复测 | 段（后一版） |
|---|---:|---:|
| callers p50 / p95 | 106.372 / 108.359 ms | 0.195 / 0.489 ms |
| callees p50 / p95 | 0.458 / 0.708 ms | 0.142 / 0.229 ms |
| symbols p50 / p95 | 1.784 / 14.466 ms | 1.874 / 13.640 ms |

108 ms 是 `query_callers` 返回完整记录的 p95，已在 SQLite 复测上再测一次（106.372 / 108.359）。早先 #2071 材料里的 callers p95 0.250 ms 是更薄的查询，不能和这格混用。

答案（这是旧的 40+40+40，不是第 4 节的门）：

- 被调用方：40 个名字逐条相同。
- 调用方：38 个名字逐条相同。2 个名字共 6 行，段的 `callee_resolved_file` 为空，SQLite 里有文件。阶段 1 的答案门不豁免这 6 行。
- 符号：6 个名字不同（AND、ASSIGN、COLON、COMMA、DOT、FALSE）。差的都是 `EsqlBaseLexer.java` 里多出来的一行。`search_symbols` 在 100 条处封顶，AND / ASSIGN / DOT 被这一行挤掉了另一条。两边都用迭代遍历抽出这个文件之后，这 6 个名字才有资格进比较。

**5 行 Rust。** 样本里是 `filter.rs` 的 `resolve::<ThrowRuntimeExAndDefault>`，调用方行 1315、1323、1331、1339、1347。节点 id 形如 `.../filter.rs:resolve::<ThrowRuntimeExAndDefault>:1318`。`graph/edge_store.py` 的 `parse_node_id` 用 `rsplit(":", 2)`，文件被切成 `.../filter.rs:resolve:`，名字变成 `<ThrowRuntimeExAndDefault>`。SQLite 的显示文件来自回填写入的 `callee_resolved_file`。探针没有走这步回填。全表规模在同代码复测库上：`target_node_id` 含 `::` 的 calls 是 597 条、29 个文件；71 条同时含 `<`，526 条不含。样本的 5 行只是子集。切分修复是单独的 issue 和 PR，那份 PR 重数这 597。段仍要用和 SQLite 相同的回填填上 `callee_resolved_file`。

**1 行 `new AllocationDecider`。** 根因已在复测库 generation `35d9290d770a4966b0f5e306aa7c84f1` 上对过，不是未解释的缺口。

`StatelessIndexBalanceAllocationDeciderIT.java` 的 `createAllocationDeciders`（caller_line 306）在 callee_line 308 上有三条不同的 `callee_name`：

| callee_name | resolution | callee_resolved_file |
|---|---|---|
| `appendToCopy` | `project` | `.../CollectionUtils.java` |
| `createAllocationDeciders`（`super.`） | `local` | 该 IT 文件自己 |
| `AllocationDecider`（`new AllocationDecider`） | 仍是 `unknown` | 列被写成该 IT 文件；metadata JSON 里仍是空字符串 |

`cache/query.py` 的 `_SQL_UPDATE_CALLEE_RESOLVED` 按 `file_path`、`caller_line`、`caller_name`、`callee_line` 更新，不按 `callee_name`，也不改 `callee_resolution`。`super.createAllocationDeciders` 的解析文件因此写到了仍是 `unknown` 的兄弟行 `new AllocationDecider` 上。该文件的 `symbols_json` 没有名为 AllocationDecider 的 function 或 method；匿名类抽出的函数是 `canRebalance`（行 309）。类定义在 `server/src/main/java/org/elasticsearch/cluster/routing/allocation/decider/AllocationDecider.java`。段按边下标写回填，这一边自己的解析文件是空，所以只差这一列。`receiver_binding` 和 `import_alias` 两边都是空，不是绑定差异。

同一库的规模（calls 2,916,044）：同一 `(file_path, caller_line, caller_name, callee_line)` 上 `callee_name` 多于一个的有 669,817 组、1,866,113 行。`resolution` 仍为 `unknown`、解析文件非空、且该文件等于另一 `callee_name` 兄弟行的解析文件的，有 1,334 行。`unknown` 且解析文件非空的一共 1,379 行，查询已补进 `probe-sql-evidence.txt` 的 Q10。1,334 是上界：两行合法解析到同一文件时也会计入。样本里确认被兄弟行写上的是这一条。粗键的修复是单独问题。阶段 1 的答案门零豁免：段走和 SQLite 相同的回填，比较同一份代码的两份索引。粗键先修好，两边都显示修好的文件；没修好，两边都显示同一个兄弟文件。

对照第 4 节：wall 313.256 s 低于 398 s，但是单次；1b 取三次的最大值。磁盘 1,756,913,216 字节低于 2 GiB，而且只在其它种类被丢掉时成立，所以它是 1b 的参照，不是 1a 的成绩。published 为真。certified 是上面的假绿。查询 p95 没有变差。没有去重字典的 2,890,428 KiB 已经比 2,786,752 KiB 高 103,676 KiB。后一版 3,559,792 KiB 更高。两版都没有一个可以写成「去掉字典就过门」的测量。

磁盘命中有一个必须写明的条件：references、imports、contains、extends **没有**写进段，也没有留在 SQLite。空的 `edges` 表几乎不占页。若这些种类要留下来，磁盘会高于 1.64 GiB。高多少没有测，不要用第 5 节 A 的「估计数百 MiB」去承诺仍低于 2 GiB。

RSS 从 2,890,428 KiB 升到 3,559,792 KiB，升幅对应 `finish()` 里那张约 300 万项的去重字典，段文件只增加了约 22 MiB。起点 2,890,428 KiB 已经高于 2,786,752 KiB。流式去重是 1a 前那次单变量测量要改的唯一变量，测量结果出来之前不把内存门写成已通过。四段 VmHWM 这次没记。

探针的提交、补丁、40 个名字、SQL 和原始日志在 `docs/call-graph-store-redesign/`。基线树是 develop `2af72a68`。补丁不完整：它 import `graph/call_segment.py`，stash 里没有这个文件。develop 列是 `23b8b314`。第二轮冷建是 `9bfb9d95`。前一版探针的原始日志没有留下，上表第一列是唯一记录。

## 7. 建议的组合和分阶段

默认存储继续是一行一条边的 SQLite。评审已经采纳这个判断。

理由来自已测数：

- B 的折叠只有 1.65 倍，不能当主存储。
- C 不能在「冷建结束即认证且答案相同」的定义下单独成立。它变成完成标志的规则：边没建完，工具就报告不完整。
- D 的 Rust 抽取器今天抽不了 Java，排除出范围。父进程不攒解析结果仍然要做，做完之后 RSS 仍在 2.8 GiB 以上。
- A 的段能把调用查询、wall 和磁盘一起做低，前提是阶段和种类分开设门。1 GiB 被探针否掉，原因是解析上下文，不是 CSR 不够紧。空边表上的认证通过也是缺陷，见第 6 节。

分阶段。上一阶段没走，下一阶段不开工。评审结论和仍开放的问题在第 11 节。

### 阶段 0 — 这次评审

结论已经写下。本修订和 `docs/rfc-call-graph-segment-stage1.md` 是这一阶段的产出。仍然不写代码。

停：若后续把结论改成继续只在 SQLite 里削浪费，就不开放段的实现 PR。

### 阶段 1 — 仅 CALLS，默认关闭，拆成 1a 和 1b

规格在阶段 1 RFC。前置有两件，都在 1a 的实现 PR 之前：

1. lexer 的迭代遍历，单独 PR，沿 #2071 的三处改写。禁止 `setrecursionlimit`。基线和候选都用那份代码来建，文件数 29,908。certified 依赖它。
2. 确定性：同一份代码、开关关闭，对 Elasticsearch 和下面的 Django 各做两次冷的 SQLite 全建。两次的调用方全表多重集合相等，被调用方也相等。有差行就不开始拿候选来比。

分层样本的取法写死，运行记录列出抽到的名字。调用方查询的总体是被调用名字，被调用方查询的总体是调用方名字。每一层按名字的 UTF-8 字节序取前 20 个，不足 20 就全取。大扇出这一层先按该名字的调用边行数从高到低，行数相同再按名字排，只保留行数至少 50 的名字，再取前 20。无调用方：入边行数为 0。含 `::`：名字里有这两个字符；Elasticsearch 这一层不得为空。非 ASCII：名字含大于 U+007F 的码点；这一层若为空，记录写 0。全表多重集合仍是门，分层不能代替它。

Python 仓库钉死为 `https://github.com/django/django` 的 `47fe39af56ecd0ad73b9c7562511015e96b91b80`（5.2.8）。该提交的 git tree 未截断，`.py` blob 是 2,818 个。Django 和 Elasticsearch 都做全表多重集合，Django 不是只冒烟。

**1a 双写。** SQLite 留全部种类。段再写一份 `calls`。磁盘不设门。下表是开关打开时的读法。开关关闭时回答不带 `served_from`。

| 读 | 段可用（`calls` 为 complete，generation 一致，校验和通过） | 段缺失、过期或校验失败 |
|---|---|---|
| `query_callers`、`query_callees`、`has_call_edges` | 段，`served_from=segment` | SQLite，`served_from=sqlite` |
| 其它 `FROM edges` 的读者 | SQLite | SQLite |

**1b 单写。** 另一个实现 PR，1a 的独立验收通过之后才开工。`calls` 的 `store=segment`。references、imports、contains、extends、implements 的 `store=sqlite`，不是 `absent`，也不是「没建」。段不可用或 `stale` 时回退 SQLite。表里没有所要的 calls、而抽取合计又大于 0，就报告不完整。开关打开时回退回答带 `served_from=sqlite`。

走（1a）：两次 SQLite 基线的全表多重集合先相等；同一次双写里段与 SQLite 的全表多重集合相等，再加分层样本，零豁免；开关打开时 `served_from=segment`；第 8 节的完成语义用例通过；父进程 VmHWM 对照 RFC 第 7 节的 2,880,044 KiB。那一数就是这三次验收冷建的最大值，不是事先写下再另测的门，而且高于 2,786,752 KiB。Elasticsearch 与 Django `47fe39af` 都做这次同构建核对。`make real-world-corpus` 在默认关闭时仍绿，这只覆盖默认路径。查询 p95 用完整的 `query_callers`，含打开 generation 时的那一次校验，对照第 6 节的 108.359 ms。

走（1b）：1a 已经在它自己的 PR 里通过独立验收；1b 的答案门和完成语义仍然成立；磁盘 < 2 GiB 且标注仅 CALLS；三次冷建 wall 的最大值 < 398 s，wall 含校验和计算；published 且 certified，认证对照的是抽取合计。

停：1a 未独立通过就开 1b；多重集合有差行；默认关闭时现有测试或默认 JSON 字节变了；用提高递归上限换认证。1 GiB 留在阶段 2。内存门没有在实现 PR 之前写下；RFC 第 7 节补记的是同一组三次，不把这件事写成事先设门。

构建代码的代理和跑验收的代理必须是两个。会触发发布的合并需要 Yu 的明确批准。

### 阶段 2 — 把解析上下文移出父进程峰值

1 GiB 是候选。四段 VmHWM 测完之后，阶段 2 的 RFC 要么写下 < 1 GiB，要么写下那时测到的新上限。实现 PR 里不改口径。

段记录从阶段 1 起就留下 `callee_resolved_file`、解析种类、`receiver_binding`、`import_alias`。方向在实现时再选：Synapse 的符号上下文分批丢掉，或工作进程写回已经解析的文件。

走：同机同语料达到阶段 2 RFC 里的上限，全表多重集合不比阶段 1 差。
停：为了压内存让 `callee_resolved_file` 成片变空。

### 阶段 3 — 其它边种类

references、imports、contains、extends，以及表里已有的 implements，进段或留在 SQLite，并且被工具读到。种类缺席时工具报告不完整。空的成功结果只留给抽取合计为 0 且清单 count 为 0 的种类，与第 8 节和阶段 1 RFC 第 4.3 节同一条规则。

走：与全部种类仍在 SQLite 的基线多重集合一致。磁盘门改成那次测到的数，写进该阶段的 RFC。
停：某个工具在种类还没搬完时返回空并标成成功。

### 阶段 4 — 默认打开，并准备回滚

1a 的答案门、1b 的性能门、阶段 2 的内存上限、阶段 3 的种类门都走过之后，才把默认拨到段。回滚见第 9 节。

走：默认打开后 `make real-world-corpus` 绿，并且开关打开的验收也绿。改了 CLI 旗标或 MCP 工具名，就在同一提交改 `docs/CODEMAPS/`。
停：认证从真变假，或多重集合出现新的差异。默认拨回 SQLite，在默认打开的状态下不修。

## 8. MCP 兼容和完成语义

阶段 1 切到段上的 `query_callers` / `query_callees` / `has_call_edges` 保持今天的字段：`caller_name`、`caller_file`、`caller_line`、`callee_name`、`callee_full`、`callee_file`、`callee_resolved_file`、`callee_line`、`depth`，以及有注解绑定时的 `receiver_binding`、有改名导入时的 `import_alias`。`callee_line` 今天是 `target.line or edge.line or 0`，0 是假值，这个怪癖保留。

开关关闭时，MCP 和 CLI 的默认 JSON 与今天逐字节相同：不出现 `served_from`，也不新增不完整字段。本设计不把任何字段标成「默认可加」。`tree-sitter-analyzer-rs` 按字节比较 v3.12 信封金样，所以默认路径用省略，而不是先加字段再改金样。开关打开时回答才带 `served_from`（`segment` 或 `sqlite`）。不完整用现有的 `completeness=incomplete`，加上现有的 `completeness_reason` / `completeness_reasons`。实现时往现有闭集加原因码：`EDGE_KIND_ABSENT`、`EDGE_SEGMENT_STALE`、`EDGE_SEGMENT_UNAVAILABLE`。开关关闭时不发出这些码。

深度大于 1 的下一跳：调用方队列带文件，被调用方队列的文件是空。这是现行 BFS 的行为。

`search_symbols` 有结果上限。符号是否相同要分两层看：`ast_symbol_rows` 的全表，和被上限截断的 API。

完成状态五种：`not_built`（没有清单）、`building`（文件可以在临时名下，清单还没改名）、`failed`（正式清单写着失败）、`complete`、`stale`（曾经 complete，增量或代已前进，段不再可读）。清单最后写入，先 fsync 再 `rename` 成正式名，然后才发布 generation。已发布的代里没有正式清单，读者按 `not_built`。`stale` 不读段，回退 SQLite。

`complete` 的不变量：清单列出的文件都在，校验和一致；每个 `store=segment` 的种类正向边数等于反向边数，也等于该种类的边数；清单里的 generation id 等于当前代。校验和在冷建里计算，时间算进 wall。进程打开一个 generation 时校验一次并记住结果；查询 p95 含这次打开，不在每条查询上重算整份校验和。

认证的对照是抽取阶段，不是清单。每个文件的抽取结果已经带 `call_edges` 这个整数（`cache/indexer_io.py` 返回的长度）。收据有两个数。`extracted_call_sites` 是这些整数之和，在去重之前，只决定空成功：`complete` 且存储为 0 仅当这个和是 0。`expected_calls` 是同一批调用点按 `(source_node_id, target_node_id, kind, line)` 做与 `INSERT OR REPLACE` 相同的折叠之后的行数。存储行数对 `expected_calls`。折叠前的和可以更大；拿它去对 SQLite 行数，在有重复键时不可达。`expected_calls` 从抽出的边上算，不从清单 count 抄。1a 还要求同一次双写里段与 SQLite 的全表多重集合相等。其它种类同样：折叠前合计大于 0 而 SQLite 为 0 是空表，认证失败；折叠前合计为 0 才是「没有这种边」。

`kinds` 覆盖全部种类：calls、references、imports、contains、extends、implements。每一项有 `store`（`segment`、`sqlite` 或 `absent`）和 `count`。`absent` 表示没写进任何存储，读者报告不完整（`EDGE_KIND_ABSENT`）。`store=sqlite` 且对照合计为 0、count 为 0，是「没有这种边」。1b 里 calls 是 `segment`，其余五种是 `sqlite`，不是 `absent`。`has_call_edges` 为真只表示 calls 可查。`scope_complete` 仍只表示文件范围。用例在阶段 1 RFC 第 8 节：只有 yaml/md/json 的仓库、一个没有调用的脚本、一个有调用的源码仓库。

增量：第一份 RFC 只承诺冷建。对一个已经有段的代做增量，拒绝运行，或者把状态改成 `stale` 并回退 SQLite。`stale` 段不读。新边不追加进旧段。

## 9. Schema、迁移、回滚

不给 `edges` 加列。现有插入是按位置的，加列会把行写坏。

段文件放在该代的数据库旁边，例如 `call-segment/lexicon.bin`、`rev.csr`、`fwd.csr`，外加最后改名发布的清单。SQLite 继续放符号行、FTS、`ast_index`、认证。内存库没有目录，就不写段。段记录从第一天留下 `callee_resolved_file`、解析种类、`receiver_binding`、`import_alias`。

schema 版本：只有在「CALLS 不再写入 `edges`」成为默认时才涨。在那之前，段是旁边的文件。快照 schema 不为段去涨，除非快照本身要携带段。

迁移：不做 10 GiB 库的原地改写。下一次冷的 full index 写出新目录。旧库留到这次冷建替换它，和今天换 generation 的方式一样。

回滚：

1. 默认关。关了之后新的索引只写 `edges`，回答里没有 `served_from`。
2. 删掉段目录不损坏 SQLite。1a 删段之后查询回到 B 树，多重集合仍在。
3. 1b 的 `edges` 里没有 CALLS。删段之后查询变为不完整，回滚是再跑一次冷建把行写回去。发布说明里写这一句。没有把段反解回 SQLite 的计划，除非阶段 4 的 RFC 补上。
4. 回滚是一次正常的索引。不提供绕过 GitFlow 或认证的 admin 开关。

#2071 的 `path_ids`（文件存成整数、节点 id 变成 `#fid:...`）是另一条线。本文的答案比较用真实路径。两套不在同一次迁移里绑在一起。

## 10. 风险

- 没有去重字典的探针是 2,890,428 KiB，已经比 2,786,752 KiB 高 103,676 KiB。把字典拿掉不会自动过门。RFC 第 7 节写下的门是 2,880,044 KiB，来自 1a 自己的三次开关打开冷建，比 2,786,752 KiB 高 93,292 KiB。
- 1b 把非调用边留在 SQLite，`store=sqlite`。若实现改成 `absent`，xref、类层次、导入、约束、UQL 会把缺席读成空成功。空表和「确实没有」靠抽取合计分开，不靠 count 是否为 0 这一件事。
- 递归上限 10000 能让 lexer 在这次探针里认证通过，C 栈不够时会段错误。AST 深度大约 1207。阶段 1 用迭代遍历，单独 PR。
- `parse_node_id` 的 `rsplit(":", 2)` 影响 597 条 calls，不是样本里的 5 行。粗更新键会把兄弟行的解析文件写到 `new AllocationDecider` 这种行上，上界 1,334 行。两处都是单独修复。答案门零豁免，所以段必须走和 SQLite 相同的回填，比较才有同一份基线。
- 完整 `query_callers` 在 SQLite 上是 108.359 ms p95。薄计数是亚毫秒。验收脚本调用完整路径。
- 本文的数留在本文和 `docs/call-graph-store-redesign/`。不写进 README 或宣称登记。实现重测之后才能出现在 README 里。
- 1a 的磁盘会高于今天的 SQLite。拿 1a 的磁盘去对 2 GiB，会把阶段 1 判错。

## 11. 评审结论和仍开放的问题

已经定下的：

1. 默认存储继续是一行一条边的 SQLite。
2. 阶段 1 只做 CALLS，默认关闭。1a 双写，验收答案和完成语义，磁盘不设门。1b 单写，才设磁盘和 wall。
3. 阶段 1 的内存门是 RFC 第 7 节的 2,880,044 KiB。它是 1a 实现三次开关打开冷建的最大值，写在实现 PR 已经打开之后，所以「不超过门」只在同一次测量上成立。2,890,428 KiB 的探针已经高于 2,786,752 KiB 共 103,676 KiB，去掉字典不算过门；写下的门本身也高于 2,786,752 KiB 共 93,292 KiB。1 GiB 仍是阶段 2 的候选。
4. 磁盘 < 2 GiB 只标注「仅 CALLS」，属于 1b 或更后。wall 用三次的最大值。1b 是 1a 通过之后的另一个实现 PR。
5. 答案门是全表多重集合加分层样本，零豁免。脚本走完整的 `query_callers`。
6. `::` 的切分和 `new AllocationDecider` 的粗键各自另开 issue 和 PR。段用和 SQLite 相同的回填。
7. lexer 用 #2071 的迭代遍历，单独 PR。禁止提高递归上限。certified 依赖它，两边都是 29,908 个文件。
8. 第一份 RFC 只承诺冷建。增量拒绝，或把段标过期并回退 SQLite。
9. 排除 `tree-sitter-analyzer-rs`，直到它能抽 Java。
10. 阶段 1 RFC 只写 CALLS 段和完成清单，不把阶段 2 的 1 GiB 写进门。
11. 构建代理和验收代理分开。会触发发布的合并需要 Yu 的明确批准。
12. 下一步仍然是文档。本 PR 不写代码，不合并。

仍开放的只有一件：四段 VmHWM 测完之后，阶段 2 的上限写 < 1 GiB，还是写一个更高的已测数。那份决定放在阶段 2 的 RFC，不在实现 PR 里临时改。

## 12. 本文不做什么

- 不改索引代码，不加环境变量，不加 CLI 旗标，不涨 schema 版本。
- 不合并 #2071，不改 #2071 的分支。
- 不把第 6 节的数写进 README。
- 不把探针打进可运行的代码。补丁、名单和原始日志只在 `docs/call-graph-store-redesign/`，供核对第 6 节。
- 不把本修订当成实现许可。实现等阶段 1 RFC 被接受。
