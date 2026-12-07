"""引擎所有权字段表（注册期唯一判据）。

背景：这些字段原先只在 ``orchd/draft/payloads.py`` 的 intent 编译期被拦截，
``amend --register`` 不查，导致提案可自报 ``design_tier_effective: L1`` 绕过
分级门禁。intent 通道删除后，封锁下沉到注册核心，本模块是唯一字段面。

两张表的分工：

- ``ENGINE_OWNED_REJECT``：分级与降级例外，只能由引擎按写集计算或走
  ``design exception`` 通道写入；提案携带即 E007。
- ``ENGINE_OWNED_ALLOW``：设计归属字段，允许作者声明，由注册门禁校验。
"""

from __future__ import annotations

from typing import Any, Mapping

#: 提案不得携带（引擎计算 / 专门通道写入）。
ENGINE_OWNED_REJECT: tuple[str, ...] = (
    "design_tier",
    "design_tier_computed",
    "design_tier_effective",
    "design_exception",
)

#: 提案可以携带，但由注册门禁校验其合法性的设计归属字段。
ENGINE_OWNED_ALLOW: tuple[str, ...] = (
    "design_id",
    "design_refs",
    "design_note",
)

#: 兼容别名：旧 intent 编译期的「只读字段」面 = 拒绝 + 放行。
ENGINE_READONLY_FIELDS: tuple[str, ...] = ENGINE_OWNED_REJECT + ENGINE_OWNED_ALLOW


def rejected_engine_fields(proposal: Mapping[str, Any]) -> list[str]:
    """返回提案里出现的引擎拒绝字段（按表顺序，去重）。"""
    return [field for field in ENGINE_OWNED_REJECT if field in proposal]
