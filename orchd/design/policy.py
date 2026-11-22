"""设计分级策略：策略文件加载与 tier 计算（design §5.7 / §10）。

分级真源是宿主 ``.orchd/shared/design.json``；文件缺失时用 :data:`DEFAULT_POLICY`。
本模块只做纯计算，不读 master、不写盘（``load_policy`` 读策略文件属只读 I/O）。

口径（design §10.3）：

- ``computed``：引擎按策略算出的底档，只读；
- ``design_tier``：人工声明值，只能**上调**；
- ``effective``：默认 ``max(computed, declared)``；存在有效 exception 时取
  ``exception.effective_tier``（必须严格低于 computed，否则 E048）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

TIER_ORDER = {"L1": 1, "L2": 2, "L3": 3}
POLICY_SCHEMA = "orchd.design-policy/1"
POLICY_RELPATH = Path("shared") / "design.json"

DEFAULT_HIGH_RISK_FLAGS: tuple[str, ...] = (
    "state_machine",
    "cli_contract",
    "lock_protocol",
    "migration",
    "data_loss",
    "security",
    "host_contract",
    "public_api",
    "generated_surface",
)

DEFAULT_POLICY: dict[str, Any] = {
    "schema": POLICY_SCHEMA,
    "design_dir": "design",
    # 预留：供后续迁移卡消费；当前版本无运行期消费者。
    "legacy_roots": ["docs"],
    "naming": "{design_id}.md",
    "allow_legacy_adopt": True,
    "enforce": "hard",
    "tiers": {
        "L1": {"max_files": 2, "max_modules": 1, "forbid_high_risk": True},
        "L2": {"max_files": 8, "max_modules": 2, "forbid_high_risk": True},
        "L3": {"min_files": 9, "min_modules": 3, "any_high_risk": True,
               "cross_package": True},
    },
    "high_risk_flags": list(DEFAULT_HIGH_RISK_FLAGS),
    "review": {
        "L1": ["code_review"],
        "L2": ["design_check", "owner_confirm"],
        "L3": ["design_check", "independent_design_review"],
    },
    "gates": {"register": "hard", "claim": "hard", "review": "hard",
              "done": "hard", "release": "hard"},
}


class PolicyError(ValueError):
    """宿主策略文件不合法（design §13 E055 ``design_host_policy_invalid``）。"""

    label = "design_host_policy_invalid"


@dataclass(frozen=True)
class DesignPolicy:
    """设计分级策略的只读视图。"""

    raw: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_POLICY))

    @property
    def design_dir(self) -> str:
        return str(self.raw.get("design_dir") or "design")

    @property
    def naming(self) -> str:
        return str(self.raw.get("naming") or "{design_id}.md")

    @property
    def enforce(self) -> str:
        return str(self.raw.get("enforce") or "hard")

    @property
    def legacy_roots(self) -> tuple[str, ...]:
        """预留的存量设计文档目录（design §5.4 / §11.2 宿主可配的迁移来源）。

        当前版本无运行期消费者（``design adopt --legacy`` 仍要求显式 ``--path``），
        由后续迁移卡接入；``allow_legacy_adopt`` 同理。
        """
        roots = self.raw.get("legacy_roots")
        if isinstance(roots, list):
            return tuple(str(x) for x in roots if str(x))
        return tuple(DEFAULT_POLICY["legacy_roots"])

    @property
    def allow_legacy_adopt(self) -> bool:
        return bool(self.raw.get("allow_legacy_adopt", True))

    @property
    def tiers(self) -> dict[str, dict[str, Any]]:
        tiers = self.raw.get("tiers")
        return tiers if isinstance(tiers, dict) else DEFAULT_POLICY["tiers"]

    @property
    def high_risk_flags(self) -> tuple[str, ...]:
        flags = self.raw.get("high_risk_flags")
        if isinstance(flags, list):
            return tuple(str(x) for x in flags)
        return DEFAULT_HIGH_RISK_FLAGS

    def doc_path(self, design_id: str) -> Path:
        """``design_id`` 对应的文档相对路径（design §5.4 / E057 口径）。"""
        return Path(self.design_dir) / self.naming.format(design_id=design_id)


def validate_policy(raw: Any) -> list[str]:
    """校验策略结构，返回问题列表（空 = 合法）。"""
    if not isinstance(raw, dict):
        return ["策略必须是 JSON 对象"]
    problems: list[str] = []
    if raw.get("schema") != POLICY_SCHEMA:
        problems.append(f"schema 必须是 {POLICY_SCHEMA}")
    if not isinstance(raw.get("design_dir", "design"), str):
        problems.append("design_dir 必须是字符串")
    naming = raw.get("naming", "{design_id}.md")
    if not isinstance(naming, str):
        problems.append("naming 必须是字符串")
    elif "{design_id}" not in naming:
        problems.append("naming 必须包含 {design_id} 占位符")
    legacy_roots = raw.get("legacy_roots")
    if legacy_roots is not None and not (
            isinstance(legacy_roots, list)
            and all(isinstance(x, str) and x for x in legacy_roots)):
        problems.append("legacy_roots 必须是非空字符串数组")
    if "allow_legacy_adopt" in raw and not isinstance(
            raw.get("allow_legacy_adopt"), bool):
        problems.append("allow_legacy_adopt 必须是布尔值")
    enforce = raw.get("enforce", "hard")
    if enforce not in ("off", "warn", "hard"):
        problems.append(f"enforce 非法：{enforce}")
    tiers = raw.get("tiers", DEFAULT_POLICY["tiers"])
    if not isinstance(tiers, dict):
        problems.append("tiers 必须是对象")
    else:
        for tier in TIER_ORDER:
            if tier not in tiers:
                problems.append(f"tiers 缺少 {tier}")
    flags = raw.get("high_risk_flags")
    if flags is not None and not (
            isinstance(flags, list) and all(isinstance(x, str) for x in flags)):
        problems.append("high_risk_flags 必须是字符串数组")
    review = raw.get("review", DEFAULT_POLICY["review"])
    if not isinstance(review, dict):
        problems.append("review 必须是对象")
    gates = raw.get("gates", DEFAULT_POLICY["gates"])
    if not isinstance(gates, dict):
        problems.append("gates 必须是对象")
    return problems


def load_policy(orchd_dir: Path) -> DesignPolicy:
    """读取 ``<orchd_dir>/shared/design.json``；缺失用默认值，非法抛 PolicyError。

    兼容**项目根**入参（design §11 宿主继承）：``<dir>/shared/design.json`` 不存在
    但 ``<dir>/.orchd/shared/design.json`` 存在时按后者加载。历史调用方
    （``design.py::_policy``）传项目根，旧实现会静默忽略宿主策略；在此修正解析，
    同时保持 quality.py 等传 ``.orchd`` 目录的调用不变。
    """
    base = Path(orchd_dir)
    path = base / POLICY_RELPATH
    if not path.is_file() and (base / ".orchd").is_dir():
        path = base / ".orchd" / POLICY_RELPATH
    if not path.is_file():
        return DesignPolicy(dict(DEFAULT_POLICY))
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PolicyError(f"策略文件不可读：{path}（{exc}）") from exc
    problems = validate_policy(raw)
    if problems:
        raise PolicyError("策略文件不合法：" + "；".join(problems))
    merged = dict(DEFAULT_POLICY)
    merged.update(raw)
    return DesignPolicy(merged)


def load_policy_for_project(project_root: Path) -> DesignPolicy:
    """按**项目根**加载策略：``<project_root>/.orchd/shared/design.json``。

    design §11 宿主继承：design 子命令从项目根解析路径；策略文件位于
    ``.orchd/shared/``（宿主数据面，升级不覆盖）。兼容直接传 ``.orchd/`` 目录
    或已含 ``shared/design.json`` 的路径（旧口径 :func:`load_policy`）。
    """
    root = Path(project_root)
    if (root / ".orchd").is_dir():
        return load_policy(root / ".orchd")
    return load_policy(root)


def module_of(path: str) -> str:
    """把声明文件路径折算到“模块”粒度，用于 tier 计算。

    ``orchd/design/meta.py`` → ``orchd.design``；``docs/x.md`` → ``docs``；
    顶层文件（``README.md``）→ ``<root>``。
    """
    parts = [p for p in str(path).replace("\\", "/").split("/") if p and p != "."]
    if not parts:
        return "<root>"
    if len(parts) == 1:
        return "<root>"
    if parts[0] == "orchd" and len(parts) >= 3:
        return ".".join(parts[:2])
    return parts[0]


def compute_tier(
    files: Iterable[str],
    risk_flags: Iterable[str] = (),
    policy: DesignPolicy | None = None,
) -> str:
    """按策略算分级底档（L1/L2/L3）。

    判定顺序（design §11.2 判据校准，R1）：命中高风险标记或文件数超出 L2
    上限 → L3；文件数落在 L1 上限内 → L1；其余 → L2。

    **模块轴不参与定档**：``module_of`` 仍可作诊断提示，但 ``tiers.*`` 里的
    ``max_modules`` / ``min_modules`` / ``cross_package`` 是**保留未消费键**
    （不删除，避免宿主既有 ``shared/design.json`` 因缺键触发 E056）。跨包
    小修不再被折算成高模块数而误升 L2/L3。
    """
    policy = policy or DesignPolicy(dict(DEFAULT_POLICY))
    files = [str(f) for f in files]
    flags = {str(x) for x in risk_flags}
    high_risk = bool(flags & set(policy.high_risk_flags))

    l1 = policy.tiers.get("L1", {})
    l2 = policy.tiers.get("L2", {})
    l3 = policy.tiers.get("L3", {})

    if high_risk and (l3.get("any_high_risk") or l2.get("forbid_high_risk")):
        return "L3"
    if len(files) > int(l2.get("max_files", 8)):
        return "L3"
    if len(files) <= int(l1.get("max_files", 2)):
        return "L1"
    return "L2"


def max_tier(*tiers: str | None) -> str:
    """取若干 tier 中的较高档（忽略 ``None`` 与非法值）。"""
    valid = [t for t in tiers if isinstance(t, str) and t in TIER_ORDER]
    if not valid:
        return "L1"
    return max(valid, key=lambda t: TIER_ORDER[t])


def is_valid_exception(exception: Any, computed: str) -> bool:
    """例外是否有效：字段齐全且 ``effective_tier`` 严格低于 ``computed``。"""
    if not isinstance(exception, dict):
        return False
    required = ("reason", "requested_tier", "effective_tier",
                "reviewer_fingerprint", "approved_at")
    if any(not exception.get(k) for k in required):
        return False
    effective = exception.get("effective_tier")
    if effective not in TIER_ORDER:
        return False
    return TIER_ORDER[effective] < TIER_ORDER.get(computed, 0)


def effective_tier(
    computed: str,
    declared: str | None = None,
    exception: dict[str, Any] | None = None,
) -> str:
    """算有效 tier：有效例外优先，否则 ``max(computed, declared)``。"""
    if is_valid_exception(exception, computed):
        return str(exception["effective_tier"])  # type: ignore[index]
    return max_tier(computed, declared)


__all__ = [
    "DEFAULT_HIGH_RISK_FLAGS",
    "DEFAULT_POLICY",
    "DesignPolicy",
    "POLICY_RELPATH",
    "POLICY_SCHEMA",
    "PolicyError",
    "TIER_ORDER",
    "compute_tier",
    "effective_tier",
    "is_valid_exception",
    "load_policy",
    "load_policy_for_project",
    "max_tier",
    "module_of",
    "validate_policy",
]
