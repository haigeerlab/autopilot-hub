# Todo: autopilot-extensible-v21

- [x] Task 1：建分支并完成 `spec/CAPABILITY-MAP.md`、`spec/autopilot-extensible-v21.md`、`README.md` 与 `tasks/autopilot-extensible-v21/{plan,todo}.md` 建档
- [x] Task 2：编写 `tests/test_autopilot_extensible_v21.py`（19 项必测矩阵）先跑确认红灯
- [x] Task 3：实现 `core/config.py`、`core/verify.py` 与 `core/metrics.py`
- [x] Task 4：更新 `session-protocol.py`、`rules/AGENTS.md`、`scripts/cli.py`，同步 `runtime/core/` 并更新 `tests/test_autopilot_plugin_cli.py`
- [x] 最终验收（gate）：双遍全量 `scripts/validate.sh` 与四仓只读冒烟通过；2 轮 Codex 只读终检清零首轮全部阻断并修复次轮 CRLF 二进制比对问题
