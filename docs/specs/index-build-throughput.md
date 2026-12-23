# 首次建库与增量更新的吞吐量（#1993）

## 如何判定一分钟建库

在相同机器、源码和工具环境，从没有索引的独立目录启动完整 CLI，计到它返回。
单独测源码不变的增量同步。生成样本不计时，源码页可能已热。不能把建库后的首次
查询、预制索引恢复或只生成符号表算作完整建库。输出必须成功发布、范围完整、
零认证错误且文件数和调用关系与预期相符。记录未通过的试验。

对每个规模分别记录文件数、符号数、调用数和总耗时。固定每文件调用数，再改变
文件数；固定文件数，再改变每文件调用数。简单样本达标不能推断大仓达标。
Elasticsearch 的原基线在 [冷建成本](../full-index-cold-cost.md)，
已有索引的查询另见 [导航延迟](navigation-latency.md)。

## 空表写入

强制重建先清理主表和派生表。开始批量写入时以真实边表状态决定是否跳过逐文件
删除、延后创建二级索引。保留唯一约束，补全查询索引后才可回填和发布。已有边时
必须保留逐文件替换，即使没有一条已解析的调用。不能跳过源码冻结和版本校验。

提交队列只对每条新到的结果计算一次原有四项 JSON 长度。达到文件数或累计长度
上限立即交出这一批，顺序、跨块边界、单独超限的一行和末尾不足一批的行为不变。
校验真实 SQL 删除次数、批次边界、写入进度以及重建前后的调用内容。

## 复现实验

在仓库根目录执行下列命令。每个规模使用全新临时目录。脚本在每个阶段启动前
和成功后分别输出一行 JSON。非零退出或只有开始行的阶段不得计作达标。

```bash
uv run python -m scripts.benchmark_index_build --files 10000 --calls 3
uv run python -m scripts.benchmark_index_build --files 20000 --calls 3
uv run python -m scripts.benchmark_index_build --files 10000 --calls 40
uv run python -m scripts.benchmark_index_build --files 20000 --calls 40
```

每个文件有一个 Java 类和一个名字唯一的静态方法，每 100 个文件一个包。第 i 个
方法调用环上前方的 3 或 40 个方法。脚本在计时外按环的位置独立枚举预期关系，
对照按路径、调用方、被调用方、解析类型和目标文件排序的全部调用行摘要。
全建和同步各用一个新进程，文件上限比样本多 10，禁用常驻进程。临时目录用后释放。
命令行的开始和结束包含进程启动、发现、冻结、写库、回填、认证和发布。

## 2026-12-23 单轮对照

Apple M5，10 个逻辑核，macOS 26.6.2，Python 3.12.13。基线为
`23348e2a1`，与本次空表装入和批次计量改动对照。两种规模、两种调用密度，
每个版本每格只测一次。最大规模先跑改动版，再从基线归档加载原代码复测。
其余三组先跑基线。单位为秒。

| 文件 | 符号 | 调用 | 空库基线 | 空库改动后 | 无变更同步基线 | 无变更同步改动后 |
|---:|---:|---:|---:|---:|---:|---:|
| 10,000 | 30,000 | 30,000 | 9.50 | 9.10 | 6.03 | 5.96 |
| 20,000 | 60,000 | 60,000 | 19.33 | 18.65 | 12.00 | 12.11 |
| 10,000 | 30,000 | 400,000 | 22.73 | 22.58 | 8.71 | 8.26 |
| 20,000 | 60,000 | 800,000 | 56.27 | 52.44 | 18.81 | 18.99 |

16 次均发布成功、范围完整且未报告认证错误。每次的调用行摘要都和独立预期一致。
最大样本的空库数据库文件从 436,256,768 字节变成 424,026,112 字节。
两版在这个样本上都跑进一分钟。不能从单轮推断稳定提速，两个两万文件样本的
无变更同步略慢。样本仅有唯一方法名和规则调用，没有接口分派、重载和深继承。

## 2026-12-23 Spring 真实源码对照

在 TSA `f530ce0f7` 上使用 [Spring Framework](https://github.com/spring-projects/spring-framework/tree/ee2d5cbe4b7a7553579050b8668abd2924072ced)
和 [Spring Boot](https://github.com/spring-projects/spring-boot/tree/4f153f065644f55e201867b43911c63b482cc8ea)。
两份官方源码包的 11,475 和 12,010 个文件都逐项核对了 Git 树路径与 blob 内容。
Boot 声明的 Framework 是 7.1.1-SNAPSHOT，选用的 Framework 是 7.1.2-SNAPSHOT。
这里测静态源码分析，未运行 Gradle 或构建应用。

Apple M5，10 个逻辑核，macOS 26.6.2，Python 3.12.13。每个项目解包到独立目录，
另外在一个空父目录下放入 `spring-framework/` 和 `spring-boot/` 两份无缓存副本。
不使用符号链接连接工程。先联合，再依次单独测 Framework 和 Boot，每次用全新进程。
下载、解包和内容校验不计时，源码页可能已热。全建前无索引。父进程用单调时钟
从启动 CLI 计到退出，峰值按 macOS 的 `wait4` 返回值记录，不是多个进程的峰值之和。

```bash
TSA_RESIDENT=off python -m tree_sitter_analyzer --project-root "$ROOT" --full-index --full-index-mode full --full-index-max-files 40000 --format json
TSA_RESIDENT=off python -m tree_sitter_analyzer --project-root "$ROOT" --full-index --full-index-mode incremental --full-index-max-files 40000 --format json
```

| 根目录 | 源文件 | Java | 符号 | 调用边 | 空库秒 | 无变更同步秒 | 两轮峰值 MiB（空库 / 同步） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Framework | 9,713 | 9,303 | 240,750 | 527,234 | 68.112 | 35.955 | 1,213.8 / 564.4 |
| Boot | 9,187 | 8,742 | 174,257 | 291,003 | 49.167 | 34.093 | 997.1 / 555.7 |
| 公共父目录 | 18,900 | 18,045 | 415,007 | 818,237 | 133.480 | 74.284 | 1,215.6 / 698.2 |

各一次，不能据此推断稳定耗时。六轮都完整发布，认证和回填零错误。将 Java 文件
逐一与相应 Git 树的路径对照，均没有漏收和多收。给两份独立索引的路径加上目录
前缀，全部源码路径的并集与联合索引完全相同。联合索引从父目录重新建立，未拼接
两份现有数据库。两个独立建库串行合计 117.279 秒，联合建库多用 16.201 秒。
只有 Boot 这一轮空库建成用时小于一分钟。

同一根目录的全建与无变更同步，按调用文件、调用方名称及定义行、目标名、调用行、
解析类别、目标路径和目标定义行排序，逐行计算的摘要分别相等。这个对照只能发现
两轮之间的变化。下面的错连在两轮中都出现了。

联合索引约 2 GiB。默认 512 MiB 快照预算下，
`--codegraph-status --codegraph-status-no-lag` 报 `INDEX_SNAPSHOT_CAPACITY`。
仅在查询进程设置 `TSA_INDEX_SNAPSHOT_MIB=3072` 后复查，快照完整，读到 18,900 个
文件。该预算只在内存允许时调整，未更改默认值。

### 联合导航的核对点

从两个源码根的公共父目录查询。以下为修复前已发布索引的查询。

```bash
python -m tree_sitter_analyzer --project-root "$ROOT" --callers SpringFactoriesLoader.forDefaultResourceLocation --call-no-bodies --call-limit 200 --format json
python -m tree_sitter_analyzer --project-root "$ROOT" --uql "symbol('SpringFactoriesLoader.forDefaultResourceLocation').callers().tests()" --uql-limit 100 --format json
```

- Framework 在 [SpringFactoriesLoader.java 第 265 和 279 行](https://github.com/spring-projects/spring-framework/blob/ee2d5cbe4b7a7553579050b8668abd2924072ced/spring-core/src/main/java/org/springframework/core/io/support/SpringFactoriesLoader.java#L265-L281)
  分别声明了无参和单参方法。Boot 的 [WebApplicationType.java 第 53 行](https://github.com/spring-projects/spring-boot/blob/4f153f065644f55e201867b43911c63b482cc8ea/core/spring-boot/src/main/java/org/springframework/boot/WebApplicationType.java#L53)
  无参调用，[SpringApplication.java 第 459 行](https://github.com/spring-projects/spring-boot/blob/4f153f065644f55e201867b43911c63b482cc8ea/core/spring-boot/src/main/java/org/springframework/boot/SpringApplication.java#L459)
  传了一个类加载器。把 `edges.callee_symbol_id` 连到 `ast_symbol_rows.id` 后，
  两条边都落到第 265 行，后一条落错了重载。
- 普通调用方查询保守返回 0 个确定调用方、43 个同名调用点，完整性为
  `unknown`。上面的两处调用都在同名候选中。UQL 选中两个声明，返回 40 条
  调用方记录（Boot 26、Framework 14），包括上面两处所在的方法。该阶段标为
  `incomplete`，测试阶段共 70 条，完整性为 `unknown`。不能用这批记录证明
  所有调用和测试都已找齐，也不能按名字把重载提升为确定绑定。

### 跨项目 Java 静态重载的验收条件

1. 独立根目录之间不共享候选。以共同父目录建库时，明确导入或全限定类名指向唯一
   项目类，调用的实参数量只匹配一个固定参数静态方法，才用其定义行区分同名重载。
   例中无参应指向第 265 行，单参应指向第 279 行，交换声明顺序不改变含义。
2. 从语法树统计实参与形参，嵌套调用、泛型参数、注解和注释不多计。相同参数个数、
   可变参数竞争、类型冲突、缺失证据或接收者被变量遮蔽时，不按声明顺序猜目标。
3. 验证持久化的定义行、普通调用方查询和 UQL。记录仍然不确定的候选。保留旧索引
   失效机制，声明改变后同步必须清除旧绑定，并与独立重建一致。
4. 首轮修复后，校验 43 个调用点发现尚有 12 个同包、3 个类内调用未绑定。
   同包类名应有唯一的包名与类型映射。对未限定调用，要求调用方本身是同一顶层类
   的静态方法，且无继承冲突。跨类裸名、同名类型冲突仍不推断为确定目标。
5. Java 跨行调用按方法名出现行记调用位置。只有实际调用边能排除该处的非调用
   引用提示。旁边的 `类名::方法名` 引用仍须报告。分别核对调用点数与去重调用方数。

### 修复后的联合回放

同机、同一对源码包，修复后的空库完整发布再次覆盖 18,900 个源文件，18,045 个
Java 路径与 Git 树逐一匹配，提取器版本均为 62。调用边共 822,388 条。跨行调用的
位置改为方法名所在行，不能要求与旧的调用表达式起始行逐条相等。此轮实耗
306.684 秒，同时执行旧库升级和测试，只作为正确性回放，不与上表作性能对比。

1. 从源码独立列出 `forDefaultResourceLocation(` 的出现位置，去掉两个声明及
   Javadoc 中的链接。按这对快照的两个签名，空括号指向第 265 行，非空指向
   第 279 行。逐个对比调用文件、方法名所在行、目标文件、目标符号行和边中的
   声明行，9 处无参、34 处单参全部一致，无多余或缺失调用。该核对只适用于这组重载。
2. 43 处调用来自 21 个源文件中的 40 个方法。普通查询有 40 个确定调用方，13 项
   完整性检查皆通过，0 个仅同名候选、0 个额外引用。换行的
   `LocalTestWebServer.java` 第 162 行和 `ProtocolResolverApplicationContextInitializer.java`
   第 27 行都直接定位到方法名。UQL 的符号及调用方阶段均为 `complete`，调用方中
   Boot 26 个、Framework 14 个。
3. UQL 的测试阶段仍有 70 条记录、完整性为 `unknown`。下一轮从
   `ConnectionDetailsFactories` 的非调用引用、`DockerComposeConnectionDetailsFactory.getResourceLoader`
   和 `ContainerConnectionDetailsFactory.registerHints` 的同名候选入手。还要分别核对
   未解析的入边和声明文件中的未解析调用。没有运行 Spring 测试或推断全部关联测试都已找齐。

另用修复前提取器 61 的联合索引跑增量升级。该进程在换行修正前启动，并发运行了
其他验证。18,900 个文件全部重新提取并发布，耗时 535.961 秒，43 处重载目标均正确，
旧行号仍有 2 处引用误报。不能用这轮估计无变更同步成本。再从固定快照取出包含
`forDefaultResourceLocation(` 的全部 21 份 Java 文件，保留相对路径，用
`f530ce0f7` 从零建库，换最终实现执行增量升级。源码未改，21 份文件全部重抽，
43 个调用点与目标行逐一相符，40 个调用方全部确认，查询状态为 `complete`。

本次只为无显式基类或接口的顶层类提供上述固定参数静态重载证据。缺少类型证据、
参数个数冲突、可变参数和同一行的多份声明均保留歧义。复测小项目可运行
`uv run pytest -q tests/unit/test_java_static_overload_index.py tests/unit/test_navigation_java_static_overloads.py`。

## 下一次从哪里接着做

1. 固定文件数、方法数和调用数，引入同名方法、接口分派和多层继承。
   按人工标注区分确定与可能的目标。将这些结果与简单环分开报告。
2. 在同一台 Linux 机器上用 Elasticsearch 固定版本复测。分开记录首次空库、
   源码不变、单文件修改、改名、删除和独立重建。每组交错重复，保留慢轮和失败。
   [建库跟踪项](https://github.com/aimasteracc/tree-sitter-analyzer/issues/1993)
   和[查询跟踪项](https://github.com/aimasteracc/tree-sitter-analyzer/issues/2081)独立验收。
3. 下一项候选设计是将 [同名候选复用](global-call-candidates.md) 前移到写入阶段。
   路径、语言、导入、作用域及接收者证据决定哪些集合可共享。保存方法签名、
   函数体调用和位置的独立变化，记录未命中的名字。编辑提示只能缩小首先核对的范围。
   由当前源码核实，依赖不完整就扩大重算，新增同名定义也必须让先前未命中的查询失效。
   按 [增量与独立重建对照](unknown-callers.md) 比较调用关系和证据，分别计入首次
   查询和后续查询耗时，防止把建库工作转嫁到查询。这项设计尚未实现。
