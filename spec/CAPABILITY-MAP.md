# Capability Map: autopilot hub

> 从自动驾驶第一版起，hub 自己的功能按 spec-guard 新流程开发。总需求、能力图和总体技术方案在 plugin-ecosystem 总账 `research/2026-11-26-自动驾驶目标/`（已批）；本图只列落在 hub 仓库的模块，编号对应总账能力图的行号。历史 v1 切片 `docs/spec/` 已随文档标准化清理（Git 历史保留），现行架构总览见 `docs/ARCHITECTURE.md`。

## 目标

让 hub 在合并前验证通过后把 PR 交给 GitHub 自动合并、盯住 CI 和主干，出事时停下、收紧、通知用户，使用户只需确认需求，其余合并、发版由 autopilot 完成（自动驾驶第一版 R4、R6、S3）。

## 模块

| Module id | Responsibility | Depends on |
|---|---|---|
| hub-auto-merge | 总账能力图第 2 行：合并前验证通过后由 hub 写 `autopilot/verified`、打开 GitHub 自动合并（检查已全绿时直接合并）；本机 `watch` 盯 CI；T4 不打开；CI 变红按三种分；主干变红时停下、收紧、通知，不自动撤回；等太久就停下告诉用户；风险分级按 R4 改 | — |
| hub-release | 总账能力图第 3 行：主干 CI 通过后发版：读需求确认时的提前授权，有就直接发（步骤清单写进汇报），没有或已作废（出现 T4、要升主版本号）就列出清单停下等确认；之后自动走完到本机安装验证；版本 tag 由 hub 用 App 身份推（用户选 A）；已发出的版本有问题时通知用户、不自动撤回；失败或等太久时停下 | hub-auto-merge |
| autopilot-config-v2 | 收敛双文件正交配置：基于 `checkup/yamlsub.py` 解析 `.github/autopilot.yml` / `.gitlab/autopilot.yml`，实现 `enabled: false` 短路、`takeover` 严序合并、`migration_mode` 等价校验与旧 `.github/autopr/*` 兼容层 | hub-release |
| t4-guard | `WORKFLOW-LITE` 下 T4 防自放权 CI 硬护栏：`rules/t4_guard.py` 与 `.github/workflows/t4-guard.yml`，实现 `anti-mistake`/`strict-separation` 双档、六元组快照绑定、全事件无过滤重算、`base_ref_changed` 失效与 `auto_merge` 阻断 | autopilot-config-v2 |
| plugin-release-driver | 通用插件发版驱动 `pipeline/drivers/plugin_driver.py`：取代 4 仓重复 `autopilot_release.py`，强制 `prepare`/`auto-confirm` 权限与独立确认凭证、受控 `hooks`、附注 tag 解引用对账、逐宿主 `--resume` 恢复及 Codex `local` marketplace 刷新修复 | autopilot-config-v2 |
| autopilot-plugin-cli | 三宿主插件外壳 `plugins/autopilot/` 与生命周期 CLI：提供 `rules/AGENTS.md`、Claude/Codex `SessionStart` 协议注入、`core/lifecycle.py`（`init`/`doctor`/`upgrade`/`sync-pin`/`teardown`）、GitHub/GitLab(`manual-only`) 适配器及 `legacy/` 隔离声明 | t4-guard, plugin-release-driver |
| autopilot-extensible-v21 | v2.1 极简无侵入扩展：`core/config.py`（`skills` 五槽位指针表、`checks.extra_verify[]`、`trustedRepos`+`origin/HEAD` 三档信任基线、`resolve_status` 5 级终态）、`core/verify.py`（`autopilot verify` 默认 `--dry-run` / `--execute` 串行 fail-fast）、`core/metrics.py`（`AUTOPILOT_STATE_DIR/metrics.jsonl` 两步原子计数）、`session-protocol.py` 纯 ASCII `<=320` 字节自适应注入、`rules/AGENTS.md` 4 条纪律补丁与 `cli.py` 入口对齐 | autopilot-plugin-cli |

Build order: hub-auto-merge → hub-release → autopilot-config-v2 → t4-guard → plugin-release-driver → autopilot-plugin-cli → autopilot-extensible-v21

<!-- 总账能力图第 9 行 hub-cleanup 开工时再加。 -->

---

## 审阅记录

- [x] 模块边界确认
- [x] 依赖方向单向无环
- [x] module id 已定稿
- [x] 构建顺序符合依赖拓扑

审阅人：用户（原话「批准」，同时批了产物语言设为中文）
日期：2026-11-27
