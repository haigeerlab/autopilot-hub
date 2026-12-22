# 架构决策记录（ADR）索引

本目录记录 `autopilot-hub` 中难以逆转的核心架构取舍、备选方案与后果。

## 生命周期规则

- 命名格式：`ADR-NNN-<kebab-case-slug>.md`，编号顺序递增，不重启编号。
- 状态枚举：`Proposed` → `Accepted` → (`Superseded by ADR-XXX` | `Deprecated`)。
- **严禁删除旧 ADR**；决策演进时新增 ADR，并在旧 ADR 顶部注明 `Superseded by ADR-XXX`。

## 索引表

| 编号 | 标题 | 状态 | 日期 |
|---|---|---|---|
| [ADR-001](ADR-001-policy-in-plugin-and-v2-convergence.md) | 采用 Policy in Plugin 架构并收敛退役 v1 本机编排引擎 | Accepted | 2026-12-09 |
| [ADR-002](ADR-002-base-sha-t4-guard-anti-self-escalation.md) | T4 硬门禁严格读取 `base_sha` 配置且不执行 PR head 代码 | Accepted | 2026-12-09 |
| [ADR-003](ADR-003-strict-min-takeover-and-fail-closed.md) | 治理配置与 `.agent/config.json` 实行 `strict-min` 合并与 Fail-Closed | Accepted | 2026-12-09 |
| [ADR-004](ADR-004-single-track-boundary-with-arch-harness.md) | 与 `arch-harness` 保持单轨边界，仅做只读感知联动 | Accepted | 2026-12-19 |
