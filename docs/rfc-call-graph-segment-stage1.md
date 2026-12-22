# 阶段 1：仅 CALLS 的 CSR 段（默认关闭）

- **Status**: draft
- **作者**: 设计稿再评审（TSA推进官、智囊·CEO 采纳；REA验证官要求先改 R1–R6）
- **创建**: 2026-12-05
- **上次更新**: 2026-12-05
- **跟踪**: #1993。本文不关闭它。
- **会改到的路径**（实现 PR 才动，本 PR 不动）:
  - `tree_sitter_analyzer/cache/` 冷建与回填
  - `tree_sitter_analyzer/graph/edge_store.py` 的 `query_callers` / `query_callees` / `parse_node_id`
  - 认证与 generation 清单
  - `tests/` 里对应的既有行为文件（T-1：不加新的 `*_coverage*` 文件）

本文件是阶段 1 的 RFC。会议材料在 `docs/call-graph-store-redesign.md`。按 `rfcs/README.md`，实现前可以再抄一份带编号的 `rfcs/NNNN-*.md`；编号版的规格必须和本文一致。本文不授权写代码，也不合并。

## 1. 摘要

默认索引继续是一行一条边的 SQLite。阶段 1 在旁边增加一份只含 `calls` 的 CSR 段，默认关闭。1a 双写，验收答案和完成语义，磁盘不设门。1b 单写 `calls`，才做性能门，而且是 1a 独立验收通过之后的另一个实现 PR。段绑在当前索引代上。开关打开时，段不可用、过期或 `stale` 就读 SQLite，并带 `served_from`。开关关闭时默认 JSON 与今天逐字节相同。完成清单覆盖每一种边，并写明它在 segment、sqlite 还是 absent。空表和「这种边确实没有」用抽取阶段的合计分开。第一份实现只承诺冷建。

## 2. 范围

做：

- 冷的 full index 可以在开关打开时写出 CALLS 段。
- 完成清单：五种状态（含 `stale`），全部边种类，最后改名发布，和代一起发布。
- 1a 的读路径、回退、`served_from`。
- 1b 的读路径和性能门。
- 段记录预留 `callee_resolved_file`、解析种类、`receiver_binding`、`import_alias`。
- 验收用例（第 8 节）。

不做：

- 替换默认存储。
- 把 references、imports、contains、extends、implements 放进段。
- 把 `aimasteracc/tree-sitter-analyzer-rs` 引进来。那个仓库抽不了 Java。
- 增量重索引的段维护。遇到已有段的代，拒绝这次增量，或者把段标成过期并回退 SQLite。两种都禁止读过期段，也禁止往段里追加重复边。
- 提高递归上限。lexer 由单独 PR 走 #2071 的迭代遍历。
- 在本 PR 增加 CLI 旗标或 MCP 工具。旗标留到实现 PR，并在同一提交更新 `docs/CODEMAPS/`。

## 3. 动机

测量和否决写在设计稿第 3、5、6 节。这里只保留阶段 1 要守的数：

- 机器与语料：设计稿第 2 节。提交见 `docs/call-graph-store-redesign/probe-baseline.json`。
- #2071 第二轮父进程 VmHWM 是 2,786,752 KiB（`9bfb9d95`）。这是对照，不是段探针已经达到的门。
- 没有去重字典的探针是 2,890,428 KiB，比 2,786,752 KiB 高 103,676 KiB。去掉字典不等于过门。带字典的后一版是 3,559,792 KiB。
- 探针在 `edges` 表 0 行时 `certification_errors` 仍是 0。认证必须改成对照抽取合计，不能对照清单自己的 count。

## 4. 完成标志

一个布尔不够。清单同时有代的状态和种类清单。

### 4.1 代的五种状态

| 状态 | 读者看到什么 |
|---|---|
| `not_built` | 没有清单。段不存在。 |
| `building` | 段文件可以已经在临时名下。清单还没改名到正式名。读者当段不存在。 |
| `failed` | 正式清单写着 `failed`。读者当段不存在。 |
| `complete` | 正式清单写着 `complete`，并且下面的不变量都成立。 |
| `stale` | 曾经是 `complete`，增量或代已前进。读者不读段，回退 SQLite。 |

发布顺序：段文件先写完并 fsync；清单写入临时名，fsync，再 `rename` 成正式名；这之后才把 generation 目录改名到已发布的代。读者打开一个已发布的代时，没有正式清单就按 `not_built`。清单是最后写入的文件，并且靠改名发布。

`complete` 的不变量：

1. 清单列出的每个文件都在，校验和与清单一致。校验和在冷建中计算，算进 wall。
2. 每个 `store=segment` 的种类，正向边数等于反向边数，并且等于该种类的边数。
3. 每种边的 count 等于抽取收据里的合计，不从清单抄回认证字段再比较。
4. 清单里的 generation id 等于这份清单所在代的 id。

进程打开一个 generation 时做一次校验，并把结果留在该进程里。查询 p95 含这一次打开的成本。规格不在每条查询上重算整份校验和。若实现改成每条查询都重算，p95 必须含那个成本；本 RFC 选择打开时校验一次。

### 4.2 按种类，而不是一个布尔

`kinds` 覆盖每一种边：`calls`、`references`、`imports`、`contains`、`extends`、`implements`。每一项有 `kind`、`store`（`segment`、`sqlite` 或 `absent`）、`count`。`store=segment` 的项再加正向数、反向数和校验和。

- `store=absent`：这个种类没有写入段，也没有写入 SQLite。需要它的工具报告不完整，原因码 `EDGE_KIND_ABSENT`。
- `store=sqlite`：行在 SQLite。1b 的 references、imports、contains、extends、implements 用这个值，不用 `absent`，也不叫「没建」。
- `store=segment`：行在段里。阶段 1 只有 `calls` 可以是 `segment`。
- `store=sqlite` 或 `store=segment`，count 为 0，并且该种类的抽取合计也是 0：这种边确实没有。工具可以返回空的成功，`completeness=complete`。
- count 为 0 而抽取合计大于 0：这是空表，认证失败，工具报告不完整。SQLite 侧和段侧同一条规则。
- 代是 `building`、`failed` 或 `stale`：不读段。`stale` 回退 SQLite，原因码在回退仍缺这一种时才用 `EDGE_SEGMENT_STALE`。
- `has_call_edges` 为真只表示 `calls` 可查。`scope_complete` 仍只表示文件范围。阶段 1 不改这两个字段的含义。

### 4.3 认证必须看见空的边表

探针的失败形态：`scope_complete` 真、`certification_errors` 0、`SELECT COUNT(*) FROM edges` 是 0。认证只看了文件范围。

对照是抽取阶段留下的收据，不是清单上的 count。`cache/indexer_io.py` 对每个成功文件返回 `call_edges`（该文件抽出的调用点数）。收据在清单 `rename` 之前写好，里面有两个数：

- `extracted_call_sites`：这些整数之和，去重之前。它只用来区分「确实没有调用」和「不该是空的」。`complete` 且存储为 0，只有这个和也是 0 才算空成功。
- `expected_calls`：同一批抽出的调用点，按 `edges` 的唯一键 `(source_node_id, target_node_id, kind, line)` 做与 `INSERT OR REPLACE` 相同的折叠之后的行数。存储里的 calls 行数对这个数。折叠前的和可以大于它；用折叠前的和去对 SQLite 行数，在有重复键时永远失败，所以那条不变量不可达。`expected_calls` 从抽出的边上算，不从清单的 count 抄。

规则：

- `extracted_call_sites > 0` 且存储 calls 为 0：失败。
- 存储 calls 不等于 `expected_calls`：失败。
- `extracted_call_sites == 0` 且存储 calls 为 0，代为 `complete`：空成功。此时 `expected_calls` 也是 0。
- 1a：同一次双写里，SQLite 的 calls 行数和段的 calls 行数都等于 `expected_calls`，并且两边的全表多重集合相等。这是同一次构建的对照，不是两次分开的冷建。
- 1b：段的 calls 行数等于 `expected_calls`。SQLite 的 calls 行数是 0，`store=segment`。认证字段记录收据里的 `expected_calls`，不把清单 count 抄进去再和清单比。
- 其它种类用抽取阶段按种类留下的每文件计数之和（折叠前）判断空与非空；存储行数对折叠后的合计。SQLite 上 0 行只有在该种类折叠前合计为 0 时才是「没有这种边」。

夹具三份。只有 yaml/md/json 的仓库和一个没有调用的脚本都是空成功，认证结果相同。有调用的源码仓库与这两份不同：折叠前合计大于 0 时存储 0 行则失败，存储等于 `expected_calls` 才通过。

清单写 `complete` 而校验和、计数或 generation id 对不上，认证失败，读者按段不可用处理。

## 5. 读哪一份存储

段只在清单状态 `complete`、generation id 一致、并且打开 generation 时的那一次校验通过时可读。否则回退 SQLite。`stale` 按不可用，不读。`served_from` 只在开关打开时出现，取值 `segment` 或 `sqlite`。开关关闭时这个字段不出现。

### 5.1 阶段 1a 双写

SQLite 仍写入全部种类。段再写一份 `calls`。磁盘不设门。

| 读 | 条件 | 存储 |
|---|---|---|
| `query_callers`、`query_callees`、`has_call_edges` | 段的 `calls` 可用 | 段，`served_from=segment` |
| 同上 | 段缺失、过期、校验失败、代不一致 | SQLite，`served_from=sqlite` |
| 其它 `FROM edges` 的读者 | 1a 的表里仍有全部种类 | SQLite |

1a 的答案门在「调用方 / 被调用方走段」时跑。回退路径要另有一条用例：把段改成过期之后，同一查询的 `served_from` 是 `sqlite`，答案与只写 SQLite 的基线一致。

### 5.2 阶段 1b 单写

1b 的实现 PR 在 1a 的独立验收通过之后另开，不和 1a 写在同一个 PR 里。`calls` 只进段，不进 `edges`，`store=segment`。references、imports、contains、extends、implements 仍进 SQLite，`store=sqlite`。性能门在这一档。

| 读 | 条件 | 结果 |
|---|---|---|
| 调用方 / 被调用方 | 段的 `calls` 可用 | 段，`served_from=segment` |
| 调用方 / 被调用方 | 段不可用 | 回退 SQLite。表里没有 `calls` 时结果是不完整，`served_from=sqlite`。禁止返回和「真的没有调用方」一样的成功空列表 |
| 需要 references / imports / contains / extends / implements 的工具 | 该种类在 SQLite | SQLite |
| 同上 | `store=absent` | 不完整 |

单写下每个会读边的工具都要有一条用例：抽掉它需要的种类，结果带不完整。实现 PR 从代码里枚举 `FROM edges` 的读者（设计稿写文档时看到的模块包括 `graph/edge_store.py`、`cache/query.py`、`call_path.py`、`class_mro.py`、`knowledge_graph/builder.py`、`hyphae/evaluator.py`），清单以那次枚举为准，缺一个读者即验收失败。

### 5.3 增量

第一份实现只承诺冷建。对一个已经有段的代做增量重索引：拒绝运行，或者把状态改成 `stale`（读者因此回退 SQLite）。不读 `stale` 段。不把新边追加进旧段。冷建会换一个新的代，旧代的段留在旧代上。

## 6. 段记录

记录至少留下这些字段，阶段 1 就要占位：`callee_resolved_file`、解析种类、`receiver_binding`、`import_alias`。另外保留今天 `_call_edge_entry` 的形状：`caller_name`、`caller_file`、`caller_line`、`callee_name`、`callee_full`、`callee_file`、`callee_resolved_file`、`callee_line`、`depth`。`callee_line` 仍是 `target.line or edge.line or 0`。深度大于 1 时，调用方队列带文件，被调用方队列的文件是空。

`callee_resolved_file` 走和 SQLite 相同的回填。阶段 1 的答案门没有豁免行。

已知的两处差异，修复都是单独的 issue 和 PR，门本身不收豁免名单：

- `parse_node_id` 用 `rsplit(":", 2)`。`::` 会把文件切坏。同代码 SQLite 复测（generation `35d9290d770a4966b0f5e306aa7c84f1`）上，`target_node_id` 含 `::` 的 calls 是 597 条、29 个文件；其中 71 条同时含 `<`，526 条不含 `<`。样本里的 5 行只是 `filter.rs` 的子集。SQLite 靠回填把显示文件填回去。段要填同一列。切分修复单独做，并在那份 PR 里把 597 这个规模重新数一遍。
- `new AllocationDecider` 那一行的根因在设计稿第 6 节。粗更新键也是单独问题。修复先落地，两边都显示修好的文件；没落地，两边都显示同一份被写上的兄弟文件。比较的是同一份代码建出来的两份索引。

比较按排序后的多重集合，不按段的名字 id 序，也不按 SQL 的 `ORDER BY source_node_id, target_node_id, line`。

## 7. 构建和内存

没有去重字典的探针已经测得父进程 VmHWM 2,890,428 KiB，比 2,786,752 KiB 高 103,676 KiB。去掉那张约 300 万项的字典，并不使这次测量通过 2,786,752 KiB。带字典的 3,559,792 KiB 更高。

本节原来要求：1a 的实现 PR 之前先做单变量测量，把三次父进程 VmHWM 的最大值写回本节，然后才开实现 PR。这个顺序没有发生。实现 PR #2079 先开。下面这三次是那份实现在开关打开时的冷建，同时充当内存门和 1a 的内存验收。所以「三次的最大值不超过写下的门」只在同一次测量上成立，不是先写下门、再拿另一组三次去比。

机器：4 核，`MemTotal` 16,387,328 kB，`SwapTotal` 0。语料：elasticsearch `12601b3ce75eb0533b61f739c003a8cbd6ac2991`。父进程 VmHWM 取进程退出时的值。四段数字是阶段边界上的累计 VmHWM，不是增量。退出值可以高于 `finish` 样本，因为后面的阶段还会分配。

| 次序 | 退出 VmHWM | wall | extraction | cross_file_backfill | synapse | finish | generation |
|---|---|---|---|---|---|---|---|
| 1 | 2,679,660 KiB | 606.592 s | 1,269,932 | 1,453,876 | 2,533,964 | 2,611,132 | `19e2a87d6e3248ba83b4fb8c918fc4a2` |
| 2 | 2,851,244 KiB | 594.557 s | 1,272,284 | 1,454,656 | 2,533,588 | 2,752,648 | `438b4256e8544588bfa501f6f2ffdffb` |
| 3 | 2,880,044 KiB | 630.98 s | 1,300,956 | 1,478,624 | 2,558,664 | 2,776,744 | `beae467976504d169a723ce2d2135cea` |

阶段 1 的内存门是这三次退出 VmHWM 的最大值 **2,880,044 KiB**。它比 #2071 第二轮的 2,786,752 KiB 高 93,292 KiB。不把旧上限写成已经达到。1a 没有 wall 门。这三次 wall 的中位数是 606.592 s，最大值是 630.98 s，都高于 #2071 第二轮的 492.274 s。1b 的 398 s 不是这道门。抽取、跨文件回填、Synapse、`finish()` 的四段 VmHWM 仍是阶段 2 的输入。1 GiB 只是阶段 2 的候选。

磁盘 < 2 GiB 这个句子只许写成「仅 CALLS」，并且只属于阶段 1b 或更后。1a 不拿磁盘验收。wall 在 1b 用三次冷建的最大值，不用中位数。三次都要小于 398 s。wall 含清单校验和的计算。同机噪声约 3%：develop `23b8b314` 的 534.552 s 和 `2af72a68` 复测的 550.575 s 相差 16.023 s。单次 wall 不作数。

lexer 是阶段 1「已认证」的前置。修法是 #2071 的迭代遍历（`extract_comments_from_body`、Java receiver hint 的局部变量、递归抽取这三处），单独 PR。禁止 `setrecursionlimit`。基线和候选都用那份已经能抽出 `EsqlBaseLexer.java` 的代码来建，文件数是 29,908。少这一文件的索引不能拿来做阶段 1 的认证比较。

另一项前置：确定性。同一份代码、开关关闭，对同一语料连续两次冷建 SQLite。调用方全表多重集合相等，被调用方也相等。有差行就不拿候选来比。Elasticsearch 和 Django 都要做这两次。

## 8. 验收用例

答案相同的定义：`calls` 的调用方记录和被调用方记录做全表多重集合核对，再加分层样本。旧的「计数在 20 与 200 之间、按名字取前 40」不再当门。

分层取法：调用方查询的总体是被调用名字，被调用方查询的总体是调用方名字。每一层按名字的 UTF-8 字节序取前 20 个，不足 20 就全取，名字写入运行记录。

- 大扇出：按该名字的调用边行数从高到低，行数相同再按名字排，只保留行数至少 50 的名字，再取前 20。
- 无调用方：入边行数为 0。
- 含 `::`：名字含这两个字符。Elasticsearch 这一层的个数必须大于 0。
- 非 ASCII：名字含大于 U+007F 的码点。这一层若为空，记录写 0。

全表多重集合仍是门。分层样本不能代替它。

脚本调用完整的 `query_callers`、`query_callees`、`search_symbols`。不用 `COUNT(*)` 充当答案门。符号要同时看 `ast_symbol_rows` 全表和被上限截断的 API。开关打开时，答案门断言 `served_from=segment`。

语料两份，都做全表多重集合。Elasticsearch 见设计稿第 2 节。Python 仓库钉为 `https://github.com/django/django` 提交 `47fe39af56ecd0ad73b9c7562511015e96b91b80`（5.2.8）。该提交 git tree 未截断，`.py` blob 2,818 个。Django 不是只冒烟。

新路径打开时的验收算进走的条件。`make real-world-corpus` 在默认关闭时变绿，只说明默认路径没坏。

构建的代理和跑验收的代理必须是两个代理。任何会触发发布的合并（`release/*`、`hotfix/*`、发到 PyPI）需要 Yu 的明确批准。阶段 1 的实现 PR 目标仍是 `develop`，不合并进 `main`。

用例：

1. **状态和空调用分得开。** `not_built`、`building`、`failed`、`stale` 对 `query_callers` 给出 `completeness=incomplete` 和对应原因码。三份夹具：只有 yaml/md/json 的仓库、一个没有调用的脚本，这两份 `expected_calls` 为 0，`complete` 且 count 为 0 是空成功；一个有调用的源码仓库，存储 calls 为 0 则认证失败。1a 下边表 0 行且抽取合计大于 0 时，`certification_errors` 不为 0。
2. **增量之后没有可读的过期段。** 在有段的代上跑增量：要么拒绝，要么状态为 `stale`。开关打开时随后的 `query_callers` 是 `served_from=sqlite`。段文件的字节数不因这次增量增加。
3. **单写下按工具报告不完整。** 1b 的索引里抽掉某个非 calls 种类，每个需要该种类的读者都报告不完整，而不是空的成功。
4. **全表多重集合。** 1a 是同一次双写：段与这次构建写入的 SQLite 做调用方和被调用方全表多重集合核对，不是另一次冷建。分层样本四类都出现，并且含 `::` 的那一类覆盖到 `callee_resolved_file`。差一行即失败。另一次只写 SQLite 的基线只用于 R5 的确定性，不代替这次同构建对照。
5. **lexer。** 两边文件数都是 29,908，都含 `EsqlBaseLexer.java`。实现里搜不到把递归上限调高的调用。
6. **性能。** 第 7 节写下的内存门是 2,880,044 KiB，来自 1a 自己那三次开关打开的冷建，不是实现 PR 之前的另一组测量。「不超过那个数」因此只在同一次测量上成立，并且这个数高于 2,786,752 KiB。四段 VmHWM 留在第 7 节。1a 不报磁盘门。1b 的磁盘 < 2 GiB 且标注仅 CALLS；wall 三次的最大值 < 398 s，含校验和计算；查询 p95 含打开 generation 时的一次校验。
7. **回滚。** 开关关闭后新的冷建只写 `edges`，回答里没有 `served_from`。删掉段目录之后，1a 的查询仍从 SQLite 答出同一多重集合。1b 删段之后查询变为 `completeness=incomplete`，再跑一次冷建写回 SQLite 之后恢复。没有把段反解回 SQLite 的路径。
8. **开关关闭时字节相同。** 同一请求、开关关闭，MCP 与 CLI 的默认 JSON 与改动前逐字节相同。本 RFC 不列出默认可加字段，所以没有允许的额外键。`tree-sitter-analyzer-rs` 按字节比较 v3.12 信封金样，默认路径不改那些金样。

## 9. CLI 与 MCP

本 RFC 的文档 PR 不加旗标、不加工具、不改 `docs/CODEMAPS/`。

实现时两边同一开关，默认关：

- CLI 一个长旗标，MCP 同一含义的参数。名字在实现 PR 里定，并同时改 `docs/CODEMAPS/cli.md` 与 `docs/CODEMAPS/mcp-tools.md`。
- 开关关闭时不增加 `served_from`，也不改 `completeness`。默认 JSON 与今天逐字节相同。不把新字段写成可选加项，因此不改 v3.12 信封金样。
- 开关打开时回答才带 `served_from`。不完整沿用 `completeness=incomplete` 和 `completeness_reason` / `completeness_reasons`。原因码加入现有闭集：`EDGE_KIND_ABSENT`、`EDGE_SEGMENT_STALE`、`EDGE_SEGMENT_UNAVAILABLE`。
- CLI 的 JSON 在 stdout，诊断仍在 stderr。空的 `results` 配 `completeness=complete` 只留给抽取合计为 0 的种类。

## 10. 缺点

- 1a 把边存两份，磁盘比今天的 SQLite 更大。这是故意的，所以 1a 不设磁盘门。
- 1b 让 `calls` 离开表。任何没接清单的读者都会把缺席看成「没有调用」。第 8 节第 3 条就是为了拦住这个。
- 流式去重若做丢了，唯一键 `(source_node_id, target_node_id, kind, line)` 的最后一次写入会和 `INSERT OR REPLACE` 不一致。答案门会红，这是预期。
- 阶段 1 仍把解析上下文留在父进程。没有去重字典的探针是 2,890,428 KiB。第 7 节记下的内存门是 2,880,044 KiB，高于 2,786,752 KiB，而且就是 1a 那三次验收冷建的最大值。它不是 1 GiB，也不是把 2,786,752 KiB 写成已经通过。

## 11. 替代方案

- **继续只在 SQLite 里削浪费。** 评审可以停在这里。阶段 1 就不开工。
- **阶段 1 就单写并且同时要求 1 GiB。** 探针已经做到 3,559,792 KiB。这个组合会把阶段 2 的工作塞进阶段 1。
- **用聚合边当主存储。** 设计稿第 5 节 B：折叠只有 1.65 倍。
- **冷建不写边，查询时再补。** 认证和相同答案要求边在冷建结束时已经在。
- **引入 tree-sitter-analyzer-rs。** 它抽不了 Java。排除。

## 12. 先前工作

设计稿第 5 节 A 的计数探针：CALLS 的 id 数组大约 51 MiB 加词表 6.7 MiB，那是不含 `callee_full` 文本的体积。端到端探针的段是 198,933,869 字节。阶段 1 的记录要带第 6 节的字段，体积以端到端那次为参照，实现时重测。

#2071 的 `path_ids`（文件变成 `#fid`）是另一条线。答案比较用真实路径。

丢弃探针的补丁在 `docs/call-graph-store-redesign/probe-segment.patch`。它 import `graph/call_segment.py`，文件本身不在补丁里，也不在 stash 里。补丁不能应用。100,136 这个差没有收起后的段行数，状态是未核实。SQL 和原始输出在 `probe-sql-evidence.txt`。

## 13. 先红的测试

实现 PR 先写会失败的测试，再写存储。测试加进既有文件（T-1）。每条对应第 8 节的一项，断言用精确相等。

至少包括：

- 清单临时名下，读者不读段。
- 改名之后 generation id 不一致，`served_from=sqlite`。
- 抽取合计大于 0 且存储 calls 为 0 时认证失败。合计为 0 且存储为 0 时是空成功。
- 1b 的段 calls 行数等于抽取收据，不把清单 count 抄进认证字段再比较。SQLite calls 为 0 且 `store=segment`。
- 正向边数不等于反向边数时，清单不能是 `complete`。
- 全表多重集合在一个小夹具上相等；夹具里含 `::`、含一条与 `new AllocationDecider` 同类的粗键（同一 caller 行、同一 callee 行、两个 callee 名）。
- 增量夹具：第二次写入不增加段的边数，状态为 `stale` 或被拒绝，查询也不再读段。
- 开关关闭时，MCP 与 CLI 的默认 JSON 与改动前逐字节相同。

Elasticsearch 冷建和 Django 全表核对不放进默认快速门。它们走实现 PR 里写明的验收命令，默认 `uv run pytest -q` 仍只守夹具。

## 14. 验收勾选

- [ ] 五种状态，以及抽取合计为 0 的空成功，在夹具里分得开
- [ ] 抽取合计大于 0 时空边表不能认证通过；1b 不拿清单 count 做自比
- [ ] 1a 答案门：全表多重集合，零豁免，脚本走 `query_callers`，开关打开时 `served_from=segment`
- [ ] 两次冷 SQLite 基线的全表多重集合相等之后才比候选
- [ ] `stale` 段回退；开关打开时 `served_from=sqlite`
- [ ] 1b 的非 calls 种类是 `store=sqlite`；`store=absent` 时 `completeness=incomplete` 且带原因码
- [ ] 第 7 节的内存门是 2,880,044 KiB，由 1a 自己的三次开关打开冷建同时充当门和验收；它高于 2,786,752 KiB；四段 VmHWM 已记录
- [ ] 1b 在单独 PR 中、且在 1a 独立验收之后；磁盘 < 2 GiB 且标注仅 CALLS；wall 三次的最大值 < 398 s
- [ ] 开关关闭时 MCP/CLI 默认 JSON 与今天逐字节相同
- [ ] lexer 迭代修复已在基线和候选里，文件数 29,908
- [ ] Elasticsearch 与 Django `47fe39af56ecd0ad73b9c7562511015e96b91b80` 都在开关打开时做了全表多重集合
- [ ] 默认关闭时现有快速门和 `make real-world-corpus` 仍绿
- [ ] 构建代理与验证代理不是同一个
- [ ] 发布合并有 Yu 的明确批准（若这次合并会触发发布）

## 15. 过程

本文状态是 draft。实现 PR 在本文被接受之后另开，目标 `develop`，不合并。构建代码的代理不跑最终验收；验收由另一个代理按第 8 节执行。会触发发布的合并需要 Yu 的明确批准。
