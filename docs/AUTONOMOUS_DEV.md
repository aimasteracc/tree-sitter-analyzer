<!-- HISTORICAL RECORD — file paths in this document reflect the codebase as of 2026-04. Some paths may no longer exist. Do not update them; they are intentional historical references. -->
# Autonomous Development Architecture

Single source of truth for the project's "self-driving" pipeline. Updated
when components change, not when sprints land.

## TL;DR

The pipeline has 4 layers. Each layer is a precise commitment about
**which decisions a human still makes**. Today the project sits at
**Level 1.5** with a clear path to Level 2.

```
Level 4 ─ Full unattended       agent writes + CI + auto-merge + canary + auto-rollback
   ↑
Level 3 ─ Auto-merge trivial    agent writes + auto-merge ONLY when risk=trivial classifier agrees
   ↑
Level 2 ─ Cron-scheduled PRs    cron → agent → PR (NEVER merged) → human reviews
   ↑
Level 1.5 ─ One-click brief     scripts/auto_sprint_brief.py prints a paste-ready prompt
   ↑
Level 1 ─ On-demand single      human triggers, agent does one work item, opens PR
   ↑
Level 0 ─ Discover only         agent never writes code; writes a daily backlog to the run summary
```

## What's wired today

| Component | File | Layer it serves |
|---|---|---|
| Self-audit CLI bundle | `scripts/auto_review.py` | L0, L1, L2 |
| Daily backlog cron | `.github/workflows/auto-sprint.yml` | L0 |
| Brief generator | `scripts/auto_sprint_brief.py` | L1.5 |
| Execute workflow | `.github/workflows/auto-sprint-execute.yml` | L1.5 (mode=brief), L2 (mode=claude-code) |
| 负责人派工入口（默认关闭，待启用；见下文） | `.github/workflows/tsa-lead-handoff.yml`、`scripts/tsa_lead_handoff.py` | L1 |
| 18 plugin golden masters | `tests/regression/test_plugin_golden_masters.py` | L2 quality gate |
| Change-impact analyzer | `--change-impact` MCP/CLI tool | L1+ quality gate |
| Project-health grader | `--project-health` MCP/CLI tool | L0 backlog, L2 regression check |
| Code-pattern detector | `--code-patterns` MCP/CLI tool | L0 backlog, L2 regression check |

## The non-negotiable safety contract

Across **every layer**, agents must:

1. **Never** pass `--no-verify`, `--dangerously-skip-permissions`, or any
   flag that bypasses the project's pre-commit hooks. If a hook fails,
   the agent stops and surfaces a diagnosis. Only humans may use
   `--no-verify`, and only with a `Note on --no-verify` commit-message
   section explaining why.
2. **Never** push to `main` or `master`. Only to feature branches.
3. **Never** auto-merge. Even at Level 3 the merge is gated on a
   classifier-confirmed `risk: trivial` label AND on three green gates
   (tests + golden masters + change-impact).
4. **Never** commit secrets (`.env`, credentials, anything matching
   `.secrets.baseline`).
5. **Stay in scope.** The brief specifies which files an agent may edit.
   Scope creep is filed to `docs/AUDIT_FINDINGS_*.md`, not silently
   absorbed.
6. **Bail-out triggers** (the agent must stop and report):
   - same test fails 3 times after edits
   - any file grows past 800 lines as a result of edits
   - mypy on the changed files reports **new** errors (not pre-existing)
   - `--project-health` overall grade drops vs the baseline measured
     before the edit
   - the agent cannot find a green-light path within its time budget

## Level-by-level: what's required to advance

### Level 0 → 1: human-triggered single work item

**Status: ✅ done.** A human runs:
```bash
uv run python scripts/auto_review.py --max-items 5 --out /tmp/plan.json
uv run python scripts/auto_sprint_brief.py --plan /tmp/plan.json --index 0 \
  | pbcopy   # macOS — paste into a fresh Claude Code session
```

### Level 1 → 1.5: one-click brief generator

**Status: ✅ done.** `auto_sprint_brief.py` produces a self-contained,
paste-ready brief with:
- the specific file + grade + signal
- recommended discovery commands
- a baseline-snapshot recipe
- the verification gate (tests + golden masters + mypy on changed files)
- the bail-out triggers

The brief explicitly forbids `--no-verify` and `--dangerously-skip-permissions`.

### Level 1.5 → 2: cron-scheduled PRs (no human prompt needed)

**Status: 🟡 wired but opt-in.**

`.github/workflows/auto-sprint-execute.yml` has two modes:

- **`mode=brief` (default, free).** Workflow uploads the brief as an
  artifact + writes it to the run summary. Operator copies into
  Claude Code locally. This is Level 1.5 with a GitHub-resident brief.

- **`mode=claude-code` (needs `ANTHROPIC_API_KEY` repo secret).** Invokes
  `anthropics/claude-code-base-action` with the brief, allowed-tools
  restricted to `Bash(uv run *), Bash(git add/diff), Edit/Write/Read/Grep/Glob`
  (no push, no merge). Successful runs open a PR against the current
  branch with the brief as PR body. **A human merges.** This is Level 2.

To turn on Level 2:

1. Settings → Secrets and variables → Actions → New repository secret
   `ANTHROPIC_API_KEY`.
2. Actions → Auto-Sprint Execute → Run workflow → mode=claude-code.
3. Watch the run. If the PR opens green, merge. If it fails, the artifact
   tells you exactly what the agent saw.

To extend Level 2 from manual dispatch to true cron, add a `schedule:`
block to `auto-sprint-execute.yml` — but only after you've watched
~5 manual runs end-to-end and trust the gate.

### Level 2 → 3: auto-merge trivial work items

**Status: 🔴 not started.** Needs:

1. **A risk classifier.** Either rule-based (e.g. `risk=trivial` when
   diff touches only `tests/`, only docs, only known dead-code files
   identified by `vulture` / `ts-prune`) or learned (an Anthropic call
   that reads the diff and emits a JSON `{risk: trivial|medium|high}`
   with cached results).
2. **A 3-green gate.** Before auto-merge: `pytest -q` clean + golden
   masters clean + `--project-health` grade unchanged.
3. **A 24-hour soak.** Auto-merged PRs land in a `staging` branch that
   merges to `main` daily after CI passes there too.
4. **Comprehensive audit trail.** Every auto-merge writes an entry to
   `docs/AUTO_MERGE_LOG.md` with the diff stats + gate results.

### Level 3 → 4: full unattended

**Status: 🔴 not started.** Adds, on top of L3:

1. **Canary monitoring** of the released PyPI package — error rate, MCP
   tool execute latency. The existing `--project-health` is not enough;
   need post-deploy telemetry from real users.
2. **Auto-rollback.** If canary detects regression within 24 h of an
   auto-merge, the workflow opens a revert PR and marks the original
   commit's audit-log entry as 🔴.
3. **A community-trust threshold.** Stars + active maintainers above
   some bar before unattended makes sense for the public; the cost of a
   bad auto-merge on a 31-star project is community trust, not just code.

For an open-source project, **Level 3 is the realistic ceiling** —
the human review gate is also a community signal and you don't want to
trade that away. Level 4 makes more sense for closed/private projects.

## 负责人派工入口（tsa-lead-handoff，#2165）

**状态：待启用。** `issue_comment` 触发的工作流只从默认分支 `main` 运行。
本工作流合入 `develop` 后，要随下一次发版进入 `main` 才会被触发；在那之前
设置仓库变量也不会运行。

维护者在 GitHub 上把**一项**任务交给 Claude Code：在 Issue N 上新发一条派工
评论 → 门禁核对 → Claude Code 从 `develop` 开 `feature/tsa-lead-N-vK`，向
`develop` 提交一个 PR，并在 Issue N 回报。等待时不调用模型。PR 的评审、合并
和发版仍按现有规则由人来做。

| 部件 | 文件 |
|---|---|
| 工作流（`gate` 与 `live` 两个作业） | `.github/workflows/tsa-lead-handoff.yml` |
| 门禁：纯函数判定与提示词，只用标准库 | `scripts/tsa_lead_handoff.py` |
| 测试：判定、命令行、工作流约定 | `tests/unit/test_tsa_lead_handoff.py` |

### 交接协议

维护者和 Claude 都以 `aimasteracc` 发言，只靠评论**第一行**的标记区分。

| 谁 | 第一行 | 作用 |
|---|---|---|
| 维护者 | `<!-- tsa-lead:dispatch:v1 issue=N version=K -->` | 派工。只算在 Issue N 本身新发的评论 |
| 维护者 | `<!-- tsa-lead:<id> -->` | 交接与评审意见：会被读取，从不派工 |
| Claude | `<!-- tsa-claude:ack:dispatch:N:vK -->` | 在办记录（`live` 作业开始时发） |
| Claude | `<!-- tsa-claude:report:dispatch:N:vK -->` | 完成、停止或失败的回报 |

门禁只在下表全部成立时接单，否则把原因代码写进运行摘要：

| 条件 | 不成立时的代码 |
|---|---|
| 事件是新建评论（不是编辑或删除） | `not-created` |
| 仓库全名与运行仓库一致，且整数 ID 为 `1028849208` | `repo-mismatch` |
| 评论作者和发件人都是 `User`（不是机器人） | `bot` |
| 评论作者和发件人都是 `aimasteracc`，且各自的整数 ID 均为 `190050735` | `not-maintainer` |
| `author_association` 是 `OWNER` | `not-owner` |
| 评论在 Issue 上，不在 PR 上（含 fork 的 PR） | `pull-request` |
| Issue 由维护者本人打开，核对 `User`、登录名及整数 ID `190050735` | `issue-not-maintainer` |
| Issue 未关闭 | `issue-closed` |
| 第一行不是 `tsa-claude` 回复 | `claude-reply` |
| 第一行恰好是派工标记（N、K 为不带前导零的正整数） | `malformed-marker`、`lead-note`、`marker-not-first-line`、`no-marker` |
| 标记里的 N 等于所在 Issue 的号 | `issue-mismatch` |
| 已查过去重事实（没查就不接单） | `dedup-unchecked` |
| 分支 `feature/tsa-lead-N-vK` 不存在 | `branch-exists` |
| 没有以该分支为 head 的 PR（开或关） | `pull-request-exists` |
| 没有第一行是 `tsa-claude:ack:dispatch:N:vK` 的在办记录。只认维护者（id 190050735，`User`）或本工作流的 Actions 机器人（`github-actions[bot]`，id 41898282，`Bot`）发的，按数字 id 与类型认；外人照抄这行文字不算 | `ack-exists` |

失败不会自动重试，`live` 作业只发一条失败回报。要重做，用新的 `version` 重新派工。

### 启用与停用

仓库变量 `TSA_LEAD_HANDOFF_MODE`（Settings → Secrets and variables → Actions → Variables）：

| 值 | 行为 |
|---|---|
| 未设置或 `off` | 两个作业都跳过 |
| `dry-run` | 只跑 `gate`：判定写进运行摘要；只读权限，不碰密钥，不调用模型，不写仓库 |
| `live` | `gate` 接单后，`live` 作业在锁内复查去重、发在办记录，再调用 Claude Code |

```bash
gh variable set TSA_LEAD_HANDOFF_MODE --body dry-run   # 试运行
gh variable set TSA_LEAD_HANDOFF_MODE --body live      # 上线（先过下面的清单）
gh variable delete TSA_LEAD_HANDOFF_MODE               # 停用（或设为 off）
gh workflow disable "TSA Lead Handoff"                 # 连门禁也不跑
```

### 上限

- 超时：`gate` 5 分钟，`live` 60 分钟（`timeout-minutes`）。
- 调用：每次派工最多运行一次 Claude Code，`--max-turns 60`。没有派工、重复派工、
  被拒的派工都不调用模型。
- 并发：`live` 作业在并发组 `tsa-lead-handoff` 里，一次一个。排队时 GitHub 只保留
  最新一条待办，被挤掉的派工不会重试。
- 授权：只用仓库密钥 `CLAUDE_CODE_OAUTH_TOKEN`（订阅额度）。它为空时 `live` 作业
  报错停止，不改用其他授权。
- 工具：`--permission-mode default` 加允许列表，列表外的工具一律被拒。只能推
  `feature/tsa-lead-N-vK`、向 `develop` 开 PR、在 Issue N 评论。允许列表防的是
  失误，不是沙箱：测试命令本身就能运行仓库代码。真正的边界是作业的 `GITHUB_TOKEN`
  权限（contents、issues、pull-requests 写）和分支保护。
- 本入口改不了 `.github/workflows/`：`GITHUB_TOKEN` 没有 workflows 权限，这类推送会被拒。

### 上线清单（维护者逐项确认）

1. 确认 `live` 模式可以使用现有的 `CLAUDE_CODE_OAUTH_TOKEN`。
2. 发版把本工作流带进 `main`。
3. `dry-run`：发一条派工，看运行摘要里的判定。顺带记下 `via_app`：webhook 是否带
   `performed_via_github_app` 目前未确认，门禁只记录、不依赖它。
4. 首次 `live`：一条受控任务对应一个可追溯的 PR（`feature/tsa-lead-N-vK` →
   `develop`，标题带 `[TSA-Lead]`，正文关联 #N）。检出用了 `persist-credentials: false`，
   推送凭据要靠该 action 用 `github_token` 配置的 git 认证；agent 模式下是否配置未确认，
   推送失败时作业只发一条失败回报。
5. 实测 PR 检查能否接上：用 `GITHUB_TOKEN` 开的 PR 不会自动触发 `pull_request`
   工作流（GitHub 的规则），`develop` 要求的检查不会自己跑。接法（未实测）：维护者
   手动触发一次，或改用 Claude GitHub App 的令牌（本仓库是否已安装未确认）。
6. 本地会话的轮询和 `live` 模式不要同时处理派工标记，否则可能重复开工。

## Operator quick reference

| I want to… | Do this |
|---|---|
| See today's backlog | Open the latest Auto-Sprint run summary (artifact `auto-review-plan`), or run `auto_review.py` |
| Take one work item myself | `auto_sprint_brief.py --index 0 \| pbcopy`, paste into Claude Code |
| Let CI write a paste-ready brief | Actions → Auto-Sprint Execute → mode=brief |
| Let an agent do it end-to-end | Add `ANTHROPIC_API_KEY` secret, Actions → mode=claude-code |
| Stop everything | Actions → disable the workflow, or revoke `ANTHROPIC_API_KEY` |
| Accept a deliberate golden-master change | `TSA_UPDATE_GOLDEN=1 uv run pytest tests/regression/test_plugin_golden_masters.py` |
| Find pre-existing issues to triage | Run `uv run python scripts/auto_review.py --max-items 20` to surface the current backlog. |

## Pattern memory (ruflo)

The audit + sprint history is persisted to ruflo memory and ReasoningBank:

| Namespace | Key | Use |
|---|---|---|
| `project-context` | `tree-sitter-analyzer/audit/2026-05-20` | Overall audit posture |
| `project-context` | `tree-sitter-analyzer/perf-1/route-cache` | PERF-1 implementation notes |
| `project-context` | `tree-sitter-analyzer/audit-pass-2/perf-and-tests` | Pass-2 results |
| ReasoningBank pattern | `audit-workflow` | Reusable dogfood-first audit recipe |
| ReasoningBank pattern | `performance-optimization` | Generic filesystem-walker tuning recipe |

A future session can `memory_search("audit posture")` or
`agentdb_pattern-search("performance optimization")` to recover this
context instantly.
