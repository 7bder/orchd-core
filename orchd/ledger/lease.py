"""租约派生视图（task-claim-lease-heartbeat）。

由**账本事件 + session runtime** 派生 ``Lease``（owner / kind / state /
heartbeat_at / ttl），作为 stale 判定的**唯一**真源。消费点：

- ``status``（``orchd/cli/commands/query.py``）的 ``stale_claims`` / ``stale_reviews``
- ``retract`` 的 E034 撤认归属守卫（``orchd/onboard/control.py``）
- ``claim`` 的 E011 忙度判定（``orchd/onboard/claim/execute.py``）
- ``watchdog`` 的 stuck / stale 巡检（经 ``stale_claim_snapshot``）

判定语义（单一实现，禁在消费点重算）：

1. 无在开的认领事件 → ``released``（消费点用 :func:`find_lease_for_event`
   找不到即视为已释放）；
2. 有在开认领：
   - session runtime ``inactive`` / ``session_expired`` / ``missing_runtime`` →
     ``stale``（reason 与 clock 同源产出）；
   - runtime ``active`` → 心跳新鲜（``heartbeat_age < lease.ttl_s``）为
     ``active``，心跳超过 TTL 判 ``stale``（``heartbeat_expired``）；
   - runtime 不可读（``unknown`` / 无 session）→ 按认领年龄兜底：
     ``claim_age``（``policy claim.stale_s``）/ ``review_age``
     （``policy review.stale_s``）。
3. watchdog 的 stuck 级僵死与上述 state 正交（只看认领年龄 vs
   ``watchdog.timeout_min``），故 ``Lease.stuck`` 单独承载。

心跳来源：session runtime 的 ``heartbeat_at`` / ``review_heartbeat_at`` /
``last_seen``（由 ``session heartbeat`` / ``review --heartbeat`` 只写 runtime，
不写账本事件），与认领事件时间戳取**最大值**——任何一次显式续租都会刷新租约。
"""

from __future__ import annotations

import json

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchd import policy
from orchd.contracts.events import (
    EVENT_CLAIMED,
    EVENT_REVIEW_CLAIMED,
    STATUS_CLAIMED,
    STATUS_IN_REVIEW,
)

# 租约种类（实现 / 审查）。
LEASE_KIND_IMPLEMENT = "implement"
LEASE_KIND_REVIEW = "review"

# 租约状态（released 由「无在开认领」表达，见模块 docstring）。
LEASE_STATE_ACTIVE = "active"
LEASE_STATE_STALE = "stale"
LEASE_STATE_RELEASED = "released"

# stale 时钟（单一真源；watchdog 的 stuck 时钟也在此登记）。
STALE_CLOCK_CLAIM_AGE = "claim_stale_timeout_s"
STALE_CLOCK_REVIEW_AGE = "review_stale_timeout_s"
STALE_CLOCK_SESSION = "session_ttl_minutes"
STALE_CLOCK_STUCK = "watchdog_timeout_min"
STALE_CLOCK_LEASE_TTL = "lease_ttl_s"

# stale 理由词表（消费点只读这些值，不得就地新增）。
STALE_REASON_CLAIM_AGE = "claim_age"
STALE_REASON_REVIEW_AGE = "review_age"
STALE_REASON_MISSING_RUNTIME = "missing_runtime"
STALE_REASON_INACTIVE = "inactive"
STALE_REASON_SESSION_EXPIRED = "session_expired"
STALE_REASON_HEARTBEAT_EXPIRED = "heartbeat_expired"
STALE_REASON_STUCK_CLAIM = "stuck_claim"
STALE_REASON_STUCK_REVIEW = "stuck_review"
STALE_REASON_UNKNOWN = "unknown"

STALE_SESSION_ACTIVE = "active"

STALE_SESSION_REASONS = frozenset({
    STALE_REASON_MISSING_RUNTIME,
    STALE_REASON_INACTIVE,
    STALE_REASON_SESSION_EXPIRED,
})

#: 分钟 → 秒换算常数（单位换算，不是可配置阈值）。
SECONDS_PER_MINUTE = 60.0
#: 排序/展示用的默认 top-N 之外的截断不在此处（属展示面）。


@dataclass(frozen=True)
class Lease:
    """单个认领的租约派生视图（不可变；由 :func:`derive_leases` 生成）。"""

    task_id: str
    kind: str
    owner: str | None
    owner_session: str | None
    state: str
    reason: str | None
    clock: str | None
    threshold_s: float | None
    claimed_at: str | None
    heartbeat_at: str | None
    ttl_s: float
    age_s: float | None
    heartbeat_age_s: float | None
    event_id: str = ""
    review_phase: str | None = None
    stuck: bool = False
    #: E034 撤认放行判据：租约已不可救（inactive/expired/heartbeat 超 TTL）或
    #: runtime 缺失且认领已超年龄阈值。missing/unknown 但认领尚新时 state=stale
    #: （status/watchdog 可见）却不可跨 agent 撤认——与历史 E034 年龄门一致。
    releasable: bool = False

    def to_dict(self) -> dict[str, Any]:
        """响应面字段（stale_claims / stale_reviews 共用基础形状）。"""
        return {
            "task_id": self.task_id,
            "kind": self.kind,
            "role": (
                "implementer" if self.kind == LEASE_KIND_IMPLEMENT else "reviewer"
            ),
            "owner": self.owner,
            "session_id": self.owner_session,
            "state": self.state,
            "reason": self.reason,
            "clock": self.clock,
            "threshold_s": self.threshold_s,
            "claimed_at": self.claimed_at,
            "heartbeat_at": self.heartbeat_at,
            "ttl_s": self.ttl_s,
            "age_s": self.age_s,
            "heartbeat_age_s": self.heartbeat_age_s,
            "event_id": self.event_id,
            "review_phase": self.review_phase,
            "stuck": self.stuck,
            "releasable": self.releasable,
        }


# ---------------------------------------------------------------------------
# 阈值真源（一律走 policy 注册表；本模块不写裸数值阈值）
# ---------------------------------------------------------------------------


def lease_ttl_s(kind: str | None = None) -> float:
    """租约心跳 TTL（秒）；实现与审查共用 ``lease.ttl_s``（默认 1800s）。"""
    return float(policy.value("lease.ttl_s"))


def claim_stale_timeout_s() -> float:
    """实现认领失联兜底阈值（秒）：``policy claim.stale_s``（env 可覆盖）。"""
    return float(policy.value("claim.stale_s"))


# ``review_stale_timeout_s`` 的真源在 ``store_types``（store 域与 watchdog 共用）；
# 租约域只消费，不得再定义第二个同名函数（同一阈值两个对象 ⇒ 补丁/口径双源）。
from orchd.ledger.store_types import review_stale_timeout_s  # noqa: E402


def stale_clock_thresholds(timeout_min: float | None = None) -> dict[str, float | None]:
    """返回各 stale 时钟的阈值（秒）；``stuck`` 时钟仅在给定 ``timeout_min`` 时存在。"""
    from orchd.ledger import session_ttl_minutes

    return {
        STALE_CLOCK_CLAIM_AGE: claim_stale_timeout_s(),
        STALE_CLOCK_REVIEW_AGE: review_stale_timeout_s(),
        STALE_CLOCK_SESSION: session_ttl_minutes() * SECONDS_PER_MINUTE,
        STALE_CLOCK_STUCK: (
            None if timeout_min is None
            else float(timeout_min) * SECONDS_PER_MINUTE
        ),
        STALE_CLOCK_LEASE_TTL: lease_ttl_s(),
    }


# ---------------------------------------------------------------------------
# 时间与 runtime 读取
# ---------------------------------------------------------------------------


def _parse_ts(value: Any) -> datetime | None:
    """ISO 时间戳解析（缺失 / 非法 → None；naive 值按本地时区补齐）。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _age_s(value: Any, now: datetime) -> float | None:
    parsed = _parse_ts(value)
    if parsed is None:
        return None
    return (now - parsed).total_seconds()


def _now(now: datetime | str | None) -> datetime:
    if isinstance(now, datetime):
        return now if now.tzinfo else now.astimezone()
    parsed = _parse_ts(now)
    return parsed if parsed is not None else datetime.now(timezone.utc)


def load_session_runtimes(orchd_dir: Path) -> tuple[dict[str, dict[str, Any]],
                                                    set[str]]:
    """读取 session runtime：``({session_id: data}, {畸形文件名 stem})``。

    目录不可用时返回空（与既有 stale 快照同档降级，不因基础设施缺失放大成事故）。
    """
    from orchd.ledger import session_runtime_dir

    by_id: dict[str, dict[str, Any]] = {}
    unknown: set[str] = set()
    try:
        runtime_dir = session_runtime_dir(Path(orchd_dir))
        if not runtime_dir.exists():
            return by_id, unknown
        for path in sorted(runtime_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                unknown.add(path.stem)
                continue
            if not isinstance(data, dict):
                unknown.add(path.stem)
                continue
            sid = data.get("session_id")
            if isinstance(sid, str) and sid:
                by_id[sid] = data
            else:
                unknown.add(path.stem)
    except Exception:
        return {}, set()
    return by_id, unknown


def session_state_of(runtime: dict[str, Any] | None, session_id: str | None,
                     unknown: set[str] | frozenset[str] = frozenset()) -> str | None:
    """runtime 四态 + unknown；无 session id → None（按年龄兜底）。"""
    if not session_id:
        return None
    if runtime is None:
        return (
            STALE_REASON_UNKNOWN
            if session_id in unknown
            else STALE_REASON_MISSING_RUNTIME
        )
    if not runtime.get("active", True):
        return STALE_REASON_INACTIVE
    from orchd.ledger import is_session_expired

    if is_session_expired(runtime):
        return STALE_REASON_SESSION_EXPIRED
    return STALE_SESSION_ACTIVE


# ---------------------------------------------------------------------------
# 单一 stale 判定（旧 control.py 内联实现的唯一归属地）
# ---------------------------------------------------------------------------


def classify_stale_claim(
    *,
    role: str,
    status: str,
    age_s: float | None = None,
    session_state: str | None = None,
    timeout_min: float | None = None,
) -> list[dict[str, Any]]:
    """按显式输入返回该认领命中的**全部**理由（``[]`` 表示不 stale）。

    语义与历史上的 ``orchd.onboard.control.classify_stale_claim`` 一致（该名字
    现在只是本函数的重导出）。 ``session_state=active`` 抑制年龄项（长实现无引擎
    写操作不等于僵尸），但 watchdog ``stuck`` 仍独立判定。
    """
    decisions: list[dict[str, Any]] = []
    rounded_age = None if age_s is None else round(float(age_s), 1)
    if session_state in STALE_SESSION_REASONS:
        decisions.append({
            "reason": session_state,
            "clock": STALE_CLOCK_SESSION,
            "threshold_s": (
                stale_clock_thresholds()[STALE_CLOCK_SESSION]
                if session_state == STALE_REASON_SESSION_EXPIRED
                else None
            ),
            "age_s": rounded_age,
        })
    if age_s is None:
        return decisions
    thresholds = stale_clock_thresholds(timeout_min)
    if session_state != STALE_SESSION_ACTIVE:
        claim_threshold = thresholds[STALE_CLOCK_CLAIM_AGE]
        review_threshold = thresholds[STALE_CLOCK_REVIEW_AGE]
        if (
            role == "implementer"
            and status == STATUS_CLAIMED
            and claim_threshold is not None
            and float(age_s) >= float(claim_threshold)
        ):
            decisions.append({
                "reason": STALE_REASON_CLAIM_AGE,
                "clock": STALE_CLOCK_CLAIM_AGE,
                "threshold_s": claim_threshold,
                "age_s": rounded_age,
            })
        if (
            role == "reviewer"
            and status == STATUS_IN_REVIEW
            and review_threshold is not None
            and float(age_s) >= float(review_threshold)
        ):
            decisions.append({
                "reason": STALE_REASON_REVIEW_AGE,
                "clock": STALE_CLOCK_REVIEW_AGE,
                "threshold_s": review_threshold,
                "age_s": rounded_age,
            })
    stuck_threshold = thresholds[STALE_CLOCK_STUCK]
    if stuck_threshold is not None and float(age_s) > float(stuck_threshold):
        decisions.append({
            "reason": (
                STALE_REASON_STUCK_CLAIM
                if role == "implementer"
                else STALE_REASON_STUCK_REVIEW
            ),
            "clock": STALE_CLOCK_STUCK,
            "threshold_s": stuck_threshold,
            "age_s": rounded_age,
        })
    return decisions


# ---------------------------------------------------------------------------
# 派生
# ---------------------------------------------------------------------------


def _claim_events(store: Any) -> dict[str, dict[str, dict[str, str]]]:
    """``{task_id: {implement|review: {timestamp, event_id}}}``（后写覆盖 = 最近一次）。"""
    events: dict[str, dict[str, dict[str, str]]] = {}
    try:
        lines = store._read_ledger_lines(from_line=1)
    except Exception:
        return events
    for ev in lines:
        if not isinstance(ev, dict):
            continue
        tid = ev.get("task_id")
        ev_type = ev.get("type")
        if not tid or ev_type not in (EVENT_CLAIMED, EVENT_REVIEW_CLAIMED):
            continue
        kind = (
            LEASE_KIND_IMPLEMENT
            if ev_type == EVENT_CLAIMED
            else LEASE_KIND_REVIEW
        )
        events.setdefault(str(tid), {})[kind] = {
            "timestamp": str(ev.get("timestamp") or ""),
            "event_id": str(ev.get("event_id") or ""),
        }
    return events


def _heartbeat_at(
    kind: str,
    claimed_at: str | None,
    runtime: dict[str, Any] | None,
) -> str | None:
    """心跳时刻 = 认领时间与**显式心跳字段**中的最大值（缺失不参与）。

    心跳字段的写入路径（设计 D5）：``heartbeat_at`` 由**任一成功写事件**
    （:func:`orchd.ledger.session._touch_session_last_seen`）与显式
    ``session heartbeat`` 共同刷新——两者写同一时间戳，故写事件路径下
    ``heartbeat_at`` 与 ``last_seen`` 同步推进；``review_heartbeat_at`` 只由
    ``session heartbeat --review`` 写入（实现写事件不得替审查租约续命）。
    ``last_seen`` 本身**不参与**本判据：它还被只读命令（``status`` /
    ``session current``）刷新，直接采用会让租约在无人续租时被静默延长，掩盖僵尸。
    """
    candidates = [claimed_at] if claimed_at else []
    if runtime:
        keys = (
            ("review_heartbeat_at", "heartbeat_at")
            if kind == LEASE_KIND_REVIEW
            else ("heartbeat_at",)
        )
        for key in keys:
            value = runtime.get(key)
            if isinstance(value, str) and value.strip():
                candidates.append(value)
    best: datetime | None = None
    best_raw: str | None = None
    for raw in candidates:
        parsed = _parse_ts(raw)
        if parsed is None:
            continue
        if best is None or parsed > best:
            best, best_raw = parsed, raw
    return best_raw


def _build_lease(
    *,
    task_id: str,
    kind: str,
    owner: str | None,
    owner_session: str | None,
    claimed_at: str | None,
    event_id: str,
    review_phase: str | None,
    runtime: dict[str, Any] | None,
    session_state: str | None,
    now_dt: datetime,
    timeout_min: float | None,
    ttl_s: float,
    age_threshold_s: float,
) -> Lease:
    """单一租约构造（state / reason / clock / threshold 只在此处决定）。"""
    age_s = _age_s(claimed_at, now_dt)
    heartbeat_at = _heartbeat_at(kind, claimed_at, runtime)
    heartbeat_age_s = _age_s(heartbeat_at, now_dt) if heartbeat_at else None
    state = LEASE_STATE_ACTIVE
    reason: str | None = None
    clock: str | None = None
    threshold_s: float | None = None
    if session_state in STALE_SESSION_REASONS:
        state = LEASE_STATE_STALE
        reason = session_state
        clock = STALE_CLOCK_SESSION
        threshold_s = (
            stale_clock_thresholds()[STALE_CLOCK_SESSION]
            if session_state == STALE_REASON_SESSION_EXPIRED
            else None
        )
    elif session_state == STALE_SESSION_ACTIVE:
        if heartbeat_age_s is not None and heartbeat_age_s >= ttl_s:
            state = LEASE_STATE_STALE
            reason = STALE_REASON_HEARTBEAT_EXPIRED
            clock = STALE_CLOCK_LEASE_TTL
            threshold_s = ttl_s
    elif age_s is not None and age_s >= age_threshold_s:
        state = LEASE_STATE_STALE
        reason = (
            STALE_REASON_CLAIM_AGE
            if kind == LEASE_KIND_IMPLEMENT
            else STALE_REASON_REVIEW_AGE
        )
        clock = (
            STALE_CLOCK_CLAIM_AGE
            if kind == LEASE_KIND_IMPLEMENT
            else STALE_CLOCK_REVIEW_AGE
        )
        threshold_s = age_threshold_s
    stuck = bool(
        timeout_min is not None
        and age_s is not None
        and float(age_s) > float(timeout_min) * SECONDS_PER_MINUTE
    )
    # E034 放行判据（与历史年龄门一致）：死会话或心跳超 TTL 可直接接管；
    # runtime 缺失/未知时只有认领年龄超过兜底阈值才可接管（新认领仍受保护）。
    if session_state in (STALE_REASON_INACTIVE, STALE_REASON_SESSION_EXPIRED):
        releasable = True
    elif session_state == STALE_SESSION_ACTIVE:
        releasable = reason == STALE_REASON_HEARTBEAT_EXPIRED
    else:
        releasable = bool(
            age_s is not None and float(age_s) >= float(age_threshold_s)
        )
    return Lease(
        task_id=task_id,
        kind=kind,
        owner=owner,
        owner_session=owner_session,
        state=state,
        reason=reason,
        clock=clock,
        threshold_s=threshold_s,
        claimed_at=claimed_at,
        heartbeat_at=heartbeat_at,
        ttl_s=ttl_s,
        age_s=None if age_s is None else round(age_s, 1),
        heartbeat_age_s=(
            None if heartbeat_age_s is None else round(heartbeat_age_s, 1)
        ),
        event_id=event_id,
        review_phase=review_phase,
        stuck=stuck,
        releasable=releasable,
    )


def derive_leases(
    store: Any,
    state: dict[str, Any] | None = None,
    *,
    now: datetime | str | None = None,
    timeout_min: float | None = None,
    ttl_s: float | None = None,
) -> list[Lease]:
    """由账本事件 + session runtime 派生**在开**租约（含 active 与 stale）。

    仅在 ``status=claimed``（实现租约）或 ``status=in_review`` 且已认领审查
    （审查租约）时产出；无在开认领的任务不出现在结果中（= released）。
    """
    state = state if state is not None else store.replay()
    now_dt = _now(now)
    ttl = lease_ttl_s() if ttl_s is None else float(ttl_s)
    claim_events = _claim_events(store)
    orchd_dir = Path(getattr(store, "orchd_dir", "."))
    runtimes, unknown = load_session_runtimes(orchd_dir)
    leases: list[Lease] = []
    for task_id, ts in sorted(state.items()):
        status = getattr(ts, "status", None)
        events = claim_events.get(task_id, {})
        if status == STATUS_CLAIMED:
            info = events.get(LEASE_KIND_IMPLEMENT, {})
            leases.append(_build_lease(
                task_id=task_id,
                kind=LEASE_KIND_IMPLEMENT,
                owner=getattr(ts, "claimed_by", None),
                owner_session=getattr(ts, "claimed_session", None),
                claimed_at=info.get("timestamp") or _claimed_at_hint(ts),
                event_id=info.get("event_id", ""),
                review_phase=None,
                runtime=runtimes.get(getattr(ts, "claimed_session", None) or ""),
                session_state=session_state_of(
                    runtimes.get(getattr(ts, "claimed_session", None) or ""),
                    getattr(ts, "claimed_session", None),
                    unknown,
                ),
                now_dt=now_dt,
                timeout_min=timeout_min,
                ttl_s=ttl,
                age_threshold_s=claim_stale_timeout_s(),
            ))
        elif status == STATUS_IN_REVIEW and getattr(ts, "review_claimed_by", None):
            info = events.get(LEASE_KIND_REVIEW, {})
            claimed_at = (
                getattr(ts, "review_claimed_at", None)
                or info.get("timestamp")
            )
            sid = getattr(ts, "review_claimed_session", None)
            runtime = runtimes.get(sid or "")
            leases.append(_build_lease(
                task_id=task_id,
                kind=LEASE_KIND_REVIEW,
                owner=getattr(ts, "review_claimed_by", None),
                owner_session=sid,
                claimed_at=claimed_at,
                event_id=info.get("event_id", ""),
                review_phase=getattr(ts, "review_phase", None) or "spec",
                runtime=runtime,
                session_state=session_state_of(runtime, sid, unknown),
                now_dt=now_dt,
                timeout_min=timeout_min,
                ttl_s=ttl,
                age_threshold_s=review_stale_timeout_s(),
            ))
    return leases


def _claimed_at_hint(ts: Any) -> str | None:
    """实现认领时间兜底：派生状态无 claimed_at 字段时返回 None（按年龄未知处理）。"""
    return getattr(ts, "claimed_at", None)


def derive_leases_from_state(
    state: dict[str, Any],
    *,
    now: datetime | str | None = None,
    timeout_s: float | None = None,
) -> list[Lease]:
    """无 IO 的轻量派生（无 runtime / 无事件 id；供兼容 shim 使用）。

    runtime 不可知 ⇒ 走年龄兜底；``timeout_s`` 可覆盖 age 阈值（等价旧
    ``stale_review_claims(timeout_s=...)`` 的注入面）。
    """
    now_dt = _now(now)
    ttl = lease_ttl_s()
    out: list[Lease] = []
    for task_id, ts in sorted(state.items()):
        status = getattr(ts, "status", None)
        if status == STATUS_CLAIMED:
            age_threshold = (
                claim_stale_timeout_s() if timeout_s is None else float(timeout_s)
            )
            out.append(_build_lease(
                task_id=task_id,
                kind=LEASE_KIND_IMPLEMENT,
                owner=getattr(ts, "claimed_by", None),
                owner_session=getattr(ts, "claimed_session", None),
                claimed_at=_claimed_at_hint(ts),
                event_id="",
                review_phase=None,
                runtime=None,
                session_state=getattr(ts, "claimed_session", None) and STALE_REASON_UNKNOWN,
                now_dt=now_dt,
                timeout_min=None,
                ttl_s=ttl,
                age_threshold_s=age_threshold,
            ))
        elif status == STATUS_IN_REVIEW and getattr(ts, "review_claimed_by", None):
            age_threshold = (
                review_stale_timeout_s() if timeout_s is None else float(timeout_s)
            )
            out.append(_build_lease(
                task_id=task_id,
                kind=LEASE_KIND_REVIEW,
                owner=getattr(ts, "review_claimed_by", None),
                owner_session=getattr(ts, "review_claimed_session", None),
                claimed_at=getattr(ts, "review_claimed_at", None),
                event_id="",
                review_phase=getattr(ts, "review_phase", None) or "spec",
                runtime=None,
                session_state=getattr(ts, "review_claimed_session", None) and STALE_REASON_UNKNOWN,
                now_dt=now_dt,
                timeout_min=None,
                ttl_s=ttl,
                age_threshold_s=age_threshold,
            ))
    return out


def find_lease_for_event(
    leases: list[Lease], *, task_id: str, event_id: str,
) -> Lease | None:
    """定位某认领事件对应的在开租约；找不到 = 该事件已被覆盖（released）。"""
    for lease in leases:
        if lease.task_id == task_id and lease.event_id and lease.event_id == event_id:
            return lease
    return None


def lease_for_task(
    leases: list[Lease], task_id: str, kind: str | None = None,
) -> Lease | None:
    for lease in leases:
        if lease.task_id != task_id:
            continue
        if kind is not None and lease.kind != kind:
            continue
        return lease
    return None


def _owns(owner: str | None, owner_session: str | None,
          agent_id: str, session_id: str | None) -> bool:
    """归属判定（session 优先；无 session 信息时退回 agent 比对）。"""
    if owner_session and session_id:
        return owner_session == session_id and owner == agent_id
    return bool(owner and owner == agent_id)


def busy_leases(
    leases: list[Lease],
    *,
    kind: str,
    agent_id: str,
    session_id: str | None,
    exclude_task_id: str | None = None,
) -> list[Lease]:
    """本会话名下**真忙**的租约清单（E011 唯一谓词）。

    实现租约只在任务仍为 ``claimed`` 时产出（见 :func:`derive_leases`），因此
    ``in_review`` / ``done`` 等待审查的卡不再算 busy；审查租约维持原语义（同一
    会话不得同时持有两张审查认领）。
    """
    out: list[Lease] = []
    for lease in leases:
        if lease.kind != kind:
            continue
        if exclude_task_id is not None and lease.task_id == exclude_task_id:
            continue
        if _owns(lease.owner, lease.owner_session, agent_id, session_id):
            out.append(lease)
    return out


def stale_leases(leases: list[Lease], kind: str | None = None) -> list[Lease]:
    return [
        lease for lease in leases
        if lease.state == LEASE_STATE_STALE
        and (kind is None or lease.kind == kind)
    ]


# ---------------------------------------------------------------------------
# 消费点形状适配（status / watchdog / 兼容入口）
# ---------------------------------------------------------------------------


def stale_claim_snapshot(
    store: Any,
    state: dict[str, Any] | None = None,
    *,
    timeout_min: float | None = None,
    now: datetime | str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """统一 stale 快照：``{"sessions": [...], "claims": [...], "stuck": [...]}``。

    watchdog / status 共用本函数；每条记录自带 ``clock`` / ``threshold_s`` /
    ``age_s``（与历史输出形状兼容）。
    """
    if timeout_min is None:
        timeout_min = float(policy.value("watchdog.timeout_min"))
    leases = derive_leases(
        store, state, now=now, timeout_min=timeout_min,
    )
    result: dict[str, list[dict[str, Any]]] = {
        "sessions": [], "claims": [], "stuck": [],
    }
    for lease in leases:
        if lease.state == LEASE_STATE_STALE:
            entry: dict[str, Any] = {
                "task_id": lease.task_id,
                "role": (
                    "implementer"
                    if lease.kind == LEASE_KIND_IMPLEMENT else "reviewer"
                ),
                "owner": lease.owner,
                "session_id": lease.owner_session,
                "reason": lease.reason,
                "clock": lease.clock,
                "threshold_s": lease.threshold_s,
                "age_s": lease.age_s,
            }
            if lease.event_id:
                entry["event_id"] = lease.event_id
            result["claims"].append(entry)
            if lease.reason in STALE_SESSION_REASONS:
                result["sessions"].append({
                    "session_id": lease.owner_session,
                    "task_id": lease.task_id,
                    "role": entry["role"],
                    "owner": lease.owner,
                    "reason": lease.reason,
                })
        if lease.stuck:
            stuck_entry: dict[str, Any] = {
                "task_id": lease.task_id,
                "role": (
                    "implementer"
                    if lease.kind == LEASE_KIND_IMPLEMENT else "reviewer"
                ),
                "clock": STALE_CLOCK_STUCK,
                "threshold_s": (
                    float(timeout_min) * SECONDS_PER_MINUTE
                ),
                "age_s": lease.age_s,
            }
            if lease.event_id:
                stuck_entry["event_id"] = lease.event_id
            result["stuck"].append(stuck_entry)
    return result


def stale_review_leases(
    store: Any,
    state: dict[str, Any] | None = None,
    *,
    now: datetime | str | None = None,
) -> dict[str, dict[str, Any]]:
    """审查 stale 租约的 ``{task_id: {...}}`` 形状（status / request 消费）。"""
    leases = derive_leases(store, state, now=now)
    out: dict[str, dict[str, Any]] = {}
    for lease in stale_leases(leases, LEASE_KIND_REVIEW):
        out[lease.task_id] = {
            "claimed_by": lease.owner,
            "claimed_session": lease.owner_session or "",
            "review_phase": lease.review_phase or "spec",
            "age_s": round(float(lease.age_s or 0)),
            "timeout_s": lease.threshold_s,
            "state": lease.state,
            "reason": lease.reason,
        }
    return out
