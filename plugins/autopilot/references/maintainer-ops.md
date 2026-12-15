# autopilot 维护者操作参考（发版与升钉）

> 本文档面向插件维护者与 Hub 协同操作；普通业务仓库日常开发无需加载，相关命令均通过插件 CLI 直接执行。

---

## 1. 单人一键插件发版（`release`）

按仓库 `.github/autopilot.yml` 的 `release` 契约执行或预演单人一键插件发版（Core 独占 `tag`、`publish_wait`、`record`）。

1. 先运行 dry-run 确认版本、目标 SHA 与步骤：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" release --repo . --version <X.Y.Z> --json
   ```
2. 在有效 `takeover.release: auto-confirm` 下准备好匹配的 `--confirm-file`，并按需传入 `--codex-marketplace <name>`（marketplace 名称，非目录路径）后再传 `--execute`（断点恢复传 `--resume`）：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" release --repo . --version <X.Y.Z> --execute --confirm-file <path> --json
   ```

---

## 2. 同步调用方 Workflow Hub SHA 钉刺（`sync-pin` / `upgrade`）

将仓库内 `.github/workflows/*.yml` 引用的 `haigeerlab/autopilot-hub` 40 位提交 SHA 与 `hub_ref` 统一升级为目标版本。

1. 先预览升级计划：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" upgrade --repo . --hub-sha <40-hex> --json
   ```
2. 确认后执行同步并提交（更新 workflow SHA 属 T4 变更，需人工审批）：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" sync-pin --repo . --hub-sha <40-hex> --execute --json
   ```
