# haigeerlab 插件开发规范（v1.10，2026-12-22 用户批准）

> 本文件是规范的正式存放处（hub 副本），由 autopr-design 维护；改动要用户批准，走 hub 的 PR（T4，由用户合并）。原稿与审查记录在 plugin-ecosystem 总账 `research/2026-11-23-插件开发规范/`。文末附「条目与 hub 检查的对应表」。

> 适用范围：haigeerlab 的六个插件仓库，即 spec-guard-plugin、module-crew、agent-relay、delegate-plugin、kb-plugin、autopilot-hub。业务项目不在范围内。
> 定稿后放在 autopilot-hub 的 `docs/plugin-standard.md`，由 autopr-design 维护，配套检查做成 hub 的共享检查和体检项。规范的任何修改都要用户批准。
> 本规范不重复以下内容：开发流程由 spec-guard 管；会话分工和审批规矩由总账 RULES.md 管。

## 总则

- **两个等级**：
  - **卡**：不满足就拦下，PR 的检查失败，或发版命令拒绝。
  - **提醒**：列在体检报告里，不拦。
- **卡的检查放在哪**：各条卡的检查代码只在 hub 写一份，各仓库调用，不各写一套。每个仓库都必须有 CI（C1），各条卡由 CI 调用 hub 的检查来执行。
- **只管新增**：已有仓库不要求一次改到合规。每条卡在条目里写明「查什么范围」，历史问题只在体检报告里提醒。
- **规则细节以 hub 的检查代码和测试为准**：本文写判定原则和边界。精确的正则、模式清单和测试样例放在 hub 检查代码的测试里，与代码一起改、一起审。两者不一致时，以本文为准修代码。

## A. 安全与隐私

**A1 本机路径和用户名不进仓库（卡）**
- 规则：不得出现真实的本机家目录路径，包括 `/Users/<名>/`、`/home/<名>/`，以及 Claude 项目目录的编码写法 `-Users-<名>-`。在本机运行时，还要按当前登录名不区分大小写、整词再搜一遍。
  - `<名>` 指字母、数字和 `.`、`_`、`-` 组成的一段。
  - 整词指前后不是字母或数字。
- 放行：
  - 只放行一份封闭的占位名单：`me`、`<user>`、`someone`、`example`、`alice`、`bob`、`x`、`u`、`private`、`fixture`。名单写在 hub 检查代码里，增删要经过 PR 审查。
  - 检查代码和测试样例所在的文件，按文件路径逐个列入豁免。
- 查什么范围：PR 里新增或改动的行。新增文件按全文查。
- 在哪拦：PR 的检查；本机提交和推送前。
- 为什么：S107 时，五个公开仓库都带着本机用户名，公开后撤不回来。各家自补的检查有五种写法，覆盖面都不全。

**A2 不提交密钥（卡）**
- 规则：只拦格式明确的密钥。模式清单固定在 hub 检查代码里，带版本号，首版包括：
  - 私钥文件头 `-----BEGIN … PRIVATE KEY-----`；
  - GitHub 令牌：`ghp_`、`gho_`、`ghs_`、`github_pat_` 开头；
  - AWS 访问密钥 `AKIA…`；
  - OpenAI 和 Anthropic 的 API 密钥前缀。
- 放行：只放行豁免名单里的精确字面量，例如 `ghp_EXAMPLE0000…`。一行或一个文件里出现 `EXAMPLE` 字样，不算整体豁免。
- 查什么范围：同 A1。
- 在哪拦：PR 的检查；本机提交前。
- 为什么：机器人私钥就在本机，一旦误提交到公开仓库，即使删掉提交也无法撤回，只能吊销重发。

**A3 LICENSE 统一为 MIT（卡）**
- 规则：仓库根目录要有 `LICENSE`，内容为 MIT 许可证，版权行统一写 `Copyright (c) 2026 haigeerlab`。插件清单写了 `license` 字段的，值为 `MIT`。
- 查什么范围：每次 PR 都查 LICENSE 是否存在、是否为 MIT、版权行是否一致。
- 在哪拦：PR 的检查。
- 为什么：没有许可证的公开仓库，别人按法律不能使用；版权署名不一致，会让人分不清版权归谁。11-24 核查时，kb-plugin、autopilot-hub 没有 LICENSE，其余四个仓库的版权署名有三种写法，其中 spec-guard 署的是个人 GitHub 账号。

## B. 版本与发版

**B1 版本号各处一致（卡）**
- 规则：同一个插件所有已存在的版本声明必须相等。版本声明有四处：
  - Claude 清单 `.claude-plugin/plugin.json` 的 `version`；
  - Codex 清单 `.codex-plugin/plugin.json` 的 `version`；
  - Antigravity（AGY）清单 `.antigravity-plugin/plugin.json` 的 `version`；
  - 仓库 marketplace 中同名插件条目的 `version`。
- 两种情况怎么算：
  - 某处没有，例如 delegate 没有 Codex 清单、未适配 AGY 的插件没有 `.antigravity-plugin/plugin.json`，或 marketplace 条目没写版本，这一处不参与比较。缺必需清单归 D2 提醒，B1 不因此失败。
  - 同一个 marketplace 里同名条目出现多次，算失败。
- 版本号按原字符串比较，不做规范化。
- 查什么范围：PR 改到任一处版本声明，或新建插件时，比较这个插件的全部版本声明。
- 在哪拦：PR 的检查；发版命令的 check 步骤。
- 为什么：版本号不一致时，Claude、Codex 和 Antigravity 装到的不是同一个版本，排查时还会误以为装的是同一份。

**B2 统一发版命令（提醒；新插件必须有）**
- 规则：
  - 命令为 `scripts/release.py`，子命令 check / prepare / publish / install / smoke / evidence，可以另加 upgrade 等。
  - 每一步最后一行向 stdout 输出一行 JSON，模式名 `<插件>.release/v1`，包含 `status`。`status` 取 ok / preview / refused / waiting-on-user / failed，退出码依次为 0 / 0 / 2 / 3 / 1。日志一律写 stderr。
  - 字段以 spec-guard 的实现为参考样本，hub 定稿后补一份 JSON Schema。
- `--confirm`：publish、install 这类会改外部状态的步骤，不带 `--confirm` 时只预览。带 `--confirm` 时，调用方须持有用户原话并自行留证，例如 autopilot 记在跟踪 issue 里。发版命令本身不核验原话。
- 在 `.github/autopr/interface.yml` 里登记入口，供 autopilot 调用。
- 为什么：现在各家的发版步骤和输出各不相同，autopilot 没法统一调用，也没法统一判断哪一步卡住了。参考实现：spec-guard、agent-relay。

**B3 发版证据统一放（提醒）**
- 规则：`docs/releases/v<版本>-{source,package,claude,codex}.json`。
- 为什么：用来证明「装上的就是发布的那一份」。现在各仓库证据放的位置不同，核对时要逐仓去找。

**B4 CHANGELOG 统一格式（提醒）**
- 规则：采用 Keep a Changelog 格式，带 `[Unreleased]` 段，待发行的说明写在这一段里。
- 为什么：发版命令要从 `[Unreleased]` 取发布说明。delegate 的 prepare 就因为「待发布说明为空」失败过。delegate 目前没有 CHANGELOG。

**B5 标签规则（卡）**
- 规则：
  - 标签名为 `v` 加上与 B1 相同的版本号；
  - 必须是附注标签；
  - 指向的提交必须在 `origin` 默认分支上，判定前先 fetch。
- 查什么范围：只查新建的标签。
- 在哪拦：
  - 有发版命令的仓库，在发版命令里打标签之前拦。
  - 所有仓库再加一道推送标签时的检查，这道检查也调用 hub。标签已经推上去，拦不回来，只能让检查失败并提示删掉重打。在 module-crew、kb-plugin 补齐发版命令之前，这是唯一的检查。
- 为什么：轻量标签和打在未合并提交上的标签，会让「装上的是哪份代码」对不上。agent-relay 的 v0.9.4 就是轻量标签。

## C. 测试与 CI

**C1 每个仓库有 CI，且合并前必须通过（卡）**
- 规则：
  - 有名为 `CI` 的 workflow，PR 和推送主干时都跑；
  - 跑仓库的全量检查（C2 的 `scripts/validate.sh`），以及各条卡的 hub 检查；
  - 在 GitHub 的主干保护里，只把一个汇总任务 `CI required` 设为合并前必须通过的检查。这个任务带 `if: always()`，依赖所有其他任务，任何一个失败或被取消它就失败；它所在的 workflow 不加路径过滤。
- 改主干保护属于改仓库设置，每个仓库都要用户原话同意。
- 查什么范围：hub 体检逐仓检查 workflow 是否存在，以及主干保护是否要求它通过。
- 为什么：没有 CI，「非作者检查」只能靠本机跑，结果没人能复核；有 CI 但不设为必须通过，CI 红了照样能合。只设一个汇总检查，以后加任务、改名都不用改仓库设置；加了路径过滤的必需检查在不相关的 PR 上不会上报，PR 会一直卡住（Codex 的 `blocking-ci.yml`、官方插件市场的 `validate-plugins.yml` 都这么做）。11-24 核查时，module-crew、delegate 没有 CI，kb-plugin、autopilot-hub 有 CI 但不拦合并。

**C2 统一的本地检查入口（提醒）**
- 规则：
  - 全量检查：`scripts/validate.sh`。CI、Codex 审查和 autopilot 都调用这一个入口。
  - 快检查：`scripts/validate.sh --quick`，只跑本分支改动涉及的测试；改动对应不上测试时退回全量。
  - 会话日常做 task 时跑快检查，全量留给合并前和 CI。
  - 全量检查在本机的墙钟时间超过 10 分钟，就要提速，比如并行跑、复用测试的准备环境、去掉真等待。不能靠删测试、跳过测试或砍 CI 矩阵来提速。建议全量跑完打印最慢的几个测试文件，以便及时发现变慢。
- 为什么：
  - CI、Codex 审查和 autopilot 跑的必须是同一套检查。
  - 11-25 普查时，module-crew 全量约 36 分钟，delegate 约 8.5 分钟，而且没有快检查，会话每做一个需求都要等全量跑完。

**C3 测试里的临时 git 仓库关掉后台维护（提醒）**
- 规则：设 `maintenance.auto=false`、`gc.auto=0`，共用写法由 hub 提供。
- 为什么：maintenance.lock 导致的偶发失败，kb、spec-guard 各踩过一次。

**C4 Python 3.9 兼容，优先只用标准库（提醒）**
- 规则：
  - 有 Python 代码的仓库，CI 至少测 3.9 和一个新版本；
  - 新增第三方依赖要在 PR 里说明理由。按风险分级，新增依赖算 T3。
- 为什么：插件在用户本机直接运行，没有安装依赖这一步；macOS 自带的 Python 版本较老。

**C5 Bash 3.2 兼容（提醒）**
- 为什么：macOS 自带的 bash 是 3.2，用了新语法的脚本在用户机器上会直接报错。

**C7 插件清单与元信息校验（卡）**
- 规则：CI 跑官方的 `claude plugin validate --strict`，校验 marketplace 和插件清单，CLI 版本由 hub 模板统一钉住；再用脚本真正解析所有 skill、command、agent 文件开头的元信息（frontmatter）：YAML 能解析；skill 和 agent 的 `name`、`description` 必填，command 只要求 `description`（command 的名字取自文件名，元信息里没有 `name`）。官方命令不检查 YAML 能否解析，不带 `--strict` 时缺 `description` 也只报警告（kb-lead 11-24 在 2.1.321 和 2.1.328 上实测）。插件代码在仓库根目录的（目前只有 module-crew），先用 `git archive` 导出一份去掉根目录 `CLAUDE.md`、`AGENTS.md` 的副本，再对副本跑 `--strict`：官方命令会把插件根目录下的 CLAUDE.md 判为错误，而这两份是给开发者的规矩，插件运行时不读。Codex 清单暂无官方校验器，按 B1 和 D2 检查。适配 Antigravity（AGY）的插件提供 `.antigravity-plugin/plugin.json`（仅允许 AGY 规范顶层字段，不写 `license` 等未知字段）以及可选的插件根目录 `hooks.json`、`mcp_config.json`，建议使用 `agy plugin validate --json` 校验。
- 查什么范围：每次 PR 都查全部插件文件。
- 在哪拦：PR 的检查，作为 `CI required` 的一部分。
- 为什么：我们自己写的检查跟不上官方格式的变化；元信息缺字段或 YAML 写错，本地不报错，用户装上才失败。官方插件市场在 CI 里就是这么查的。

**C8 workflow 安全审计（卡）**
- 规则：用 zizmor 审计 `.github/workflows/`，高危发现拦下；新增或改动的 workflow 顶层写 `permissions: {}`，按任务单独放权；`actions/checkout` 设 `persist-credentials: false`，确实需要推送的任务除外，并写明原因。
- 查什么范围：只查本次 PR 新增或改动的 workflow 文件；其余文件的发现列在体检报告里。
- 在哪拦：PR 的检查。
- 为什么：C6 钉 SHA 只防了「引用被挪动」，挡不住权限过宽、危险触发器、凭证留在磁盘上被后续步骤读走。CI 里有机器人私钥。MCP python-sdk 用 zizmor，Codex 和 OpenAI Agents 默认最小权限。

**C9 Dependabot 只升级 Actions，冷却 7 天（提醒）**
- 规则：每个仓库放 `.github/dependabot.yml`，只开 `github-actions`，每月检查一次，`cooldown` 7 天。
- 为什么：C6 钉了 SHA 以后就没人升级了，安全修复也跟不上；冷却 7 天能避开刚发布就被投毒的版本。Codex 就这么配。

**C10 CI 最后检查工作区干净（提醒）**
- 规则：CI 在检查跑完之后单独执行 `git diff --exit-code`，有变化就失败。不放进 `scripts/validate.sh`，因为本机开发时工作区常有未提交的改动，放进去本地会一律失败。
- 为什么：生成文件、版本号或清单改了却漏提交时，本机看起来是好的，别人拉下来就不对。Codex 的 `repo-checks.yml` 最后一步就是这个。

## D. 仓库结构与命名

**D1 插件代码放在 `plugins/<名>/`（提醒，只管新插件）**
- 例外：module-crew 维持在仓库根目录，不迁移。
- 为什么：目录统一后，发版、证据比对和 hub 检查都按同一个路径找清单，不用逐仓写特例。

**D2 Claude 和 Codex 两份清单都要有，适配 Antigravity 时补齐 AGY 清单（提醒）**
- 规则：`.claude-plugin/plugin.json` 和 `.codex-plugin/plugin.json` 两份为必需清单，不依赖 Codex 的自动迁移；适配 Antigravity（AGY）的插件同步提供 `.antigravity-plugin/plugin.json`（第一版作为可选扩展清单，未适配仓库缺少时不判为 D2 缺失，仅在体检详情提示；存在时须与其余清单保持 B1 版本一致，且仅使用 AGY 支持的顶层字段）。
- 为什么：靠自动迁移时，Codex / AGY 侧的内容不受版本控制，B1 也比不到。delegate 目前缺 Codex 清单。

**D3 统一命名（提醒）**
- 规则：测试文件统一叫 `test_*.py`。下列共用能力的脚本名以本表为准，新增共用能力时在表里加一行：

  | 能力 | 统一名称 |
  |---|---|
  | 本地全量检查 | `scripts/validate.sh` |
  | 发版命令 | `scripts/release.py` |
  | 路径与密钥检查 | 调用 hub 提供的检查，不在仓库里另放一份 |

- 为什么：名字统一了，autopilot 和人都能按名字找到入口，不用逐仓去问。

## E. 接口与兼容

**E1 `interface.json` 规则（提醒）**
- 版本号是「主.次」两段：只新增时升次版本，破坏性改动升主版本。
- 破坏性改动要先经总负责人评估影响、通知受影响方，再由用户决定。
- 接口声明要和代码对齐，最好有检查，参考 spec-guard 的 `check-interface.py`。
- 为什么：插件之间互相读接口。版本号不说清改了什么，调用方就判断不了能不能继续用。

**E2 依赖别的插件要按接口版本判断（提醒）**
- 读对方的 `interface.json` 判断支不支持某项能力。读不懂、或者两边判断不一致时，按更保守的一方处理：停下或转人批，不默认放行。
- 能直接读对方给出的判定，就不要自己照抄对方的规则。
- 为什么：S106，两个插件各自判断同一件事，结论不一致时偏向了放行。

## F. 提交与 PR

**F1 提交说明用中文，带类型前缀（卡）**
- 规则：只查提交说明的第一行。
  - 格式为 `类型(可选 scope): 说明`，类型限 feat / fix / docs / chore / test / ci / refactor，可以带 `!`。
  - 去掉前缀、反引号里的内容、URL 和路径之后，说明里至少要有一个汉字。判定方式与 hub 的 `rules/chinese_commit.py` 一致。
  - 发版提交也按这个格式写，例如 `chore(release): 发布 v0.94.0`，不另设豁免。
- 放行：
  - 有两个及以上父提交的合并提交；
  - `git revert` 生成的标准格式 `Revert "…"`；
  - PR 作者和提交作者都是 `dependabot[bot]` 的提交，按 GitHub 返回的账号判断，不看提交说明的文字。只看提交作者能被伪造，所以两个条件都要满足。这类 PR 的标题和正文也不做中文检查。
- 查什么范围：PR 相对 merge-base 新增的提交。机器人的提交同样适用，Dependabot 按上面的放行条处理。hub 的现有检查还会查 PR 标题和正文，这部分照旧运行，不算本条的卡。
- 在哪拦：PR 的检查，调用 hub 的 `rules/chinese_commit.py`。这个检查现在只查中文，类型前缀的检查要由 autopr-design 补上。
- 为什么：用户读提交历史和 PR 列表要一眼看懂改了什么；类型前缀让发版说明可以按类型归类。

**F2 PR 模板（提醒）**
- 规则：写清改了什么、怎么验证的、有什么风险。参考 spec-guard 的模板。
- 为什么：审查者和 autopilot 都要从 PR 描述里找验证证据，没有固定位置就要翻整段对话。

**F3 合并：轻量原生自动合并优先；T4 由 `t4-guard` 硬阻断并走人工路（提醒）**
- 规则分两条现行路线：
  - **轻量原生自动合并路（现行默认，`WORKFLOW-LITE`）**：适用于主干已开启 `allow_auto_merge: true` 且仅卡 `CI required`（及 `t4-guard`）的仓库。凡已通过本机全量测试与槽位 3 独立只读红线终检（0 阻断）、不改 `.github/` / 权限 / 密钥 / 非纯升版发布配置或 T4 配置（仅严格递增 SemVer 的 4 个插件清单与 `package.json` 顶层 `version` 升版 `version-bump-only` 豁免为 T2，且 `RELEASING*.md` 降为 T0）、且无需人工 UI 验收的低风险 PR，开完 PR 直接执行 `gh pr merge <PR#> --auto --squash --delete-branch`（CI 已绿则直接 `--squash --delete-branch`），由 GitHub 服务端全绿自动合并并删除分支；单人发版走 `plugins/autopilot/scripts/cli.py solo-release`（驱动为 `pipeline/drivers/plugin_driver.py`）。
  - **T4 防自放权人工路（`t4-guard` 硬门禁）**：触及 `.github/workflows/`、非纯升版清单、`hooks.json` / `mcp_config.json`、`pyproject.toml`、`interface.json`、权限令牌密钥或仓库声明的 `risk.T4` 路径时，由 `.github/workflows/t4-guard.yml`（`rules/t4_guard.py`）通过 Commit Statuses API 发布 `pending` / `failure`（旧版为 `action_required` / `failure`）门禁状态，禁止挂载 `auto-merge`。须由具备 `write`/`maintain`/`admin` 权限的维护者提交 `APPROVED` Review 或评论 `/t4-approve <base_ref>:<head_sha12>` 放行后，由用户在对话里确认合并（`strict-separation` 模式下仅认白名单非作者 `APPROVED` Review）。
  - **PR 后 CI 闭环观测与自愈**：严禁阻塞式 shell 轮询（如 `sleep` 循环、`gh pr checks --watch`）与长期常驻本机 `watch` 守护进程；在具备会话内原生非阻塞观测工具的宿主中（Antigravity 使用 `schedule` + `manage_task`，Claude Code 使用 `CronCreate`·`CronDelete` 或 `Monitor`），新建 PR 或追加推送后（含 `--auto` 与 T4）须立即开启有限次非阻塞定时观测，及时处理 `BEHIND`（Update branch）/ `DIRTY` / `BLOCKED` 等卡顿、Runner 偶发重跑（上限 1 次）与非 T4 代码缺陷同分支自愈（达 **2 轮熔断** 或触碰 T4/改断言/根因不明立即刹车），合入后自动同步主目录 `main` 并清理 worktree；Codex CLI 等无会话内原生定时工具宿主须明示无法自动盯 CI（低风险 PR 挂 `--auto` 兜底）。完整映射与状态机见 [plugins/autopilot/references/maintainer-ops.md](../plugins/autopilot/references/maintainer-ops.md)。
  - **注（v1 重型编排退役说明）**：v1.8 曾定义的 `orchestrator` + `watch` + `autopilot/verified` 自动路已随 v2 收敛（`aac7b97`）退役；仍保留 `admission.yml` 仅作可选 PR 状态报告，不再由本机巡检自动合并。
- 前提：仓库打开 GitHub「Allow auto-merge」；主干保护设置 `CI required`（C1）及 `t4-guard`（建议设为必需检查）；不满足 C1 的仓库不开自动合并。
- 为什么：低风险 PR 由原生 `CI required` 与槽位 3 只读终检保障，高风险 T4 改动由 `t4-guard` 与人工批准兜底，利用宿主原生非阻塞定时器即可在无需常驻本机 `watch` 进程的前提下完成 PR 后闭环自愈。

## G. 文档

**G1 必备文档（提醒）**
- 规则：采用 L0–L3 四层标准文档体系（完整模板见 `plugin-ecosystem/templates/PLUGIN-DOC-STANDARD.md`）：
  - **L0 门面与 AI 入口（根目录）**：`README.md`（及 `README.en.md`）、`AGENTS.md` / `CLAUDE.md`（严格 `<= 100` 行）、`CONSTRAINTS.md`（`<= 40` 行 / `<= 15` 条，A 档受保护）、`CHANGELOG.md`、`SECURITY.md`、`CONTRIBUTING.md`、`LICENSE`。
  - **L1 核心真源（`docs/`）**：`docs/PRD.md`（Why & What）、`docs/ARCHITECTURE.md`（How 与信任边界）、`docs/GLOSSARY.md`（术语/枚举/退出码/诊断码唯一字典）、`docs/FLOWS-AND-STATES.md`（有状态机/多阶段流转必备）、`docs/decisions/README.md` + `ADR-NNN-<slug>.md`（旧 ADR 永不删除）。
  - **L2 专题与契约 / L3 活跃规划**：对外契约、用户手册、排障指南与活跃 `spec/CAPABILITY-MAP.md` 及生效 `spec/<id>.md` 按需单列。
- 为什么：L0 面向人与 AI 快速进仓，L1 收敛跨版本长期真源并杜绝口头猜实现；缺少术语表、状态机与 ADR 会导致跨宿主修改和审查反复失真。

**G2 CLAUDE.md 和 AGENTS.md 共享段一致（提醒）**
- 规则：两份文件里标出的共享段要逐字相同，其余宿主专属的内容可以不同。共享段用 `<!-- shared:begin -->`、`<!-- shared:end -->` 标出。
- 为什么：Claude 和 Codex 在同一个仓库干活，读到的项目规矩不一样，就会各按各的来。

**G3 单语深度文档与历史积压清理（提醒）**
- 规则：
  - **双语边界**：对外门面保留双语（`README.md` + `README.en.md`，可选 `CONTRIBUTING.en.md` / `SECURITY.en.md`）；仓内深度 L1 文档统一**单语简体中文**，不再维护双份 Spec 镜像。
  - **清理积压**：不保留一次性验证流水、已拆分/退役功能的整包历史复制品、退役空壳占位页及已完结的 `tasks/<done-module>/`（Git 历史已完整留存）。
  - **ADR 与日志**：ADR 永不删除，演进时新增并标注 `Superseded by ADR-XXX`；`CHANGELOG.md` 只追加不重写旧记录。
  - **硬依赖红线**：删除或重命名旧路径前必须先扫描 `scripts/`、`tests/` 与 `.github/workflows/`；被运行时或测试硬读取的旧路径保留原路径，仅同步或精简内容。
- 为什么：长期堆叠一次性流水和双份 Spec 镜像会稀释有效信息、制造断链与过时误导。

## H. 接入 autopilot

**H1 引用 hub 的版本统一升级（提醒）**
- 规则：各仓库调用 hub 的地方，钉同一个目标基线提交。
  - 目标基线以 hub 根目录 [standard-target.json](../standard-target.json)（字段 `hub_target`）为准。改它要走 hub PR，由用户合并。
  - 以后升基线只改这个文件，规范正文不跟着改。
- 只有 hub 改到以下几处时，才发「需要升钉」的通知，各仓库统一升级：
  - `.github/workflows/`、`admission/`、`degrade/`、`rules/`、`core/`、`adapters/`、`plugins/autopilot/`、`risk/`；
  - 共享检查代码。
- 为什么：各仓库钉在不同的 hub 版本上，同一条规则在不同仓库会得出不同结果。

**H2 治理与风险配置统一用 `.github/autopilot.yml`（提醒）**
- 规则：新仓库与迁移完成的仓库统一使用 `.github/autopilot.yml`（GitLab 仓库使用 `.gitlab/autopilot.yml`）；旧版 `.github/autopr/risk-tiers.{yml,json}` 仅作兼容回退，不应用于新接入。
- 为什么：单文件正交配置同时承载 `takeover`、`t4_policy`、`checks`、`risk`、`release` 与 `skills`，避免旧多文件配置漂移。

**H3 CI workflow 统一叫 `CI`（提醒）**
- 为什么：autopilot 的降级流程按 workflow 名字触发，名字不统一就接不上。spec-guard 目前叫 `Validate`，autopilot-hub 叫小写的 `ci`。C1 升为卡后，这一条随 C1 一起检查。

**H4 统一接入 hub 规则（提醒）**
- 规则：各仓库用 `.github/autopr/rules.json` 声明是否启用 hub 的各条规则，没有这个文件就按全部启用处理。
- 为什么：现在没有一个仓库接入 hub 的规则检查，五条卡落地时，需要一个统一的开关位置。

**C6 GitHub Actions 引用钉完整提交 SHA（提醒，只管新增）**
- 规则：新增或改动 `uses:` 时，第三方 action 写完整提交 SHA，后面注释版本号。
- 为什么：标签可以被挪动，钉 SHA 才能保证跑的是审过的那份代码。目前只有 spec-guard 用标签，其余仓库已经用 SHA。

## 落地顺序

1. autopr-design 把本文放进 hub 的 `docs/plugin-standard.md`。
2. 在 hub 写五条卡的共享检查，带合法和违规两类测试样例。
3. **影子运行**：
   - 先只报告、不拦；
   - 用六个仓库的当前主干和最近的 PR 回放一遍；
   - 误报和漏报修完后，交用户看结果。
4. 逐仓开启拦截：
   - 先给 module-crew、delegate 补上 CI（C1）；
   - 各仓开启后，再移除各家原有的同类检查。
5. B5 放进各插件的发版命令，并加上推送标签时的检查。
6. 提醒类条目做成体检项，列在体检报告里，各插件按需补。
7. 各插件在 CLAUDE.md 和 AGENTS.md 里加一行链接，指向本规范。

## 变更记录

- v0.1（2026-11-23）：用户确认需求，逐条同意 5 条卡、20 条提醒，共 25 条。v0.1 正文误写为「24 条」。
- v0.2（2026-11-24）：处理 Codex 审查的 16 条意见。
  - 补齐每条的「为什么」。
  - 写明每条卡查什么范围、怎么放行。
  - 修正条目数量；把 H1 的当前状态改为目标基线。
  - 加入影子运行阶段。
  - 新增 H4、C6 两条，待用户决定。
  - 裁定记录见 `审查裁定-v0.2.md`。
- v1.0（2026-11-24）：用户批准 v0.2 正文，三处都同意（原话「批准，三处都同意」）：F1 取消发版提交豁免；新增 H4、C6。共 27 条：5 条卡、22 条提醒。C6 列在 H 章末尾，编号沿用 C6。
- v1.1（2026-11-24）：用户「对，按推荐改」：C1 升为卡（必须有 CI 且设为合并前必须通过）；A3 升为卡（统一 MIT，版权署名统一写 haigeerlab）；C4 加「CI 至少测 3.9 和一个新版本」。共 27 条：7 条卡、20 条提醒。各插件按 11-24 核查结果发整改单。
- v1.2（2026-11-24）：参考官方与高星仓库（见 `官方高星仓库对照.md`），用户「加这 5 条」：C1 改为只设一个汇总必需检查 `CI required`、不加路径过滤；新增 C7 插件清单与元信息校验（卡）、C8 workflow 安全审计（卡）、C9 Dependabot 冷却（提醒）、C10 工作区干净（提醒）。共 31 条：9 条卡、22 条提醒。C7 按 kb-lead 实测补充：官方命令须带 `--strict`，YAML 另行解析（实施细节，不改条目）。
- v1.3（2026-11-24）：用户「批准，升 v1.3」：C7 只对 skill、agent 要求 `name`，command 只要求 `description`；C10 改为 CI 在检查之后执行，不放进 validate.sh（以上两处来自 agent-relay-owner #22460）；追认 C7 必须带 `--strict` 并另行解析 YAML。条目数不变：31 条，9 条卡。
- v1.4（2026-11-24）：用户「采用导出副本」：C7 补充，插件代码在仓库根目录的，对去掉根目录 CLAUDE.md、AGENTS.md 的导出副本跑 `--strict`（mc-coord #22488 实测冲突）。条目数不变。
- v1.5（2026-11-24）：用户确认复述后「对，按这个办」：新增 F3 合并方式（提醒），六个仓库统一为「用户在对话里说合并 → 会话 `gh pr merge --auto` → GitHub 等 CI 后合并 → 会话核实」，T4 同样适用。共 32 条：9 条卡、23 条提醒。
- v1.5.1（2026-11-24）：用户「同意这样改」：F3 第 3 步补一种情况——必需检查已全部通过（CLEAN）时直接 `gh pr merge`，否则 `--auto`。条目数不变。
- v1.6（2026-11-24）：用户「同意加这一步」：F3 加第 0 步——开完 PR 会话自己后台等 CI，通过后主动问用户合并、不通过自己修；用户不用提醒。条目数不变。
- v1.7（2026-11-24）：用户「同意改成 v1.7」：撤掉 v1.6 第 0 步（后台 `gh pr checks --watch` 违反桌面版「不得自己轮询 CI」的规则，spec-guard 指出）；改为开完 PR 就问用户合并，`--auto` 让 GitHub 等 CI，Auto-fix 在失败时叫醒会话修。条目数不变。
- v1.7.1（2026-11-25）：用户「同意改成 v1.7.1」（此前在 hub 会话定「放行 dependabot」）：F1 放行 PR 作者和提交作者都是 `dependabot[bot]` 的提交，按账号判断不看文字，这类 PR 的标题和正文也不查中文；解决 C9 的 Dependabot 升级 PR 必被 F1 拦下的冲突（影子运行重跑发现，agent-relay #198、#199）。hub 实现见 hub #68（b34560f）。条目数不变。
- v1.7.2（2026-11-25）：用户「同意改成 v1.7.2」：H1 目标基线改为以 hub 根目录 `standard-target.json` 为准（hub #69，4248dae），当前 `b34560f`；删去已过时的「现状」行（各仓进度见总账）。起因：正文仍写 `713a3d8`，与 hub 体检项判断依据不一致（autopr-design 指出）。条目数不变。
- v1.7.3（2026-11-25）：用户「规范里加上快检查那条」「同意改成 v1.7.3」：C2 扩写，写明快检查 `--quick` 只跑改动涉及的测试、对应不上时退回全量，会话日常 task 跑快检查、全量留给合并前和 CI，全量本机墙钟超过 10 分钟要提速且不能靠删测试、跳过测试或砍矩阵。起因：11-25 全仓测试耗时普查（module-crew 约 36 分钟、delegate 约 8.5 分钟且无快检查）。条目数不变。
- v1.8（2026-11-26）：用户「批准，D1、D2 按推荐」（原话）：F3 分成自动路和人工路。档位为自动、非 T4 的新流程模块 PR，由 hub 在合并前验证通过后写 `autopilot/verified` 并打开 GitHub 自动合并，会话不问合并；其余走人工路，由用户在当前对话里说「合并」，批准绑定 PR 当时的 head 提交，新提交要重新问；Auto-fix 改为提议、用户同意才开。前提加上必需检查 `autopilot/verified`。依据：自动驾驶第一版需求 R4、R10，总体技术方案 4.4。条目数不变。
- v1.9（2026-12-16）：在 F3 补齐「PR 后 CI 闭环观测与自愈」：区分严禁阻塞式 shell 轮询（`sleep` / `gh pr checks --watch`）与宿主原生非阻塞观测工具（Antigravity `schedule`、Claude Code `CronCreate` / `Monitor`）；要求具备原生观测工具的宿主在开 PR 或追加推送后立即开启有限次观测，及时处理 `BEHIND`（Update branch）/ `DIRTY` / 阻塞卡顿、Runner 偶发重跑（上限 1 次）与非 T4 代码自愈（2 轮熔断），Codex CLI 等无会话内定时工具宿主明示降级。条目数不变。
- v1.10（2026-12-22）：升级第 G 章为 L0–L3 四层标准文档体系（关联生态决策工单 `haigeerlab/role-hub#18`）：G1 补齐 `docs/{PRD,ARCHITECTURE,GLOSSARY,FLOWS-AND-STATES}.md`、`docs/decisions/`、`CONSTRAINTS.md` 与 `CONTRIBUTING.md`；新增 G3（提醒），明确对外门面双语 / 仓内深度文档单语简体中文、清理一次性过程流水与已完结 `tasks/`、ADR 仅取代不删除、删除前先扫 CI/测试硬依赖。共 33 条：9 条卡、24 条提醒。

## 附：条目与 hub 检查的对应表

> 注意：原 v1 体检命令（`checkup/cli.py` 与 `checkup/standard.py`）已在 v2 收敛（`aac7b97`）中退役，现行自动检查由 `rules/*.py`、`core/lifecycle.py`（`autopilot doctor`）及调用方 CI 模板承担。下表左列是规范条目，右列是 hub 里当前实际对应的实现或退役状态。

| 条目 | 等级 | hub 里怎么查 | 状态 |
| --- | --- | --- | --- |
| A1 本机路径和用户名 | 卡 | `rules/local_paths.py`（PR 新增或改动的行，新文件查全文；本机运行时另查登录名） | 已启用（`rules.yml` 发布 `autopilot/rule/local-paths`） |
| A2 密钥 | 卡 | `rules/no_secrets.py`（模式清单固定且带版本，只放行精确假值；不叫 `secrets.py`） | 已启用（`rules.yml` 发布 `autopilot/rule/no-secrets`） |
| A3 LICENSE 统一 MIT | 卡 | — | 原 `checkup/standard.py`「规范A3」已退役（各仓由仓库维护者与 CI 保持 MIT + `haigeerlab` 署名） |
| B1 版本号一致 | 卡 | `rules/version_consistency.py`（PR 改到版本声明时，读 PR head 稀疏检出的 `.claude-plugin`/`.codex-plugin`/`.antigravity-plugin` 清单与 marketplace） | 已启用（`rules.yml` 发布 `autopilot/rule/version-consistency`） |
| B5 标签规则 | 卡 | `rules/release_tag.py`（查附注标签、版本匹配与是否在远端默认分支上；`solo-release` 与 `examples/caller-release-tag.yml` 调用） | 已启用 |
| C1 有 CI 且汇总检查 `CI required` 为必需 | 卡 | 各仓 CI 模板 `examples/caller-ci-standard.yml`（带汇总任务 `CI required`，无路径过滤） | 模板已提供；原 `checkup/standard.py`「规范C1」已退役 |
| C7 插件清单与元信息 | 卡 | `claude plugin validate --strict`（`examples/caller-ci-standard.yml`）＋ `rules/frontmatter.py`（严格 YAML 子集解析器检查 skill/command/agent） | 已启用 |
| C8 workflow 安全审计 | 卡 | `rules/workflow_audit.py`（顶层 `permissions: {}`、checkout `persist-credentials: false`）＋ zizmor 1.32.0（只报高危） | 已启用（`rules.yml` 发布 `autopilot/rule/workflow-audit`、`autopilot/rule/zizmor`） |
| F1 提交说明中文加类型前缀 | 卡 | `rules/commit_format.py`（首行 `type(scope)!: 说明` 且含中文；另有 `rules/chinese_commit.py` 查 PR 标题/正文/提交） | 已启用（`rules.yml` 发布 `autopilot/rule/commit-format`、`autopilot/rule/chinese-commit`） |
| B2 统一发版命令 | 提醒 | `pipeline/drivers/plugin_driver.py` 与 `pipeline/solo.py`（`.github/autopilot.yml` `release` 契约，兼容 `interface.yml` 5+1 入口） | 已迁移至 `solo-release`；原 `checkup/standard.py`「规范B2」已退役 |
| B3 发版证据统一放 | 提醒 | — | 原 `checkup/standard.py`「规范B3」已退役（遵循文档约定） |
| B4 CHANGELOG 统一格式 | 提醒 | — | 原 `checkup/standard.py`「规范B4」已退役（遵循 Keep a Changelog 约定） |
| C2 统一本地检查入口 | 提醒 | `core/verify.py`（读取 `.github/autopilot.yml` `checks.full`/`quick`/`extra_verify` 串行校验） | `autopilot verify` 已启用；原 `checkup/standard.py`「规范C2」已退役 |
| C3 临时 git 仓库关闭后台维护 | 提醒 | — | 原 `checkup/standard.py`「规范C3」已退役（遵循测试规范约定） |
| C4 Python 3.9 兼容 | 提醒 | `examples/caller-ci-standard.yml`（ubuntu-24.04 上 Python 3.9 + 3.13 矩阵；Bash 3.2 由静态检查覆盖） | CI 模板已覆盖；原 `checkup/standard.py`「规范C4」已退役 |
| C5 Bash 3.2 兼容 | 提醒 | `rules/check_bash32.py`（静态扫描仓库 `.sh` 脚本与 Bash 4+ 语法） | 脚本已启用；原 `checkup/standard.py`「规范C5」已退役 |
| C6 Actions 引用钉完整 SHA | 提醒 | `core/lifecycle.py`（`autopilot doctor` / `upgrade` / `sync-pin` 校验并升级 hub 调用方 40 位 SHA 钉刺） | Hub 钉刺由 `autopilot doctor` 检查；原 `checkup/standard.py`「规范C6」已退役 |
| C9 Dependabot 冷却 | 提醒 | — | 原 `checkup/standard.py`「规范C9」已退役 |
| C10 CI 检查工作区干净 | 提醒 | `examples/caller-ci-standard.yml`（测试后执行 `git diff --exit-code`） | CI 模板已覆盖；原 `checkup/standard.py`「规范C10」已退役 |
| D1 插件目录 | 提醒 | `adapters/project/plugin.py`（`plugin` 模板适配 `plugins/<name>/`） | 原 `checkup/standard.py`「规范D1」已退役 |
| D2 插件清单 | 提醒 | `rules/version_consistency.py` ＋ `pipeline/drivers/plugin_driver.py`（核对 `.claude-plugin`/`.codex-plugin`/`.antigravity-plugin` 清单） | 原 `checkup/standard.py`「规范D2」已退役 |
| D3 统一命名 | 提醒 | — | 原 `checkup/standard.py`「规范D3」已退役 |
| E1 interface.json | 提醒 | — | 原 `checkup/standard.py`「规范E1」已退役 |
| E2 按接口版本判断依赖 | 提醒 | — | 行为规则，不设自动检查 |
| F2 PR 模板 | 提醒 | — | 原 `checkup/standard.py`「规范F2」已退役 |
| F3 合并方式 | 提醒 | `rules/t4_guard.py`（`.github/workflows/t4-guard.yml` 强制拦截未批或挂 `auto-merge` 的 T4 PR） | 已由 `WORKFLOW-LITE` + `t4-guard` 落地 |
| G1 必备文档 | 提醒 | — | 人工/终检按 L0–L3 四层标准核对；原 `checkup/standard.py`「规范G1」已退役 |
| G2 共享段一致 | 提醒 | `tests/test_shared_sections.py`（hub 本仓单测校验 `CLAUDE.md` 与 `AGENTS.md`） | 原 `checkup/standard.py`「规范G2」已退役 |
| G3 单语深度文档与积压清理 | 提醒 | — | 文档治理规则（决策 `haigeerlab/role-hub#18`），不设阻塞脚本 |
| H1 hub 引用统一 | 提醒 | `core/lifecycle.py`（`autopilot doctor` 对照根目录 `standard-target.json` 检查调用方 40 位 SHA 钉刺） | 已由 `autopilot doctor` 承担 |
| H2 治理与风险配置用 yml | 提醒 | `core/config.py` ＋ `core/lifecycle.py`（校验 `.github/autopilot.yml` / `.gitlab/autopilot.yml` 与遗留冲突） | 已由 `core/config.py` 与 `autopilot doctor` 承担 |
| H3 CI workflow 名称 | 提醒 | — | 原 `checkup/standard.py`「规范C1/H3」已退役 |
| H4 rules.json | 提醒 | `rules/chinese_commit.py`（可选读取 `.github/autopr/rules.json`） | 原 `checkup/standard.py`「规范H4」已退役 |

各仓库接入方式：使用 `autopilot init`（`plugins/autopilot/scripts/cli.py init --confirm`）初始化 `.github/autopilot.yml` 与调用方 workflow（`t4-guard.yml`、`autopilot-rules.yml` 等），并参考 `examples/caller-ci-standard.yml`、`examples/caller-release-tag.yml`、`examples/caller-t4-guard.yml` 配置 `CI required` 与 `t4-guard`；日常用 `autopilot doctor` 对照 `standard-target.json` 核验钉刺与配置一致性。
