"""红项归属派生：基线 / 审计 / 变更落地的**只读视图**（engine-ization 二期 §7）。

红项不建第二真源：不落 ``.orchd/shared/red-items.json``、不进 ``_master.json``、
不改 done 响应，每次经 :func:`collect_red_items` 从既有证据重新派生：

- ``.orchd/test_baseline.json`` 的 ``failed[]``（commit 与 HEAD 可比时）；
- ``task_integrity_audit(scope="merged")`` 的 ``main_residual`` / ``historical_missing``；
- ``merge_audit`` 的 ``warnings[]``；
- ``.orchd/_full_regression.json`` 只作最近全绿锚 / 新鲜度**提示**，不伪造失败项。

owner 推导（确定性，§7.2）：

1. 活跃 owner：任务状态 ∈ pending/claimed/done/in_review，且 ``files_to_edit``
   （目录式声明按前缀）覆盖 subject 的文件 / 测试文件 → ``open``；
2. 终态升级：owner 已 completed 且红项仍红 → owner 收敛到
   :data:`ESCALATION_TARGET`（收口卡），``escalated``；
3. 无匹配 → ``unowned``。

状态集只含 ``open`` / ``escalated`` / ``unowned``：``resolved`` 需要持久历史、
``waived`` 需要通用 waiver 类型（现有 ``WAIVER_KINDS`` 不支持 subject / owner），
本期均无真源可依，不承诺。同一输入重复计算字节稳定（items 按
source → subject → id 排序）。
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from orchd import facts
from orchd.contracts.events import EVENT_CLAIMED

__all__ = (
    "ACTIVE_STATUSES",
    "ESCALATION_TARGET",
    "STATUS_ESCALATED",
    "STATUS_OPEN",
    "STATUS_UNOWNED",
    "collect_red_items",
    "subject_file_candidates",
)

#: 收口卡：owner 已终态但红项仍红时的确定性升级目标。
ESCALATION_TARGET = "task-engine-sink-2-closeout"

#: 视为「仍可能继续处置」的活跃状态（§7.2 第 1 条）。
ACTIVE_STATUSES: frozenset[str] = frozenset({
    "pending", "claimed", "done", "in_review",
})

STATUS_OPEN = "open"
STATUS_ESCALATED = "escalated"
STATUS_UNOWNED = "unowned"

SOURCE_BASELINE = "test_baseline"
SOURCE_REGRESSION = "full_regression"
SOURCE_AUDIT = "audit"
SOURCE_MERGE = "merge"

#: 审计面里逐路径展开的字段（与 ``task_integrity_audit`` 的输出键一致）。
_AUDIT_PATH_KEYS = ("main_residual", "historical_missing")


def subject_file_candidates(subject: str) -> tuple[str, ...]:
    """红项 subject → 可能对应的仓库相对文件（排序去重）。

    node id 归一化（§7.2）：``tests.test_x.TestY::test_z`` 取 ``::`` 前模块前缀，
    点号换斜杠并逐段补 ``.py``——``tests/test_x.py`` 与
    ``tests/test_x/TestY.py`` 都是候选，交给写集比对判定。已是路径形态的
    subject（``src/t1.py`` / ``tests/test_x.py::TestY``）只取文件段。
    """
    text = str(subject or "").strip().strip("\"'")
    if not text:
        return ()
    prefix = text.split("::", 1)[0].strip()
    posix = prefix.replace("\\", "/")
    if "/" in posix:
        return (posix,)
    parts = [part for part in posix.split(".") if part]
    if not parts:
        return ()
    return tuple(sorted({"/".join(parts[:index]) + ".py"
                         for index in range(1, len(parts) + 1)}))


def _covers(declared: Iterable[str] | None, path: str) -> bool:
    """写集声明是否覆盖某文件（目录式声明按前缀，文档单文件按等值）。"""
    target = str(path).replace("\\", "/")
    for raw in declared or ():
        decl = str(raw).strip().replace("\\", "/")
        if not decl:
            continue
        if decl.endswith("/"):
            if target.startswith(decl):
                return True
        elif target == decl or target.startswith(decl + "/"):
            return True
    return False


def _covers_any(declared: Iterable[str] | None, files: Sequence[str]) -> bool:
    return any(_covers(declared, path) for path in files)


def _state_status(entry: Any) -> str:
    """派生状态条目 → 状态字符串（缺失按 pending 处理，与 replay 缺省一致）。"""
    if entry is None:
        return "pending"
    if isinstance(entry, Mapping):
        return str(entry.get("status") or "pending")
    return str(getattr(entry, "status", "pending"))


def _claim_times(store: Any) -> dict[str, str]:
    """任务 → 最近一次 CLAIMED 时间戳（多 owner 排序用的只读旁证）。"""
    try:
        events = store._read_ledger_lines(from_line=1)
    except Exception:
        return {}
    claims: dict[str, str] = {}
    for event in events:
        if not isinstance(event, Mapping):
            continue
        if event.get("type") != EVENT_CLAIMED:
            continue
        task_id = str(event.get("task_id") or "")
        if task_id:
            claims[task_id] = str(event.get("timestamp") or claims.get(task_id, ""))
    return claims


def _reachable(origin: str, target: str, tasks_by_id: Mapping[str, dict[str, Any]]) -> bool:
    """``origin`` 的依赖闭包是否包含 ``target``（判断谁在依赖链更上游）。"""
    seen: set[str] = set()
    stack = [str(dep) for dep in (tasks_by_id.get(origin, {}).get("depends_on") or [])]
    while stack:
        current = stack.pop()
        if current == target:
            return True
        if current in seen:
            continue
        seen.add(current)
        stack.extend(str(dep) for dep in
                     (tasks_by_id.get(current, {}).get("depends_on") or []))
    return False


def _rank_owners(
    candidates: Iterable[str],
    tasks_by_id: Mapping[str, dict[str, Any]],
    claims: Mapping[str, str],
) -> str:
    """多 owner 命中 → 依赖链最上游优先，同层取最近 claim，再按 id 稳定。"""
    pool = sorted(candidates)
    dependents = {
        tid: sum(1 for other in pool
                 if other != tid and _reachable(other, tid, tasks_by_id))
        for tid in pool
    }
    pool.sort(key=lambda tid: (dependents[tid], claims.get(tid) or ""), reverse=True)
    return pool[0]


def _item_id(source: str, subject: str) -> str:
    digest = hashlib.sha256(f"{source}:{subject}".encode("utf-8")).hexdigest()[:16]
    return f"sha256:{digest}"


def _raw_item(source: str, subject: str, ref: str,
              *, files: Sequence[str] = (), origin: str = "") -> dict[str, Any]:
    return {
        "id": _item_id(source, subject),
        "subject": subject,
        "source": source,
        "evidence": {"ref": ref, "first_seen": None, "last_seen": None},
        "_files": list(files),
        "_origin": origin,
    }


def _is_ancestor(project_root: Path | None, commit: str) -> bool:
    """``commit`` 是否为 ``HEAD`` 祖先（基线可比性判据，§7.1）。"""
    if project_root is None or not commit:
        return False
    try:
        completed = subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, "HEAD"],
            cwd=str(project_root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return completed.returncode == 0


def _baseline_items(
    orchd_dir: Path | None,
    project_root: Path | None,
    hints: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    baseline = facts.read_input(orchd_dir, "baseline") if orchd_dir else None
    if not baseline:
        return []
    commit = str(baseline.get("commit") or "")
    if not _is_ancestor(project_root, commit):
        # 不可比 ⇒ 只留证据提示，不把旧基线的失败伪造成当前红项。
        hints.append({
            "source": SOURCE_BASELINE,
            "reason": "baseline_stale",
            "ref": commit or None,
        })
        return []
    ref = f"{SOURCE_BASELINE}:{commit}"
    return [
        _raw_item(SOURCE_BASELINE, str(node), ref,
                  files=subject_file_candidates(str(node)))
        for node in (baseline.get("failed") or [])
        if str(node).strip()
    ]


def _regression_hint(
    orchd_dir: Path | None,
    project_root: Path | None,
    hints: list[dict[str, Any]],
) -> None:
    """``_full_regression`` 只产「最近全绿锚」提示，不产生红项（§7.1）。"""
    regression = facts.read_input(orchd_dir, "regression") if orchd_dir else None
    if not regression:
        return
    last_pass = str(regression.get("last_pass_commit") or "")
    if not last_pass:
        return
    fresh = _is_ancestor(project_root, last_pass)
    hints.append({
        "source": SOURCE_REGRESSION,
        "reason": "anchor" if fresh else "stale_anchor",
        "ref": last_pass,
        "passed_at": regression.get("passed_at"),
    })


def _audit_items(audit: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for issue in (audit or {}).get("issues") or []:
        if not isinstance(issue, Mapping):
            continue
        task_id = str(issue.get("task_id") or "")
        for key in _AUDIT_PATH_KEYS:
            for path in issue.get(key) or []:
                subject = f"audit:{task_id}:{key}:{path}"
                items.append(_raw_item(
                    SOURCE_AUDIT, subject, f"audit:{task_id}:{key}",
                    files=[str(path)], origin=task_id,
                ))
    return items


def _merge_items(merge: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for warning in (merge or {}).get("warnings") or []:
        if not isinstance(warning, Mapping):
            continue
        reason = str(warning.get("reason") or warning.get("code") or "unknown")
        task_ids = [str(tid) for tid in warning.get("task_ids") or [] if str(tid)]
        if task_ids:
            for task_id in task_ids:
                items.append(_raw_item(
                    SOURCE_MERGE, f"merge:{task_id}:{reason}",
                    f"merge_audit:{reason}", origin=task_id,
                ))
            continue
        task_id = str(warning.get("task_id") or "")
        ident = task_id or str(warning.get("branch") or "unknown")
        items.append(_raw_item(
            SOURCE_MERGE, f"merge:{ident}:{reason}",
            f"merge_audit:{reason}", origin=task_id,
        ))
    return items


def _resolve_owner(
    files: Sequence[str],
    origin: str,
    tasks_by_id: Mapping[str, dict[str, Any]],
    status_by_id: Mapping[str, str],
    claims: Mapping[str, str],
) -> tuple[str | None, str, list[str]]:
    """红项 → (owner_task, status, co_owners)（§7.2 的三级确定性推导）。"""
    active = {
        task_id
        for task_id, task in tasks_by_id.items()
        if status_by_id.get(task_id, "pending") in ACTIVE_STATUSES
        and _covers_any(task.get("files_to_edit"), files)
    }
    if origin and status_by_id.get(origin) in ACTIVE_STATUSES:
        active.add(origin)
    if active:
        primary = _rank_owners(active, tasks_by_id, claims)
        return primary, STATUS_OPEN, sorted(active - {primary})

    completed = {
        task_id
        for task_id, task in tasks_by_id.items()
        if status_by_id.get(task_id) == "completed"
        and _covers_any(task.get("files_to_edit"), files)
    }
    if origin and status_by_id.get(origin) == "completed":
        completed.add(origin)
    if completed:
        return ESCALATION_TARGET, STATUS_ESCALATED, []

    return None, STATUS_UNOWNED, []


def _auto_audit_task(store: Any, tasks: list[dict[str, Any]],
                     project_root: Path | None) -> dict[str, Any]:
    try:
        from orchd.report import task_integrity_audit

        return task_integrity_audit(store, tasks, project_root, scope="merged")
    except Exception:
        return {"skipped": True, "reason": "audit_unavailable"}


def _auto_merge_audit(store: Any, tasks: list[dict[str, Any]],
                      project_root: Path | None) -> dict[str, Any]:
    if project_root is None:
        return {"skipped": True, "reason": "no_project_root"}
    try:
        from orchd.report import merge_audit

        return merge_audit(store, tasks, project_root)
    except Exception:
        return {"skipped": True, "reason": "audit_unavailable"}


def collect_red_items(
    store: Any,
    tasks: Sequence[dict[str, Any]],
    project_root: Path | None,
    *,
    audit_task: Mapping[str, Any] | None = None,
    merge: Mapping[str, Any] | None = None,
    orchd_dir: Path | None = None,
) -> dict[str, Any]:
    """派生红项只读视图（每个调用入口只算一次；缺失审计面自行补算）。

    Args:
        store: ledger Store（``replay`` 取任务状态；``_read_ledger_lines`` 取 claim
            时间作并列排序旁证，不可用时降级为空表）。
        tasks: ``_master.json`` 的 tasks[] 定义列表。
        project_root: 仓库根（git 比对 / 审计补算的 cwd；``None`` 时基线判 stale）。
        audit_task: 已算好的 ``task_integrity_audit(scope="merged")`` 结果；缺省补算。
        merge: 已算好的 ``merge_audit`` 结果；缺省补算。
        orchd_dir: ``.orchd`` 根（基线 / 全绿锚读取点）；缺省取
            ``project_root/.orchd``。

    Returns:
        ``{"counts": {open, escalated, unowned}, "items": [...], "hints": [...]}``；
        items 按 source → subject → id 排序，同一输入重复计算字节稳定。
    """
    root = Path(project_root) if project_root is not None else None
    resolved_orchd: Path | None
    if orchd_dir is not None:
        resolved_orchd = Path(orchd_dir)
    else:
        resolved_orchd = root / ".orchd" if root is not None else None

    try:
        state = store.replay()
    except Exception:
        state = {}
    status_by_id = {str(task_id): _state_status(entry)
                    for task_id, entry in (state or {}).items()}
    tasks_by_id = {
        str(task.get("id") or ""): task
        for task in tasks or []
        if task.get("id")
    }
    claims = _claim_times(store)

    if audit_task is None:
        audit_task = _auto_audit_task(store, list(tasks or []), root)
    if merge is None:
        merge = _auto_merge_audit(store, list(tasks or []), root)

    hints: list[dict[str, Any]] = []
    raw: list[dict[str, Any]] = []
    raw.extend(_baseline_items(resolved_orchd, root, hints))
    _regression_hint(resolved_orchd, root, hints)
    raw.extend(_audit_items(audit_task))
    raw.extend(_merge_items(merge))

    items: list[dict[str, Any]] = []
    for entry in raw:
        owner, status, co_owners = _resolve_owner(
            entry.pop("_files"), entry.pop("_origin"),
            tasks_by_id, status_by_id, claims,
        )
        item = {**entry, "owner_task": owner, "status": status}
        if co_owners:
            item["co_owners"] = co_owners
        items.append(item)
    items.sort(key=lambda item: (item["source"], item["subject"], item["id"]))
    hints.sort(key=lambda hint: (
        str(hint.get("source") or ""),
        str(hint.get("reason") or ""),
        str(hint.get("ref") or ""),
    ))

    counts = {
        STATUS_OPEN: sum(1 for item in items if item["status"] == STATUS_OPEN),
        STATUS_ESCALATED: sum(1 for item in items
                              if item["status"] == STATUS_ESCALATED),
        STATUS_UNOWNED: sum(1 for item in items if item["status"] == STATUS_UNOWNED),
    }
    return {"counts": counts, "items": items, "hints": hints}
