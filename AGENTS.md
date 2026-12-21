# AGENTS.md

Codex 进入本仓库时读这份文件。

<!-- shared:begin -->
## 项目规矩（Claude Code 与 Codex 共用，两份文件这一段逐字相同）

本仓库是 haigeerlab 自动维护系统 autopilot 的中心仓库（单人轻量发版 `solo-release`、插件开发规范与共用检查均在此维护），各仓库按 40 位提交 SHA 引用。开发规范见 [docs/plugin-standard.md](docs/plugin-standard.md)。

- **合并口径（`WORKFLOW-LITE` + 规范 F3）**：`.github/workflows/`、非纯升版发布配置（纯递增 SemVer 的插件清单与 `package.json` 顶层升版已由 `version-bump-only` 豁免为 T2，可 `--auto` 自动合并）、权限令牌密钥配置、hub 接管配置（`.github/autopilot.yml` 等）判 T4，由用户在对话里确认合并；已通过全量测试与独立只读红线终检的低风险 PR，开完 PR 直接执行 `gh pr merge <PR#> --auto --squash --delete-branch`（CI 已绿则直接 `--squash --delete-branch`）。
- **只用 Python 标准库**，兼容 macOS 自带的 `/usr/bin/python3`（3.9）。日常改完跑 `scripts/validate.sh --quick`；合并前跑全量，两遍：`scripts/validate.sh` 和 `PYTHON=/usr/bin/python3 scripts/validate.sh`。
- **先写测试再实现**；模块规格写在 `spec/`（`spec/CAPABILITY-MAP.md`、`spec/<id>.md`）。
- **提交说明、PR 标题和正文用中文**，第一行带类型前缀（feat / fix / docs / chore / test / ci / refactor）。代码和注释沿用仓库原有英文。
- **公开仓库，不写本机路径和用户名**；令牌、私钥、JWT 不进文件或日志，只经标准输入或环境变量传递。
- **改到调用方执行部分要通知升钉**（规范 H1）：`.github/workflows/`、`admission/`、`degrade/`、`rules/`、`core/`、`adapters/`、`plugins/autopilot/`、`risk/`、共享检查代码。
- **不读、不上传用户的 kb 知识库仓库**；只有 `kb-plugin` 在接入范围内。

## autopilot 授权与职责边界

现行轻量研发流与长期授权、职责边界正文见 [docs/boundaries-and-auth.md](docs/boundaries-and-auth.md)。
<!-- shared:end -->

## 只给 Codex

- 审查只报能证明的问题（失败的运行、用户可遇缺陷、跑不过的检查、改错的文档），其余写成建议。
- 改码时按任务范围执行，改完跑上述两遍全量测试并贴出结果。
- 规格与任务：`spec/CAPABILITY-MAP.md`、模块 `spec/<id>.md`、隔离 `tasks/<id>/{plan,todo}.md`（`.agent/config.json` 为准）。
