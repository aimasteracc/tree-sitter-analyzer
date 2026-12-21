# 调用方完整性审计与直接构造接收者

## 基线与验收

使用 callers_gate 清单固定的五个仓库和目标。按仓库、文件、限定名、查询模式对齐，
同时核对完整与紧凑输出。987 次查询中 253 complete、261 incomplete、473 unknown。
unknown 覆盖 242 个仓库内目标，含 241 次限定名和 232 次裸名。空调用方列表不能证明无人调用。

|仓库|unknown / 总数|
|---|---:|
|Axios|44 / 214|
|Gson|60 / 215|
|Hono|89 / 152|
|KotlinPoet|158 / 228|
|Zod|122 / 178|

按完整 reasons 集合互斥计数。N 表示只有名字匹配，I 表示入边未解析，
D 表示声明文件中的未解析调用仍不能排除。NID 164、ND 66、N 58、NI 32、
D 29、ID 5、I 4，合计 358。其余 115 条为属性读取 48、覆写分派 32、
非调用引用 21、符号未定义 8、装饰器潜在注册 6。194 次可列全待查点，
187 次没有站点清单，92 次被截断，不能用显示的前几个站点替代全集。

Zod 的同名 _parse 和 getter 读取、KotlinPoet 的多态覆写和注册、Hono 的动态接收者
需要不同证据。先处理 Gson 的直接构造。索引保留了 new GsonBuilder().setPrettyPrinting
的接收者表达式，但变量类型绑定和按名称回退都不能证明该表达式的类型。

## 约束

- 两条查询路径均从已有索引识别 Java 直接无参构造。要求包或显式导入可确定类型、
  项目内唯一类型定义、所属文件及唯一方法声明相符。保留已有更强的持久化证据。
- 外部同名类、重载、匿名类、链式返回值和重复定义不得据此升级。裸名和限定名都验证。
  逐条核对新增调用者，不更改完整性门槛或裁剪未解决站点。
- 以同一 Elasticsearch 索引验证冷进程和常驻 CLI/MCP。记录冷热分布、内存和答案差异。
  不跳过文件变化检查，不以响应缓存代替查询。

## Kotlin 的第二个根因

KotlinPoet 的声明文件待查列表中出现了 lazy(NONE)、require(...) 和半段三引号示例代码。
语法树会将带括号和尾随 lambda 的调用包装两层，外层没有第二次调用。
旧提取器还会在接收者正文的首个小于号处裁断，破坏真正的方法名。
只跳过带实参列表的内层调用外面的尾随 lambda 包装，继续遍历内层和 lambda 体。
构造类型才去掉泛型，保留返回函数再次调用、泛型链、字符串中的代码和 Swift 的现有语义。
重新索引 KotlinPoet 后比较所有目标，旧索引须重建才能得到这项修复。

## 冷读取和长尾

Elasticsearch 一跳 createIndex 的 SQLite 跟踪显示，逐文件读取 imports_json 引发百余 MiB
读入。Java 导入由 ast_imports 的包与类型记录处理，不能把 import org.example.X 的 org
当作 Python 顶层模块。验证按需路径不读原始 Java 导入、跨包实际调用仍被绑定。
在 Linux 大目录上连续 96 个略慢的本地 stat 就足以引发余下数万次读取的线程竞争。
模拟每项 16 微秒仍走串行，50 微秒切换并行，验证顺序、缺失、重复和变更检测。

## 混合语言回归

混合项目的导入测试暴露了确定误报。Use.java 的裸调用 target() 会因全仓唯一同名定义，
被持久化到 lib.py。要求 Java 全局回退沿用项目语言兼容规则，旧索引中的已知跨语言
错误目标也不能进入确定调用者，Python 的真实导入继续生效。

## 回放与证据

以 develop 68eb0ade 为基线。Java 的 8 个目标、16 次查询从 unknown 进入 incomplete。
setPrettyPrinting 从 0 到 14 个确定调用者，registerTypeAdapterFactory 从 0 到 19。
KotlinPoet 的 readMetadata、boundedBy、LineWrapper.emitSegmentRange 各两次从
incomplete 进入 complete。Kotlin 的 158 次 unknown 数量未变，多个目标移除错误调用边后
仍受覆写、非调用引用和注解约束。不能按消除的原因个数计算覆盖提升。

复现时在每个固定版本仓库用 `--full-index --full-index-mode full --format json`，
用 benchmarks.callers_gate.query.compute_side 分别取全量和紧凑答案。
对每个仓库的两个结果按以下规则审计，再用 oracle_truth 核对可用标签与紧凑输出。
未提供 GT2 数据时，不宣称通过完整真值门禁。

```python
from collections import Counter

def align(rows):
    index = {(r["file"], r["qual"], r["mode"]): r["full"] for r in rows}
    assert len(index) == len(rows)
    return index

def compare(before, after):
    left, right = align(before), align(after)
    assert left.keys() == right.keys()
    reasons = Counter(tuple(sorted(r["completeness_reasons"]))
                      for r in left.values() if r["completeness"] == "unknown")
    changes = Counter((r["completeness"], right[k]["completeness"])
                      for k, r in left.items())
    return reasons, changes
```

Elasticsearch 12601b3 的同一 29,908 文件索引，Linux。独立 CLI 进程启动前仅对
index.db 请求 POSIX_FADV_DONTNEED，不等同于整机断电或从头建库。各三次交错采样，
createIndex 读入中位数 487.0 → 405.5 MiB，耗时 5.406 → 5.443 秒，
createShard 耗时 4.178 → 3.249 秒，后者优化组最慢 9.787 秒。
常驻服务每组两轮，各轮去掉预热后分别取 20 次 createShard，P95 取排序第 38 项。
CLI 702 → 489 ms，MCP 349 → 323 ms。每个入口与对应基准 JSON 相同。
样本量有限，慢盘、其他平台和其他查询须独立验证。

## 继承重载的反例

若 Base 声明 m()，Foo 继承 Base 且仅声明 m(String)，new Foo().m() 不能证明
Foo.m(String) 被调用。方法名在本类唯一仍不够，祖先中存在同名方法、祖先不可解析
或属于隐式 Object 的方法时保留候选。对已知无同名方法的继承链继续允许绑定。

## Kotlin 显式形参与 when 分支

KotlinPoet 的 CodeWriter.emitLiteral 把同一个 o 交给多个同名 emit。
每个单一正向 is 分支只在该分支直接调用处提供类型证据。另一类证据来自
函数显式声明的简单形参类型。两者都复用 annotated_receiver，保留其他候选。

- 仅接受普通标识符、同包唯一的顶层类型和唯一可见成员。按位置、实参名和默认值
  核对参数。父类的同名成员或未能查清的父类、导入冲突、扩展与重载都应放弃绑定。
- 不把否定、多条件、其他接收者、遮蔽变量、嵌套 lambda 或泛型形参提升为确定调用。
  提取版本更新后，增量修改包或方法签名也必须让旧绑定失效。
- 用真实全量索引核对限定名、同名无关类、增量刷新。重放固定五仓 987 项，
  逐项核查新增和消失的调用者，继续区分 unknown、incomplete 和 complete。

## 编辑后关系的一致性

借鉴 [Rattle 增量引擎](https://github.com/anthropics/rattle/tree/main/rattle/compiler/engine/src)
的读依赖与结果不变判定，分开验证两件事。源文件新鲜度决定要不要重读，
重读后的语义证据决定能否复用下游计算。现有文件、名字和祖先范围仍是安全回退。
第一阶段只建立差分门槛，不跨版本复用查询答案。

同一源码分别走已预热的刷新图、按需一跳图和独立目录从零重建的全图。
先查再编辑，新增、删除调用文件、修改基类、只改方法体四种编辑分别验证，
比较确定和可能的调用双方及定义位置。用手工标注的直接调用和继承调用
校验全图本身。允许结构变化触发全图回退，要求记录实际路径。
后续引入查询依赖时须包含先前未命中的名称和候选集合，读取记录不完整时重算。

扩展接收者可能使用另一文件中的类型别名，别名与扩展分开声明时同样要检查。
if 内的类型收窄、前置否定退出及显式转换均可让形参出现额外重载。
只在未跨越这些条件时使用原声明。原有 when 的证据仍局限于单个正向分支。
