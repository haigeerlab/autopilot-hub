# Plan: plugin-release-driver

- Task 1：编写 `tests/test_plugin_release_driver.py` 覆盖 `enabled: false` / `prepare` 硬停、`auto-confirm` `--confirm-file` 校验、工作区脏拒跑 hook、附注 tag 解引用对账、Codex `local` vs `git` marketplace 分支与逐宿主 `--resume` 恢复。
- Task 2：实现 `pipeline/drivers/__init__.py`、`pipeline/drivers/plugin_driver.py` 并更新 `pipeline/solo.py` 兼容路由。
- 最终验收（gate）：`tests/test_plugin_release_driver.py` 与 `tests/test_solo_release.py` 全绿。
