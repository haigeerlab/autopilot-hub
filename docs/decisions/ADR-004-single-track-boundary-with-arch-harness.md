# ADR-004：与 `arch-harness` 保持单轨边界，仅做只读感知联动

- **Status**: Accepted
- **Date**: 2026-12-19

## Context

`haigeerlab` 生态新增 `arch-harness` 负责仓内目录分层、Floor 底线、模块结构与分阶段测试门禁。如果 `autopilot-hub/rules/` 与 `arch-harness` 同时扩编同一类静态架构检查，会导致双轨规则冲突、维护成本翻倍，并破坏 `autopilot` 底座“零强耦合、可独立安装”的定位。

## Decision

1. **单轨分工**：后续新增的仓内工程结构、Floor 底线与分阶段测试门禁统一归 `arch-harness`，`autopilot-hub/rules/` 不再双轨扩编。
2. **只读无阻塞感知**：`core/harness.py` 仅以纯标准库只读探测 `.harness/manifest.json`（上限 262,144 字节，拒绝 symlink），零子进程执行、零硬依赖；将结果作为非阻塞字段 `archHarness` 附加到 `autopilot doctor` 与 `verify` 输出中。
3. **优雅降级**：目标仓库未接入 `arch-harness` 时返回 `None` 保持静默；存在 manifest 但解析异常或 `PATH` 中未安装 CLI 时仅报 `warn`，绝不阻塞 `autopilot` 主流程。

## Alternatives Considered

- **在 `autopilot` 内直接调用 `arch-harness check` 子进程**：引入强依赖与跨工具执行超时管理，违反底座极简独立原则。
- **把架构规则反向合入 `autopilot-hub/rules/`**：模糊治理中枢与架构检测核的边界，违反单轨原则。

## Consequences

- 正面：两仓库边界清晰、互不阻塞，接入方按需叠加。
- 负面：在 `autopilot verify` 中不会自动替用户执行 `arch-harness check`，需通过 `checks.extra_verify` 或 CI 显式调用。
