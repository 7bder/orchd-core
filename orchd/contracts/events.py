"""事件契约表（W2-①）。每类事件的字段契约（required/optional/版本）。

已接入：`orchd/ledger.py` 经 `normalize_event` / `validate_event` 做 append 门禁，
`TRANSITION_TABLE` / `REVIEW_SUBMITTED_TARGETS` 驱动 `_apply_event` 与文档生成。
字段清单取自各事件构造点（claim/done/review/split/control）实际写入项；
``_apply_event`` 实际读取项均为 required 或带缺省的 optional。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

EVENT_VERSION = 1

# T7：8 类事件类型名单一真源（CONTRACTS / TRANSITION_TABLE 的键均由此派生；
# Wave2 再把各事件构造点的字面量替换为本模块常量）。
EVENT_CLAIMED = "CLAIMED"
EVENT_DONE = "DONE"
EVENT_REVIEW_READY = "REVIEW_READY"
EVENT_REVIEW_CLAIMED = "REVIEW_CLAIMED"
EVENT_REVIEW_SUBMITTED = "REVIEW_SUBMITTED"
EVENT_FORCE_STATUS = "FORCE_STATUS"
# task-control-plane-compensate：力控纠正事件——把某条 FORCE_STATUS 的状态改写
# 纠正回其前一状态（留痕但不删除力控事件，审计可追溯）。RETRACT 仍不能直接撤回
# FORCE_STATUS（见 control.retract），纠正只能走本事件。
EVENT_FORCE_STATUS_CORRECTION = "FORCE_STATUS_CORRECTION"
EVENT_RETRACT = "RETRACT"
EVENT_AMEND = "AMEND"
# task-rework-transaction：审查驳回后的返工事务。与 REVIEW_SUBMITTED 的
# CHANGES_REQUESTED 不同，本事件同时开放「声明修改窗口」并记录审查锚点；
# 它不会重置 attempt_count（返工不是人工复活）。
EVENT_DECLARATION_REWORK = "DECLARATION_REWORK"
#: retract --task 可定位的任务级事件类型（task-design-amend-single-source AC3
#: 单一真源：argparse choices 与错误 details 的 allowed_event_types 同源）。
RETRACTABLE_TASK_EVENT_TYPES = (
    EVENT_CLAIMED,
    EVENT_DONE,
    EVENT_REVIEW_CLAIMED,
    EVENT_REVIEW_SUBMITTED,
    EVENT_REVIEW_READY,
    EVENT_AMEND,
)

# task-waiver-ledger：放宽动作审批账（force-raise / verify 预算扩展等）。
# WAIVER_GRANTED / WAIVER_REVOKED 为系统级事件（task_id 留空，replay 跳过），
# 只留痕于账本、不驱动任何任务状态机，由 orchd/policy/waivers.py 派生出有效账。


EVENT_WAIVER_GRANTED = "WAIVER_GRANTED"
EVENT_WAIVER_REVOKED = "WAIVER_REVOKED"

# task-scope-failure-taxonomy AC5（D2）：``done --allow-degraded=<guard>`` 越过
# failed 门禁的审计事件。**非状态事件**：不驱动任何任务状态机（replay 不据此
# 改状态），只留痕「哪一次 done、越过了哪个门禁、原失败原因是什么」。
EVENT_DEGRADED_OVERRIDE = "DEGRADED_OVERRIDE"

# T1：任务状态名（六态）的**唯一字面量来源**。生产消费方一律引用这些常量；
# 下方 TASK_STATUSES / TERMINAL_STATUSES / FORCE_TARGET_STATUSES 均由此派生，
# **禁止另立第二份状态字面量**。常量值逐字等于账本 / schema 的既有状态名。
STATUS_PENDING = "pending"
STATUS_CLAIMED = "claimed"
STATUS_DONE = "done"
STATUS_IN_REVIEW = "in_review"
STATUS_COMPLETED = "completed"
STATUS_CANCELLED = "cancelled"

BASE_REQUIRED = frozenset({
    "v",
    "event_id",
    "timestamp",
    "task_id",
    "agent_id",
    "type",
})

BASE_OPTIONAL = frozenset({
    # session_id：会话身份引入后的事件才携带；史前事件缺失属合法 v1 形态
    #（2026-09 全账本扫描实证：除 session_id 外无其他缺口）。
    "session_id",
    # 复合身份 provenance（task-identity-composite-derive，design §3.2）：
    # 只在 CLAIMED / DONE / REVIEW_* 事件追加；缺失即旧事件，读取侧按
    # workspace 解释、legacy_token_fingerprint 缺失回退 agent_id。
    "identity_source",
    "identity_scope",
    "legacy_token_fingerprint",
})

CONTRACTS: dict[str, dict[str, Any]] = {
    EVENT_CLAIMED: {
        "version": 1,
        "required": frozenset(),
        "optional": frozenset({"role", "files_claimed"}),
    },
    EVENT_DONE: {
        "version": 1,
        "required": frozenset(),
        "optional": frozenset({
            "changes_description", "attempt_count", "concerns", "verify",
            "claim_event_id",
        }),
    },
    EVENT_REVIEW_READY: {
        "version": 1,
        "required": frozenset(),
        "optional": frozenset({"review_type", "attempt_id"}),
    },
    EVENT_REVIEW_CLAIMED: {
        "version": 1,
        "required": frozenset(),
        "optional": frozenset({
            "baseline_sha", "is_self_review", "review_type",
            "attempt_id", "review_ready_event_id",
        }),
    },
    EVENT_REVIEW_SUBMITTED: {
        "version": 1,
        "required": frozenset({"verdict"}),
        "optional": frozenset({
            "review_type", "is_self_review", "merge_warning",
            "comments", "rework_scope", "merge_pending", "review_points",
            "attempt_id", "review_ready_event_id", "review_claim_event_id",
            "baseline_sha", "reviewed_sha",
        }),
    },
    EVENT_FORCE_STATUS: {
        "version": 1,
        "required": frozenset(),
        "optional": frozenset({
            "target_status", "reason", "assignee", "evidence_sha",
            "test_data", "superseded_by",
            # task-control-plane-compensate：控制面事务化——previous_state 供
            # FORCE_STATUS_CORRECTION 精确还原；cascade_event_ids 记录同锁内级联
            # 撤回的 open CLAIMED / REVIEW_CLAIMED 事件（审计可断言）。
            "previous_state", "cascade_event_ids",
        }),
    },
    EVENT_FORCE_STATUS_CORRECTION: {
        "version": 1,
        "required": frozenset({"correction_of", "reason"}),
        "optional": frozenset({"previous_status", "restored_state"}),
    },
    EVENT_RETRACT: {
        "version": 1,
        "required": frozenset({"target_event_id"}),
        "optional": frozenset({"reason", "disposition"}),
    },
    EVENT_AMEND: {
        "version": 1,
        "required": frozenset(),
        "optional": frozenset({"reason", "fields", "rationale", "hint"}),
    },
    EVENT_DECLARATION_REWORK: {
        "version": 1,
        "required": frozenset({"target_status"}),
        "optional": frozenset({
            "previous_status", "reason", "review_anchor", "review_points",
            "declarations", "operator_fingerprint", "implementer_agent_id",
            "implementer_session_id", "attempt_count", "review_type",
            "verdict", "comments",
        }),
    },
    # task-waiver-ledger：放宽审批账。所有字段放 optional 以兼容未来新增 kind，
    # 但 grant 的语义必需项（kind/target/old/new/reason/approver）由
    # orchd/policy/waivers.py 的 grant() 在事件构造前校验。
    EVENT_WAIVER_GRANTED: {
        "version": 1,
        "required": frozenset({"waiver_id", "kind"}),
        "optional": frozenset({
            "target", "old", "new", "reason", "approver",
            "expires_at", "evidence",
        }),
    },
    EVENT_WAIVER_REVOKED: {
        "version": 1,
        "required": frozenset({"waiver_id"}),
        "optional": frozenset({"reason"}),
    },
    # D2 / AC5：越权放行审计（非状态事件；task_id 有值但不驱动状态跃迁）。
    EVENT_DEGRADED_OVERRIDE: {
        "version": 1,
        "required": frozenset({"guard"}),
        "optional": frozenset({
            "guard_status", "reason", "error", "context", "command",
            "allowed_by", "evidence",
        }),
    },
}


def normalize_event(event: dict[str, Any]) -> dict[str, Any]:
    """v1 兼容归一化：只补文档化缺省，不改已存语义，不重写账本。

    - 缺 ``v`` → 1（make_event 历史版本恒为 1）。
    - REVIEW_CLAIMED / REVIEW_SUBMITTED 缺 ``is_self_review`` → False
     （v4 口径：缺失视为非自审，``_apply_event`` 同语义）。
    - 缺 ``event_id`` / ``timestamp`` → 补占位值（测试手写 legacy 事件与
      史前形态；仅用于校验，落盘仍用生产者原字典，不伪造身份）。
    """
    normalized = dict(event)
    normalized.setdefault("v", EVENT_VERSION)
    normalized.setdefault("event_id", f"evt-normalized-{uuid.uuid4().hex[:12]}")
    normalized.setdefault(
        "timestamp", datetime.now(timezone.utc).isoformat(timespec="microseconds")
    )
    if normalized.get("type") in (EVENT_REVIEW_CLAIMED, EVENT_REVIEW_SUBMITTED):
        normalized.setdefault("is_self_review", False)
    return normalized


# 状态转移表（W2-③）。同一张表驱动三处，禁止分叉：
# 1. ``ledger._event_target_status`` 的目标推导；
# 2. ``ledger.validate_transition`` 的来源校验（经下方派生别名）；
# 3. ``docs/_generated/statemachine.md`` 的生成。
#
# ``target`` 为 None = 条件分支（REVIEW_SUBMITTED 看 verdict）或
# 无状态变更（REVIEW_CLAIMED / FORCE_STATUS 自行处理 / RETRACT / AMEND）。
TRANSITION_TABLE: dict[str, dict[str, Any]] = {
    EVENT_CLAIMED: {
        "allowed_from": frozenset({STATUS_PENDING}),
        "target": STATUS_CLAIMED,
        "gated": True,
    },
    EVENT_DONE: {
        "allowed_from": frozenset({STATUS_CLAIMED}),
        "target": STATUS_DONE,
        "gated": True,
    },
    EVENT_REVIEW_READY: {
        "allowed_from": frozenset({STATUS_DONE, STATUS_IN_REVIEW}),
        "target": STATUS_IN_REVIEW,
        "gated": True,
    },
    EVENT_REVIEW_CLAIMED: {
        "allowed_from": frozenset(),
        "target": None,
        "gated": False,
    },
    EVENT_REVIEW_SUBMITTED: {
        "allowed_from": frozenset({STATUS_IN_REVIEW}),
        "target": None,
        "gated": True,
    },
    EVENT_FORCE_STATUS: {
        "allowed_from": frozenset(),
        "target": None,
        "gated": False,
    },
    EVENT_FORCE_STATUS_CORRECTION: {
        "allowed_from": frozenset(),
        "target": None,
        "gated": False,
    },
    EVENT_RETRACT: {
        "allowed_from": frozenset(),
        "target": None,
        "gated": False,
    },
    EVENT_AMEND: {
        "allowed_from": frozenset(),
        "target": None,
        "gated": False,
    },
    EVENT_DECLARATION_REWORK: {
        # 同一事务内可先落 REVIEW_SUBMITTED(CHANGES_REQUESTED)（已回 pending），
        # 再落本事件；rework_transaction 仍只接受事务起点为 in_review。
        "allowed_from": frozenset({STATUS_IN_REVIEW, STATUS_PENDING}),
        "target": STATUS_PENDING,
        "gated": True,
    },
    EVENT_WAIVER_GRANTED: {
        "allowed_from": frozenset(),
        "target": None,
        "gated": False,
    },
    EVENT_WAIVER_REVOKED: {
        "allowed_from": frozenset(),
        "target": None,
        "gated": False,
    },
    # D2 / AC5：越权放行只是审计留痕（不推进状态），故 ungated / target=None。
    EVENT_DEGRADED_OVERRIDE: {
        "allowed_from": frozenset(),
        "target": None,
        "gated": False,
    },
}

# T7：事件类型全集（与 CONTRACTS / TRANSITION_TABLE 键集同源，测试对拍锁定）
EVENT_TYPES = frozenset(CONTRACTS)

# REVIEW_SUBMITTED verdict 分支映射（目标状态的条件部分；
# CHANGES_REQUESTED 不看 review_type，一律 pending）。
REVIEW_SUBMITTED_TARGETS = {
    ("APPROVED", "code"): STATUS_COMPLETED,
    ("APPROVED", None): STATUS_COMPLETED,
    ("APPROVED", "spec"): STATUS_IN_REVIEW,
}

# 任务状态词表（六态）——派生层的**单一真源**：``ledger._apply_event`` 的
# FORCE_STATUS 分支只接受这六个值，白矩阵外的字符串不得静默写进运行态。
# 集合元素由上方 STATUS_* 常量派生，不写字面量。
TASK_STATUSES = frozenset({
    STATUS_PENDING,
    STATUS_CLAIMED,
    STATUS_DONE,
    STATUS_IN_REVIEW,
    STATUS_COMPLETED,
    STATUS_CANCELLED,
})

# 终态词表（completed / cancelled）——**单一真源**：原散落多处硬编码
# （init / workflow / guidance / doctor / ideas / scripts.check_release_ready），
# task-terminal-single-source 逐批收敛到此处。终态 = 不再入池、不再变更的状态
# （amend 对终态拒绝；``--revise-terminal`` 仅放行纯文本字段）。
TERMINAL_STATUSES = frozenset({STATUS_COMPLETED, STATUS_CANCELLED})

# ``status --wait`` 单次调用的默认等待上限（秒）。取值覆盖一次常态审查轮次
# （2–4 分钟），同时低于宿主默认工具超时；显式 ``--timeout`` 可覆盖。
# CLI 默认值与引导文案共用本常量，避免「文档说 180、代码等 120」的双口径。
STATUS_WAIT_TIMEOUT_S = 180.0

# 人工 force-status 的合法目标（``onboard.control._FORCE_TARGETS`` 白名单）——
# TASK_STATUSES 的真子集：done / in_review 由正常事件流（DONE / REVIEW_READY）
# 驱动，不开放给人工强制跳转。
# **两份枚举不可合并**：引擎内部路径只受 TASK_STATUSES 约束，不受人工白名单约束
# ——``review.py:1232`` 的终审残留回退就写 ``target_status="in_review"``（绕开 CLI
# 的 _FORCE_TARGETS，直接经 make_event 落账）。派生层若按人工四态校验，会把这个
# 引擎自写事件静默吞掉（task-sync-inbound-force-gate 实现期全量回归实测到）。
# 共用点：onboard.control（人工写路径白名单）/ ledger replay（派生态守卫）/
# ledger_sync 入站整类拒收（见 ``_INBOUND_LOCAL_ONLY_TYPES``）。
FORCE_TARGET_STATUSES = frozenset({
    STATUS_PENDING,
    STATUS_CLAIMED,
    STATUS_COMPLETED,
    STATUS_CANCELLED,
})


def validate_event(event: dict[str, Any]) -> list[str]:
    """fail-closed 契约校验：返回违规描述列表，空即通过。

    字段类型判据委托 :mod:`orchd.contracts.event_schema`（D2 单表真源）；
    本函数只额外补事件类型契约的 required 字段检查。
    """
    from orchd.contracts.event_schema import field_problem

    errors: list[str] = []
    schema_problem = field_problem(event)
    if schema_problem is not None:
        errors.append(schema_problem)
    etype = event.get("type")
    contract = CONTRACTS.get(etype) if isinstance(etype, str) else None
    if contract is None:
        return [f"unknown event type: {etype!r}"]
    for field in sorted(BASE_REQUIRED | contract["required"]):
        if field not in event:
            errors.append(f"{etype} missing required field: {field}")
    if not isinstance(event.get("v"), int):
        errors.append(f"{etype} field 'v' must be int")
    return errors
