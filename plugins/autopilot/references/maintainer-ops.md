# autopilot 维护者与运维操作参考（发版、升钉与 PR CI 闭环）

> 本文档面向插件维护者与 Hub 协同操作；普通业务仓库日常开发无需加载，相关命令均通过插件 CLI 直接执行。

---

## 1. 单人一键插件发版（`release`）

按仓库 `.github/autopilot.yml` 的 `release` 契约执行或预演单人一键插件发版（Core 独占 `tag`、`publish_wait`、`record`）。

1. 先运行 dry-run 确认版本、目标 SHA 与步骤：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" release --repo . --version <X.Y.Z> --json
   ```
2. 在有效 `takeover.release: auto-confirm` 下准备好匹配的 `--confirm-file`，并按需传入 `--codex-marketplace <name>`（marketplace 名称，非目录路径）后再传 `--execute`（断点恢复传 `--resume`）：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" release --repo . --version <X.Y.Z> --execute --confirm-file <path> --json
   ```

---

## 2. 同步调用方 Workflow Hub SHA 钉刺（`sync-pin` / `upgrade`）

将仓库内 `.github/workflows/*.yml` 引用的 `haigeerlab/autopilot-hub` 40 位提交 SHA 与 `hub_ref` 统一升级为目标版本。

1. 先预览升级计划：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" upgrade --repo . --hub-sha <40-hex> --json
   ```
2. 确认后执行同步并提交（更新 workflow SHA 属 T4 变更，需人工审批）：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" sync-pin --repo . --hub-sha <40-hex> --execute --json
   ```

---

## 3. PR 后 CI 闭环观测与自愈协议

### 3.1 触发时机

- 凡当前会话新建 PR，或向已有 PR 分支追加推送提交后（无论低风险已挂 `gh pr merge --auto`，还是 T4 / `merge: human` 等待人工合并），**必须立即开启 PR CI 观测闭环**，禁止开完 PR 甩手结束。

### 3.2 观测机制与多宿主映射

> **触发层归宿主，状态机归插件**：三宿主根据自身运行时原生能力路由触发方式，均复用下文同一套 `gh-ro` 状态机与自愈边界。

| 宿主 | 会话内原生非阻塞观测机制 | 取消 / 清理方式 | 是否降级 |
| --- | --- | --- | --- |
| **Antigravity (AGY)** | `schedule` 工具（建议 `CronExpression: "*/2 * * * *"` 或 `"*/3 * * * *"`，`MaxIterations: 12`～`15`，`IsDaemon: false`，`ExactTiming: false`） | `manage_task`（`kill`） | 否（全自动闭环） |
| **Claude Code** | 优先使用原生 **`CronCreate`**（`/loop` 底层 5 字段 Cron 非阻塞定时唤醒）或事件驱动 **`Monitor`** 工具（后台流式监听状态变化并实时唤醒）；仅当旧版或受限环境缺少上述工具时走降级分支 | **`CronDelete`**（配合 `CronList` 查 ID）或终止 `Monitor` | 否（工具缺失时才降级） |
| **Codex CLI / 其他无会话内原生定时工具的宿主** | 当前 Codex CLI 单会话尚无原生自唤醒定时工具（Desktop / Cloud Scheduled Automations 属外置周期任务，不适合临时 PR 闭环）；待用户手动复查口令触发或宿主上线原生定时工具后沿用同一状态机 | — | **是（显式降级）** |

- **轮询红线**：无论何种宿主，仍然**严禁**任何阻塞式 shell 轮询（如 `sleep` 循环、`gh pr checks --watch`、`while true` 等待）或长期常驻后台 `watch` 守护进程。
- **无会话内定时工具降级口径**：当运行时不具备 `schedule`、`CronCreate` 或 `Monitor` 等会话内非阻塞机制时（如当前 Codex CLI），明确向用户告知“当前宿主无会话内非阻塞定时器，无法自动盯 CI，请留意 GitHub 状态”（低风险 PR 挂 `--auto` 由 GitHub 服务端兜底），严禁静默假装已托管。
- **轮次耗尽兜底**：达到 `MaxIterations` 上限或宿主循环上限仍未终结时，汇总当前 `mergeStateStatus`、阻塞项与运行链接汇报用户，不得静默失联。

### 3.3 标准只读查询、日志与处置命令

> 优先使用只读包装命令 `gh-ro` 观测状态与拉取日志；未部署 `gh-ro` 的宿主环境等价使用 `gh`（严格保持只读查询）。

- **观测查询**：
  ```bash
  gh-ro pr view <PR#> --json state,mergeStateStatus,mergeable,autoMergeRequest,reviewDecision,headRefOid,headRefName,baseRefName,statusCheckRollup
  ```
- **失败日志拉取**：
  ```bash
  gh-ro run view <run_id> --job <job_id> --log-failed
  ```
- **偶发重跑（单 PR / 单轮上限 1 次）**：
  ```bash
  gh run rerun <run_id> --failed
  ```
- **更新落后分支（Update branch）**：
  ```bash
  gh pr update-branch <PR#>
  ```
  或本地执行 `git fetch origin` 核对差异后安全合入基线、复验通过再普通 `git push`。

### 3.4 状态机分流与卡顿自愈

1. **运行中 / 暂态（`IN_PROGRESS` / `QUEUED` / `PENDING` / 刚推送后的短暂 `UNKNOWN`、`HAS_HOOKS`）**
   - 静默等待下一次定时触发，不刷屏打扰；若长期无 check 触发或持续 `UNKNOWN` 僵持，主动排查原因。
2. **已合入（`MERGED`）**
   - 立刻取消当前宿主定时器或监听（AGY 用 `manage_task` kill；Claude Code 用 `CronDelete` 或结束 `Monitor`）；
   - 将本地主目录切回 `main` 执行 `git pull --ff-only`，并按 worktree 规范清理已合分支与 linked worktree（`git worktree remove` + `git worktree prune`）；
   - 向用户汇报合入提交与最终状态。
3. **已关闭（`CLOSED`）**
   - 立刻取消当前宿主定时器或监听并如实汇报。
4. **CI 全绿但流程卡顿（分支更新 / 冲突 / 阻塞 / 未挂自动合并）**
   - **`BEHIND`（基线领先，出现 Update branch 按钮）**：先拉取远端核对 `origin/<baseRefName>` 新提交及 `origin/<headRefName>` 是否存在他方新增提交；无冲突且不引入 T4 或语义破坏时，及时执行 `gh pr update-branch <PR#>`（或本地合入基线、跑通全检后普通 `git push`）并重新挂上定时器；若同分支出现未知他方提交且与当前改动语义重叠，立即刹车向用户说明差异，严禁强推覆盖。
   - **`DIRTY` / `CONFLICTING`（合并冲突）**：停止当前定时器，拉取基线核对冲突范围；若仅为非 T4 的明确冲突，在当前分支做最小化解决并跑通全量检查与必要复核后普通推送、重挂定时器；若涉及 T4、核心语义分歧或需改既有断言，立即刹车汇报。
   - **低风险未自动合入（非 T4、`merge: auto`、CI 全绿、`mergeStateStatus == CLEAN` 但 `autoMergeRequest == null`）**：直接执行 `gh pr merge <PR#> --squash --delete-branch` 完成合并并收尾；若尚有检查运行中但遗漏 `--auto`，补挂 `gh pr merge <PR#> --auto --squash --delete-branch`。
   - **`BLOCKED`（规则 / 审批 / 门禁 / Draft 阻塞）**：核查 `reviewDecision`、`autopilot/t4-guard`、Draft 状态与必需检查；若为 T4 PR 或 `merge: human` 且 CI 全绿，取消定时器并汇报“CI 已全绿，等待人工放行合并”；若为其他 Ruleset、权限或审批卡点，立即精准指出原因并交由用户处理，不空等耗尽轮次。
5. **失败或异常中断（`FAILURE` / `CANCELLED` / `TIMED_OUT` / `STARTUP_FAILURE` / `STALE` / 日志含 `abandoned`）**
   - 立刻停止当前定时器，拉取失败日志定位真实根因，按三类处置：
     1. **基础设施 / Runner 偶发中断**（被取消、`abandoned`、网络抖动，非代码缺陷）：保留日志证据，最多执行 1 次 `gh run rerun <run_id> --failed` 并重挂定时器；重跑仍失败则停下汇报。
     2. **代码 / 测试 / lint / frontmatter 缺陷（且不触碰 T4）**：直接在当前 PR 分支做最小根因修复 → 本机跑通全量检查与必要复核 → 同分支追加推送 → 重新开启定时观测，直至 CI 全绿。
     3. **触碰边界立即刹车**：涉及 **T4 路径**、需要修改或弱化已有测试断言、根因不明确、存在他方冲突、或同一 PR 自动修复已达 **2 轮熔断** 上限时，立即停止自动重推，输出完整 4 段因果链交由人工裁决。
