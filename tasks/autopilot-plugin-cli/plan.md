# Plan: autopilot-plugin-cli

- Task 1：编写 `tests/test_autopilot_plugin_cli.py` 覆盖 `init`/`doctor`/`upgrade`/`sync-pin`/`teardown`、`session-protocol.py`、GitLab `manual-only` 与三宿主清单一致性。
- Task 2：实现 `adapters/`、`core/lifecycle.py`、`plugins/autopilot/` 全套清单/规则/Hooks/Skills/CLI、`docs/legacy-boundaries.md`、`orchestrator/cli.py` 转发与 `README.md` 更新。
- 最终验收（gate）：全套静态门禁与双遍全量 `validate.sh` 全绿。
