"""过度降级放行（``--allow-degraded``）域：精确点名、仅 failed、留痕审计（D2 / AC5）。

本域只做「把一条 ``failed`` 降级改标为 ``overridden`` 并留审计条目」这一件事，
判据三条（缺一即退回 fail-closed）：

1. **精确 guard 名**：拒绝通配（``*`` / 前缀 / 正则形态）——「只放行这一次的
   这一个门禁」是本能力的全部意义；通配等于又造一个静默口。
2. **仅 ``failed``**：``not_applicable``（环境确实不适用、本就放行）无可放行性，
   点名它只会掩盖「点错了门禁」。
3. **留痕**：原条目保留 ``original`` 快照，``degraded_guards`` 另追加一条审计条目。

单进程单命令语义：``done`` 进入守卫链前 :func:`set_active_degraded_overrides`，
退出（finally）清空；只影响 fail-closed 分支的「拦不拦」，不改降级留痕本身。
"""

from __future__ import annotations

from typing import Any

from orchd.errors import ErrorCode, OrchdError

#: 门禁降级状态取值（写进 degraded_guards 供命令响应携带）
GUARD_STATUS_FAILED = "failed"

#: ``failed`` 被显式放行后的状态取值（写进 degraded_guards，D2 / AC5）。
GUARD_STATUS_OVERRIDDEN = "overridden"

#: 本命令作用域内被 ``--allow-degraded`` 精确点名的门禁名集合。
_ACTIVE_DEGRADED_OVERRIDES: set[str] = set()


def set_active_degraded_overrides(names: Any) -> None:
    """设置本次命令生效的 ``--allow-degraded`` 名单（精确名，去空）。"""
    _ACTIVE_DEGRADED_OVERRIDES.clear()
    for name in names or ():
        token = str(name).strip()
        if token:
            _ACTIVE_DEGRADED_OVERRIDES.add(token)


def active_degraded_overrides() -> set[str]:
    """当前生效的 ``--allow-degraded`` 名单（审计/测试读取用）。"""
    return set(_ACTIVE_DEGRADED_OVERRIDES)


def validate_degraded_override_names(names: Any) -> None:
    """校验 ``--allow-degraded`` 名单只含精确 guard 名（D2 / AC5）。

    Raises:
        OrchdError: E007 ``degraded_override_invalid_name``。
    """
    tokens = [str(name).strip() for name in (names or ()) if str(name).strip()]
    bad = [t for t in tokens if any(ch in t for ch in "*?[]()|\\") or "/" in t]
    if bad:
        raise OrchdError(
            ErrorCode.E007,
            "degraded_override_invalid_name: --allow-degraded 只接受精确 guard 名",
            [{
                "invalid_names": bad,
                "hint": "逐一写出门禁名（如 review_declared_diff），不支持通配/前缀匹配",
            }],
        )


def split_degraded_overrides(
    names: Any, degraded: list[dict[str, Any]] | None,
) -> tuple[list[str], list[str]]:
    """把名单投影到本次降级记录：``(已匹配的 failed 门禁, 未匹配/非 failed)``。"""
    failed = {
        str(entry.get("guard"))
        for entry in (degraded or [])
        if isinstance(entry, dict)
        and entry.get("status") in (GUARD_STATUS_FAILED, GUARD_STATUS_OVERRIDDEN)
    }
    requested = [str(name).strip() for name in (names or ()) if str(name).strip()]
    return [name for name in requested if name in failed], [
        name for name in requested if name not in failed]


def record_degraded_override(
    degraded: list[dict[str, Any]] | None,
    *,
    guard_name: str,
    entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把一条 ``failed`` 降级改标为 ``overridden`` 并返回审计条目（D2 / AC5）。"""
    audit: dict[str, Any] = {
        "guard": guard_name,
        "status": GUARD_STATUS_OVERRIDDEN,
        "code": ErrorCode.E030.name,
        "severity": "warning",
        "reason": "agent 以 --allow-degraded 精确点名放行 failed 门禁（DEGRADED_OVERRIDE）",
        "original": {
            key: (entry or {}).get(key)
            for key in ("status", "reason", "error", "context")
            if (entry or {}).get(key) is not None
        },
    }
    if entry is not None:
        entry["status"] = GUARD_STATUS_OVERRIDDEN
        entry["overridden"] = True
        entry["original"] = dict(audit["original"])
    if degraded is not None:
        degraded.append(audit)
    return audit
