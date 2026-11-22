"""同 source 任务包谓词（中立低层单一真源）。

口径真源：``.orchd/rules/intake.md`` serial-package 节——同 source 多卡逐张推进，
只有兄弟全终态（completed / cancelled）才放行下一张。本模块只做判定，不做剔除与
报错：claim 侧据 ``serial_busy_siblings`` 抛 E041（唯一强制点），request 侧据此前置
剔除候选，guide 侧据此对齐「下一步」提示（request 包内豁免）。

依赖方向：只依赖 contracts / ledger 类型，不导入 onboard / guide 等上层域——这样
``guide → packages`` 不构成越层边。``orchd/onboard/serial_source.py`` 保留为纯重导出
旧导入面（claim / request / cli 仍从该路径取）。
"""

from __future__ import annotations

from typing import Any

from orchd.contracts.events import (
    STATUS_CLAIMED,
    STATUS_DONE,
    STATUS_IN_REVIEW,
    STATUS_PENDING,
    TERMINAL_STATUSES,
)
from orchd.contracts.task_schema import DEPENDS_ON_FIELD, ID_FIELD, SOURCE_FIELD
from orchd.ledger import TaskState

# 在手集合：pending 兄弟不拦（批量注册骨架常态），终态兄弟放行下一张。
SERIAL_BUSY_STATUSES: frozenset[str] = frozenset(
    {STATUS_CLAIMED, STATUS_DONE, STATUS_IN_REVIEW}
)


def count_sources(tasks: list[dict[str, Any]]) -> dict[str, int]:
    """一次扫描统计非空 source 的任务数（供 :func:`is_package_card` O(1) 查询）。

    无 source 的任务不计数；键为 ``str(source)``，与判定侧同口径。
    """
    counts: dict[str, int] = {}
    for task in tasks:
        source = task.get(SOURCE_FIELD)
        if not source:
            continue
        key = str(source)
        counts[key] = counts.get(key, 0) + 1
    return counts


def is_package_card(task: dict[str, Any], counts: dict[str, int]) -> bool:
    """任务是否属于「同 source 多卡包」：source 非空且同 source 计数 ≥ 2（含自身）。"""
    source = task.get(SOURCE_FIELD)
    if not source:
        return False
    return counts.get(str(source), 0) >= 2


def serial_busy_siblings(
    task: dict[str, Any],
    tasks: list[dict[str, Any]],
    state: dict[str, TaskState],
) -> list[str]:
    """返回同 source 且处于在手（claimed / done / in_review）的兄弟任务 id。

    无 source 的任务、以及状态记录缺失（视为 pending）的兄弟一律不拦；
    返回值按任务定义顺序，不含自身。
    """
    source = task.get(SOURCE_FIELD)
    if not source:
        return []
    task_id = task.get(ID_FIELD)
    siblings: list[str] = []
    for other in tasks:
        other_id = other.get(ID_FIELD)
        if other_id == task_id or other.get(SOURCE_FIELD) != source:
            continue
        if other_id is None:
            continue
        ts = state.get(str(other_id))
        if ts is not None and ts.status in SERIAL_BUSY_STATUSES:
            siblings.append(str(other_id))
    return siblings


def _dependencies_satisfied(task: dict[str, Any], state: dict[str, TaskState]) -> bool:
    """``depends_on`` 全部处于终态（completed / cancelled）；缺失状态视为 pending。"""
    for dep_id in task.get(DEPENDS_ON_FIELD) or []:
        dep_ts = state.get(str(dep_id))
        dep_status = dep_ts.status if dep_ts is not None else STATUS_PENDING
        if dep_status not in TERMINAL_STATUSES:
            return False
    return True


def claimable_package_card(
    state: dict[str, TaskState],
    tasks: list[dict[str, Any]],
) -> bool:
    """是否存在「状态层面可领」的包内卡（pending + 无在手兄弟 + 依赖已满足）。

    纯谓词：不含 retract 冷却 / 文件冲突 / 能力匹配（那些需 store / git，不在本层）；
    调用方（request / guide）共用同一判定，故「实现优先于清审查」的口径完全一致。
    """
    counts = count_sources(tasks)
    for task in tasks:
        if not is_package_card(task, counts):
            continue
        task_id = task.get(ID_FIELD)
        if task_id is None:
            continue
        ts = state.get(str(task_id))
        status = ts.status if ts is not None else STATUS_PENDING
        if status != STATUS_PENDING:
            continue
        if serial_busy_siblings(task, tasks, state):
            continue
        if not _dependencies_satisfied(task, state):
            continue
        return True
    return False
