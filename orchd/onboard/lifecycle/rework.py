"""返工事务（task-rework-transaction）。

把“审查驳回 → 回退 pending → 打开声明修改窗口 → 留下可审计轨迹”收敛成一笔
原子事务。此前的 ``REVIEW_SUBMITTED(CHANGES_REQUESTED)`` 只回退状态，另外三处
局部矩阵又把重新认领/amend 挡死，形成 in_review 死角。

本模块只在 store 锁内追加事件；任何一步失败都会把账本截断回事务开始前的
字节数，避免半笔返工。事件本身不会重置 ``attempt_count``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from orchd.contracts.events import (
    EVENT_CLAIMED,
    EVENT_DECLARATION_REWORK,
    EVENT_DONE,
    EVENT_RETRACT,
    STATUS_IN_REVIEW,
    STATUS_PENDING,
)
from orchd.errors import ErrorCode, OrchdError
from orchd.gitops_ops.events import make_event
from orchd.ledger.identity import resolve_session_identity
from orchd.ledger.paths import resolve_store_dir
from orchd.ledger.store_apply import (
    REVIEW_FREEZE_SCHEMA_VERSION,
    _write_review_freeze_file,
    build_review_freeze,
)
from orchd.storage import read_archive_events
from orchd.ledger.transitions import rework_target_status


def _active_events(store: Any, task_id: str) -> list[dict[str, Any]]:
    try:
        events = store._read_ledger_lines(from_line=1)
    except Exception:
        return []
    retracted = {
        str(ev.get("target_event_id"))
        for ev in events
        if isinstance(ev, dict)
        and ev.get("type") == EVENT_RETRACT
        and ev.get("target_event_id")
    }
    return [
        ev for ev in events
        if isinstance(ev, dict)
        and ev.get("task_id") == task_id
        and str(ev.get("event_id")) not in retracted
    ]


def rework_window(store: Any, task_id: str) -> dict[str, Any] | None:
    """返回当前开放的返工声明窗口（最近事件是 DECLARATION_REWORK 时）。

    窗口在实现者重新 CLAIM 后自动关闭——CLAIMED 成为最近事件。
    """

    events = _active_events(store, task_id)
    if not events:
        return None
    last = events[-1]
    if last.get("type") != EVENT_DECLARATION_REWORK:
        return None
    return last


def _normalize_declaration_changes(
    changes: Iterable[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in changes or ():
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip().replace("\\", "/")
        if not path:
            continue
        normalized.append({
            "path": path,
            "action": str(item.get("action") or "modify"),
            "before": item.get("before"),
            "after": item.get("after"),
            "anchor": item.get("anchor"),
        })
    return normalized


def validate_declaration_change(
    store: Any,
    task_id: str,
    removed_paths: Iterable[str],
    *,
    touched_paths: Iterable[str] = (),
) -> dict[str, Any] | None:
    """校验 amend 的声明增删是否落在返工窗口点名范围内。

    返回窗口事件（未开放时返回 ``None``）；越界抛 E007。窗口存在但审查没有
    点名任何路径时 fail-closed：不允许借返工窗口任意删声明。

    点名面来源（task-gate-preflight-bundle）：``review_points`` 由评审提交时从
    **审查意见文本**抽取的仓库相对路径 token（``docs/`` ``orchd/`` ``tests/``
    ``schema/`` ``.orchd/`` 前缀 + 存在性过滤），不再与当时声明求交——审查要求
    改一个当时未声明的文件时同样落进白名单；无 token 时仍 fail-closed。
    """

    window = rework_window(store, task_id)
    if window is None:
        return None
    points = {
        str(p).replace("\\", "/").strip()
        for p in (window.get("review_points") or ())
        if str(p).strip()
    }
    touched = {
        str(p).replace("\\", "/").strip()
        for p in list(removed_paths) + list(touched_paths)
        if str(p).strip()
    }
    outside = sorted(touched - points)
    if outside:
        raise OrchdError(
            ErrorCode.E007,
            "rework_decl_outside_review: 返工窗口只允许修改审查意见点名的声明",
            [{
                "reason": "rework_decl_outside_review",
                "task_id": task_id,
                "paths": outside,
                "review_points": sorted(points),
                "hint": "仅删除/修改 review_points 中列出的声明（该表由审查意见里的"
                        "仓库相对路径抽取）；其余声明如需调整，"
                        "请先完成本轮返工并在下一次审查中提出",
            }],
        )
    return window


def record_declaration_audit(
    store: Any,
    task_id: str,
    changes: Iterable[dict[str, Any]],
    *,
    agent_id: str | None = None,
) -> dict[str, Any] | None:
    """在返工窗口内记录一次声明变更审计（AC5）。

    窗口关闭或没有实际变更时返回 ``None``。事件沿用
    ``DECLARATION_REWORK`` 类型，携带本轮的 ``review_anchor`` /
    ``review_points`` 与实现 lineage；``attempt_count`` 不变。窗口因此保持
    开放（最新事件仍是 DECLARATION_REWORK）。
    """

    window = rework_window(store, task_id)
    if window is None:
        return None
    normalized = _normalize_declaration_changes(changes)
    if not normalized:
        return None

    identity = resolve_session_identity()
    fingerprint = identity.get("fingerprint") or None
    operator = agent_id or fingerprint or ""
    if not operator:
        raise OrchdError(
            ErrorCode.E007,
            "rework_identity_missing: 声明审计需要操作者身份",
            [{"reason": "rework_identity_missing", "task_id": task_id}],
        )

    events = _active_events(store, task_id)
    implementer_agent, implementer_session = _last_implementation_lineage(events)
    state = store.replay().get(task_id)
    event = make_event(
        task_id,
        operator,
        EVENT_DECLARATION_REWORK,
        previous_status=STATUS_PENDING,
        target_status=STATUS_PENDING,
        reason="amend_in_rework_window",
        review_anchor=str(window.get("review_anchor") or ""),
        review_points=list(window.get("review_points") or ()),
        declarations=normalized,
        operator_fingerprint=fingerprint,
        implementer_agent_id=implementer_agent,
        implementer_session_id=implementer_session,
        attempt_count=getattr(state, "attempt_count", 0),
    )
    store.acquire_lock()
    try:
        store.append_event(event)
        store.update_checkpoint(store.replay())
    finally:
        store.release_lock()
    return event


def _last_implementation_lineage(
    events: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    for ev in reversed(events):
        if ev.get("type") == EVENT_DONE:
            return ev.get("agent_id"), ev.get("session_id")
    for ev in reversed(events):
        if ev.get("type") == EVENT_CLAIMED:
            return ev.get("agent_id"), ev.get("session_id")
    return None, None


def rework_transaction(
    store: Any,
    task_id: str,
    agent_id: str | None = None,
    *,
    session_id: str | None = None,
    project_root: Path | None = None,
    reason: str = "",
    review_anchor: str = "",
    review_points: Iterable[str] | None = None,
    declaration_changes: Iterable[dict[str, Any]] | None = None,
    prior_events: Iterable[dict[str, Any]] | None = None,
    verdict: str | None = None,
    comments: str = "",
    review_type: str | None = None,
) -> dict[str, Any]:
    """在同一把 store 锁内完成一次返工跃迁。

    ``prior_events`` 供 review.record 传入已构造但尚未落盘的
    ``REVIEW_SUBMITTED``（CHANGES_REQUESTED），使“审查结论 + 返工事件”成为
    一笔可回滚的事务。
    """

    del project_root  # 事务本身只写账本；worktree 回收由调用方按既有路径处理。
    identity = resolve_session_identity()
    session_id = session_id or identity.get("session_id") or None
    fingerprint = identity.get("fingerprint") or None
    operator = agent_id or fingerprint or ""
    if not operator:
        raise OrchdError(
            ErrorCode.E007,
            "rework_identity_missing: 返工事务需要操作者身份",
            [{"reason": "rework_identity_missing", "task_id": task_id}],
        )

    before = store.replay()
    state = before.get(task_id)
    current = state.status if state is not None else STATUS_PENDING
    if current != STATUS_IN_REVIEW:
        raise OrchdError(
            ErrorCode.E007,
            f"invalid_state: 返工事务只接受 in_review，任务 {task_id} 当前为 {current}",
            [{
                "reason": "rework_status_invalid",
                "task_id": task_id,
                "status": current,
            }],
        )
    target = rework_target_status(current)

    events = _active_events(store, task_id)
    implementer_agent, implementer_session = _last_implementation_lineage(events)
    points = [str(p).replace("\\", "/").strip()
              for p in (review_points or ()) if str(p).strip()]
    declarations = _normalize_declaration_changes(declaration_changes)

    rework_event = make_event(
        task_id,
        operator,
        EVENT_DECLARATION_REWORK,
        previous_status=current,
        target_status=target,
        reason=reason or "rework_requested",
        review_anchor=review_anchor,
        review_points=points,
        declarations=declarations,
        operator_fingerprint=fingerprint,
        implementer_agent_id=implementer_agent,
        implementer_session_id=implementer_session,
        attempt_count=getattr(state, "attempt_count", 0),
        review_type=review_type,
        verdict=verdict,
        comments=comments,
    )

    store_dir = resolve_store_dir(Path(store.orchd_dir))
    store.acquire_lock()
    try:
        # 快照必须在锁内读取：锁外快照会把并发追加的事件一并回滚掉。
        archived, _ = read_archive_events(store_dir)
        active_before = store._read_ledger_lines(from_line=len(archived) + 1)
        for prior in prior_events or ():
            store.append_event(dict(prior))
        store.append_event(rework_event)
        store.update_checkpoint(store.replay())
    except Exception:
        # 整笔回滚：后端无关地替换回事务前的活跃事件（file/sqlite 同口径）。
        try:
            store.backend.replace_active_events(active_before)
            # review-freeze 是派生物，必须同步重建，否则半笔事务会留下
            # “仍在审查”的幽灵冻结。
            frozen = build_review_freeze(
                store._read_ledger_lines(from_line=1))
            _write_review_freeze_file(store_dir, {
                "schema_version": REVIEW_FREEZE_SCHEMA_VERSION,
                "tasks": frozen,
            })
        finally:
            raise
    finally:
        store.release_lock()

    return {
        "ok": True,
        "event": rework_event,
        "task_status": target,
        "window": rework_event,
        "declarations": declarations,
    }
