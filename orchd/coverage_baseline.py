"""覆盖率基线的引擎实现（task-host-coverage-baseline / 设计 §6–§7、D3/D4/D5）。

覆盖率判定只在这里实现一份：

- 读 pytest-cov JSON 报告的 ``totals.percent_covered``；
- 运行平台 → 基线平台键（``win32``→``windows``、``linux``→``ubuntu``），未知平台
  fail-closed；
- ``by_platform`` 基线的读取与比较（低于失败、高于通过，只升不降）；
- ``--update`` 只抬升对应平台键，写 schema + ``inputs_digest``，不碰他平台键。

同时把 ``coverage`` 作为一种 ``kind`` 注册进统一基线内核（``register_baseline_kind``），
供宿主 CI 直接执行 ``orchd guards baseline init|check|update --kind coverage``。宿主
内核无法自行“测量”覆盖率，故当前值取自 ``ORCHD_COVERAGE_JSON``（缺省
``<project_root>/coverage.json``），平台可用 ``ORCHD_COVERAGE_PLATFORM`` 覆盖。

开发仓 legacy 路径 ``coverage-baseline.json`` 仍由 ``scripts/check_coverage_baseline.py``
按旧 schema 读写；本模块只识别路径、不迁移、不重写历史基线。
"""

from __future__ import annotations

import json
import os
import platform as _platform
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from orchd.constants import ORCHD_COVERAGE_JSON_ENV, ORCHD_COVERAGE_PLATFORM_ENV
from orchd.guards.baseline import (
    BaselineDecision, BaselineDraft, BaselineKind, env_fingerprint, register_baseline_kind,
    resolve_baseline_path)
from orchd.guide.digest import NEXT_ACTION_BASELINE_UPDATE

SCHEMA = 1
BASELINE_KIND = "coverage"
#: 宿主默认路径（D2）与开发仓 legacy 路径（只识别、不迁移）。
HOST_BASELINE_REL = ".orchd/shared/baselines/coverage.json"
LEGACY_BASELINE_REL = "coverage-baseline.json"
#: 基线文件 ``platform`` 段记录的键（与统一 schema 对齐）。
PLATFORM_KEYS = ("os", "python")
#: 覆盖率基线文件 ``by_platform`` 的平台键（双基线唯一映射）。
COVERAGE_PLATFORM_KEYS = ("windows", "ubuntu")
_PLATFORM_MAP = {"win32": "windows", "linux": "ubuntu"}
#: 当前值输入：报告路径与平台覆盖（宿主 CI 通过环境变量提供）。
#: 名字真源 = orchd.constants（保留局部别名以兼容既有消费方）。
REPORT_ENV = ORCHD_COVERAGE_JSON_ENV
PLATFORM_ENV = ORCHD_COVERAGE_PLATFORM_ENV
DEFAULT_REPORT_REL = "coverage.json"
DEFAULT_TOLERANCE = 0.1

__all__ = (
    "BASELINE_KIND",
    "COVERAGE_PLATFORM_KEYS",
    "DEFAULT_REPORT_REL",
    "DEFAULT_TOLERANCE",
    "HOST_BASELINE_REL",
    "LEGACY_BASELINE_REL",
    "PLATFORM_KEYS",
    "PLATFORM_ENV",
    "REPORT_ENV",
    "SCHEMA",
    "baseline_payload",
    "build_baseline_draft",
    "coverage_ratchet",
    "input_digest",
    "measured_files",
    "merge_update",
    "ordered_by_platform",
    "read_baseline",
    "read_coverage_percent",
    "register_coverage_baseline_kind",
    "report_path",
    "resolve_platform_key",
    "verdict",
    "write_updated_baseline",
)


def measured_files(root: Path | str) -> list[str]:
    """被覆盖率度量的源文件集合（``orchd/**/*.py``，排序去重）。"""
    base = Path(root) / "orchd"
    if not base.is_dir():
        return []
    return sorted(path.relative_to(root).as_posix() for path in base.rglob("*.py"))


def input_digest(root: Path | str) -> str:
    """覆盖输入摘要（源码树内容，与 commit / 时间戳无关）。"""
    from orchd.metrics import input_digest as _digest

    # 归一换行：同一份 HEAD 在任何检出位置（CI 干净克隆 / 本地脏副本）摘要一致。
    return _digest(Path(root), measured_files(root), normalize_eol=True)


def report_path(root: Path | str) -> Path:
    """当前覆盖率报告路径：``ORCHD_COVERAGE_JSON`` 优先，缺省 ``<root>/coverage.json``。"""
    raw = os.environ.get(REPORT_ENV)
    if raw:
        path = Path(raw)
        return path if path.is_absolute() else Path(root) / path
    return Path(root) / DEFAULT_REPORT_REL


def read_coverage_percent(path: Path) -> float:
    """从 pytest-cov JSON 报告读 ``totals.percent_covered``。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    totals = data.get("totals") if isinstance(data, dict) else None
    if not isinstance(totals, dict):
        raise ValueError(f"{path}: 缺 totals 段（非 pytest-cov JSON 报告）")
    pct = totals.get("percent_covered")
    if not isinstance(pct, (int, float)):
        raise ValueError(f"{path}: totals.percent_covered 非数值")
    return float(pct)


def read_baseline(path: Path, platform_key: str) -> float:
    """从基线文件读 ``by_platform[platform_key]``（缺键 fail-closed）。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: 基线文件不可解析：{exc}") from exc
    by_platform = data.get("by_platform") if isinstance(data, dict) else None
    if not isinstance(by_platform, dict):
        raise ValueError(f"{path}: 缺 by_platform 段（须按平台分键）")
    pct = by_platform.get(platform_key)
    if not isinstance(pct, (int, float)):
        raise ValueError(f"{path}: 缺 {platform_key} 键（须按平台分键）")
    return float(pct)


def resolve_platform_key(override: str | None = None) -> str:
    """确定本次判定的平台键：显式覆盖优先，否则按运行平台映射（未知即失败）。"""
    if override:
        return override
    key = _PLATFORM_MAP.get(sys.platform)
    if key is None:
        raise ValueError(
            f"未知运行平台 {sys.platform!r}（无基线键）：请显式 --platform "
            "windows|ubuntu 选择沿用哪一平台下限"
        )
    return key


def verdict(current: float, baseline: float, tolerance: float = DEFAULT_TOLERANCE) -> bool:
    """当前覆盖率是否不低于基线（tolerance 兜住统计抖动）。"""
    try:
        from orchd.policy.limits import RATCHET_OK, ratchet_decide

        decision = ratchet_decide(
            "coverage.percent_covered",
            baseline,
            current,
            {
                "direction": "down",
                "noise_band": tolerance,
                "hard_min": baseline - tolerance,
            },
        )
        return decision.status == RATCHET_OK
    except Exception:  # noqa: BLE001 - 独立运行（无引擎包）时保持旧口径
        return current + tolerance >= baseline


def ordered_by_platform(by_platform: Mapping[str, Any]) -> dict[str, float]:
    """按 ``windows``/``ubuntu`` 优先的稳定顺序整理平台键。"""
    values = {
        str(key): float(value)
        for key, value in by_platform.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }
    ordered = {key: values[key] for key in COVERAGE_PLATFORM_KEYS if key in values}
    ordered.update({key: value for key, value in values.items() if key not in ordered})
    return ordered


def merge_update(
    by_platform: Mapping[str, Any], platform_key: str, current: float
) -> dict[str, float]:
    """把当前值并入基线：对应平台只升不降，他平台键原样保留。"""
    merged = ordered_by_platform(by_platform)
    previous = merged.get(platform_key, 0.0)
    merged[platform_key] = round(max(previous, float(current)), 2)
    return ordered_by_platform(merged)


def write_updated_baseline(path: Path, by_platform: Mapping[str, Any], root: Path | str) -> None:
    """原子写回基线文件（只留 schema + 平台值 + 输入摘要，无噪声字段）。"""
    from orchd.ledger import _write_text_atomic

    document = {
        "schema": SCHEMA,
        "by_platform": ordered_by_platform(by_platform),
        "inputs_digest": input_digest(root),
        "env": env_fingerprint(root),
    }
    _write_text_atomic(Path(path), json.dumps(document, ensure_ascii=False, indent=2) + "\n")


def baseline_payload(by_platform: Mapping[str, Any]) -> dict[str, Any]:
    """平台值映射 → 内核 ``payload``（``by_platform`` 段）。"""
    return {"by_platform": ordered_by_platform(by_platform)}


def _python_version() -> str:
    return ".".join(_platform.python_version().split(".")[:2])


def _payload_by_platform(payload: Mapping[str, Any] | None) -> dict[str, float]:
    raw = (payload or {}).get("by_platform") or {}
    return ordered_by_platform(raw if isinstance(raw, Mapping) else {})


def _existing_by_platform(root: Path) -> dict[str, float]:
    """读取现有基线（宿主新路径或开发仓 legacy），供 update 保留他平台键。"""
    try:
        resolved = resolve_baseline_path(root, BASELINE_KIND)
        if not resolved.path.is_file():
            return {}
        data = json.loads(resolved.path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 无现有基线/坏基线时按空集合并
        return {}
    raw = data.get("by_platform") if isinstance(data, dict) else None
    return ordered_by_platform(raw if isinstance(raw, Mapping) else {})


def build_baseline_draft(project_root: Path) -> BaselineDraft:
    """``guards baseline init/update`` 构建器：读报告得当前值并合并他平台键。"""
    root = Path(project_root)
    platform_key = resolve_platform_key(os.environ.get(PLATFORM_ENV) or None)
    current = round(read_coverage_percent(report_path(root)), 2)
    by_platform = _existing_by_platform(root)
    by_platform[platform_key] = current
    return BaselineDraft(
        payload=baseline_payload(by_platform),
        platform={"os": platform_key, "python": _python_version()},
        env=env_fingerprint(root),
        inputs_digest=input_digest(root),
    )


def coverage_ratchet(previous: Mapping[str, Any], draft: BaselineDraft) -> BaselineDecision:
    """覆盖率只升不降：低于基线失败，等于/高于通过（update 只允许抬升）。"""
    previous_by_platform = _payload_by_platform(previous.get("payload"))
    current_by_platform = _payload_by_platform(draft.payload)
    platform_key = str((draft.platform or {}).get("os") or "")
    if platform_key not in current_by_platform:
        platform_key = next(iter(current_by_platform), "")
    if not platform_key or platform_key not in previous_by_platform:
        return BaselineDecision(
            ok=False,
            reason="platform_missing",
            message=f"基线缺少平台键：{platform_key or '<unknown>'}",
            details={
                "platform": platform_key,
                "baseline_keys": sorted(previous_by_platform),
            },
        )
    current = current_by_platform[platform_key]
    baseline = previous_by_platform[platform_key]
    if not verdict(current, baseline, tolerance=0.0):
        return BaselineDecision(
            ok=False,
            reason="coverage_below_baseline",
            message=(
                f"覆盖率低于基线 [{platform_key}]（current={current:.2f}% < "
                f"baseline={baseline:.2f}%）"
            ),
            details={"platform": platform_key, "current": current, "baseline": baseline},
        )
    warnings: tuple[Mapping[str, Any], ...] = ()
    if current > baseline:
        warnings = ({
            "reason": "coverage_raise_available",
            "message": f"覆盖率高于基线 [{platform_key}]，可显式 update 抬升",
            "next_action": NEXT_ACTION_BASELINE_UPDATE.format(kind=BASELINE_KIND),
        },)
    return BaselineDecision(
        ok=True,
        message=f"覆盖率 [{platform_key}] {current:.2f}% >= 基线 {baseline:.2f}%",
        warnings=warnings,
    )


def register_coverage_baseline_kind() -> None:
    """把 coverage 的构建/棘轮注册进基线内核（重复注册幂等）。"""
    register_baseline_kind(
        BaselineKind(
            name=BASELINE_KIND,
            default_rel=HOST_BASELINE_REL,
            legacy_rels=(LEGACY_BASELINE_REL,),
            build=build_baseline_draft,
            ratchet=coverage_ratchet,
            platform_keys=PLATFORM_KEYS,
        )
    )
