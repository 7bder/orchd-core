---
guide:
  request_impl: 2
---
# 摄入协议 v2（IDEAS.md pending → orchd 任务）

> TL;DR: ① 三条铁律：原文可追溯 / 推断项标注 / 全量查重 ② 双闸门：草案人工确认"做什么"、claim 确认"谁做" ③ 仅在 main 且工作区干净时 amend ④ 撞车条目置 covered 或 questioning，不得重复注册

> 原 .orchd/SKILL.md「摄入协议 v2」+「任务拆解粒度启发式」，外置自 task-skill-hub-refactor。

> **统一管线口径（unified-intake-pipeline，2026-09-24 用户拍板终态）**：新任务主 `source` 用 `idea:<landed_id>`（roadmap 只作上游产地）；外部发现默认 `idea propose` 走 study，不默认 `debug:manual`；agent 只拉被点名的 pending 条目；`covered` = 撞车并入已有任务专用（被 source 引用的条目终态前保持 pending，E025）；`pending` 恒等于"用户点过头、现在就拆"。
>
> **双路径（intake-dual-path，2026-08-15）**：摄入有两条合规入口，按是否已有明确规划分流——
> **有规划**：先 `python .orchd/__main__.py roadmap-land <版本>` 把 ROADMAP 规划章节落地为 IDEAS study 条目（待用户 `idea confirm` 升 pending），再走本协议的拆解 / 查重 / 注册流程；
> **无规划（临时想法）**：直接写入 IDEAS.md 为 pending 条目，再走本协议的拆解 / 查重 / 注册流程。
> 两条路径最终汇合于「IDEAS pending → 拆解草案 → 任务池」；roadmap-land 由引擎兜底校验（validate E031 检出未落地规划章节）。

> **章节生命周期约定（section-lifecycle，2026-09-13 task-roadmap-section-parse-fix）**：ROADMAP 版本章节（``## / ### 版本``）按「规划 → 落地 → 实现 → 归档/退出」闭环管理——
> ① **规划态**：章节保留在 ROADMAP（近期/远期/派生分支），validate E031 要求 IDEAS.md 或 IDEAS-archive.md 含 ``§版本`` 引用才不告警；
> ② **落地态**：经 `roadmap-land <版本>` 落地为 IDEAS study 条目（引用含 ``§版本``，待用户 confirm 升 pending），E031 消除；
> ③ **实现态**：条目任务化并全部终态后，`archive_resolved_ideas` 将条目移入 IDEAS-archive.md（先写归档、再删主文件）——此时 E031 判据以 IDEAS-archive.md 为准，已归档章节不「回弹告警」；
> ④ **退出态**：版本已发布或已放弃时，**由用户**（agent 不得代行）把 ROADMAP 章节标题标记「历史」（标题含「历史」即被解析器跳过）或整章移出 ROADMAP。若章节已归档但仍留在 ROADMAP 且未标记历史，属**尚未处置的存量**，E031 持续告警提示清理，不构成新增缺陷。
> 职责边界：roadmap-land / 归档由引擎与协议执行；「标记历史 / 移出」是**用户裁决动作**，agent 只在用户明确指示后修改 ROADMAP。

> **写入门禁（idea-write-gate，2026-08-15）**：对话讨论产生的灵感不直接写 pending，先经 4 步流程——
> ① 讨论：对话中沉淀灵感与可行性论证；
> ② `python .orchd/__main__.py idea propose --title <t> --feasibility <论证>`：agent 将灵感**追加为 status: study 条目**（记入 IDEAS.md，非 pending）；
> ③ 用户裁决：`idea confirm --title <t>` 升 pending，或 `idea close --title <t> --reason <r>` 一次离场归档（**仅用户可执行 confirm/close**，agent 不得代行）；
> ④ 摄入：confirm 后的 pending 条目走本协议拆解 / 查重 / 注册流程。
> 原因：把"谁做、值不值得做"的判断权交还用户，避免 agent 自作主张把论证中的灵感直接推入任务池。engine 已实现（idea 子命令组 + study 状态），本协议为流程契约。

> **来源条目生命周期与 confirm 标题口径（2026-09-13 实测踩坑，两条硬约束）**：
> **① `source: idea:<id>` 的条目在任务非终态期间必须保持 `pending`**——`validate_source`（E025）**全量遍历**任务、只对终态（completed/cancelled）任务豁免，后者是为 ideas-archive 归档已完结条目留的口子。故 **`covered` 并非"已注册"语义**，它只服务「撞车并入已有任务」（流程 step 2）；注册新任务时提前置 `covered` 会被 E025 直接阻断。正确顺序：`idea confirm`（study → pending）→ 编辑 master → `amend`。
> **② `idea confirm` / `idea close` 的 `--title` 支持三种形态**——完整标题（含 id 后缀）/ 去日期前缀标题 / 裸 slug（slug 与条目 `- id:` 精确相等）；`_find_idea_entry` 按此口径匹配，not_found 时返回近似候选。
> **③ 陈存量的两条出口按状态分（idea-archive-decision-channel，2026-10-10；出口动词自 task-intake-exit-verb-close 起统一为 `idea close`）**——`idea close --title … --reason …` 是 `status ∈ {pending, covered, questioning, study}` 条目的**用户裁决离场**出口：块正文原样搬入 `IDEAS-archive.md`（**不改写 `- status:`**，归档面的语义是"已消费"而非某个状态值），只在块内最后一个非空行后追加 `- 归档裁决: <理由>@<UTC 时间戳>` 留痕，`IDEAS.md` 与 `IDEAS-archive.md` **同批提交**（`cli._util._maybe_archive_ideas` 的双文件形态；`intake_commit` 的提交清单自 task-intake-archive-path（2026-10-11）起同样含归档件，两通道提交面一致，不再"白名单放行却提交漏件"）。`status: study` 同走此道（task-intake-exit-verb-close 起 close 一律归档，不再先降级为 dropped）；自动归档通道（任务全终态触发）与人工裁决共用同一把 `.intake.lock`，同一块被两通道先后命中时第二次返回 `already_archived`，不重复搬块。`covered` 仍**仅**服务撞车并入，不是"已注册"标记。
> **④ 在途 source 引用的条目禁止人工裁决搬走**——`idea close` 命中 `source`/`additional_sources` 仍被**非终态**任务引用时，返回 `reason=source_live_reference` 并在 hint 列出任务 id、文件零改动。理由与 ① 同源：E025 溯源只读 `IDEAS.md`，条目一旦被搬走，在途任务当场失去来源、`validate` 立刻判红。判据与自动归档共用 `orchd/ideas.py` 的 `_group_ref_tasks` 单源分组（一侧改口径两侧同步漂移会被用例抓住）。
> **⑤ 半写收敛与去重键（原 ideas-dropped-exit，2026-10-11；dropped 分支已随 task-intake-exit-verb-close 整条删除，自动归档判据收敛为 resolved-only）**——自动归档通道的单一判据入口 `find_archivable_entries`（resolved-only，两处调用点都走它，`text` 为关键字必传）移入 `IDEAS-archive.md`；追加前逐块过 `_archive_has_identical_block` 去重键——半写重试使「归档已有该块、主文件仍留该块」可达，不去重就会在归档里留下两份同 id 同正文块，此后任何按 id 的判据（E031 落地、roadmap-land 判重）都读到两份历史；命中则跳写、仍删主文件。HTML 注释内的 `##` 章节按流程第 0 步前置过滤排除在外，判定对象是**标题位置是否落在注释区间内**，不是"该行出现过 `<!--`"（后者会让 `## 标题 <!-- 尾注 -->` 这类真条目永不出场且零诊断）：`parse_ideas` 不认注释，而示例模板块里就写着 `- status:` 与 `- id:` 两行——模板存在的意义就是被复制改写，所以判据不能依赖"示例此刻恰好写的是哪个状态词"。该过滤**罩住两条分支**（resolved 也不例外，否则同一份文本两把尺子：注释里的 `- id: rsv` 命中终态任务时模板块照样被搬走，实测 main 亦如此，属本卡有意统一的历史口径）；**未闭合的 `<!--` 视为延伸到文件末尾**（区间正则匹不上就等于零区间、过滤整体失明，而半截注释恰是手改 IDEAS.md 最可能的坏形态），方向单一：这道网只会少选、不会多选。**但「只少选不多选」说的是选择面，搬块本身还有第二道腐蚀面（code 审查 BLOCKER 1 实测）**：`parse_ideas` 的块边界止于下一个 `##` 行，故「上一条目正文之后、下一条目标题之前」那个独立的 `<!--` 属于**上一条目的块**——整块搬走它，主文件就留下没有 opener 的 `-->`，用户亲手封存的模板块当场解禁，下一次触发连封存正文一起搬走（实测分支上主文件塌成仅剩标题行），归档件那侧同时多出一个没有 closer 的 opener、尾部渲染成注释。于是放行前逐块过 `_block_comment_balanced`：块内含无配对的 `<!--` 或 `-->` 一律不搬，锁外预扫描与锁内判定同判据；被挡下的条目经同一个核的第 1 列 `find_deferred_unbalanced_entries` 取回，以 `deferred_comment_unbalanced` 键随结果返回并进步骤子进程转发面白名单，不得静默少搬。人工裁决通道 `idea_archive_decision` 复用同一谓词（它与自动通道共用 `extract_entry_block` / `_remove_blocks`，留一条会腐蚀的路没有意义），命中即拒、reason=`comment_unbalanced_block` 并给处置提示。反向对照必须放行：块内**成对**注释（`<!-- x -->`）整块搬走无损，把守卫写成"含注释就不搬"就是永远拒的空转。落档前每块 canonical 化成"以 `\n` 结尾"再判重再追加——归档件是多块拼接体，主文件最后一块没有尾换行而归档里那份有（写归档前统一补过）时，判重会把同一份正文判成两块不同内容、当场翻倍。分工：任务全终态的条目由 ③ 的机器判据归档；零引用条目（总纲类 pending、未拍板的 study 等）走人工裁决 `idea close`——close 一律归档并留痕。在途守护的实际保护面要说清：被非终态任务引用的条目**本来就已 E025 判红**（`_check_idea_reference` 要求条目 status 为 pending），这道网保的不是"一个合法态"，而是块被销毁后诊断退化成「无匹配条目」、在途任务台账失去可追溯的来源文本。配套硬约束：`idea propose` 的标题查重面自同一起由「只读 `IDEAS.md`」扩为「`IDEAS.md` ∪ `IDEAS-archive.md` 任一命中即拒」，reason 仍是 `duplicate_title`（不新造枚举），hint 指名命中文件与该条目 `- status`；归档件里的历史 dropped 命中时 hint 仍给出重议路径（另立新 id 并在正文引用旧 id），否则「搬走」会连带抹掉「这条已被裁决放弃」的记忆、同一标题被无声重提。归档件不可读时 propose **fail-closed**（reason=`archive_unreadable`，不写主文件、不抛异常出界）：判重面缺一角还照常追加，正是把已离场条目重提成第二份的那件事。

> 本协议 = 双闸门（闸门一：草案人工确认"做什么"；闸门二：claim 确认"谁做"）。
> 设计依据：docs/self-hosting-design-merged.md §4.3。约定层实现，引擎/schema 零改动；引擎化（`orchd proposal/confirm` 命令 + 状态机"待确认"态）评估留待 v1.2（触碰 §9.1 边界）。

**三条铁律（防整理偏差，缺一不可）**：

1. **原文可追溯**：每条整理结果必须能对应回原始口语（notes 保留原文或引用）；人工确认闸门看"原文 + 整理文本"对照，不看整理后文本
2. **推断项显式标注**：所有补全/猜测标注"待确认"，**禁止默认补全关键字段**（module / acceptance_criteria / files_to_edit）
3. **全量整理后统一查重**：同一 session 摄入的全部条目必须在同一视野内完成查重，禁止跨 session 拆开处理（撞车教训的机制保证）

## 同 source 多卡任务包推进（serial-package，2026-10-23；同日历史模式修订）

> **全局默认**：同一 `source`（`idea:` / `roadmap:` / `debug:` 前缀）下的多卡任务包按**历史模式**推进——**批量注册骨架 + 逐张串行实现 + 实现前修订定义**。

- **批量注册骨架**（`--register` 遗留通道的常规场景）：摄入时一次 `amend --register` 把包内全部子卡（含最后的收口卡）以骨架定义注册（同 source 挂伞）。注册侧**不设串行门**——逐个注册（执行完一张才注册下一张）会与自动归档判据（引用任务全终态→归档）互斥：末张终态时下一张尚未注册即成空窗，伞被提前归档，后续注册 E025（2026-10-23 实测）。
- **串行包 `serial_order` 信封（2026-10-24）**：`amend --register` 接受 `{tasks, serial_order, closeout}` 信封；`serial_order` 须为除唯一 closeout 外全部 id 的排列，注册时自动展开为链（首张 `[]`、第 N 张 `[N-1]`）并让 closeout 依赖全部子卡。要求同 source、全为新任务、各卡无非空显式 `depends_on`；旧数组含 closeout 时 closeout 必须显式覆盖全部子卡，否则拒绝注册。
  - **`closeout` 是 id 字符串，不是任务对象**（task-feedback-register-fields-show，2026-10-31）：收口卡对象放在 `tasks[]` 内，`closeout` 只写其 `id`，且必须等于 `tasks[]` 中唯一的 `*-closeout` id。正例：`{"tasks":[{"id":"task-a",...},{"id":"task-a-closeout",...}],"serial_order":["task-a"],"closeout":"task-a-closeout"}`。把对象传给 `closeout` 会以 `E007 register_serial_closeout_missing` 拒绝（错误信息会点名缺 closeout id）。
- **串行实现 + claim 侧引擎门**：同 source 任务卡**逐张 claim→闭环**，禁止并行领取。引擎门落 **claim 侧**（同 source 存在在手 / 在途任务 → 拒绝 claim 该 source 其他卡，新错误码；由停服施工单落地，本契约为口径真源）。E010 只看 `files_to_edit` 重叠，组内文件不重叠的卡由本门兜底。
- **request 前置过滤（task-request-serial-source-pregate）**：同一判定抽为 `serial_busy_siblings` 单一谓词（`orchd/onboard/serial_source.py`），request 在文件冲突过滤后剔除忙态同源候选并入 `serial_blocked`（task_id / source / busy_siblings）；全部实现候选被剔除时返回 `candidate=null` + `next_action=wait` + `reason=serial_source_busy`，**不落回 none_ready**（后者文案是「所有任务已完成或被阻塞」，会被读成池空）。**边界**：request 是只读快照，request→claim 间状态可变（TOCTOU），**claim 侧 E041 仍是唯一强制点**；两会话并发 request 同 source 不同 pending 卡时，后 claim 者仍可能被拒——彻底消除需 request 阶段预约（未做，禁止据「已前置过滤」推断必可领）。
- **实现前修订**：每张卡 claim 前若前序卡已改动相关现场，须先 `amend` 校正 `files_to_edit` / AC 再 claim（防定义失效——批量骨架定义基于拆解时现场，逐张实现时现场已漂移）。
- **伞与归档**：idea 条目 pending 挂伞（E025 锚存活）；**收口卡最后 claim** → 写包收口清单 → 终态；引用任务全终态 → idea 条目自动归档。
- **行为敏感任务人工硬阻断**：**行为敏感**类任务（典型：根 / 路径解析逻辑等改行为语义者）的**立卡**须**人工显式确认**后方可注册，禁止与其余任务一并自动注册。
- **跨组不覆盖**：本规则只约束**同一 source 组内**；不同 source 的跨组并行若改同一批文件，仍由既有 `files_to_edit` 冲突门（request 依赖感知过滤 + E010 越界）兜底。

## 流程（3 阶段 + 1 说明 + 1 转场）

> 阅读顺序即执行顺序。原「7 步（实为 8 步 0-7）」按职责归并；每段以「原步骤 N」标注来源便于与旧文档对照，细则不在步骤正文展开，一律见文末附录 A–E。

**说明·条目形态（非步骤，原步骤 0）**：只有 HTML 注释之外的 `##` 章节才算条目；注释块内的内容（含文件顶部的示例模板）一律跳过，不得摄入

### 阶段一·整理（agent，吸收原步骤 1 + 4）

- 整理（原步骤 1）：本批摄入条目先统一整理——规范化表述、术语统一、单条单主题、推断项标注、原文可追溯（`goal:` 字段帮助判断拆解方向）
- 一次产出**任务意图（intent）草案**：默认产物是意图文件 `.orchd/proposals/<task_id>.intent.json`（已被 .gitignore 忽略，过程产物不入库）。作者只写**语义面**必填 5 项：name、brief、module、acceptance_criteria、files_to_edit（id 缺省由引擎按 name 生成 slug；**必填唯一真源仍是** `schema/_master.schema.json` 的 `tasks[].required`，仓内不维护第二份清单）；可选 why / scope 只在 provenance 里标 `declared`（不进 master、不参与任何字段推导）。作者显式写的其它 schema 字段（max_attempts / risk_flags / require_independent_review 等）同样以 `declared` 进卡，schema 缺省只在**字段缺失**时补。**引擎只读字段**（design_tier / design_tier_computed / design_tier_effective / design_exception / design_id / design_refs / design_note）例外：intent 写其一即 block 并丢弃该字段（overrides 同样封锁），分级与设计引用只由引擎与 design 通道写入。**引擎派生面**（id 候选、depends_on 候选、files_to_read、exempt_files、verify_command、estimated_hours）由引擎按写集与测试面推导、缺省按 schema 补齐——作者显式写了就**恒不覆盖**，`--no-derive <field>` 可退化为 schema 缺省。意图形状见 `templates/intent.md`，字段与派生边界细则见附录 D
- 遗留兜底通道：完整任务定义提案（`.orchd/proposals/<task_id>.json` + `amend --register`，恒写盘）自 task-intake-from-intent-switch 起**不再是默认路径**，只在意图通道表达不了的场合使用（serial_order 信封批量注册、需显式覆盖派生字段）

### 阶段二·对账（＝批次内查重 + 与在池任务的冲突/依赖规划；agent + 引擎，吸收原步骤 2 + 3，位置移到草案之后）

> 为什么必须在草案之后：查重要比对 `files_to_edit`，而 `files_to_edit` 到草案才定稿——旧顺序把它排在草案之前，撞车必然判不准（D3）。两条正文整体保留，只改顺序。

- 统一查重（两轮）：① **本次摄入全部条目间相互查重**——近义条目合并为单一任务定义，notes 注明合并理由与合并来源条目；② **与已有任务比对**——`python .orchd/__main__.py status` 按任务 name 比对（列表模式覆盖 pending / claimed / in_review，但不含 brief / files_to_edit）；名称无法排除的候选，直接读 `.orchd/_master.json` 比对 brief 与 files_to_edit。**撞车条目 status 处置二选一，明确写入 notes**：置 `covered` 并入已有任务（notes 标注已有 task id），或置 `questioning` 待用户裁决（notes 列出冲突任务 id，用户裁决后 `idea close` 归档或确认合并）；不得重复注册，不得留下"两种解读都说得通"的含糊状态
- 冲突与依赖规划：拆解产物逐一核对新任务与在池 pending 任务、及本次摄入任务之间的 files_to_edit 交集，冲突任务以 depends_on 串行化或合并为同一任务定义；依赖链做无环验证；杜绝注册后并行领取触发 E010 仅靠人工预警；amend 冲突校验降级、共享核心文件并行知情决策与在途可见性细则见附录 E

### 阶段三·过闸（＝人工确认闸门一 + 引擎注册落盘；人 + 引擎，原步骤 5 + 6，前置守卫已上提）

- **前置自检（呈现给人之前先验）**：仅在 main 且工作区干净时，先 `python .orchd/__main__.py draft check --intent .orchd/proposals/<task_id>.intent.json` 拿**零写入**诊断与字段 provenance（block 项须清零、派生项须看得懂）——诊断与 `amend --from-intent` 走同一编译路径，preview 与注册结果不会两套口径
- 人工确认 / 修改（闸门一：确认"做什么"）：向用户呈现"原文 + 整理文本 + 意图草案 + draft check 诊断"对照清单，用户确认或修改后才 `python .orchd/__main__.py amend --from-intent .orchd/proposals/<task_id>.intent.json --apply` 注册（`--from-intent` 默认 preview-only，只有 `--apply` 才写盘）。信息不足 → 意图内列具体问题置 `status: questioning`，用户回答即确认；**只有用户可 close**；超出 orchd 能力范围（需外部服务、采购）置 questioning 说明原因
- 注册与状态语义：条目**不置任何状态**（任务的 `source` 引用了该条目时（`idea:<id>`）E025 要求必须保持 `pending`——见上方「来源条目生命周期与 confirm 标题口径」；条目在引用它的任务全部终态后由自动归档通道离场），notes 记录 task id、整理后规范表述、推断项与来源 commit。仅改 IDEAS/ROADMAP 暂不注册任务时的单独提交通道：**只改 IDEAS/ROADMAP、暂不注册任务**时可执行 `python .orchd/__main__.py intake` 单独提交摄入产物（引擎命令，前置守卫 + 强制提交）；**工作区干净判定与提交面细则见附录 A，注册用测试骨架 hygiene 见附录 B，提案草稿生命周期见附录 C**

**转场（非步骤，原步骤 7）**：注册完成后走 `python .orchd/__main__.py request` → 人工确认 → `python .orchd/__main__.py claim`，确认领取者后转入优先级 2/3

---

## 附录 A：注册落盘细则（git 分支、干净判定与提交面）

- 分支与干净守卫：仅在 main 且工作区干净时执行 `python .orchd/__main__.py amend`（**"工作区干净"判定：以无已跟踪文件改动为准，untracked 工具/配置文件（如 .workbuddy/、reasonix.toml）不阻塞 intake/amend/claim**；**intake-commit-enforcement（2026-08-14）**：摄入产物（IDEAS.md / IDEAS-archive.md / ROADMAP.md / _master.json）允许未提交态进入 amend，其余已跟踪改动 → E017 阻断注册）；**amend 自 task-feedback-amend-runtime-gate 起与 claim/done 同受 session runtime 硬校验**：先 `session start` 并把 session_token 注入 `ORCHD_SESSION_ID`，无 runtime 的非空 token 会在写盘前 E033 拒绝（`--register` 与裸 amend 均适用）。
- 提交面（原步骤 6 的④⑤）：成功后**立即提交** `.orchd/_master.json` 与当次 IDEAS.md 变更（引擎自动提交；commit 失败写入 commit_warning 可审计）——**ROADMAP.md 唯一源 = 宿主项目根且纳入 git**（flat=仓库根，container=`<容器>/main/`），随同次 amend/intake 提交；`.orchd/ROADMAP.md` 已非合法形态、不在提交范围，引擎 ensure_committed 对 gitignore 忽略路径自动剔除（见 rules/git.md）。
- 输出与解析契约：规则真源见 `.orchd/SKILL.md`「输出契约」（定义不在本文件复述）；本域仅补充渲染细节：注册/摄入类命令在 JSON 响应之后会向 stderr 输出 `orchd ▸` 前缀 + 分隔线的「下一步」提示块，**仅供人看、勿当命令结果解析**。

## 附录 B：注册用测试骨架 hygiene（原步骤 6 的⑨）

**注册用测试骨架 hygiene（2026-09-21 实踩）**：为注册而建的测试占位文件直接写任务 worktree，或注册后即删 main 副本——main 残留的同路径 untracked 文件会在 code APPROVED 合并时触发"untracked would be overwritten"致 merge_env_error；合入前必验 main 干净。另见 [testing.md](testing.md)。

## 附录 C：提案草稿生命周期（原步骤 6 的⑩）

**提案草稿生命周期（2026-10-06，task-hygiene-gate-executor-and-proposal-lifecycle）**：`amend --register` 在 master 落盘成功之后**消费**草稿（删除该 `.orchd/proposals/<id>.json`，响应字段 `proposal_consumed` 留痕）；四类反例（缺必填字段 / 数组项非任务对象 / dup id / 批量项间任一失败）都在落盘前抛出 ⇒ 草稿原样保留、可直接重试。删除依据不是口头假设而是入库形态：`_master.json` 被 `.gitignore` 的 `!.orchd/_master.json` 显式反忽略并随注册自动提交入库，而草稿被 `.orchd/*` 忽略、零跟踪 ⇒ 注册成功后草稿不含独立信息量（该前提的断言见 `tests/test_hygiene_gate_wiring.py`）。同一形态也解释**为何不把卫生门禁 `scripts/verify_project_hygiene.py` 写进 ci.yml**：CI 检出里 `.orchd/proposals/` 恒空，加进步骤只会得到一个恒绿的假门——不接 CI 是设计结论而非遗漏，该门的真执行者是 `tests/test_hygiene_gate_wiring.py`（subprocess 真跑红/绿两态）。注册通道上线前遗留的陈旧草稿不靠手动删除：判据单一事实源 `orchd.doctor.stale_proposals`（卫生门禁的 `[proposals]` 检查经 `detect_residues` 消费同一份名单，两门点名同一文件集合），清理走 `python .orchd/__main__.py doctor --fix`（引擎动作，非 agent 处方：整文件移入既有 `.doctor-backup/<ts>/` 桶，逐字节可回滚、受该桶既有保留期收敛，搬移失败则保留源并报错）；未 `--fix` 只报不动文件，**未注册的在途草稿恒不在名单内**（判据是"文件名命中已注册 id"的语义条件，不是目录条目数）。

## 附录 D：任务定义草案的字段与连带声明细则（原步骤 4 下沉）

**验证面闭环（2026-09-21，宿主 FE lint 缺口教训）**：每个任务的验证面在拆解期一次写全——单测文件 + lint/门禁入口 + 发版门禁引用，缺一即在草案内显式标注缺口归属（哪个后续任务补），不得默认"后续有人管"。审查者身份由引擎自动识别会话指纹 + 防自审校验，任务定义不再含 `reviewers` 字段。**exempt_files 字段（2026-08-08 新增，可选）**：任务实现**必然连带修改但不在 files_to_edit 内**的文件（典型：新增错误码 → 连带 `tests/test_errors.py` 计数断言；schema 字段 → 连带 schema 相关测试）可声明 `exempt_files: [...]`——hook 豁免、不占 files_to_edit 额度；**连带文件必须显式声明**（files_to_edit 或 exempt_files 二选一），否则 E020 hook 拦截 + validate_quality E026 预警。**拆分粒度按模块独立性**（粒度锚点见下），参考 `.orchd/shared/architecture.md` 与 `templates/architect.md`，拆出几个算几个。**声明形态要求（2026-09-12）**：`files_to_edit` / `exempt_files` 必须逐条枚举**具体文件路径**——不得写目录、以 `/` 结尾的目录式声明或通配符。门禁（E010 越界、request 冲突检测）一律按枚举做**精确成员匹配**，全仓无目录展开逻辑：目录式声明会在冲突检测处**漏检**（集合交集永远不命中）、在 E010 越界检测处**误报**（精确成员判定）。测试文件按「一个测试文件一个域」声明（见 [testing.md](testing.md)）。**例外（2026-09-13，task-decl-dir-notation-docs）**：上述形态约束仅适用 `files_to_edit` / `exempt_files`；`files_to_read` 供上下文查阅，不参与冲突检测 / E010 / E026，允许目录式路径与通配符，不受此约束。**字段形态与值域补记（2026-10-05，task-intake-rules-schema-shape；以 schema 为唯一真源，本节为转述）**：`files_to_read` 数组元素为对象 `{path, priority ∈ [must_read, reference], hint 可选}`，schema 必填键为 path + priority（真源 `schema/_master.schema.json` 键路径 `tasks.items.properties.files_to_read.items.required`，priority 枚举在同文件键路径 `tasks.items.properties.files_to_read.items.properties.priority.enum`）；上述「允许目录式路径与通配符」例外只放宽 path 取值、不改变元素形状，按 files_to_edit 的扁平字符串照抄会被 E003 拒。`importance ∈ {critical, high, normal, low}`（真源键路径 `tasks.items.properties.importance.enum`，`schema/v2/_master.schema.json` 同值）；`difficulty ∈ {low, medium, high}`（键路径 `tasks.items.properties.difficulty.enum`，v2 同）；二者值域不同、不可互抄，且两字段均 x-amendable=false ⇒ 注册后改不动，只能改草案重注册。

**意图 / 派生字段边界（intent-field-boundary，2026-11-15，task-intake-from-intent-switch）**：意图文件只写作者才能判断的语义面——必填 `name` / `brief` / `module` / `acceptance_criteria` / `files_to_edit`（`id` 缺省由 name 生成 slug）；可选 `why` / `scope` 仅在 provenance 标 `declared`（不进 master、不覆盖字段）。`module` 是架构边界、`files_to_edit` 是写集边界（喂 E010/E020/E026 的精确成员判定），二者**必须显式声明**——设计 §5.2 明确否决派生，把声明义务换成引擎猜测会让写集越界门失效。引擎派生面：`id` 候选、`depends_on` 候选、`files_to_read`、`exempt_files`、`verify_command`、`estimated_hours`——缺省按 schema / 写集推导补齐，作者显式值**恒不覆盖**；`--no-derive <field>` 显式退化为 schema 缺省。provenance（`declared` / `declared:override` / `derived:<source>` / `default:schema`）只出现在响应与 runtime 遥测里，**永不写进 master**。该边界即设计决策 **D2（intent 保留 module / files_to_edit 为作者声明）** 的落点：`--register` 永久保留为旧提案 / fallback，不改 schema required / 状态机，adoption 度量只走运行时遥测 JSONL。

**引用形式纪律（2026-10-22，task-intake-reflow-followups）**：本文件引用 schema 一律写**键路径**、不写行号。行号会随 schema 增删行漂移：本节原引 `:170-176 / :181 / :216-219 / :227-231`，v1 写于 2026-10-05 时正确，其后 schema 插行导致实测漂到 177 / 188 / 223-226 / 234-238（统一偏低约 7 行）。把行号刷新为当下值不解决问题（同一漂移机制仍在），故改键路径引用。

## 附录 E：冲突校验、共享文件并行与在途可见性（原步骤 3 下沉）

**2026-08-08 语义更新**：`amend` 冲突校验已降级为 warning（`conflict_warnings`，不再拒绝注册），冲突边界在 **request 依赖感知强制过滤**——与 **claimed** 非依赖任务冲突的候选被硬排除（`excluded_conflicts`）；与 **pending** 非依赖任务冲突的候选为**软提示**（2026-09-27 对齐实现 task-pass9-conflict-docs-align：响应 `candidate_conflicts` 注解 + 降权排序，**不排除**，串行化意图由拆解期 depends_on 规划执行）；依赖链（祖先/子孙）共享文件的任务放行（`conflict_with`）。**共享文件并行知情决策**（2026-08-06 实踩：6 任务并行共享 onboard.py/errors.py → code APPROVED 连续 merge 冲突）：共享引擎核心文件（orchd/onboard/ / orchd/gitops/ / orchd/cli/ / errors.py / spec.py / tests/*）的任务**默认 depends_on 串行化**；确需并行（多 agent 并发吞吐）时，必须在任务 notes 显式记录"并行理由 + 冲突风险"，不得静默并行——引擎已提供兜底（request excluded_conflicts + merge 自动化解，见 ROADMAP 1.1 L1/L3）。**2026-09-12 在途冲突可见性（task-inflight-conflict-visibility）**：「在途」= 分支上已有改动、尚未落 main 的任务（含 done / in_review / force-status 悬空态），**以 git 事实判定，与状态字段无关**——历史上仅按 `claimed` 判冲突，导致刚 done 尚未 merge 的任务逃出视野（实测数十秒盲区，随后在 merge 期才撞上）。在途重叠按 `config.conflict_policy` 分流：**缺省 `warn` = 仅 `conflict_with` 注解（在途条目含 `source=inflight`）+ 降权排序，不新增任何阻断**（拆解期无需为在途重叠额外串行化）；`serialize` / `block` 才把在途重叠候选硬排除。故本阶段的串行化要求仍聚焦 **claimed / pending 声明文件重叠**，在途重叠属"可见性提示"，不改变可领取性。

**共享面收口（2026-11-04，task-shared-surface-\*）**：`CHANGELOG.md`、
`file-census-baseline.json`、`docs/_generated/dependency-graph.md`、`conventions.md`、
`user-manual.md`、`SKILL.md` 等共享面**不得再写进** `files_to_edit` / `exempt_files`：
fragments 面（CHANGELOG）改由 done 交片段（`--changelog-category/--changelog-summary`
或 `--surface-entry`），generated 面交给生成器，serial 面用 `depends_on` 串行；
`surfaces list` 查看注册表；新增/修改声明被引擎硬拒时按提示迁移旧声明；确需并行 serial 面
才用 `--allow-shared-write <path> --reason "<并行理由>"`（详见 [surfaces.md](surfaces.md)）。

**写集触发的连带声明由引擎派生（task-register-companion-derive，2026-11-11）**：
`files_to_edit` 含 `.orchd/shared/deps.json` 时，注册期自动补登
`surface_refresh`（`dependency_graph` + `file_census`）并把 `.orchd/shared/conventions.md`
加入写集且取得共享写放行——`deps-conventions` 生成块随 deps.json 计数漂移，人手漏声明
必致 done 红。派生项随响应 `register_companion_provenance` 留痕（`derived:surfaces` /
`explicit`，显式恒不覆盖），拆解期不必再手工列这三项。判据表见
[surfaces.md](surfaces.md) §2.0b。

**任务拆解粒度启发式（锚点，防过度合并/过度拆分）**：

- **下限**（不得更细）：单任务 `files_to_edit` ≥ 1；acceptance_criteria 至少 1 条可机器验证（verify_command 能命中）；不接受纯注释/纯文档单独立任务（除非文档专项模块如 mod-docs）
- **上限**（不得更粗）：单任务 `files_to_edit` ≤ 5 个独立文件（超出优先按模块独立性拆分）；`estimated_hours` ≤ 8（超出按依赖链串行化为 depends_on 队列）；`acceptance_criteria` ≤ 6 条（超出说明任务内聚性不足）。**exempt_files 不占 files_to_edit 额度（2026-08-08）**：必要连带豁免声明（如新增错误码连带 tests/test_errors.py）计入 exempt_files 而非 files_to_edit，不计入 5 文件上限。**exempt_files 必须显式、禁止默认补全（2026-09-12 强化）**：连带文件既不在 files_to_edit 也不在 exempt_files → E020 pre-commit hook 拦截 + `validate_quality` E026 预警，且补救须回到 **canonical 主工作树** `amend` 补声明（任务分支执行 amend 直接 E007 拒绝），是多 agent 并发下最典型的人工往返。拆解时应把**必然连带**的文件（尤其是同域测试文件）一次写全，宁可多声明也不返工。豁免文件须由实现者自行 `git commit`——引擎 `ensure_committed` 只兜底 files_to_edit
- **判断标准**：以"单 agent session 一次完成 + 单 reviewer 一次审完"为锚点；预估上下文 > 30K tokens 过大、< 30 分钟完成过小
- **拆分优先原则**：按模块独立性拆（mod-core / mod-docs / mod-cli / mod-packaging 各自独立任务）优先于按步骤拆；文件冲突任务用 depends_on 串行化，不合并为单任务
<!-- BEGIN GENERATED: parallel-face -->
| 粒度取值 | 含义 | 现状 |
|------|------|------|
| `file` | 文件级：已登记子域内各模块自成一个单元，同包不同文件可并行 | 缺省（回滚落点 = 常量） |
| `package` | 包级兜底：同包即同一单元 | 仅作回滚，需登记理由 |

- 缺省粒度：`file`；合法集合：`file`、`package`。粒度只由模块常量决定，**不读 config 键、不做环境变量开关**。

| verdict 等级 | blocking | 判据 |
|------|------|------|
| `same_file` | 是 | 同一文件，或目录声明覆盖其下文件 |
| `same_unit_coarse` | 是 | 落在同一粗粒度单元（包级兜底） |
| `cross_unit` | 否 | 跨单元，git 按文件合并，可并行 |

- 判据单一真源：`orchd/parallel_face.py::verdict`；`pool.detect_file_conflict` 只把 Verdict 映射成 Conflict，不自行拼集合。
- 强制点：`claim`（进入）按 `same_file` 档拦 E010；`amend`（写集变更）只取 `same_file` 档并按 `config.conflict_policy` 分流（`warn` 留痕进响应 `degraded_guards`，`serialize` / `block` 复用 E010）。
- 判据异常一律 fail-closed（按冲突处理），不假设无冲突。
- 证据：`tests/test_parallel_verdict.py`、`tests/contract/test_conflict_verdict_parity.py`、`tests/test_amend_conflict_gate.py`。
<!-- END GENERATED: parallel-face -->