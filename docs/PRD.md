# autopilot-hub 产品需求文档（PRD）

> **文档状态**：现行真源（对应 `autopilot` 插件 `v0.2.0`，策略协议 `autopilot-protocol: v2`）
> **最后核对**：2026-12-22（基线提交 `896ef69`）

---

## 1. 产品定位与愿景

`autopilot-hub` 是面向 `haigeerlab` 研发体系的**跨宿主研发治理中枢与插件开发规范共享检查仓库**。

核心理念：**Policy in Plugin, Config in Repo, Guard in GitHub/GitLab**（规则随插件注入会话，策略随仓库单文件声明，高危防线落在远端 CI 硬门禁）。通过一份仓库配置（`.github/autopilot.yml` 或 `.gitlab/autopilot.yml`）和一个轻量插件（`plugins/autopilot/`），为 Claude Code、Codex 与 Antigravity（AGY）立住同一套研发护栏、PR 合并防线与插件单人发版驱动。

> **当前阶段说明**：底座现处于**功能冻结期**，重点转入真实业务仓实战，仅接收缺陷、安全与兼容性修复，不主动扩编重型编排功能。

---

## 2. 目标与边界

### 2.1 做什么

- **单文件冷启动与 `strict-min` 合并**：仅需 `.github/autopilot.yml`（或 `.gitlab/autopilot.yml`）即可激活；同仓若存在 `.agent/config.json`，按严格取小（`strict-min`）收紧权限上限，配置异常时 Fail-Closed 退回人工审批。
- **跨宿主会话纪律注入**：通过 `SessionStart` 钩子按需注入 `<= 320` 字节纯 ASCII 摘要，指向 [`plugins/autopilot/rules/AGENTS.md`](../plugins/autopilot/rules/AGENTS.md)（4 步设计前置门禁、`CONSTRAINTS.md` 核销、调试二连败熔断、提交前 Diff 去油、非阻塞 PR CI 观测、收尾知识与备忘提醒）。
- **远端 `t4-guard` 防自放权硬门禁**：严格基于 `base_sha` 处的治理与风险配置判定 PR 是否触及 T4 高危路径，阻断未获有效人工审批或已挂载 `auto-merge` 的 T4 PR。
- **共享插件规范检查（第二职责）**：提供 `rules/` 共享规则脚本与 `.github/workflows/rules.yml`，供各插件仓库 CI 复用。
- **单人确定性插件发版驱动**：提供 `autopilot solo-release`（通用驱动 `pipeline/drivers/plugin_driver.py`），统一完成预检、附注 tag 推送与对账、等待 Release、三宿主 CLI 安装验证与提醒。
- **轻量化本地校验与生命周期管理**：提供 `init` / `doctor` / `upgrade` / `sync-pin` / `teardown` / `verify` / `status` CLI 子命令，以及对 `.harness/manifest.json` 的只读无阻塞感知联动。

### 2.2 绝不做什么

- **不取代仓内工程结构与分阶段门禁**：目录分层、Floor 底线与测试门禁归 `arch-harness` 单轨负责，不在 `autopilot-hub/rules/` 双轨扩编。
- **不侵入多模块规格与任务调度**：Spec、Plan 与需求确认归 `spec-guard` 及各自宿主工作流；本插件只读 `.agent/config.json`（除显式 `teardown --purge-agent-config` 外永不写入）。
- **不执行代码审查本身**：槽位 3 独立红线终检归 `delegate-plugin`（`code-reviewer` / 异厂商 CLI）。
- **不负责跨会话实时通信、群聊工单或经验知识库**：分别归 `agent-relay`、`role-hub`、`kb-plugin`。
- **不替人拍板规范正文或 T4 高危合并**：规范修改、T4 PR 放行、主干规则集调整始终由维护者人工拍板。
- **不提供重型常驻本机巡检进程**：原 v1 `orchestrator/`、`watch` 常驻守护进程、`audit/` 与独立体检命令已在 v2 收敛中退役。

---

## 3. 目标用户与仓库支持矩阵

### 3.1 仓库模板（`template`）

| 模板 | 适用场景 | 核心默认能力 |
|---|---|---|
| `service` | 后端服务、CLI 工具、Python/Go/Node 仓库 | `.github/autopilot.yml` + `t4-guard` + `rules`（路径隐私、密钥、压制注释预算） |
| `frontend` | Web / 客户端应用仓库 | 叠加前端 UI 变更前后实拍与零控制台报错验收纪律 |
| `plugin` | Claude Code / Codex / AGY 多宿主插件仓库 | 叠加三宿主清单对称性、Bash 3.2、版本一致性卡检查与 `solo-release` |
| `content` | 内容与知识型仓库 | 按 `risk/templates.json` `content` 类别分级 |
| `contract` | 纯契约/协议仓库 | 默认全部改动按 T4 严管 |
| `generic` | 通用/中心仓库（如 `autopilot-hub` 本仓） | 使用通用规则与仓内显式 `risk.T4` 扩展 |

### 3.2 代码托管平台（`forge`）

| 平台 | 治理文件 | 合并策略 | 说明 |
|---|---|---|---|
| `github` | `.github/autopilot.yml` | 支持 `human` / `auto`（受 `t4-guard` 硬约束） | 自动生成调用方 `t4-guard.yml` 与 `rules.yml` |
| `gitlab` | `.gitlab/autopilot.yml` | v2.0 锁定 `manual-only`（`merge: human`） | GitHub T4/rules workflow 在体检中标 `N/A` |
| `local` | `.github/autopilot.yml` | 仅本地治理与 `verify`（`takeover.merge` 强制 `human`） | 不生成远端 CI 调用方 workflow |

---

## 4. 核心用户旅程

1. **1 分钟冷启动接入**：在目标仓库根目录运行 `cli.py init --repo . --confirm --json` → `doctor --json` → `status --json`，随后新开宿主会话即自动生效。
2. **日常研发与设计门禁**：极小明确修补直通执行；新需求、改行为/契约或跨文件重构触发 4 步设计前置门禁（澄清 → 3～5 行复述 → 《反方审视》与 `CONSTRAINTS.md` 核销 → 重大变更先过只读方案红队）。开发期用 `cli.py verify --quick --execute` 核验。
3. **低风险 PR 自动合并与 CI 闭环**：通过本地全检、去油自查与槽位 3 独立红线终检的非 T4 PR，开完 PR 直接挂载 `gh pr merge <PR#> --auto --squash --delete-branch` 并启用宿主原生非阻塞定时器观测 CI（`BEHIND`/`DIRTY`/偶发失败/2 轮熔断自愈），合入后同步主目录 `main` 并清理 worktree。
4. **T4 高危改动人工放行**：触及 `.github/workflows/`、非纯升版清单、密钥/权限或 `risk.T4` 路径时，`t4-guard` 在 PR `head_sha` 发布 `pending` 或 `failure` 状态并阻断 `auto-merge`。具备权限的维护者提交 `APPROVED` Review 或评论 `/t4-approve <base_ref>:<head_sha12>` 后，由人工确认合并。
5. **单人确定性插件发版**：在干净主干执行 `cli.py solo-release --version <X.Y.Z> --json` 预览 → 传入 `--execute` 与 `--confirm-file <path>` 执行 → 遇单宿主中断可 `--resume` 续跑。

---

## 5. 文档导航

- 架构与安全边界：[ARCHITECTURE.md](ARCHITECTURE.md)
- 术语、配置键、退出码与诊断码字典：[GLOSSARY.md](GLOSSARY.md)
- 状态机与生命周期流转：[FLOWS-AND-STATES.md](FLOWS-AND-STATES.md)
- 架构决策记录（ADR）：[decisions/README.md](decisions/README.md)
- 插件开发规范正式正文：[plugin-standard.md](plugin-standard.md)
- 授权口径与职责边界：[boundaries-and-auth.md](boundaries-and-auth.md)
- 维护者发版、升钉与 PR CI 闭环手册：[maintainer-ops.md](../plugins/autopilot/references/maintainer-ops.md)
