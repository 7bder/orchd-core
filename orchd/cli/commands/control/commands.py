"""CLI 命令 handler（amend/retract/force-status/restore/merge-ack），依赖 amend_impl+roundtrip。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchd.cli.identity import _require_agent_id
from orchd.cli.skeleton import _cli_skeleton
from orchd.errors import ErrorCode, OrchdError
from .amend_impl import _amend_impl
from .roundtrip import _enter_amend_roundtrip, _finish_amend_roundtrip, _rollback_amend_roundtrip


@_cli_skeleton
def _cmd_amend(args, tasks, orchd_dir, master, store, agent_id) -> dict:
    """amend 入口：flat/降级态下受管分支往返 + 增量更新 snapshot。

    task-flat-amend-channel：非 default 分支上，container 布局交 :func:`_amend_impl`
    的 E007 守卫（提示回主工作树）；flat/降级布局 + ``--task`` 补丁则执行受管分支
    往返（写 canonical master 并提交后回到任务分支，落 AMEND 审计事件），任一步失败
    即回滚并结构化上报。
    """
    from orchd.gitops import get_current_branch, get_default_branch

    # task-feedback-amend-runtime-gate：amend 与 claim/done 同属写命令，必须过 session
    # runtime 硬校验（存在/active/未过 TTL）；放在任何 git/worktree 动作之前→零写入。
    agent_id = _require_agent_id(orchd_dir)

    # intent 通道退役（D1）：参数保留一版以给出可执行的迁移错误，而不是让
    # argparse 抛「unrecognized arguments」。
    if getattr(args, "from_intent", None) is not None or getattr(args, "apply", False):
        raise OrchdError(
            ErrorCode.E007,
            "from_intent_retired: intent 通道已删除，注册唯一入口是 amend --register",
            [{
                "reason": "from_intent_retired",
                "hint": ("三步迁移：1) 写提案 .orchd/proposals/<id>.json（5 语义字段，"
                         "id 可省）；2) python .orchd/__main__.py draft check --proposal "
                         "<file> 取得 confirm_token；3) python .orchd/__main__.py amend "
                         "--register <file> --confirm-token <token>"),
            }],
        )

    caller_root = Path.cwd()
    caller_branch = get_current_branch(caller_root)
    default_branch = get_default_branch(caller_root) or "main"

    roundtrip: dict[str, Any] | None = None
    if caller_branch is not None and caller_branch != default_branch:
        roundtrip = _enter_amend_roundtrip(
            args, caller_root, caller_branch, default_branch)

    if roundtrip is None:
        # 未进入往返：既有 E007 守卫在 _amend_impl 内按原语义拒绝
        # （container 任务 worktree / 裸 amend / --register / 非任务分支）。
        return _amend_impl(args, tasks, orchd_dir, master, store, agent_id)

    try:
        result = _amend_impl(args, tasks, orchd_dir, master, store, agent_id)
    except BaseException as exc:
        _rollback_amend_roundtrip(caller_root, roundtrip, exc)
        raise
    _finish_amend_roundtrip(caller_root, roundtrip, store, agent_id)
    if isinstance(result, dict):
        result["amend_roundtrip"] = {
            "from_branch": roundtrip["from_branch"],
            "default_branch": roundtrip["default_branch"],
            "checked_out": roundtrip["from_branch"],
        }
    return result


def _cmd_retract(args) -> dict:
    from orchd.cli import _load_tasks
    """撤回已提交的事件。

    CLI 参数: args.event（可选，事件 ID 精确撤回）或 args.task + args.event_type
    （可选，按任务+类型自动定位最近匹配事件）、args.reason（必需）。
    返回: 撤回事件信息。
    """
    from orchd.ledger import Store
    from orchd.onboard import retract

    _, orchd_dir, _ = _load_tasks()
    store = Store(orchd_dir)
    agent_id = _require_agent_id(orchd_dir)

    event_id = getattr(args, "event", None)
    task_id = getattr(args, "task", None)
    event_type = getattr(args, "event_type", None)

    if not event_id and not (task_id and event_type):
        from orchd.contracts.events import RETRACTABLE_TASK_EVENT_TYPES

        return {
            "error": "retract 需要 --event <事件ID> 或 --task <任务ID> --type <事件类型>",
            # 枚举与 --help choices 同源（task-design-amend-single-source AC3）
            "details": [{
                "allowed_event_types": sorted(RETRACTABLE_TASK_EVENT_TYPES),
                "hint": "--task + --type 按「最近匹配事件」撤回；缺 --type 时无法定位",
            }],
        }

    return retract(
        store,
        agent_id=agent_id,
        target_event_id=event_id,
        reason=args.reason,
        project_root=orchd_dir.parent,
        task_id=task_id,
        event_type=event_type,
        disposition=getattr(args, "disposition", None) or "abandon",
        discard_worktree=getattr(args, "discard_worktree", False),
    )


def _cmd_force_status(args) -> dict:
    from orchd.cli import _load_tasks
    from orchd.cli import _maybe_archive_ideas
    """强制设置任务状态（用于恢复僵死任务或手动干预）。

    CLI 参数: args.task（必需）、args.status（必需，目标状态）、
    args.reason（必需）、args.assignee（可选，指定认领人）、
    args.force（可选，逃生口二次确认——claimed→completed / cancelled→pending）、
    args.evidence_sha（可选，completed→pending 复活所需的 git 证据 commit SHA）、
    args.force_recycle（可选，终态回收时显式丢弃未合并的 task/<id> 分支——用
    git branch -D，提交不可恢复；缺省拒绝删除未合并分支并留痕 branch_delete_refused）。
    args.discard_uncommitted + args.confirm（可选，脏 worktree 显式丢弃出口——
    双旗标齐备才允许 force 丢弃未提交改动，单旗标 E007；缺省走五级降级救援）。
    args.superseded_by（可选，结构化替代关系任务 id 列表）。
    agent 身份由引擎自动按宿主注入的 ORCHD_SESSION_ID 派生（session-id-fingerprint），
    不再有 --agent。
    返回: 强制状态变更事件信息。
    """
    from orchd.ledger import Store
    from orchd.onboard import force_status

    tasks, orchd_dir, _ = _load_tasks()
    store = Store(orchd_dir)
    agent_id = _require_agent_id(orchd_dir)
    correct_event = getattr(args, "correct", None)
    if correct_event:
        # task-control-plane-compensate：纠正模式（FORCE_STATUS_CORRECTION）。
        # FORCE_STATUS 不可被 RETRACT 删除，误操作只能追加纠正事件还原。
        from orchd.onboard.control import force_status_correction

        if args.status:
            raise OrchdError(
                ErrorCode.E007,
                "invalid_flags: --correct 与 --status 互斥（纠正模式不需要目标状态）",
                [{"flag": "--correct", "conflict": "--status",
                  "reason": "correct_status_conflict",
                  "hint": "纠正模式只给 --task/--correct/--reason；要重新力控请去掉 --correct"}],
            )
        return force_status_correction(
            store,
            agent_id=agent_id,
            task_id=args.task,
            force_event_id=correct_event,
            reason=args.reason,
        )
    if not args.status:
        raise OrchdError(
            ErrorCode.E007,
            "invalid_flags: force-status 需要 --status（或用 --correct <event_id> 纠正）",
            [{"missing": "--status", "reason": "status_required",
              "hint": "python .orchd/__main__.py force-status --task <id> "
                      "--status <pending|claimed|completed|cancelled> --reason \"<原因>\""}],
        )
    result = force_status(
        store,
        agent_id=agent_id,
        task_id=args.task,
        target_status=args.status,
        reason=args.reason,
        assignee=args.assignee,
        force=args.force,
        project_root=orchd_dir.parent,
        evidence_sha=args.evidence_sha,
        force_recycle=getattr(args, "force_recycle", False),
        discard_uncommitted=getattr(args, "discard_uncommitted", False),
        discard_confirmed=getattr(args, "confirm", False),
        # 判据（矩阵 + 从未认领）留在引擎侧；CLI 只透传 master 定义供登记校验
        tasks=tasks,
        superseded_by=getattr(args, "superseded_by", None),
    )
    # 任务进入终态后自动触发 IDEAS 归档（best-effort，用户无感）
    if result.get("new_status") == "cancelled":
        result["ideas_archive"] = _maybe_archive_ideas(orchd_dir)
    return result


def _cmd_restore(args) -> dict:
    """受管工作树还原（task-restore-channel）：指定路径回到 HEAD，不碰历史。

    CLI 参数: args.path（必需，相对仓库根的文件路径，可多个）。
    返回: ``{"restored": [...], "project_root": str}``；任一路径被拒则整体
    E007（一个也不执行）。目录 / 仓库外 / 未跟踪新建一律拒绝。

    task-worktree-mutation-guard：还原也是工作树变更动作，先过单一事务门
    （快照 + 备份留痕；restore 本身是显式路径还原通道，属脏树容忍动作）。
    """
    from orchd.cli import _load_tasks
    from orchd.gitops.guard import restore_worktree_paths

    _, orchd_dir, _ = _load_tasks()
    agent_id = _require_agent_id(orchd_dir)
    project_root = orchd_dir.parent
    from orchd.worktree.mutation import ACTION_RESTORE, guarded_tree_mutation

    mutation = guarded_tree_mutation(
        project_root,
        action=ACTION_RESTORE,
        command="restore",
        agent_id=agent_id,
        require_clean=False,
        mode="strict",
    )
    result = restore_worktree_paths(
        project_root, list(getattr(args, "path", None) or []))
    result["agent_id"] = agent_id
    result["worktree_mutation"] = mutation
    return result


def _cmd_merge_ack(args) -> dict:
    from orchd.cli import _load_tasks
    """merge_warning 人工销账：登记 .orchd/merge-acks.json（task-merge-warning-ack）。

    CLI 参数: args.task（必需，已人工确认的 task_id）、args.reason（必需，确认原因）。
    与 resolve_sha 自动销账互补：人工路径兜底旧事件 / 无 sha 场景，登记后
    audit-merge 不再报 merge_warning_unresolved。
    返回: 登记结果 {acked, task_id, acked_at, reason}。
    """
    from orchd.report import merge_ack

    _, orchd_dir, _ = _load_tasks()
    return merge_ack(orchd_dir.parent, args.task, args.reason)
