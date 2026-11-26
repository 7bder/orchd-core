"""放宽动作审批账（task-waiver-ledger，design §0/§2/R1）。

所有「显式放宽默认阈值/棘轮」的动作（``census --force-raise``、verify 预算
扩展等）必须引用一条**有效 waiver id**。waiver 由 ``WAIVER_GRANTED`` /
``WAIVER_REVOKED`` 事件在账本里留痕（系统级事件，task_id 留空，replay 跳过），
本模块从事件流派生出当前有效账，不另立第二份状态。

waiver 生命周期：
1. ``grant``：登记一条生效中的 waiver，返回唯一 id；
2. ``revoke``：显式撤销；
3. ``expires_at`` 过期或被 revoke 后再次使用被拒（提示续期）。

字段语义：
- ``kind``：放宽通道（``census_force_raise`` / ``verify_budget`` / ...）；
- ``target``：放宽对象（基线路径 / 任务 id / ...）；
- ``old`` / ``new``：放宽前后数值（审计面，不参与判定）；
- ``reason``：单行理由；
- ``approver``：审批者指纹；
- ``expires_at``：ISO 时间戳，缺省永不过期；棘轮通道（census/coverage）缺省
  7 天后过期（task-ratchet-tiered：证据化 waiver）；
- ``code_digest`` / ``scope``：棘轮 waiver 的摘要与范围绑定（同摘要 + 同范围
  在有效期内可复用；不匹配即失效）；
- ``evidence``：可选证据（commit sha / 链接）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from orchd.contracts.events import EVENT_WAIVER_GRANTED, EVENT_WAIVER_REVOKED
from orchd.errors import ErrorCode, OrchdError

#: 已知放宽通道（白名单，未知 kind 在 grant 时被拒）。
WAIVER_KINDS = frozenset({
    "census_force_raise",
    "coverage_force_raise",
    "verify_budget",
})

#: 默认带过期时间的棘轮通道（写基线放宽）；verify 预算沿用旧「缺省不过期」。
RATCHET_WAIVER_KINDS = frozenset({"census_force_raise", "coverage_force_raise"})
DEFAULT_RATCHET_WAIVER_TTL_DAYS = 7


@dataclass(frozen=True)
class Waiver:
    waiver_id: str
    kind: str
    target: str
    old: Any
    new: Any
    reason: str
    approver: str
    expires_at: str | None  # ISO 时间戳；None = 永不过期
    evidence: str | None
    granted_event_id: str
    revoked: bool = False
    code_digest: str | None = None
    scope: str | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_expired(expires_at: str | None, now: datetime) -> bool:
    if not expires_at:
        return False
    try:
        ts = datetime.fromisoformat(expires_at)
    except ValueError:
        return True  # 不可解析的过期时间按已过期处理
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return now >= ts


def _resolve_store(orchd_dir: Path):
    """惰性导入避免循环依赖（Store 在 orchd.ledger）。"""
    from orchd.ledger import Store, resolve_agent_id

    store = Store(orchd_dir)
    agent = resolve_agent_id(orchd_dir)
    return store, agent


def _current_code_digest(orchd_dir: Path) -> str | None:
    """取仓库当前 ``code_digest`` 作为 waiver 绑定；无法计算时返回 None。

    测试夹具的临时 ``.orchd`` 没有源码树时静默放弃绑定（消费侧若要求绑定会
    明确报 ``waiver_code_digest_mismatch``，不会静默放行）。
    """
    root = Path(orchd_dir).parent
    if not (root / "orchd").is_dir():
        return None
    try:
        from orchd.facts import code_digest

        return code_digest(root)
    except Exception:  # noqa: BLE001 - 绑定失败不应阻断 waiver 申请
        return None


def grant(
    orchd_dir: Path,
    *,
    kind: str,
    target: str,
    old: Any,
    new: Any,
    reason: str,
    approver: str | None = None,
    expires_at: str | None = None,
    evidence: str | None = None,
    code_digest: str | None = None,
    scope: str | None = None,
) -> Waiver:
    """登记一条生效中的 waiver 并返回。

    task-ratchet-tiered：棘轮通道自动绑定 ``code_digest`` + ``scope``，并在
    调用方未给 ``expires_at`` 时默认 7 天过期；显式入参优先。旧通道
    （verify_budget）保持「缺省永不过期、无绑定时不校验」。

    Raises:
        OrchdError(E007)：``kind`` 未知 / ``reason`` 为空 / ``expires_at`` 格式非法。
    """
    if kind not in WAIVER_KINDS:
        raise OrchdError(
            ErrorCode.E007,
            f"unknown_waiver_kind: {kind!r} 不在白名单 {sorted(WAIVER_KINDS)}",
            [{"kind": kind, "allowed": sorted(WAIVER_KINDS)}],
        )
    if not reason or not reason.strip():
        raise OrchdError(
            ErrorCode.E007,
            "waiver_reason_required: 放宽必须写明理由（单行、非空）",
            [{"field": "reason"}],
        )
    if expires_at is not None:
        try:
            ts = datetime.fromisoformat(expires_at)
        except ValueError as exc:
            raise OrchdError(
                ErrorCode.E007,
                f"waiver_expires_at_invalid: {expires_at!r} 不是合法 ISO 时间戳",
                [{"field": "expires_at", "error": str(exc)}],
            ) from exc
        if ts.tzinfo is None:
            expires_at = ts.replace(tzinfo=timezone.utc).isoformat(timespec="seconds")
    if kind in RATCHET_WAIVER_KINDS and expires_at is None:
        expires_at = (
            datetime.now(timezone.utc) + timedelta(days=DEFAULT_RATCHET_WAIVER_TTL_DAYS)
        ).isoformat(timespec="seconds")
    if scope is None and target:
        scope = f"{kind}:{target}"
    if code_digest is None and kind in RATCHET_WAIVER_KINDS:
        code_digest = _current_code_digest(orchd_dir)
    waiver_id = f"w-{uuid4().hex[:12]}"
    store, agent = _resolve_store(orchd_dir)
    approver = approver or agent
    from orchd.gitops_ops.events import make_event

    event = make_event(
        "",  # 系统级事件：task_id 留空，replay 跳过、不影响任务状态
        agent,
        EVENT_WAIVER_GRANTED,
        waiver_id=waiver_id,
        kind=kind,
        target=target,
        old=old,
        new=new,
        reason=reason.strip(),
        approver=approver,
        expires_at=expires_at,
        evidence=evidence,
        code_digest=code_digest,
        scope=scope,
    )
    store.append_event(event)
    return Waiver(
        waiver_id=waiver_id,
        kind=kind,
        target=target,
        old=old,
        new=new,
        reason=reason.strip(),
        approver=approver,
        expires_at=expires_at,
        evidence=evidence,
        granted_event_id=event["event_id"],
        code_digest=code_digest,
        scope=scope,
    )


def revoke(orchd_dir: Path, waiver_id: str, *, reason: str = "") -> Waiver:
    """撤销一条 waiver。已撤销幂等返回；不存在抛 E007。"""
    current = get(orchd_dir, waiver_id)
    if current is None:
        raise OrchdError(
            ErrorCode.E007,
            f"waiver_not_found: {waiver_id!r}",
            [{"waiver_id": waiver_id}],
        )
    if current.revoked:
        return current
    store, agent = _resolve_store(orchd_dir)
    from orchd.gitops_ops.events import make_event

    event = make_event(
        "",
        agent,
        EVENT_WAIVER_REVOKED,
        waiver_id=waiver_id,
        reason=reason,
    )
    store.append_event(event)
    return _replace(current, revoked=True)


def _replace(waiver: Waiver, **changes: Any) -> Waiver:
    """frozen dataclass 的字段替换（避免直接 from dataclasses import replace 散落）。"""
    from dataclasses import replace as _replace_impl

    return _replace_impl(waiver, **changes)


def _scan(orchd_dir: Path) -> dict[str, Waiver]:
    """从账本事件流派生当前 waiver 账（id → Waiver，含已撤销/已过期）。"""
    store, _ = _resolve_store(orchd_dir)
    if not store.ledger_exists():
        return {}
    out: dict[str, Waiver] = {}
    for ev in store._read_ledger_lines(from_line=1):  # noqa: SLF001 - 内部只读扫描
        etype = ev.get("type")
        if etype == EVENT_WAIVER_GRANTED:
            wid = ev.get("waiver_id", "")
            if not wid:
                continue
            out[wid] = Waiver(
                waiver_id=wid,
                kind=ev.get("kind", ""),
                target=ev.get("target", ""),
                old=ev.get("old"),
                new=ev.get("new"),
                reason=ev.get("reason", ""),
                approver=ev.get("approver", ""),
                expires_at=ev.get("expires_at"),
                evidence=ev.get("evidence"),
                granted_event_id=ev.get("event_id", ""),
                code_digest=ev.get("code_digest"),
                scope=ev.get("scope"),
            )
        elif etype == EVENT_WAIVER_REVOKED:
            wid = ev.get("waiver_id", "")
            if wid in out:
                out[wid] = _replace(out[wid], revoked=True)
    return out


def get(orchd_dir: Path, waiver_id: str) -> Waiver | None:
    return _scan(orchd_dir).get(waiver_id)


def list_all(orchd_dir: Path) -> list[Waiver]:
    return sorted(_scan(orchd_dir).values(), key=lambda w: w.waiver_id)


def list_active(orchd_dir: Path, *, now: datetime | None = None) -> list[Waiver]:
    now = now or datetime.now(timezone.utc)
    return [
        w for w in list_all(orchd_dir)
        if not w.revoked and not _is_expired(w.expires_at, now)
    ]


def is_valid(
    orchd_dir: Path,
    waiver_id: str,
    *,
    kind: str | None = None,
    code_digest: str | None = None,
    scope: str | None = None,
    now: datetime | None = None,
) -> bool:
    """waiver 是否可被使用：存在 / 未撤销 / 未过期 / kind 匹配 / 绑定匹配。

    ``code_digest`` / ``scope`` 只在调用方给出期望值时校验（旧调用方与旧
    waiver 无绑定，保持兼容）；给出时期望豁免必须已绑定同值。
    """
    now = now or datetime.now(timezone.utc)
    w = get(orchd_dir, waiver_id)
    if w is None or w.revoked or _is_expired(w.expires_at, now):
        return False
    if kind is not None and w.kind != kind:
        return False
    if (code_digest is not None and w.code_digest is not None
            and w.code_digest != code_digest):
        return False
    if scope is not None and w.scope is not None and w.scope != scope:
        return False
    return True


def find_reusable(
    orchd_dir: Path,
    *,
    kind: str,
    target: str | None = None,
    code_digest: str | None = None,
    scope: str | None = None,
    now: datetime | None = None,
) -> Waiver | None:
    """同 ``kind`` + ``code_digest`` + ``scope`` 的有效 waiver（复用入口）。

    只在三要素全部给定时复用；``target`` 作为附加过滤（None 不参与）。
    """
    for w in list_active(orchd_dir, now=now):
        if w.kind != kind:
            continue
        if target is not None and w.target != target:
            continue
        if code_digest is not None and w.code_digest != code_digest:
            continue
        if scope is not None and w.scope != scope:
            continue
        return w
    return None


def require_valid(
    orchd_dir: Path,
    waiver_id: str,
    *,
    kind: str,
    apply_command_hint: str,
    code_digest: str | None = None,
    scope: str | None = None,
) -> Waiver:
    """消费侧硬门禁：waiver 无效抛 E007 并给出申请命令提示。

    ``apply_command_hint`` 形如 ``"python scripts/file_census.py --force-raise ..."``，
    用于提示用户如何引用一条有效 waiver。
    """
    w = get(orchd_dir, waiver_id)
    if w is None:
        raise OrchdError(
            ErrorCode.E007,
            f"waiver_not_found: {waiver_id!r} 不存在；请先申请："
            f" `orchd policy waive --kind {kind} --target <...> --reason <...>`",
            [{"waiver_id": waiver_id, "kind": kind}],
        )
    if w.revoked:
        raise OrchdError(
            ErrorCode.E007,
            f"waiver_revoked: {waiver_id!r} 已被撤销，请重新申请 waiver",
            [{"waiver_id": waiver_id}],
        )
    if _is_expired(w.expires_at, datetime.now(timezone.utc)):
        raise OrchdError(
            ErrorCode.E007,
            f"waiver_expired: {waiver_id!r} 已过期（expires_at={w.expires_at}），请续期或重新申请",
            [{"waiver_id": waiver_id, "expires_at": w.expires_at}],
        )
    if w.kind != kind:
        raise OrchdError(
            ErrorCode.E007,
            f"waiver_kind_mismatch: {waiver_id!r} 属于 {w.kind!r}，本通道要求 {kind!r}",
            [{"waiver_id": waiver_id, "expected": kind, "actual": w.kind}],
        )
    if (code_digest is not None and w.code_digest is not None
            and w.code_digest != code_digest):
        raise OrchdError(
            ErrorCode.E007,
            f"waiver_code_digest_mismatch: {waiver_id!r} 绑定 {w.code_digest!r}，"
            f"当前 code_digest={code_digest!r}；请重新申请",
            [{"waiver_id": waiver_id, "expected": code_digest,
              "actual": w.code_digest}],
        )
    if scope is not None and w.scope is not None and w.scope != scope:
        raise OrchdError(
            ErrorCode.E007,
            f"waiver_scope_mismatch: {waiver_id!r} 绑定 {w.scope!r}，"
            f"本次范围 {scope!r}",
            [{"waiver_id": waiver_id, "expected": scope, "actual": w.scope}],
        )
    return w


def waiver_requests_from_report(report: Any) -> list[dict[str, Any]]:
    """从 gate/census 报告提取 waiver 请求明细（task-runtime-cli-contracts AC2）。

    报告顶层 ``requires_waiver`` / ``new_over`` 任一存在即取（``requires_waiver``
    优先）；两键皆无 → ``OrchdError(E007)`` 结构化错误（「无报告字段」口径）。

    支持两种条目形态：

    - **字符串**（census ``baseline_delta`` 的 ``new_over``）：
      ``"new-over files:<path> <new> > <old>"`` →
      ``{"target": <path>, "new": <new>, "old": <old>}``；
    - **dict**（verify 预算等结构化条目）：取 ``target`` / ``old`` / ``new``
      字段（缺失字段按结构化错误点名）。

    Returns:
        ``[{"target", "old", "new", "raw"}...]``（raw 保留原文供审计）。
    """
    if not isinstance(report, Mapping):
        raise OrchdError(
            ErrorCode.E007,
            "waiver_report_invalid: 报告必须是 JSON 对象（含 requires_waiver/new_over）",
            [{"field": "report", "actual": type(report).__name__}],
        )
    entries: Any = report.get("requires_waiver")
    if entries is None:
        entries = report.get("new_over")
    if entries is None:
        raise OrchdError(
            ErrorCode.E007,
            "waiver_report_missing_fields: 报告缺 requires_waiver / new_over 字段，"
            "无法自动填 target/old/new",
            [{"fields": ["requires_waiver", "new_over"]}],
        )
    if not isinstance(entries, (list, tuple)):
        raise OrchdError(
            ErrorCode.E007,
            "waiver_report_invalid: requires_waiver 必须是列表",
            [{"field": "requires_waiver", "actual": type(entries).__name__}],
        )
    requests: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if isinstance(entry, str):
            match = _REPORT_ENTRY_RE.match(entry.strip())
            if match is None:
                raise OrchdError(
                    ErrorCode.E007,
                    f"waiver_report_entry_invalid: 第 {index} 条无法解析"
                    "（期望 'new-over files:<path> <new> > <old>'）",
                    [{"index": index, "raw": entry}],
                )
            requests.append({
                "target": match.group("target"),
                "new": int(match.group("new")),
                "old": int(match.group("old")),
                "raw": entry,
            })
            continue
        if isinstance(entry, Mapping):
            missing = [k for k in ("target", "old", "new") if entry.get(k) is None]
            if missing:
                raise OrchdError(
                    ErrorCode.E007,
                    f"waiver_report_entry_invalid: 第 {index} 条缺字段 {missing}",
                    [{"index": index, "missing": missing}],
                )
            requests.append({
                "target": str(entry["target"]),
                "old": entry["old"],
                "new": entry["new"],
                "raw": entry,
            })
            continue
        raise OrchdError(
            ErrorCode.E007,
            f"waiver_report_entry_invalid: 第 {index} 条类型不支持"
            "（期望字符串或对象）",
            [{"index": index, "actual": type(entry).__name__}],
        )
    return requests


#: census ``new_over`` 条目形态：``new-over files:<path> <new> > <old>``。
_REPORT_ENTRY_RE = re.compile(
    r"^new-over files:(?P<target>\S+)\s+(?P<new>\d+)\s+>\s+(?P<old>\d+)$")
