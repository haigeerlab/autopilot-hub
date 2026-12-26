# autopilot-hub 术语与字典（GLOSSARY）

> 本文件是 `autopilot-hub` 术语、配置键、枚举值、风险分级、退出码、诊断码与环境变量的单一字典；所有取值均以源码为准。
> **最后核对**：2026-12-22（基线提交 `896ef69`）

---

## 1. 核心术语

| 术语 | 定义 |
|---|---|
| `Policy in Plugin, Config in Repo, Guard in GitHub/GitLab` | v2 核心架构原则：协作纪律随插件注入会话，策略随仓库单文件配置声明，高危防线落在远端 CI 硬门禁 |
| `strict-min` | 当 `.github/autopilot.yml`（或 `.gitlab/autopilot.yml`）与 `.agent/config.json` 同时存在时，`takeover` 三维度各自取两者中更保守的权限上限 |
| `Fail-Closed` | 配置损坏、缺失、分页截断、权限校验失败或快照漂移时，默认阻断或退回 `human` 人工审批，绝不静默放行 |
| `WORKFLOW-LITE` | 现行默认轻量合并流：低风险 PR 经本机全检与槽位 3 终检后挂载原生 `gh pr merge --auto --squash --delete-branch`，T4 由 `t4-guard` 硬拦截人工放行 |
| `t4-guard` | 远端防自放权 CI 门禁（`rules/t4_guard.py` + `.github/workflows/t4-guard.yml`），严格读取 `base_sha` 配置并向 PR `head_sha` 发布 `autopilot/t4-guard` Commit Status |
| `version-bump-only` | `risk/tiers.py` 豁免规则：插件清单、`package.json` 顶层或 `pyproject.toml`（`[project]` / `[tool.poetry]` 段，基于可信基线完整 TOML 校验或首行起点补丁）仅严格递增合法 SemVer `version` 字段时，风险档由 T4 降为 T2 |
| `Hub SHA 钉刺` | 调用方 workflow 引用 `haigeerlab/autopilot-hub/.github/workflows/<name>.yml@<40-hex>` 及 `hub_ref` 时固定的 40 位提交 SHA，单一目标源为 `standard-target.json` |
| `solo-release` | 单人确定性插件发版流程（`pipeline/drivers/plugin_driver.py`），Core 独占 `tag`、`publish_wait`、`record` 阶段 |
| 槽位 0–4 | AI Engineering Harness 松耦合五槽位：0 摸底（`kb`）、1 定目标（`autopilot` / `spec-guard`）、2 全速干、3 红线终检（`delegate`）、4 验收与沉淀 |

---

## 2. 治理配置键与合法枚举（`core/config.py`）

治理文件路径：GitHub / local 为 `.github/autopilot.yml`，GitLab 为 `.gitlab/autopilot.yml`。

| 顶层键（`TOP_KEYS`） | 合法值 / 说明 |
|---|---|
| `version` | 配置协议版本（当前为 `1`） |
| `enabled` | 布尔值；设为 `false` 时立即短路禁用并保持静默 |
| `migration_mode` | 布尔值；用于兼容旧 `.github/autopr/risk-tiers.{yml,json}` 双格式等价校验 |
| `profile` | `lite` \| `managed` |
| `forge` | `github` \| `gitlab` \| `local` |
| `template` | `plugin` \| `frontend` \| `service` \| `content` \| `contract` \| `generic` |
| `takeover` | 对象 `{design, merge, release}`（仅 `.agent/config.json` 支持字符串预设名与 `preset` 字段） |
| `t4_policy` | 对象 `{mode, allowed_approvers}`；`mode` 为 `anti-mistake` \| `strict-separation` |
| `checks` | 对象 `{full, quick, extra_verify}`；`extra_verify` 最多 `10` 条，每条最长 `256` 字符 |
| `risk` | 对象 `{T0, T1, T2, T3, T4}` 路径模式列表 |
| `release` | 对象 `{mode, driver, pluginDir, pluginName, marketplace, manifests, interfaceJson, hooks}` |
| `skills` | 已退役历史兼容键（仅保留于 `TOP_KEYS`，解析时静默忽略） |

### 2.1 `takeover` 权限序与预设（越靠左越保守）

- `design`（`DESIGN_ORDER`）：`human` < `reviewer`
- `merge`（`MERGE_ORDER`）：`human` < `auto`
- `release`（`RELEASE_ORDER`）：`human` < `prepare` < `auto-confirm` < `auto`
- 治理 YAML 中 `release` 允许上限（`GOV_RELEASE_ALLOWED`）：`human` \| `prepare` \| `auto-confirm`（不允许在治理 YAML 中直接写 `auto`）

| 预设名（`PRESETS`，仅 `.agent/config.json`） | `design` | `merge` | `release` |
|---|---|---|---|
| `none` | `human` | `human` | `human` |
| `plan` | `human` | `human` | `human` |
| `design` | `reviewer` | `human` | `human` |
| `merge` | `reviewer` | `auto` | `human` |
| `autopilot` | `reviewer` | `auto` | `auto-confirm` |

### 2.2 `release` 枚举

- `release.mode`：`solo` \| `none`
- `release.driver`：`plugin` \| `custom`
- 允许的 hook 键（`ALLOWED_RELEASE_HOOKS`）：`impact`、`pre_prepare`、`post_install_verify`
- Core 独占禁止 hook 覆盖的阶段（`FORBIDDEN_HOOK_KEYS`，定义于 `pipeline/drivers/plugin_driver.py`）：`tag`、`publish_wait`、`record`
- 受支持的安装验证宿主（`SUPPORTED_HOSTS`，定义于 `pipeline/drivers/plugin_driver.py`）：`claude`、`codex`、`agy`

---

## 3. 风险分级 T0–T4（`risk/templates.json`）

> 判定规则：命中最高 T3/T4 规则者优先；否则取最低 T0/T1/T2 规则；未匹配路径取模板默认值（无模板时 `T2`）。

| 级别 | 常见通用/插件路径 | 合并与放行语义 |
|---|---|---|
| `T4` | 节选：`.github/workflows/**`、`.github/autopilot.yml`、`.gitlab/autopilot.yml`、`.claude-plugin/**`、`.codex-plugin/**`、`.antigravity-plugin/**`、`package.json`、`pyproject.toml`、`.github/autopr/**`、`*.pem`、`.env*`、`.agent/config.json`、`audit/baselines.json`、`release-limits.json`、`bot-identity.json`、`standard-target.json`、`plugin.json`、`interface.json`、`hooks.json`、`mcp_config.json`、`scripts/validate.sh`（本仓附加 `risk/templates.json`） | `t4-guard` 硬阻断；禁挂 `auto-merge`；须人工审批 |
| `T3` | `CLAUDE.md`、`AGENTS.md`（及各子目录同名文件） | 高审慎改动（通常需重点审阅） |
| `T2` | 插件 `commands/**`、`skills/**`，或 `version-bump-only` 纯递增 SemVer 豁免 | 常规功能改动；满足门禁可走自动合并 |
| `T1` | `tests/**`、`test_*.py`、`test-*.sh`、`docs/research/**` | 测试与调研文档 |
| `T0` | `README*.md`、`CHANGELOG.md`、`RELEASING*.md`、模板类 `docs/**` | 最低风险文档改动 |

---

## 4. 插件 CLI 子命令与退出码（`plugins/autopilot/scripts/cli.py`）

| 子命令 | 写盘确认参数 | 核心用途 |
|---|---|---|
| `init` | `--confirm`（缺失退出 `2`） | 写入治理 YAML、调用方 workflows，可选 `--with-constraints` 生成初始 `CONSTRAINTS.md`（不覆盖已有文件） |
| `doctor` | 只读 | 检查配置合法性、40 位 Hub SHA 钉刺、宿主状态与可选 `arch-harness` 感知联动 |
| `upgrade` | 默认 dry-run；`--confirm` / `--apply` 写盘 | 预览或原子升级调用方 workflows 的 Hub SHA 钉刺 |
| `sync-pin` | `--execute`（缺失退出 `2`） | 将仓内 caller workflows 统一钉到指定 40 位 `--hub-sha` |
| `teardown` | `--confirm`（缺失退出 `2`） | 移除受管治理配置与 caller workflows（默认保留 `.agent/config.json`，显式 `--purge-agent-config` 才删除） |
| `verify` | 默认 `--dry-run`；`--execute` 串行执行 | 按治理配置 `checks` 预览或执行本地校验（支持 `--quick`） |
| `solo-release`（别名 `release`） | 默认 dry-run；`--execute` 正式执行 | 按仓内 `release` 契约执行或预演插件发版链（支持 `--confirm-file`、`--resume`、`--skip-check`、`--wait-sec`、`--codex-marketplace`） |
| `status` | 只读 | 输出当前仓库（及可选 `--module`）生效的 `takeover` 与治理摘要 |

### 4.1 `verify` 退出码（`core/verify.py`）

| 退出码 | 含义 |
|---|---|
| `0` | `--dry-run` 预览成功，或 `--execute` 全部计划步骤退出 `0` |
| `1` | 某一步骤退出非零或无法启动（`OSError`） |
| `2` | 治理配置缺失/损坏/冲突/禁用，或检查计划为空（未启动任何子进程） |

---

## 5. `t4-guard` 诊断码与 Commit Status 映射（`rules/t4_guard.py`）

Commit Status context：`autopilot/t4-guard`

| 诊断码（`reason`） | `ok` | Commit Status `state` | 说明 |
|---|---|---|---|
| `autopilot-disabled` | `true` | `success` | `base_sha` 治理配置显式 `enabled: false` |
| `non-t4` | `true` | `success` | PR 改动风险级别低于 T4 |
| `t4-approved` | `true` | `success` | 命中 T4 且已通过对应模式的有效人工确认 |
| `t4-approval-required` | `false` | `pending` | 命中 T4 但尚无有效人工放行确认（等待 Approve 或 `/t4-approve`） |
| `t4-auto-merge-queued` | `false` | `failure` | 命中 T4 且 PR 已挂载 `auto-merge` |
| `api-pagination-incomplete` | `false` | `failure` | PR 文件列表分页不完整，按 Fail-Closed 阻断 |
| `base-config-invalid` | `false` | `failure` | `base_checkout` 与 `base_sha` 不一致或治理配置无法解析 |
| `timeline-incomplete` | `false` | `failure` | PR timeline / review / comment 分页不完整或 `base_ref_changed` 缺有效时间戳 |
| `permission-check-failed` | `false` | `failure` | 审批候选人权限校验失败 |
| `snapshot-drifted-before-publish` | `false` | `failure` | 发布状态前实时复核发现快照漂移或已失效 |

---

## 6. 关键环境变量

| 变量名 | 使用位置 | 说明 |
|---|---|---|
| `AUTOPILOT_HUB_DIR` | `cli.py`、`session-protocol.py` | 显式覆盖运行时模块搜索目录（优先于内置 `runtime/`） |
| `AGENT_MEMOS_DIR` | `session-protocol.py` | 覆盖本机待拍板备忘录目录（默认 `~/.agent-memos`） |
| `CLAUDE_PROJECT_DIR` | `session-protocol.py` | 指定当前项目根目录（未传 `--project-dir` 时使用） |
| `AUTOPILOT_CODEX_MARKETPLACE` | `plugin_driver.py` | 为 `solo-release` 提供默认 Codex marketplace 名称 |
| `AUTOPILOT_RELEASE_VERSION` / `AUTOPILOT_RELEASE_TARGET` | `plugin_driver.py`、`solo.py` | 发版 hook 注入的目标纯净版本号与 40 位 HEAD 提交 SHA |
| `GH_TOKEN` / `GITHUB_TOKEN` | `core/verify.py` | `verify --execute` 执行本地检查前会显式**剥离**上述令牌 |
| `GIT_TERMINAL_PROMPT` | `core/verify.py` | `verify --execute` 强制设为 `0`，防止交互式认证挂起 |
