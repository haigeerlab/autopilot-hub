# ADR-003：治理配置与 `.agent/config.json` 实行 `strict-min` 合并与 Fail-Closed

- **Status**: Accepted
- **Date**: 2026-12-09

## Context

部分仓库同时安装了 `spec-guard`（写入 `.agent/config.json`）与 `autopilot`（读取 `.github/autopilot.yml` 或 `.gitlab/autopilot.yml`）。两处配置都可能声明 `takeover` 权限档位，若优先级模糊或任一处解析失败时默认放行，会导致越权自动合并或自动发版。

## Decision

1. 无 `.agent/config.json` 时，允许仅凭治理 YAML 单文件冷启动。
2. 同时存在 `.agent/config.json` 时，`core/config.py` 对 `design` / `merge` / `release` 三个维度分别取两者更保守的值（`strict-min`）。
3. 治理 YAML 中 `release` 最高允许 `auto-confirm`（不允许写 `auto`）。
4. 治理 YAML 通过 `checkup/yamlsub.py` 严格子集解析，拒绝重复键、锚点、Tab 缩进等歧义语法；任何损坏、冲突或不可读情形均触发 `Fail-Closed`，退回全 `human`。
5. `autopilot teardown` 默认保留 `.agent/config.json`，不侵入 `spec-guard`。

## Alternatives Considered

- **`.github/autopilot.yml` 直接覆盖 `.agent/config.json`**：可能绕过用户在 `spec-guard` 侧设定的更严格人工上限。
- **使用宽松的第三方 YAML 解析器**：引入外部依赖违背 Python 纯标准库基线，且易受锚点/重复键覆盖风险影响。

## Consequences

- 正面：多插件共存时权限只会更紧不会更松，配置损坏不会造成静默误放行。
- 负面：使用复杂 YAML 特性（如锚点、别名）的配置会被拒绝，需保持平面简洁写法。
