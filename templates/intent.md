---
guide_template:
  roles: [architect]
  order: 6
---
# 任务意图（intent）模板 — 注册默认路径

意图文件是「作者需要判断的语义面」，落盘位置 `.orchd/proposals/<slug>.intent.json`
（被 `.orchd/*` 忽略，过程产物不入库）。默认链路：

```bash
python .orchd/__main__.py draft check --intent .orchd/proposals/<slug>.intent.json   # 零写入诊断
python .orchd/__main__.py amend --from-intent .orchd/proposals/<slug>.intent.json --apply
```

`--from-intent` 默认只做 preview（零写入、零 AMEND、零提交）；`--apply` 才写盘，且只有
诊断干净时才写。`amend --register <proposal.json>`（完整提案、恒写盘）是遗留兜底通道，
只在 serial_order 批量信封、或需显式覆盖派生字段时使用（设计决策 D2：intent 保留 `module` /
`files_to_edit` 为作者声明，`--register` 永久保留为旧提案 fallback）。

## 最小形状

```json
{
  "name": "一句话说明做什么（唯一真源，id 缺省由它生成 slug）",
  "brief": "为什么做、做到什么程度；含边界与不做的事",
  "module": "mod-cli",
  "acceptance_criteria": ["可机器验证的验收条件（1-6 条）"],
  "files_to_edit": ["orchd/cli/commands/control/commands.py"],
  "source": "idea:<landed_id>"
}
```

## 验收条件（AC）三分与原子性

AC 是**行为面**的唯一载体。写之前先过三条要求，评审也按同一口径判定：

1. **一条一个原子断言，且能被一个用例整体判红**。
   - 正例：`空输入返回 E002` / `空输入不写审计日志` / `校验失败退出码非 0`——三条独立，哪条红一眼可定位。
   - 反例（一条捆三件事）：`输入为空时返回 E002，且日志不落盘，且退出码非 0`——红的时候说不清是哪段行为挂了。
2. **职责三分**：`acceptance_criteria` 只放**行为/契约断言**；动机、边界、不做的事归 `brief`；跑什么命令判定归 `verify_command`。
   - 反例（三类混写）：`实现 X 且保持向后兼容，跑 pytest tests/test_x.py 通过，理由是需要支持 Y`——AC 与 brief/verify 形成第二真源，评审无法判"哪条标准未满足"。
3. **总长预算**：全组 AC 目标 ≤600 字；超 800 字须在 `brief` 写明为何不可拆（多条契约同源等）。字数只是异常预警，不是硬门——真正的判据是第 1 条。
   - 引擎在 800 字处落 `E029` 告警（warning、终态豁免）：600 是目标线，800 是异常线。

## 字段边界（谁写、谁能被引擎补）

必填——作者判断，引擎不猜：

| 字段 | 含义 | 为什么不可派生 |
| --- | --- | --- |
| `name` | 任务名，同时是 id 的 slug 源 | 语义唯一入口 |
| `brief` | 动机、边界、验收面概述 | 只有作者知道"为什么" |
| `module` | 架构归属（mod-core / mod-cli / ...） | 架构边界，派生会造出第二真源 |
| `acceptance_criteria` | 1-6 条可验证条件（写法见上节「AC 三分与原子性」） | 验收口径是人的裁决 |
| `files_to_edit` | 写集（逐条具体文件，禁目录/通配符） | 写集边界喂 E010/E020/E026 精确成员判定，派生即失守 |

可选——只在 provenance 标 `declared`，不进 master：`why`（为什么现在做）、`scope`（范围裁量说明）。

**卡面下限（warning，不阻断注册）**：L1 实现卡的 `brief` 去空白后不少于 80 字（L1 没有
设计文档兜底，brief 是唯一说清「做什么」的地方，`E062`）；`files_to_read` 里
`priority=must_read` 的条目必须带 `hint`（说明这份文件在卡里承担什么，`E061`），
`reference` 不要求。两类告警对 completed/cancelled 任务一律豁免。

**已完成卡不回填**：卡面下限与读集投影只对「本卡 amend / 注册」生效，不对
completed 的历史卡追溯补写——历史卡的 `brief`/`hint` 缺口按历史豁免，不构成
当前卡片的返工项（完成态的 `files_to_read` 属执行字段，回填需
`force-status --status pending` 重开，代价高于收益）。

引擎派生（缺省补齐，**显式值恒不覆盖**）：`id`（name 的 slug）、`depends_on`（候选）、
`files_to_read`、`exempt_files`、`verify_command`、`estimated_hours`。
`--no-derive verify_command|files_to_read|exempt_files` 显式拒绝该字段的派生，退回 schema 缺省。

其余 schema 字段（`source` / `requires` / `difficulty` / `importance` / `max_attempts` /
`risk_flags` / `require_independent_review` 等）显式写了就按 `declared` 进卡并**保留原值**；
schema 缺省只在字段缺失时补——显式值恒不被缺省覆盖。

**引擎只读字段（intent 不可写）**：`design_tier` / `design_tier_computed` /
`design_tier_effective` / `design_exception` / `design_id` / `design_refs` / `design_note`。
分级与设计引用由引擎按写集算分级、由 `design` 通道写入；intent 写其一即 block 并丢弃该字段
（`overrides` 同样封锁），否则作者可自证低风险跳过 `design_refs` 硬门。确需人工声明分级时
走完整提案 `amend --register`。

## 诊断与 provenance

- `draft check --intent` 与 `amend --from-intent` 共用同一编译路径：block 级诊断（E007/E022/
  E024/E025/E027/E028 等）意味着 `--apply` 不会写盘，master 字节与意图文件原样保留。
- provenance 标注每字段来源：`declared` / `declared:override`（显式覆盖派生值）/
  `derived:<来源>` / `default:schema`。它只出现在响应与 runtime 遥测，**不写进 master**。
- 注册成功只落一行 runtime 侧车遥测（channel / task_ids / source / ok / block_codes /
  derived / defaulted / overrides），不含路径与正文，也不产生 AMEND 事件。
