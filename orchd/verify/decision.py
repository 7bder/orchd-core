"""verify 选择面决策：policy 开关 + VerifyPlan → 实际执行命令（design D7 拆分）。

fail-closed：只有证得出的缩小才缩面，否则原样返回并记 fallback_reason；执行与存证在 lifecycle core。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from orchd import policy
from orchd.verify.coverage import coverage_gaps
from orchd.verify.selection import rebuild_pytest_command


def selection_enabled() -> bool:
    """灰度开关 ``verify.selection``（缺省 0 = 全量执行）。"""
    return policy.value("verify.selection") >= 1


def proof_sha(plan: Any) -> str | None:
    """coverage proof 指纹（node id 排序摘要）；无证据时 None。"""
    proof = getattr(plan, "coverage_proof", None)
    if proof is None or not proof.ok:
        return None
    blob = json.dumps(sorted(proof.node_ids), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def selection_summary(mode: str, plan: Any, *, targets: tuple[str, ...] = (),
                      coverage_sha: str | None = None,
                      fallback_reason: str | None = None) -> dict[str, Any]:
    """DONE 存证里的 selection 摘要（mode / tier / targets / coverage_sha / reason）。"""
    return {
        "mode": mode,
        "tier": getattr(plan, "tier", None),
        "targets": list(targets),
        "coverage_sha": coverage_sha,
        "fallback_reason": fallback_reason,
    }


def select_verify_command(verify_cmd: str, plan: Any,
                          project_root: Path | None) -> tuple[str, dict[str, Any]]:
    """按 policy 与 VerifyPlan 决定实际执行面；不可证时原样返回并记原因。"""
    if not selection_enabled():
        return verify_cmd, selection_summary("full", plan, fallback_reason="policy_off")
    tier = getattr(plan, "tier", None)
    if tier != "targeted":
        reason = ("shared_entry" if tier == "shared"
                  else str(getattr(plan, "reason", "") or "tier_full"))
        return verify_cmd, selection_summary("full", plan, fallback_reason=reason)
    if getattr(plan, "unknown_options", ()):
        return verify_cmd, selection_summary("full", plan, fallback_reason="unknown_options")
    targets = tuple(getattr(plan, "targets", ()) or ())
    if not targets:
        return verify_cmd, selection_summary("full", plan, fallback_reason="no_targets")
    proof = getattr(plan, "coverage_proof", None)
    if proof is None or not proof.ok:
        return verify_cmd, selection_summary("full", plan, fallback_reason="no_coverage_proof")
    gaps = coverage_gaps(proof, targets)
    if gaps:
        return verify_cmd, selection_summary(
            "full", plan, fallback_reason="coverage_gap:" + ",".join(gaps))
    missing = [t for t in targets
               if project_root is None or not (Path(project_root) / t).is_file()]
    if missing:
        return verify_cmd, selection_summary(
            "full", plan, fallback_reason="target_missing:" + ",".join(missing))
    rebuilt = rebuild_pytest_command(verify_cmd, targets)
    if rebuilt is None:
        return verify_cmd, selection_summary("full", plan, fallback_reason="parse_failed")
    return rebuilt, selection_summary(
        "targeted", plan, targets=targets, coverage_sha=proof_sha(plan))