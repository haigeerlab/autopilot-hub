# Spec: autopilot-plugin-cli

## 目标

将 `autopilot-hub` 包装为标准三宿主插件 `plugins/autopilot/`，实现 `adapters/` 与 `core/lifecycle.py` 生命周期命令（`init`/`doctor`/`upgrade`/`sync-pin`/`teardown`），声明 `legacy/` 边界并同步更新 `README.md` 与 `orchestrator/cli.py`。

## 边界

- `SessionStart` 仅以治理文件存在且 `enabled != false` 激活；`teardown` 默认不修改 `.agent/config.json`（完整保留 `spec-guard` 权限与注入）。
- `forge: gitlab` v2.0 锁定 `manual-only`（`doctor` 将 GitHub 专属项标 `N/A`）。
- 仅使用 Python 3.9+ 标准库，不写任何本机绝对路径或用户名。

## 验收标准

- `tests/test_autopilot_plugin_cli.py`、双遍全量 `scripts/validate.sh`、`rules/check_bash32.py`、`rules/frontmatter.py` 及 `verify-artifacts.sh` 全部通过。
