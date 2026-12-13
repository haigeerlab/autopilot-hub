---
name: autopilot-release
description: "Run deterministic plugin release or dry-run preview via the packaged plugin CLI."
---

# autopilot-release

按仓库 `.github/autopilot.yml` 的 `release` 契约执行或预演单人一键插件发版（Core 独占 `tag`、`publish_wait`、`record`）。

## 执行步骤

1. 先运行 dry-run 确认版本、目标 SHA 与步骤：
   `python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" release --repo . --version <X.Y.Z> --json`
2. 在有效 `takeover.release: auto-confirm` 下准备好匹配的 `--confirm-file` 与 `--codex-marketplace` 后再传 `--execute`（断点恢复传 `--resume`）。
