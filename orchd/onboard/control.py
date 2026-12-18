"""Orchd 任务生命周期管理 - control 域。

迁移自 orchd/onboard.py（task-split-onboard-control-config）：
  - retract: 撤回事件（级联）
  - _task_completed_epoch: 扫描 ledger 求任务最近一次进入 completed 状态的 epoch 秒
  - _validate_revive_evidence: 严格校验复活证据 commit
  - force_status: 强制设置任务状态
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from orchd import policy
from orchd.constants import (
    ORCHD_ADMIN_TOKEN_ENV,
    ORCHD_CLAIM_STALE_SECS_ENV,
    ORCHD_REVIEW_STALE_SECS_ENV,
)
from orchd.contracts.events import (
    EVENT_CLAIMED,
    EVENT_DONE,
    EVENT_FORCE_STATUS,
    EVENT_FORCE_STATUS_CORRECTION,
    EVENT_RETRACT,
    EVENT_REVIEW_CLAIMED,
    EVENT_REVIEW_READY,
    EVENT_REVIEW_SUBMITTED,
    FORCE_TARGET_STATUSES,
    STATUS_CANCELLED,
    STATUS_CLAIMED,
    STATUS_COMPLETED,
    STATUS_DONE,
    STATUS_IN_REVIEW,
    STATUS_PENDING,
    TASK_STATUSES,
    TERMINAL_STATUSES,
)
from orchd.errors import ErrorCode, OrchdError
from orchd.gitops import get_default_branch as _get_default_branch, hook_uninstall
from orchd.worktree import (
    load_bindings,
    resolve_master_path_from_dir,
    unbind_task_wt,
)
from orchd.gitops_ops import make_event as _make_event
from orchd.ledger import (
    Store,
    TaskState,
    resolve_session_identity,
    resolve_store_dir,
    review_stale_timeout_s,
)
from orchd.ledger.lease import (
    LEASE_STATE_ACTIVE,
    STALE_CLOCK_CLAIM_AGE,
    STALE_CLOCK_LEASE_TTL,
    STALE_CLOCK_REVIEW_AGE,
    STALE_CLOCK_SESSION,
    STALE_CLOCK_STUCK,
    STALE_REASON_CLAIM_AGE,
    STALE_REASON_HEARTBEAT_EXPIRED,
    STALE_REASON_INACTIVE,
    STALE_REASON_MISSING_RUNTIME,
    STALE_REASON_REVIEW_AGE,
    STALE_REASON_SESSION_EXPIRED,
    STALE_REASON_STUCK_CLAIM,
    STALE_REASON_STUCK_REVIEW,
    STALE_REASON_UNKNOWN,
    STALE_SESSION_ACTIVE,
    STALE_SESSION_REASONS,
    busy_leases,
    classify_stale_claim,
    derive_leases,
    find_lease_for_event,
    lease_for_task,
    stale_clock_thresholds,
    stale_claim_snapshot as _lease_claim_snapshot,
)
from orchd.contracts.responses import (
    BRANCH_KEY,
    COMMAND_KEY,
    COUNT_KEY,
    ERROR_KEY,
    EVENT_ID_KEY,
    GUIDANCE_KEY,
    HINT_KEY,
    OK_KEY,
    SESSION_ID_KEY,
    STATUS_KEY,
    TASK_ID_KEY,
    WARNINGS_KEY,
)

# force-status 合法目标：force_status() 只允许将任务强制设置到这四种状态，
# 其余状态（如 in_review、done）由正常事件流驱动，不可被强制跳转。
# 枚举本身在 contracts.events.FORCE_TARGET_STATUSES（单一真源，与 replay 守卫、
# sync 入站拒收共用）；此处保留旧名别名，不改调用点。
_FORCE_TARGETS = FORCE_TARGET_STATUSES


# _is_fingerprint_agent_id 单一事实源已上移 ledger.is_fingerprint_agent_id
# （task-fp-identity-single-source），见顶部 import 区（导入为旧名别名保持调用点不变）。

# M-3 逃生口（2026-08-12 全面审计）：默认跳转矩阵 _ALLOWED_FROM 外的两条
# "合理但不鼓励"的跳转，仅当调用方显式 force=True（CLI --force 二次确认）时放行。
# 格式为 (target_status, current_status)，与 _ALLOWED_FROM 的 key 语义一致。
# - ("completed", "claimed")：claimed → completed（实现者弃坑但功能已完成，善后）
# - ("pending", "cancelled")：cancelled → pending（误取消后复活）
# 其余默认非法跳转（如跳过审查的 pending→completed、终态互转 completed→cancelled）
# 不在此白名单内，--force 对它们无效，防止逃生口被用来绕过正常审查/终态保护。
# task-rework-transaction：矩阵本体已收敛到 orchd.ledger.transitions；此处仅保留
# 旧名别名，避免既有导入面（orchd.onboard.__init__）断裂。
from orchd.ledger.transitions import FORCE_ESCAPE_HATCHES as _FORCE_ESCAPE_HATCHES

# 账本型豁免（task-pending-cancel-bookkeeping）：pending→cancelled 是**纯账本**动作
# ——从未被认领的卡没有任何分支 / worktree / hook 需要回收，走统一回收块只会对全仓
# 共享设施做无意义（且有风险）的 git 写：主工作树被无关脏改动挡住 trunk 恢复时留下
# stranded 明细、以及全仓共享 pre-commit hook 的卸载。命中该矩阵且账本零变更事件时
# 直接跳过 release / remove_task_wt / hook_uninstall，返回 git_untouched=True。
# 判定「从未认领」的证据面见 _MUTATING_LIFECYCLE_EVENTS：只要出现过任何一次
# 认领类或生命周期变更事件，就说明该卡有真实执行痕迹，一律回落到原回收路径。
_BOOKKEEPING_ONLY_TRANSITIONS = frozenset({
    (STATUS_CANCELLED, STATUS_PENDING),
})
_MUTATING_LIFECYCLE_EVENTS = frozenset({
    EVENT_CLAIMED,
    EVENT_REVIEW_CLAIMED,
    EVENT_DONE,
    EVENT_RETRACT,
})


def _task_ever_claimed(store: Store, task_id: str) -> bool:
    """账本里该任务是否出现过任何认领/生命周期变更事件（含已被 retract 撤回的）。"""
    for ev in store._read_ledger_lines(from_line=1):
        if ev.get(TASK_ID_KEY) == task_id and ev.get("type") in _MUTATING_LIFECYCLE_EVENTS:
            return True
    return False


def _is_bookkeeping_only_transition(
    store: Store, task_id: str, current: str, target: str
) -> bool:
    """当前跳转是否命中账本型豁免（矩阵命中 **且** 从未认领）。"""
    if (target, current) not in _BOOKKEEPING_ONLY_TRANSITIONS:
        return False
    return not _task_ever_claimed(store, task_id)


def _known_task_ids(
    tasks: list[dict[str, Any]] | None, store: Store
) -> set[str]:
    """superseded_by 校验用的任务全集：master 定义 ∪ 账本 replay。"""
    known = {t.get("id") for t in (tasks or []) if isinstance(t, dict)}
    try:
        known.update(store.replay().keys())
    except Exception:  # noqa: BLE001 —— 账本不可读时仅以 master 定义为准
        pass
    return {k for k in known if isinstance(k, str) and k}


def _normalize_superseded_by(raw: Any) -> list[str]:
    """``superseded_by`` 归一：去空、去重、保序。"""
    items = raw if isinstance(raw, (list, tuple, set)) else ([raw] if raw else [])
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        tid = item.strip()
        if tid and tid not in out:
            out.append(tid)
    return out


def _validate_superseded_by(
    task_id: str, superseded_by: list[str], known: set[str]
) -> None:
    """自指 / 未登记任务 → E007（替代关系必须指向真实存在的卡）。"""
    if not superseded_by:
        return
    if task_id in superseded_by:
        raise OrchdError(
            ErrorCode.E007,
            f"invalid_superseded_by: '{task_id}' 不能以自身为替代者",
            [{TASK_ID_KEY: task_id, "superseded_by": superseded_by,
              "invalid": [task_id]}],
        )
    unknown = [tid for tid in superseded_by if tid not in known]
    if unknown:
        raise OrchdError(
            ErrorCode.E007,
            f"invalid_superseded_by: 未登记任务 {unknown}（须为 master 定义或账本已有任务）",
            [{TASK_ID_KEY: task_id, "superseded_by": superseded_by,
              "invalid": unknown}],
        )

# verify_command 超时（秒）：120s 是在"给测试套件足够执行时间"与
# "避免无限期阻塞 done 流程"之间的折中值；大部分单测 / lint 命令在 2 分钟内可完成。
# task-policy-limits-wire：数值真源 = ``orchd/policy`` 注册表（本域保留同名绑定）。
_VERIFY_TIMEOUT = int(policy.value("verify.timeout_s"))
# 方案 C（task-full-regression-gate）：全量 pytest 冒烟超时上限（秒）。
# 全量套件不含慢用例时约 35s，预留足够余量；失败仅告警不阻断 done。
_FULL_REGRESSION_TIMEOUT = int(policy.value("control.full_regression_timeout_s"))
# retract 认领冷却期（秒）：任务被 retract 后默认 300s 内拒绝重新认领，
# 区分「用户主动放弃」与「临时撤回」；--force 可绕过（task-retract-bind-cooloff）。
# task-policy-limits-wire：数值真源 = ``orchd/policy`` 的 ``retract.cooldown_s``。
_RETRACT_COOLDOWN_S = int(policy.value("retract.cooldown_s"))

# 实现认领超时接管（W-2 对称通道，task-takeover-residue-alignment）：
# 跨 agent 撤认他人 CLAIMED 仅在目标认领已超时（stale，押注作者/会话失联）时
# 放行——与 REVIEW_CLAIMED 的 review_stale_timeout_s 对称，使 rules/session.md
# 接管 SOP 第4步（接管方会话 retract 原 CLAIMED）可达（此前只能走 force-status）。
# 默认 10 分钟：实现 session 失联判定窗口（与 REVIEW_CLAIMED 的 300s 对称）；
# 未超时仍报 E034，防借撤认抢活或绕过独立审查。env 覆盖仅供测试。
# task-policy-limits-wire：数值真源 = ``orchd/policy`` 的 ``claim.stale_s``。
_CLAIM_STALE_DEFAULT_S = int(policy.value("claim.stale_s"))


def claim_stale_timeout_s() -> float:
    """返回实现认领超时秒数；``ORCHD_CLAIM_STALE_SECS`` 覆盖由 policy 统一承担。

    覆盖语义与接线前一致：非法 / 非正值回退默认（见
    :func:`orchd.policy.limits._env_value`），合法值原样生效——读取期**不按硬上限
    钳制**（硬上限只用于 ``policy.check`` 与 waiver 判定，见 ``task-waiver-ledger``）。
    """
    return policy.value("claim.stale_s")


# ---- stale 判定单一时钟源（task-engine-defect-fix-unified-u10 / task-claim-lease-heartbeat）
# 判定实现已迁至 ``orchd/ledger/lease.py``（租约派生视图），本模块只保留阈值
# getter 与再导出面；watchdog / status / E034 retract 一律消费 lease，禁止就地重算。
#: 分钟 → 秒换算常数（单位换算，不是可配置阈值；集中具名以免调用点出现裸 60.0）。
_SECONDS_PER_MINUTE = 60.0
#: 错误 detail 的文本预览长度（展示面截断，不是执行预算）。
_ERROR_DETAIL_PREVIEW_CHARS = 300
#: watchdog / status 的 stuck 级僵死判定窗口默认分钟数（真源 policy.watchdog.timeout_min）。
_WATCHDOG_TIMEOUT_MIN = int(policy.value("watchdog.timeout_min"))


def stale_claim_snapshot(
    store: Store,
    state: dict[str, TaskState] | None = None,
    *,
    timeout_min: float | None = None,
    now: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """统一 stale 快照（租约派生）；输出形状与历史实现兼容。

    ``timeout_min`` 缺省由 ``policy watchdog.timeout_min`` 决定（见 lease 模块）。
    """
    return _lease_claim_snapshot(store, state, timeout_min=timeout_min, now=now)


def _mutation_worktree_for_task(
    store: Store, task_id: str, project_root: Path | None
) -> Path | None:
    """retract 工作树变更门的检查对象：优先任务绑定 worktree，否则 project_root。

    绑定 worktree 是任务未提交改动的真实所在；解绑后该 worktree 交由回收梯处置，
    若此时有未提交改动就会静默丢失（task-worktree-mutation-guard 现场）。绑定目录
    失效 / 非 git 时由门自身降级为 skipped。
    """
    try:
        bindings = load_bindings(resolve_store_dir(store.orchd_dir))
        entry = bindings.get(task_id) or {}
        bound = entry.get("worktree")
        if bound and Path(bound).is_dir():
            return Path(bound)
    except Exception:
        pass
    return Path(project_root) if project_root is not None else None


def retract(
    store: Store,
    agent_id: str,
    target_event_id: str | None = None,
    reason: str = "",
    project_root: Path | None = None,
    *,
    task_id: str | None = None,
    event_type: str | None = None,
    disposition: str = "abandon",
    discard_worktree: bool = False,
    discard_confirmed: bool = False,
) -> dict[str, Any]:
    """撤回一条自己有权限撤回的事件。

    支持两种定位方式：
    - ``target_event_id``：按事件 ID 精确撤回（向后兼容）；
    - ``task_id`` + ``event_type``：自动定位该任务最近一条匹配类型的事件（P0-10）。

    只写目标事件的 RETRACT；依赖它的后续审查记录由重放判为失效，不改写其作者。
    注意：FORCE_STATUS 事件不可撤回——它是管理员强制操作，具有不可逆语义，
    若需修正应再次调用 force_status 而非 retract。

    disposition（task-retract-bind-cooloff，加法式）：
      - abandon（默认）：用户主动放弃，触发认领冷却期 + 级联解绑 worktree
      - retry：临时撤回后重试，不触发冷却（仍解绑，因为 worktree 需重建）
      - handoff：移交给他人，不触发冷却（仍解绑）
    旧事件无 disposition 字段时 replay 兼容视为 abandon。
    """
    store.acquire_lock()
    try:
        integrity_warnings = store.check_integrity()
        # 读取全部事件找 target
        all_events = store._read_ledger_lines(from_line=1)

        # P0-10：task_id + event_type 自动定位最近匹配事件
        if target_event_id is None and task_id and event_type:
            target_event = None
            for ev in reversed(all_events):
                if (ev.get("task_id") == task_id
                        and ev.get("type") == event_type
                        and not ev.get("retracted")):
                    target_event = ev
                    target_event_id = ev.get("event_id")
                    break
            if target_event is None:
                raise OrchdError(
                    ErrorCode.E007,
                    f"invalid_state: no active {event_type} event found for task '{task_id}'",
                    [{TASK_ID_KEY: task_id, "event_type": event_type,
                      HINT_KEY: "确认任务 ID 和事件类型是否正确；可用 python .orchd/__main__.py status 查看事件历史"}],
                )
        elif target_event_id is None:
            raise OrchdError(
                ErrorCode.E007,
                "invalid_state: retract requires --event <id> or --task <id> --type <type>",
                [{HINT_KEY: "请提供事件 ID 或任务 ID + 事件类型"}],
            )

        target_event = None
        for ev in all_events:
            if ev.get("event_id") == target_event_id:
                target_event = ev
                break

        if target_event is None:
            raise OrchdError(
                ErrorCode.E007,
                f"invalid_state: event '{target_event_id}' not found",
                [{EVENT_ID_KEY: target_event_id}],
            )
        if target_event.get("type") == EVENT_FORCE_STATUS:
            raise OrchdError(
                ErrorCode.E007,
                "invalid_state: cannot retract FORCE_STATUS event",
                [{EVENT_ID_KEY: target_event_id, "type": EVENT_FORCE_STATUS,
                  "reason": "force_status_not_retractable",
                  COMMAND_KEY: (
                      "python .orchd/__main__.py force-status --task "
                      f"{target_event.get('task_id', '<task>')} "
                      f"--correct {target_event_id} --reason \"<纠正理由>\""
                  ),
                  HINT_KEY: "FORCE_STATUS 是管理员力控留痕，不可被 RETRACT 删除；"
                            "如需撤销其状态改写，改用 FORCE_STATUS_CORRECTION"
                            "（force-status --correct <event_id>），纠正事件入账可审计"}],
            )

        # E034: 撤认归属守卫（task-retract-ownership-guard）。
        # 仅允许事件作者本人或 admin 撤回；跨 agent 撤认他人事件走超时接管通道
        # （见下）或 force-status/admin 控制面，防止实现者撤认独立审查者的
        # REVIEW_CLAIMED 以绕过独立审查（2026-08-24 自审+撤认绕过事件后的引擎层修复）。
        # 注：admin 控制面语义为有意保留（test_admin_cross_retract_allowed 断言）；
        # 其「无认证」属 P2-11，根治需 1.6 Registry 认证机制，暂不在此移除。
        target_author = target_event.get("agent_id")
        if target_author is not None and target_author != agent_id and agent_id != "admin":
            # 统一真源（task-claim-lease-heartbeat）：跨 agent 撤认只在目标租约
            # **stale**（或已被覆盖/released）时放行；active+fresh 仍受 E034 保护。
            # 租约由 ``orchd/ledger/lease.py`` 派生（事件 + runtime 心跳），本处
            # 不再自行比较 claim/review 阈值或 runtime 状态。
            # 事件类型严格白名单（审查返工）：超时接管通道只覆盖本守卫历史覆盖的
            # 两类「认领事件」——CLAIMED（实现认领）与 REVIEW_CLAIMED（审查认领）。
            # DONE / REVIEW_READY / REVIEW_SUBMITTED 等其余事件从未被本守卫放行，
            # 若也按 claim_age 放行，跨 agent 即可撤掉他人已完成/已批准事件
            # （2026-11-02 审查实测：DONE 与 REVIEW_SUBMITTED(APPROVED) 被误放行）。
            _evt_type = target_event.get("type")
            _evt_task_id = str(target_event.get("task_id") or "")
            stale_release = False
            lease = None
            if _evt_type in (EVENT_REVIEW_CLAIMED, EVENT_CLAIMED):
                try:
                    _leases = derive_leases(store)
                except Exception:
                    # 租约判定不可用 → fail-safe：保持 E034 拒绝（不放行跨 agent 撤认）。
                    stale_release = False
                else:
                    lease = find_lease_for_event(
                        _leases, task_id=_evt_task_id,
                        event_id=str(target_event_id or ""),
                    )
                    # 找不到 = 该认领已被后续事件覆盖（released），不构成抢占活租约。
                    # 但目标事件时间戳不可判（空/非字符串）时，replay 可能不落
                    # status=claimed，租约派生为空——此时无法证明「已被覆盖」，
                    # 保守维持 E034 拒绝（不放行借空时间戳撤他人认领）。
                    if lease is None and not str(
                        target_event.get("timestamp") or ""
                    ).strip():
                        stale_release = False
                    else:
                        stale_release = lease is None or lease.releasable
            if not stale_release:
                _hint = (
                    "跨 agent 撤认需事件作者本人或 admin 操作，或目标为超时（僵尸）"
                    f"认领——CLAIMED 超时阈值 {claim_stale_timeout_s():.0f}s"
                    f"（{ORCHD_CLAIM_STALE_SECS_ENV} 可覆盖）、REVIEW_CLAIMED 超时阈值 "
                    f"{review_stale_timeout_s():.0f}s（{ORCHD_REVIEW_STALE_SECS_ENV} 可覆盖），"
                    f"未超时仍受本守卫保护；如确须纠正，请事件作者撤回或管理员 force-status"
                )
                if lease is not None and lease.state == LEASE_STATE_ACTIVE:
                    _hint += (
                        "；目标会话 runtime 仍为 active：长实现无引擎写操作不等于僵尸，"
                        "请等待其退出或由事件作者撤回（心跳超过 lease.ttl_s 后才可按"
                        "僵尸认领接管）"
                    )
                _current_status = "unknown"
                try:
                    _ts = store.replay().get(_evt_task_id)
                    if _ts is not None:
                        _current_status = _ts.status
                except Exception:
                    pass
                _force_cmd = (
                    f"python .orchd/__main__.py force-status --task {_evt_task_id} "
                    f'--status pending --reason "retract {target_event_id}: '
                    '请替换为实际原因"'
                )
                raise OrchdError(
                    ErrorCode.E034,
                    f"retract_not_authorized: event '{target_event_id}' owned by "
                    f"'{target_author}', caller '{agent_id}' cannot retract",
                    [{EVENT_ID_KEY: target_event_id, TASK_ID_KEY: _evt_task_id,
                      "owner": target_author, "caller": agent_id,
                      STATUS_KEY: _current_status, COMMAND_KEY: _force_cmd,
                      HINT_KEY: _hint}],
                )

        # RETRACT authorises withdrawing this target only.  A later review or
        # completion event belongs to another author even when it depends on
        # this one; replay omits that event as ineffective, without claiming
        # to have withdrawn it.  Never manufacture a RETRACT under the
        # caller's name for somebody else's event.
        task_id = target_event.get("task_id", "")
        assert task_id is not None
        cascade_ids = [target_event_id]

        # task-worktree-mutation-guard：写 RETRACT 前先过工作树变更门（fail-closed）。
        # 级联解绑后任务 worktree 交回收梯处置；门发现未提交改动即拒绝（strict
        # 抛 E017，事件一条也不写），显式 --discard-worktree 才先备份后丢弃。
        # 门记录随 RETRACT 事件 details.worktree_mutation 留痕（加法式，不新增事件）。
        mutation_record: dict[str, Any] | None = None
        _mutation_root = _mutation_worktree_for_task(store, task_id, project_root)
        if _mutation_root is not None:
            from orchd.worktree.mutation import ACTION_RETRACT, guarded_tree_mutation

            mutation_record = guarded_tree_mutation(
                _mutation_root,
                action=ACTION_RETRACT,
                command="retract",
                task_id=task_id,
                agent_id=agent_id,
                require_clean=True,
                discard_worktree=discard_worktree,
                # retract 只有单旗标 --discard-worktree：出现即视为显式二次确认。
                discard_confirmed=discard_worktree or discard_confirmed,
                mode="strict",
            )

        # Write exactly the authorised target.
        retracted_events = []
        for eid in cascade_ids:
            retract_ev = _make_event(
                task_id, agent_id, EVENT_RETRACT,
                target_event_id=eid,
                reason=reason,
                disposition=disposition,
            )
            if mutation_record is not None:
                retract_ev["details"] = {"worktree_mutation": mutation_record}
            store.append_event(retract_ev)
            retracted_events.append(eid)

        new_state = store.replay()
        store.update_checkpoint(new_state)

        # task-retract-bind-cooloff：级联解绑 worktree 绑定。
        # 撤回 CLAIMED/REVIEW_CLAIMED 时，若任务在 session-worktrees.json 有绑定
        # → unbind_task_wt（幂等，无绑定也返回 unbound=True）。
        # 归属守卫只授权撤回 target；依赖它的审查记录由重放判为失效，
        # 不会以撤回者名义另写 RETRACT。
        unbind_result = None
        if target_event.get("type") in (EVENT_CLAIMED, EVENT_REVIEW_CLAIMED):
            try:
                bindings = load_bindings(resolve_store_dir(store.orchd_dir))
                if task_id in bindings:
                    unbind_result = unbind_task_wt(
                        resolve_store_dir(store.orchd_dir), task_id, lock_held=True,
                    )
                    unbind_result["recycle_log"] = (
                        f"retract cascade unbind: task={task_id} "
                        f"disposition={disposition} by {agent_id}"
                    )
                else:
                    unbind_result = {"unbound": True, TASK_ID_KEY: task_id, "reason": "no_binding"}
            except Exception as e:
                unbind_result = {"unbound": False, TASK_ID_KEY: task_id, ERROR_KEY: str(e)}
    finally:
        store.release_lock()

    # L3 pre-commit hook 卸载（best-effort，锁外）
    # 传 orchd_dir：其他任务仍持活跃认领时保留共享 hook（task-debug-hook-active-gate）
    if project_root:
        hook_uninstall(project_root, orchd_dir=store.orchd_dir)

    # 生命周期终态收敛（task-pass9-lifecycle-release-invariant）：retract 属放弃
    # 路径——先写事件后尽力恢复，切换失败降级为 stranded 明细不阻断（放弃正是
    # 解困动作，不得被 git 故障堵死）；历史滞留由读侧自愈兜底消化。
    release_info: dict[str, Any] | None = None
    if project_root:
        from orchd.gitops.guard import release_task_lifecycle

        release_info = release_task_lifecycle(
            store, project_root,
            task_id=task_id, agent_id=agent_id,
            command="retract", mode="abandon",
            discard_worktree=discard_worktree,
            discard_confirmed=discard_worktree or discard_confirmed,
        )

    result = {
        "retracted": True,
        "retracted_events": retracted_events,
        TASK_ID_KEY: task_id,
        "new_status": new_state.get(task_id, TaskState()).status,
        "disposition": disposition,
    }
    if mutation_record is not None:
        result["worktree_mutation"] = mutation_record
    if release_info is not None:
        result["checked_out_main"] = release_info.get("checked_out_main")
        if release_info.get("stranded"):
            result["stranded"] = release_info["stranded"]
    if unbind_result is not None:
        result["unbind"] = unbind_result
    if integrity_warnings:
        result["integrity_warnings"] = integrity_warnings
    return result


# ------------------------------------------------------------------
# force_status（写操作，锁内）
# ------------------------------------------------------------------


def _task_completed_epoch(store: Store, task_id: str) -> float | None:
    """扫描 ledger 求任务最近一次进入 completed 状态的 epoch 秒；从未完成返回 None。

    与 replay 状态机同源（task-force-status-revive-guard）：
    - 先收集全部 RETRACT 的 ``target_event_id``，跳过被撤回事件；
    - 对 ``REVIEW_SUBMITTED``（code+APPROVED）与 ``FORCE_STATUS``（→completed）
      视为进入 completed，取最后一条的 ``timestamp``（ISO 8601 → epoch 秒）。
    timestamp 缺失或解析失败返回 None（调用方按"无法证明晚于完成"从严拒绝）。
    """
    if not store.ledger_exists():
        return None
    events = store._read_ledger_lines(from_line=1)
    retracted = store._collect_retracted_event_ids()
    completed_iso: str | None = None
    for ev in events:
        if ev.get("type") == EVENT_RETRACT or ev.get("event_id", "") in retracted:
            continue
        if ev.get("task_id") != task_id:
            continue
        etype = ev.get("type")
        if etype == EVENT_REVIEW_SUBMITTED:
            # review-unify-r2：unified 单阶段（无 review_type）与 code APPROVED
            # 均视为进入 completed 的终审。
            if ev.get("verdict") == "APPROVED" and (
                ev.get("review_type") == "code" or ev.get("review_type") is None
            ):
                completed_iso = ev.get("timestamp")
        elif etype == EVENT_FORCE_STATUS and ev.get("target_status") == STATUS_COMPLETED:
            completed_iso = ev.get("timestamp")
    if not completed_iso:
        return None
    try:
        return datetime.fromisoformat(completed_iso).timestamp()
    except (ValueError, TypeError):
        return None




# ── 共享面复活门禁（task-shared-surface-admission，S3）───────────────────────
# completed→pending 复活前，若任务旧声明仍含 fragments / generated 面路径 → 拒绝
# 并给出精确 amend 命令（不静默归一化）。serial 面不阻断（仅串行化写入语义）。
_REVIVE_BLOCKING_SURFACE_MODES = frozenset({"fragments", "generated"})


def _normalize_surface_path(raw: Any) -> str:
    """声明路径归一化（与 surfaces 注册表口径一致：分隔符/前缀/casefold）。"""
    if not isinstance(raw, str):
        return ""
    text = raw.strip().replace("\\", "/").casefold()
    while text.startswith("./"):
        text = text[2:]
    while "//" in text:
        text = text.replace("//", "/")
    return text.strip("/")


def _load_master_tasks(project_root: Path) -> list[dict[str, Any]] | None:
    """读项目 ``_master.json`` 的任务表；缺失/不可解析 → None。

    路径一律经 :func:`orchd.worktree.resolve_master_path_from_dir` 解析
    （task-master-path-resolver-convergence：本地优先 → canonical 主工作树回退），
    不再裸拼 ``<root>/.orchd/_master.json``——后者在任务 worktree 下会命中缺失副本
    而静默回落。
    """
    import json as _json

    master_path = resolve_master_path_from_dir(Path(project_root) / ".orchd")
    try:
        payload = _json.loads(master_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    tasks = payload.get("tasks")
    return tasks if isinstance(tasks, list) else None








# ------------------------------------------------------------------
# 力控事务：鉴权 / 级联 / 纠正（task-control-plane-compensate）
# ------------------------------------------------------------------


def _admin_token_present() -> bool:
    """管理员授权来源：``ORCHD_ADMIN_TOKEN`` 非空即视为持有管理员凭据。"""
    return bool(os.environ.get(ORCHD_ADMIN_TOKEN_ENV, "").strip())


def _session_id_of(store: Store) -> str | None:
    """当前会话 id（身份不可读时返回 None，按 agent_id 兜底判定归属）。"""
    try:
        return resolve_session_identity(store.orchd_dir).get("session_id")
    except Exception:
        return None




def _cascade_retract_open_claim(
    store: Store, task_id: str, agent_id: str, reason: str, lease
) -> list[str]:
    """同锁内级联撤回该任务的 open 认领事件（返回被撤回的事件 id 列表）。

    只撤回**在开认领事件本身**（CLAIMED / REVIEW_CLAIMED），不走 ``retract`` 的
    「其后全部事件」级联——力控回退不改写历史实现/审查事实，只关闭当前归属。
    disposition=retry：力控是清理动作，不应触发认领冷却。
    """
    if lease is None or not getattr(lease, "event_id", ""):
        return []
    retract_ev = _make_event(
        task_id, agent_id, EVENT_RETRACT,
        target_event_id=lease.event_id,
        reason=reason,
        disposition="retry",
    )
    store.append_event(retract_ev)
    return [lease.event_id]


def _unbind_after_cascade(store: Store, task_id: str, agent_id: str) -> dict[str, Any]:
    """级联关认领后解绑任务 worktree（幂等；异常降级为结构化明细不阻断）。"""
    try:
        store_dir = resolve_store_dir(store.orchd_dir)
        bindings = load_bindings(store_dir)
        if task_id not in bindings:
            return {"unbound": True, TASK_ID_KEY: task_id, "reason": "no_binding"}
        result = unbind_task_wt(store_dir, task_id, lock_held=True)
        result["recycle_log"] = (
            f"force-status cascade unbind: task={task_id} by {agent_id}"
        )
        return result
    except Exception as e:  # best-effort：力控不得被回收异常堵死
        return {"unbound": False, TASK_ID_KEY: task_id, ERROR_KEY: str(e)}


def _force_status_previous_state(ts: TaskState | None) -> dict[str, Any]:
    """力控前派生状态快照（供 FORCE_STATUS_CORRECTION 精确还原）。"""
    return (ts if ts is not None else TaskState()).to_dict()





# task-errexit-weak-polish-batch: E007 hint polish placeholder
# ── P7 编排下沉 AC1：批量确认单清单 ─────────────────────────────────────────
# 一次调用覆盖「主工作树文档提交请求 / 共享面写入 / 远端推送」三段，输出**单一**
# 待确认清单；本函数只读（git status / rev-list），绝不执行提交或推送。
PENDING_CONFIRM_SECTIONS: tuple[str, ...] = (
    "worktree_docs_commit",
    "shared_surface_writes",
    "remote_push",
)
_SHARED_SURFACE_PREFIX = ".orchd/shared/"
_DOC_PATH_PREFIXES = ("docs/", "design/", "changelog.d/")
_DOC_PATH_EXACT = frozenset({
    "IDEAS.md", "CHANGELOG.md", "ROADMAP.md", "README.md",
    "AGENTS.md", "CLAUDE.md", "GEMINI.md", "SKILL.md", ".orchd/_master.json",
})
_DOC_SUFFIXES = (".md", ".markdown", ".rst", ".txt")
_PUSH_LOG_LIMIT = 10
def _git_read(project_root: Path, *argv: str, timeout: int = 20):
    """只读 git 调用；git 缺席 / 超时 / 非仓库一律返回 None（不抛）。"""
    try:
        return subprocess.run(
            ["git", "-C", str(project_root), *argv],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return None
def _is_doc_path(path: str) -> bool:
    """文档提交请求判定：docs/ design/ changelog.d/ + 仓库根说明文档 + _master。"""
    norm = path.replace("\\", "/")
    if norm in _DOC_PATH_EXACT:
        return True
    if any(norm.startswith(prefix) for prefix in _DOC_PATH_PREFIXES):
        return True
    return "/" not in norm and norm.endswith(_DOC_SUFFIXES)
def pending_confirm_bundle(project_root: str | Path) -> dict[str, Any]:
    """AC1：一次确认覆盖三段写动作的单一待确认清单（只读，不执行）。
    返回 ``pending_confirm.sections``（``worktree_docs_commit`` /
    ``shared_surface_writes`` / ``remote_push``）+ 单一 ``confirmation``
    （稳定 id + 人确认后执行的合并命令）。所有计数为 0 时
    ``requires_confirmation=False``。
    """
    root = Path(project_root)
    status_entries = _worktree_status_entries(root)
    git_available = status_entries is not None
    shared_items = [
        entry for entry in (status_entries or [])
        if entry["path"].startswith(_SHARED_SURFACE_PREFIX)
    ]
    doc_items = [
        entry for entry in (status_entries or [])
        if not entry["path"].startswith(_SHARED_SURFACE_PREFIX)
        and _is_doc_path(entry["path"])
    ]
    push = _remote_push_section(root)
    sections: dict[str, dict[str, Any]] = {
        "worktree_docs_commit": {
            COUNT_KEY: len(doc_items),
            "items": doc_items,
            "action": "主工作树文档改动确认后提交（docs/design/changelog.d/根说明文档/_master）",
        },
        "shared_surface_writes": {
            COUNT_KEY: len(shared_items),
            "items": shared_items,
            "action": "共享面（.orchd/shared/**）写入与文档提交一并确认",
        },
        "remote_push": push,
    }
    item_count = len(doc_items) + len(shared_items) + int(push[COUNT_KEY])
    confirm_paths = [entry["path"] for entry in doc_items + shared_items]
    if confirm_paths:
        add_cmd = "git -C {} add -- {}".format(
            shlex.quote(str(root)),
            " ".join(shlex.quote(path) for path in confirm_paths),
        )
    else:
        add_cmd = f"git -C {shlex.quote(str(root))} add -u"
    command = (
        f'{add_cmd} && git -C {shlex.quote(str(root))} commit -m "<确认消息>"'
        f' && git -C {shlex.quote(str(root))} push'
    )
    digest = hashlib.sha256(
        json.dumps(sections, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        .encode("utf-8")
    ).hexdigest()[:16]
    return {
        OK_KEY: True,
        "project_root": str(root),
        "git_available": git_available,
        "pending_confirm": {
            "version": 1,
            "sections": sections,
            "item_count": item_count,
            "requires_confirmation": item_count > 0,
            "confirmation": {
                "id": digest,
                COMMAND_KEY: command,
                "executes": False,
                HINT_KEY: "清单只读生成、未执行任何写动作；确认后由人执行 command（或分步提交/推送）",
            },
        },
    }
from orchd.onboard.control_force_status import (
    _authorize_force_status, _has_task_git_artifacts, _remote_push_section,
    _worktree_status_entries, force_status,
)
from orchd.onboard.control_revive import (
    _revive_reject_surface_declarations, _revive_surface_blockers,
    _revive_task_definition, _validate_revive_evidence, force_status_correction,
)
