# Change Impact 对单词模块的测试选择

修改 `uql/output.py` 时，`test_uql_output.py` 和 `test_file_output_manager.py`
都命中 `output`。在有更强证据的项目里，只有一个词相同不足以推荐后者。
同时，`test_uql_tool.py` 经 `uql_tool.py` 实际执行了该模块，虽然文件名没有
`output`，也应入选。

## 适用范围

只收窄有明确归属的单词 Python 模块。例如 `pkg/render/output.py` 必须在原候选里
存在 `.../render/test_render_output.py`，并且该测试直接导入这个源文件。
目录、限定文件名和导入边三者缺一，沿用原有候选。其他语言、多词模块、
无证据的自动发现、文档、改动的测试文件和已有的包边界继续遵守原规则。

## 验收

1. 保留直接导入、精确名及其约定复数、同子系统测试、已有模块族和父模块证据。
   在其余仅碰巧同词的变体中，保留经一个中间模块导入源码的候选。
2. 若直接导入源码的 Python 模块以完整的子系统名加下划线开头，例如
   `render_api.py`，补选直接导入它的同名测试 `test_render_api.py`。
   需要两条真实的边。不得扩展到仅同名前缀、没有导入、其他包或任意传递依赖。
3. 使用已有的依赖图。只查候选和限定入口的邻接关系，不再扫描文件系统。
   索引构图和源码构图结果一致，Windows 分隔符不改变选择，混合改动取各文件的并集。
4. 用 `--change-impact-full --change-impact-include-details` 同时核对每个文件的
   `test_mapping`、完整的 `tests_to_run` 和实际验证命令。回放 UQL 改动时，对照
   原候选的 pytest 运行上下文，核实保留执行到目标模块的测试。静态推荐不承诺运行覆盖率。

## 解释每一条测试推荐

在 `23348e2a1` 上回放 `tree_sitter_analyzer/uql/output.py`，完整明细给出
5 个文件，却无法区分直接导入和通过工具入口入选的测试。调用方需要知道
每个改动为什么关联到某个测试，才能判断一个看似无关的推荐是否值得执行。

1. MCP `edit.impact` 的 `include_details=true` 和 CLI
   `--change-impact-include-details` 在有可运行推荐时返回
   `test_reasons[改动路径][测试路径]`。路径键与 `test_mapping` 逐项一致。
   同一个测试可以因不同改动而有不同理由。纯文档和自动发现提示不属于测试。
2. 每对路径只显示一项主要依据。优先级依次为 `changed_test`（改动的测试本身）、
   `direct_import`（测试直接导入源码）、`indirect_import`（通过一个中间文件）。
   间接导入须同时具备两条边，`via` 给出实际中间路径，多条已知路径取字典序最小者。
   例如 `{"reason":"indirect_import","via":"pkg/render_api.py"}` 表示
   测试导入该入口，入口再导入改动文件。只解释已用于选择的证据，不另做依赖遍历。
3. 文件名和路径启发式分别标为 `exact_name`、`plural_name`、`subsystem`
   （限定范围内保留的同子系统变体）、`name_variant` 或 `module_family`。
   这些理由和导入关系均不能证明运行覆盖率。
4. 不改变测试选择、排序、验证命令或测试文件快路径。默认摘要、未开启明细、
   禁用测试、无图且无映射及冻结快照不输出该字段。用索引图和源码图验证相同结果。
