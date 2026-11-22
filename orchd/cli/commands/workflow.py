"""Orchd CLI 路由：workflow 命令 handler。

迁移自 orchd/cli.py（task-split-cli-cmds-workflow-control）：
  - _cmd_request: request 命令（候选任务请求 + auto-claim）
  - claim_preview: claim 确认闸门预览（只读，不写事件不建分支）
  - _cmd_claim: claim 命令（实现/审查认领）
  - _cmd_done: done 命令（任务完成报告）
  - _cmd_review: review 命令（审查结果提交）

3a 阶段说明：本模块是 workflow 域的目标落点。当前 cli.py（legacy）仍
保留同名函数为运行时主实现（兼容层透传 / monkeypatch 打点依赖），
本模块随 3a 收尾（删除 orchd/cli.py）后接管。函数体逐字一致
（AST 校验 IDENTICAL，仅允许 import 行变化），零逻辑变化。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode, OrchdError
from orchd.contracts.events import (
    EVENT_CLAIMED,
    EVENT_REVIEW_CLAIMED,
    STATUS_CLAIMED,
    STATUS_COMPLETED,
    STATUS_DONE,
    STATUS_IN_REVIEW,
    STATUS_PENDING,
    TERMINAL_STATUSES,
)
from orchd.guide import (
    NEXT_ACTION_EXIT,
    NEXT_ACTION_REVIEW_TAKEOVER,
    NEXT_ACTION_WAIT,
)
from orchd.cli._util import (
    _command_name,
    _find_orchd_dir,
    _flatten_nargs,
    _reject_container_root_cwd,
    _resolve_text_arg,
)
from orchd.contracts.task_schema import (
    ACCEPTANCE_CRITERIA_FIELD,
    BRIEF_FIELD,
    DEPENDS_ON_FIELD,
    EXEMPT_FILES_FIELD,
    FILES_TO_EDIT_FIELD,
    ID_FIELD,
    IMPORTANCE_FIELD,
    MAX_ATTEMPTS_FIELD,
    MODULE_FIELD,
    NAME_FIELD,
    PHASE_FIELD,
    REVIEWERS_FIELD,
    SOURCE_FIELD,
    VERIFY_COMMAND_FIELD,
)

from orchd.ledger import structured_error
from orchd.line import TASK_BRANCH_ROOT

from orchd.cli.identity import (
    _identity_warning,
    _require_agent_id,
    _session_collision_warning,
)
from orchd.cli.skeleton import _cli_skeleton
from orchd.contracts.responses import (
    BRANCH_KEY,
    CLAIMED_KEY,
    COMMAND_KEY,
    COMMENTS_KEY,
    COUNT_KEY,
    DONE_KEY,
    ERROR_KEY,
    EVENT_ID_KEY,
    GUIDANCE_KEY,
    HINT_KEY,
    MERGED_KEY,
    MESSAGE_KEY,
    NEXT_ACTION_KEY,
    OK_KEY,
    STATUS_KEY,
    SUMMARY_KEY,
    TASK_ID_KEY,
    TASK_STATUS_KEY,
    VERDICT_KEY,
)


@_cli_skeleton
def _cmd_request(args, tasks, orchd_dir, master, store, agent_id) -> dict:
    """获取下一个可认领的候选任务。

    CLI 参数: args.capabilities、args.exclude、
    args.sort（importance/downstream/hours）、args.auto_claim（--auto-claim，
    候选返回后自动 claim）。agent 身份由引擎按宿主注入的 ORCHD_SESSION_ID
    （session-id-fingerprint）。
    不再有 --agent/--role。
    返回: 匹配的任务信息或空结果。--auto-claim 时附加 claim 结果（或错误）。
    """
    from orchd.ledger.lease import stale_review_leases
    from orchd.onboard import request
    from orchd.onboard.claim import claim
    # P0-2（task-review-hardblock-e2-request-gate）：自审候选在 request 侧
    # 恒被排除（无 config / 任务级开关），不会产出「派了必被 E016 拒」的候选。
    result = request(
        store, tasks, agent_id=agent_id,
        capabilities=_flatten_nargs(args.capabilities),
        exclude=_flatten_nargs(args.exclude),
        sort_key=args.sort,
        max_active=getattr(args, "max_active", None),
        importance_thresholds=(
            (master.config.get(IMPORTANCE_FIELD) if hasattr(master, "config") else None)
            or None
        ),
        conflict_policy=(
            (master.config.get("conflict_policy") if hasattr(master, "config") else None)
            or None
        ),
        phase=getattr(args, "phase", None),
    )

    # task-review-comments-gate-and-stale-timeout（D）：request 候选只透出
    # review_comments_count（条数），不摆意见正文，避免逐候选 token 浪费；
    # 完整意见仅在 claim --confirm 时由 review_comments 字段给出。
    if result.get("candidate"):
        _rc = result["candidate"].pop("review_comments", None)
        result["candidate"]["review_comments_count"] = (
            len(_rc) if isinstance(_rc, list) else 0
        )

    # W-2 僵尸审查认领巡检：request 响应恒附 stale_reviews，无候选时把
    # next_action 抬为 review_takeover 并给接管命令，避免 agent 卡在死锁里
    # （判定复用 ledger 派生，与 status/doctor 一致）。
    stale_reviews: dict[str, dict[str, Any]] = {}
    try:
        stale_reviews = stale_review_leases(store)
    except Exception:
        pass
    if stale_reviews:
        ordered = sorted(stale_reviews.items(), key=lambda kv: kv[1]["age_s"], reverse=True)
        result["stale_reviews"] = [
            {TASK_ID_KEY: tid, **v} for tid, v in ordered
        ]
        takeover_msg = (
            f"僵尸审查认领 {len(stale_reviews)} 个（认领超时未提交）："
            + "、".join(f"{tid}({v['review_phase']},{v['claimed_by']},{v['age_s']}s)" for tid, v in ordered)
            + "。可接管：先 python .orchd/__main__.py retract --task <id> --type "
            "REVIEW_CLAIMED（引擎对超时认领放行跨 agent 回收），再重新认领审查。"
        )
        if result.get("message"):
            result[MESSAGE_KEY] = f"{result['message']} {takeover_msg}"
        else:
            result[MESSAGE_KEY] = takeover_msg
        if result.get("candidate") is None:
            result[NEXT_ACTION_KEY] = NEXT_ACTION_REVIEW_TAKEOVER

    # 无候选（candidate=None / next_action=exit|wait）：以引擎分配为准，
    # 附加 stop_wait 引导，明确"停止等待用户指令"，防止 agent 自行 claim/重试。
    # _attach_guidance 幂等（已有 guidance 不覆盖），此处预置即生效。
    if result.get("candidate") is None and result.get("next_action") in (
        NEXT_ACTION_EXIT, NEXT_ACTION_WAIT
    ):
        from orchd.guide import stop_wait_guidance

        result[GUIDANCE_KEY] = stop_wait_guidance()

    # --auto-claim：候选非空时自动 claim（绕过人工确认）。
    # 默认禁用：仅当 _master.json 顶层 config.allow_auto_claim 显式为 true 时，
    # agent 才可调用 --auto-claim（用户明确授权）；否则结构化拒绝，防止无人值守
    # agent 绕过 claim 人工确认闸门连续领任务。
    if getattr(args, "auto_claim", False):
        allow_auto_claim = bool(
            (master.config.get("allow_auto_claim") if hasattr(master, "config") else False)
        )
        if not allow_auto_claim:
            result["auto_claim_disabled"] = True
            _details32 = [
                {
                    MESSAGE_KEY: "agent 不得擅自使用 --auto-claim 连续领任务。仅在用户明确于 _master.json 顶层 config.allow_auto_claim 设为 true 后才允许。",
                    HINT_KEY: "请使用 python .orchd/__main__.py claim --task <id> --confirm 手动认领，或在 _master.json 顶层 config.allow_auto_claim 设为 true 后重试",
                    COMMAND_KEY: "python .orchd/__main__.py claim --task <id> --confirm",
                }
            ]
            _resp32 = structured_error("E032", "自动认领（--auto-claim）默认禁用", _details32, orchd_dir)
            result[ERROR_KEY] = _resp32.get("error")
            # Channel C: attach guidance at top-level as well (structured_error已含guidance)
            if "guidance" in _resp32:
                result[GUIDANCE_KEY] = _resp32[GUIDANCE_KEY]
            return result
    if getattr(args, "auto_claim", False) and result.get("candidate"):
        candidate_id = result["candidate"]["task_id"]
        shared = master.shared if hasattr(master, "shared") else None
        claim_result = claim(
            store, tasks, agent_id=agent_id, task_id=candidate_id,
            project_root=orchd_dir.parent, shared=shared,
            with_context=getattr(args, "with_context", False),
        )
        result["auto_claimed"] = True
        result[CLAIMED_KEY] = claim_result
    return result


def claim_preview(
    store,
    tasks: list[dict[str, Any]],
    agent_id: str,
    task_id: str,
    role: str = "implementer",
    project_root: Path | None = None,
    review_type: str | None = None,
) -> dict[str, Any]:
    """claim 前确认闸门预览（task-claim-confirm-gate，只读，不写事件不建分支）。

    显式 ``orchd claim``（无 ``--confirm``）先展示预览：claim_type
    （implementer/reviewer）、任务基本信息、当前状态、git 状况（分支 + 工作区
    干净度）、将执行动作，以及 reviewer 角色的 ``review_phase``（spec/code）、
    ``reviewers`` 名单与 self-review 预期校验（E016）。用户确认无误后再以
    ``--confirm`` 真正执行 claim（走 ``onboard.claim`` 的锁内 check-then-act）。

    与 ``onboard.claim`` 的区别：本函数只读（replay + 派生缓存 + git 状态探测），
    不写任何事件、不建分支；所有"校验预期"仅作透明展示，不抛错阻断。
    预览逻辑归属 CLI 层：任务 files_to_edit 仅声明 orchd/cli.py（mod-core）。

    Args:
        store: ``orchd.ledger.Store`` 实例。
        review_type: reviewer 认领时显式指定的审查阶段（spec/code）。
    """
    from orchd.gitops import check_workspace_state
    from orchd.onboard import _extract_last_done
    from orchd.onboard.claim import build_scope_warning
    from orchd.report import task_revive_markers

    task_map = {t.get(ID_FIELD, ""): t for t in tasks}
    task_def = task_map.get(task_id)
    if task_def is None:
        raise OrchdError(ErrorCode.E005, f"task '{task_id}' not found in master",
                         [{TASK_ID_KEY: task_id, HINT_KEY: f"任务 {task_id} 在 _master.json 中不存在，检查 id 拼写或注册"}])

    state = store.replay()
    derived = store.scan_task_derived()
    ts = state.get(task_id)
    status = ts.status if ts else STATUS_PENDING
    # review-unify-r2：unified 模式下审查阶段显示为 unified（单阶段），
    # 不再回落 spec；two_phase 模式保持 spec/code 展示。
    from orchd.ledger import resolve_review_mode
    if resolve_review_mode(store.orchd_dir) == "unified":
        current_phase = "unified"
    else:
        current_phase = (ts.review_phase if ts else None) or "spec"

    preview: dict[str, Any] = {
        "claim_type": role,
        TASK_ID_KEY: task_id,
        NAME_FIELD: task_def.get(NAME_FIELD, ""),
        BRIEF_FIELD: task_def.get(BRIEF_FIELD, ""),
        MODULE_FIELD: task_def.get(MODULE_FIELD, ""),
        DEPENDS_ON_FIELD: task_def.get(DEPENDS_ON_FIELD, []),
        REVIEWERS_FIELD: task_def.get(REVIEWERS_FIELD, []),
        "current_status": status,
        "review_phase": current_phase,
        # task-claim-preview-and-scope-triage：声明范围与校验命令前置展示
        FILES_TO_EDIT_FIELD: task_def.get(FILES_TO_EDIT_FIELD, []),
        EXEMPT_FILES_FIELD: task_def.get(EXEMPT_FILES_FIELD, []),
        ACCEPTANCE_CRITERIA_FIELD: task_def.get(ACCEPTANCE_CRITERIA_FIELD, []),
        VERIFY_COMMAND_FIELD: task_def.get(VERIFY_COMMAND_FIELD, ""),
        # cwd 预期：实现 claim 须在 main，审查 claim 须在 task 分支（两者规则相反）
        "cwd_expected": (
            "main（主工作树）" if role == "implementer"
            else f"{TASK_BRANCH_ROOT}{task_id} 或 "
                 f"{TASK_BRANCH_ROOT}{{line}}/{task_id}（任务 worktree）"
        ),
    }
    # task-review-comments-gate-and-stale-timeout（D）：预览阶段只透出意见条数，
    # 不摆正文（token 克制）；完整意见仅在 claim --confirm 返回体的 review_comments
    # 字段一次给出。初次实现任务无意见 → 0；返工任务 → 实际条数。
    # task-review-context-engine：条数与装配同源（build_review_comments），
    # 保证「存根条数 == 预览 count」在历史轮被压缩后仍成立。
    from orchd.review import build_review_comments as _build_rc
    preview["review_comments_count"] = len(_build_rc(store, task_id))

    # git 状况（best-effort，非 git 环境降级为 available:false）
    if project_root is not None:
        ws = check_workspace_state(project_root)
        preview["git"] = {
            "available": ws.get("available", False),
            BRANCH_KEY: ws.get("branch"),
            "clean": ws.get("clean"),
        }
    else:
        preview["git"] = {"available": False}

    # 将执行动作（claim() 会做的事）
    preview["actions"] = [
        f"写 {EVENT_REVIEW_CLAIMED if role == 'reviewer' else EVENT_CLAIMED} 事件到 ledger",
        f"创建/切换 {TASK_BRANCH_ROOT}{task_id} 分支",
    ]

    # 校验预期（与 claim() 锁内校验一致，透明展示；失败仅提示不阻断预览）
    # task-claim-lease-heartbeat：忙度与 confirm 侧共用租约谓词——实现侧只把
    # 仍为 CLAIMED 的在开认领算 busy（done / in_review 等待审查不再拦截），
    # 审查认领仍禁同一会话并行持有两张。
    from orchd.ledger import resolve_session_identity as _resolve_session
    from orchd.ledger.lease import (
        LEASE_KIND_IMPLEMENT,
        LEASE_KIND_REVIEW,
        busy_leases,
        derive_leases,
    )

    session_id = _resolve_session(store.orchd_dir)["session_id"]
    _leases = derive_leases(store, state)
    busy_tasks = [
        lease.task_id for lease in busy_leases(
            _leases, kind=LEASE_KIND_IMPLEMENT, agent_id=agent_id,
            session_id=session_id, exclude_task_id=task_id,
        )
    ]
    busy_reviews = [
        lease.task_id for lease in busy_leases(
            _leases, kind=LEASE_KIND_REVIEW, agent_id=agent_id,
            session_id=session_id, exclude_task_id=task_id,
        )
    ]
    if role == "reviewer":
        done_author, _ = _extract_last_done(store, task_id, derived)
        preview["done_by"] = done_author
        is_self = bool(done_author and done_author == agent_id)
        preview["expected_checks"] = [
            {"check": "任务处于 in_review（可认领审查）",
             "expected_pass": status == STATUS_IN_REVIEW},
            {"check": "agent 在任务 reviewers 名单内",
             "expected_pass": agent_id in task_def.get(REVIEWERS_FIELD, []),
             "note": "指纹身份（12位hex）默认豁免此名单校验（ledger.is_fingerprint_agent_id），expected_pass=false 不阻断认领；具名 agent 身份才需在 reviewers 名单内"},
            {"check": "审查阶段与当前 review_phase 匹配",
             "expected_pass": (not review_type) or review_type == current_phase},
        ]
        # 自审（E016）：无条件硬阻断（P0-1，task-review-hardblock-e1-claim-gate）。
        # 无 config 开关、无任务级覆盖、无降级提示项——审查必须由独立 subagent 承担。
        if is_self:
            preview["expected_checks"].append({
                "check": "自审阻断（E016：实现者 = 审查者，无条件）",
                "expected_pass": False,
                "note": "自审恒阻断：审查须由实现会话 spawn 的独立 subagent 执行，无降级档",
            })
        # E011 对审查认领同样生效（confirm 侧循环不分角色）——此前预览只在实现分支给条目。
        preview["expected_checks"].append({
            "check": "本 agent 无其它在手任务（E011）",
            "expected_pass": not busy_tasks,
            "note": ("在手任务：" + "、".join(busy_tasks)) if busy_tasks else "",
        })
        # review-busy 同样对两角色生效：reviewer 手里若已持另一张卡的审查认领，
        # confirm 侧会以 E011 review busy 拒绝（execute 的循环在 role 分支之外）。
        preview["expected_checks"].append({
            "check": "本 agent 无其它在手审查（E011 review-busy）",
            "expected_pass": not busy_reviews,
            "note": ("在手审查：" + "、".join(busy_reviews)) if busy_reviews else "",
        })
    else:
        preview["expected_checks"] = [
            {"check": "任务处于 pending（可认领）",
             "expected_pass": status == STATUS_PENDING},
            {"check": "依赖全部满足",
             "expected_pass": all(
                 (state.get(d).status if state.get(d) else STATUS_PENDING)
                 in TERMINAL_STATUSES for d in task_def.get(DEPENDS_ON_FIELD, [])
             )},
            {"check": "未被其他 agent 认领",
             "expected_pass": not (ts and ts.claimed_by and ts.claimed_by != agent_id)},
        ]
        # task-debug-claim-register-ux：预览与 --confirm 判据对齐（E010 / E041 / 冷却 /
        # E011），复用同一批只读谓词；E011 的两类在手判定已在分支前统一算好。
        from orchd.onboard.claim.precheck import _check_retract_cooldown
        from orchd.onboard.serial_source import serial_busy_siblings
        from orchd.pool import detect_file_conflict

        conflicts = detect_file_conflict(state, tasks, task_def)
        preview["expected_checks"].append({
            "check": "与在途任务声明文件不冲突（E010）",
            "expected_pass": not conflicts,
            "note": ("冲突任务：" + "、".join(c.task_id for c in conflicts)) if conflicts else "",
        })
        siblings = serial_busy_siblings(task_def, tasks, state)
        preview["expected_checks"].append({
            "check": "同一 source 无在途任务（E041）",
            "expected_pass": not siblings,
            "note": ("在途同源卡：" + "、".join(siblings)) if siblings else "",
        })
        cooldown = _check_retract_cooldown(store, task_id)
        preview["expected_checks"].append({
            "check": "不在 retract 认领冷却期",
            "expected_pass": cooldown is None,
            "note": ((f"{cooldown['seconds_ago']:.0f}s 前被撤回（冷却 300s；"
                      "--confirm 带 --force 可跳过）") if cooldown else ""),
        })
        preview["expected_checks"].append({
            "check": "本 agent 无其它在手任务（E011）",
            "expected_pass": not busy_tasks,
            "note": ("在手任务：" + "、".join(busy_tasks)) if busy_tasks else "",
        })
        preview["expected_checks"].append({
            "check": "本 agent 无其它在手审查（E011 review-busy）",
            "expected_pass": not busy_reviews,
            "note": ("在手审查：" + "、".join(busy_reviews)) if busy_reviews else "",
        })
        if project_root is not None:
            from orchd.worktree import actual_changes_conflict

            actual = actual_changes_conflict(project_root, state, tasks, task_def)
            preview["expected_checks"].append({
                "check": "任务分支实际改动不与他人在途冲突（E010）",
                "expected_pass": not actual,
                "note": ("冲突文件：" + "、".join(str(a) for a in actual)) if actual else "",
            })
    # 复活标记（task-force-status-revive-audit）：该任务曾有 completed→pending 复活
    # 历史时透明展示（reason+evidence_sha+时间），正常任务不展示（零误伤）。
    markers = task_revive_markers(store)
    if task_id in markers:
        preview["revive_marker"] = markers[task_id]
    # task-amend-scope-add：claim 预览连带文件预警
    # task-fix-claim-scope-warning：与 onboard.claim 共用 build_scope_warning 单一来源
    if role == "implementer":
        scope_warning = build_scope_warning(task_def, project_root=project_root)
        if scope_warning is not None:
            preview["scope_warning"] = scope_warning
    return preview


def _claim_e033_with_task_context(
    exc: OrchdError, store, task_id: str,
) -> OrchdError:
    """claim 的 E033 补齐任务状态上下文（task_status/claimed_by/review_claimed_by）。

    E033 的抛出点在 ``require_session_runtime``，那里不知道 claim 目标；claim 命令
    捕获后补上任务当前状态，便于定位「会话失配时任务被谁占着 / 卡在哪个阶段」。
    """
    ts = store.replay().get(task_id)
    details = [dict(d) for d in (exc.details or [])]
    head = details[0] if details else {}
    head.update({
        TASK_ID_KEY: task_id,
        TASK_STATUS_KEY: getattr(ts, "status", None) or STATUS_PENDING,
        "claimed_by": getattr(ts, "claimed_by", None),
        "review_claimed_by": getattr(ts, "review_claimed_by", None),
    })
    hint = head.get(HINT_KEY)
    context = (
        f"当前任务 {task_id} 状态为 {head[TASK_STATUS_KEY]}"
        f"（claimed_by={head['claimed_by']}, review_claimed_by={head['review_claimed_by']}）"
    )
    head[HINT_KEY] = f"{hint}；{context}" if hint else context
    return OrchdError(exc.code, exc.message, [head, *details[1:]])


@_cli_skeleton
def _cmd_claim(args, tasks, orchd_dir, master, store, agent_id) -> dict:
    """认领指定任务。

    CLI 参数: args.task（必需）、args.confirm（--confirm，确认执行认领）。
    agent 身份由引擎按宿主注入的 ORCHD_SESSION_ID 派生（session-id-fingerprint）；claim 按任务
    当前状态自动分流：in_review → 审查认领（REVIEW_CLAIMED），pending →
    实现认领（CLAIMED），不再有 --agent/--role。
    返回: 认领事件信息；无 --confirm 时仅返回确认闸门预览
    （confirm_required:true + preview，不写事件、不建分支）。
    """
    from orchd.onboard.claim import claim
    from orchd.worktree import resolve_canonical_project_root

    shared = master.shared if hasattr(master, "shared") else None
    # canonical-project-root（2026-08-28 修复）：claim 的 project_root 与
    # pool/status/done 等读一致统一走 canonical。否则在容器根（其下残留
    # .orchd 时 _find_orchd_dir 会命中容器根）执行 claim，ensure_task_wt 的
    # _propagate_container_marker 会把任务 worktree 布局标记的 main_worktree
    # 写成容器根，导致任务 worktree 账本解析错位（done 报 not in claimed）。
    project_root = resolve_canonical_project_root(orchd_dir.parent)
    # task-rework-transaction：角色由跃迁表派生；--as 仅用于显式消歧，禁止再
    # 按状态静默把实现者当审查者（in_review 的真实含义由 review_type 与
    # 审查 lineage 承担）。
    from orchd.ledger.transitions import resolve_claim_role

    try:
        _status_now = getattr(store.replay().get(args.task), "status", STATUS_PENDING)
    except Exception:
        _status_now = STATUS_PENDING
    role, _role_error = resolve_claim_role(
        _status_now, getattr(args, "as_role", None))
    if _role_error:
        # 已认领（implementer 在手）时角色门不得抢先出 E007：精确语义是
        # E009 already_claimed（由持有者完成/retract 后再试），否则调用方
        # 会把「等待他人」误读成「状态不可认领」。
        if _status_now == STATUS_CLAIMED:
            try:
                _ts_now = store.replay().get(args.task)
            except Exception:
                _ts_now = None
            _holder = getattr(_ts_now, "claimed_by", None)
            if _holder:
                raise OrchdError(
                    ErrorCode.E009,
                    f"already_claimed by {_holder}",
                    [{
                        TASK_ID_KEY: args.task,
                        "claimed_by": _holder,
                        HINT_KEY: (f"任务已被 {_holder} 认领，等待其完成或由其 "
                                   "retract 后重试，禁止重复 claim"),
                    }],
                )
        raise OrchdError(
            ErrorCode.E007,
            f"claim_role_required: {_role_error}",
            [{
                "reason": "claim_role_required",
                TASK_ID_KEY: args.task,
                STATUS_KEY: _status_now,
                HINT_KEY: _role_error,
            }],
        )
    if role is None:
        raise OrchdError(
            ErrorCode.E007,
            f"claim_role_required: task '{args.task}' 无法从状态派生角色",
            [{
                "reason": "claim_role_required",
                TASK_ID_KEY: args.task,
                STATUS_KEY: _status_now,
            }],
        )
    try:
        agent_id = _require_agent_id(orchd_dir)
    except OrchdError as exc:
        if exc.code is ErrorCode.E033:
            raise _claim_e033_with_task_context(exc, store, args.task) from exc
        raise

    # 确认闸门：无 --confirm 仅输出预览（只读，不写事件、不建分支）
    if not getattr(args, "confirm", False):
        preview = claim_preview(
            store, tasks, agent_id=agent_id, task_id=args.task,
            role=role, project_root=project_root,
            review_type=getattr(args, "review_type", None),
        )
        result = {
            "confirm_required": True,
            "claim_type": preview["claim_type"],
            HINT_KEY: "预览模式：确认无误后请加 --confirm 真正执行认领（写事件 + 建分支）",
            "preview": preview,
        }
        warning = _identity_warning(agent_id, orchd_dir)
        if warning:
            result["warning"] = warning
        collision = _session_collision_warning(
            agent_id, store, exclude_task_id=args.task,
            review_task_id=args.task if role == "reviewer" else None,
        )
        if collision:
            result["session_collision_warning"] = collision
        return result

    result = claim(
        store, tasks, agent_id=agent_id, task_id=args.task,
        role=role,
        project_root=project_root, shared=shared,
        review_type=getattr(args, "review_type", None),
        with_context=getattr(args, "with_context", False),
        force=getattr(args, "force", False),
    )
    result.setdefault("claim_role", role)
    result.setdefault("role_derived", not bool(getattr(args, "as_role", None)))
    # engine-discipline-hardening 轻 guidance（2026-10-23 停服施工）：同 source 串行包
    # 实现前复核提示（tier=suggest / exit_type=continue，不阻断、不新增错误码）。
    # 顶层 serial_hint 键——不预置 guidance dict，避免挡掉 skeleton 的标准 guidance。
    _src_of_task = next(
        (t.get(SOURCE_FIELD) for t in tasks if t.get(ID_FIELD) == args.task), None)
    if role != "reviewer" and _src_of_task:
        result["serial_hint"] = {
            HINT_KEY: "同 source 串行包：实现前请 amend 复核定义以当前现场为准（files_to_edit/AC 可能随前序兄弟卡落地而漂移）",
            "tier": "suggest",
            "exit_type": "continue",
        }
    warning = _identity_warning(agent_id, orchd_dir)
    if warning:
        result["warning"] = warning
    collision = _session_collision_warning(
        agent_id, store, exclude_task_id=args.task,
        review_task_id=args.task if role == "reviewer" else None,
    )
    if collision:
        result["session_collision_warning"] = collision
    return result


def _done_deps_gate(
    project_root: Path, task_id: str, task_def: dict | None,
) -> None:
    """done 期依赖边复检（task-deps-hard-gate）：实际 diff 的未登记边阻断 done。

    口径与注册期同源（orchd.deps.undeclared_edges_for_files）；diff 取
    ``orchd.nogit.changed_paths``（git 优先、快照兜底），并叠加``pending_change_paths``
    中**已声明但未提交**的改动（done 的 auto-commit 在本门禁之后，只读已提交 diff
    会留下未提交窗口绕过路径）。

    仅引擎仓在本函数硬阻断（E042）；宿主仓的 deps 判定统一由宿主 guard
    （``orchd/guards/deps.py``，按 ``guards.json`` 的 ``warn``/``hard`` 档位与
    ``root``/``package`` 配置分流，``off``/无图跳过）在 done 链路接管，避免两套口径。
    引擎仓坏图（坏 JSON / 坏 schema）不再 fail-open：统一判定走
    ``decide_gate``，status=hard 时以 E007 + reason ``deps_graph_unavailable`` 阻断。
    """
    from orchd import deps as _deps
    from orchd.guards.deps import (
        GATE_HARD,
        GATE_OFF,
        GATE_SKIPPED,
        REASON_GRAPH_UNAVAILABLE,
        decide_gate,
    )
    from orchd.nogit import changed_paths
    from orchd.repo_role import is_engine_repo

    if not is_engine_repo(Path(project_root)):
        return

    decision = decide_gate(project_root)
    if decision.status in (GATE_SKIPPED, GATE_OFF):
        return
    if decision.status == GATE_HARD:
        hint = (
            "修复 .orchd/shared/deps.json 后重试；引擎仓坏图必须 "
            "fail-closed，不允许以告警放行"
        )
        payload: dict[str, Any] = {
            "code": ErrorCode.E007.name,
            TASK_ID_KEY: task_id,
            "reason": REASON_GRAPH_UNAVAILABLE,
            "path": decision.error_path or decision.policy.deps_rel,
            MESSAGE_KEY: decision.message,
            HINT_KEY: hint,
        }
        if decision.problems:
            payload["problems"] = list(decision.problems)
        if decision.error_is_delta:
            from orchd.surfaces_delta import delta_template

            payload["template"] = json.dumps(
                delta_template(task_id), ensure_ascii=False, indent=2
            )
            payload[HINT_KEY] = (
                f"按上面的 template 修正 {decision.error_path}（task_id 必须与文件名一致，"
                "added / removed 至少一侧非空，removed 不接受 dynamic_imports）；"
                "改完重跑 done"
            )
        raise OrchdError(
            ErrorCode.E007,
            f"deps_graph_unavailable: {decision.message}",
            [payload],
        )
    graph = decision.graph
    if graph is None:  # GATE_OK 保证图非空；其余状态已在上面分流
        return
    declared = set((task_def or {}).get(FILES_TO_EDIT_FIELD) or []) | set(
        (task_def or {}).get(EXEMPT_FILES_FIELD) or [],
    )
    pending: set[str] = set()
    try:
        from orchd.worktree.diagnosis import pending_change_paths

        view = pending_change_paths(Path(project_root))
        pending = {
            p for p in view.get("tracked", set()) | view.get("untracked", set())
            if p in declared
        }
    except Exception:
        pending = set()
    changed = sorted(
        {
            p for p in changed_paths(Path(project_root), task_id)
            if p.endswith(".py")
        }
        | {p for p in pending if p.endswith(".py")}
    )
    missing = _deps.undeclared_edges_for_files(
        changed, project_root=Path(project_root), graph=graph,
        exclude=(task_def or {}).get(EXEMPT_FILES_FIELD) or (),
    )
    if not missing:
        return
    details = [
        {
            "code": ErrorCode.E042.name,
            TASK_ID_KEY: task_id,
            MODULE_FIELD: owner,
            COUNT_KEY: len(edges),
            "edges": [f"{owner} -> {edge}" for edge in edges],
            MESSAGE_KEY: f"模块 {owner} 有 {len(edges)} 条依赖边未登记",
        }
        for owner, edges in sorted(missing.items())
    ]
    raise OrchdError(
        ErrorCode.E042,
        "deps_edge_undeclared: done 期检测到本任务 diff 含未登记依赖边"
        "（done 已阻断，未提交）",
        details,
    )


def _handoff_summary(payload: dict[str, Any], path: str | None = None) -> dict[str, Any]:
    """对话可见摘要：路径 + 关键字段 + 大小（不含 token / prompt 正文）。"""
    from orchd.review.handoff import UNIFIED_PHASE, json_bytes

    files = payload.get("files_to_review") or []
    return {
        TASK_ID_KEY: payload.get("task_id"),
        PHASE_FIELD: payload.get(PHASE_FIELD) or UNIFIED_PHASE,
        "path": path,
        "reviewer_session_id": payload.get("reviewer_session_id"),
        "parent_session_id": payload.get("parent_session_id"),
        "worktree": payload.get("worktree"),
        "template": payload.get("template"),
        "files_to_review_count": len(files),
        "files_to_review": [f.get("path") for f in files[:50] if isinstance(f, dict)],
        "prompt_chars": len(payload.get("prompt") or ""),
        "handoff_bytes": json_bytes(payload),
    }


# done 响应中允许被引用化的大字段（基础状态字段与安全告警摘要必须可见）。
# ``auto_clean`` 是真实 done 响应里最大字段（doctor 清理明细可达 ~8.6KB），必须列在最前；
# 遗漏它会让截断后仍超预算（P4 spec 打回：AC2 阈值未真正生效）。
_DONE_BUDGET_FIELDS = (
    "auto_clean", "previous_changes", "surface_changes", "gate", "degraded_guards",
    "review_handoff",
)
# ``handoff_ref`` 是交接物的稳定句柄：预算裁剪后仍必须可从响应直接取到，
# 否则调用方只能从被截断的管道尾部猜测（task-done-handoff-contract AC1）。
HANDOFF_REF_KEY = "handoff_ref"
_DONE_BUDGET_PROTECTED = (
    DONE_KEY, "task_id", "status", "attempt_count", "review_created", "commit",
    "event_id", "return_budget", HANDOFF_REF_KEY,
)


def _budget_done_result(result: dict[str, Any], orchd_dir: Path, task_id: str) -> None:
    """把超过阈值的 done 结构化返回截断为 ``ref#id``（I4：引擎主动截断）。

    阈值优先级见 :func:`orchd.review.handoff.resolve_return_budget`；完整原样响应先落
    ``<runtime>/artifacts``，再按字段实际字节**降序**引用化直到 ≤ 预算（仅当确实变小，
    否则回滚保留摘要），保证调用方可二次取回。基础状态字段永不引用化。
    """
    from orchd.review.handoff import json_bytes, persist_artifact, resolve_return_budget

    budget = resolve_return_budget()
    size = json_bytes(result)
    result["return_budget"] = {"max_bytes": budget, "bytes": size, "truncated": size > budget}
    if size <= budget:
        return
    stored = persist_artifact(result, orchd_dir, "done-response", task_id)
    if not stored.get("ref"):
        result["return_budget"]["ref_error"] = stored.get("error")
        return
    result["return_budget"].update({"ref": stored["ref"], "path": stored.get("path"), "truncated": True})
    for key in sorted(  # 降序：最大字段（auto_clean）第一轮即把总量压回预算内
        (k for k in _DONE_BUDGET_FIELDS if result.get(k) and k not in _DONE_BUDGET_PROTECTED),
        key=lambda k: json_bytes(result[k]), reverse=True,
    ):
        if json_bytes(result) <= budget:
            break
        value, before = result[key], json_bytes(result)
        result[key] = block = {"ref": stored["ref"], "field": key, "bytes": json_bytes(value),
                               "truncated": True,
                               HINT_KEY: f"完整响应已落盘：python .orchd/__main__.py status --ref {stored['ref']}"}
        if key == "degraded_guards" and isinstance(value, list):  # 保留数量 + guard 名
            block.update({COUNT_KEY: len(value),
                          "guards": [i.get("guard") for i in value[:20] if isinstance(i, dict)]})
        elif key == "review_handoff" and isinstance(value, dict):
            # AC1 对话可见面（path/phase/摘要计数）保留；ref 仍指向完整 handoff 对象。
            block.update({k: value.get(k) for k in
                          ("path", "phase", "persisted", "files_to_review_count")})
            block["ref"] = value.get("ref") or block["ref"]
        if json_bytes(result) >= before:
            result[key] = value  # 字段过小，引用化无正收益：回滚保持摘要可读
    result["return_budget"]["bytes"] = json_bytes(result)
    if json_bytes(result) > budget:
        result["return_budget"]["budget_exceeded"] = True


def _attach_review_handoff(
    result: dict[str, Any],
    store: Any,
    orchd_dir: Path,
    task_def: dict[str, Any] | None,
    task_id: str,
    master: Any,
    review_created: dict[str, Any] | None = None,
    apply_budget: bool = True,
) -> None:
    """done / spec APPROVED 成功后挂 ``review_handoff``（交接失败只降级，不改提交语义）。

    two_phase 的 spec APPROVED 分支只写 REVIEW_READY(code)、不会再次 done，故由
    review 提交侧以 ``review_created={"type": "code"}`` 显式调用本函数补挂 code
    阶段交接；身份仍由引擎 mint（parent=最后一次 DONE 的 session_id），prompt
    仍由引擎渲染，lineage 硬门口径不变。

    task-review-handoff-engine AC1 / AC6 + P4：mint 审查会话、渲染 prompt 后
    **自动落盘**完整交接（``<runtime>/handoff/<task>-<phase>.json``）；对话响应只给
    路径与摘要（含 ``ref`` 供二次取回），完整对象不进入对话负载。任何环节失败
    （渲染/持久化/超阈值落盘）都收敛为结构化 ``error``，调用方 fail-closed，done 不变失败。

    Args:
        result: done 响应（原地并入 ``review_handoff`` / ``return_budget``）。
        store: 账本 Store（取最后一次 DONE 的 session_id 作 lineage 父）。
        orchd_dir: ``<项目>/.orchd``（mint 审查会话的 runtime 根）。
        task_def: 任务定义（取 files_to_edit 组审查清单）；None 时按空定义降级。
        task_id: 任务 id。
        master: 已加载的 master（取 shared 上下文；缺失按 None 处理）。
        review_created: 显式阶段信封；None 表示沿用 done 响应的 ``review_created``。
            非 None 时即使响应无 ``done`` 键也执行（review 提交路径专用）。
        apply_budget: 是否执行 done 专用的超阈值引用化；review 提交路径传 False。
    """
    explicit_phase = review_created is not None
    effective_review_created = (
        review_created if explicit_phase else result.get("review_created")
    )
    if not (result.get(DONE_KEY) or explicit_phase):
        return
    try:
        # import 也必须在 try 内：DONE 已落账，模块导入失败同样只能降级，
        # 不得把 done 翻成失败（AC6）。
        from orchd.review.handoff import (
            build_review_handoff,
            persist_artifact,
            persist_review_handoff,
            review_phase_of,
        )

        handoff = build_review_handoff(
            store,
            orchd_dir,
            task_def or {},
            task_id,
            project_root=orchd_dir.parent,
            review_created=effective_review_created,
            shared=getattr(master, "shared", None),
        )
        if not handoff.get(ERROR_KEY):
            phase = review_phase_of(effective_review_created)
            stored = persist_review_handoff(handoff, orchd_dir, task_id, phase)
            if stored.get("path"):
                view = _handoff_summary(handoff, stored["path"])
                view["persisted"] = True
                view["read_cmd"] = (
                    f"python .orchd/__main__.py status --handoff {task_id} "
                    f"--handoff-phase {view[PHASE_FIELD]}"
                )
                # 摘要永远不含 prompt/token；完整对象另存 artifacts，给 ref 二次取回。
                artifact = persist_artifact(handoff, orchd_dir, "handoff", task_id)
                if artifact.get("ref"):
                    view["ref"] = artifact["ref"]
                    view[HINT_KEY] = (
                        "把 path 文件里的 prompt 原样交给当前会话 spawn 的独立 subagent；"
                        "完整对象也可按 ref 二次取回"
                    )
                handoff = view
            else:
                handoff["persist"] = stored
    except Exception as exc:  # noqa: BLE001 —— done 已落账，交接异常一律降级
        handoff = {
            ERROR_KEY: {
                "code": "review_handoff_failed",
                "reason": "unexpected_exception",
                MESSAGE_KEY: f"{type(exc).__name__}: {exc}",
                HINT_KEY: "done 已成功；交接生成失败，请人工取号后再领审并核对 lineage",
            }
        }
    result["review_handoff"] = handoff
    if isinstance(handoff, dict):
        # 顶层稳定句柄：即使 review_handoff 被预算裁剪，调用方仍能按 ref 取回完整交接。
        ref = handoff.get("ref")
        if ref:
            result[HANDOFF_REF_KEY] = ref
    if apply_budget:
        _budget_done_result(result, orchd_dir, task_id)


def _surface_summary_fallback(changes: str | None, task_def: dict[str, Any] | None) -> str:
    """``--changelog-summary`` 缺省摘要：取 ``--changes`` 首个非空行，其次任务名。"""
    for line in (changes or "").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return str((task_def or {}).get(NAME_FIELD, "") or "").strip()


def _resolve_surface_entries(
    args: Any,
    task_def: dict[str, Any] | None,
    changes: str | None,
    project_root: Path | None = None,
) -> list[dict[str, Any]] | None:
    """解析 done 期落地面片段入参（``--surface-entry`` JSON + ``--changelog-*`` 糖）。"""
    entries: list[dict[str, Any]] = []
    for raw in getattr(args, "surface_entry", None) or []:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise OrchdError(
                ErrorCode.E007,
                f"--surface-entry 不是合法 JSON：{raw!r}",
                [{"detail": str(exc)}],
            ) from exc
        if not isinstance(payload, dict):
            raise OrchdError(
                ErrorCode.E007,
                "--surface-entry 必须是 JSON 对象",
                [{"detail": raw}],
            )
        entries.append(payload)
    category = getattr(args, "changelog_category", None)
    summary = getattr(args, "changelog_summary", None)
    if category is not None or summary is not None:
        if summary is None:
            # AC4「默认 summary 可安全截断」：只有派生摘要做截断，显式摘要不截断
            # （超长由 surfaces.prepare_entries → validate_fragment 报 E007）。
            summary = _surface_summary_fallback(changes, task_def)
            try:
                from orchd import surfaces as _surface_mod

                specs = _surface_mod.load_surfaces(project_root or Path("."))
                changelog_spec = specs.get("changelog")
                task_id = str(getattr(args, "task", "") or "")
                if changelog_spec is not None and task_id:
                    summary = _surface_mod.truncate_summary(
                        changelog_spec, task_id, summary
                    )
            except Exception:  # noqa: BLE001 - 截断失败不得阻断 done 参数解析
                pass
        entries.append(
            {
                "surface": "changelog",
                "category": category or "changed",
                SUMMARY_KEY: summary,
            }
        )
    return entries or None


def _allow_existing_surface_fragments(
    project_root: Path,
    task_def: dict[str, Any],
    task_id: str,
) -> None:
    """done 重试放行：把该任务已存在的片段路径并入 early 范围守卫的 exempt_files。

    D5-2（task-fragment-entry-single）：片段路径只由 ``surfaces.task_fragment_exempt_paths``
    派生（内部唯一命名器 ``fragment_path``，后缀随注册表分类），本处不再拼接
    ``.changed.md`` 之类的固定后缀。
    """
    try:
        from orchd import surfaces

        from orchd.gitops_ops import resolve_task_worktree

        root = resolve_task_worktree(project_root, task_id, strict=False) or project_root
        existing = surfaces.task_fragment_exempt_paths(root, task_id)
    except Exception:  # noqa: BLE001 - 片段域异常不得阻断 done 主流程
        return
    if not existing:
        return
    merged = list(dict.fromkeys([*(task_def.get(EXEMPT_FILES_FIELD, []) or []), *existing]))
    task_def[EXEMPT_FILES_FIELD] = merged


def _gate_done_report(
    project_root: Path, task_def: dict | None, task_id: str, tasks, store,
) -> dict:
    """L3 裁决层（task-gate-single-pass）：done 前置**一次求值**全部规则。

    返回 ``{"ok", "scope", "gaps", "gap_count", "evaluated", "skipped"}``，随 done
    响应附在 ``gate`` 段。**不改变既有 E 码判据与 raise 顺序**（AC3 冻结）：既有
    early guard / deps gate / verify 仍按原语义逐项阻断，本段只提供一次性全景与
    可直接执行的修复命令（设计 §5.4「门禁强度不变，只改何时求值与一次给几条」）。
    """
    try:
        from orchd.gate import SCOPE_DONE, build_context, evaluate

        state = store.replay() if store is not None else {}
        status = getattr((state or {}).get(task_id), "status", None)
        # 设计 D4（task-write-conflict-a3-amend-gate）：此处原有一段只为
        # ``done.file_conflict`` 存在 的 declared 交集计算（claimed/in_review 兄弟
        # 声明与目标声明求交）。该规则已删除——done 主流程从不阻断，并发强制点
        # 改为 claim（进入）与 amend（写集变更）。故连同计算一并移除。
        ctx = build_context(
            project_root, task_def, task_id, state_status=status,
        )
        report = evaluate(SCOPE_DONE, ctx)
    except Exception as exc:  # noqa: BLE001 - 附带报告失败不得影响 done 主流程，但必须留痕
        return {
            OK_KEY: False, "available": False,
            ERROR_KEY: f"{type(exc).__name__}: {exc}",
            HINT_KEY: "gate 全景不可用；既有门禁判据不受影响",
        }
    report["available"] = True
    report["advisory"] = True
    report[HINT_KEY] = "一次性缺口全景；既有 E 码判据与阻断顺序不变（AC3 冻结）"
    return report


def _changelog_collision_policy(args: Any) -> str:
    """从 done 参数解析 collision 策略（真源在 ``orchd.surfaces``）。"""
    from orchd import surfaces as _surfaces

    return _surfaces.resolve_collision_policy(
        getattr(args, "changelog_collision", None),
        allow_legacy=bool(getattr(args, "allow_changelog_collision", False)),
    )


SHORTCIRCUIT_DEGRADED_GUARD = "review_shortcircuit"


SHORTCIRCUIT_FALLBACK_HINT = (
    "熔断尝试未生效，已回落常规审查交接（review_handoff）；done 未受影响"
)


def _shortcircuit_degraded(
    result: dict, reason: str, detail: str, hint: str | None = None,
) -> None:
    """熔断尝试的降级留痕（写进 done 响应的 ``degraded_guards``，不阻断 done）。

    降级方向恒为 fail-closed（不伪造轮次、done 不因熔断尝试失败），但**降级不静默**：
    计数读失败 / 熔断提交抛出都必须可见，否则「这次 done 为什么又挂 handoff」
    无从追溯（task-review-attempt-cap-shortcircuit B1）。

    ``hint`` 必须与后续代码走向一致：计数降级（``count_degraded``）之后仍会照常判定
    「够不够上限」，故不能复用「已回落常规交接」这句（A2）。
    """
    guards = result.setdefault("degraded_guards", [])
    if not isinstance(guards, list):
        return
    guards.append({
        "guard": SHORTCIRCUIT_DEGRADED_GUARD,
        "code": "E030",
        "severity": "warning",
        STATUS_KEY: "failed",
        "reason": reason,
        HINT_KEY: hint or SHORTCIRCUIT_FALLBACK_HINT,
        "context": {COMMAND_KEY: "done"},
        "details": [{"reason": reason, ERROR_KEY: detail}],
    })


def _maybe_shortcircuit_review(
    result: dict,
    tasks: list,
    orchd_dir,
    store,
    agent_id: str,
    task_def,
    task_id: str,
) -> bool:
    """done 后的审查循环熔断（task-review-attempt-cap-shortcircuit）。

    命中条件由 :func:`resolve_shortcircuit_decision` 单一判定（账本活跃+归档的
    ``CHANGES_REQUESTED`` 轮次 ≥ ``max_attempts`` 且任务不要求独立审查）。命中时
    **不再** mint reviewer、**不再**挂 ``review_handoff``，改由 review 的熔断通道
    写 ``REVIEW_SUBMITTED(APPROVED, shortcircuit=true)`` 并走既有受管 merge。

    **可失败但不伤 done**（B1）：本函数接入的是每一次 done 的收尾，且此刻 DONE
    已落账。故两条失败路径都只降级、不抛出——
    ① 决策/计数读失败 → 只留痕（``degraded_guards``）；决策读失败按不命中回落常规
       交接，计数降级则仍按现有口径判定是否够上限（够则照常熔断）；
    ② 熔断提交抛出（E010 声明门 / 材料化 / 生成面失败等）→ 捕获后回落。

    返回 True = 已收口为 completed（调用方不得再挂 handoff）；False 一律交给调用方
    回落常规 handoff（标准审查路径不被熔断尝试堵死）。
    """
    from orchd.review.handoff import resolve_shortcircuit_decision
    from orchd.review import review_submit

    try:
        decision = resolve_shortcircuit_decision(store, task_def, task_id)
    except Exception as exc:  # noqa: BLE001 - 统计失败不得打断 done（B1 ①）
        _shortcircuit_degraded(
            result, "decision_error", f"{type(exc).__name__}: {exc}"
        )
        return False
    if decision.get("degraded"):
        # 计数读降级（活跃/归档段读失败）：只留痕，不改变判定走向——口径不完整只会
        # 让计数偏小，故仍照常判「够不够上限」：够到上限照常熔断，不够则回落常规交接。
        _shortcircuit_degraded(
            result, "count_degraded", str(decision["degraded"]),
            hint=(
                "计数读降级（口径不完整）；已留痕，若计数仍达上限将照常熔断，"
                "否则回落常规审查交接"
            ),
        )
    if not decision["eligible"]:
        return False
    audit_comments = (
        f"[review_shortcircuit] 返修轮次已达上限（已打回 "
        f"{decision['changes_requested_count']} 次 / max_attempts="
        f"{decision[MAX_ATTEMPTS_FIELD]}，require_independent_review=false）："
        f"按审查循环熔断免审收口，引用最近一轮意见 "
        f"{decision['source_event_id']} 复核。"
    )
    try:
        submitted = review_submit(
            store, tasks, agent_id, task_id, None, "APPROVED",
            comments=audit_comments,
            project_root=orchd_dir.parent,
            shortcircuit=True,
        )
    except Exception as exc:  # noqa: BLE001 - 熔断提交抛出不得让 done 失败（B1 ②）
        _shortcircuit_degraded(
            result, "submit_error", f"{type(exc).__name__}: {exc}"
        )
        return False
    block = dict(submitted.get("shortcircuit") or {})
    block[TASK_STATUS_KEY] = submitted.get("task_status")
    block[MERGED_KEY] = submitted.get("merged")
    block[VERDICT_KEY] = submitted.get("verdict")
    if submitted.get("reason"):
        block["reason"] = submitted["reason"]
    result["review_shortcircuit"] = block
    completed = submitted.get("task_status") == STATUS_COMPLETED
    if completed:
        result[STATUS_KEY] = STATUS_COMPLETED
        result["review_handoff_skipped"] = "review_shortcircuit"
    else:
        # 熔断尝试失败不得静默：账本没写、任务仍在 in_review，回落常规审查交接。
        block["fallback"] = "review_handoff"
        result["review_shortcircuit"] = block
    return completed


@_cli_skeleton
def _cmd_done(args, tasks, orchd_dir, master, store, agent_id) -> dict:
    """报告任务完成，提交变更描述与可选的关切事项。

    CLI 参数: args.task（必需）、args.changes / args.changes_file（二选一，
    变更描述）、args.concerns（可选关切事项）。agent 身份由引擎自动按宿主
    注入的 ORCHD_SESSION_ID 派生（session-id-fingerprint），不再有 --agent。
    返回: 完成事件信息。
    """
    from orchd.onboard import done

    agent_id = _require_agent_id(orchd_dir)
    changes = _resolve_text_arg(args.changes, args.changes_file, "--changes", "--changes-file")
    # 红线 #3 硬化：done 前提前校验范围外文件（复用 L3 同一判定 _guard_out_of_scope，不出现两套标准）
    # 提前在 verify 之前失败，verify 未执行
    # task-flat-decl-authority：early guard 的 task_def 经 resolve_declaration_source
    # 解析（flat 下从 main blob 读权威声明；否则陈旧声明会在引擎之前先误拦 E010）。
    from orchd.worktree import resolve_declaration_source as _resolve_decl_early
    _tasks_early = _resolve_decl_early(orchd_dir.parent, tasks, None)[0]
    _task_def_early = {t.get(ID_FIELD, ""): t for t in _tasks_early}.get(args.task)
    surface_entries = _resolve_surface_entries(
        args, _task_def_early, changes, orchd_dir.parent
    )
    if _task_def_early is not None:
        _allow_existing_surface_fragments(orchd_dir.parent, _task_def_early, args.task)
        from orchd.onboard import _guard_out_of_scope as _early_scope_guard
        _early_scope_guard(orchd_dir.parent, _task_def_early, args.task, [])
    # done 期 deps 复检（task-deps-hard-gate）：实际 diff 未登记边 → E042 阻断。
    _done_deps_gate(orchd_dir.parent, args.task, _task_def_early)
    # L3 一次求值（task-gate-single-pass）：随响应附全部缺口全景（advisory）。
    gate_report = _gate_done_report(
        orchd_dir.parent, _task_def_early, args.task, tasks, store
    )
    # D2 / AC5：--allow-degraded 只接受精确 guard 名（拒绝通配），在进入守卫链
    # 前写进进程内名单；done 返回后把真正越过的门禁写成 DEGRADED_OVERRIDE 审计。
    from orchd.gitops.guard.core import (
        active_degraded_overrides,
        set_active_degraded_overrides,
        validate_degraded_override_names,
    )
    _allow_degraded = list(getattr(args, "allow_degraded", None) or [])
    validate_degraded_override_names(_allow_degraded)
    set_active_degraded_overrides(_allow_degraded)
    try:
        result = done(
            store, tasks, agent_id=agent_id, task_id=args.task,
            changes_description=changes or "", concerns=args.concerns,
            project_root=orchd_dir.parent,
            skip_lesson_review=getattr(args, "skip_lesson_review", False),
            surface_entries=surface_entries,
            surface_collision=_changelog_collision_policy(args),
        )
    finally:
        overridden = sorted(active_degraded_overrides())
        set_active_degraded_overrides([])
    result["degraded_overrides"] = _record_degraded_overrides(
        store, args.task, agent_id, overridden, result.get("degraded_guards"),
    )
    if _allow_degraded and not result["degraded_overrides"]["matched"]:
        result["degraded_overrides"]["unused"] = _allow_degraded
    warning = _identity_warning(agent_id, orchd_dir)
    if warning:
        result["warning"] = warning
    result["gate"] = gate_report
    # task-review-handoff-engine：done 成功即交接审查身份与 spawn prompt
    # （引擎 mint reviewer session，实现方无需再拼取号命令）。
    # task-review-attempt-cap-shortcircuit：返修轮次已耗尽（且非独立审查卡）时
    # 由熔断通道直接收口 completed，不再 mint reviewer / 不再挂 handoff。
    if not _maybe_shortcircuit_review(
        result, tasks, orchd_dir, store, agent_id, _task_def_early, args.task
    ):
        _attach_review_handoff(
            result, store, orchd_dir, _task_def_early, args.task, master
        )
    return result


def _record_degraded_overrides(
    store, task_id: str, agent_id: str, names: list[str],
    degraded: list[dict] | None,
) -> dict:
    """把 ``--allow-degraded`` 真正越过的门禁写成 ``DEGRADED_OVERRIDE`` 审计事件。

    D2 / AC5：越过 failed 门禁必须留痕（账本事件），且只能点名**本次确实 failed**
    的门禁；未失败/未出现/``not_applicable`` 的名字不算越过，记入 ``unused``。

    Returns:
        ``{"matched": [...], "unused": [...], "events": [{"guard", "event_id"?}]}``
    """
    from orchd.contracts.events import EVENT_DEGRADED_OVERRIDE
    from orchd.gitops.guard.core import split_degraded_overrides
    from orchd.gitops_ops.events import make_event

    matched, unused = split_degraded_overrides(names, degraded)
    entries = {
        str(entry.get("guard")): entry
        for entry in (degraded or [])
        if isinstance(entry, dict) and entry.get("status") == "overridden"
    }
    written: list[dict] = []
    for name in matched:
        event = make_event(
            task_id,
            agent_id,
            EVENT_DEGRADED_OVERRIDE,
            guard=name,
            guard_status="failed",
            command="done",
            reason="agent 以 --allow-degraded 精确点名放行 failed 门禁",
            evidence={
                key: (entries.get(name) or {}).get(key)
                for key in ("reason", ERROR_KEY, "context")
                if (entries.get(name) or {}).get(key) is not None
            },
        )
        store.append_event(event)
        written.append({"guard": name, EVENT_ID_KEY: event.get("event_id")})
    return {"matched": matched, "unused": unused, "events": written}


def _cmd_review_show(args) -> dict:
    """只读回看任务全部历史审查意见（task-review-comments-readback）。

    与 --verdict 互斥（同时提供直接拒绝）；不写任何事件、不改任务状态、
    不要求会话身份；completed（含归档）与无意见任务均可调用（无意见返回空列表）。
    --type 在回看模式下不作过滤（回看全部历史）。
    """
    from orchd.ledger import Store
    from orchd.cli import _load_tasks
    from orchd.review import extract_declaration_history, extract_review_history

    if getattr(args, "verdict", None) is not None:
        raise OrchdError(
            ErrorCode.E007,
            "--show 与 --verdict 只能二选一",
            [{"arguments": ["--show", "--verdict"]}],
        )
    tasks, orchd_dir, _ = _load_tasks()
    task_map = {t.get(ID_FIELD, ""): t for t in tasks}
    if task_map.get(args.task) is None:
        raise OrchdError(
            ErrorCode.E005,
            f"task '{args.task}' not found in master",
            [{TASK_ID_KEY: args.task, HINT_KEY: f"任务 {args.task} 在 _master.json 中不存在，检查 id 拼写或注册"}],
        )
    store = Store(orchd_dir)
    event_id = getattr(args, "event", None)
    if event_id:
        from orchd.review import find_review_submitted

        found = find_review_submitted(store, args.task, event_id)
        if found["degraded"]:
            raise OrchdError(
                ErrorCode.E030,
                "review --show --event 回读降级：账本或归档不可读",
                found["degraded"],
            )
        if not found["found"]:
            raise OrchdError(
                ErrorCode.E005,
                f"event '{event_id}' not found for task '{args.task}'",
                [{"arguments": ["--event"],
                  HINT_KEY: "该 event_id 不属于此任务、写错或账本中不存在；"
                            "本任务全部轮次可用 review --show --task <id> 查看"}],
            )
        event = found["event"] or {}
        return {
            TASK_ID_KEY: args.task,
            COMMENTS_KEY: event.get("comments", ""),
            COUNT_KEY: 1,
            "event": event,
        }
    history = extract_review_history(store, args.task)
    declarations = extract_declaration_history(store, args.task)
    return {
        TASK_ID_KEY: args.task,
        COMMENTS_KEY: history,
        COUNT_KEY: len(history),
        "declarations": declarations,
    }


def _cmd_review_heartbeat(args) -> dict:
    """刷新审查租约心跳（task-claim-lease-heartbeat）。

    只更新 session runtime 的 ``review_heartbeat_at`` / ``last_seen``，**不写
    账本事件、不提交审查结论**；租约派生据此避免「长时间读文件」被误判 stale。
    ``holds_review_claim`` 是 best-effort 回显（非门禁）。
    """
    from orchd.ledger import Store
    from orchd.ledger.session import session_heartbeat

    orchd_dir = _find_orchd_dir()
    result = session_heartbeat(orchd_dir, review=True)
    result[TASK_ID_KEY] = args.task
    holds = False
    try:
        state = Store(orchd_dir).replay()
        ts = state.get(args.task)
        holds = bool(
            ts is not None
            and getattr(ts, "status", None) == STATUS_IN_REVIEW
            and getattr(ts, "review_claimed_session", None) == result["session_id"]
        )
    except Exception:
        holds = False
    result["holds_review_claim"] = holds
    return result


def _cmd_review(args) -> dict:
    from orchd.cli import _load_tasks
    from orchd.cli import _maybe_archive_ideas
    from orchd.cli._util import _preimport_archive_deps

    """提交审查结果（spec review 或 code review）。

    CLI 参数: args.task（必需）、args.type（spec/code）、
    args.verdict（APPROVED/CHANGES_REQUESTED）、
    args.comments / args.comments_file（可选，二选一）。agent 身份由引擎自动按
    宿主注入的 ORCHD_SESSION_ID 派生（session-id-fingerprint），不再有 --agent。
    返回: 审查事件信息。
    """
    from orchd.ledger import Store
    from orchd.review import review_submit

    if getattr(args, "heartbeat", False):
        return _cmd_review_heartbeat(args)
    if getattr(args, "show", False):
        return _cmd_review_show(args)
    if getattr(args, "verdict", None) is None:
        raise OrchdError(
            ErrorCode.E007,
            "必须提供 --verdict（提交模式），或改用 --show 只读回看",
            [{"arguments": ["--verdict", "--show"]}],
        )
    comments = _resolve_text_arg(
        args.comments, args.comments_file, "--comments", "--comments-file",
        required=False,
    )
    # AC4（设计 ⑫）：审查输出 schema **双向校验**——结构非法（缺字段/未知字段/类型错）
    # 与语义不可能（APPROVED 却带 items、coverage 为空）都直接拒绝，并给可执行修复命令；
    # 不进入人恢复流程（不写事件、不落审查记录）。错误码用 E003（schema 校验），
    # 不动 E007/E010/E017/E020/E039/E014/E016 的既有判据（AC3 冻结）。
    from orchd.gate import validate_review_output

    _schema_gaps = validate_review_output(
        {
            TASK_ID_KEY: args.task,
            VERDICT_KEY: args.verdict,
            COMMENTS_KEY: comments or "",
            PHASE_FIELD: args.type or "code",
        }
    )
    if _schema_gaps:
        raise OrchdError(
            ErrorCode.E003,
            "审查输出 schema 非法：已拒绝（按 fix_command 修正后重试）",
            [gap.as_dict() for gap in _schema_gaps],
        )
    tasks, orchd_dir, master = _load_tasks()
    task_map = {t.get(ID_FIELD, ""): t for t in tasks}
    if task_map.get(args.task) is None:
        raise OrchdError(
            ErrorCode.E005,
            f"task '{args.task}' not found in master",
            [{TASK_ID_KEY: args.task, HINT_KEY: f"任务 {args.task} 在 _master.json 中不存在，检查 id 拼写或注册"}],
        )
    store = Store(orchd_dir)
    agent_id = _require_agent_id(orchd_dir)
    # 终态归档依赖预导入（task-review-archive-selfdelete-fix AC1）：review_submit
    # 成功（code APPROVED）会终态回收任务 worktree，连带删除本进程 orchd 源码
    # 目录；归档唯一懒加载点 orchd.ideas 必须在源码尚存时绑定进 sys.modules，
    # 否则回收后再导入即 ModuleNotFoundError（归档静默失效）。预导入失败不阻断
    # ——_maybe_archive_ideas 的子进程兜底会接管。
    _preimport_archive_deps()
    result = review_submit(
        store, tasks, agent_id=agent_id, task_id=args.task,
        review_type=args.type, verdict=args.verdict, comments=comments,
        project_root=orchd_dir.parent,
        rework_scope=getattr(args, "rework_scope", None),
    )
    warning = _identity_warning(agent_id, orchd_dir)
    if warning:
        result["warning"] = warning
    # 任务进入终态后自动触发 IDEAS 归档（best-effort，用户无感）
    if result.get("task_status") == STATUS_COMPLETED:
        result["ideas_archive"] = _maybe_archive_ideas(orchd_dir)
    # two_phase：spec APPROVED 只写 REVIEW_READY(code)，不会再次 done，
    # 故在此按 done 同款链路补挂 code 阶段交接（引擎 mint 身份 + 渲染 prompt +
    # 落盘 <task>-code.json）。review 响应不走 done 专用的预算引用化。
    if result.get("next_review") == "code":
        _attach_review_handoff(
            result, store, orchd_dir, task_map.get(args.task), args.task, master,
            review_created={"type": "code"},
            apply_budget=False,
        )
    return result


def register(sub) -> None:
    """注册 workflow 模块的子命令。"""
    # request
    p = sub.add_parser("request", help="获取下一个候选任务")
    p.add_argument("--capabilities", nargs="*")
    p.add_argument("--exclude", nargs="*")
    p.add_argument("--sort", choices=["importance", "downstream", "hours"])
    p.add_argument("--auto-claim", action="store_true",
                   help="request 成功返回候选后自动执行 claim（绕过人工确认，适合无人值守场景）")
    p.add_argument("--with-context", action="store_true",
                   help="--auto-claim 时附加全部共享上下文（默认按需）")
    p.add_argument("--max-active", type=int, default=None,
                   help="全局活跃（claimed）任务数达到该值时拒绝候选（容量控制）")
    p.add_argument("--phase", default=None,
                   help="指定阶段名（覆盖自动推进）；不在 tasks[] 的 phase 取值集合时返回结构化提示而非静默空候选")
    p.set_defaults(func=_cmd_request)

    # claim
    p = sub.add_parser("claim", help="认领任务")
    p.add_argument("--task", required=True)
    p.add_argument("--as", dest="as_role", choices=["impl", "implementer", "reviewer"],
                   help="显式认领角色；缺省时由跃迁表派生（pending→implementer，"
                        "in_review→reviewer）")
    p.add_argument("--type", dest="review_type", choices=["spec", "code"],
                   help="reviewer 认领时指定审查阶段（默认锁任务当前阶段）")
    p.add_argument("--confirm", action="store_true",
                   help="确认执行认领（无 --confirm 时仅输出预览，不写事件、不建分支）")
    p.add_argument("--with-context", action="store_true",
                   help="显式附加全部共享上下文（architecture + conventions），默认按需")
    p.add_argument("--force", action="store_true",
                   help="绕过 retract 认领冷却期（task-retract-bind-cooloff）")
    p.add_argument("--json", action="store_true",
                   help="统一 JSON 信封输出（{schema_version, ok, code, action, data, "
                        "warnings, next_action}）")
    p.set_defaults(func=_cmd_claim)

    # done
    p = sub.add_parser("done", help="报告任务完成")
    p.add_argument("--task", required=True)
    p.add_argument("--changes")
    p.add_argument("--changes-file", help="从文件读取变更描述（UTF-8），与 --changes 二选一")
    p.add_argument("--concerns")
    p.add_argument("--skip-lesson-review", dest="skip_lesson_review",
                   action="store_true",
                   help="跳过 lesson 收尾 hook（CI/CD/自动化场景，§8.6 bypass）")
    p.add_argument("--allow-degraded", dest="allow_degraded", action="append",
                   metavar="GUARD",
                   help="越过 failed 门禁并留 DEGRADED_OVERRIDE 审计（精确 guard 名，"
                        "仅对 status=failed 生效；可重复）")
    p.add_argument("--surface-entry", dest="surface_entry", action="append",
                   help="done 期写落地面片段（JSON：{surface,category,summary}；可重复）")
    p.add_argument("--changelog-category", dest="changelog_category",
                   help="CHANGELOG 片段分类（added/changed/deprecated/removed/fixed/security）")
    p.add_argument("--changelog-summary", dest="changelog_summary",
                   help="CHANGELOG 片段摘要（缺省取 --changes 首行，其次任务名）")
    p.add_argument("--changelog-collision", dest="changelog_collision",
                   choices=["error", "replace", "append"], default=None,
                   help="同任务片段已存在时的策略：error 报错（默认）/ replace 重写 / "
                        "append 追加到既有行尾")
    p.add_argument("--allow-changelog-collision", dest="allow_changelog_collision",
                   action="store_true",
                   help="兼容别名：等价 --changelog-collision replace")
    p.add_argument("--response-file", dest="response_file", default=None,
                   help="把完整响应 JSON 原子写入指定路径（UTF-8/LF，与 stdout 逐字段"
                        "一致；外层 shell/tool 超时后响应仍可取回，"
                        "task-runtime-cli-contracts AC1）")
    p.add_argument("--json", action="store_true",
                   help="统一 JSON 信封输出（{schema_version, ok, code, action, data, "
                        "warnings, next_action}）")
    p.set_defaults(func=_cmd_done)

    # review
    p = sub.add_parser("review", help="提交审查结果")
    p.add_argument("--task", required=True)
    # review-unify-r2：unified 单阶段模式下无需 --type（一次 APPROVED 即 merge）；
    # two_phase 模式仍须传 spec/code。
    p.add_argument("--type", required=False, choices=["spec", "code"],
                   help="审查阶段（spec/code）；unified 单阶段模式下可省略")
    p.add_argument("--verdict", required=False, choices=["APPROVED", "CHANGES_REQUESTED"],
                   help="审查结论（提交模式必填；--show 回看模式下不得提供）")
    p.add_argument("--comments")
    p.add_argument("--comments-file", help="从文件读取审查意见（UTF-8），与 --comments 二选一")
    p.add_argument("--rework-scope", choices=["spec", "code"], default=None,
                   help="打回范围分类（仅 code 阶段 CHANGES_REQUESTED 可用：code=仅实现问题，返工直达 code；缺省 spec=全退重走）")
    p.add_argument("--show", action="store_true",
                   help="只读回看该任务全部历史审查意见（与 --verdict 互斥，不写事件）")
    p.add_argument("--event",
                   help="--show 模式下按 event_id 回读单轮审查意见原文（归档感知）")
    p.add_argument("--heartbeat", action="store_true",
                   help="只刷新审查租约心跳（不提交结论、不写账本事件；长审查按节奏续租）")
    p.add_argument("--json", action="store_true",
                   help="统一 JSON 信封输出（{schema_version, ok, code, action, data, "
                        "warnings, next_action}）")
    p.set_defaults(func=_cmd_review)

