# Spec: autopilot-extensible-v21

## 目标

在不推翻 v2 收敛且对 `spec-guard`、`delegate`、`kb`、`oil-diff` 保持零代码侵入的前提下，于 `autopilot-hub` 落地 v2.1 极简扩展内核：1 张 `skills`（5 槽位）软指针表、受信任工作区确定性 `autopilot verify`（`checks.extra_verify[]`）、零隐私两步原子计数 `metrics.jsonl`、纯 ASCII `<=320` 字节三宿主上下文分发，以及 `autopilot status` 5 级严格优先级终态。

## 边界

- 仅使用 Python 3.9+ 标准库与 `checkup/yamlsub.py`，零第三方运行时依赖，不写本机绝对路径或用户名。
- `skills` 仅作软路由提示，无权覆盖 `takeover`、审批或 T4 护栏；按 `AUTOPILOT_STATE_DIR/config.json`（默认 `~/.autopilot/config.json`）`trustedRepos` 白名单与 `git symbolic-ref --quiet refs/remotes/origin/HEAD` 执行三档信任基线校验，外部 fork / 浅克隆 / 缺少 `origin/HEAD` / 基线无治理文件均回落 5 槽位全空 `[]`。
- `autopilot verify` 默认 `--dry-run`（仅预览检查计划、零子进程、零写盘），仅显式 `--execute` 时按 `full -> extra_verify` 串行 fail-fast（`--quick` 绝不读取 `extra_verify`），`--json` 严格输出单 JSON 对象，退出码固定为 `0`（通过/预演）/ `1`（命令失败或启动异常）/ `2`（治理无效、停用或空计划）。
- `metrics.py` 仅记录非只读实际执行动作（`verify --execute`、`init`、`upgrade`、`sync-pin`、`teardown`、`solo-release --execute`），严格禁止 `doctor`/`status`/dry-run 写盘；目标文件固定 `<AUTOPILOT_STATE_DIR>/metrics.jsonl`，通过 `lstat` 与两步 `O_NOFOLLOW` 原子校验首行 `autopilot.metrics/v1` schema 后追加。
- `plugins/autopilot/rules/AGENTS.md`（`<=25` 行）为三宿主 4 条完整纪律唯一真相源；`session-protocol.py` 输出严格为纯 ASCII（固定前缀 `<=220` 字节，总长 `<=320` 字节，超限确定性降级为短指针 `skills: custom (run autopilot status --json)`）；`plugins/autopilot/runtime/` 与 `core/` 保持逐字节同步。

## 验收标准

- `tests/test_autopilot_extensible_v21.py`（19 项验收矩阵）、`tests/test_autopilot_config_v2.py`、`tests/test_autopilot_plugin_cli.py` 与双遍全量 `scripts/validate.sh`（含 `/usr/bin/python3`）全部通过。
