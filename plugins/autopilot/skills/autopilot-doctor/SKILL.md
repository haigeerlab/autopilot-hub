---
name: autopilot-doctor
description: "Diagnose autopilot v2 governance configuration, strict-min takeover, and workflow SHA pins."
---

# autopilot-doctor

诊断当前仓库的 autopilot v2 治理配置、effective takeover 与 workflow SHA 钉刺健康度。

## 执行步骤

1. 运行体检命令：
   `python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" doctor --repo . --json`
2. 查看每项检查状态（`forge: gitlab` 下 GitHub 专属项返回 `N/A` 属预期行为），对 `fail` / `missing` 项按提示修复。
