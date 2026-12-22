# autopilot-hub 架构说明（ARCHITECTURE）

> **设计原则**：`Python >= 3.9` 纯标准库（零第三方运行时依赖，兼容 macOS `/usr/bin/python3`）+ `Bash 3.2`。
> **最后核对**：2026-12-22（基线提交 `896ef69`）

---

## 1. 总体拓扑

`autopilot-hub` 由三部分组成：可复用治理/规则内核、独立可分发的插件壳 `plugins/autopilot/`、以及面向 GitHub Actions 的可复用工作流。

```text
仓库配置 (.github/autopilot.yml 或 .gitlab/autopilot.yml)
        │  可选叠加 .agent/config.json (strict-min)
        ▼
┌──────────────────────────────────────────────────────────┐
│  核心配置与生命周期 (core/)                               │
│  config.py · lifecycle.py · verify.py · harness.py       │
├──────────────────────────────────────────────────────────┤
│  策略判定与共享规则 (risk/, rules/, admission/, degrade/) │
│  tiers.py · t4_guard.py · local_paths.py · no_secrets.py │
│  version_consistency.py · release_tag.py · frontmatter.py│
│  workflow_audit.py · commit_format.py · chinese_commit.py│
│  check_bash32.py · suppression_budget.py · hygiene_budget│
│  constraints_budget.py · skill_budget.py · host_symmetry │
├──────────────────────────────────────────────────────────┤
│  适配器与发版驱动 (adapters/, pipeline/, correction/)     │
│  forge/{github,gitlab,local}.py · project/*.py           │
│  pipeline/solo.py · pipeline/drivers/plugin_driver.py    │
│  correction/cli.py                                       │
└──────────────────────────────────────────────────────────┘
   ▲                                        ▲
   │ 零外部依赖镜像 runtime/                 │ 可复用 workflow 调用
   │                                        │ (40 位 Hub SHA 钉刺)
plugins/autopilot/                  .github/workflows/
  scripts/cli.py                      t4-guard.yml
  hooks/session-protocol.py           rules.yml
  rules/AGENTS.md                     admission.yml
  references/maintainer-ops.md        degrade.yml
```

---

## 2. 目录分层与职责

| 目录 / 文件 | 核心职责 |
|---|---|
| `core/config.py` | 使用 `checkup/yamlsub.py` 严格解析治理 YAML；执行 `enabled: false` 短路、`strict-min` 合并 `.agent/config.json` 与 `migration_mode` 校验 |
| `core/lifecycle.py` | 实现 `init` / `doctor` / `upgrade` / `sync-pin` / `teardown`；默认对照 `standard-target.json` 校验并升级 40 位 Hub SHA 钉刺 |
| `core/verify.py` | 实现 `autopilot verify`：默认只读 `--dry-run`（零子进程、零写盘），显式 `--execute` 时串行 fail-fast 执行 `checks.full`/`quick`/`extra_verify` |
| `core/harness.py` | 只读探测 `.harness/manifest.json`（上限 262,144 字节，拒绝 symlink）；为 `doctor` 与 `verify` 附加无阻塞感知字段 `archHarness` |
| `checkup/yamlsub.py` | 纯标准库受限 YAML 子集解析器；遇到重复键、锚点、Tab 缩进或语法错误立即 fail-loud |
| `risk/tiers.py` + `risk/templates.json` | 风险分级判定（T0–T4），含 `version-bump-only` 纯递增 SemVer 豁免逻辑（仅降为 T2） |
| `rules/t4_guard.py` | T4 防自放权 CI 硬门禁：严格读取 `base_sha` 处配置评估 PR 快照，发布 `autopilot/t4-guard` Commit Status |
| `rules/*.py` | 共享插件开发规范与仓库健康检查脚本（路径隐私、密钥、版本一致、标签规则、元信息 YAML、workflow 审计、提交格式/中文、Bash 3.2、压制/卫生/约束/技能预算、宿主对称性） |
| `admission/{decide,gate,cli}.py` | 可选 PR 准入评估与机器块校验（`autopilot-takeover:v1`、`autopilot-degrade:v1`） |
| `degrade/run.py` | 事故降级自动化（`revert` / `main-red` / `regression` / `freeze` → 开立 `autopilot:degrade` issue） |
| `correction/cli.py` | 纠错事件记录（同 `(class, ref)` 去重，第 2 次自动开立 `correction:candidate` 晋升候选 issue） |
| `pipeline/solo.py` | 发版总入口：优先路由 `pipeline/drivers/plugin_driver.py`；仅在无治理 YAML 或 `release.mode: solo` 且 `release.driver: custom` 时回退兼容旧 `.github/autopr/interface.yml` 5+1 入口（`release.mode: none` 直接抛 `SoloReleaseError`） |
| `pipeline/drivers/plugin_driver.py` | 通用插件发版驱动：强制干净工作区预检、权限校验、Core 独占 `tag`/`publish_wait`/`record`、本地与远端附注 tag 解引用对账、逐宿主 `--resume` 状态持久化 |
| `adapters/forge/` | `github.py`（两阶段原子写盘回滚、无 symlink 校验、workflow SHA 钉刺读写）、`gitlab.py`（v2.0 锁定 `manual-only` / `merge: human`）、`local.py` |
| `adapters/project/` | `plugin.py`、`frontend.py`、`service.py` 治理 YAML 与 `CONSTRAINTS.md` 种子渲染模板 |
| `plugins/autopilot/` | 独立分发的三宿主插件壳（`.claude-plugin` / `.codex-plugin` / `.antigravity-plugin`、`hooks.json`、`skills/`、`rules/AGENTS.md`、`references/`、`runtime/`） |
| `examples/` | 供接入方直接复制的调用方 workflow 模板（`caller-t4-guard.yml`、`caller-autopilot-rules.yml`、`caller-ci-standard.yml`、`caller-release-tag.yml` 等） |

---

## 3. 插件独立分发与 `runtime/` 镜像机制

- `plugins/autopilot/scripts/cli.py` 与 `hooks/session-protocol.py` 在运行期按以下顺序解析模块搜索路径：
  1. 环境变量 `AUTOPILOT_HUB_DIR`（若显式设置且包含对应核心文件）；
  2. 插件安装包内置镜像 `plugins/autopilot/runtime/`；
  3. 仓库根目录（开发态直接运行 `plugins/autopilot/scripts/cli.py` 时）。
- 单测 `tests/test_autopilot_extensible_v21.py` 强制校验 `plugins/autopilot/runtime/core/{config,harness,verify,lifecycle}.py` 与仓库根 `core/` 同名文件字节级一致，防止漂移。

---

## 4. 安全与信任边界

1. **配置解析 fail-loud / fail-closed**：
   - `checkup.yamlsub` 拒绝重复键、YAML 锚点/别名与非法缩进。
   - 治理配置损坏、冲突或不可读时，`SessionStart` 钩子输出 `fail-closed` 警告，所有权限退回 `human`。
   - `strict-min` 合并保证仓库配置与 `.agent/config.json` 只能互相收紧、不能互相放宽。
2. **`t4-guard` 不执行 PR head 代码**：
   - `rules/t4_guard.py` 严格从已校验与 `base_sha` 一致的 `base_checkout` 读取治理与风险配置，不 checkout、不执行 PR 分支代码。
   - API 分页不完整、`base_ref_changed` 缺少有效时间戳、权限校验失败或发布前实时复核发现快照漂移时，一律按 `fail-closed` 阻断。
   - Fork PR 只读 token 跳过 Commit Status POST，仍由 workflow job 退出状态硬阻断。
3. **本地文件系统与符号链接防护**：
   - `adapters/forge/github.py` 的 `_assert_no_symlink_path()` 拒绝写入路径或其祖先包含 symlink，并通过临时文件 + `fsync` + 两阶段回滚实现原子批写。
   - `core/harness.py` 拒绝读取 `.harness` 或 `.harness/manifest.json` 符号链接，且限制文件大小 `<= 262,144` 字节。
   - `lifecycle_init` 即使在 `force=True` 时也永不覆盖已有 `CONSTRAINTS.md`（含 symlink）。
4. **本地检查子进程环境清洗**：
   - `core/verify.py` 在 `--execute` 启动子进程前移除 `GH_TOKEN` / `GITHUB_TOKEN` 并强制 `GIT_TERMINAL_PROMPT=0`，防止本地验证意外访问远端凭证或交互卡死。
5. **CLI 显式确认闸门**：
   - `init`、`teardown` 必须显式传 `--confirm`，`sync-pin` 必须显式传 `--execute`，`upgrade` 与 `verify` 默认只读 dry-run；缺少确认参数直接退出码 `2`。

---

## 5. 可复用 Workflows 与 40 位 Hub SHA 钉刺

| Workflow | 作用 | 调用方示例 |
|---|---|---|
| `.github/workflows/t4-guard.yml` | 全事件无过滤评估 PR 是否命中 T4 与有效人工审批，发布 `autopilot/t4-guard` Commit Status | `examples/caller-t4-guard.yml` |
| `.github/workflows/rules.yml` | 批量执行共享规范检查（`local-paths`、`no-secrets`、`version-consistency`、`workflow-audit`、`zizmor`、`commit-format`、`chinese-commit` 等） | `examples/caller-autopilot-rules.yml` |
| `.github/workflows/admission.yml` | 可选 PR 准入状态报告（默认不作为现行 `WORKFLOW-LITE` 必需合并检查） | `examples/caller-autopilot-admission.yml` |
| `.github/workflows/degrade.yml` | 监听默认分支 `revert` / `workflow_run` 失败 / 标签触发并管理 `autopilot:degrade` issue | `examples/caller-autopilot-degrade.yml` |

- 全仓发布与升级目标基线单一真源为根目录 `standard-target.json`（字段 `hub_target`，40 位小写十六进制 SHA），与 `plugins/autopilot/runtime/standard-target.json` 保持同步。
- 涉及 `.github/workflows/`、`admission/`、`degrade/`、`rules/`、`core/`、`adapters/`、`plugins/autopilot/`、`risk/` 或共享检查代码变更时，按规范 H1 统一升钉。

---

## 6. 历史兼容层与已退役目录

> 本节整合自原 `docs/legacy-boundaries.md`（原文件已随文档标准化合并移除）。

### 6.1 当前保留的兼容目录与行为

1. **`.github/autopr/risk-tiers.{yml,json}`**：仓库尚未迁移至 `.github/autopilot.yml`（或 `.gitlab/autopilot.yml`）时，`core/config.py` 与 `risk/tiers.py` 仍会透明回退读取旧版风险配置；在 `migration_mode: true` 下可做双格式等价校验，确认一致后删除旧文件。
2. **`.github/autopr/interface.yml`**：仅在无治理 YAML 或配置 `release.mode: solo` 且 `release.driver: custom` 时，`pipeline/solo.py` 回退按旧 `interface.yml` 的 **5+1 入口**（`check` 加 `release_prepare`、`release_publish`、`install_local`、`verify_install`、`release_record`；传 `--skip-check` 时跳过 `check`）执行发版；`release.mode: none` 会直接报错拒绝。
3. **各插件仓自带 `scripts/autopilot_release.py`**：已由 `pipeline/drivers/plugin_driver.py` 接管，目标仓库完成 PR 切换并观察至少 1 次发版成功后可清理。
4. **`.agent/config.json` 中的 `takeover` 字段**：`core/config.py` 与 `.github/autopilot.yml` 实行 `strict-min` 合并；`autopilot teardown` 默认严格保留 `.agent/config.json`（不干扰 `spec-guard` 配置）。

### 6.2 已退役目录与模块

- v2 收敛（`aac7b97`）已彻底移除：`orchestrator/`、`audit/`、`verify/`、`pipeline/cli.py`、`pipeline/engine.py`、`checkup/cli.py`、`checkup/standard.py` 与 `risk/cli.py`。
- `rules/no_weakened_assertion.py` 已在 `6670ce8` 退役，改由槽位 3 `code-reviewer` 语义审查把关。
- 历史 v1 切片文档 `docs/spec/`（`slice-2`、`slice-4`..`slice-16`、`slice-18`、`module-crew-batch`）与已完结 `tasks/` 已随文档标准化清理（历史留存于 Git）；被测试硬引用的 `docs/archive/spec/slice-1.md` 与 `slice-3.md` 保留历史只读存根。
