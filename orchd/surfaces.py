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
                            reason: str | None = None,
                            entry: str = "orchd") -> str:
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
    parts = [f"{entry} amend --task {task_id}"]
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
# ---------------------------------------------------------------------------
# 注册表读取与校验
# ---------------------------------------------------------------------------
#: 任务分支禁写的固定路径（注册表面之外）：证据文件 + 生成物目录
#: （目录式覆盖，避免新增生成物漏网）。deps 真源已由 snapshot 面登记，不再重复硬编码。
# ---------------------------------------------------------------------------
# hook 允许面的片段派生真源（task-fragment-scope-consistency）
# ---------------------------------------------------------------------------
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
from orchd.surfaces_validate import (
    _coerce_categories, _coerce_sections, _default_fragment_dir, _error, _host_surfaces,
    _legacy_changelog_rel, _normalize_rel, _path_parent, _read_json_object, _spec_from_raw,
    _spec_replaced, _with_config_path, default_surfaces, load_surfaces, validate_surfaces,
)
from orchd.surfaces_entries import (
    ENGINE_MATERIALIZE_ENV, IDENTITY_AGENT, IDENTITY_DELTA, IDENTITY_GENERATOR, IDENTITY_SERIAL,
    IDENTITY_SNAPSHOT, PATH_IDENTITIES, SNAPSHOT_BLOCKED_FIXED_PATHS, _check_task_id,
    _identity_entries, _normalize_identity_path, engine_managed_write_paths,
    engine_managed_writes, filter_engine_managed_artifacts, fragment_path, fragment_rel_path,
    is_engine_managed_artifact, is_engine_managed_write, is_snapshot_blocked, path_identity,
    snapshot_blocked_paths, task_delta_files, task_engine_writes,
    task_fragment_exempt_paths, task_fragment_paths, validate_task_fragments,
)
from orchd.surfaces_fragments import (
    _atomic_write_text, _check_category, _collision_command, _entry_prefix_variants,
    _handle_collision, _merge_append_line, _record_collision, hook_fragment_scope,
    is_fragment_scope_path, normalize_collision, normalize_entry_line, normalize_hook_scope_paths,
    normalize_summary, render_entry, render_line, resolve_collision_policy, surface_descriptor,
    truncate_summary, validate_entry, validate_fragment, write_fragment,
)
from orchd.surfaces_refresh import (
    SURFACE_REFRESH_FIELD, _MAX_REFRESH_REASON_CHARS, _REFRESH_KEYS, _normalize_refresh_path,
    _refresh_reason, build_refresh_entry, normalize_refresh_entries, refresh_rel_paths,
)

from orchd.surfaces_refresh import (
    Fragment, FragmentScan, SurfaceEntry, SurfaceScan, SurfaceSpec,
)

from orchd.surfaces_entries import surface as _surface_impl
surface = _surface_impl

def _done_sync_paths() -> tuple[str, ...]:
    """兼容委托 surfaces_entries；真源 orchd.docs_manifest.done_sync_document_paths。"""
    from orchd.surfaces_entries import _done_sync_paths as _impl
    return _impl()
