# ADR-001：采用 Policy in Plugin 架构并收敛退役 v1 本机编排引擎

- **Status**: Accepted
- **Date**: 2026-12-09

## Context

v1 阶段 `autopilot-hub` 曾引入本机编排引擎（`orchestrator/`）、常驻 `watch` 守护进程、合规审计（`audit/`）、独立体检命令（`checkup/cli.py`、`checkup/standard.py`）与多文件风险配置（`.github/autopr/*`），维护复杂度高、跨宿主一致性差，且难以在没有常驻进程的环境下冷启动。

## Decision

1. 确立 **Policy in Plugin, Config in Repo, Guard in GitHub/GitLab** 的 v2 收敛架构：
   - 协作纪律随插件壳 `plugins/autopilot/` 分发（内置零外部依赖 `runtime/` 镜像）；
   - 仓库策略收敛为单文件 `.github/autopilot.yml`（或 `.gitlab/autopilot.yml`）；
   - 合并阻断收敛为原生 `CI required` + `t4-guard` + `gh pr merge --auto`。
2. 彻底移除 `orchestrator/`、`audit/`、`verify/`、`pipeline/cli.py`、`pipeline/engine.py`、`checkup/cli.py`、`checkup/standard.py` 与 `risk/cli.py`（提交 `aac7b97`）。
3. 将 PR 后 CI 观测交由宿主原生非阻塞定时工具（AGY `schedule` / Claude `CronCreate`·`Monitor`），Codex CLI 等无原生工具宿主显式降级。

## Alternatives Considered

- **继续维护本机常驻 `watch` 守护进程**：增加进程保活、日志轮转与权限管理成本，且不同操作系统与桌面宿主行为不一致。
- **把所有流程纪律写进每仓 `AGENTS.md`**：多仓库容易漂移，升级规则需要逐仓开 PR。

## Consequences

- 正面：目标仓库接入只需一份 YAML，三宿主共享同一份插件纪律，大幅降低运维成本。
- 负面：旧 `admission.yml` 与 `.github/autopr/*` 仍需保留短期兼容层（见 `docs/ARCHITECTURE.md` 第 6 节）。
