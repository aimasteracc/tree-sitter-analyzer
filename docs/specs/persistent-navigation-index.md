# 持久化一跳导航目录（#2081）

## 场景与契约

Elasticsearch 上进程重启后第一次查询 IndicesService.createIndex 会读取约 5 GiB，包括全局符号投影、匿名类、包名和再导出信息。完整索引发布时可预先提取这些小字段。

* full-index 在封存前为大库生成同库目录。主表仍是事实来源，目录和摘要在私有事务中一起完成。只读查询不建表，不改旧版本。
* 只接受当前发布版本、数据库路径（已认证的只读内存副本除外）、格式和按顺序计算的内容摘要均匹配的目录。旧库、投影缺失、目录损坏或换代时退回原有解析。摘要只检测意外损坏。
* 保存原始文件与声明顺序。按边涉及的名称展开函数定义，保持重载筛选、继承、匿名类、包名和再导出语义。混合语言请求沿用原先的完整登记。CLI 与 MCP 共用驻留目录和有界视图。
* 对照相同源码和查询的完整 JSON。全仓发布后释放测试库文件页缓存，新进程执行 callers，记录实际读入量、墙钟与进程峰值 RSS。目标为首查低于 10 秒和峰值低于 512 MB。单列建索引耗时、热查询与多名称驻留开销。

## 发布与回退

目录只在 full-index 的完整或增量模式写入，默认阈值为 256 MiB。其他写入入口即使复制了旧表，也不会复用上一代的目录。目录写入出错时回滚可选表，原来的主库封存和发布校验仍然执行。格式变化时递增 `_FORMAT`，无需迁移旧库。

在主库清单认证前通过保存点写入目录，目录纳入同一认证根。每个数据块按最多 512 KiB 切片，读取时先合并连续同名切片，再核对内容。

SQLite 表 `navigation_index` 的第 0 行记录发布代号、格式和 SHA-256 摘要。其余行按主键排列，每个标签和数据块使用 8 字节大端长度前缀计算摘要。启动时顺序读入目录，函数按名保留 JSON 字节。查询时只解码命中的组，按文件序号和声明序号合并。类型目录包含没有方法的类，函数文件表只包含有定义的文件。Python 基类按顺序保留项目类与外部类，Java 的方法位置和导入仍按访问的文件读取。改名导入与 ES 模块使用局部索引，空别名不进入候选集。大库一跳查询对已发布的只读连接关闭文件映射，页缓存目标为 8 MiB，不改写入连接。零调用方查询用覆盖索引读取全仓文件戳记，保留原有源码复核和超时规则。

## 复测

在 Elasticsearch 检出目录运行以下命令。首次索引可以将 incremental 改为 full。测试库在独立目录中生成，不清理系统全局缓存。

```bash
python -m tree_sitter_analyzer --full-index --full-index-mode incremental --full-index-max-files 40000 --format json
TSA_RESIDENT=off python -m tree_sitter_analyzer --callers IndicesService.createIndex --format json
```

在 Linux 上每次计时前，从 `.ast-cache/index-generations/active.json` 取 generation_id，对对应 generations 子目录中的 index.db 单独调用 `posix_fadvise(..., POSIX_FADV_DONTNEED)`。用新进程计时并读取 wait4 的 ru_maxrss 和 ru_inblock。结果描述的是已建库、请求释放数据库文件缓存后的首查，不包括源码抓取、全仓解析和重启操作系统。另测常驻进程交替接收 CLI 和 MCP 请求。
