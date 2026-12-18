# 安全说明

## 报告安全问题

请**不要**在公开 Issue 中披露漏洞利用细节。请在仓库的 **Security** 页点击 **Report a vulnerability**（[直接打开](https://github.com/haigeerlab/autopilot-hub/security/advisories/new)），写明受影响的版本／提交、触发路径与最小复现步骤；报告仅对提交者与维护者可见。安全修复面向最新 `main` 分支合入，并记录于 [CHANGELOG.md](CHANGELOG.md)。

## 防护范围

`autopilot-hub` 为仓侧治理与三宿主（Claude Code / Codex / Antigravity）工程护栏中枢，遵循 **Policy in Plugin, Config in Repo, Guard in GitHub/GitLab** 分层边界（详参 [授权口径与职责边界](docs/boundaries-and-auth.md)）。

**它保证的**

- **零第三方依赖**：运行时与规则检查脚本仅使用 Python 3.9+ 标准库（兼容 macOS `/usr/bin/python3`）与 Bash 3.2，不引入不可审计的外部包。
- **`strict-min` Fail-Closed 收敛**：当 `.github/autopilot.yml`（或 `.gitlab/autopilot.yml`）与 `.agent/config.json` 并存时取更保守权限；配置解析异常或缺失时默认收敛为 `human` 人工审批。
- **远端 `t4-guard` 防自放权**：触及 `.github/workflows/`、发版配置、权限密钥或共享治理规则等 T4 高危路径时，由远端 workflow 基于 `base_sha` 判定并拦截自动合并，须人工 `/t4-approve` 或 Review 放行。
- **40 位 Hub SHA 钉刺防漂移**：下游调用方 workflow 钉刺 40 位提交 SHA 引用本仓规则与门禁，避免上游浮动引用静默引入未审查变更。
- **受控本地校验（`verify`）**：`autopilot verify` 默认 `--dry-run` 只读预览；仅在受信任本地工作区显式传 `--execute` 才执行检查，禁止对未审查外部 PR 静默执行。
- **凭证与隐私红线**：令牌、私钥、JWT 等敏感信息不写入仓库文件或日志；公开仓库 CI 静态拦截带本机路径／系统用户名的内容与明文密钥，绝不读写真实个人知识库。

**它不保证的**

- **同用户本地权限隔离**：不防同一系统用户下已具备同等文件读写权限的恶意本地进程。
- **托管平台自身配置**：不替代 GitHub/GitLab 的分支保护（如 `CI required` 与规则集）或仓库协作者权限管理。
- **目标仓自定义命令风险**：接入仓库在 `.github/autopilot.yml` 中自行声明的 `checks.full` / `checks.quick` 及仓库自身脚本的安全性由目标仓库维护者自行负责。
