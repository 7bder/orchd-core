---
# design 引导：设计引用/分级/过期三类 step 的第一读物
guide:
  design_check: 1
  design_review: 2
  design_stale: 3
---
# 设计绑定流程（design binding）

> TL;DR: ① L2/L3 实现卡先有设计卡与 `design_refs`，`design check` 通过才 claim ② 设计卡批准只能由 `done` 交接的 reviewer 会话执行 `design approve`（作者自批 E051）③ 正文改动使关联卡 stale：`design revise` → `design check` → `design sync`（claim/done 阻断码 E047）④ 卡级字段（note/exception）一律走 amend，不手改 `_master.json`。

规则真源：`design/design-binding-design.md`（§5 数据模型 / §7 命令面 / §8 门禁 / §13 错误码）。

码段口径：设计绑定错误码整体顺延一位（E043 已被 `package_closure_incomplete` 占用）——
E044-E059 与设计 §13 表逐行对应，A 通道 E044-E055/E059、B 通道 E056-E058。

## 1. 角色分工

| 角色 | 允许动作 | 禁止动作 |
| --- | --- | --- |
| 设计卡作者（`kind=design`） | `design new` / `init` / `adopt` / `revise` / `sync` | 自批 `approve`、自建实现卡实体 |
| 实现卡作者（`kind=implementation`） | `design link` / `unlink` / `note`（仅 L1）/ `exception`（仅 L2/L3） | 手改设计正文以迁就实现、跳过 `design check` |
| 审查会话（`kind=reviewer`） | `design approve`（L3）、`design check --strict` 取证 | 代实现者 `link`、`note`、`exception` |

## 2. 标准流程

```text
design new --id <design_id> --title <标题> --module <mod>
  → design init --task task-<design_id>
  → （作者写正文 section/decision/card map）
  → design check --task task-<design_id> --strict
  → 设计卡 done → 独立审查 → reviewer 执行 design approve → code 合并
  → 实现卡 design link --task <impl> --design <design_id> --sections 5.4
  → design check --task <impl>
  → 实现卡 claim/done（claim 期校验 refs 的 version/hash）
```

## 3. 三类引导 step 的处置

- `design_check`：`design check --strict` 返回 `issues[]`，按 `label` 定位——
  `design_meta_invalid` / `design_path_invalid` 退 2（配置/结构），其余退 1（业务拒绝）。
- `design_review`：`meta.status` 不是 `approved`。批准由 reviewer 会话执行
  `design approve`，作者/`claimed_by` 自批被 `design_self_approval_forbidden` 拒绝。
- `design_stale`：正文哈希与实现卡 `design_refs.content_hash` 不一致。先
  `design revise --task <design>`（递增 minor 回 draft），再 `design check`，
  最后 `design sync --design <id>` 刷新 `cards` 视图；`sync` 只改 meta 块，正文逐字节不变。

## 4. 卡级字段（L1 note / L2-L3 exception）

- `design note --task <impl> --file note.json`：仅 L1；四段
  `problem`/`decision`/`alternatives`/`rollback` 非空，单段 ≤800 字符；缺段即
  `design_note_missing`（E059）。L2/L3 调用同样按 E059 拒绝，改走 `design link`。
- `design exception --task <impl> --requested-tier <t> --effective-tier <t> --reason <r>`：
  仅 L2/L3，`effective` 必须严格低于 computed（否则 `design_tier_downgrade_requires_exception`），
  `reviewer_fingerprint` 由会话派生并落盘。
- 二者均经 `amend` 持久化：intake 锁 → store 锁 → 校验 → 原子写 master → `AMEND` 审计事件；
  非 pending 卡一律 `E007` 拒绝，canonical 一个字节不动。

## 4.1 迁移灰度（S4）

- `gates.claim=warn`：设计卡 `kind/design_id` 未回填前按 §12.4 S4 灰度，恢复 hard 的判据见
  `.orchd/shared/design.json → migration.restore_hard_when`（`design status` 非空且 active L2/L3 卡 refs/hash 齐备）。
- 拒绝码 E044–E059 与处置表见 `rules/recovery.md`；SKILL 摘要行（原「设计绑定 → rules/design.md …」）
  由后续 skill 面刷新卡在 main 侧收口，本卡不再直接改 serial 面。

## 5. 未落地子命令

`design scaffold-cards` / `design apply-cards` 的 parser/help 已注册，行为由
`task-design-scaffold-reconcile` 补齐；此刻返回 `design_command_pending`（退出码 1）。

## 6. 文档治理（分级阈值 / 伞形复用 / 退役清理）

> 背景：设计绑定的 done 门禁（E044 hard）叠加过紧的 L1 阈值（原 2 文件/1 模块）后，
> 几乎每张卡都落入 L2/L3 而必须配设计文档，`design/` 持续膨胀。设计 §17 开放问题 1
> 明确「阈值按仓库规模用策略文件覆盖」——本节即该覆盖的口径。

### 6.1 策略覆盖（`.orchd/shared/design.json`，不改设计文档本体）

| 级别 | 文件/模块上限 | 判定 |
| --- | --- | --- |
| L1 | ≤5 文件、≤2 模块、无高风险标记 | 卡内 `design_note` 四段，**不产生设计文档** |
| L2 | ≤12 文件、≤3 模块、无高风险标记 | 设计卡 + 文档 + card map（可复用既有设计） |
| L3 | >12 文件 / >3 模块 / 任一高风险标记 | 设计卡 + 独立设计审查 |

- 阈值是 **host policy override**（策略文件即宿主数据面），不改
  `design/design-binding-design.md` 正文，避免 `design revise` 触发关联卡 stale；
  依据见设计 §17 开放问题 1（「阈值按仓库规模用策略文件覆盖」）。
- 高风险标记（`high_risk_flags`）恒 L3，与阈值无关；`cross_package` 为声明字段
  （`compute_tier` 当前不消费，跨包卡按文件/模块数落入 L2/L3）。
- 例程卡（≤5 文件/≤2 模块）应落在 L1 并写四段 note；只有真正的设计主题才新建设计卡。

### 6.2 伞形复用与例外惯例

- **一张设计卡服务多张实现卡**：实现卡用 `design link --task <impl> --design <id>
  --sections <n>` 引用既有已批准设计，不另建文档（先例：`residual-convergence-design`
  单卡服务 34 张实现卡）。新建设计文档仅当出现全新设计主题（多卡共享的架构决策）。
- **例程卡走 L1 note，不走设计卡**：`design exception --requested-tier L3
  --effective-tier L1 --reason "<纯加法/无状态机/无契约变更>"` + 四段 `design_note`
  （problem / decision / alternatives / rollback）。例外与 note 必须经单次
  `persist_task_fields` 合并 amend 落盘（两条单字段 CLI 互为前置，单独调用会死锁）。
- 设计要求只在既有设计语境不足时升级为 `design revise`（会触发关联卡 stale）。

### 6.3 退役判据与定期清理

设计文档是**设计卡的交付物**，活跃期内必须入库（任务 worktree 只物化 tracked 文件；
`release` 门禁对 active L2/L3 卡引用做 approved+hash 硬校验）。活跃文档不适用「不入
git / 随时删除」；可清理的是**退役**文档：

- **退役判据（三条同时满足）**：设计卡 `status ∈ {completed, cancelled}`（终态）；
  文档 meta `status ∈ {approved, superseded, abandoned}` 且**非 living baseline**
  （`meta.living_baseline=true` 的活文档永不退役——如 `docs/shared-surfaces.md`，
  设计 §12.3 明确其例外保留并允许持续更新）；所有引用该设计的任务均为终态
  （`completed` / `cancelled`）。
- **工具**：`python scripts/design_doc_prune.py`（默认 dry-run，只读清单）；
  `--json` 机器读；`--design-id <id>` 单设计；`--apply --design-id <id>` 或
  `--apply --all` 删除退役文档并打印清单（`--apply` 必须显式限定范围，防误删）。
  active 引用 / 缺失文档 / meta 不可解析 / living baseline 一律显式 skip，不猜不删；
  账本不可读时全部判为不可退役（`state_unavailable`，宁可漏删不误删）。
- **执行纪律**：删除是 git 写操作，**必须走维护卡**（claim → `--apply` → done →
  review → merge），不得手工 `rm`/`git rm`；定期（月度）只跑**只读清单**，人工确认后
  再开维护卡。删除后文档仅存于 git 历史，可用
  `git show <删除前 sha>:design/<name> --` 恢复。
- 未登记为设计卡的历史文档（审计报告、旧方案）不属设计绑定门禁面：按引用审计结果
  处置（零功能引用者可出树），迁移另行开卡，不与本流程混用。

