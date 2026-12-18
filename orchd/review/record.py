"""review 提交记录段（_review_submit_record）。"""

from __future__ import annotations

from typing import Any
from pathlib import Path
import re

from orchd.contracts.events import (
    EVENT_REVIEW_READY,
    EVENT_REVIEW_SUBMITTED,
)
from orchd.errors import ErrorCode
from orchd.errors import OrchdError
from orchd.ledger import Store, resolve_store_dir
from orchd.gitops_ops import make_event


def _design_refs(store: Store, task_id: str) -> list[dict[str, Any]]:
    """从账本快照取任务的 ``design_refs``（review 记录只读快照，不读 master）。

    review 在任务 worktree 内执行，worktree 根没有 ``_master.json``；amend 后
    重写的 ``mod-*/spec.json`` 是同一权威定义的派生视图，故以它为 checklist 源。
    快照不可读时返回空（review 主流程不因派生视图缺失而中断）。
    """
    import json

    try:
        paths = sorted(resolve_store_dir(Path(store.orchd_dir)).glob("mod-*/spec.json"))
    except OSError:
        return []
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for task in data.get("tasks") or []:
            if task.get("id") == task_id:
                return [ref for ref in (task.get("design_refs") or [])
                        if isinstance(ref, dict)]
    return []


_REVIEW_PATH_TOKEN_RE = re.compile(
    r"(?<![\w.\-/])((?:docs|orchd|tests|schema|\.orchd)/[A-Za-z0-9_./\-]+)")
_REVIEW_PATH_EXACT_TOKENS = ("file-census-baseline.json",)


def _review_points_from_comments(
    store: Store, task_id: str, comments: str | None,
) -> list[str]:
    """从审查意见中抽取**仓库相对路径 token**，作为返工窗口白名单（task-gate-preflight-bundle）。

    旧口径把「当前声明（files_to_edit ∪ exempt_files）」与 comments 求交，于是
    审查要求改一个**当时未声明**的文件时永远匹配不上，返工窗口必抛
    ``rework_decl_outside_review``，理性选择只剩「关窗口重 claim」（无审计）。
    现改为直接从意见文本抽取路径 token，不再自指当前声明：

    - 只认限定前缀（``docs/`` ``orchd/`` ``tests/`` ``schema/`` ``.orchd/``）与
      ``file-census-baseline.json``，其他形态一律丢弃（防凭文本放行任意路径）；
    - 逐 token 做形态过滤（去引号/反引号/尾随标点、去 ``::case`` 后缀、拒绝对路径
      与 ``..`` 越界）与**存在性过滤**（工作树里不存在的不入白名单）；
    - 无任何合法 token → 返回空表，窗口保持 fail-closed（``rework_decl_outside_review``
      照抛）；白名单只服务「删除/修改声明」的窗口校验，不放宽 E010/E020 越界门。
    """
    text = comments or ""
    if not text:
        return []
    root = Path(store.orchd_dir).resolve().parent
    points: list[str] = []
    tokens: list[str] = []
    for match in _REVIEW_PATH_TOKEN_RE.finditer(text):
        tokens.append(match.group(1))
    for exact in _REVIEW_PATH_EXACT_TOKENS:
        if exact in text:
            tokens.append(exact)
    for raw in tokens:
        candidate = raw.replace("\\", "/").strip()
        candidate = candidate.split("::", 1)[0]
        candidate = candidate.strip("`'\"()[]<>{},;:")
        if not candidate or candidate.startswith("/") or "\\" in candidate:
            continue
        if ".." in candidate.split("/"):
            continue
        path = root / candidate
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        if candidate not in points:
            points.append(candidate)
    return points


def _review_submit_record(
    *,
    store: Store,
    agent_id: str,
    task_id: str,
    review_type: str | None,
    verdict: str,
    comments: str | None,
    project_root: Path | None,
    rework_scope: str | None,
    integrity_warnings: list[dict[str, Any]],
    baseline_sha: str | None,
    current_sha: str | None,
    baseline_drift: bool,
    is_self_review: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """review 事件与分支派发段（原主 try 体 L775-869，10 条语句）。

    构造 REVIEW_SUBMITTED 事件（含 rework_scope / review_type / comments 条件字段）、
    组装响应 result（自审 / 完整性 / 基线漂移三块可选字段），再按 verdict×review_type
    四支派发：spec APPROVED 推进 code 就绪；code/unified APPROVED 透出 pending 事件；
    CHANGES_REQUESTED 终态收敛后回 pending；其余显式 E007 invalid_verdict。
    """
    event = make_event(
        task_id, agent_id, EVENT_REVIEW_SUBMITTED,
        verdict=verdict,
        is_self_review=is_self_review,
    )
    if rework_scope is not None:
        event["rework_scope"] = rework_scope
    # review-unify-r2：unified 单阶段（review_type 为 None）不写 review_type
    # 字段（R2-b：新事件无 review_type）；two_phase 保留 spec/code 供 replay
    # 按两阶段语义解释，与老事件兼容。
    if review_type is not None:
        event["review_type"] = review_type
    if comments:
        event["comments"] = comments
    # Pin the verdict to the exact commit and tree the reviewer inspected.
    # Commit SHA identifies the tree as well; keeping both explicit makes the
    # merge precondition and later audits unambiguous.
    if baseline_sha:
        event["baseline_sha"] = baseline_sha
    if current_sha:
        event["reviewed_sha"] = current_sha

    result: dict[str, Any] = {
        "submitted": True,
        "task_id": task_id,
        "review_type": review_type,
        "verdict": verdict,
    }
    if current_sha:
        result["reviewed_sha"] = current_sha
    if is_self_review:
        # 与 claim 的 self_review_notice 呼应：非阻断提示，便于调用方即时知情
        result["is_self_review"] = True
    if integrity_warnings:
        result["integrity_warnings"] = integrity_warnings

    # 设计绑定 review 门禁（design §8.3）：实现卡 checklist 由 design_refs.decisions
    # 生成，reviewer 必须在 comments 里逐条记录；未记录项进 gap 供 review 表标红。
    from orchd.design.check import review_checklist

    checklist = review_checklist(
        {"design_refs": _design_refs(store, task_id)}, comments)
    if checklist:
        result["design_checklist"] = checklist
        unrecorded = [item["decision"] for item in checklist if not item["recorded"]]
        if unrecorded:
            result["design_checklist_gap"] = unrecorded
            # §8.3「reviewer 必须逐条记录」：APPROVED 但 checklist 有未记录项 →
            # E050 design_review_required（与 L3 独立审查同码，details 用
            # reason=checklist_unrecorded 区分场景）；CHANGES_REQUESTED 只留 gap。
            if str(verdict).upper() == "APPROVED":
                raise OrchdError(
                    ErrorCode.E050,
                    "review checklist 未逐条记录 design_refs.decisions，不得 APPROVED",
                    [{"label": "checklist_unrecorded",
                      "reason": "checklist_unrecorded",
                      "decisions": unrecorded,
                      "hint": "在 review comments 中逐条记录每个 decision 的检查结论后重提"}],
                )

    if baseline_drift:
        assert baseline_sha is not None and current_sha is not None
        # AC1（task-review-diagnostics-hardening）：baseline_warning 结构化，
        # 以稳定契约对象承载漂移信息（code / baseline_sha / current_sha /
        # severity / message），字段级可断言，避免 container 布局下告警长期
        # 被当作裸字符串噪音忽略。无漂移时不产出该字段。
        result["baseline_warning"] = {
            "code": "baseline_drift",
            "baseline_sha": baseline_sha,
            "current_sha": current_sha,
            "severity": "warning",
            "message": (
                f"task branch HEAD changed during review "
                f"(claimed at {baseline_sha[:7]}, now {current_sha[:7]}). "
                f"Review may be based on outdated code."
            ),
        }

    pending_code_event: dict[str, Any] | None = None

    if verdict == "APPROVED" and review_type == "spec":
        store.append_event(event)
        code_ready = make_event(task_id, agent_id, EVENT_REVIEW_READY, review_type="code")
        store.append_event(code_ready)
        result["task_status"] = "in_review"
        result["next_review"] = "code"
        new_state = store.replay()
        store.update_checkpoint(new_state)

    elif verdict == "APPROVED" and (review_type == "code" or review_type is None):
        # review-unify-r2：unified 单阶段（review_type 为 None）与 code 终审
        # 一样走 merge → completed；two_phase 的 spec APPROVED 走上一分支。
        result["task_status"] = "in_review"
        pending_code_event = event

    elif verdict == "CHANGES_REQUESTED":
        # 打回前经统一终态收敛恢复默认分支（task-pass9-done-review-finalizer-unify）：
        # strict 模式切换失败抛 E018/E017 → 不写事件、任务仍 in_review、审查 claim
        # 保留，reviewer 处理后重试即可（与 done 强约束一致）。
        if project_root:
            from orchd.gitops.guard import (
                compat_checked_out_main,
                release_task_lifecycle,
            )

            _rel = release_task_lifecycle(
                store, project_root, task_id=task_id, agent_id=agent_id,
                command="review", mode="strict",
            )
            _compat = compat_checked_out_main(_rel)
            if _compat is not None:
                result["checked_out_main"] = _compat
        # task-rework-transaction：审查结论与返工事务同锁落账。REVIEW_SUBMITTED
        # 负责状态回退，DECLARATION_REWORK 负责打开声明窗口、记录审查锚点与
        # 实现 lineage；两步由 rework_transaction 原子提交，失败整笔回滚。
        from orchd.onboard.lifecycle.rework import rework_transaction

        review_points = _review_points_from_comments(store, task_id, comments)
        if review_points:
            event["review_points"] = review_points
        rework = rework_transaction(
            store,
            task_id,
            agent_id,
            project_root=project_root,
            reason="CHANGES_REQUESTED",
            review_anchor=str(event.get("event_id") or ""),
            review_points=review_points,
            declaration_changes=(),
            prior_events=(event,),
            verdict=verdict,
            comments=comments or "",
            review_type=review_type,
        )
        result["task_status"] = rework["task_status"]
        result["back_to_pool"] = True
        result["rework_window"] = {
            "event_id": rework["event"].get("event_id"),
            "review_anchor": rework["event"].get("review_anchor"),
            "review_points": list(rework["event"].get("review_points") or ()),
        }

    else:
        # P2-5：未知 verdict / 不支持 review_type 组合不得静默无操作，
        # 显式报错，避免调用方拿到无 task_status 的「成功」结果。
        raise OrchdError(
            ErrorCode.E007,
            f"invalid_verdict: unsupported verdict={verdict!r} review_type={review_type!r}",
            [{"reason": "invalid_verdict", "task_id": task_id, "verdict": verdict,
              "review_type": review_type,
              "hint": "verdict 仅支持 APPROVED / CHANGES_REQUESTED"}],
        )

    return result, pending_code_event
