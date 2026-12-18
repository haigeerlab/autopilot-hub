# 贡献指南

感谢参与 `autopilot-hub` 的改进。开始前建议先阅读 [README](README.md)、[插件开发规范](docs/plugin-standard.md)、[授权口径与职责边界](docs/boundaries-and-auth.md) 与 [CONSTRAINTS.md](CONSTRAINTS.md)。

## 技术基线与安全红线

- **零依赖兼容**：仅使用 Python 3.9+ 标准库（须兼容 macOS 自带 `/usr/bin/python3`），Shell 脚本须兼容 macOS Bash 3.2。
- **隐私与密钥红线**：公开仓库严禁提交任何本机绝对路径、系统用户名或明文密钥；令牌、私钥、JWT 仅通过环境变量或标准输入传递，绝不写入文件或日志。不读取、不上传用户真实 `kb` 知识库。
- **运行时镜像同步**：修改 `core/`、`adapters/`、`checkup/`、`admission/`、`risk/`、`pipeline/` 或 `standard-target.json` 时，须逐字节同步更新 `plugins/autopilot/runtime/`（详见 [CONSTRAINTS.md](CONSTRAINTS.md)）。
- **调用方升钉提示（规范 H1）**：改到调用方执行链（`.github/workflows/`、`admission/`、`degrade/`、`rules/`、`core/`、`adapters/`、`plugins/autopilot/`、`risk/` 或共享检查脚本）时，须在 PR 与交付说明中显式提示下游仓库升钉。
- **语言规范**：Git 提交信息、PR 标题与正文一律使用中文并带类型前缀（`feat:` / `fix:` / `docs:` / `chore:` / `test:` / `ci:` / `refactor:`）；代码、注释与既有英文文档沿用原有语言。

## 开发验证

在仓库或 worktree 根目录执行统一检查入口：

```bash
# 日常改完快检查（基于 Git 改动自动筛选受影响测试，必要时回退全量）：
bash scripts/validate.sh --quick

# 合并前必跑两遍全量（默认 python3 与 macOS 自带 /usr/bin/python3）：
bash scripts/validate.sh
PYTHON=/usr/bin/python3 bash scripts/validate.sh
```

也可按需单独运行核心静态规则检查（对应 CI `lint` 作业）：

```bash
python3 -B rules/check_bash32.py --repo .
python3 -B rules/frontmatter.py --repo .
python3 -B rules/constraints_budget.py --repo .
python3 -B rules/skill_budget.py --repo .
python3 -B rules/host_symmetry.py --repo .
```

## 提交改动与分支保护

- `main` 受分支保护，禁止直接推送；所有改动须从独立分支（建议在仓外独立 worktree 开发）开 PR 合入。
- PR 上的 CI 在 `ubuntu-24.04` 分别使用 Python `3.9` 与 `3.13` 运行 `test`（`bash scripts/validate.sh`）与 `lint`（`ruff` + `shellcheck` + 静态 Bash 3.2 / frontmatter / 预算 / 宿主对称性检查），主干汇总必过检查为 `CI required`。
- **T4 高危边界**：改动 `.github/workflows/`、发布配置与版本号文件、权限／令牌／密钥配置、hub 接管配置（`.github/autopilot.yml`）或 `risk/templates.json` 属于 T4 改动，严禁挂载 `--auto` 自动合并，须由维护者在对话与 PR 中人工确认。

## 许可

本项目采用 [MIT 许可证](LICENSE)。
