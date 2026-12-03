"""共享面增量（delta）读写：门禁侧「快照 ∪ 增量」双读。

设计基线：``design/shared-surface-snapshot-design.md`` §4.2 / §4.4 / §5.2。

- 任务侧只写每任务一个增量文件（``.orchd/shared/deps.d/<task>.json``），
  快照路径在任务分支禁写；
- 门禁侧 ``merged_view`` 把增量叠加到快照上，与 AST 对拍的口径不变；
- merge 点物化与增量派生见 :mod:`orchd.surfaces_delta_materialize`。

坏 JSON / 坏 schema 一律以 :class:`DeltaError`（带结构化 ``problems``）
返回，调用方按面既有错误码映射（deps 面：E007
``deps_graph_unavailable``），不抛裸栈。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orchd.deps as deps_query
from orchd.metrics import Fresh, Stale, Unknown, input_digest

__all__ = (
    "DEPS_FACE",
    "LOCK_REL",
    "SCHEMA_VERSION",
    "TASK_BRANCH_PREFIX",
    "DeltaConflict",
    "DeltaError",
    "DeltaFile",
    "DeltaLoad",
    "FaceConfig",
    "Fresh",
    "MergedView",
    "Problem",
    "Stale",
    "Unknown",
    "ast_edge_digest",
    "delta_template",
    "edge_set_digest",
    "face_config",
    "freshness",
    "load_deltas",
    "load_snapshot",
    "merged_view",
    "partition_ast_edges",
    "validate_delta",
)

SCHEMA_VERSION = 1
DEPS_FACE = "deps"
DEFAULT_SNAPSHOT_REL = ".orchd/shared/deps.json"
DEFAULT_ROOT_REL = "orchd"
#: 与 ``orchd.surface_assembly`` 同一把仓库级锁（两条装配路径互斥）。
LOCK_REL = ".orchd/.surface-assemble.lock"
#: 与 ``orchd.surface_assembly.TASK_BRANCH_PREFIX`` 同口径（任务分支禁 materialize）。
TASK_BRANCH_PREFIX = "task/"

_TABLES = ("hard", "delayed")
_ADDED_KEYS = ("hard", "delayed", "dynamic_imports")
_TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


@dataclass(frozen=True)
class Problem:
    """单条结构化问题（坏 JSON / schema / task_id / face / 冲突）。"""

    reason: str
    message: str
    path: str = ""
    task_id: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": "E007",
            "reason": self.reason,
            "message": self.message,
        }
        if self.path:
            payload["path"] = self.path
        if self.task_id:
            payload["task_id"] = self.task_id
        return payload


class DeltaError(ValueError):
    """增量或快照不可用（结构化失败，由调用方映射面错误码）。"""

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        path: str = "",
        task_id: str = "",
        problems: Iterable[Problem] = (),
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.path = path
        self.task_id = task_id
        self.problems = tuple(problems)

    @property
    def first(self) -> Problem:
        if self.problems:
            return self.problems[0]
        return Problem(self.reason, self.message, self.path, self.task_id)

    def details(self) -> list[dict[str, Any]]:
        return [p.as_dict() for p in (self.problems or (self.first,))]


class DeltaConflict(DeltaError):
    """同一键同时出现在 added 与 removed（跨增量），拒绝合并。"""


@dataclass(frozen=True)
class FaceConfig:
    """面路径配置（快照 / 增量目录 / AST 扫描根 / 锁）。"""

    face: str
    snapshot: Path
    delta_dir: Path
    root_dir: Path
    lock_path: Path
    package: str | None = None

    def delta_files(self) -> tuple[Path, ...]:
        if not self.delta_dir.is_dir():
            return ()
        return tuple(sorted(self.delta_dir.glob("*.json")))


def _resolve(base: Path, value: str | Path | None, default_rel: str) -> Path:
    if value is None:
        return base / default_rel
    path = Path(value)
    return path if path.is_absolute() else base / path


def face_config(
    root: str | Path,
    face: str = DEPS_FACE,
    *,
    snapshot: str | Path | None = None,
    root_dir: str | Path | None = None,
    package: str | None = None,
) -> FaceConfig:
    """按项目根推导面配置；``snapshot`` / ``root_dir`` 可覆盖（绝对或相对 root）。"""
    base = Path(root)
    snap = _resolve(base, snapshot, DEFAULT_SNAPSHOT_REL)
    scan = _resolve(base, root_dir, DEFAULT_ROOT_REL)
    return FaceConfig(
        face=face,
        snapshot=snap,
        delta_dir=snap.parent / f"{face}.d",
        root_dir=scan,
        lock_path=base / LOCK_REL,
        package=package,
    )


def load_snapshot(
    root: str | Path,
    face: str = DEPS_FACE,
    config: FaceConfig | None = None,
) -> dict[str, Any]:
    """读快照；缺失返回空文档（宿主兼容），坏 JSON / 非对象抛 :class:`DeltaError`。"""
    cfg = config or face_config(root, face)
    if not cfg.snapshot.is_file():
        return {}
    rel = _display(cfg.snapshot, Path(root))
    try:
        raw = json.loads(cfg.snapshot.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        problem = Problem("deps_graph_unavailable", f"快照不可读：{exc}", rel)
        raise DeltaError(problem.reason, problem.message, path=rel, problems=(problem,)) from exc
    if not isinstance(raw, dict):
        problem = Problem("deps_graph_unavailable", "快照顶层必须是对象", rel)
        raise DeltaError(problem.reason, problem.message, path=rel, problems=(problem,))
    return raw


def _validate_table(
    table: object, label: str, path: str, task_id: str
) -> list[Problem]:
    problems: list[Problem] = []
    if not isinstance(table, dict):
        problems.append(Problem("bad_delta_schema", f"{label} 必须是对象", path, task_id))
        return problems
    for owner, targets in table.items():
        if not isinstance(owner, str) or not owner:
            problems.append(
                Problem("bad_delta_schema", f"{label} 的键必须是非空字符串", path, task_id)
            )
            continue
        if not isinstance(targets, list):
            problems.append(
                Problem("bad_delta_schema", f"{label}[{owner!r}] 必须是列表", path, task_id)
            )
            continue
        if any(not isinstance(target, str) or not target for target in targets):
            problems.append(
                Problem(
                    "bad_delta_schema",
                    f"{label}[{owner!r}] 的项必须是非空字符串",
                    path,
                    task_id,
                )
            )
    return problems


def _delta_nonempty(added: Mapping[str, Any], removed: Mapping[str, Any]) -> bool:
    for table in _TABLES:
        for side in (added.get(table), removed.get(table)):
            if isinstance(side, dict) and any(side.values()):
                return True
    dynamic = added.get("dynamic_imports")
    return isinstance(dynamic, list) and bool(dynamic)


def validate_delta(path: str | Path, face: str = DEPS_FACE) -> list[Problem]:
    """校验单个增量文件；返回结构化问题列表（空列表 = 合法，不抛栈）。"""
    file_path = Path(path)
    shown = file_path.as_posix()
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return [Problem("bad_delta_json", f"增量不可读：{exc}", shown, file_path.stem)]
    if not isinstance(raw, dict):
        return [Problem("bad_delta_schema", "增量顶层必须是对象", shown, file_path.stem)]

    task_id = raw.get("task_id")
    tid = task_id if isinstance(task_id, str) else ""
    problems: list[Problem] = []

    def add(reason: str, message: str) -> None:
        problems.append(Problem(reason, message, shown, tid or file_path.stem))

    if raw.get("schema_version") != SCHEMA_VERSION:
        add("bad_delta_schema", f"schema_version 必须是 {SCHEMA_VERSION}")
    if not tid or not _TASK_ID_RE.match(tid):
        add("bad_delta_task_id", f"task_id 非法：{task_id!r}")
    elif tid != file_path.stem:
        add("bad_delta_task_id", f"task_id 必须与文件名一致（{tid} != {file_path.stem}）")
    if raw.get("face") != face:
        add("bad_delta_face", f"face 必须是 {face!r}，实际 {raw.get('face')!r}")

    added = raw.get("added")
    removed = raw.get("removed")
    for name, value, allowed in (
        ("added", added, _ADDED_KEYS),
        ("removed", removed, _TABLES),
    ):
        if not isinstance(value, dict):
            add("bad_delta_schema", f"{name} 必须是对象")
            continue
        unknown = sorted(set(value) - set(allowed))
        if unknown:
            add("bad_delta_schema", f"{name} 含非法键：{', '.join(unknown)}")
        for table in _TABLES:
            if table in value:
                problems.extend(
                    _validate_table(value[table], f"{name}.{table}", shown, tid or file_path.stem)
                )
    if isinstance(added, dict):
        dynamic = added.get("dynamic_imports")
        if dynamic is not None and (
            not isinstance(dynamic, list)
            or any(not isinstance(item, str) or not item for item in dynamic)
        ):
            add("bad_delta_schema", "added.dynamic_imports 必须是非空字符串列表")
    if isinstance(added, dict) and isinstance(removed, dict):
        if not _delta_nonempty(added, removed):
            add("bad_delta_empty", "added / removed 至少一侧非空")
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        add("bad_delta_schema", "reason 必须是非空字符串")
    return problems


def delta_template(task_id: str, face: str = DEPS_FACE) -> dict[str, Any]:
    """可复制的合法片段骨架（错误恢复提示与规则文档共享同一份字段清单）。

    片段只允许 ``schema_version`` / ``task_id`` / ``face`` / ``reason`` /
    ``added`` / ``removed`` 六个键；``task_id`` 必须与文件名一致，
    ``added / removed`` 至少一侧非空。``removed`` 不接受 ``dynamic_imports``。
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "face": face,
        "reason": "填写本次新增/删除依赖边的理由",
        "added": {"hard": {}, "delayed": {}, "dynamic_imports": []},
        "removed": {"hard": {}, "delayed": {}},
    }


@dataclass(frozen=True)
class DeltaFile:
    """一个已校验的增量文件。"""

    path: Path
    task_id: str
    document: dict[str, Any]


@dataclass(frozen=True)
class DeltaLoad:
    """全部增量的读取结果（坏文件进 ``problems``，不抛异常）。"""

    deltas: tuple[DeltaFile, ...]
    problems: tuple[Problem, ...]


def load_deltas(
    root: str | Path,
    face: str = DEPS_FACE,
    config: FaceConfig | None = None,
) -> DeltaLoad:
    """读 ``<delta_dir>/*.json``；坏文件只记录结构化问题，不打断其它增量。"""
    cfg = config or face_config(root, face)
    deltas: list[DeltaFile] = []
    problems: list[Problem] = []
    for path in cfg.delta_files():
        found = validate_delta(path, face)
        if found:
            problems.extend(found)
            continue
        document = json.loads(path.read_text(encoding="utf-8"))
        deltas.append(DeltaFile(path, path.stem, document))
    return DeltaLoad(
        tuple(sorted(deltas, key=lambda item: item.task_id)),
        tuple(problems),
    )


@dataclass(frozen=True)
class MergedView:
    """``快照 ∪ 增量`` 的读时视图。"""

    face: str
    document: dict[str, Any]
    task_ids: tuple[str, ...]
    deltas: tuple[DeltaFile, ...]
    missing_snapshot: bool


def _merge_document(
    snapshot: Mapping[str, Any], deltas: Iterable[DeltaFile]
) -> dict[str, Any]:
    tables: dict[str, dict[str, set[str]]] = {name: {} for name in _TABLES}
    for name in _TABLES:
        raw = snapshot.get(name)
        if not isinstance(raw, Mapping):
            continue
        for owner, targets in raw.items():
            if isinstance(targets, (list, tuple)):
                tables[name][str(owner)] = {
                    item for item in targets if isinstance(item, str)
                }

    added_keys: set[tuple[str, str, str]] = set()
    removed_keys: set[tuple[str, str, str]] = set()
    dynamic: set[str] = set()
    raw_dynamic = snapshot.get("dynamic_imports")
    if isinstance(raw_dynamic, (list, tuple)):
        dynamic.update(item for item in raw_dynamic if isinstance(item, str))
    for delta in deltas:
        added = delta.document.get("added") or {}
        removed = delta.document.get("removed") or {}
        for table in _TABLES:
            for owner, targets in (added.get(table) or {}).items():
                for target in targets:
                    added_keys.add((table, owner, target))
            for owner, targets in (removed.get(table) or {}).items():
                for target in targets:
                    removed_keys.add((table, owner, target))
        for target in added.get("dynamic_imports") or ():
            dynamic.add(target)

    overlap = sorted(added_keys & removed_keys)
    if overlap:
        listed = ", ".join(f"{table}: {owner} -> {target}" for table, owner, target in overlap)
        problem = Problem("delta_conflict", f"增量冲突（同键同时 added/removed）：{listed}")
        raise DeltaConflict(problem.reason, problem.message, problems=(problem,))

    for table, owner, target in removed_keys:
        tables[table].get(owner, set()).discard(target)
    for table, owner, target in added_keys:
        tables[table].setdefault(owner, set()).add(target)

    document = dict(snapshot)
    document.setdefault("schema_version", SCHEMA_VERSION)
    for table in _TABLES:
        document[table] = {
            owner: sorted(targets)
            for owner, targets in sorted(tables[table].items())
            if targets
        }
    for name in ("wildcards", "owner_notes", "edge_notes"):
        document.setdefault(name, {})
    if dynamic:
        document["dynamic_imports"] = sorted(dynamic)
    return document


def merged_view(
    root: str | Path,
    face: str = DEPS_FACE,
    config: FaceConfig | None = None,
) -> MergedView:
    """读快照 ∪ 全部增量；坏快照 / 坏增量 / 冲突抛 :class:`DeltaError`。"""
    cfg = config or face_config(root, face)
    snapshot = load_snapshot(root, face, cfg)
    loaded = load_deltas(root, face, cfg)
    if loaded.problems:
        first = loaded.problems[0]
        raise DeltaError(
            first.reason,
            first.message,
            path=first.path,
            task_id=first.task_id,
            problems=loaded.problems,
        )
    if not snapshot and not loaded.deltas:
        return MergedView(face, {}, (), (), missing_snapshot=True)
    if snapshot:
        # 坏 schema 的快照必须 fail-closed（不得被「补齐空表」掩盖成可解码）。
        try:
            deps_query.decode(snapshot)
        except ValueError as exc:
            rel = _display(cfg.snapshot, Path(root))
            problem = Problem("deps_graph_unavailable", f"快照不可解码：{exc}", rel)
            raise DeltaError(
                problem.reason, problem.message, path=rel, problems=(problem,)
            ) from exc
    document = _merge_document(snapshot, loaded.deltas)
    try:
        deps_query.decode(document)
    except ValueError as exc:
        rel = _display(cfg.snapshot, Path(root))
        problem = Problem("deps_graph_unavailable", f"合并视图不可解码：{exc}", rel)
        raise DeltaError(problem.reason, problem.message, path=rel, problems=(problem,)) from exc
    return MergedView(
        face,
        document,
        tuple(delta.task_id for delta in loaded.deltas),
        loaded.deltas,
        False,
    )


def partition_ast_edges(
    edges: Mapping[str, Mapping[str, bool]],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """AST 边 → (hard, delayed) 表（排除自身及子孙边，值排序去重）。"""
    hard: dict[str, set[str]] = {}
    delayed: dict[str, set[str]] = {}
    for owner, targets in edges.items():
        for target, top_level in targets.items():
            if target == owner or target.startswith(owner + "."):
                continue
            (hard if top_level else delayed).setdefault(owner, set()).add(target)
    return (
        {owner: sorted(targets) for owner, targets in sorted(hard.items())},
        {owner: sorted(targets) for owner, targets in sorted(delayed.items())},
    )


def edge_set_digest(
    hard: Mapping[str, Iterable[str]], delayed: Mapping[str, Iterable[str]]
) -> str:
    """hard / delayed 两张表的边集摘要（AST 边集 canonical，与 commit 无关）。"""
    edges = [
        (owner, target)
        for table in (hard, delayed)
        for owner, targets in table.items()
        for target in targets
    ]
    return input_digest(Path("."), edges)


def ast_edge_digest(root: str | Path, config: FaceConfig | None = None) -> str:
    """按当前 AST 现算边集摘要（``root`` 仅用于定位扫描根，不读文件字节）。"""
    cfg = config or face_config(root, DEPS_FACE)
    hard, delayed = partition_ast_edges(
        deps_query.ast_edges(root=cfg.root_dir, package=cfg.package)
    )
    return edge_set_digest(hard, delayed)


def freshness(
    root: str | Path,
    face: str = DEPS_FACE,
    config: FaceConfig | None = None,
) -> Fresh | Stale | Unknown:
    """面快照新鲜度：``inputs_digest`` 与当前 AST 边集比对（只读，不写盘）。

    - 扫描根不存在 → :class:`Unknown`（``root_missing``）：空边集摘要不是「合法空包」
      的证据，继续比对会同时制造假 stale 与假 fresh；
    - 快照缺失 / 无 ``inputs_digest`` / 不可读 → :class:`Unknown`（降级，不误判）；
    - 一致 → :class:`Fresh`；不一致 → :class:`Stale`（基线可能陈旧，仅 warn）。
    """
    cfg = config or face_config(root, face)
    if not cfg.root_dir.is_dir():
        return Unknown(reason="root_missing")
    try:
        snapshot = load_snapshot(root, face, cfg)
    except DeltaError as exc:
        return Unknown(reason=f"snapshot_unavailable:{exc.reason}")
    recorded = snapshot.get("inputs_digest") if isinstance(snapshot, Mapping) else None
    if not isinstance(recorded, str) or not recorded:
        return Unknown(reason="no_inputs_digest")
    expected = ast_edge_digest(root, cfg)
    if expected == recorded:
        return Fresh()
    return Stale(expected=expected, actual=recorded)


def _display(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()
