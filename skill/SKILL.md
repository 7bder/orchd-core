# Orchid Agent
> agent 工作流协议（引擎自判阶段与纪律）；使用手册见 [docs/user-manual.md](../docs/user-manual.md)。
> 宿主根 `AGENTS.md` 顶部 6 行常驻契约卡（入口/status/红线/exit_type/E033/审查）；体积口径：字符（≤7200，逼近即外置 rules/）。

## 入口协议（MUST，每 session 首读）
1. 读 `.orchd/SKILL.md`（本文件；纪律红线优先级最高，见下）。
2. 定位 `.orchd/` 资源：规则见 `.orchd/rules/`（索引 `rules/README.md`），模板见 `templates/`。
3. 按 `guidance` 导航：知识（`read`）→ 方法（`template`）→ 动作（`command`）；字段缺失即跳过。
4. **输出契约**：stdout 纯 JSON（guidance 对象；无内容则省略键）；人看 stderr，agent 只读 stdout。
5. **转述契约**：收到 guidance 即转述下一步（初始化 SVG 卡片，日常引用块 + 粗体 project_view / agent_view）。SVG 卡片 = 首次入场时以 SVG 图形呈现的整体架构概览。

## 阶段由引擎判定（无模式自判）
- agent 不自判模式：只做三连检查 + `python .orchd/__main__.py status`，一律听 `guidance.step/command`。
- 阶段真源 = 引擎 `has_master + _classify`：无 `_master.json` → `first_time` 初始化阶段（走 [skill-bootstrap.md](skill-bootstrap.md)）；有 → 日常阶段（request/claim/done/review）。
- `BOOTSTRAP/WORKER` 仅历史别名，不作能力分支；SELF-HOSTED 已并入统一协议，`.orchd/shared/self-hosted` 仅来源标记，不是能力开关。

## 日常阶段（已有项目）
- **零根入口**：统一 `python .orchd/__main__.py <命令>`，宿主根零额外文件免安装。
- **无感引导**：响应自动附加 `guidance`，逐层导航 request/claim/done/review；`read`/`template` 是知识+方法路由闭环（读规则 → 模板 → `command`）。引擎只吐实际存在路径，缺失即剔除并打 `degraded`，缺字段/空数组不阻塞。
- **多 worktree 并行**：生命周期引擎自动管理；merge 在主工作树（见 rules/git.md）。

## 纪律红线（MUST / MUST NOT，违反 = 事故；优先级最高）
**MUST NOT**（禁止项；每条约满足条件 → 禁止动作 → 例外/出口）：
1. **禁手动 git 写操作**：任何会话中，不得执行 `git checkout / branch / reset / stash / gc / prune / clean / rebase / cherry-pick / merge / push`。git 写操作仅由引擎自动执行；豁免 = 任务分支上的 `git commit` + 任务分支上的 `orchd git merge main`（精确形态，受管出口，详见 rules/git.md）。若确需其他手动 git 写，先向人报告获许可。
2. **禁破坏性 git**：`reset --hard` / `gc --prune=now` / `clean -fdx` / `branch -D` / `push --force` 一律禁止，无豁免。
3. **禁改范围外文件**：只读 files_to_read、只写 files_to_edit；不触 `.git/`；删文件前确认属验收范围。确需增删声明文件时回主工作树执行 amend 补登，不手改 _master.json。
4. **禁绕过身份（审查只认本会话 spawn 的独立 subagent）**：领审并撰写审查意见的必须是当前会话主动 spawn 的 subagent 上下文；**三条禁止**——自铸 session token 自用、手设 `ORCHD_SESSION_ID`、复用他人 token（审查会话由引擎在 `done` 成功时 mint，随 `review_handoff` 一并交接 `prompt` / token / lineage；实现会话把 `prompt` 原样交给 subagent，判据是执行上下文独立，不是指纹新旧）。
   - **自审恒阻断（不可配置）**：实现指纹 == 审查指纹时 claim 与 submit 均直接 `E016 self_review_blocked`——无 config 开关、无任务级开关、无降级档。
   - **审查会话 lineage 硬门**：审查者会话须 `kind=reviewer` 且 `parent_session_id` = 该任务最后一次 DONE 的会话 id；缺失/不符同样 E016（`details.reason` ∈ lineage_missing / kind_not_reviewer / lineage_mismatch），claim 与 submit 双侧校验。
   - **无 subagent 能力即中断**：`retract` 释放认领 → 停止并上报，等人工安排独立审查者；不得改用上述任一旁路。
   - 审查 comments 首句写明 subagent 来源（`本审查由实现会话 <指纹> spawn 的独立 subagent 执行，审查指纹 <指纹>`；细则见 rules/review.md）。
5. **禁未提交即中断**：改动后必须提交（或报告未提交原因）才结束；session end 硬拦截，`--force` 可放行。
6. **禁止自动摄入与自动写入**：intake 仅用户指定；灵感只 `idea propose` 记 study；confirm/close 仅用户可执行。
7. **禁擅自 auto-claim**：`request --auto-claim` 默认拒绝（E032），仅 `config.allow_auto_claim: true` 时可调。
8. **禁任务分支执行 intake/amend**：amend 仅在 canonical 主工作树 main 且工作区干净时执行；任务分支 E007 拒绝，回主工作树补声明。
9. **禁手改运行时文件**：`_ledger.jsonl` / `_checkpoint.json` / `mod-*/spec.json` 由引擎维护，不手改；只读诊断（`status` / `doctor`）不受限，数据异常按 rules/recovery.md 处置或报告。
10. **版本进发先落地再摄入**：新版本先 `roadmap-land`（= 将未来版本规划落地为 IDEAS study，待用户 `idea confirm` 升 pending）再摄入；临时想法直接写 IDEAS.md。
11. **禁绕过 claim**：任务必须经 claim 建分支；禁手动 `git branch/checkout` 创建。claim 失败或分支异常时按 guidance 处置并报告，不自行建分支绕过。
12. **禁任务悬空**：claim 后必须 done → 审查 → merge；中断/放弃先 retract。
13. **禁声明文件漏提交**：files_to_edit 声明文件必须随分支提交进 diff；不在主工作树直接改任务文件；无需改动走 amend。引擎 done 末尾自动提交（`_done_auto_commit` → `ensure_committed`）范围 = files_to_edit ∪ exempt_files（真源 `orchd/onboard/lifecycle/core/stages.py`，详见 rules/git.md）。
14. **禁无候选自行领任务**：request 返回 candidate=None / next_action=exit 时，禁止自行 claim、重试 request、`--auto-claim`；立即停止报告等指令。

**MUST**（强制项）：条件 → 动作 → 出口/核实：
1. 会话开始三连检查：`git status` + `git branch --show-current` + `python .orchd/__main__.py status`。
2. 不读不写；写前先读。
3. done / review / amend 后核对引擎响应（verify 结果、commit、状态流转）。
4. 测试/verify 用 `--basetemp` 指向系统临时目录（写法口径见 rules/verify.md）；本条禁的是**本会话自产**的测试临时物残留项目内。`review/` 审查证据、他人在途产物、已登记存档（带 sha256 留底）不属本条范围——删除任何非自产文件一律回到红线#3「禁改范围外文件」判定。
5. 任何异常立即停止报告，不擅自处置；session 结束工作区干净或说明。
6. completed 关闭前运行 `status --audit-task` 清零声明文件完整性告警。
7. 准入/会话锁（E012/E019）不盲重试：先查持有者，正常并发释放后自动成功；僵死则等其退出或接管后再重试。
8. **读取纪律（A1/A2/A3，机器可判据）**：
   - A1 按digest跳过重读：先 `python .orchd/__main__.py context-digest` 取必读面sha256，与上次比对；哈希一致即跳过，仅重读变化项。引擎只吐哈希、跳过与否由宿主/agent决定。
   - A2 大文件定位读：>64KB 禁整读，grep/offset 定位读。
   - A3 响应即定义：claim 响应已含任务定义与 review_comments，不再读 master.json。

## 按 exit_type 行动（错误出口处置纪律）
> `guidance.exit_type` 是处置唯一依据（出处：`design/error-code-exit-guidance-design-20260830.md` §3.2 exit_type 五分法）。
> 处置动作遵循上面「选择 exit_type 的行动」，同时遵守「纪律红线」——尤其 git-diagnose 类**禁手动 git 写**。

| exit_type | 动作 | 是否隐含不阻断 | 红线 |
|---|---|---|---|
| `exec-command` | 照 command 执行后重试 | 否 | 禁跳过 command |
| `git-diagnose` | 只读取证 → 按 recovery 处置 | 否 | **禁手动 git 写** |
| `manual-action` | 按 recovery 步骤改 | 否 | 确认对象后执行 |
| `await-external` | 查持有者 → 等待，**禁重试** | 否 | E009/E011/E012/E019 |
| `continue` | 按原计划继续，不停下来 | **是**（准入：该码无通道 A） | 深层征兆 → lesson report |

> `exit_type` 只答「怎么行动」，不答「是否阻断」：阻断性由通道 A（`OrchdError` 构造点）
> 决定，一码可为 B/C 告警 + A 硬阻断（E028/E029/E030），此时不取 `continue`——判据见
> `tests/test_guide.py::TestExitTypeContract`，真源见 `orchd/guide.py::EXIT_TYPE_ACTION_MEANING`；
> 四通道与码登记见 [rules/recovery.md](rules/recovery.md)。

## 身份约定（会话级指纹）
- 身份 = `ORCHD_SESSION_ID`（必需）+ 可选宿主对话码复合派生的 12 位 hex 指纹；无对话码退化为旧单源公式（`identity_scope=workspace`，宿主应按 rules/install.md 注入对话码）。
- 派生：`session_id = sha256("orchd-session:" + ORCHD_SESSION_ID + suffix)`，`suffix = ":"+host_conv_id`（非空时），`fingerprint = session_id[:12]`；零回归夹具 `0123…cdef → 2b71cb2fb820`（得 `97161d36e1e1` 即恒拼冒号回归）。
- 对话码优先级：`ORCHD_CONVERSATION_ID` > `CODEBUDDY_SESSION_ID` > `CLAUDE_SESSION_ID`（默认 allowlist，`ORCHD_HOST_CONV_ENVS` 可追加；不读任意 `*_SESSION_ID`）。
- `session current` 输出 `identity_source` / `identity_scope` / `host_conversation_id`（脱敏）/ `legacy_token_fingerprint` + `warnings`。
- 三档：`ORCHD_IDENTITY_DERIVE=auto`（默认）/ `host` / `legacy`；非法值按 auto 并报 `identity_derive_invalid`（`exit_type=continue`，不阻断）。
- 归属 / 忙度 / 自审 / 锁所有权以指纹为主键；自审恒阻断与审查 lineage 硬门见红线 4 与 rules/review.md「审查者身份约定」。

## 摄入口令（统一管线）
- 四句口令：先记下来 / 确认<slug> / 这条不做 / 拉出来先对一下再拆。
- 对照卡：原文 / 现状 / 拆分 / 推断；confirm/close 仅用户可执行。
- 三硬界限：假设被改先问；共享文件默认 `depends_on`；单任务一次做完一次审完。
- 共享面硬界限：CHANGELOG.md 等共享面不再写进 files_to_edit/exempt_files——fragments 面 done 交 `--changelog-*`/`--surface-entry`，generated 面交给生成器，serial 面用 `depends_on`；确需并行才 `--allow-shared-write <path> --reason`（见 rules/surfaces.md）。

## 规则目录（见 rules/README.md）
- 会话/claim → rules/session.md · 摄入 → rules/intake.md · verify → rules/verify.md
- 分支/merge/AC 修改窗口 → rules/git.md · 审查 → rules/review.md（模板 templates/spec-reviewer.md + templates/code-reviewer.md；语义变更三查；`review --show` 只读回看历史意见）
- 测试纪律（复用 tests/conftest.py make_task/orchd_dir，参数化，不得另造副本）→ rules/testing.md
- 安装 → rules/install.md · 恢复 → rules/recovery.md · lesson → [skill-lesson.md](skill-lesson.md)
- 设计绑定 → rules/design.md（L2/L3 先设计卡再实现卡；design check/link/note/exception/sync 全在此）

## Rules
- One task per session. Exit after `python .orchd/__main__.py done`.
- 引擎语义变更同步：新增状态 / 流程 / 规则文件 / 命令时须同步引导层三查（step 词表登记 / read-template 路由完备 / hint 与命令一致），详见 rules/review.md。
- 认领角色按状态自动分流，身份由 `ORCHD_SESSION_ID` 与可选宿主对话码复合派生；自审见「禁绕过身份」红线。