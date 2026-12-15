---
name: autopilot-ops
description: "Initialize, diagnose, or remove autopilot v2 governance YAML and pinned caller workflows in the current repository (init/doctor/teardown)."
---

# autopilot-ops

在当前仓库接入、体检或移除 `autopilot` v2 治理契约（`.github/autopilot.yml` 或 `.gitlab/autopilot.yml`）与对应 caller workflows。

## 执行命令

1. **接入（`init`）**：先确认仓库类型（`plugin` / `frontend` / `service`）与托管平台（`github` / `gitlab`），运行：
   `python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" init --repo . --json`
   核对生成字段后通过 PR 流程合入（涉及 `.github/workflows/` 属 T4，须人工审批）。
2. **体检（`doctor`）**：诊断治理配置、effective takeover 与 workflow SHA 钉刺健康度：
   `python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" doctor --repo . --json`
   （`forge: gitlab` 下 GitHub 专属项返回 `N/A` 属预期行为，对 `fail` / `missing` 项按提示修复。）
3. **移除（`teardown`）**：移除 `autopilot` 治理 YAML 与 caller workflows（默认严格保留 `.agent/config.json`，不破坏同仓 `spec-guard` 配置）：
   `python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" teardown --repo . --json`
   如确认不再保留本地 takeover 覆写字段，再按需手动评估 `--purge-agent-config`。
