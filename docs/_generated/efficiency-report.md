# 效率对照报表（生成物，勿手改）

> 本文件只登记**稳定面**：指标键 / 目标值 / 判据 / 口径与结论行格式；动态值（当前值 / 达标与否 / phase_gate 取值）不落盘——它们随账本增长变化。
> 实时报表：`python scripts/efficiency_report.py`（`--json` 为机器读）。
> 目标值与判据真源：`orchd/docsgen/generators.py::EFFICIENCY_TARGETS`；实时值唯一数据源：`orchd/facts.py::build_facts` 的 `metrics` / `metrics_scope`（零手填字段）。
> 统计范围：全量账本；本表行键集合 == `facts.metrics` 键集合（集合相等，AC4）。
> 重新生成：`python .orchd/__main__.py docs write --changed orchd/docsgen/generators.py`。

## 1. 指标与目标（稳定面）

| 指标（facts.metrics 键） | 指标 | 目标值 | 判据 | 口径 |
|---|---|---|---|---|
| `amend` | 单卡 amend 次数 | ≤ 2 | 当前值 ≤ 2 ⇒ 达标 | 设计 §7：每卡 amend ≤ 2 次（AMEND 事件数） |
| `done_attempts` | 单卡 done 重试 | ≤ 1 | 当前值 ≤ 1 ⇒ 达标 | 设计 §7：done 目标 1 次（DONE 事件 attempt_count 最大值） |
| `review_bounces` | 单卡审查打回 | ≤ 1 | 当前值 ≤ 1 ⇒ 达标 | 设计 §7：每卡审查打回 ≤ 1 次（verdict=CHANGES_REQUESTED） |
| `verify_s` | verify 耗时 | ≤ 120 | 当前值 ≤ 120 ⇒ 达标 | verify 命令 120s 硬上限（最后一次 DONE 的 verify.elapsed_seconds） |
| `output_bytes` | 账本事件载荷 | ≤ 262144 | 当前值 ≤ 262144 ⇒ 达标 | 设计 §7「对话内大对象数 0」的可判定代理：事件 JSON 总量 ≤ 256 KiB |

## 2. 统计范围与判定口径（稳定面）

目标值全部是**单卡语义**（设计 §7）；判定面按卡归一化，不再使用全账本总量：

- `facts.metrics`：范围合计（全账本 / 单卡 / 批次的总量，兼容面，仅展示不判定）。
- `facts.metrics_scope`：批次判定面 —— `scope`（mode / task_id / task_ids / unknown_task_ids）、`per_task`（逐卡五项）、`summary`（跨卡 mean / median / p90 / max，缺值卡跳过、无值显式 `n/a` 不伪造 0）。
- 判定口径：`summary.max`（默认 max = 最差单卡；合法取值 mean / median / p90 / max）。
- 批次范围选择（`scripts/efficiency_report.py`）：`--batch <source>`（任务注册表 source 精确匹配，含未开卡）、`--since <iso>`（首个事件 ≥ 该时刻的任务）、`--last <n>`（最近事件倒序取前 n 卡）；三者可组合，与 `--task-id` 互斥；空集 / 未知任务输出空行与显式 scope，不伪造 0。

## 3. 批次决策结论行格式（运行时输出，不落盘）

实时报表末尾输出两行机器可读结论（供批次决策引用）；下列缩进示例**不是**本文件的结论，改由 `scripts/efficiency_report.py` 在运行时给出：

```
  phase_gate: CONTINUE | PAUSE_NEXT_PHASE
  phase_gate_unmet: <未达标指标键，逗号分隔；全达标为 ->
```

> 判定规则：任一指标在 `summary.<statistic>` 口径下未达标（当前值未达目标值）⇒ `PAUSE_NEXT_PHASE`（**未达标则暂停下一 phase**，先查根因再继续堆功能，设计 §7）；全部达标 ⇒ `CONTINUE`。`n/a` = 事实缺值（如空批次 / 无 DONE verify 记录）：不可判定，不计入未达标清单。
