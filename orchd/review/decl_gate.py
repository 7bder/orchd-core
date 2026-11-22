"""review 提交声明门禁段（_review_submit_decl_gate）。

task-declare-derive（L2）：门禁**判据不变**（仍以 ``diagnose_missing_branch_files``
的 not_committed / gitignored / path_not_found 分类为准，E010 语义冻结），只把
「逐个文件 + hint」升级为由真实 diff 派生的**一条** amend 修复命令，并把
「声明了但未改」的冗余声明作为 advisory 一并披露（AC1）。
"""

from __future__ import annotations

from typing import Any
from pathlib import Path

from orchd.contracts.task_schema import (
    FILES_TO_EDIT_FIELD,
    ID_FIELD,
)
from orchd.errors import ErrorCode
from orchd.errors import OrchdError


def _declare_advisory(project_root: Path, task_def: dict[str, Any], task_id: str) -> dict:
    """派生计划（best-effort）：单一修复命令 + 冗余声明；失败返回空 dict。

    E010 判据不依赖本结果——它只让「改哪里、怎么改」一次给全，派生失败时保持
    既有 hint 形态（不阻断、不放宽）。
    """
    try:
        from orchd import declare as _declare
        from orchd.line_ctx import resolve_task_branch_for, resolve_trunk_for

        plan = _declare.derive_plan(
            task_def,
            project_root,
            base=resolve_trunk_for(project_root),
            head=resolve_task_branch_for(project_root, task_id),
        )
    except Exception:  # noqa: BLE001 - 派生是增益，不得改变既有 E010 判定
        return {}
    return {
        "plan": plan.as_dict(),
        "fix_command": _declare.fix_command(plan),
        "stale_declared_files": list(plan.stale),
        "rejected_declared_files": sorted(gap.path for gap in plan.rejected),
    }


def _review_submit_decl_gate(
    *,
    project_root: Path | None,
    tasks: list[dict[str, Any]],
    task_id: str,
    degraded: list[dict[str, Any]],
) -> None:
    """code APPROVED 前声明文件 diff 门禁（原 L878-927，单条 If）。

    声明文件未进入任务分支 diff 即 E010 拒绝 merge；校验异常按 best-effort 降级但经
    record_degraded_guard 留痕（E030 / degraded_guards），不升级为阻断。
    """
    # task-engine-review-merge-diff-gate：code APPROVED 前校验声明文件已全部
    # 进入任务分支 diff；缺失则拒绝 merge，避免“实现/测试未进分支”被终审放行。
    # task-master-single-copy：与 done 门禁同源改用 diagnose_missing_branch_files
    # （区分“漏提交”与“声明但未改动”），声明未改动的冗余文件不再误拦 merge。
    if project_root:
        try:
            # task-flat-decl-authority：声明经 resolve_declaration_source 解析
            # （flat 下从 main blob 读权威声明，防任务分支本地副本陈旧）。
            from orchd.worktree import resolve_declaration_source
            _tasks = resolve_declaration_source(project_root, tasks, degraded)[0]
            task_map = {t.get(ID_FIELD, ""): t for t in _tasks}
            task_def = task_map.get(task_id) or {}
            from orchd.worktree import diagnose_missing_branch_files

            missing = [
                d["file"] for d in diagnose_missing_branch_files(
                    project_root, task_id, task_def.get(FILES_TO_EDIT_FIELD, [])
                )
            ]
            if missing:
                # AC1：缺口 → 一条可直接执行的 amend 命令（判据与错误码不变）。
                advisory = _declare_advisory(project_root, task_def, task_id)
                detail: dict[str, Any] = {
                    "task_id": task_id,
                    "missing_declared_files": missing,
                    "hint": (
                        "请回任务分支确认这些文件已提交；若无需修改，"
                        "请从 files_to_edit 移除或补充说明"
                    ),
                }
                detail.update(advisory)
                raise OrchdError(
                    ErrorCode.E010,
                    "file_conflict: 声明文件未进入任务分支 diff，拒绝 merge",
                    [detail],
                )
        except OrchdError:
            raise
        except Exception as exc:
            # task-degraded-trace-visibility：声明完整性校验未生效不再纯静默
            # pass——经 record_degraded_guard（guard="review_declared_diff"，
            # E030 / warning）写入 degraded 供响应携带（degraded_guards）。
            # 降级语义不变：仍跳过该门禁继续 merge（不升级为阻断）。
            from orchd.gitops.guard import GUARD_STATUS_FAILED, record_degraded_guard

            _err = f"{type(exc).__name__}: {exc}".strip()[:300]
            record_degraded_guard(
                degraded,
                guard_name="review_declared_diff",
                status=GUARD_STATUS_FAILED,
                reason=f"声明文件 diff 校验未生效，已降级跳过：{_err}",
                context={"task_id": str(task_id)},
                error=_err,
                hint=(
                    "声明完整性校验异常，本次 merge 未做声明 diff 门禁；"
                    "请人工确认声明文件已进任务分支后重试"
                ),
            )
