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

    from_intent = getattr(args, "from_intent", None)
    if getattr(args, "apply", False) and from_intent is None:
        raise OrchdError(
            ErrorCode.E007,
            "apply_requires_from_intent: --apply 仅与 --from-intent 同用（--register 恒写盘）",
            [{
                "reason": "apply_requires_from_intent",
                "hint": "去掉 --apply；注册默认路径 amend --from-intent <intent.json> --apply",
            }],
        )
    if from_intent is not None:
        return _amend_from_intent(args, tasks, orchd_dir, master, store, agent_id)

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


def _amend_from_intent(args, tasks, orchd_dir, master, store, agent_id) -> dict:
    """--from-intent 入口：intent 内存编译，默认 preview-only（零写入），--apply 才走注册。

    设计 §3.7 路径 B：编译不写中间文件；``--apply`` 时交给 ``_amend_impl`` 同一注册门禁。
    """
    from orchd.draft.derive import REGISTER_DERIVED_FIELDS
    from orchd.draft.payloads import compile_payload, tasks_diff_fields, tasks_equivalent
    from orchd.register_telemetry import record_from_intent
    from orchd.spec.structure import load_master
    from orchd.worktree import resolve_canonical_project_root

    intent_path = args.from_intent
    no_derive = tuple(getattr(args, "no_derive", None) or ())
    canonical_root = resolve_canonical_project_root(Path.cwd())
    canonical_master = load_master(canonical_root / ".orchd" / "_master.json")

    payload = compile_payload(
        canonical_root,
        canonical_master,
        intent_path,
        run_dry_run=True,
        disabled_fields=no_derive,
    )
    proposal = payload.get("proposal")
    provenance = dict(payload.get("provenance") or {})
    derived_provenance = {
        str(field): str(source)
        for field, source in provenance.items()
        if field in REGISTER_DERIVED_FIELDS and str(source).startswith("derived:")
    }
    diagnostics = payload.get("diagnostics") or []
    base: dict[str, Any] = {
        "applied": False,
        "registered": False,
        "mode": "from-intent",
        "intent": str(intent_path),
        "proposal": proposal,
        "provenance": provenance,
        "register_provenance": (
            {str(proposal.get("id")): derived_provenance}
            if proposal is not None and derived_provenance else {}
        ),
        "preview": payload.get("preview") or "",
        "diagnostics": diagnostics,
        "error_codes": sorted({str(item.get("code")) for item in diagnostics
                               if item.get("code")}),
        "warnings": [item for item in diagnostics if item.get("level") == "warn"],
        "next_action": (
            "草案通过诊断：加 --apply 走注册通道"
            if payload.get("ok") else "按 diagnostics 修正 intent 后重试"
        ),
        "hint": payload.get("hint") or "",
    }
    if proposal is None:
        return base
    task_id = proposal.get("id")
    existing = next(
        (task for task in canonical_master.tasks if task.get("id") == task_id), None)
    if existing is not None:
        # 幂等/差异比对只看「作者语义面」：Layer B 三字段中，编译期 provenance 为
        # derived:<来源> 的机械派生值不参与同 id 比较（编译期建议 vs 注册期 runnable
        # 可能不同）；作者显式声明（provenance=declared）的字段属于语义，必须参与
        # 比较，否则改值重放会被幂等 no-op 静默吞掉（设计 §3.7 B5）。
        derived_fields = {
            str(field)
            for field in REGISTER_DERIVED_FIELDS
            if provenance.get(field) != "declared"
        }
        existing_view = {k: v for k, v in existing.items() if k not in derived_fields}
        proposal_view = {k: v for k, v in proposal.items() if k not in derived_fields}
        if tasks_equivalent(existing_view, proposal_view):
            noop = dict(base)
            # 设计 §3.7 B5 主键为 already_registered；idempotent 保留为兼容键。
            noop["already_registered"] = True
            noop["idempotent"] = True
            noop["hint"] = (
                "同一 intent 规范化后与既有任务语义等价：幂等 no-op（零写入、无 AMEND、无提交）")
            return noop
        diff_fields = tasks_diff_fields(existing_view, proposal_view)
        dup_hint = (
            f"同 id 语义变更请走既有 `amend --task {task_id}` 更新通道；"
            "幂等重放应保持语义一致。不一致字段："
            + "、".join(diff_fields)
        )
        raise OrchdError(
            ErrorCode.E007,
            f"register_proposal_dup_id: 任务 id 已存在且编译结果与既有定义不一致: "
            f"{task_id}",
            [{
                "reason": "register_proposal_dup_id",
                "task_id": task_id,
                "diff_fields": diff_fields,
                "hint": dup_hint,
            }],
        )
    if not getattr(args, "apply", False):
        return base
    blocking = [item for item in diagnostics if item.get("level") == "block"]
    if blocking:
        record_from_intent(orchd_dir, proposal, provenance, ok=False,
                           block_codes=[item.get("code") for item in blocking])
        raise OrchdError(
            ErrorCode.E007,
            "from_intent_blocked: intent 编译存在 block 级诊断，--apply 未写盘",
            [{
                "reason": "from_intent_blocked",
                "codes": sorted({str(item.get("code")) for item in blocking}),
                "diagnostics": blocking,
                "hint": "按 diagnostics 修正后重试；去掉 --apply 可只做预览（零写入）",
            }],
        )
    args._from_intent_compiled = payload
    args._from_intent_applied = True
    result = _amend_impl(args, tasks, orchd_dir, master, store, agent_id)
    record_from_intent(orchd_dir, proposal, provenance, ok=True)
    if isinstance(result, dict):
        # --apply 走同一注册/硬化序后，把编译产物与派生 provenance 回挂到结果，
        # 供 CLI 调用方与宿主等价测试读取（注册路径结果键仍以引擎为准）。
        result.setdefault("applied", True)
        result.setdefault("mode", "from-intent")
        result.setdefault("intent", str(intent_path))
        result.setdefault("proposal", proposal)
        result.setdefault("provenance", provenance)
        result.setdefault("error_codes", base["error_codes"])
        result.setdefault("warnings", base["warnings"])
        result.setdefault("diagnostics", base["diagnostics"])
        result.setdefault("next_action", "已应用：任务已登记到 canonical master，可继续实现或 done")
        if derived_provenance and not result.get("register_provenance"):
            result["register_provenance"] = {str(task_id): derived_provenance}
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
