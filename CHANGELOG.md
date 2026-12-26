# Changelog

本文件按 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 格式记录 autopilot-hub 的变更。

hub 不发版本号：各仓库按 40 位提交 SHA 引用 hub，「需要升钉」的变更会在条目里注明（插件开发规范 H1）。待发布或尚未通知升钉的变更写在 `[Unreleased]`。

## [Unreleased]

## [0.2.4] - 2026-12-27

### 修复
- 当本地配置收紧治理声明时，`autopilot status` 会列出发生变化的维度、前后取值及原因（#184）。原有首行、JSON 字段和权限计算保持不变。

按 H1 规范，使用固定提交的调用仓需要另行统一升钉。更新插件不会改动工作流引用。

## [0.2.3] - 2026-12-26

### Changed
- 统一三宿主的终检证据、人工停点和 T4 逐项预授权说明。评论提交后需等待门禁放行，合并和发布分别核验授权。
- 共享规则已支持 `pyproject.toml` 顶层版本号的纯升级豁免，并同步了自检工作流和标准目标。按 H1 提醒下游核对固定提交，插件升级不会替换各仓的工作流引用。

## [0.2.2] - 2026-12-22

### Changed
- 三宿主槽位 3 第三方代码终检改为默认调用 `delegate:review --author-host <当前宿主>`（不写死 `--backend`），由用户级 `~/.config/delegate/config.json` 的 `review_backend_by_host` / `review_backend` 决定异厂商审查后端（默认 AGY→`codex`、Codex/Claude→`agy`）；仅用户明确指定其他后端时才覆盖，目标后端不可用则报告未审，禁止静默换后端。
- 插件规则变更按 H1 需要通知下游核对升钉；本版未修改共享 CI 规则。

## [0.2.1] - 2026-12-22

### Changed
- 三宿主槽位 3 第三方代码终检统一默认使用 AGY（Google Antigravity），通过 `delegate:review --backend agy` 启动全新只读审查；只有用户明确点名另一后端时才覆盖。AGY 不可用即报告未审，禁止静默换后端。
- 发布物继续保留现有治理、T4 审批和 SessionStart Hook 激活条件。插件规则变更按 H1 需要通知下游核对升钉；本版未修改共享 CI 规则。

## [0.2.0] - 2026-12-21

### Added / Changed
- **收紧并扩展 `version-bump-only` 自动合并豁免**（`#166`，`eb1ccfb`）：要求严格递增 SemVer（`new > old`），支持 4 个插件清单及 `package.json` 顶层 `version` 单行升版豁免为 T2（可挂载 `--auto` 自动合并），`RELEASING*.md` 降为 T0；补齐裸 `\r` 及非标准换行符拒绝、`status` 白名单与未知 hunk 前缀 fail-closed 护栏。

### Fixed
- **根治 `t4-guard` 跨 `check_suite` superseded 死锁**（`#164`，`6cf70d2`）：将状态发布切至 Commit Statuses API（`statuses: write`），避免同 `head_sha` 多次触发时被旧套件覆盖卡死。

### Docs / CI
- **适配 `kb` 自动沉淀口径**（`#163`，`cf010fa`）：更新收尾知识回流口径以适配 `kb` 门禁自动沉淀。
- **同步升钉基线**（`#165` `5eebf53`、`#167` `cdc13f9`）：升钉 `self-t4-guard.yml` 与 `standard-target.json`，当前共享规则目标基线 `eb1ccfb16cc72e9519a456efc378c2c35a85bfe4`。

### Changed (v2 / v2.1 主线收敛)
- **移除审签标记与未批准产物拦截**（`5872250`）：`risk/tiers.py`（及 `plugins/autopilot/runtime/risk/tiers.py`）移除已退役的 `spec-guard` 审签标记与未批准产物拦截逻辑。
- **彻底退役 `no-weakened-assertion`**（`6670ce8`）：移除高误报的机械断言计数脚本 `rules/no_weakened_assertion.py` 及 `.github/workflows/rules.yml` 中对应步骤，改由槽位 3 `code-reviewer` 语义审查把关。
- **单文件冷启动与隐藏元开发 Skill**（`6c7b514`）：`core/config.py` 支持无 `.agent/config.json` 时单文件 `.github/autopilot.yml` 冷启动；收敛常驻暴露技能并新增维护者操作参考 `plugins/autopilot/references/maintainer-ops.md`。
- **清理 v1 不可达死引擎**（`aac7b97`）：移除 `orchestrator/`、`audit/`、`verify/`、`checkup/`（保留 `checkup/yamlsub.py`）、`pipeline/cli.py`、`pipeline/engine.py`、`pipeline/entry.py`、`pipeline/limits.py`、`pipeline/model.py`、`pipeline/release_gate.py`、`risk/cli.py` 与配套旧单测，全面收敛为 `autopilot v2` 插件与 CI 硬门禁架构。
- **v2.1 极简无侵入扩展与 Worktree 隔离 Phase 1**（`81d20d8`、`094d8c5`）：扩展 `core/config.py` 5 槽位 `skills` 指针表与 `checks.extra_verify[]`，新增 `core/verify.py`（`autopilot verify`）与 `core/metrics.py`（`metrics.jsonl` 原子计数），在 `plugins/autopilot/rules/AGENTS.md` 统一三宿主纪律与 linked worktree 防踩踏规则并由 `session-protocol.py` 注入 `<=320` 纯 ASCII 上下文。
- **v2 架构收敛**：新增 `core/config.py`、`core/lifecycle.py`、`adapters/forge/`、`adapters/project/`、`rules/t4_guard.py`（`.github/workflows/t4-guard.yml`）、`pipeline/drivers/plugin_driver.py` 与三宿主插件 `plugins/autopilot/`，确立「Policy in Plugin, Config in Repo, Guard in GitHub/GitLab」。

### Documentation
- README「现状」补充 Antigravity（AGY）原生插件支持说明（B1 版本一致、D2 清单检查、T4 路径与本机 `~/.gemini/config/plugins/` 发现）；同步更新中英两份 README。不需要升钉。
- README「打开自动路之前」清单按检查点 5 沙盒实测补四项：本机 `config.json` 配 `appId`；watch 的发件身份在 agent-relay 登记；主干规则用规则集（旧版分支保护需 App 有 Administration 只读权限）；新流程模块的开发会话先登记作者。不需要升钉。

### Changed
- 试点仓库用旧入口 `release --version` 发起新发版时会被拒绝，改用 `release --target SHA`。
- `watch --resume R` 在解除仓库收紧时也清除仓库级巡检暂停，发版暂停仍由发版流程处理。
- 合规监测（`audit`）新流程检查：重要需求模块的技术方案，在 spec-guard 的模块接管档位 `takeover.design` 为 `reviewer` 时，审查者批准（`approvedBy` 为 `reviewer`）也算合规；其余情况仍只认你批的，否则照旧报严重 `important-design-not-user`。配合 spec-guard 模块 sg-review-rules（技术方案可由审查者放行）。spec-guard 现有版本对重要需求的有效档位固定为人批，所以在它发版前行为不变。不需要升钉。

### Fixed
- `hub watch` 关闭自动合并时使用单独的短期写令牌。关闭失败时保留原巡检状态并在下一轮重试。PR 的 head 变化时，关闭成功后通知用户和负责会话，附已验证提交、新 head 及重新运行 `run` 的恢复办法。本机编排改动，无需升钉。
- `hub run` 的「不许改裁判」只在同一 PR 已记录过失败且当前 head 与失败 head 不同时执行。首次运行或没有失败记录时，给已有测试文件补用例会继续走正常验证。
- 普通 `hub run` 对非 spec-guard 仓库及 spec-guard 项目里未识别出模块的 PR 跑仓库检查（含合并前追加步骤）和风险分级。风险项未通过时，与模块 PR 一样把风险详情记入路线原因。仓库检查和降级检查通过后写 `autopilot/verified` 的 `success` 并交人合并。**各仓库在 B 批加必需检查前先升钉到含此改动的 hub 提交。**
- module-crew 合并第一段（`orchestrator/cli.py batch`）：推「合并：自动」模块的合并提交前，先查有没有还没推送的人批合并会被一起带上（本机检出里是它的祖先、远端基础分支还没有），有就停下，不推、不开 PR。module-crew 的合并是叠起来的，以前会把人批模块夹带进自动合并的 PR。按祖先关系判断，不依赖清单顺序。不需要升钉。
- 本机编排：认机器人开的 issue 时允许 App 字段为空（GitHub 在 App 开的 issue 上不返回 `performed_via_github_app`，发布引擎和合规监测早已这样处理）。之前合并前验证每次续跑都会新开一个跟踪 issue、读不到你在旧 issue 上的回复，跟进 issue 也去不了重。S6 沙盒演练发现。跟踪清单和停下提示不再列空的「确认执行」。不需要升钉。
- 体检规范 C3：测试目录里的二进制文件（开头 8 KiB 有 NUL 字节，不论大小）直接跳过，不再让整项变成「判断不了」；带 BOM 的 UTF-16、超过 1 MiB 或不是 UTF-8 的文本仍算读不了。
- 规范 A1/A2 的本机 diff 模式：二进制文件的改动（含改名、带空格或非 ASCII 的文件名）不再被悄悄丢掉，和 GitHub 接口模式一样列为「没法检查」；删除二进制文件不列；文件名解析不出来时列原始 diff 头。
- `scripts/validate.sh --quick`：测试或模块把子目录加进搜索路径、再按名字导入时也能选中（按路径后缀补依赖，宁可多选）。hub 自己的选择结果不变。

### Removed
- 删掉 `correction/cli.py` 里没人用的 `CANDIDATE_BLOCK` 正则（候选块照常写入）。`pipeline/engine.py` 写进本机账本的 `release_done` 是切片 14 Spec 定的发布完成记录，保留并在代码里注明暂无读取方。不需要升钉。

### Added
- 新增单人轻量发版支持：`pipeline/model.py` 与 `pipeline/engine.py` 支持非阻塞收尾提醒原语 `by: notice`，新增 `pipeline/templates/plugin-solo.yml` 模板（`record` 在 `verify-install` 后自动归档，结尾以 1 条非阻塞 `reload-hosts` 桌面提醒替代三宿主串行阻塞确认）；`~/.autopilot/config.json` 支持 `releaseTemplate`（`plugin-auto` / `plugin-solo`）与 `autoRelease`（默认 `true`，设 `false` 后仅保留 `watchMainRed` 红灯拦截与已有发版续跑，平时不抢跑触发发版）。本机编排改动，不需要升钉。
- 自动驾驶阶段 3A 收尾：新增 `orchestrator/report.py` 与 `orchestrator/cli.py report` 生成本机需求／发版行车记录 Markdown 报告；`orchestrator/cli.py run` 新增 `--fast-t0` 参数，为未归属模块的纯 T0 文档改动跳过重型仓库检查并保留非 T0 回退与降级复核。本机编排改动，不需要升钉。
- 自动驾驶阶段 2 瘦身改造：`risk/tiers.py` 与 `orchestrator/cli.py` 支持 `version-bump-only`（仅修改插件清单合法 SemVer `version` 字段且不含非版本号改动时判为 T2、不作废 `releasePreauth`）；`release-limits.json` v2 与 `pipeline/release_gate.py` 支持 `verified_tag_rulesets` 登记已核验的 tag 规则集 ID，在 API 省略 `bypass_actors` 时不再强制需要第二高权限读取 App；`plugin-auto.yml` 补齐 Antigravity（AGY）三宿主人工收尾步骤 `reload-agy`；`orchestrator/watch.py` 在 `agent-relay` 返回 `wake: null` / `held` 等未唤醒状态时自动触发带可执行命令提示的桌面兜底通知；`orchestrator/cli.py release` 新增 `--batch` 一键攒批发版模式。不需要强制升钉（不破坏既有调用方；远程准入如需同步识别 `version-bump-only`，可按 H1 升钉）。
- 插件规范与本机编排支持 Antigravity（AGY）原生插件（#110）：`rules/version_consistency.py`（B1）纳入 `.antigravity-plugin/plugin.json` 版本校验；`checkup/standard.py`（D2）检查并提示可选 `.antigravity-plugin/plugin.json`；`risk/templates.json` 将 `.antigravity-plugin/**` 与 `**/.antigravity-plugin/**` 列入 T4 路径；`orchestrator/cli.py` 支持 `~/.gemini/config/plugins/` 下本机 `delegate` 与 `spec-guard` 插件发现；更新 `docs/plugin-standard.md`。**需要升钉**（改到 `rules/` 与 `risk/`）。
- hub-release 实现一（#107）加入发布判定、发版新入口和推 tag 守卫。实现二加入每仓库发版状态与锁、watch 入队和续跑、人批交接与发版通知。本机编排改动，不需要升钉。
- hub-auto-merge 第二批的 AI 操作用例通过 `cli.py authorize` 记录用户打开仓库自动路时的原话，可用 `--revoke` 收回。合并前验证对已批模块的 `ai-operate` 用例逐条在一次性克隆中用 `--write --authorized-by` 调用非作者 delegate 后端。验证报告保留结果、证据、delegate 结果文件中的 `authorization` 原对象和 hub 启动前计算的完整授权文件 SHA-256。授权缺失或授权来源不匹配、作者是 Codex、delegate 低于 0.13.2 或不可用、要人回答或结果无法解析时转人工。只有旧格式授权来源的用例会重新验证。不需要升钉。
- hub-auto-merge 第二批的 CI 分类（`orchestrator/classify.py`）：环境失败最多重跑两次，配置错误暂停交人，测试失败进入会话分析或主干收紧。不需要升钉。
- hub-auto-merge 第二批的 `watch` 与 `report-failure`：巡检排队中的自动合并、PR 和主干 CI，记录暂停并通知，支持冻结、解冻与恢复。附每 5 分钟运行 `watch --once` 的 launchd 模板。不需要升钉。
- hub-auto-merge 第二批的降级交接：`degrade.yml` 新增布尔输入 `skip_main_red`，为 `true` 时把主干 CI 失败交给 watch。**使用新输入的 caller 需要升钉**（`uses:` 与 `hub_ref` 指向同一个新提交）。输入默认 `false`，未升钉的 caller 沿用原行为。
- S110 切片 S5 剩余：合规监测对已开工的 spec-guard 新流程模块查三项（`audit/flow_check.py`）——需求没有经你确认（严重；确认后又改过为提醒）、重要需求的技术方案不是你批的（严重）、模块已完成却没有成立的合并前验证记录（严重；验证记录只在你本机检出的公共 git 目录里，从 `~/.autopilot/config.json` 的 `checkouts` 读，没配检出时只写「判不了」）。老流程模块仍由 `audit/plan_check.py` 检查（方案原写退役，因老模块仍在用而保留）。不需要升钉。
- S110 切片 S4：新流程模块合并后，把合并前验证报告里的每条意见开成后续 issue（标签 `autopilot:followup`，标题「[跟进] 模块：意见」，带来源 PR 与补丁指纹）；同模块同标题已有机器人开的 issue 只追加评论，同一 PR 同一补丁重跑一律跳过。开失败不回滚合并，在 PR 上留补开命令 `orchestrator/cli.py followups --repo <owner/name> --pr <n>`（只认机器人 v2 证据与 sha256 对得上的本机报告）。不需要升钉。
- S110 切片 S3：新流程模块的证据评论 `autopilot-evidence:v2`（补丁指纹、merge-base、模块、检查、合并前验证结论与报告／回归文档 sha256、已核对产物）；硬卡 `admission/gate.py` 同时认 v1 与 v2，v2 要求结论为 pass／pass-with-notes、模块与接管评论一致、仍绑定当前 head（工作流不重算补丁指纹，rebase 后由编排复用验证结论、重发绑定新 head 的证据）。编排在合并前验证成立后发 v2 证据、过本地准入并合并。切片 12 改档对新流程模块改为：需求由用户确认，且技术方案已批（用户或审查方）、不需要审或没有技术方案。新流程模块的接管评论带 `flow: v2`，硬卡据此只认 v2 证据，其他模块只认 v1。检查输出和意见标题写进机器人评论前转义 HTML 注释标记。**需要升钉**（改到 `admission/`）：本机编排用 hub 自己的准入代码判定，升钉前也照样自动合并；没升钉的仓库，远端准入检查（只报告、不拦）读不懂 v2，会显示「不会自动合并」。
- S110 切片 S2 合并前验证（⑦）：spec-guard 新流程模块（`tier` 不为 null）由本机编排照回归文档执行用例、写 `spec-guard.verification/v1` 报告，交 spec-guard 0.96.0 校验并记录（`verify/core.py`、`orchestrator/flow.py` 的 `verify_module`）。与基础分支一致的命令用例自动执行，新增或改过的命令要你在跟踪 issue（`autopilot:verify`）回复「确认执行」后才跑；人工与 ai-operate 用例由你在跟踪 issue 回复结果。验证成立并记录后停下交你合，证据评论 v2 与硬卡在 S3 接上。老流程模块仍走 Codex 最终验收。不需要升钉（只改本机编排）。
- `docs/plugin-standard.md`：《插件开发规范》正式存放处（现为 v1.8），附条目与 hub 检查的对应表。
- `.github/dependabot.yml`：只升级 GitHub Actions，每月一次，冷却 7 天（规范 C9）。
- `LICENSE`（MIT）、`.gitignore`、`CLAUDE.md`、`AGENTS.md`、`README.en.md`、本文件。
- 合规监测（切片 18a–18d）：`audit/cli.py`、批准基线、合规周报 issue 与违规 issue、按审查轮次核验 Codex 批准。

- 规范卡 A1、A2 的共享检查：`rules/local_paths.py`、`rules/no_secrets.py`（共用 `rules/diffs.py`），接进可复用的 `rules.yml`，影子运行期只报告。**需要升钉**（改到 `rules/` 与 `.github/workflows/`）。

- 规范卡 B1、B5、F1 的共享检查：`rules/version_consistency.py`、`rules/release_tag.py`、`rules/commit_format.py`；B1、F1 接进 `rules.yml` 影子运行，B5 供发版命令和推送标签的 workflow 调用。**需要升钉**。

- 规范卡 C7、C8 的共享检查：`rules/frontmatter.py`（元信息真正解析 YAML）、`rules/workflow_audit.py`（改动的 workflow 最小权限与不留凭证）、`rules.yml` 跑 zizmor 1.32.0；`rules.yml` 新增输入 `mode: report|enforce`。各仓模板 `examples/caller-ci-standard.yml`（含 `CI required`、C7 的 `claude plugin validate --strict`）、`examples/caller-release-tag.yml`（B5）。**需要升钉**。

- 体检报告加规范项（`checkup/standard.py`，编号用「规范」前缀，和体检原有的 C1–C14 区分）：规范A3、规范C1、规范C9、规范C10。

- 影子运行后的修复：hub 的可复用 workflow 与示例调用文件顶层改为 `permissions: {}`、权限移到任务级（范围不变）；降级调用的 `workflow_run` 加 zizmor `dangerous-triggers` 行内忽略并写明原因；新增 0 行的空文件不再判为"没法检查"。**需要升钉**（改到 `.github/workflows/`、`rules/`）。

- 修正：PR 没改 workflow 时，`rules.yml` 的 zizmor 一步曾不带输入运行、以退出码 2 让 `rules` 任务失败（各仓换用新模板后会拦下所有不改 workflow 的 PR）。`workflow_audit.py --list-changed` 无文件时不再输出空行，`rules.yml` 改用数组判断。**需要升钉**。

- F1 与中文检查放行 Dependabot（用户定）：PR 作者和提交作者都是 `dependabot[bot]` 的提交放行 F1；PR 作者是 `dependabot[bot]` 时中文检查放行。按 GitHub 返回的账号判断，不看文字。**需要升钉**。

- 体检报告补齐规范提醒类条目（`checkup/standard.py`，共 22 个规范项）；`standard-target.json` 记规范 H1 的目标基线。
- 模板 `caller-ci-standard.yml`：PR 改标题、正文（`edited`）时整套 CI 重跑，并加 `concurrency`。

- 合规监测的 Plan 审批检查跳过新流程模块（`tier` 不为空）：spec-guard 1.21 起它们的 Plan 写完即自动批准，原检查会误报"Plan 未批就开工"。

- `scripts/validate.sh`（规范 C2）：全量检查入口，按 `unittest discover` 的规则逐个跑测试文件并打印最慢 5 个；`--quick` 只跑改动涉及的测试（按导入关系追到间接依赖，对应不上退回全量，有文档改动时加跑扫全仓的测试）。CI 的测试步骤改为调用它。

### Changed
- 非 spec-guard 仓库一律交你合（S110 方案 Q-A1：没有回归文档就不自动合并），本机编排删掉了只服务这条路径的 delegate 代码审查。
- S110 切片 S1 与 S5 配置部分（跟随 spec-guard 接口 1.22 的接管档位改版）：
  - 编排：spec-guard 项目的合并档位改为在基础分支提交上跑 `map_view --json`，读模块生效的 `takeover.merge`；读不到、spec-guard 早于 1.22（没有 `designForcedBy`）、字段缺失，一律按人合。删掉自己解析 `.agent/config.json` 的那套算法；收窄说明改为「合并 → 技术方案 → 不接管」。
  - 合规监测：档位改为 design／merge／release 三项、预设 none／design／merge；旧值按 spec-guard 兼容表读（旧 `plan` 读作 none，旧对象里合法的 spec／plan 忽略）；基线 schema 升到 v2，v1 照常可读。
  - 发布引擎：新预设 `design` 的发布档位按 human，不再提示读不懂。

- CI workflow 改名为 `CI`，在 macOS 系统 Python 3.9 与 3.13 上各跑一遍测试；新增汇总任务 `CI required`（规范 C1），顶层权限改为 `permissions: {}`、按任务放权（规范 C8）。

## 统一基线 713a3d8（2026-11-23）

各调用方当前钉的目标基线。此前的切片 1–17 见 README 的「现状」一节和 `docs/spec/`。
