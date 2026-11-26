"""deps 面 materialize 与增量派生（merge 点单写、E042 逃逸口改道）。

设计基线 ``design/shared-surface-snapshot-design.md`` §4.2 / §5.2：
锁（与 ``surfaces assemble`` 同一把仓库级锁）+ 快照摘要 CAS + 原子写；
``derive_delta`` 供任务分支登记新增 AST 边（不再手改整份 ``deps.json``）。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orchd.deps as deps_query
from orchd.ledger import _write_text_atomic
from orchd.lockfile import ExclusiveFileLock
from orchd.surfaces_delta import (
    DEPS_FACE,
    SCHEMA_VERSION,
    TASK_BRANCH_PREFIX,
    DeltaError,
    FaceConfig,
    MergedView,
    Problem,
    edge_set_digest,
    face_config,
    load_snapshot,
    merged_view,
    partition_ast_edges,
)

__all__ = (
    "MaterializePlan",
    "derive_delta",
    "materialize",
)

_TABLES = ("hard", "delayed")
_EXTENSION_TABLES = ("wildcards", "owner_notes", "edge_notes", "scc_ratchet", "dynamic_imports")
_TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_CAS_RETRIES = 3


def _display(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _dumps(document: Mapping[str, Any]) -> str:
    return json.dumps(document, ensure_ascii=False, indent=1) + "\n"


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def _table_edges(document: Mapping[str, Any], table: str) -> set[tuple[str, str]]:
    raw = document.get(table)
    if not isinstance(raw, Mapping):
        return set()
    return {
        (owner, target)
        for owner, targets in raw.items()
        if isinstance(targets, (list, tuple))
        for target in targets
        if isinstance(target, str)
    }


def _merged_drift(
    merged: Mapping[str, Any], truth: Mapping[str, Any]
) -> list[str]:
    """快照 ∪ 增量 与 AST 真源的逐边差（双向，口径与 deps check 一致）。"""
    drift: list[str] = []
    for table in _TABLES:
        declared = _table_edges(merged, table)
        actual = _table_edges(truth, table)
        for owner, target in sorted(actual - declared):
            drift.append(f"{table}: 未登记边 {owner} -> {target}")
        for owner, target in sorted(declared - actual):
            drift.append(f"{table}: 僵尸边 {owner} -> {target}")
    return drift


def _table_diff(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> dict[str, dict[str, list[str]]]:
    changes: dict[str, dict[str, list[str]]] = {}
    for table in _TABLES:
        old = _table_edges(before, table)
        new = _table_edges(after, table)
        added = sorted(f"{owner} -> {target}" for owner, target in new - old)
        removed = sorted(f"{owner} -> {target}" for owner, target in old - new)
        if added or removed:
            changes[table] = {"added": added, "removed": removed}
    return changes


def _current_branch(root: Path) -> str | None:
    from orchd.gitops.query import get_current_branch

    return get_current_branch(root)


@dataclass(frozen=True)
class MaterializePlan:
    """``materialize`` 的计划 / 结果（dry-run 与执行共享同一形状）。"""

    face: str
    snapshot_path: str
    delta_dir: str
    task_ids: tuple[str, ...]
    dry_run: bool
    applied: bool
    deleted: tuple[str, ...]
    snapshot_changes: dict[str, dict[str, list[str]]]
    #: 零增量时的「快照 ↔ AST 真源」观测差（只报不写；task-delta-integrity）。
    drift: tuple[str, ...] = ()


def materialize(
    root: str | Path,
    face: str = DEPS_FACE,
    *,
    dry_run: bool = False,
    config: FaceConfig | None = None,
) -> MaterializePlan:
    """merge 点物化：单写快照 + 删除已并入增量（幂等；无增量时不动快照）。

    Raises:
        DeltaError: 任务分支、坏增量、增量与 AST 不一致、CAS 重试耗尽。
    """
    root_path = Path(root)
    cfg = config or face_config(root_path, face)
    snapshot_shown = _display(cfg.snapshot, root_path)
    delta_dir_shown = _display(cfg.delta_dir, root_path)
    branch = _current_branch(root_path)
    if branch and branch.startswith(TASK_BRANCH_PREFIX):
        raise DeltaError(
            "task_branch",
            f"materialize 不得在任务分支执行（当前 {branch}）",
            path=snapshot_shown,
        )

    snapshot_document = load_snapshot(root_path, face, cfg)
    view = merged_view(root_path, face, cfg)
    if not view.deltas:
        # task-delta-integrity：零增量**不等于**快照与真源一致。原实现在此早退，
        # 未跟踪/未折叠的增量蒸发时既无折叠也无对拍（静默）。这里只做观测：
        # 计算真源与快照的差并随计划返回，不写盘、不删文件、不改变幂等语义。
        # 补摘要落盘由 ``deps sync --point merge --apply``（trunk 显式同步）负责。
        drift = _snapshot_drift(cfg, snapshot_document)
        return MaterializePlan(
            face, snapshot_shown, delta_dir_shown, (), dry_run, False, (), {}, drift
        )
    target = _materialize_target(cfg, view, snapshot_shown)
    changes = _table_diff(snapshot_document, target)
    if dry_run:
        return MaterializePlan(
            face, snapshot_shown, delta_dir_shown, view.task_ids, True, False, (), changes
        )
    deleted = _apply_materialize(root_path, cfg, snapshot_shown)
    return MaterializePlan(
        face, snapshot_shown, delta_dir_shown, view.task_ids, False, True, deleted, changes
    )


def _snapshot_drift(
    cfg: FaceConfig, document: dict[str, Any]
) -> tuple[str, ...]:
    """零增量时观测「快照与 AST 真源」的差（只读；真源不可算则返回空）。

    与 :func:`_materialize_target` 的差别只在**不抛错**：这里没有任何待折叠的
    增量，漂移说明快照缺边（典型成因：任务写了增量却没进提交），属可审计事实，
    由调用方按既有 degraded 通道透出，不阻断已完成的 merge。
    """
    try:
        target = _truth_document(cfg, document)
    except ValueError:
        return ()
    drift = list(_merged_drift(document, target))
    if document.get("inputs_digest") != target.get("inputs_digest"):
        drift.append(
            "inputs_digest: "
            f"{document.get('inputs_digest')!r} -> {target.get('inputs_digest')!r}"
        )
    return tuple(drift)


def _materialize_target(
    cfg: FaceConfig, view: MergedView, snapshot_shown: str
) -> dict[str, Any]:
    try:
        target = _truth_document(cfg, view.document)
    except ValueError as exc:
        problem = Problem(
            "deps_graph_unavailable", f"重算真源失败：{exc}", snapshot_shown
        )
        raise DeltaError(
            problem.reason, problem.message, path=snapshot_shown, problems=(problem,)
        ) from exc
    drift = _merged_drift(view.document, target)
    if drift:
        listed = "; ".join(drift[:8])
        problem = Problem(
            "materialize_drift",
            f"快照 ∪ 增量与 AST 不一致（{len(drift)} 条）：{listed}",
            snapshot_shown,
        )
        raise DeltaError(
            problem.reason, problem.message, path=snapshot_shown, problems=(problem,)
        )
    return target


def _apply_materialize(
    root_path: Path, cfg: FaceConfig, snapshot_shown: str
) -> tuple[str, ...]:
    cfg.lock_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.snapshot.parent.mkdir(parents=True, exist_ok=True)
    lock = ExclusiveFileLock(cfg.lock_path)
    lock.acquire(blocking=True, timeout_s=30.0)
    try:
        digest = _digest(cfg.snapshot)
        for _ in range(_CAS_RETRIES):
            fresh = merged_view(root_path, cfg.face, cfg)
            if not fresh.deltas:
                return ()
            target = _materialize_target(cfg, fresh, snapshot_shown)
            if _digest(cfg.snapshot) != digest:
                digest = _digest(cfg.snapshot)
                continue
            _write_text_atomic(cfg.snapshot, _dumps(target))
            deleted: list[str] = []
            for delta in fresh.deltas:
                shown = _display(delta.path, root_path)
                try:
                    delta.path.unlink()
                except FileNotFoundError:
                    pass
                deleted.append(shown)
            return tuple(deleted)
        raise DeltaError(
            "cas_conflict",
            f"快照在 {_CAS_RETRIES} 次重试内持续被并发改写，materialize 中止",
            path=snapshot_shown,
        )
    finally:
        lock.release()


def _normalize_added(table: Mapping[str, Iterable[str]] | None) -> dict[str, list[str]]:
    normalized: dict[str, list[str]] = {}
    for owner, targets in (table or {}).items():
        values = sorted({target for target in targets if target})
        if values:
            normalized[owner] = values
    return normalized


def derive_delta(
    root: str | Path,
    task_id: str,
    *,
    added_hard: Mapping[str, Iterable[str]] | None = None,
    added_delayed: Mapping[str, Iterable[str]] | None = None,
    removed_hard: Mapping[str, Iterable[str]] | None = None,
    removed_delayed: Mapping[str, Iterable[str]] | None = None,
    reason: str,
    face: str = DEPS_FACE,
    config: FaceConfig | None = None,
) -> Path:
    """派生 / 合并本任务的增量文件（E042 逃逸口改道：写增量而非整份快照）。

    幂等：同名文件已存在时按表取并集后重写；写盘经 ``_write_text_atomic``（LF）。
    ``removed_*`` 与 ``added_*`` 同键互斥（由 ``surfaces_delta._merge_document``
    在 merge 点拒绝冲突），本函数只负责把两边写进同一份增量。
    """
    if not _TASK_ID_RE.match(task_id):
        raise ValueError(f"task_id 非法：{task_id!r}")
    cfg = config or face_config(root, face)
    path = cfg.delta_dir / f"{task_id}.json"
    added: dict[str, Any] = {
        "hard": _normalize_added(added_hard),
        "delayed": _normalize_added(added_delayed),
        "dynamic_imports": [],
    }
    removed: dict[str, Any] = {
        "hard": _normalize_added(removed_hard),
        "delayed": _normalize_added(removed_delayed),
    }
    if path.is_file():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing.get("face") == face and existing.get("task_id") == task_id:
            old_added = existing.get("added") or {}
            for table in _TABLES:
                merged = dict(added[table])
                for owner, targets in _normalize_added(old_added.get(table)).items():
                    merged[owner] = sorted(set(merged.get(owner, ())) | set(targets))
                added[table] = merged
            old_removed = existing.get("removed") or {}
            for table in _TABLES:
                merged = dict(removed[table])
                for owner, targets in _normalize_added(old_removed.get(table)).items():
                    merged[owner] = sorted(set(merged.get(owner, ())) | set(targets))
                removed[table] = merged
    document = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "face": face,
        "added": added,
        "removed": removed,
        "reason": reason,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(path, _dumps(document))
    return path


def _truth_document(cfg: FaceConfig, base: Mapping[str, Any]) -> dict[str, Any]:
    """按 AST 重算可派生部分，保留扩展表（D10：扩展表只在 merge 点人工裁决）。"""
    hard, delayed = partition_ast_edges(
        deps_query.ast_edges(root=cfg.root_dir, package=cfg.package)
    )
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "hard": hard,
        "delayed": delayed,
        "inputs_digest": edge_set_digest(hard, delayed),
    }
    for name in _EXTENSION_TABLES:
        if name in base:
            document[name] = base[name]
    for name in ("wildcards", "owner_notes", "edge_notes"):
        document.setdefault(name, {})
    deps_query.decode(document)
    return document
