"""worktree mutation gate — 工作树变更单一事务门（task-worktree-mutation-guard）。

五类会改变工作树内容的动作（retract 级联 / recycle-remove / restore /
force-status 级联 / done 切回 main）必须经 :func:`guarded_tree_mutation`：

1. **脏树快照**：``git status --porcelain`` 清单（tracked / untracked / ignored）
   + ``git diff --binary HEAD`` patch 备份，落 ``.orchd/.doctor-backup/worktrees/
   <task>-<UTC>-mutation/``，并记 sha256（引擎自写的运行时状态路径除外——
   ``.orchd/_ledger.jsonl`` 等不构成"未提交改动"）。
2. **动作判定**：切换分支且树脏 → 默认 fail-closed；recycle（五级降级自带保全）
   与 restore（显式路径还原）属脏树容忍动作。
3. **受管出口**：拒绝时返回结构化错误（改动清单 / 备份 sha256 / ensure_committed
   与 ``--discard-worktree`` 两条出口）；显式丢弃必须先有备份，缺备份即拒绝。
4. **审计留痕**：结果 dict 由调用方写入既有事件 ``details.worktree_mutation``
   或响应字段，不新增事件类型（与在途 task-waiver-ledger 共用 contracts/events.py
   的边界保持不动）。

门**恒自行重算 git diff**，不信任调用方传入的"干净"声明（``claimed_clean``
仅为负控审计字段，参与判定时被忽略）。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from orchd.errors import ErrorCode, OrchdError
from orchd.gitops.query import check_workspace_state
from orchd.worktree.layout import _GIT_TIMEOUT
from orchd.worktree.recycle.cleanup import (
    _backup_root,
    _ladder_timestamp,
    _sha256_bytes,
    _sha256_file,
    _wt_dirty_snapshot,
)

#: 五类动作名（审计/契约测试共用的唯一词表）。
ACTION_RETRACT = "retract_cascade"
ACTION_FORCE_STATUS = "force_status_cascade"
ACTION_DONE = "done_switch"
ACTION_RECYCLE = "recycle"
ACTION_RESTORE = "restore"

ACTIONS = frozenset({
    ACTION_RETRACT,
    ACTION_FORCE_STATUS,
    ACTION_DONE,
    ACTION_RECYCLE,
    ACTION_RESTORE,
})

#: 允许在脏树上执行的动作（自带数据保全通道）：
#: - recycle：五级降级（L2 救援提交 / L3 隔离 / L4 bundle+patch / L5 原地保留）；
#: - restore：调用方显式枚举要还原的路径，本身就是受管丢弃通道。
_DIRTY_TOLERANT_ACTIONS = frozenset({ACTION_RECYCLE, ACTION_RESTORE})

#: ``.orchd/`` 下的源码/文档面（真实实现文件，未提交时**必须**阻断切换）。
_ORCHD_SOURCE_PATHS = frozenset({
    ".orchd/__main__.py",
    ".orchd/SKILL.md",
    ".orchd/skill-bootstrap.md",
    ".orchd/skill-lesson.md",
    ".orchd/IDEAS.md",
    ".orchd/IDEAS-archive.md",
})
_ORCHD_SOURCE_PREFIXES = (".orchd/rules/", ".orchd/templates/")


def _is_runtime_state_path(rel: str) -> bool:
    key = _norm_rel(rel)
    if not key:
        return False
    if key.startswith(".orchd-runtime/") or key.startswith(".orchd/runtime/"):
        return True
    if key.startswith(".orchd/"):
        # ``.orchd/`` 下除源码/文档面外均为引擎运行时状态（账本、checkpoint、
        # 快照、绑定表、模块 spec、锁文件、备份桶…），不是调用方未提交实现。
        if key in _ORCHD_SOURCE_PATHS:
            return False
        return not any(key.startswith(prefix) for prefix in _ORCHD_SOURCE_PREFIXES)
    return False


#: 快照清单上限（与回收梯 dirty snapshot 对齐，防事件体膨胀）。
_CHANGE_LIST_CAP = 50


def _norm_rel(rel: str) -> str:
    text = str(rel).replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text


_GIT_ENCODING = "utf-8"
_GIT_ERRORS = "replace"
#: 备份/还原预算（大 patch 可能超过读探测的 10s 上限）。
_GIT_MUTATION_TIMEOUT = max(_GIT_TIMEOUT, 60)


def _git(project_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(project_root),
        capture_output=True,
        encoding=_GIT_ENCODING,
        errors=_GIT_ERRORS,
        timeout=_GIT_MUTATION_TIMEOUT,
    )


def _snapshot(project_root: Path) -> dict[str, Any] | None:
    """脏树快照（剔除引擎运行时状态路径）；status 不可得 → None。"""
    raw = _wt_dirty_snapshot(project_root)
    if raw is None:
        return None
    tracked = [p for p in raw["tracked"] if not _is_runtime_state_path(p)]
    untracked = [p for p in raw["untracked"] if not _is_runtime_state_path(p)]
    ignored = [p for p in raw["ignored"] if not _is_runtime_state_path(p)]
    runtime = [
        p for p in (raw["tracked"] + raw["untracked"] + raw["ignored"])
        if _is_runtime_state_path(p)
    ]
    files = (tracked + untracked)[:_CHANGE_LIST_CAP]
    return {
        "ok": True,
        "tracked": tracked[:_CHANGE_LIST_CAP],
        "untracked": untracked[:_CHANGE_LIST_CAP],
        "ignored": ignored[:_CHANGE_LIST_CAP],
        "runtime_state": sorted(set(runtime))[:_CHANGE_LIST_CAP],
        "files": files,
        "dirty": bool(tracked) or bool(untracked),
    }


def _backup_dirty_tree(
    project_root: Path,
    snapshot: dict[str, Any],
    *,
    action: str,
    task_id: str | None,
) -> dict[str, Any]:
    """把脏树改动落到回收备份桶（patch + untracked 副本 + manifest + sha256）。

    Returns:
        ``{"ok": bool, "dir": str, "patch": str, "sha256": str,
        "untracked": [...], "manifest": str|None, "error": str|None}``。
    """
    label = task_id or action
    # 备份桶落主工作树（container 下任务 worktree 随后会被回收；落主工作树才能
    # 让审计/事后按 sha 复核跨过回收）。解析失败回退被变更工作树本身。
    backup_base = project_root
    try:
        from orchd.gitops import main_worktree_root

        backup_base = Path(main_worktree_root(project_root))
    except Exception:
        backup_base = project_root
    bucket = _backup_root(backup_base) / (
        f"{label}-{_ladder_timestamp()}-mutation"
    )
    result: dict[str, Any] = {
        "ok": False, "dir": str(bucket), "patch": None, "sha256": None,
        "untracked": [], "manifest": None, "error": None,
    }
    try:
        bucket.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:300]
        return result

    # tracked 改动（含 staged）：二进制安全 patch，事后可 git apply 回滚。
    try:
        proc = _git(project_root, "diff", "--binary", "--no-color", "HEAD")
    except (subprocess.SubprocessError, FileNotFoundError, OSError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:300]
        return result
    if proc.returncode != 0:
        result["error"] = f"git diff 失败: {(proc.stderr or '').strip()[:300]}"
        return result
    patch_bytes = (proc.stdout or "").encode("utf-8")
    patch_path = bucket / "worktree.patch"
    try:
        patch_path.write_bytes(patch_bytes)
    except OSError as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:300]
        return result
    digest = _sha256_bytes(patch_bytes)
    result["patch"] = str(patch_path)
    result["sha256"] = digest

    entries: list[dict[str, Any]] = []
    for rel in snapshot.get("untracked") or []:
        src = project_root / rel
        dst = bucket / "untracked" / rel
        try:
            if src.is_dir():
                shutil.copytree(str(src), str(dst))
                for child in sorted(dst.rglob("*")):
                    if child.is_file():
                        entries.append({
                            "path": child.relative_to(bucket / "untracked").as_posix(),
                            "sha256": _sha256_file(child),
                            "kind": "untracked",
                        })
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(src), str(dst))
                entries.append({
                    "path": rel, "sha256": _sha256_file(dst), "kind": "untracked",
                })
        except (OSError, shutil.Error) as exc:
            result["error"] = f"untracked 备份失败 {rel}: {type(exc).__name__}: {exc}"[:300]
            return result
    result["untracked"] = [e["path"] for e in entries]
    for rel in snapshot.get("tracked") or []:
        entries.append({"path": rel, "kind": "tracked"})

    manifest_path = bucket / "manifest.json"
    try:
        manifest_path.write_text(
            json.dumps(
                {
                    "action": action,
                    "task_id": task_id,
                    "patch_sha256": digest,
                    "entries": entries,
                },
                ensure_ascii=False, indent=2, sort_keys=True,
            ) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        result["error"] = f"manifest 写入失败: {type(exc).__name__}: {exc}"[:300]
        return result
    result["manifest"] = str(manifest_path)
    result["ok"] = True
    return result


def verify_mutation_backup(record: dict[str, Any] | None) -> dict[str, Any]:
    """按记录中的 sha256 复核备份 patch（缺备份 / 内容漂移 → ok=False）。"""
    backup = (record or {}).get("backup") or {}
    patch = backup.get("patch")
    expected = backup.get("sha256")
    if not patch or not expected:
        return {"ok": False, "reason": "backup_missing"}
    try:
        data = Path(patch).read_bytes()
    except OSError as exc:
        return {"ok": False, "reason": "backup_unreadable", "error": str(exc)[:300]}
    actual = _sha256_bytes(data)
    return {
        "ok": actual == expected,
        "reason": None if actual == expected else "sha256_mismatch",
        "expected": expected,
        "actual": actual,
        "patch": patch,
    }


def _discard_command(action: str, command: str, task_id: str | None) -> str:
    """按动作给出受管丢弃出口命令（retract 单旗标即显式授权）。"""
    tid = task_id or "<task>"
    if action == ACTION_RETRACT:
        return (
            f'python .orchd/__main__.py retract --task {tid} --type <EVENT_TYPE> '
            f'--reason "<原因>" --discard-worktree'
        )
    if action == ACTION_FORCE_STATUS:
        return (
            f'python .orchd/__main__.py force-status --task {tid} '
            f'--status <pending|completed|cancelled> --reason "<原因>" '
            "--discard-uncommitted --confirm"
        )
    if action == ACTION_DONE:
        return (
            f"python .orchd/__main__.py restore --path <文件>  # 或先提交改动后重试 {command}"
        )
    return f"{command}  # 该动作自带数据保全通道：核对清单后重试"


def _refusal_detail(
    record: dict[str, Any],
    *,
    action: str,
    command: str,
    task_id: str | None,
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    backup = record.get("backup") or {}
    return {
        "action": action,
        "command": command,
        "task_id": task_id,
        "reason": record.get("reason"),
        "changes": {
            "tracked": list(snapshot.get("tracked") or []),
            "untracked": list(snapshot.get("untracked") or []),
            "files": list(snapshot.get("files") or []),
        },
        "backup": {
            "dir": backup.get("dir"),
            "patch": backup.get("patch"),
            "sha256": backup.get("sha256"),
        },
        "exits": [
            {
                "name": "ensure_committed",
                "kind": "non_destructive",
                "command": (
                    "# 先提交或还原改动（如 python .orchd/__main__.py restore "
                    "--path <文件>），再重试本命令"
                ),
                "hint": "门不静默 checkout：未提交改动必须保留到提交或受管还原之后",
            },
            {
                "name": "discard_worktree",
                "kind": "destructive",
                "command": _discard_command(action, command, task_id),
                "hint": (
                    "显式丢弃：门会先落 patch/untracked 备份并记 sha256，再执行"
                    "（备份失败即拒绝）"
                ),
            },
        ],
        "hint": (
            "工作树存在未提交改动，本动作（切分支/回收/还原）已 fail-closed；"
            "先在两条受管出口中选一条后重试"
        ),
    }


def _apply_discard(
    project_root: Path, snapshot: dict[str, Any]
) -> dict[str, Any]:
    """显式丢弃：先删已备份的 untracked，再把 tracked 还原到 HEAD。"""
    removed: list[str] = []
    errors: list[str] = []
    root = project_root.resolve()
    for rel in snapshot.get("untracked") or []:
        target = (project_root / rel)
        try:
            target.resolve().relative_to(root)
        except (OSError, ValueError):
            errors.append(f"{rel}: path_traversal")
            continue
        try:
            if target.is_dir():
                shutil.rmtree(str(target))
            elif target.exists():
                target.unlink()
            removed.append(rel)
        except (OSError, shutil.Error) as exc:
            errors.append(f"{rel}: {type(exc).__name__}: {exc}"[:300])
    try:
        proc = _git(project_root, "checkout", "HEAD", "--", ".")
    except (subprocess.SubprocessError, FileNotFoundError, OSError) as exc:
        errors.append(f"git checkout HEAD（引擎动作）: {type(exc).__name__}: {exc}"[:300])
        return {"ok": False, "removed_untracked": removed, "errors": errors}
    if proc.returncode != 0:
        errors.append(f"git checkout HEAD（引擎动作）: {(proc.stderr or '').strip()[:300]}")
    after = _snapshot(project_root)
    still_dirty = bool(after and after.get("dirty"))
    return {
        "ok": not errors and not still_dirty,
        "removed_untracked": removed,
        "errors": errors,
        "still_dirty": still_dirty,
    }


def guarded_tree_mutation(
    project_root: Path | str | None,
    *,
    action: str,
    command: str = "",
    task_id: str | None = None,
    agent_id: str | None = None,
    target_branch: str | None = None,
    require_clean: bool | None = None,
    discard_worktree: bool = False,
    discard_confirmed: bool = False,
    execute_discard: bool = True,
    mode: str = "strict",
    execute: Callable[[], Any] | None = None,
    claimed_clean: bool | None = None,
) -> dict[str, Any]:
    """工作树变更单一事务门（详见模块 docstring）。

    Args:
        project_root: 被检查/变更的工作树根（None → 跳过，返回 skipped 记录）。
        action: ``ACTIONS`` 之一。
        command: 触发方命令名（报错/出口文案）。
        task_id / agent_id: 审计归属。
        target_branch: 目标分支；与当前分支相同 → 不发生切换（不因脏树阻断）。
        require_clean: 是否要求干净树；缺省 = 需要切换分支。retract 检查被解绑
            的任务 worktree 时显式传 True（不切分支，但后续回收会抹掉改动）。
        discard_worktree / discard_confirmed: 显式丢弃双旗标（缺 confirm 拒绝）。
        execute_discard: False 时仅判定（供事件留痕预检），不真正丢弃。
        mode: ``strict``（拒绝即抛 E017）/ ``abandon``（拒绝返回记录，调用方降级）。
        execute: 判定通过后真正执行变更的可调用对象（门负责顺序与留痕）。
        claimed_clean: **负控审计字段**——参与判定时恒被忽略（门自行重算 git
            diff，任何"我声明树是干净的"入参都不可信）。

    Returns:
        结构化记录：action / command / task_id / decision（allowed|discarded|
        blocked|skipped）/ reason / clean / changes / backup / discarded /
        executed / outcome / runtime_state_ignored。
    """
    del claimed_clean  # 恒不信入参：树是否干净只由本函数的 git 快照决定。
    if action not in ACTIONS:
        raise ValueError(f"unknown worktree mutation action: {action!r}")

    record: dict[str, Any] = {
        "action": action,
        "command": command,
        "task_id": task_id,
        "agent_id": agent_id,
        "project_root": str(project_root) if project_root is not None else None,
        "target_branch": target_branch,
        "mode": mode,
        "decision": "skipped",
        "reason": None,
        "clean": None,
        "changes": {},
        "backup": None,
        "discarded": False,
        "executed": False,
        "outcome": None,
        "runtime_state_ignored": [],
    }

    stack: Callable[[], Any] | None = execute
    root: Path | None = None
    if project_root is not None:
        try:
            root = Path(project_root)
        except (TypeError, ValueError):
            root = None
    if root is None or not root.is_dir():
        record["reason"] = "no_project_root"
        if stack is not None:
            record["executed"] = True
            record["outcome"] = stack()
        return record

    state = check_workspace_state(root)
    if not state.get("available"):
        # 无 git 概念（非仓库 / git 不可用）：无工作树变更可守，保持既有降级。
        record["reason"] = state.get("reason") or "git_unavailable"
        if stack is not None:
            record["executed"] = True
            record["outcome"] = stack()
        return record

    current = state.get("branch")
    switch_needed = target_branch is not None and current != target_branch
    if require_clean is None:
        require_clean = switch_needed

    snapshot = _snapshot(root)
    if snapshot is None:
        record["decision"] = "blocked"
        record["reason"] = "probe_failed"
        record["changes"] = {"tracked": [], "untracked": [], "files": []}
        record["backup"] = {
            "ok": False, "dir": None, "patch": None, "sha256": None,
            "error": "git status 不可得（超时/IO）",
        }
        if mode == "strict":
            raise OrchdError(
                ErrorCode.E017,
                f"{command or action}: 工作树状态不可读，拒绝变更（fail-closed）",
                [_refusal_detail(
                    record, action=action, command=command,
                    task_id=task_id, snapshot=record["changes"],
                )],
            )
        return record

    dirty = bool(snapshot.get("dirty"))
    record["clean"] = not dirty
    record["changes"] = {
        "tracked": snapshot["tracked"],
        "untracked": snapshot["untracked"],
        "files": snapshot["files"],
    }
    record["runtime_state_ignored"] = snapshot["runtime_state"]

    if dirty:
        record["backup"] = _backup_dirty_tree(
            root, snapshot, action=action, task_id=task_id)
        if not record["backup"].get("ok") and (
            discard_worktree or action not in _DIRTY_TOLERANT_ACTIONS
        ):
            record["decision"] = "blocked"
            record["reason"] = "backup_failed"
            if mode == "strict":
                raise OrchdError(
                    ErrorCode.E017,
                    f"{command or action}: 脏树备份失败，拒绝变更（fail-closed）",
                    [_refusal_detail(
                        record, action=action, command=command,
                        task_id=task_id, snapshot=snapshot,
                    )],
                )
            return record

    if not dirty:
        record["decision"] = "allowed"
        record["reason"] = "clean"
    elif not require_clean:
        record["decision"] = "allowed"
        record["reason"] = (
            "no_switch" if target_branch is not None else "action_preserves_dirty_tree"
        )
    elif discard_worktree:
        if not discard_confirmed:
            record["decision"] = "blocked"
            record["reason"] = "discard_unconfirmed"
        elif not (record["backup"] or {}).get("ok"):
            record["decision"] = "blocked"
            record["reason"] = "backup_failed"
        else:
            record["decision"] = "discarded"
            record["reason"] = "explicit_discard"
    else:
        record["decision"] = "blocked"
        record["reason"] = "dirty_workspace"

    if record["decision"] == "blocked":
        if mode == "strict":
            raise OrchdError(
                ErrorCode.E017,
                f"{command or action}: 工作树存在未提交改动，拒绝变更"
                f"（reason={record['reason']}）",
                [_refusal_detail(
                    record, action=action, command=command,
                    task_id=task_id, snapshot=snapshot,
                )],
            )
        return record

    if record["decision"] == "discarded":
        if not execute_discard:
            record["reason"] = "discard_pending"
            if stack is not None:
                record["executed"] = True
                record["outcome"] = stack()
            return record
        discard = _apply_discard(root, snapshot)
        record["discard_result"] = discard
        if not discard.get("ok"):
            record["decision"] = "blocked"
            record["reason"] = "discard_failed"
            if mode == "strict":
                raise OrchdError(
                    ErrorCode.E017,
                    f"{command or action}: 显式丢弃未完成，拒绝继续（fail-closed）",
                    [{
                        "action": action,
                        "reason": "discard_failed",
                        "discard_result": discard,
                        "backup": record.get("backup"),
                    }],
                )
            return record
        record["discarded"] = True

    if stack is not None:
        record["executed"] = True
        record["outcome"] = stack()
    return record
