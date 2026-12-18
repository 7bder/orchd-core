from __future__ import annotations
from pathlib import Path
from typing import Any
from orchd.constants import ORCHD_ADMIN_TOKEN_ENV
from orchd.contracts.events import (
    EVENT_FORCE_STATUS, FORCE_TARGET_STATUSES, STATUS_CLAIMED, STATUS_COMPLETED,
    STATUS_PENDING, TERMINAL_STATUSES,
)
from orchd.errors import ErrorCode, OrchdError
from orchd.gitops import hook_uninstall
from orchd.gitops_ops import make_event as _make_event
from orchd.ledger import Store, TaskState, resolve_store_dir
from orchd.ledger.lease import busy_leases, derive_leases, lease_for_task
from orchd.contracts.responses import (
    BRANCH_KEY, COMMAND_KEY, COUNT_KEY, ERROR_KEY, GUIDANCE_KEY, HINT_KEY,
    TASK_ID_KEY, WARNINGS_KEY,
)
from orchd.ledger.transitions import FORCE_ESCAPE_HATCHES as _FORCE_ESCAPE_HATCHES
from orchd.onboard.control_revive import (
    _revive_reject_surface_declarations, _validate_revive_evidence,
)
_FORCE_TARGETS = FORCE_TARGET_STATUSES
_ERROR_DETAIL_PREVIEW_CHARS = 300
_PUSH_LOG_LIMIT = 10

def _wrap(name):
    def call(*a, **k):
        from orchd.onboard import control as _m
        return getattr(_m, name)(*a, **k)
    return call

_admin_token_present = _wrap("_admin_token_present")
_cascade_retract_open_claim = _wrap("_cascade_retract_open_claim")
_force_status_previous_state = _wrap("_force_status_previous_state")
_git_read = _wrap("_git_read")
_is_bookkeeping_only_transition = _wrap("_is_bookkeeping_only_transition")
_known_task_ids = _wrap("_known_task_ids")
_mutation_worktree_for_task = _wrap("_mutation_worktree_for_task")
_normalize_superseded_by = _wrap("_normalize_superseded_by")
_session_id_of = _wrap("_session_id_of")
_task_completed_epoch = _wrap("_task_completed_epoch")
_unbind_after_cascade = _wrap("_unbind_after_cascade")
_validate_superseded_by = _wrap("_validate_superseded_by")

def _authorize_force_status(
    store: Store,
    state: dict[str, TaskState],
    task_id: str,
    agent_id: str,
):
    """力控鉴权（E034）：返回命中的在开租约（无在开认领 → None）。

    授权来源（brief：持租约 owner 或 ``ORCHD_ADMIN_TOKEN``）：
      1. 无在开租约——没有可被抢占的归属，直接放行（保持历史零回归）；
      2. 调用者即租约 owner（session 优先，与 ``busy_leases`` 同源）；
      3. ``agent_id == "admin"``（历史控制面身份，保留）或 ``ORCHD_ADMIN_TOKEN``
         非空（管理员显式授权）；
      4. 租约已 ``releasable``（对端会话已退出 / 心跳超 lease.ttl_s）——按僵尸
         接管放行。
    其余一律 E034 拒绝，并在 details/hint 给出申请方式。
    """
    leases = derive_leases(store, state)
    lease = lease_for_task(leases, task_id)
    if lease is None:
        return None
    if agent_id == "admin" or _admin_token_present():
        return lease
    session_id = _session_id_of(store)
    owned = busy_leases(
        leases, kind=lease.kind, agent_id=agent_id, session_id=session_id,
    )
    if any(item.task_id == task_id for item in owned):
        return lease
    if lease.releasable:
        return lease
    raise OrchdError(
        ErrorCode.E034,
        f"force_status_not_authorized: task '{task_id}' 的"
        f"{'实现' if lease.kind == 'implement' else '审查'}认领仍由 "
        f"'{lease.owner}' 持有（state={lease.state}），调用者 '{agent_id}' 无权力控",
        [{
            TASK_ID_KEY: task_id,
            "reason": "force_status_not_authorized",
            "owner": lease.owner,
            "owner_session": lease.owner_session,
            "lease_kind": lease.kind,
            "lease_state": lease.state,
            "lease_reason": lease.reason,
            "heartbeat_age_s": lease.heartbeat_age_s,
            "ttl_s": lease.ttl_s,
            "caller": agent_id,
            "auth_sources": [
                "租约 owner 本人（同一会话）",
                f"管理员：设置环境变量 {ORCHD_ADMIN_TOKEN_ENV} 后重试",
                "等待对端心跳超过 lease.ttl_s（僵尸租约可接管）",
            ],
            COMMAND_KEY: (
                "python .orchd/__main__.py status  # 查看 "
                f"{'stale_claims' if lease.kind != 'review' else 'stale_reviews'}"
                " 与租约持有者"
            ),
            HINT_KEY: "力控鉴权失败：请由租约 owner 本人操作、或管理员设置 "
                      f"{ORCHD_ADMIN_TOKEN_ENV} 后重试、或等待心跳过期后按僵尸接管；"
                      "不要在无授权时改用其他通道绕过",
        }],
    )
def _has_task_git_artifacts(project_root: Path, task_id: str) -> bool:
    """任务是否留下 git 产物（任务 worktree 目录或 ``task/<id>`` 分支）。
    账本型豁免（从未认领的 pending→cancelled）以「零 git 变更」为契约；但分支/工作树
    可能由协议外或历史操作遗留，此时回收仍是必要动作（force-recycle 用例的形态）。
    探不明按「存在」处理，交给 ``remove_task_wt`` 的安全闸判定。
    """
    import subprocess
    from orchd.line_ctx import resolve_task_branch_for
    branch = resolve_task_branch_for(project_root, task_id)
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "--verify", "--quiet",
             f"refs/heads/{branch}"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=30,
        )
        if proc.returncode == 0:
            return True
    except (subprocess.SubprocessError, OSError):
        return True
    try:
        from orchd.worktree import detect_layout
        layout = detect_layout(project_root)
        wt_root = layout.get("task_wt_root")
        if wt_root is not None:
            return any(
                path.name.endswith(task_id) for path in Path(wt_root).glob("*")
                if path.is_dir()
            )
    except Exception:  # noqa: BLE001 - 探测失败不改变回收安全闸语义
        return False
    return False
def force_status(
    store: Store,
    agent_id: str,
    task_id: str,
    target_status: str,
    reason: str,
    assignee: str | None = None,
    force: bool = False,
    project_root: Path | None = None,
    evidence_sha: str | None = None,
    test_data: bool = False,
    force_recycle: bool = False,
    discard_uncommitted: bool = False,
    discard_confirmed: bool = False,
    tasks: list[dict[str, Any]] | None = None,
    superseded_by: list[str] | None = None,
) -> dict[str, Any]:
    """强制设置任务状态。
    受两层约束：
      1. 目标状态必须在 _FORCE_TARGETS 集合内（pending / claimed / completed / cancelled）。
      2. "允许从"矩阵：每个目标状态仅允许从特定源状态跳转，
         例如 claimed 只能从 pending 强制，completed 只能从 in_review 强制，
         cancelled 可从 pending / claimed / done / in_review 强制。
    这避免了不合逻辑的状态跳转（如从 pending 直接强制到 completed 跳过审查）。
    逃生口（M-3，2026-08-12）：矩阵外的两条"合理但不鼓励"跳转——
    claimed→completed（弃坑但功能已完成）与 cancelled→pending（误取消复活）——
    仅当 ``force=True``（CLI ``--force`` 显式二次确认）时放行；否则仍抛 E007。
    ``force`` 对白名单之外的非法跳转不生效，防止绕过正常审查/终态保护。
        复活门禁（task-force-status-revive-guard，2026-08-24 事故修复）：completed→pending
        已**移出** ``_ALLOWED_FROM["pending"]`` 默认矩阵（不再无 --force 直接放行），
        纳入需 ``--force + --evidence-sha <commit>``（git 证据严格校验）的复活路径：
        sha 必须存在、是 main 祖先、提交时间晚于该任务完成时间——任一不满足 E007 拒绝。
        ``test_data``（task-p2-ledger-audit-noise）：测试注入的 FORCE_STATUS 事件
        标记 ``test_data=True``，使 ``revive_audit`` / ``status`` 的复活扫描能区分
        生产复活与测试污染（测试数据不产生审计告警）。仅作事件标记，不影响状态机
        流转与任何门禁逻辑；生产路径默认 ``False``（零回归）。
        ``force_recycle``（task-force-status-force-recycle-flag）：终态回收
        （completed / cancelled）删 ``task/<id>`` 分支时的显式丢弃开关，透传给
        :func:`orchd.worktree.remove_task_wt`。缺省 ``False``——未合并到主分支的
        任务分支**拒绝删除**并留痕 ``branch_delete_refused``（红线：不得用 ``-D``
        销毁未合并提交）；仅显式 ``True``（CLI ``--force-recycle``）才允许 ``-D``，
        提交不可恢复，动作记入 ``recycle_log``（``mode=-D`` + ``unmerged_commits``）。
        ``discard_uncommitted`` / ``discard_confirmed``
        （task-cont-dirty-worktree-ladder）：脏 worktree 回收的显式丢弃出口——
        仅双旗标齐备（CLI ``--discard-uncommitted --confirm``）才允许 force 丢弃
        未提交改动（``discarded_uncommitted``）；单旗标 E007 拒绝。缺省走五级
        降级（L1 干净 remove → L2 救援提交 → L3 目录隔离 → L4 bundle+patch →
        L5 原地保留）；``force_recycle`` 只作用于未合并分支删除，不承担丢弃脏
        工作区。
        ``superseded_by``（task-pending-cancel-bookkeeping）：结构化替代关系——
        取消/关闭该卡时指明由哪些任务接替其职责（CLI ``--superseded-by`` 可重复）。
        写入 FORCE_STATUS 事件并原样回显，便于审计「为什么这张卡没了」；自指或
        指向未登记任务 → E007。
        账本型豁免（task-pending-cancel-bookkeeping）：``(cancelled, pending)``
        且账本中该任务从未出现认领/生命周期变更事件时，本次 force-status 是**纯
        账本记账**——无分支、无 worktree、无 hook 归属，故跳过
        ``release_task_lifecycle`` 与 ``remove_task_wt`` / ``hook_uninstall``
        回收块（返回 ``git_untouched=True``），不触碰任何 git 状态。
        """
    if target_status not in _FORCE_TARGETS:
        raise OrchdError(
            ErrorCode.E007,
            f"invalid_state: cannot force to '{target_status}' (legal: {sorted(_FORCE_TARGETS)})",
            [{"target": target_status, "legal_targets": sorted(_FORCE_TARGETS)}],
        )
    if target_status == STATUS_CLAIMED and not assignee:
        raise OrchdError(
            ErrorCode.E007,
            "invalid_state: force to 'claimed' requires --assignee",
            [{"target": STATUS_CLAIMED, "missing": "assignee"}],
        )
    if discard_uncommitted and not discard_confirmed:
        # task-cont-dirty-worktree-ladder：丢弃未提交改动必须双旗标显式授权
        # （CLI --discard-uncommitted --confirm）；单旗标一律拒绝，防误触。
        raise OrchdError(
            ErrorCode.E007,
            "invalid_flags: --discard-uncommitted requires --confirm "
            "(explicit discard of uncommitted changes needs both flags)",
            [{"flag": "--discard-uncommitted", "missing": "--confirm"}],
        )
    store.acquire_lock()
    mutation_record: dict[str, Any] | None = None
    try:
        integrity_warnings = store.check_integrity()
        state = store.replay()
        ts = state.get(task_id)
        current = ts.status if ts else STATUS_PENDING
        superseded_by_normalized = _normalize_superseded_by(superseded_by)
        _validate_superseded_by(
            task_id, superseded_by_normalized, _known_task_ids(tasks, store))
        # 账本型豁免判定必须与状态读取在同一锁窗口内（避免并发认领后误判）。
        bookkeeping_only = _is_bookkeeping_only_transition(
            store, task_id, current, target_status)
        # 力控鉴权（task-control-plane-compensate）：在开租约存在时，只有 owner /
        # admin 凭据 / 可接管僵尸租约可执行；其余 E034（含申请方式）。
        active_lease = _authorize_force_status(store, state, task_id, agent_id)
        previous_state = _force_status_previous_state(ts)
        # "允许从" 校验矩阵（completed→pending 已移出，见复活门禁）
        # task-rework-transaction：力控矩阵单一真源（禁止在控制面再复制白名单）。
        from orchd.ledger.transitions import force_status_allowed_from
        allowed = force_status_allowed_from().get(target_status, frozenset())
        if current not in allowed:
            in_hatch = (target_status, current) in _FORCE_ESCAPE_HATCHES
            # 复活门禁：completed→pending 严格路径（--force + --evidence-sha git 证据）
            is_revive = current == STATUS_COMPLETED and target_status == STATUS_PENDING
            if is_revive:
                if not force:
                    raise OrchdError(
                        ErrorCode.E007,
                        f"revive_blocked: completed→pending 复活 '{task_id}' 需 --force 显式确认"
                        "（防止无授权复活已完成任务）",
                        [{TASK_ID_KEY: task_id, "missing": "--force"}],
                    )
                if not evidence_sha:
                    raise OrchdError(
                        ErrorCode.E007,
                        f"revive_blocked: completed→pending 复活 '{task_id}' 需 "
                        "--evidence-sha <commit>（git 证据，须为 main 祖先且晚于任务完成）",
                        [{TASK_ID_KEY: task_id, "missing": "--evidence-sha"}],
                    )
                _validate_revive_evidence(
                    project_root, evidence_sha, _task_completed_epoch(store, task_id), task_id
                )
                _revive_reject_surface_declarations(project_root, task_id, tasks)
            elif force and in_hatch:
                pass  # 显式逃生口：放行
            else:
                hint = (
                    "；如需走逃生口（claimed→completed / cancelled→pending）请加 --force"
                    if in_hatch
                    else ""
                )
                raise OrchdError(
                    ErrorCode.E007,
                    f"invalid_state: cannot force '{task_id}' from '{current}' to '{target_status}'"
                    f" (allowed from: {sorted(allowed)}){hint}",
                    [{TASK_ID_KEY: task_id, "current": current, "target": target_status,
                      "allowed_from": sorted(allowed)}],
                )
        # task-worktree-mutation-guard：控制面事务也经工作树变更门（审计预检）。
        # abandon 语义不阻断力控（解困动作不被 git 故障堵死），但把脏树清单 /
        # 备份 sha256 / 出口写进 FORCE_STATUS.details.worktree_mutation；真正丢弃
        # 由下方 release_task_lifecycle 的同一道门执行（双旗标授权）。
        if not bookkeeping_only:
            _mutation_root = _mutation_worktree_for_task(store, task_id, project_root)
            if _mutation_root is not None:
                from orchd.worktree.mutation import (
                    ACTION_FORCE_STATUS,
                    guarded_tree_mutation,
                )
                mutation_record = guarded_tree_mutation(
                    _mutation_root,
                    action=ACTION_FORCE_STATUS,
                    command="force-status",
                    task_id=task_id,
                    agent_id=agent_id,
                    require_clean=True,
                    discard_worktree=discard_uncommitted,
                    discard_confirmed=discard_confirmed,
                    execute_discard=False,
                    mode="abandon",
                )
        # W-5 逃生舱语义一致性：completed 终态 = 状态终态 + 代码落 main，二者由引擎一并
        # 保证。任务分支领先 main 时自动 --ff-only 快进落码后再置终态；与 main 分叉则拒绝
        # 自动合并（仅接受快进，防止静默并入错误代码）并返回冲突指引交人工。
        merge_state: dict[str, Any] | None = None
        if target_status == STATUS_COMPLETED and project_root:
            from orchd.gitops_ops import try_ff_merge_to_main
            merge_state = try_ff_merge_to_main(project_root, task_id)
            if merge_state and merge_state.get("state") == "diverged":
                raise OrchdError(
                    ErrorCode.E007,
                    f"force_complete_diverged: 任务分支 {merge_state.get('branch')} 与 main "
                    "已分叉，无法自动快进合并（逃生舱仅接受 --ff-only）。请先手工解决分叉"
                    "（合并/rebase）使任务分支可快进到 main，再重新 force-status completed，"
                    "防止静默并入错误代码。",
                    [{TASK_ID_KEY: task_id, BRANCH_KEY: merge_state.get("branch"),
                      GUIDANCE_KEY: "resolve_divergence_then_retry"}],
                )
        # 控制面事务（task-control-plane-compensate）：同锁内先级联关闭该任务的
        # open CLAIMED / REVIEW_CLAIMED（只撤回认领事件本身），再把 cascade ids
        # 写入 FORCE_STATUS，最后解绑旧 worktree。三者同属一次力控事务：
        #   · 不留悬垂审查认领——hook 的 review_freeze 标记随 RETRACT 立即解冻；
        #   · reviewer 之后提交得到「认领已被级联撤回 + 重新 claim」的可操作错误；
        #   · 实现者重新 claim 时不会在旧 worktree 上重复实现。
        cascade_reason = (
            f"force-status {current}→{target_status}: {reason}"
        )
        cascade_ids = _cascade_retract_open_claim(
            store, task_id, agent_id, cascade_reason, active_lease,
        )
        event = _make_event(
            task_id, agent_id, EVENT_FORCE_STATUS,
            target_status=target_status,
            reason=reason,
        )
        # previous_state：FORCE_STATUS_CORRECTION 的精确还原源（含 owner / 审查字段 /
        # attempt_count），使「纠正往返」不依赖人工重建派生字段。
        event["previous_state"] = previous_state
        if cascade_ids:
            event["cascade_event_ids"] = list(cascade_ids)
        if assignee:
            event["assignee"] = assignee
        # 持久化复活证据（task-force-status-revive-audit 依赖）：completed→pending 复活
        # 经 revive-guard 校验的 evidence_sha 必须落库，否则 revive 标记/巡检无法展示证据。
        if evidence_sha:
            event["evidence_sha"] = evidence_sha
        if test_data:
            event["test_data"] = True
        if superseded_by_normalized:
            event["superseded_by"] = superseded_by_normalized
        if mutation_record is not None:
            # 工作树变更门留痕（加法式；不新增事件类型/不扩 CONTRACTS 字段集）。
            event["details"] = {"worktree_mutation": mutation_record}
        store.append_event(event)
        unbind_result: dict[str, Any] | None = None
        if cascade_ids:
            unbind_result = _unbind_after_cascade(store, task_id, agent_id)
        new_state = store.replay()
        store.update_checkpoint(new_state)
    finally:
        store.release_lock()
    # 生命周期终态收敛（task-pass9-lifecycle-release-invariant）：force-status 同属
    # 放弃/强制路径，abandon 模式尽力恢复主工作树 trunk 基线（best-effort 不阻断
    # 控制面；失败降级为 stranded 明细透出）。账本型豁免下不触 git，整块跳过。
    release_info: dict[str, Any] | None = None
    if project_root and not bookkeeping_only:
        from orchd.gitops.guard import release_task_lifecycle
        release_info = release_task_lifecycle(
            store, project_root,
            task_id=task_id, agent_id=agent_id,
            command="force-status", mode="abandon",
            discard_worktree=discard_uncommitted,
            discard_confirmed=discard_confirmed,
        )
    result = {
        "forced": True,
        TASK_ID_KEY: task_id,
        "previous_status": current,
        "new_status": target_status,
        "reason": reason,
    }
    if superseded_by_normalized:
        result["superseded_by"] = superseded_by_normalized
    if cascade_ids:
        # 级联列表随响应回显（与事件内 cascade_event_ids 同源），便于测试/审计断言。
        result["cascade_event_ids"] = list(cascade_ids)
    if unbind_result is not None:
        result["worktree_unbind"] = unbind_result
    if bookkeeping_only:
        result["git_untouched"] = True
    if release_info is not None:
        result["checked_out_main"] = release_info.get("checked_out_main")
        if release_info.get("stranded"):
            result["stranded"] = release_info["stranded"]
    _lifecycle_mutation = (release_info or {}).get("worktree_mutation")
    if _lifecycle_mutation is not None:
        result["worktree_mutation"] = _lifecycle_mutation
    elif mutation_record is not None:
        result["worktree_mutation"] = mutation_record
    # W-5：completed 逃生隐含的落码结果透出（merged / already_in_main / None）。
    if target_status == STATUS_COMPLETED and merge_state is not None:
        result["merge"] = merge_state
    # task-14-worktree-lifecycle（AC3）：终态（completed/cancelled）自动回收任务
    # worktree（git worktree remove + 删分支 + 解绑，best-effort）。
    # force-recycle：显式丢弃未合并分支（缺省 False → remove_task_wt 拒绝删除
    # 未合并分支并返回 branch_delete_refused，红线保护）。
    if target_status in TERMINAL_STATUSES and project_root and (
        not bookkeeping_only or _has_task_git_artifacts(project_root, task_id)
    ):
        from orchd.worktree import remove_task_wt
        try:
            result["worktree_recycled"] = remove_task_wt(
                project_root, task_id, resolve_store_dir(store.orchd_dir),
                force_recycle=force_recycle,
                discard_uncommitted=discard_uncommitted,
                discard_confirmed=discard_confirmed,
            )
        except Exception as exc:
            # best-effort（task-unbind-recycle-audit-best-effort）：解绑/回收
            # 异常降级为结构化 warning 并透出，不再导致 force_status 落 E999。
            code = getattr(getattr(exc, "code", None), "name", type(exc).__name__)
            result["worktree_recycled"] = {
                "removed": False,
                "unbound": False,
                ERROR_KEY: f"{code}: {exc}"[:_ERROR_DETAIL_PREVIEW_CHARS],
                WARNINGS_KEY: [{
                    "code": "worktree_recycle_failed",
                    TASK_ID_KEY: task_id,
                    ERROR_KEY: f"{code}: {exc}"[:_ERROR_DETAIL_PREVIEW_CHARS],
                }],
            }
        # L3 pre-commit hook 卸载（best-effort）：force_status 直达终态时兜底，
        # 防止任务级 hook 残留（与 done/retract 一致）。该通道常被用于清理僵尸
        # 认领，此时他人很可能仍在实现 ⇒ 与其他三处同样受活跃认领门控约束
        # （task-debug-hook-active-gate）。
        hook_uninstall(project_root, orchd_dir=store.orchd_dir)
    if integrity_warnings:
        result["integrity_warnings"] = integrity_warnings
    return result
def _worktree_status_entries(project_root: Path) -> list[dict[str, str]] | None:
    """主工作树 porcelain 条目（None = git 不可用，区别于「干净」的空列表）。"""
    proc = _git_read(project_root, "status", "--porcelain=v1", "--untracked-files=all")
    if proc is None or proc.returncode != 0:
        return None
    entries: list[dict[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        path = line[3:].strip()
        if " -> " in path:  # 重命名行取目标路径
            path = path.split(" -> ", 1)[1]
        path = path.replace("\\", "/").strip('"')
        if not path:
            continue
        if code == "??":
            state = "untracked"
        elif code[0] != " ":
            state = "staged"
        else:
            state = "modified"
        entries.append({"path": path, "state": state, "code": code.strip()})
    return entries
def _remote_push_section(project_root: Path) -> dict[str, Any]:
    """远端推送段：当前分支相对 upstream 的领先提交（无 upstream 显式留痕）。"""
    branch_proc = _git_read(project_root, "rev-parse", "--abbrev-ref", "HEAD")
    branch = ((branch_proc.stdout or "").strip()
              if branch_proc is not None and branch_proc.returncode == 0 else None)
    up_proc = _git_read(
        project_root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"
    )
    upstream = ((up_proc.stdout or "").strip()
                if up_proc is not None and up_proc.returncode == 0 else None)
    if not upstream:
        return {
            COUNT_KEY: 0, BRANCH_KEY: branch, "upstream": None, "commits": [],
            "reason": "no_upstream" if branch else "git_unavailable",
            HINT_KEY: (
                "当前分支无 upstream：先 git push -u <remote> <branch> 建立追踪，"
                "之后本段才会列出待推送提交"
                if branch else "git 不可用（非仓库 / git 缺席）"
            ),
        }
    count_proc = _git_read(project_root, "rev-list", "--count", "@{u}..HEAD")
    raw_count = ((count_proc.stdout or "").strip()
                 if count_proc is not None and count_proc.returncode == 0 else "")
    count = int(raw_count) if raw_count.isdigit() else 0
    commits: list[dict[str, str]] = []
    if count:
        log_proc = _git_read(
            project_root, "log", f"-n{_PUSH_LOG_LIMIT}", "--format=%h%x1f%s", "@{u}..HEAD"
        )
        for line in ((log_proc.stdout or "").splitlines() if log_proc is not None else []):
            sha, _, subject = line.partition("")
            if sha.strip():
                commits.append({"sha": sha.strip(), "subject": subject.strip()})
    return {
        COUNT_KEY: count, BRANCH_KEY: branch, "upstream": upstream,
        "commits": commits, "reason": None,
    }
