# Plan: autopilot-extensible-v21

- Task 1：更新 `spec/CAPABILITY-MAP.md`、`README.md`，新建 `spec/autopilot-extensible-v21.md` 与 `tasks/autopilot-extensible-v21/{plan,todo}.md`。
- Task 2：TDD 先行编写 `tests/test_autopilot_extensible_v21.py`，完整覆盖 `02-实施契约与接口规格.md` 第六节 19 项验收矩阵并确认初始红灯。
- Task 3：扩展 `core/config.py`，新增 `core/verify.py` 与 `core/metrics.py`。
- Task 4：更新 `plugins/autopilot/hooks/session-protocol.py`、`plugins/autopilot/rules/AGENTS.md`、`plugins/autopilot/scripts/cli.py`，同步 `plugins/autopilot/runtime/core/` 并更新 `tests/test_autopilot_plugin_cli.py`。
- 最终验收（gate）：双遍全量 `scripts/validate.sh`、四仓只读冒烟与 Codex 只读红线终检全部通过。
