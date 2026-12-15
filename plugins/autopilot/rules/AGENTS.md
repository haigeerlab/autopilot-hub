# autopilot 插件全局策略

autopilot-protocol: v2

## 激活、权限与校验红线

1. 仅当 `.github/autopilot.yml` 或 `.gitlab/autopilot.yml` 存在且 `enabled != false` 时生效；无 `.agent/config.json` 时单文件直接生效，存在 `.agent/config.json` 时与仓库配置严格取小（`strict-min`）；GitLab 锁定 `merge: human`。
2. **模块与软路由刷新**（以下 `autopilot <cmd>` 均通过插件目录 `scripts/cli.py` 调用）：若仓库含 `moduleTakeover`，`SessionStart` 默认保守全 `human`；任务开局及切换模块必先运行 `autopilot status --repo <target> [--module <id>] --json` 刷新模块权限与生效 `skills`（缺失即提示并跳过，无权改写 `takeover` 或 T4）。
3. **本地校验（`autopilot verify`）**：默认 `--dry-run` 只读预览；仅在受信任本地工作区传入 `--execute`，严禁对未审查外部 PR 静默 `--execute`。
4. **门禁与合并**：T4 高危改动等待人工放行与 `t4-guard` 绿灯，严禁挂载 `auto-merge`；低风险且 `merge: auto` 须通过全检与终检后用 `gh pr merge <PR#> --auto --squash --delete-branch`。
5. **多会话 Worktree 防踩踏**：开工前核对 `worktreeMode`/`worktreeRoot`（`status --json`）与主目录分支/干净态，按需在仓外 `.worktrees/<repo>/<branch>` 建 linked worktree（严禁仓内 `.worktrees/`）；合入后 `pull` 与 `solo-release` 必回主目录 `main`，干净已合分支顺手 `git worktree remove` + `prune`。

## 4 条工程纪律

6. **专项验证**：`bugfix` 交 4 段因果链；`refactor` 先锁行为基线；`optimization` 交同条件 Before vs After 量化对比；`engineering` 测正反双链路。
7. **证据防伪**：严格区分 `PASS` / `BLOCKED` / `SKIPPED` / `N/A`，严禁把未执行或纯 Mock 报成 `PASS`，严禁弱化断言。
8. **偏差刹车**：遇必须改公共契约、核心架构、重依赖或 T4 路径时暂停全速，口头回退向人确认。
9. **UI 诚实**：涉 UI 改动附同条件前后实拍与零报错；遇 SSO 或无推流源显式标注待复核边界，严禁拿旧图冒充。
