"""orchd/split/amend.py — 增量更新 snapshot（W3-F1 段化后的编排器）。

红线 7（task-redline7-amend-refuse）：amend 只在 default（main）分支执行；非 main
分支直接 E007，而非降级为「仅不提交」——否则任务分支内仍会改写 master，污染注册
来源。分支判定仅在 amend 阶段强制：init / validate / status 等只读命令不受限。

并发语义（task-concurrent-amend-lost-update）：``expected_head`` 为调用方读 master
时的 HEAD。持锁后比对，不一致 → E007 ``stale_base`` fail-closed（重试即重读最新
base，自然收敛）。读与 dry-run（数十秒）发生在锁外，仅靠准入锁串行化不够——两
amend 可先后读同一 base 再先后写，后写者静默覆盖（丢失更新）；``head_drift_check``
判的是工作区相对自分支，不覆盖此形，故独立比对。
``expected_head=None``（老调用 / 非 git）→ 跳过比对。
"""

from __future__ import annotations

from orchd.errors import ErrorCode, OrchdError
from orchd.ledger import Store
from orchd.spec import Master
from pathlib import Path
from typing import Any
from .amend_admission import _amend_admission, snapshot_health
from .amend_persist import AmendScope, _amend_persist
from .amend_precheck import _amend_precheck
from .amend_route_tasks import _amend_route_tasks
from .log import _log_amend_guard_degrade

def amend(
    orchd_dir: Path,
    master: Master,
    store: Store,
    revise_terminal: str | None = None,
    reason: str | None = None,
    expected_head: str | None = None,
    release_lock: bool = True,
    scope_task: str | AmendScope | None = None,
) -> dict[str, Any]:
    """增量更新 snapshot：按状态约束矩阵过滤变更。

    约束矩阵：
    - pending：可改全部字段（含 acceptance_criteria；合法 CLI 通道为
      ``amend --task <id> --acceptance-criteria ...``，整体覆写，仅 pending
      放行——task-amend-ac-pending-channel）
    - claimed：仅允许修改 verify_command / reviewers 白名单字段，其余拒绝（E007）
    - done / in_review（review 组）：仅允许修改 reviewers
    - completed / cancelled：默认拒绝；``revise_terminal`` 指向该任务时，纯文本规格
      字段（acceptance_criteria / brief / name / deliverables）可修订并写 AMEND 审计
      事件，其余字段仍逐项走既有通道判定（task-terminal-spec-revision-channel）

    review 阶段归一化比对：done / in_review 任务先把新 reviewers 还原为旧值再全量
    比对；相等即说明仅 reviewers 变更，放行，否则拒绝。新增任务始终允许；删除不
    阻止，仅在摘要报告 removed_tasks。

    ``scope_task``（``--task`` 补丁路径）把状态矩阵校验收敛到该任务：scope 外任务
    的 master/snapshot 漂移只记 ``snapshot_drift_warnings``，不再因历史终态卡的路径
    写法差异全局 E007；快照仍按 master 重写。``None`` 保持全量校验语义。

    Args:
        orchd_dir: ``.orchd/`` 目录（快照与账本根）。
        master: 待生效的 master 定义。
        store: 账本 Store（本函数内自持锁）。
        revise_terminal: 终态规格文本修订通道的开关——目标 task_id；仅该任务放行
            文本字段修订（须为终态任务，否则 E007）。
        reason: 修订理由（``revise_terminal`` 非空时必填、非空白，写入审计事件）。

    Returns:
        变更摘要（含 ``terminal_spec_revisions``：本次文本修订的 fields 与 rationale；
        以及条件字段 ``degraded_guards``：准入锁 / HEAD 漂移检测 best-effort 降级时
        非空，逐条给出 guard / reason / error / hint，供 agent 判断「本次未经准入锁
        保护」而非误读为「已确认无并发注册」）。
        ``release_lock=False`` 时另含 ``_intake_lock``（调用方提交后释放；仅内部
        通道使用，调用方须在返回响应前 pop 掉，不外泄）。
    """
    (orchd_dir, tasks, modules, project_root, default_branch, errors,
     updated_tasks, whitelisted_updates, new_tasks, unchanged_tasks,
     sources_missing, sources_invalid, source_errors, attachable_sync,
     terminal_decl_sync, terminal_text_revisions,
     pruned_modules) = _amend_precheck(orchd_dir, master)


    # task-intake-file-lock（AC1/AC3）：准入写锁 + 提交前 HEAD 推进检测。
    # 准入写（改 _master.json / IDEAS.md / ROADMAP.md）受独立 .intake.lock 串行，
    # 不复用账本锁（避免一次 amend 阻塞并行 claim/done）；HEAD 漂移检测发现
    # base 被并行推进则拒绝注册（git 层 TOCTOU）。
    # R2-4（task-split-guard-no-silent-swallow）：两者仍是 best-effort（失败不阻断
    # amend），但**降级必须可见**——异常被捕获时显式释放并把 intake_lock 置 None
    # （明确降级为无锁准入），同时产出结构化留痕（stderr + 响应 degraded_guards）。
    intake_lock: dict[str, Any] | None = None
    degraded_guards: list[dict[str, Any]] = []
    guard_stage = "intake_lock_acquire"
    try:
        from orchd.gitops import head_drift_check
        from orchd.ledger import intake_lock_acquire, intake_lock_release

        if orchd_dir is not None:
            from orchd.ledger import resolve_agent_id

            intake_lock = intake_lock_acquire(orchd_dir, resolve_agent_id(orchd_dir))
        # 提交前 HEAD 推进检测：main 被并行推进则拒绝（AC3）
        guard_stage = "head_drift_check"
        drift = head_drift_check(project_root, ref="HEAD", base_ref=default_branch)
        if drift.get("drift"):
            if intake_lock is not None:
                intake_lock_release(intake_lock)
                intake_lock = None
            raise OrchdError(
                ErrorCode.E007,
                f"stale_base: main 已被并行推进（base {(drift.get('base_sha') or '')[:7]}"
                " 与本地 HEAD 分叉），拒绝注册——请先更新工作区 main 后重试",
                [{"reason": "stale_base",
                  "base_sha": drift.get("base_sha"), "head_sha": drift.get("head_sha")}],
            )
    except OrchdError:
        raise
    except Exception as exc:
        # best-effort 降级：不阻断 amend，但显式释放 + 置 None + 结构化留痕。
        guard_entry: dict[str, Any] = {
            "guard": guard_stage,
            "severity": "warning",
            "status": "degraded",
            "reason": "guard_exception",
            "error": f"{type(exc).__name__}: {exc}",
            "hint": (
                "准入锁 / HEAD 漂移检测未能执行（best-effort 降级）：本次 amend 在"
                "无准入锁保护下继续，不可据此断言无并发注册；请排查后重跑"
            ),
        }
        degraded_guards.append(guard_entry)
        if intake_lock is not None:
            try:
                from orchd.ledger import intake_lock_release as _release_intake_lock

                _release_intake_lock(intake_lock)
            except Exception:
                pass
            intake_lock = None
        _log_amend_guard_degrade(guard_entry)

    store.acquire_lock()
    try:
        state, revision_reason, store_root, existing_tasks = _amend_admission(
            orchd_dir=orchd_dir, project_root=project_root, tasks=tasks,
            master=master, store=store, intake_lock=intake_lock,
            revise_terminal=revise_terminal, reason=reason,
            expected_head=expected_head,
        )
        # task-review-handoff-identity-pin：快照可信度守卫（共用准入层，覆盖
        # 全部 amend 路径）。「有没有快照」的二值判据识别不了「快照只剩测试
        # 夹具、真实模块全缺」——此时 existing_tasks 近乎为空，master 存量卡
        # 被判 new_tasks，注册路径会全量误判并逐个 dry-run，E003 还会被存量
        # 目录式声明误伤（而 validate 仍 valid=true）。本守卫只做可见留痕：
        # scope 路径（--task / design 字段写入）的成功 amend 会按 master 全量
        # 重写快照并清理孤儿模块，从而自愈，故此处不 fail-fast 以免死锁。
        # 判据单一真源 = amend_admission.snapshot_health，禁止另写一套。
        _health = snapshot_health(store_root, tasks, modules)
        if tasks and _health["degraded"]:
            degraded_guards.append({
                "guard": "snapshot_health",
                "severity": "warning",
                "status": "degraded",
                "reason": "snapshot_untrusted",
                "snapshot_health": _health,
                "hint": ("mod-*/spec.json 覆盖率不足或含孤儿夹具；一次 scope 路径 "
                         "amend 成功即按 master 全量重写快照并清理孤儿模块自愈"),
            })
        (conflict_warnings, removed_tasks,
         snapshot_drift_warnings) = _amend_route_tasks(
            tasks=tasks, state=state, existing_tasks=existing_tasks,
            master=master, project_root=project_root, orchd_dir=orchd_dir,
            revise_terminal=revise_terminal, revision_reason=revision_reason,
            errors=errors, updated_tasks=updated_tasks,
            whitelisted_updates=whitelisted_updates, new_tasks=new_tasks,
            unchanged_tasks=unchanged_tasks, sources_missing=sources_missing,
            sources_invalid=sources_invalid, source_errors=source_errors,
            attachable_sync=attachable_sync,
            terminal_decl_sync=terminal_decl_sync,
            terminal_text_revisions=terminal_text_revisions,
            scope_task=scope_task,
        )
        quality_warnings, _exempted_terminal_warnings = _amend_persist(
            orchd_dir=orchd_dir, tasks=tasks, modules=modules, master=master,
            store=store, state=state, store_root=store_root,
            project_root=project_root, new_tasks=new_tasks,
            updated_tasks=updated_tasks,
            terminal_text_revisions=terminal_text_revisions,
            conflict_warnings=conflict_warnings, pruned_modules=pruned_modules,
            scope_task=scope_task,
        )
    except Exception:
        # 调用方持有模式（release_lock=False）异常亦释放——调用方永无对象可放，
        # 不释放即进程内泄漏；默认模式沿旧行为（异常即泄漏，进程退出回收）。
        if intake_lock is not None and not release_lock:
            try:
                intake_lock_release(intake_lock)
            except Exception:
                pass
        raise
    finally:
        store.release_lock()

    # task-intake-file-lock：成功路径释放准入写锁；release_lock=False 时跳过释放
    # （所有权移交调用方，锁对象经下方 result["_intake_lock"] 透出，调用方提交后释放）。
    if intake_lock is not None and release_lock:
        try:
            intake_lock_release(intake_lock)
        except Exception:
            pass

    result: dict[str, Any] = {
        "amended": True,
        "new_tasks": new_tasks,
        "updated_tasks": updated_tasks,
        "whitelisted_updates": whitelisted_updates,
        "attachable_sync": attachable_sync,
        "terminal_decl_sync": terminal_decl_sync,
        "terminal_spec_revisions": terminal_text_revisions,
        # task-pass9-amend-response-ux（pass9 UX-1）：只回计数与增量——完整 id
        # 列表在 600 任务规模下单响应 40KB+，对 agent 是纯语境成本；增量
        # （new/updated/removed）保持原样。
        "unchanged_tasks_count": len(unchanged_tasks),
        "removed_tasks": removed_tasks,
        "pruned_modules": pruned_modules,
        "quality_warnings": _annotate_if_needed(quality_warnings, orchd_dir),
        "exempted_terminal_warnings": _exempted_terminal_warnings,
        "conflict_warnings": conflict_warnings,
        "snapshot_drift_warnings": snapshot_drift_warnings,
        "sources_missing": sources_missing,
        "sources_invalid": sources_invalid,
    }
    # R2-4：准入守卫降级不静默——非空时并入响应（无降级则维持既有字段集合）
    if degraded_guards:
        result["degraded_guards"] = degraded_guards
    # task-concurrent-amend-lost-update：调用方持有模式透出锁对象（写+提交原子化）。
    if intake_lock is not None and not release_lock:
        result["_intake_lock"] = intake_lock
    return result

def _annotate_if_needed(items: list[dict[str, Any]], orchd_dir: Path) -> list[dict[str, Any]]:
    """批量校验结果附加 guidance（best-effort，异常时原样返回）。"""
    if not items:
        return items
    try:
        from orchd.guide import annotate_validation_items
        return annotate_validation_items(items, orchd_dir)
    except Exception:
        return items
