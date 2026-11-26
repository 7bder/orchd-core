"""``census`` 的宿主基线内核适配层（task-host-census-baseline / 设计 §6–§7、D2/D4）。

把已有的普查/棘轮判据接进 ``orchd.guards.baseline``：

- ``build_baseline_draft``：按宿主 ``guards.json`` 的 census 选项普查当前体量，
  产出 kernel schema v1 的 ``payload``（files/functions/totals 与 legacy
  ``scripts/file_census.py`` 逐字同值）；
- ``census_ratchet``：``check`` / ``update`` 共用，只许收紧（配额下降、登记新文件
  不得超阈值、棘轮根总量不涨），放宽走既有 ``census_force_raise`` waiver 审计；
- ``register_census_baseline_kind``：把 kind ``census`` 注册进内核，供
  ``orchd guards baseline init|check|update --kind census`` 使用。

开发仓 legacy 路径 ``file-census-baseline.json`` 仍由 ``scripts/file_census.py``
按旧 schema 读写；本模块只识别路径、不迁移、不重写历史基线。
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from orchd.guards.baseline import (
    BaselineDecision,
    BaselineDraft,
    BaselineKind,
    register_baseline_kind,
)
from orchd.guards.census import (
    ENGINE_POLICY,
    CensusGuardConfigError,
    CensusPolicy,
    _raise_plan,
    build_baseline,
    load_guards_config,
    parse_policy,
    ratchet_blocked,
    ratchet_decisions,
    scan_python,
)

BASELINE_KIND = "census"
#: 宿主默认路径（D2）与开发仓 legacy 路径（只识别、不迁移）。
HOST_BASELINE_REL = ".orchd/shared/baselines/census.json"
LEGACY_BASELINE_REL = "file-census-baseline.json"
PLATFORM_KEYS = ("os", "python")

__all__ = (
    "BASELINE_KIND",
    "HOST_BASELINE_REL",
    "LEGACY_BASELINE_REL",
    "PLATFORM_KEYS",
    "baseline_payload",
    "build_baseline_draft",
    "census_ratchet",
    "register_census_baseline_kind",
)


def _baseline_policy(project_root: Path) -> CensusPolicy:
    """宿主 ``guards.json`` 的 census 选项 → 策略；无配置项时取引擎默认（init 可用）。"""
    try:
        config = load_guards_config(project_root)
    except Exception as exc:  # noqa: BLE001 - 配置非法按构建失败 fail-closed
        raise CensusGuardConfigError(f"guards 配置不可用：{exc}") from exc
    entry = next((item for item in config.entries if item.name == BASELINE_KIND), None)
    if entry is None or not entry.options:
        return ENGINE_POLICY
    return parse_policy(entry.options)


def _policy_from_mapping(raw: Mapping[str, Any]) -> CensusPolicy:
    """从基线 ``policy`` 段还原 :class:`CensusPolicy`（缺键退回引擎默认）。"""
    defaults = ENGINE_POLICY
    return CensusPolicy(
        roots=tuple(raw.get("roots") or defaults.roots),
        ratchet_roots=tuple(raw.get("ratchet_roots") or defaults.ratchet_roots),
        file_max=int(raw.get("file_max", defaults.file_max)),
        function_max=int(raw.get("function_max", defaults.function_max)),
        class_max=int(raw.get("class_max", defaults.class_max)),
    )


def baseline_payload(census: Mapping[str, Any], policy: CensusPolicy) -> dict[str, Any]:
    """census 普查 → kernel ``payload``（只保留 files/functions/totals 三段）。

    schema/摘要进 kernel 顶层字段，不再重复塞进 payload，避免宿主新路径与开发仓
    旧基线出现语义漂移。
    """
    legacy = build_baseline(census, policy)
    return {
        "files": dict(legacy.get("files") or {}),
        "functions": dict(legacy.get("functions") or {}),
        "totals": dict(legacy.get("totals") or {}),
    }


def build_baseline_draft(project_root: Path) -> BaselineDraft:
    """``guards baseline init/update`` 的构建器：按宿主策略普查当前体量。"""
    policy = _baseline_policy(project_root)
    census = scan_python(project_root, policy)
    digest = census.get("inputs_digest")
    return BaselineDraft(
        payload=baseline_payload(census, policy),
        policy=policy.as_baseline_policy(),
        inputs_digest=digest if isinstance(digest, str) else "",
    )


def census_ratchet(previous: Mapping[str, Any], draft: BaselineDraft) -> BaselineDecision:
    """census 棘轮：配额只能下降 / 新增文件不得超阈值 / 棘轮根总量只降不升。

    ``check`` 与 ``update`` 共用同一判定：放宽一律拒绝（``force_raise`` 走
    ``scripts/file_census.py`` 既有 waiver 审计，不在内核里静默放行）；已删除文件
    只作 warning，``update`` 会顺带把幽灵条目移除。硬上限越界由统一分级棘轮判定
    （``ratchet_blocked``，waiver 也不放行）。
    """
    previous_payload = previous.get("payload") or {}
    fresh_payload = dict(draft.payload)
    policy_ = _policy_from_mapping(draft.policy)
    raised, new_over = _raise_plan(previous_payload, fresh_payload, policy_)
    blockers = ratchet_blocked(
        ratchet_decisions(previous_payload, fresh_payload, policy_, write=True)
    )
    fresh_files = fresh_payload.get("files") or {}
    warnings = tuple(
        {
            "reason": "census_file_gone",
            "message": f"{rel}: 基线登记的文件已不存在（update 会移除该条目）",
        }
        for rel in sorted(previous_payload.get("files") or {})
        if rel not in fresh_files
    )
    if blockers:
        return BaselineDecision(
            ok=False,
            reason="ratchet_blocked",
            message="更新越过 limits.hard_max（waiver 不放行；请拆分文件/函数）",
            details={
                "blocked": [dict(item) for item in blockers],
                "raised": raised,
                "new_over": new_over,
            },
            warnings=warnings,
        )
    if raised or new_over:
        return BaselineDecision(
            ok=False,
            reason="ratchet_raise",
            message="更新会放宽 census 棘轮（默认只许收紧；放宽须走 census_force_raise waiver）",
            details={"raised": raised, "new_over": new_over},
            warnings=warnings,
        )
    return BaselineDecision(ok=True, message="census 基线只收紧或等价", warnings=warnings)


def register_census_baseline_kind() -> None:
    """把 census 的构建/棘轮注册进基线内核（重复注册幂等）。"""
    register_baseline_kind(
        BaselineKind(
            name=BASELINE_KIND,
            default_rel=HOST_BASELINE_REL,
            legacy_rels=(LEGACY_BASELINE_REL,),
            build=build_baseline_draft,
            ratchet=census_ratchet,
            platform_keys=PLATFORM_KEYS,
        )
    )
