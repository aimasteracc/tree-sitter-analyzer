# 阶段 1：仅 CALLS 的 CSR 段（默认关闭）

- **Status**: draft
- **作者**: 设计稿评审之后的修订（TSA推进官、智囊·CEO 有条件采纳；REA验证官要求先改目标）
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

默认索引继续是一行一条边的 SQLite。阶段 1 在旁边增加一份只含 `calls` 的 CSR 段，默认关闭。阶段 1 拆成 1a 和 1b：1a 双写，验收答案和完成语义，磁盘不设门；1b 单写 `calls`，才做性能门。段绑在当前索引代上。段不可用或过期时读 SQLite，响应带 `served_from`。完成状态按边的种类记录。空表和「这种边确实没有」必须能分开。第一份实现只承诺冷建。

## 2. 范围

做：

- 冷的 full index 可以在开关打开时写出 CALLS 段。
- 完成清单：四种状态，按种类，最后改名发布，和代一起发布。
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
- #2071 第二轮父进程 VmHWM 是 2,786,752 KiB（`9bfb9d95`）。这是阶段 1 的内存上限。
- 丢弃探针后一版是 3,559,792 KiB。它不过门。多出来的是 `finish()` 里约 300 万项的去重字典。
- 探针在 `edges` 表 0 行时 `certification_errors` 仍是 0。这是缺陷，阶段 1 的认证必须抓住它。

## 4. 完成标志

一个布尔不够。清单同时有代的状态和种类清单。

### 4.1 代的四种状态

| 状态 | 读者看到什么 |
|---|---|
| `not_built` | 没有清单。段不存在。 |
| `building` | 段文件可以已经在临时名下。清单还没改名到正式名。读者当段不存在。 |
| `failed` | 正式清单写着 `failed`。读者当段不存在。 |
| `complete` | 正式清单写着 `complete`，并且下面的不变量都成立。 |

发布顺序：段文件先写完并 fsync；清单写入临时名，fsync，再 `rename` 成正式名；这之后才把 generation 目录改名到已发布的代。读者打开一个已发布的代时，没有正式清单就按 `not_built`。清单是最后写入的文件，并且靠改名发布。

`complete` 的不变量：

1. 清单列出的每个文件都在，校验和与清单一致。
2. 每个种类的正向边数等于反向边数，并且等于该种类的边数。
3. 这些计数和认证字段一致。认证字段要能读到种类计数，不能只读文件范围。
4. 清单里的 generation id 等于这份清单所在代的 id。

### 4.2 按种类，而不是一个布尔

清单里有 `kinds`。每一项是种类名、边数、正向数、反向数、这一类文件的校验和。阶段 1 的种类清单里只有 `calls` 可以是 `complete`。其它种类不出现在段的 `kinds` 里。

缺席和零要分开：

- 种类不在 `kinds` 里：这个种类没建。需要它的工具报告不完整。
- 种类在 `kinds` 里且状态随代为 `complete`，边数是 0：这种边确实没有。工具可以返回空的成功结果。
- 代是 `building` 或 `failed`：即使文件里已经有行，也报告不完整。
- `has_call_edges` 为真只表示 `calls` 可查。它不表示整张边表是满的。
- `scope_complete` 和今天的 `certification_errors` 表示文件范围有没有抽完。它们不表示边的种类齐全。阶段 1 要加的是上面的清单，不是把这两个字段改义。

### 4.3 认证必须看见空的边表

探针的失败形态：`scope_complete` 真、`certification_errors` 0、`SELECT COUNT(*) FROM edges` 是 0。认证只看了文件范围。

阶段 1 的认证规则：

- 1a（双写）：`calls` 在 SQLite 里。边表的 `calls` 行数是 0，认证失败。清单说 `calls` 完成时，清单计数必须等于 SQLite 的 `calls` 行数，两边都是 0 也失败。Elasticsearch 这种有源文件的语料上，0 行不是「确实没有调用」。
- 1b（单写）：`calls` 只在段里。SQLite 的 `calls` 行数是 0 可以，但只有清单状态是 `complete`、`calls` 边数大于 0、正向等于反向、并且认证字段抄的是清单计数。段和表都是 0 行，认证失败。
- 清单写 `complete` 而校验和、计数或 generation id 对不上，认证失败，读者按段不可用处理。

## 5. 读哪一份存储

段只在清单状态 `complete`、generation id 一致、校验和通过时可读。否则回退 SQLite。响应带 `served_from`，取值 `segment` 或 `sqlite`。过期段按不可用，不读。

### 5.1 阶段 1a 双写

SQLite 仍写入全部种类。段再写一份 `calls`。磁盘不设门。

| 读 | 条件 | 存储 |
|---|---|---|
| `query_callers`、`query_callees`、`has_call_edges` | 段的 `calls` 可用 | 段，`served_from=segment` |
| 同上 | 段缺失、过期、校验失败、代不一致 | SQLite，`served_from=sqlite` |
| 其它 `FROM edges` 的读者 | 1a 的表里仍有全部种类 | SQLite |

1a 的答案门在「调用方 / 被调用方走段」时跑。回退路径要另有一条用例：把段改成过期之后，同一查询的 `served_from` 是 `sqlite`，答案与只写 SQLite 的基线一致。

### 5.2 阶段 1b 单写

`calls` 只进段，不进 `edges`。其它种类仍进 SQLite。性能门在这一档。

| 读 | 条件 | 结果 |
|---|---|---|
| 调用方 / 被调用方 | 段的 `calls` 可用 | 段，`served_from=segment` |
| 调用方 / 被调用方 | 段不可用 | 回退 SQLite。表里没有 `calls` 时结果是不完整，`served_from=sqlite`。禁止返回和「真的没有调用方」一样的成功空列表 |
| 需要 references / imports / contains / extends / implements 的工具 | 该种类在 SQLite | SQLite |
| 同上 | 该种类在表里也不在清单里 | 不完整 |

单写下每个会读边的工具都要有一条用例：抽掉它需要的种类，结果带不完整。实现 PR 从代码里枚举 `FROM edges` 的读者（设计稿写文档时看到的模块包括 `graph/edge_store.py`、`cache/query.py`、`call_path.py`、`class_mro.py`、`knowledge_graph/builder.py`、`hyphae/evaluator.py`），清单以那次枚举为准，缺一个读者即验收失败。

### 5.3 增量

第一份实现只承诺冷建。对一个已经有段的代做增量重索引：拒绝运行，或者把清单从 `complete` 改成过期（读者因此回退 SQLite）。禁止读过期段。禁止把新边追加进旧段。冷建会换一个新的代，旧代的段留在旧代上。

## 6. 段记录

记录至少留下这些字段，阶段 1 就要占位：`callee_resolved_file`、解析种类、`receiver_binding`、`import_alias`。另外保留今天 `_call_edge_entry` 的形状：`caller_name`、`caller_file`、`caller_line`、`callee_name`、`callee_full`、`callee_file`、`callee_resolved_file`、`callee_line`、`depth`。`callee_line` 仍是 `target.line or edge.line or 0`。深度大于 1 时，调用方队列带文件，被调用方队列的文件是空。

`callee_resolved_file` 走和 SQLite 相同的回填。阶段 1 的答案门没有豁免行。

已知的两处差异，修复都是单独的 issue 和 PR，门本身不收豁免名单：

- `parse_node_id` 用 `rsplit(":", 2)`。`::` 会把文件切坏。同代码 SQLite 复测（generation `35d9290d770a4966b0f5e306aa7c84f1`）上，`target_node_id` 含 `::` 的 calls 是 597 条、29 个文件；其中 71 条同时含 `<`，526 条不含 `<`。样本里的 5 行只是 `filter.rs` 的子集。SQLite 靠回填把显示文件填回去。段要填同一列。切分修复单独做，并在那份 PR 里把 597 这个规模重新数一遍。
- `new AllocationDecider` 那一行的根因在设计稿第 6 节。粗更新键也是单独问题。修复先落地，两边都显示修好的文件；没落地，两边都显示同一份被写上的兄弟文件。比较的是同一份代码建出来的两份索引。

比较按排序后的多重集合，不按段的名字 id 序，也不按 SQL 的 `ORDER BY source_node_id, target_node_id, line`。

## 7. 构建和内存

父进程 VmHWM 不得超过 2,786,752 KiB（#2071 第二轮，同一台机器、同一语料）。探针的 3,559,792 KiB 不过。`finish()` 禁止再持有一张约 300 万项、活过整次收尾的去重字典。去重在写出段的时候流过，或者在工作进程里做完再交出已经唯一的行。

每次冷建按阶段记下父进程 VmHWM：抽取、跨文件回填、Synapse、`finish()`。这四笔是阶段 2 的输入。1 GiB 只是阶段 2 的候选，要等这四笔测完再决定写不写进阶段 2 的 RFC。它不是阶段 1 的门。

磁盘 < 2 GiB 这个句子只许写成「仅 CALLS」，并且只属于阶段 1b 或更后。1a 双写时边索引还在，不拿磁盘验收。wall 在 1b 用三次冷建，三次都记下，门看中位数是否 < 398 s。同机噪声约 3%：develop `23b8b314` 的 534.552 s 和 `2af72a68` 复测的 550.575 s 相差 16.023 s。单次 wall 不作数。

lexer 是阶段 1「已认证」的前置。修法是 #2071 的迭代遍历（`extract_comments_from_body`、Java receiver hint 的局部变量、递归抽取这三处），单独 PR。禁止 `setrecursionlimit`。基线和候选都用那份已经能抽出 `EsqlBaseLexer.java` 的代码来建，文件数是 29,908。少这一文件的索引不能拿来做阶段 1 的认证比较。

## 8. 验收用例

答案相同的定义：`calls` 的调用方记录和被调用方记录做全表多重集合核对，再加分层样本。分层是：大扇出、没有调用方的名字、名字里含 `::`、非 ASCII 名字。样本的具体名字写进当次运行记录。旧的「计数在 20 与 200 之间、按名字取前 40」不再当门。

脚本调用完整的 `query_callers`、`query_callees`、`search_symbols`。禁止用 `COUNT(*)` 或只数行数的薄查询充当答案门。符号要同时看 `ast_symbol_rows` 全表和被上限截断的 API。

语料两份：Elasticsearch（设计稿第 2 节），再加一个中等规模的 Python 仓库冒烟。Python 仓库的 URL、提交和文件数写进运行记录。只有 Elasticsearch 不算阶段 1 走完。

新路径打开时的验收算进走的条件。`make real-world-corpus` 在默认关闭时变绿，只说明默认路径没坏，没有跑到段。

构建的代理和跑验收的代理必须是两个代理。任何会触发发布的合并（`release/*`、`hotfix/*`、发到 PyPI）需要 Yu 的明确批准。阶段 1 的实现 PR 目标仍是 `develop`，不合并进 `main`。

用例：

1. **四种状态分得开。** `not_built`、`building`（文件写了一半、清单仍是临时名）、`failed`、以及 `complete` 且 `calls` 边数为 0 的「确实没有」。前三个对 `query_callers` 报告不完整。最后一个返回空的成功，并且和「表是空的所以失败」不是同一个认证结果。另有一条：1a 下边表 0 行，`certification_errors` 不为 0。
2. **增量之后没有可读的过期段。** 在有段的代上跑增量：要么拒绝，要么清单不再是 `complete`。随后的 `query_callers` 是 `served_from=sqlite`。段文件的字节数不因这次增量增加。
3. **单写下按工具报告不完整。** 1b 的索引里抽掉某个非 calls 种类，每个需要该种类的读者都报告不完整，而不是空的成功。
4. **全表多重集合。** 同一代码、同一 lexer 修复上的 SQLite 基线与段，调用方和被调用方多重集合相等。分层样本四类都出现，并且含 `::` 的那一类覆盖到 `callee_resolved_file`。差一行即失败。
5. **lexer。** 两边文件数都是 29,908，都含 `EsqlBaseLexer.java`。实现里搜不到把递归上限调高的调用。
6. **性能。** 阶段 1 的父进程 VmHWM ≤ 2,786,752 KiB，并留下四段 VmHWM。1a 不报磁盘门。1b 的磁盘 < 2 GiB 且标注仅 CALLS；wall 三次，中位数 < 398 s。
7. **回滚。** 开关关闭后新的冷建只写 `edges`，`served_from=sqlite`。删掉段目录之后，1a 的查询仍从 SQLite 答出同一多重集合。1b 删段之后查询变为不完整，再跑一次冷建写回 SQLite 之后恢复。没有把段反解回 SQLite 的路径。

## 9. CLI 与 MCP

本 RFC 的文档 PR 不加旗标、不加工具、不改 `docs/CODEMAPS/`。

实现时两边同一开关，默认关：

- CLI 一个长旗标，MCP 同一含义的参数。名字在实现 PR 里定，并同时改 `docs/CODEMAPS/cli.md` 与 `docs/CODEMAPS/mcp-tools.md`。
- 回答信封增加 `served_from`。CLI 的 JSON 在 stdout，诊断仍在 stderr。
- 不完整用现有信封里的明确字段表达，空的 `results` 配成功状态只留给「这种边确实没有」。

## 10. 缺点

- 1a 把边存两份，磁盘比今天的 SQLite 更大。这是故意的，所以 1a 不设磁盘门。
- 1b 让 `calls` 离开表。任何没接清单的读者都会把缺席看成「没有调用」。第 8 节第 3 条就是为了拦住这个。
- 流式去重若做丢了，唯一键 `(source_node_id, target_node_id, kind, line)` 的最后一次写入会和 `INSERT OR REPLACE` 不一致。答案门会红，这是预期。
- 阶段 1 仍把解析上下文留在父进程。内存上限是 2.66 GiB 这一档，不是 1 GiB。

## 11. 替代方案

- **继续只在 SQLite 里削浪费。** 评审可以停在这里。阶段 1 就不开工。
- **阶段 1 就单写并且同时要求 1 GiB。** 探针已经做到 3,559,792 KiB。这个组合会把阶段 2 的工作塞进阶段 1。
- **用聚合边当主存储。** 设计稿第 5 节 B：折叠只有 1.65 倍。
- **冷建不写边，查询时再补。** 认证和相同答案要求边在冷建结束时已经在。
- **引入 tree-sitter-analyzer-rs。** 它抽不了 Java。排除。

## 12. 先前工作

设计稿第 5 节 A 的计数探针：CALLS 的 id 数组大约 51 MiB 加词表 6.7 MiB，那是不含 `callee_full` 文本的体积。端到端探针的段是 198,933,869 字节。阶段 1 的记录要带第 6 节的字段，体积以端到端那次为参照，实现时重测。

#2071 的 `path_ids`（文件变成 `#fid`）是另一条线。答案比较用真实路径。

## 13. 先红的测试

实现 PR 先写会失败的测试，再写存储。测试加进既有文件（T-1）。每条对应第 8 节的一项，断言用精确相等。

至少包括：

- 清单临时名下，读者不读段。
- 改名之后 generation id 不一致，`served_from=sqlite`。
- 1a 边表 0 行时认证失败。
- 1b 段 `calls` 完成且计数与认证字段一致时，边表 0 行的 `calls` 可以通过；计数是 0 则失败。
- 正向边数不等于反向边数时，清单不能是 `complete`。
- 全表多重集合在一个小夹具上相等；夹具里含 `::`、含一条与 `new AllocationDecider` 同类的粗键（同一 caller 行、同一 callee 行、两个 callee 名）。
- 增量夹具：第二次写入不增加段的边数，查询也不再读段。

Elasticsearch 冷建和 Python 仓库冒烟不放进默认快速门。它们走实现 PR 里写明的验收命令，默认 `uv run pytest -q` 仍只守夹具。

## 14. 验收勾选

- [ ] 四种状态和「确实没有边」在夹具里分得开
- [ ] 空边表在 1a 不能认证通过
- [ ] 1a 答案门：全表多重集合，零豁免，脚本走 `query_callers`
- [ ] 过期段回退，`served_from=sqlite`
- [ ] 1b 每个边的读者在种类缺席时报告不完整
- [ ] 父进程 VmHWM ≤ 2,786,752 KiB，四段 VmHWM 有记录
- [ ] 1b 磁盘 < 2 GiB 且标注仅 CALLS；wall 三次的中位数 < 398 s
- [ ] lexer 迭代修复已在基线和候选里，文件数 29,908
- [ ] Elasticsearch 与一个中等 Python 仓库都在开关打开时跑过
- [ ] 默认关闭时现有快速门和 `make real-world-corpus` 仍绿
- [ ] 构建代理与验证代理不是同一个
- [ ] 发布合并有 Yu 的明确批准（若这次合并会触发发布）

## 15. 过程

本文状态是 draft。实现 PR 在本文被接受之后另开，目标 `develop`，不合并。构建代码的代理不跑最终验收；验收由另一个代理按第 8 节执行。会触发发布的合并需要 Yu 的明确批准。
