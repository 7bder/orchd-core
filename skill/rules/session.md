---
guide:
  lesson_review: 2
  check_status: 1
  rework_first: 2
  request_impl: 1
  done: 3
  claimed_impl: 1
  changes_requested: 2
  warning_unmapped: 1
  handoff: 1
  takeover: 1
  show_resume: 2
  session_adopt: 2
  agents_card_update: 1
---
# Session 规则（状态检查 / 接管 / 优先级 / claim 细节）

> TL;DR: ① session 开始三连检查（git status + branch + status）② 有在握任务回 task 分支继续，无则 main 且工作区干净 ③ 优先级：清审查积压→领实现→三者皆空即停不重试（**自动执行时"清审查"为硬默认：先做完审查闭环再领实现**）④ claim 两段式需 --confirm，auto-claim 默认禁用 ⑤ 摄入仅用户指定

> 原 .orchd/SKILL.md「Session 开始」「接管中断 agent 任务」「工作优先级」及 WORKER implementer workflow 的 claim 细节，外置自 task-skill-hub-refactor。

## Session 开始：状态检查（必做）
1. `git status` + `git branch --show-current` + `python .orchd/__main__.py status`（均为只读诊断，不写仓库）
2. 有在握实现任务（本 agent ID 的 claimed 任务）→ 回到对应 `task/{task_id}` 分支继续
3. 无在握任务 → 确认处于 main 且工作区干净，再走下面的优先级流程

## 转述载体约定（task-guidance-dual-view-docs，2026-08-19）
- **向用户转述 guidance 的两种载体**（agent 是用户与引擎之间的转述者，不得吞掉引导）：
  - **初始化**（`guidance` 含 `card` 字段，`step=first_time`）：由接入层渲染 **SVG 全貌卡片**（card 的 `title/phase/steps/current/next` 结构化数据驱动），呈现整个初始化路径。
  - **日常**（任意命令的 `guidance`）：用 **Markdown 引用块 + 粗体** 转述两条——`project_view`（项目整体视角：`step/command/hint`）与 `agent_view`（当前 agent 视角，顶层 5 键即其值）；两者相同时只转述一条。
- **转述时机**：① 用户主动问「下一步」；② agent 完成任务后需用户决策下一步时显式提示（不得静默结束）。

## 接管中断 agent 任务（2026-08-08 补充：opencode-1 token 耗尽中断实踩）
- **识别**：`python .orchd/__main__.py status` 存在 claimed 任务，但该 agent 已不可用（session 中断/token 耗尽）；或 ledger 有该任务 CLAIMED 但无 DONE/RETRACT，且无活跃 session（session 锁超 60min watchdog 阈值）
- **标准流程**：
  1. 查 ledger 断点（用 python 替代 grep|tail，跨平台无 POSIX 工具依赖）：`python -c "import pathlib; ls=[l for l in pathlib.Path('.orchd/_ledger.jsonl').read_text(encoding='utf-8').splitlines() if '<task_id>' in l]; print(chr(10).join(ls[-10:]))"`——确认实现进行到哪一步（已提交？已 done？）
  2. **清理僵死锁**：`.orchd/.session.lock` 超 60min → 按 L2 watchdog 语义释放（`python .orchd/__main__.py watchdog --timeout 0` 或 Python 删除）；**僵死 `.git/index.lock` 不要手动删**（红线 3：不触 `.git/`）——引擎在下一次 git 写操作前内建清理（`_clean_stale_index_lock`）；持续阻塞则按异常报告等待处置
  3. **确认实现完整性**：检查 task 分支是否有已提交实现（`git log task/{id}`）；工作区未提交改动若属于该任务 files_to_edit → 提交到 task 分支（不丢实现）
  4. **retract 原 claim**：`python .orchd/__main__.py retract --event <CLAIMED 事件 id> --reason "中断接管"`（身份由引擎自动识别当前会话指纹）。**前提（E034 撤认归属守卫）**：跨 agent 撤认他人 CLAIMED / REVIEW_CLAIMED 时，引擎先解析目标事件的 session runtime 状态——`active`（active=true 且未过 TTL）→ **恒 E034 拒绝**（即使认领已超龄），提示“长实现无引擎写操作不等于僵尸”，应等待其退出或由事件作者撤回；`inactive` / `expired` → 放行；`missing`（runtime 缺失）/ `unknown`（runtime 不可解析）→ 保留年龄兜底：`CLAIMED` 超时阈值 `claim_stale_timeout_s()`（默认 **600s**，`ORCHD_CLAIM_STALE_SECS` 可覆盖）、`REVIEW_CLAIMED` 超时阈值 `review_stale_timeout_s()`（默认 **300s**，`ORCHD_REVIEW_STALE_SECS` 可覆盖），超时才放行，未超时仍 E034。事件作者本人与 admin 恒可撤（admin 无认证属既有缺陷 P2-11）。另注意：`retract` 默认 `disposition=abandon` 触发 **300s 认领冷却**（`_RETRACT_COOLDOWN_S`），冷却期内重新 `claim` 被拒，需加 `--force` 绕过；`disposition=retry` / `handoff` 不触发冷却。
  5. **重新 claim**：`python .orchd/__main__.py claim --task <id> --confirm`（身份由引擎自动识别当前会话指纹；或按用户指示）
  6. **继续**：从 ledger 断点继续（已实现 → done；未完成 → 补实现）
- **禁忌**：不得跳过 retract 直接 done（E007 agent 不匹配）；不得丢弃原 agent 的已提交实现（先确认再接管）

## 双布局（container / flat）
- **container（默认，多 worktree 并行）**：仓库根为容器，**主工作树在 `main/` 子目录**（带 `(main)` 标记），任务 worktree 为容器根的 `task-<id>/` 独立目录；账本运行时在 `<容器>/.orchd-runtime/`（可 `ORCHD_HOME` 重定向）。**agent 只在任务 worktree 内工作，绝不触碰 main**——merge 由引擎在主工作树执行。
- **flat（单 worktree）**：无 `main/` 子目录，工作树即仓库根；账本运行时在 `.orchd/`。任务认领 / done / review 行为与 container 完全一致（零回归）。
- **定位主工作树**：`git worktree list` 中带 `(main)` 标记的路径；container 布局可从任务 worktree 路径上溯到项目根下的 `main/` 目录，flat 布局主工作树即仓库根本身、无需上溯（见 rules/git.md「持任务 amend 补登」三步流程）。

## 工作优先级（按序找活，做完一件再做下一件）
1. **清审查积压**：`python .orchd/__main__.py status` 存在 in_review 且审查未被认领 → 以当前会话指纹领取
2. **领实现任务**：`python .orchd/__main__.py request` → 人工确认 → `python .orchd/__main__.py claim`
3. 三者皆空 → **立即停止并报告**，不自行重试 `request`、不自行 `claim`、不 `--auto-claim`；等待用户下一条指令（引擎分配为准，无候选即停）
- **等审查结论用阻塞等待，不要轮询**：任务 done 后等 reviewer 出结论时，用 `python .orchd/__main__.py status <id> --wait --timeout 180`（引擎内按账本事件阻塞，返回 `wait` 子对象：`changed` / `timed_out` / `waited_s` / `trigger`）；**超时是正常返回**，原命令再调一次即可。不要以固定间隔反复 `status` + 宿主的 Wait 工具——那会触发宿主的同参工具 stuck-loop 兜底，且结论延迟完全取决于宿主的轮询节奏。`status --text` 与 done/review 返回的 `next_action` 已携带该命令（宿主侧自动继承），无需手工拼 id。
- **自动执行时"清审查"为硬默认（2026-09-20 用户裁定）**：无人值守 / 连续自动跑圈时，池内凡有**可领审查**（in_review 且审查未被认领），**必须先走完审查闭环（claim review → `review` 提交结论 → 尚有 code 阶段则继续到 merged）再领实现**——"清审查"= **做完**，不是只认领；不得把优先级 1 当成一句可跳过的提示。
- **禁止以点名 claim 绕过审查优先**：池内存在可领审查时，**不得用 `claim --task <pending-id>` 摘实现任务**——`request` 有 `review_first` 闸门（`candidate: null` + `next_action: "review_first"` + `blocked_by: "review_priority"`），而 `claim --task` 只按该任务自身状态分流（pending → 实现认领）、**不查全局审查积压**，点名即绕过（2026-09-20 实测：3 个 in_review 因此积压数小时未被领，`request` 早已给出 review_first 而从未被触发）。仅当审查**确实无人可领**（任务 `reviewers` 名单不含本指纹 / 已被他指纹认领 / 本会话 E011 busy）时，才落到优先级 2。
- **包内豁免（2026-11-10 修订 2026-09-20 裁定）**：同 source 多卡任务包存在**可领的下一张**时，实现优先于清审查——`request` 不返回 `review_first`，而是返回包内实现候选并以 `review_deferred`（`reason: "package_priority"`，含 `count` / `task_ids`）留痕；无此类候选时仍按上述审查优先硬默认执行。判据真源 `orchd/packages.py::claimable_package_card`（状态层面：pending + 无在手兄弟 + 依赖已满足）。
- **摄入（intake）为手动触发**：仅在用户明确指定处理某条/某批 pending 时执行摄入协议 v2（见 rules/intake.md）；**agent 不得主动摄入 IDEAS.md 的 pending 条目**（2026-08-05 用户裁定：摄入需主动指定，不作为领取任务处理）

## 在途冲突与候选可见性（2026-09-12）

- **`conflict_with` 可能含"在途"条目**（`source=inflight`，含 `files` / `other_status` / `policy`）：
  在途 = 分支有未落 main 的改动（done / in_review / force-status 悬空态），**真源是 git 事实**，与状态字段无关。
- **`config.conflict_policy` 缺省 `warn`**：warn 下在途重叠**仅提示 + 降权排序，不阻断领取**——收到
  `file_conflict_inflight` 警告时**不得据此跳过 `claim --confirm` 确认闸门**，也不得自行串行化或放弃候选；
  改 `serialize` / `block` 后候选才会被硬排除（此时该候选不出现在可领取集合，按"request 无候选即停止"处理）。
  `claimed` 任务的硬排除与 policy 无关。
- **冲突文件清单以引擎返回的真实路径为准**（真源 = git 未合并路径）。若见到 `tree.` / `HEAD.` / `main.`
  之类路径，那是旧 `CONFLICT` 行末词启发式的产物（已降级为诊断 fallback），**立即停止并按异常报告**，
  不要按该路径执行 git 操作。

## claim 细节（claim 两段式 / 共享上下文 / 失败处理 / 审查冻结）
- **确认闸门（task-claim-confirm-gate，2026-08-14）**：无 `--confirm` 时 claim 仅输出预览（`confirm_required: true` + 任务基本信息 / 当前状态 / git 状况 / 将执行动作 / 预期校验），**不写事件、不建分支**——防误领/误执行；核对无误后加 `--confirm` 真正执行（写 CLAIMED 事件 + 建分支）。
- **auto-claim 默认禁用（2026-08-16）**：`request --auto-claim` 无人值守自动认领**默认拒绝**（E032 `auto_claim_disabled`），仅当 `_master.json` 顶层 `config.allow_auto_claim` 显式为 `true`（用户明确授权）时 agent 才可调用。agent **不得**擅自用 `--auto-claim` 连续领任务绕过人工确认。
- **共享上下文按需（1.1，2026-08-07）**：claim 默认不附加 shared 上下文——仅高风险领域任务（mod-core 或 files_to_edit 含 orchd/ 引擎文件 / .orchd/_master.json）自动附 conventions.md；architecture.md 仅任务 files_to_read 显式引用时提供。需要完整上下文时显式 `--with-context` 附加全部。
- **返工增量读（A5，2026-09-13，读取纪律）**：rework（被 CHANGES_REQUESTED 打回）后重领实现时，**优先消费 claim 响应已附带的 `review_comments` 与变更文件（git diff），不重读全部 `files_to_read`**——claim 响应已含上轮审查意见与实现基线，重读全文既耗时又偏离返工焦点；仅在 `review_comments` / `previous_changes` 缺失或需确认具体上下文时，才按 `files_to_read` 定向补读。**存根不是证据替代品（task-review-context-compression）**：`review_comments` 中 `[R…]` 开头的是历史轮存根（轮序 / 时间 / 类型 / verdict / 完整 `event_id` / `chars` + 一句话结论），最后一项才是最新一轮原文；需要历史证据时用 `review --show --task <id> --event <event_id>` 回读原文，不得仅凭存根结论下判定。
- **失败处理**：claim 失败 CLI exits non-zero with `{"error": {code: E008-E011, ...}}`；**停止并报告失败原因，不自行重试**（不把 task id 加 `--exclude` 后回 request 重试——引擎分配为准，无候选/失败即停，等待用户下一条指令）。
- **审查期实现者冻结（R1-b，2026-08-07）**：任务进入 review（REVIEW_CLAIMED）后，任务分支上的 commit 被 L3 hook 拒绝（E017）——审查基线保护；需补提交时先让 reviewer retract 审查。
- **`claim --type` 取值域**（task-session-start-token-handoff）：审查认领时 `--type` 实际取值为 `spec` / `code`（**不含 `review`**）。`spec` = 规格审查阶段（验收标准/边界/设计），`code` = 代码审查阶段（实现质量/测试/越界），`unified` 单阶段模式下**省略** `--type`（guide.py 生成 `claim --task X --type {phase}` 时 phase 取自任务 `review_phase` 字段；unified 分支不附加该参数，与 `_review_step_guidance` 口径一致）。实现任务认领不传 `--type`（默认识别为实现）。
- **增量文件由 done 自动提交（task-delta-integrity，2026-11-17）**：`.orchd/shared/deps.d/<task>.json`、`.orchd/shared/census.d/<task>.json` 这类**增量目录**文件的写权限来自 `surfaces.engine_managed_writes` 的目录前缀放行，**不要求声明进 files_to_edit**（pre-commit 与 done 自动提交两条路径同口径）。但增量只有进入任务分支提交，merge 点 materialize 才能折叠进快照（它只读主工作树的增量目录）。故 done 的自动提交范围已自动并入「本任务 id 的增量文件」（派生单一真源 = `orchd/surfaces.py::task_delta_files`，响应 `commit.delta_committed` 可见）。实现者**不要**手改 `deps.json`/`census` 基线，也无需为增量单独 `git add`；若写的是别人的 `<other-task>.json` 则不会被并入（只认本任务 id）。**deps 片段 schema 见 `rules/surfaces.md` §2.2**（六键模板可复制；片段写坏时 E007 会归因到该片段并回带 `template`）。

## 身份约定（会话级指纹）

agent 会话用**会话级指纹**作为身份 id：12 位 hex（SHA-256 短哈希，如 `a1b2c3d4e5f6`），由宿主注入的每对话唯一会话标识派生（`orchd.ledger.resolve_agent_id`）。

- **会话生命周期**：`orchd session start [--agent NAME]` 生成唯一 `session_id` 与 `session_token`，写入 `.orchd-runtime/sessions/<session_id>.json`；宿主把 `session_token` 注入 `ORCHD_SESSION_ID`，该会话内所有命令恒同身份。`session current` 查看当前会话；`session end` 结束会话并释放会话锁（flock 活性锁，进程异常退出后引擎自动清理，无需手工清锁）。
- **宿主接入**：TRAE 旧接入把 `ICUBE_CODEMAIN_SESSION`（项目级会话码，非会话级 session_token）直搬到 `ORCHD_SESSION_ID`，该值没有对应 `sessions/<session_id>.json`，只能跑只读命令；codex / opencode / workbuddy 等接入层须在会话启动时调用 `orchd session start`，把返回的 session_token 写入 `ORCHD_SESSION_ID`（写命令必需）。**审查会话例外**：审查 subagent 不适用本条——其会话身份由引擎在 `done` 成功时 mint 并随 `review_handoff` 交接，宿主只把 `prompt` 原样转交。
- **`.agent_id` 已废除**：引擎不再读写该文件，未注入 `ORCHD_SESSION_ID` 时不生成、不借用、不落盘任何身份（写命令拒绝并提示先 `session start`；只读命令可匿名运行）。存量历史 `.agent_id` 文件不再参与身份判定。
- **写命令 runtime 硬校验（task-feedback-session-runtime-gate；task-feedback-amend-runtime-gate 起含 amend）**：`claim` / `done` / `review` / `retract` / `force-status` / `lessons` 写与 `amend`（含 `--register`、裸 amend、`--task` 补登）共用同一谓词——`sessions/<session_id>.json` 必须存在、`active`、未过 TTL；缺失 / 停用 / 过期分别返回 E033 `session_not_found` / `session_inactive` / `session_expired`。只注入 `ORCHD_SESSION_ID` 而不 `session start` 的旧接入会被拒绝；只读 `status` / `request` / `validate` 不受影响。
- **会话级判定**：归属 / 忙度 / 自审 / 锁所有权均以 `session_id` 为主键；同 agent 不同 session 视为不同身份，可并行领取不同任务。
- **指纹生命周期**：同一对话内指纹与 `session_id` 永不变；不同对话（不同 `ORCHD_SESSION_ID` / 不同 session runtime）返回不同指纹。异指纹只是 `E016` 的**下限**，不构成领审资格——审查资格由「执行上下文是否为本会话主动 spawn 的独立 subagent」决定；实现会话给自己刚做的实现走「身份切换旁路」领审属三条禁止（见 rules/review.md「审查者身份约定」）。
- **宿主注入契约**：`ORCHD_SESSION_ID` 的**唯一合法来源**是 `session start` 返回的 `session_token`——宿主接入层在每个**实现/宿主对话**启动时调用一次 `session start`，把返回的 token 注入该对话后续的所有命令；引擎据此确定性派生 `session_id`/指纹。**审查会话例外**：审查 subagent 的身份来自 `done` 响应的 `review_handoff.session_token`，宿主不另建会话身份、不重复启动。**不存在「宿主自行编造会话级标识」的旁路**：自造值、项目级/工作区级值没有对应的 `sessions/<session_id>.json`，写命令一律 E033（`session_not_found`；`session_identity_missing` / `session_inactive` / `session_expired` 同理）；复用他人有效 token 属三条禁止的策略违规（身份切换旁路），由 lineage/E016 与审计处置，**不是** E033。因此「会话级注入粒度」由 token 天然保证（每次 `session start` 唯一），判定标准不变：同一对话命令得到同一指纹，不同并行对话即使位于同一项目/工作区也必须得到不同指纹。
- **宿主违约后果**：多个对话共享项目级指纹时，引擎会把并行工作误判为同一身份，造成任务归属混淆、E011 单任务忙度冲突、E016 自审纠缠。发现同指纹并行时应先核对宿主注入粒度，并在接入层调用 `session start` 取 token 后注入，不得通过伪造 agent ID 绕过身份校验。
- **E021 豁免**：12 位 hex 形态的 agent_id 视为自动化会话身份，不与人名 `git user.name` 硬比对，`claim` / `done` / `review` 不触发 E021 `identity_mismatch` warning。
- **指纹 vs 具名身份**：宿主受管自动化会话用指纹作身份锚定；具名 agent 身份（如 `marvis-1`、`workbuddy-1`）用于人工可追溯场景。

### 复合身份（A 方案，task-identity-composite-derive）

- 公式：`session_id = sha256("orchd-session:" + ORCHD_SESSION_ID + suffix)`，`suffix = (":" + host_conv_id) if host_conv_id else ""`，`fingerprint = session_id[:12]`。`host_conv_id` 为空时逐字节等于旧单源公式（零回归）；非空时同一 `ORCHD_SESSION_ID` 在不同对话得到不同指纹。
- 来源链：S0 `ORCHD_SESSION_ID`（必需；缺失即无身份，即使有对话码也不造身份）；S1 宿主对话码 allowlist（默认 `CODEBUDDY_SESSION_ID` → `CLAUDE_SESSION_ID`，首个非空）；S2 `ORCHD_CONVERSATION_ID`（显式最高优先）。`ORCHD_HOST_CONV_ENVS`（逗号分隔）只做运行时追加，不改默认清单；引擎不读任意 `*_SESSION_ID`。
- runtime 四字段：`identity_source` ∈ explicit / explicit+host / explicit+override；`identity_scope` ∈ conversation / workspace；`host_conversation_id` 脱敏「前 8 位…（长度）」；`legacy_token_fingerprint` = 旧单源 sha256 前缀（迁移对账）。审计事件只追加 `identity_source` / `identity_scope` / `legacy_token_fingerprint` 三个**可选**键，历史事件零迁移。
- 三档模式：`ORCHD_IDENTITY_DERIVE=auto`（默认）/ `host`（对话码优先，`identity_source=explicit+override`）/ `legacy`（强制旧公式、回滚通道）；非法值按 auto 继续并在 `session current` 报 `identity_derive_invalid` 告警（不阻断）。
- `identity_scope=workspace`（宿主未提供每对话码）时 `session current` 输出 `identity_scope_unscoped` 告警（不阻断）处置三出口：① 注入 `ORCHD_CONVERSATION_ID` 或让宿主提供每对话码（`CODEBUDDY_SESSION_ID` / `CLAUDE_SESSION_ID`，追加清单见 `ORCHD_HOST_CONV_ENVS`）后重跑 `session current` 确认 `warnings` 为空；② 接受 workspace 级身份（单对话场景可接受）；③ 设 `ORCHD_IDENTITY_DERIVE=legacy` 回滚旧行为。
- E034 存量接管三出口：① `ORCHD_IDENTITY_DERIVE=legacy` 以旧身份重入并自撤（作者自撤不受 E034）；② 等 24h TTL 过期后重入；③ admin `force-status` 回收。升级后首次 `session current` 可能 E033（旧 runtime 不在复合身份名下），按上述出口处置。
- 归属判定：`_owns_task` 以 (claimed_session, claimed_by) 双比；同 token 不同对话是两个 runtime、互不 owning，旧指纹的在途认领不再 owning。

## 会话 TTL 与在握任务（task-e033-ttl-docs；task-session-zombie-ttl-single-source 起 doctor 不再有独立时钟）

- **ledger 会话 TTL（24h）**：`last_seen` 超过 TTL（默认 24h = 1440min，`ORCHD_SESSION_TTL_MIN` 可覆盖）→ 惰性过期为 E033（reason=session_expired），判定即生效、不删文件；`last_seen` 仅写命令续命，只读命令不碰。
- **doctor 僵尸判定（与 ledger 同源，不再是第二套时钟）**：`sessions/*.json` 判死直接复用 `ledger.is_session_expired`（`last_seen` 超 `session_ttl_minutes()`），文件 **mtime 不参与判定**——mtime 只被写命令刷新，长只读阶段（跑全量测试、复核取证）会让活会话的 mtime 老化，是假信号。另有两条活性豁免：① 该 session 正持 `.session*.lock` 的 live flock（flock 由内核托管，强于任何时间戳）；② 存在身份读不出的活锁（他进程持锁）时整轮放弃判定，宁漏清不误删。`active=false`（会话已正常 `end`）视为可回收。**历史缺陷**：doctor 曾自带 1800s（30min）死 TTL 且只看 mtime，与 ledger 的 1440min 相差 48 倍 ⇒ 空闲超 30min 但账本仍判活的会话身份文件被自动清洁真删（`zombie_session` ∈ `_AUTO_CLEAN_TYPES`，真删无备份），随后引擎命令 E033 `session_identity_missing`，而账本里该 session 的 CLAIMED 事件仍在，只能回读账本取回 token 才续上。
- **watchdog 在途判定（60min）**：claimed / in_review 超 60min 无进展即 stuck 上报。
- **在握任务不因 session 过期自动回收**：过期仅报告（`stale_sessions` / `stale_claims`，reason=missing_runtime/inactive/session_expired），默认不释放；需接管时显式 `--takeover`（经 `force-status → pending`），回池后重新 claim。
- **一键取号**：`python .orchd/__main__.py session start` 返回 token，执行其 `inject_action`（PowerShell：`$env:ORCHD_SESSION_ID="<token>"`；bash：`export ORCHD_SESSION_ID="<token>"`）即完成注入；`session current` 复用 token，无需重复 start。
- **读路径顺手卫生**：`status` / `watchdog` 会清理**账本判死**（`last_seen` 超 TTL 或 `active=false`）的 session 文件与 orphan session lock——久置未操作后会话消失属正常，直接重 `session start` 即可（勿当事故）。活跃会话（TTL 内或持 live flock）的身份文件不会被顺手清掉。
- **自审恒阻断与审查 lineage 硬门**（2026-11-02 review-subagent-hard-block P0 收口；口径真源 rules/review.md「审查者身份约定」）：claim review 时实现指纹 == 当前指纹即 `E016 self_review_blocked` 拒绝（submit 侧复判一次），request 候选与 review_priority 恒排除自审任务；**无任何降级档**——config 级与任务级开关已从引擎删除。审查者会话须 `kind=reviewer` 且 `parent_session_id` = 该任务最后一次 DONE 的会话 id（该会话由引擎在 `done` 成功时 mint 并随 `review_handoff` 交接，宿主把 `prompt` 原样交给 subagent 即可；DONE 事件 `agent_id=claimed_by`、`session_id`=执行 done 的调用方会话，故 expected parent 即执行 done 的实现会话），缺失/伪造同样 E016（`details.reason` ∈ `lineage_missing` / `kind_not_reviewer` / `lineage_mismatch`；claim 与 submit 双检）；旧账本 DONE 缺 session_id 时 fail-closed，仅无引擎身份的 SDK 直连不判定（CLI 写命令在更早 E033 拦截）。**三条禁止**（自铸 session token 自用 / 手设 `ORCHD_SESSION_ID` / 复用他人 token）与「无 subagent 能力即 `retract` 后停止并上报」不变；审查 comments 首句写明 subagent 来源（`实现会话 <指纹> spawn 的独立 subagent，审查指纹 <指纹>`）。引擎语义 / 门禁行为 / 错误码语义 / 状态机类任务一律由当前会话 spawn 的独立 subagent 审查，无例外。
<!-- BEGIN GENERATED: claim-lease -->
| 阈值 | 注册表默认 | 环境变量 | 判据 |
|------|------|------|------|
| 心跳 TTL | 1800s | `ORCHD_LEASE_TTL_SECS` | 心跳年龄 ≥ TTL ⇒ `stale`（`heartbeat_expired`） |
| 实现兜底 | 600s | `ORCHD_CLAIM_STALE_SECS` | runtime 不可读 ⇒ 认领年龄兜底（`claim_age`） |
| 审查兜底 | 300s | `ORCHD_REVIEW_STALE_SECS` | runtime 不可读 ⇒ 审查认领年龄兜底（`review_age`） |

- 租约状态：`active` / `stale` / `released`；种类：`implement` / `review`。
- 上表恒为注册表默认，本块 env 无关：环境变量只经 `policy.limits.get` 作用于消费点（判活/释放时读取生效值），宿主与引擎仓因此拿到同一份文本。
- 心跳写入路径：**任一成功写事件**（`_touch_session_last_seen`）把 `heartbeat_at` 与 `last_seen` 同步推进；显式 `session heartbeat` 同字段续租。
- 审查侧另写 `review_heartbeat_at`（只由 `review --heartbeat` 写入），实现写事件不得替审查租约续命。
- `last_seen` 不参与判活：它还被只读命令（`status` / `session current`）刷新；租约取认领时刻与显式心跳字段（`heartbeat_at` / `review_heartbeat_at`）的最大值。
- TTL 环境变量非法（不可解析 / 非正 / 空）静默回退注册表默认 1800s（与 `policy._env_value` 同口径），policy 叶域不留痕。
- `releasable`：active 会话下仅 `heartbeat_expired` 可释放；runtime 不可读时按兜底年龄判可释放。
- 证据：`tests/test_claim_lease.py`、`tests/test_lease_heartbeat_auto.py`、`tests/test_policy_limits.py`、`tests/contract/test_generated_docs.py::test_freshness_host_rule_blocks_are_env_independent`。
<!-- END GENERATED: claim-lease -->