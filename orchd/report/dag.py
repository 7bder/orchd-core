"""report — DAG 并行度量域（结构 CPM：关键路径 / 时差 / 波次剖面）。

来源：``design/dag-metrics-design-20261118.md`` §4.1 / §4.4（卡 ``task-dag-metrics-core``）。

本域只做**只读派生**：不改任何既有行为、不新增 schema 字段、不参与门禁判定。
落点选 ``report`` 而非 ``pool``：``pool.py`` 处于 ``request`` 热路径，``report`` 是既有
包且已有 ``checks → pool`` 先例，依赖方向 ``report → pool`` 无环。

纯函数边界（零 IO / 零 ``now()`` / 零文件系统，参数化测试面）：
:func:`build_graph` / :func:`topological_order` / :func:`forward_backward` /
:func:`critical_path` / :func:`wave_profile`。
唯一 IO 适配 :func:`load_dag_audit`：``Store`` replay + ``pool.build_pool`` 就绪数，
异常一律降级为 ``skipped``，不抛。

实测口径（卡 ``task-dag-metrics-empirical``，设计 §4.2 / §4.3）：
:func:`load_dag_empirical` 读 ``store.backend.read_events()``（只读归档，不改
``orchd/ledger/``）——逐段配对 ``CLAIMED → 下一个 DONE`` 得 ``active_s``（多段认领
必须逐段求和，只取最后一次会系统性低估）；完成时刻取最后一次
``REVIEW_SUBMITTED(APPROVED)``，缺失回退最后一次 ``DONE`` 并把口径写进 ``basis``；
负时长与不可解析时间戳分别计数上报（禁止 ``abs()``）。``load_dag_audit`` 把该段
并入 ``empirical``，其异常只降级本段、不拖垮结构面。

口径四条（与设计 §4.1 对齐）：

1. **权重缺省**：``estimated_hours`` 缺失 / 非数 / ≤0 → ``default_weight``（1.0h），
   且 id 必须进 ``defaulted_weight_task_ids`` 与输出计数——缺省不记账即静默失真。
2. **悬空依赖**：指向不存在 id 的边从边集剔除，记 ``anomalies.dangling_dependencies``，
   被引用节点仍参与 CPM（不剔除会让图对未知节点 KeyError）。
3. **有环**：整体 ``skipped=True, reason="dependency_cycle"`` + ``detail.cycle``，
   **不输出部分 CPM**——部分结果比没有结果更危险。
4. **零时差判定**：``|slack| < 1e-9``；关键路径重建在同 ``EF`` 多支时按 id 取一支，
   保证确定性输出。

时差口径（唯一关键链口径）：关键链上的节点 `slack` 恒为 0；链外节点报
「距完工裕量」= ``total_hours - EF(v)``。链外节点的后续不主导完工时刻，其裕量即
可整段后移的量；该口径与「零时差链 = 关键路径」互为补充，比逐节点标准
total float 更适合回答「哪些卡能动、能动多久」。
"""

from __future__ import annotations

import heapq
import math
from datetime import datetime, timezone
from typing import Any

from orchd.contracts.events import STATUS_PENDING, TERMINAL_STATUSES
from orchd.contracts.task_schema import (
    DEPENDS_ON_FIELD,
    ESTIMATED_HOURS_FIELD,
    ID_FIELD,
)

#: 缺省权重（设计 D4：缺省 1.0h 且必须显式记账）。
DEFAULT_WEIGHT = 1.0
#: 点权字段真源（复用 schema 常量，禁手写字符串）。
WEIGHT_FIELD = ESTIMATED_HOURS_FIELD
#: ``scope`` 合法取值：``all``（含终态）/ ``open``（仅非终态）。
SCOPE_ALL = "all"
SCOPE_OPEN = "open"
_SCOPES = (SCOPE_ALL, SCOPE_OPEN)
_EPS = 1e-9
_TOP_LIMIT = 5
_ROUND = 6


def _task_id(task: dict[str, Any]) -> str:
    value = task.get(ID_FIELD)
    return "" if value is None else str(value)


def _status_of(state: dict[str, Any] | None, task_id: str) -> str:
    """取任务状态；``state`` 既接受 :class:`TaskState` 也接受同形 dict（测试便利）。"""
    entry = (state or {}).get(task_id)
    status = None
    if isinstance(entry, dict):
        status = entry.get("status")
    else:
        status = getattr(entry, "status", None)
    return str(status or STATUS_PENDING)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _weight_of(
    task: dict[str, Any], weight_field: str, default_weight: float
) -> tuple[float, bool]:
    """返回 ``(权重, 是否缺省补数)``；非数 / ≤0 一律补 ``default_weight`` 并记账。"""
    raw = task.get(weight_field)
    if (not isinstance(raw, (int, float))
            or isinstance(raw, bool) or float(raw) <= 0):
        return float(default_weight), True
    return float(raw), False


def build_graph(
    tasks: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
    *,
    scope: str = SCOPE_ALL,
    default_weight: float = DEFAULT_WEIGHT,
    weight_field: str = WEIGHT_FIELD,
) -> dict[str, Any]:
    """由 ``tasks[]`` 构建度量图（节点=卡，边=``depends_on``，点权=计划工时）。

    ``scope="all"``（缺省，设计 D5）含终态卡；``scope="open"`` 只留非终态卡——
    后者的边若指向被排除的终态卡则剔除（**不记悬空**，因为节点确实存在）。

    Args:
        tasks: ``_master.json`` 的 ``tasks[]`` 定义列表。
        state: ``{task_id: TaskState}``；仅用于 ``scope`` 过滤，缺省视为 pending。
        scope: ``"all"`` / ``"open"``。
        default_weight: 权重缺省值（设计 D4）。
        weight_field: 点权字段名。

    Returns:
        图字典（内部结构，供四个纯函数消费）：
        ``nodes`` / ``statuses`` / ``edges`` / ``successors`` / ``predecessors`` /
        ``defaulted_task_ids`` / ``dangling_dependencies`` / ``task_count`` /
        ``scope`` / ``weight_field`` / ``default_weight``。

    Raises:
        ValueError: ``scope`` 非法（参数契约，不是运行时异常降级面）。
    """
    if scope not in _SCOPES:
        raise ValueError(f"scope 必须是 {_SCOPES} 之一，实际 {scope!r}")

    all_ids: set[str] = {tid for tid in (_task_id(task) for task in tasks) if tid}
    nodes: dict[str, float] = {}
    statuses: dict[str, str] = {}
    defaulted: list[str] = []

    for task in tasks:
        tid = _task_id(task)
        if not tid or tid in nodes:
            continue  # 空 id / 重复 id（后者不覆盖前者）
        status = _status_of(state, tid)
        if scope == SCOPE_OPEN and status in TERMINAL_STATUSES:
            continue
        weight, is_default = _weight_of(task, weight_field, default_weight)
        nodes[tid] = weight
        statuses[tid] = status
        if is_default:
            defaulted.append(tid)

    edges: list[list[str]] = []
    dangling: list[dict[str, str]] = []
    seen_edges: set[tuple[str, str]] = set()
    seen_dangling: set[tuple[str, str]] = set()

    for task in tasks:
        tid = _task_id(task)
        if tid not in nodes:
            continue
        deps = task.get(DEPENDS_ON_FIELD) or []
        if not isinstance(deps, (list, tuple)):
            continue
        for raw_dep in deps:
            dep_id = "" if raw_dep is None else str(raw_dep)
            if not dep_id:
                continue
            if dep_id not in all_ids:
                key_d = (tid, dep_id)
                if key_d not in seen_dangling:
                    seen_dangling.add(key_d)
                    dangling.append({"task_id": tid, "depends_on": dep_id})
                continue  # 悬空边剔除，被引用节点不参与（它本身不存在）
            if dep_id not in nodes:
                continue  # scope 外节点：边剔除，不记悬空
            key_e = (dep_id, tid)
            if key_e in seen_edges:
                continue
            seen_edges.add(key_e)
            edges.append([dep_id, tid])

    successors: dict[str, list[str]] = {tid: [] for tid in nodes}
    predecessors: dict[str, list[str]] = {tid: [] for tid in nodes}
    for dep_id, tid in edges:
        successors[dep_id].append(tid)
        predecessors[tid].append(dep_id)
    for tid in nodes:
        successors[tid].sort()
        predecessors[tid].sort()

    return {
        "nodes": nodes,
        "statuses": statuses,
        "edges": edges,
        "successors": successors,
        "predecessors": predecessors,
        "defaulted_task_ids": defaulted,
        "dangling_dependencies": dangling,
        "task_count": len(nodes),
        "scope": scope,
        "weight_field": weight_field,
        "default_weight": float(default_weight),
    }


def topological_order(graph: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Kahn 拓扑排序（同层按 id 字典序出队 ⇒ 输出确定）。

    Returns:
        ``(order, cycle_ids)``：无环时 ``order`` 含全部节点、``cycle_ids`` 为空；
        有环时 ``order`` 只含已解出的部分、``cycle_ids`` 为未解出节点（按 id 排序）。
        调用方见 ``cycle_ids`` 非空即整体 ``skipped``，**不使用部分 order**。
    """
    nodes: dict[str, float] = graph["nodes"]
    successors: dict[str, list[str]] = graph["successors"]
    indegree = {tid: len(graph["predecessors"][tid]) for tid in nodes}
    ready = [tid for tid in nodes if indegree[tid] == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        tid = heapq.heappop(ready)
        order.append(tid)
        for nxt in successors[tid]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)
    cycle_ids = sorted(set(nodes) - set(order))
    return order, cycle_ids


def wave_profile(graph: dict[str, Any]) -> dict[str, Any]:
    """波次剖面：按拓扑层次统计每波可并行就绪卡数。

    层级 ``level(v) = 0``（无前驱）或 ``max(level(前驱)) + 1``；同层即「理论上
    可同时开工」的一波。有环时只统计可解出的层（调用方已整体 skipped）。
    """
    nodes: dict[str, float] = graph["nodes"]
    successors: dict[str, list[str]] = graph["successors"]
    indegree = {tid: len(graph["predecessors"][tid]) for tid in nodes}
    current = sorted(tid for tid in nodes if indegree[tid] == 0)
    waves: list[int] = []
    while current:
        waves.append(len(current))
        nxt_level: list[str] = []
        for tid in current:
            for nxt in successors[tid]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    nxt_level.append(nxt)
        current = sorted(nxt_level)
    return {
        "count": len(waves),
        "ready_per_wave": waves,
        "widest_wave": max(waves) if waves else 0,
    }


def forward_backward(
    graph: dict[str, Any], order: list[str]
) -> dict[str, Any]:
    """前向推 ``ES/EF``、后向推 ``LS/LF``。

    前向：``ES = max(EF(前驱))``（无前驱为 0），``EF = ES + weight``，
    ``total_hours = max(EF)``。
    后向：无后继节点 ``LF = total_hours``，否则 ``LF = min(LS(后继))``，
    ``LS = LF - weight``。
    """
    nodes: dict[str, float] = graph["nodes"]
    predecessors: dict[str, list[str]] = graph["predecessors"]
    successors: dict[str, list[str]] = graph["successors"]
    es: dict[str, float] = {}
    ef: dict[str, float] = {}
    for tid in order:
        start = max((ef[pred] for pred in predecessors[tid]), default=0.0)
        es[tid] = start
        ef[tid] = start + nodes[tid]
    total = max(ef.values(), default=0.0)
    ls: dict[str, float] = {}
    lf: dict[str, float] = {}
    for tid in reversed(order):
        if not successors[tid]:
            lf[tid] = total
        else:
            lf[tid] = min(ls[nxt] for nxt in successors[tid])
        ls[tid] = lf[tid] - nodes[tid]
    return {
        "es": es,
        "ef": ef,
        "ls": ls,
        "lf": lf,
        "total_hours": round(total, _ROUND),
        "edge_count": len(graph["edges"]),
    }


def critical_path(
    graph: dict[str, Any], schedule: dict[str, Any]
) -> dict[str, Any]:
    """由进度表重建**唯一**关键链（零时差链）。

    终点取无后继节点中 ``EF`` 最大者；同 ``EF`` 按 id 降序取一支（确定性）。
    反向沿「前驱 ``EF`` == 当前 ``ES``」的约束者回溯，同值同样按 id 降序取一支。
    """
    nodes: dict[str, float] = graph["nodes"]
    predecessors: dict[str, list[str]] = graph["predecessors"]
    successors: dict[str, list[str]] = graph["successors"]
    es: dict[str, float] = schedule["es"]
    ef: dict[str, float] = schedule["ef"]
    if not nodes:
        return {"task_ids": [], "total_hours": 0.0, "edge_count": 0}
    sinks = [tid for tid in nodes if not successors[tid]]
    pool = sinks or list(nodes)
    end = max(pool, key=lambda tid: (ef.get(tid, 0.0), tid))
    chain: list[str] = [end]
    current = end
    while predecessors[current]:
        candidates = [
            pred for pred in predecessors[current]
            if abs(ef.get(pred, 0.0) - es[current]) < _EPS
        ]
        if not candidates:
            break
        current = max(candidates, key=lambda tid: (ef.get(tid, 0.0), tid))
        chain.append(current)
    chain.reverse()
    return {
        "task_ids": chain,
        "total_hours": round(float(schedule["total_hours"]), _ROUND),
        "edge_count": max(len(chain) - 1, 0),
    }


def _slack_values(
    graph: dict[str, Any], schedule: dict[str, Any], chain: list[str]
) -> dict[str, float]:
    """唯一关键链口径的逐节点时差（链上 0；链外 ``total_hours - EF``）。"""
    total = float(schedule["total_hours"])
    on_chain = set(chain)
    values: dict[str, float] = {}
    for tid in graph["nodes"]:
        if tid in on_chain:
            values[tid] = 0.0
        else:
            values[tid] = round(max(total - float(schedule["ef"].get(tid, 0.0)), 0.0), _ROUND)
    return values


def slack_profile(
    graph: dict[str, Any], schedule: dict[str, Any], chain: list[str]
) -> dict[str, Any]:
    """聚合时差视图（``min`` / ``max`` / ``mean`` / 零时差链 / 最宽裕 top 列表）。"""
    values = _slack_values(graph, schedule, chain)
    if not values:
        return {
            "min_hours": 0.0,
            "max_hours": 0.0,
            "mean_hours": 0.0,
            "zero_slack_task_ids": [],
            "top": [],
        }
    ordered = sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))
    top = [
        {"task_id": tid, "slack_hours": round(hours, _ROUND)}
        for tid, hours in ordered if hours > _EPS
    ][:_TOP_LIMIT]
    return {
        "min_hours": round(min(values.values()), _ROUND),
        "max_hours": round(max(values.values()), _ROUND),
        "mean_hours": round(sum(values.values()) / len(values), _ROUND),
        "zero_slack_task_ids": sorted(tid for tid, hours in values.items() if abs(hours) < _EPS),
        "top": top,
    }


def _ready_now(
    tasks: list[dict[str, Any]], state: dict[str, Any] | None
) -> int:
    """就绪池长度（复用 ``pool.build_pool``，不写第二套就绪判定）。"""
    try:
        from orchd.pool import build_pool

        return len(build_pool(tasks, state or {}))
    except Exception:  # noqa: BLE001 - 就绪数属附加读数，失败不拖垮整卡
        return 0


def load_dag_audit(
    store: Any,
    tasks: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
    *,
    scope: str = SCOPE_ALL,
    default_weight: float = DEFAULT_WEIGHT,
    weight_field: str = WEIGHT_FIELD,
    ready_now: int | None = None,
) -> dict[str, Any]:
    """结构 DAG 度量（唯一 IO 适配点，异常一律降级 ``skipped``）。

    Args:
        store: ledger ``Store``；``state`` 缺省时用它 ``replay()`` 取状态。
        tasks: ``_master.json`` 的 ``tasks[]``。
        state: 可选，已 replay 好的 ``{task_id: TaskState}``（避免重复 replay）。
        scope: ``"all"`` / ``"open"``。
        default_weight: 缺省权重。
        weight_field: 点权字段。
        ready_now: 可选，显式覆盖就绪数（缺省复用 ``pool.build_pool``）。

    Returns:
        ``{"skipped": False, "scope": {...}, "structural": {...}, "anomalies": {...}}``；
        有环时 ``{"skipped": True, "reason": "dependency_cycle", "detail": {...}}``；
        计算异常 ``{"skipped": True, "reason": "computation_error", "detail": {...}}``。
        不写盘、不抛异常、无 exit code。
    """
    try:
        if state is None:
            state = store.replay()
        graph = build_graph(
            tasks,
            state,
            scope=scope,
            default_weight=default_weight,
            weight_field=weight_field,
        )
        order, cycle_ids = topological_order(graph)
        scope_view = {
            "mode": graph["scope"],
            "task_count": graph["task_count"],
            "ready_now": _ready_now(tasks, state) if ready_now is None else int(ready_now),
            "weight_field": graph["weight_field"],
            "default_weight": graph["default_weight"],
            "defaulted_weight_task_ids": list(graph["defaulted_task_ids"]),
        }
        anomalies = {
            "dangling_dependencies": list(graph["dangling_dependencies"]),
            "dependency_cycles": list(cycle_ids),
            "negative_durations": 0,
            "unparsable_timestamps": 0,
        }
        if cycle_ids:
            return {
                "skipped": True,
                "reason": "dependency_cycle",
                "detail": {"cycle": cycle_ids, "task_count": graph["task_count"]},
                "scope": scope_view,
                "anomalies": anomalies,
            }
        schedule = forward_backward(graph, order)
        critical = critical_path(graph, schedule)
        waves = wave_profile(graph)
        try:
            empirical = load_dag_empirical(
                store, tasks, state, scope=scope, chain=critical["task_ids"]
            )
            empirical_anomalies = empirical.pop("anomalies", {})
            anomalies["negative_durations"] = int(
                empirical_anomalies.get("negative_durations", 0)
            )
            anomalies["unparsable_timestamps"] = int(
                empirical_anomalies.get("unparsable_timestamps", 0)
            )
        except Exception as exc:  # noqa: BLE001 - 实测面失败只降级本段，不拖垮结构面
            empirical = {
                "skipped": True,
                "reason": "computation_error",
                "detail": {"error": f"{type(exc).__name__}:{exc}"},
            }
        return {
            "skipped": False,
            "scope": scope_view,
            "structural": {
                "critical_path": critical,
                "longest_chain_depth": waves["count"],
                "waves": waves,
                "slack": slack_profile(graph, schedule, critical["task_ids"]),
            },
            "empirical": empirical,
            "anomalies": anomalies,
        }
    except Exception as exc:  # noqa: BLE001 - 审计面：降级不抛（对齐 merge_audit 先例）
        return {
            "skipped": True,
            "reason": "computation_error",
            "detail": {"error": f"{type(exc).__name__}:{exc}"},
        }


# ── 实测口径（卡 task-dag-metrics-empirical，设计 §4.2 / §4.3）───────────────
#
# 三条硬口径（错一条就是假基线）：
# 1. **逐段配对**：同任务 ``CLAIMED → 下一个 DONE`` 成对求和为 ``active_s``；
#    多次认领只取最后一次会系统性低估，故按事件流逐段配对。
# 2. **完成时刻**：``TaskState`` 无 ``done_at``，取最后一次
#    ``REVIEW_SUBMITTED(APPROVED)``，缺失回退最后一次 ``DONE``，口径写进 ``basis``。
# 3. **不掩盖异常**：负时长 / 不可解析时间戳一律计数上报
#    （``anomalies.negative_durations`` / ``anomalies.unparsable_timestamps``），
#    禁止 ``abs()``；时间戳新旧格式混存，naive 视为 UTC。

EVENT_CLAIM = "CLAIMED"
EVENT_DONE = "DONE"
EVENT_REVIEW_SUBMITTED = "REVIEW_SUBMITTED"
EVENT_REWORK = "DECLARATION_REWORK"
VERDICT_APPROVED = "APPROVED"
VERDICT_CHANGES_REQUESTED = "CHANGES_REQUESTED"
BASIS_REVIEW_APPROVED = "review_approved"
BASIS_DONE_FALLBACK = "done_fallback"
BASIS_MIXED = "mixed"
BASIS_UNKNOWN = "unknown"


def _epoch(raw: Any) -> float | None:
    """ISO8601 → epoch 秒（naive 视为 UTC）；不可解析返回 ``None``（不猜、不抛）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _percentile(values: list[float], fraction: float) -> float:
    """nearest-rank 上取整口径（P90 = 升序第 ``ceil(0.9*n)`` 个样本）。"""
    ordered = sorted(values)
    rank = max(int(math.ceil(fraction * len(ordered))), 1)
    return float(ordered[rank - 1])


def _duration_stats(values: list[float]) -> dict[str, Any]:
    """``{count, median, p90, max}``；空集合全零（不返回 ``None``）。"""
    if not values:
        return {"count": 0, "median": 0.0, "p90": 0.0, "max": 0.0}
    return {
        "count": len(values),
        "median": round(_median(values), _ROUND),
        "p90": round(_percentile(values, 0.9), _ROUND),
        "max": round(max(values), _ROUND),
    }


def _pair_active(
    claims: list[float], dones: list[float]
) -> tuple[list[float], int, int]:
    """逐段配对 ``CLAIMED → 下一个 DONE``（口径 1）。

    Returns:
        ``(各段秒数, 配对成功段数, 未闭合或孤立尾巴计数)``；
        段时长原样返回，负值由调用方计数丢弃（此处不 ``abs()``）。
    """
    flow = sorted([(stamp, 0) for stamp in claims] + [(stamp, 1) for stamp in dones])
    segments: list[float] = []
    paired = 0
    missing = 0
    open_claim: float | None = None
    for stamp, kind in flow:
        if kind == 0:
            if open_claim is not None:
                missing += 1
            open_claim = stamp
            continue
        if open_claim is None:
            missing += 1
            continue
        segments.append(stamp - open_claim)
        paired += 1
        open_claim = None
    if open_claim is not None:
        missing += 1
    return segments, paired, missing


def _basis_of(seen: set[str]) -> str:
    """完成时刻口径汇总：单一口径原样回显，混合记 ``mixed``，无完成记 ``unknown``。"""
    if not seen:
        return BASIS_UNKNOWN
    if len(seen) == 1:
        return next(iter(seen))
    return BASIS_MIXED


def load_dag_empirical(
    store: Any,
    tasks: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
    *,
    scope: str = SCOPE_ALL,
    chain: list[str] | None = None,
) -> dict[str, Any]:
    """实测口径视图（设计 §4.2/§4.3）：``empirical`` 段 + 异常计数。

    只读 ``store.backend.read_events()``（已合并归档，不改 ``orchd/ledger/``）；
    单个事件不可解析只计数不中断，负时长同理（禁止 ``abs()`` 掩盖）。
    返回体含 ``anomalies`` 子项供 ``load_dag_audit`` 并入全局异常块。

    Args:
        store: ledger ``Store``；仅用其 ``backend.read_events()``。
        tasks: ``_master.json`` 的 ``tasks[]``（用于 ``scope`` 过滤与边集）。
        state: 可选 ``{task_id: TaskState}``；缺省按 pending 处理。
        scope: ``"all"`` / ``"open"``。
        chain: 结构关键链 ``task_ids``；缺省空（``total_s`` 只剩 0）。

    Returns:
        ``coverage`` / ``cycle_time_s``（wall 口径）/ ``active_time_s``（配对口径）/
        ``dependency_wait_s`` / ``critical_path`` / ``rework`` / ``anomalies``。
    """
    graph = build_graph(tasks, state, scope=scope)
    in_scope = set(graph["nodes"])
    events = store.backend.read_events()
    claims: dict[str, list[float]] = {}
    dones: dict[str, list[float]] = {}
    approvals: dict[str, list[float]] = {}
    rework_events = 0
    changes_requested = 0
    rework_tasks: set[str] = set()
    unparsable = 0
    for event in events:
        task_id = str(event.get("task_id") or "")
        if task_id not in in_scope:
            continue
        kind = event.get("type")
        if kind not in (EVENT_CLAIM, EVENT_DONE, EVENT_REVIEW_SUBMITTED, EVENT_REWORK):
            continue
        stamp = _epoch(event.get("timestamp"))
        if stamp is None:
            unparsable += 1
            continue
        if kind == EVENT_CLAIM:
            claims.setdefault(task_id, []).append(stamp)
        elif kind == EVENT_DONE:
            dones.setdefault(task_id, []).append(stamp)
        elif kind == EVENT_REVIEW_SUBMITTED:
            verdict = event.get("verdict")
            if verdict == VERDICT_APPROVED:
                approvals.setdefault(task_id, []).append(stamp)
            elif verdict == VERDICT_CHANGES_REQUESTED:
                changes_requested += 1
        else:
            rework_events += 1
            rework_tasks.add(task_id)

    negative = 0
    active_values: list[float] = []
    active_by_task: dict[str, float] = {}
    paired = 0
    pairing_missing = 0
    for task_id in sorted(set(claims) | set(dones)):
        claim_list = claims.get(task_id, [])
        segments, ok, missing = _pair_active(claim_list, dones.get(task_id, []))
        paired += ok
        pairing_missing += missing
        for seconds in segments:
            if seconds < 0:
                negative += 1
                continue
            active_values.append(seconds)
            active_by_task[task_id] = active_by_task.get(task_id, 0.0) + seconds

    completed: dict[str, tuple[float, str]] = {}
    wall_values: list[float] = []
    basis_seen: set[str] = set()
    for task_id, claim_list in claims.items():
        approved = approvals.get(task_id)
        if approved:
            finished, basis = max(approved), BASIS_REVIEW_APPROVED
        elif dones.get(task_id):
            finished, basis = max(dones[task_id]), BASIS_DONE_FALLBACK
        else:
            continue
        wall = finished - min(claim_list)
        if wall < 0:
            negative += 1
            continue
        completed[task_id] = (finished, basis)
        wall_values.append(wall)
        basis_seen.add(basis)

    wait_values: list[float] = []
    unpaired_edges = 0
    for dep_id, task_id in graph["edges"]:
        if task_id not in claims or dep_id not in completed:
            unpaired_edges += 1
            continue
        wait = min(claims[task_id]) - completed[dep_id][0]
        if wait < 0:
            negative += 1
            continue
        wait_values.append(wait)

    chain_ids = list(chain or [])
    total_s = 0.0
    imputed: list[str] = []
    fallback = _median(active_values) if active_values else 0.0
    for task_id in chain_ids:
        if task_id in active_by_task:
            total_s += active_by_task[task_id]
        else:
            imputed.append(task_id)
            total_s += fallback

    tasks_with_done = len(dones)
    if tasks_with_done:
        rate = round(len(rework_tasks) / tasks_with_done, _ROUND)
    else:
        rate = 0.0
    return {
        "coverage": {
            "events_scanned": len(events),
            "tasks_with_claim": len(claims),
            "paired": paired,
            "pairing_missing_total": pairing_missing,
        },
        "cycle_time_s": _duration_stats(wall_values),
        "active_time_s": _duration_stats(active_values),
        "dependency_wait_s": {
            **_duration_stats(wait_values),
            "unpaired_edges": unpaired_edges,
        },
        "critical_path": {
            "task_ids": chain_ids,
            "total_s": round(total_s, _ROUND),
            "basis": _basis_of(basis_seen),
            "imputed_task_ids": imputed,
        },
        "rework": {
            "declaration_rework_events": rework_events,
            "review_changes_requested": changes_requested,
            "tasks_with_rework": len(rework_tasks),
            "tasks_with_done": tasks_with_done,
            "rate": rate,
        },
        "anomalies": {
            "negative_durations": negative,
            "unparsable_timestamps": unparsable,
        },
    }
