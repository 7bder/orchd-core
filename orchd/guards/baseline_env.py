"""基线环境指纹（engine-red-noise-closeout C2 / 设计 §6、D3）。

自 :mod:`orchd.guards.baseline` 外置（控制内核行数，行为不变）：只负责 ``env``
四键的生成、可比性判定，以及「不可比 / 缺 env」两条审计结构；schema、路径、棘轮
与写盘仍留在基线内核。``hook_shell`` 复用 C1 resolver，``deps_digest`` 复用 deps 面
既有 ``ast_edge_digest``，不另造摘要口径。
"""

from __future__ import annotations

import platform as _platform
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

__all__ = (
    "ENV_COMPARE_KEYS",
    "ENV_KEYS",
    "diff_env_gate",
    "env_block",
    "env_fingerprint",
    "env_missing",
    "incomparable_env_keys",
    "is_degraded",
    "not_comparable_result",
    "rerecord_decision",
)

#: 基线环境指纹键（设计 §6 / D3）。
ENV_KEYS: tuple[str, ...] = ("platform", "python", "hook_shell", "deps_digest")
#: 可比性只看三键；``deps_digest`` 留作审计，不因依赖抖动挡住比较。
ENV_COMPARE_KEYS: tuple[str, ...] = ("platform", "python", "hook_shell")
_HOOK_SHELL_LABELS: dict[str, str] = {"git": "git-bash", "env": "system", "path": "system"}


def _hook_shell_label(source: str) -> str:
    return _HOOK_SHELL_LABELS.get(source, "missing")


def env_fingerprint(project_root: str | Path) -> dict[str, str]:
    """平台 / 解释器主次版本 / hook shell 档位 / 依赖面摘要。"""
    from orchd.subproc import resolve_hook_shell
    from orchd.surfaces_delta import ast_edge_digest

    _, source = resolve_hook_shell()
    version = ".".join(_platform.python_version().split(".")[:2])
    return {
        "platform": sys.platform,
        "python": version,
        "hook_shell": _hook_shell_label(source),
        "deps_digest": ast_edge_digest(project_root),
    }


def incomparable_env_keys(
    recorded: Mapping[str, Any], current: Mapping[str, Any]
) -> list[str]:
    """可比性判定：三键任一不一致即不可比（``deps_digest`` 只留审计）。"""
    return [key for key in ENV_COMPARE_KEYS if recorded.get(key) != current.get(key)]


def env_missing(baseline: Mapping[str, Any]) -> list[str]:
    env = baseline.get("env") or {}
    return [key for key in ENV_KEYS if key not in env]


def diff_env_gate(
    baseline: Mapping[str, Any], project_root: str | Path
) -> tuple[str, dict[str, Any]]:
    """``test_baseline --diff`` 的环境门：缺字段 → 降级 → 不可比 → ok。

    返回 ``(status, info)``；``status ∈ {env_missing, baseline_degraded,
    baseline_not_comparable, ok}``。缺 env 的基线报缺字段（调用方按 rc=1），
    降级/不可比一律不参与新增失败判定（rc=0）。
    """
    missing = env_missing(baseline)
    if missing:
        return "env_missing", {"missing_env_keys": missing}
    env = baseline.get("env") or {}
    if is_degraded(env):
        return "baseline_degraded", {"env": dict(env), "degraded": True}
    current = env_fingerprint(project_root)
    differing = incomparable_env_keys(env, current)
    if differing:
        return "baseline_not_comparable", {
            "differing_keys": differing,
            "baseline_env": dict(env),
            "current_env": current,
        }
    return "ok", {"current_env": current}


def require_env(baseline: Mapping[str, Any], *, kind: str, path_rel: str) -> None:
    """check/update 前置：缺 env 即抛结构化 ``env_missing``（报缺哪几键）。"""
    missing = env_missing(baseline)
    if not missing:
        return
    from orchd.guards.baseline import BaselineError

    raise BaselineError(
        "env_missing",
        f"基线缺少环境指纹键：{'、'.join(missing)}",
        path=path_rel,
        details={"missing_env_keys": missing, "kind": kind},
    )


def is_degraded(env: Mapping[str, Any]) -> bool:
    """``hook_shell=missing`` 的基线标记 degraded（设计 §6）。"""
    return env.get("hook_shell") == "missing"


def env_block(
    draft_env: Mapping[str, Any], project_root: str | Path
) -> tuple[dict[str, Any], bool]:
    """构建器显式 env 优先，否则现算指纹；返回 ``(env, degraded)``。"""
    env = dict(draft_env) or env_fingerprint(project_root)
    return env, is_degraded(env)


def not_comparable_result(
    *,
    kind: str,
    path_rel: str,
    legacy: bool,
    baseline: Mapping[str, Any],
    current_env: Mapping[str, Any],
    differing: list[str],
    summary: Mapping[str, Any],
) -> tuple[dict[str, Any], int]:
    """不可比 / 降级环境的 check 结果：``ok=True`` 且不进入新增失败集（rc=0）。"""
    from orchd.guards.baseline import BaselineDecision

    degraded = is_degraded(baseline.get("env") or {})
    reason = "baseline_degraded" if degraded else "baseline_not_comparable"
    message = (
        "基线 hook_shell=missing（degraded），跳过新增失败判定"
        if degraded
        else f"基线环境与本机不可比（{'、'.join(differing)}），跳过新增失败判定"
    )
    decision = BaselineDecision(
        ok=True,
        reason=reason,
        message=message,
        details={
            "differing_keys": differing,
            "baseline_env": dict(baseline.get("env") or {}),
            "current_env": dict(current_env),
            "degraded": degraded,
        },
    )
    return {
        "ok": True,
        "command": "guards baseline check",
        "kind": kind,
        "reason": decision.reason,
        "message": decision.message,
        "path": path_rel,
        "legacy_path": legacy,
        "baseline": dict(summary),
        "current": {"env": dict(current_env)},
        "decision": decision.as_dict(),
        "warnings": [
            {
                "reason": decision.reason,
                "message": decision.message,
                "differing_keys": differing,
                "degraded": degraded,
            }
        ],
        "degraded": degraded,
    }, 0


def rerecord_decision(
    baseline: Mapping[str, Any], current_env: Mapping[str, Any]
) -> Any:
    """缺 env / 降级 / 不可比时 update 的重录判定；可比时返回 ``None``（走棘轮）。"""
    from orchd.guards.baseline import BaselineDecision

    missing = env_missing(baseline)
    differing = incomparable_env_keys(baseline.get("env") or {}, current_env)
    degraded = is_degraded(baseline.get("env") or {})
    if not missing and not differing and not degraded:
        return None
    reason = (
        "env_missing" if missing
        else ("baseline_degraded" if degraded else "baseline_not_comparable")
    )
    message = (
        "基线缺环境指纹，按重录写回"
        if missing
        else (
            "基线 hook_shell=missing（degraded），按重录写回"
            if degraded
            else f"基线环境与本机不可比（{'、'.join(differing)}），按重录写回"
        )
    )
    return BaselineDecision(
        ok=True,
        reason=reason,
        message=message,
        details={"missing_env_keys": missing, "differing_keys": differing},
        warnings=({"reason": reason, "message": message, "differing_keys": differing},),
        can_update=True,
    )