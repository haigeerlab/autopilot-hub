# autopilot-hub 状态机与生命周期流转（FLOWS-AND-STATES）

> 本文件描述 `autopilot-hub` 四条核心执行流转、守卫条件、幂等/失败回退语义与人工停点。
> **最后核对**：2026-12-22（基线提交 `896ef69`）

---

## 1. 会话冷启动与 `SessionStart` 协议注入

源码：[`plugins/autopilot/hooks/session-protocol.py`](../plugins/autopilot/hooks/session-protocol.py)

```mermaid
flowchart TD
  Start["宿主 SessionStart"] --> HasGov{"存在 .github/autopilot.yml<br/>或 .gitlab/autopilot.yml?"}
  HasGov -- "否" --> Silent["完全静默退出 0"]
  HasGov -- "是" --> Resolve["resolve_status() 严格取小合并 .agent/config.json"]
  Resolve --> Valid{"配置合法?"}
  Valid -- "否" --> FailClosed["输出 Fail-Closed 警告<br/>退回 human"]
  Valid -- "是" --> Enabled{"enabled == true?"}
  Enabled -- "否" --> Silent
  Enabled -- "是" --> Format["生成纯 ASCII 摘要<br/>(<= 320 字节，含 CONSTRAINTS / memos)"]
  Format --> Emit["输出 JSON additionalContext 退出 0"]
```

- **长度降级回退**：按 `prefix + gates_part + memos_part` → `prefix + gates_part` → `prefix` 顺序择优，确保总字节数严格 `<= 320` ASCII 字节；超过时硬截断至 `320` 字节。
- **worktree 项目名归并**：若 `.git` 为指向 `.../.git/worktrees/<name>` 的文本指针，会解析回主仓库目录名统计 `~/.agent-memos/<project>.md` 中未勾选 `- [ ]` 备忘数。

---

## 2. `t4-guard` 防自放权评估与人工放行状态机

源码：[`rules/t4_guard.py`](../rules/t4_guard.py)

| 阶段 / 条件 | 判定逻辑 | 输出状态 | 下一步 |
|---|---|---|---|
| 1. 分页完整性 | `files_truncated` 或 `len(files) < changed_files_count` | `failure` (`api-pagination-incomplete`) | Fail-Closed 阻断 |
| 2. `base_sha` 校验与配置加载 | `base_checkout` 与 `base_sha` 不匹配或配置解析异常 | `failure` (`base-config-invalid`) | Fail-Closed 阻断 |
| 3. 禁用短路 | `base_sha` 治理配置 `enabled: false` | `success` (`autopilot-disabled`) | 放行 |
| 4. 风险分级 | 对新增/修改及 `previous_filename`（按删除计）运行 `classify(..., verified=())`；`tier != "T4"` | `success` (`non-t4`) | 放行 |
| 5. `auto-merge` 阻断 | 命中 T4 且 PR 已挂载 `auto_merge` | `failure` (`t4-auto-merge-queued`) | 须先取消 `auto-merge` |
| 6. 时间线完整性 | `timeline_incomplete` / `reviews_truncated` / `comments_truncated` 或 `base_ref_changed` 缺有效时间戳 | `failure` (`timeline-incomplete`) | Fail-Closed 阻断 |
| 7. 人工审批匹配 | `strict-separation`：仅认具备 `write`/`maintain`/`admin` 权限且在 `allowed_approvers` 白名单内的非作者 `APPROVED` Review；`anti-mistake`：认具备 `write`/`maintain`/`admin` 权限的 `APPROVED` Review 或精确评论 `/t4-approve <base_ref>:<head_sha12>` | 无有效审批 → `pending` (`t4-approval-required`)；有权限校验错误 → `failure` (`permission-check-failed`)；通过 → `success` (`t4-approved`) | `pending` 时停在人工确认 |
| 8. 发布前实时复核 | 传入 `recheck_fn` 时复核 `ok`、`reason`、`t4`、`snapshot` 与 `auto_merge` 是否漂移 | 漂移 → `failure` (`snapshot-drifted-before-publish`) | 拒绝发布旧 `success` |

- **人工停点**：命中 T4 后，严禁挂载 `auto-merge`；须使用从 `gh-ro pr view <PR#> --json baseRefName,headRefOid` 获取的真实 `<baseRefName>:<headRefOid[:12]>` 交付放行口令，不得使用 `headRefName` 或 7 位短 SHA。

---

## 3. PR 后非阻塞 CI 观测与 2 轮熔断自愈状态机

规范正文：[`plugins/autopilot/references/maintainer-ops.md`](../plugins/autopilot/references/maintainer-ops.md)

| 宿主 | 非阻塞观测机制 | 清理方式 |
|---|---|---|
| Antigravity (AGY) | `schedule`（`*/2` 或 `*/3` Cron，`MaxIterations: 12..15`，`IsDaemon: false`） | `manage_task`（`kill`） |
| Claude Code | `CronCreate` 或事件驱动 `Monitor` | `CronDelete` 或终止 `Monitor` |
| Codex CLI 等无会话内定时工具宿主 | 显式降级提示用户（低风险挂 `--auto` 兜底，禁静默假装托管） | — |

> 轮询红线：全宿主严禁使用 `sleep` 循环、`gh pr checks --watch` 或常驻本机 `watch` 守护进程。

| PR / CI 状态 | 动作与熔断边界 |
|---|---|
| `IN_PROGRESS` / `QUEUED` / `PENDING` / 短暂 `UNKNOWN` | 静默等待下一次定时触发 |
| `MERGED` / `CLOSED` | 立即取消定时器；`MERGED` 时同步主目录 `main`（`git pull --ff-only`）并清理已合分支与 worktree |
| `BEHIND` | 核对无他方冲突且不引入 T4 后执行 `gh pr update-branch <PR#>` 并重挂定时器 |
| `DIRTY` / `CONFLICTING` | 停定时器；仅非 T4 明确冲突在同分支最小修复并复验重推，涉及 T4 或改断言立即刹车 |
| `CLEAN` 且非 T4、`merge: auto`、`autoMergeRequest == null` | 直接 `gh pr merge <PR#> --squash --delete-branch` 收尾 |
| `BLOCKED` | 若为 T4 `pending` 则交付 `/t4-approve <baseRefName>:<headRefOid[:12]>` 并停定时器；若为 `merge: human` 全绿则通知用户合并 |
| `FAILURE` / `CANCELLED` / `TIMED_OUT` / `abandoned` | 1. Runner 偶发中断：最多重跑 1 次 `gh run rerun <run_id> --failed`；2. 非 T4 代码缺陷：同分支最小修复 + 全检 + 重推并重挂定时器；3. 触及 T4、改断言、根因不明、他方冲突或达 **2 轮熔断** 立即刹车并输出 4 段因果链交人裁决 |

---

## 4. `solo-release` 单人确定性发版状态机

源码：[`pipeline/drivers/plugin_driver.py`](../pipeline/drivers/plugin_driver.py)

1. **治理与权限预检**：加载 `.github/autopilot.yml`（拒绝禁用或非 `solo/plugin` 配置），通过 `effective_takeover()` 计算 `release` 权限（`human` 时 `dry-run` 标 `manual_only: true`）。
2. **计划构建（默认 `--dry-run`）**：
   - `check`（未传 `--skip-check` 且配了 `checks.full` 时）
   - 可选 hook：`impact` → `pre_prepare`
   - Core 独占：`tag`（`git tag -a <tag>`）→ `publish_wait`（默认 `600s`）→ `install:claude` → `install:codex` → `install:agy`
   - 可选 hook：`post_install_verify`
   - Core 独占：`record`
3. **执行闸门（`--execute`）**：
   - 强制校验工作区完全干净（`git status --porcelain` 为空），拒绝在脏工作区执行任何发版 hook。
   - `auto-confirm` 模式校验 `--confirm-file` 授权凭证。
   - Core 阶段独立对账本地与远端附注 tag 解引用 SHA，拒绝覆盖指向不同提交的同名 tag。
   - 逐宿主写入原子状态文件（`.tmp` + `os.replace`），单宿主失败或中断后支持 `--resume` 断点续跑。
4. **收尾提醒**：输出 `RELOAD_NOTICE`，提示按需重载 ChatGPT/Codex、Claude Code 与 Antigravity 宿主。
