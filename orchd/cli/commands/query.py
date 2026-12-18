"""Orchd CLI 路由：query 命令 handler。

迁移自 orchd/cli.py（task-split-cli-cmds-query-init-misc）：
  - _cmd_pool: pool 命令（列出就绪池）
  - _cmd_doctor: doctor 命令（git 仓库完整性检测 / 残留清理）
  - _cmd_status: status 命令（全局状态快照 / 单任务详情）
  - _cmd_watchdog: watchdog 命令（僵死任务巡检）

3a 阶段说明：本模块是 query 域的目标落点。当前 cli.py（legacy）仍
保留同名函数为运行时主实现（兼容层透传 / monkeypatch 打点依赖），
本模块随 3a 收尾（删除 orchd/cli.py）后接管。函数体逐字一致
（AST 校验 IDENTICAL，仅允许 import 行变化），零逻辑变化。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from orchd.contracts.events import (
    STATUS_COMPLETED,
    STATUS_DONE,
    STATUS_IN_REVIEW,
    STATUS_PENDING,
    STATUS_WAIT_TIMEOUT_S,
    TERMINAL_STATUSES,
)
from orchd.errors import ErrorCode, OrchdError
from orchd.worktree.layout.paths import MASTER_REL_PATH
from orchd.cli.skeleton import _cli_skeleton
from orchd.cli.identity import (
    _current_task_from_branch,
    _resolve_agent_id,
    _session_collision_warning,
)
from orchd.cli._util import (
    _command_name,
    _find_orchd_dir,
    _flatten_nargs,
    _reject_container_root_cwd,
    _resolve_text_arg,
)
from orchd.contracts.responses import (
    CHANGED_KEY,
    ERROR_KEY,
    FROM_STATUS_KEY,
    HINT_KEY,
    MERGE_AUDIT_KEY,
    MESSAGE_KEY,
    POOL_SIZE_KEY,
    STATUS_KEY,
    TASK_ID_KEY,
    TASKS_KEY,
    TIMED_OUT_KEY,
    TO_STATUS_KEY,
    TRIGGER_KEY,
    WAITED_S_KEY,
    WAIT_KEY,
)
from orchd.contracts.task_schema import (
    BRIEF_FIELD,
    DEPENDS_ON_FIELD,
    DIFFICULTY_FIELD,
    ID_FIELD,
    IMPORTANCE_FIELD,
    MODULE_FIELD,
    NAME_FIELD,
    PHASE_FIELD,
    SOURCE_FIELD,
)



# P4 交接读取：路径/引用约定与 ``orchd.review.handoff``（写侧）同源；只读域在此
# 复刻最小约定，避免 query → review.handoff 新增依赖边（依赖图体积有硬预算）。
_HANDOFF_DIR = "handoff"
_ARTIFACTS_DIR = "artifacts"
_REF_PREFIX = "ref#"


def _runtime_root(orchd_dir: Path) -> Path:
    from orchd.ledger import resolve_store_dir

    return Path(resolve_store_dir(Path(orchd_dir)))


def _safe_task_component(task_id: str) -> str:
    name = str(task_id).strip()
    if not name or name in (".", "..") or any(c in name for c in "/\\"):
        raise ValueError(f"非法任务 id：{task_id!r}")
    return name


def _json_utf8_bytes(payload: Any) -> int:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return len(blob.encode("utf-8"))


def _load_handoff(orchd_dir: Path, task_id: str, phase: str | None) -> dict:
    """按 phase 读取 handoff；缺省取该任务最新一份（mtime）。"""
    try:
        root = _runtime_root(orchd_dir) / _HANDOFF_DIR
        safe_id = _safe_task_component(task_id)
        if phase:
            path = root / f"{safe_id}-{phase}.json"
            candidates = [path] if path.is_file() else []
        else:
            candidates = sorted(
                root.glob(f"{safe_id}-*.json"),
                key=lambda p: p.stat().st_mtime, reverse=True,
            )
        if not candidates:
            return {ERROR_KEY: {
                "code": "handoff_not_found",
                MESSAGE_KEY: f"任务 {task_id} 无 handoff 文件（先确认 done 成功）",
                HINT_KEY: "done 成功后自动落盘；runtime 被清理后需重新 done",
            }}
        return json.loads(candidates[0].read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 —— 只读入口，损坏按结构化错误返回
        return {ERROR_KEY: {
            "code": "handoff_unreadable",
            MESSAGE_KEY: f"{type(exc).__name__}: {exc}",
            HINT_KEY: "检查 handoff 文件编码 / JSON 完整性",
        }}


def _load_ref(orchd_dir: Path, ref: str) -> dict:
    """按 ``ref#id`` 二次取回完整对象（artifacts 目录内普通文件名）。"""
    name = ref[len(_REF_PREFIX):] if isinstance(ref, str) and ref.startswith(
        _REF_PREFIX) else ""
    if not name or any(not (c.isalnum() or c in "._-") for c in name):
        return {ERROR_KEY: {
            "code": "ref_invalid",
            MESSAGE_KEY: f"非法引用：{ref!r}",
            HINT_KEY: "ref 形如 ref#<artifact-id>",
        }}
    path = _runtime_root(orchd_dir) / _ARTIFACTS_DIR / f"{name}.json"
    if not path.is_file():
        return {ERROR_KEY: {
            "code": "ref_not_found",
            MESSAGE_KEY: f"引用不存在：{ref}",
            HINT_KEY: "runtime 清理后 ref 失效；重新 done 生成",
        }}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {ERROR_KEY: {
            "code": "ref_unreadable",
            MESSAGE_KEY: f"{type(exc).__name__}: {exc}",
            HINT_KEY: "artifact 文件损坏或不可读",
        }}


def _handoff_read(args, orchd_dir: Path) -> dict:
    """稳定读取入口：``status --handoff <task-id> [--handoff-phase P]``。

    只返回路径与摘要（不含 token / prompt 正文）；完整对象在 ``path`` 文件内，
    新会话直接读取该文件即可派审查。超阈值 done 响应另给 ``ref#id``，用
    ``status --ref <id>`` 二次取回。
    """
    task_id = getattr(args, "task", None)
    if not task_id:
        raise OrchdError(
            ErrorCode.E007,
            "status --handoff 需要任务 id",
            [{"arguments": ["--handoff", "<task-id>"]}],
        )
    phase = getattr(args, "handoff_phase", None)
    if phase == "unified":
        phase = None
    payload = _load_handoff(orchd_dir, task_id, phase)
    if payload.get(ERROR_KEY):
        return payload
    path = str(
        _runtime_root(orchd_dir) / _HANDOFF_DIR
        / f"{_safe_task_component(task_id)}-{payload.get(PHASE_FIELD) or 'unified'}.json"
    )
    files = payload.get("files_to_review") or []
    return {
        "found": True,
        TASK_ID_KEY: task_id,
        PHASE_FIELD: payload.get(PHASE_FIELD),
        "path": path,
        "reviewer_session_id": payload.get("reviewer_session_id"),
        "parent_session_id": payload.get("parent_session_id"),
        "worktree": payload.get("worktree"),
        "files_to_review_count": len(files),
        "prompt_chars": len(payload.get("prompt") or ""),
        "handoff_bytes": _json_utf8_bytes(payload),
        HINT_KEY: "完整 prompt 在 path 文件；派审查时读取该文件并把 prompt 原样交给 subagent",
    }



# ── P7 编排下沉 AC4：按角色裁剪下一步队列 ─────────────────────────────────
ROLE_IMPLEMENTER = "implementer"
ROLE_REVIEWER = "reviewer"
ROLE_PLANNER = "planner"
ROLE_CHOICES: tuple[str, ...] = (ROLE_IMPLEMENTER, ROLE_REVIEWER, ROLE_PLANNER)
_ROLE_QUEUE_LIMIT = 8
_IMPORTANCE_RANK = {"critical": 0, "high": 1, "normal": 2, "low": 3}
_ROLE_REASON = {
    ROLE_IMPLEMENTER: "ready_to_claim",
    ROLE_REVIEWER: "awaiting_review_claim",
    ROLE_PLANNER: "awaiting_schedule",
}


def _task_status(state: dict[str, Any], task_id: str) -> str:
    ts = state.get(task_id)
    return ts.status if ts is not None else STATUS_PENDING


def _role_queue_entry(
    task: dict[str, Any], status: str, reason: str,
    blocked_by: list[str] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        TASK_ID_KEY: task.get(ID_FIELD, ""),
        NAME_FIELD: task.get(NAME_FIELD, ""),
        STATUS_KEY: status,
        IMPORTANCE_FIELD: task.get(IMPORTANCE_FIELD, "normal"),
        "reason": reason,
    }
    if blocked_by:
        entry["blocked_by"] = blocked_by
    return entry


def build_role_view(
    tasks: list[dict[str, Any]],
    state: dict[str, Any],
    role: str,
    *,
    limit: int = _ROLE_QUEUE_LIMIT,
) -> dict[str, Any]:
    """角色视图：只给该角色的 ``next_queue``，不含全量 ``tasks[]``。

    - ``implementer``：pending 且依赖全部 completed 的「可认领」任务；
    - ``reviewer``：done / in_review 的待审查任务；
    - ``planner``：全部 pending（未完成依赖进 ``blocked_by``，先排期/拆解）。
    """
    if role not in ROLE_CHOICES:
        raise ValueError(f"未知角色：{role!r}（可选：{'、'.join(ROLE_CHOICES)}）")
    queue: list[dict[str, Any]] = []
    for task in tasks:
        task_id = task.get(ID_FIELD, "")
        status = _task_status(state, task_id)
        depends_on = [str(dep) for dep in (task.get(DEPENDS_ON_FIELD) or [])]
        blocked_by = [
            dep for dep in depends_on
            if _task_status(state, dep) != STATUS_COMPLETED
        ]
        if role == ROLE_IMPLEMENTER:
            if status != STATUS_PENDING or blocked_by:
                continue
            queue.append(_role_queue_entry(task, status, _ROLE_REASON[role]))
        elif role == ROLE_REVIEWER:
            if status not in (STATUS_DONE, STATUS_IN_REVIEW):
                continue
            reason = (
                "review_in_progress" if status == STATUS_IN_REVIEW
                else _ROLE_REASON[role]
            )
            queue.append(_role_queue_entry(task, status, reason))
        else:
            if status != STATUS_PENDING:
                continue
            reason = "blocked_await_schedule" if blocked_by else _ROLE_REASON[role]
            queue.append(_role_queue_entry(task, status, reason, blocked_by))
    queue.sort(
        key=lambda item: (
            _IMPORTANCE_RANK.get(str(item.get(IMPORTANCE_FIELD)), 2),
            str(item.get(TASK_ID_KEY)),
        )
    )
    total = len(queue)
    return {
        "role": role,
        "view": "role",
        "next_queue": queue[:limit],
        "queue_total": total,
        "queue_truncated": total > limit,
        HINT_KEY: "角色视图按 role 裁剪下一步队列；需要全量任务表请不带 --role 运行 status",
    }


def apply_role_view(
    result: dict[str, Any],
    tasks: list[dict[str, Any]],
    state: dict[str, Any],
    role: str | None,
    *,
    limit: int = _ROLE_QUEUE_LIMIT,
) -> dict[str, Any]:
    """把角色视图叠加到 status 结果；``role`` 为空时原样返回（既有契约不变）。"""
    if not role:
        return result
    result.pop(TASKS_KEY, None)
    result.update(build_role_view(tasks, state, role, limit=limit))
    return result


def _cmd_pool(args) -> dict:
    """列出当前就绪池中的可认领任务。

    CLI 参数: args.capabilities（可选能力过滤）、args.show_all（--all，包含非就绪任务）。
    返回: {"pool": [...], "pool_size": N}。
    """
    from orchd.cli import _load_tasks
    from orchd.ledger import Store
    from orchd.pool import (
        build_pool,
        compute_downstream_blocked,
        effective_importance,
        sort_candidates,
    )

    tasks, orchd_dir, master = _load_tasks()
    store = Store(orchd_dir)
    state = store.replay()
    imp_thresholds = master.config.get(IMPORTANCE_FIELD) if hasattr(master, "config") else None

    def _entry(task: dict, blocked_count: int) -> dict:
        entry = {
            TASK_ID_KEY: task.get(ID_FIELD, ""),
            NAME_FIELD: task.get(NAME_FIELD, ""),
            BRIEF_FIELD: task.get(BRIEF_FIELD, ""),
            MODULE_FIELD: task.get(MODULE_FIELD, ""),
            IMPORTANCE_FIELD: effective_importance(task, blocked_count, imp_thresholds),
            "blocked_downstream_count": blocked_count,
            SOURCE_FIELD: task.get(SOURCE_FIELD),
        }
        if DIFFICULTY_FIELD in task:
            entry[DIFFICULTY_FIELD] = task[DIFFICULTY_FIELD]
        return entry

    blocked_counts = compute_downstream_blocked(tasks, state)

    if args.show_all:
        # --all：包含非就绪任务并附加 status 字段
        all_entries = []
        for task in tasks:
            tid = task.get(ID_FIELD, "")
            ts = state.get(tid)
            entry = _entry(task, blocked_counts.get(tid, 0))
            entry[STATUS_KEY] = ts.status if ts else STATUS_PENDING
            all_entries.append(entry)
        return {"pool": all_entries, POOL_SIZE_KEY: len(all_entries), "all": True}

    candidates = build_pool(
        tasks, state, capabilities=_flatten_nargs(args.capabilities)
    )
    candidates = sort_candidates(candidates, importance_thresholds=imp_thresholds)
    return {
        "pool": [_entry(c.task, c.blocked_downstream_count) for c in candidates],
        POOL_SIZE_KEY: len(candidates),
    }

def _cmd_ledger_repair(args):
    """`orchd ledger repair --row <n>`：单行 schema 修复/隔离（D2）。"""
    from orchd.ledger.repair import repair_row

    result = repair_row(
        Path(getattr(args, "path", ".")),
        int(args.row) if getattr(args, "row", None) is not None else None,
        event_id=getattr(args, "event_id", None),
        dry_run=bool(getattr(args, "dry_run", False)),
        quarantine=bool(getattr(args, "quarantine", False)),
    )
    return result, 0 if result.get("status") in {
        "ok", "repaired", "would_repair", "quarantined", "would_quarantine"} else 1


def _cmd_doctor(args):
    """检测 git 仓库完整性（只读），或执行残留清理（--fix / --dry-run）。

    CLI 参数:
        args.path: 项目根目录（默认当前目录）。
        args.fix: 显式执行残留清理。
        args.dry_run: 仅预览残留项，不删除任何文件。
        args.backup_dir: 清理前备份目录（可选）。

    返回: (result, exit_code) 元组——检出任一 fail 项时 exit_code 为 1，
    供 session 三连检查脚本化复用。
    """
    from orchd.doctor import doctor, doctor_fix

    # 残留清理模式（--fix 或 --dry-run）
    if getattr(args, "fix", False) or getattr(args, "dry_run", False):
        backup_dir = getattr(args, "backup_dir", None)
        dry_run = not getattr(args, "fix", False) or getattr(args, "dry_run", False)
        result = doctor_fix(
            Path(args.path),
            dry_run=dry_run,
            backup_dir=Path(backup_dir) if backup_dir else None,
        )
        # 退出码语义（脚本化感知残留）：dry-run 有可清项 → 1；--fix 有失败或
        # 有复检跳过未清项 → 1；否则 0。与只读模式「有 fail 项 → 1」保持一致。
        exit_code = 0
        if dry_run:
            cleanable = (
                len(result.get("detected", []))
                - len(result.get("skipped_protected", []))
                - len(result.get("skipped_manual", []))
            )
            if cleanable > 0:
                exit_code = 1
        elif result.get("errors") or result.get("skipped_clean"):
            exit_code = 1
        return result, exit_code

    # 只读检测模式
    result = doctor(Path(args.path))
    if not result["repo_ok"]:
        return result, 1
    return result, 0

def _format_audit_text(audit: dict) -> str:
    """task-status-text-flag-silent-noop：将 audit 结果字典格式化为人类可读文本。

    递归展开顶层键值，列表/字典缩进展示；超长值截断。best-effort，
    任何异常回退 repr 截断。
    """
    try:
        lines = []
        for k, v in audit.items():
            if isinstance(v, (list, tuple)):
                lines.append(f"{k}: {len(v)} item(s)")
                for i, item in enumerate(v[:5]):
                    if isinstance(item, dict):
                        lines.append(f"  [{i}] " + ", ".join(f"{ik}={iv}" for ik, iv in list(item.items())[:4]))
                    else:
                        lines.append(f"  [{i}] {str(item)[:80]}")
                if len(v) > 5:
                    lines.append(f"  ... and {len(v) - 5} more")
            elif isinstance(v, dict):
                lines.append(f"{k}:")
                for ik, iv in list(v.items())[:6]:
                    lines.append(f"  {ik}: {str(iv)[:80]}")
            else:
                lines.append(f"{k}: {str(v)[:100]}")
        return "\n".join(lines)
    except Exception:
        return repr(audit)[:500]


# 等待签名：参与「任务是否发生有意义变化」判定的派生字段。顺序即 trigger 归因
# 优先级（状态跃迁 > 认领 > 审查认领 > 自审标记 > 尝试次数）。
_WAIT_SIG_FIELDS = (
    "status",
    "claimed_by",
    "review_phase",
    "review_claimed_by",
    "review_self_review",
    "attempt_count",
)


def _task_wait_signature(ts) -> tuple[Any, ...] | None:
    """任务状态签名；任务尚未出现在账本时返回 None（出现即视为变化）。"""
    if ts is None:
        return None
    return tuple(getattr(ts, field, None) for field in _WAIT_SIG_FIELDS)


def _wait_trigger(before, after) -> str:
    """把签名差异收敛成稳定的 trigger token（供宿主日志/分支判断）。"""
    if before is None:
        return "task_appeared"
    if after is None:
        return "task_removed"
    for index, field in enumerate(_WAIT_SIG_FIELDS):
        if before[index] != after[index]:
            return f"{field}:{after[index]}"
    return "change"


def _wait_payload(changed: bool, timed_out: bool, waited_s: float,
                  before_status, after_status, trigger: str) -> dict:
    return {
        CHANGED_KEY: changed,
        TIMED_OUT_KEY: timed_out,
        WAITED_S_KEY: round(waited_s, 3),
        FROM_STATUS_KEY: before_status,
        TO_STATUS_KEY: after_status,
        TRIGGER_KEY: trigger,
    }


def _format_wait_text(info: dict) -> str:
    """``--text`` 等待结果的单行摘要（人类可读，不混入 JSON）。"""
    if info.get(TIMED_OUT_KEY):
        return (
            f"\n等待：{info.get(WAITED_S_KEY)}s 内无变化"
            f"（当前 {info.get(FROM_STATUS_KEY)}）；再次执行本命令继续等\n"
        )
    return (
        f"\n等待：已变化 {info.get(FROM_STATUS_KEY)} → {info.get(TO_STATUS_KEY)}"
        f"（{info.get(TRIGGER_KEY)}，{info.get(WAITED_S_KEY)}s）\n"
    )


def _wait_for_task_change(store, task_id: str, *, timeout: float,
                          interval: float,
                          default_status: str = STATUS_PENDING) -> dict:
    """引擎侧阻塞等待：账本计数变化时重放并比对任务签名。

    这是 ``status --wait`` 的实现。宿主不再需要「固定间隔重复 status + Wait
    工具」；一次调用最多阻塞 ``timeout`` 秒，超时返回 ``timed_out`` 让宿主再调。

    Args:
        store: 已绑定的账本 Store（只读使用）。
        task_id: 目标任务 ID。
        timeout: 最长等待秒数（<=0 表示只做一次即时探测）。
        interval: 轮询间隔秒数（下限 0.05，避免忙等）。
        default_status: 任务尚未出现在账本时的有效状态（与 status 展示口径一致，
            默认 ``pending``），避免 ``from_status`` 报 null 让宿主观感「状态未知」。

    Returns:
        契约子对象：``{changed, timed_out, waited_s, from_status, to_status, trigger}``。
    """
    import time as _time

    started = _time.monotonic()
    deadline = started + max(0.0, timeout)
    state = store.replay()
    before = state.get(task_id)
    before_status = getattr(before, "status", None) or default_status
    base_sig = _task_wait_signature(before)
    if before_status in TERMINAL_STATUSES:
        return _wait_payload(
            True, False, 0.0, before_status, before_status, "already_terminal",
        )
    seen_events = store.ledger_line_count()
    while True:
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            return _wait_payload(
                False, True, _time.monotonic() - started,
                before_status, before_status, "",
            )
        _time.sleep(min(max(interval, 0.05), remaining))
        try:
            count = store.ledger_line_count()
        except Exception:
            # 计数读取失败不升级为错误：下一轮继续；等待本身有超时兜底。
            continue
        if count == seen_events:
            continue
        state = store.replay()
        after = state.get(task_id)
        sig = _task_wait_signature(after)
        if sig != base_sig:
            return _wait_payload(
                True, False, _time.monotonic() - started,
                before_status,
                getattr(after, "status", None) or default_status,
                _wait_trigger(base_sig, sig),
            )
        # 账本增长但与本任务无关：只推进基线计数，继续等。
        seen_events = count


@_cli_skeleton(with_archived=True)
def _cmd_status(args, tasks, orchd_dir, master, store, agent_id) -> dict | None:
    """获取全局状态快照或单任务详情。

    CLI 参数: args.task（可选，任务 ID）、args.text（--text，人类可读表格输出）、
    args.all（--all，显示全量任务含终态；默认仅活跃任务）、
    args.audit_merge（--audit-merge，附加只读 merge 巡检）。
    返回: 全局状态字典或单任务详情字典；若 --text 模式则直接打印表格并返回 None。

    归档回读合并（task-master-archive-readback-merge）：本命令是**唯一**开启
    ``with_archived=True`` 的入口（``show`` 委托本函数故自动覆盖），使
    ``summary.total`` 保持全量、``status --all`` 与 ``status <已归档-id>`` 仍可见
    历史任务；并顺带修掉一个回归——``merge_audit`` 的 ``registered_ids`` 取自同一
    tasks 列表，合并后 ``task/<已归档-id>`` 分支不再被误判为幽灵分支
    （``unregistered_task_branch``）。其余命令（request/pool/watchdog/
    milestone-check）保持活跃定义视角。
    """
    if getattr(args, "json", False):
        # task-cli-contract-envelope AC1：--json 信封优先于 --text 人读形态
        args.text = False
    ref = getattr(args, "ref", None)
    if ref:
        return _load_ref(orchd_dir, ref)
    if getattr(args, "pending_confirm", False) and args.task is None:
        # AC1：批量确认单清单（只读；一次覆盖文档提交 / 共享面写入 / 远端推送）
        from orchd.onboard.control import pending_confirm_bundle

        return pending_confirm_bundle(orchd_dir.parent)
    if getattr(args, "handoff", False):
        return _handoff_read(args, orchd_dir)
    wait_info = None
    if getattr(args, "wait", False):
        # 引擎侧阻塞等待（单一实现）：宿主用一次调用替代「固定间隔 status + Wait」。
        if not args.task:
            raise OrchdError(
                ErrorCode.E007,
                "status --wait 需要指定任务 id",
                [{HINT_KEY: f"status <task-id> --wait --timeout {int(STATUS_WAIT_TIMEOUT_S)}"}],
            )
        if not any(t.get(ID_FIELD) == args.task for t in tasks):
            raise OrchdError(
                ErrorCode.E007,
                f"status --wait 的任务不存在：{args.task}",
                [{HINT_KEY: "status --text 查看可用任务 id"}],
            )
        wait_info = _wait_for_task_change(
            store, args.task,
            timeout=float(getattr(args, "timeout", STATUS_WAIT_TIMEOUT_S)),
            interval=float(getattr(args, "interval", 1.0)),
        )
    from orchd.ledger.lease import stale_review_leases
    from orchd.report import intake_audit, merge_audit, revive_audit, status, task_integrity_audit
    # 红线 8（R3）：status 前置校验运行时文件完整性（只读告警，不阻断）
    integrity_warnings = store.check_integrity()
    # task-replay-command-scoped-once：单命令内 replay 只算一次，显式穿透给
    # report.status / stale_review_claims / status_guidance_text / 会话碰撞告警
    # （均只读消费同一 snapshot），避免同命令 3-4 次全解析。不引入 Store 级 memo
    # （守 M2 性能冻结令「只做提/并/删，不新增缓存机制」）。
    state = store.replay()
    phase_flag = getattr(args, "phase", False)
    active_phase = None
    if phase_flag:
        # 活跃阶段单一真源在 onboard.request，CLI 层（非 report 依赖反向）计算后传入
        from orchd.onboard.request import active_task_phase

        active_phase = active_task_phase(tasks, state)
    result = status(
        store, tasks, project=master.project, text=args.text, task_id=args.task,
        project_root=orchd_dir.parent,
        active_only=not getattr(args, "all", False),
        state=state,
        phase=phase_flag,
        active_phase=active_phase,
        agent_id=agent_id,
    )
    if wait_info is not None and isinstance(result, dict):
        if args.text and "_text" in result:
            result["_text"] += _format_wait_text(wait_info)
        else:
            result[WAIT_KEY] = wait_info
    # 租约派生视图（task-claim-lease-heartbeat）：stale_reviews / stale_claims
    # 与 watchdog、E034 retract、claim 忙度共用 ``orchd/ledger/lease.py`` 的
    # 单一判定，不再各自按认领年龄二次实现。
    # 单卡纯读（task-runtime-cli-contracts AC3）：``--task`` 视图是单任务详情，
    # 全局巡检视图（stale_reviews / stale_claims）不附加——单卡消费者要的是
    # 「这张卡现在怎样」，不是「全池还有哪些僵尸」。
    if not args.text and args.task is None:
        try:
            _stale = stale_review_leases(store, state)
        except Exception:
            _stale = {}
        if _stale:
            result["stale_reviews"] = [
                {TASK_ID_KEY: tid, **v}
                for tid, v in sorted(_stale.items(), key=lambda kv: kv[1]["age_s"], reverse=True)
            ]
        try:
            from orchd.onboard.control import stale_claim_snapshot

            _snap = stale_claim_snapshot(store, state)
            _entries = _snap["claims"]
            result["stale_claims"] = {
                "total": len(_entries),
                "top": _entries[:10],
            }
        except Exception:
            result["stale_claims"] = {"total": 0, "top": []}
    # 会话指纹碰撞只读告警（task-contract-session-collision-warning）：不阻断、不落状态
    if not args.text:
        exclude = args.task or _current_task_from_branch(orchd_dir.parent)
        collision = _session_collision_warning(
            agent_id, store, exclude_task_id=exclude, state=state
        )
        if collision:
            result["session_collision_warning"] = collision
    if integrity_warnings:
        result["integrity_warnings"] = integrity_warnings
    # task-status-text-flag-silent-noop：--audit-* 仅全局模式生效；
    # 单任务模式（args.task）时不再静默忽略，stderr 给出明确提示。
    import sys as _sys
    _audit_flags = [
        ("audit_merge", "--audit-merge"),
        ("audit_intake", "--audit-intake"),
        ("audit_revive", "--audit-revive"),
        ("audit_task", "--audit-task"),
        ("audit_dag", "--audit-dag"),
    ]
    if args.task is not None:
        for _flag, _opt in _audit_flags:
            if getattr(args, _flag, False):
                print(
                    f"orchd status: {_opt} 仅在全局模式（无 task-id）下生效，"
                    f"当前指定了 task '{args.task}'，该标志已被忽略。"
                    f"正确用法：orchd status {_opt}（不加 task-id）",
                    file=_sys.stderr,
                )
    if args.audit_merge and args.task is None:
        result[MERGE_AUDIT_KEY] = merge_audit(store, tasks, orchd_dir.parent)
    if getattr(args, "audit_intake", False) and args.task is None:
        result["intake_audit"] = intake_audit(orchd_dir.parent)
    if getattr(args, "audit_revive", False) and args.task is None:
        result["revive_audit"] = revive_audit(store, tasks, orchd_dir.parent)
    if getattr(args, "audit_task", False) and args.task is None:
        result["audit_task"] = task_integrity_audit(
            store, tasks, orchd_dir.parent, scope="merged"
        )
    if getattr(args, "audit_dag", False) and args.task is None:
        # 结构 DAG 度量（设计 dag-metrics §4.2）：派生视图，零写盘；
        # load_dag_audit 自带异常降级，这里再兜一层守 status 退出码（AC6）。
        try:
            from orchd.report.dag import load_dag_audit

            result["dag_audit"] = load_dag_audit(store, tasks, state, scope="all")
        except Exception as exc:  # noqa: BLE001 - 附加读数失败不得拖垮 status
            result["dag_audit"] = {
                "skipped": True,
                "reason": "computation_error",
                "detail": {ERROR_KEY: f"{type(exc).__name__}:{exc}"},
            }
    # engine-ization 二期 A3：--audit-task / --audit-merge 各附顶层 red_items。
    # 每个命令入口只派生一次（两个标志同时给出时共享已算好的审计面），
    # 缺失的审计面由 collector 自行补算（§7.3）。
    if args.task is None and (
        getattr(args, "audit_task", False) or args.audit_merge
    ):
        from orchd.red_items import collect_red_items

        result["red_items"] = collect_red_items(
            store, tasks, orchd_dir.parent,
            audit_task=result.get("audit_task"),
            merge=result.get(MERGE_AUDIT_KEY),
            orchd_dir=orchd_dir,
        )
    # AC5：单任务视图回看返工声明审计（全局状态不附加，保持既有输出形状）。
    if args.task is not None:
        from orchd.review import extract_declaration_history

        _decl_history = extract_declaration_history(store, args.task)
        if _decl_history:
            result["rework_declarations"] = _decl_history
    # AC4：角色视图裁剪全量任务表（缺省 role=None → 既有输出逐字段不变）
    if not args.task:
        apply_role_view(result, tasks, state, getattr(args, "role", None))
    if args.text and "_text" in result:
        # --text 为人类可读展示层：只输出表格，不再混入 JSON。
        # 末尾追加无感引导文字（task-guide-seamless-guidance，best-effort）。
        table = result.pop("_text")
        # task-status-text-flag-silent-noop：--text 叠加 --audit-* 时，
        # 巡检结论追加到表格文本，杜绝「算完即丢」。
        for _audit_key, _label in (
            ("merge_audit", "Merge Audit"),
            ("intake_audit", "Intake Audit"),
            ("revive_audit", "Revive Audit"),
            ("audit_task", "Task Integrity Audit"),
            ("dag_audit", "DAG Audit"),
            ("red_items", "Red Items"),
        ):
            _audit = result.get(_audit_key)
            if _audit is not None:
                table += f"\n\n=== {_label} ===\n"
                table += _format_audit_text(_audit)
        try:
            from orchd.guide import status_guidance_text
            from orchd.ledger import resolve_review_mode
            # status 命令前置必有 master → has_master=True（空项目时显示 empty_project 而非 first_time）
            # review-unify-r2：传 review_mode，引导文字按模式分流（模板路径不影响文字，但保持一致）
            review_mode = resolve_review_mode(store.orchd_dir)
            table += status_guidance_text(state, tasks, has_master=True,
                                           review_mode=review_mode)
        except Exception:
            pass  # 引导失败静默跳过，不影响表格输出
        print(table)
        return None
    return result

def _cmd_show(args) -> dict:
    """单任务卡面直达（task-audit-hint-show）：`status <task-id>` 别名。

    与 status 单任务模式同一实现（委托已装饰的 _cmd_status，骨架重载任务
    一次，幂等只读）；补齐 show 解析器缺失的 audit/text 标志缺省，避免
    AttributeError。--text/巡检标志请走 status 本体。
    """
    for flag in ("text", "all", "audit_merge", "audit_intake",
                 "audit_revive", "audit_task"):
        if not hasattr(args, flag):
            setattr(args, flag, False)
    return _cmd_status(args)


def _cmd_watchdog(args):
    """巡检僵死任务（实现者超时 / 审查者超时）。

    CLI 参数: args.timeout（超时分钟数，默认 60）。
    返回: 巡检结果字典；若存在僵死任务则以 ``(result, 1)`` 元组返回以设置非零 exit code。
    """

    from orchd.cli import _load_tasks
    from orchd.ledger import Store
    from orchd.report import watchdog

    tasks, orchd_dir, _ = _load_tasks()
    store = Store(orchd_dir)
    result = watchdog(
        store, tasks, timeout_min=args.timeout, project_root=orchd_dir.parent,
        agent_id=_resolve_agent_id(orchd_dir), takeover=args.takeover,
        full=getattr(args, "full", False),
    )
    if result["stuck_count"] > 0:
        return result, 1
    return result


def _cmd_milestone_check(args) -> tuple[dict, int]:
    """里程碑判据门禁（task-milestone-check-gate）：M1 freeze / M2 split-ready。

    CLI 参数: args.milestone（freeze / split-ready）；args.master（可选 master 路径）。
    返回: ``(payload, exit_code)``——退出码语义与 ``full-regression`` 一致：
          达成（ready）→ 0，未达成 → 1（payload 含逐条 not_ready 与修复指引）。

    判据清单单一真源 = ``orchd/milestone.py``（本命令只做上下文构造与输出）。
    只读命令（不写账本 / 不改任务状态），故与 pool / status / watchdog 同列 query 域。
    """
    from orchd.cli._util import _load_tasks
    from orchd.ledger import Store
    from orchd.milestone import build_context, evaluate

    tasks, orchd_dir, _master = _load_tasks(getattr(args, "master", None))
    ctx = build_context(orchd_dir=orchd_dir, tasks=list(tasks), store=Store(orchd_dir))
    payload = evaluate(args.milestone, ctx)
    payload["guidance_step"] = (
        "milestone_ready" if payload["ready"] else "milestone_not_ready"
    )
    return payload, (0 if payload["ready"] else 1)


def _cmd_facts(args) -> tuple[dict, int]:
    """orchd facts：L0 事实层派生投影（只读；``--refresh`` 整体重算并整份写缓存）。

    task-facts-single-source（设计 §5.1）：事实层是派生投影，本命令是**只读**消费入口；
    ``--refresh`` 走 :func:`orchd.facts.refresh_facts`（先全量重算再整份覆盖，无部分写）。
    """
    from orchd import facts as facts_mod

    orchd_dir = Path(_find_orchd_dir())
    task_id = getattr(args, "task", None)
    if getattr(args, "refresh", False):
        data, path = facts_mod.refresh_facts(orchd_dir, task_id=task_id)
        data["cache_path"] = str(path)
        return data, 0
    return facts_mod.build_facts(orchd_dir, task_id=task_id), 0


def register(sub) -> None:
    """注册 query 模块的子命令。"""
    # pool
    p = sub.add_parser("pool", help="列出就绪池")
    p.add_argument("--capabilities", nargs="*")
    p.add_argument("--all", action="store_true", dest="show_all")
    p.set_defaults(func=_cmd_pool)

    # status
    p = sub.add_parser("status", help="全局状态快照；可跟 task-id 查单任务详情")
    p.add_argument("task", nargs="?", default=None, help="可选：任务 ID，查询单任务详情")
    p.add_argument("--text", action="store_true")
    p.add_argument("--json", action="store_true",
                   help="统一 JSON 信封输出（{schema_version, ok, code, action, data, "
                        "warnings, next_action}；与 --text 同时给时以 --json 为准）")
    p.add_argument("--all", action="store_true",
                   help="显示全量任务（含终态 completed/cancelled）；默认仅活跃任务")
    p.add_argument("--audit-merge", action="store_true",
                   help="附加 merge 巡检：completed 任务对应 task/{id} 分支未并入 main 的告警清单（只读）")
    p.add_argument("--audit-intake", action="store_true",
                   help="附加摄入产物审计：未提交的 IDEAS.md / _master.json 改动告警（只读）")
    p.add_argument("--audit-revive", action="store_true",
                   help="附加复活巡检：扫描 ledger 中 completed→pending 的强制复活操作，列告警（只读）")
    p.add_argument("--audit-task", action="store_true",
                   help="附加任务完整性巡检：merged 任务的历史缺失/残留（main 残留 + 分支 diff 缺失声明文件，只读）")
    p.add_argument("--audit-dag", action="store_true",
                   help="附加结构 DAG 度量：关键路径 / 时差 / 波次剖面（只读派生视图，设计 dag-metrics §4.2）")
    p.add_argument(
        "--role", choices=list(ROLE_CHOICES), default=None,
        help=("按角色裁剪下一步队列：implementer（可认领）/ reviewer（待审查）/ "
              "planner（待排期）；指定后不再返回全量 tasks 表（默认不带 = 旧输出）"),
    )
    p.add_argument(
        "--pending-confirm", dest="pending_confirm", action="store_true",
        help=("批量确认单清单（只读）：一次列出主工作树文档提交 / 共享面写入 / "
              "远端推送三段待确认项与单一确认命令，不执行任何写动作"),
    )
    p.add_argument("--phase", action="store_true",
                   help="附加阶段聚合视图：每阶段 total/completed/active/pending 计数与活跃阶段标记（活跃阶段经 request.active_task_phase 单一真源计算）")
    # P4 交接落盘读取入口（只读；不新增子命令，避免 CLI 契约表漂移）。
    p.add_argument("--handoff", action="store_true",
                   help="只读读取该任务的已落盘 review_handoff（路径+摘要，完整 prompt 在返回的 path 文件内）")
    p.add_argument("--handoff-phase", dest="handoff_phase", choices=["spec", "code", "unified"],
                   default=None, help="handoff 阶段（缺省取该任务最新一份）")
    p.add_argument("--ref", default=None,
                   help="按 ref#id 二次取回引擎落盘的完整对象（超阈值被截断的响应）")
    p.add_argument("--wait", action="store_true",
                   help=("阻塞等待该任务发生有意义变化（状态/认领/审查认领），"
                         "变化或超时后返回同一份任务详情，附 wait 子对象；"
                         "必须配合 task-id，替代宿主反复 status 轮询"))
    p.add_argument("--timeout", type=float, default=STATUS_WAIT_TIMEOUT_S,
                   help=(f"--wait 的单次最长等待秒数（默认 {int(STATUS_WAIT_TIMEOUT_S)}；"
                         "超时返回 wait.timed_out=true，再调一次即可）"))
    p.add_argument("--interval", type=float, default=1.0,
                   help="--wait 的账本探测间隔秒数（默认 1.0，最小 0.05）")
    p.set_defaults(func=_cmd_status)

    # show（task-audit-hint-show）：单任务卡面直达，`status <task-id>` 别名。
    # 无 orchd show 可发现是长期可用性缺口（卡面 AC 只能 json.load master）；
    # 本别名与 status 单任务模式同一实现（_cmd_status），零语义分叉。
    p = sub.add_parser("show", help="单任务卡面详情（status <task-id> 别名）")
    p.add_argument("task", help="任务 ID，查询单任务详情（含 AC / 声明文件 / verify）")
    p.add_argument("--json", action="store_true",
                   help="统一 JSON 信封输出（{schema_version, ok, code, action, data, "
                        "warnings, next_action}）")
    p.set_defaults(func=_cmd_show)

    # watchdog
    p = sub.add_parser("watchdog", help="僵死任务巡检")
    # 缺省 None ⇒ 引擎取 policy 的 watchdog.timeout_min；显式 0 保留「强制清理」语义。
    p.add_argument("--timeout", type=int, default=None,
                   help="僵死判定窗口（分钟）；缺省取 policy 注册表，0 表示强制清理")
    p.add_argument("--takeover", action="store_true",
                   help="对 stale_claims 中确认会话已失效的任务执行 force-status 回退 pending（best-effort）")
    p.add_argument("--full", action="store_true",
                   help="输出全量明细（默认聚合视图 total/truncated/top，--full 回退全量数组）")
    p.set_defaults(func=_cmd_watchdog)

    # doctor
    p = sub.add_parser("doctor", help="git 仓库完整性只读检测 / 残留清理（--fix / --dry-run）")
    p.add_argument("--path", default=".", help="项目根目录（含 .git），默认当前目录")
    p.add_argument("--fix", action="store_true",
                   help="显式执行残留清理（默认 dry-run 预览）")
    p.add_argument("--dry-run", action="store_true",
                   help="仅预览残留项，不删除任何文件（可与 --fix 同时使用）")
    p.add_argument("--backup-dir", default=None,
                   help="清理前备份目录（默认 .orchd/.doctor-backup/<timestamp>）")
    p.set_defaults(func=_cmd_doctor)

    # ledger repair（task-ledger-schema-repair D2）：单行 schema 修复/隔离
    p = sub.add_parser("ledger", help="账本维护（repair：单行 schema 修复/隔离）")
    lp = p.add_subparsers(dest="ledger_command")
    rp = lp.add_parser("repair", help="修复单行事件字段类型错误，或隔离未知形态")
    target = rp.add_mutually_exclusive_group(required=True)
    target.add_argument("--row", type=int, help="后端 1-based 行号；旧用法")
    target.add_argument("--event-id", help="按稳定事件 ID 定位（推荐）")
    rp.add_argument("--path", default=".", help="项目根目录（含 .orchd），默认当前目录")
    rp.add_argument("--dry-run", action="store_true", help="只报告不落盘")
    rp.add_argument("--quarantine", action="store_true",
                    help="未知形态/无法回转时整行隔离到 _ledger.quarantine.jsonl")
    rp.set_defaults(func=_cmd_ledger_repair)

    # facts（task-facts-single-source）：L0 事实层派生投影（只读；--refresh 整份重算缓存）
    p = sub.add_parser(
        "facts",
        help="L0 事实层派生投影：code_digest / claims / regression / release / baseline / metrics（只读）",
    )
    p.add_argument("--task", default=None,
                   help="仅聚合该任务范围的 claims / metrics（缺省全量）")
    p.add_argument("--refresh", action="store_true",
                   help="整体重算并整份写 .orchd/_facts.json 缓存（无部分写路径）")
    p.set_defaults(func=_cmd_facts)

    # milestone-check（task-milestone-check-gate）：里程碑判据门禁（只读）
    from orchd.milestone import milestone_names

    p = sub.add_parser(
        "milestone-check",
        help=(
            "里程碑判据门禁：M1 单机内核冻结（freeze）/ M2 分线就绪（split-ready）"
            "单一真源判定，输出 ready / 逐条 not_ready + 修复指引（退出码 0 = 达成）"
        ),
    )
    p.add_argument("milestone", choices=milestone_names(),
                   help="里程碑名（freeze / split-ready）")
    p.add_argument("--master", default=None,
                   help=f"master 路径（默认 canonical 主工作树 {MASTER_REL_PATH}）")
    p.set_defaults(func=_cmd_milestone_check)
