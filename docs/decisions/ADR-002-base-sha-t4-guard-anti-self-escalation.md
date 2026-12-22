# ADR-002：T4 硬门禁严格读取 `base_sha` 配置且不执行 PR head 代码

- **Status**: Accepted
- **Date**: 2026-12-09

## Context

在支持低风险 PR 原生自动合并（`WORKFLOW-LITE`）后，PR 作者可能在同一 PR 中同时修改 `.github/autopilot.yml` 或风险规则，试图将高危路径降级为低风险以实现“自放权”。此外，若在 CI 门禁中 checkout 或执行 PR 分支代码，会引入供应链执行风险。

## Decision

1. `rules/t4_guard.py`（`.github/workflows/t4-guard.yml`）评估 PR 时，**严格从已校验与 PR `base_sha` 一致的 `base_checkout` 读取治理与风险配置**，不 checkout、不执行 PR head 代码。
2. 对重命名文件同时保留 `previous_filename`（按删除计入），防止通过移出受保护目录绕过 T4 判定。
3. 遇到 API 分页不完整、`base_ref_changed` 缺有效时间戳、权限校验失败或发布状态前实时复核发现快照漂移时，一律按 `fail-closed` 阻断。
4. 命中 T4 且 PR 已挂载 `auto-merge` 时直接判 `failure`（`t4-auto-merge-queued`）；放行口令绑定 `<base_ref>:<head_sha12>`。
5. 发布状态通过 Commit Statuses API（`autopilot/t4-guard`）写入 `success` / `pending` / `failure`。

## Alternatives Considered

- **读取 PR head 的配置文件**：允许作者自改规则自放行，防线形同虚设。
- **仅靠对话纪律禁止自动合并 T4**：无法防误操作与自动化脚本误挂 `--auto`。

## Consequences

- 正面：真正做到防自放权，Fork PR 在只读 token 下仍由 job 退出码硬阻断。
- 负面：修改 `.github/autopilot.yml` 新增豁免必须等该 PR 经人工审批合并进基线后，才会对后续 PR 生效。
