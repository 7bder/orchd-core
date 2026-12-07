"""orchd CLI 路由：deps 依赖图子命令组（task-deps-host-init）。

  - ``deps init``：按 AST 生成五表 ``deps.json``（空图合法）；``--dry-run`` 只打印，
    ``--force`` 覆盖既有真源。
  - ``deps check``：把真源与 AST 对拍（未声明边 / 僵尸声明 / 分组漂移 / 环）；
    漂移退出码 1，缺真源或结构非法等配置错退出码 2。
  - ``deps sync``：把 hard / delayed 两张表重算为 AST 现值（保留 wildcards /
    owner_notes / edge_notes / scc_ratchet / dynamic_imports）；默认只打印，
    ``--apply`` 才写盘。

引擎仓（``root=orchd``）与宿主仓（任意包根）共用同一解析器
（:mod:`orchd.deps`）；本模块只读 AST / JSON，写盘仅限 ``init`` / ``sync --apply``
的目标文件。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from orchd import deps as deps_query
from orchd.cli._util import _find_orchd_dir
from orchd.ledger import _write_text_atomic
from orchd.lockfile import ExclusiveFileLock
from orchd.repo_role import is_engine_repo
from orchd.surfaces_delta import (
    DeltaError,
    FaceConfig,
    Stale,
    Unknown,
    delta_template,
    edge_set_digest,
    face_config as _delta_face_config,
    freshness,
    load_snapshot,
    merged_view,
    partition_ast_edges,
)
from orchd.surface_writer import DEPS_JSON, write_json_surface
from orchd.surfaces_delta_materialize import derive_delta, materialize

__all__ = ("register",)

DEFAULT_DEPS_REL = ".orchd/shared/deps.json"
DEFAULT_ROOT = "orchd"
#: 读-改-写 CAS 重试上限（锁内仍校验快照摘要，失配重读重算）。
_CAS_RETRIES = 3
_OWNER_NOTE = (
    "deps init 生成：顶层 import→hard；函数/类内 import→delayed；"
    "自身及子孙边不入表；wildcards 仅溯源不放行。"
)


def _project_root_from_cwd() -> Path:
    """与其它 CLI 命令同口径：先找 ``.orchd``，项目根为其父目录。"""
    return Path(_find_orchd_dir()).parent


def _infer_scan_root(project_root: Path) -> Path:
    """宿主未配置扫描根时的推断：``src/<唯一包>`` → ``src/`` → 唯一包目录 → 仓根。

    引擎仓不走此路径（保持 ``root=orchd``）；宿主没有 ``orchd/`` 与生成器，硬套默认值
    只会 ``no_root`` 失败，因此按常见布局推断并保留 ``--root`` 显式覆盖。
    """
    src = project_root / "src"
    if src.is_dir():
        packages = sorted(
            item for item in src.iterdir()
            if item.is_dir() and (item / "__init__.py").is_file()
            and not item.name.startswith(".")
        )
        if len(packages) == 1:
            return packages[0].relative_to(project_root)
        return Path("src")
    packages = sorted(
        item for item in project_root.iterdir()
        if item.is_dir() and (item / "__init__.py").is_file()
        and item.name not in {".orchd", ".git", "tests", "docs", "scripts"}
        and not item.name.startswith(".")
    )
    if len(packages) == 1:
        return packages[0].relative_to(project_root)
    return Path(".")


def _declared_scan_root(project_root: Path) -> bool:
    """``guards.json`` 是否**显式**声明 deps.root（用于区分默认值与宿主意图）。"""
    try:
        from orchd.guards import load_guards_config

        config = load_guards_config(project_root)
    except Exception:  # noqa: BLE001 - 配置非法时交给 gate_policy 的降级路径
        return False
    entry = next((item for item in config.entries if item.name == "deps"), None)
    return bool(entry and "root" in (entry.options or {}))


def resolve_face(
    project_root: Path,
    *,
    root: str | None = None,
    package: str | None = None,
    deps: str | None = None,
) -> FaceConfig:
    """deps 扫描面单一真源（deps 子命令与 docs 新鲜度共用）。

    优先级：显式 ``root`` / ``package`` / ``deps`` → 宿主 ``guards.json`` 的 ``deps``
    段 → 引擎仓默认 ``orchd`` → 非引擎仓按布局推断（:func:`_infer_scan_root`）。
    宿主布局下 ``docs check`` 曾因另起一条默认根路径（``surfaces_delta.face_config``
    的 ``orchd``）而与 ``deps check/sync`` 错面，故此处收敛为唯一入口。
    """
    policy = None
    try:
        from orchd.guards.deps import gate_policy

        policy, _ = gate_policy(project_root)
    except Exception:  # noqa: BLE001 - 配置不可读/非法时回退引擎默认值
        policy = None
    deps_rel = deps or (policy.deps_rel if policy else DEFAULT_DEPS_REL)
    if root:
        scan = root
    elif policy is not None and policy.root and (
        is_engine_repo(project_root) or _declared_scan_root(project_root)
    ):
        scan = policy.root
    elif is_engine_repo(project_root):
        scan = DEFAULT_ROOT
    else:
        scan = _infer_scan_root(project_root).as_posix()
    root_dir = project_root / scan
    derived = package or (policy.package if policy else None) or ""
    resolved_package = derived or root_dir.name or project_root.name
    return _face_config(
        project_root, project_root / deps_rel, root_dir, resolved_package
    )


def _paths(args: argparse.Namespace, project_root: Path) -> tuple[Path, Path, str]:
    """解析 ``--deps`` / ``--root`` / ``--package`` 三元组。

    三元组来自 :func:`resolve_face`（扫描面唯一真源），此处只做解构，
    不得再复制优先级判断（否则 docs 新鲜度与 deps check 会再次错面）。
    """
    cfg = resolve_face(
        project_root,
        root=args.root or None,
        package=args.package or None,
        deps=args.deps or None,
    )
    return cfg.snapshot, cfg.root_dir, cfg.package or cfg.root_dir.name


_partition = partition_ast_edges


def _face_config(
    project_root: Path, deps_path: Path, root_dir: Path, package: str
):
    """命令行三元组 → 面配置（增量目录与快照同父目录的 ``deps.d/``）。"""
    return _delta_face_config(
        project_root,
        "deps",
        snapshot=deps_path,
        root_dir=root_dir,
        package=package,
    )


def _document(
    root_dir: Path, package: str, *, base: dict | None = None
) -> dict:
    """生成可 ``decode`` 的五表文档（``sync`` 可传入保留扩展表的 base）。"""
    hard, delayed = _partition(
        deps_query.ast_edges(root=root_dir, package=package)
    )
    doc: dict = dict(base or {})
    doc["schema_version"] = 1
    doc["hard"] = hard
    doc["delayed"] = delayed
    # 新鲜度键：AST 边集摘要（D2/D4）；与 inc 增量无关，仅 merge 物化与 trunk 重算落盘。
    doc["inputs_digest"] = edge_set_digest(hard, delayed)
    doc.setdefault("wildcards", {})
    doc.setdefault("owner_notes", {"_global": {"reason": _OWNER_NOTE, "card": ""}})
    doc.setdefault("edge_notes", {})
    return doc


def _write(path: Path, doc: dict) -> None:
    """按 deps 面契约原子写盘（1 空格缩进保留行级 diff，显式 LF 行尾）。

    序列化与幂等判定由 :data:`orchd.surface_writer.DEPS_JSON` 统一：历史单行/
    多行快照重写后都收敛到同一字节形态；内容未变时不写盘。
    """
    write_json_surface(path, doc, format=DEPS_JSON, writer=_write_text_atomic)


def _display(path: Path, project_root: Path) -> str:
    """路径展示口径：项目内相对 posix，越界时回退绝对路径。"""
    try:
        return path.resolve().relative_to(project_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _error(reason: str, message: str, **extra: object) -> dict:
    """结构化配置错误（退出码 2 的载荷）。"""
    return {
        "ok": False,
        "reason": reason,
        "error": {"code": "E007", "message": message},
        **extra,
    }


def _delta_failure(exc: DeltaError, deps_path: Path) -> dict:
    """坏图错误载荷：归因到实际失败文件，片段错误附带可复制模板。

    旧实现把任何 ``DeltaError`` 都写成「依赖图不可用」，坏片段因此被读成
    「deps.json 坏了」，使用者会去改快照而不是片段。
    """
    path = (exc.path or exc.first.path or deps_path.as_posix()).replace("\\", "/")
    delta_dir = (deps_path.parent / "deps.d").as_posix()
    abs_delta = (deps_path.parent / "deps.d").resolve().as_posix()
    shown = path
    try:
        candidate = Path(path)
        if candidate.is_absolute():
            shown = candidate.resolve().relative_to(
                deps_path.parents[2].resolve()).as_posix()
    except (OSError, ValueError):
        pass
    is_delta = any(
        item == delta_dir or item.startswith(delta_dir + "/")
        or item == abs_delta or item.startswith(abs_delta + "/")
        for item in {path, shown}
    )
    subject = f"依赖增量片段不可用（{shown}）" if is_delta else f"依赖快照不可用（{shown}）"
    extra: dict[str, object] = {"details": exc.details()}
    if is_delta:
        task_id = exc.task_id or exc.first.task_id or Path(shown).stem
        extra["template"] = json.dumps(
            delta_template(task_id), ensure_ascii=False, indent=2
        )
        extra["hint"] = (
            f"按 template 修正 {shown}：task_id 必须与文件名一致，added / removed "
            "至少一侧非空，removed 不接受 dynamic_imports"
        )
    return _error("bad_deps", f"{subject}：{exc.message}", **extra)


def _cmd_deps_init(args: argparse.Namespace) -> tuple[dict, int]:
    """``deps init``：生成五表真源（空图合法）。"""
    project_root = _project_root_from_cwd()
    deps_path, root_dir, package = _paths(args, project_root)
    if deps_path.exists() and not args.force:
        return (
            _error(
                "exists",
                f"deps.json 已存在：{_display(deps_path, project_root)}（用 --force 覆盖）",
                path=_display(deps_path, project_root),
            ),
            2,
        )
    if not root_dir.is_dir():
        shown = _display(root_dir, project_root)
        return (
            _error(
                "no_root",
                f"扫描根目录不存在：{shown}",
                root=shown,
                hint=(
                    f"用 --root <项目内相对路径> 指定扫描根，例如 "
                    f"python .orchd/__main__.py deps init --root src/{project_root.name}"
                ),
            ),
            2,
        )
    doc = _document(root_dir, package)
    try:
        graph = deps_query.decode(doc)
    except ValueError as exc:
        return _error("bad_document", f"生成的 deps.json 不可解码：{exc}"), 2
    if not args.dry_run:
        _write(deps_path, doc)
    payload = {
        "ok": True,
        "command": "deps init",
        "path": _display(deps_path, project_root),
        "root": _display(root_dir, project_root),
        "package": package,
        "dry_run": bool(args.dry_run),
        "written": not args.dry_run,
        "hint": (
            f"下一步：python .orchd/__main__.py deps check --root "
            f"{_display(root_dir, project_root)}"
        ),
        "counts": {
            "hard": sum(len(v) for v in graph.hard.values()),
            "delayed": sum(len(v) for v in graph.delayed.values()),
        },
        "document": doc,
    }
    return payload, 0


def _load_document(
    project_root: Path,
    deps_path: Path,
    root_dir: Path,
    package: str,
    *,
    snapshot_only: bool,
) -> tuple[dict | None, list[str], dict | None]:
    """门禁输入 = 快照 ∪ ``deps.d/*``（``--snapshot-only`` 仅诊断）。

    返回 ``(document, delta_task_ids, error)``；坏快照 / 坏增量统一为
    ``bad_deps``（载荷仍带 E007 与结构化 details）。
    """
    config = _face_config(project_root, deps_path, root_dir, package)
    if snapshot_only:
        try:
            document = load_snapshot(project_root, "deps", config)
        except DeltaError as exc:
            return None, [], _error(
                "bad_deps", f"deps.json 非法：{exc.message}", details=exc.details()
            )
        if not document:
            return None, [], _error(
                "missing_deps", f"依赖真源不存在：{deps_path.as_posix()}"
            )
        return document, [], None
    try:
        view = merged_view(project_root, "deps", config)
    except DeltaError as exc:
        return None, [], _delta_failure(exc, deps_path)
    if view.missing_snapshot:
        return None, [], _error(
            "missing_deps", f"依赖真源不存在：{deps_path.as_posix()}"
        )
    return view.document, list(view.task_ids), None


def _drift(
    document: dict, root_dir: Path, package: str
) -> tuple[deps_query.DepsGraph | None, dict | None]:
    """对拍真源与 AST；返回 ``(graph, drift)``，配置错时返回 ``(None, error)``。"""
    if not root_dir.is_dir():
        return None, _error("no_root", f"扫描根目录不存在：{root_dir.as_posix()}")
    try:
        graph = deps_query.decode(document)
    except ValueError as exc:
        return None, _error("bad_deps", f"deps.json 非法：{exc}")
    edges = deps_query.ast_edges(root=root_dir, package=package)
    actual = {owner: tuple(sorted(targets)) for owner, targets in edges.items()}
    coverage = deps_query.coverage(actual, graph=graph)
    actual_hard, actual_delayed = _partition(edges)
    json_hard = {owner: sorted(targets) for owner, targets in graph.hard.items()}
    json_delayed = {owner: sorted(targets) for owner, targets in graph.delayed.items()}
    partition_diffs: list[str] = []
    for name, actual_table, json_table in (
        ("hard", actual_hard, json_hard),
        ("delayed", actual_delayed, json_delayed),
    ):
        extra = sorted(
            f"{owner} -> {target}"
            for owner in set(actual_table) | set(json_table)
            for target in set(actual_table.get(owner, ()))
            ^ set(json_table.get(owner, ()))
        )
        if extra:
            partition_diffs.append(f"{name} 表与 AST 分组不一致：{', '.join(extra)}")
    actual_edges = {
        (owner, target)
        for owner, targets in actual_hard.items()
        for target in targets
    } | {
        (owner, target)
        for owner, targets in actual_delayed.items()
        for target in targets
    }
    declared = {
        (owner, target)
        for owner, targets in graph.hard.items()
        for target in targets
    } | {
        (owner, target)
        for owner, targets in graph.delayed.items()
        for target in targets
    }
    zombie = sorted(f"{owner} -> {target}" for owner, target in declared - actual_edges)
    cycles = deps_query._sccs(graph.forward_top)
    drift = {
        "undeclared": list(coverage["undeclared"]),
        "wildcard_only": list(coverage["wildcard_only"]),
        "zombie": zombie,
        "partition_diffs": partition_diffs,
        "cycles": [list(group) for group in cycles],
    }
    return graph, drift


def _has_drift(drift: dict) -> bool:
    return any(drift[key] for key in drift)


def _cmd_deps_check(args: argparse.Namespace) -> tuple[dict, int]:
    """``deps check``：漂移退出码 1，配置错退出码 2。"""
    project_root = _project_root_from_cwd()
    deps_path, root_dir, package = _paths(args, project_root)
    document, delta_tasks, error = _load_document(
        project_root,
        deps_path,
        root_dir,
        package,
        snapshot_only=bool(getattr(args, "snapshot_only", False)),
    )
    if document is None:
        return error or _error("unavailable", "deps check 不可用"), 2
    # 先判新鲜度、再判内容（D4）：stale 只 warn + fix_command，内容漂移判据不变。
    config = _face_config(project_root, deps_path, root_dir, package)
    state = freshness(project_root, "deps", config)
    if isinstance(state, Stale):
        fresh_state = {
            "status": "stale",
            "reason": "inputs_digest_mismatch",
            "expected": state.expected,
            "actual": state.actual,
            "fix_command": "python .orchd/__main__.py deps sync --point merge --apply",
        }
    elif isinstance(state, Unknown):
        fresh_state = {"status": "unknown", "reason": state.reason}
    else:
        fresh_state = {"status": "fresh"}
    graph, drift = _drift(document, root_dir, package)
    if graph is None or drift is None:
        return drift or _error("unavailable", "deps check 不可用"), 2
    payload = {
        "ok": not _has_drift(drift),
        "command": "deps check",
        "path": _display(deps_path, project_root),
        "root": _display(root_dir, project_root),
        "package": package,
        "merged": not bool(getattr(args, "snapshot_only", False)),
        "deltas": delta_tasks,
        "drift": drift,
        "freshness": {"face": "deps", **fresh_state},
        "counts": {
            "hard": sum(len(v) for v in graph.hard.values()),
            "delayed": sum(len(v) for v in graph.delayed.values()),
        },
    }
    if fresh_state["status"] == "stale":
        payload["warnings"] = [{
            "check": "freshness",
            "face": "deps",
            "message": "deps 快照的 inputs_digest 与当前 AST 不一致（快照可能陈旧）",
            **fresh_state,
        }]
    return payload, 0 if payload["ok"] else 1


def _file_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def _read_base(
    project_root: Path, deps_path: Path, config
) -> tuple[dict | None, dict | None]:
    """读既有快照作为扩展表 base；坏文件返回结构化 ``bad_deps``。"""
    if not deps_path.is_file():
        return None, None
    try:
        document = load_snapshot(project_root, "deps", config)
    except DeltaError as exc:
        return None, _error(
            "bad_deps", f"既有 deps.json 不可读：{exc.message}", details=exc.details()
        )
    return document or None, None


def _task_id_from_branch(root: Path) -> str | None:
    """任务分支 → 任务 id；非任务分支返回 None（deps 主树仍走快照）。"""
    from orchd.gitops.query import get_current_branch

    branch = get_current_branch(root)
    prefix = "task/"
    if not branch or not branch.startswith(prefix):
        return None
    task_id = branch[len(prefix):].strip()
    return task_id or None


def _edge_sets(document: dict | None, table: str) -> set[tuple[str, str]]:
    raw = (document or {}).get(table)
    if not isinstance(raw, dict):
        return set()
    return {
        (owner, target)
        for owner, targets in raw.items()
        if isinstance(targets, (list, tuple))
        for target in targets
        if isinstance(target, str)
    }


def _edge_delta(
    before: dict | None, after: dict, table: str
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    old = _edge_sets(before, table)
    new = _edge_sets(after, table)
    added: dict[str, list[str]] = {}
    removed: dict[str, list[str]] = {}
    for owner, target in sorted(new - old):
        added.setdefault(owner, []).append(target)
    for owner, target in sorted(old - new):
        removed.setdefault(owner, []).append(target)
    return added, removed


def _apply_trunk(
    project_root: Path,
    deps_path: Path,
    root_dir: Path,
    package: str,
    config: FaceConfig,
) -> tuple[dict | None, dict | None]:
    """trunk 整份重算落盘（锁 + CAS）；供普通 sync 与 merge 点补摘要复用。

    返回 ``(doc, error)``：正常时 doc 非空、error 为空；CAS 冲突时 doc 为空、
    error 为可直接返回的 ``_error`` 载荷。
    """
    config.lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = ExclusiveFileLock(config.lock_path)
    lock.acquire(blocking=True, timeout_s=30.0)
    try:
        for _ in range(_CAS_RETRIES):
            digest = _file_digest(deps_path)
            base, error = _read_base(project_root, deps_path, config)
            if error is not None:
                return None, error
            doc = _document(root_dir, package, base=base)
            if _file_digest(deps_path) != digest:
                continue
            _write(deps_path, doc)
            return doc, None
        return None, _error(
            "cas_conflict",
            f"deps.json 在 {_CAS_RETRIES} 次重试内持续被并发改写",
            path=_display(deps_path, project_root),
        )
    finally:
        lock.release()


def _cmd_deps_sync(args: argparse.Namespace) -> tuple[dict, int]:
    """``deps sync``：默认只打印，``--apply`` 才写盘；``--point merge`` 走 materialize。"""
    project_root = _project_root_from_cwd()
    deps_path, root_dir, package = _paths(args, project_root)
    if not root_dir.is_dir():
        shown = _display(root_dir, project_root)
        return _error("no_root", f"扫描根目录不存在：{shown}"), 2
    config = _face_config(project_root, deps_path, root_dir, package)
    point = getattr(args, "point", "task")
    if point == "merge":
        try:
            plan = materialize(
                project_root, "deps", dry_run=not args.apply, config=config
            )
        except DeltaError as exc:
            return _error(exc.reason, exc.message, details=exc.details()), 2
        payload = {
            "ok": True,
            "command": "deps sync",
            "point": "merge",
            "path": _display(deps_path, project_root),
            "root": _display(root_dir, project_root),
            "package": package,
            "applied": bool(args.apply),
            "written": plan.applied,
            "plan": {
                "face": plan.face,
                "snapshot": plan.snapshot_path,
                "delta_dir": plan.delta_dir,
                "tasks": list(plan.task_ids),
                "dry_run": plan.dry_run,
                "applied": plan.applied,
                "deleted": list(plan.deleted),
                "snapshot_changes": plan.snapshot_changes,
                "drift": list(plan.drift),
            },
            "refreshed": False,
        }
        # D4：trunk 显式 merge 同步。零增量但有漂移（典型：直提 main 改源码后
        # 摘要没跟上）时重算整份快照（含 inputs_digest）→ freshness 转 Fresh。
        if args.apply and not plan.task_ids and plan.drift:
            _doc, error = _apply_trunk(
                project_root, deps_path, root_dir, package, config
            )
            if error is not None:
                return error, 2
            payload["written"] = True
            payload["refreshed"] = True
        return payload, 0
    base, error = _read_base(project_root, deps_path, config)
    if error is not None:
        return error, 2
    doc = _document(root_dir, package, base=base)
    try:
        deps_query.decode(doc)
    except ValueError as exc:
        return _error("bad_document", f"重算后的 deps.json 不可解码：{exc}"), 2

    # 任务分支只写本任务增量：deps.json 快照由 merge 点 materialize 单写。
    task_id = _task_id_from_branch(project_root)
    if task_id:
        added_hard, removed_hard = _edge_delta(base, doc, "hard")
        added_delayed, removed_delayed = _edge_delta(base, doc, "delayed")
        has_delta = any((added_hard, removed_hard, added_delayed, removed_delayed))
        delta_path = config.delta_dir / f"{task_id}.json"
        payload = {
            "ok": True,
            "command": "deps sync",
            "point": "task",
            "task_id": task_id,
            "path": _display(delta_path, project_root),
            "snapshot": _display(deps_path, project_root),
            "root": _display(root_dir, project_root),
            "package": package,
            "applied": bool(args.apply),
            "written": bool(args.apply and has_delta),
            "changed": has_delta,
            "added": {
                "hard": sum(len(v) for v in added_hard.values()),
                "delayed": sum(len(v) for v in added_delayed.values()),
            },
            "removed": {
                "hard": sum(len(v) for v in removed_hard.values()),
                "delayed": sum(len(v) for v in removed_delayed.values()),
            },
        }
        if has_delta and args.apply:
            derive_delta(
                project_root,
                task_id,
                added_hard=added_hard,
                added_delayed=added_delayed,
                removed_hard=removed_hard,
                removed_delayed=removed_delayed,
                reason="deps sync --point task（AST 与快照差）",
                config=config,
            )
        return payload, 0

    if args.apply:
        refreshed_doc, error = _apply_trunk(
            project_root, deps_path, root_dir, package, config
        )
        if error is not None:
            return error, 2
        assert refreshed_doc is not None
        doc = refreshed_doc
    return {
        "ok": True,
        "command": "deps sync",
        "point": "task",
        "path": _display(deps_path, project_root),
        "root": _display(root_dir, project_root),
        "package": package,
        "applied": bool(args.apply),
        "written": bool(args.apply),
        "document": doc,
    }, 0


def register(subparsers: argparse._SubParsersAction) -> None:
    """注册 ``deps`` 二级子命令组（init / check / sync）。"""
    parser = subparsers.add_parser(
        "deps",
        help="依赖图真源：deps init / deps check / deps sync",
    )
    sub = parser.add_subparsers(dest="deps_command", metavar="<子命令>")

    def _common(target: argparse.ArgumentParser) -> None:
        target.add_argument(
            "--deps", default=None,
            help=f"依赖真源（项目内相对路径，缺省 {DEFAULT_DEPS_REL}；"
            "guards.json 未配置时生效）",
        )
        target.add_argument(
            "--root", default=None,
            help=f"AST 扫描根（项目内相对路径，缺省 {DEFAULT_ROOT}；"
            "guards.json 未配置时生效）",
        )
        target.add_argument(
            "--package", default="",
            help="包名（缺省取 guards.json 配置或扫描根目录名）",
        )

    init_parser = sub.add_parser("init", help="生成五表 deps.json（空图合法）")
    _common(init_parser)
    init_parser.add_argument("--dry-run", action="store_true", help="只打印，不落盘")
    init_parser.add_argument("--force", action="store_true", help="覆盖既有真源")
    init_parser.set_defaults(func=_cmd_deps_init)

    check_parser = sub.add_parser("check", help="对拍真源与 AST（漂移退出码 1）")
    _common(check_parser)
    check_parser.add_argument(
        "--snapshot-only", action="store_true",
        help="仅诊断：只读快照、不叠加 deps.d/* 增量（缺省 merged）",
    )
    check_parser.set_defaults(func=_cmd_deps_check)

    sync_parser = sub.add_parser("sync", help="重算 hard/delayed 表（默认只打印）")
    _common(sync_parser)
    sync_parser.add_argument(
        "--apply", action="store_true", help="写盘（缺省只打印不落盘）"
    )
    sync_parser.add_argument(
        "--point", default="task", choices=("task", "merge"),
        help="同步点：task 重算快照（默认）；merge 走 materialize 并删除已并入增量",
    )
    sync_parser.set_defaults(func=_cmd_deps_sync)
