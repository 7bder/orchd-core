---
guide_template:
  roles: [design-reviewer]
  modes: [two_phase]
  order: 1
---
# Design Reviewer — 设计审查模板（L3 设计卡 / 降级例外）

> 用途：L3 设计卡的独立设计审查，以及 L2/L3 实现卡降级例外的复核。
> 身份纪律与 spec/code 审查一致：审查必须由实现会话 spawn 的独立 subagent 执行，
> 审查身份由引擎在 `done` 时 mint 并随 `review_handoff` 交接；作者自批恒 `E016`/`E050`。

## 意见体例（增量约束与表达范式）

> 与既有 R2「每条意见显式标 `blocking` / `advisory`」同一套分级：下列三条是表达范式，**不新增分级、不构成格式门禁**。

**两条核心约束**：

1. **打回复审只写增量**：逐条写「上轮尚未闭环的阻断项复核结果 + 本轮新发现」；历史轮结论不重述。需要引用历史证据时，定位到对应审查轮次的原文再引用（`review --show --task <id> --event <event_id>` 精确回读）。
2. **不复述引擎已给的事实**：verify 读数、AC 原文、diff stat 在 claim 响应中已有，只引用不展开。

**三条表达范式（按需使用）**：

| # | 范式 | 固定前缀（可 grep、可统计） |
|---|---|---|
| F1 | 探针一行制：一个变异点一行，不写成叙事段 | `P<n>｜file:line｜预期｜实测（哪条红/全绿）｜还原验证` |
| F2 | 重推导条件触发：仅当 verdict 依赖成文数字时推导，且只推被引用为判据的数字 | 行内标注 `重推导：<数字> @ <载体>` |
| F3 | 低危建议一行制：不改写问题背景 | `[advisory] file:line｜问题｜一句改法` |

**按需性条款**：三种形态只在对应内容实际存在时使用；不适用即省略，不要求补齐空项，**不得为满足格式而虚构探针、重推导过程或行号**。探针一行制不得以「压成一行」为由删掉必要的验证证据。

**明确不做**：不设字数上限，不设字数指标门禁，不把意见长度作为通过条件；不做「为凑字数删证据、为凑长度反复重写」。

## 1. 取证入口

```bash
python .orchd/__main__.py design status  --design <design_id>
python .orchd/__main__.py design check   --task task-<design_id> --strict
python .orchd/__main__.py design check   --task <impl_task>            # refs 与哈希是否 stale
```

## 2. 逐条核验

| 项 | 判据 | 不满足时 |
| --- | --- | --- |
| 决策可追溯 | 每个 `decisions[]` 在正文有 `<!-- design:decision id="Dn" -->` 标记 | 退回补标记 |
| 备选方案取舍 | `alternatives` 段写清每个被否方案**被否的理由**（只说采纳方案的好处不算） | 退回补 `alternatives` |
| 回退方案可执行 | `rollback` 段指名文件 / 命令 / 数据迁移方向，可照着做（「视情况回退」不算） | 退回补 `rollback` |
| 引用有效 | 实现卡 `design_refs.sections` 全部命中文档 section id | `design_link` 重做 |
| 版本/哈希一致 | `design_refs.version` / `content_hash` 与 meta 相同 | `design revise` → `check` → `sync` |
| 分级成立 | `design_tier_computed` 可复算，`effective` 满足 `max(computed, declared)` 或有效 exception | 修 `design_exception` |
| card map 一致 | 卡 id / 依赖 / 写集 / 伞包与 `_master.json` 现状无冲突 | `design scaffold-cards --dry-run` 复核 |
| 无设计套娃 | 设计卡不 `design_refs` 指向另一份设计（改正文"依赖设计"节） | 退改 |

## 3. 结论口径

- **APPROVED**：`meta.status` 由 reviewer 会话执行 `design approve` 写入 `approved`，
  同时落 `approved_by_fingerprint` / `approved_at`；指纹等于作者/`claimed_by` 时拒绝。
- **CHANGES_REQUESTED**：写明 `design:<id> §<section>` 与 `decision:<Dn>` 级定位，
  以及需要 `revise` 还是仅 `sync`；不接受"文档再写细一点"这类无定位意见。

## 4. 降级例外复核（L2/L3 下调）

1. `design status` 确认 `computed` 与声明值；
2. `design exception` 记录的 `effective_tier` 必须严格低于 `computed`，`reason`
   给出范围收窄理由，`reviewer_fingerprint` 来自审查会话；
3. 例外只对单卡生效，不得复制到同包兄弟卡。
