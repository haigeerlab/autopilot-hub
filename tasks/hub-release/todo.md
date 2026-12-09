# Todo: hub-release

测试命令：`scripts/validate.sh --quick`（日常）；`scripts/validate.sh && PYTHON=/usr/bin/python3 scripts/validate.sh`（推送前）

- [x] Task 1：发布范围、模块归属与需求分组
  - 验证：R1
  - 文件：`pipeline/release_gate.py`、`tests/test_release_gate.py`
- [x] Task 2：路线判定、版本号与确认解析
  - 验证：R2、R3、R4
  - 文件：`pipeline/release_gate.py`、`tests/test_release_gate.py`
- [x] Task 3：上限的授权放宽与最终档位
  - 验证：R5
  - 文件：`pipeline/limits.py`、`pipeline/engine.py`、`tests/test_limits.py`、`tests/test_engine.py`
- [x] Checkpoint 1（report）：R1～R5 通过（2026-11-28：test_release_gate 53 项、AuthorizedCapTest＋FinalLevelTest 18 项，limits／engine／release_gate／templates 合计 147 项，validate.sh --quick 通过）
- [x] Task 4：引擎新入口、资格、新模板与清单
  - 验证：R9（TargetOrderTest）、R16
  - 文件：`pipeline/engine.py`、`pipeline/templates/plugin-auto.yml`、`orchestrator/cli.py`、`tests/test_engine.py`、`tests/test_pipeline.py`
- [x] Task 5：建 tag、推 tag、等 Release 守卫步骤
  - 验证：R6、R7、R8
  - 文件：`pipeline/engine.py`、`orchestrator/cli.py`、`orchestrator/token.py`、`tests/test_engine.py`、`tests/test_release_checkout.py`
- [x] Checkpoint 2（gate）：推送并开实现 PR 一（Task 1～5），用户说「合并」（2026-11-29 hub#107 由用户合并，4703038；合并前两份独立审查 5 条成立已修）
- [x] Task 6：发版状态、锁、幂等与收尾
  - 验证：R11（RecoveryTest）
  - 文件：`orchestrator/state.py`、`pipeline/engine.py`、`tests/test_state.py`、`tests/test_engine.py`
- [x] Task 7：watch 接入
  - 验证：R9（ReleaseQueueTest）、R10、R11（ReleaseResumeTest）、R17
  - 文件：`orchestrator/watch.py`、`orchestrator/state.py`、`orchestrator/cli.py`、`tests/test_watch.py`
- [x] Task 8：人批交接与通知
  - 验证：R12、R13
  - 文件：`pipeline/engine.py`、`orchestrator/cli.py`、`orchestrator/watch.py`、`tests/test_engine.py`、`tests/test_watch.py`
- [x] Checkpoint 3（report）：R9～R13、R17 通过（2026-11-30：R12＋R13 24 项；R17 test_orchestrator／watch／state／classify 327 项；engine 等六组 281 项，含 R9～R11 各类；validate.sh --quick 通过）
- [x] Task 9：README、CHANGELOG、职责边界
  - 验证：R18
  - 文件：`README.md`、`README.en.md`、`CHANGELOG.md`、`CLAUDE.md`、`AGENTS.md`
- [x] Checkpoint 4（gate）：推送并开实现 PR 二（Task 6～9），已合并至 `main`
- [x] Task 10：`release-limits.json` 升 v2（已完成，含 `authorized_cap: "auto-confirm"`）
  - 验证：R5、R18
  - 文件：`release-limits.json`、`tests/test_limits.py`
- [x] Checkpoint 5（gate）：`release-limits.json` v2 与后续接入 PR 已合并至 `main`
- [x] Checkpoint 6（gate）：已完成 `solo-release` 实测发版闭环（`delegate v0.17.0` / `spec-guard v0.103.0`）

## Skill 使用记录

- 需求与技术方案：spec-driven-development（复述、假设先确认）；外部审查用 delegate:review。
