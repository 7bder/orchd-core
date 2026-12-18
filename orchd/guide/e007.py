"""E007 原因分档恢复文案（task-engine-defect-fix-unified-u8）：数据 + 纯文案构造，
由 ``errors.attach_error_guidance`` 按 ``details.reason`` 消费；上限 120 行。
"""

from __future__ import annotations

from typing import Any

from .digest import _ENTRY_CMD


E007_REASON_GUIDANCE: dict[str, dict[str, Any]] = {
    "register_proposal_missing_fields": {
        "recovery": (
            "注册提案缺 schema 必填字段（details.missing）：按 schema/v3/_master.schema.json "
            "的 tasks[].required 补齐后重试——唯一入口 amend --register <proposal.json> "
            "--confirm-token <token>；带 default 的字段由注册自动补齐"
        ),
        "command": f"{_ENTRY_CMD} amend --register <proposal.json> --confirm-token <token>",
    },
    "register_proposal_dup_id": {
        "recovery": (
            "同 id 任务已存在且语义不一致：先看 details.diff_fields；确需改既有卡用 "
            "amend --task <task-id> 并带至少一个补丁字段；否则让同 id 定义与既有任务"
            "一致后重放（语义等价按幂等 no-op 处理）"
        ),
        "command": f"{_ENTRY_CMD} status <task-id>", "exit_type": "manual-action",
    },
    "from_intent_retired": {
        "recovery": (
            "intent 通道已删除：写提案 .orchd/proposals/<id>.json（5 语义字段，id 可省）→ "
            "draft check --proposal 取 confirm_token → amend --register 带令牌"
        ),
    },
    "register_confirmation_missing": {
        "recovery": (
            "注册必须收到显式确认：先 draft check --proposal 取得 confirm_token，再原样"
            "传给 amend --register；令牌必须来自用户消息，沉默/未表态/推定同意不构成确认"
        ),
    },
    "register_confirmation_stale": {
        "recovery": (
            "提案字节在确认后被改动（或令牌抄错）：重新 draft check --proposal 取得新"
            " confirm_token，确认最新内容后再注册"
        ),
    },
    "engine_owned_field": {
        "recovery": (
            "提案携带引擎计算字段（details.fields）：删除 design_tier* 与 design_exception"
            "（分级由引擎按写集计算、降档走 design exception 通道）；note/refs 可保留"
        ),
    },
}


def stale_base_recovery(detail: dict[str, Any]) -> str:
    """stale_base 按站点分流：CAS 冲突直接重试；head-drift 须先同步 main。"""
    if detail.get("expected_head") is not None or detail.get("head_now") is not None:
        return (
            "stale_base(CAS)：主工作树已被并行推进，本次未写入任何内容——直接重试原命令"
            "即可（引擎持锁后重读基线并重放变更）"
        )
    return (
        "stale_base(head-drift)：main 已被并行推进（base 与本地 HEAD 分叉），本次未写入"
        "任何内容——先在主工作树把 main 同步到最新提交（等待/拉取并行 amend 落定）后再"
        "重试原命令；直接重试会再次撞同一漂移"
    )


def state_invalid_recovery(detail: dict[str, Any]) -> str | None:
    """状态不合法类 E007 的场景化恢复文案（代入 details 实际状态，不外漏占位符）。"""
    current = detail.get("current_status", detail.get("current"))
    target = detail.get("target_status", detail.get("target"))
    event = detail.get("event_type")
    allowed = detail.get("allowed_from")
    if current is None and target is None and not event:
        return None
    arrow = f" --{event}--> " if event else " → "
    allowed_text = f"，允许集合 {sorted(allowed)}" if allowed else ""
    return (
        f"任务状态不合法：当前 {current}{arrow}{target}{allowed_text}；用 status 查任务"
        "当前状态后按允许来源重试（注册类命令另需确认提案字段齐全、基线未陈旧）"
    )


def e007_guidance_override(detail: Any) -> dict[str, Any] | None:
    """单个 detail → guidance 覆盖（recovery/hint/command/exit_type）；不适用返回 None。"""
    if not isinstance(detail, dict):
        return None
    reason = detail.get("reason")
    entry = E007_REASON_GUIDANCE.get(reason) if isinstance(reason, str) else None
    if entry is not None:
        merged = {"command": f"{_ENTRY_CMD} draft check --proposal <proposal.json>",
                  "exit_type": "exec-command", "read": ("rules/intake.md",), **entry}
        return {**merged, "hint": merged["recovery"]}
    text: str | None
    read: tuple[str, ...]
    if reason == "stale_base":
        text, read = stale_base_recovery(detail), ("rules/git.md",)
    elif reason == "invalid_state" or reason in (None, "invalid_usage"):
        text = state_invalid_recovery(detail)
        if text is None:
            if reason != "invalid_state":
                return None
            # 状态机外的非法态（如 init 遇到非空账本）：detail 只有 message 时也要把
            # 具体原因带进 stderr，否则「按 details 的 reason 定位」成空话。
            text = (
                f"任务状态不合法（invalid_state）：{detail.get('message') or '状态不合法'}；"
                "用 status 查当前状态后重试"
            )
        read = ("rules/session.md",) if reason == "invalid_state" else ()
    else:
        return None
    out: dict[str, Any] = {
        "recovery": text, "hint": text,
        "command": f"{_ENTRY_CMD} status", "exit_type": "manual-action"}
    return {**out, "read": read} if read else out
