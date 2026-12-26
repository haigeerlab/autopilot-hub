# autopilot-hub 仓库自治约束（CONSTRAINTS）

## 硬红线（MUST NOT）

- 公开仓严禁出现真实本机路径、当前用户名或明文密钥，也严禁读写或上传用户隐私知识库。
- 运行时代码与规则脚本仅使用 Python 3.9+ 标准库零依赖，Shell 入口必须兼容 macOS Bash 3.2。
- 改动 `core/`、`adapters/`、`checkup/`、`admission/`、`risk/`、`pipeline/` 或 `standard-target.json` 须逐字节同步 `plugins/autopilot/runtime/`。
- 触及 `.github/`、非纯升版发版配置、权限或 `rules/` 等 T4 路径严禁挂载 `--auto` 自动合并（仅严格递增 SemVer 的 `version-bump-only` 清单、`package.json` 顶层及 `pyproject.toml` `[project]`/`[tool.poetry]` 升版豁免为 T2），且严禁对未审查外部 PR 静默 `--execute`。
- 严禁复活常驻 `watch` 守护进程或使用 `sleep` / 阻塞式 shell 轮询替代会话内非阻塞定时观测。
- 插件发布物须保持 Claude/Codex/AGY 三宿主清单齐全与版本一致；插件指令提及单宿主专有工具时须同文给出多宿主路由与降级口径。
- 改动调用方执行链（`rules/`、`.github/workflows/`、`core/`、`adapters/`、`plugins/autopilot/` 等）须按 H1 规范显式提醒升钉。

## 预算与权衡线（PREFER）

- `plugins/autopilot/rules/AGENTS.md` 严格控制 `<= 25 行`，只留核心门禁索引，细则下沉 `references/maintainer-ops.md`。
- `SessionStart` 注入上下文严格控制 `<= 320B` 纯 ASCII（前缀 `<= 220B`），超限须确定性降级。
- 单插件常驻暴露 Skill 默认 `<= 4` 个，低频运维能力收口至 `autopilot-ops` 与 `references/`。
- 本文件严格控制 `<= 15 条` 且 `<= 40 行`；可机械化规则落地 Lint/单测后即从本文件出栈，满额强制一进一出。
- 遇低概率边缘假设阻断优先通过删分支或 fail-fast 收窄支持面解决，不堆叠冗余兜底分支。
