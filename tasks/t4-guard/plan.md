# Plan: t4-guard

- Task 1：编写 `tests/test_t4_guard.py` 覆盖非 T4 放行、T4 无批阻断、`auto_merge` 阻断、`base_ref_changed` 切走切回失效、评论编辑/删除失效、无写权限拒批、`strict-separation` 白名单与同作者拒批、分页截断与快照漂移 fail-closed。
- Task 2：实现 `rules/t4_guard.py`、`.github/workflows/t4-guard.yml` 与 `examples/caller-t4-guard.yml`。
- 最终验收（gate）：`tests/test_t4_guard.py` 与 `tests/test_rules.py` 全绿。
