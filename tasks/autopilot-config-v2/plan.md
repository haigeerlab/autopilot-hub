# Plan: autopilot-config-v2

- Task 1：编写 `tests/test_autopilot_config_v2.py` 覆盖 YAML 子集拒绝、路径互斥、`enabled: false` 短路、GitLab 锁定 `human`、`release: auto` 拒绝、`takeover` 取严合并、`migration_mode` 等价校验与 4 仓旧样本回归。
- Task 2：实现 `core/__init__.py`、`core/config.py` 并适配 `risk/tiers.py` 优先读取 `.github/autopilot.yml`。
- 最终验收（gate）：`tests/test_autopilot_config_v2.py` 与 `tests/test_risk.py` 全绿。
