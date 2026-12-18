"""review --reclaim：同评审会话单步重基线。"""
from __future__ import annotations
import subprocess
from pathlib import Path
from typing import Any
from orchd.contracts.events import EVENT_RETRACT, EVENT_REVIEW_CLAIMED
from orchd.errors import ErrorCode, OrchdError
from orchd.gitops_ops import make_event
from orchd.gitops_ops.reconcile import resolve_task_worktree
from orchd.ledger import Store, resolve_session_identity
from orchd.worktree.bindings import task_branch_head
from orchd.worktree.mutation import ACTION_RETRACT, guarded_tree_mutation

def _active_review_claim(store: Store, task_id: str) -> dict[str, Any] | None:
    latest = None
    for ev in store._read_ledger_lines(from_line=1):
        if ev.get("task_id") == task_id and ev.get("type") == EVENT_REVIEW_CLAIMED:
            latest = ev
    return latest

def _is_ancestor(root: Path, baseline: str, current: str) -> bool:
    try:
        r = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", baseline, current],
            capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False

def reclaim_review(store: Store, *, agent_id: str, task_id: str,
                   project_root: Path | None) -> dict[str, Any]:
    store.acquire_lock()
    try:
        ts = store.replay().get(task_id)
        if ts is None or getattr(ts, "status", None) != "in_review":
            raise OrchdError(ErrorCode.E007, f"invalid_state: task '{task_id}' not in_review",
                [{"reason": "reclaim_not_in_review", "task_id": task_id,
                  "actual": getattr(ts, "status", None) if ts else "pending",
                  "hint": "reclaim 仅用于 in_review 审查基线漂移恢复"}])
        session_id = (resolve_session_identity(store.orchd_dir) or {}).get("session_id")
        claimed_by = getattr(ts, "review_claimed_by", None)
        claimed_session = getattr(ts, "review_claimed_session", None)
        if claimed_by != agent_id or (
            claimed_session and session_id and claimed_session != session_id
        ):
            raise OrchdError(ErrorCode.E034,
                f"reclaim_not_authorized: 仅 REVIEW_CLAIMED 属主可 --reclaim "
                f"(claimed_by={claimed_by!r}, caller={agent_id!r})",
                [{"reason": "reclaim_not_owner", "task_id": task_id,
                  "claimed_by": claimed_by,
                  "caller": agent_id,
                  "hint": "只有原评审会话本人可 --reclaim；跨 agent 受 E034 保护"}])
        claim = _active_review_claim(store, task_id)
        baseline = (claim or {}).get("baseline_sha")
        root = Path(project_root) if project_root is not None else None
        current = task_branch_head(root, task_id) if root else None
        if root is None or not baseline or not current:
            raise OrchdError(ErrorCode.E007, "invalid_state: missing baseline or branch tip",
                [{"reason": "reclaim_baseline_missing", "task_id": task_id,
                  "hint": "缺 baseline_sha 或任务分支 tip，需走 retract 后重新认领"}])
        if current == baseline:
            raise OrchdError(ErrorCode.E007, "invalid_state: task branch has not moved",
                [{"reason": "reclaim_no_drift", "task_id": task_id, "baseline_sha": baseline,
                  "current_sha": current, "hint": "分支未前进无需 --reclaim"}])
        wt = resolve_task_worktree(root, task_id, strict=False) or root
        if not _is_ancestor(wt, baseline, current):
            raise OrchdError(ErrorCode.E007, f"invalid_state: task branch moved non-linearly "
                f"({baseline[:12]} -> {current[:12]})",
                [{"reason": "reclaim_not_ancestor", "task_id": task_id, "baseline_sha": baseline,
                  "current_sha": current, "hint": "分支被重写/回退，不可单步重基线；请走 retract"}])
        guarded_tree_mutation(wt, action=ACTION_RETRACT, command="review --reclaim",
                              task_id=task_id, agent_id=agent_id, require_clean=True, mode="strict")
        store.append_event(make_event(task_id, agent_id, EVENT_RETRACT,
            target_event_id=(claim or {}).get("event_id"),
            reason="review rebaseline", disposition="retry"))
        extra: dict[str, Any] = {
            "baseline_sha": current,
            "is_self_review": bool(
                (claim or {}).get("is_self_review", ts.review_self_review)
            ),
        }
        if getattr(ts, "review_phase", None):
            extra["review_type"] = ts.review_phase
        new_ev = make_event(task_id, agent_id, EVENT_REVIEW_CLAIMED, **extra)
        store.append_event(new_ev)
        store.update_checkpoint(store.replay())
        return {"reclaimed": True, "task_id": task_id, "previous_baseline_sha": baseline,
                "baseline_sha": current, "retracted_event_id": (claim or {}).get("event_id"),
                "event_id": new_ev["event_id"], "review_phase": getattr(ts, "review_phase", None)}
    finally:
        store.release_lock()
