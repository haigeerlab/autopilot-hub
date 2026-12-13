# Spec: t4-guard

## 目标

实现 `WORKFLOW-LITE` 下 T4 防自放权 CI 硬护栏：`rules/t4_guard.py`、可复用工作流 `.github/workflows/t4-guard.yml` 及调用示例 `examples/caller-t4-guard.yml`。

## 边界

- 绝不使用 `pull_request_target` 或执行 PR head 代码；严格读取 `base_sha` 处的配置。
- `anti-mistake` 强制校验 Review/评论提交者具备 `WRITE`/`MAINTAIN`/`ADMIN` 权限；`strict-separation` 仅认白名单非作者 `APPROVED` Review。
- 命中 T4 且 `pr.auto_merge != null` 一律阻断；早于最新 `base_ref_changed` 的确认一律作废；发布前复核六元组快照。

## 验收标准

- `tests/test_t4_guard.py` 与 `tests/test_rules.py` 全部通过。
