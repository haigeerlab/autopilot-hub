# autopilot 插件全局策略

autopilot-protocol: v2

## 激活、权限与校验红线

1. 仅当 `.github/autopilot.yml` 或 `.gitlab/autopilot.yml` 存在且 `enabled != false` 时生效；实际权限取仓库与 `.agent/config.json` 严格取小（`strict-min`）；GitLab 锁定 `merge: human`。
2. **模块与软路由刷新**：若仓库含 `moduleTakeover`，`SessionStart` 默认保守全 `human`；任务开局及切换模块必先运行 `autopilot status --repo <target> [--module <id>] --json` 刷新模块权限与生效 `skills`（缺失即提示并跳过，无权改写 `takeover` 或 T4）。
3. **本地校验（`autopilot verify`）**：默认 `--dry-run` 只读预览；仅在受信任本地工作区传入 `--execute`，严禁对未审查外部 PR 静默 `--execute`。
4. **门禁与合并**：T4 高危改动等待人工放行与 `t4-guard` 绿灯，严禁挂载 `auto-merge`；低风险且 `merge: auto` 须通过全检与终检后用 `gh pr merge <PR#> --auto --squash --delete-branch`。

## 4 条工程纪律

5. **专项验证**：`bugfix` 交 4 段因果链；`refactor` 先锁行为基线；`optimization` 交同条件 Before vs After 量化对比；`engineering` 测正反双链路。
6. **证据防伪**：严格区分 `PASS` / `BLOCKED` / `SKIPPED` / `N/A`，严禁把未执行或纯 Mock 报成 `PASS`，严禁弱化断言。
7. **偏差刹车**：遇必须改公共契约、核心架构、重依赖或 T4 路径时暂停全速，口头回退向人确认。
8. **UI 诚实**：涉 UI 改动附同条件前后实拍与零报错；遇 SSO 或无推流源显式标注待复核边界，严禁拿旧图冒充。
