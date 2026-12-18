from __future__ import annotations
import subprocess
from pathlib import Path
from typing import Any
from orchd.constants import ORCHD_ADMIN_TOKEN_ENV
from orchd.contracts.events import (
    EVENT_CLAIMED, EVENT_DONE, EVENT_FORCE_STATUS, EVENT_FORCE_STATUS_CORRECTION,
    EVENT_REVIEW_READY, EVENT_REVIEW_SUBMITTED, TASK_STATUSES,
)
from orchd.errors import ErrorCode, OrchdError
from orchd.gitops import get_default_branch as _get_default_branch
from orchd.gitops_ops import make_event as _make_event
from orchd.ledger import Store, TaskState
from orchd.contracts.responses import BRANCH_KEY, COMMAND_KEY, HINT_KEY, TASK_ID_KEY
_REVIVE_BLOCKING_SURFACE_MODES = frozenset({"fragments", "generated"})

def _wrap(name):
    def call(*a, **k):
        from orchd.onboard import control as _m
        return getattr(_m, name)(*a, **k)
    return call

_admin_token_present = _wrap("_admin_token_present")
_load_master_tasks = _wrap("_load_master_tasks")
_normalize_surface_path = _wrap("_normalize_surface_path")

def _validate_revive_evidence(
    project_root: Path | None,
    evidence_sha: str,
    completed_epoch: float | None,
    task_id: str,
) -> None:
    """严格校验复活证据 commit（task-force-status-revive-guard，completed→pending 门禁）。

    三项校验，任一不满足抛 E007 拒绝复活：
      1. git 仓库可用（``project_root`` 非空）。
      2. ``evidence_sha`` 指向真实 commit，且是默认分支（main/master）的祖先。
      3. 该 commit 的提交时间（epoch 秒）**晚于**任务最近一次完成时间。

    git 证据保证复活"事后有据可查"：commit 必须落在任务完成后且已进入主干，
    避免用任意/陈旧 sha 蒙混过关。``completed_epoch`` 无法确定时同样拒绝。
    """
    if project_root is None:
        raise OrchdError(
            ErrorCode.E007,
            f"revive_blocked: 复活 '{task_id}' 需 git 仓库做证据校验（project_root 缺失）",
            [{TASK_ID_KEY: task_id, "missing": "project_root"}],
        )

    def _git(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(project_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    try:
        # 1. sha 必须是有效 commit（rev-parse --verify 失败返回非 0）
        verify = _git(["rev-parse", "--verify", "--quiet", f"{evidence_sha}^{{commit}}"])
        if verify.returncode != 0:
            raise OrchdError(
                ErrorCode.E007,
                f"revive_blocked: 复活 '{task_id}' 证据 sha '{evidence_sha}' 不是有效 commit",
                [{TASK_ID_KEY: task_id, "evidence_sha": evidence_sha, "reason": "not_a_commit"}],
            )

        # 2. 必须是默认分支祖先
        branch = _get_default_branch(project_root)
        if branch is None:
            raise OrchdError(
                ErrorCode.E007,
                f"revive_blocked: 复活 '{task_id}' 无法判定默认分支，"
                f"证据 sha '{evidence_sha}' 校验中止",
                [{"task_id": task_id, "evidence_sha": evidence_sha,
                  "reason": "no_default_branch"}],
            )
        anc = _git(["merge-base", "--is-ancestor", evidence_sha, branch])
        if anc.returncode != 0:
            raise OrchdError(
                ErrorCode.E007,
                f"revive_blocked: 复活 '{task_id}' 证据 sha '{evidence_sha}' 不是 {branch} 的祖先",
                [{TASK_ID_KEY: task_id, "evidence_sha": evidence_sha, BRANCH_KEY: branch,
                  "reason": "not_ancestor"}],
            )

        # 3. 提交时间必须晚于任务最近一次完成时间（严格证据，无法证明则拒绝）
        if completed_epoch is None:
            raise OrchdError(
                ErrorCode.E007,
                f"revive_blocked: 复活 '{task_id}' 无法确定任务完成时间，"
                f"证据 sha '{evidence_sha}' 校验中止",
                [{"task_id": task_id, "evidence_sha": evidence_sha,
                  "reason": "no_completion_time"}],
            )
        show = _git(["show", "-s", "--format=%ct", evidence_sha])
        if show.returncode != 0 or not show.stdout.strip():
            raise OrchdError(
                ErrorCode.E007,
                f"revive_blocked: 复活 '{task_id}' 无法读取证据 sha '{evidence_sha}' 提交时间",
                [{TASK_ID_KEY: task_id, "evidence_sha": evidence_sha, "reason": "no_commit_time"}],
            )
        commit_epoch = float(show.stdout.strip())
        if commit_epoch <= completed_epoch:
            raise OrchdError(
                ErrorCode.E007,
                f"revive_blocked: 复活 '{task_id}' 证据 sha '{evidence_sha}' 早于任务完成时间"
                "（须晚于最近一次 completed 时刻）",
                [{TASK_ID_KEY: task_id, "evidence_sha": evidence_sha,
                  "commit_epoch": commit_epoch, "completed_epoch": completed_epoch,
                  "reason": "before_completion"}],
            )
    except OrchdError:
        raise
    except (subprocess.SubprocessError, OSError):
        raise OrchdError(
            ErrorCode.E007,
            f"revive_blocked: 复活 '{task_id}' git 证据校验不可用（git 命令失败）",
            [{TASK_ID_KEY: task_id, "reason": "git_unavailable"}],
        ) from None

def _revive_task_definition(
    project_root: Path | None,
    task_id: str,
    tasks: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """复活校验用任务定义：优先显式 ``tasks``；否则读**主工作树** master。

    code review 修复（阻断 2）：任务 worktree 下 ``project_root`` 是 worktree 根
    （无 ``.orchd/_master.json``），此前直接返回 None → 门禁静默跳过（fail-open），
    旧 CHANGELOG/生成物声明可被复活带回运行态。现先经
    :func:`orchd.worktree.resolve_canonical_project_root` 解析 canonical 主工作树再读
    master；**解析得到的主工作树缺 master 时 fail-closed**（E007），只有真正无 git /
    无主工作树的宿主仓（resolver 原地返回）才保持 fail-open（无共享面声明可比）。
    """
    if tasks is not None:
        for task in tasks:
            if isinstance(task, dict) and task.get("id") == task_id:
                return task
        return None
    if project_root is None:
        return None
    root = Path(project_root)
    canonical = root
    try:
        from orchd.worktree import resolve_canonical_project_root

        canonical = Path(resolve_canonical_project_root(root))
    except Exception:
        canonical = root
    candidates = [canonical] if canonical != root else []
    candidates.append(root)
    for candidate in candidates:
        task_list = _load_master_tasks(candidate)
        if task_list is None:
            continue
        for task in task_list:
            if isinstance(task, dict) and task.get("id") == task_id:
                return task
        return None
    if canonical != root:
        raise OrchdError(
            ErrorCode.E007,
            f"revive_blocked: 复活 '{task_id}' 无法校验旧共享面声明——"
            f"主工作树 {canonical} 缺少 .orchd/_master.json（任务 worktree 下"
            "不得 fail-open；无 git 的宿主仓才按无声明跳过）",
            [{
                TASK_ID_KEY: task_id,
                "reason": "revive_master_unavailable",
                "canonical_project_root": str(canonical),
                HINT_KEY: ("确认主工作树 master 存在（容器仓应在 main worktree 执行"
                           "force-status，或修复 master 后重试）"),
            }],
        )
    return None

def _revive_surface_blockers(
    task_def: dict[str, Any] | None, project_root: Path | None,
) -> list[dict[str, Any]]:
    """旧声明命中的 fragments/generated 面 → [{surface, mode, path, declared}]。"""
    if not task_def or project_root is None:
        return []
    from orchd import surfaces as _surfaces

    specs = _surfaces.load_surfaces(project_root)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    # task-surface-refresh-channel：旧卡若把 generated 路径登记在
    # surface_refresh（受控刷新）而非写集里，复活门禁不得误拒——刷新声明本身
    # 就是合法通道，写集里没有该路径。
    refresh_keys = {
        _normalize_surface_path(item.get("path"))
        for item in (task_def.get(_surfaces.SURFACE_REFRESH_FIELD) or [])
        if isinstance(item, dict) and item.get("path")
    }
    for field in ("files_to_edit", "exempt_files"):
        values = task_def.get(field)
        if not isinstance(values, list):
            continue
        for raw in values:
            key = _normalize_surface_path(raw)
            if not key or key in seen or key in refresh_keys:
                continue
            for spec in specs.values():
                if getattr(spec, "mode", "") not in _REVIVE_BLOCKING_SURFACE_MODES:
                    continue
                surface_dir = getattr(spec, "dir", None)
                dir_key = _normalize_surface_path(surface_dir) if surface_dir else ""
                hit = key == _normalize_surface_path(getattr(spec, "path", ""))
                if not hit and dir_key:
                    hit = key == dir_key or key.startswith(dir_key + "/")
                if not hit:
                    continue
                seen.add(key)
                out.append({
                    "reason": "revive_surface_declaration",
                    "surface": spec.name,
                    "mode": spec.mode,
                    "path": spec.path,
                    "declared": str(raw),
                    "field": field,
                })
                break
    return out

def _revive_reject_surface_declarations(
    project_root: Path | None,
    task_id: str,
    tasks: list[dict[str, Any]] | None = None,
) -> None:
    """复活前拒绝旧 fragments/generated 声明：E007 + **可执行** amend 命令。

    code review 修复（阻断 1）：此前所有声明都提示 ``--remove-files-to-edit``，
    但终态卡删 files_to_edit 会被「删的须不存在」矩阵拦（死循环）。现按声明所在
    字段分流——files_to_edit 走 amend 的显式「终态共享面声明裁剪」通道（可执行），
    exempt_files 走终态 attachable 通道的 ``--remove-exempt-files``（同样可执行）。
    """
    blockers = _revive_surface_blockers(
        _revive_task_definition(project_root, task_id, tasks), project_root)
    if not blockers:
        return
    paths = sorted({str(b["declared"]) for b in blockers})
    cmds: list[str] = []
    for path in paths:
        fields = {
            str(b.get("field", "")) for b in blockers
            if str(b["declared"]) == path
        }
        flag = "--remove-exempt-files" if fields == {"exempt_files"} \
            else "--remove-files-to-edit"
        cmds.append(
            f"python .orchd/__main__.py amend --task {task_id} "
            f"{flag} {path} --reason \"<撤下旧共享面声明>\""
        )
    amend_cmd = "；".join(cmds)
    raise OrchdError(
        ErrorCode.E007,
        f"revive_blocked: 复活 '{task_id}' 的旧声明仍含共享面路径"
        f"（{'/'.join(str(b['surface']) for b in blockers)}），请先撤下声明再复活："
        f"{amend_cmd}（上述命令对 completed 卡可直接执行：files_to_edit 走 amend"
        "「终态共享面声明裁剪」通道、exempt_files 走终态 attachable 通道；"
        "禁止手改 .orchd/_master.json）",
        [{
            TASK_ID_KEY: task_id,
            "reason": "revive_surface_declaration",
            "declared": paths,
            "surfaces": blockers,
            "amend_commands": cmds,
            COMMAND_KEY: amend_cmd,
            HINT_KEY: ("先执行上述 amend 撤下旧声明，再重试复活；"
                       "completed 卡的声明撤回有引擎通道，不得手改 master"),
        }],
    )

def force_status_correction(
    store: Store,
    agent_id: str,
    task_id: str,
    force_event_id: str,
    reason: str,
) -> dict[str, Any]:
    """纠正一条 FORCE_STATUS 的状态改写（写 ``FORCE_STATUS_CORRECTION``）。

    task-control-plane-compensate：力控是逃生舱，但逃生舱本身也可能误操作。历史
    语义下 FORCE_STATUS **不可被 RETRACT 删除**（审计留痕不能消失）；本函数给出一
    条加法式纠错通道——追加一条纠正事件，把派生状态（含 owner / 审查字段 /
    attempt_count）还原到该次力控之前，原 FORCE_STATUS 事件原样保留。

    约束（fail-closed）：
      - 纠正理由必填（空 → E007 correction_requires_reason）；
      - 目标必须是未撤回的 FORCE_STATUS 事件，且属于同任务（invalid / mismatch）；
      - 同一条 FORCE_STATUS 只能纠正一次（already_applied，避免来回改写）；
      - 只能是该任务**最近一条**状态类事件（not_latest：力控后已有新状态推进时，
        纠正会覆盖后续真实事实，拒绝并提示先处理后续事件）；
      - 鉴权：FORCE_STATUS 事件作者本人、``admin``、或 ``ORCHD_ADMIN_TOKEN`` 持有者
        （跨 agent 纠正 → E034 correction_not_authorized）。
    """
    if not (reason or "").strip():
        raise OrchdError(
            ErrorCode.E007,
            "correction_requires_reason: 力控纠正必须提供 --reason（写入审计链）",
            [{TASK_ID_KEY: task_id, "reason": "correction_requires_reason",
              "force_event_id": force_event_id,
              HINT_KEY: "纠正是留痕动作，必须写明为何要撤销本次力控"}],
        )

    store.acquire_lock()
    try:
        integrity_warnings = store.check_integrity()
        events = store._read_ledger_lines(from_line=1)
        retracted = store._collect_retracted_event_ids()
        target = next(
            (ev for ev in events if ev.get("event_id") == force_event_id), None,
        )
        if (
            target is None
            or target.get("type") != EVENT_FORCE_STATUS
            or force_event_id in retracted
        ):
            raise OrchdError(
                ErrorCode.E007,
                f"correction_target_invalid: '{force_event_id}' 不是未撤回的 FORCE_STATUS 事件",
                [{TASK_ID_KEY: task_id, "force_event_id": force_event_id,
                  "reason": "correction_target_invalid",
                  HINT_KEY: "用 status / 账本查询确认事件类型与 id；RETRACT 只能撤回普通事件"}],
            )
        if target.get("task_id") != task_id:
            raise OrchdError(
                ErrorCode.E007,
                f"correction_target_mismatch: 事件 '{force_event_id}' 不属于任务 '{task_id}'",
                [{TASK_ID_KEY: task_id, "force_event_id": force_event_id,
                  "event_task_id": target.get("task_id"),
                  "reason": "correction_target_mismatch"}],
            )
        corrected = next(
            (
                ev for ev in events
                if ev.get("type") == EVENT_FORCE_STATUS_CORRECTION
                and ev.get("correction_of") == force_event_id
                and ev.get("event_id") not in retracted
            ),
            None,
        )
        if corrected is not None:
            raise OrchdError(
                ErrorCode.E007,
                f"correction_already_applied: FORCE_STATUS '{force_event_id}' 已被纠正"
                f"（{corrected.get('event_id')}）",
                [{TASK_ID_KEY: task_id, "force_event_id": force_event_id,
                  "existing_correction": corrected.get("event_id"),
                  "reason": "correction_already_applied",
                  HINT_KEY: "同一条力控事件只允许纠正一次；如仍需调整，请重新走 force-status"}],
            )

        # 最近一条状态类事件必须是目标 FORCE_STATUS（否则纠正会覆盖后续真实推进）。
        _status_types = {
            EVENT_CLAIMED, EVENT_DONE, EVENT_REVIEW_READY, EVENT_REVIEW_SUBMITTED,
            EVENT_FORCE_STATUS, EVENT_FORCE_STATUS_CORRECTION,
        }
        latest: dict[str, Any] | None = None
        for ev in events:
            if ev.get("task_id") != task_id:
                continue
            if ev.get("event_id") in retracted:
                continue
            if ev.get("type") in _status_types:
                latest = ev
        if latest is None or latest.get("event_id") != force_event_id:
            raise OrchdError(
                ErrorCode.E007,
                f"correction_not_latest: FORCE_STATUS '{force_event_id}' 之后已有新的状态推进"
                f"（{latest.get('event_id') if latest else None} / "
                f"{latest.get('type') if latest else None}），不能纠正",
                [{TASK_ID_KEY: task_id, "force_event_id": force_event_id,
                  "latest_event_id": (latest or {}).get("event_id"),
                  "latest_type": (latest or {}).get("type"),
                  "reason": "correction_not_latest",
                  HINT_KEY: "先处置（retract / 再 force）最新状态推进，再纠正旧力控"}],
            )

        if (
            agent_id not in ("admin", target.get("agent_id"))
            and not _admin_token_present()
        ):
            raise OrchdError(
                ErrorCode.E034,
                f"correction_not_authorized: 只有力控作者 '{target.get('agent_id')}'、"
                f"admin 或 {ORCHD_ADMIN_TOKEN_ENV} 持有者可以纠正 '{force_event_id}'",
                [{TASK_ID_KEY: task_id, "force_event_id": force_event_id,
                  "owner": target.get("agent_id"), "caller": agent_id,
                  "reason": "correction_not_authorized",
                  HINT_KEY: ("申请方式：由原操作者纠正，或管理员设置 "
                             f"{ORCHD_ADMIN_TOKEN_ENV} 后重试")}],
            )

        previous_state = target.get("previous_state")
        restored_status: Any = None
        if isinstance(previous_state, dict):
            restored_status = previous_state.get("status")
        if restored_status not in TASK_STATUSES:
            restored_status = target.get("previous_status")
        if restored_status not in TASK_STATUSES:
            raise OrchdError(
                ErrorCode.E007,
                f"correction_unrestorable: FORCE_STATUS '{force_event_id}' 缺少可还原的状态快照"
                "（历史事件无 previous_state）",
                [{TASK_ID_KEY: task_id, "force_event_id": force_event_id,
                  "reason": "correction_unrestorable",
                  HINT_KEY: "旧事件无法精确还原；请用 force-status 显式设置目标状态"}],
            )

        event = _make_event(
            task_id, agent_id, EVENT_FORCE_STATUS_CORRECTION,
            correction_of=force_event_id,
            reason=reason,
            previous_status=restored_status,
        )
        if isinstance(previous_state, dict):
            event["restored_state"] = previous_state
        store.append_event(event)
        new_state = store.replay()
        store.update_checkpoint(new_state)
    finally:
        store.release_lock()

    result = {
        "corrected": True,
        TASK_ID_KEY: task_id,
        "correction_of": force_event_id,
        "correction_event_id": event.get("event_id"),
        "force_target_status": target.get("target_status"),
        "restored_status": restored_status,
        "new_status": new_state.get(task_id, TaskState()).status,
        "reason": reason,
    }
    if integrity_warnings:
        result["integrity_warnings"] = integrity_warnings
    return result
