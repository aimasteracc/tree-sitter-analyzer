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
