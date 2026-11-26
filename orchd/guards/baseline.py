"""宿主基线内核（task-host-baseline-core / 设计 §6.2–§6.5、D2–D4）。

本模块只提供**统一基线机制**：schema v1、路径边界、``init`` / ``check`` /
``update`` 语义、棘轮回调与结构化失败；具体 kind（census / stable-refs /
coverage）的构建与判定由后续任务通过 :func:`register_baseline_kind` 注册。

边界
----
- ``check`` 严格只读：不写盘、不调用 ``update``、不自动迁移 legacy 路径。
- ``update`` 是唯一写盘入口，必须显式 ``reason``，写前先过棘轮回调，原子替换。
- 基线默认路径 ``.orchd/shared/baselines/<kind>.json``；开发仓既有 legacy 路径
  只识别不迁移。路径以项目根为界，拒绝绝对路径、盘符与 ``..`` 越界。
"""

from __future__ import annotations

import hashlib
import json
import os
import platform as _platform
import re


from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from orchd.guards.config import GUARD_NAMES, load_guards_config
from orchd.guards.baseline_env import (
    ENV_KEYS, env_block, env_fingerprint, incomparable_env_keys, is_degraded,
    not_comparable_result, rerecord_decision, require_env)
from orchd.guide.digest import (
    NEXT_ACTION_BASELINE_INIT, NEXT_ACTION_BASELINE_RATCHET_CONFLICT, NEXT_ACTION_BASELINE_UPDATE)

__all__ = (
    "BASELINE_DIR",
    "ENV_KEYS",
    "SCHEMA_VERSION",
    "BaselineDecision",
    "BaselineDraft",
    "BaselineError",
    "BaselineKind",
    "BaselinePath",
    "baseline_kind_names",
    "env_fingerprint",
    "get_baseline_kind",
    "incomparable_env_keys",
    "load_baseline",
    "register_baseline_kind",
    "resolve_baseline_path",
    "run_baseline",
    "unregister_baseline_kind",
)

SCHEMA_VERSION = 1
BASELINE_DIR = ".orchd/shared/baselines"
PLATFORM_KEYS: tuple[str, ...] = ("os", "python")

_REQUIRED_FIELDS: tuple[str, ...] = (
    "schema_version",
    "kind",
    "generator_version",
    "created_at",
    "updated_at",
    "inputs_digest",
    "policy",
    "platform",
    "payload",
)
_KIND_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class BaselineError(ValueError):
    """结构化基线失败（调用方按 ``reason`` 分支，不解析文案）。"""

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        path: str = "",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.path = path
        self.details = dict(details or {})

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"reason": self.reason, "message": self.message}
        if self.path:
            payload["path"] = self.path
        if self.details:
            payload["details"] = self.details
        return payload


@dataclass(frozen=True)
class BaselineDraft:
    """构建器返回的当前工作区快照（payload 必填，其余按 kind 可选）。"""

    payload: Mapping[str, Any]
    policy: Mapping[str, Any] = field(default_factory=dict)
    platform: Mapping[str, Any] = field(default_factory=dict)
    env: Mapping[str, Any] = field(default_factory=dict)
    inputs_digest: str = ""


@dataclass(frozen=True)
class BaselineDecision:
    """棘轮回调结论；``ok=False`` 时调用方必须拒绝更新。"""

    ok: bool
    reason: str = "ok"
    message: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)
    warnings: tuple[Mapping[str, Any], ...] = ()
    can_update: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "message": self.message,
            "details": dict(self.details),
            "warnings": [dict(item) for item in self.warnings],
            "can_update": self.can_update,
        }


BuildFn = Callable[[Path], BaselineDraft | Mapping[str, Any]]
RatchetFn = Callable[
    [Mapping[str, Any], BaselineDraft],
    BaselineDecision | Mapping[str, Any] | bool,
]


@dataclass(frozen=True)
class BaselineKind:
    """一种基线的静态定义；``build`` / ``ratchet`` 由具体任务注册。"""

    name: str
    default_rel: str
    legacy_rels: tuple[str, ...] = ()
    build: BuildFn | None = None
    ratchet: RatchetFn | None = None
    platform_keys: tuple[str, ...] = PLATFORM_KEYS

    @property
    def available(self) -> bool:
        return self.build is not None and self.ratchet is not None


@dataclass(frozen=True)
class BaselinePath:
    """解析后的基线路径；``legacy=True`` 表示命中了开发仓旧路径。"""

    path: Path
    rel: str
    legacy: bool


_REGISTRY: dict[str, BaselineKind] = {
    "census": BaselineKind(
        name="census",
        default_rel=f"{BASELINE_DIR}/census.json",
        legacy_rels=("file-census-baseline.json",),
    ),
    "stable-refs": BaselineKind(
        name="stable-refs",
        default_rel=f"{BASELINE_DIR}/stable-refs.json",
        legacy_rels=("stable-ref-baseline.json",),
    ),
    "coverage": BaselineKind(
        name="coverage",
        default_rel=f"{BASELINE_DIR}/coverage.json",
        legacy_rels=("coverage-baseline.json",),
    ),
}


def _load_census_baseline_kind() -> None:
    import orchd.guards.census_baseline as census_baseline

    census_baseline.register_census_baseline_kind()


def _load_stable_refs_baseline_kind() -> None:
    import orchd.guards.stable_refs as stable_refs_guard

    stable_refs_guard.register_stable_refs_baseline_kind()


def _load_coverage_baseline_kind() -> None:
    import orchd.coverage_baseline as coverage_baseline

    coverage_baseline.register_coverage_baseline_kind()


#: kind → 惰性注册器（各自 ``host-guard-*`` 卡提供构建/棘轮回调）。
_KIND_LOADERS: dict[str, Callable[[], None]] = {
    "census": _load_census_baseline_kind,
    "stable-refs": _load_stable_refs_baseline_kind,
    "coverage": _load_coverage_baseline_kind,
}
_GUARD_FOR_KIND: dict[str, str] = {"census": "census"}


def _normalize_rel(raw: Any, *, field_name: str = "path") -> str:
    if not isinstance(raw, str):
        raise BaselineError(
            "baseline_path_invalid",
            f"{field_name} 必须是字符串",
            details={"field": field_name},
        )
    text = raw.strip()
    if not text:
        raise BaselineError(
            "baseline_path_invalid",
            f"{field_name} 不能为空",
            details={"field": field_name},
        )
    if _DRIVE_RE.match(text) or text.startswith(("/", "\\", "//", "\\\\")):
        raise BaselineError(
            "baseline_path_escape",
            f"{field_name} 不允许绝对路径或盘符：{text}",
            details={"field": field_name},
        )
    parts: list[str] = []
    for part in text.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise BaselineError(
                "baseline_path_escape",
                f"{field_name} 不允许 .. 越界：{text}",
                details={"field": field_name},
            )
        parts.append(part)
    if not parts:
        raise BaselineError(
            "baseline_path_invalid",
            f"{field_name} 不能为空路径",
            details={"field": field_name},
        )
    return "/".join(parts)


def _inside_root(root: Path, rel: str) -> Path:
    target = (root / rel).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError as exc:
        raise BaselineError(
            "baseline_path_escape",
            f"基线路径越出项目根：{rel}",
            path=rel,
        ) from exc
    return target


def _config_baseline_override(project_root: Path, kind: str) -> str | None:
    guard = _GUARD_FOR_KIND.get(kind)
    if guard is None or guard not in GUARD_NAMES:
        return None
    try:
        config = load_guards_config(project_root)
    except Exception as exc:  # noqa: BLE001 - 配置非法统一 fail-closed
        raise BaselineError(
            "invalid_config",
            f"guards 配置不可用：{exc}",
            path=".orchd/shared/guards.json",
        ) from exc
    entry = next((item for item in config.entries if item.name == guard), None)
    if entry is None:
        return None
    raw = entry.options.get("baseline")
    return raw if isinstance(raw, str) else None


def resolve_baseline_path(
    project_root: str | Path,
    kind: str,
    *,
    override: str | None = None,
) -> BaselinePath:
    """按 ``override > guard 配置 > 默认 > legacy`` 解析基线路径（不读基线内容）。"""
    spec = get_baseline_kind(kind)
    if spec is None:
        raise BaselineError("unknown_kind", f"未知基线 kind：{kind}")
    root = Path(project_root).resolve()
    explicit = override if override is not None else _config_baseline_override(root, kind)
    if explicit is not None:
        rel = _normalize_rel(explicit, field_name="path")
        return BaselinePath(_inside_root(root, rel), rel, False)
    default_rel = _normalize_rel(spec.default_rel, field_name="default_rel")
    default_path = _inside_root(root, default_rel)
    if default_path.is_file():
        return BaselinePath(default_path, default_rel, False)
    for legacy in spec.legacy_rels:
        legacy_rel = _normalize_rel(legacy, field_name="legacy_rel")
        legacy_path = _inside_root(root, legacy_rel)
        if legacy_path.is_file():
            return BaselinePath(legacy_path, legacy_rel, True)
    return BaselinePath(default_path, default_rel, False)


def _require_digest(value: Any) -> str:
    if not isinstance(value, str) or not _DIGEST_RE.match(value):
        raise BaselineError(
            "baseline_invalid",
            "inputs_digest 必须是 sha256:<64 hex>",
            details={"field": "inputs_digest"},
        )
    return value


def load_baseline(path: Path, kind: str, *, spec: BaselineKind | None = None) -> dict[str, Any]:
    """读取并校验 schema v1；损坏时抛 ``baseline_invalid``，不回退为通过。"""
    spec = spec or get_baseline_kind(kind)
    if spec is None:
        raise BaselineError("unknown_kind", f"未知基线 kind：{kind}")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise BaselineError("baseline_missing", "基线不存在", path=spec.default_rel) from exc
    except OSError as exc:
        raise BaselineError(
            "baseline_invalid",
            f"基线不可读：{type(exc).__name__}: {exc}",
            path=spec.default_rel,
        ) from exc
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BaselineError(
            "baseline_invalid",
            f"基线不是合法 JSON：{exc}",
            path=spec.default_rel,
        ) from exc
    if not isinstance(data, dict):
        raise BaselineError(
            "baseline_invalid",
            "基线根必须是 JSON 对象",
            details={"field": "<root>"},
        )
    missing = [name for name in _REQUIRED_FIELDS if name not in data]
    if missing:
        raise BaselineError(
            "baseline_invalid",
            f"基线缺少字段：{'、'.join(missing)}",
            details={"missing": missing},
        )
    if isinstance(data["schema_version"], bool) or data["schema_version"] != SCHEMA_VERSION:
        raise BaselineError(
            "baseline_invalid",
            f"schema_version 必须是 {SCHEMA_VERSION}",
            details={"field": "schema_version"},
        )
    if data["kind"] != kind:
        raise BaselineError(
            "baseline_invalid",
            f"kind 不匹配：文件为 {data['kind']!r}，期望 {kind!r}",
            details={"field": "kind", "expected": kind, "actual": data["kind"]},
        )
    for name in ("generator_version", "created_at", "updated_at"):
        if not isinstance(data[name], str) or not data[name].strip():
            raise BaselineError(
                "baseline_invalid",
                f"{name} 必须是非空字符串",
                details={"field": name},
            )
    _require_digest(data["inputs_digest"])
    for name in ("policy", "platform", "payload"):
        if not isinstance(data[name], dict):
            raise BaselineError(
                "baseline_invalid",
                f"{name} 必须是 JSON 对象",
                details={"field": name},
            )
    return data


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_after(previous: str | None) -> str:
    """保证 ``updated_at`` 严格晚于旧值（同一秒内连续更新也可见）。"""
    current = datetime.now(timezone.utc).replace(microsecond=0)
    if previous:
        try:
            old = datetime.strptime(previous, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            old = None
        if old is not None and current <= old:
            current = old + timedelta(seconds=1)
    return current.strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_platform() -> dict[str, str]:
    version = _platform.python_version().split(".")
    return {"os": _platform.system().lower(), "python": ".".join(version[:2])}



def _canonical_digest(payload: Mapping[str, Any], policy: Mapping[str, Any]) -> str:
    blob = json.dumps(
        {"payload": payload, "policy": policy},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(blob).hexdigest()


def _coerce_draft(result: BaselineDraft | Mapping[str, Any], spec: BaselineKind) -> BaselineDraft:
    if isinstance(result, BaselineDraft):
        draft = result
    elif isinstance(result, Mapping):
        draft = BaselineDraft(payload=result)
    else:
        raise BaselineError(
            "baseline_build_failed",
            f"{spec.name} 构建器返回类型非法：{type(result).__name__}",
        )
    if not isinstance(draft.payload, Mapping):
        raise BaselineError("baseline_build_failed", "payload 必须是映射")
    if not isinstance(draft.policy, Mapping):
        raise BaselineError("baseline_build_failed", "policy 必须是映射")
    if not isinstance(draft.platform, Mapping):
        raise BaselineError("baseline_build_failed", "platform 必须是映射")
    if not isinstance(draft.env, Mapping):
        raise BaselineError("baseline_build_failed", "env 必须是映射")
    return draft


def _build_draft(project_root: Path, spec: BaselineKind) -> BaselineDraft:
    if spec.build is None:
        raise BaselineError(
            "baseline_kind_unavailable",
            f"{spec.name} 基线构建器尚未注册",
            details={"kind": spec.name},
        )
    try:
        result = spec.build(project_root)
    except BaselineError:
        raise
    except Exception as exc:  # noqa: BLE001 - 构建失败统一结构化
        raise BaselineError(
            "baseline_build_failed",
            f"{spec.name} 基线构建失败：{type(exc).__name__}: {exc}",
            details={"kind": spec.name},
        ) from exc
    return _coerce_draft(result, spec)


def _coerce_decision(
    result: BaselineDecision | Mapping[str, Any] | bool,
) -> BaselineDecision:
    if isinstance(result, BaselineDecision):
        return result
    if isinstance(result, bool):
        return BaselineDecision(ok=result)
    if isinstance(result, Mapping):
        warnings = tuple(
            dict(item) for item in (result.get("warnings") or ()) if isinstance(item, Mapping)
        )
        return BaselineDecision(
            ok=bool(result.get("ok")),
            reason=str(result.get("reason") or ("ok" if result.get("ok") else "ratchet_violation")),
            message=str(result.get("message") or ""),
            details=dict(result.get("details") or {}),
            warnings=warnings,
            can_update=bool(result.get("can_update")),
        )
    return BaselineDecision(ok=False, reason="ratchet_invalid", message="棘轮回调返回类型非法")


def _evaluate_ratchet(
    spec: BaselineKind,
    previous: Mapping[str, Any],
    current: BaselineDraft,
) -> BaselineDecision:
    if spec.ratchet is None:
        raise BaselineError(
            "baseline_kind_unavailable",
            f"{spec.name} 棘轮判定尚未注册",
            details={"kind": spec.name},
        )
    try:
        result = spec.ratchet(previous, current)
    except BaselineError:
        raise
    except Exception as exc:  # noqa: BLE001 - 判定失败统一结构化
        raise BaselineError(
            "ratchet_failed",
            f"{spec.name} 棘轮判定失败：{type(exc).__name__}: {exc}",
            details={"kind": spec.name},
        ) from exc
    return _coerce_decision(result)


def _platform_missing(baseline: Mapping[str, Any], spec: BaselineKind) -> list[str]:
    platform = baseline.get("platform") or {}
    missing = [key for key in spec.platform_keys if key not in platform]
    if not platform:
        missing = list(spec.platform_keys)
    return missing


def _baseline_payload(
    spec: BaselineKind,
    draft: BaselineDraft,
    *,
    root: Path,
    created_at: str,
    updated_at: str,
    reason: str = "",
) -> dict[str, Any]:
    digest = draft.inputs_digest or _canonical_digest(draft.payload, draft.policy)
    env, degraded = env_block(draft.env, root)
    data: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": spec.name,
        "generator_version": _engine_version(),
        "created_at": created_at,
        "updated_at": updated_at,
        "inputs_digest": _require_digest(digest),
        "policy": dict(draft.policy),
        "platform": dict(draft.platform) or _default_platform(),
        "env": env,
        "payload": dict(draft.payload),
    }
    if degraded:
        data["degraded"] = True
    if reason:
        data["reason"] = reason
    return data


def _engine_version() -> str:
    from orchd import __version__

    return str(__version__)


def _write_atomic(path: Path, data: Mapping[str, Any]) -> None:
    """基线落盘复用 ledger 原子写入口（tmp + fsync + 有界重试 + 目录 fsync）。

    不为基线再持一份手写 tmp + ``os.replace``：该入口带 Windows 句柄争用有界重试，
    且裸替换落点登记表（tests/test_control_amend_atomic.py）只减不增。
    """
    from orchd.ledger import _write_text_atomic

    path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _summary(baseline: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": baseline.get("kind"),
        "generator_version": baseline.get("generator_version"),
        "created_at": baseline.get("created_at"),
        "updated_at": baseline.get("updated_at"),
        "inputs_digest": baseline.get("inputs_digest"),
        "policy": dict(baseline.get("policy") or {}),
        "platform": dict(baseline.get("platform") or {}),
        "env": dict(baseline.get("env") or {}),
    }


def _error_result(
    command: str,
    kind: str,
    error: BaselineError,
    *,
    path: BaselinePath | None = None,
) -> tuple[dict[str, Any], int]:
    payload: dict[str, Any] = {
        "ok": False, "command": f"guards baseline {command}", "kind": kind, **error.as_dict()}
    if path is not None:
        payload["path"] = path.rel
        payload["legacy_path"] = path.legacy
    if error.reason == "baseline_missing":
        payload["next_action"] = NEXT_ACTION_BASELINE_INIT.format(kind=kind)
    elif error.reason in ("baseline_invalid", "env_missing"):
        payload["next_action"] = NEXT_ACTION_BASELINE_UPDATE.format(kind=kind)
    return payload, 1


def _resolve_for_command(
    root: Path, kind: str, override: str | None
) -> tuple[BaselineKind, BaselinePath]:
    spec = get_baseline_kind(kind)
    if spec is None:
        raise BaselineError("unknown_kind", f"未知基线 kind：{kind}")
    return spec, resolve_baseline_path(root, kind, override=override)


def _init_one(
    root: Path,
    kind: str,
    *,
    override: str | None,
    force: bool,
    reason: str,
) -> tuple[dict[str, Any], int]:
    spec, path = _resolve_for_command(root, kind, override)
    if path.path.exists() and not force:
        return (
            {"ok": False, "command": "guards baseline init", "kind": kind,
             "reason": "baseline_exists", "path": path.rel, "legacy_path": path.legacy,
             "message": "基线已存在，默认不覆盖；确认重建请加 --force --reason <text>",
             "next_action": NEXT_ACTION_BASELINE_UPDATE.format(kind=kind)},
            1,
        )
    if force and not reason.strip():
        return (
            {"ok": False, "command": "guards baseline init", "kind": kind,
             "reason": "reason_required", "path": path.rel, "legacy_path": path.legacy,
             "message": "--force 重建基线必须提供 --reason"},
            1,
        )
    draft = _build_draft(root, spec)
    stamp = _now()
    data = _baseline_payload(
        spec, draft, root=root, created_at=stamp, updated_at=stamp, reason=reason.strip()
    )
    try:
        _write_atomic(path.path, data)
    except OSError as exc:
        return (
            {
                "ok": False,
                "command": "guards baseline init",
                "kind": kind,
                "reason": "write_failed",
                "path": path.rel,
                "message": f"{type(exc).__name__}: {exc}",
            },
            1,
        )
    return (
        {
            "ok": True,
            "command": "guards baseline init",
            "kind": kind,
            "written": True,
            "path": path.rel,
            "legacy_path": path.legacy,
            "reason": reason.strip(),
            "baseline": data,
        },
        0,
    )


def _check_one(
    root: Path,
    kind: str,
    *,
    override: str | None,
) -> tuple[dict[str, Any], int]:
    spec, path = _resolve_for_command(root, kind, override)
    if not path.path.is_file():
        raise BaselineError("baseline_missing", "基线不存在", path=path.rel)
    baseline = load_baseline(path.path, kind, spec=spec)
    require_env(baseline, kind=kind, path_rel=path.rel)
    missing = _platform_missing(baseline, spec)
    if missing:
        raise BaselineError(
            "platform_missing", f"基线缺少平台键：{'、'.join(missing)}", path=path.rel,
            details={"missing_platform_keys": missing, "kind": kind})
    current_env = env_fingerprint(root)
    differing = incomparable_env_keys(baseline.get("env") or {}, current_env)
    if differing or is_degraded(baseline.get("env") or {}):
        return not_comparable_result(
            kind=kind, path_rel=path.rel, legacy=path.legacy, baseline=baseline,
            current_env=current_env, differing=differing, summary=_summary(baseline))
    draft = _build_draft(root, spec)
    decision = _evaluate_ratchet(spec, baseline, draft)
    current_digest = draft.inputs_digest or _canonical_digest(draft.payload, draft.policy)
    warnings: list[dict[str, Any]] = [dict(item) for item in decision.warnings]
    if current_digest != baseline.get("inputs_digest"):
        warnings.append(
            {
                "reason": "inputs_digest_mismatch",
                "message": "当前输入摘要与基线不一致",
                "next_action": NEXT_ACTION_BASELINE_UPDATE.format(kind=kind),
            }
        )
    payload: dict[str, Any] = {
        "ok": decision.ok,
        "command": "guards baseline check",
        "kind": kind,
        "reason": decision.reason,
        "message": decision.message,
        "path": path.rel,
        "legacy_path": path.legacy,
        "baseline": _summary(baseline),
        "current": {
            "inputs_digest": current_digest,
            "policy": dict(draft.policy),
            "platform": dict(draft.platform) or _default_platform(),
            "env": current_env,
        },
        "decision": decision.as_dict(),
        "warnings": warnings,
        "degraded": is_degraded(baseline.get("env") or {}),
    }
    if not decision.ok:
        payload["next_action"] = NEXT_ACTION_BASELINE_UPDATE.format(kind=kind)
    return payload, 0 if decision.ok else 1


def _update_one(
    root: Path,
    kind: str,
    *,
    override: str | None,
    reason: str,
) -> tuple[dict[str, Any], int]:
    if not reason.strip():
        return (
            {"ok": False, "command": "guards baseline update", "kind": kind,
             "reason": "reason_required", "message": "更新基线必须提供 --reason"},
            1,
        )
    spec, path = _resolve_for_command(root, kind, override)
    if not path.path.is_file():
        return _error_result(
            "update",
            kind,
            BaselineError("baseline_missing", "基线不存在，先执行 init", path=path.rel),
            path=path,
        )
    baseline = load_baseline(path.path, kind, spec=spec)
    missing = _platform_missing(baseline, spec)
    if missing:
        return _error_result(
            "update", kind,
            BaselineError("platform_missing", f"基线缺少平台键：{'、'.join(missing)}",
                          path=path.rel,
                          details={"missing_platform_keys": missing, "kind": kind}),
            path=path,
        )
    draft = _build_draft(root, spec)
    current_env = env_fingerprint(root)
    decision = rerecord_decision(baseline, current_env) or _evaluate_ratchet(
        spec, baseline, draft
    )
    if not decision.ok and not decision.can_update:
        return (
            {"ok": False, "command": "guards baseline update", "kind": kind,
             "reason": decision.reason, "message": decision.message, "path": path.rel,
             "legacy_path": path.legacy, "decision": decision.as_dict(),
             "next_action": NEXT_ACTION_BASELINE_RATCHET_CONFLICT},
            1,
        )
    stamp = _now_after(str(baseline.get("updated_at") or ""))
    created_at = str(baseline.get("created_at") or stamp)
    data = _baseline_payload(
        spec, draft, root=root, created_at=created_at, updated_at=stamp, reason=reason.strip()
    )
    try:
        _write_atomic(path.path, data)
    except OSError as exc:
        return (
            {
                "ok": False,
                "command": "guards baseline update",
                "kind": kind,
                "reason": "write_failed",
                "path": path.rel,
                "message": f"{type(exc).__name__}: {exc}",
            },
            1,
        )
    return (
        {
            "ok": True,
            "command": "guards baseline update",
            "kind": kind,
            "written": True,
            "path": path.rel,
            "legacy_path": path.legacy,
            "reason": reason.strip(),
            "decision": decision.as_dict(),
            "warnings": [dict(item) for item in decision.warnings],
            "baseline": data,
        },
        0,
    )


def run_baseline(
    project_root: str | Path,
    *,
    command: str,
    kind: str,
    path: str | None = None,
    force: bool = False,
    reason: str = "",
) -> tuple[dict[str, Any], int]:
    """执行 ``init`` / ``check`` / ``update``（CLI 与单测共用同一入口）。"""
    root = Path(project_root)
    if command not in ("init", "check", "update"):
        return (
            {
                "ok": False,
                "command": f"guards baseline {command}",
                "reason": "unknown_command",
                "message": f"未知基线命令：{command}",
            },
            1,
        )
    if kind == "all":
        if command != "check":
            return (
                {
                    "ok": False,
                    "command": f"guards baseline {command}",
                    "reason": "unknown_kind",
                    "message": "--kind all 仅用于 check",
                },
                1,
            )
        results: list[dict[str, Any]] = []
        ok = True
        for name in baseline_kind_names():
            spec = get_baseline_kind(name)
            if spec is None:
                continue
            if not spec.available:
                results.append(
                    {
                        "ok": True,
                        "kind": name,
                        "reason": "skipped",
                        "message": "该 kind 的构建器尚未注册",
                    }
                )
                continue
            try:
                item, code = _check_one(root, name, override=None)
            except BaselineError as exc:
                item = {
                    "ok": False,
                    "kind": name,
                    **exc.as_dict(),
                }
                code = 1
            results.append(item)
            ok = ok and code == 0
        return (
            {
                "ok": ok,
                "command": "guards baseline check",
                "kind": "all",
                "results": results,
            },
            0 if ok else 1,
        )
    if get_baseline_kind(kind) is None:
        return (
            {
                "ok": False,
                "command": f"guards baseline {command}",
                "kind": kind,
                "reason": "unknown_kind",
                "message": f"未知基线 kind：{kind}",
            },
            1,
        )
    try:
        if command == "init":
            return _init_one(root, kind, override=path, force=force, reason=reason)
        if command == "update":
            return _update_one(root, kind, override=path, reason=reason)
        return _check_one(root, kind, override=path)
    except BaselineError as exc:
        resolved: BaselinePath | None = None
        try:
            spec = get_baseline_kind(kind)
            if spec is not None:
                resolved = resolve_baseline_path(root, kind, override=path)
        except BaselineError:
            resolved = None
        return _error_result(command, kind, exc, path=resolved)


def register_baseline_kind(kind: BaselineKind) -> None:
    """注册/替换一个 kind 的构建与棘轮实现（后注册者胜出）。"""
    if not _KIND_RE.match(kind.name):
        raise BaselineError("invalid_kind", f"非法 kind 名：{kind.name}")
    default_rel = _normalize_rel(kind.default_rel, field_name="default_rel")
    legacy = tuple(_normalize_rel(item, field_name="legacy_rel") for item in kind.legacy_rels)
    _REGISTRY[kind.name] = BaselineKind(
        name=kind.name,
        default_rel=default_rel,
        legacy_rels=legacy,
        build=kind.build,
        ratchet=kind.ratchet,
        platform_keys=tuple(kind.platform_keys),
    )


def unregister_baseline_kind(name: str) -> None:
    """移除注册（测试/嵌入用）；内置 kind 被移除后可用同名重新注册。"""
    _REGISTRY.pop(name, None)


def _ensure_kind_loaded(name: str) -> None:
    """按需调用对应 guard 模块的注册器，补上构建/棘轮回调。

    内置 kind 的 build/ratchet 由各自的 ``host-guard-*`` 卡注册（如 census 在
    ``orchd.guards.census_baseline``）。CLI 进程不必预先 import 全部 guard；首次
    解析到该 kind 时触发一次，导入/注册失败保留 ``baseline_kind_unavailable``
    结构化失败。
    """
    loader = _KIND_LOADERS.get(name)
    if loader is None:
        return
    try:
        loader()
    except Exception:  # noqa: BLE001 - 子模块缺失/导入失败 ⇒ 维持 unavailable
        return


def get_baseline_kind(name: str) -> BaselineKind | None:
    spec = _REGISTRY.get(name)
    if spec is not None and not spec.available:
        _ensure_kind_loaded(name)
        spec = _REGISTRY.get(name)
    return spec


def baseline_kind_names() -> tuple[str, ...]:
    return tuple(_REGISTRY)
