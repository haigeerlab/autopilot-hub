# Spec: plugin-release-driver

## 目标

实现通用插件发版驱动 `pipeline/drivers/plugin_driver.py` 并接入 `pipeline/solo.py`，替代 4 个活跃插件仓复制的 `scripts/autopilot_release.py`。

## 边界

- 强制校验工作区洁净后才执行任何受控 `hooks`（`impact`/`pre_prepare`/`post_install_verify`），禁止覆写 `tag`/`publish_wait`/`record`。
- 严格执行 `enabled: false`/`human`/`prepare`/`auto-confirm` 权限边界；`auto-confirm` 推 tag 前必须核验独立授权凭证文件（`--confirm-file`）。
- 附注 tag 对账先解引用至底层 commit SHA；状态文件记录逐宿主安装与验证状态供 `--resume` 断点恢复；修复 Codex `local` marketplace 刷新分支。

## 验收标准

- `tests/test_plugin_release_driver.py` 与 `tests/test_solo_release.py` 全部通过。
