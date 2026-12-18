from __future__ import annotations
from orchd.surfaces_refresh import SurfaceSpec
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from orchd.errors import ErrorCode, OrchdError

SURFACE_MODES: tuple[str, ...] = ("fragments", "generated", "serial", "snapshot")
DEFAULT_SURFACE_NAME = "changelog"
SURFACE_CONFIG_REL = ".orchd/shared/surfaces.json"
SCHEMA_VERSION = 1
FRAGMENT_ENCODING = "utf-8"
_CHANGELOG_CATEGORIES: tuple[str, ...] = (
    "added",
    "changed",
    "deprecated",
    "removed",
    "fixed",
    "security",
)
_CHANGELOG_SECTIONS: Mapping[str, str] = {
    "added": "### Added",
    "changed": "### Changed",
    "deprecated": "### Deprecated",
    "removed": "### Removed",
    "fixed": "### Fixed",
    "security": "### Security",
}
_DEFAULT_ENTRY_TEMPLATE = "- {task_id}：{summary}"
DEFAULT_SURFACES_RAW: Mapping[str, Mapping[str, Any]] = {
    DEFAULT_SURFACE_NAME: {
        "mode": "fragments",
        "path": "CHANGELOG.md",
        "dir": "changelog.d",
        "filename": "{task_id}.{category}.md",
        "categories": _CHANGELOG_CATEGORIES,
        "entry": _DEFAULT_ENTRY_TEMPLATE,
        "anchor": "## [Unreleased]",
        "sections": _CHANGELOG_SECTIONS,
    },
    "file_census": {
        "mode": "generated",
        "path": "file-census-baseline.json",
        "generator": "file_census",
        # 增量面：任务分支只写 census.d/<task>.json，merge 点由生成器重写基线后删除。
        "delta_dir": ".orchd/shared/census.d",
        "materialize": "file_census:write",
    },
    # 共享面 snapshot 正式面：任务分支只写 deps.d/<task>.json，merge 点由引擎
    # 物化写 deps.json（写集经 ``engine_managed_writes`` 三处同源判定）。
    "deps": {
        "mode": "snapshot",
        "path": ".orchd/shared/deps.json",
        "delta_dir": ".orchd/shared/deps.d",
        "generator": "deps",
        "materialize": "deps:write",
        # deps-conventions 块随 deps.json 漂移：merge 点与主产物同事务刷新，
        # 不再要求任务分支声明 serial 面（E010 不变）。
        "companions": [".orchd/shared/conventions.md"],
    },
    "dependency_graph": {
        "mode": "generated",
        "path": "docs/_generated/dependency-graph.md",
        "generator": "docsgen",
    },
    "conventions": {"mode": "serial", "path": ".orchd/shared/conventions.md", "required": False},
    "user_manual": {"mode": "serial", "path": "docs/user-manual.md", "required": False},
    "skill": {"mode": "serial", "path": ".orchd/SKILL.md", "required": False},
}
_SPEC_KEYS = frozenset(
    {
        "mode",
        "path",
        "dir",
        "filename",
        "categories",
        "entry",
        "anchor",
        "sections",
        "generator",
        "required",
        "companions",
        "delta_dir",
        "materialize",
    }
)

def _wrap(name):
    def call(*a, **k):
        from orchd import surfaces as _m
        return getattr(_m, name)(*a, **k)
    return call

surface = _wrap("surface")

def _error(message: str, **details: Any) -> OrchdError:
    """构造注册表/片段域的 ``E007``（details 恒带 ``rule`` 便于分流）。"""
    return OrchdError(ErrorCode.E007, message, [{"rule": "surface_config", **details}])

def _normalize_rel(value: Any, *, field_name: str, which: str) -> str:
    """规范化仓库相对路径（POSIX、禁绝对路径/盘符/``..``/空段）。"""
    if not isinstance(value, str) or not value.strip():
        raise _error(f"落地面 '{which}' 的 {field_name} 必须是非空字符串")
    normalized = value.strip().replace("\\", "/")
    if normalized.startswith("/") or ":" in normalized:
        raise _error(f"落地面 '{which}' 的 {field_name} 必须是仓库相对路径：{value!r}")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        raise _error(f"落地面 '{which}' 的 {field_name} 非法（空或含 '..'）：{value!r}")
    return "/".join(parts)

def _coerce_categories(value: Any, *, which: str) -> tuple[str, ...]:
    if isinstance(value, str):
        raise _error(f"落地面 '{which}' 的 categories 必须是数组，不是字符串")
    if not isinstance(value, (list, tuple)):
        raise _error(f"落地面 '{which}' 的 categories 必须是数组")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _error(f"落地面 '{which}' 的 categories 含非法项：{item!r}")
        name = item.strip()
        if "/" in name or "\\" in name or name in (".", ".."):
            raise _error(
                f"落地面 '{which}' 的 categories 不能含路径分隔符：{name!r}"
            )
        if name in out:
            raise _error(f"落地面 '{which}' 的 categories 重复：{name!r}")
        out.append(name)
    if not out:
        raise _error(f"落地面 '{which}' 的 categories 不能为空（fragments 模式必填）")
    return tuple(out)

def _coerce_sections(value: Any, *, which: str) -> Mapping[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise _error(f"落地面 '{which}' 的 sections 必须是对象")
    out: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str) or not item.strip():
            raise _error(f"落地面 '{which}' 的 sections 含非法项：{key!r}")
        out[key] = item.strip()
    return out

def _spec_from_raw(
    name: str,
    raw: Mapping[str, Any],
    base: Mapping[str, Any] | None = None,
) -> SurfaceSpec:
    """由原始 dict（叠加 base 默认值）构造并校验一个 :class:`SurfaceSpec`。"""
    if not isinstance(name, str) or not name.strip():
        raise _error("落地面名必须是非空字符串")
    if not isinstance(raw, Mapping):
        raise _error(f"落地面 '{name}' 的定义必须是对象")
    merged: dict[str, Any] = dict(base or {})
    merged.update(raw)
    # 宿主把面改成另一种 mode 时，未显式声明的 mode 专属字段不得从默认面继承
    # （否则 snapshot/generated 的 delta_dir/materialize 会残留在 serial 面上，
    # 仍被 engine_managed_writes 当作引擎物化面）。
    base_mode = (base or {}).get("mode")
    if base_mode is not None and merged.get("mode") != base_mode:
        for key in ("delta_dir", "materialize", "companions"):
            if key not in raw:
                merged.pop(key, None)
    unknown = sorted(set(merged) - _SPEC_KEYS)
    if unknown:
        raise _error(
            f"落地面 '{name}' 存在未知字段：{', '.join(unknown)}"
            f"（已知：{', '.join(sorted(_SPEC_KEYS))}）"
        )
    mode = merged.get("mode")
    if mode not in SURFACE_MODES:
        raise _error(
            f"落地面 '{name}' 的 mode 非法：{mode!r}（可选：{', '.join(SURFACE_MODES)}）"
        )
    path = _normalize_rel(merged.get("path"), field_name="path", which=name)
    dir_rel: str | None = None
    if merged.get("dir") is not None:
        dir_rel = _normalize_rel(merged.get("dir"), field_name="dir", which=name)
    filename = merged.get("filename")
    if filename is not None and not isinstance(filename, str):
        raise _error(f"落地面 '{name}' 的 filename 必须是字符串")
    entry = merged.get("entry")
    if entry is not None and not isinstance(entry, str):
        raise _error(f"落地面 '{name}' 的 entry 必须是字符串")
    anchor = merged.get("anchor")
    if anchor is not None and not isinstance(anchor, str):
        raise _error(f"落地面 '{name}' 的 anchor 必须是字符串")
    generator = merged.get("generator")
    if generator is not None and (not isinstance(generator, str) or not generator.strip()):
        raise _error(f"落地面 '{name}' 的 generator 必须是非空字符串")
    delta_dir: str | None = None
    if merged.get("delta_dir") is not None:
        delta_dir = _normalize_rel(merged.get("delta_dir"), field_name="delta_dir", which=name)
    materialize = merged.get("materialize")
    if materialize is not None and (
        not isinstance(materialize, str) or not materialize.strip()
    ):
        raise _error(f"落地面 '{name}' 的 materialize 必须是非空字符串")
    required = merged.get("required", True)
    if not isinstance(required, bool):
        raise _error(f"落地面 '{name}' 的 required 必须是布尔值")
    companions: tuple[str, ...] = ()
    raw_companions = merged.get("companions")
    if raw_companions is not None:
        if isinstance(raw_companions, str) or not isinstance(raw_companions, (list, tuple)):
            raise _error(f"落地面 '{name}' 的 companions 必须是数组")
        normalized_companions: list[str] = []
        for item in raw_companions:
            if not isinstance(item, str) or not item.strip():
                raise _error(
                    f"落地面 '{name}' 的 companions 含非法项：{item!r}"
                )
            normalized_companions.append(
                _normalize_rel(item, field_name="companions", which=name)
            )
        companions = tuple(normalized_companions)
    categories = (
        _coerce_categories(merged.get("categories"), which=name)
        if merged.get("categories") is not None
        else ()
    )
    return SurfaceSpec(
        name=name.strip(),
        mode=mode,
        path=path,
        dir=dir_rel,
        filename=filename or "{task_id}.{category}.md",
        categories=categories,
        entry=entry or _DEFAULT_ENTRY_TEMPLATE,
        anchor=anchor,
        sections=_coerce_sections(merged.get("sections"), which=name),
        generator=generator.strip() if isinstance(generator, str) else None,
        required=required,
        delta_dir=delta_dir,
        materialize=materialize.strip() if isinstance(materialize, str) else None,
        companions=companions,
    )
def default_surfaces() -> dict[str, SurfaceSpec]:
    """返回引擎内置默认注册表（每次新副本，调用方可安全修改返回值）。"""
    return {
        name: _spec_from_raw(name, raw, None) for name, raw in DEFAULT_SURFACES_RAW.items()
    }
def validate_surfaces(specs: Mapping[str, SurfaceSpec]) -> None:
    """整体校验注册表（模式字段、路径包含关系、模板占位符、重复路径）。"""
    if not isinstance(specs, Mapping) or not specs:
        raise _error("落地面注册表不能为空")
    seen_paths: dict[str, str] = {}
    for name, spec in specs.items():
        if not isinstance(spec, SurfaceSpec):
            raise _error(f"落地面 '{name}' 不是 SurfaceSpec：{type(spec).__name__}")
        if spec.name != name:
            raise _error(f"落地面键与自身 name 不一致：'{name}' vs '{spec.name}'")
        if spec.mode not in SURFACE_MODES:
            raise _error(
                f"落地面 '{name}' 的 mode 非法：{spec.mode!r}"
                f"（可选：{', '.join(SURFACE_MODES)}）"
            )
        normalized = _normalize_rel(spec.path, field_name="path", which=name)
        if normalized != spec.path:
            raise _error(f"落地面 '{name}' 的 path 未规范化：{spec.path!r}")
        owner = seen_paths.get(spec.path)
        if owner is not None:
            raise _error(f"落地面 '{name}' 与 '{owner}' 声明了同一路径：{spec.path}")
        seen_paths[spec.path] = name
        if spec.mode == "fragments":
            if not spec.dir:
                raise _error(f"落地面 '{name}' 是 fragments 模式，必须声明 dir")
            if not spec.categories:
                raise _error(f"落地面 '{name}' 是 fragments 模式，必须声明 categories")
            if spec.dir == spec.path or spec.dir.startswith(spec.path + "/"):
                raise _error(f"落地面 '{name}' 的 dir 不得位于 path 内：{spec.dir} vs {spec.path}")
            if spec.path.startswith(spec.dir + "/"):
                raise _error(
                    f"落地面 '{name}' 的 path 不得位于 dir 内：{spec.path} vs {spec.dir}"
                )
            if "{task_id}" not in spec.filename or "{category}" not in spec.filename:
                raise _error(
                    f"落地面 '{name}' 的 filename 必须同时含 {{task_id}} 与 {{category}}："
                    f"{spec.filename!r}"
                )
            if "/" in spec.filename or "\\" in spec.filename:
                raise _error(f"落地面 '{name}' 的 filename 不得含路径分隔符：{spec.filename!r}")
            if "{summary}" not in spec.entry:
                raise _error(f"落地面 '{name}' 的 entry 必须含 {{summary}}：{spec.entry!r}")
            if "{task_id}" not in spec.entry:
                raise _error(f"落地面 '{name}' 的 entry 必须含 {{task_id}}：{spec.entry!r}")
            unknown_sections = sorted(set(spec.sections) - set(spec.categories))
            if unknown_sections:
                raise _error(
                    f"落地面 '{name}' 的 sections 含未知分类：{', '.join(unknown_sections)}"
                )
        elif spec.mode in ("generated", "snapshot"):
            if spec.mode == "generated" and not spec.generator:
                raise _error(f"落地面 '{name}' 是 generated 模式，必须声明 generator")
            if spec.mode == "snapshot":
                if not spec.delta_dir:
                    raise _error(f"落地面 '{name}' 是 snapshot 模式，必须声明 delta_dir")
                if not spec.materialize:
                    raise _error(f"落地面 '{name}' 是 snapshot 模式，必须声明 materialize")
            if spec.delta_dir is not None:
                if spec.delta_dir == spec.path:
                    raise _error(
                        f"落地面 '{name}' 的 delta_dir 不得与 path 相同：{spec.delta_dir}")
                if spec.delta_dir.startswith(spec.path + "/") or spec.path.startswith(
                    spec.delta_dir + "/"
                ):
                    raise _error(
                        f"落地面 '{name}' 的 delta_dir 与 path 不得互相包含："
                        f"{spec.delta_dir} vs {spec.path}"
                    )
            if spec.materialize is not None:
                if not spec.delta_dir:
                    raise _error(
                        f"落地面 '{name}' 声明了 materialize 却缺少 delta_dir")
                if ":" not in spec.materialize:
                    raise _error(
                        f"落地面 '{name}' 的 materialize 必须是 '<generator>:<action>'："
                        f"{spec.materialize!r}"
                    )
        # serial：无额外必填字段。
        seen_companions: set[str] = set()
        for companion in spec.companions:
            if companion == spec.path:
                raise _error(
                    f"落地面 '{name}' 的 companion 不得是主产物自身：{companion}")
            if spec.delta_dir and (
                companion == spec.delta_dir
                or companion.startswith(spec.delta_dir + "/")
            ):
                raise _error(
                    f"落地面 '{name}' 的 companion 不得位于增量目录：{companion}")
            if companion in seen_companions:
                raise _error(
                    f"落地面 '{name}' 重复声明 companion：{companion}")
            seen_companions.add(companion)
def _read_json_object(path: Path, *, what: str) -> Mapping[str, Any]:
    try:
        raw_text = path.read_text(encoding=FRAGMENT_ENCODING)
    except (OSError, UnicodeDecodeError) as exc:
        raise _error(f"{what}不可读：{path}", path=str(path), detail=str(exc)) from exc
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise _error(f"{what}不是合法 JSON：{path}", path=str(path), detail=str(exc)) from exc
    if not isinstance(payload, Mapping):
        raise _error(f"{what}必须是 JSON 对象：{path}", path=str(path))
    return payload
def _with_config_path(
    exc: OrchdError,
    config_path: Path,
    *,
    surface: str | None = None,
) -> OrchdError:
    """给注册表校验错误补 ``path``（可选 ``surface``）细节，便于按条目定位。"""
    details = [dict(item) for item in (exc.details or ()) if isinstance(item, Mapping)]
    if not details:
        details = [{"rule": "surface_config"}]
    for item in details:
        item.setdefault("path", str(config_path))
        if surface is not None:
            item.setdefault("surface", surface)
    return OrchdError(exc.code, exc.message, details)
def _host_surfaces(project_root: Path, config_rel: str) -> Mapping[str, Mapping[str, Any]]:
    """读取宿主覆盖注册表；缺失时返回空映射（内置默认即生效）。"""
    path = project_root / config_rel
    if not path.exists():
        return {}
    payload = _read_json_object(path, what="宿主落地面注册表")
    version = payload.get("schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise _error(
            f"宿主落地面注册表 schema_version 不受支持：{version!r}（期望 {SCHEMA_VERSION}）",
            path=str(path),
        )
    surfaces = payload.get("surfaces")
    if not isinstance(surfaces, Mapping):
        raise _error("宿主落地面注册表缺少 surfaces 对象", path=str(path))
    out: dict[str, Mapping[str, Any]] = {}
    for name, raw in surfaces.items():
        if not isinstance(name, str) or not name.strip():
            raise _error("宿主落地面注册表的键必须是非空字符串", path=str(path))
        if not isinstance(raw, Mapping):
            raise _error(f"宿主落地面 '{name}' 的定义必须是对象", path=str(path))
        out[name] = raw
    return out
def _default_fragment_dir(changelog_rel: str) -> str:
    """由 CHANGELOG 路径推导片段目录：``<父目录>/changelog.d``（无父目录时 ``changelog.d``）。"""
    parent = _path_parent(changelog_rel)
    return f"{parent}/changelog.d" if parent else "changelog.d"
def _path_parent(rel: str) -> str:
    if "/" not in rel:
        return ""
    return rel.rsplit("/", 1)[0]
def _legacy_changelog_rel(project_root: Path) -> str | None:
    """读取宿主旧口径 ``guards.docs.changelog``（缺失/非法一律返回 None，由 guard 侧留痕）。"""
    try:
        from orchd.guards import load_guards_config
        from orchd.guards.docs import DocsGuardConfigError, parse_policy
    except ImportError:  # pragma: no cover - 守卫包缺席属残缺安装
        return None
    try:
        config = load_guards_config(project_root)
    except Exception:  # noqa: BLE001 - 守卫配置是否合法由 guards 域报，不阻断落地面读取
        return None
    # 旧口径只在**显式声明**时参与合并（设计 §4.1 优先级）：
    # guards.json 缺文件时 load_guards_config 会返回全 off 视图（entries 齐全但
    # 全是默认值），若照单全收会把默认 CHANGELOG.md 当成宿主显式口径，从而与
    # 仅配置 .orchd/shared/surfaces.json 的宿主冲突（spec 审查 AC1）。
    if not config.present or "docs" not in config.declared:
        return None
    for entry in config.entries:
        if entry.name != "docs":
            continue
        if "changelog" not in entry.options:
            return None
        try:
            policy = parse_policy(entry.options)
        except DocsGuardConfigError:
            return None
        return policy.changelog_rel
    return None
def load_surfaces(
    project_root: Path | str,
    *,
    changelog_rel: str | None = None,
    config_rel: str = SURFACE_CONFIG_REL,
) -> dict[str, SurfaceSpec]:
    """加载并校验落地面注册表（默认 + 宿主覆盖 + 旧 ``guards.docs.changelog`` 兼容）。
    Args:
        project_root: 仓库根。
        changelog_rel: 调用方显式指定的 CHANGELOG 路径（覆盖注册表口径；用于宿主
            guard 与审计传参）。
        config_rel: 宿主注册表相对路径（测试可注入）。
    Returns:
        面名 → :class:`SurfaceSpec` 的字典（含全部默认面）。
    Raises:
        OrchdError: ``E007`` 注册表非法（含新旧配置冲突）。
    """
    root = Path(project_root)
    config_path = root / config_rel
    raw_surfaces = _host_surfaces(root, config_rel)
    specs = default_surfaces()
    for name, raw in raw_surfaces.items():
        try:
            specs[name] = _spec_from_raw(name, raw, DEFAULT_SURFACES_RAW.get(name))
        except OrchdError as exc:
            raise _with_config_path(exc, config_path, surface=name) from exc
    host_changelog = raw_surfaces.get(DEFAULT_SURFACE_NAME)
    if (
        isinstance(host_changelog, Mapping)
        and host_changelog.get("path") is not None
        and "dir" not in host_changelog
    ):
        changelog = specs[DEFAULT_SURFACE_NAME]
        derived_dir = _default_fragment_dir(changelog.path)
        if changelog.mode == "fragments" and changelog.dir != derived_dir:
            specs[DEFAULT_SURFACE_NAME] = _spec_replaced(changelog, dir=derived_dir)
    legacy = _legacy_changelog_rel(root)
    if legacy is not None:
        legacy = _normalize_rel(legacy, field_name="changelog", which="guards.docs")
        host_changelog = raw_surfaces.get(DEFAULT_SURFACE_NAME, {})
        host_explicit_path = (
            host_changelog.get("path") if isinstance(host_changelog, Mapping) else None
        )
        if host_explicit_path is not None:
            host_path = _normalize_rel(
                host_explicit_path, field_name="path", which=DEFAULT_SURFACE_NAME
            )
            if host_path != legacy:
                raise _error(
                    "宿主落地面注册表与旧 guards.docs.changelog 声明的 CHANGELOG 路径冲突："
                    f"{host_path!r} vs {legacy!r}",
                    path=str(root / config_rel),
                )
        changelog = specs[DEFAULT_SURFACE_NAME]
        if changelog.mode == "fragments" and changelog.path != legacy:
            dir_rel = changelog.dir
            if not (isinstance(host_changelog, Mapping) and "dir" in host_changelog):
                dir_rel = _default_fragment_dir(legacy)
            specs[DEFAULT_SURFACE_NAME] = _spec_replaced(changelog, path=legacy, dir=dir_rel)
    if changelog_rel is not None:
        explicit = _normalize_rel(changelog_rel, field_name="changelog_rel", which="caller")
        changelog = specs[DEFAULT_SURFACE_NAME]
        if changelog.mode == "fragments" and changelog.path != explicit:
            host_changelog = raw_surfaces.get(DEFAULT_SURFACE_NAME, {})
            dir_rel = changelog.dir
            if not (isinstance(host_changelog, Mapping) and "dir" in host_changelog):
                dir_rel = _default_fragment_dir(explicit)
            specs[DEFAULT_SURFACE_NAME] = _spec_replaced(changelog, path=explicit, dir=dir_rel)
    try:
        validate_surfaces(specs)
    except OrchdError as exc:
        raise _with_config_path(exc, config_path) from exc
    return specs
def _spec_replaced(spec: SurfaceSpec, **changes: Any) -> SurfaceSpec:
    """``dataclasses.replace`` 的薄包装（集中一处，便于类型检查）。"""
    from dataclasses import replace
    return replace(spec, **changes)
