# AGENTS.md

<!-- shared:begin -->
## 项目规矩（共享段，与另一指令文件逐字一致）

`autopilot-hub` 维护 `autopilot` 治理中心、共享规范检查（[docs/plugin-standard.md](docs/plugin-standard.md)）与 `solo-release`。

- **合并与 T4**：`.github/workflows/`、权限密钥、hub 接管配置与非纯升版发版配置判 T4（须人确认，纯递增 SemVer `version-bump-only` 豁免 T2）；其余全检与终检通过的低风险 PR 走 `gh pr merge --auto --squash --delete-branch`。
- **测试基线**：仅用 Python 3.9+ 标准库；快检 `scripts/validate.sh --quick`，合并前两遍全量 `scripts/validate.sh` 与 `PYTHON=/usr/bin/python3 scripts/validate.sh`。
- **提交与隐私**：中文提交/PR（带 `feat`/`fix`/`docs` 等前缀），代码注释英文；禁写本机路径/用户名/明文密钥；不碰用户隐私 `kb` 库；先写测试再实现。
- **升钉与边界**：改调用方执行链须按 H1 提醒升钉；授权与职责边界见 [docs/boundaries-and-auth.md](docs/boundaries-and-auth.md)；核心真源见 `docs/{PRD,ARCHITECTURE,GLOSSARY,FLOWS-AND-STATES}.md` 与 `docs/decisions/`。
<!-- shared:end -->

## 只给 Codex
- 审查只报可证明的问题；按任务范围改码并贴出两遍全检结果。
- 活跃模块合同：`spec/CAPABILITY-MAP.md`、`spec/<id>.md`（已完结 `tasks/` 不再留存）。
