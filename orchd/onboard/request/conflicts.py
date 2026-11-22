"""冲突策略解析与候选可得性过滤（_resolve_conflict_policy/_filter_conflicts/_filter_serial_source）。"""

from __future__ import annotations

from typing import Any
from pathlib import Path
from functools import partial

from orchd.constants import CLAIMED_BY_PENDING
from orchd.contracts.events import STATUS_PENDING
from orchd.contracts.task_schema import (
    FILES_TO_EDIT_FIELD,
    ID_FIELD,
    SOURCE_FIELD,
)
from orchd.errors import ErrorCode, NotApplicableError, OrchdError
from orchd.gitops import GUARD_FAIL_CLOSED, check_workspace_state, run_guard
from orchd.ledger import TaskState
from orchd.onboard.serial_source import serial_busy_siblings
from orchd.parallel_face import VERDICT_SAME_FILE
from orchd.pool import (
    Candidate, INFLIGHT_MARKER, _build_claimed_files, build_dependency_index, detect_file_conflict,
    get_dependency_closure, rank_candidates,
)
from .constants import CONFLICT_POLICIES, CONFLICT_POLICY_DEFAULT
from .gitinfo import _inflight_files


def _resolve_conflict_policy(raw: Any, degraded_guards: list[dict[str, Any]]) -> str:
    """解析 config.conflict_policy：缺省 warn；非法值回退 warn 并留痕（不得静默）。"""
    if raw is None:
        return CONFLICT_POLICY_DEFAULT
    if isinstance(raw, str) and raw in CONFLICT_POLICIES:
        return raw
    degraded_guards.append({
        "guard": "conflict_policy",
        "severity": "warning",
        "status": "fallback",
        "reason": "conflict_policy_invalid",
        "value": raw,
        "fallback": CONFLICT_POLICY_DEFAULT,
        "hint": (
            f"config.conflict_policy 取值非法（{raw!r}），已回退 "
            f"{CONFLICT_POLICY_DEFAULT}；合法值：{' / '.join(CONFLICT_POLICIES)}"
        ),
    })
    return CONFLICT_POLICY_DEFAULT


def _conflict_levels(
    target_task: dict[str, Any],
    claimed_files: dict[str, tuple[list[str], str]],
) -> dict[str, dict[str, Any]]:
    """peer → ``{reason, blocking}``：与 claim 侧同一 ``verdict()`` 出口重判。

    write-conflict-concurrency-design D1/D3（task-write-conflict-a2-wiring）：条目的**结构**
    仍由 :func:`orchd.pool.detect_file_conflict` 给出（保留 pending / inflight 的 claimed_by
    分流语义），本函数只补**等级解释**：对同一 peer 用同一 (target, peer) 文件集调
    ``parallel_face.verdict``，于是 request 注解与 claim 的 E010 条目对同一对任务给出同一
    reason / blocking（契约 `tests/contract/test_conflict_verdict_parity.py`）。
    """
    target_files = list(target_task.get(FILES_TO_EDIT_FIELD, []))
    if not target_files:
        return {}
    from orchd.parallel_face import verdict

    levels: dict[str, dict[str, Any]] = {}
    for tid, (files, _claimed_by) in claimed_files.items():
        # fail-closed：判据异常 ⇒ 按冲突处理，不假设无冲突。
        try:
            judged = verdict(target_files, files)
        except Exception:
            levels[tid] = {"reason": "criteria_error", "blocking": True}
            continue
        levels[tid] = {"reason": judged.kind, "blocking": judged.blocking}
    return levels


def _filter_conflicts(
    candidates: list[Candidate],
    state: dict[str, TaskState],
    tasks: list[dict[str, Any]],
    project_root: Path | None,
    conflict_policy: str | None = None,
    sort_key: str | None = None,
    importance_thresholds: dict[str, Any] | None = None,
) -> tuple[
    list[Candidate],
    list[dict[str, Any]],
    dict[str, Any],
    list[dict[str, Any]],
    int,
]:
    excluded_conflicts = []
    candidate_conflicts = {}
    kept = []
    degraded_guards: list[dict[str, Any]] = []
    guard_unavailable_count = 0
    policy = _resolve_conflict_policy(conflict_policy, degraded_guards)
    # 在途集合一次计算（与候选数 N 无关）：批量 2 次 git 调用 + O(在途数) 次改动查询。
    inflight_files = _inflight_files(project_root, tasks)
    claimed_files = _build_claimed_files(
        state, tasks, include_pending=True, inflight_files=inflight_files
    )
    # 依赖索引一次构建（与候选数 N 无关）：闭包原实现单次 O(T²) 且被 request 逐候选
    # 调用 ⇒ 整体 O(候选数 × T²)（task-pool-build-sort 实测热点）。提到循环外降为 O(T+E)。
    dep_index = build_dependency_index(tasks)
    # 工作区可用性一次探测（task-pool-build-sort）：原实现每候选一次 git 子进程（实测
    # n=200 时 173 次 spawn）；探测是循环不变量，故提到循环外，失败仍逐候选留痕降级。
    actual_probe: dict[str, Any] | None = None
    actual_probe_failed = False
    if project_root is not None:
        def _probe_workspace() -> Any:
            st = check_workspace_state(project_root)
            if st.get("state") == "error":
                raise RuntimeError(st.get("error") or st.get("reason"))
            if not st.get("available"):
                raise NotApplicableError(st.get("reason") or "unavailable")
            return st

        try:
            actual_probe = run_guard(
                _probe_workspace, guard_name="actual_changes_conflict",
                on_error=GUARD_FAIL_CLOSED, fallback=None,
                context={"command": "request"}, hint="conflict precheck",
                degraded=degraded_guards)
        except OrchdError as e:
            if e.code is not ErrorCode.E030:
                raise
            actual_probe_failed = True

    for cand in candidates:
        conflicts = detect_file_conflict(state, tasks, cand.task, include_pending=True, claimed_files=claimed_files)
        # actual_changes_conflict 返回 list[dict]（与上方 conflicts 的 list[Conflict] dataclass
        # 不同源）；显式注解避免 mypy 沿控制流把本变量误并为 dataclass 列表（纯类型层修正）。
        actual_conflicts: list[dict[str, Any]] = []
        if project_root is not None:
            if actual_probe_failed:
                guard_unavailable_count += 1
                excluded_conflicts.append({"task_id": cand.task.get(ID_FIELD, ""), "conflicts": [{"task_id": "*", "files": sorted(cand.task.get(FILES_TO_EDIT_FIELD, [])), "claimed_by": "guard_unavailable", SOURCE_FIELD: "actual"}], "reason": "guard_unavailable", "guard": "actual_changes_conflict"})
                continue
            if actual_probe is None:
                # 环境不适用（非 git / 无 git）：与原先一致——不取实际改动，不阻断该候选
                actual_conflicts = []
            else:
                from orchd.worktree import actual_changes_conflict

                try:
                    actual_conflicts = run_guard(
                        partial(actual_changes_conflict,
                                project_root, state, tasks, cand.task),
                        guard_name="actual_changes_conflict",
                        on_error=GUARD_FAIL_CLOSED, fallback=[],
                        context={"task_id": cand.task.get(ID_FIELD, ""),
                                 "command": "request"},
                        hint="conflict precheck",
                        degraded=degraded_guards) or []
                except OrchdError as e:
                    # 预检故障 ⇒ 该候选按 guard_unavailable 排除（fail-closed，不做
                    # "默认无冲突"假设）；原实现同样逐候选处置，此处保持语义不变。
                    if e.code is not ErrorCode.E030:
                        raise
                    guard_unavailable_count += 1
                    excluded_conflicts.append({"task_id": cand.task.get(ID_FIELD, ""), "conflicts": [{"task_id": "*", "files": sorted(cand.task.get(FILES_TO_EDIT_FIELD, [])), "claimed_by": "guard_unavailable", SOURCE_FIELD: "actual"}], "reason": "guard_unavailable", "guard": "actual_changes_conflict"})
                    continue
        dep_closure = get_dependency_closure(
            cand.task.get(ID_FIELD, ""), tasks, index=dep_index
        )
        # 显式注解：本列表由多来源 dict 字面量拼装（declared / inflight / actual），
        # 无注解时 mypy 会按首个 append 收窄元素类型。
        excluded: list[dict[str, Any]] = []
        pending_soft: list[dict[str, Any]] = []
        # 等级解释与 claim 的 E010 同源同值（D1/D3）：只补 reason / blocking 两键，条目
        # 结构与 claimed_by 分流语义仍来自 detect_file_conflict。
        levels = _conflict_levels(cand.task, claimed_files)
        for c in conflicts:
            lvl = levels.get(c.task_id, {"reason": "criteria_error", "blocking": True})
            if c.claimed_by == CLAIMED_BY_PENDING:
                # 软提示条目保持**最小三键**：响应的 candidate.conflict_with 三键形态被
                # tests/test_misc.py::TestRequest 的精确断言锁定（该文件不在本卡写集），
                # 等级解释由 _conflict_levels 提供并与 claim 同值。
                pending_soft.append({"task_id": c.task_id, "files": c.files, "claimed_by": c.claimed_by})
            elif c.claimed_by == INFLIGHT_MARKER:
                # 在途重叠按 conflict_policy 分流：warn（缺省）= 仅提示 + 降权排序，
                # 不新增任何阻断；serialize / block = 硬排除并给出可解释字段。
                other = state.get(c.task_id)
                entry = {
                    "task_id": c.task_id,
                    "files": c.files,
                    "claimed_by": c.claimed_by,
                    SOURCE_FIELD: "inflight",
                    "blocked_by": c.task_id,
                    "other_status": (other.status if other else STATUS_PENDING),
                    "policy": policy,
                }
                if policy in ("serialize", "block"):
                    entry.update(lvl)
                    excluded.append(entry)
                else:
                    pending_soft.append(entry)
            else:
                excluded.append({"task_id": c.task_id, "files": c.files, "claimed_by": c.claimed_by, SOURCE_FIELD: "declared", **lvl})
        for ac in actual_conflicts:
            if ac.get("task_id") in dep_closure:
                continue
            excluded.append({"task_id": ac["task_id"], "files": ac.get("files", []), "claimed_by": ac.get("claimed_by", "actual"), SOURCE_FIELD: "actual", "reason": ac.get("reason", VERDICT_SAME_FILE), "blocking": ac.get("blocking", True)})
        # 去重（task-request-response-fidelity AC2）：同一（对方任务, 文件集合）只保留
        # 一条，actual 优先于 declared（实际在途比声明更精确）。
        _seen: dict[tuple[str, frozenset[str]], dict[str, Any]] = {}
        for _e in excluded:
            _key = (_e["task_id"], frozenset(_e.get("files", [])))
            if _key not in _seen or _e.get(SOURCE_FIELD) == "actual":
                _seen[_key] = _e
        excluded = list(_seen.values())
        if excluded:
            excluded_conflicts.append({"task_id": cand.task.get(ID_FIELD, ""), "conflicts": excluded})
            continue
        kept.append(cand)
        if pending_soft:
            candidate_conflicts[cand.task.get(ID_FIELD, "")] = pending_soft
    # u14：排序单一真源——软冲突作惩罚键参与同一次排序，不再二次稳定排序整批压后
    # （旧实现会把返工卡压到非返工卡之后，覆盖 rework 优先）。
    return (rank_candidates(kept, candidate_conflicts, sort_key, importance_thresholds),
            excluded_conflicts, candidate_conflicts, degraded_guards, guard_unavailable_count)

def _filter_serial_source(
    candidates: list[Candidate],
    state: dict[str, TaskState],
    tasks: list[dict[str, Any]],
) -> tuple[list[Candidate], list[dict[str, Any]]]:
    """剔除同 source 忙态兄弟未终态的候选（E041 前置过滤，绝不静默）。

    口径与 claim 侧 E041 门同源（:func:`serial_busy_siblings`）：同 source 兄弟处于
    claimed / done / in_review 时该卡不具备可领性。request 只读快照，本过滤仅减少
    「推送后必被拒」的无效候选；request → claim 之间的状态变化仍由 claim 门兜底
    （TOCTOU），故不得把本过滤当作强制点。

    返回 ``(kept, serial_blocked)``；``serial_blocked`` 每项含 task_id / source /
    busy_siblings，供响应留痕与人工判断。
    """
    kept: list[Candidate] = []
    blocked: list[dict[str, Any]] = []
    for cand in candidates:
        busy = serial_busy_siblings(cand.task, tasks, state)
        if busy:
            blocked.append({
                "task_id": cand.task.get(ID_FIELD, ""),
                SOURCE_FIELD: cand.task.get(SOURCE_FIELD),
                "busy_siblings": busy,
            })
            continue
        kept.append(cand)
    return kept, blocked
