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

## Elasticsearch 同机回放的验收条件

固定 [Elasticsearch 源码](https://github.com/elastic/elasticsearch/tree/12601b3ce75eb0533b61f739c003a8cbd6ac2991)。
历史记录在[原报告](https://github.com/aimasteracc/tree-sitter-analyzer/issues/1993)
和[发布成功后的复测](https://github.com/aimasteracc/tree-sitter-analyzer/issues/1993#issuecomment-7353529311)。
早期的 4,214 秒未发布，后来 913 秒发布了 29,907 个文件。二者只作历史背景。
本轮只比较同机的 `23348e2a1` 与 `856fd1374`，包含写入优化和 Java 语义改动。

1. 同一个解释器，同一个源码包解出两个无缓存根目录。串行执行，分别从空索引
   强制全建，再在各自的已发布索引上做源码不变的增量同步。沿用上文 Spring 命令。
   每次记录进程墙钟、峰值 RSS、文件、符号、调用边、数据库大小和阶段耗时。
   下载、解包、外部复核与查询在计时外。磁盘页可能已热。单轮差异不能证明稳定提速。
2. 退出成功且当前发布指针与本轮一致，范围完整，认证、提取、回填均无错误。
   从源码包独立列出全部 29,833 个 Java 文件，逐路径对照索引。无变更时必须复用
   已有文件，不能把重新提取算作命中。
3. 从源码独立定位 `Strings.cleanTruncate` 的 22 个调用点（含 7 个静态导入调用）。
   对照每个调用的文件和行、目标文件、符号名以及声明行（`Strings.java` 第 952 行）。
   用普通查询和 UQL 复核调用方法与完整性。此抽样不证明其余调用关系正确。
4. 任何漏收、错连、重复、未发布或认证失败都保留结果并单列，不能计为有效提速。
   以等数量替换路径及更改目标行的反例验证检查器。
5. 若调用行数变化，按文件、调用方法、方法起始行和被调用名称分组。用原始 Java
   语法树把每个调用表达式的起始行映射到方法名所在行。同名同位置按行去重，
   分别统计拆开的行、合并的行以及纯移动。无法解释的变化必须报错。

### 复测命令

从包含检查器的 TSA 仓库根目录执行。用当前虚拟环境的同一个 Python 加载各版
TSA 归档，在计时前检查导入路径。下例使用 macOS 的 `/usr/bin/time -l`；
Linux 可换用 `/usr/bin/time -v`，注意两者的最大常驻内存单位不同。
每次发布后立即检查，下一次同步会切换当前版本。日志写到源码目录之外。

```bash
set -eu
PY="$PWD/.venv/bin/python"
OUT="$(mktemp -d)"
echo "$OUT"
REV=12601b3ce75eb0533b61f739c003a8cbd6ac2991
curl -fLsS "https://codeload.github.com/elastic/elasticsearch/tar.gz/$REV" -o "$OUT/es.tar.gz"
for version in 23348e2a1 856fd1374; do
  mkdir "$OUT/tsa-$version" "$OUT/es-$version"
  git archive "$version" tree_sitter_analyzer pyproject.toml | tar -x -C "$OUT/tsa-$version"
  tar -xzf "$OUT/es.tar.gz" --strip-components=1 -C "$OUT/es-$version"
done
for version in 23348e2a1 856fd1374; do
  root="$OUT/es-$version"
  test ! -e "$root/.ast-cache"
  (cd "$OUT/tsa-$version" && "$PY" -c 'import tree_sitter_analyzer as t; print(t.__file__)')
  for mode in full incremental; do
    log="$OUT/$version-$mode"
    (cd "$OUT/tsa-$version" && TSA_RESIDENT=off /usr/bin/time -l "$PY" -m tree_sitter_analyzer \
      --project-root "$root" --full-index --full-index-mode "$mode" \
      --full-index-max-files 40000 --format json) >"$log.json" 2>"$log.err"
    "$PY" -m scripts.check_elasticsearch_index "$OUT/es.tar.gz" "$root" "$log.json"
  done
  (cd "$OUT/tsa-$version" && TSA_RESIDENT=off "$PY" -m tree_sitter_analyzer \
    --project-root "$root" --callers Strings.cleanTruncate --call-limit 200 \
    --call-no-bodies --format json) >"$OUT/$version-callers.json"
  (cd "$OUT/tsa-$version" && TSA_RESIDENT=off "$PY" -m tree_sitter_analyzer \
    --project-root "$root" --uql "symbol('Strings.cleanTruncate').callers()" \
    --uql-limit 100 --format json) >"$OUT/$version-uql.json"
  "$PY" -m scripts.check_elasticsearch_index "$OUT/es.tar.gz" "$root" \
    "$OUT/$version-incremental.json" --queries "$OUT/$version-callers.json" "$OUT/$version-uql.json"
done
"$PY" -m scripts.check_elasticsearch_index "$OUT/es.tar.gz" "$OUT/es-856fd1374" \
  "$OUT/856fd1374-incremental.json" --baseline-root "$OUT/es-23348e2a1"
TSA_RESIDENT=off "$PY" -m scripts.verify_elasticsearch_dispatch "$OUT/es-856fd1374"
```

### 2026-12-23 Elasticsearch 同机结果

Apple M5，10 个逻辑核，24 GiB，macOS 26.6.2，Python 3.12.13。源码包提交号与
固定版本相同，含 42,897 个普通文件。开发基线来自 Git 归档，修复版来自同一
虚拟环境下的工作目录，运行时代码与 `856fd1374` 一致。先基线后修复版，
每版依次执行空库全建、无变化同步、普通查询和 UQL。每格一次。计时用父进程
单调时钟，峰值用 macOS `wait4` 的 CLI 进程数据。数据库大小仅含已发布的
`index.db`，不含旧版本、临时文件或日志。源码已在本地，未清系统页缓存。

| 版本与状态 | 墙钟秒 | ast_cache 秒 | 峰值 MiB | 数据库字节 | 调用边 |
|---|---:|---:|---:|---:|---:|
| 开发基线，空库 | 569.377 | 383.022 | 1,720.5 | 6,089,920,512 | 2,916,093 |
| 修复版，空库 | 446.956 | 285.466 | 1,746.3 | 5,974,446,080 | 2,947,756 |
| 开发基线，无变化 | 194.470 | 29.462 | 729.6 | 6,089,940,992 | 2,916,093 |
| 修复版，无变化 | 184.053 | 31.407 | 792.5 | 5,974,466,560 | 2,947,756 |

另有一次受限环境的开发基线空库尝试，32.404 秒，`DIFF_SNAPSHOT_TIMEOUT`，
选中 29,908 个文件、写入 0 个、未发布。保留失败结果，上表四轮均在普通环境
以默认超时和认证要求完成。没有把失败时间计入成功建库耗时。

- 四轮均成功发布，范围完整，零提取、回填或认证错误。各有 29,908 个源文件、
  1,007,825 个符号，29,833 个 Java 文件逐路径核对无遗漏和多收。两轮同步均
  复用全部文件。两版各有 22 处抽样调用落在预期声明上。
- 空库耗时少 122.421 秒（21.5%），无变化同步少 10.417 秒（5.4%）。空库数据库
  缩小约 1.9%，峰值 RSS 增加 25.8 MiB。不同的调用位置语义及固定运行顺序都可能
  影响结果，不能将差值全归因于某一处优化。修复版仍需 7 分 27 秒，未达到一分钟。
- 进度日志的写入阶段从 198.7 秒降至 121.8 秒，与提取并行。它包含在
  `ast_cache` 里，不能重复相加。修复版中该阶段之外的 `ast_cache` 用时约 164 秒，
  整个 `ast_cache` 之外还有约 161 秒。同步的 `ast_cache` 反而增加了约 2 秒。
  这些差值不能直接当作认证耗时。下一步分别计量关系回填、版本复制、校验与发布，
  为文件写完之后的阶段补充进度。先验证快照一致性，再判断无变化时能否安全复用版本。

### 调用证据与剩余风险

两版无变化同步后，普通查询与 UQL 都返回相同的 15 个方法，普通查询全部标为
`proven`，覆盖 22 处调用。对照方法定义范围时包括注解行。两者完整性均为
`incomplete`，原因是 [StringsTests.java 第 30 行的静态导入](https://github.com/elastic/elasticsearch/blob/12601b3ce75eb0533b61f739c003a8cbd6ac2991/server/src/test/java/org/elasticsearch/common/StringsTests.java#L30)
被列为非调用引用。保留这一提示。仅凭此次抽样不能推断全库准确率。

修复版另外通过了[接口分派人工样本](java-dispatch-evidence.md)。`createShard`、
`createIndex`、`removeIndex` 分别核对 1、1、5 个可能的分派点，查询完整性依次是
`unknown`、`incomplete`、`incomplete`。这些候选没有计入上述 22 处确定调用。

比较两份同步后索引，7,814 个 Java 文件的调用行有变化。对同一文件、调用方及
被调用名称，用 Tree-sitter 直接读取 `method_invocation` 的起始行和方法名所在行，
核对两种位置规则。65,013 组只变位置且行数不变。其余按组净增 32,828 条、
净减 1,165 条，合计多 31,663 条。该映射解释行数差异，不验证全部目标绑定。

- [两次链式 addProfiler](https://github.com/elastic/elasticsearch/blob/12601b3ce75eb0533b61f739c003a8cbd6ac2991/benchmarks/src/main/java/org/elasticsearch/benchmark/exponentialhistogram/ExponentialHistogramGenerationBench.java#L90-L94)
  原来只记第 90 行，现在分别记第 93、94 行。
- [两个嵌套的 set](https://github.com/elastic/elasticsearch/blob/12601b3ce75eb0533b61f739c003a8cbd6ac2991/build-tools-internal/src/main/java/org/elasticsearch/gradle/internal/MrjarPlugin.java#L220-L221)
  原来记第 220、221 行，现在两个名字都在第 221 行，按行去重后只剩一条。
  下一轮应以同一行的不同列为反例，验证持久化和查询都能区分两个调用点，
  同时保留调用方方法去重。当前版本不能声称逐调用点无损。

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
