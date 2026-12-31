# AI Lessons

## 2026-12 — 按重载组提升调用方前，先确认索引看得见这个类型的全部成员（#2193）

### Context

#2193 让限定名 `C.m` 覆盖 `C` 自己声明的同名重载组，接收者、文件和目标都有证据时，
同名匹配才列为调用方。首版新增的 20 个用例全部通过后，复审又找出 2 个误报和 1 个重复。
枚举常量类体里的方法被索引记在枚举名下，常量类体自己的 `over(Object, Object)`
被当成 `E` 的重载，答案从 `unknown` 变成 `complete`。`name()` 调用的是继承自
`java.lang.Enum` 的方法，而索引只记录显式父类。同一个调用方对一个静态重载已确定、
对另一个重载只是同名匹配，被列了两次（caller_count 为 2，应为 1）。
修好枚举后，第二轮复审又找出 2 个误报。索引把 record 也记为 `class`，按种类拒绝枚举时
漏掉了它，`value()` 调用的其实是生成的组件访问器。接收者线索记录的类型名 `G` 可能是
类型参数（`<G extends H>`），却被解析成同包的类 `G`。
第三轮复审又找出 1 个误报：`class T extends Base` 里的 `G g` 指 `Base` 继承来的成员类型
`Base.G`，却被解析成同包的顶层类 `G`，答案从 `unknown` 变成 `complete`。

### Lessons learned

1. 用索引证明调用落在本类这一组之前，先列出语言给该类型的隐式父类和隐式成员，
   确认索引记录了它们。记录不到时整类拒绝，不按个案补洞。
2. 索引记在某个类名下的方法，不一定在源码里属于这个类型。枚举常量类体和匿名类的归属要分别核对。
3. 把新证据合并进已有答案时按调用方身份去重。已有答案按单个目标排除，合并按整组进行，粒度不同。
4. 按种类拒绝前，先查索引怎样记录种类。索引的 `class` 包含 record 和接口时，要回到源码
   核对声明的种类，只放行已知没有隐式成员的那几种。
5. 声明类型的名字先当作可能被类型参数遮蔽的名字，确认调用处没有同名类型参数，再解析成类。
6. 类型名的作用域不止导入和同包：外围类型继承的成员类型优先于同包的顶层类型。解析器不看
   继承时，调用点外围的父类型链里有项目外的类型、查不清的类型或声明了同名成员类型的类型，
   都要拒绝，不能只核对导入。
7. 接收者线索的类型和字段名要放回调用点的词法作用域里再解析。嵌套类型只在声明它的类体里
   按简单名可见，索引却把它登记成 `package.G`，同包别的文件里的 `G g` 并不指它；继承来的
   字段遮蔽外层类的同名字段，线索只看词法上声明的字段。判不清时不提升，答案保持同名匹配。
   局部变量的线索不记声明位置，声明之前的同名接收者可能是继承来的字段或捕获的外围变量；
   调用行要看得见、在它之前的同类型局部声明（Codex 第十一、十二轮）。按根因核对位置，不逐个补遮蔽来源。
   找声明也要按绑定找：同一方法里局部变量不能互相遮蔽，能插进来的只有类体的成员，所以只认
   调用点最内层外围类型里的声明（Codex 第十三轮）；增强 for 的变量只在循环体里可见，不含
   可迭代表达式（第十四轮）。
8. 父类型与字段的类型都要在声明它的作用域里解析，不能在使用处解析。`resolve_type` 偏向同文件
   的同名类，会把 `import q.Base` 的 `Base` 当成无关的 `Holder.Base`，漏掉导入的类里声明的
   重载；字段的类型在字段声明处确定，线索只记简单名，嵌套拥有者的调用点可能看见另一个同名
   类型。按源码的词法作用域再核对一遍父类型链，嵌套拥有者不用字段线索，判不清时拒绝。
9. 局部类和匿名类捕获外围方法的形参与局部变量，被捕获的变量遮蔽同名字段，而字段线索只看字段声明；
   局部类型在声明处之后才可见，不改写更早声明的变量的类型（线索只记简单名，解析时却取到这个局部类）。
   调用点在局部类、匿名类里时不用字段线索，拥有者是局部类型时不用接收者线索，判不清时拒绝。
   父类型链也按声明次序解析：子类型之后才声明的同名局部类不是它的父类型（JLS 6.3，Codex 第十轮）。

### Required guardrail

用 `tests/unit/mcp/tools/test_callers_java_receiver_scope.py` 锁住嵌套拥有者类型不可见（同文件、
同包别的文件、限定名、单行类体）、继承字段遮蔽（类字段、接口常量）、导入的父类声明了同名方法、
嵌套拥有者的字段线索、局部类 / 匿名类捕获的形参、局部拥有者类型、晚于子类型声明的局部父类型的反例及各自的对照。
用 `tests/unit/mcp/tools/test_callers_java_overloads.py` 锁住枚举常量类体、枚举继承的 name()、
静态重载去重、record 访问器、类型参数遮蔽、继承的成员类型遮蔽（含库父类型一律拒绝）六个反例，
以及匿名类、祖先重载、同名类型等其余拒绝条件。
用 `tests/unit/test_java_virtual_dispatch_1743.py` 保留不能唯一绑定的重载用例。

## 2026-12 — Java 类型名要按调用点的作用域解析（#2218）

### Context

单一定义的 Java 类型绑定在索引时把边存下：接收者的声明类型 `G` 由 `resolve_type` 解析成项目类，
再在它上面找方法。`resolve_type` 只看文件和包，不看调用点在哪个类里，于是三种写法把调用绑到了别的类上，
`G.over` 的调用方查询还报 `complete`：

1. 继承来的成员类型：`class T extends Base` 里的 `G` 是 `Base.G`，却绑到同包的顶层 `G`。
2. 不在作用域内的嵌套同名类：`T` 里的 `G` 来自 `import q.G`，却绑到同文件 `Holder.G`；
   嵌套类也登记为 `包.G`，所以别的文件里同包的 `T` 也会绑到它。
3. 继承来的字段遮蔽外层字段：`Inner extends Base` 里的 `g` 是 `Base.g`（`H`），却按外层的 `G g` 绑定。

绑定结果在边里，只改解析代码，旧索引里的错误边不会重算。解析代码没有单独的版本号，
只有提取版本能让全部文件重抽并重算边。

### Lessons learned

1. 类型名的含义取决于调用点。由内向外走外围类：自己声明的成员类型先于继承来的，之后才是同文件顶层类、
   单类型导入、同包、按需导入；同包与按需导入只认顶层类。
2. 证据不够就返回 None，让原有级联处理，不要猜。继承来的成员类型、继承来的字段、分不清嵌套的类
   （同一行上的多个类声明）都属于这一类。只放弃出问题的名字，不放弃整个文件。
   限定名 `p.G` 的首段也是类名时，类型遮蔽同名的包（JLS 6.4.2），只按类型解析；
   基类型的解析结果分三种：项目类、确定不是项目类型（导入的是项目外的类，或看得见的范围里
   没有这个名字的项目类型，如 java.lang）、查不清；只有查不清才拒绝。不能用“项目别处有没有
   同名类”来猜：大仓库里同名类很多，Elasticsearch 的冻结答案因此丢了两处绑定（#2221）。
   导入与限定名按规范名解析，`import a.b.Outer.Inner;` 指嵌套类；
   字段声明在匿名类里、具名的外围类都没有它时也不绑。
3. 项目外的基类型（JDK、第三方、缺失）按原来的办法绑定，这是已知限制：没有成员表，也不拒绝所有带库超类的类。
4. 解析结果存进边的改动，要升提取版本（本次升到 65，单文件与全库两处同步），否则旧索引里的错误边留在原处。
5. 新增的依赖要核对刷新：基类新增字段，直接子类所在文件的边会重算，与全新重建一致；
   只有祖父类新增字段时，回填范围不含孙类文件，旧边保留（用严格的预期失败用例记录，修复由另一项改动负责）。

### Required guardrail

`tests/unit/test_java_scope_2218.py` 对三种情形各有反例（不再是确认调用方）和对照（仍然绑定），
另有同包与按需导入、库超类的已知限制、嵌套类的导入与和库类型同名的项目类（#2221）、位置不明的单元用例。
基类新增字段后增量刷新与全新重建的比较在 `tests/unit/test_java_virtual_dispatch_refresh_1743.py`。
改解析规则后要推到 perf/elasticsearch- 开头的分支，由 `.github/workflows/perf-elasticsearch.yml`
核对冻结答案：单元测试全绿时，ES 上的回归仍可能存在（#2221）。
作用域逻辑在 `tree_sitter_analyzer/synapse_resolver/_java_scope.py`，只用索引里已有的类行范围、基类型与字段名。
`tests/unit/test_symbols_json_enrichment.py` 钉住两处提取版本号。

## 2026-12 — 类型参数与同名项目类要分开（#2217）

### Context

项目里有类 `G` 和 `H`，`T.use` 声明 `<G extends H> String use(G g)` 并调用 `g.over(1)`。
这里的 `G` 是类型参数，上界是 `H`，调用实际指向 `H.over`。
`G.over` 的调用方查询却返回 `complete`，并把 `T.use` 列为 `inferred` 调用方。
类级写法 `class T<G extends H>` 同样出错。
原因是 `java_receiver_hints.py` 只把类型参数名记进局部名字表，用来遮蔽单类型导入，
形参、局部变量与字段的声明类型没有核对它们。接收者线索写成 `{"type": "G"}` 后，
解析阶段把 `G` 解析成项目类。`H.over` 一侧只是名称匹配，没有出错。

### Lessons learned

1. 声明类型的首段是作用域内的类型参数时，它不是项目类。方法、构造器和所有外围类型的类型参数都要算上。
2. 修复只停止错误绑定，不去解析类型参数的上界。上界解析是另一项功能，需要自己的证据。
3. 接收者线索写进了索引。提取行为变了，就必须升提取版本，否则旧索引里的错误线索在增量更新后依然存在。
   本次升到 64，单文件与全库两处同步。
4. 字段的类型要在字段声明处的作用域里判断，不能用调用它的方法的类型参数（Codex 指出 `class T { G field; <G> void use() { field.over(1); } }` 的字段 `G` 仍是项目类）。

### Required guardrail

`tests/unit/test_java_receiver_hints_1743.py` 检查形参、局部变量、字段与内部类中的类型参数不产生线索，普通 `G g` 仍有线索。
`tests/unit/test_java_virtual_dispatch_1743.py` 用真实索引检查方法级与类级类型参数不再绑定到同名项目类，普通形参仍然绑定。
`tests/unit/test_symbols_json_enrichment.py` 钉住两处提取版本号。
## 2026-12 — 可复用的数据库仍会对应改写前的源码（#2183）

### Context

预热 #2081 的 Java 示例并等长改写调用，恢复文件修改时间，不刷新索引。
Linux 原生扫描和可移植扫描各有 4 个答案沿用了旧调用且未标记过期。
另有两个 Python 反例，在旧词表原先没有目标名的文件中新增调用，
旧调用方数为 0 和 1 时都未能指出文件已改。预先记录过时间戳漂移时，
单独修正与索引同戳的判断仍会把两组新调用误判为普通引用。

### Lessons learned

1. 认证快照固定了数据库，不能替代对本次声明、直接与候选调用方及新命中引用的内容核对。
2. 时间戳和长度相同不代表内容一致。Windows 的路径创建时间不能当作变更时间，
   文件字节缓存和词表必须使用相同的证据，拿不到证据时跳过复用。
3. 扫描中已经取得的内容优先于历史旁证。使用这批字节直接核验，可避免重复读盘。

### Required guardrail

用 `tests/unit/test_navigation_refresh_equivalence_2081.py` 分别检查不刷新和刷新后的两个入口。
用 `tests/unit/test_relation_scan_inputs.py` 检查新出现的调用、证据缺失和实际复核范围。

## 2026-12 — Java 调用位置与继承字段要分别取证

### Context

Elasticsearch 的 MrjarPlugin.java 第 221 行有两个嵌套的 set，方法名分别从第
22、87 字节开始。只记录行号时，4 个回归用例都把 2 次调用压成 1 次。
另有 5 个反例能把继承字段误认成导入的类。直接禁止所有有父类的调用方
提供重载证据，又会影响 Spring 样本中 43 个调用点的 10 个。定向门禁通过后，
快速回归还发现 1 个新递归遍历违反项目约定，已改为迭代。
复审时 3 种成员类型仍可遮蔽导入类，知识图谱全量和增量读回还把
2 个列后缀暴露为节点名。后续 8 个作用域反例和 2 种同一行声明排列均能误连。
再查枚举实现接口与局部类捕获变量，两者都缺失作用域证据。
静态通配和限定名首段还复现了 3 个误连用例，必须在通用导入行丢失 static 信息前识别。

### Lessons learned

1. 调用方方法、调用位置、目标声明是三种独立的身份。调用方可以去重，调用位置须保留。
2. 类名和实参数量匹配前要排除作用域遮蔽。祖先字段变动需要让子类重新解析。
3. 检查图存储的所有投影，包括只更新目标文件的入边。节点共用公开身份，边按列区分。
4. 既要检查枚举常量、记录组件和模式变量，也要验证声明行能唯一确定符号编号。

### Required guardrail

用 `tests/unit/test_java_same_line_calls.py` 检查嵌套、链式、相邻调用与增量删除，
用 `tests/unit/test_java_static_overload_index.py` 检查继承字段变化，
用 `tests/contracts/test_iterative_tree_walk.py` 排除递归，再按
`docs/specs/java-call-position-replay.md` 核对真实源码和已发布索引。

## 2026-12 — 先区分未发布的尝试和可用的空库，再比较耗时

### Context

Elasticsearch 固定快照的历史尝试用时 4,214 秒，未发布。后续一次用时 913 秒，
成功发布了 29,907 个文件。在 Apple M5、macOS 26.6.2、Python 3.12.13 上复测
同一快照，受限环境中的首次尝试用时 32.404 秒，选中 29,908 个文件，却在
冻结源码时收到 `DIFF_SNAPSHOT_TIMEOUT`，写入 0 个文件，发布失败。
Linux 共享运行机上的 `72fb8eec` 两次选中 29,908 个文件，均在固定 10 秒的
复制时限处停止。原先只在每个文件开始前检查，最后一次写入可能超时而未被发现。
在检查器只验证发布和文件清单时，6 个错连或重复的反例未被识别。
首次提交时，重复写入的 40 位公开提交号触发了密钥扫描。现有的分派验证脚本
已固定了同一快照，改用它的版本常量。

### Lessons learned

1. 保存失败记录与退出状态。发现、写入、认证和发布分开核对。不能用未发布的
   用时计算两个可用版本的提速比，也不能用另一份较小的仓库替代原始基线。
2. 用同一环境、同一份归档和两个空目录串行测量。检查报告指向的版本仍是当前
   发布版本，再读取文件清单和调用边。增量同步会切换指针，应在切换前完成检查。
3. 独立从原始源码取预期，按路径、调用行、目标文件和声明行核对，保留重复次数。
4. 同一组基准复用 `scripts/verify_elasticsearch_dispatch.py` 中的版本号，
   避免各个脚本分别更新语料，保留提交时的密钥检查。
5. 复制预算按实际文件数计算，末次写完仍须检查。复制和首次复核共享从冻结开始
   计算的 35 秒总时限，复核不得重新起算。超时后清理私有副本。

### Required guardrail

按 `docs/specs/java-call-position-replay.md` 复测。每次成功后执行
`scripts/check_elasticsearch_index.py`，反例见 `tests/unit/test_check_elasticsearch_index.py`。
用 `tests/unit/test_ast_cache_materialization.py` 检查实际文件数、末次写入超时和
冻结后首次复核的共享截止点。

## 2026-12 — 文件收齐和两轮结果一致仍可能选错 Java 重载

### Context

在 Apple M5、macOS 26.6.2、Python 3.12.13 上，用 TSA `f530ce0f7` 联合索引
Spring Framework 与 Boot。18,045 个 Java 文件逐一核对无遗漏。空库与无变更同步
的 818,237 条调用记录摘要相同。两处已知调用都找到了正确的文件，却都指向
第 265 行。单参调用的定义应在第 279 行。直接查询只列出 43 个同名候选。
修复绑定后，仍有 2 处跨行调用被当成额外引用：调用边在接收者一行，扫描在方法名一行。

### Lessons learned

1. 在同一文件放入同名重载，用真实调用反查声明行。交换声明顺序再验证一次，
   避免遍历顺序替代了参数证据。两种构建路径共用的错误不会被一致性对照发现。
2. 持久化绑定、完整调用图和一跳查询都要验证。将原先唯一的目标改为歧义目标，
   增量更新必须撤销旧定义行。不能把已确认的部分调用方当作完整性证明。
3. 调用边和引用扫描使用相同的位置基准。跨行调用用方法名定位，旁边的方法引用
   仍要报告。提取行为变更时同步单文件与全库两处版本号，保证旧缓存重新提取。

### Required guardrail

`tests/unit/test_java_static_overload_index.py` 对照独立目录、共同父目录、增量失效与重建。
`tests/unit/test_navigation_java_static_overloads.py` 同时核对两种图和限定文件的查询。
真实源码的固定版本与调用位置见 `docs/specs/java-call-position-replay.md`。

## 2026-12 — 强制重建和增量模式首次建库需要分别验证批量写入

### Context

在 TSA `23348e2a1`、Apple M5、macOS 26.6.2、Python 3.12.13 上，
两个源文件的强制重建先清空关系表，又执行 14 次逐文件的边删除。
已有冷建测试只覆盖默认增量入口，没有发现强制重建绕过批量装入。
单工作进程依次交出两行时，队列反复计算已有行长度，共计量 7 次。
修复后在同一夹具上分别为 0 次逐文件删除和 2 次计量。

### Lessons learned

1. 根据实际表内容决定能否省略旧行删除。强制重建在清表后才判断，普通增量
   更新即使全是未解析的边也不能视为空表。认证用的两个部分索引仍需保留。
2. 文件结果按块到达时只累加新行的成本，单独验证跨块、刚好触及上限、
   一条记录超过上限和末尾余量。计数用于定位重复工作，墙钟时间须独立实测。
3. 路径平台把摘要保存在候选的独立字段里。增量刷新缺少这份证据时，仅改时间戳
   会多提取一次，等长改写并恢复时间戳则要靠后续同步补救。需分别核对两个阶段。

### Required guardrail

`tests/unit/test_ast_cache_index_project.py` 对照重建和增量路径，跟踪实际 SQL、
索引、计量次数与批次。按 `docs/specs/index-build-throughput.md` 检查真实命令
产生的文件范围、调用关系和认证状态。
`tests/unit/test_refresh_perf_1673.py` 模拟路径平台，核对提取次数、发布和源码复核。

## 2026-12 — 用能暴露错误的测试校验推荐，单独核对别名导入

### Context

Apple M5、macOS 26.6.2、Python 3.12.13，在 TSA `fbd1cfa4f` 的独立暂存区
只改 `cli/argument_groups/_analysis.py`。用进程内 pytest 插件仅在
`_add_mcp_change_options` 登记 `--change-impact-mode` 时将默认值从
`diff` 改为 `staged`。原推荐 5 个文件共 174 项全部通过。补选两个构建器
测试文件后，310 项通过，2 项准确报告默认值错误。移除插件后 312 项通过。
另外，起初源码和逐文件校验的索引都漏掉了 `import pkg.builder as cli`。

### Lessons learned

1. 只运行推荐列表无法量出漏选。先从列表外找执行目标函数的用例，再用隔离的行为
   改动检验断言。执行过一行代码不代表能发现它的错误。
2. 两种构图共用导入提取器时，图相同仍可能一起漏边。分别断言真实边、最终推荐
   和排除项，确保别名不指向恰好同名的文件。

### Required guardrail

`tests/unit/test_change_impact_index_graph.py` 用真实源码和索引验证三条边与
别名、多入口、跨包及相似前缀的边界。复测时依据
`docs/specs/change-impact-test-precision.md` 逐个改动对照选择和实际执行结果。

## 2026-12 — 解释推荐时必须用同一张图对照普通模式和明细模式

### Context

在 TSA `23348e2a1` 的推荐理由改动上，首轮 459 项定向测试通过。
补丁门禁仍报告 2 处未完整覆盖的分支和 1 行未执行代码。原来的间接导入用例
改为收集理由后，普通模式不再走到同一条边。模块族用例也遗漏了同时命中
文件名变体的 `test_ast_cache_output.py`。

### Lessons learned

1. 增加输出选项时，在同一份输入上比较两条路径的实际选择，保留原模式的断言。
2. 让测试名同时命中两条规则，验证收窄候选时真正保留它的依据。

### Required guardrail

`tests/unit/test_change_impact_index_graph.py` 对照有无明细时的选择与命令，
用真实构图验证直接和间接导入，另测模块族交叠。`scripts/check_patch_coverage.py`
检查新增可执行行和分支。

## 2026-12 — 测试名中的一个相同单词不能确定模块归属

### Context

在 Apple M5、macOS 26.6.2、Python 3.12.13 上，用独立暂存区在 TSA
`f5c19802d` 回放 UQL 的 6 个改动路径。完整明细推荐了 22 个测试文件。
其中 `tree_sitter_analyzer/uql/output.py` 单独映射到 20 个，包括其他子系统的
文件输出测试。原推荐的 379 个测试通过，pytest 调用阶段有 5 个文件执行到
该模块。单文件映射漏了其中的 `tests/unit/mcp/tools/test_uql_tool.py`，
它在混合改动里因工具入口也发生修改而被选中。调整后单文件映射覆盖这 5 个，
混合改动另外保留被改动的文档契约测试。

### Lessons learned

1. 同时核对每个改动文件的映射、完整并集和发出的命令。混合改动可能掩盖漏选。
   以目录、限定文件名和导入关系共同确定归属，保留入口和模块族证据。
2. 用 `--cov-context=test` 分开看调用、准备和清理。全局模拟 SQLite 连接失败
   会干扰覆盖率工具自身写库。将候选的执行记录与整组普通测试分开跑，每次只给
   一个 `--cov`。未观察到执行不能证明测试无关。

### Required guardrail

`tests/unit/test_change_impact_index_graph.py` 固定源码和索引构图下的精确选择、
包根目录、跨包限制以及缺少导入证据时的回退。按
`docs/specs/change-impact-test-precision.md` 使用
`--change-impact-full --change-impact-include-details` 核对完整列表。

## 2026-12 — 同样的总行数不能证明 UQL 的证据没变

### Context

在 Apple M5、macOS 26.6.2、Python 3.12.13 的两文件 Python 临时项目里，
`symbol('target').callers().tests()` 共 4 行，因 `wrapper` 被当作值引用而报告
`tests:NON_CALL_REFERENCES`。同一代索引下，简版、详版和每页 1 行的第一页
共用了一个 ETag。带前一次指纹取详版或第二页，两次都只收到 `unchanged`。
指纹函数读取了实际投影没有的 `groups` 和 `gaps`，旧测试也构造了相同的假字段。

### Lessons learned

1. 从真实投影生成测试输入，在相同世代和总行数下分别改变返回行、证明、状态和分页。
2. 同时验证原样重问、切换视图和错误重试。错误必须带回诊断，不能变成成功命中。

### Required guardrail

`tests/unit/uql/test_uql_output.py` 用实际投影和工具入口验证条件请求。
`tree_sitter_analyzer/uql/output.py` 以返回内容及索引世代为准，排除耗时和指纹本身。

## 2026-12 — UQL 已到达的测试入口不需要再找调用方

### Context

在 Apple M5、macOS 26.6.2、Python 3.12.13 上，对 TSA `f5c19802d` 的 3,056 文件
索引运行 `symbol('preflight_action').callers().tests()`。前两阶段均为 `complete`，
6 个调用方中有 5 个是测试入口。末阶段反查它们的调用方，得到 5 个
`UNRESOLVED_IN_DECLARING_FILE`，只保留经另一个调用方找到的 1 个测试，整体为
`unknown`。重建索引消除了换分支引入的 `SOURCE_INDEX_MISMATCH`，这个问题仍在。

### Lessons learned

1. 用 `--uql-detail full` 分清上游证据缺口和当前阶段多问的问题。测试运行器能直接
   启动测试，静态调用图里无需存在指向该入口的另一条边。
2. 仅复用从调用关系到达、且符合测试路径与入口判定的行。先筛选再划分，批量预取
   和节点预算都只处理剩余行。保留真正的未知原因，静态关联不能证明执行覆盖率。

### Required guardrail

`tests/unit/uql/test_uql_engine.py` 固定零跳入口、重复路径、预取预算和上游缺口。
`tests/unit/mcp/tools/test_uql_tool.py` 验证真实索引中的直接测试和辅助路径同时可见。
语义见 `rfcs/0041-unified-evidence-carrying-query-language.md` 第 3 节。

## 2026-12 — 两个分支对条目总数的相同修改会被 Git 合并为一次

### Context

#2146 和 #2147 从同一份 79 条的文档出发，各自在不同位置添加一条经验，
都把契约常量改成 80。Git 自动合并没有冲突，但本地预合并的契约测试
实际读到 81 条，预期仍是 80。记录本条后总数为 82。

### Lessons learned

1. 单个分支的检查通过，只能证明该分支对应的文档与常量一致。
2. 合并时先保留各分支的独立条目，再核对合并结果中的标题和实际解析数量。

### Required guardrail

合并涉及经验文档的分支后，在合并结果上运行
`tests/contracts/test_agent_docs_contract.py` 中的条目检查。
保留独立的精确计数断言，避免用同一个解析器生成预期值。

## 2026-12 — 能力预检必须指向所问的动作

### Context

在 Apple M5、macOS 26.6.2、Python 3.12.13 上对 TSA `f5c19802d` 运行
`--capabilities --format json`，94 个条目中有 86 个示例指向同门面下的其他动作。
旧测试只检查动作名是否属于门面，所以 `nav.callees` 给出 `callers` 也会通过。
对本机已发布的 2,925 文件索引跟踪 `nav.callees` 预检，同进程首次和重复调用
各执行 6 条计数或分组查询。空项目中预检会创建缓存目录。仅改成 SQLite
`mode=ro` 后，在已关闭的 WAL 旧库旁仍多出 2 个文件。

### Lessons learned

1. 逐项核对动作名，按门面和动作选择参数。JSON Schema 之外还要验证按模式生效的必填项。
   例如 #2146 的 `edit.pr` 在执行时才设置 PR 模式，通用校验器接受只有动作名的示例，
   因此还需单独检查 `pr_url`。
2. 预检只需判断是否有文件记录。读库时还要检查目录变化，静止的旧库与仍有已提交
   WAL 记录的库需要分别验证。

### Required guardrail

`tests/unit/test_capabilities.py` 对照门面帮助和参数校验器，固定定制路由的示例，
并用 SQLite 跟踪断言只读一条文件记录。空目录、关闭和活动的 WAL 库、损坏的选择器
都有独立用例。验收条件见 `docs/specs/action-preflight.md`。新增经验条目时同步
`tests/contracts/test_agent_docs_contract.py` 的精确条目数，本次从 79 更新至 80。

## 2026-12 — 发布租约必须在关闭连接前结束事务

### Context

#2086 的 macOS、Python 3.11 分片在同一用例先捕获候选、再申请发布租约时
等锁 30 秒。日志无法确定持锁者。Linux、CPython 3.12 和 3.13 上保留一条
未完成的常量查询时，关闭连接后另一个写者仍得到 `database is locked`。
先回滚租约事务，第二个写者在零等待下就能获得锁。

### Lessons learned

1. Python 连接已拒绝新查询，SQLite 仍可能因语句存活而延迟释放底层句柄。
2. 只承担互斥的事务应在退出临界区时显式回滚，正常和异常路径都要覆盖。

### Required guardrail

`tests/unit/test_generation_store.py` 保留未完成语句，用另一条真实连接验证
临界区内互斥、退出后立即可写。`tests/unit/test_lease_wait_bound.py` 固定
正常竞争时的 30 秒等待上限。

## 2026-12 — 根目录首次读取元数据失败时也要关闭描述符

### Context

Linux、CPython 3.13.5 上，给 `_revalidate_source_rows` 的第一次 `fstat` 注入
`OSError` 后，根目录仍有 1 个描述符未关闭。正常路径没有泄漏。这里的描述符
指向目录，不能据此认定它造成了 #1904 的 SQLite 共享锁。

### Lessons learned

1. `open` 成功后立即进入清理范围，连首次检查身份的 `fstat` 也可能失败。
2. 测试只清理仍持有的描述符。按历史编号再次关闭可能误关其他代码复用的描述符。

### Required guardrail

`tests/unit/test_index_source_snapshot.py` 用模块内的描述符记录器验证首次
`fstat` 异常原样传播，异常和成功返回时都必须剩余 0 个描述符。

## 2026-12 — 调用点投影要兼容只有元数据的旧行

### Context

为加快 Elasticsearch 的冷查询，把声明文件的调用点改为按文件读取。构造一行只在
元数据中存储被调用方的旧表后，直接读取新列会在进入兼容逻辑前抛出异常。
同一轮测试中，格式化源码与跨进程导航测试重叠时，宿主记录到的构图次数为 0，
固定源码后重跑，首次构图和编辑后重建的断言都通过。入口迁移后首次契约检查还发现
版本命令比原先多加载 2 个模块。

### Lessons learned

1. 在遍历前检查列名。缺列、空值和注解绑定应走原先的元数据回退。静态目录只保存输入，
   解析状态和排除理由由当前读者计算。
2. 常驻端与 CLI 依据安装源码的路径、大小和时间戳选择同一服务。先完成格式化，
   再启动跨进程测试。重建大型索引时的资源竞争也会影响测试时限。
3. 入口变更时从安装配置解析实际入口，固定版本命令的完整模块集合。
4. #2086 排查中，两个能力清单子进程在四进程快速测试里分别用了 6.06 秒和 5.10 秒。
   规划只需要门面说明和动作名。生成文档时一起导出这两项，保留索引状态的实时检查。
   `tests/unit/docs/test_facade_actions_doc_drift.py` 对照真实注册表，
   `tests/unit/test_capabilities.py` 禁止规划时再次构造注册表。

### Required guardrail

`tests/unit/test_navigation_call_inputs.py` 同时覆盖缺列、旧元数据、空集合与投影损坏。
`tests/unit/resident/test_shared_navigation.py` 对真实的 CLI 请求核对构图次数和编辑后的结果。
`tests/contracts/test_internal_architecture_contract.py` 核对版本路径的 5 个本包模块。

## 2026-12 — 先确认谁会消费继承边，再决定是否读取

### Context

#2081 在 Linux 上用 Elasticsearch 12601b3 的已发布索引复核。29,908 个文件中有两个
Python 文件，但没有 Python 类行。原先单次读取 Python 层级仍执行了 41,647 条 SQL，
包括一次全仓继承边查询和 41,644 次路径查询。另一个 261 行的目录夹具里，
只改变发布代号也会删除再插入整张表，产生 522 次行变更。

### Lessons learned

1. 以消费继承边的类行作为依赖条件。仅看语言或文件后缀会把没有类的脚本算进去。
   方法表独立更新，增量范围内删除的类也必须从旧视图移除。
2. 把重算与传播分开。当前事实决定切片和顺序，只有同一位置的标签和字节都相同，
   才能免写。比较旧摘要无法发现未更新表头的损坏。
3. 按实际行变更和读取语句检查工作量。数据库页缓存和并发负载会影响耗时。

### Required guardrail

`tests/unit/test_inherited_self_calls_1677.py` 核对全量和增量 SQL。
`tests/unit/test_persistent_navigation.py` 比较空表构建和换代结果、核对行变更数，
并测试截尾后写表头失败时保存点恢复原目录。

## 2026-12 — 认证重放遗漏了候选发现的忽略规则

### Context

Apple M5、macOS 26.6.2、Python 3.12.13 上，本仓 `f5c19802d` 的默认全量索引
选出 3,056 个文件，认证读到 3,059 个，发布被拒绝。差集是本地 `docs/internal/`
下被 Git 忽略的 3 个脚本。在只有一个正常文件和一个被忽略文件的临时项目中，
同样得到 `SOURCE_CHANGED`，认证读到 2 个文件，索引记录了 1 个。

### Lessons learned

1. 比较路径差集，再区分真实改动和选取范围不一致。干净检出通常缺少本地生成物，
   只在干净检出上验证会漏掉这一类失败。
2. 每遍独立读取规则，按目录继承并处理否定项。仅对同一遍的目录复用匹配器。
   超时、读取失败和规则变化都不能被解释成空结果。
3. #2147 中两种扫描在第二遍读取后清空已有的 `.ignore` 都返回了 `exact`。
   原地写入不改变父目录身份，结束时还要复核规则文件本身。

### Required guardrail

`tests/unit/test_index_ignore_rules.py` 比较候选、POSIX 和可移植清单，走默认全量
建库及独立状态读取，再取消忽略以验证旧认证失效。规则见
`docs/specs/manifest-inventory.md`。

## 2026-12 — 增量同步在判空时统计了整个索引

### Context

#1993 在 Linux 上复测 Elasticsearch 的单文件修改。已发布库有 29,908 个文件，
每 5 秒采样一次，新进程从第 5 秒到第 85 秒都在 `ensure_indexed` 的
`get_stats` 中，尚未开始扫描本次编辑。小型 SQLite 夹具也能复现，
只读入口为判断是否有文件执行了 6 条统计查询，其中包括符号和边的分组。

### Lessons learned

1. 先核对调用方真正需要的字段。判空只从当前连接取一条记录，显式请求统计时再做聚合。
2. 文件存在、调用图标记有效和源码新鲜是三个独立条件。不能用前者推断后两者。
3. 分开量探测与同步。单次请求的进程峰值和全程耗时不能归给一个阶段。

### Required guardrail

`tests/unit/test_auto_index_guard_convergence.py` 核对只读入口实际执行的 SQL，
并在预热入口禁止完整统计，验证空库和读取失败时都释放连接。
`tests/unit/test_ensure_indexed_admission.py` 保证首次建库失败仍返回原有准入错误。

## 2026-12 — 调用图构建耗尽内存后，同一查询又构建了一次

### Context

#2081 的 Elasticsearch 对照实验中，6 GiB 地址空间上限下，
`IndicesService.createIndex` 在 304 秒时抛出 `MemoryError`。
唯一声明文件探测把异常当作无法确定范围，后续查询重复构图，623 秒时再次失败。
无消息的异常还导致 CLI 只打印了错误前缀。

### Lessons learned

一次 callers 请求中，读构图输入、确定查询范围或构图时内存耗尽，必须立即向上抛出，
禁止再次构图、退回源码解析或返回成功。普通快照过期仍允许按现有约定回退。
后续独立请求仍可使用健康的索引。CLI 保持失败退出码并显示非空诊断。

### Required guardrail

`tests/unit/mcp/tools/test_callers_warm_graph_reuse_1774.py` 用真实索引检查失败次数和恢复。
`tests/unit/test_call_graph_memo.py` 覆盖构图输入读取失败。
`tests/unit/cli/test_mcp_commands.py` 检查无消息异常的输出。

## 2026-12 — 文本检索只展示一行，未展示的命中却耗尽了响应预算

### Context

#2092 在 Linux、Python 3.12.16 上用 5 个无索引的文本文件复现。每个文件有 8192 行，
每行由 `needle`、1017 个 ASCII 字符 x 和一个 LF 组成，共 40 MiB。
在 `35089591` 上运行 `--text-search needle --text-search-limit 1 --format json`，
子进程先将全部 40960 条命中编码成 JSON，超过 32 MiB 响应预算，返回
`SOURCE_RESPONSE_BUDGET_EXCEEDED`。父进程根本没有机会截取第一行。
修复后 CLI 和 MCP 都返回第一行全文，匹配行数为 40960，匹配文件数为 5，扫描完成。

### Lessons learned

1. 展示上限要在子进程序列化前生效。只在父进程切片，无法限制跨进程传输量。
2. 按文件、行、列保留全局排序的前 K 条。发现顺序可能与排序不同，收够 K 行就停止
   会漏掉排在前面的文件，也会跳过后续预算检查和目录复核。
3. 对每个命中行计数，对每个匹配文件计数一次。只有完整扫描成功后才返回计数。
   若展示行本身超出响应预算，仍要整次报错，不能裁剪行或返回部分成功。

### Required guardrail

`tests/unit/test_text_search_budget.py` 中的 `test_hidden_lines_do_not_exhaust_worker_response`
和 `test_visible_line_still_exhausts_response_budget` 分别检查隐藏行和展示行的预算；
`test_limit_selects_sorted_prefix_even_for_late_files` 与 `test_worker_prefix_keeps_global_counts`
固定乱序输入下的排序和跨进程完整计数。
`tests/unit/mcp/tools/test_text_search_tool.py` 中的
`test_display_limit_reaches_worker_before_serialization` 检查父进程实际收到的行数。

## 2026-12 — “到下一条语句为止”的计时把文件系统的工作算到了 SQL 头上

### Context

#1993 上记过一张“空操作增量同步剩余 46–58 秒”的分解表，用 ``set_trace_callback`` 量出
“``UPDATE ast_index SET certified_at`` 7.9 秒”“``BEGIN IMMEDIATE`` 之后约 10 秒”，并把它们列为
同步流程的固定成本。那个口径是错的：追踪回调只在语句**开始**时触发，一条语句的“耗时”其实是
到下一条语句开始为止的全部时间，包括其间 Python 与文件系统做的一切。

在连接子类上按语句精确计时（``execute`` 内的时间 + 游标被消费的时间）并配上 cProfile 之后，
同一流程的真实情况是：58 秒的空操作同步里 **SQL 语句的真实耗时不到 0.1 秒**，约三分之二
（带剖析器 100 秒里的 66.6 秒）在 ``_capture_candidate_fingerprint → safe_workspace_path``：
同一批 29,907 个文件被校验了 5 遍，每个文件都从根目录逐级重新打开整条祖先链，
共 191 万次 ``posix.open``、30 万次 ``posix.read``。改一个文件的增量运行里是 7 遍，55 秒。

同一轮测量还找到一处真正在 SQL 之外白烧时间的循环：``backfill_scope._edge_counts`` 把
290 万条调用边逐行取回 Python 只为数个数，24–27 秒；改成 SQL 计数后 0.45–0.77 秒。

### Lessons learned

1. ``set_trace_callback`` 只能告诉你语句**何时开始**。要量 SQL 的耗时，在连接子类上包住
   ``execute`` 与游标的取数，或者直接看 cProfile 里 ``sqlite3`` 内建方法的自身耗时。
2. “这一步慢”先分成“数据库慢”与“数据库之外慢”，再决定改 SQL 还是改代码。这次两者都慢过，
   但完全是不同的地方：认证是取回 1,470 万行后在 Python 里逐行定型，范围计数是逐行判断。
3. 同一份工作在一次运行里按“文件 × 遍数 × 深度”重复时，先数遍数。``safe_workspace_path``
   每个文件都重走整条祖先链，这个成本在 Windows 上早已用固定目录句柄解决（#1783），POSIX 上
   还留着“openat 代价很低”的假设。

### Required guardrail

`tests/unit/test_backfill_edge_counts.py`：SQL 计数与逐行定义逐项相同，临时表用完即删。
`tests/unit/test_backfill_scope_units_1696.py` 与
`tests/unit/test_scoped_backfill_stable_failures_1735.py` 覆盖范围回填的决定与退回原因。

## 2026-12 — 用平方的旧实现做对照，等价性测试自己成了热点

### Context

#2085 把调用点分支上下文从“每个调用点向上走到根”改成自顶向下推导，并保留旧实现
``extract_branch_context`` 作对照。新增的 ``test_deeply_nested_calls_get_the_same_branch_context``
对 600 层嵌套调用里的**每一个**调用点都调用了一遍旧实现：600 × 1200 步，正是刚修掉的平方热点。
本机 3.3 秒看不出问题；CI 的 macOS runner 上 17.7 秒，自动重试 8.6 秒（CPU 8.3 秒），
越过单测 8 秒预算，#2071 的必需检查因此变红。

改成全部调用点与字面期望比较、对照实现只核对最外层与最内层两处后，同一个测试 0.02 秒；
另加一个 80 层的用例，在便宜的深度上对每个调用点都与对照实现核对。

### Lessons learned

1. 对照实现有多贵，测试就有多贵。用 O(n²) 的旧实现做等价性对照时，只在几个有代表性的点上调用它，
   或者把“逐点对照”放在便宜的规模上。
2. “本机 3.3 秒”在 CI 的 macOS runner 上是 8–18 秒。本机超过 2 秒的单元测试就该当成会越线的信号
   （同上一条教训），新增测试要看 ``--durations``。
3. 修掉一个热点之后，检查为它写的测试有没有把热点原样复制进来。

### Required guardrail

`tests/unit/test_branch_context_state.py` 的
`test_deeply_nested_calls_get_the_same_branch_context`（600 层，对照实现只调用两次）与
`test_shallow_nesting_is_checked_against_the_reference_for_every_call`（80 层，逐点对照）。

## 2026-12 — 测试里按循环做完整回收，成本随 worker 的堆增长

### Context

`tests/integration/formatters/performance_tests_helpers.py` 的 `PerformanceProfiler.start_profiling`
每轮测量前都做一次完整的 ``gc.collect()``，一次性能测试要跑十轮。本机单独跑每次 3 毫秒；
堆里有 600 万个被跟踪的对象时，十次要 1282 毫秒。CI 的 macOS runner 上，长跑到六成时的
worker 堆更大、机器内存吃紧（同一分片里另有 3 个测试墙钟 8–11 秒而 CPU 几乎为 0），
这个用例越过 30 秒超时，连带必需的 Quality Gate 失败：develop 的 head 与 #2071 各一次。
只回收年轻代（``gc.collect(1)``）后同样的堆下是 0.5 毫秒，结果不变。

### Lessons learned

1. 完整回收要把整个堆摸一遍。放在循环里的回收，成本不随这个测试的工作量走，而随
   worker 当时的堆走——本机的新进程里量不出来。
2. “测量前清理”只需要清掉上一轮留下的循环垃圾，它们都在年轻代里。
3. 同一分片里成批出现“墙钟长、CPU 短”的测试，是 runner 在停顿而不是代码变慢；
   这时任何按堆大小付成本的测试都会被拖过线。

### Required guardrail

`tests/integration/formatters/performance_tests_helpers.py` 的 `start_profiling` 只回收年轻代
（回收函数的参数为 1）；`tests/integration/formatters/test_format_validation_extra.py` 的
`test_performance_testing_framework` 必须留在 30 秒的超时之内。

## 2026-12 — 重写让旧的未覆盖行变成了“新增的未覆盖行”

### Context

#2071 的失败测试全部转绿之后，`scripts/check_patch_coverage.py --base origin/develop` 仍报
56 行：`graph/path_ids.py` 的边角分支（不是中断的读库错误、空值与已是 token 的输入、并发登记
撞上唯一约束、写入被中断），流式回填的错误分支（上下文建不起来、单行解析失败、整批更新失败），
冷索引分批回填的中途失败，以及两处从来没有任何测试的代码：`backfill_edge_name_columns`
（旧库三列为空的行从节点 id 回填）和按限定名取被调方时跳过另一个类的同名方法。闸门按整份
PR 的 diff 算，重写过的行都是“新增”，哪怕它在 develop 上本来就没人测。另有两处防御分支只可能
走一边（`get_edges` 按 id 去重、冷提交前的 ``if conn.in_transaction``）。

### Lessons learned

1. 提交前用**全量套件**的覆盖率跑补丁闸门。只拿聚焦测试的覆盖数据去跑，会把自己没改的行也
   报出来；闸门按已提交的 diff 映射行号，工作区里没提交的改动还会让行号错位。
2. 闸门报“分支部分覆盖”时先问这一边是否可达。不可达的防御分支删掉，或改成不需要分支的
   写法，不要为它造畸形输入。
3. 重写一段代码就等于替它原来的未覆盖行背书：顺手把错误分支补上测试，否则它们从
   “历史欠账”变成“本次新增”。

### Required guardrail

`scripts/check_patch_coverage.py`（``--base origin/develop``，配合全量套件的 ``--cov``）。
`tests/unit/test_path_ids.py`、`tests/unit/test_backfill_failure_paths.py`，以及
`tests/unit/test_edge_store.py` 的 `test_backfill_edge_name_columns_decodes_path_tokens` 与
`test_qualified_callees_skip_the_same_bare_name_in_another_class`。

## 2026-12 — 为冷启动跳过一段工作，把增量运行需要的登记一起跳过了

### Context

`cache/write.py` 的 ``_reset_incoming_edge_resolutions`` 在库里还没有带解析的边时整段提前返回，
想省掉冷启动里会退化成全表扫描的范围扫描。被跳过的代码块里有一句
``record_file_write``：把改动文件登记给回填范围。库里有 80 个没有调用边的文件时改动其中一个，
登记数是 0、改动数是 1，``decide`` 报 ``CHANGED_FILE_NOT_RECORDED``，回填从 ``scoped`` 退回
``full``——每个增量修改都要付一次全量回填。函数文档本来就写着“改动文件仍照常登记”。

### Lessons learned

1. 提前返回的优化要逐项核对被跳过代码块里的副作用：登记、记录、通知可能服务于另一条路径。
   “冷启动用不上”不等于“没人用”。
2. 退回全量在功能上看不出错，只会变慢。锁住 ``mode`` 字符串的测试是这类回退唯一的声音，
   不能因为它“只是性能”而放松。

### Required guardrail

`tests/unit/mcp/test_output_cost_invariants.py` 的
`test_index_one_file_incremental_size_independent_of_file_count` 钉住 ``backfill == "scoped"``；
`tests/unit/test_backfill_scope_units_1696.py` 与 `tests/unit/test_scoped_backfill_stable_failures_1735.py`
覆盖范围回填的决定与退回原因。

## 2026-12 — 新增一种代理键，却没有把它加进等价门的规范化转储

### Context

#2071 把节点 id 里的路径换成 ``path_ids`` 表里的整数（``#12:helper:3``）。刷新等价门
（`test_refresh_equivalence_1671` 等三个文件）随即在 10 个用例上失败，报的是
``edges`` 多出一行，样本是 ``('#2:Engine:1', '#2:run:2', 'contains', …)``。转储模块的文档
写着“``path_ids`` 不参与比较，节点 id 里的 ``#id`` 能换回路径”，于是只把登记表排除；
但 ``edges`` 仍按原始的 ``#id`` 比较。增量刷新与全新重建给路径分配整数的顺序不同
（新增、删除、重命名文件的场景才会不同），同一份逻辑内容就被判成不等价。把 ``#id`` 按同一
份库的登记表换回路径再比较后，44 个用例全部通过；并没有陈旧的边。

同一类遗漏还有一处读者：`class_hierarchy.py` 直接解析原始的 ``source_node_id``，
拿到的文件是 ``#4`` 而不是路径，同名类消歧（#659）于是把经别名继承的 ``AliasPlugin``
从 ``LanguagePlugin`` 的子类里丢了。第三处是 `knowledge_graph/builder.py`：边的端点原样使用，
一个 9 个源文件的项目里图谱多出 9 个 ``#id`` 占位节点（``#3:PythonPlugin:3``、标签是 ``#1`` 的
``file:#1``），按节点 id 取关联边的 ``IN (…)`` 查询一条也查不到；现有测试只断言节点存在，
没有断言边的两端连到哪些节点。

### Lessons learned

1. 等价门比较的是逻辑内容。存储里每新增一种代理键（自增 id、路径整数、哈希指针），
   规范化转储都要把它映射成自然键再比较；只排除登记表不够，引用它的列也要换。
2. 引入一种盘上编码时，列出所有直接读这两列的读者（``grep source_node_id``），逐个确认
   它们拿到的是逻辑值；只改写路径和等价门不够。
3. 代理键的分配顺序只在改变文件集合的场景下才分叉。只有 ``noop`` / ``edit`` 通过、
   ``add_delete`` / ``rename`` / 删除失败时，先怀疑比较口径，再怀疑写路径。
4. “刷新后留下陈旧的边”是在看到转储样本后下的结论，没有展开 ``#id`` 去核对。
   在别处（PR 评论）写下根因之前，先做一个能证实它的最小实验。

### Required guardrail

`tests/unit/_index_canonical_dump.py` 的 `_expand_node_id`：转储 ``edges`` 之前把
``#id`` 换回路径，没登记的 id 原样保留。`tests/unit/test_refresh_equivalence_1671.py`、
`tests/unit/test_refresh_equivalence_removals_1673.py` 与
`tests/unit/test_refresh_equivalence_edit_kinds_1737.py` 的等价用例覆盖新增、删除、重命名。
`tests/unit/test_unresolved_refs.py` 的 `test_class_hierarchy_cli_reads_resolved_cross_file_edge`
与 `tests/unit/test_codegraph_class_hierarchy_tool.py` 锁定经别名继承的子类仍被列出。
`tests/unit/test_knowledge_graph.py` 的 `test_builder_edges_join_index_nodes_instead_of_placeholders`
锁定边的端点连到 ``ast_index`` 登记的节点上，图谱里没有 ``#id`` 节点。

## 2026-12 — 新的读路径把期限中断吞成“没登记”，答案仍是 complete

### Context

#1873 之后，`nav callers` 的认证答案里每条语句都会被测试逐个中断
（`test_callers_read_interrupt_1873`）。#2071 把节点 id 里的路径换成 ``#id``，
`graph/path_ids.py` 的 `path_for_token` / `token_for` / `_file_key` 用
``except sqlite3.OperationalError: return None`` 兜底。数过一次认证答案：共 43 条语句，
第 20–27 条是 `edge_store._edge_from_row` 逐行翻译节点 id 时发出的（每行一条
`PRAGMA database_list` 加一条 `SELECT path_ids`）。中断其中任何一条，翻译都返回“没登记”，
``#id`` 被当成路径继续用，答案仍然是 ``complete``。

### Lessons learned

1. ``except sqlite3.OperationalError`` 会把期限中断（``interrupted``）一起吞掉。只捕获自己要处理的
   错误（例如“没有这张表”），其余原样抛出。
2. 新增一条读路径，就新增一条可能被中断的语句。读路径的兜底返回值必须是“这次没读到”，
   而不是“没有这一行”。
3. 逐行翻译节点 id 让语句数随结果行数增长（每行两条）。能在一条语句里读完的数据不要逐行读。

### Required guardrail

`tests/integration/test_callers_read_interrupt_1873.py` 的
`test_any_interrupted_read_leaves_the_answer_unproven`：逐条中断认证答案里的每条语句。
`tests/unit/test_path_ids_interrupt.py`：`path_ids` 被中断时抛出，没有这张表时才算没登记。

## 2026-12 — 5.44 GiB 是整表调用边，不是那 500 个文件的 JSON

### Context

冷建 elastic/elasticsearch（29,907 个已索引文件）时，父进程 `VmHWM` 是 5.44 GiB。
流式提交已经把解析 JSON 限制在一批里，所以这不是“3 万份 JSON 同时活着”。
同一台 4 核虚拟机上，2,500 个真实 Java 副本（含 `EsqlBaseLexer.java`）在回填阶段
匿名 RSS 到 1,628,148 KiB。当时 `gc` 里有 149,980 个 `ResolvedEdge`，
旁边还有整表调用边字典。全量路径是 `get_call_edges()` 把约 291 万条调用边
一次做成元组、字典和 `ResolvedEdge`，Synapse 再 `fetchall` 未解析边。
按 8192 条一批之后，同一份 2,500 文件的峰值降到 610,376 KiB。
全量语料的峰值从 5.44 GiB 降到 2.66 GiB（VmHWM 2,786,752 KiB）。
tracemalloc 的快照本身会把 RSS 撑过产品堆，这次的对象名单来自 `gc`，不是 tracemalloc。

### Lessons learned

1. 父进程峰值要和阶段对齐。写库阶段的一批 JSON 解释不了回填阶段才出现的那一块。
2. `fetchall` 再转字典再转对象，是三份同时活着的边。批的大小决定峰值，文件总数不决定。
3. 不要用 tracemalloc 的快照去读 `VmHWM`。跟踪结构会成为峰值本身。

### Required guardrail

`docs/full-index-cold-cost.md` 记下 2,500 文件的前后峰值和全量的 2.66 GiB。
`tree_sitter_analyzer/cache/graph_input_rows.py` 的 `iter_call_edge_dict_batches` 按批产出调用边。
`tree_sitter_analyzer/cache/query.py` 的 `backfill_cross_file_edges` 全量路径走这个迭代器。
`tree_sitter_analyzer/cache/synapse.py` 的 `run_synapse_backfill` 用 `fetchmany`，不再 `fetchall` 未解析边。

## 2026-12 — 低选择性索引不是那 4.3 GB

### Context

#1993 的冷建里，`edges` 的七个索引合计 4.3 GB，和表本身 4.4 GB 几乎一样大。
容易当成“删掉没人用的 kind 索引”。本机对 20 万条合成边做 `dbstat`
（路径长度接近真实工程）：完整布局 265.9 MiB，其中 `idx_edges_kind` 只有 2.71 MiB；
唯一索引加 source/target/file 三条路径索引合计 119.1 MiB。
去掉重复 JSON 和 kind 索引之后，合计仍有 209.7 MiB，路径索引一行没少。
把文件路径收成整数文件号之后，同一批边降到 108.6 MiB。

### Lessons learned

1. 选择性低是规划器会选错索引的问题，字节数要按 `dbstat` 的每个索引单独看。kind 索引两边都小。
2. 路径文本键和唯一约束的自动索引才是边索引的体积。删索引之前先确认删除语句是不是靠它避免全表扫描。
3. 探针上的倍数不能乘到另一台机器的 10 GB 上。比例只在测过的那份库里成立。
4. 从 JSON 里拿 `callee_name` 的读者，在压缩后的新行上会拿到空。列上仍有名字；
   要在读入内存时补回，不能为了图的标签把字段写回数据库。

### Required guardrail

`docs/full-index-cold-cost.md` 记录探针的分项字节和因此没有删掉的路径索引。
`tree_sitter_analyzer/graph/edge_metadata.py` 的 `compact_metadata` 只去掉列上已有的默认值。
`tests/unit/test_edge_store.py` 锁定新库不建 `idx_edges_kind`，并且默认调用边的 JSON 是 `{}`、列上仍有名字。
`tree_sitter_analyzer/knowledge_graph/builder.py` 构图时从 `callee_name` 列补回时序图用的名字。
`tests/unit/test_knowledge_graph.py` 锁定压缩后的调用边在时序图里仍标出被调用方。

## 2026-12 — 递归改成显式栈之后，向上找的那一段仍在逐点重走

### Context

#2077 让按节点递归的遍历不再在深语法树上溢出，但每个调用点的分支上下文
（`extract_branch_context`）仍然从父节点一路走到根。600 层嵌套调用的生成文件
（#2075 的 EsqlBaseLexer 这种形状，1.8 KB）要 73.7 万次 ``getattr``：本机 3.3 秒，
GitHub 的 macOS runner 上 8.7–16.6 秒，越过单测 8 秒预算。develop 的 head 与 #2071 的 PR 运行
各红了一次（后者自动重试仍超时）。本机的 3.3 秒离预算很远，所以在本地一直看不出来。
状态改为随遍历自顶向下推出后，同一个测试 0.08 秒。

继承深度也曾从每个类重新遍历子图。6 个类的多重继承图里，两条分支汇合后还有
一个叶子。先走短分支时，全局去重让最长链从 4 条边缩成 3 条，交换顺序又得到 4。

### Lessons learned

1. 把递归改成显式栈时，凡是“从某个节点向上或向外找东西”的辅助函数也要一起看：它对每个
   节点都是 O(深度)，在它为之而改的深树上恰恰最贵。能自顶向下携带的状态（最近的分支、
   所在的类、局部类型）随遍历推导，每个节点只算一次。
2. 本机远低于预算的测试在 CI 上可能越线：单测预算 8 秒，GitHub 的 macOS runner 慢 3–5 倍。
   本机超过 2 秒的单元测试就是一个信号，先量再决定。
3. 等价性靠对照实现逐点核对：保留旧算法，遍历时对每个调用点断言新旧结果相同。只靠几条
   手写的期望不够——这次手写的期望错了两处，对照实现一次就指了出来。
4. 计算最长路径时，共享后缀应复用已算好的深度，不能按重复访问记为零。
   先处理不依赖环的节点，避免一个无关的环改变正常继承图的结果。

### Required guardrail

`tests/unit/test_branch_context_state.py`：多种语言逐调用点核对新旧一致，并禁止构图再调用
逐点向上的 `extract_branch_context`。
`tests/unit/test_nested_function_call_edges.py` 的
`test_deeply_nested_generated_java_extracts_every_call` 必须留在单测预算内。
`tests/unit/test_codegraph_class_hierarchy_tool.py` 对调长短分支顺序，并覆盖
独立的环、外部父类和 2000 层继承链。

## 2026-12 — 一个通过的测试把 output.txt 写进了仓库根目录

### Context

`tests/integration/mcp/test_mcp_integration.py` 的 `test_file_output_manager_tool` 给
`read_partial_tool` 传了临时目录下的绝对路径作为 ``output_file``。
``FileOutputManager`` 只把它当文件名用（取 stem、按内容类型补扩展名），写进自己的输出目录，
而默认输出目录是当前工作目录。于是每跑一次全量套件，仓库根目录多一个未跟踪的
``output.txt``；测试本身通过，没有任何门报告它。靠 ``git status`` 里反复出现这个文件才注意到，
再用 ``-k`` 逐文件二分找到来源（循环变量在 zsh 里不分词，二分脚本要用 bash 跑）。

### Lessons learned

1. 工具的 ``output_file`` 是文件名，不是路径。文件落在 ``FileOutputManager`` 的输出目录：
   ``TREE_SITTER_OUTPUT_PATH``，否则项目根，否则当前工作目录。
2. 测试里调用会写文件的工具之前，先 ``monkeypatch.chdir(tmp_path)``，并断言返回的路径就在
   ``tmp_path`` 里；“只断言 success”等于没检查文件写到了哪里。

### Required guardrail

`tests/integration/mcp/test_mcp_integration.py` 的 `test_file_output_manager_tool` 断言
``file_saved`` 为真且 ``output_file_path`` 位于 ``tmp_path``。

## 2026-12 — 带期限的核验在大库上超时，已建成的调用图被报告成“未建成”

### Context

`call_graph_edges_are_consistent` 用两条 ``SELECT 1 FROM edges … NOT EXISTS`` 逐行
核验悬空解析。本仓库 23 万条边时每次不到 5 秒；#2071 为了省空间删掉了低选择性的
``idx_edges_kind``（提交说明写的是“kind 总是和名字或端点一起过滤”），而这两条核验
恰恰只靠 ``kind = 'calls'`` 过滤。同机两轮冷启动全量建库（Apple Silicon，3 万文件的
elasticsearch ``12601b3c``，560 万条边）：develop 的 ``incremental_sync`` 阶段
71.5 / 102.4 秒，#2071 是 234.0 / 235.0 秒，其余阶段 #2071 都不慢。同一份索引上
去掉 ``idx_edges_kind``，两条核验各慢 10-12 秒；每次同步要跑 4-6 次。

更大的问题是读者。读侧只有 5 秒期限，超时与“确有悬空解析”返回同一个 ``False``。
在同一份已发布、已认证的 elasticsearch 索引上，``cache.call_graph_built()``
（``--callers`` 等工具实际调用的判断）两次都返回 ``False``，各 5.0 秒；给足时间是
``True``，43 秒。写入方的 ``writer_marker_is_current`` 是 31 秒（页缓存暖后 13 秒），
空操作的增量同步 100 秒。没有任何门在大库上跑过读者。

修法：两条核验改成“覆盖索引取 DISTINCT 解析目标，再做反连接”，配两个单项条件的
部分覆盖索引（各约 93 MiB，打开库时幂等补建）。同一份索引的克隆上，单次核验从
22-27 秒降到暖态 0.04-0.09 秒（索引刚建好时首次 1.5-2.2 秒；索引页被逐出后一次实测
8.5 秒 + 0.8 秒，仍会超过读者的 5 秒期限）；读者 0.18 秒返回 ``True``，空操作同步
100 秒降到 58 秒。第一版把部分索引的 WHERE 写成 ``kind = 'calls' AND …`` 两项，
``EXPLAIN QUERY PLAN`` 断言当场发现规划器根本不选它——部分索引只在查询里的**单个**
WHERE 项能蕴含整个索引 WHERE 时才可用。

冷启动总耗时的数字先后给出过三版：先测得 develop 839 / 861 秒对本 PR 585 / 608 秒，
随后同一时间窗交替重测是 684 / 919 秒对 679 / 722 秒。峰值内存先看到 develop 4.6-4.8 GB
对本 PR 5.9-6.5 GB，追了四个对照实验（develop 加索引、推迟建索引、真实回填重放、安静机器
上重测 develop）才确认是测量时段不同：同时段 develop 5.97 GB，本 PR 5.9-6.0 GB。

#1993 复测还发现，写入清单时源码记录用了独立的 5 秒读取期限，随后又读取一次。
在 29,908 文件的 Elasticsearch 副本上，回填结束后出现清单认证失败，旧版本继续有效。
原测试替换了两次读取，因而只看得到认证树与源码捕获使用的两个期限。

### Lessons learned

1. 删除“低选择性、没人用”的索引之前，找出所有只靠这一列过滤的查询，逐条看执行计划。
   “总是和别的列一起过滤”是假设，不是证据。
2. 带期限的判定必须区分“超时”与“否定”。期限远小于实测耗时的规模上，读者给出的是
   错误答案，而且没有任何报错。
3. 只在本仓库上量过的耗时不等于大库上的耗时。发布“每次核验不到 5 秒”这类数字前，
   先在一个 10 倍规模的语料上跑读者。
4. 查询改写的收益取决于执行计划。无统计信息时规划器把 ``kind = 'calls'`` 估成约
   10 行，总会改选低选择性的 ``idx_edges_kind``；要让它走覆盖索引，用 ``+kind``
   禁止该项走索引，并把残余过滤用到的列放进索引。
5. 先写 ``EXPLAIN QUERY PLAN`` 断言，再做大规模测量。计划不对的改法，测得再准也是 0。
6. 不同时间窗的两次测量不能相减。同一台机器上 develop 的冷启动在 5 小时内从 839-861 秒
   变成 684-919 秒，峰值内存从 4.6-4.8 GB 变成 5.97 GB。对比必须同一时间窗交替进行，
   并且把随页缓存冷热波动的阶段（认证的源码与全库哈希、旧核验本身）与稳定的阶段分开报告。
7. 峰值内存是进程的高水位，受同时段负载与系统内存状态影响；看到“内存涨了 30%”先在同一
   时间窗重测对照，再去找机制。
8. “首次”要说清页缓存的状态。索引刚建好的首次（1.5-2.2 秒）与索引页已被逐出的首次（一次实测
   8.5 秒）相差数倍；写“冷启动 X 秒”之前先说明是哪一种。

9. 核对整个认证事务的绝对期限时，记录实际清单读取和指纹计算的参数。
   写入方不能意外套用查询方的短期限，同一事务也不能重复读取相同的清单。

### Required guardrail

`tree_sitter_analyzer/cache/callgraph_state.py` 的 `_DANGLING_RESOLVED_FILE_SQL` 与
`_DANGLING_SYMBOL_ROW_SQL`，`tree_sitter_analyzer/cache/schema.py` 的
`LARGE_REPO_INDEXES`。`tests/unit/test_incremental_sync_callgraph.py` 的
`test_consistency_checks_read_covering_indexes_only` 锁定两条核验只读覆盖索引、不经
`idx_edges_kind`、不建临时 B 树；`test_existing_cache_gets_the_covering_indexes_on_open`
锁定旧缓存打开时补建索引且不改版本记录。

`tests/unit/test_index_snapshot_manifest.py` 记录写入流程四个步骤的期限，核对实际指纹，
并验证超时回滚。`tests/unit/test_index_source_snapshot_rows.py` 保留独立读取的期限检查。

## 2026-12 — 自调用守卫看不见互相递归

### Context

`tests/contracts/test_iterative_tree_walk.py` 的自调用检查通过之后，
`unreachable_code.py` 里 `_analyze_block_unreachable`、`_analyze_if_statement`、
`_analyze_try_statement` 仍然组成环。没有一个函数调用自己的名字。
`develop` 上分析 5000 层 Java `if (true) { ... }` 抛 `RecursionError`。
显式栈之后同一文件 `errors=0`、`functions_analyzed=1`、`unreachable_blocks=[]`，
耗时 0.07 秒。Python 语法在大约 63 层缩进就解析失败，所以样本是 Java。

### Lessons learned

1. 函数 A 调用函数 B、B 再调用 A，深度一样跟输入走。只查「调用自己的名字」会放行。
2. 深嵌套回归要用这份语法真能解析的形状。Python 的 if 缩进大约 63 层就不再是合法树。
3. 返回值没人用，不代表这条路径可以留着。调用方忽略返回值时，栈只要保留最外层的结果。
4. #2086 的 macOS 检查曾在互调扫描超时（[CI 记录](https://github.com/aimasteracc/tree-sitter-analyzer/actions/runs/50697083407)）。
   当前解析器只在同一文件内连边，可以逐文件找环并释放语法树。若以后支持跨文件调用，
   要先调整分组规则和回归用例。收集绑定和调用可以共用一次遍历，但解析要等整个作用域扫完。

### Required guardrail

`tests/contracts/test_iterative_tree_walk.py` 的
test_unreachable_5000_nested_if_stays_under_recursion_limit 在默认递归上限下
分析 5000 层 Java if。`tree_sitter_analyzer/unreachable_code.py` 的
`_drive_unreachable` 用显式栈走块、if 和 try。同一个文件里的
test_tree_walks_do_not_recurse_through_each_other 会失败，只要包里还有
没有硬顶的互调环。`tree_sitter_analyzer/ast_diff.py`、
`tree_sitter_analyzer/uml_activity_walk.py`、
`tree_sitter_analyzer/hyphae/parser.py` 和
`tree_sitter_analyzer/hyphae/evaluator.py` 的深嵌套回归走的是显式栈。

## 2026-12 — 深语法树不能靠提高递归上限

### Context

elastic/elasticsearch `12601b3ce75eb0533b61f739c003a8cbd6ac2991` 的
`EsqlBaseLexer.java` 能解析，树深 1697，默认递归上限 1000。注释遍历和调用提取
抛 `RecursionError`，单文件索引不能认证。生成的 600 层 `a(a(...))` 树深 1207，
同样溢出。#2071 已经在性能分支里改成显式栈；把上限调高会把同一棵树的失败推迟
到下一层生成文件。

### Lessons learned

1. 生成语法的嵌套深度不是业务代码的深度。递归遍历碰到它就会在认证阶段整文件失败。
2. 修复是显式栈，并且保持原来的先序、从左到右。`sys.setrecursionlimit` 不是修复。
3. 这条遍历和冷建的堆、路径 id 无关，要单独进 `develop`，否则认证一直被一个未合并的性能分支挡住。

### Required guardrail

`tests/unit/test_nested_function_call_edges.py` 的
test_deeply_nested_generated_java_extracts_every_call 锁定 600 层调用全部抽出，
并且树深大于进程的默认递归上限。
`tests/contracts/test_iterative_tree_walk.py` 锁定两件事：包内自调用必须落在
有硬顶的允许名单里，以及每个语言插件在默认递归上限下分析 5000 层嵌套。
`tree_sitter_analyzer/tree_walk.py` 的先序遍历和节点计数，
`tree_sitter_analyzer/function_extraction.py` 的注释遍历与调用提取，
以及 `tree_sitter_analyzer/java_receiver_hints.py` 的局部变量收集，都用显式栈。

## 2026-12 — 沿 parent 逐节点爬深树是深度的三次方

### Context

5000 层 JSON 数组能在 0.00 秒解析完，语法树大约 1.5 万个节点。抽取时每个
数组再沿 `node.parent` 数一层。tree-sitter 的单次 `parent` 在 2000 层上要
0.047 秒，5000 层对每个节点各爬一次大约是几百秒。pytest-timeout 打在
`json_plugin.py` 的 parent 循环和 `yaml_helpers.py` 的
`_find_parent_mapping_pair` 上。先序显式栈本身不是热点。

### Lessons learned

1. `node.parent` 不是 O(1)。深树上对每个节点各爬一次，代价按深度的三次方涨。
2. 层数、document 序号、最近的 mapping pair 都要在一次向下遍历里记下，键用
   `node.id`。跨两次 `children` 访问不能用 Python 对象的 `id()`。
3. 没有索引时仍保留原来的 parent 循环，浅树和旧测试的结果不变。

### Required guardrail

`tests/contracts/test_iterative_tree_walk.py` 的
test_plugin_analyzes_5000_deep_nesting 覆盖 JSON 和 YAML 的 5000 层样本。
`tree_sitter_analyzer/languages/json_plugin.py` 在抽取时把层数随子节点往下传。
`tree_sitter_analyzer/languages/yaml_helpers.py` 的 `index_yaml_ancestors`
在一次向下遍历里记下层数、document 序号和 mapping pair。

## 2026-12 — 节点 id 不能从右边按冒号拆

### Context

符号节点是 ``路径:名字:行``。`parse_node_id` 用 `rsplit(":", 2)` 时，名字里的
`::`（Rust 路径、C++ 限定名）会把路径和名字都拆错。develop `2af72a68` 上
`src/main.rs:Foo::bar:10` 读成路径 `src/main.rs:Foo:`、名字 `bar`。边表的
`callee_name` 由这次解析写入。BurntSushi/ripgrep `16.0.0`
（`669cb4c755db20b26c3af3d923c042ae224c7496`）17869 条调用：修复前
`callee_resolved_file` 空 13841、非空 4028，节点 id 含 `::` 的 2358 条里
`callee_name` 含冒号的是 0。修复后空 14078、非空 3791，`callee_name` 含
`::` 的是 2358。这 2358 条里 170 条原先靠截断后的裸名对上了文件，修复后变空；
0 条从空变成有文件。另有 67 条裸名调用不再命中被截成同名的定义。fmt `12.2.1`
（`208219daff58f2a7438f6931cc2ddc358acf33ef`）17968 条调用：修复前空 12917、
非空 5051，id 含 `::` 的 3590 条、`callee_name` 含冒号的 0 条。修复后空
14805、非空 3163，`callee_name` 含冒号 3594 条（其中 `::` 3590）。限定名里
979 条失去原先的解析文件，0 条新增；另有 909 条裸名调用不再命中被截成同名的
定义。两次旧解析全量索引的空行数相同、逐行解析文件无差异，所以上面的差额来自
名字拆分，不是索引抖动。空行变多，是因为截断的裸名不再冒充定义。
接着按限定名对定义（类型、命名空间、Rust 模块、`use` 别名、被 include
且路径含该命名空间的头文件）。同一行的回填带上 `callee_name`，不再把一个文件
涂到同行的另一个调用上。2026-12-05 再索引：ripgrep 空 14635、非空 3234
（其中 `::` 非空 970）；fmt 空 14480、非空 3488（其中 `::` 非空 965）。
非空没有回到 4028 / 5051：差出来的是截断裸名和同行涂写，不是漏掉的正确定义。
两个仓库各抽 50 条非空行（种子 2076），解析文件的源码里都有这个被调名。
再导出是另一类空行。`grep::printer::default_color_specs` 经
`pub extern crate grep_printer as printer` 和
`pub use crate::color::default_color_specs` 定义在 `color.rs`。限定名停在
再导出模块上时，解析文件是空的。2026-12-05 顺着公开再导出追到定义文件之后，
同一台 Linux 云主机、同一份语料缓存：ripgrep 110 个文件、17879 条调用，空
14626、非空 3253，`::` 非空 987。其中 17 条调用（12 个名字）原先为空，现在落到
定义文件，包括 `default_color_specs` → `crates/printer/src/color.rs`。种子
2076 的 50 条非空行仍全部在解析文件里有这个名字。fmt `12.2.1` 这次索引 82 个
文件、19821 条调用：空 15968、非空 3853，`::` 非空 1098，精度同样 50/50。
fmt 没有这类 Rust 再导出，找回条数是 0。这次调用总数和先前记录的 17968 不同，
所以非空 3853 不能直接减 3488 当成找回。

补测时，根模块的 `super::go` 错连到本地函数，残缺的分组导入产生了不存在的别名。
模块、类和独立名字里的字面量 `%3A` 还会被误解码。

与 #2071 联测时，3 个回归用例发现文件节点和符号节点可能登记成不同的路径，
或者把限定名的一部分登记为路径。另一个用例发现已转义的路径让非法行号通过检查。

### Lessons learned

1. 分隔符出现在名字里时，从右边数固定个数的冒号没有唯一拆法。
2. 写入时转义名字和路径里的 `:`（Windows 盘符除外），读取时从左按路径和行号拆，并仍能读旧的未转义 id。
3. 同一套拆分要走所有手写的 `rsplit(":", 2)`，不能只改 `parse_node_id`。
4. 限定名对不上项目里的类型、命名空间或模块时留空。退回“全项目唯一的同名函数”会把 `grep::cli::resolve_binary` 接到另一个 crate。`std::` 保持为空。
5. 模块上的 `pub use` 和 `pub extern crate` 不是定义。限定名要追到写出函数的文件。`grep::cli::resolve_binary` 经再导出落到 `decompress.rs`，这是定义，不是另一个 crate 的同名函数。
6. 只对写入时转义过的字段解码。限定名越过 crate 根或泛型未闭合时，不推断定义文件。
7. 文件号只登记原始路径。只有符号节点编码了路径和名字，其他前缀后的正文原样读取。无行号时只检查名字中的原始分隔符。

### Required guardrail

`tree_sitter_analyzer/graph/edge_store.py` 的 `symbol_node` 与 `split_node_id`。
`tree_sitter_analyzer/qualified_callee.py` 的 `resolve_qualified_file`。
`tests/unit/test_edge_store.py` 锁定 `Foo::bar`、非 ASCII、名字中的 `:`、
路径中的 `:`、转义后的继承查询，以及调用边列上的完整 `callee_name`。
`tests/unit/test_path_ids.py` 检查路径号的读写往返、无行号限定名及非法行号。
`tests/unit/test_qualified_callee.py` 锁定类型、命名空间、`crate::`、
`use` 别名、有歧义的同名、`std::`，以及另一个 crate 里的同名函数不得接上。
`tree_sitter_analyzer/qualified_reexport.py` 的 `reexported_rust_file`
把 printer 的 default_color_specs 追到定义所在的 color 模块文件。
`tests/unit/test_qualified_callee.py` 的
`test_reexport_chain_resolves_to_the_defining_file` 锁定这条链。
`tree_sitter_analyzer/cache/node_taxonomy.py` 把 `extern_crate_declaration`
收进 Rust 导入。

## 2026-12 — 记分卡把一次回答的字节摊到了别的查询上

### Context

`benchmarks/multilang_eval` 第一次提交的 Python 行：`response_bytes` 是 warm 的
`helper` 回答，4867 字节，里面 5 个真阳性。`bytes_per_correct_caller` 用的分母是
全部静态查询的真阳性之和 9，写成 540.8。C# 同样被写成 422.6。缺测的
`warm_p50_seconds` 在 Markdown 里被 `or 0` 收成 0.0 毫秒，php-monolog 和标记语言
看起来比每一次测到的查询都快。

### Lessons learned

1. 一个比值的分子和分母必须是同一次测量。字节数来自 helper，分母就只能是 helper 的真阳性。
2. 缺测是 None。渲染时用 `or 0` 会把没跑的格子写成测到了 0。
3. 搜索命中不能在整段 JSON 里找请求字符串：`query` 字段会把请求原样回显，包括 NOT_FOUND。

### Required guardrail

`benchmarks/multilang_eval/score.py` 的 `bytes_per_correct_caller` 与 `search_hit`。
`benchmarks/multilang_eval/report.py` 的 `_scaled`。
`tests/benchmarks/claims/test_multilang_eval_inventory.py` 锁定：10 字节 / 2 个真阳性等于 5，
缺测延迟保持空白，回显的 `query` 不算搜索命中。

## 2026-12 — “No dead code found” 出现在一个候选都没被认证的时候

### Context

Java 与 C# 的死代码探测：`health action=dead` 的 `verdict` 是 INFO，`status` 是
`none_found`，`dead_functions` 是空列表。同一份答案的 `possibly_dead_functions`
列出 `unused`、`caller`、`same`、`use_box`、`测量`。统计是
`candidates_after_filters=6`、`dead_functions_not_certified=6`、
`dead_functions_listed=0`。`next_step` 的第一句是
“No dead code found among 11 function(s) in 2 file(s) in scope.”，后面才补
“6 candidate(s) are not certified dead”。非 Python 的带接收者方法被
`OVERRIDE_UNCHECKED` 挡住，认证永远失败，于是一个真正无人调用的 `unused`
也被这句首句盖掉。#1958 要求这种答案保持 `none_found`，原因留在
`possibly_dead`，不改成 `unknown`。

### Lessons learned

1. 代理读第一句。后面补的限定句救不了已经写成“没有死代码”的开头。
2. `status=none_found` 的意思是“没有已认证的死代码”，不是“证明没有死代码”。
   有未认证候选时，首句必须说成未认证，而不是没有。
3. 不要为了这句话把答案改成 `INSUFFICIENT_EVIDENCE`。锁定的测试要求每个候选都
   问过且无一认证时，原因在 `possibly_dead`。

### Required guardrail

`tree_sitter_analyzer/mcp/tools/dead_code_answer.py` 的 `no_dead_code_step`。
`tests/unit/mcp/test_dead_code_evidence.py` 的
`test_uncertified_candidates_are_not_announced_as_no_dead_code` 锁定：
候选全部未认证时 `status` 仍是 `none_found`，`next_step` 不含
“No dead code found”，并写明这不是证明。

## 2026-12 — 指针返回值的 C 函数在调用图里是 `<module>`

### Context

redis `modules/vector-sets/expr.c:630` 的 `exprTokenRetain(token)` 在
`exprCompile`（593–680 行，`exprstate *exprCompile(...)`）体内。语言插件能抽出
`exprCompile`，`walk_tree` 抽不出：名字在 `pointer_declarator` 里，
`_func_name_c` 只看直接子节点。调用图把这一行记成 `<module>`，`nav action=callers`
对 `exprTokenRetain` 给出 `completeness=complete`、`caller_count=3`，其中一个调用者是
`<module>`。重建索引后同一条边的调用者是 `exprCompile`。

### Lessons learned

1. 插件抽取和调用图抽取是两套遍历。插件测试全绿不证明调用者名字对。
2. `completeness=complete` 只说明收集过程没有中途放弃，不说明包住调用的函数被命名了。
3. C/C++ 的函数名可能穿过 `pointer_declarator`、`reference_declarator`、
   `parenthesized_declarator`。只看 `function_declarator` 的直接子节点会漏。

### Required guardrail

`tree_sitter_analyzer/function_extraction.py` 的 `_func_name_c` 与 `_declarator_name`。
`tests/unit/test_multilang_extraction_activation.py` 的
`test_c_pointer_return_name_is_the_enclosing_function` 锁定 typedef 指针返回值的
函数名，以及体内调用落在该函数的行范围内。

## 2026-12 — 冷库上的逐文件重置是空操作，却让建库二次增长

### Context

#1993：29,907 个 Java 文件冷建索引 70 分钟。按阶段计时（Apple M 系列 10 核，
elasticsearch 的 esql 子目录 5,131 个文件）：并行提取 7.8 秒，串行提交 154 秒。
提交时间里几乎全是 `_reset_incoming_edge_resolutions`：每个文件提交时取回
“调用了本文件所定义名字”的全部边，再逐行 JSON 解码、发现已是未解析形态后跳过。
`assertEquals`、`get` 这类名字有上千条调用边、又被上千个文件定义，取回次数是二者之积。
#1562 把查询改成走索引的 UNION，#1696 省掉了 UPDATE，访问次数没有变。

### Lessons learned

1. 空操作省掉写，不等于省掉成本：取回、解码、逐行判断都是成本，要在 SQL 里就把空操作的行排除。
2. 依赖“循环期间不会出现 X”的跳过，先证明前提：提交循环只写未解析的边（解析在循环之后），并用测试钉住。
3. 计时按阶段拆到函数级，再看规模翻倍后的曲线；只看小项目的总耗时看不出二次增长。

### Required guardrail

`tree_sitter_analyzer/cache/write.py` 的 `CARRIES_RESOLUTION_SQL` 与 `any_resolved_call_edges`。
`tests/unit/test_reset_call_edge_rows.py` 锁定按名字的分支只取带解析结果的边；
`tests/unit/test_ast_cache_index_project.py` 锁定冷库整轮跳过、提交循环不产生解析边、
热路径仍重置。

## 2026-11 — 门面未声明的整数上限会以字符串进入切片

### Context

#812 修过 `search action=content` 把数字字符串当字符序列切分的问题。
content 动作后来删了，同一类缺陷留在 `health action=overview`：
`max_entry_points: "80"` 进到 `[:limit]`，抛出
`TypeError: slice indices must be integers`。恢复提示不点名参数。
`"abc"` 同样漏出 TypeError。`search action=query` 把目录 `file_path`
收成 `IsADirectoryError`，分类成 `internal`。

### Lessons learned

1. 门面 `additionalProperties: true` 会转发内层声明了、公共 schema 没标类型的整数。模型按字符串发送。
2. 切片和 `range` 之前要共用一个转换函数。转换失败的正文必须带参数名，并说明需要整数。
3. 查询 DSL 按文件执行。目录是校验错误，不能把异常类名当作唯一正文。

### Required guardrail

`tree_sitter_analyzer/mcp/tools/_validators.py` 的 `coerce_integer` 是唯一转换实现。
`tests/unit/test_codegraph_overview_tool.py` 锁定 overview 的数字字符串和非法字符串。
`tests/unit/mcp/test_query_tool.py` 锁定目录 `file_path` 的校验错误。

## 2026-11 — 规模概览必须同时接受注解字典和注解对象

### Context

#2006：`health action=scale` 在 Java 方法带 `@Override` 时崩溃，日志是
`AttributeError: 'dict' object has no attribute 'name'`。Java 与 PHP 插件把注解放进
带 `name` 键的字典；规模概览对类、方法、字段写 `ann.name`。已有测试用带 `.name` 的
对象替身，空注解列表也能通过，所以真实字典形状一直是绿的。模型层的 `_safe_get_attr`
已经按对象或字典读字段，说明这不是新形状。

### Lessons learned

1. 消费注解时同时接受字典和带 `name` 的对象，不要为了概览去改插件的返回形状。
2. 对象替身测不到字典。回归要走真实 Java 解析，并精确断言方法名和注解名。

### Required guardrail

`tests/unit/mcp/test_tools/test_analyze_scale_core.py` 的
`test_issue_2006_annotated_java_method_is_listed` 用真实 `@Override` 方法断言结构概览。
注解名读取在 `tree_sitter_analyzer/mcp/tools/analyze_scale_helpers.py` 的 `_annotation_name`。
## 2026-11 — 规模概览必须接受真实的 Java 注解形状

### Context

在 #2006 中，Java 插件返回包含 `name` 键的注解字典，而结构概览对类、方法和字段的注解访问 `ann.name`。真实的 `@Override` 方法因此触发 `AttributeError`；只有空注解列表或对象替身的测试没有覆盖这个生产数据形状。

### Lessons learned

1. 消费层要同时兼容现有注解对象和 Java 插件字典，不要为修复输出而改变提取器的公开返回形状。
2. 用真实 Java 解析路径测试接口边界，避免把插件结果全部替换成理想化的对象模拟。

### Required guardrail

`tests/unit/mcp/test_tools/test_analyze_scale_core.py` 中的 `test_issue_2006_java_dict_annotations_are_reported` 使用真实的 Java 方法注解并精确断言输出名称。修改注解消费逻辑时运行该回归和 change-impact 给出的验证命令，并执行补丁覆盖率检查。
## 2026-11 — 浅层扫描不能当成整个项目，下一步必须用现存动作

### Context

#1998：`project action=overview` 的默认 `max_depth` 是 5，按路径段数截断。
`src/main/java/org/springframework/samples/petclinic/owner/Pet.java` 有 9 段，被丢掉；
`src/main/resources/templates/welcome.html` 正好 5 段，被留下。spring-petclinic
因此报 `source_files=3`、`top_language=html`，而 1 个 5 段的 `src/main/java/p/App.java`
又能被数到。同一张名片的 `next_step` 写 `get_code_outline`，这是 #440 清掉的旧工具名，
门面上的动作是 `structure action=outline`。

2026-12-20 自测中间件检测。独立 CLI 在 TSA 仓库上查 Flask 摘要耗时 15.2 秒，
即使没有命中也解析了所有 Python 文件。长期存活的检测器又会一直返回首次扫描的列表。

### Lessons learned

1. 深度上限如果会漏掉某一种布局，计数就不能再叫「整个项目」。要么把默认深度放到能覆盖 `src/main/java/<包>`，要么给截断结果标 `scan_scope=depth_limited`。
2. 入口不能只认 `main.py` 这类文件名。Java 的入口是 `public static void main`，框架标记看根目录 `pom.xml` / `build.gradle` 里的 `spring-boot`、`spring`、`junit` 即可。
3. 名片的 `next_step` 只能写门面动作。旧工具名修过一次还会从文案里长回来。
4. 中间件检测先排除不可能命中的源码，再对同一份文本做语法分析。避免复用跨请求的
   全仓结果列表。框架过滤应覆盖明细、摘要和 URL 查询。

### Required guardrail

`tests/unit/mcp/test_project_overview_tool.py` 的 `test_petclinic_shaped_tree_counts_every_java_file` 与 `test_shallow_depth_labels_the_partial_scan` 钉住深层 Java 计数和截断标签。
深度判断在 `tree_sitter_analyzer/mcp/tools/project_overview_tool.py` 的 `_DEFAULT_MAX_DEPTH`。
`tests/unit/mcp/test_get_project_summary_tool.py` 的 `test_java_main_is_card_entry_point`、`test_pom_spring_boot_is_detected`、`test_gradle_detects_spring_and_junit` 与 `test_critical_node_next_step_names_structure_outline` 钉住入口、框架和 `next_step`。
入口与框架识别在 `tree_sitter_analyzer/mcp/utils/project_index/_filesystem.py`，下一步文案在 `tree_sitter_analyzer/mcp/tools/get_project_summary_tool.py`。

`tests/unit/test_middleware_detector.py` 固定解析次数、跨请求源码变更和混合框架过滤。

## 2026-11 — 同文件能解析，不代表语料里的调用边已经接上

### Context

#2009 把 gin 的 `c, _ := CreateTestContext(w); c.Next()` 收成同文件返回类型绑定。
单元测试把 `CreateTestContext` 和 `Next` 写在同一个文件里，57 号抽取版本之后全绿。
真实 gin 里 `CreateTestContext` 在 `test_helpers.go`，`Next` 在 `context.go`，调用在
`context_test.go`。`make real-world-corpus` 的 `gin-callers-next` 仍是
`verdict=REVIEW`、`caller_count=0`（#2029）。同文件的测试碰不到这条边。

2026-12-20 用 Spring Framework 的 Git 清单核对索引，9,303 个 Java 文件缺 60 个。
它们都位于合法的 Java 包中，32 个在 `target`、20 个在 `build`、8 个在 `vendor`。
写入和认证都剪掉相同的目录，因此仅看认证状态发现不了漏检。

### Lessons learned

1. 调用边的修复要用触发它的文件布局做回归，不能把定义和调用并进一个测试文件。
2. 接收者类型已经写在边上时，解析不能只查调用方自己的文件。Go 的方法定义通常在另一个文件。
3. 语料门禁报的失败是产品行为。同文件测试变绿不等于这条语料检查会过。
4. 用独立清单验证实际覆盖范围。在标准 Java 源码树里按路径区分包和构建目录，
   保持文本检索、索引枚举、认证、依赖图和轮询的包名处理一致。

### Required guardrail

`tests/unit/test_call_graph_ast_a.py` 的 `test_go_cross_file_factory_resolves_next`
用三个文件索引 `CreateTestContext` 的返回值，并断言 `Next` 解析到定义它的文件。
跨文件的工厂名写在 `tree_sitter_analyzer/cache/call_edges.py`，
解析在 `tree_sitter_analyzer/cache/synapse.py`。

`tests/unit/test_java_source_discovery.py` 固定多模块布局和产物排除边界。

## 2026-11 — construction 排除不能吞掉构造函数自己的调用者

### Context

#2013 把 `new Foo()` 记成调用边，并用 `exclusion_reason=construction` 避免未解析的
`new` 把文件里每个方法都标成未解析。Java 的 `Owner` 和 PHP 的 `Logger` 在语料里已经有调用者。
Newtonsoft.Json 的 `new JsonSerializer()`（包括 `JsonSerializer.Create` 内部）仍是
`caller_count=0`，原因是 `construction`（#2030）。边上的全名是 `new JsonSerializer`，
解析器把它当成普通名字去找，找不到就保持 unknown，排除原因再把它从调用者里拿掉。

### Lessons learned

1. 排除原因只该盖住解析失败的边。项目里真实存在的构造函数必须先绑上，再谈排除。
2. `new Type` 只能绑类名和方法名都是 `Type` 的构造函数，不能绑同名自由函数。
3. 语料里 Java 通过、C# 失败，说明语言解析器要分开测，不能用另一个语言的绿灯代替。

### Required guardrail

`tests/unit/test_csharp_method_resolution.py` 的
`test_new_jsonserializer_calls_the_constructor` 索引 `new JsonSerializer()`，
并断言这条边解析到构造函数。绑定在
`tree_sitter_analyzer/synapse_resolver/languages/csharp.py`。

## 2026-11 — 20480 预算要按补完信封后的 JSON 计算

### Context

#2007 的默认死代码回答在裁剪后是 20365 字节，没有 `output_budget.exceeded`。
`handle_call_tool` 随后调用 `ensure_canonical_success_envelope`，补上
`summary_line` 并把顶层 `next_step` 抄进新建的 `agent_summary`，同一份 JSON
变成 20719 字节。`stats.unused_imports_listed` 和 test_gap 的 `returned_gaps`
仍是裁剪前的条数。预算函数只量了工具返回的对象，没量服务器实际下发的文本。

### Lessons learned

1. 字节预算要包住最终下发的 JSON。信封在工具返回之后才补字段，只量工具对象会少算。
2. 缩短列表时，分析总数不动，「已列出」计数要改成最终长度。
3. 门面名决定 `summary_line` 的前缀。health 与 nav 要和真正的工具名一致。

### Required guardrail

`tree_sitter_analyzer/mcp/utils/response_size_budget.py` 的 `_wire_bytes` 先走
`ensure_canonical_success_envelope` 再计 UTF-8 字节。
`tests/unit/mcp/test_output_cost_invariants.py` 的
`test_dead_budget_fits_after_the_server_envelope` 断言补完信封后不超过 20480，
并且 `unused_imports_listed` 等于最终列表长度。
## 2026-11 — 1 毫秒超时和 sleep 赛跑，主线程一挂起就判错

### Context

#2031 的 macOS CI 上 `test_project_graph_timeout_does_not_populate_scope` 失败。
测试把依赖图预算改成 1 ms，构建线程 `sleep(0.03)`。负载高时主线程在
`join` 之前被挂起超过 30 ms，构建先结束，`is_alive()` 为假，半成品图被写成
本次评分作用域里的结果。同目录里另一个测试已经改成事件同步（macos-latest
3.13，run 40095395832），这一处仍留在墙钟上，所以又红了一次。

### Lessons learned

1. 超时比 sleep 短，仍然是竞态：比较的是 join 之后的时间，不包含 join 之前的挂起。
2. 不要把 1 ms 调大来掩盖。要让构建一直停着，直到超时判定已经记下。
3. 判定函数可以替换。生产路径仍是 `join` 加 `is_alive`，测试只宣告超时。

### Required guardrail

`tree_sitter_analyzer/bounded_graph_build.py` 的 `_await_timeout` 是唯一的超时判定。
`tests/unit/test_health_scorer.py` 的
`test_project_graph_timeout_does_not_populate_scope` 替换它，并断言收到的预算是
10.0、作用域仍是空字典。

## 2026-11 — 禁止某个记号出现，会误伤合法的原因字段

### Context

#2014 的符号搜索在排除模式后仍然能找到 `processCommand` 和 `format`。
结果是 `success=true`、`completeness=incomplete`，`source_evidence.reason` 保持
`CONSTRAINED_INDEX_SCOPE`。语料检查把这个记号放进 `phrases_absent`，于是整段 JSON
里一出现它就算失败。这是检查写错了，不是搜索又坏了。

### Lessons learned

1. 短语缺失检查扫的是整段输出。一个合法的原因字段里带着这个词，检查就会红。
2. 要断言的是搜索成功、找到名字、完整度是 incomplete，以及没有 `source evidence unavailable`。
3. 产品测试已经允许这个 reason 留下。语料检查必须和那个行为一致。

### Required guardrail

`tests/unit/scripts/test_real_world_corpus.py` 的
`test_symbol_search_checks_expect_incomplete_scope` 锁定
`corpus/real_world/checks_commands.json` 里这两条检查的期望。
顶层完整度由 `scripts/real_world_corpus/evaluate.py` 比较。

## 2026-11 — blast_radius 的风险必须跟着已解析计数，不能跟着同名边

### Context

#798 修了 `function_impact`：`critical` 曾经落到 INFO，于是大扇入仍说 “Low risk change — proceed with edit”。`blast_radius` 当时没有风险等级，同一句被留在无等级回退里。#2003 在 spring-petclinic 的 `getLastName` 上再次出现：`mode=blast_radius` 顺着每条 `match: name_only` 边走，把无关的同名方法算进 `total_affected_functions`（104 个函数），`next_step` 仍是低风险。`nav callers` 对同一符号已经只认已解析调用方。

### Lessons learned

1. 爆炸半径和风险分只数已解析调用。同名匹配可以单独列出，不能进入 `total_affected_functions`，也不能单独支撑 “proceed with edit”。
2. `blast_radius` 必须和 `function_impact` 共用同一套分档。没有等级的回退会把任意计数读成低风险。
3. 只有同名匹配、没有任何已解析上下游时，风险应说未解析，而不是给出精确的 low。
4. 测试文件里的调用方可以留在爆炸半径里，但不能进入 fan_in 或 cross_file_callers。多函数请求要先收齐全部种子再累计风险，否则分数随 `function_names` 的顺序变化。未解析调用方列表与 `function_impact` 一样只发出有限的头部，完整数量单独给出。判断“未解析”时同样只看生产代码里的同名匹配：测试文件里的同名匹配只留在列表里，不能把等级翻成 unknown。

### Required guardrail

`tests/unit/test_codegraph_impact_tool.py` 的 `TestJavaGetterBlastRadius` 与 `TestBlastRadiusRiskBands` 钉住继承调用、无关同名桶、十二个已解析调用方的分档、测试调用方不计分、测试文件里的同名匹配不翻等级、种子顺序和未解析列表上限。分档在 `tree_sitter_analyzer/mcp/tools/codegraph_impact_tool.py` 的 `_score_impact_factors`，半径在同文件的 `_blast_radius_for_functions`。Java 裸调用绑定在 `tree_sitter_analyzer/cached_edge_resolution.py` 的 `_java_inherited_method`。

## 2026-11 — SDK 自己标的 isError 不是门面信封的 isError

### Context

#1976 给 MCP 1.x 的 `CallToolRequest` 包了一层，客户端写错调用时把 `isError` 设为真。
当时的测试在 MCP 1.17 上是绿的：未知动作和缺必填参数被 SDK 的 schema 校验直接拒绝，
SDK 自己写出 `Input validation error` 并设置 `isError`。PyPI v3.1.4 的实测走的是另一条路：
未知工具、未知动作、拼错的参数名都返回门面 JSON（`success: false`），`isError` 仍是 false。
MCP 2.x 适配器自己构造 `CallToolResult`，默认 `isError` 为 false，而且没有那层输入校验，
所以 1.x 包装根本不会运行。

### Lessons learned

1. 绿的 `isError` 测试如果只打在 SDK 校验句上，证明不了门面信封。要看客户端实际收到的结果。
2. 有两套服务适配器时，只包其中一套不等于产品行为。2.x 的 `tools/call` 要单独设 `isError`。
3. 判断客户端写错只能看失败信封的 `error` 字段。成功结果里的文件正文可能含有同样的词。

### Required guardrail

`tests/unit/mcp/test_mcp_layer_latency_1855.py` 的 `test_client_call_error_covers_unknown_action_and_bad_argument` 覆盖未知动作和拼错参数的失败信封，`test_mcp2_call_sets_is_error_for_client_mistakes` 覆盖 MCP 2.x 适配器。
判定在 `tree_sitter_analyzer/mcp/server_utils/tool_registration.py` 的 `_client_call_error`，2.x 接线在 `tree_sitter_analyzer/mcp/_sdk_compat.py` 的 `_call_content_is_client_error`。

## 2026-11 — 回执版本是采集身份，不是日后每次检查的身份

### Context

NO1-006B 回执把采集时的 uv 记成 `uv 0.12.3`。
`tests/contracts/test_collect_no1_006b_baseline.py` 里的
`test_receipt_binds_exact_collector_tool_lock_and_export` 把当前机器
`uv --version` 的前两段和回执做相等比较，再用当前 uv 重跑 `uv export`，
要求导出字节与回执哈希相同。uv 0.13.10 上的失败是
`['uv', '0.13.10'] == ['uv', '0.12.3']`。回执没有被改写。错的是假设：
产生那份回执的工具锁，被当成了以后每台机器都必须安装的同一版 uv。

### Lessons learned

1. 产生回执的路径必须钉死工具身份。事后核对回执的契约只要求不低于记录的发行号。
2. 锁文件哈希绑定记录提交里的 git blob。导出字节只在当前 uv 发行号与回执相同时重算。
3. `git show <commit>:<path>` 需要完整历史。文档写明不要 `--depth`，而不是把这些测试改成在浅克隆上通过。

### Required guardrail

`scripts/collect_no1_006b_baseline.py` 的 `verified_uv` 仍要求精确的 uv 版本和二进制哈希；同文件的 `uv_version_meets_floor` 是事后下限。
`tests/contracts/test_collect_no1_006b_baseline.py` 的 `test_uv_version_floor_accepts_newer_uv_and_rejects_older_uv` 钉住下限，`test_receipt_binds_exact_collector_tool_lock_and_export` 钉住锁文件 blob。
`tests/integration/docs/test_readme_structure.py` 的 `test_development_clone_requires_full_history` 钉住 README 里的完整克隆说明。

## 2026-11 — 先读机制，再谈缺失

### Context

第 82 轮我用 `--change-impact --change-impact-mode branch` 分析 PR #1939，量到「focused 命令 11,308 字符」，
立刻按「功能缺失」的框架提出：把它改成结构化批次 `focused_test_commands[]`，并试着在默认载荷里加两个
整数提示。为此被两条既有契约拒绝（默认键集固定、默认回复字节数钉死），当时我把它记成「契约挡了我」。

第 83 轮复测发现：11 KB 是**内部变量** `focused_command`（`join_verification_steps` 拼接后），
发射出的 `focused_test_command` 只有 **580 字符**（一条 `--verify-plan <token>`），批次本来就在
`verification_steps`（列表，15 条各约 1 KB）。

第 84 轮去读机制，发现更强的性质早已存在且有测试：
`verification_plan.attach_commands` 会把任一超长命令替换成 verify-plan token；编码失败时响应转为
`ERROR`、清空命令字段、**保留结构化步骤**——即客户端永远不会收到跑不动的命令。

### Lessons learned

1. **看到可疑数字，先查机制在哪，再谈缺什么。** 顺序是：实现代码 → 已有测试 → 文档；
   跳过这一步就会把一个「已经正确且有守卫」的东西当成缺口，并为它造冗余字段。
2. 被契约拒绝时，先假设**契约是对的**：它往往在描述一条我还没读到的设计（本例：默认载荷的字节预算）。
   拒绝是信息，不是障碍。
3. 「发射面」是唯一有意义的测量对象。内部中间变量、日志里的拼串、可见列表都可能不代表客户端收到的东西
   （本文件里已出现三次同类：可见列表、缓存语义、内部变量）。

### Required guardrail

先读后写的具体落点：`tree_sitter_analyzer/verification_plan.py` 的 `attach_commands`
（超长命令 → verify-plan token；失败 → `ERROR` 且保留步骤）与
`tests/unit/test_verification_plan.py` 的三条相关用例；
默认载荷的字节预算由 `tests/unit/mcp/test_impact_command_dedup.py`
（`test_realistic_diff_default_reply_size_is_pinned`）钉死，改载荷前必须先读它。
## 2026-11 — 为便利字段收费的是热路径预算

### Context

第 66 轮给 `callers` 加 `expires_when: {files, index_generation}`——一个纯便利字段（让 agent
不必重问就能判断能否复用）。实现时为了填 `index_generation`，每次回答都调用
`resolve_index_location()` 去解析索引位置。

我自己写了 4 条测试，全绿。CI 上三条**已有的**契约同时红了：

| 契约 | 实际 | 含义 |
|---|---|---|
| `test_warm_requests_probe_nothing` | `(0, 0, 8)` 而非 `(0, 0, 0)` | 热路径多 8 次文件系统探测 |
| `test_requests_racing_a_republish_never_mix_snapshots` | 非空 | 探测在重发布进行中读了索引状态 |
| `test_callers_after_noop_refresh_reuse_the_graph_and_answer_identically` | 两答案不同 | no-op 刷新后世代仍变，答案不再可重用 |

修法：从答案里**已经存在**的 `source_evidence.source_generation` 取值，不碰文件系统；
读不到就 `null`（诚实：agent 仍可依赖 `files`）。

2026-12-20 自测。在新 Python 进程中只加载 CLI 命令表，原入口就从 59 个实现模块导入了
63 个工具类。即使只查文本也会初始化无关的调用树和可视化工具。
反过来，原白名单中的 `ConstraintCheckTool` 没有对应类绑定，单比名称集合发现不了。

### Lessons learned

1. **行为测试证明功能存在，不变量测试证明它没在别处收税。** 只写前者，就会像这次一样：
   字段正确、测试全绿、热路径悄悄多付 8 次 syscall。
2. 加一个「便利字段」前先问：它的数据从哪来？如果答案是「再查一次」，那它就不是便利，
   而是把成本转移到了每一次调用。
3. `null` 往往比「查一次填上」更尊重调用方——但 `null` 必须伴随**更弱的承诺**。
   修订（PR #1939 review）：本条原文说「作用域里已经有 `files` 可依赖」，这是错的：
   `files` 只是答案的输入，其他任何文件里新增一处调用都会让答案失效。世代为 `null`
   时答案就**不能**免问复用（`reusable_without_reask: false`）。省掉一次探测可以，
   但不能把省下的证据当成还在。

4. 注册表只保留模块路径和类名。默认值从轻量模块读取，按需解析选中的类。
   既要检查冷进程没有导入无关工具，又要逐一解析注册项，不能只检查字符串。

### Required guardrail

`tree_sitter_analyzer/mcp/tools/callers_agent_fields.py` 的 `expires_when()` 只读响应内已有字段（`source_evidence` 的 `source_generation`），
由 `tests/unit/mcp/tools/test_callers_reason_evidence.py` 固定失败路径（证据里没有世代 → `null`），
`tests/unit/mcp/tools/test_callers_agent_fields_trust.py` 固定「世代为 `null` → `reusable_without_reask: false`」，
并由既有的 `tests/integration/test_resident_handle.py::test_warm_requests_probe_nothing`
与 `tests/integration/test_resident_snapshot_memo.py::test_requests_racing_a_republish_never_mix_snapshots`
守住「热路径零探测」这条预算。

`tests/unit/cli/test_mcp_commands.py` 在新进程中验证命令表和文本搜索的导入边界，
并验证所有允许的类均能解析、未知名称仍被拒绝、替换的工具类优先。

## 2026-11 — 门禁看不见自己要看的输入

### Context

为了防住「文档承诺了不存在的 CLI 旗标」（第 67 轮手工发现 `--since`、`--cost`），我写了
`tests/contracts/test_documented_cli_flags_exist.py`：抽取面向 agent 文档里反引号片段中的
`--flag`，与真实 argparse 的旗标集合比对。写完立刻通过。

然后我按仓库惯例**故意注入一个幽灵旗标**（`` `tsa --definitely-not-a-flag` ``）验证它会红——
结果**仍然是 2 passed**。原因：我用了全文 `re.findall(r"`([^`]+)`", text)` 配对反引号，
当文件里反引号总数为奇数时，整体配对错位，**文件末尾的片段被整个漏掉**。

改成逐行配对后，契约立刻爆出 5 个**真实存在**的幽灵/误标旗标：
`--output-file`（cli.md 把 MCP 参数写成了 CLI 旗标）、`--check`（其实是 `git diff --check`）、
`--diff-snapshot-id`（文档本身在说它**不存在**）、`--index` / `--project`
（属于另一个脚本 `callers_scip_manifest` 的参数）。修完文档、并把检查范围限定为
「主 CLI 的调用片段」（`tsa …` / `python -m tree_sitter_analyzer …`，且不含其他工具名）后，
注入探针才如期变红。

### Lessons learned

1. **新写的门禁必须先证明它会红**：注入一个必然违规的样例，看它是否真的失败。只看到绿色
   说明不了任何事——它可能根本没读到输入。
2. 全文正则配对标点（反引号、括号、引号）在奇数个时整体错位；**逐行或逐块**处理更稳。
3. 契约的**范围要和它声称的一致**：一条「文档旗标必须存在」的检查，必须排除其他工具的旗标
   （git/pytest/ruff/uv/npx）和非主 CLI 脚本的参数，否则只能靠巨大白名单维持绿色，那就没意义。

### Required guardrail

`tests/contracts/test_documented_cli_flags_exist.py`：
`_documented_flags()` 逐行配对反引号，`_is_main_cli_claim()` 只接受主 CLI 调用片段，
`DOCUMENTED_NON_FLAGS` 仅登记「文档明确说明不存在」的反例（另有
`test_the_non_flag_allowlist_stays_honest` 防止白名单变成藏污纳垢处）。
验证方式固定为一条命令：注入 `` `tsa --definitely-not-a-flag` `` 该测试必须变红。
## 2026-11 — 生成的文档不在快速门里，漂移就只能等 CI

### Context

给 UQL schema 加 `if_none_match` 后，`docs/api/facade-actions.md` 少了一格。
本地 `uv run pytest -q` 报 **2280 passed**，CI 上四个测试矩阵 job 同时红在
`test_facade_actions_doc_matches_generator`——因为 `pytest.ini` 的 quick-gate
`testpaths` 是显式清单，**没有包含 `tests/unit/docs`**（26 个测试，1.05 秒），
于是"生成物是否与生成器一致"这件 1 秒能查的事，要等 6 分钟后的 CI 才发现。

修复：`pytest.ini` 与 `tests/contracts/test_pytest_runtime_contract.py` 同时加入
`tests/unit/docs`；quick gate 从 2280 变 2306 passed，总时长 36.5 秒（仍远低于 5 分钟上限）。

### Lessons learned

1. `testpaths` 是**选择性**清单：新目录不会自动进快速门，只有被显式加入才跑。
   判断"本地跑过就等于没事"之前，先确认那条测试真的在收集范围里。
2. 生成物一致性测试属于最便宜的一类门禁（1 秒），必须放在最快的循环里，
   否则它总是在最贵的地方（CI 矩阵）被发现。
3. 手改 schema 之后要问：有没有派生产物？（表格、skill 副本、README 计数）

### Follow-up (same class, found by sweeping for it)

同一类"1 秒能查却只在全面套件里跑"的检查还有两处，已一并并入快速门：

- `tests/benchmarks/claims`（37 个里 32 个通过、5 个 skip，1.5 秒）：**已发布数字**
  （README 计数、性能声明）的可执行不变量——CLAUDE.md §11 要求"任何 cost 声明必须有
  可执行不变量"，但如果它只在全面套件跑，声明烂掉时没人会在意那个时间差；
- `tests/integration/docs`（文档链接与结构，亚秒级）：坏链接同样属于"生成/编辑后立刻能查"。

快速门：2306 → **2343 passed / 33 skipped，33.6 秒**（上限 5 分钟）。

### Required guardrail

`pytest.ini` 的 `testpaths` 现包含 `tests/unit/docs`、`tests/benchmarks/claims`、
`tests/integration/docs`，三者在 `DEFAULT_QUICK_TESTPATHS`
（`tests/contracts/test_pytest_runtime_contract.py`）中同步钉死；
生成物漂移、已发布数字漂移、坏文档链接都在本地 40 秒内被发现。
## 2026-11 — 局部重跑会打碎带 attempt 的 artifact 交接

### Context

PR #1939 的 CI 里 `Native macos Python 3.10` 报
`Unable to download artifact(s): Artifact not found for name: native-build-<run_id>-2-<sha>`，
而同一次 run 的 artifact 列表里 `native-macos-<run_id>-2-<sha>` 明明存在且未过期，
`Build candidate wheel once` / `Native linux` / `Native windows` 全部成功。

根因：`.github/workflows/native-install-qualification.yml` 的 artifact 名带
`${{ github.run_attempt }}`。我先用 `gh run rerun --failed` 只重跑了失败 job，于是
**上游 build 仍是 attempt 1 的产物，下游消费者却按 attempt 2 去取**——名字必然对不上。
之后改成全量 `gh run rerun`（所有 job 在同一 attempt 内重启），同一 commit 立刻
`conclusion: success`，只剩一个按设计 skip 的 job。

### Lessons learned

1. artifact 名里带 `run_attempt` 时，**只重跑失败 job 是不安全操作**：上游不重跑就没有新
   attempt 的产物。要么全量重跑，要么把 attempt 从名字里去掉。
2. 看到 `Artifact not found` 先对照同 run 的 artifact 列表：名字差一个数字（attempt）和
   真的没有产物是两种完全不同的故障。
3. 修 CI 之前先确认「我的操作是否制造了这个状态」——这次红灯一半是我 rerun 造成的。

### Required guardrail

`.github/workflows/native-install-qualification.yml` 与
`.github/workflows/reusable-native-qualification-attestation.yml` 目前都用
`native-build-${{ github.run_id }}-${{ github.run_attempt }}-${{ github.sha }}` 命名；
改法是把 `run_attempt` 从名字里去掉并在 upload 时 `overwrite: true`，或让消费者解析最新 attempt。
在改之前，操作规范是**全量重跑**：`gh run rerun <run-id>`（不带 `--failed`）。
## 2026-11 — 可见列表不是选择结果

### Context

dogfood 记录过一条 P1-4：「change-impact 的测试选择漏掉 4 个直接引用改动模块的测试文件」。
依据是 `--change-impact` 响应里的 `tests_to_run` 列表与 `grep` 结果比对。后续三轮都在这个前提下
做补救（文本引用通道、证据分级、20 个样本的精度抽样）。

第 49 轮把 diff 与 scope 两种模式都加上 `--change-impact-include-details` 再对比，发现两者
选择完全一致：43 个选中、30 个可见、**13 个被显示上限截断**，而那 3 个「漏掉」的文件就在
选中集合里；响应早已用 `tests_to_run_omitted_count: 13` 标注了截断。原始测量把「可见列表」
当成了「选择结果」，于是把显示截断误判成召回缺陷。

### Lessons learned

1. 断言「X 漏了 Y」之前，先确认自己读到的是完整集合还是展示投影；响应里带 `*_omitted_count`
   时，它就是「还有更多」的强提示。
   同类第二例（2026-11-10，第 82→83 轮）：我把 `change-impact` 的 focused 命令量成 11,308 字符并据此
   提案「改成结构化批次」；复测发现**发射出的** `focused_test_command` 只有 580 字符（一条
   `--verify-plan <token>`），11 KB 存在于 `verification_steps` 这个**列表**里（15 条、各约 1 KB）。
   我量的是内部拼接变量 `focused_command`，不是客户端收到的字段。同一类错误、不同的面：
   **测量必须对准发射面。**
2. 一个前提如果连续几轮都在「补救」而不是「验证」，说明它本身该被重新测量，而不是继续加码。
3. 撤回一个错误结论要写在它最初被发布的地方（这里是 dogfood 报告的测试选择小节），
   否则后来者只会看到补救代码、看不到被推翻的前提。

### Required guardrail

选择性对比必须用 `--change-impact-include-details`：`tests/unit/mcp` 下的 change-impact 测试在
默认响应上断言行为，`tests_to_run_omitted_count` 随响应返回，`docs/CODEMAPS/cli.md` 的任务表
说明 `--change-impact-include-details` 才恢复完整列表。
## 2026-11 — 自愈契约不能被「输入没变」的捷径绕过

### Context

dogfood 2026-11-09 想把 no-op 索引从 7.3 s 降到 2.6 s：当 `changed == 0` 且
`ast_resolve_state` 指纹等于当前索引状态时跳过回填。实测确实降到了 2.6–3.2 s，
但两个既有契约测试立刻变红：`test_fully_cached_missing_marker_reruns_every_backfill`
和 `test_fully_cached_failed_retry_keeps_marker_clear`（PR #1253）。根因是本仓库
`call_graph_built()` 恒为 `False`（缺 optional grammar），「缓存命中仍重跑回填」正是
恢复 marker 的自愈路径。同一轮里我还把一个新读加进了答案路径并用 `except Exception`
吞掉 `ReadInterrupted`，于是「被中断的读」也能给出 `complete`——被 #1873 的集成测试
抓出。

### Lessons learned

1. 性能捷径要先问「它绕过的规则是谁的防线」；被两个契约测试否决时，先读它们的注释，
   不要修改测试来迁就优化。
2. 在答案路径上新增读时，必须让 `ReadInterrupted` 传播（或走已构建的图），否则
   「没读到」会被当成「没有行」，重新引入 #1873 的假 `complete`。
3. 跨 OS 的 staleness 判定不能依赖 mtime 相等：Windows 的粒度会让「仅 mtime 不同」
   走到摘要比对，夹具里的假 `content_hash` 就会把答案误判成相反档位。
4. 定量声明（CLI flag 数）有扫描器看守；加 flag 必须同提交内改 codemap、四份 README、
   claim scanner 与 claim 测试，否则 CI 在四个平台一起红。

### Required guardrail

`tests/integration/test_callers_read_interrupt_1873.py` 覆盖「任一语句被中断都不得
`complete`」；`tests/unit/test_call_graph_built_signal.py` 用真实 `file_content_hash`
固定跨平台 staleness；`tests/unit/test_claim_registry.py` 与
`benchmarks/codegraph_compare/readme_claim_scanner.py` 把 CLI 计数钉在运行时真值上；
`scripts/check_patch_coverage.py` 强制新增行有覆盖。

## 2026-09 — A green suite can still retain request-owned resources

### Context

Issue #1402 的一次完整 macOS 验证全部通过，但 `gw1` 在测试边界仍持有 329 个
文件描述符，其中包括 78 个 `routes.db`、78 个 `routes.db-wal` 和 69 个
`routes.db-shm`；随后一次垃圾回收把描述符数从 328 降到 19。实现检查发现
`RouteCache` 没有关闭接口，`RouteDetectorTool` 切换项目根时也只是丢弃旧对象。
测试结果为绿色，只能证明垃圾回收在低文件描述符用例运行前恰好发生，不能证明
连接所有权正确。

2026-12-20 自测。在 TSA 仓库上运行一次有索引的 MCP 会话，连续查符号和调用者各三次。
6 次请求都返回成功，标准错误却有两条来自 `CachedCallGraph.__del__` 的异常。
认证缓存的连接归快照所有，适配器清理时仍要求快照存活，分别触发了
`INDEX_SNAPSHOT_DEADLINE` 和 `INDEX_SNAPSHOT_CLOSED`。

### Lessons learned

1. 持有 SQLite、文件或线程句柄的对象必须提供幂等的显式关闭接口；垃圾回收不是生命周期协议。
2. 使用线程局部连接时，关闭动作必须覆盖所有曾经创建连接的线程，并让后续访问按新代次惰性重建。
3. 长生命周期工具在项目根切换时必须先释放旧项目资源；一次性采集器要在成功和异常路径都关闭请求拥有的对象。
4. 全套测试通过不能抵消资源高水位证据；应同时验证旧句柄已经不可用，而不只验证返回值。

5. 借用连接的适配器在关闭时不访问所有者。无论所有者仍有效、已过期或已关闭，
   重复清理都应安全，实际读操作仍须检查生命周期。

### Required guardrail

`tests/unit/test_route_detector_cache.py` 验证当前线程和工作线程的连接都会被关闭，
并验证项目根切换立即释放旧缓存；`tests/unit/test_codegraph_metrics_tool.py` 验证
一次性路由指标采集在成功和异常路径都调用关闭接口。

`tests/unit/test_index_snapshot.py` 的 `test_borrowed_graph_cache_cleanup` 在过期和已关闭
两种状态下重复释放调用图，再验证缓存拒绝读取。真实 MCP 复测还要检查标准错误。

## 2026-09 — A gate must observe every route around the invariant

### Context

The dogfood claim `test_full_index_uses_one_filesystem_walk_for_all_index_phases`
failed after candidate discovery moved from `cache.indexer._walk_source_files`
to the certified candidate walker. The first repair changed the mock to the new
facade alias and restored 38 passing claim tests, but it still observed only the
expected initial walk. If either the AST or incremental phase stopped accepting
the shared snapshot, that phase could perform an extra walk through its own
imported alias while the test still counted exactly one facade call.
The repaired assertion then remained outside every pull-request gate because its
module carried both `benchmark` and `full_language`, while dogfood selected
`claims_benchmark and not full_language` and the coverage axis selected
`not benchmark`.

### Lessons learned

1. **Counting the intended route does not exclude hidden fallback routes.** A
   one-call assertion proves that the primary entry point ran once; it does not
   prove that another alias did not repeat the same I/O.
2. **Patch where each consumer resolves the symbol.** Python imports bind local
   aliases, and the AST runner additionally rebinds orchestration code to the
   indexer facade globals. A probe on the defining module alone cannot see those
   calls.
3. **A performance invariant needs positive and negative evidence.** The test
   must count the one authorized discovery and fail immediately if either phase
   invokes a candidate-less fallback walker.
4. **A guard outside CI is documentation, not enforcement.** Put a fast
   correctness invariant in the ordinary unit boundary even when the defect was
   first noticed through a benchmark claim.

### Required guardrail

`tests/unit/test_codegraph_full_index_tool.py` wraps the authorized
candidate walker exported by `tree_sitter_analyzer/mcp/tools/full_index_tool.py`
and installs failing probes on the AST and incremental fallback aliases. The same
test requires one primary walk, zero fallback walks, and the exact two-file
discovery and processing totals.

## 2026-09 — CI contracts must measure policy at the right granularity

### Context

A Dependabot pull request correctly moved `actions/upload-artifact` from major
version 6 to 7, but a diagnostics behavior test required the incidental literal
`v7.0.1` and rejected Dependabot's `v7` selector. A Windows CI replay-policy
test exceeded its per-test budget because the marker-policy check resolved the
same parent directory once for every one of 1,000 sibling test targets; the
original observation did not preserve enough runner metadata for a reproducible
latency claim, so this record remains qualitative. The first focused
qualification for the cache fix omitted the existing verification-command
contract. PR #1489 Windows job `104322614714` then ran
`uv run pytest tests/unit/mcp/test_verification_command.py -q --reruns 0
--tb=long` on Microsoft Windows Server 2025, Python 3.11.15, and reported both
resolution-exception parameters failing within its 42-case file run because the
synthetic failure hook still targeted the leaf resolution removed by the
optimization, rather than the parent resolution the new algorithm requires.

### Lessons learned

1. A behavior test should assert the action identity and supported major
   version it relies on; patch-selector policy belongs in a dedicated policy
   contract when the repository actually requires it.
2. Collection validation must cache work by the property being validated. The
   pytest selection policy belongs to a target's parent directories, so sibling
   files must share one resolution and configuration walk.
3. Performance fixes must retain boundary checks. Caching the resolved parent
   preserves traversal and symlink containment checks while removing duplicate
   filesystem calls.
4. A focused set derived only from changed-file suggestions can miss callers
   whose contracts depend on an internal operation. Search the changed symbol's
   direct tests and include their existing contract file in qualification.
5. Directory enumeration is not a bounded substitute for repeated target
   resolution: it retains unrelated siblings and can disagree with the host
   filesystem's case semantics. Cache the shared parent, then query only each
   requested leaf through filesystem-aware operations.

### Required guardrail

`tests/unit/test_classify_windows_pytest_failure.py` checks the diagnostics
action at its compatibility boundary, and
`tests/unit/test_verification_plan.py` requires 1,000 sibling targets to resolve
their shared parent only once while retaining replay-policy invalidation.
`tests/unit/mcp/test_verification_command.py` injects both supported resolution
exceptions at the required parent-resolution boundary and verifies fail-closed
command generation. `tests/unit/test_verification_plan.py` also forbids sibling
enumeration and exercises native Windows case-insensitive directory lookup.

## 2026-08 — Remove the legacy compact wire format

### Context

A pull request proposed switching the MCP default from the legacy compact wire
format to JSON. The first review rejected that change because repository
instructions still described the compact format as a user-locked default. A
later user decision explicitly changed the direction: remove that format
completely and use JSON everywhere.

### Lessons learned

1. **Closing a pull request is not completing a migration.** The rejected PR
   was only a partial implementation. README files, CLI schemas, MCP defaults,
   compatibility tests, examples, workflow lists, and codemaps still formed a
   second contract. Completion requires a repository-wide search and a runtime
   verification pass.
2. **Repository instructions are part of the product contract.** A locked
   design note in `CLAUDE.md` contradicted the new user decision. When the
   decision changes, update the instruction, implementation, tests, and docs
   together; leaving the old rule makes future agents undo the migration.
3. **Do not hide an absent implementation behind compatibility shims.** A
   pass-through function that still has the old format's name or schema keeps
   stale API surface alive. Removing the encoder also requires removing its
   flags, enum values, response fields, fixtures, and tests.
4. **CI failures must be separated from feature changes.** The dependency and
   Actions PRs exposed pre-existing flaky benchmark and Python-version contract
   failures. Those were fixed in a separate `fix/ci-runtime-contracts` change
   before re-evaluating the dependency work, rather than masking failures in
   Dependabot branches.
5. **Verify the layer users actually call.** Contract tests that only exercise
   inner tools missed envelope duplication and default drift. MCP boundary
   behavior and CLI behavior need direct JSON assertions.

### Required guardrail

For future format migrations, the definition of done is: no active source,
configuration, schema, test, example, codemap, or README references the removed
format; all MCP and CLI defaults agree; focused tests pass; and a final
case-insensitive repository search is reviewed. The codemap half of that search
is already executable as `scripts/codemap-sync-check.sh`, whose surface set is
described in `AGENTS.md`. Historical changelog and postmortem entries may remain
only when clearly marked as historical.

## 2026-09 — A changed tool schema has a generated projection

### Context

Adding one parameter (`limit`) to `codegraph_navigate` failed all four CI test
axes with `docs/api/facade-actions.md has drifted from the facade registry /
inner tool schemas`. The local command set used before pushing covered
`tests/unit/mcp` and `tests/governance` but not `tests/unit/docs/`, so the
drift was invisible until CI.

### Lessons learned

1. **Some docs are built from the code, not written beside it.** Tool schemas,
   the facade registry, the CLI parser, and the language plugins each project
   into a generated file. A change to the source half is incomplete until the
   generated half is regenerated in the same commit.
2. **A focused local check is only as good as its file set.** "The tests I ran
   passed" says nothing about the gates whose directories were not in the set.
   Choose the set from the surface touched, not from the directory that felt
   related.
3. **The gate message is the instruction.** This one names the exact command to
   run. Reading the CI failure line is cheaper than guessing at a fix.

### Required guardrail

After any change to a tool schema, the tool registry, or the CLI parser, run
`python scripts/generate_facade_actions_doc.py` and include `tests/unit/docs/`
in the focused pre-push set. The drift contract is
`tests/unit/docs/test_facade_actions_doc_drift.py`.

## 2026-09 — Patch coverage marks the claim that is not proven

### Context

`codecov/patch` failed a pull request with 14 uncovered lines. The lines were
not incidental: the change claimed to make two discovery paths honor
`.gitignore`, and the uncovered half was the indexer path — the one the linked
bug was actually about. Nothing in the suite exercised that path's new
behavior, so the fix was unverified where it mattered.

### Lessons learned

1. **Read the uncovered lines before writing tests for them.** A patch-coverage
   miss is a question about coverage; the answer is often about correctness. On
   this change the miss identified a claim the PR could not support.
2. **Do not add a test that merely executes a line.** A test written to color a
   line proves nothing about the behavior the line implements. The two modules
   here reached full coverage only once the tests asserted the rule matcher's
   contract and each path's pruning, skipping, and retention behavior.
3. **Prove the tests bite.** Temporarily neutralizing the change and confirming
   the new tests fail is what separates a regression test from decoration. Here
   13 tests failed against the pre-fix matcher.

### Required guardrail

Run the local patch gate from `AGENTS.md` before pushing, and treat each
reported miss as a question about the change rather than about the test file.
`tests/unit/test_index_ignore_rules.py` is the worked example.

## 2026-09 — A process-wide enumeration is not a product surface

### Context

A reachability gate enumerated `BaseMCPTool.__subclasses__()`. That call is
process-wide, so it also collected every test double whose module happened to be
imported — `_FakeInner`, `_StubTool`, and the probes in `test_facade_tool`. The
same tree yielded 87 classes in isolation and 98 under a full parallel run, and
the count depended on how xdist distributed work. The gate's author pinned exact
counts, hit CI variance, and reverted to `assert len(classes) > 20`, which the
weak-assertion ratchet then rejected.

### Lessons learned

1. **Scope an enumeration to a declared source, not to the interpreter.** The
   fix is to keep only classes the tool modules define at module level, so the
   answer describes the product rather than the process.
2. **Cross-check a dynamic walk against a static read of the same source.** Set
   equality against an AST scan of the declared surface is stronger than any
   size bound: it names the missing entry, the extra entry, and the fact that
   the two halves disagree.
3. **A lower bound hides exactly the failures the gate exists to catch.** `> 20`
   passes while the walk collapses to a quarter of its real size. When a count
   genuinely must change, pin it and say so in the message.

### Required guardrail

`tests/unit/mcp/test_registered_surface_reachability.py` compares the import
walk against `_declared_tool_class_names()`, and
`tests/governance/test_tool_validation_contract.py` pins its own survey count
so a walk that stops matching fails rather than passing vacuously.

## 2026-09 — Latency without its cache state is not a number

### Context

`health action=project` was reported at 49.1 s in a public issue comment. A
profiler run of the same call returned 5.2 s. Re-measuring gave 48.8 s with
`.ast-cache/health_scores.db` removed and 4.5 s with it warm. The number was
real but incomplete: it described a cold run and was presented as the steady
cost. The same issue's older 202,470 ms figure carried no cache state either,
and was probably the same shape of measurement.

2026-12-20 自测。在 TSA 自身的 Linux 工作树中只改一行 Markdown，CLI 请求默认变更摘要。
无索引的剖析显示它为一条 `git diff --check` 建议扫描了 2988 个源码文件；
建好索引后同一请求仍处理 228866 条调用边。这两项是不同缓存状态下的工作量，不是耗时。

2026-12-21 自测。Linux x86_64、Python 3.12、Elasticsearch 12601b3c 的 29,908 个已索引文件。
常驻工具查询 IndicesService.createShard 的复核曾用一次慢批次就切换到线程池，
12 次热查询中位数仍有 580 毫秒，单次调度停顿足以影响其余文件。

### Lessons learned

1. **State the cache state with any latency claim.** Cold and warm differ by an
   order of magnitude here, and they describe different user situations — a
   fresh checkout, a CI run, and a new agent session all start cold.
2. **A first measurement is a hypothesis.** Profiling before publishing is what
   caught this; the instrumented run disagreed with the reported figure.
3. **Correct the public record.** The correction was posted as a reply on the
   same issue, and the title changed to the part that is still true, because a
   stale issue title keeps misinforming readers who never open the comments.

4. 在选择计算策略前先区分摘要与完整报告、纯文档与混合改动。限定为纯文档的工作区
   摘要可跳过两张图，必须明示跳过，仍保留热度、约束、范围与决策日志检查。
5. 大批量文件复核应区分偶发停顿与持续慢读取。只改变调度，保留本次每个文件的实际读取。

### Required guardrail

The Measurement And Claim Rules in `AGENTS.md` require the cache/index state,
the machine, and the corpus with every published figure, and require cold and
warm numbers to be reported as a pair.

`tests/unit/mcp/test_change_impact_tool_execute_and_mapping.py` 直接检查纯文档摘要不加载
依赖图或调用图。混合改动、运行时文本配置和完整报告仍须执行原路径。

用 `tests/unit/test_codegraph_callees_tool.py` 的模拟时钟检查快慢切换和逐路径读取次数。

## 2026-09 — A per-item guard does not guard a collection

### Context

`MAX_TOTAL_DEFINITION_LINES = 160` was intended to bound the total source lines
inlined into one `nav action=navigate` response. The consuming loop called a
helper that opened with `budget = [MAX_TOTAL_DEFINITION_LINES]` once per
definition, so a 50-definition navigation rebuilt the budget 50 times and
inlined 50 full bodies: 38,720 characters. The constant was unreachable code.
The sibling tiers did not have the defect — they build one budget and pass it
down the list — which is what made the full tier's shape easy to miss.

### Lessons learned

1. **A budget must be created once per response and passed down.** If a helper
   constructs the budget itself, calling it in a loop silently multiplies the
   cap by the number of items.
2. **Compare parallel tiers before trusting one.** Three tiers implement the
   same idea; two shared their budget and one did not. Unexplained asymmetry
   between parallel values is a defect signal, not a style difference.
3. **Assert the cap binds across the list, not per item.** The test that proves
   it feeds a list of over-capacity records and asserts the summed lines stay
   under the shared total — a per-item assertion passes while the collection is
   unbounded.

### Required guardrail

`tests/unit/mcp/tools/test_symbol_body_inline.py` asserts the shared budget
binds across a list, that the budget is per call rather than per process, and
that records past the cap keep their coordinates.

## 2026-09 — A declared precondition that is never invoked

### Context

`SymbolLineageTool` declared `validate_arguments` with a `"symbol is required"`
message and never called it; `execute` read `arguments["symbol"]` directly. The
tool therefore answered a missing symbol with `KeyError: 'symbol'` instead of
the message written for that case — and answered the documented `function_name`
alias the same way. `CodePatternsTool` had the identical shape for `file_path`.
`wrap_execute_with_strict_params` checks the declared schema, not this method,
so invoking the guard is the tool's own responsibility.

### Lessons learned

1. **A declared contract that nothing calls is not a contract.** Declaring
   `validate_arguments` reads like protection; only the call site makes it one.
2. **Prefer a gate over a sweep.** Hand-checking found 19 tool classes declaring
   the method without calling it, of which only two subscript a parameter their
   own guard describes. Deriving that set from the AST covers tools added later;
   a fixed list of the two would not.
3. **Make the gate prove it can fail.** The contract test asserts its own survey
   count, and a probe pins that the analysis rejects the exact source shape it
   was written for.

### Required guardrail

`tests/governance/test_tool_validation_contract.py` derives the unguarded set
from `tree_sitter_analyzer/mcp/tools/*.py` and fails on any tool that reads a
parameter its own `validate_arguments` guards without invoking it.

## 2026-09 — Assert the surface, not the source

### Context

Auditing the expensive-route cost warning, I read
`tree_sitter_analyzer/mcp/tools/project_health_tool.py` and found that the
description already carried "SLOW: scans every source file. Budget ~30s on <200
files, ~90s on <1k, ~4min on <3k", and that the response already carried
`agent_summary.budget_seconds`. I drafted a correction to my own earlier
statement, saying the requirement was already met and the issue was stale.

It was not. The health **facade** replaces that inner tool in the tool
definition, the inner tools are not separately registered, and the measured
client-visible surface was:

```
health.get_tool_definition()["description"]   279 chars, 'SLOW' -> False
health.full_description()  (action=help)     3347 chars, 'SLOW' -> False
```

A caller could not read the warning anywhere. The issue was right and the
correction would have been wrong.

The same session produced the same shape twice more: quoting `health
action=project` at 49.1 s when that was the cold run, and filing #1475 against
caller misattribution that four re-measurements disproved and a stale scratch
index explained.

### Lessons learned

1. **Read the surface the caller reaches, not the file that looks relevant.**
   For an MCP tool that is `get_tool_definition()`, what `tools/list` returns —
   not the inner class the facade wraps, and not the module the feature lives
   in. A capability that exists but is not on a reachable surface does not
   exist for its user.
2. **A document is not evidence about the system.** An issue body, a previous
   note, and a docstring each describe the system at the time they were
   written. Reproduce the claim from the running code before repeating it, and
   before contradicting it.
3. **A near-miss is worth recording.** The wrong correction was caught only
   because the facade was checked last. Nothing failed; the record exists
   because the cost of the same mistake landing is a public retraction.

### Required guardrail

`tests/unit/mcp/tools/test_facade_cost_surface.py` states its expectations
against `get_tool_definition()` and `full_description()` — the two surfaces a
client can actually read — rather than against the inner tools that produce the
text. The Measurement And Claim Rules in `AGENTS.md` carry the measurement half:
name the state, the machine, and the corpus before publishing a number.

## 2026-09 — A best-effort catch turns a contract break into silence

### Context

Hoisting the per-repo git probes out of the per-file path changed two
signatures: `calculate_git_hotspot` gained a keyword-only `context`, and
`score_git_hotspot` gained a second parameter. Eight tests in
`tests/unit/test_health_scorer.py` double those functions, and the doubles kept
the old signatures.

Four failed loudly. One, `def query(*args)`, failed **silently**: it accepts no
keyword arguments, so `calculate_git_hotspot(..., context=ctx)` raised
`TypeError`, which `score_git_hotspot`'s `except Exception: return None` turned
into a `None` hotspot score. The test still failed, but through an assertion
about cancellation that never fired — I spent a long detour reading pool
scheduling before tracing the call and finding that the double was never
invoked at all.

The catch is correct in production: a git failure must not fail a health scan.
The problem is that it also covers the programming errors that look identical
from inside it.

### Lessons learned

1. **"Best effort" and "cannot fail" are different claims.** A catch around an
   external dependency is justified; a catch that also absorbs `TypeError` from
   a caller's own signature is a defect detector that has been disabled.
2. **When a test fails at a place that cannot explain the failure, check that
   the subject was reached at all.** The assertion that failed was about
   worker scheduling; the cause was that the function under test never ran.
   Instrumenting the entry point — one print — settled in a minute what
   reasoning about thread timing had not.
3. **A silent `None` is worse than an exception here.** The scan reported a
   `git_hotspot` dimension as unavailable rather than wrong, which reads as a
   property of the repository rather than of the code.

### Required guardrail

Doubles for a helper that participates in a best-effort catch must accept the
helper's real signature, including keyword-only arguments; `**kwargs` in a
double hides the same class of drift the catch does. The tests that pin the
hoist are `tests/unit/test_health_git_context.py`, and the equivalence check
that the score is unchanged is its
`test_the_scan_still_scores_git_hotspot_inside_a_repository`.

## 2026-09 — 读前后相同不能证明中间读取可信

### Context

为 symbol search 添加索引后源码变化测试时，最初只比较请求前后的源码状态。若文件在正文读取
期间由 A 短暂变为 B，再恢复 A，两个检查都能通过，却可能把旧索引坐标和 B 的正文组合进响应。
后续测试又一度只钩住新安全读取 primitive；这能覆盖新实现，却不能证明旧 live reader 在修复前
确实会混读，因此不是同一条 RED 的可靠回放。

### Lessons learned

1. **读前与读后相等不排除 ABA。** 返回的字节必须来自与索引 record、期望 hash 相同的 owner
   capability，而不是再打开一次当前路径。
2. **新 seam 变绿不能证明旧缺陷被捕获。** 回归测试应保留旧 reader 的故障注入，并让它完成
   A→B→A；否则基线可能只是因为新 primitive 不存在或未调用而失败。
3. **降级结果需要正反两类 oracle。** 测试既要证明健康 owner 实际返回正文，也要证明后验认证
   失败前正文确实存在、失败后才被清除，避免从头 coordinate-only 的假绿。

### Required guardrail

`tests/unit/test_symbol_search_tool.py` 的 transient ABA、same-connection 与 post-read 测试分别固定
旧 reader 的 A→B→A 回放、所有搜索模式使用 owner connection，以及第二次 scope 认证失败前后
正文状态；`tests/unit/test_index_snapshot.py` 固定 owner 的平台支持面与请求级预算。

## 2026-09 — 最终异常断言不能证明修复分支被执行

### Context

认证查询的首个回归测试先删除 `ast_symbol_rows`，随后断言搜索抛出异常；但级联搜索在 exact
阶段就失败，FTS 方法也因测试缓存未启用 FTS 而走已有的线性路径。测试因此没有执行本次修改的
LIKE、fuzzy 或 FTS 异常传播分支，在旧实现上也可能通过。

### Lessons learned

1. **最终结果相同不等于覆盖故障点。** 回归测试必须把失败注入到修复处理的具体阶段，并允许
   之前的阶段正常完成。
2. **兼容路径与严格路径要在同一故障下对照。** 普通缓存返回空列表、认证适配器抛出异常的并列
   断言，才能证明行为差异来自严格模式。
3. **功能开关属于测试前提。** FTS 异常测试必须创建真实 FTS5 表并确认适配器选择 FTS 路径，
   不能让线性回退替代目标分支。
4. **每个认证适配器都必须显式选择严格语义。** 共用查询函数的默认值服务普通缓存；新增 owner
   适配器若遗漏严格参数，另一适配器的通过证据不能证明真实公共调用链也会传播异常。

### Required guardrail

`tests/unit/test_index_snapshot.py` 使用 SQLite authorizer 分别在 LIKE 与真实 FTS5 `bm25` 阶段
拒绝查询，并对照普通缓存和 `tree_sitter_analyzer/index_snapshot_query.py` 的认证适配器行为；
`tests/unit/test_symbol_search_conceptual_demotion.py` 通过真实 search facade 固定公共适配器的严格参数、
坐标降级与 FTS 特殊字符兼容边界。

## 2026-09 — 源码扫描不能证明公共边界行为

### Context

PR #1491 将 symbol search 的实现拆到 `_execute_search` 后，一个测试仍用
`inspect.getsource(execute)` 查找提示字符串，四个 CI 轴都失败。与此同时，三个 Windows
正文恢复测试暴露了另一条平台边界：认证读取无条件调用只支持 POSIX `dir_fd` 与
`O_NOFOLLOW` 的 reader，因此 Windows 健康索引也只能返回坐标。

### Lessons learned

1. **实现文本不是行为契约。** 重构可移动字符串而不改变输出；测试必须调用用户实际调用的
   `execute` 边界并精确断言响应。
2. **分支前提必须由 fixture 固定。** next step 测试要强制“有结果、未截断、无正文”，否则
   空结果或正文 deterrent 会绕过目标分支形成假绿。
3. **平台能力必须逐层闭合。** Windows 能捕获索引数据库并不代表它能认证工作区源码；恢复
   正文还需要同样防重解析点、固定身份、限额和 deadline 的原生读取能力。
4. **认证成本应跟实际返回的证据成正比。** 导航查询可复用进程内固定的数据库能力，并只对本次
   响应真正返回的源码逐文件校验索引摘要；每次查询重新复制数据库并四次扫描仓库既慢，也扩大
   了 deadline 与并发漂移的故障面。
5. **SQLite progress handler 只有一个槽位。** 内层 call-graph 探针若安装再清空自己的 handler，
   会无意删除外层请求的绝对 deadline；嵌套读取必须显式复用外层 handler 所有权。

### Required guardrail

`tests/unit/mcp/test_runtime_guidance_facade_names.py` 通过公开 `execute` 固定精确 facade 提示。
Windows 正文恢复现由 `tree_sitter_analyzer/index_snapshot_windows.py` 的原生只读句柄完成，并在
`tests/unit/test_index_snapshot_windows.py` 证明完整 File ID、重解析点拒绝、层级固定、预算、
deadline、读取后复核与清理契约。`tests/unit/test_index_snapshot.py` 还固定数据库能力复用、逐文件
摘要认证和外层 progress handler 所有权；`tests/unit/test_codegraph_navigate_tool.py`、
`tests/unit/test_codegraph_callees_tool.py` 与 `tests/unit/mcp/tools/test_call_path_enrich.py` 固定 SQLite
中断只降级正文而不击穿公开工具，并继续作为跨平台正文恢复资格门槛。原有
`tests/unit/test_callers_callees_tools.py` 的正文恢复测试保留同一资格证据。

## 2026-09 — 求值失败不是空结果

### Context

2026-09-14 核验已有 watcher、generation 路由和订阅是否构成可信反馈时，发现
实际运行路径在 Hyphae 求值器外捕获所有 `Exception` 并返回 `[]`；随后 delta
计算把临时缓存、解析或求值失败当作全部结果被删除，覆盖最后有效快照并更新时间。
原实现上的针对性回归测试得到 7 个失败、4 个通过：直接收集路径抛出异常，而真实
桥接路径的三类故障和缺少 `project_root` 都产生了伪删除推送。

### Lessons learned

1. **空集是业务结果，异常是运行状态。** 只有成功求值的空列表能证明真实删除；
   把异常转换为空列表会同时伪造通知并破坏恢复时的比较基线。
2. **“已有组件”不证明端到端语义。** watcher、版本路由和订阅各自存在，仍须从
   保存回调的真实入口注入故障，观察实际快照、节流时间和推送行为。
3. **故障隔离应放在单个工作单元边界。** 每个订阅对各自捕获普通异常，既保留其
   最后有效状态，也允许同轮其他健康订阅继续求值；不能用整轮捕获掩盖注册表缺陷。

### Required guardrail

`tests/unit/mcp/test_watch_push_bridge.py` 从真实 `make_on_sync_callback` 路径注入
缓存构造、选择器解析和 Evaluator 求值失败，并固定失败后相同结果不通知、
新结果产生 delta、成功空集产生删除以及缺少项目根不改写状态的契约。

## 2026-09 — 请求任务不是连接身份

### Context

2026-09-14 检查 Hyphae 订阅所有权时，原实现使用当前 asyncio task 的地址生成
`sub_id`，并在取不到 task 时回退到进程内共享字符串。同一真实 MCP 内存连接的
连续工具请求由不同 task 处理，因而得到不同 ID；两个连接若调用恰在同一 task，
又会得到相同 ID。原实现的针对性测试为 6 个失败、6 个通过，并复现了退订一个
selector 就提前删除整个连接传输状态的行为。

### Lessons learned

1. **请求执行单元不等于连接所有者。** task、线程或默认字符串都不能代替 SDK
   已提供的 `ServerSession`；所有权必须从真实请求上下文获得。
2. **发布订阅有初始化边界。** watcher 能看到 registry 条目之前，session、loop
   和间隔映射必须完整，否则同步观察者会把半初始化订阅当作死亡连接。
3. **退订要先验证调用者，再按剩余 selector 清理。** 外来句柄必须在写入前拒绝；
   只有最后一项或整会话退订才可移除连接级传输状态。

### Required guardrail

`tests/unit/mcp/test_hyphae_push_wiring.py` 使用 SDK `RequestContext` 和真实内存流，
固定同连接跨请求 task 的稳定 ID、连接隔离、发布顺序、所有权拒绝、部分与最终
清理及幂等行为；`tests/benchmarks/claims/test_reactive_push_e2e.py` 保证既有声明
夹具也遵守请求上下文契约。

## 2026-09 — 有连接身份不等于有运行所有权

### Context

2026-09-14 在 MCP SDK 1.17.0 的真实内存连接上扩展 reactive 生命周期测试时，
R0/R1a 基线只固定了 session 身份，遗漏 application、run、project epoch 和 selector
incarnation。两个相同 raw root 的应用会交叉求值，一个 run 关闭后仍留下订阅；旧结果
或完成回调也可能推进 replacement。另一个测试把过期 ticket 送到入口，入口直接 no-op，
却没有证明有效 owner 的真实 completion 路径执行过。

### Lessons learned

1. **资源相同不代表所有权相同。** application token、run owner、project epoch 和
   selector incarnation 必须共同参与有效性判断；相同 root 不能合并应用边界。
2. **启动状态仍携带清理责任。** watcher 已进入 starting 后不能按 stopped 处理；重绑
   项目时必须保留启动所有权，直到原 daemon 和 callback 被确切撤销或完成清理。
3. **入口拒绝只能证明失效路径。** 过期 ticket 在调度入口被丢弃不会执行 completion；
   有效路径测试必须使用合法 owner、真实 SDK session 和 `Event` barrier 观察发送完成。

### Required guardrail

`rfcs/0035-trusted-reactive-feedback.md` 固定 R1b 的 ticket 与清理顺序；
`tests/unit/mcp/test_hyphae_push_wiring.py` 固定 owner、epoch、incarnation 和有效发送路径，
`tests/unit/mcp/test_mcp_server.py` 固定两应用、两 run、重绑及应用退出边界，
`tests/unit/mcp/test_watch_push_bridge.py` 固定旧 callback 不污染 replacement。

## 2026-09 — A historical qualification claim needs a reproducible receipt

### Context

The roadmap repeated a historical report of 429 passing tests and labeled it
`LOCAL_GO`. The current workspace contains no reproducible selection command,
exact collected and executed nodeids, or durable receipt for that run. The
count may describe a run that happened, but it cannot reveal which semantics
were exercised and therefore cannot serve as a semantic baseline or
qualification evidence. The roadmap was corrected, and this lesson records the
same correction so a later agent does not promote the orphaned count again.

### Lessons learned

1. **A published historical count is not a trusted baseline by itself.** A
   qualification claim must carry enough identity to reproduce the same
   selection against the same source, not only a total and a status label.
2. **Exact nodeids define the tested semantics.** The selector command and the
   complete nodeid manifest, including parameter IDs, distinguish the intended
   suite from a similarly sized but different selection.
3. **Evidence must outlive the workspace.** A durable receipt must bind the
   source identity, selector, nodeids, and item results; a local terminal report
   or remembered total cannot be upgraded later.
4. **Correct the lesson with the roadmap.** When a published qualification
   statement is withdrawn or narrowed, update the reusable lesson in the same
   change so the stale claim does not return through future planning work.

### Required guardrail

Any qualification statement in `rfcs/ROADMAP-no1-agent-trust.md` must either
link a durable receipt that binds the exact source identity, reproducible
selector, exact nodeids, and item results, or explicitly state that it is not a
semantic baseline or qualification evidence. The synchronized correction lives
in `docs/AI_LESSONS.md`, and
`tests/contracts/test_agent_docs_contract.py` pins the exact lesson-entry count
and required structure.

## 2026-09 — 容量必须约束相关证据，而不是全局支持表

### Context

这些计数来自 `aimasteracc/tree-sitter-analyzer` 提交
`355f1657fa5618d5fbb67c7bc0ffc2af1792e28e`：在 macOS 26.6.2 arm64、Python 3.14.3
上，以仓库默认排除规则和语言插件建立全量项目索引，再用仓库的
`architectural-constraints.yml` 执行约束检查。该索引有 25,628 条 `ast_imports`，但约束
查询只有 10,823 条 SQL 候选边、211 个候选调用文件和 2,247 条相关导入。原求值器先把
整个导入表物化，再检查调用边，因此固定的
10,000 项响应容量在读取无关证据时耗尽，真实 `--check-constraints` 以
`CONSTRAINT_EVALUATION_CAPACITY` 失败。首次修复把容量移到近似 SQL 候选上，又暴露了
无字面前缀 glob、重复边与缺少导入表三条边界。

2026-12-20 自测。在已建立索引的 TSA 仓库中用新 CLI 进程查找 `search_text_bounded`，返回
1 个函数和 3 条导入。性能剖析发现，缺失结束行的 3 条导入分别触发一次
`_build_def_index_scan`，把整条导入语句当作函数名，扫描了三遍全库符号 JSON。

### Lessons learned

1. **容量边界必须跟用户请求的相关集合对齐。** 全局支持表可以很大；只有通过规则 glob、
   scope 和 exception 的调用方及其导入行才应消耗本次求值的物化容量。
2. **SQL 预过滤不是精确资格。** 没有字面前缀的 glob 会保留全部边；在正则和 scope 前
   限制唯一调用方，会让完全无匹配的请求也失败。
3. **数据库内部去重会隐藏截止时间。** `SELECT DISTINCT` 可在 Python 重新获得控制前扫描
   大量重复行；需要流式读取并在 Python 去重，才能持续执行 deadline callback。
4. **兼容回退不能支付无用预扫描。** `ast_imports` 不存在时不会使用候选调用方集合，必须先
   检查证据表，再决定是否进行第二次边扫描。
5. 用候选记录的类型限制定义回退。没有完整范围的导入只保留坐标与导入信息，
   不能因为名字相同就附上另一处函数的正文。已有完整范围的记录仍按原坐标读取。

### Required guardrail

`tests/unit/test_evaluator_bounds.py` 固定无关导入不耗尽容量、无前缀 glob 只计算
精确候选、重复候选持续检查 deadline，以及缺少导入表时只扫描一次 edge；约束求值的
focused patch-coverage gate 必须覆盖这些边界。真实全量索引 dogfood 还必须返回三条规则、
零违规和非零 evaluated-edge 计数，不能用空索引的 SAFE 替代。

`tests/unit/mcp/tools/test_symbol_body_inline.py` 验证导入记录不触发定义查询，
同名函数仍会解析，显式导入范围仍可读取。

## 2026-09 — 验证命令必须能选中它声称验证的目标

### Context

`change-impact` 为 benchmark claim 文件生成了精确测试路径，却同时保留默认的
`-m 'not network and not benchmark'`。目标文件带 `benchmark` marker，命令因此成功启动
pytest 但选中零项，给 agent 一个看似可执行、实际永远无法验证改动的建议。

2026-12-20 自测。单独修改 `index_snapshot_query.py` 后，无索引的 TSA 推荐了 5 个测试模块，
却漏掉能直接复现关闭异常的 `tests/unit/test_index_snapshot.py`。检查实际导入边发现，
该测试导入 `index_snapshot.py`，后者在 `query_cache()` 中导入同目录的查询实现。

### Lessons learned

1. **测试路径和 marker 是同一个选择表达式。** 单独验证路径存在不够；最终组合后的选择器
   必须至少能触达目标语义。
2. **只移除造成矛盾的精确项。** benchmark claim 目标只应移除精确的 `not benchmark`，继续
   保留 `not network` 等独立安全边界，不能为了让测试运行而清空全部 marker 约束。
3. **命令成功不等于验证成功。** 零收集、全跳过或目标 marker 被排除都应视为验证计划缺陷，
   不能成为 green evidence。
4. **路径表示法属于契约。** POSIX、Windows 分隔符和 pytest nodeid 后缀必须得到同一修正，
   普通 benchmark 目录仍应保持默认排除。

3. 拆分实现后，测试可能只导入公开模块。对同目录且具有明确名称前缀的 Python 模块，
   要求两条真实导入边和精确匹配的测试文件名，仅追加这一层证据。保留自动发现提示。

### Required guardrail

`tests/unit/mcp/test_verification_command.py` 固定 benchmark claim 的 POSIX、Windows 和 nodeid
路径会删除且只删除 `not benchmark`，并固定普通 benchmark 路径仍受默认 marker 排除；
生成命令的测试必须断言最终 marker 与目标可达性，不能只比较字符串片段。

`tests/unit/test_change_impact_index_graph.py` 固定两跳导入、同目录、
精确文件名和原有自动发现提示，避免用宽泛的后缀规则纳入所有查询测试。

## 2026-10 — 只读连接不等于只读文件

### Context

v2.x 已发布版本的 `ASTCache.get_conn()` 以 `mode=ro` 打开，既有测试只验证直接
`DELETE` 被拒绝。RFC-0032 可行性备忘录（`rfcs/evidence/0032-feasibility` E5，
2026-10-13）实测：同一连接 `ATTACH DATABASE '<同一文件>' AS w`（`mode=rw`）后
`DELETE FROM w.ast_index` 成功，新的 `ASTCache(root)` 随后报告 0 个文件。修复在密封时
把版本切回回滚日志并清除文件写位；WAL 模式下只读主库的读者还会另建可写 `-wal`/`-shm`。

### Lessons learned

1. **`mode=ro` 是连接属性，不是文件属性。** 同一连接可以 ATTACH 出可写别名；不可变性
   必须落在文件系统（或外部权限）层，测试必须覆盖 ATTACH 逃逸而不止直接写。
2. **只读文件改变删除语义。** Windows 上 `shutil.rmtree` 遇只读文件报错，
   `ignore_errors=True` 时静默残留；引入只读位的同一改动必须同时修正全部删除路径。
3. **边界要写明。** root 与把写位改回来的同用户代码不受只读位约束，代码注释与测试
   跳过原因都必须如实声明，不能宣称为访问控制。

### Required guardrail

`tests/unit/test_generation_indexing.py` 固定 ATTACH mode=rw 删除必须报 `readonly`
且新读者仍得到原文件数；`tests/unit/test_generation_reads.py` 固定新进程读取后版本目录
只剩只读主库文件（index.db）；`tests/unit/cli/test_clean_state_command.py` 固定 `--clean-state`
能删除含密封版本的缓存。

## 2026-10 — 内存记忆必须绑定索引身份，且物理戳记不是身份

### Context

dogfood 2026-10-14：同一 MCP 服务器内 `nav action=callers` 建索引后答 2 个调用者；
编辑源码新增第三个调用者、再执行 `index action=cache mode=index` 后仍答 2，没有任何
过期标记；`edit action=impact` 已把新边写入 index.db，nav 依旧答 2，只有
`set_project_path` 能恢复。根因是 `CodeGraphRelationToolMixin._get_call_graph` 把
内存调用图记忆到工具生命周期结束，只在项目根变化时重置。第一次修复用主库与 WAL 的
(mtime_ns, size) 作为身份，结果每次调用都重建：实测每次打开 `ASTCache` 都会向 WAL
写入约 57 KB，物理戳记每次都变。

### Lessons learned

1. **长寿命进程里的记忆必须有失效键。** 只在项目根变化时重置的缓存，在 MCP 服务器里
   等于永久缓存；失效键要绑定数据来源的身份，而不是绑定调用者的参数。
2. **物理戳记不是内容身份。** 读者也会写 WAL；身份应取内容层信号（generation、
   `ast_index` 行数与最新 `indexed_at`、`edges` 最大 rowid），并用“索引未变时同一对象被
   复用”的测试固定，防止身份退化为每次重建。
3. **只检查答案涉及的文件不能宣称 fresh。** RFC-0030 已否决仅检查返回路径；廉价检查
   通过时只能报告 `unknown`，检测到差异才报告 `stale`。

### Required guardrail

`tests/unit/test_codegraph_callees_tool.py` 用同一个长寿命 nav 实例固定：重建索引后答案
反映新调用者；未重建时 `source_evidence.freshness == "stale"` 且 next_step 给出刷新命令；
新符号缺席时不归咎拼写；索引未变时内存调用图对象被复用。

## 2026-10 — 进程级资源按文件重建，修一处不等于修完

### Context

#1562（dogfood 2026-10-14）：`index action=cache mode=index` 在 2398 个文件上耗时 3119 s。
对 920 个文件的顺序索引做 cProfile（Windows 11，机器高负载）：总计 584 s，其中
`_annotate_canonical_complexity` 每个文件新建一个 `PluginManager`，重扫
`importlib.metadata.entry_points()`，占 293 s（146,280 次元数据读取）。
`complexity_heatmap` 早已因同一缺陷修过一次，修复只落在那一处。同一次剖析里，
`_reset_incoming_edge_resolutions` 的 `kind = 'calls' AND (A OR B IN (...))` 让规划器退回
`idx_edges_kind`，每个文件扫描全部调用边：62,263 条边时每次查询 252 ms，改为 UNION
两支各走专用索引后为 0.55 ms。两处修复后同一顺序索引降到 178 s（CPU 352 s → 147 s）。

2026-12-20 在 Spring Framework 的 9,303 个 Java 文件上自测。查找
`class DispatcherServlet extends` 时，扫描 11,378 个文件、57,759,602 字节。
同一台 Linux 主机的读取实验中，8 线程耗时 16.71 秒，顺序读耗时 4.04–4.34 秒。

保留异常回溯时，字节超限、命中超限、回调异常、暂存失败这 4 条路径都未在
读者退出前关闭预读线程池。这能复现延迟释放，尚不能证明它是 macOS 超时的唯一原因。

### Lessons learned

1. **由安装环境决定的对象是进程级的。** 插件注册表、语法加载器、entry point 扫描不随
   被处理的文件变化，在每文件路径上构造它们就是 O(文件数) 的重复 I/O。
2. **修一个调用点时，搜遍同一构造。** `PluginManager()` 在仓库里有 9 处直接构造；只修
   热图那一处，索引路径里的同一模式继续存在。修复时先 grep 全部调用点并判断哪些在
   每文件循环里。
3. **`OR` 连接的不同列条件会让 SQLite 放弃两条索引。** 每文件执行的查询必须用
   `EXPLAIN QUERY PLAN` 固定，否则随边表增长退化为二次复杂度，而功能测试全绿。
4. 本地快速读取时，线程切换成本会高于文件读取本身。保留首批并发和 Windows 预读，
   POSIX 后续在调用线程读取，连续慢读则恢复并发。调度不改变文件核验、顺序或预算。
   在 Spring 上为三次读取各注入 5 ms 延迟后，余下 11,409 次读取全部落入线程池。
   限制每次恢复并发的窗口为 256 个文件，之后重新测量，持续慢读仍可再次并发。
5. 预读生成器由消费方显式关闭。异常回溯能保留暂停的生成器，依靠垃圾回收会把
   线程池的关闭推迟到目录句柄释放之后，还可能换到其他线程执行。

### Required guardrail

`tests/unit/test_ast_extraction.py` 的 `test_plugin_manager_is_built_once_per_process`
固定多次标注只构造一个 `PluginManager`；`tests/unit/test_cache_write.py` 的
`test_incoming_resolution_lookup_uses_both_edge_indexes` 固定查询计划只走
`idx_edges_resolved` 与 `idx_edges_callee_name`。

`tests/unit/test_text_search.py` 检查快慢路径、输出顺序和错误传播，
`tests/unit/test_text_search_budget.py` 继续检查并发、预算和目录复核。
其中的 `test_aborted_scan_releases_pool_before_traceback_is_dropped` 在异常仍有回溯时，
断言预读池先于读者退出，且两次清理都发生在消费线程。

## 2026-10 — 保留上限必须在真实长驻读者存在时测量

### Context

#1631（dogfood round 6，2026-10-16）：#1567 承诺“active + 至多 2 个已密封版本”，
单元测试也一直是绿的，但真实 MCP 服务器里 index + 3 次刷新后磁盘上有 4 份 339 MB 的
`index.db`，本机磁盘 10-14..16 多次耗尽。两个原因叠加：(1) `indexed=0 removed=0` 的
无变化刷新也复制并发布一份完整副本；(2) 读过旧版本的长驻工具实例（impact 的
`CachedCallGraph`）调用结束后仍持有线程本地只读连接与版本钉，只要不再被调用，该版本
永远不能回收，保留数因此变成 active + 2 + 空闲读者数。40 文件夹具实测：无变化刷新 5 次
由 3 份降到 1 份；空闲 impact 读者 + 3 次变化刷新由 4 份降到 3 份。

2026-12-20 Spring Framework 自测。写者发布 9,653 个文件和 239,665 个符号，
但 2,161,336,320 字节的数据库超过读取端 512 MiB 的进程预算。状态显示 0 个文件，
搜索仅给坐标，原因是 `INDEX_SNAPSHOT_CAPACITY`。

#2081 实验把可能边换成两个自定义映射。16 个候选、3 个调用点的夹具里，
旧估算只数到 2 个顶层槽位（400 字节）。按实际存储的条目计算是 65 项
（13,000 预算字节），该数值是逐出策略的输入，不等于进程常驻内存。

### Lessons learned

1. **保留上限是对“整个进程”的承诺。** 只用短命读者或无读者测出的上限，不能代表长驻
   服务器；测试必须包含一个读过旧版本后保持空闲的长寿命工具实例。
2. **按调用解析版本的读者，调用之间不需要持有旧版本。** 下一次调用本就会换绑；空闲时
   提前释放与换绑语义相同，但必须排除仍在进行中的调用所绑定的版本。
3. **“刷新”不等于“发布”。** 运行结果为零变化、且认证清单（覆盖全部查询可见行的
   `index_fingerprint`）与父版本逐行相同时，发布新版本只是复制磁盘。
4. 发布成功之后要用新进程读取并核验。快照与备份共享显式配置的容量，默认仍为
   512 MiB。整仓认证默认 60 秒。启动时可分别选择 512–4096 MiB 和 60–300 秒；
   非十进制或越界值回落默认值。任何配置都必须经过原有的准入和一致性校验。
5. 新容器必须明确如何计费。候选组和有序调用点序列分别去重，索引引用按实际
   数量计算。估算不得调用会展开邻居的映射接口。

### Required guardrail

`tests/unit/test_shared_call_candidates.py` 固定共享组的条目数、跨项目逐出及旧读者结果。
`tests/unit/test_incremental_call_graph_1723.py` 核验可能目标增删改后的重放结果。

`tests/unit/test_generation_retirement.py` 经公共路由 `index action=cache mode=index`
固定：5 次无变化刷新后仍只有 1 个版本且 `publication_reason == "INDEX_UNCHANGED"`；
空闲的长驻 nav 实例不再钉住旧版本；进行中的读者所用版本绝不被回收。

`tests/unit/test_index_snapshot_limits.py` 固定启动预算和容量不足的操作提示。

## 2026-10 — 死代码的“根”与“边”必须覆盖非调用的使用

### Context

#1790：Dogfood Sprint（run 39100429318）把“50 个疑似死函数”列为 P3 待办，其中
47 个是活代码。issue 推测原因是目录名 `agent-tasks` 里的连字符让模块解析失败；
实测把同一夹具放在 `agent-tasks` 与 `agent_tasks` 下结果完全相同，推测不成立。
真实原因有两个：(1) 调用图只记录 `f(...)` 调用，函数存进分发表、作为实参传入、
按属性取出、被装饰器登记时都没有边；(2) 根集合只有测试文件和 `main` 等少数名字，
`__init__` / `__call__` / `visit_*` 与模块作用域调用到的函数都不是根。本仓库同一份
图上旧算法报 1875 个死函数，修复后 200 个，修复没有新增任何死函数；50 条里真正
未被使用的 3 条仍被报告，其中位于 `agent-tasks/` 的 1 条为 `confidence=low`。

### Lessons learned

1. **“没有调用者”不等于“没有使用者”。** 判死之前必须同时看值引用（分发表、实参、
   属性、装饰器、字符串名），否则任何注册式架构都会整片误报。
2. **根集合要包含运行时隐式调用的入口。** dunder、命名约定回调、模块作用域执行的
   代码都没有显式调用点。
3. **issue 里的原因推测要先用对照夹具验证。** 只改变被怀疑的一个变量（这里是目录
   名），结果不变就说明原因在别处。
4. **解析不完整时降低置信度，而不是给出确定结论。** 模块路径无法导入的文件，跨文件
   使用可能缺失，结论标 `low` 并排除出 dogfood 待办。

### Required guardrail

`tests/unit/test_dead_code_references.py` 固定：连字符 / 下划线目录结果一致；
dict / list / tuple / set 分发表、实参传递、属性与别名导入、dunder、装饰器登记、
模块作用域调用都不判死；死函数里的引用不会复活目标；真正未使用的函数仍被报告；
连字符目录下的结论为 `confidence=low`，且 `scripts/_dogfood_sprint_priority.py`
不把低置信度结论写进待办。

## 2026-11 — 安装配置的可读性必须按客户端验证

### Context

2026-11-11 的干净 HOME 复现发现：安装器与 doctor 共用错误的 Claude Code
`.claude/.mcp.json` 路径，VS Code 被写入 `mcpServers`，全局 Cursor 配置还固定了
一个项目根目录。旧资格夹具也使用错误路径，所以合并测试通过并不能证明客户端会读取配置。

### Lessons learned

1. **路径与服务器键共同构成客户端协议。** Claude Code 项目配置是 `.mcp.json`，
   VS Code 使用 `servers` 和 `type: stdio`，不能只验证 JSON 中存在一个条目。
2. **项目与全局作用域必须分别测试。** 项目绝对路径写入全局 Cursor 配置会影响所有项目；
   `${workspaceFolder}` 则应作为 VS Code 的合法占位符保留。
3. **干净安装需要检测客户端后创建文件。** 只扫描已有文件会把刚安装的客户端全部跳过；
   shell 未设置 MCP 配置里的环境变量也不应导致 doctor 失败。

### Required guardrail

`tests/unit/test_install_sh_agent_configs.py` 在隔离 HOME 与工具 PATH 中验证客户端路径、
键、创建策略、备份、符号链接和全局 Cursor 不变；
`tests/unit/cli/test_doctor_command.py` 验证 doctor 的对应路径、嵌套用户配置与占位符。
`tests/contracts/test_fresh_install_qualification.py` 与
`tests/contracts/test_outdated_uv_qualification.py` 保留失败封闭和精确配置快照检查。

## 2026-11 — Installation guidance must match the runtime dependency boundary

### Context

安装文档把 Swift 当作 extra，并把安装脚本描述为安装 CLI；实际脚本只配置
MCP 客户端。此次依赖修复将 Swift 和 Lua 纳入核心安装，并将 `all` 从开发环境
改为语言语法与 MCP 依赖的集合。历史采集 receipt 中的 anthropic 是历史事实，
不能为了当前依赖变更而重写。提示中用斜杠连接升级命令还会被响应脱敏器
误判为路径；README 数量扫描器也会把未标识的版本与普通中文数量词当作声明。

### Lessons learned

1. 安装指导必须读取当前脚本，区分 MCP 注册与持久 CLI 安装。
2. 核心依赖与 extra 的约束取交集，避免 extra 意外改变语法版本系列。
3. 当前错误提示随依赖边界更新；历史 receipt 与锁文件保留原始证据。
4. 安装提示须经过真实响应路径测试；README 使用扫描器认可的版本表述，不能放宽治理门禁。

### Required guardrail

`tests/unit/core/test_grammar_install_hints.py` 验证 Swift 和 Lua 的核心升级提示；
`tests/contracts/test_collect_no1_006b_baseline.py` 保留历史 receipt 的校验。
`tests/unit/test_generation_indexing.py` 验证真实提示，
`tests/unit/test_claim_registry.py` 验证 README 全文没有未授权声明。
## 2026-11 — 没有函数不是没有死代码

### Context

#1955 把不可达代码在范围内 0 个函数、或调用方证据无法认证时的答案改成
`unknown` / `INSUFFICIENT_EVIDENCE`。#1958 在死代码入口又出现同一类答案：
根目录不对、`path` 匹配不到、只有测试文件、或没有索引时，工具仍回答
“没有死代码”。那是证据没读到，不是分析完成。

### Lessons learned

1. “没有发现”只在分析过函数并且调用方证据能够认证时成立。范围内 0 个函数是 `NO_FUNCTIONS`，不是干净结果。
2. 同一条证据契约已经在不可达代码上修过一次。下一个“零结果”入口要先对照那条契约，而不是再报一次干净。
3. 有证据的答案必须写明覆盖了多少函数和文件。写不出这两个数，答案就是 `unknown`。

### Required guardrail

`tree_sitter_analyzer/mcp/tools/dead_code_answer.py` 把零函数、空范围、仅测试、无索引和认证预算耗尽写成 `INSUFFICIENT_EVIDENCE`。
`tests/unit/mcp/test_dead_code_evidence.py` 的 `test_none_found_names_counts` 钉住有证据的 `none_found`，零函数用例钉住 `NO_FUNCTIONS`。

## 2026-12 — Java 接口调用与大索引容量拒绝

### Context

在 Elasticsearch 29,908 文件索引上，IndicesService.createShard 返回 0 个确定调用方与 6 个同名候选。第 900 行通过接口字段调用，第 991 行的接收者是不同的 IndexService。状态读取因容量受限返回 false 与零计数，而导航仍可读取已发布索引。

### Lessons learned

1. 逐条比对已绑定的接口声明、调用行和实现类祖先。只在候选中标注可能分派，不能冒充确定调用。
2. 先判断可选穷尽列表是否已被覆写门排除。常规缺席证明仍须复核源码。
3. 发现数据库和成功认证快照是不同事实。快照预算不足时，状态与计数应明确为未知。
4. Java 方法修饰符须按当前源码复核。按文件取包标记并检查 SQLite 查询计划，避免一次祖先查询扫描全仓包标记。
5. 排除列表可在内部只读共享，公开样本必须递归隔离。测试复用行为时使用真实的一跳视图，全图首次构建会重置视图缓存。
6. Java 全局同名表也含其他语言。用混合项目同时核对原始边与一跳答案，防止把 Java 裸调用连到唯一同名的 Python 函数。直接构造只证明相邻的方法，不能推断工厂返回类型。
7. 修改提取器后用 `--full-index --full-index-mode full` 重建再回放。默认增量模式会复用内容未变的文件，可能把“没有执行新逻辑”误判为“没有效果”。
8. Kotlin 的同名成员即使实参数量吻合，也可能由扩展函数接收。用同类、祖先、Any、泛型扩展与包迁移做反例。增量查受影响的文件时从语言索引出发，按文件探测调用边，避免遍历整个 edges 表。
9. 绝对否定检查可以复用只读库中的索引基线和路径。用真实改动、删除、恢复、发布新版本的测试验证，磁盘文件状态必须逐请求读取。
10. Elasticsearch 29,908 文件单行刷新后，独立同步发布成功但目录仍指向父代，首查超过 120 秒。分别测试两个增量入口，确认目录来自新事实，重写时保留变更跟踪触发器。带触发器时逐行执行的代价很高，按行数与字节双重限额分批写，检查中途失败能回滚之前的批次。

### Required guardrail

运行 `tests/unit/test_persistent_navigation.py`、`tests/unit/test_java_virtual_dispatch_1743.py` 和 `tests/unit/test_index_snapshot_limits.py`，用 `scripts/verify_elasticsearch_dispatch.py` 对照已标注的真实调用点。

## 2026-12 — 冷查询要区分索引页与目录遍历证据

### Context

Elasticsearch 的 29,908 文件索引副本首次查询时还没有遍历记录。
同一版代码请求逐出数据库页后，前后两轮的 `createIndex` 分别为 28.71 和
16.30 秒，`createShard` 为 18.28 和 9.16 秒。仅凭这两轮无法把差值归因于某一优化。

### Lessons learned

1. 数据库文件页、进程内视图、目录遍历记录是三种不同状态。代码修改也会改变遍历记录的键。
2. 把新进程、已有常驻服务和服务内工具分开计时。只统计服务端会漏掉客户端启动和通信。

### Required guardrail

按 `docs/specs/navigation-query-dependencies.md` 记录首次与复测条件，
用 `scripts/verify_elasticsearch_dispatch.py` 对照源码真值。
`tests/unit/test_walk_notifications.py` 约束首次落盘复核与后续订阅时机。

## 2026-12 — CLI 运行后验证 LSP 警告要指定记录器

### Context

按变更影响分组执行 CLI 和 LSP 测试，两次都出现 699 项通过、1 项失败和 8 项跳过。
只读缓存正确保留旧定义，但上一个 CLI 命令把父记录器级别设成 ERROR，
导致警告断言没有拿到日志。单独先调用 `cli_main._configure_logging` 也复现了失败。

### Lessons learned

1. 日志测试应明确订阅目标模块和级别，避免依赖同一工作进程的执行顺序。
2. 保留原始值断言和完整警告文本断言。两者分别验证状态和可观测性。

### Required guardrail

`tests/unit/lsp/test_client.py::test_read_only_lsp_cache_keeps_original_resolution`
局部订阅目标模块的 WARNING，测试结束时恢复。

## 2026-12 — 目录失效测试要经过真实的竞争窗口检查

### Context

Windows 上 29,521 项通过，1 项失败。测试直接记录刚创建的目录；
新增文件时目录时间仍可能处在同一刻度。真实缓存会拒绝这份过新的证据。修复后，完整差异检查还指出辅助函数只断言了非空。

### Lessons learned

1. 先验证新目录不能提供可复用证据，再从稳定目录出发测试下一次变更。
2. 在变更前设置固定的历史时间，避免依赖调度速度或额外等待。
3. 校验实际路径与元数据，提交后按整个分支差异检查断言。

### Required guardrail

`tests/unit/test_walk_notifications.py` 使用生产逻辑收集证据，
覆盖过新的目录、无通知时新文件失效，以及真实的新增、删除和改名。
提交后运行 `scripts/check_loose_assertions.sh`，以目标分支为基线。

## 2026-12 — CI 失败普查发布数字前先用真实日志核对口径

### Context

#2086 的普查脚本 `scripts/ci_failure_census.py` 第一版在 #2160 的描述里发布了 develop
最近 30 次完成运行的数字（cancelled=18、failure=3、success=9，只有 2 条 pytest 失败）。
Codex 审查用真实 pytest 输出复现了五处口径错误：只尝试一次就被取消的运行被整体跳过；
参数 ID 含空格的节点整行丢失；覆盖率作业先 `sed` 再 `cat` 同一份输出
（`reusable-test.yml:144,152`），同一失败记两次；简短摘要里的 `assert 1 == 2` 被归为
other；读取早先尝试的作业日志时没有带 `--attempt`，gh 会按作业名取最新尝试的日志。
修正后于 2026-12-26 重测（窗口后移一次运行：cancelled=17、failure=3、success=10），
pytest 失败记录从 2 条变成 5 条，新增的是 macOS 3.12 分片 2 上 3 条未经重试的超时。

### Lessons learned

1. 解析 CI 日志的脚本，发布数字前至少拿覆盖率作业、重试过的运行和被取消的运行各一份
   真实日志逐行核对。
2. “跳过哪些运行”写成独立函数并测试：默认全部检查，只跳过有证据可跳过的运行。
3. 两处共用分类函数时，核对两处输入的形式（简短摘要行与 `longrepr`）是否相同。
4. 读取历史尝试的数据时显式带上尝试号；按名字匹配的工具会悄悄换成最新一次。

### Required guardrail

`tests/unit/test_ci_failure_census.py` 中引用 #2160 的回归测试：
`test_parse_failures_keeps_a_node_id_with_spaces_whole`、
`test_a_failure_replayed_in_one_job_log_is_counted_once`、
`test_a_short_summary_assert_is_an_assertion`、
`test_only_a_first_attempt_success_is_skipped`、
`test_a_job_log_is_read_from_its_own_attempt`；
以及 `tests/unit/test_pytest_failure_summary.py` 中 `assert 1 == 2` 的参数。

## 2026-12 — “不等待”的测试要断言先后顺序，不要断言耗时上限

### Context

#2086 的普查发现 `tests/unit/resident/test_resident_loader.py` 的
`test_start_returns_at_once_while_the_load_runs` 在 Windows 3.11 分片 1 上失败过，重试后通过。
它断言 `start()` 的耗时 `elapsed < 0.5`。但 `start()` 会先在调用线程里同步导入依赖
（`import_dependencies`），这段时间随机器负载而变，与“是否等待加载”无关。
所以负载高的 CI 机器上，正确的代码也会失败；而真正的错误（`start()` 等加载结束）
只要加载够快，耗时断言也拦不住。

### Lessons learned

1. 测“立即返回、不等待”时，让假任务在放行前一直阻塞，然后断言返回时状态仍在进行中；
   这样断言的是先后顺序，与机器快慢无关。
2. 写完后做变异探针：在被测函数里加入等待（如 `thread.join(15)`），确认测试变红。
3. 耗时上限只用于性能预算测试，并按 CLAUDE.md §11 写成关系或有依据的预算，
   不要拿来证明行为。

### Required guardrail

`tests/unit/resident/test_resident_loader.py::test_start_returns_at_once_while_the_load_runs`
用阻塞的假加载断言 `start()` 返回时状态为 `loading`（引用 #2086）。
`tests/unit/test_resolver_context_reuse_1749.py` 用内存 SQLite 验证候选分组的创建次数和修补隔离，
将真实磁盘刷新留给已有的等价性测试（#1993，重复刷新曾在高负载下耗时 15.13 秒，进程 CPU 仅 1.02 秒）。

## 2026-12 — 包装评分器时，先去掉不算调用方的行，再判覆盖

### Context

RFC-0047 阶段 1 的记分板（#2164）在 `score_answer` 里把完整的 `callers` 交给
`scorer.score` 判断可能调用点是否被覆盖，之后才在 `listed_callers` 的计数里去掉登记行
（`confidence_tier: "registration"`）。Codex 指出：一个只有登记行跨过可能调用点的
`complete` 答复会得到 covered=1、listed_callers=0、lie=false，登记元数据掩盖了缺失的
调用边，该点也躲过了界谎报检查。合成答复复现了这个结果；38 条基线记录里没有登记行，
所以已钉住的数字没有受影响。

### Lessons learned

1. 规格说“某类行永不算调用方”时，要在判断覆盖、谎报、界谎报之前就把它去掉，
   不能只在最后的计数里去掉；同一个答复的所有判断都要用同一份去掉后的行。
2. 为每类“不算数”的行各写一个测试，让它单独跨过一个可能调用点，断言覆盖和谎报。
3. 已钉住的基线全绿，不能证明评分器正确：基线里没有出现的行类型，要用合成答复覆盖。

### Required guardrail

`tests/known_answer/test_scoreboard_record.py` 的
`test_a_registration_row_does_not_cover_a_site` 与
`test_a_complete_answer_covering_a_site_only_by_registration_is_a_lie`（引用 PR #2164）。

## 2026-12 — 连接私有的认证武装必须与盖章在同一连接上

### Context

#1993 的评论称：编辑一个文件后，每次增量 `--full-index` 都退回完整认证（Elasticsearch
上每次 110–140 秒）。2026-12-26 用真实的两次 `--full-index` 复现：第二次盖章的决定是
`("full", "NOT_ARMED")`。原因：增量模式下 `codegraph_full_index` 的每个阶段各建一个
`ASTCache`（各自一个连接）。第一阶段 `index_project` 在自己的连接上武装（TEMP 触发器
记脏组），写入后关闭连接，脏组随之消失；第二阶段 `sync` 的新连接看到持久 stale 标记，
得到 `WRITTEN_SINCE_STAMP`，结束时又因不盖章而撤销武装；最后由
`_collect_final_stats` 的第三个连接盖章，从未武装。单元测试都只在一个连接上调用
`arm()` 与 `commitment()`，看不到这一点。各阶段改为共用一个连接后，又暴露出第二阶段
的 `arm()` 以 `WRITES_BEFORE_ARMING` 冲掉第一阶段记下的脏组。

### Lessons learned

1. TEMP 表、TEMP 触发器、`total_changes`、`data_version` 都只属于一个连接。用它们证明
   “这次写入之后可以增量”的机制，必须从武装到盖章都在同一连接上；分阶段的流程要么共用
   连接，要么把证据持久化。
2. 认证路径的回归测试要走真实入口（CLI/MCP 的完整流程），断言盖章的决定
   （mode 与 reason），不能只在单个连接上调用内部函数。
3. 用插桩记下每个连接的 init、arm、disarm、stamp，比读代码推断快，也更可靠：
   一次运行就能看出是哪一个连接在盖章。
4. 跑临时脚本时确认导入的是哪份源码：从 worktree 外运行的脚本会导入 venv 里可编辑安装
   指向的主仓库。
5. 等价门通过不等于走到了被测路径。#1671 的夹具含一个稳定失败文件，`--full-index`
   因此从不盖章；给等价门加新路线后，先记下每个用例的盖章决定，确认真的走了增量认证。

### Required guardrail

`tests/unit/test_certification_tracking_1718.py` 中引用 #1993 的
`test_an_incremental_full_index_after_one_edit_certifies_incrementally`（真实的两次
`--full-index`，断言第二次为 `("incremental", "DEPENDENCIES_TRACKED")`，完整重算核对开启）、
`test_a_missed_write_in_an_incremental_full_index_publishes_nothing`、
`test_a_later_phase_rearming_the_same_connection_keeps_earlier_writes`，以及
两次武装之间别的连接提交时仍为 `OTHER_CONNECTION_COMMITTED` 的参数用例。
`tests/unit/test_refresh_equivalence_1671.py` 与
`tests/unit/test_refresh_equivalence_edit_kinds_1737.py` 的 `full_index` 路线：
增量刷新后的内容与新鲜度须等于强制重建。认证失败之后的恢复：
`test_a_failed_incremental_certification_leaves_the_old_index_stale`（读者不把旧版本判为新鲜）与
`test_a_retry_after_a_failed_incremental_certification_equals_a_rebuild`（重试须发布并等于强制重建）。

## 2026-12 — 画布只加载一层，不能用它回答多层调用关系

### Context

#2170 在 TSA 的一段两跳路径上复现。只加载一跳再把前端高亮调到六跳，
仍看不到第二层。索引里同一个函数的两处调用带有不同的调用行，不能拿调用行拼定义 ID。
双向逐层遍历还会把共用同一个依赖的另一个函数误当作路径上的调用方。

### Lessons learned

1. 从同一份索引沿已绑定的定义 ID 和调用方声明查找，单独保存每个调用行和列。
2. 分别追溯调用者和被调用者后取并集。可见范围、预算截断和完整性是三个独立条件。

### Required guardrail

`tests/unit/test_graph_studio_trace.py` 在 HTTP 层验证第二跳与重复调用，
并用共享依赖的分叉图阻止路径中途掉头。

## 2026-12 — 自动接单入口的每一路输入和每一条必需命令都要单独核对

### Context

#2165 的派工入口（PR #2169）在评审中被指出两个门禁假设错误。第一，去重时把任何人发的
`tsa-claude:ack` 文字都当作在办记录：初稿认为“伪造的 ack 只会挡住派工，不会启动派工”，
但本仓库公开，任何人抢先发一条同文评论就能让维护者的合法派工被拒（负责人与 Codex
都指出）。派工事件本身校验了发件人，去重事实却是另一路输入，没有校验作者。第二，
`--permission-mode default` 只允许列表中的命令，而列表漏掉了 AGENTS.md 要求推送前运行的
补丁覆盖率检查，被派工的会话改 Python 源码时无法完成规定的验证流程（Codex 指出）。

### Lessons learned

1. 接单入口的每一路输入（事件、去重事实、提示词素材）都要单独确认来源可信；
   只校验触发事件的发件人，不能推出其他输入也可信。
2. “只会多拒绝、不会多接受”的输入仍然是攻击面：在公开仓库里，它可以让合法请求被拒。
   可信来源按数字 id 与类型判断，不按登录名或文字判断。
3. 给自动会话配严格的工具允许列表时，先把 AGENTS.md 与 CLAUDE.md 规定的每一条必需命令
   列出来，逐条确认在列表里，并用测试钉住。

### Required guardrail

`tests/unit/test_tsa_lead_handoff.py` 的
`test_outside_users_ack_text_does_not_block_the_dispatch`、
`test_ack_with_spoofed_maintainer_login_does_not_block` 与
`test_rejects_issue_opened_by_someone_else`；
`tests/unit/test_tsa_lead_handoff_workflow.py` 的
`test_both_fact_fetches_keep_each_comments_author` 与
`test_live_job_allows_only_the_required_patch_coverage_script`（引用 #2165、PR #2169）。

## 2026-12 — 依赖日志级别的测试要在“级别已被别的测试改过”时验证

### Context

#2163 的会话插件要收集 `INDEX_GENERATION_SEAL_BUSY` 警告。它的单元测试在本机单独运行
和 2 个 worker 下都通过，CI 全量运行在 3 个环境里却收到空列表。原因是：在进程内调用
`cli_main` 的测试会通过 `_configure_logging` 把 `tree_sitter_analyzer` 记录器设成 ERROR，
之后没有恢复，于是同一 worker 里后面的生产警告在发出处就被丢弃。其他测试能收到警告，
只是因为它们用 `caplog.set_level` 临时降低了级别。同一份 CI 日志还显示，被收集的事件
全部来自故意制造封存繁忙的测试，直接列出会让“下一次意外发生”被淹没。
#2163 合入后的两次绿色运行（52008300432、52019387847），macOS 3.13 第 2 分片
均报告 1 条意外、5 条预期。遗漏的重封用例主动打开了第二个 SQLite 读者并断言
`leave_wal` 抛出 `SealBusy`。这条警告不能用来识别 #1904 的生产持有者。

### Lessons learned

1. 依赖日志的诊断或测试，要在 RED 测试里先把上级记录器设成 ERROR，再验证仍能收到；
   单独运行通过不能证明全量运行时的级别状态。
2. 诊断插件不能假设发出处的级别：测试期间显式放行要收集的记录器，测试后恢复。
3. 收集“意外事件”前，先用一次全量日志确认现有测试里哪些是故意制造的，并显式标记，
   不要用 `caplog` 是否被使用之类的间接信号去猜。

### Required guardrail

`tests/unit/test_pytest_seal_busy_report.py::test_the_session_plugin_hears_the_production_logger`
在 `tree_sitter_analyzer` 为 ERROR 时断言插件仍收到警告；故意制造封存繁忙的测试带
pytest 标记 seal_busy_expected（由 `tests/pytest_seal_busy_report.py` 注册）。
`tests/unit/test_seal_copy_1902.py::test_reseal_busy_route_is_scoped_to_the_deliberate_reader`
同时核对人为持锁及相邻未标记用例的事件分类，防止整组静默。

## 2026-12 — 预言机看不见的点要单独成一类，不能算成遗漏

### Context

#1933 的标注复核（2026-12-26）发现：callers 门禁判断“已标注的调用点是否在列出的调用方里”
的 `site_covered` 只返回真假。调用点落在 tree-sitter 解析错误里时，它不看调用方列表就返回假，
`oracle_truth.check_rows` 再把假记成 `label_call_miss`。锁定的语法版本（tree-sitter 0.26.0、
tree-sitter-kotlin 1.1.0）解析不了 kotlinpoet 里 `public class Builder` 换行后接
`internal constructor(...)` 的写法，会把整个外层类体包进 ERROR 节点。于是 6 个真实调用
（TypeSpec.kt:405、427，FileSpec.kt:87、240，ParameterSpec.kt:78，PropertySpec.kt:111）
落在解析错误里，`buildCodeBlock`、`fromPrimaryConstructorParameter`、`hasStatements`、
`withCollectedImports` 的正确 `complete` 答复每次都判失败。方向是安全的，但必然出现的假失败
会让人习惯性地忽略门禁。修正后覆盖判断有三种结果：covered、miss、unjudgeable。
看不见的点转人工复核并单独计数；同一行里另有能证明的遗漏时，仍判失败。

### Lessons learned

1. 检查工具“看不见”和“看见了、答案错”是两回事。只返回真假的检查会把前者混进后者；
   要给第三种结果，并带上原因。
2. 安全优先不等于判失败：看不见的点转人工（REVIEW），既不放行也不判失败。但同一答复里
   只要有一个能证明的遗漏，仍要判失败，看不见的点不能掩盖它。
3. 看不见的点要单独计数并写进报告，盲区有多大才看得见，而不是混在失败或残留里。
4. 改进程间协议（这里是预言机子进程回答的 JSON）时，生产方和消费方一起改，消费方严格校验、
   拒收不认识的值：旧消费方的 `bool(v)` 读到新的 `[state, why]` 列表永远为真，会把遗漏当成覆盖。
   本次先写的测试在旧代码上就出现过这种假绿。

### Required guardrail

`tests/unit/callers_gate/test_callers_gate_oracle_kotlin.py::test_1933_a_labelled_call_inside_a_parse_error_is_unjudgeable`
（用 kotlinpoet 的嵌套 Builder 写法复现解析错误）、
`tests/unit/callers_gate/test_callers_gate_policy_probes.py::test_1933_a_real_miss_next_to_an_unjudgeable_call_still_fails`、
`tests/unit/callers_gate/test_callers_gate_policy_probes.py::test_1933_an_unjudgeable_labelled_call_makes_the_run_review`、
`tests/unit/callers_gate/test_callers_gate_report.py::test_1933_label_cover_carries_each_state_from_the_oracle_subprocess`
与 `tests/unit/callers_gate/test_callers_gate_fail_closed.py::test_1933_a_malformed_cover_verdict_is_refused`
（均引用 #1933）。

## 2026-12 — “与完整视图一致”要在真实索引上做差分，小样例只覆盖它含有的形状

### Context

#2176 让 Graph Studio 在 SQLite 上打开时不构建全项目快照，首屏与资源管理器改为按需读取，
承诺结果与完整视图一致。小样例（5 个文件、15 个节点）上的测试全部通过后，在本仓库的索引
（3,078 个索引文件，完整图 303,201 个节点）上把首屏与完整构建逐项比对，资源管理器的
3,524 行集合相同、顺序却有 216 处不同：有 155 组路径相同的两行（文档节点 `doc:X.md` 与
另一篇文档链接建出的 `file:X.md`），完整视图按 id 排序后再按路径做稳定排序，首屏按插入顺序，
平局时先后相反。小样例里没有“一篇文档链接另一篇文档”的形状，所以看不见。另外，事先在
#2176 发布的设计说明写了“首屏不含占位节点”，按存储的真实形状核对后发现调用边的目标都是
调用点占位（如 `pkg/a.py:helper:6`），导入边的目标是 `module:` 占位，照说明做会丢掉几乎全部
调用与导入边，已在 Issue 上更正。本地的 `scripts/check_patch_coverage.py` 第一次在新模块提交前
运行，读的是 `git diff`，看不见未跟踪的新文件而空过；提交后同一命令报出 8 处未覆盖。

#2170 复核资源管理器时，原查询虽然只取路径和语言两列，仍要按路径回表。
在 SQLite 3.55.0 的三行夹具上，原计划是一次非覆盖扫描。把两列分别投影，
在同一语句里按 `rowid` 配对，计划变成两次覆盖扫描。
随后按文件端点的方向分开测量，固定的 Elasticsearch 索引在源端有 580,031 行，
目标端为 0 行。平分线程给两端会有一半线程没有数据可读。

### Lessons learned

1. 声称“与完整视图一致”的按需读取，要用同一份真实索引把两边的节点、属性、边和顺序全部比对。
   小样例只证明它含有的形状；差分找到的每一类差异，再补成一个小样例测试。
2. 稳定排序在平局时继承输入顺序。两条路径的插入顺序不同，就先按同一个全序键（这里是 id）
   排好，再做界面上的排序。
3. 设计规则对外发布前，先用存储里的真实行核对它依赖的形状（目标是占位还是定义），
   不要从名字推断。
4. 本地补丁覆盖检查读的是已提交的差异；新文件提交前运行会空过，先提交再运行。
5. 取列少不代表读页少。用 `EXPLAIN QUERY PLAN` 核对实际执行的语句，并用扫描顺序
   不同、有重复语言的样本验证路径与语言仍一一对应。
6. 预读应给实际占用时间的方向分配有界的工作量。保留原连接上的完整查询，
   让预读失败只影响耗时，原连接的中断仍按错误传播。

### Required guardrail

`tests/unit/test_knowledge_graph_first_screen.py::test_explorer_breaks_path_ties_in_the_full_graph_order`
（一篇文档链接另一篇文档，平局顺序须与完整视图相同）、
`tests/unit/test_knowledge_graph_first_screen.py::test_explorer_lists_the_same_files_as_the_full_graph`
与 `tests/unit/test_knowledge_graph_first_screen.py::test_the_first_screen_edges_are_the_full_graph_edges_among_its_nodes`
（期望值都取自同一索引的完整构建，均引用 #2176）。补丁覆盖在 PR 上由 Codecov 按提交后的差异检查。
`tests/unit/test_knowledge_graph_first_screen.py::test_explorer_reads_paths_and_languages_from_covering_indexes`
还核对 #2170 的查询计划与旧库兼容性。
`tests/unit/test_navigation_read_ahead.py::test_file_read_ahead_keeps_one_authoritative_endpoint_query`
核对预读上限、失败时的回退和原查询次数。

## 2026-12 — 文档计数和旧提交不能反复占用跨平台 CI

### Context

#2175、#2178 和 #2169 在契约测试文件中只调整了一行教训计数，路径路由却因此
额外选中 9 个 SQL 作业、2 个端到端作业和 1 个回归作业。#2175 的旧版原生安装验证
在新一轮 CI 启动约 18 分钟后才开始旧版 uv 的 macOS 作业。提交 06c2b8c6 的
两个工作流分别构建了同一个包。

### Lessons learned

1. 把需要同步的计数放在文档目录，仍由独立契约精确核对。不要放宽整个测试目录的路由。
2. 主工作流的取消范围不会覆盖独立工作流。按工作流和 PR 分组，保留每次手动验证和推送的独立证据。
3. 检查等待时间前先确认作业是否读取上游产物。独立作业可以并行，由同一门禁汇总。

### Required guardrail

用 `tests/governance/test_ci_routing_contract.py` 验证取代旧任务、原生验证取消和构建依赖，
用 `tests/unit/test_ci_routing.py` 核对文档计数和实际代码路径的组合，
用 `tests/contracts/test_agent_docs_contract.py` 核对精确条数和条目结构。

## 2026-12 — 记分板报出谎报时，先确认是不是评分器自己的错

### Context

#2181 首次夜间运行（run 51966362299）在 zod 组报出 2 个 lies：`canonicalKey` 的
complete 答复被判漏掉 `from-json-schema.ts` 第 331 行，`checkArrayGuards` 被判为
假调用方（两种模式各 1 次；`plural` 的漏判同因，合计 6 个 misses、4 个 false
callers）。用同一提交的这个文件重跑 TSA，答复是对的：调用方 `checkArrayGuards`
从第 313 行开始，调用点第 331 行，tree-sitter 给出的函数区间是 313–375 行。错在
评分器：扫描不带函数体提问，SQL 路径的 callers 行没有 `end_line`，花括号回退把
参数的对象类型 `guards: { ... }`（315–320 行）当成函数体，区间止于 320 行。答复里
`body.end_line` 的 352 是截到 40 行的显示窗口（`truncated: true`），也不是函数的
结束行。同一 PR 的首版还按换行转换后的文本量 grep 字节，CRLF 文件每个输出行少算
1 字节（Codex 评审指出）。花括号回退的第一版修正又被 Codex 两次指出回退：默认值里的
比较 `x = 1 < 2` 被当成泛型尖括号，默认值箭头函数 `cb = () => {}` 的体被当成函数体，
两者都让区间缩成第 1 行；当时与 tree-sitter 的对照样本里没有这两种写法。最终版对
308 个带花括号体的 TS/JS 函数与 tree-sitter 逐个比较：304 个一致（旧规则 302 个），
没有一个变差；其中带名字、TSA 会列为调用方的定义 242 个，241 个一致（旧规则 239 个）。

### Lessons learned

1. 记分板报出谎报或漏判时，先用同一提交的同一文件重跑 TSA，并用 tree-sitter 等
   另一条路核对调用方区间，再判断错在 TSA 还是评分器。
2. 评分器在答复之外推断的量（调用方区间、行号）要有自己的对照测试；改动花括号
   配对这类启发式之后，要拿一批真实函数与解析器结果逐个比较，确认没有一个变差。
   真实样本覆盖不到的写法（默认值里的比较、默认值箭头函数）要另写成用例，因为
   “与样本全部一致”不等于没有回退。
3. 要与外部工具逐字节对照的量（grep 输出字节），读入时不能转换换行；评分用的读入
   与量成本用的读入可以分开。
4. 答复里截断的显示窗口（带 `truncated` 的 `body.end_line`）不是定义的区间，不能
   当作覆盖范围。

### Required guardrail

`tests/known_answer/test_scorer.py` 的 `test_a_ts_*` 区间用例（对象类型参数、泛型
约束、默认值里的比较、函数与方法的默认值箭头函数、调用实参里的箭头函数）钉住花括号
回退；
`tests/known_answer/test_grep_cost.py` 的 CRLF 读入用例与真实 `git grep` 对照用例
（夹具含 CRLF 文件）钉住 grep 字节；`tests/known_answer/test_scoreboard_merge.py`
钉住缺组即失败、不写 pin，以及 `--expect` 与扫描矩阵的 label 一致。

## 2026-12 — 抽样的“唯一定义”只数了类方法，同名的模块函数漏掉

### Context

#2181 首次夜间运行（run 52008181701）在 rich 组记下 1 个假调用方：`Progress.track`
的裸名提问把 `test_track` 列为调用方。逐条审阅 32 个漏判与假调用方后确认这不是 TSA 的
错：`rich/progress.py` 里还有同名的模块函数 `track`（第 104 行），裸名提问本来就指向两个
定义，TSA 返回两者调用方的并集。抽样器 `scripts/wrong_complete/candidates.py` 声明只取
“整个仓库只有一个定义”的名字，但计数只数类方法，模块函数与嵌套函数不在内。修正后用同一
提交的 rich 源码对比两个种子各 40 个目标：种子 20261024 换掉 2 个（`Progress.track`，以及
同样与模块函数 `cells.cell_len` 同名的 `Text.cell_len`），其余 38 个与顺序不变；种子
20261101 不变。

### Lessons learned

1. 抽样器声明的筛选条件（“只有一个定义”）要用覆盖全部定义种类的计数来实现，并有用例
   钉住；只数一种定义会让有歧义的目标混进来，记分板随之报出不属于 TSA 的假调用方。
2. 修改已审阅基线所用的抽样时，把新条件放在打乱之后，其余目标与顺序不变，只需重审被
   替换进来的目标；并用真实源码对比改前改后的抽样结果确认这一点。
3. 计数时要按 Python 源文件自己的编码规则读取。按 UTF-8 文本解析会跳过带 BOM 或用
   PEP 263 声明其他编码的合法文件，其中的同名定义就被漏数（PR #2190 评审 44f5e6b4）。
   把原始字节交给 `ast.parse` 即可。

### Required guardrail

`tests/known_answer/test_candidates.py` 钉住三点：与模块函数同名的方法不被抽中；排除发生在
打乱之后，其余抽样结果与顺序不变；带 UTF-8 BOM 或 PEP 263 Latin-1 声明的文件也被枚举和计数。

## 2026-12 — Windows 冷目录的大小在枚举后才变成真实值，认证扫描把它当成目录变化

### Context

#1993 在 Windows 11 上对 Elasticsearch 全仓（29,908 个支持文件、13,277 个目录）做全量
索引，第 4、5 次都不发布：认证扫描以 `dir_identity_changed` 结束。诊断钩子记下 571 和
2,739 个目录在“扫描时”与“整遍结束后复核时”只差 `st_size`：扫描时为 0，复核时为 4096
或更大；mtime、ctime、inode 都相同。只读实验：在 1 小时以上未访问的 ES 源码树上，对每个
目录先读大小、再枚举、再读，13,099 个目录中 3,380 个从 0 变成真实大小；紧接着第二遍
0 个变化；`os.lstat` 与 `GetFileInformationByName` 每次结果相同。小仓库从不出现，推定是
因为一遍扫描中它们的目录都还“热”。

第一版修复（PR #2198 `07c80c80`）把目录大小整个移出身份。负责人评审指出：扫描后新增
文件，同时目录 mtime 被恢复、其余身份字段不变时，原本能区分的 4096 → 8192 也会被忽略，
可能漏掉新文件。最终改为：只差大小时重新列出目录项，与扫描时所见比较。

### Lessons learned

1. 内容没变，文件系统元数据也可能在两次读取之间变化：Windows 上目录的大小取决于目录
   近期是否被打开过。把一个字段放进“身份”之前，要在冷、热两种状态下各读一次，确认它
   稳定。
2. 小仓库上的绿色不代表大仓库：冷热状态与规模相关，只有在大仓库上真实跑一遍才看得见。
3. 发现某个字段不稳定时，不要直接丢掉它。先问它原来能区分哪些真实变化（这里是 mtime 被
   恢复时新增的目录项），再用更直接的证据（目录项清单）替代，而不是放宽到不再检查。

### Required guardrail

`tests/unit/test_portable_source_walk_1835.py`：
`test_directory_size_settling_after_its_listing_is_not_a_change` 与
`test_scope_root_size_settling_after_its_listing_is_not_a_change` 钉住“只差大小且目录项
不变时仍认证”；`test_entry_added_behind_a_size_only_change_is_flagged` 钉住“只差大小但
目录项变了，即使 mtime 被恢复也判为不安全”。

## 2026-12 — develop 的 CI 只比较本次推送，被取消运行中的代码改动在后一次文档推送后显示为绿

### Context

#2199 统计 develop 最近 100 次推送 CI（2026-12-05 至 12-27）：cancelled 53、failure 11、
success 36。`ci.yml` 的推送路由只比较本次推送的 `before..sha`，而同一分支的新推送会取消
进行中的运行。实测 2 例：`a34e1e74`（27 个文件，含 `tree_sitter_analyzer/__main__.py`、
`pyproject.toml`）的运行被取消，之后只改 README 的 `ea0119e0` 被判为只改文档，运行
50937415674 跳过测试矩阵并判为 success；`1af1cd7e`（含工作流、脚本和测试）之后的
`885bd3f5` 运行 51933582492 同样如此。develop 是绿的，但这些代码改动没有被任何成功的
测试矩阵验证过。

### Lessons learned

1. 会被取消的验证，其“改动集合”必须从上一次成功的验证算起，而不是从上一次触发算起；
   否则取消就等于丢弃改动，后续的成功不代表它们。
2. 找不到可比较的基准（没有成功记录、基准不在 HEAD 的历史中、git 出错）时要按完整验证
   处理，不能退回到更小的差异。
3. 判断 CI 是否可信，不能只看最新一次的结论，要看每个改动是否被某次成功的运行覆盖。

### Required guardrail

`scripts/ci_route.py --changed-since` 与 `.github/workflows/ci.yml` 的 route 作业；
`tests/unit/test_ci_routing.py` 钉住上次成功以来的全部改动、无法比较时路由全部跟踪文件，
以及 develop 推送的基准查询。

## 2026-12 — change-impact 只看导入和文件名，按路径读取被改文件的测试没有被选中

### Context

#2199 D2 回测（2026-12-13 至 12-27，220 次 PR 的 CI 运行，Dogfood PR Check 记录的 219 份
change-impact 选择）中，测试矩阵有 10 个失败事件（PR head × 测试文件）：5 个被选中，3 个是
重跑即通过的不稳定测试，1 个原因不明，1 个由 PR 引起却没被选中。那一个是 #2118：它改了
`tree_sitter_analyzer/mcp/server.py`，而 `tests/unit/mcp/test_refactoring_suggestions_tool.py`
用 `PROJECT_ROOT / "tree_sitter_analyzer" / "mcp" / "server.py"` 把该文件当样本读取并断言
1 条建议，CI 运行 50637526526 中得到 `assert 2 == 1`。导入图看不到这种依赖。在 develop
`3da37123` 上只改 server.py 一行，change-impact 选出 43 个测试文件，策略是 `single_command`
（不带完整套件），也不含该测试。回测的第一版只读 `focused_test_command`，把多步策略的选择读成
0 个，得出 30 条记录中 27 条漏选；按全部 `verification_steps` 重算后才是上面的数字。

### Lessons learned

1. 测试对源码的依赖不只有导入。把源文件当作样本数据按路径读取，改动同样会让测试失败；只按导入
   和文件名选测，按选择验证就是假绿。
2. 选测的漏选率要用真实失败回测：按 PR head 与测试文件合并计数，先排除重跑即通过的不稳定测试，
   并把始终运行的作业（Docs Check 等）单独列出，否则比例没有意义。
3. 读工具输出前，先确认字段在各种策略下的含义：`focused_test_command` 只在
   `focused_then_default` 策略下有值，多步策略的选择分散在 `verification_steps` 里。
4. 扫描测试源码时按文件自己的编码解析（同 PR #2190 的教训），否则带 BOM 或 PEP 263 声明的
   测试会被漏看。
5. 本 PR 第一次推送时，CI 的 `tests/contracts/test_iterative_tree_walk.py`（#2075）因两个辅助
   函数自调用而失败。本地只跑了 change-impact 选出的测试；这个契约测试扫描整个包，不在选择中，
   而工具自己的建议还有第二步完整套件。扫描整个包的契约测试也是选测看不到的依赖：只跑选出的
   测试时，要把它们一起跑；#2199 改判定之前，也要把这类依赖算进去。

### Required guardrail

`tests/unit/test_change_impact_path_refs.py` 钉住：六种静态路径写法（斜杠拼接、整串字面量、
os.path 的 join、单参数与多参数的 Path 构造、joinpath）及 joinpath 与斜杠的混合拼接都会选中读取被改文件的测试；单独的文件名、其他目录的
同名文件、含变量的路径段都不算；带 BOM 或 Latin-1 声明的测试照常解析；经
`_build_change_impact_result` 的完整响应中，`tests_to_run` 含该测试。
