"""docsgen 效率报告生成叶域（自 generators.py 拆出）。"""
from __future__ import annotations
import json
import pathlib
from typing import Any

def _wrap(name):
    def call(*a, **k):
        from orchd.docsgen import generators as _m
        return getattr(_m, name)(*a, **k)
    return call

_md_cell = _wrap("_md_cell")
_scope_block = _wrap("_scope_block")
_scope_summary = _wrap("_scope_summary")
_summary_value = _wrap("_summary_value")
_format_value = _wrap("_format_value")
_judge = _wrap("_judge")

EFFICIENCY_TARGETS: tuple[dict[str, object], ...] = (
    {"key": "amend", "label": "单卡 amend 次数", "target": "≤ 2", "comparator": "max",
     "limit": 2.0, "unit": "次",
     "source": "设计 §7：每卡 amend ≤ 2 次（AMEND 事件数）"},
    {"key": "done_attempts", "label": "单卡 done 重试", "target": "≤ 1", "comparator": "max",
     "limit": 1.0, "unit": "次",
     "source": "设计 §7：done 目标 1 次（DONE 事件 attempt_count 最大值）"},
    {"key": "review_bounces", "label": "单卡审查打回", "target": "≤ 1", "comparator": "max",
     "limit": 1.0, "unit": "次",
     "source": "设计 §7：每卡审查打回 ≤ 1 次（verdict=CHANGES_REQUESTED）"},
    {"key": "verify_s", "label": "verify 耗时", "target": "≤ 120", "comparator": "max",
     "limit": 120.0, "unit": "s",
     "source": "verify 命令 120s 硬上限（最后一次 DONE 的 verify.elapsed_seconds）"},
    {"key": "output_bytes", "label": "账本事件载荷", "target": "≤ 262144", "comparator": "max",
     "limit": 262144.0, "unit": "B",
     "source": "设计 §7「对话内大对象数 0」的可判定代理：事件 JSON 总量 ≤ 256 KiB"},
)

# ── efficiency 常量（自 generators.py 迁出）──

PHASE_GATE_KEY = "phase_gate"
PHASE_GATE_UNMET_KEY = "phase_gate_unmet"

#: phase_gate 判定的 summary 统计口径（真源；``scripts/efficiency_report.py
#: --statistic`` 可覆盖，合法取值即本元组）。默认 ``max`` = 「最差单卡」口径——
#: 目标值全部是单卡语义（设计 §7），对 max 达标才允许放行下一 phase。
PHASE_GATE_STATISTIC = "max"


def efficiency_rows(facts: dict, statistic: str = PHASE_GATE_STATISTIC) -> list[dict]:
    """由 facts 渲染对照行（当前值 / 目标值 / 达标）；键集与 ``facts["metrics"]`` 双向相等。

    当前值口径（task-metrics-per-card）：facts 带 ``metrics_scope.summary`` 时取
    ``summary[statistic]``（按卡归一化判定值，默认 max = 最差单卡）；否则回退
    ``facts["metrics"]`` 原值（无 metrics_scope 的合成/兼容输入）。两类取值都来自
    facts 派生投影，零手填。

    Raises:
        ValueError: facts 缺 ``metrics``；或指标键集合与 :data:`EFFICIENCY_TARGETS` 不相等
            （facts 新增指标缺阈值 / 目标表存在事实不存在的指标）。
    """
    metrics = facts.get("metrics") if isinstance(facts, dict) else None
    if not isinstance(metrics, dict):
        raise ValueError(
            "facts 缺少 metrics 对象（报表唯一数据源 = orchd/facts.py::build_facts）"
        )
    declared = [str(entry["key"]) for entry in EFFICIENCY_TARGETS]
    missing = sorted(set(metrics) - set(declared))
    stale = sorted(set(declared) - set(metrics))
    if missing or stale:
        raise ValueError(
            "报表行键集合与 facts.metrics 键集合不一致（AC4 要求集合相等）："
            f"facts 新增但缺阈值={missing}；目标表多余={stale}；"
            "请先补 orchd/docsgen/generators.py::EFFICIENCY_TARGETS"
        )
    summary = _scope_summary(facts)
    rows: list[dict] = []
    for entry in EFFICIENCY_TARGETS:
        key = str(entry["key"])
        value = metrics.get(key)
        if summary is not None:
            value = _summary_value(summary, key, statistic)
        rows.append({
            "key": key,
            "label": str(entry["label"]),
            "current": _format_value(value, str(entry["unit"])),
            "target": str(entry["target"]),
            "status": _judge(entry, value),
            "source": str(entry["source"]),
            "raw": value,
        })
    return rows


def phase_gate(rows: list[dict]) -> tuple[str, list[str]]:
    """批次决策结论（AC3）：任一 ``FAIL`` ⇒ ``PAUSE_NEXT_PHASE``，否则 ``CONTINUE``。

    判定对象 = 入参行的达标列；行的当前值由 :func:`efficiency_rows` 按
    ``metrics_scope.summary[statistic]``（缺省 max）构造，因此本判定**按卡归一化**
    （不再使用全账本总量）——总量列仍可经 ``facts["metrics"]`` / summary 分布表查看。
    """
    unmet = [str(row["key"]) for row in rows if row["status"] == "FAIL"]
    return ("PAUSE_NEXT_PHASE" if unmet else "CONTINUE"), unmet


def _criterion(entry: dict[str, object]) -> str:
    """判据文字（稳定面）：与 :func:`_judge` 同一比较器，不含任何实时值。"""
    op = "≤" if entry["comparator"] == "max" else "≥"
    limit = float(entry["limit"])  # type: ignore[arg-type]
    text = str(int(limit)) if limit == int(limit) else f"{limit:.1f}"
    return f"当前值 {op} {text} ⇒ PASS"


def _summary_cell(value: object) -> str:
    """summary 分布单元格：整数去小数、浮点保 3 位、缺值 ``n/a``。"""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return "n/a"
    number = float(value)
    return str(int(number)) if number == int(number) else f"{number:.3f}"


def _scope_text(facts: dict) -> str:
    """统计范围描述（实时面）：批次 / 单卡 / 全量三态。"""
    scope = _scope_block(facts).get("scope")
    info = scope if isinstance(scope, dict) else {}
    mode = str(info.get("mode") or "")
    if mode == "batch":
        raw_ids = info.get("task_ids")
        ids: list = raw_ids if isinstance(raw_ids, list) else []
        unknown = info.get("unknown_task_ids")
        if not isinstance(unknown, list):
            unknown = []
        text = f"批次（{len(ids)} 卡）"
        if unknown:
            text += f"，其中 {len(unknown)} 卡无账本事件（空行）"
        return text
    top_scope = facts.get("scope")
    task_id = top_scope.get("task_id") if isinstance(top_scope, dict) else None
    return f"单卡 `{task_id}`" if task_id else "全量账本"


def render_efficiency_report(facts: dict, statistic: str = PHASE_GATE_STATISTIC) -> str:
    """渲染**实时**对照报表（当前值 / 目标值 / 达标 + 分布 + 结论行）——运行时输出，不落盘。

    数值随账本增长变化，落盘会破坏 ``docs check`` 的「落盘 == 生成器输出」全等判据；
    生成物只保留稳定面，见 :func:`render_efficiency_doc`。

    当前值与 ``phase_gate`` 判定均按 ``metrics_scope.summary[statistic]``（缺省 max =
    最差单卡）取值，不再使用全账本总量；总量与跨卡分布分别在
    ``facts["metrics"]`` 与第 2 节分布表呈现。
    """
    rows = efficiency_rows(facts, statistic=statistic)
    gate, unmet = phase_gate(rows)
    scope_block = _scope_block(facts)
    raw_scope = scope_block.get("scope")
    scope_info: dict = raw_scope if isinstance(raw_scope, dict) else {}
    summary = scope_block.get("summary")
    if not isinstance(summary, dict):
        summary = None
    per_task = scope_block.get("per_task")
    if not isinstance(per_task, dict):
        per_task = None
    metric_keys = [str(entry["key"]) for entry in EFFICIENCY_TARGETS]

    def _stat_of(key: str, stat: str) -> object:
        entry = summary.get(key) if summary else None
        return entry.get(stat) if isinstance(entry, dict) else None
    lines = [
        "# 效率对照报表（实时快照，时点数据）",
        "",
        "> 数据源：`orchd/facts.py::build_facts` 的 `metrics` / `metrics_scope` 派生投影"
        "（L0 唯一事实生产入口，报表不含任何手工填写的当前值）。",
        "> 目标值 = `orchd/docsgen/generators.py::EFFICIENCY_TARGETS` 常量表（阈值定义）；"
        "达标 = 当前值 vs 目标值。",
        f"> 统计范围：{_scope_text(facts)}；判定口径：`summary.{statistic}`"
        "（默认 max = 最差单卡，`--statistic` 可配置 mean / median / p90）。",
        "> 行键集合 == `facts.metrics` 键集合（集合相等，AC4）；当前值不再使用全账本总量。",
        "> 本文件是**运行时快照**（数值随账本变化），不入库当生成物；"
        "稳定面生成物见 `docs/_generated/efficiency-report.md`。",
        "",
        "## 1. 对照表（当前值 / 目标值 / 达标与否）",
        "",
        "| 指标（facts.metrics 键） | 当前值 | 目标值 | 达标 | 口径 |",
        "|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            f"| `{row['key']}` | {row['current']} | {row['target']} "
            f"| {row['status']} | {row['label']}：{_md_cell(row['source'])} |"
        )
    if summary is not None:
        lines += [
            "",
            "## 2. 跨卡分布（metrics_scope.summary）",
            "",
            "| 统计 | " + " | ".join(f"`{key}`" for key in metric_keys) + " |",
            "|---|" + "---|" * len(metric_keys),
        ]
        for stat in ("mean", "median", "p90", "max", "count"):
            lines.append(
                f"| {stat} | "
                + " | ".join(_summary_cell(_stat_of(key, stat)) for key in metric_keys)
                + " |"
            )
        lines += [
            "",
            "> `count` = 该指标有可判定值的卡数；缺值卡（如无 DONE verify 记录）跳过，"
            "不伪造 0。",
        ]
    if per_task is not None and scope_info.get("task_ids") is not None:
        lines += [
            "",
            "## 3. 逐卡明细（metrics_scope.per_task）",
            "",
            "| 任务 | " + " | ".join(metric_keys) + " |",
            "|---|" + "---|" * len(metric_keys),
        ]
        for task_key in scope_info["task_ids"]:
            task_row = per_task.get(str(task_key))
            cells = " | ".join(
                _format_value(task_row.get(key), "") if isinstance(task_row, dict) else "n/a"
                for key in metric_keys
            )
            lines.append(f"| {task_key} | {cells} |")
    lines += [
        "",
        "## 4. 批次决策结论（机器可读，供批次决策引用）",
        "",
        f"{PHASE_GATE_KEY}: {gate}",
        f"{PHASE_GATE_UNMET_KEY}: {', '.join(unmet) if unmet else '-'}",
        "",
        f"> 判据：任一指标在 `summary.{statistic}` 口径下 `FAIL`（未达目标值）⇒ "
        "`PAUSE_NEXT_PHASE`（**未达标则暂停下一 phase**，先查根因再继续堆功能，设计 §7）；"
        "全部 `PASS` ⇒ `CONTINUE`。",
        "> `n/a` = 事实缺值（如空批次 / 无 DONE verify 记录）：不可判定，不计入未达标清单。",
        "",
    ]
    return "\n".join(lines)


def render_efficiency_doc(facts: dict) -> str:
    """渲染**幂等**生成物正文：只落结构 / 目标值 / 判据 / 口径 + 结论行格式。

    动态面（当前值 / 达标 / ``phase_gate`` 取值）一律不落盘——它们随账本增长变化，
    落盘会让 ``docs check`` 的全等判据随时漂移；实时报表由
    ``scripts/efficiency_report.py`` 在运行时输出（AC1 / AC3 能力不丢）。

    Raises:
        ValueError: 指标键集合与 :data:`EFFICIENCY_TARGETS` 不相等（AC4 fail-closed；
            此处只做键集合校验，不落任何数值）。
    """
    rows = efficiency_rows(facts)  # 键集合同等校验 + 稳定列（label / target / source）
    by_key = {str(row["key"]): row for row in rows}
    raw_scope = facts.get("scope")
    scope: dict = raw_scope if isinstance(raw_scope, dict) else {}
    task_id = scope.get("task_id")
    scope_text = f"单卡 `{task_id}`" if task_id else "全量账本"
    lines = [
        "# 效率对照报表（生成物，勿手改）",
        "",
        "> 本文件只登记**稳定面**：指标键 / 目标值 / 判据 / 口径与结论行格式；动态值"
        "（当前值 / 达标与否 / phase_gate 取值）不落盘——它们随账本增长变化。",
        "> 实时报表：`python scripts/efficiency_report.py`（`--json` 为机器读）。",
        "> 目标值与判据真源：`orchd/docsgen/generators.py::EFFICIENCY_TARGETS`；"
        "实时值唯一数据源：`orchd/facts.py::build_facts` 的 `metrics` / `metrics_scope`"
        "（零手填字段）。",
        f"> 统计范围：{scope_text}；本表行键集合 == `facts.metrics` 键集合（集合相等，AC4）。",
        "> 重新生成：`python .orchd/__main__.py docs write --changed "
        "orchd/docsgen/generators.py`。",
        "",
        "## 1. 指标与目标（稳定面）",
        "",
        "| 指标（facts.metrics 键） | 指标 | 目标值 | 判据 | 口径 |",
        "|---|---|---|---|---|",
    ]
    for entry in EFFICIENCY_TARGETS:
        row = by_key[str(entry["key"])]
        limit = float(entry["limit"])  # type: ignore[arg-type]
        bound = str(int(limit)) if limit == int(limit) else f"{limit:.1f}"
        symbol = "≤" if entry["comparator"] == "max" else "≥"
        lines.append(
            f"| `{row['key']}` | {_md_cell(row['label'])} | {row['target']} "
            f"| 当前值 {symbol} {bound} ⇒ 达标 | {_md_cell(row['source'])} |"
        )
    lines += [
        "",
        "## 2. 统计范围与判定口径（稳定面）",
        "",
        "目标值全部是**单卡语义**（设计 §7）；判定面按卡归一化，不再使用全账本总量：",
        "",
        "- `facts.metrics`：范围合计（全账本 / 单卡 / 批次的总量，兼容面，仅展示不判定）。",
        "- `facts.metrics_scope`：批次判定面 —— `scope`（mode / task_id / task_ids / "
        "unknown_task_ids）、`per_task`（逐卡五项）、`summary`（跨卡 mean / median / p90 / "
        "max，缺值卡跳过、无值显式 `n/a` 不伪造 0）。",
        f"- 判定口径：`summary.{PHASE_GATE_STATISTIC}`（默认 max = 最差单卡；"
        "合法取值 mean / median / p90 / max）。",
        "- 批次范围选择（`scripts/efficiency_report.py`）：`--batch <source>`（任务注册表 "
        "source 精确匹配，含未开卡）、`--since <iso>`（首个事件 ≥ 该时刻的任务）、"
        "`--last <n>`（最近事件倒序取前 n 卡）；三者可组合，与 `--task-id` 互斥；"
        "空集 / 未知任务输出空行与显式 scope，不伪造 0。",
        "",
        "## 3. 批次决策结论行格式（运行时输出，不落盘）",
        "",
        "实时报表末尾输出两行机器可读结论（供批次决策引用）；下列缩进示例**不是**本文件的"
        "结论，改由 `scripts/efficiency_report.py` 在运行时给出：",
        "",
        "```",
        f"  {PHASE_GATE_KEY}: CONTINUE | PAUSE_NEXT_PHASE",
        f"  {PHASE_GATE_UNMET_KEY}: <未达标指标键，逗号分隔；全达标为 ->",
        "```",
        "",
        "> 判定规则：任一指标在 `summary.<statistic>` 口径下未达标（当前值未达目标值）⇒ "
        "`PAUSE_NEXT_PHASE`（**未达标则暂停下一 phase**，先查根因再继续堆功能，设计 §7）；"
        "全部达标 ⇒ `CONTINUE`。`n/a` = 事实缺值（如空批次 / 无 DONE verify 记录）："
        "不可判定，不计入未达标清单。",
        "",
    ]
    return "\n".join(lines)
