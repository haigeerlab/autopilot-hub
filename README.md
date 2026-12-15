# autopilot-hub

[English](README.en.md)

haigeerlab 自动维护系统 `autopilot v2` 的中心仓库，遵循 **Policy in Plugin, Config in Repo, Guard in GitHub/GitLab** 架构：三宿主治理插件、正交配置内核、T4 防自放权 CI 护栏、确定性插件发版驱动与插件开发规范共享检查均在此维护，各仓库通过 40 位提交 SHA 固定引用。

- 插件开发规范：[docs/plugin-standard.md](docs/plugin-standard.md)
- 授权口径与职责边界：[docs/boundaries-and-auth.md](docs/boundaries-and-auth.md)
- 兼容与退役边界：[docs/legacy-boundaries.md](docs/legacy-boundaries.md)

## 核心架构与能力

### 1. 单文件治理与 `strict-min` 合并（`core/config.py`）
- **单文件冷启动**：业务仓或插件仓仅需放置 `.github/autopilot.yml`（或 GitLab `.gitlab/autopilot.yml`，v2 锁定 `merge: human`）且 `enabled != false` 即可生效，无需预先配置 `.agent/config.json`。[规格](spec/autopilot-config-v2.md)
- **严格取小（`strict-min`）**：若仓库同时存在 `.agent/config.json`（含 `takeover` / `moduleTakeover`），系统自动取两者中更保守的权限上限，只紧不松；配置异常或缺失模块时 Fail-Closed 收敛为人工审批。
- **v2.1 极简扩展**：支持 5 槽位 `skills` 软路由指针（受 `trustedRepos` + `origin/HEAD` 三档信任基线保护）、`checks.extra_verify[]` 与 linked worktree 隔离策略透出。[规格](spec/autopilot-extensible-v21.md)

### 2. 三宿主插件与生命周期 CLI（`plugins/autopilot/`）
[`plugins/autopilot/`](plugins/autopilot/.claude-plugin/plugin.json) 为 Claude Code、Codex 与 Antigravity（AGY）提供独立可安装的治理插件包（内置 `runtime/` 零外部检出依赖）：
- **`SessionStart` 策略注入**：仅当仓内存在治理文件且 `enabled != false` 时激活，注入 `<= 320` 字节纯 ASCII 上下文，指向统一纪律真相源 [`plugins/autopilot/rules/AGENTS.md`](plugins/autopilot/rules/AGENTS.md)。
- **插件 Skills**：覆盖初始化、环境体检与拆除等日常治理运维。
- **插件 CLI（`plugins/autopilot/scripts/cli.py`）**（[规格](spec/autopilot-plugin-cli.md)）：
  - `init`：按平台与项目模板（`plugin` / `frontend` / `service`）写入治理 YAML 与调用方 workflows；
  - `doctor`：核查配置合法性、caller workflow 40 位 Hub SHA 钉刺及宿主 hook 状态；
  - `upgrade` / `sync-pin`：预览或原子升级仓内所有 Hub 调用方 workflow 的 40 位 SHA 钉刺（以 [standard-target.json](standard-target.json) 为准）；
  - `teardown`：清理治理文件与受管 workflows（默认严格保留 `.agent/config.json`）；
  - `verify`：默认 `--dry-run` 只读预览，显式 `--execute` 后按 `checks.full` → `extra_verify` 串行校验；
  - `status`：查看当前生效 `takeover`、`skills` 与 `worktree` 策略摘要；
  - `solo-release`（别名 `release`）：执行单人确定性插件发版链。

### 3. GitHub 硬门禁与共享规则（`rules/` & `.github/workflows/`）
- **T4 防自放权护栏（`t4-guard`）**：[`rules/t4_guard.py`](rules/t4_guard.py) 与可复用工作流 [`.github/workflows/t4-guard.yml`](.github/workflows/t4-guard.yml)（[调用示例](examples/caller-t4-guard.yml)）严格读取 `base_sha` 配置（绝不运行 PR 代码），拦截未获有效人工审批或已挂载 `auto-merge` 的 T4 PR，支持 `anti-mistake`（`/t4-approve <base_ref>:<head_sha12>` 或维护者 `APPROVED` Review）与 `strict-separation`。[规格](spec/t4-guard.md)
- **共享规则与规范卡检查（`rules.yml`）**：[`.github/workflows/rules.yml`](.github/workflows/rules.yml)（[调用示例](examples/caller-autopilot-rules.yml)）运行路径隐私（`local_paths.py`）、密钥扫描（`no_secrets.py`）、版本一致（`version_consistency.py`）、提交格式与中文检查（`commit_format.py`、`chinese_commit.py`）、压制注释预算（`suppression_budget.py`）、workflow 安全审计（`workflow_audit.py` + `zizmor`）；另有 `release_tag.py`（[调用示例](examples/caller-release-tag.yml)）、`frontmatter.py`、`check_bash32.py` 与标准 CI 模板（[caller-ci-standard.yml](examples/caller-ci-standard.yml)）。
- **风险分级、准入与降级**：保留 [`risk/tiers.py`](risk/tiers.py)（[切片 4](docs/spec/slice-4.md)）、[`admission/`](admission/decide.py)（[切片 7–9](docs/spec/slice-7.md)）与 [`degrade/`](degrade/run.py)（[切片 2](docs/spec/slice-2.md)）供可复用工作流调用；[`correction/cli.py`](correction/cli.py) 记录纠错 issue（[切片 6](docs/spec/slice-6.md)）。

### 4. 单人确定性发版（`solo-release`）与 `WORKFLOW-LITE`
- **通用插件发版驱动**：`plugins/autopilot/scripts/cli.py solo-release` 由 [`pipeline/drivers/plugin_driver.py`](pipeline/drivers/plugin_driver.py) 驱动（[规格](spec/plugin-release-driver.md)），串行执行预检、版本与 CHANGELOG 准备、本地附注 tag 与推远端、等待 Release、三宿主 CLI 安装核验与重开提醒，并兼容旧 `.github/autopr/interface.yml` 5+1 入口（[`pipeline/solo.py`](pipeline/solo.py)）。维护者操作细节见 [plugins/autopilot/references/maintainer-ops.md](plugins/autopilot/references/maintainer-ops.md)。
- **`WORKFLOW-LITE` 合并口径**：低风险 PR 通过本地全量验证与槽位 3 独立只读审查（0 阻断）后，直接使用 `gh pr merge <PR#> --auto --squash --delete-branch` 原生自动合并；触及 `.github/workflows/`、发版/版本配置、权限令牌或 `risk.T4` 路径的 PR 由 `t4-guard` 硬门禁拦截，经人工审批后合并。

## 快速开始

在目标仓库根目录运行插件 CLI 初始化（写入前需显式传 `--confirm`）：

```sh
python3 -B <plugin-root>/scripts/cli.py init --repo . --confirm --json
python3 -B <plugin-root>/scripts/cli.py doctor --repo . --json
python3 -B <plugin-root>/scripts/cli.py status --repo . --json
```

本地测试验证：

```sh
bash scripts/validate.sh --quick   # 日常改动快检
bash scripts/validate.sh           # 合并前全量检查
```

## 约束与兼容性

- 仅使用 Python 3.9+ 标准库（兼容 macOS `/usr/bin/python3`）与 Bash 3.2，零第三方运行时依赖。
- 公开仓库严禁写入本机路径、用户名或明文密钥；所有外部调用均通过 40 位提交 SHA 固定引用本仓库。
- v1 本机编排与独立体检等旧版引擎已在 v2 收敛中退役（详见 [docs/legacy-boundaries.md](docs/legacy-boundaries.md) 与 [CHANGELOG.md](CHANGELOG.md)），完整能力索引见 [spec/CAPABILITY-MAP.md](spec/CAPABILITY-MAP.md)。

## 许可证

[MIT](LICENSE)
