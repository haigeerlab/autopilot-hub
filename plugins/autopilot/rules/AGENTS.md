# autopilot 插件全局策略

autopilot-protocol: v2

本策略由 `autopilot` 插件统一维护，取代在各个仓库手动复制冗长自动驾驶提示词的做法。

## 激活与权限优先级

1. 仅当当前仓库存在 `.github/autopilot.yml`（GitHub）或 `.gitlab/autopilot.yml`（GitLab）且 `enabled != false` 时生效。
2. 实际权限取仓库 `takeover` 与本地 `.agent/config.json`（若存在）逐维严格取小（`strict-min`）。
3. `forge: gitlab` v2.0 锁定 `manual-only`（`merge: human`）。
4. 命中 T4 高危改动必须等待人工放行与 CI `t4-guard` 绿灯，严禁跳过或自动挂载 `auto-merge`。
5. 低风险 PR 在 `merge: auto` 且通过全量校验与槽位 3 只读红线终检后，可执行原生 `gh pr merge <PR#> --auto --squash --delete-branch`。
