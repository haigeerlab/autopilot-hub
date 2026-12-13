# Spec: autopilot-config-v2

## 目标

基于 `checkup/yamlsub.py` 提供 `.github/autopilot.yml` / `.gitlab/autopilot.yml` 双文件正交配置解析器 `core/config.py`，实现 `enabled: false` 最高优先级短路、`takeover` 严序合并、`migration_mode` 等价断言，以及向后兼容旧 `.github/autopr/*` 并适配 `risk/tiers.py`。

## 边界

- 仅使用 Python 3.9+ 标准库与 `checkup/yamlsub.py`。
- `.github/autopilot.yml` 与 `.gitlab/autopilot.yml` 互斥共存；`migration_mode: false` 时与 `.github/autopr/*` 并存拒绝。
- `forge: gitlab` 在 v2.0 强制 `takeover.merge == "human"`；`takeover.release` 拒绝 `auto`。

## 验收标准

- `tests/test_autopilot_config_v2.py` 与 `tests/test_risk.py` 全部通过（含 4 仓旧配置样本等价回归）。
