---
guide_template:
  roles: [architect]
  order: 6
---
# 任务提案（proposal）模板 — 注册唯一入口

提案是「作者需要判断的语义面」，落盘位置 `.orchd/proposals/<id>.json`
（被 `.orchd/*` 忽略，过程产物不入库）。唯一注册链路：

```bash
python .orchd/__main__.py draft check --proposal .orchd/proposals/<id>.json   # 零写入诊断 + confirm_token
python .orchd/__main__.py amend --register .orchd/proposals/<id>.json --confirm-token <token>
```

`draft check --proposal` 与 `amend --register` 跑同一套结构 / 质量 / source / 设计门禁：
check 绿灯而 register 红灯属于缺陷。`--confirm-token` 是提案文件字节 sha256 前 12 位，
改一字节即过期；令牌必须来自用户消息，沉默 / 未表态 / 推定同意均不构成确认。

## 最小形状

```json
{
  "name": "一句话说明做什么（id 缺省由它生成 task-<slug>）",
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
3. **总长预算**：全组 AC 目标 ≤600 字；超 800 字须在 `brief` 写明为何不可拆（多条契约同源等）。

## 字段边界（谁写、谁能被引擎补）

必填——作者判断，引擎不猜：

| 字段 | 含义 | 为什么不可派生 |
| --- | --- | --- |
| `name` | 任务名，同时是 id 的 slug 源 | 语义唯一入口 |
| `brief` | 动机、边界、验收面概述 | 只有作者知道"为什么" |
| `module` | 架构归属（mod-core / mod-cli / ...） | 架构边界，派生会造出第二真源 |
| `acceptance_criteria` | 1-6 条可验证条件 | 验收口径是人的裁决 |
| `files_to_edit` | 写集（逐条具体文件，禁目录/通配符） | 写集边界喂 E010/E020/E026 精确成员判定 |

可选：`why`（为什么现在做）、`scope`（范围裁量说明）——不进 master、不参与字段推导。

**引擎所有权字段（提案不可写）**：`design_tier` / `design_tier_computed` /
`design_tier_effective` / `design_exception`。分级由引擎按写集计算，降档走
`design exception` 通道；提案携带即 `E007 engine_owned_field`。
`design_id` / `design_refs` / `design_note` 可携带，由注册门禁校验。

**L1 设计载体（v2 六行码块）**：无 `design_refs` 的实现卡必须写 `design_note`，
固定六行、固定顺序、总预算 560 字符：

```
C: 一句话决定（≤80，陈述句，含对象与动作）
W: 触发条件/失败模式（≤140，含路径或数量）
R: 选项A — 选它会怎样; 选项B — 选它会怎样（1–3 条，≤200）
B: 不做什么; 不碰什么（1–3 条，≤120）
F: 什么可观测证据会推翻它（≤140，含路径/命令/指标）
U: 回退动作（≤100，禁单词 revert/回滚）
```

`;` 分条，`—` 分因；`R` 每条必须带否决理由（≥8 字），`F` 必须可观测。
旧四段 JSON 对象（problem/decision/alternatives/rollback）只读兼容，新写入一律 v2。

引擎派生（缺省补齐，**显式值恒不覆盖**）：`id`（name 的 slug）、`depends_on`（候选）、
`files_to_read`、`exempt_files`、`verify_command`、`estimated_hours`。
`--no-derive verify_command|files_to_read|exempt_files` 显式拒绝该字段的派生，退回 schema 缺省。

其余 schema 字段（`source` / `requires` / `difficulty` / `importance` / `max_attempts` /
`risk_flags` / `require_independent_review` 等）显式写了就保留原值；schema 缺省只在
字段缺失时补。

## 诊断、幂等与遥测

- `draft check --proposal` 零写入：block 级诊断（E007/E022/E024/E025/E027/E028/E059 等）
  意味着 `amend --register` 不会写盘，master 字节与提案文件原样保留。
- 同 id 且语义等价的重放是幂等 no-op：`already_registered`、零写盘、无 AMEND、无提交；
  语义不一致返回 `E007` + `diff_fields`，改卡走 `amend --task` 更新通道。
- 注册成功只落一行 runtime 侧车遥测（channel / task_ids / source / ok / block_codes /
  confirm_token / proposal_digest / derived / defaulted / overrides），不含路径与正文，
  也不产生 AMEND 事件。
