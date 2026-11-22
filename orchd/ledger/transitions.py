"""任务状态跃迁的唯一真源（task-rework-transaction）。

历史遗留的三份局部矩阵——``onboard.control`` 的 ``_ALLOWED_FROM``、amend 的
状态白名单、claim 的「按当前状态猜角色」——在 in_review 返工时互相叠加，
形成无合法出口的死角。本模块把可复用的跃迁事实收敛到一处：

* :data:`FORCE_STATUS_ALLOWED_FROM` / :data:`FORCE_ESCAPE_HATCHES`：力控矩阵；
* :func:`amend_field_policy` / :func:`surface_refresh_statuses`：amend 矩阵；
* :func:`claim_roles_for_status` / :func:`resolve_claim_role`：claim 角色；
* :func:`rework_target_status`：返工事务的唯一目标状态。

消费方不得再复制这些表；契约测试会扫描仓内的第二份字面白矩阵。
"""

from __future__ import annotations

from typing import Iterable

from orchd.contracts.events import (
    STATUS_CLAIMED,
    STATUS_COMPLETED,
    STATUS_CANCELLED,
    STATUS_DONE,
    STATUS_IN_REVIEW,
    STATUS_PENDING,
)

# ---------------------------------------------------------------------------
# force-status
# ---------------------------------------------------------------------------

#: 目标状态 -> 允许的来源状态。仅 ``force_status`` 消费；普通事件仍走
#: ``contracts.events.TRANSITION_TABLE``。
FORCE_STATUS_ALLOWED_FROM: dict[str, frozenset[str]] = {
    STATUS_PENDING: frozenset({
        STATUS_CLAIMED, STATUS_DONE, STATUS_IN_REVIEW,
    }),
    STATUS_CLAIMED: frozenset({STATUS_PENDING}),
    STATUS_COMPLETED: frozenset({STATUS_IN_REVIEW}),
    STATUS_CANCELLED: frozenset({
        STATUS_PENDING, STATUS_CLAIMED, STATUS_DONE, STATUS_IN_REVIEW,
    }),
}

#: 只有显式 ``--force`` 才放行的额外边（普通力控仍受上表限制）。
FORCE_ESCAPE_HATCHES: frozenset[tuple[str, str]] = frozenset({
    (STATUS_COMPLETED, STATUS_CLAIMED),
    (STATUS_PENDING, STATUS_CANCELLED),
})


def force_status_allowed_from() -> dict[str, frozenset[str]]:
    """返回力控矩阵副本，供调用方组装错误提示。"""

    return {target: frozenset(sources)
            for target, sources in FORCE_STATUS_ALLOWED_FROM.items()}


def force_status_allows(target: str, current: str) -> bool:
    return current in FORCE_STATUS_ALLOWED_FROM.get(target, frozenset())


def force_status_escape_allowed(target: str, current: str) -> bool:
    return (target, current) in FORCE_ESCAPE_HATCHES


# ---------------------------------------------------------------------------
# amend
# ---------------------------------------------------------------------------

#: 只在 pending 可改的结构性字段（名称/简述/依赖/验收标准）。
AMEND_STRUCTURAL_FIELDS: frozenset[str] = frozenset({
    "name", "brief", "depends_on", "acceptance_criteria",
})

#: claimed 态允许的补丁字段（与 amend_patch_fields 的既有语义一致）。
AMEND_CLAIMED_FIELDS: frozenset[str] = frozenset({
    "files_to_edit", "exempt_files", "verify_command", "reviewers",
    "files_to_read", "verify_timeout",
})

#: surface_refresh 只在未进入审查前可用。
SURFACE_REFRESH_STATUSES: frozenset[str] = frozenset({
    STATUS_PENDING, STATUS_CLAIMED,
})


def amend_field_policy(status: str) -> frozenset[str]:
    """返回该状态下可直接 amend 的字段集合（空集表示需专用入口）。"""

    if status == STATUS_PENDING:
        return AMEND_STRUCTURAL_FIELDS | AMEND_CLAIMED_FIELDS
    if status == STATUS_CLAIMED:
        return AMEND_CLAIMED_FIELDS
    # in_review / completed 的文本修订必须走 --revise-terminal 专用入口，
    # 不进入本白名单（否则会打穿终态保护）。
    return frozenset()


def amend_status_allows(status: str, fields: Iterable[str]) -> bool:
    allowed = amend_field_policy(status)
    return set(fields) <= allowed


def surface_refresh_statuses() -> frozenset[str]:
    return SURFACE_REFRESH_STATUSES


# ---------------------------------------------------------------------------
# claim
# ---------------------------------------------------------------------------

CLAIM_ROLE_IMPLEMENTER = "implementer"
CLAIM_ROLE_REVIEWER = "reviewer"

_CLAIM_ROLES_BY_STATUS: dict[str, tuple[str, ...]] = {
    STATUS_PENDING: (CLAIM_ROLE_IMPLEMENTER,),
    STATUS_IN_REVIEW: (CLAIM_ROLE_REVIEWER,),
}


def claim_roles_for_status(status: str) -> tuple[str, ...]:
    """该状态下合法的 claim 角色；多角色时必须由 ``--as`` 显式选择。"""

    return _CLAIM_ROLES_BY_STATUS.get(status, ())


def normalize_claim_role(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("impl", "implementer"):
        return CLAIM_ROLE_IMPLEMENTER
    if text == CLAIM_ROLE_REVIEWER:
        return CLAIM_ROLE_REVIEWER
    return None


def resolve_claim_role(status: str, explicit: str | None = None) -> tuple[str | None, str | None]:
    """解析角色。

    返回 ``(role, error)``：``error`` 非空表示必须让调用方给出明确选择。
    单角色状态在未显式传 ``--as`` 时直接派生；不允许再按状态静默把实现者
    当成审查者。
    """

    normalized = normalize_claim_role(explicit)
    roles = claim_roles_for_status(status)
    if normalized is not None:
        if normalized not in roles:
            return None, (
                f"状态 {status!r} 不允许以 {normalized} 身份认领"
                f"（可选：{', '.join(roles) or '无'}）"
            )
        return normalized, None
    if len(roles) == 1:
        return roles[0], None
    if not roles:
        return None, f"状态 {status!r} 当前不可认领"
    return None, (
        f"状态 {status!r} 存在多个认领角色（{', '.join(roles)}），"
        "请用 --as impl|reviewer 明确指定"
    )


# ---------------------------------------------------------------------------
# rework
# ---------------------------------------------------------------------------


def rework_target_status(current: str) -> str:
    """返工回退的唯一目标状态；in_review 是唯一入口。"""

    if current != STATUS_IN_REVIEW:
        raise ValueError(f"rework 只接受 in_review，当前为 {current!r}")
    return STATUS_PENDING
