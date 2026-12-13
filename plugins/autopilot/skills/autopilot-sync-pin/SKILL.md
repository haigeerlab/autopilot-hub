---
name: autopilot-sync-pin
description: "Synchronize caller workflow 40-char hub SHA pins deterministically."
---

# autopilot-sync-pin

将仓库内 `.github/workflows/*.yml` 引用的 `haigeerlab/autopilot-hub` 40 位提交 SHA 与 `hub_ref` 统一升级为目标版本。

## 执行步骤

1. 先预览升级计划：
   `python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" upgrade --repo . --hub-sha <40-hex> --json`
2. 确认后执行同步并提交（更新 workflow SHA 属 T4 变更）：
   `python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" sync-pin --repo . --hub-sha <40-hex> --json`
