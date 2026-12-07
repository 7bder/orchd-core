"""amend 编排器（_amend_impl），调用四段；体内 2 条函数级 import 原样保留。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode, OrchdError

from .amend_admission import _amend_admission
from .amend_patch_fields import _amend_patch_fields
from .amend_persist_commit import _amend_persist_commit
from .amend_register_gate import _amend_register_gate

#: 提交未执行但**不算失败**的降级理由：no_changes 无条件成功；not_on_main 是
#: 分支守卫的既有降级；not_a_git_repo / git_unavailable 是「本机不具备提交通道」
#: （如临时目录跑单测、PATH 缺 git），回滚只会抹掉合法写入，语义更差。
_COMMIT_DEGRADE_REASONS = (
    "no_changes", "not_on_main", "not_a_git_repo", "git_unavailable",
    "no_paths",
)


def _amend_persist_transactional(
    persist, result: dict[str, Any], *, master_path: Path, **kwargs: Any,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """D9 变更即事务：master 落盘 + 自动提交，提交失败则回滚到调用前字节。

    ``amend``（含设计元数据写）在语义上是「一次事务」：只改不提交会让 main 常驻
    ``M .orchd/_master.json``，随后所有 ``claim`` 撞 E017。本包装层在提交失败
    （``performed=False`` 且理由不在 :data:`_COMMIT_DEGRADE_REASONS`）时把 master
    恢复成调用前字节，并在响应里留 ``commit_rollback``（不静默）。

    Args:
        persist: 实际落盘段（``_amend_persist_commit`` 或其等价实现）。
        result: 落盘段首参（amend 变更摘要，落盘段会就地补 ``commit`` 等键）。
        master_path: canonical master 路径。
        **kwargs: 透传给 ``persist`` 的关键字参数。

    Returns:
        ``(result, proposal_consumed)``；回滚时额外带 ``commit_rollback``。
    """
    original: bytes | None = None
    try:
        original = master_path.read_bytes()
    except OSError:
        original = None
    result, proposal_consumed = persist(result, master_path=master_path, **kwargs)
    commit = result.get("commit") if isinstance(result, dict) else None
    if isinstance(commit, dict) and commit.get("performed") is False \
            and commit.get("reason") not in _COMMIT_DEGRADE_REASONS:
        restored = False
        if original is not None:
            try:
                master_path.write_bytes(original)
                restored = True
            except OSError:
                restored = False
        result["commit_rollback"] = {
            "reason": commit.get("reason"),
            "restored": restored,
            "message": ("amend 已改但提交失败：master 已回滚到调用前字节，"
                        "不保留「已改未提交」半态"),
            "hint": "确认 git 环境（工作区/索引可写）后重跑；未重跑前改动不存在",
        }
    return result, proposal_consumed


# ── 终态共享面声明裁剪通道（code review 修复，task-shared-surface-admission）──
# revive 拒绝旧 fragments/generated 声明时给出的迁移命令必须**可执行**：终态卡走
# 常规 --remove-files-to-edit 会被终态矩阵拦（声明规范化「删的须不存在」）或撞
# amend_decl_empty。本通道只放行「唯一一种声明变更 = 移除已注册 fragments/generated
# 面路径」；任何其它字段变化/新增/非共享面路径仍走原矩阵（E007 行为不变）。
_PRUNE_EXCLUDED_FLAGS = (
    "files_to_edit", "exempt_files", "remove_exempt_files", "depends_on",
    "remove_depends_on",
    "verify_command", "verify_command_file", "reviewers", "files_to_read",
    "acceptance_criteria", "brief", "name", "verify_timeout_seconds",
    "additional_sources", "revise_terminal", "register", "allow_shared_write",
    "refresh_surface", "remove_refresh_surface",
)
_PRUNE_SURFACE_MODES = frozenset({"fragments", "generated"})


def _persist_rework_audit(
    *, store: Any, patch_task: str | None, decl_changes: Any,
    agent_id: str, result: dict[str, Any],
) -> dict[str, Any] | None:
    """把返工窗口内的声明变更落成 DECLARATION_REWORK 审计事件。

    master 持久化成功后才调用；审计失败不回滚已成功的 amend，但必须在结果
    中显式告警，避免轨迹静默丢失。
    """
    if not patch_task or not decl_changes:
        return None
    try:
        from orchd.onboard.lifecycle.rework import record_declaration_audit

        audit = record_declaration_audit(
            store, patch_task, decl_changes, agent_id=agent_id)
        if audit is not None:
            result["rework_declaration_audit"] = {
                "event_id": audit.get("event_id"),
                "count": len(decl_changes),
            }
        return audit
    except Exception as exc:  # noqa: BLE001 - 审计失败须可见
        result["rework_audit_warning"] = str(exc)
        return None


def _persist_read_set_projection_audit(
    *, store: Any, patch_task: str | None, change: Any,
    agent_id: str, result: dict[str, Any],
) -> None:
    """读集投影同步的留痕（task-card-read-set-projection）。

    ``files_to_read`` 的投影子集随写集/依赖自动重算，属派生事实而非作者意图；
    因此不静默：变更在响应里显式给出 ``derived_projection``（含 ``added`` 与
    ``dropped_reference``），并在 master 持久化成功后补一条 AMEND 审计事件
    （``fields=["files_to_read"]`` / ``reason="derived_projection"``）。审计失败
    不回滚已成功的 amend，但必须可见。
    """
    if not patch_task or not isinstance(change, dict):
        return
    result["derived_projection"] = {
        "fields": list(change.get("fields") or []),
        "reason": change.get("reason") or "derived_projection",
        "added": list(change.get("added") or []),
        "dropped_reference": list(change.get("dropped_reference") or []),
        "dropped_must_read": list(change.get("dropped_must_read") or []),
    }
    try:
        from orchd.contracts.events import EVENT_AMEND
        from orchd.gitops_ops import make_event

        store.append_event(make_event(
            patch_task, agent_id, EVENT_AMEND,
            reason="derived_projection",
            fields=list(change.get("fields") or ["files_to_read"]),
            added=list(change.get("added") or []),
            dropped_reference=list(change.get("dropped_reference") or []),
            dropped_must_read=list(change.get("dropped_must_read") or []),
            rationale=(
                "读集投影自动同步：must_read ≡ 写集、reference ≡ 上游写集；"
                "作者手写条目不受影响"),
            hint="master 为唯一权威，mod-*/spec.json 快照已同步",
        ))
        store.update_checkpoint(store.replay())
    except Exception as exc:  # noqa: BLE001 - 审计失败须可见
        result["derived_projection_audit_warning"] = str(exc)


def _surface_prune_plan(
    args, *, master, store, project_root: Path,
) -> dict[str, Any] | None:
    """终态卡共享面声明裁剪检测：命中返回计划；任何不匹配 → None（走原矩阵）。"""
    task_id = getattr(args, "task", None)
    removed = [str(p) for p in (getattr(args, "remove_files_to_edit", None) or ())]
    if not task_id or not removed:
        return None
    for name in _PRUNE_EXCLUDED_FLAGS:
        if getattr(args, name, None):
            return None
    target = next(
        (t for t in (master.tasks or [])
         if isinstance(t, dict) and t.get("id") == task_id),
        None,
    )
    if target is None:
        return None
    try:
        state = store.replay()
    except Exception:
        return None
    status = getattr(state.get(task_id), "status", "") if state else ""
    from orchd.contracts.events import TERMINAL_STATUSES

    if status not in TERMINAL_STATUSES:
        return None
    from orchd import surfaces as _surfaces
    from .amend_register_gate import _normalize_decl_path, _surface_hit

    specs = _surfaces.load_surfaces(project_root)
    declared = {
        _normalize_decl_path(p) for p in (target.get("files_to_edit") or [])
    }
    hits: list[dict[str, Any]] = []
    for raw in removed:
        key = _normalize_decl_path(raw)
        hit = _surface_hit(key, specs) if key else None
        if hit is None or hit[0].mode not in _PRUNE_SURFACE_MODES:
            return None
        spec = hit[0]
        hits.append({
            "declared": raw,
            "key": key,
            "surface": spec.name,
            "mode": spec.mode,
            "path": spec.path,
            "remove": key in declared,
        })
    return {"task_id": task_id, "target": target, "hits": hits}


def _sync_prune_snapshots(
    master, store_root: Path, touched: set[str],
) -> list[str]:
    """按 master 重写受影响的 mod-*/spec.json（与 split.amend 快照写入同形）。"""
    import json as _json

    from orchd.ledger import _write_text_atomic

    synced: list[str] = []
    tasks = master.tasks or []
    for module in master.modules or []:
        mod_id = str(module.get("id") or "") if isinstance(module, dict) else ""
        if not mod_id or mod_id not in touched:
            continue
        snapshot = {
            "module_id": mod_id,
            "module_name": module.get("name", ""),
            "module_role": module.get("role", ""),
            "tasks": [
                t for t in tasks
                if isinstance(t, dict) and t.get("module") == mod_id
            ],
        }
        spec_path = store_root / mod_id / "spec.json"
        if not spec_path.parent.is_dir():
            continue
        _write_text_atomic(
            spec_path,
            _json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
        )
        synced.append(str(spec_path))
    return synced


def _amend_surface_prune(
    args, *, master, store, orchd_dir: Path, master_path: Path,
    project_root: Path, agent_id: str,
) -> dict[str, Any] | None:
    """终态共享面声明裁剪：写 master + 同步快照 + AMEND 审计（可执行迁移命令落点）。"""
    plan = _surface_prune_plan(
        args, master=master, store=store, project_root=project_root)
    if plan is None:
        return None
    reason = str(getattr(args, "reason", None) or "").strip()
    removed = [h["declared"] for h in plan["hits"] if h["remove"]]
    if not reason:
        raise OrchdError(
            ErrorCode.E007,
            "surface_prune_reason_missing: 终态共享面声明裁剪必须提供非空 --reason"
            "（写入 AMEND 审计事件 rationale）",
            [{
                "task_id": plan["task_id"],
                "reason": "surface_prune_reason_missing",
                "rule": "surface_declaration_prune",
                "channel": "amend",
                "removed": [h["declared"] for h in plan["hits"]],
                "declared": [h["path"] for h in plan["hits"]],
                "hint": "重跑并在 --reason 写明裁剪理由（如 revive 前置撤回旧声明）",
            }],
        )
    if not removed:
        return {
            "amended": True,
            "updated_tasks": [],
            "new_tasks": [],
            "unchanged_tasks_count": 0,
            "removed_tasks": [],
            "surface_prune": {
                "task_id": plan["task_id"],
                "channel": "amend",
                "rule": "surface_declaration_prune",
                "removed": [],
                "noop": True,
                "surfaces": plan["hits"],
            },
            "commit": {"performed": False, "reason": "no_changes"},
        }
    return _apply_surface_prune(
        plan, reason=reason, master=master, store=store, orchd_dir=orchd_dir,
        master_path=master_path, project_root=project_root, agent_id=agent_id,
        removed=removed,
    )


def _apply_surface_prune(
    plan, *, reason: str, master, store, orchd_dir: Path, master_path: Path,
    project_root: Path, agent_id: str, removed: list[str],
) -> dict[str, Any]:
    """裁剪落盘：持准入写锁写 master/快照/事件，再 best-effort 自动提交。"""
    import json as _json

    from orchd.contracts.events import EVENT_AMEND
    from orchd.contracts.task_schema import FILES_TO_EDIT_FIELD
    from orchd.gitops import ensure_committed, get_current_branch, get_default_branch
    from orchd.gitops_ops import make_event
    from orchd.ledger import (
        intake_lock_acquire,
        intake_lock_release,
        resolve_store_dir,
        resolve_workspace_root,
    )
    from .amend_register_gate import _normalize_decl_path
    from .persist import _persist_master_durable

    keys = {h["key"] for h in plan["hits"]}
    target = plan["target"]
    before = [str(raw) for raw in (target.get(FILES_TO_EDIT_FIELD) or [])]
    target[FILES_TO_EDIT_FIELD] = [
        raw for raw in before if _normalize_decl_path(raw) not in keys
    ]
    payload = _json.dumps(master.raw, ensure_ascii=False, indent=2)
    try:
        if master_path.read_bytes().endswith(b"\n"):
            payload += "\n"
    except OSError:
        pass
    # D10-2：amend 的声明变更按字段并集追加、重复提交同一批字段即 no-op，
    # 故属幂等写：撞锁只自动重试一次（非幂等命令仍单次尝试，避免第二份写）。
    lock = intake_lock_acquire(orchd_dir, agent_id, idempotent=True)
    synced: list[str] = []
    try:
        store.acquire_lock()
        try:
            _persist_master_durable(master_path, payload)
            synced = _sync_prune_snapshots(
                master, Path(resolve_store_dir(orchd_dir)),
                {str(target.get("module") or "")},
            )
            store.append_event(make_event(
                plan["task_id"], agent_id, EVENT_AMEND,
                reason="surface_declaration_prune",
                fields=[FILES_TO_EDIT_FIELD],
                removed=removed,
                rule="surface_declaration_prune",
                channel="amend",
                rationale=reason,
                hint="终态卡共享面声明裁剪（revive 迁移通道）：master 为唯一权威，"
                     "mod-*/spec.json 快照已同步",
            ))
            store.update_checkpoint(store.replay())
        finally:
            store.release_lock()
    finally:
        try:
            intake_lock_release(lock)
        except Exception:
            pass
    current_branch = get_current_branch(project_root)
    default_branch = get_default_branch(project_root) or "main"
    if current_branch is not None and current_branch != default_branch:
        commit: dict[str, Any] = {
            "performed": False, "reason": "not_on_main",
            "branch": current_branch,
        }
    else:
        ws_root = resolve_workspace_root(project_root)
        commit = ensure_committed(
            project_root,
            [str(master_path), str(ws_root / "IDEAS.md"),
             str(ws_root / "ROADMAP.md")],
            f"chore(intake): orchd amend — surface declaration prune: "
            f"{plan['task_id']}",
        )
    return {
        "amended": True,
        "updated_tasks": [plan["task_id"]],
        "new_tasks": [],
        "unchanged_tasks_count": 0,
        "removed_tasks": [],
        "surface_prune": {
            "task_id": plan["task_id"],
            "channel": "amend",
            "rule": "surface_declaration_prune",
            "removed": removed,
            "surfaces": plan["hits"],
            "snapshots_synced": synced,
        },
        "commit": commit,
    }



def _fold_amend_conflict_guards(result, guards) -> None:
    """把 amend 事中门的留痕折叠进响应既有的条件键 ``degraded_guards``（D4/AC5）。

    形态对齐 ``orchd/split/amend.py`` 的既有语义：该键只在非空时出现，**不新增
    顶层响应键**。``split/amend`` 内部不感知写集冲突，故由本调用方在 ``amend()``
    返回后合并——条目生产者仍是事中门 ``amend_patch_fields``，此处只负责落键。
    """
    entries = [g for g in (guards or ()) if isinstance(g, dict)]
    if not isinstance(result, dict) or not entries:
        return
    bucket = result.get("degraded_guards")
    result["degraded_guards"] = (
        list(bucket) if isinstance(bucket, list) else []
    ) + entries


# ── generated 面受控刷新通道（task-surface-refresh-channel）──────────────
# 声明域之外的第二通道：--refresh-surface / --remove-refresh-surface 只改任务的
# surface_refresh 数组（内存 master），不碰 files_to_edit/exempt_files；准入矩阵
# 在 _amend_register_gate 的 _surface_refresh_gate 里统一复算。
from orchd.ledger.transitions import surface_refresh_statuses as _surface_refresh_statuses


def _amend_surface_refresh(
    args, *, master, store, project_root: Path,
) -> None:
    """应用 --refresh-surface / --remove-refresh-surface（只改内存 master）。

    状态矩阵：pending/claimed 放行；in_review/completed 一律 E007（终态卡不得
    再刷新，避免审查后偷渡生成物）。同面重复声明 = 覆盖（更新 reason）。
    """
    # task-declare-derive（L2）：声明由 diff 派生——先自动纳入引擎自生成面
    # （本任务 changelog 片段 / generated 产物），再输出剩余缺口的单一修复命令。
    # 接入点在本段（编排器必调、且早于 patch 应用），不改编排器结构契约。
    _amend_declare_derive(args, master=master, project_root=project_root)
    adds = [str(n).strip() for n in
            (getattr(args, "refresh_surface", None) or ()) if str(n).strip()]
    removes = [str(n).strip() for n in
               (getattr(args, "remove_refresh_surface", None) or ())
               if str(n).strip()]
    if not adds and not removes:
        return
    task_id = getattr(args, "task", None)
    if not task_id:
        raise OrchdError(
            ErrorCode.E007,
            "amend_refresh_requires_task: --refresh-surface / "
            "--remove-refresh-surface 需配 --task <task_id>",
            [{
                "reason": "amend_refresh_requires_task",
                "hint": "刷新是任务级声明：--task <id> --refresh-surface <name> "
                        "--reason \"<为何刷新>\"",
            }],
        )
    clash = sorted(set(adds) & set(removes))
    if clash:
        raise OrchdError(
            ErrorCode.E007,
            "amend_refresh_conflict: 同一面不能同时声明刷新与撤回",
            [{
                "reason": "amend_refresh_conflict",
                "task_id": task_id,
                "surfaces": clash,
                "hint": "刷新与撤回互斥：确认该面应保留还是移除后，只带其中一个旗标",
            }],
        )
    target = next(
        (t for t in (master.tasks or [])
         if isinstance(t, dict) and t.get("id") == task_id),
        None,
    )
    if target is None:
        raise OrchdError(
            ErrorCode.E005,
            f"task '{task_id}' not found in master",
            [{
                "task_id": task_id,
                "hint": f"任务 {task_id} 在 _master.json 中不存在，检查 id 拼写或注册",
            }],
        )
    try:
        state = store.replay()
    except Exception:
        state = {}
    status = getattr(state.get(task_id), "status", "pending")
    if status not in _surface_refresh_statuses():
        raise OrchdError(
            ErrorCode.E007,
            f"invalid_state: 任务 {task_id} 当前为 {status} 态，"
            "--refresh-surface 仅 pending/claimed 态放行",
            [{
                "reason": "refresh_status_invalid",
                "task_id": task_id,
                "status": status,
                "hint": ("刷新声明须在实现期定稿：in_review/completed 不得再改，"
                         "避免审查后偷渡生成物"),
            }],
        )
    from orchd import surfaces as _surfaces
    from .amend_register_gate import _declared_paths

    specs = _surfaces.load_surfaces(project_root)
    declared = [raw for raw, _key in _declared_paths(target)]
    entries = _surfaces.normalize_refresh_entries(
        specs, target.get(_surfaces.SURFACE_REFRESH_FIELD) or (),
        declared_paths=declared,
    )
    by_name = {entry["surface"]: entry for entry in entries}
    reason = getattr(args, "reason", None)
    for name in adds:
        by_name[name] = _surfaces.build_refresh_entry(
            specs, name, reason, declared_paths=declared)
    for name in removes:
        by_name.pop(name, None)
    if by_name:
        target[_surfaces.SURFACE_REFRESH_FIELD] = sorted(
            by_name.values(), key=lambda entry: entry["surface"])
    else:
        target.pop(_surfaces.SURFACE_REFRESH_FIELD, None)

def _patched_declare_kinds(args) -> tuple[set[str], set[str], set[str]]:
    """本 patch 触及的声明面（D7-3）。

    Returns:
        ``(kinds, removed_paths, refresh_surfaces)``——``kinds`` 为该 patch 正在
        增删的声明字段种类（``declare.KIND_*`` 值），``removed_paths`` 为本次撤回
        的路径集合（归一化后），``refresh_surfaces`` 为本次增删的 generated 面名。
    """
    from orchd import declare as _declare
    from orchd.declare import normalize_path

    kinds: set[str] = set()
    removed: set[str] = set()
    if getattr(args, "files_to_edit", None):
        kinds.add(_declare.KIND_FILES_TO_EDIT)
    if getattr(args, "remove_files_to_edit", None):
        kinds.add(_declare.KIND_FILES_TO_EDIT)
        for path in args.remove_files_to_edit:
            key = normalize_path(path)
            if key:
                removed.add(key)
    if getattr(args, "exempt_files", None):
        kinds.add(_declare.KIND_EXEMPT_FILES)
    if getattr(args, "remove_exempt_files", None):
        kinds.add(_declare.KIND_EXEMPT_FILES)
        for path in args.remove_exempt_files:
            key = normalize_path(path)
            if key:
                removed.add(key)
    surfaces = {
        str(n).strip()
        for n in list(getattr(args, "refresh_surface", None) or ())
        + list(getattr(args, "remove_refresh_surface", None) or ())
        if str(n).strip()
    }
    if surfaces:
        kinds.add(_declare.KIND_REFRESH_SURFACE)
    return kinds, removed, surfaces


def _derive_report(args, *, plan, adopted, fix_command: str) -> dict[str, Any]:
    """把派生事实渲染成 amend 可见报表（D7-3：按本次 patch 过滤 + --quiet-derive）。

    ``plan`` 里长期挂着历史 stale/missing（``trunk..task/<id>`` 全量对拍的结果），
    原样打印会让每次 amend 都像有大量缺口要处理。此处只把**与本次 patch 字段相关**
    的条目留在 ``plan``，其余降为低噪 ``warnings``（仍然可见、可检索，不静默丢弃）。
    ``--quiet-derive`` 时整份 plan 不出现在报表（只留 adopted/fix_command），
    报表仍由调用方打到 stderr（可见面不消失，只是变精简）。

    Args:
        args: amend 的 argparse 命名空间（读 patch 字段与 ``quiet_derive``）。
        plan: :class:`orchd.declare.DeclarePlan` 派生事实。
        adopted: ``declare.apply_engine_generated`` 的纳入结果。
        fix_command: 单一修复命令（整份 plan 口径，不受过滤影响）。

    Returns:
        报表 dict：``adopted`` / ``fix_command`` /（非 quiet 时）``plan`` /
        有历史噪声时的 ``warnings``。
    """
    from orchd import declare as _declare

    kinds, removed_paths, refresh_surfaces = _patched_declare_kinds(args)
    plan_dict = plan.as_dict()
    related_missing = [
        gap for gap in plan.missing
        if gap.kind in kinds
        or (gap.kind == _declare.KIND_REFRESH_SURFACE and gap.surface in refresh_surfaces)
    ]
    noisy_missing = [gap for gap in plan.missing if gap not in related_missing]
    related_stale = [p for p in plan.stale if p in removed_paths]
    noisy_stale = [p for p in plan.stale if p not in removed_paths]
    warnings = {
        "reason": "derive_historical_noise",
        "hint": "以下条目来自全量派生、与本次 patch 字段无关（历史 stale/missing），"
        "不改写声明；需要处置时用 --remove-files-to-edit / --remove-exempt-files 定向撤回",
        "missing": [gap.as_dict() for gap in noisy_missing],
        "stale": noisy_stale,
    }
    warnings_count = len(noisy_missing) + len(noisy_stale)
    plan_view = {
        **plan_dict,
        "missing": [gap.as_dict() for gap in related_missing],
        "stale": related_stale,
        "patch_fields": sorted(kinds),
    }
    report: dict[str, Any] = {"adopted": adopted, "fix_command": fix_command}
    if not getattr(args, "quiet_derive", False):
        report["plan"] = plan_view
    if warnings_count:
        report["warnings"] = warnings
    return report


def _amend_declare_derive(
    args, *, master, project_root: Path,
) -> dict[str, Any] | None:
    """amend 期 L2 派生（AC1/AC3）：声明由真实 diff 派生，引擎自生成面自动纳入。

    派生源 = ``git diff <trunk>..task/<id>``（amend 在主工作树执行，HEAD 是 trunk，
    任务改动在任务分支上）。只自动纳入**引擎自生成**路径：本任务 changelog 片段 →
    ``exempt_files``、注册表 generated 面产物 → ``surface_refresh``；并把 fragments
    面的 ``--allow-shared-write`` 放行与派生理由补进 args（否则同一 amend 会被准入
    闸门判 `fragments_surface_rejected`）。普通未声明路径**不**自动写，只随响应给出
    **一条** amend 修复命令，由人确认（真正的越界写不会因派生混入）。

    Returns:
        派生报告（``plan`` / ``adopted`` / ``fix_command``）；无 --task 或任务不存在
        时返回 ``None``（不改变既有 amend 语义）。
    """
    task_id = getattr(args, "task", None)
    task_id = str(task_id) if task_id else ""
    if not task_id or not project_root:
        return None
    target = next(
        (t for t in (master.tasks or [])
         if isinstance(t, dict) and t.get("id") == task_id),
        None,
    )
    if target is None:
        return None
    from orchd import declare as _declare
    from orchd import surfaces as _surfaces
    from orchd.line_ctx import resolve_task_branch_for, resolve_trunk_for

    specs = _surfaces.load_surfaces(project_root)
    plan = _declare.derive_plan(
        target, project_root, base=resolve_trunk_for(project_root),
        head=resolve_task_branch_for(project_root, task_id), specs=specs,
    )
    entries = _declare.engine_generated_entries(plan, specs)
    adopted = _declare.apply_engine_generated(target, entries)
    if adopted["exempt_files"] or adopted["surface_refresh"]:
        allow = list(getattr(args, "allow_shared_write", None) or [])
        for path in entries["exempt_files"]:
            if path not in allow:
                allow.append(path)
        if allow:
            args.allow_shared_write = allow
        if not str(getattr(args, "reason", None) or "").strip():
            args.reason = "declare: amend 期由 diff 派生（引擎自生成面自动纳入）"
        # 纳入了新声明 → 用同一份 diff 事实重算缺口（不重复读 git）。
        plan = _declare.derive_plan(
            target, project_root, base=plan.base, head=plan.head,
            specs=specs, status_map=dict(plan.derived),
        )
    report = _derive_report(
        args, plan=plan, adopted=adopted, fix_command=_declare.fix_command(plan),
    )
    # 单一修复命令是**可见面**：不改变 amend 响应结构（编排器拼接契约冻结），
    # 经 stderr 结构化留痕（与 _log_decl_withdraw 同风格，异常静默跳过）。
    # --quiet-derive 时 report 本身已不含 plan，故同一打印通道保持精简留痕，
    # 不做成「quiet = 什么都不打」（否则 flag 的可见面无从兑现）。
    import json
    import sys

    try:
        print(
            "orchd ▸ [declare-derive] "
            + json.dumps(report, ensure_ascii=False),
            file=sys.stderr,
        )
    except Exception:
        pass
    return report


def _amend_impl(args, tasks, orchd_dir, master, store, agent_id) -> dict:
    """增量更新 snapshot，依据状态约束矩阵过滤变更。

    CLI 参数: args.master — master 文件路径（默认 .orchd/_master.json）。
    返回: 变更摘要字典（new_tasks / updated_tasks / unchanged_tasks_count / removed_tasks），
    成功后附加 commit 字段（best-effort 自动提交 master 与 IDEAS.md，不阻塞）；
    新增/变更任务若声明 verify_command，附加 verify_dry_run 字段（试跑结果仅提示、不阻断注册）。
    """
    from orchd.split import amend
    from orchd.worktree import resolve_canonical_project_root

    (register_path, master, master_path, orchd_dir, store, project_root,
     read_head, revise_terminal, register_provenance,
     register_scope, register_existing_hits) = _amend_admission(
         args, orchd_dir, master, store)
    # 幂等 no-op 短路（C2）：同 id 提案与既有任务语义等价时零写盘、无 AMEND、
    # 无提交——不进入任何门禁或持久化段。
    if getattr(args, "_register_noop", False) and not getattr(args, "task", None):
        return {
            "amended": True,
            "registered": True,
            "new_tasks": [],
            "updated_tasks": [],
            "unchanged_tasks_count": len(getattr(master, "tasks", []) or []),
            "removed_tasks": [],
            "already_registered": list(getattr(args, "_already_registered", []) or []),
            "commit": {"performed": False, "reason": "no_changes"},
            "hint": ("同 id 提案与既有任务语义等价：幂等 no-op"
                     "（零写盘、无 AMEND、无提交）"),
            "scope": (register_scope.as_dict() if register_scope is not None
                      else {"ids": [], "channel": "none"}),
        }
    pruned = _amend_surface_prune(
        args=args, master=master, store=store, orchd_dir=orchd_dir,
        master_path=master_path, project_root=project_root, agent_id=agent_id,
    )
    if pruned is not None:
        return pruned
    _amend_surface_refresh(
        args, master=master, store=store, project_root=project_root)
    patch_task = _amend_patch_fields(
        args=args, master=master, store=store, project_root=project_root,
        revise_terminal=revise_terminal)
    from orchd.split.amend_persist import AmendScope

    # 同一 AmendScope 实例同时供注册门禁、surface 门禁与 split.amend 消费；
    # 补丁路径与注册路径并集（正常不会同时出现，保留显式合并语义）。
    _scope_ids = set(register_scope.ids) if register_scope is not None else set()
    if patch_task:
        _scope_ids.add(str(patch_task))
    scope = (
        AmendScope(
            frozenset(_scope_ids),
            "patch" if patch_task and register_scope is None else
            ("register" if patch_task is None else "mixed"),
        )
        if _scope_ids else None
    )
    (changed, dry_run_results, dry_run_skipped,
     register_warnings) = _amend_register_gate(
        orchd_dir=orchd_dir, master=master, store=store,
        project_root=project_root, revise_terminal=revise_terminal,
        scope=scope,
        allow_shared_write=getattr(args, "allow_shared_write", None),
        surface_reason=getattr(args, "reason", None),
        companion=not bool(getattr(args, "no_companion", False)))

    # 校验通过后执行 amend（写入 snapshot + checkpoint；透传终态文本修订通道）。
    # task-concurrent-amend-lost-update：release_lock=False 使准入写锁穿越
    # master 写盘 + 自动提交（写+提交原子化），提交后在 finally 释放；amend 内
    # CAS（expected_head=读时 HEAD）已在持锁后校验，未漂移才走到这里。
    # amend() 内抛异常 → 锁由其内部 except 释放，此处 held_lock 保持 None。
    held_lock: dict[str, Any] | None = None
    proposal_consumed: dict[str, Any] | None = None
    try:
        result = amend(
            orchd_dir,
            master,
            store,
            revise_terminal=revise_terminal,
            reason=getattr(args, "reason", None),
            expected_head=read_head,
            release_lock=False,
            scope_task=scope,
        )
        if isinstance(result, dict):
            held_lock = result.pop("_intake_lock", None)

        # task-amend-patch-write-after-validate：--task 补丁落盘点（--register 路径见
        # 热修复 1b5cdef）。amend() 成功返回才写 master：此前任何失败（E007/E025/E028）
        # 均在写盘前抛出，canonical 零修改；与 1b5cdef 同格式（无尾换行）。
        # （锁仍持有中：写盘纳入原子区。）
        # task-master-write-atomic → §11-13 续（task-master-write-hardening-...）：
        # 原子写只解决了「撕裂」，本路此前仍比账本低一档——写完 tmp 不 fsync、rename 不
        # 争用重试。现统一到 _persist_master_durable 的同一硬化序（含顺序与理由）。
        # 文本形态与现状一致（无尾换行），不新增幻影脏。
        result, proposal_consumed = _amend_persist_transactional(
            _amend_persist_commit,
            result,
            master_path=master_path,
            proposal_consumed=proposal_consumed,
            master=master,
            patch_task=patch_task,
            register_path=register_path,
            changed=changed, from_intent=getattr(args, "_from_intent_applied", False),
            register_token=getattr(args, "_proposal_token", None),
            proposal_digest=getattr(args, "_proposal_digest", None),
            proposal_source=getattr(args, "_proposal_source", None),
            project_root=project_root, register_warnings=register_warnings,
            extra_commit_paths=[
                str(item.get("path") or "") for item in register_warnings or []
                if item.get("type") == "closeout_manifest" and item.get("path")
            ],
        )
        # AC5：返工窗口内的声明变更在 master 持久化成功后落审计事件；
        # 失败不回滚已成功的 amend，但显式告警而非静默丢轨迹。
        _decl_changes = getattr(args, "_rework_declaration_changes", None)
        # D9-3 不留半态：提交失败已回滚 master（改动不存在）时不再落 URL 审计，
        # 否则账本 replay 与 canonical 分叉。
        if not result.get("commit_rollback"):
            _persist_rework_audit(
                store=store,
                patch_task=patch_task,
                decl_changes=_decl_changes,
                agent_id=agent_id,
                result=result,
            )
            # task-card-read-set-projection：读集投影同步的留痕与可见性
            # （master 已持久化才落事件，D9-3 同口径不留半态）。
            _persist_read_set_projection_audit(
                store=store,
                patch_task=patch_task,
                change=getattr(args, "_read_set_projection", None),
                agent_id=agent_id,
                result=result,
            )
    finally:
        # 写+提交原子区出口：无论提交成败释放准入写锁（amend 内异常路径已自释，
        # 此处 held_lock 为 None，不重复释放）。
        if held_lock is not None:
            try:
                from orchd.ledger import intake_lock_release as _release_intake_lock

                _release_intake_lock(held_lock)
            except Exception:
                pass

    # write-conflict-concurrency-design D4：amend 事中门的写集重叠留痕在此落键
    # （既有条件键 degraded_guards，不新增顶层响应键）；与 dry-run 段同处出口侧，
    # 确保 amend() / persist 已完整返回后才合并，避免被后续重写覆盖。
    _fold_amend_conflict_guards(
        result, getattr(args, "_amend_conflict_guards", None))
    if dry_run_results:
        result["verify_dry_run"] = dry_run_results
    if dry_run_skipped:
        # 透明化：本次跳过 dry-run 的任务（纯文本修订，verify_command 未变）
        result["verify_dry_run_skipped"] = dry_run_skipped

    # task-amend-register-channel：注册语义显式化——
    # ① --register：恒写 canonical，registered=true（一条龙注册）。
    # ② amend --master 指向非 canonical：仅写该 master 所在 orchd_dir，不落当前
    #    canonical → registered=false + 明确 hint（不再用 amended:true 暗示已注册）。
    if register_path is not None or getattr(args, "_from_intent_applied", False):
        if getattr(args, "_already_registered", None):
            result["already_registered"] = list(args._already_registered)
        # task-register-from-intent（Phase 2）：--from-intent --apply 与 --register 走同一
        # 注册语义（恒写 canonical、registered=true；B2 单一写盘路径）。
        # D9-3：提交失败已回滚 master（canonical 里并没有该任务）时不能对外宣称注册
        # 成功，否则用户按 registered=true 继续推进会在后续 claim 撞「任务不存在」。
        _rollback = result.get("commit_rollback") or {}
        if _rollback.get("restored"):
            result["registered"] = False
            result["hint"] = (
                "注册未生效：提交失败，master 已回滚到调用前字节（任务未注册）。"
                + (f"草稿已归档到 {proposal_consumed}，请移回原 proposal 路径后重试。"
                   if proposal_consumed else "请确认 git 环境后重试。"))
        else:
            result["registered"] = True
        # task-register-derive-defaults：注册期派生 provenance 仅进结果体/CLI 输出
        # （不写 master、不改事件格式，见设计 §3.6-5）。
        if register_provenance:
            result["register_provenance"] = register_provenance
        # AC2：注册详情必须可断言「本次只命中提案新卡」——存量卡命中数恒为 0。
        result["details"] = {
            "existing_hits": register_existing_hits,
            "scope_ids": sorted(scope.ids) if scope is not None else [],
        }
        # 消费留痕：consumed=False 属「注册已成功、草稿清理失败」，草稿仍在会被
        # 卫生门禁点名（可见而非静默），故不升级为注册失败；响应的 proposal_consumed
        # 字段是该状态的唯一出口。
        if proposal_consumed is not None:
            result["proposal_consumed"] = proposal_consumed
    else:
        # task-master-path-residual-convergence：经单一真源取 canonical master
        # （对 canonical orchd_dir 自身解析恒等，无裸拼；AST 门禁零新增）。
        from orchd.worktree import resolve_master_path_from_dir

        canonical_master = resolve_master_path_from_dir(
            resolve_canonical_project_root(project_root) / ".orchd")
        if master_path.resolve() != canonical_master.resolve():
            result["registered"] = False
            result["hint"] = (
                "amend --master 指向非 canonical master：本次仅写该 master 所在 orchd_dir，"
                "未写入当前 canonical。如需注册，请把任务并入 canonical .orchd/_master.json "
                "后重跑裸 amend，或用 `amend --register <proposal.json>` 显式注册。")
    if isinstance(result, dict):
        result["scope"] = (
            scope.as_dict() if scope is not None
            else {"ids": [], "channel": "none"}
        )
    return result
