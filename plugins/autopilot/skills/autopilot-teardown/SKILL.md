---
name: autopilot-teardown
description: "Remove autopilot governance YAML and caller workflows while preserving spec-guard configuration."
---

# autopilot-teardown

从当前仓库干净移除 `autopilot` 治理 YAML（`.github/autopilot.yml` / `.gitlab/autopilot.yml`）与 caller workflows。

## 安全约定

- 默认严格保留 `.agent/config.json`，不破坏同仓并存的 `spec-guard` 配置。

## 执行步骤

1. 运行卸载命令：
   `python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" teardown --repo . --json`
2. 如确认不再保留本地 takeover 覆写字段，再按需手动评估 `--purge-agent-config`。
