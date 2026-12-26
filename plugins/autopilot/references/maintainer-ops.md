# autopilot 维护者与运维操作参考（发版、升钉与 PR CI 闭环）

> 本文档面向插件维护者与 Hub 协同操作；普通业务仓库日常开发无需加载，相关命令均通过插件 CLI 直接执行。

---

## 1. 单人一键插件发版（`release`）

按仓库 `.github/autopilot.yml` 的 `release` 契约执行或预演单人一键插件发版（Core 独占 `tag`、`publish_wait`、`record`）。

1. 先运行 dry-run 确认版本、目标 SHA 与步骤：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" release --repo . --version <X.Y.Z> --json
   ```
2. 在有效 `takeover.release: auto-confirm` 下准备好匹配的 `--confirm-file`，并按需传入 `--codex-marketplace <name>`（marketplace 名称，非目录路径）后再传 `--execute`（断点恢复传 `--resume`）：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" release --repo . --version <X.Y.Z> --execute --confirm-file <path> --json
   ```

---

## 2. 同步调用方 Workflow Hub SHA 钉刺（`sync-pin` / `upgrade`）

将仓库内 `.github/workflows/*.yml` 引用的 `haigeerlab/autopilot-hub` 40 位提交 SHA 与 `hub_ref` 统一升级为目标版本。

1. 先预览升级计划：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" upgrade --repo . --hub-sha <40-hex> --json
   ```
2. 确认后执行同步并提交（更新 workflow SHA 属 T4 变更，需人工审批）：
   ```bash
   python3 -B "${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}/scripts/cli.py" sync-pin --repo . --hub-sha <40-hex> --execute --json
   ```

---

## 3. PR 后 CI 闭环观测与自愈协议

### 3.1 交付前核验与观测触发

- **当前任务停点优先**。用户要求遇 T4 停下时，独立的 Role Hub 不会读取会话指示。对受其自动执行规则管理的 T4 PR，须在可执行前确认项目的 `ignore_labels`，在获授权范围内使用有效的暂停标签（如 `hold`）并回读 PR 标签。新 PR 可先建 Draft，确认后再转为可审。无法确认暂停生效时，停止推进并告知用户。保留暂停信号直至用户明确恢复。
- **强制异厂商终检**。核实当前提交的主开发宿主，不得根据 PR 作者、调用宿主或默认后端猜测。首审、复审均用 `report_path` 读取完整报告，核对 `reviewer.backend`、`reviewer.vendor` 和实际后端，确认厂商与主开发方不同且 `reviewer.same_vendor` 为布尔值 `false`。须执行完成、基线及 HEAD 一致、范围完整、无漏审或未解决阻断。合格证据可复用。来源不明或证据缺失、冲突时标记未验证，不得自动代评。普通审查可用同厂商独立会话，但不能抵作强制终检。

#### T4 授权边界

- **逐单批准**。默认交由有权限的维护者处理。`strict-separation` 只认白名单非作者的 `APPROVED` Review，不得代评。`anti-mistake` 下普通宿主仅可在用户对该 PR 明确授权后代发当前口令，不得沿用上次授权。
- **受限预授权**。只有获授权的 Role Hub 入口可自动代评，须已为该项目的 `t4_guard_pending` 显式配置 `execution_mode: auto_on_arch_pass`，并通过异厂商终检与其他必要 CI。核实同仓、非草稿、允许的目标分支、完整变更路径和可评论的待审批状态。暂停、受保护路径、授权策略自身变更或证据不足均不得自动执行。评论发出后等待门禁结果，超时交人工，禁止重复代评。
- **受控合并**。禁止对 T4 挂载 GitHub `--auto`。待 `autopilot/t4-guard` 明确成功、所有必要检查通过且可合并后，默认由人确认合并。只有 `manual_merge_ready` 获得独立授权时，Role Hub 才可用 `--match-head-commit` 即时合并。每次动作前重核目标分支、基础提交和 HEAD，发生变化则旧证据失效。发版仍须人工批准。

#### 触发时机

- 凡当前会话新建 PR，或向已有 PR 分支追加推送提交后（无论低风险已挂 `gh pr merge --auto`，还是 T4 或 `merge: human` 等待放行），**必须立即开启 PR CI 观测闭环**，禁止开完 PR 甩手结束。

### 3.2 观测机制与多宿主映射

> **触发层归宿主，状态机归插件**：三宿主根据自身运行时原生能力路由触发方式，均复用下文同一套 `gh-ro` 状态机与自愈边界。

| 宿主 | 会话内原生非阻塞观测机制 | 取消 / 清理方式 | 是否降级 |
| --- | --- | --- | --- |
| **Antigravity (AGY)** | `schedule` 工具（建议 `CronExpression: "*/2 * * * *"` 或 `"*/3 * * * *"`，`MaxIterations: 12`～`15`，`IsDaemon: false`，`ExactTiming: false`） | `manage_task`（`kill`） | 否（全自动闭环） |
| **Claude Code** | 优先使用原生 **`CronCreate`**（`/loop` 底层 5 字段 Cron 非阻塞定时唤醒）或事件驱动 **`Monitor`** 工具（后台流式监听状态变化并实时唤醒）；仅当旧版或受限环境缺少上述工具时走降级分支 | **`CronDelete`**（配合 `CronList` 查 ID）或终止 `Monitor` | 否（工具缺失时才降级） |
| **Codex CLI / 其他无会话内原生定时工具的宿主** | 当前 Codex CLI 单会话尚无原生自唤醒定时工具（Desktop / Cloud Scheduled Automations 属外置周期任务，不适合临时 PR 闭环）；待用户手动复查口令触发或宿主上线原生定时工具后沿用同一状态机 | — | **是（显式降级）** |

- **轮询红线**：无论何种宿主，仍然**严禁**任何阻塞式 shell 轮询（如 `sleep` 循环、`gh pr checks --watch`、`while true` 等待）或长期常驻后台 `watch` 守护进程。
- **无会话内定时工具降级口径**：当运行时不具备 `schedule`、`CronCreate` 或 `Monitor` 等会话内非阻塞机制时（如当前 Codex CLI），明确向用户告知“当前宿主无会话内非阻塞定时器，无法自动盯 CI，请留意 GitHub 状态”（低风险 PR 挂 `--auto` 由 GitHub 服务端兜底），严禁静默假装已托管。
- **轮次耗尽兜底**：达到 `MaxIterations` 上限或宿主循环上限仍未终结时，汇总当前 `mergeStateStatus`、阻塞项与运行链接汇报用户，不得静默失联。

### 3.3 标准只读查询、日志与处置命令

> 优先使用只读包装命令 `gh-ro` 观测状态与拉取日志；未部署 `gh-ro` 的宿主环境等价使用 `gh`（严格保持只读查询）。

- **观测查询**：
  ```bash
  gh-ro pr view <PR#> --json state,mergeStateStatus,mergeable,autoMergeRequest,reviewDecision,headRefOid,headRefName,baseRefName,baseRefOid,labels,statusCheckRollup
  ```
- **失败日志拉取**：
  ```bash
  gh-ro run view <run_id> --job <job_id> --log-failed
  ```
- **偶发重跑（单 PR / 单轮上限 1 次）**：
  ```bash
  gh run rerun <run_id> --failed
  ```
- **更新落后分支（Update branch）**：
  ```bash
  gh pr update-branch <PR#>
  ```
  或本地执行 `git fetch origin` 核对差异后安全合入基线、复验通过再普通 `git push`。

### 3.4 状态机分流与卡顿自愈

1. **运行中 / 暂态（`IN_PROGRESS` / `QUEUED` / `PENDING` / 刚推送后的短暂 `UNKNOWN`、`HAS_HOOKS`）**
   - T4 明确待审时优先按下方 `BLOCKED` 分流。其他暂态静默等待下一次定时触发，不刷屏打扰；若长期无 check 触发或持续 `UNKNOWN` 僵持，主动排查原因。
2. **已合入（`MERGED`）**
   - 立刻取消当前宿主定时器或监听（AGY 用 `manage_task` kill；Claude Code 用 `CronDelete` 或结束 `Monitor`）；
   - 将本地主目录切回 `main` 执行 `git pull --ff-only`，并按 worktree 规范清理已合分支与 linked worktree（`git worktree remove` + `git worktree prune`）；
   - 向用户汇报合入提交与最终状态。
3. **已关闭（`CLOSED`）**
   - 立刻取消当前宿主定时器或监听并如实汇报。
4. **CI 全绿但流程卡顿（分支更新 / 冲突 / 阻塞 / 未挂自动合并）**
   - **`BEHIND`（基线领先，出现 Update branch 按钮）**：先拉取远端核对 `origin/<baseRefName>` 新提交及 `origin/<headRefName>` 是否存在他方新增提交；无冲突且不引入 T4 或语义破坏时，及时执行 `gh pr update-branch <PR#>`（或本地合入基线、跑通全检后普通 `git push`）并重新挂上定时器；若同分支出现未知他方提交且与当前改动语义重叠，立即刹车向用户说明差异，严禁强推覆盖。
   - **`DIRTY` / `CONFLICTING`（合并冲突）**：停止当前定时器，拉取基线核对冲突范围；若仅为非 T4 的明确冲突，在当前分支做最小化解决并跑通全量检查与必要复核后普通推送、重挂定时器；若涉及 T4、核心语义分歧或需改既有断言，立即刹车汇报。
   - **低风险未自动合入（非 T4、`merge: auto`、CI 全绿、`mergeStateStatus == CLEAN` 但 `autoMergeRequest == null`）**：直接执行 `gh pr merge <PR#> --squash --delete-branch` 完成合并并收尾；若尚有检查运行中但遗漏 `--auto`，补挂 `gh pr merge <PR#> --auto --squash --delete-branch`。
   - **`BLOCKED`**。先核查 `reviewDecision`、`autopilot/t4-guard`、Draft 及必需检查。仅当其他必需检查已绿且门禁明确要求授权（`[t4-approval-required]`，旧版 `ACTION_REQUIRED` 须核实待审原因）时，按第 3.1 节分流。需人工处理时取消定时器，严格模式提示指定 Review，允许评论时用 `gh-ro pr view <PR#> --json baseRefName,headRefOid` 核对并交付 `/t4-approve <baseRefName>:<headRefOid[:12]>`，严禁使用源分支名 `headRefName` 或 7 位短 SHA。非 T4 的 `merge: human` 全绿后停止观测并提示人工合并。其他阻塞明确说明原因，不把未知状态、检查失败或普通 `PENDING` 当作批准请求。
5. **失败或异常中断（`FAILURE` / `CANCELLED` / `TIMED_OUT` / `STARTUP_FAILURE` / `STALE` / 日志含 `abandoned`）**
   - 立刻停止当前定时器，拉取失败日志定位真实根因，按三类处置：
     1. **基础设施 / Runner 偶发中断**（被取消、`abandoned`、网络抖动，非代码缺陷）：保留日志证据，最多执行 1 次 `gh run rerun <run_id> --failed` 并重挂定时器；重跑仍失败则停下汇报。
     2. **代码 / 测试 / lint / frontmatter 缺陷（且不触碰 T4）**：直接在当前 PR 分支做最小根因修复 → 本机跑通全量检查与必要复核 → 同分支追加推送 → 重新开启定时观测，直至 CI 全绿。
     3. **触碰边界立即刹车**：涉及 **T4 路径**、需要修改或弱化已有测试断言、根因不明确、存在他方冲突、或同一 PR 自动修复已达 **2 轮熔断** 上限时，立即停止自动重推，输出完整 4 段因果链交由人工裁决。

---

## 4. 设计期提前止损（Shift-Left Design Gate）与 CONSTRAINTS.md 规范

> **机制与策略彻底分离**：通用协作动作由本文件约定，**绝不将业务/技术栈细节硬编码进 `autopilot` 插件**；各仓具体红线与权衡线自治沉淀于根目录 `CONSTRAINTS.md` 与仓内确定性 Lint。

### 4.1 两档触发门槛

- **直通档**：极小且边界完全明确的修补（如修错别字、改明显单行 Bug、补充既有样式的单元测试）直接动手执行。
- **门禁档**：凡满足以下任一条件，写第一行代码前**强制执行 4 步设计前置门禁**：
  1. 新需求或新增外部行为 / CLI / 配置契约；
  2. 修改既有规则、权限、门禁或公共接口语义；
  3. 跨文件结构重构；
  4. AI 发现存在 `>= 1` 个未明说关键假设，或存在 `>= 2` 条合理技术路线。

### 4.2 四步通用协作元规则

1. **硬拦截澄清（按需触发 `interview-me`）**：存在未明说关键假设或 `>= 2` 条合理路线时，严禁静默脑补；先按 `interview-me` 一次一问聊清边界再定方案。
2. **需求复述对齐**：用 3～5 行精炼复述「目标 / 明确不做 / 验收标准」，与人确认理解一致。
3. **默认先反驳 + 核销本仓 `CONSTRAINTS.md`**：
   - 不等用户追问，方案中必须先输出《反方审视》（质疑局部最优、找漏洞与误报/兼容风险、给出更简减法替代方案）；
   - 若仓库根目录存在 `CONSTRAINTS.md`（由 `SessionStart` 指针 `gates: CONSTRAINTS.md` 或 `autopilot status` 提示），须逐条核销：撞 `MUST NOT` 红线直接亮红灯拒绝或要求特批；超 `PREFER` 预算线必须先给减法替代方案再由人拍板；
   - **中大改动或架构/规则变更**在动码前，必须派**全新上下文只读子代理**拿着「需求 + 方案 + `CONSTRAINTS.md`」唱 30 秒黑脸做方案红队。
4. **演进回填与机械化出栈**：每次踩坑或审查发现新规律，能机械化的进该仓 Lint/单测（落地后立刻从文字清单删除释放配额），需要判断与权衡的才留在 `CONSTRAINTS.md`。

#### 30 秒方案红队送审模板（全新上下文只读子代理）

```text
角色：30 秒方案红队审稿人（全新上下文、纯只读）。
输入：需求目标与非目标 + 拟定改动方案/关键决策 + 本仓 CONSTRAINTS.md。
任务：只挑能被源码/测试证据证明的阻断级漏洞、既有断言冲突、预算超标风险与过度设计，给出减法替代与决策裁决；严禁修改文件。
```

### 4.3 `CONSTRAINTS.md` 编写与反膨胀预算规范

- **强制分层**：必须同时区分两档——**硬红线（`MUST NOT`）**（破了必须停下要人特批）与**预算/权衡线（`PREFER`）**（超了必须先给减法替代方案再由人拍板）。
- **强制反膨胀预算**：单仓 `CONSTRAINTS.md` 严格控制 **`<= 15 条` 且 `<= 40 行`**；已机械化进仓内 Lint 或单测的条目落地后立刻从 `CONSTRAINTS.md` 出栈释放配额；满额时强制**一进一出**。
- **初始化种子**：可通过 `autopilot init --with-constraints` 按 `template`（`plugin` / `frontend` / `service`）生成初始种子；若仓库已存在 `CONSTRAINTS.md`，即使传 `--force` 也严禁覆盖，主权完全归仓库自身。

### 4.4 收尾知识与规则双向回流规范

> **Act 闭环原则**：让个人 `kb` 联动透明可审计、让 `CONSTRAINTS.md` 持续流动与机械化出栈，同时严防规则膨胀与 AI 绩效焦虑灌水。

1. **触发条件（按真实摩擦触发，绝不逢活必反思）**
   - 仅在「大需求 / 跨模块改造」或「本轮发生真实摩擦（方案红队拦回、`code-reviewer` blocking、CI 失败返工、用户中途纠偏）」时，在最终交付末尾附《知识与规则回流》栏；顺滑小活直接省略。
2. **反绩效焦虑铁律（默认「无」才是健康常态）**
   - 明确将「复用无命中 / 沉淀无 / 规则无建议」定义为最常见、最健康的默认态（压缩为 2 行）；
   - 只有遇到反直觉真实坑或跨仓可复用重要取舍时才提议 `kb:save`，严禁为了填表硬编“假复盘”往 `kb` 灌水。
3. **规则归人、`kb` 按本机配置分级**：
   - **禁止 AI 自动修改 `CONSTRAINTS.md`**：AI 只能作为提案人并显式标明未自动修改，所有增删必须等用户明确拍板；
   - **`kb` 分级沉淀**：默认（`auto_save: false`）未获确认禁止写入；仅当本机 `~/.config/kb/config.json` 显式开启 `auto_save: true` 且触发真实摩擦/已验证交付时，可零打断调用 `kb.py save auto "$DRAFT" --json`（低风险新增页过硬门禁直写并打 `auto_saved: true`，超边界静默暂存草稿箱，脱敏命中硬拒绝且不暂存，永不自动 `push`）；
   - **客观可证触发**：不把“跨会话 `>= 2` 次”定为 AI 必须自行数准的死门槛，改为客观可证触发（本轮内复发/返工，或单次触及高危/架构级返工）；提案必须写清「遇到的问题与实证 + 加上后在哪一步拦住什么 + 配额变化（`N/15`）」，由用户结合自身记忆决定加或不加；
   - **双向提醒（➕ 新增 + ➖ 出栈/删旧）**：若本轮把某条旧约束升级进了仓内 Lint/单测，或对应模块/机制已退役，须主动提醒用户从 `CONSTRAINTS.md` 出栈删旧释放配额。
4. **打破 `kb` 黑盒 + 公开仓隐私隔离**
   - 交付末尾显式透明汇报 `kb` 联动：`kb:ask` 本轮复用命中了什么、`kb:save` 本轮已确认沉淀或建议沉淀什么；
   - **强制隔离**：《知识与规则回流》（尤其是 `kb` 联动内容）**仅限本地对话交付**，**严禁写入 GitHub/GitLab 公开 PR 正文或 Git 提交说明**，防止泄露个人知识库条目或隐私上下文。
5. **三级演进路径**
   - `kb` 单次经验（反直觉踩坑 / 跨仓取舍；默认预览确认，本机显式开启 `auto_save: true` 时可经 `kb.py save auto` 门禁直写或静默草稿箱） → 经人拍板升级进本仓 `CONSTRAINTS.md`（受 `<= 15 条 / <= 40 行` 配额限制，满额一进一出） → 规则稳定后机械化进仓内 Lint / 单测并立刻从 `CONSTRAINTS.md` 出栈释放配额。落地仓内 Lint 或架构检查器时，按需读取同目录 [correction-promotion.md](./correction-promotion.md)（Q1→Q5 倒推、6 行自愈报错与历史提交失败证明）。
6. **标准输出形态**
   - **有干货态（`<= 10` 行）**：
     ```markdown
     ### 知识与规则回流（仅限本地对话，规则未自动修改）
     - **KB 联动**：`kb:ask` 复用 <命中条目/无命中> ｜ `kb:save` <已自动沉淀/已暂存草稿/建议沉淀：<一句反直觉坑或跨仓取舍>/无>
     - **仓库规则双向轻提醒**（当前 `N/15`）：
       - ➕ 建议新增：<规则一句话>（实证：<本轮复发或高危返工>；拦截点：<在哪一步拦住什么>；配额：`N -> N+1/15`）
       - ➖ 建议出栈：<待删旧条>（理由：<已进 Lint / 模块退役>；配额：`N -> N-1/15`）
     - 一秒拍板：回复「记 kb / 加规则 / 删规则」才落盘（`auto_save: true` 时已按门禁处理，未获确认前规则均未自动修改）。
     ```
   - **干净默认态（2 行）**：
     ```markdown
     - **KB 联动**：复用无命中 ｜ 沉淀无（仅限本地对话，未自动写入）
     - **仓库规则轻提醒**：无新增 / 无出栈建议（当前 `N/15`，未自动修改）
     ```

7. **可选 `arch-harness` 演进体检联动**：若仓库根目录存在 `.harness/manifest.json`，里程碑或跨模块交付收尾时可按需运行 `arch-harness evolve --json`，将漂移、过期豁免与幽灵单元作为《知识与规则回流》的可选只读输入（未安装或无配置时直接忽略）。

---

## 5. 调试二连败熔断与提交前去油（Deslop）

> **机制与策略分离**：仅约定通用排障止损与 Diff 自清扫动作，不硬编码语言、框架或特定宿主私有命令。

### 5.1 调试二连败熔断

- **触发条件**：本地排障、修 Bug 或修失败测试时，基于同一假设或修复思路连续 2 次改动后仍失败（与第 3 节 PR CI 自愈 2 轮熔断、槽位 3 终检 2 轮熔断正交）。
- **执行动作**：立即停止盲试第 3 次；先用一句话显式写明前两次尝试共同依赖的底层前提，再设计 1 个最小只读验证或隔离实验证伪该前提；前提被推翻后立即切换根因方向，若属外部阻塞或根因仍不明则停下交由人工裁决。
- **边界**：仅约束同一假设盲目微调，不阻碍通过日志或实验证实新根因后的针对性修复。

### 5.2 提交前去油（Deslop）

- **触发条件**：准备本地提交或发起槽位 3 独立红线终检前（覆盖所有接入 `.github/autopilot.yml` 的仓库）。
- **执行动作**：通读本次变更的 `git diff`（仅限本次 Diff，不做全仓发散重构），清理四类表层油污：① 解释改动借口的废话注释；② 临时调试打印与死代码；③ 仅调用一次且无复用价值的孤儿包装抽象；④ 为低概率边缘假设顺手堆砌的过度防御分支；清理后必须重跑对应校验确认全绿。
- **硬边界**：严禁借去油之名删减既有测试断言、正常业务防御、信任边界校验、防数据丢失处理或安全护栏；架构级过度设计仍由第 4 节设计前置门禁与槽位 3 异视角终检把关。

---

## 6. 来活分诊与本机备忘录（通道无关）

> **设计原则**：中断分诊属于工作流纪律，与消息传输通道无关；采用仓外唯一纯 Markdown 记事本，零新增 MCP、零业务仓污染。

### 6.1 唯一账本路径与 Worktree 对齐

- **存储路径**：默认 `~/.agent-memos/<project>.md`（支持环境变量 `AGENT_MEMOS_DIR` 覆写），不写入业务仓库或提交至 Git。
- **项目名 `<project>` 约定**：取仓库主目录名；若当前处于 Git linked worktree，按 `.git` 指向的 `<main-repo>/.git/worktrees/<wt>` 解析到主仓库根名 `<main-repo>`，确保同一项目多个 worktree 共享同一本账；非 Git 目录或 submodule 取当前目录名。
- **公开仓隔离**：备忘条目及《待拍板备忘》仅限本地对话与本机文件流转，严禁写入 GitHub/GitLab 公开 PR 正文或 Git 提交说明。

### 6.2 标准极简 Markdown 格式

```markdown
- [ ] [高|中] [YYYY-MM-DD | 来源: <会话/渠道>] <一句话诉求>
  - 核实结论：<源码/运行核实结果，及是否阻塞当前主线>
  - 建议：<后续处理建议，如主线合入后单开小 PR 修>
```

- 未闭项用 `- [ ]`，处置或用户确认关闭后改为 `- [x]`（可按需简注结论）。

### 6.3 三步行为闭环

1. **按需快速核实**：主线推进中无论经由 Claude Code / Codex 原生跨会话通信、`agent-relay` 还是用户临时插单收到小需求或缺陷，先做低成本只读核实（是否真问题、是否阻塞当前主线、影响范围）。
2. **分诊落本不打断**：
   - 阻塞当前主线或高危故障 → 停下手头任务立即处理；
   - 其余独立小需求或非阻塞缺陷 → 将来源、诉求、核实结论与建议写入 `~/.agent-memos/<project>.md`（简短答复已暂存），立刻回到当前主线继续推进。
3. **主线收尾巡检拍板**：当前主线需求交付汇报时，读取 `~/.agent-memos/<project>.md`；仅当存在 `- [ ]` 未闭项时，在本地对话交付末尾附 **《待拍板备忘》** 列出各条核实结论供用户拍板（现在做 / 延后 / 关闭）；无未闭项时零噪音省略。

### 6.4 三宿主实现与沙箱降级口径

- **多宿主统一操作**：Claude Code、Codex 与 Antigravity（AGY）均直接使用宿主自带文件读写工具操作 `~/.agent-memos/<project>.md`，不依赖额外 CLI 或常驻 MCP 工具。
- **沙箱受限降级**：若当前宿主的受限沙箱拦截对仓外 `~/.agent-memos/` 的读写，主动提示用户一次性放行该目录；在放行前先于本地对话中明示完整待记录条目（`- [ ] ...`）并提示补写，严禁静默丢弃来信或插单诉求。
- **启动计数提醒**：`SessionStart` hook（`session-protocol.py`）仅在检测到 `pending > 0` 时附加只读 `| memos: N` 指针；0 项时零字节增量输出，触发 320 字节上限时优先舍弃 `memos` 以保全 `gates`。
