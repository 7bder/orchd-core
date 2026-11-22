"""事件字段 schema 单一真源（D2）。

写侧（``contracts.events.validate_event``）与 doctor 侧
（``doctor.checks_runtime``）共用本模块的类型表，禁止各自保留副本。

只判字段形态，不判事件类型取值（未知类型仍保守放行，避免阻塞未来扩展）。
"""
from __future__ import annotations

from typing import Any

# 必填字段：缺失或类型错误都算违规。
REQUIRED_FIELDS: tuple[tuple[str, type], ...] = (
    ("event_id", str),
    ("type", str),
    ("timestamp", str),
)

# 可选字段：存在时必须是声明类型（防 hand-written / 旧版本字段漂移）。
OPTIONAL_FIELDS: tuple[tuple[str, type], ...] = (
    ("task_id", str),
    ("agent_id", str),
    ("verdict", str),
    ("review_type", str),
    ("is_self_review", bool),
    ("rework_scope", str),
)

_FIELD_TYPES: dict[str, type] = {
    **{name: typ for name, typ in REQUIRED_FIELDS},
    **{name: typ for name, typ in OPTIONAL_FIELDS},
}


def expected_type(field: str) -> type | None:
    """返回字段声明类型；未登记字段返回 None（未知字段不判）。"""
    return _FIELD_TYPES.get(field)


def field_problem(event: Any) -> str | None:
    """单事件字段级校验；返回首条问题描述，全部合法返回 None。

    与 doctor 既有口径逐字一致：必填字段必须存在、类型正确且非空串；
    可选字段存在时类型正确。非 dict 直接判违规。
    """
    if not isinstance(event, dict):
        return f"事件不是 JSON 对象（{type(event).__name__}）"
    for field, ftype in REQUIRED_FIELDS:
        value = event.get(field)
        if not isinstance(value, ftype) or not str(value).strip():
            return f"缺少/类型错误必填字段 {field}={value!r}"
    for field, ftype in OPTIONAL_FIELDS:
        if field in event and not isinstance(event[field], ftype):
            return f"可选字段 {field} 类型错误（{event[field]!r}）"
    return None


def field_violations(event: Any) -> list[dict[str, Any]]:
    """结构化违规清单（修复通道用）：每项含 field / expected / actual。"""
    if not isinstance(event, dict):
        return [{"field": "<event>", "expected": "dict", "actual": type(event).__name__}]
    out: list[dict[str, Any]] = []
    for field, ftype in REQUIRED_FIELDS:
        value = event.get(field)
        if not isinstance(value, ftype) or not str(value).strip():
            out.append({
                "field": field,
                "expected": ftype.__name__,
                "actual": type(value).__name__,
                "required": True,
            })
    for field, ftype in OPTIONAL_FIELDS:
        if field in event and not isinstance(event[field], ftype):
            out.append({
                "field": field,
                "expected": ftype.__name__,
                "actual": type(event[field]).__name__,
                "required": False,
            })
    return out
