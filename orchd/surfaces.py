"""共享落地面（shared surface）注册表与片段协议。

设计基线见 ``docs/shared-surfaces.md``（task-shared-surface-engine 首落）：
「同一个文件被几十个任务串行声明」的根因是**任务直接编辑共享文件**。解法不是放宽
冲突检测，而是把共享文件改成「落地面」：引擎在 done 期代任务写**片段**，发布前统一
装配为主文件；生成面（由脚本产出的文件）与串行面（必须整文件声明的少数文件）只登记、
不拆分。

本模块是引擎侧唯一真源：

- **注册表**：内置默认面 + 宿主 ``.orchd/shared/surfaces.json`` 覆盖 + 兼容旧
  ``guards.docs.changelog``（宿主带旧配置升级不失效）；四档模式
  ``fragments`` / ``generated`` / ``serial`` / ``snapshot``；
- **片段协议**：``<dir>/<task_id>.<category>.md``，内容为单条
  ``- <task_id>：<summary>``（一行一变更点、≤150 字符；全角分号与 ASCII 冒号等价，
  不再列入禁用字符），由引擎渲染/校验/
  写盘，LLM 不手写片段；
- **扫描判据**：:func:`recorded` / :func:`count_rows` / :func:`scan_surface`，供 done 期
  E039 预检（``orchd.onboard.lifecycle.guards._guard_landing_precheck``）、merge 后审计
  （``orchd.report.audit.changelog_landing_scan``）与宿主 guard ``docs`` 共用同源口径。

纪律：注册表非法一律 ``E007`` 报错（fail-closed，不静默降级）；写盘只发生在
:func:`write_fragment` / :func:`write_entries`（done 期）与 S2a 的 ``surfaces assemble``；
片段目录由引擎管理，其余进程只读扫描。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode, OrchdError

#: 三档落地面模式（顺序即文档顺序）。
SURFACE_MODES: tuple[str, ...] = ("fragments", "generated", "serial", "snapshot")

#: 生成器逻辑 id → 引擎内置生成命令。注册表只写逻辑 id，宿主不能执行任意命令。
GENERATOR_COMMANDS: dict[str, str] = {
    "file_census": "python scripts/file_census.py --write",
    "docsgen": "python -m orchd docs",
}

def generator_command(generator: str | None) -> str | None:
    """把注册表里的生成器逻辑 id 映射为引擎内置命令（未知 id 返回 None）。"""
    if not generator:
        return None
    return GENERATOR_COMMANDS.get(generator.strip())


def declaration_fix_command(task_id: str, *, mode: str, path: str,
                            delta_dir: str | None = None,
                            generator: str | None = None,
                            reason: str | None = None) -> str:
    """表面声明违规的**修复命令单一真源**（task-design-amend-single-source AC2）。

    gate/rules.py、declarations.py 准入详情、surfaces 错误响应共用本 helper——
    四种 mode 各自的修复形态与 ``_surface_admission_gate`` 的准入规则一一对应
    （生成的命令喂回闸门不再被同类 reason 拒绝）：

    - ``fragments``：``--exempt-files`` + ``--allow-shared-write`` + ``--reason``
      成对（整文件声明仅串行例外放行）；
    - ``serial``：同 fragments 成对形态（serial 例外 + 非空理由）；
    - ``snapshot``：改写增量通道 ``<delta_dir>/<task>.json``（不声明整文件）；
    - ``generated``：指向生成器命令（产物由生成器重生成）。
    """
    parts = [f"orchd amend --task {task_id}"]
    if mode == "snapshot":
        target = f"{delta_dir.rstrip('/')}/{task_id}.json" if delta_dir else \
            f".orchd/shared/deps.d/{task_id}.json"
        parts.append(f"--files-to-edit {target}")
        parts.append(f'--reason "snapshot 面改写增量（原误声明 {path}）"')
        return " ".join(parts)
    if mode == "generated":
        # 纯可执行命令（生成器入口）；「生成后补登 files_to_edit」属流程提示，
        # 由调用方 hint 字段承载（AC2 返工：usage 必须是可直接执行的命令）。
        return generator_command(generator) or (
            "python -m orchd docs write --changed <真源路径>")
    # fragments / serial：成对声明（exempt + allow-shared-write + reason）
    parts.append(f"--exempt-files {path}")
    parts.append(f"--allow-shared-write {path}")
    if reason:
        quoted = reason if not any(ch in reason for ch in ' \t"\'') \
            else '"' + reason.replace('"', '\\"') + '"'
        parts.append(f"--reason {quoted}")
    else:
        parts.append('--reason "共享面串行例外（成对声明）"')
    return " ".join(parts)

#: 默认落地面名（CHANGELOG）。
DEFAULT_SURFACE_NAME = "changelog"

#: 宿主覆盖注册表的仓库相对路径。
SURFACE_CONFIG_REL = ".orchd/shared/surfaces.json"

#: 宿主注册表 schema 版本。
SCHEMA_VERSION = 1

#: 片段单行最大字符数（含 ``- task-xxx：`` 前缀）。
MAX_ENTRY_CHARS = 150

#: 同任务片段已存在时的处理策略（done ``--changelog-collision``）。
COLLISION_ERROR = "error"
COLLISION_REPLACE = "replace"
COLLISION_APPEND = "append"
COLLISION_POLICIES: tuple[str, ...] = (
    COLLISION_ERROR,
    COLLISION_REPLACE,
    COLLISION_APPEND,
)

#: collision 处理动作的审计流（相对运行时根；JSONL 追加写）。
COLLISION_AUDIT_FILENAME = "surface-collisions.jsonl"

#: 片段文件编码（UTF-8，无 BOM）。
FRAGMENT_ENCODING = "utf-8"

#: 默认 CHANGELOG 分类（与 Keep a Changelog 的六个 section 对齐）。
_CHANGELOG_CATEGORIES: tuple[str, ...] = (
    "added",
    "changed",
    "deprecated",
    "removed",
    "fixed",
    "security",
)

#: 分类 → section 标题（装配时按此分组；S2a 使用）。
_CHANGELOG_SECTIONS: Mapping[str, str] = {
    "added": "### Added",
    "changed": "### Changed",
    "deprecated": "### Deprecated",
    "removed": "### Removed",
    "fixed": "### Fixed",
    "security": "### Security",
}

#: 片段行模板（``：`` 为全角冒号，与 CHANGELOG 现存行一致）。
_DEFAULT_ENTRY_TEMPLATE = "- {task_id}：{summary}"

#: 引擎内置默认落地面（宿主可用 ``.orchd/shared/surfaces.json`` 覆盖/追加）。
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

#: 片段/注册表字段允许键（未知键 fail-closed，防拼写漂移静默生效）。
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

#: ``--surface-entry`` 允许键。
_ENTRY_KEYS = frozenset({"surface", "category", "summary"})

#: 任务号允许形态（做文件名前先校验，防路径穿越）。
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

@dataclass(frozen=True)
class SurfaceSpec:
    """一个落地面的注册表规约（不可变）。

    Attributes:
        name: 面名（注册表键）。
        mode: ``fragments`` / ``generated`` / ``serial``。
        path: 主文件仓库相对 POSIX 路径。
        dir: 片段目录（仅 ``fragments`` 模式；不得与 ``path`` 相同或互相包含）。
        filename: 片段文件模板，必须含 ``{task_id}`` 与 ``{category}``。
        categories: 片段分类白名单（``fragments`` 模式必填）。
        entry: 片段行模板，必须含 ``{task_id}`` 与 ``{summary}``。
        anchor: 装配锚（主文件内插入位置，S2a 使用）。
        sections: 分类 → section 标题映射（S2a 使用）。
        generator: 生成器的逻辑 id（``generated`` 模式必填，由引擎映射到内置命令）。
        required: 面是否强制存在（False 表示宿主可缺省）。
        delta_dir: 增量目录（仓库相对；任务分支只写 ``<delta_dir>/<task_id>.json``，
            merge 点由生成器吸收后删除）。
        materialize: 物化入口 ``<generator>:<action>``（如 ``file_census:write``），
            声明该面的增量如何并入主文件。
        companions: 引擎物化时与主产物同事务刷新的伴随产物（项目内相对路径；
            merge 点与主产物同 commit 提交，E020 受管写集一并放行）。
    """

    name: str
    mode: str
    path: str
    dir: str | None = None
    filename: str = "{task_id}.{category}.md"
    categories: tuple[str, ...] = ()
    entry: str = _DEFAULT_ENTRY_TEMPLATE
    anchor: str | None = None
    sections: Mapping[str, str] = field(default_factory=dict)
    generator: str | None = None
    required: bool = True
    delta_dir: str | None = None
    materialize: str | None = None
    companions: tuple[str, ...] = ()

@dataclass(frozen=True)
class Fragment:
    """一个已通过校验的片段文件。"""

    task_id: str
    category: str
    rel_path: str
    line: str
    text: str

@dataclass(frozen=True)
class FragmentScan:
    """片段目录扫描结果（``invalid`` 为文件名可识别但内容非法的相对路径）。"""

    surface: str
    dir_rel: str
    fragments: Mapping[str, Fragment] = field(default_factory=dict)
    invalid: tuple[str, ...] = ()

@dataclass(frozen=True)
class SurfaceScan:
    """单面扫描结果（读主文件 + 扫片段；``degradation`` 非空表示降级留痕）。"""

    name: str
    mode: str
    path: str
    text: str = ""
    fragments: Mapping[str, Fragment] = field(default_factory=dict)
    fragment_ids: tuple[str, ...] = ()
    unassembled: tuple[str, ...] = ()
    rows: int = 0
    degradation: str | None = None
    detail: str = ""
    invalid: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    degraded: bool = False

@dataclass(frozen=True)
class SurfaceEntry:
    """done 期一条待写片段（已校验：面/任务/分类/摘要/路径/行）。"""

    surface: str
    task_id: str
    category: str
    summary: str
    rel_path: str
    line: str

# ---------------------------------------------------------------------------
# 注册表读取与校验
# ---------------------------------------------------------------------------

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

#: 任务分支禁写的固定路径（注册表面之外）：证据文件 + 生成物目录
#: （目录式覆盖，避免新增生成物漏网）。deps 真源已由 snapshot 面登记，不再重复硬编码。
SNAPSHOT_BLOCKED_FIXED_PATHS: tuple[str, ...] = (
    ".orchd/test_baseline.json", ".orchd/_full_regression.json", "docs/_generated/",
)

#: 路径身份（D8-1）：每个路径只有一个 owner，取值见下方常量。
IDENTITY_GENERATOR = "generator"
IDENTITY_SERIAL = "serial"
IDENTITY_DELTA = "delta"
IDENTITY_SNAPSHOT = "snapshot"
IDENTITY_AGENT = "agent"
PATH_IDENTITIES: tuple[str, ...] = (
    IDENTITY_GENERATOR, IDENTITY_SERIAL, IDENTITY_DELTA,
    IDENTITY_SNAPSHOT, IDENTITY_AGENT,
)

#: 引擎物化提交标记：pre-commit 仅在 bound 主体且该环境变量存在时，
#: 才把 :func:`engine_managed_writes` 并入允许写集。由
#: ``merge_run._commit_materialize`` 在提交子进程中注入（git pre-commit
#: 拿不到提交消息，故以引擎内部标记表达“提交主体”）。
ENGINE_MATERIALIZE_ENV = "ORCHD_SURFACE_MATERIALIZE"


def _normalize_identity_path(value: Any) -> str:
    """身份判定的路径归一（POSIX、去 ``./``、去尾斜杠、casefold）。"""
    key = str(value or "").strip().replace("\\", "/")
    while key.startswith("./"):
        key = key[2:]
    return key.strip("/").casefold()


def _done_sync_paths() -> tuple[str, ...]:
    """docs done 产物路径（真源不可用时返回空元组，不猜身份）。"""
    try:
        from orchd.docs_manifest import done_sync_document_paths
    except Exception:  # noqa: BLE001 - 真源不可用退化为旧口径（不静默放宽）
        return ()
    return tuple(done_sync_document_paths())


def _identity_entries(project_root: Path | str) -> dict[str, tuple[str, str]]:
    """归一路径 → (原始写法, 唯一 owner)（D8-1 单源；插入顺序即优先级）。

    优先级：``delta``（目录前缀）> ``generator``（materialize 面主产物 / companions
    / docs done 产物）> ``serial`` > ``snapshot``（generated/snapshot 面）。同一路径
    命中多面时**先到者胜**，这正是 ``docs/user-manual.md`` 这类「既是 serial 面、
    又被 docs write 当 done 产物」的路径归 ``generator`` 的判据。

    注意：owner 只回答「引擎物化写集归谁」，**不是** agent 禁写判据。禁写集合见
    :func:`snapshot_blocked_paths`（按面模式派生），两者可对同一路径同时成立。
    """
    specs = load_surfaces(project_root)
    owners: dict[str, tuple[str, str]] = {}

    def put(path: Any, owner: str) -> None:
        key = _normalize_identity_path(path)
        if key:
            owners.setdefault(key, (str(path).strip().replace("\\", "/"), owner))

    def put_dir(path: Any, owner: str) -> None:
        key = _normalize_identity_path(path)
        if key:
            owners.setdefault(key + "/", (str(path).strip().replace("\\", "/"), owner))

    for spec in specs.values():
        if spec.delta_dir:
            put_dir(f"{spec.delta_dir.rstrip('/')}/", IDENTITY_DELTA)
    # generator = merge 点物化的面（materialize 声明）及其 companions。
    for spec in specs.values():
        if spec.materialize:
            put(spec.path, IDENTITY_GENERATOR)
            for companion in spec.companions:
                put(companion, IDENTITY_GENERATOR)
    # docs done 产物由 docs write 落盘 → 同一 generator 身份（docs/user-manual.md 归此）。
    for path in _done_sync_paths():
        put(path, IDENTITY_GENERATOR)
    for spec in specs.values():
        if spec.mode == "serial":
            put(spec.path, IDENTITY_SERIAL)
    for spec in specs.values():
        if spec.mode in ("generated", "snapshot"):
            put(spec.path, IDENTITY_SNAPSHOT)
    return owners


def path_identity(project_root: Path | str, rel: Any) -> str:
    """返回单个路径的唯一 owner（D8-1；未注册路径为 ``agent``）。

    Args:
        project_root: 仓库根。
        rel: 仓库相对路径（绝对/反斜杠/``./`` 前缀均归一）。

    Returns:
        ``generator`` / ``serial`` / ``delta`` / ``snapshot`` / ``agent`` 之一。
    """
    key = _normalize_identity_path(rel)
    if key:
        raw = str(rel).strip().replace("\\", "/")
        if Path(raw).is_absolute():
            try:
                key = _normalize_identity_path(
                    Path(raw).resolve().relative_to(Path(project_root).resolve()))
            except ValueError:
                return IDENTITY_AGENT
    if not key:
        return IDENTITY_AGENT
    owners = _identity_entries(project_root)
    for entry, (_display, owner) in owners.items():
        if owner == IDENTITY_DELTA and entry.endswith("/") and key.startswith(entry):
            return IDENTITY_DELTA
    found = owners.get(key)
    return found[1] if found else IDENTITY_AGENT


def engine_managed_write_paths(project_root: Path | str) -> tuple[str, ...]:
    """引擎物化写集（按 identity 派生：generator 路径 ∪ delta 目录前缀）。"""
    owners = _identity_entries(project_root)
    return tuple(
        display for display, owner in owners.values()
        if owner in (IDENTITY_GENERATOR, IDENTITY_DELTA)
    )


def is_engine_managed_write(path: Any, writes: Iterable[str]) -> bool:
    """路径是否属引擎物化写集（精确或 ``dir/`` 目录前缀；与 identity 同口径）。"""
    key = _normalize_identity_path(path)
    if not key:
        return False
    for item in writes:
        entry = _normalize_identity_path(item)
        if not entry:
            continue
        if str(item).strip().replace("\\", "/").endswith("/"):
            base = entry.rstrip("/")
            if key == base or key.startswith(base + "/"):
                return True
            continue
        if key == entry:
            return True
    return False


def snapshot_blocked_paths(project_root: Path | str) -> tuple[str, ...]:
    """任务分支禁写路径（generated/snapshot 面主产物 + 证据文件）。

    名单按**面模式**派生（注册表单一真源），而不是按 ``path_identity`` 的唯一
    owner：snapshot 面主产物（如 ``.orchd/shared/deps.json``）既是「merge 点由
    引擎物化」的 generator 路径，也是「任务分支 agent 禁写」的 snapshot 路径。
    两个集合服务不同时点（引擎物化提交 vs agent 提交），交集非空是预期语义；
    把 owner 当互斥判据会让 agent 直接声明/暂存主产物而不被拦截（task-snapshot-
    write-guard 的原始 AC）。

    ``serial`` 面在**声明准入**层只 warning + 建议 ``depends_on``
    （rules/surfaces.md §2），但「声明了却未在本次任务落地」仍走本集合的
    landing 判据（``snapshot_blocked_declared``）——两个闸门时点不同，不可混用。

    - generated / snapshot / serial 面主产物与 ``companions``（agent 禁写）；
    - docs done 产物（``_done_sync_paths``）：由 docs write 落盘，agent 禁写；
    - :data:`SNAPSHOT_BLOCKED_FIXED_PATHS`：证据文件与生成物目录。
    """
    specs = load_surfaces(project_root)
    entries: list[str] = []
    for spec in specs.values():
        if spec.mode in ("generated", "snapshot", "serial"):
            entries.append(spec.path)
        entries.extend(spec.companions)
    entries.extend(_done_sync_paths())
    entries.extend(SNAPSHOT_BLOCKED_FIXED_PATHS)
    return tuple(dict.fromkeys(entries))

def engine_managed_writes(project_root: Path | str) -> tuple[str, ...]:
    """引擎物化写集单一真源（pre-commit / done 提交 / 越界守卫三处消费）。

    派生自 :func:`path_identity` 的登记表：``generator`` 身份的精确路径（generated
    面主产物 / companions / docs done 产物）+ ``delta`` 目录前缀（按目录前缀放行
    ``<delta_dir>/<task>.json``）。任务分支的 agent 主体不得写这些路径；merge 点的
    引擎物化提交（``ENGINE_MATERIALIZE_ENV`` 标记 + bound 主体）按全集合放行。
    """
    return engine_managed_write_paths(project_root)


def task_delta_files(project_root: Path | str, task_id: str) -> tuple[str, ...]:
    """本任务已落盘的增量文件（仓库相对路径，``<delta_dir>/<task_id>.json``）。

    增量面在 :func:`engine_managed_writes` 里是「目录前缀放行」——越界守卫允许
    agent 写，但**不要求声明**；而 merge 点 materialize 只读主工作树增量目录，
    未进任务提交的未跟踪增量会静默蒸发（task-delta-integrity 实证：A5 增量只
    存在于回收 rescue 分支）。故 done 的自动提交清单必须把它们兜住：本函数是
    那份清单的唯一派生点（遍历注册表，不硬编码 deps.d / census.d 名单）。
    """
    if not task_id:
        return ()
    specs = load_surfaces(project_root)
    found: list[str] = []
    for spec in specs.values():
        if not spec.delta_dir:
            continue
        rel = f"{spec.delta_dir.rstrip('/')}/{task_id}.json"
        if (Path(project_root) / rel).is_file():
            found.append(rel)
    return tuple(dict.fromkeys(found))

def task_engine_writes(project_root: Path | str, task_id: str) -> tuple[str, ...]:
    """本任务可写的引擎产物精确路径（写权限唯一真源）。

    = 本任务已落盘的增量文件（:func:`task_delta_files`，精确到
    ``<delta_dir>/<task_id>.json``）∪ docs done 产物（``done_sync_document_paths``）。

    **不含** ``delta_dir/`` 目录前缀，也不含 ``spec.path`` 主产物（``deps.json`` /
    ``file-census-baseline.json``）：主产物只能由 merge 点 materialize 写，目录前缀
    会让 ``deps.d/<other-task>.json`` 一并放行。pre-commit E020 允许面、done 自动
    提交清单、done 越界守卫三处统一消费本函数；任一消费点自行扩展都会重新造出
    「可写但不可提交 / 提交但判越界」的双真源。

    Args:
        project_root: 仓库根。
        task_id: 当前任务 id；空值返回空集（不猜身份）。

    Returns:
        仓库相对路径元组（去重、保序）。
    """
    if not task_id:
        return ()
    entries = list(task_delta_files(project_root, task_id))
    done_sync_document_paths: Any = None
    try:
        from orchd.docs_manifest import done_sync_document_paths
    except Exception:  # noqa: BLE001 - 真源不可用退化为仅增量（不静默放宽）
        done_sync_document_paths = None
    if done_sync_document_paths is not None:
        entries.extend(done_sync_document_paths())
    return tuple(dict.fromkeys(entries))

def filter_engine_managed_artifacts(
    paths: Iterable[Any], project_root: Path | str,
) -> list[Any]:
    """从 agent 写集中剔除引擎物化主产物（保留增量目录内的文件）。

    这是 done ``commit_files`` 与越界守卫 ``allowed`` 的共同消费入口；内部仍以
    :func:`engine_managed_writes` 为唯一写集真源。摘除本函数内的派生调用会让
    ``tests/test_surface_snapshot_face.py`` 的 call-level / 功能负控判红。

    docs done 产物例外（task-docs-engine-managed-landing AC1/AC3）：它们在受管
    写集内（pre-commit / materialize 放行），但由 **done 自动提交**（而非 merge
    物化）落库——不在此剔除，否则 AC1 的「产物进入 done 自动提交」被破坏。
    """
    writes = engine_managed_writes(project_root)
    try:
        from orchd.docs_manifest import done_sync_document_paths

        docs_done = {p.replace("\\", "/").casefold()
                     for p in done_sync_document_paths()}
    except Exception:  # noqa: BLE001 - 真源不可用退化为旧剔除口径
        docs_done = set()
    return [
        p for p in paths
        if (not is_engine_managed_artifact(p, writes)
            or (isinstance(p, str)
                and p.replace("\\", "/").casefold() in docs_done))
    ]


def is_engine_managed_artifact(path: Any, writes: Iterable[str]) -> bool:
    """路径是否命中引擎物化主产物（只判精确文件；``dir/`` 项放行增量目录内文件）。"""
    if not isinstance(path, str):
        return False
    key = path.strip().replace("\\", "/").casefold()
    while key.startswith("./"):
        key = key[2:]
    key = key.strip("/")
    for item in writes:
        entry = str(item).strip().replace("\\", "/")
        if not entry or entry.endswith("/"):
            continue
        if key == entry.rstrip("/").casefold():
            return True
    return False

def is_snapshot_blocked(path: Any, blocked: Sequence[str]) -> bool:
    """路径是否命中禁写集合（精确或目录前缀；反斜杠归一 + casefold）。"""
    if not isinstance(path, str):
        return False
    key = path.strip().replace("\\", "/").casefold()
    while key.startswith("./"):
        key = key[2:]
    key = key.strip("/")
    for item in blocked:
        entry = str(item).strip().replace("\\", "/").casefold()
        base = entry.rstrip("/")
        if key and base and (key == base or (
                entry.endswith("/") and key.startswith(base + "/"))):
            return True
    return False

def surface(project_root: Path | str, name: str = DEFAULT_SURFACE_NAME) -> SurfaceSpec:
    """取单个落地面规约（未知面名 → ``E007``）。"""
    specs = load_surfaces(project_root)
    spec = specs.get(name)
    if spec is None:
        raise _error(
            f"未知落地面：{name!r}（已注册：{', '.join(sorted(specs))}）",
            surface=name,
        )
    return spec

# ---------------------------------------------------------------------------
# 片段路径 / 渲染 / 校验 / 写盘
# ---------------------------------------------------------------------------

def _check_task_id(task_id: Any) -> str:
    if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
        raise _error(f"非法任务号，不能用于片段文件名：{task_id!r}", task_id=str(task_id))
    return task_id

def fragment_path(spec: SurfaceSpec, task_id: str, category: str) -> str:
    """返回片段文件仓库相对路径（``<dir>/<filename 渲染>``）。

    验收 API 名（AC2）为 ``fragment_path``；旧名 ``fragment_rel_path`` 保留为别名。
    """
    if spec.mode != "fragments":
        raise _error(f"落地面 '{spec.name}' 不是 fragments 模式：{spec.mode}", surface=spec.name)
    tid = _check_task_id(task_id)
    cat = _check_category(spec, category)
    if not spec.dir:
        raise _error(f"落地面 '{spec.name}' 缺少 dir", surface=spec.name)
    filename = spec.filename.replace("{task_id}", tid).replace("{category}", cat)
    return f"{spec.dir}/{filename}"

# 旧名兼容（内部与既有调用仍可用；验收面以上方 canonical 名为准）。
fragment_rel_path = fragment_path


def task_fragment_paths(spec: SurfaceSpec, task_id: str) -> tuple[str, ...]:
    """本任务在各合法分类下的精确片段路径（D5-2 单源：内部只经 :func:`fragment_path`）。

    片段目录式/他人片段的路径**不会**出现在本结果里：调用方拿到的永远是本任务
    自己的精确文件名，后缀与注册表分类一致（不再硬写 ``.changed.md``）。
    """
    if spec.mode != "fragments" or not spec.dir:
        return ()
    out: list[str] = []
    for category in spec.categories:
        try:
            out.append(fragment_path(spec, task_id, category))
        except OrchdError:  # 非法 task_id/分类不派生路径（不制造放行面）
            continue
    return tuple(dict.fromkeys(out))


def task_fragment_exempt_paths(
    project_root: Path | str,
    task_id: str,
    *,
    name: str | None = None,
) -> list[str]:
    """``exempt_files`` 用的片段路径清单（D5-2 单源，只返回**已存在**的文件）。

    与 :func:`existing_fragment_rel_paths` 同判据，但命名统一走
    :func:`task_fragment_paths`：片段文件名后缀由注册表分类决定，调用方不得
    自行拼接 ``.changed.md``。
    """
    root = Path(project_root)
    specs = load_surfaces(root)
    selected = [specs[name]] if name is not None else list(specs.values())
    out: list[str] = []
    for spec in selected:
        for rel_path in task_fragment_paths(spec, task_id):
            if (root / rel_path).is_file():
                out.append(rel_path)
    return sorted(dict.fromkeys(out))


def validate_task_fragments(
    project_root: Path | str,
    spec: SurfaceSpec,
    task_id: str,
) -> tuple[str, ...]:
    """done 前置：对本任务已存在的片段文件**逐行**跑 :func:`validate_fragment`。

    D5-1 片段单入口：引擎渲染通道（:func:`write_fragment`）与 agent 手写通道
    （``changelog.d/<task>.<category>.md``）共用同一校验函数。手写片段此前无校验，
    超长/缺前缀/多行会被扫描器记为 ``invalid`` → ``recorded=False`` → done 只报
    E039「将不在册」，看不出真实原因；本入口把真实原因（文件、行号、失败判据）
    以既有 E007 语义抛出。

    Returns:
        已校验通过的片段相对路径（可能为空：本任务尚未写片段）。

    Raises:
        OrchdError: ``E007``（``details[0]`` 带 ``path`` / ``line`` / ``reason``）。
    """
    if spec.mode != "fragments" or not spec.dir:
        return ()
    base = Path(project_root) / spec.dir
    if not base.is_dir():
        return ()
    pattern = _filename_regex(spec.filename)
    checked: list[str] = []
    for path in sorted(base.iterdir(), key=lambda item: item.name):
        if not path.is_file():
            continue
        matched = pattern.fullmatch(path.name)
        if matched is None or matched.group("task_id") != task_id:
            continue
        rel_path = f"{spec.dir}/{path.name}"
        category = matched.group("category")
        try:
            raw_text = path.read_text(encoding=FRAGMENT_ENCODING)
        except (OSError, UnicodeDecodeError) as exc:
            raise _error(
                f"片段文件不可读：{rel_path}（{type(exc).__name__}: {exc}）",
                code="fragment_unreadable",
                path=rel_path,
                reason=f"{type(exc).__name__}: {exc}",
            ) from exc
        content = [
            (lineno, line)
            for lineno, line in enumerate(_strip_line_endings(raw_text), 1)
            if line.strip()
        ]
        if not content:
            raise _error(
                f"片段文件内容为空：{rel_path}（第 1 行）",
                code="fragment_empty",
                path=rel_path,
                line=1,
                reason="片段内容不能为空",
            )
        if len(content) > 1:
            lineno = content[1][0]
            raise _error(
                f"片段必须单行（一行一变更点）：{rel_path} 第 {lineno} 行起出现多余内容",
                code="fragment_multiline",
                path=rel_path,
                line=lineno,
                reason="片段必须单行（一行一变更点）",
            )
        lineno, line = content[0]
        try:
            _check_category(spec, category)
            validate_fragment(spec, task_id, line.strip())
        except OrchdError as exc:
            raise _error(
                f"{rel_path} 第 {lineno} 行不合法：{exc.message}",
                code="fragment_invalid",
                path=rel_path,
                line=lineno,
                reason=exc.message,
                category=category,
            ) from exc
        checked.append(rel_path)
    return tuple(checked)


# ---------------------------------------------------------------------------
# hook 允许面的片段派生真源（task-fragment-scope-consistency）
# ---------------------------------------------------------------------------
def hook_fragment_scope(
    project_root: Path | str, task_id: str
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """由落地面注册表派生 hook 的片段判定三元组。

    Returns:
        ``(dir_prefixes, allowed_fragment_paths, assembled_paths)``：

        - ``dir_prefixes``：所有 fragments 面的片段目录（带尾 ``/``）；
        - ``allowed_fragment_paths``：**本任务**在各合法 category 下的精确片段路径；
        - ``assembled_paths``：装配主文件路径（如 ``CHANGELOG.md``），恒不禁写由
          调用方决定，此处只提供真源。

    设计动因（Phase 0 实测）：``done`` 的 ``_merge_surface_exempt`` 只把片段路径
    并入**内存** ``task_def.exempt_files``，而 pre-commit 的 dynamic resolver 读的是
    default 分支 ``_master.json`` blob —— 自动提交发生在声明落 default 分支之前，
    于是同一片段「第一次提交 E020、done 之后手工提交放行」。放行不是偶然，而是
    **声明落地时序**决定的规则。把片段路径改由注册表按 ``task_id`` 现算，就不依赖
    任何声明落地时机，也避免 hook 内硬编码 ``changelog.d`` 前缀。
    """
    try:
        specs = load_surfaces(project_root)
    except Exception:
        return (), (), ()
    prefixes: list[str] = []
    allowed: list[str] = []
    assembled: list[str] = []
    for spec in specs.values():
        if spec.mode != "fragments" or not spec.dir:
            continue
        prefixes.append(spec.dir.rstrip("/") + "/")
        assembled.append(spec.path)
        for category in spec.categories:
            try:
                allowed.append(fragment_path(spec, task_id, category))
            except Exception:  # noqa: BLE001 - 非法 task_id/分类不派生，不制造放行
                continue
    return tuple(prefixes), tuple(dict.fromkeys(allowed)), tuple(assembled)


def is_fragment_scope_path(
    project_root: Path | str, task_id: str, rel_path: str
) -> bool:
    """该路径是否落在任一 fragments 面的目录或装配主文件内。

    hook 用它把「片段目录式声明」「他人片段命名声明」从允许面**剔除**：目录式
    声明 ``changelog.d/`` 会把整个片段目录前缀放行（含他人任务片段），显式声明
    ``changelog.d/task-other.added.md`` 同样不该放行。二者都属 AC3 负控对象。
    """
    prefixes, _allowed, assembled = hook_fragment_scope(project_root, task_id)
    if not prefixes:
        return False
    return (
        any(
            rel_path == prefix.rstrip("/") or rel_path.startswith(prefix)
            for prefix in prefixes
        )
        or rel_path in assembled
    )


def normalize_hook_scope_paths(
    project_root: Path | str, task_id: str, declared: list[str]
) -> list[str]:
    """把任务声明允许面归一为「非片段声明 ∪ 本任务派生精确片段路径」。

    ``declared`` 里落在片段目录/装配主文件内的条目全部剔除（含目录式声明与他人
    片段显式声明），再追加注册表为本任务现算的精确路径。顺序稳定、去重。
    """
    _prefixes, allowed, _assembled = hook_fragment_scope(project_root, task_id)
    if not _prefixes:
        return list(dict.fromkeys(declared))
    kept = [
        p for p in declared
        if p and not is_fragment_scope_path(project_root, task_id, p)
    ]
    return list(dict.fromkeys([*kept, *allowed]))

def _check_category(spec: SurfaceSpec, category: Any) -> str:
    if not isinstance(category, str) or category not in spec.categories:
        raise _error(
            f"落地面 '{spec.name}' 的分类非法：{category!r}"
            f"（可选：{', '.join(spec.categories)}）",
            surface=spec.name,
            category=str(category),
        )
    return category

def normalize_summary(summary: Any) -> str:
    """规整摘要：去首尾空白、内部空白折叠为单空格（片段必须单行）。"""
    if summary is None:
        return ""
    return " ".join(str(summary).split())

def render_line(spec: SurfaceSpec, task_id: str, summary: str) -> str:
    """按 entry 模板渲染单行片段（``- <task_id>：<summary>``）。

    验收 API 名（AC2）为 ``render_line``；旧名 ``render_entry`` 保留为别名。

    前缀去重（``task-changelog-collision-contract`` AC2）：``summary`` 已以
    ``- <task_id>：`` 开头时不再叠加第二份前缀。最终行在渲染后立即按
    :data:`MAX_ENTRY_CHARS` 预检，超长直接 ``E007`` 并给出超长字符数
    （显式摘要不做静默截断）。
    """
    tid = _check_task_id(task_id)
    text = normalize_summary(summary)
    if not text:
        raise _error(f"落地面 '{spec.name}' 的摘要不能为空", surface=spec.name, task_id=tid)
    prefix = spec.entry.split("{summary}", 1)[0].replace("{task_id}", tid)
    if prefix and text.startswith(prefix):
        # 用户把整行（含前缀）传进来：只保留摘要部分，避免 ``- t：- t：...``。
        text = text[len(prefix):].strip()
        if not text:
            raise _error(
                f"落地面 '{spec.name}' 的摘要去掉前缀后为空",
                surface=spec.name,
                task_id=tid,
            )
    line = spec.entry.replace("{task_id}", tid).replace("{summary}", text)
    if len(line) > MAX_ENTRY_CHARS:
        overflow = len(line) - MAX_ENTRY_CHARS
        raise _error(
            f"片段行超过 {MAX_ENTRY_CHARS} 字符上限：{len(line)}（超出 {overflow}）",
            surface=spec.name,
            task_id=tid,
            code="changelog_line_too_long",
            length=len(line),
            limit=MAX_ENTRY_CHARS,
            overflow=overflow,
        )
    return line

def truncate_summary(spec: SurfaceSpec, task_id: str, summary: str) -> str:
    """把（默认来源的）摘要安全截断到片段行 ≤150 字符，供 ``done`` 兜底摘要使用。

    显式 ``--changelog-summary`` 不做截断（超长直接 ``E007``）；只有由
    ``--changes`` 首行 / 任务名派生的默认摘要才走本函数（AC4「默认 summary 可安全截断」）。
    """
    tid = _check_task_id(task_id)
    text = normalize_summary(summary)
    if not text:
        return text
    prefix = spec.entry.split("{summary}", 1)[0].replace("{task_id}", tid)
    budget = MAX_ENTRY_CHARS - len(prefix)
    if budget <= 0:
        return text[:0]
    if len(text) <= budget:
        return text
    return text[:budget].rstrip()

def surface_descriptor(spec: SurfaceSpec) -> dict[str, Any]:
    """落地面描述（审计 / 报告用的稳定只读投影）。"""
    return {
        "name": spec.name,
        "mode": spec.mode,
        "path": spec.path,
        "dir": spec.dir or "",
    }


def _entry_prefix_variants(prefix: str) -> tuple[str, ...]:
    """模板前缀的分隔符变体：ASCII ``:`` 与全角 ``：`` 等价（D6）。"""
    variants = {prefix}
    if "：" in prefix:
        variants.add(prefix.replace("：", ":", 1))
    if ":" in prefix:
        variants.add(prefix.replace(":", "：", 1))
    return tuple(sorted(variants, key=len, reverse=True))


def normalize_entry_line(spec: SurfaceSpec, task_id: str, line: str) -> str:
    """把片段行的任务分隔符归一为目标面模板的主流写法（历史行不动）。"""
    prefix = spec.entry.split("{summary}", 1)[0].replace("{task_id}", task_id)
    for variant in _entry_prefix_variants(prefix):
        if line.startswith(variant):
            line = prefix + line[len(variant):]
            break
    return line


def validate_fragment(spec: SurfaceSpec, task_id: str, line: str) -> None:
    """校验单行片段：单行、模板前缀、≤150 字符。

    验收 API 名（AC2）为 ``validate_fragment``；旧名 ``validate_entry`` 保留为别名。

    task-contract-format-single（D3）：**删除全角分号黑名单**——分号只是中文标点，
    把它当「多个变更点」的判据属字符黑名单，既误伤正常文案（``已完成；下一步…``），
    也不是结构判据。片段只保留结构性规则：非空 / 单行 / 模板前缀（ASCII 与全角冒号
   等价，见 :func:`normalize_entry_line`）/ 长度上限。
    """
    if not isinstance(line, str) or not line:
        raise _error("片段内容不能为空", surface=spec.name, task_id=task_id)
    if "\n" in line or "\r" in line:
        raise _error(
            "片段必须单行（一行一变更点）", surface=spec.name, task_id=task_id, detail=line[:80]
        )
    prefix = spec.entry.split("{summary}", 1)[0].replace("{task_id}", task_id)
    if not any(line.startswith(variant) for variant in _entry_prefix_variants(prefix)):
        raise _error(
            f"片段行不符合模板前缀 {prefix!r}（ASCII/全角冒号均可）",
            surface=spec.name,
            task_id=task_id,
            detail=line[:80],
        )
    if len(line) > MAX_ENTRY_CHARS:
        raise _error(
            f"片段行超过 {MAX_ENTRY_CHARS} 字符上限：{len(line)}",
            surface=spec.name,
            task_id=task_id,
            detail=line[:80],
        )


# 旧名兼容（内部与既有调用仍可用；验收面以上方 canonical 名为准）。
render_entry = render_line
validate_entry = validate_fragment


def _atomic_write_text(path: Path, text: str) -> None:
    """经 ledger 原子写入口落盘（tmp + fsync + ``_atomic_replace`` + 目录 fsync）。

    片段与主文件的写盘统一走 ``orchd.ledger._write_text_atomic``，不再自持裸
    ``os.replace`` / 裸耐久写实现：该入口带 Windows 句柄争用有界重试，且已登记在
    ``tests/test_control_amend_atomic.py`` 的裸写登记面内（收敛而非新增落点）。
    """
    from orchd.ledger import _write_text_atomic

    path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(path, text)


def normalize_collision(policy: str | None) -> str:
    """归一 collision 策略：``None``/空 → ``error``；未知值 → ``E007``。"""
    value = str(policy or COLLISION_ERROR).strip().lower()
    if value not in COLLISION_POLICIES:
        raise _error(
            f"非法的 collision 策略：{policy!r}（可选：{', '.join(COLLISION_POLICIES)}）",
            code="changelog_collision_policy",
            policy=str(policy),
            allowed=list(COLLISION_POLICIES),
        )
    return value


def resolve_collision_policy(explicit: Any, allow_legacy: bool = False) -> str:
    """done 参数 → 策略：显式 ``--changelog-collision`` 优先，旧布尔旗标等价 replace。"""
    if explicit:
        return normalize_collision(explicit)
    return COLLISION_REPLACE if allow_legacy else COLLISION_ERROR


def _collision_command(task_id: str, action: str) -> str:
    if action == COLLISION_REPLACE:
        return (
            f"python .orchd/__main__.py done --task {task_id} "
            "--allow-changelog-collision"
        )
    return (
        f"python .orchd/__main__.py done --task {task_id} "
        f"--changelog-collision {action}"
    )


def _record_collision(
    project_root: Path | str,
    *,
    task_id: str,
    surface: str,
    action: str,
    path: str,
    existing: str | None = None,
    desired: str | None = None,
) -> None:
    """把 collision 处理动作写入审计流（JSONL，追加式；失败不阻断 done）。"""
    try:
        from orchd.ledger import resolve_store_dir

        store_dir = resolve_store_dir(Path(project_root) / ".orchd")
        record = {
            "event": "surface_collision",
            "task_id": task_id,
            "surface": surface,
            "action": action,
            "path": path,
            "existing": existing,
            "desired": desired,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        store_dir.mkdir(parents=True, exist_ok=True)
        with (store_dir / COLLISION_AUDIT_FILENAME).open(
            "a", encoding="utf-8", newline="\n"
        ) as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - 审计留痕失败不得阻断片段写入
        return


def _merge_append_line(spec: SurfaceSpec, task_id: str, existing: str, desired: str) -> str:
    """append 策略：把新摘要追加到既有行尾，只保留一份任务前缀。"""
    prefix = spec.entry.split("{summary}", 1)[0].replace("{task_id}", task_id)
    tail = desired[len(prefix):].strip() if desired.startswith(prefix) else desired.strip()
    merged = f"{existing.rstrip()} {tail}".strip()
    if len(merged) > MAX_ENTRY_CHARS:
        overflow = len(merged) - MAX_ENTRY_CHARS
        raise _error(
            f"片段行超过 {MAX_ENTRY_CHARS} 字符上限：{len(merged)}（超出 {overflow}）",
            surface=spec.name,
            task_id=task_id,
            code="changelog_line_too_long",
            length=len(merged),
            limit=MAX_ENTRY_CHARS,
            overflow=overflow,
        )
    validate_fragment(spec, task_id, merged)
    return merged


def write_fragment(
    project_root: Path | str,
    spec: SurfaceSpec,
    task_id: str,
    category: str,
    summary: str,
    *,
    collision: str | None = COLLISION_ERROR,
) -> dict[str, Any]:
    """写一条片段（幂等：同内容视为已存在；冲突按 ``collision`` 策略处理）。

    ``collision``（``task-changelog-collision-contract``）：

    - ``error``（默认）：同分类不同内容 → ``E007``（字段级 code + 冲突路径 +
      可执行命令）；跨分类始终 ``E007``（同任务同落地面唯一，AC3 不变）。
    - ``replace``：重写既有片段为本内容（幂等，仅当内容不同才落盘）。
    - ``append``：把新摘要追加到既有行尾（单行、只保留一份任务前缀），
      合并后仍受 150 字符上限约束。

    Returns:
        ``{"path": 仓库相对路径, "created": 是否新写, "line": 片段行,
        "action": created|idempotent|replace|append}``。
    """
    policy = normalize_collision(collision)
    tid = _check_task_id(task_id)
    rel_path = fragment_rel_path(spec, tid, category)
    line = render_entry(spec, tid, summary)
    validate_entry(spec, tid, line)
    root = Path(project_root)
    path = root / rel_path
    # 同任务同 fragments 面唯一（设计 §5）：同内容幂等，跨分类/不同内容按策略。
    existing = _existing_fragment_for(root, spec, tid)
    if existing is not None:
        if existing.category == category and existing.line.strip() == line.strip():
            return {
                "path": existing.rel_path,
                "created": False,
                "line": line,
                "action": "idempotent",
            }
        if existing.category != category:
            # D7-2（task-error-envelope-semantics）：落地面冲突独立判别键 +
            # 可执行 hint。分类由 done 单通道决定（rules/surfaces.md §3 禁手改/
            # 手删片段），hint 给出按既有分类重跑的完整命令，避免调用方把本码
            # 误判为状态机 E007（通用模板含 <current>/<event_type> 等占位符）。
            redirect = (
                f"python .orchd/__main__.py done --task {tid} "
                f"--changelog-category {existing.category} "
                "--allow-changelog-collision"
            )
            raise _error(
                f"同一任务在每个落地面只能有一条片段：{tid} 已有 {existing.rel_path}"
                f"（分类 {existing.category}），不能再写 {rel_path}（分类 {category}）",
                code="changelog_landing_conflict",
                reason="changelog_landing_conflict",
                hint=(
                    f"片段分类由 done 单通道决定：本任务已落在分类 {existing.category}"
                    f"（{existing.rel_path}），按既有分类重跑即可写入——{redirect}；"
                    "若既有片段分类确属错误，禁止手写/手改/手删片段文件"
                    "（rules/surfaces.md §3），由引擎侧处置后再 done"
                ),
                command=redirect,
                path=rel_path,
                existing=existing.rel_path,
                existing_category=existing.category,
                desired_category=category,
            )
        return _handle_collision(
            root,
            spec,
            tid,
            existing.rel_path,
            existing.line.strip(),
            line,
            policy,
            category=category,
        )
    if path.exists():
        try:
            current = path.read_text(encoding=FRAGMENT_ENCODING)
        except (OSError, UnicodeDecodeError) as exc:
            raise _error(f"既有片段不可读：{rel_path}", path=rel_path, detail=str(exc)) from exc
        current_line = current.strip()
        if current == line + "\n" or current.strip() == line.strip():
            return {"path": rel_path, "created": False, "line": line, "action": "idempotent"}
        return _handle_collision(
            root,
            spec,
            tid,
            rel_path,
            current_line,
            line,
            policy,
            category=category,
            raw=current,
        )
    _atomic_write_text(path, line + "\n")
    return {"path": rel_path, "created": True, "line": line, "action": "created"}


def _handle_collision(
    root: Path,
    spec: SurfaceSpec,
    task_id: str,
    rel_path: str,
    existing: str,
    desired: str,
    policy: str,
    *,
    category: str,
    raw: str | None = None,
) -> dict[str, Any]:
    """既有片段与本次内容不同时按策略处理（审计 + 落盘）。"""
    if policy == COLLISION_ERROR:
        _record_collision(
            root,
            task_id=task_id,
            surface=spec.name,
            action="error",
            path=rel_path,
            existing=existing,
            desired=desired,
        )
        raise _error(
            f"片段已存在且内容不同：{rel_path}",
            code="changelog_collision",
            path=rel_path,
            existing=existing,
            desired=desired,
            command=_collision_command(task_id, COLLISION_REPLACE),
            hint=(
                "选择处理策略：--allow-changelog-collision（等价 replace）重写；"
                "--changelog-collision append 追加到既有行尾；"
                "保持默认 error 则先手工确认既有片段"
            ),
        )
    if raw is not None and raw.strip().count("\n") > 0:
        # 既有片段本身多行/非法：append 无法保证单行契约，要求 replace。
        raise _error(
            f"既有片段格式非法，append 无法合并：{rel_path}",
            code="changelog_collision_invalid",
            path=rel_path,
            existing=existing[:120],
            command=_collision_command(task_id, COLLISION_REPLACE),
        )
    target = desired
    action = COLLISION_REPLACE
    if policy == COLLISION_APPEND:
        target = _merge_append_line(spec, task_id, existing, desired)
        action = COLLISION_APPEND
    path = Path(root) / rel_path
    previous = raw
    if previous is None:
        try:
            previous = path.read_text(encoding=FRAGMENT_ENCODING)
        except (OSError, UnicodeDecodeError):  # pragma: no cover - 读取失败退回已知行
            previous = existing + "\n"
    _atomic_write_text(path, target + "\n")
    _record_collision(
        Path(root),
        task_id=task_id,
        surface=spec.name,
        action=action,
        path=rel_path,
        existing=existing,
        desired=target,
    )
    return {
        "path": rel_path,
        "created": False,
        "line": target,
        "action": action,
        "category": category,
        "previous": previous,
    }


def prepare_entries(
    project_root: Path | str,
    task_id: str,
    entries: Sequence[Mapping[str, Any]] | None,
    *,
    default_surface: str = DEFAULT_SURFACE_NAME,
) -> list[SurfaceEntry]:
    """校验 done 期 ``--surface-entry`` 列表（全部校验通过才返回，先校验后写盘）。

    Raises:
        OrchdError: ``E007`` 未知面/非 fragments 模式/分类非法/摘要为空/同面重复。
    """
    if not entries:
        return []
    root = Path(project_root)
    specs = load_surfaces(root)
    tid = _check_task_id(task_id)
    prepared: list[SurfaceEntry] = []
    seen_surfaces: set[str] = set()
    for raw in entries:
        if not isinstance(raw, Mapping):
            raise _error("--surface-entry 必须是 JSON 对象", task_id=tid)
        unknown = sorted(set(raw) - _ENTRY_KEYS)
        if unknown:
            raise _error(
                f"--surface-entry 存在未知字段：{', '.join(unknown)}"
                f"（已知：{', '.join(sorted(_ENTRY_KEYS))}）",
                task_id=tid,
            )
        name = raw.get("surface") or default_surface
        spec = specs.get(name)
        if spec is None:
            raise _error(
                f"未知落地面：{name!r}（已注册：{', '.join(sorted(specs))}）",
                surface=str(name),
                task_id=tid,
            )
        if spec.mode != "fragments":
            raise _error(
                f"落地面 '{name}' 是 {spec.mode} 模式，不接受 --surface-entry"
                f"（片段只属于 fragments 模式）",
                surface=name,
                task_id=tid,
            )
        category = raw.get("category") or "changed"
        summary = normalize_summary(raw.get("summary"))
        if not summary:
            raise _error(
                f"落地面 '{name}' 缺少 summary（--surface-entry 或 --changelog-summary）",
                surface=name,
                task_id=tid,
            )
        if name in seen_surfaces:
            raise _error(
                f"同一任务在每个落地面只能有一条片段（surface '{name}' 重复）",
                surface=name,
                task_id=tid,
            )
        seen_surfaces.add(str(name))
        rel_path = fragment_rel_path(spec, tid, category)
        line = render_entry(spec, tid, summary)
        validate_entry(spec, tid, line)
        prepared.append(
            SurfaceEntry(
                surface=str(name),
                task_id=tid,
                category=category,
                summary=summary,
                rel_path=rel_path,
                line=line,
            )
        )
    return prepared


def write_entries(
    project_root: Path | str,
    entries: Iterable[SurfaceEntry],
    *,
    collision: str | None = COLLISION_ERROR,
) -> list[str]:
    """逐条写片段，返回**本次新建**的仓库相对路径（既有片段改写不计入）。

    回滚路径（done 失败）只删除本次新建文件；``replace``/``append`` 改写的
    既有片段由 :func:`restore_fragments` 恢复原文，避免误删已提交内容。
    需要改写明细时用 :func:`write_entries_with_report`。
    """
    return write_entries_with_report(project_root, entries, collision=collision)["new_files"]


def write_entries_with_report(
    project_root: Path | str,
    entries: Iterable[SurfaceEntry],
    *,
    collision: str | None = COLLISION_ERROR,
) -> dict[str, Any]:
    """逐条写片段并返回明细：``new_files`` / ``rewritten`` / ``touched``。

    ``rewritten`` 每项为 ``{"path", "previous"}``，供 done 失败时恢复原文。
    """
    root = Path(project_root)
    specs = load_surfaces(root)
    touched: list[str] = []
    new_files: list[str] = []
    rewritten: list[dict[str, str]] = []
    try:
        for entry in entries:
            spec = specs.get(entry.surface)
            if spec is None:
                raise _error(f"未知落地面：{entry.surface!r}", surface=entry.surface)
            result = write_fragment(
                root,
                spec,
                entry.task_id,
                entry.category,
                entry.summary,
                collision=collision,
            )
            if result["created"]:
                new_files.append(result["path"])
            if result.get("action") in (COLLISION_REPLACE, COLLISION_APPEND):
                rewritten.append(
                    {"path": result["path"], "previous": str(result.get("previous") or "")}
                )
            if result["created"] or result.get("action") in (
                COLLISION_REPLACE,
                COLLISION_APPEND,
            ):
                touched.append(result["path"])
    except BaseException:
        # 失败时只回滚本次**新建**的片段（replace/append 改写由调用侧恢复原文）。
        discard_new_fragments(root, new_files)
        raise
    return {"new_files": new_files, "rewritten": rewritten, "touched": touched}


def restore_fragments(
    project_root: Path | str,
    rewritten: Iterable[Mapping[str, Any]],
    *,
    commit_landed: bool = False,
) -> list[str]:
    """把 ``write_entries_with_report`` 记下的改写片段恢复为原文（已提交则跳过）。"""
    if commit_landed:
        return []
    root = Path(project_root)
    restored: list[str] = []
    for item in rewritten:
        rel = str(item.get("path") or "")
        previous = item.get("previous")
        if not rel or previous is None:
            continue
        try:
            _atomic_write_text(root / rel, str(previous))
        except OSError:  # pragma: no cover - 回滚失败不覆盖原始异常
            continue
        restored.append(rel)
    return restored


def discard_new_fragments(
    project_root: Path | str,
    rel_paths: Iterable[str],
    *,
    commit_landed: bool = False,
) -> list[str]:
    """回滚**本次新写**的片段文件；提交已落地时一律不删（``[]``）。"""
    if commit_landed:
        return []
    root = Path(project_root)
    removed: list[str] = []
    for rel in rel_paths:
        path = root / rel
        if path.is_file():
            try:
                path.unlink()
            except OSError:  # pragma: no cover - 回滚失败不掩盖原始异常
                continue
            removed.append(rel)
    return removed


def commit_landed_from_error(exc: BaseException) -> bool:
    """从 done 异常 details 判断提交是否已落地（``_postflight_failure_details`` 口径）。"""
    details = getattr(exc, "details", None) or []
    return any(isinstance(item, Mapping) and item.get("commit_landed") is True for item in details)


# ---------------------------------------------------------------------------
# 扫描 / 在册判定 / 行数
# ---------------------------------------------------------------------------


def _filename_regex(filename: str) -> re.Pattern[str]:
    """把 filename 模板编译为解析正则（占位符 → 命名组）。"""
    parts = re.split(r"(\{task_id\}|\{category\})", filename)
    chunks: list[str] = []
    for part in parts:
        if part == "{task_id}":
            chunks.append(r"(?P<task_id>[^/\\]+?)")
        elif part == "{category}":
            chunks.append(r"(?P<category>[^/\\]+?)")
        else:
            chunks.append(re.escape(part))
    return re.compile("".join(chunks))


def _strip_line_endings(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _existing_fragment_for(
    project_root: Path,
    spec: SurfaceSpec,
    task_id: str,
) -> Fragment | None:
    """返回该任务在片段目录内**已存在的合法片段**（同任务重复文件视为非法）。"""
    if spec.mode != "fragments" or not spec.dir:
        return None
    scan = _scan_fragments_dir(Path(project_root) / spec.dir, spec)
    found = scan.fragments.get(task_id)
    if found is not None:
        return found
    pattern = _filename_regex(spec.filename)
    for invalid_rel in scan.invalid:
        matched = pattern.fullmatch(invalid_rel.rsplit("/", 1)[-1])
        if matched is not None and matched.group("task_id") == task_id:
            raise _error(f"片段已存在但内容非法：{invalid_rel}", path=invalid_rel)
    return None


def _scan_fragments_dir(base: Path, spec: SurfaceSpec) -> FragmentScan:
    """扫描片段目录：合法片段按任务号索引，非法/重复的片段记入 ``invalid``。"""
    if not base.is_dir():
        return FragmentScan(surface=spec.name, dir_rel=spec.dir or "")
    pattern = _filename_regex(spec.filename)
    fragments: dict[str, Fragment] = {}
    invalid: list[str] = []
    for path in sorted(base.iterdir(), key=lambda item: item.name):
        if not path.is_file():
            continue
        matched = pattern.fullmatch(path.name)
        if matched is None:
            continue
        task_id = matched.group("task_id")
        category = matched.group("category")
        rel_path = f"{spec.dir}/{path.name}"
        try:
            raw_text = path.read_text(encoding=FRAGMENT_ENCODING)
        except (OSError, UnicodeDecodeError):
            invalid.append(rel_path)
            continue
        lines = [line for line in _strip_line_endings(raw_text) if line.strip()]
        if len(lines) != 1:
            invalid.append(rel_path)
            continue
        line = lines[0].strip()
        try:
            validate_entry(spec, task_id, line)
            _check_category(spec, category)
        except OrchdError:
            invalid.append(rel_path)
            continue
        line = normalize_entry_line(spec, task_id, line)
        if task_id in fragments:
            # 同任务多片段（跨分类/重复文件名）一律非法，禁止静默覆盖（设计 §5）。
            invalid.append(rel_path)
            continue
        fragments[task_id] = Fragment(
            task_id=task_id,
            category=category,
            rel_path=rel_path,
            line=line,
            text=raw_text,
        )
    return FragmentScan(
        surface=spec.name,
        dir_rel=spec.dir or "",
        fragments=fragments,
        invalid=tuple(invalid),
    )


def scan_fragments(project_root: Path | str, spec: SurfaceSpec) -> FragmentScan:
    """扫描片段目录：合法片段按任务号索引，非法文件名/内容/重复记入 ``invalid``。"""
    if spec.mode != "fragments" or not spec.dir:
        return FragmentScan(surface=spec.name, dir_rel=spec.dir or "")
    return _scan_fragments_dir(Path(project_root) / spec.dir, spec)


def _fragment_mapping(fragments: Any) -> Mapping[str, Fragment]:
    if isinstance(fragments, FragmentScan):
        return fragments.fragments
    if isinstance(fragments, Mapping):
        return fragments
    return {}


def recorded(
    task_id: str,
    surface: SurfaceSpec,
    text: str,
    fragments_dir: Path | str | None = None,
) -> bool:
    """任务是否「在册」：主文件文本含任务号，或片段目录存在该任务的合法片段。

    设计 §7.1 的唯一判据入口：``recorded(task_id, surface, text, fragments_dir)``。
    ``fragments_dir`` 为片段目录（绝对/相对路径均可）；未装配片段同样算在册。
    """
    if not task_id:
        return False
    if text and task_id in text:
        return True
    if fragments_dir is None or surface.mode != "fragments" or not surface.dir:
        return False
    base = Path(fragments_dir)
    if base.is_file():
        base = base.parent
    return task_id in _scan_fragments_dir(base, surface).fragments


def count_rows(
    text: str,
    fragments: Mapping[str, Fragment] | FragmentScan | None = None,
) -> int:
    """落地面「行数」：主文件内条目行数 + 尚未装配的片段行（每片段一行）。"""
    lines = _strip_line_endings(text or "")
    bullets = sum(1 for line in lines if line.startswith("- "))
    assembled = {line.strip() for line in lines}
    extra = sum(
        1
        for fragment in _fragment_mapping(fragments).values()
        if fragment.line.strip() not in assembled
    )
    return bullets + extra


def _read_surface_text(path: Path, name: str) -> tuple[str, str | None, str]:
    try:
        return path.read_text(encoding=FRAGMENT_ENCODING), None, ""
    except (OSError, UnicodeDecodeError) as exc:
        degradation = (
            "changelog_unreadable" if name == DEFAULT_SURFACE_NAME else "surface_unreadable"
        )
        return "", degradation, str(exc)


def scan_surface(
    project_root: Path | str,
    spec: SurfaceSpec,
    *,
    text: str | None = None,
) -> SurfaceScan:
    """读主文件 + 扫片段，返回统一扫描结果（缺文件/不可读 → 降级留痕，不抛）。"""
    root = Path(project_root)
    if text is None:
        text, degradation, detail = _read_surface_text(root / spec.path, spec.name)
    else:
        degradation, detail = None, ""
    fragment_scan = scan_fragments(root, spec)
    fragments = fragment_scan.fragments
    assembled = {line.strip() for line in _strip_line_endings(text)}
    unassembled = tuple(
        task_id
        for task_id, fragment in fragments.items()
        if fragment.line.strip() not in assembled
    )
    missing: list[str] = []
    if fragment_scan.invalid and spec.mode == "fragments":
        pattern = _filename_regex(spec.filename)
        for invalid_rel in fragment_scan.invalid:
            matched = pattern.fullmatch(invalid_rel.rsplit("/", 1)[-1])
            if matched is not None:
                missing.append(matched.group("task_id"))
    return SurfaceScan(
        name=spec.name,
        mode=spec.mode,
        path=spec.path,
        text=text,
        fragments=fragments,
        fragment_ids=tuple(sorted(fragments)),
        unassembled=unassembled,
        rows=count_rows(text, fragments),
        degradation=degradation,
        detail=detail,
        invalid=fragment_scan.invalid,
        missing=tuple(sorted(set(missing))),
        degraded=degradation is not None,
    )


def scan_changelog(
    project_root: Path | str,
    *,
    changelog_rel: str | None = None,
    text: str | None = None,
) -> SurfaceScan:
    """扫描默认落地面（CHANGELOG），供审计与宿主 guard 共用。"""
    specs = load_surfaces(project_root, changelog_rel=changelog_rel)
    return scan_surface(project_root, specs[DEFAULT_SURFACE_NAME], text=text)


def existing_fragment_rel_paths(
    project_root: Path | str,
    task_id: str,
    *,
    name: str | None = None,
) -> list[str]:
    """列出该任务在任一片段面下**已存在**的片段相对路径（done 重试放行用）。

    D5-2：命名统一委托 :func:`task_fragment_exempt_paths`（内部只经
    :func:`fragment_path`），不再在本函数拼接分类后缀。
    """
    return task_fragment_exempt_paths(project_root, task_id, name=name)

# ── generated 面受控刷新声明（task-surface-refresh-channel）──────────────
# 背景：S3 准入把 generated 面的写集声明彻底关死（防 LLM 手改生成物），但合法
# 刷新（census 基线 / 依赖图）也随之失去提交通道——pre-commit 动态写集只认
# files_to_edit ∪ exempt_files。本通道的任务级声明 ``surface_refresh`` 只登记
# 「哪个 generated 面由本任务重新生成、为什么」；path / generator 一律由注册表
# 解析（任务不能借此改任意文件），写集展开发生在 hook 与 done 的 commit_files。
SURFACE_REFRESH_FIELD = "surface_refresh"

#: 刷新声明条目允许键（未知键 fail-closed）。
_REFRESH_KEYS = frozenset({"surface", "path", "generator", "reason"})

#: 刷新理由最大字符数（单行，进 AMEND 审计）。
_MAX_REFRESH_REASON_CHARS = 200


def _normalize_refresh_path(raw: Any) -> str:
    r"""刷新路径归一化（``\``→``/``、去 ``./``、折叠、casefold）。"""
    import posixpath

    text = str(raw).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text:
        return ""
    return posixpath.normpath(text).strip("/").casefold()


def _refresh_reason(reason: Any) -> str:
    """刷新理由：去空白后非空、单行、长度上限内。"""
    if not isinstance(reason, str) or not reason.strip():
        raise _error(
            "刷新声明缺少非空 reason（--reason \"<为何需要刷新>\"）",
            rule="surface_refresh",
        )
    text = reason.strip()
    if "\n" in text or "\r" in text:
        raise _error(
            "刷新声明的 reason 必须是单行文本（✓ 一句说明为何刷新）",
            rule="surface_refresh",
        )
    if len(text) > _MAX_REFRESH_REASON_CHARS:
        raise _error(
            f"刷新声明的 reason 超长（{len(text)} > {_MAX_REFRESH_REASON_CHARS} 字符）",
            rule="surface_refresh",
        )
    return text


def build_refresh_entry(
    specs: Mapping[str, SurfaceSpec],
    surface_name: Any,
    reason: Any,
    *,
    declared_paths: Iterable[str] = (),
) -> dict[str, str]:
    """构造一条 generated 面刷新声明（注册表解析 path/generator）。

    Raises:
        OrchdError: E007 —— 面不存在 / 非 generated / 生成器未登记 / reason 非法
            / 路径与 files_to_edit ∪ exempt_files 重复。
    """
    name = surface_name.strip() if isinstance(surface_name, str) else ""
    if not name:
        raise _error("刷新声明缺少 surface 名", rule="surface_refresh")
    spec = specs.get(name)
    if spec is None:
        raise _error(
            f"刷新声明引用了未注册的共享面 '{name}'"
            f"（可用面：{', '.join(sorted(specs)) or '无'}）",
            surface=name,
            rule="surface_refresh",
        )
    if spec.mode != "generated":
        raise _error(
            f"共享面 '{spec.name}' 为 {spec.mode} 面，只有 generated 面支持受控刷新",
            surface=spec.name,
            mode=spec.mode,
            rule="surface_refresh",
        )
    if not generator_command(spec.generator):
        raise _error(
            f"共享面 '{spec.name}' 的生成器 '{spec.generator}' 未在引擎登记，"
            "无法刷新",
            surface=spec.name,
            generator=spec.generator,
            rule="surface_refresh",
        )
    key = _normalize_refresh_path(spec.path)
    for raw in declared_paths:
        if key and key == _normalize_refresh_path(raw):
            raise _error(
                f"刷新路径 '{spec.path}' 不得同时出现在 files_to_edit/exempt_files"
                "（generated 面不进入任务写集，刷新走 surface_refresh 声明）",
                surface=spec.name,
                path=spec.path,
                rule="surface_refresh",
            )
    return {
        "surface": spec.name,
        "path": spec.path,
        "generator": str(spec.generator or ""),
        "reason": _refresh_reason(reason),
    }


def normalize_refresh_entries(
    specs: Mapping[str, SurfaceSpec],
    entries: Any,
    *,
    declared_paths: Iterable[str] = (),
) -> list[dict[str, str]]:
    """校验并归一化 ``surface_refresh`` 数组（amend/register 共用同一套判定）。

    ``entries`` 为 None/空 → ``[]``；非列表 / 非对象条目 / 未知键 / 重复面 /
    声明内 path|generator 与注册表不一致一律 E007。
    """
    if entries is None:
        return []
    if not isinstance(entries, (list, tuple)):
        raise _error(
            "surface_refresh 必须是数组",
            value_type=type(entries).__name__,
            rule="surface_refresh",
        )
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    declared = list(declared_paths)
    for index, raw in enumerate(entries):
        if not isinstance(raw, Mapping):
            raise _error(
                f"surface_refresh[{index}] 必须是对象",
                index=index,
                rule="surface_refresh",
            )
        unknown = sorted(set(raw) - _REFRESH_KEYS)
        if unknown:
            raise _error(
                f"surface_refresh[{index}] 含未知键 {unknown}",
                index=index,
                keys=unknown,
                rule="surface_refresh",
            )
        entry = build_refresh_entry(
            specs, raw.get("surface"), raw.get("reason"),
            declared_paths=declared,
        )
        for key in ("path", "generator"):
            if key in raw and raw[key] not in (None, ""):
                if str(raw[key]) != entry[key]:
                    raise _error(
                        f"surface_refresh[{index}].{key} 与共享面注册表不一致"
                        f"（注册表：{entry[key]!r}，声明：{raw[key]!r}）",
                        index=index,
                        field=key,
                        rule="surface_refresh",
                    )
        if entry["surface"] in seen:
            raise _error(
                f"surface_refresh 重复声明同一面 '{entry['surface']}'",
                surface=entry["surface"],
                rule="surface_refresh",
            )
        seen.add(entry["surface"])
        out.append(entry)
    return out


def refresh_rel_paths(task: Any) -> list[str]:
    """任务 ``surface_refresh`` 声明的路径（仅取 path；校验在 amend 期完成）。"""
    entries = (task or {}).get(SURFACE_REFRESH_FIELD) or ()
    out: list[str] = []
    for item in entries:
        if isinstance(item, Mapping):
            path = item.get("path")
            if isinstance(path, str) and path.strip():
                out.append(path.strip())
    return out
