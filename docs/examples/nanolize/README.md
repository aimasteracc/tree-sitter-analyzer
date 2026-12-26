# 用 Nanolize 回放 Graph Studio 的调用位置

只对已审查、可信的本地 Git 提交运行。检查会以当前用户权限执行基线和候选代码。临时目录用于隔离文件，不能提供安全沙箱。命令不启动模型、不请求凭证、不自动修复。

需要 Bash、Git、tar、uv、Python 3.12。以下在 TSA 仓库根目录执行。先确认本地有基线提交和待比较提交。浅克隆缺少基线时须先补齐历史。

```bash
git cat-file -e '69f76a6bbefb48b456cdfafc7a25b42e5095ce45^{commit}'
uv sync --frozen
env_dir=$(mktemp -d)
uv venv --python 3.12 "$env_dir/venv"
uv pip install --python "$env_dir/venv/bin/python" \
  'git+https://github.com/NVlabs/nanolize.git@1b8111569a59b7724fa32d254f68d874301b0a79'
export NANOLIZE="$env_dir/venv/bin/nanolize"
```

安装依赖需要联网。若已有独立安装，可将 `NANOLIZE` 指向其可执行文件。TSA 默认使用仓库的 `.venv/bin/python`，可通过 `TSA_PYTHON` 指向其他已准备好的解释器。

```bash
bash docs/examples/nanolize/verify.sh --allow-execution HEAD
```

可将 `HEAD` 换成已在本地的提交、标签或分支。脚本只读取提交，忽略工作区未提交的修改。先在固定基线 `69f76a6` 上冻结并重复运行检查，再把临时副本导出的调用行号加一，确认 Nanolize 将第 8、5 行变成第 9、6 行判为 `regressed`。最后还原到候选提交重新执行同一份检查。只有负对照准确检出且候选返回 `checks_passed` 时，脚本才会成功退出。

检查比较三处结果中的稳定字段。CLI 导出的 Graphology 和两次服务初始化后取得的图都应保留 `entry → middle` 第 8 行、`middle → target` 第 5 行。CLI 查询 `target` 的直接调用者应返回第 5 行的 `middle`，置信等级为 `proven`，完整性为 `complete`。

这个版本的 Nanolize 对完整仓库生成的基线记录超过 32 MiB 限制。示例只归档 `tree_sitter_analyzer/` 与 `pyproject.toml`，使用同一环境比较两个版本，临时记录在退出时清理。通过仅代表该样例保留约定的调用证据。浏览器交互、其他语言、依赖版本变化和性能仍需独立验证。
