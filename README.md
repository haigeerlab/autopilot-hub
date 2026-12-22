# autopilot-hub

[English](README.en.md)

**用一份仓库配置文件加一个轻量插件，给 Claude Code、Codex 与 Antigravity（AGY）立住同一套研发护栏与 PR 防线。** 遵循 **Policy in Plugin, Config in Repo, Guard in GitHub/GitLab** 架构：日常规则按需注入会话，高危改动由远端 CI 拦截人工确认，不改写业务仓代码结构，也可零绑定单独安装。

## 适用与不适用

- **适合**：普通业务仓（`frontend` / `service`）或插件仓（`plugin`），希望用单文件 `.github/autopilot.yml`（或 GitLab `.gitlab/autopilot.yml`）开启 `CONSTRAINTS.md` 自治红线、4 步设计前置门禁、调试二连败熔断、提交前 Diff 去油、非阻塞 PR CI 闭环，以及远端 `t4-guard` 防自放权硬护栏。
- **不需要**：纯一次性的本地临时脚本，或暂不打算接入 GitHub/GitLab PR 检查与跨宿主统一规则的目录。
- **独立可用**：可单独安装使用；没有 `spec-guard`、`kb` 或 `delegate` 时全部流程照常工作，只在需要扩展能力时按需组合。

## 核心工作流护栏（开箱即得）

1. **单文件冷启动 + `strict-min`**：仅需 `.github/autopilot.yml` 即可激活；若同仓同时存在 `.agent/config.json`，自动取两者更保守权限上限，配置异常时 Fail-Closed 收敛为人工审批。
2. **4 步设计前置门禁与 `CONSTRAINTS.md`**：涉及新需求、改行为/契约或跨文件重构时，先经需求澄清、3～5 行目标/不做/验收复述、《反方审视》与 `CONSTRAINTS.md`（限 15 条 / 40 行）核销，重大变更先过只读方案红队。
3. **调试二连败熔断与 Diff 去油**：同一假设连修 2 次失败立即停手做最小实验证伪；提交前复核 Diff 清理多余注释、临时残留、孤儿抽象与低概率过度防御并重跑全检。
4. **非阻塞 PR CI 闭环 + `t4-guard`**：低风险 PR 通过验证与终检后直接挂载 `gh pr merge --auto --squash --delete-branch` 并用调度任务观测；触及 `.github/workflows/`、版本发版或权限密钥的高危改动由远端 `t4-guard` 基于 `base_sha` 拦截，须人工 `/t4-approve` 或 Review 放行。

## 三宿主安装

| Claude Code | Codex | Antigravity（AGY） |
|---|---|---|
| `claude plugin marketplace add haigeerlab/autopilot-hub` | `codex plugin marketplace add haigeerlab/autopilot-hub` | `agy plugin install <本地克隆>/plugins/autopilot` |
| `claude plugin install autopilot@autopilot-marketplace` | `codex plugin add autopilot@autopilot-marketplace` | 或将 `plugins/autopilot` 链接／复制到 `~/.gemini/config/plugins/autopilot` |
| 开新会话即可按 `.github/autopilot.yml` 注入规则 | 默认跟踪 `main`（本仓尚无 `v*` tag，可按需固定 40 位提交 SHA）；开新会话生效 | 原生加载 `.antigravity-plugin/plugin.json`、`skills/` 与 `hooks.json`，开新会话生效 |

> 已安装后可在会话中直接说“**用 `autopilot-ops` 初始化当前仓库治理配置**”触发 `init` / `doctor` / `teardown`；无需手记脚本路径。

## 1 分钟冷启动（3 步）

在目标业务仓库根目录执行（写入文件前必须显式传 `--confirm`，`<plugin-root>` 为已安装的 `plugins/autopilot` 目录）：

```sh
python3 -B <plugin-root>/scripts/cli.py init --repo . --confirm --json
python3 -B <plugin-root>/scripts/cli.py doctor --repo . --json
python3 -B <plugin-root>/scripts/cli.py status --repo . --json
```

冷启动写入的 `.github/autopilot.yml`（`template: service` 默认生成）与 `status --json` 生效摘要节选如下：

```yaml
# .github/autopilot.yml（cli.py init --template service 生成）
version: 1
enabled: true
profile: lite
forge: github
template: service
takeover:
  design: reviewer
  merge: auto
  release: auto-confirm
t4_policy:
  mode: anti-mistake
  allowed_approvers: []
checks:
  full: "pytest"
  quick: "pytest -q"
release:
  mode: none
  driver: custom
```

```json
{
  "ok": true,
  "command": "status",
  "enabled": true,
  "forge": "github",
  "template": "service",
  "profile": "lite",
  "t4_policy": { "mode": "anti-mistake", "allowed_approvers": [] },
  "takeover": { "design": "reviewer", "merge": "auto", "release": "auto-confirm" },
  "summary": "autopilot status: active (github/lite/service), effective=reviewer/auto/auto-confirm"
}
```

接入后，agent 在开启会话时仅当仓内存在治理文件且 `enabled != false` 才会注入 `<= 320` 字节纯 ASCII 上下文（指向 [`plugins/autopilot/rules/AGENTS.md`](plugins/autopilot/rules/AGENTS.md)），未接入项目完全静默。

### 三类项目模板对比

| 模板 | 适用仓库 | 默认注入的能力与检查 |
|---|---|---|
| `service` | 后端服务、CLI 工具、Python/Go/Node 仓 | `.github/autopilot.yml` + `t4-guard` + `rules`（路径隐私/密钥/压制注释预算） |
| `frontend` | Web / 客户端应用仓 | 在 `service` 基础上强化 UI 变更前后实拍与零报错验收纪律 |
| `plugin` | Claude / Codex / AGY 多宿主插件仓 | 叠加三宿主清单对称性、Bash 3.2 与版本一致性卡检查 |

## 高频能力与护栏速查

| 入口 | 作用 | 常见用法 |
|---|---|---|
| `cli.py init` | 写入 `.github/autopilot.yml`（或 `.gitlab/autopilot.yml`）与调用方 workflow（`--forge local` 仅写配置，不写 CI） | `--template plugin\|frontend\|service [--forge github\|gitlab\|local] --confirm` |
| `cli.py doctor` | 体检配置合法性、40 位 Hub SHA 钉刺与宿主 hook 状态 | `doctor --repo . --json` |
| `cli.py status` | 查看生效的 `takeover` 与治理策略摘要 | `status --repo . [--module <id>] --json` |
| `cli.py verify` | 默认 `--dry-run` 预览本地验收步骤；显式 `--execute` 串行校验 | `verify --repo . --execute --json` |
| `cli.py sync-pin` / `upgrade` | 预览或原子升级调用方 workflow 的 40 位 Hub SHA 钉刺 | 对照 [standard-target.json](standard-target.json) |
| `cli.py teardown` | 拆除受管治理 YAML 与 caller workflows（默认保留 `.agent/config.json`） | `teardown --repo . --confirm` |
| `cli.py solo-release` | 单人确定性插件发版驱动（预检、tag、Release、三宿主核验） | 详参 [maintainer-ops.md](plugins/autopilot/references/maintainer-ops.md) |
| [`.github/workflows/t4-guard.yml`](.github/workflows/t4-guard.yml) | 从 `base_sha` 判定高危 T4 路径，拦截未批 `/t4-approve` 或 `auto-merge` | 调用模板见 [caller-t4-guard.yml](examples/caller-t4-guard.yml) |
| [`.github/workflows/rules.yml`](.github/workflows/rules.yml) | 共享规则检查（隐私路径、密钥、版本一致、中文提交、压制预算、workflow 审计） | 调用模板见 [caller-autopilot-rules.yml](examples/caller-autopilot-rules.yml) |

## 在 haigeerlab AI Harness 中的生态全景

`autopilot-hub` 是整套工程流水线（AI Engineering Harness）的治理中枢，与其余 4 个活跃仓库各自独立安装、按 5 个松耦合槽位按需组合：

```mermaid
flowchart LR
  S0["槽位 0 · 摸底<br/>kb（查历史坑与决策）"] --> S1["槽位 1 · 定目标<br/>autopilot 4步门禁<br/>（大仓叠加 spec-guard）"]
  S1 --> S2["槽位 2 · 全速干<br/>宿主引擎 + 二连败熔断"]
  S2 --> S3["槽位 3 · 红线终检<br/>Diff 去油 + delegate 异厂商审查"]
  S3 --> S4["槽位 4 · 验收与沉淀<br/>PR 闭环 / solo-release / kb:save"]
  Side["可选独立侧翼 · 跨会话传话<br/>agent-relay（稳定维护）"] -. 仅本机多会话互信 .- S2
```

### 按场景选装组合

| 研发场景 | 推荐插件组合 | 分工说明 |
|---|---|---|
| **修 Bug / 小补丁** | 单装 `autopilot` | 跳过重流程，触发调试二连败熔断、去油检查与 PR 门禁 |
| **现有项目做需求** | `autopilot` + `delegate`（可选 `kb`） | `autopilot` 管前置门禁与 CI，`delegate` 负责异厂商红线终检，`kb` 查历史坑 |
| **跨文件重构 / 换架构** | `autopilot` + `delegate` + `kb` | 开工 `/kb:ask` 摸底、方案红队把关、重构后异厂商复审并沉淀经验 |
| **从零建多模块大项目** | `autopilot` + `spec-guard` + `delegate` + `kb` | `spec-guard` 提供模块能力图与独立 `spec/<id>.md` / `tasks/<id>/` 断点续跑（接入 `autopilot` 后同槽位不重复推送） |

### 生态仓库一览

- **[autopilot-hub](https://github.com/haigeerlab/autopilot-hub)**（本仓 · 中枢）：三宿主治理插件、`t4-guard`、共享 CI 规则与 `solo-release` 发版驱动。
- **[kb-plugin](https://github.com/haigeerlab/kb-plugin)**（槽位 0 / 4）：单人本机跨项目经验知识库（`/kb:ask`、`/kb:save`、`/kb:compile`、`/kb:lint`），可只读采集 `delegate` 执行结果。
- **[delegate-plugin](https://github.com/haigeerlab/delegate-plugin)**（槽位 3）：跨后端只读审查（Codex / Claude Code / AGY）与明确授权的通用委托执行。
- **[spec-guard-plugin](https://github.com/haigeerlab/spec-guard-plugin)**（槽位 1 扩展）：配合 `agent-skills` 管理多模块能力图、独立目录与无阻塞轻量进度跟踪。
- **[agent-relay](https://github.com/haigeerlab/agent-relay)**（可选独立侧翼 · 稳定维护）：同一台 Mac 上跨宿主会话信箱与 `agent-relay memo` 本地备忘录。
- **历史归档仓**（不再接入新活）：[module-crew](https://github.com/haigeerlab/module-crew)（已正式归档冻结）与 `session-protocol`（本地纯消息契约归档）。

## 进阶文档与约束

- **核心真源（L1）**：[产品需求文档（PRD）](docs/PRD.md) · [架构说明](docs/ARCHITECTURE.md) · [术语与字典](docs/GLOSSARY.md) · [状态机与流转](docs/FLOWS-AND-STATES.md) · [架构决策记录（ADR）](docs/decisions/README.md)
- **核心规范与边界**：[授权口径与职责边界](docs/boundaries-and-auth.md) · [插件开发规范](docs/plugin-standard.md) · [维护者发版手册](plugins/autopilot/references/maintainer-ops.md)
- **可复用 Workflow 调用示例**：[caller-t4-guard.yml](examples/caller-t4-guard.yml) · [caller-autopilot-rules.yml](examples/caller-autopilot-rules.yml) · [caller-release-tag.yml](examples/caller-release-tag.yml) · [caller-ci-standard.yml](examples/caller-ci-standard.yml)
- **技术基线**：仅使用 Python 3.9+ 标准库（兼容 macOS `/usr/bin/python3`）与 Bash 3.2，零第三方依赖；本地跑 `bash scripts/validate.sh --quick`（快检）或 `bash scripts/validate.sh`（合并前全量）。
- **变更与契约**：[CHANGELOG.md](CHANGELOG.md) · [插件规则正文](plugins/autopilot/rules/AGENTS.md) · [安全说明](SECURITY.md) · [贡献指南](CONTRIBUTING.md)

> **使用者导航提示**：使用者只需看本页与 `docs/`；仓内 `spec/` 与 `docs/archive/` 为研发模块合同与历史只读存根，无需作为使用手册阅读。

## 许可证

[MIT](LICENSE)
