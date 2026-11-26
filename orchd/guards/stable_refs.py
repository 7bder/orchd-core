"""``stable-refs`` 的宿主基线适配层（task-host-stable-refs-baseline / 设计 §6、D1/D3/D4）。

把稳定引用判据接进 ``orchd.guards.baseline``：

- ``build_baseline_draft``：按宿主默认扫描面统计 ``file:line`` 引用，产出 kernel
  schema v1 的 ``payload``（files/totals），并记录扫描面内容摘要；
- ``stable_refs_ratchet``：集合**精确相等**；新增 / 缺失 / 计数变化都判红，且允许
  显式 ``update``（``can_update=True``）重写基线——检查路径永不自动放宽；
- ``register_stable_refs_baseline_kind``：把 kind ``stable-refs`` 注册进内核。

开发仓 legacy 路径 ``stable-ref-baseline.json`` 仍由 ``tests/test_stable_refs.py``
按旧 schema 消费；本模块只识别路径、不迁移、不重写历史基线。
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from orchd import stable_refs
from orchd.guards.baseline import (
    BaselineDecision,
    BaselineDraft,
    BaselineKind,
    register_baseline_kind,
)

BASELINE_KIND = "stable-refs"
#: 宿主默认路径（D2）与开发仓 legacy 路径（只识别、不迁移）。
HOST_BASELINE_REL = ".orchd/shared/baselines/stable-refs.json"
LEGACY_BASELINE_REL = "stable-ref-baseline.json"
PLATFORM_KEYS = ("os", "python")

__all__ = (
    "BASELINE_KIND",
    "HOST_BASELINE_REL",
    "LEGACY_BASELINE_REL",
    "PLATFORM_KEYS",
    "baseline_payload",
    "build_baseline_draft",
    "register_stable_refs_baseline_kind",
    "stable_refs_ratchet",
)


def baseline_payload(counts: Mapping[str, int]) -> dict[str, Any]:
    """计数映射 → kernel ``payload``（files 排序 + 同源 totals）。"""
    files = {rel: int(n) for rel, n in sorted(counts.items())}
    return {"files": files, "totals": stable_refs.totals_of(files)}


def build_baseline_draft(project_root: Path) -> BaselineDraft:
    """``guards baseline init/update`` 的构建器：按宿主默认扫描面计数。"""
    texts = stable_refs.stable_doc_surface_texts(project_root)
    counts = stable_refs.count_surface(texts)
    digest = stable_refs.digest_inputs(project_root, texts.keys(), counts)
    return BaselineDraft(payload=baseline_payload(counts), inputs_digest=digest)


def _payload_files(payload: Mapping[str, Any] | None) -> dict[str, int]:
    raw = (payload or {}).get("files") or {}
    return {str(rel): int(n) for rel, n in raw.items()}


def stable_refs_ratchet(previous: Mapping[str, Any], draft: BaselineDraft) -> BaselineDecision:
    """集合精确匹配；任何增删/变化都红，但允许显式 ``update`` 记录新集合。

    ``check`` 与 ``update`` 共用本判定：``ok=False`` 让 ``check`` 非零退出；
    ``can_update=True`` 让 ``update --reason`` 成为唯一写入口（D4）。``inputs_digest``
    不一致同样判红（§6.4：stable-refs 直接失败），可由 ``update`` 刷新摘要。
    """
    baseline_files = _payload_files(previous.get("payload"))
    current_files = _payload_files(draft.payload)
    diff = stable_refs.compare_counts(current_files, baseline_files)
    problems = bool(diff["added"] or diff["removed"] or diff["changed"])
    previous_digest = str(previous.get("inputs_digest") or "")
    current_digest = str(draft.inputs_digest or "")
    digest_mismatch = bool(previous_digest and current_digest) and (
        previous_digest != current_digest
    )
    if not problems and not digest_mismatch:
        return BaselineDecision(ok=True, message="stable-refs 集合与输入摘要一致")
    reasons: list[str] = []
    if problems:
        reasons.append(
            f"新增 {len(diff['added'])} / 缺失 {len(diff['removed'])} / 变化 {len(diff['changed'])}"
        )
    if digest_mismatch:
        reasons.append("扫描面内容摘要变化")
    warnings: tuple[Mapping[str, Any], ...] = ()
    if digest_mismatch and not problems:
        warnings = (
            {
                "reason": "inputs_digest_mismatch",
                "message": "引用计数未变但扫描面内容变化，须显式 update 刷新摘要",
            },
        )
    return BaselineDecision(
        ok=False,
        reason="stable_refs_drift" if problems else "inputs_digest_mismatch",
        message="stable-refs 基线须显式 update：" + "；".join(reasons),
        details={
            "added": diff["added"],
            "removed": diff["removed"],
            "changed": diff["changed"],
            "inputs_digest_mismatch": digest_mismatch,
        },
        warnings=warnings,
        can_update=True,
    )


def register_stable_refs_baseline_kind() -> None:
    """把 stable-refs 的构建/棘轮注册进基线内核（重复注册幂等）。"""
    register_baseline_kind(
        BaselineKind(
            name=BASELINE_KIND,
            default_rel=HOST_BASELINE_REL,
            legacy_rels=(LEGACY_BASELINE_REL,),
            build=build_baseline_draft,
            ratchet=stable_refs_ratchet,
            platform_keys=PLATFORM_KEYS,
        )
    )
