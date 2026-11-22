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
    """撤回事件（级联）。

    支持两种定位方式：
    - ``target_event_id``：按事件 ID 精确撤回（向后兼容）；
    - ``task_id`` + ``event_type``：自动定位该任务最近一条匹配类型的事件（P0-10）。

    找到目标事件后，自动撤回该事件及其后同 task_id 的所有后续事件（级联撤回）。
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

        # 找级联事件（同 task_id，在 target 之后的事件）
        task_id = target_event.get("task_id", "")
        assert task_id is not None
        target_idx = next(i for i, ev in enumerate(all_events)
                         if ev.get("event_id") == target_event_id)
        cascade_ids = [target_event_id]
        for ev in all_events[target_idx + 1:]:
            if ev.get("task_id") == task_id and ev.get("type") not in (EVENT_RETRACT, EVENT_FORCE_STATUS):
                cascade_ids.append(ev.get("event_id"))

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

        # 逐条写 RETRACT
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
        # 归属守卫由 retract 入口的 E034 保证（仅事件作者本人或 admin 可撤回），
        # 此处不再重复检查绑定归属。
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
                f"revive_blocked: 复活 '{task_id}' 无法判定默认分支，证据 sha '{evidence_sha}' 校验中止",
                [{TASK_ID_KEY: task_id, "evidence_sha": evidence_sha, "reason": "no_default_branch"}],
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
                f"revive_blocked: 复活 '{task_id}' 无法确定任务完成时间，证据 sha '{evidence_sha}' 校验中止",
                [{TASK_ID_KEY: task_id, "evidence_sha": evidence_sha, "reason": "no_completion_time"}],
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
                f"python .orchd/__main__.py status  # 查看 {'stale_claims' if lease.kind != 'review' else 'stale_reviews'}"
                " 与租约持有者"
            ),
            HINT_KEY: "力控鉴权失败：请由租约 owner 本人操作、或管理员设置 "
                      f"{ORCHD_ADMIN_TOKEN_ENV} 后重试、或等待心跳过期后按僵尸接管；"
                      "不要在无授权时改用其他通道绕过",
        }],
    )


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
                  HINT_KEY: f"申请方式：由原操作者纠正，或管理员设置 {ORCHD_ADMIN_TOKEN_ENV} 后重试"}],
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


def _is_doc_path(path: str) -> bool:
    """文档提交请求判定：docs/ design/ changelog.d/ + 仓库根说明文档 + _master。"""
    norm = path.replace("\\", "/")
    if norm in _DOC_PATH_EXACT:
        return True
    if any(norm.startswith(prefix) for prefix in _DOC_PATH_PREFIXES):
        return True
    return "/" not in norm and norm.endswith(_DOC_SUFFIXES)


def _remote_push_section(project_root: Path) -> dict[str, Any]:
    """远端推送段：当前分支相对 upstream 的领先提交（无 upstream 显式留痕）。"""
    branch_proc = _git_read(project_root, "rev-parse", "--abbrev-ref", "HEAD")
    branch = (branch_proc.stdout or "").strip() if branch_proc is not None and branch_proc.returncode == 0 else None
    up_proc = _git_read(
        project_root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"
    )
    upstream = (up_proc.stdout or "").strip() if up_proc is not None and up_proc.returncode == 0 else None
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
    raw_count = (count_proc.stdout or "").strip() if count_proc is not None and count_proc.returncode == 0 else ""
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
