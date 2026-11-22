"""claim 域 —— 认领主入口编排（run）。

自 ``orchd/onboard/claim.py`` 拆出（task-split2-w8-1-claim-pkg，纯搬移）：

- :func:`claim`：认领任务主入口（锁内 check-then-act）。按角色分派 implementer /
  reviewer 流程，串联 precheck → execute（写事件 + worktree 就绪）→ review_face，
  并组装响应（files_to_read / scope_warning / pending_conflicts / 各类降级留痕）。

依赖：precheck / execute / review_face / scope 四域（DAG 汇聚层，不被同包其它域导入）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchd.constants import CLAIMED_BY_PENDING
from orchd.gitops import release_session_lock_if_owned
from orchd.ledger import Store
from orchd.line_ctx import resolve_task_branch_for
from orchd.pool import detect_file_conflict
from orchd.review import build_review_comments as _build_review_comments

from .execute import _claim_setup_worktree, _claim_write_event
from .precheck import (
    _check_master_uncommitted,
    _claim_precheck,
    _declaration_path_warnings,
)
from .review_face import _claim_review_branch
from .scope import (
    _extract_previous_changes,
    _is_high_risk,
    build_scope_warning,
)


def _design_refs_warning(
    task_def: dict[str, Any], orchd_dir: Any = None
) -> dict[str, Any] | None:
    """claim 期的 design_refs 缺口预警（task-design-meta-write-window AC3）。

    为什么在 claim 就报：E044 在 ``done`` 才拦「L2/L3 实现卡缺少 design_refs」，
    而实现者此时已写完全部代码；把缺口前移到开工前是同一问题的另一半解法。
    只 warning 不阻断——设计关联可能要靠实现过程中才定下来的设计卡。

    Returns:
        命中缺口时返回结构化条目（含 tier / 字段名 / 修复命令），否则 None。
    """
    if task_def.get("kind") == "design" or task_def.get("design_refs"):
        # 设计卡自身不需要 design_refs；已有 refs 的自然无缺口。
        return None
    try:
        from orchd.design.check import effective_tier_of
        from orchd.design.policy import load_policy

        # 与 done 的 E044 判据**同源**：同一函数 + **同一 policy**。
        # done 侧 stages.py 传 load_policy 的结果；claim 侧若不传 policy，
        # 项目自定义 tiers（如 L1.max_files 调大）算出的分级会与 done 不一致，
        # 对真正的 L1 卡误报「缺 design_refs」。
        policy = load_policy(orchd_dir) if orchd_dir is not None else None
        tier = effective_tier_of(task_def, policy)
    except Exception:  # noqa: BLE001 - 分级不可算时不制造噪声预警
        return None
    if tier == "L1":
        return None
    task_id = task_def.get("id")
    return {
        "kind": "design_refs_missing",
        "code": "E044",
        "task_id": task_id,
        "tier": tier,
        "field": "design_refs",
        # 条件化表述：设计绑定未生效时 done 门不会拦（stages 侧 binding_active
        # 为假即 return），无条件断言「done 必被 E044 阻断」在可达场景恒为假。
        "message": (
            f"{tier} 实现卡缺少 design_refs；若设计绑定已生效，done 期会被 E044 阻断。"
            "开工前补登可避免「写完代码再撤认领补设计关联」的往返。"
        ),
        "fix_command": (
            f"python .orchd/__main__.py design link --task {task_id} "
            "--design <design_id> --sections <section_ids>"
        ),
    }


def attach_design_warning(
    result: dict[str, Any], task_def: dict[str, Any], orchd_dir: Any = None
) -> dict[str, Any]:
    """把 design_refs 缺口预警挂到 claim 响应（**只增键、不阻断**）。

    独立成函数是为了让「接线」本身可测：仅有 `_design_refs_warning` 的单测时，
    删掉这一行接线不会有任何用例变红（审查实测指出过这一点）。
    与既有 ``degraded_guards: design_claim`` 的关系：degraded_guards 记录的是
    守卫降级事实，本键是**可执行的准入预警**（带 fix_command），两者并存不替代。
    """
    warning = _design_refs_warning(task_def, orchd_dir)
    if warning:
        result["design_warnings"] = [warning]
    return result


def claim(
    store: Store,
    tasks: list[dict[str, Any]],
    agent_id: str,
    task_id: str,
    role: str | None = None,
    project_root: Path | None = None,
    shared: dict[str, Any] | None = None,
    review_type: str | None = None,
    with_context: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    (task_def, role, session_id, degraded_guards, auto_checkout, trunk_restore,
     verify_preview) = _claim_precheck(
         store, tasks, agent_id, task_id, role, project_root, review_type,
         force=force)
    event, state, derived, integrity_warnings, is_self_review = _claim_write_event(
        store, tasks, agent_id, task_id, task_def, role, session_id, review_type,
        project_root, force=force)
    worktree_path = None
    degraded_warning = None
    if role == "implementer" and project_root:
        worktree_path, degraded_warning = _claim_setup_worktree(
            project_root, task_id, task_def, store, degraded_guards)
    _review_ts = store.replay().get(task_id)
    review_phase = _review_ts.review_phase if _review_ts else None
    if role == "reviewer":
        rb = _claim_review_branch(
            store, task_id, task_def, project_root, role, derived, review_phase,
            is_self_review, event, degraded_guards, shared)
        if rb is not None:
            # task-engine-defect-fix-unified-u7：claim 响应统一带 verify 预演
            # （审查认领亦回显，便于审查者核对 verify 目标是否就绪）。
            rb.setdefault("verify_preview", verify_preview)
            if auto_checkout is not None:
                # task-review-auto-checkout：reviewer 分支提前返回前挂载，
                # 与 checked_out_main 往返对称。
                rb["checked_out_task_branch"] = auto_checkout.get("checked_out")
            return rb
    files_to_read = list(task_def.get("files_to_read", []))
    if shared:
        if with_context:
            for key in ("architecture", "conventions"):
                path = shared.get(key)
                if path:
                    files_to_read.append({"path": path, "priority": "reference", "hint": "shared"})
        elif _is_high_risk(task_def):
            conv = shared.get("conventions")
            if conv:
                files_to_read.append({"path": conv, "priority": "reference", "hint": "high risk"})
    previous_changes = _extract_previous_changes(store, task_id, derived)
    pending_conflicts = [
        {"task_id": c.task_id, "files": c.files, "claimed_by": c.claimed_by}
        for c in detect_file_conflict(state, tasks, task_def, include_pending=True)
        if c.claimed_by == CLAIMED_BY_PENDING
    ]
    # task-amend-scope-add：claim 连带文件预警（与 claim_preview 共用 build_scope_warning 单一来源）
    scope_warning = build_scope_warning(task_def, project_root=project_root)
    # task-engine-defect-fix-unified-u1：声明路径的磁盘事实预警（path_state 单一
    # 来源产出；ghost 带 amend 撤回出路，tracked-deleted 提示删除目标）。
    declaration_warnings = _declaration_path_warnings(task_def, project_root)
    # task-hook-e039-preflight AC2：共享入口覆盖缺口提前 warning（不阻断 claim；
    # done 仍 E039 硬阻断，判据同源 shared_entries）。
    from orchd.onboard.claim.precheck import _e039_preflight_warnings

    result = {
        "claimed": True, "task": task_def,
        "files_to_read": files_to_read,
        "files_to_edit": task_def.get("files_to_edit", []),
        "review_comments": _build_review_comments(store, task_id),
        "previous_changes": previous_changes,
        "branch": resolve_task_branch_for(project_root, task_id),
        "pending_conflicts": pending_conflicts,
        "event_id": event["event_id"],
    }
    if scope_warning:
        result["scope_warning"] = scope_warning
    if declaration_warnings:
        result["declaration_warnings"] = declaration_warnings
    try:
        e039_preflight = _e039_preflight_warnings(task_def, project_root)
    except Exception:  # noqa: BLE001 - 预检增强项失败不阻断 claim
        e039_preflight = []
    if e039_preflight:
        result["e039_preflight"] = e039_preflight
    # task-design-meta-write-window AC3：design_refs 缺口前移到 claim 期可见。
    # 分级必须与 done 侧同源：done 用 Path(store.orchd_dir) → load_policy；
    # 这里优先同一路径，stub store 无该属性时退回项目根（load_policy 兼容）。
    # 早期版本写死 getattr(..., None)，虽 Store 确有该属性，但一旦上游传入
    # 轻量 stub 就静默退化成「不加载策略」——保留回退使接线不依赖具体类型。
    policy_dir = getattr(store, "orchd_dir", None) or project_root
    attach_design_warning(result, task_def, policy_dir)
    # task-engine-defect-fix-unified-u7 AC2：claim 响应新增 verify_preview
    # （classification / hint；expected_pending 提示「先创建 verify 目标文件」）。
    result["verify_preview"] = verify_preview
    if role == "implementer" and worktree_path is not None:
        result["worktree_path"] = worktree_path
    if integrity_warnings:
        result["integrity_warnings"] = integrity_warnings
    if degraded_warning:
        result["degraded_warning"] = degraded_warning
    if degraded_guards:
        result["degraded_guards"] = degraded_guards
    if auto_checkout is not None:
        # task-review-auto-checkout：引擎自动切分支与 checked_out_main 往返对称，
        # 认领响应显式挂载（账本另有 reason=auto_branch_prepare 的 AMEND 事件）。
        result["checked_out_task_branch"] = auto_checkout.get("checked_out")
    if trunk_restore is not None:
        # task-pass9-lifecycle-release-invariant：滞留自愈透出（与 checked_out_task_branch
        # / checked_out_main 往返对称）。
        result["checked_out_trunk"] = trunk_restore.get("checked_out_trunk")
    if role == "implementer" and project_root:
        from orchd.worktree import detect_layout
        layout = detect_layout(project_root)
        if layout.get("layout") == "container":
            result["session_lock_released"] = release_session_lock_if_owned(
                project_root / ".orchd", agent_id).get("released", False)
    # task-engine-cli-friction-fix：检测主工作树 _master.json 未提交，提示 orchd intake
    master_warning = _check_master_uncommitted(project_root)
    if master_warning is not None:
        result["master_uncommitted_warning"] = master_warning
    return result
