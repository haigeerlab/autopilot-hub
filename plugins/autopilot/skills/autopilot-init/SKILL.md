---
name: autopilot-init
description: "Initialize autopilot v2 governance YAML and pinned caller workflows in the current repository."
---

# autopilot-init

在当前仓库接入 `autopilot` v2 治理契约（`.github/autopilot.yml` 或 `.gitlab/autopilot.yml`）与对应 caller workflows。

## 执行步骤

1. 检查当前仓库类型（`plugin` / `frontend` / `service`）与托管平台（`github` / `gitlab`）。
2. 运行插件 CLI：
   `python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" init --repo . --json`
3. 核对生成的治理配置字段，确认无误后通过 PR 流程合入（涉及 `.github/workflows/` 属 T4，须人工审批）。
