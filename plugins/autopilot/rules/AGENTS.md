# autopilot 插件全局策略

autopilot-protocol: v2

## 激活、权限与校验红线

1. 仅当 `.github/autopilot.yml` 或 `.gitlab/autopilot.yml` 存在且 `enabled != false` 时生效；无 `.agent/config.json` 时单文件直接生效，存在 `.agent/config.json` 时与仓库配置严格取小（`strict-min`）；GitLab 锁定 `merge: human`。
2. **模块权限刷新**（以下 `autopilot <cmd>` 均通过插件目录 `scripts/cli.py` 调用）：若仓库含 `moduleTakeover`，`SessionStart` 默认保守全 `human`；任务开局及切换模块必先运行 `autopilot status --repo <target> [--module <id>] --json` 刷新模块权限。
3. **本地校验（`autopilot verify`）**：默认 `--dry-run` 只读预览；仅在受信任本地工作区传入 `--execute`，严禁对未审查外部 PR 静默 `--execute`。
4. **门禁与合并**。T4 默认人工逐单审批，用户明确的停点优先，严禁挂载 `auto-merge`。仅获授权的执行入口可按项目和动作使用显式预授权，普通宿主不得代用。代评后须等 `t4-guard` 转绿，合并须独立授权，发版仍由人批准。低风险且 `merge: auto` 须通过全检与终检后用 `gh pr merge <PR#> --auto --squash --delete-branch`。
   **第三方代码终检**。三宿主默认用 `delegate:review --author-host <主开发宿主>`，按 `review_backend_by_host` / `review_backend` 路由，仅用户明确指定时覆盖。目标后端不可用则报告未审，不擅自切换。里程碑、MS-Final、治理及工程门禁变更、指定高可信终检和 T4 自动代评前强制异厂商，须核验完整报告。终检和交付前停点见 `references/maintainer-ops.md` 第 3 节。
5. **多会话 Worktree 防踩踏**：优先使用宿主原生 worktree（已在 linked worktree 内直接开发，严禁套娃）；无原生能力的宿主按本机仓外 `.worktrees/<repo>/<branch>` 隔离；合入后 `pull` 与 `solo-release` 回主目录 `main` 并清理已合 worktree（`git worktree remove` + `prune`）。
6. **PR 后 CI 闭环观测与自愈**：新建 PR 或向 PR 分支追加推送后（含 `--auto` 与 T4），具备会话内非阻塞观测工具的宿主（AGY `schedule` / Claude `CronCreate`·`Monitor`）须立即建有限次定时观测（严禁 `sleep` / `gh pr checks --watch` 阻塞轮询），无会话内定时工具宿主（如 Codex CLI）须明示无法自动盯 CI；全绿/合入即取消定时并同步主目录 `main`、清理已合分支/worktree，T4 按第 4 条处理；遇 `BEHIND`/`DIRTY`/阻塞卡顿须先同步基线或消除卡点，Runner 偶发中断最多重跑 1 次，代码缺陷经全检同分支自愈重挂定时；触及 T4、改断言、根因不明、他方冲突或同一 PR 自愈达 2 轮熔断即停下汇报（细则见 `references/maintainer-ops.md`）。

## 工程纪律

7. **专项验证与调试熔断**：`bugfix` 交 4 段因果链；`refactor` 先锁行为基线；`optimization` 交同条件 Before vs After 量化对比；`engineering` 测正反双链路；同一假设连修 2 次失败即熔断，禁盲试第 3 次，先一句话写明共同底层前提并做最小实验证伪（细则见 `references/maintainer-ops.md`）。
8. **证据防伪与提交前去油**：严格区分 `PASS` / `BLOCKED` / `SKIPPED` / `N/A`，严禁把未执行或纯 Mock 报成 `PASS`，严禁弱化断言；提交或送终检前须复核本次 Diff 去油（清理多余借口注释、临时残留、孤儿抽象与低概率过度防御）并重跑校验，严禁借去油删减既有断言或正常业务防御（细则见 `references/maintainer-ops.md`）。
9. **偏差刹车**：遇必须改公共契约、核心架构、重依赖或 T4 路径时暂停全速，口头回退向人确认。
10. **UI 诚实**：涉 UI 改动附同条件前后实拍与零报错；遇 SSO 或无推流源显式标注待复核边界，严禁拿旧图冒充。
11. **设计前置门禁与 CONSTRAINTS.md**：极小明确修补直接干；凡涉新需求、改行为/契约/规则、跨文件重构或存在未明说关键假设，动码前必走 4 步门禁（按需 `interview-me` 澄清 → 3~5 行目标/不做/验收复述 → 输出《反方审视》并核销本仓 `CONSTRAINTS.md`，中大/架构变更派全新上下文只读子代理做 30 秒方案红队 → 踩坑规律机械化进 Lint 并从文字清单出栈；细则见 `references/maintainer-ops.md`）。
12. **收尾知识与规则回流**：大需求/跨模块改造或发生真实摩擦（红队/终检阻断、CI 返工、人工纠偏）时，在最终交付末尾附《知识与规则回流》栏（顺滑小活直接省略）：显式播报 `kb:ask` 复用与 `kb:save` 沉淀结果（默认「无」即健康态，严禁灌水），并做 `CONSTRAINTS.md` 增/出栈双向轻提醒；**禁止自动修改 `CONSTRAINTS.md`**（须由人拍板），`kb` 默认人工确认（仅本机显式开启 `auto_save` 时可走 `kb.py save auto` 门禁直写或静默草稿箱），且该栏**仅限本地对话**、严禁写入公开 PR 或提交说明（细则见 `references/maintainer-ops.md`）。
13. **来活分诊与本机备忘录**：主线推进中遇跨会话来信或临时插单（通道无关），须先低成本快速核实并分诊——阻塞主线/高危故障立即处理，其余独立小需求/非阻塞缺陷记入 `~/.agent-memos/<project>.md`（`- [ ]` 含来源、核实结论与建议）后立刻回主线；主线交付收尾时须检查该文件，有未闭项则在末尾附《待拍板备忘》请人拍板（仅限本地对话，严禁写入公开 PR 或提交说明；细则见 `references/maintainer-ops.md`）。
