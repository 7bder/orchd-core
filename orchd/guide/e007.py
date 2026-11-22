"""E007 原因分档恢复文案（task-engine-defect-fix-unified-u8）。

本域只放数据与纯文案构造（无 IO、无 raise），由 ``errors.attach_error_guidance`` 按
``details.reason`` 消费；上限 120 行；read 以元组登记（手写 dict 会被门禁拒绝）。
"""

from __future__ import annotations

from typing import Any

from .digest import _ENTRY_CMD


#: reason → guidance 覆盖（recovery/command/exit_type/read）；未登记 reason 走状态不合法档。
E007_REASON_GUIDANCE: dict[str, dict[str, Any]] = {
    "register_proposal_missing_fields": {
        "recovery": (
            "注册提案缺 schema 必填字段（details.missing）：按 schema/_master.schema.json "
            "的 tasks[].required 补齐后重试——新任务默认走 amend --from-intent "
            "<intent.json>，遗留完整提案才走 --register；带 default 的字段由注册自动补齐"
        ),
        "command": f"{_ENTRY_CMD} amend --from-intent <intent.json>",
        "exit_type": "exec-command", "read": ("rules/intake.md",),
    },
    "register_proposal_dup_id": {
        "recovery": (
            "同 id 任务已存在（draft check 场景先换 name/显式 id）；确需改既有卡时用 "
            "amend --task <task-id> 并携带至少一个补丁字段（如 --files-to-edit <file>），"
            "否则让同 id 定义与既有任务一致后重放"
        ),
        "command": f"{_ENTRY_CMD} status <task-id>",
        "exit_type": "manual-action", "read": ("rules/intake.md",),
    },
    "apply_requires_from_intent": {
        "recovery": (
            "注册默认路径是 amend --from-intent <intent.json> --apply（--register 为遗留"
            "兜底通道）；--apply 只与该路径同用，--register 与 --task 补丁路径均恒写盘——"
            "补 --from-intent 即保留 --apply，否则去掉 --apply 后重试（--task <task-id> "
            "时保留 --task 及其补丁字段）"
        ),
        "command": f"{_ENTRY_CMD} amend --from-intent <intent.json> --apply",
        "exit_type": "exec-command", "read": ("rules/intake.md",),
    },
    "from_intent_blocked": {
        "recovery": (
            "intent 编译诊断含 block 项（details.codes）：按 diagnostics 修复后重跑同一"
            "命令，保留 --apply 才会写盘；去掉 --apply 仅预览（零写入）"
        ),
        "command": f"{_ENTRY_CMD} amend --from-intent <intent.json> --apply",
        "exit_type": "exec-command", "read": ("rules/intake.md",),
    },
}


def stale_base_recovery(detail: dict[str, Any]) -> str:
    """stale_base 按站点分流：CAS 冲突直接重试；head-drift 须先同步 main。"""
    if detail.get("expected_head") is not None or detail.get("head_now") is not None:
        return (
            "stale_base(CAS)：主工作树已被并行推进，本次未写入任何内容——直接重试原命令"
            "即可（引擎持锁后会重读基线并重放变更）"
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
        return {**entry, "hint": entry["recovery"]}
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
            # 具体原因带进 stderr，否则通用文案「按 details 的 reason 定位」外泄成空话。
            text = (
                f"任务状态不合法（invalid_state）：{detail.get('message') or '状态不合法'}；"
                "用 status 查当前状态后重试"
            )
        read = ("rules/session.md",) if reason == "invalid_state" else ()
    else:
        return None
    out: dict[str, Any] = {
        "recovery": text, "hint": text, "command": f"{_ENTRY_CMD} status",
        "exit_type": "manual-action",
    }
    return {**out, "read": read} if read else out
