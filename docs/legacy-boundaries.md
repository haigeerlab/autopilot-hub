# Legacy 边界说明

v2 收敛架构（Policy in Plugin, Config in Repo, Guard in GitHub/GitLab）确立后，`autopilot-hub` 已移除 v1 本机编排引擎、巡检、合规审计与独立体检命令。本文档声明历史兼容配置与退役边界。

## 当前保留的兼容目录与行为

1. `.github/autopr/risk-tiers.{yml,json}`
   - 现状：若仓库尚未迁移至 `.github/autopilot.yml`（或 `.gitlab/autopilot.yml`），`core/config.py` 与 `risk/tiers.py` 仍会透明回退读取旧版风险配置。
   - 迁移口令：`migration_mode: true` 下可使用双格式等价校验，确认一致后删除旧文件。
2. `.github/autopr/interface.yml`
   - 现状：若仓库尚未在 `.github/autopilot.yml` 配置 `release.mode: solo` / `release.driver: plugin`，`pipeline/solo.py` 仍按旧 `interface.yml` 的 **5+1 入口**（`check` 加 5 个核心阶段 `release_prepare`、`release_publish`、`install_local`、`verify_install`、`release_record`；传 `--skip-check` 时执行后 5 项）执行发版。
3. 各插件仓自带 `scripts/autopilot_release.py`
   - 现状：已由 `pipeline/drivers/plugin_driver.py` 接管，原脚本保留至目标仓库完成 PR 切换并观察至少 1 次发版成功后清理。
4. `.agent/config.json` 中的 `takeover` 字段
   - 现状：`core/config.py` 对 `.agent/config.json` 与 `.github/autopilot.yml` 的 `takeover` 实行严格取小（`strict-min`）；`autopilot teardown` 默认严格保留 `.agent/config.json`（不干扰 `spec-guard` 注入配置）。

## 基准与已退役目录

- `standard-target.json`（含 `plugins/autopilot/runtime/standard-target.json` 同步副本）继续作为全仓发布与升级基线的单一事实源。
- 原 `orchestrator/`、`audit/`、`verify/`、`pipeline/cli.py`、`pipeline/engine.py`、`checkup/cli.py`、`checkup/standard.py` 与 `risk/cli.py` 已在 v2 收敛（`aac7b97`）中彻底移除；`rules/no_weakened_assertion.py` 已在 `6670ce8` 退役。
