"""lifecycle core stages 域 — S-A2 前置预校验与自动提交+完整性门禁。

来源：``orchd/onboard/lifecycle/core.py（1336 行）``（W6-C6 纯搬移）。

``_done_precheck``（无锁快速失败）、``_commit_and_verify_integrity``（提交 + 四门禁
编排；``commit_files`` 表达式是 git.md 口径的对拍真源）、``_done_auto_commit``。
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Mapping, Sequence

from orchd.errors import ErrorCode, OrchdError
from orchd.gitops import (
    ensure_committed,
    guard_clean_workspace as _guard_clean_workspace,
    guard_done_branch as _guard_done_branch,
)
from orchd.ledger import Store
from orchd.contracts.task_schema import (
    DESIGN_EXCEPTION_FIELD,
    DESIGN_ID_FIELD,
    DESIGN_REFS_FIELD,
    DESIGN_TIER_FIELD,
    EXEMPT_FILES_FIELD,
    FILES_TO_EDIT_FIELD,
    ID_FIELD,
    KIND_FIELD,
    NAME_FIELD,
    SOURCE_FIELD,
    SURFACE_REFRESH_FIELD,
)
from orchd.contracts.responses import STATUS_KEY

from orchd.onboard.lifecycle.guards import (
    _guard_declared_diff,
    _guard_design_release_scan,
    _guard_docs_declarations,
    _guard_landing_precheck,
    _guard_out_of_scope,
    _guard_zero_residual,
    _is_release_surface,
    snapshot_blocked_declared,
)

def _degraded_entry(
    guard: str, *, status: str = "not_applicable", **fields: Any,
) -> dict[str, Any]:
    """构造符合响应契约的降级条目（``status/code/severity/reason`` 恒存在）。

    done 响应把 ``degraded_guards`` 原样透出，消费方（宿主 / 测试 / doctor）按
    ``status`` 分流；分散的 ``append({...})`` 极易漏字段，统一经本 helper 生成。
    """
    entry: dict[str, Any] = {
        "guard": guard,
        "code": ErrorCode.E030.name,
        "severity": "warning",
        STATUS_KEY: status,
        "reason": str(fields.get("hint") or fields.get("detail") or guard)[:300],
    }
    entry.update(fields)
    return entry


def _done_precheck(
    store: Store,
    tasks: list[dict[str, Any]],
    task_id: str,
    agent_id: str,
    project_root: Path | None,
) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    """S-A2 阶段 1：无锁预校验（快速失败）。

    仅要求任务处于 claimed 状态，不比对 caller 指纹与 claimed_by——宿主会话身份漂移
    场景下，done 按认领者记账（见锁内 author_mismatch）。返回 task_def /
    files_to_edit / degraded_guards（门禁降级登记表，随阶段透传、收尾统一挂响应）。

    ``degraded_guards`` 是 done 期「未阻断但须留痕」的**唯一**挂载面：本函数初始化它，
    后续阶段（entry_guard 的共享入口覆盖与改动集镜像闭环 / 完整性门禁 / 会话锁）一律追加到
    同一列表，由 ``_assemble_done_result`` 统一挂进响应——B1（task-guard-drift-done-closure）
    的 warn 档缺失镜像清单走的就是这条通道，故本函数的返回位保持不变。

    task-flat-decl-authority：task_def 经 :func:`orchd.worktree.resolve_declaration_source`
    解析（flat 下从 main blob 读权威声明，防任务分支本地副本陈旧）；返回的 task_def
    随阶段下传复用，本 done 调用内 blob 只读一次。
    """
    degraded_guards: list[dict[str, Any]] = []
    from orchd.worktree import resolve_declaration_source
    tasks = resolve_declaration_source(project_root, tasks, degraded_guards)[0]
    task_def = None
    for t in tasks:
        if t.get(ID_FIELD) == task_id:
            task_def = t
            break
    if task_def is None:
        raise OrchdError(
            ErrorCode.E007,
            f"invalid_state: task '{task_id}' not found in task list",
            [{"task_id": task_id}],
        )
    files_to_edit: list[str] = list(task_def.get(FILES_TO_EDIT_FIELD, []))

    state = store.replay()
    ts = state.get(task_id)
    # B1（task-flat-decl-authority）：done 重复调用语义——首次 done 后任务离 claimed
    if not ts or ts.status != "claimed":
        raise OrchdError(
            ErrorCode.E007,
            f"invalid_state: task '{task_id}' not in claimed state",
            [{"task_id": task_id, "expected": "claimed", "actual": ts.status if ts else "pending"}],
        )

    if project_root:
        _guard_done_branch(
                project_root,
                task_id=task_id,
                orchd_dir=store.orchd_dir,
                agent_id=agent_id,
                degraded=degraded_guards,
            )
        # 落地台账预检（task-engine-defect-fix-unified-u9）：先于 verify 与自动提交，
        _guard_landing_precheck(project_root, task_id, degraded_guards)
        _guard_design_done_gate(store, task_def, tasks, project_root, degraded_guards)
        # 发布面体检（design §8.5）：触达发布面的收口卡在 done 前只体检本卡，
        # 全仓一致性留给发布流程。
        if _is_release_surface(files_to_edit):
            _guard_design_release_scan(
                project_root, task_def,
                tasks, degraded_guards)
        _guard_host_parity_first(project_root, files_to_edit)
        _guard_hook_runtime_preflight(project_root, degraded_guards)

    return task_def, files_to_edit, degraded_guards


def _guard_hook_runtime_preflight(
    project_root: Path, degraded_guards: list[dict[str, Any]],
) -> None:
    """done 期 hook 运行时预检（task-exec-capability-preflight，R6 环境面）。

    claim 侧已 fail-closed（E007 / ``ORCHD_ALLOW_HOOK_DEGRADED=1`` 放行留痕），但
    「claim 后 sh 消失」（design §7 实测形态：msys 0xC0000022）或 degraded 放行后，
    done 的自动提交会在 pre-commit 静默 fail-open 下落盘——git 跳过不可执行的
    hook，E020 越界校验等于未启用却无任何显式信号。本守卫在 done 前把该状态
    显式化：stderr 留痕 + ``degraded_guards`` 挂载（随响应透出），**不阻断**——
    阻断属 claim 侧 E007 职责，done 期中断只会把任务卡在收尾。
    """
    from orchd.gitops import (
        GUARD_STATUS_FAILED,
        GUARD_STATUS_NOT_APPLICABLE,
        record_degraded_guard,
    )
    from orchd.gitops.hook.runtime import _log_hook_skip, hook_runtime_preflight
    from orchd.nogit import git_available

    payload = hook_runtime_preflight(project_root)
    if payload is None:
        return
    _log_hook_skip("done_preflight_degraded", payload)
    # 统一走 ``record_degraded_guard``：降级条目必须带 status/code/severity/reason
    # （done 响应契约：``degraded_guards[*]["status"]`` 恒存在）。非 git 项目里
    # hook 本就不存在 → not_applicable；git 项目里运行时不可用才是校验故障。
    entry = record_degraded_guard(
        degraded_guards,
        guard_name="hook_runtime",
        status=(
            GUARD_STATUS_FAILED
            if project_root is not None and git_available(Path(project_root))
            else GUARD_STATUS_NOT_APPLICABLE
        ),
        reason=payload.get("hint") or "hook 运行时预检未通过",
        error=payload.get("error") or None,
        context={SOURCE_FIELD: payload.get(SOURCE_FIELD, "")},
        hint=payload.get("hint") or None,
    )
    entry[SOURCE_FIELD] = payload.get(SOURCE_FIELD, "")
    return entry


def _guard_design_done_gate(
    store: Store,
    task_def: dict[str, Any],
    tasks: list[dict[str, Any]],
    project_root: Path | None,
    degraded_guards: list[dict[str, Any]],
) -> None:
    """done 期设计绑定门禁（design §8.4）：refs 哈希未变，否则要求 ``design sync``。

    设计正文改动（``design revise``）会让已 link 的实现卡进入 stale；done 前必须
    先 revise → check → approve → sync 刷新 refs 后再收尾，否则 E047 阻断。
    """
    from orchd.design import check as design_check
    from orchd.design.policy import PolicyError, load_policy

    orchd_dir = Path(store.orchd_dir)
    try:
        policy = load_policy(orchd_dir)
    except PolicyError:
        # 策略非法属通道 B 结构错误（E056）：由 design check --host 处置，done 不阻断。
        return
    # 迁移灰度不变：无 kind=design 卡时不启用绑定；启用后 L2/L3 无 refs 一律阻断，
    # 不得因「未声明 design_refs」静默放行（AC1 漏网链）。
    if not design_check.binding_active(tasks):
        return
    level = design_check.gate_level(policy, "done")
    if level == "off":
        return
    root = Path(project_root) if project_root else orchd_dir.parent
    if task_def.get(KIND_FIELD) == "design":
        # §8.4 设计卡路径：设计卡交付的是设计文档本身，done 校验文档自洽
        # （meta/card map/哈希），**不要求 design_refs**——schema 明确禁止
        # 设计卡携带 refs（design_ref_invalid），而批准（design approve）是
        # done 交接后独立 reviewer 的动作（rules/design.md）。
        design_id = task_def.get(DESIGN_ID_FIELD)
        documents = design_check.design_documents(root, tasks, policy)
        text = documents.get(design_id) if isinstance(design_id, str) else None
        if text is None:
            issues = [design_check.Issue(
                "design_doc_missing", DESIGN_ID_FIELD,
                f"设计卡缺少已落盘的设计文档：{design_id}")]
        else:
            issues = list(design_check.check_document(
                text,
                design_id=str(design_id),
                policy=policy,
                require_card_map=True,
                files_to_edit=task_def.get(FILES_TO_EDIT_FIELD) or [],
                declared_tier=task_def.get(DESIGN_TIER_FIELD),
                exception=task_def.get(DESIGN_EXCEPTION_FIELD),
            ).issues)
        if not issues:
            return
        if level == "warn":
            degraded_guards.append(_degraded_entry(
                "design_done",
                task_id=task_def.get(ID_FIELD),
                issues=[issue.as_dict() for issue in issues],
                hint="设计卡文档校验未过：先 design check → 修订文档再收尾"
                     "（enforce=warn 本次仅告警）",
            ))
            return
        # 配置/结构类标签（design_meta_invalid=E057、design_path_invalid=E058）
        # 默认不进 GATE_LABELS；设计卡 done 的语义是「design check 归零」，
        # exit_code=2 同样必须阻断，否则缺 meta/坏路径会静默通过（AC1 漏网链）。
        design_check.raise_gate_issues(issues, include_config=True)
        return
    tier = design_check.effective_tier_of(task_def, policy)
    if tier in ("L2", "L3") and not (task_def.get(DESIGN_REFS_FIELD) or []):
        issue = design_check.Issue(
            "design_card_missing", DESIGN_REFS_FIELD,
            f"{tier} 实现卡缺少 design_refs（done §8.4）")
        if level == "warn":
            degraded_guards.append(_degraded_entry(
                "design_done",
                task_id=task_def.get(ID_FIELD),
                issues=[issue.as_dict()],
                hint="L2/L3 卡缺 design_refs：先 design link 再收尾"
                     "（enforce=warn 本次仅告警）",
            ))
        else:
            design_check.raise_gate_issues([issue])
    root = Path(project_root) if project_root else orchd_dir.parent
    issues = design_check.gate_done(
        task_def, design_check.design_documents(root, tasks, policy))
    if not issues:
        return
    if level == "warn":
        degraded_guards.append(_degraded_entry(
            "design_done",
            task_id=task_def.get(ID_FIELD),
            issues=[issue.as_dict() for issue in issues],
            hint="设计正文已变更（stale）：先 design revise → check → approve → "
                 "sync 刷新 refs（enforce=warn 本次仅告警）",
        ))
        return
    design_check.raise_gate_issues(issues)


def _guard_host_parity_first(project_root: Path, files_to_edit: list[str]) -> None:
    """host-parity-first 门禁（设计 §4.6，I5+I6）：触及分发能力面的卡，done 前必须
    同时满足①静态闭包完整②该能力的五维宿主等价用例已登记（与 CLI 同源判据）。
    """
    from orchd.package_closure import closure_gaps, host_parity_gaps

    parity_gaps = host_parity_gaps(project_root, files_to_edit)
    if not parity_gaps:
        return
    # 明细随响应返回：一次调用给全量缺口（I3：不因首个缺口截断），另附闭包前三项。
    detail = list(parity_gaps) + closure_gaps(project_root)[:3]
    raise OrchdError(
        ErrorCode.E043, f"package_closure_incomplete: {parity_gaps[0]['detail']}", detail
    )

def _integrity_preflight(
    task_def: dict[str, Any],
    task_id: str,
    project_root: Path | None,
    files_to_edit: list[str],
    commit_files: list[str],
    degraded_guards: list[dict[str, Any]],
) -> None:
    """S-A2 preflight：提交前在「分支 diff ∪ 待提交改动」等价视图上跑三个内容门禁。

    task-engine-defect-fix-unified-u4：把副作用（自动提交）与校验解耦——内容门禁
    全部在提交之前判定，任一失败时任务分支不留下新提交（先判后提交）。判定所需
    信息不足（非 git / 不可判定）时保持各门禁既有降级/留痕语义，不扩大阻断面。
    """
    if not project_root:
        return
    # 生成产物声明门禁（task-docsgen-gate）：真源改动 ⇒ 临时重生成比对，产物变化
    _guard_docs_declarations(
        project_root,
        task_def,
        task_id,
        files_to_edit,
        degraded_guards,
    )
    from orchd.worktree.diagnosis import pending_change_paths

    pending = pending_change_paths(project_root)
    tracked_changed = set(pending.get("tracked") or ())
    untracked = set(pending.get("untracked") or ())
    from orchd.pool import _is_path_covered

    declared_untracked = {
        f for f in untracked if any(_is_path_covered(d, f) for d in files_to_edit)
    }
    # 声明完整性：未提交 / 未跟踪的声明文件按「已变更」等价补齐，避免 AC2 的
    _guard_declared_diff(
        project_root,
        task_id,
        files_to_edit,
        degraded_guards,
        extra_changed=tracked_changed | declared_untracked,
    )
    # 零残留：本次自动提交范围内的待提交改动即将入库，不算残留。
    _guard_zero_residual(
        project_root,
        task_id,
        files_to_edit,
        degraded_guards,
        pending_commit=commit_files,
    )
    # 越界：未跟踪文件只并入「已声明」路径（非声明 untracked 多为运行辅助产物，
    _guard_out_of_scope(
        project_root,
        task_def,
        task_id,
        degraded_guards,
        extra_changed=tracked_changed | declared_untracked,
    )

def _head_commit_sha(project_root: Path | None) -> str | None:
    """直读当前 HEAD 的提交 SHA（best-effort，非 git / 失败返回 None）。

    task-engine-defect-fix-unified-u4：不复用 gitops 的探测缓存——postflight 紧接
    自动提交之后执行，缓存键（目录 + HEAD 快照）在秒级粒度下可能仍是提交前的值。
    """
    if not project_root:
        return None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(project_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return None
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _window_changed_paths(
    project_root: Path | None, start_sha: str | None,
) -> list[str] | None:
    """本次 done 提交窗口（``start_sha..HEAD``）的真实改动路径。

    三态：正常返回 ``list[str]``（空列表 = 真的无改动）；``start_sha`` 缺失、git
    不可用或命令非零退出 → ``None``（不可判定）。调用方必须按 fail-closed 处理
    ``None``（退化为声明集 + degraded 留痕），不得把「探测失败」当成「无越界」。

    ``-z`` 口径：路径逐字节 NUL 分隔、不做引号转义。默认 ``core.quotepath`` 下
    非 ASCII 路径会被 C 引号八进制转义（``"design/\\345..."``），行式解析随后与
    声明逐字比对失败 → 误判越界（task-design-doc-historical-prune 实证 E010）；
    与仓库其余 ``--name-only`` 调用点（gitops/commit、gitops/query/workspace、
    worktree/diagnosis 等）保持同一口径。
    """
    if not project_root or not start_sha:
        return None
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "-z", f"{start_sha}..HEAD"],
            cwd=str(project_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return None
    if proc.returncode != 0:
        return None
    return [item for item in proc.stdout.split("\0") if item.strip()]


def _postflight_failure_details(
    exc: OrchdError,
    project_root: Path | None,
    commit_result: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """postflight 失败时把「提交是否已落盘」并入 details（响应与分支事实一致）。"""
    base = dict(exc.details[0]) if exc.details else {}
    performed = bool(commit_result and commit_result.get("performed"))
    base["commit_landed"] = performed
    base["commit_sha"] = _head_commit_sha(project_root) if performed else None
    return [base]

def _adopt_engine_generated(
    store: Store,
    task_def: dict[str, Any],
    task_id: str,
    project_root: Path | None,
    degraded_guards: list[dict[str, Any]],
) -> dict[str, Any]:
    """done 期补登引擎自生成面并把新增项持久化回 master（AC3 字面达成）。

    缺陷：done 自己写的 changelog 片段 / generated 产物不在 claim 预登写集里，按预登
    声明构造提交集时，片段要么不随本次提交入库，要么被 E020 out-of-scope 拦下。
    本函数复用 L2 派生层只纳入**引擎自生成面**：本任务片段 → ``exempt_files``、
    generated 面 → ``surface_refresh``；``files_to_edit`` / ``allow-shared-write``
    的未声明路径永不纳入（真越界写仍由 E020/E010 阻断，判据与错误码不变）。
    先改内存 ``task_def``（提交集与 preflight/postflight 立即生效），再经受管原子写
    落回 ``.orchd/_master.json``（否则下次 claim 读回旧声明、补登丢失）；写回点落在
    任务工作树内（flat 布局）时只留痕不落盘，避免 master 自身进任务分支 diff。

    Returns:
        ``{"exempt_files", "surface_refresh", "persisted_path"}``；无缺口时为空。
    """
    report: dict[str, Any] = {
        EXEMPT_FILES_FIELD: [], SURFACE_REFRESH_FIELD: [], "persisted_path": None,
    }
    if not project_root:
        return report
    try:
        from orchd import declare as _declare
        from orchd import surfaces as _surfaces

        specs = _surfaces.load_surfaces(project_root)
        plan = _declare.derive_plan(task_def, project_root, specs=specs)
        entries = _declare.engine_generated_entries(plan, specs)
    except Exception as exc:  # noqa: BLE001 - 派生失败不得阻断 done（判据不变）
        degraded_guards.append(_degraded_entry(
            "engine_generated_adopt",
            status="failed",
            reason="derive_failed",
            detail=f"{type(exc).__name__}: {exc}"[:300],
            hint="done 期引擎自生成面补登未生效；提交与越界判定按既有声明执行"
                 "（未静默放宽 E020/E010）",
        ))
        return report
    if not (entries[EXEMPT_FILES_FIELD] or entries[SURFACE_REFRESH_FIELD]
            or entries.get(FILES_TO_EDIT_FIELD)):
        return report
    added = _declare.apply_engine_generated(task_def, entries)
    if not (added[EXEMPT_FILES_FIELD] or added[SURFACE_REFRESH_FIELD]
            or added.get(FILES_TO_EDIT_FIELD)):
        return report
    report[EXEMPT_FILES_FIELD] = list(added[EXEMPT_FILES_FIELD])
    report[SURFACE_REFRESH_FIELD] = list(added[SURFACE_REFRESH_FIELD])
    report[FILES_TO_EDIT_FIELD] = list(added.get(FILES_TO_EDIT_FIELD) or [])
    report["persisted_path"] = _persist_engine_generated(
        store, project_root, task_id, entries, added, degraded_guards,
    )
    return report

def _persist_engine_generated(
    store: Store,
    project_root: Path | None,
    task_id: str,
    entries: Mapping[str, Sequence[Any]],
    added: Mapping[str, Sequence[str]],
    degraded_guards: list[dict[str, Any]],
) -> str | None:
    """把补登项写回 ``.orchd/_master.json``（受管原子写；失败降级留痕不阻断）。

    写回走 :func:`orchd.ledger._write_text_atomic`（与 amend 落盘同一硬化序），不在
    此处裸写文件；master 路径经 ``worktree.resolve_master_path_from_dir`` 解析（与
    CLI 读路径同源）。读不到 / 任务不在册 / 写失败 → 返回 None 并留痕，不伪装成功。
    """
    import json as _json

    from orchd.ledger import _write_text_atomic, read_text_or_error
    from orchd.worktree import resolve_master_path_from_dir

    def _degraded(reason: str, detail: str) -> None:
        degraded_guards.append(_degraded_entry(
            "engine_generated_adopt",
            status="failed",
            reason=reason,
            detail=detail[:300],
            hint="补登仅存于本次 done 内存（master 未更新），下次 claim 会读回旧声明",
        ))

    if not project_root:
        return None
    try:
        master_path = resolve_master_path_from_dir(store.orchd_dir)
        # 写回点在任务工作树内（flat：master 是 tracked 文件）⇒ 不落盘：否则 done 提交
        try:
            Path(master_path).resolve().relative_to(Path(project_root).resolve())
        except (ValueError, OSError):
            pass
        else:
            _degraded("master_in_task_worktree", str(master_path))
            return None
        text, read_error = read_text_or_error(master_path)
        if read_error:
            _degraded("master_unreadable", f"{master_path}: {read_error}")
            return None
        payload = _json.loads(text)
        tasks = payload.get("tasks") if isinstance(payload, dict) else None
        if not isinstance(tasks, list):
            _degraded("master_tasks_missing", str(master_path))
            return None
    except Exception as exc:  # noqa: BLE001 - 落盘失败不改变 done 判据
        _degraded("master_unreadable", f"{type(exc).__name__}: {exc}")
        return None
    target = next(
        (t for t in tasks if isinstance(t, dict) and t.get(ID_FIELD) == task_id),
        None,
    )
    if target is None:
        _degraded("task_not_in_master", str(task_id))
        return None

    # 只追加本次派生出的引擎自生成面；master 里既有声明与其它字段保持原样
    changed = False
    if added.get(EXEMPT_FILES_FIELD):
        existing = [str(i) for i in (target.get(EXEMPT_FILES_FIELD) or []) if i]
        merged = list(dict.fromkeys(
            existing + [str(i) for i in added[EXEMPT_FILES_FIELD]]))
        if merged != existing:
            target[EXEMPT_FILES_FIELD] = merged
            changed = True
    if added.get(SURFACE_REFRESH_FIELD):
        wanted = {
            str(item.get("surface")): item
            for item in (entries.get(SURFACE_REFRESH_FIELD) or [])
            if isinstance(item, Mapping) and item.get("surface")
        }
        refresh = [i for i in (target.get(SURFACE_REFRESH_FIELD) or []) if isinstance(i, dict)]
        have = {str(item.get("surface")) for item in refresh}
        refresh_added = False
        for name in added[SURFACE_REFRESH_FIELD]:
            item = wanted.get(str(name))
            if item is None or str(name) in have:
                continue
            refresh.append({str(k): str(v) for k, v in item.items()})
            have.add(str(name))
            refresh_added = True
        if refresh_added:
            target[SURFACE_REFRESH_FIELD] = refresh
            changed = True
    if added.get(FILES_TO_EDIT_FIELD):
        existing_files = [str(i) for i in (target.get(FILES_TO_EDIT_FIELD) or []) if i]
        merged_files = list(dict.fromkeys(
            existing_files + [str(i) for i in added[FILES_TO_EDIT_FIELD]]))
        if merged_files != existing_files:
            target[FILES_TO_EDIT_FIELD] = merged_files
            changed = True
    if not changed:
        return None

    out = _json.dumps(payload, ensure_ascii=False, indent=2)
    if text.endswith("\n"):
        out += "\n"
    try:
        _write_text_atomic(master_path, out)
    except Exception as exc:  # noqa: BLE001
        _degraded("master_write_failed", f"{type(exc).__name__}: {exc}")
        return None
    return str(master_path)

def _snapshot_blocked_declared(
    project_root: Path | None, task_def: dict[str, Any], files_to_edit: list[str],
) -> list[str]:
    """任务写集中命中快照/serial/证据面禁写路径的声明（未落地者才阻断）。

    判据与 ``guards.snapshot_blocked_declared`` 同源：``files_to_edit`` 内且已由
    本任务受管 commit 落地的 serial 面不再报 E010，消除「E020 放行提交、E010 拒绝
    done」的互斥（serial 面仍只在 merge 点单写，写权限不放松）。

    允许面 = files_to_edit ∪ surface_refresh；exempt_files 不免面（快照/serial 面
    照拦），其语义只是「测试等连带文件不受 E020 越界限制」——exempt_files 没有
    register 面准入 / amend 申报矩阵把关，命中快照面即为越权，历史落地也不放行。
    """
    fte = [str(path) for path in files_to_edit if isinstance(path, str)]
    exempt = [
        str(path) for path in (task_def.get(EXEMPT_FILES_FIELD) or [])
        if isinstance(path, str)
    ]
    if not project_root:
        return []
    from orchd.surfaces import is_snapshot_blocked, snapshot_blocked_paths

    # docs done 产物豁免（task-docs-engine-managed-landing）：复用 guards 的同一
    # 归一封装（单一真源，不在本模块再造一份导入面）。
    from orchd.onboard.lifecycle.guards import _docs_done_managed_paths

    _docs_done = _docs_done_managed_paths()
    blocked = snapshot_blocked_paths(project_root)
    exempt_hits = sorted({
        path for path in exempt
        if is_snapshot_blocked(path, blocked)
        and path.replace("\\", "/").casefold() not in _docs_done
    })
    fte_hits = sorted({
        path for path in fte
        if is_snapshot_blocked(path, blocked)
        and path.replace("\\", "/").casefold() not in _docs_done
    })
    unlanded = (
        snapshot_blocked_declared(
            project_root, task_def, str(task_def.get(ID_FIELD) or ""), fte_hits,
            include_exempt=False,
        )
        if fte_hits else []
    )
    return sorted(set(unlanded) | set(exempt_hits))

def _done_commit_files(
    task_def: dict[str, Any],
    files_to_edit: list[str],
    project_root: Path | None,
) -> tuple[list[str], tuple[str, ...]]:
    """done 的自动提交清单（``commit_files``）＋本次并入的增量清单。

    清单 = 调用方传入的 files_to_edit ∪ exempt_files（剔除快照/serial 面）∪
    surface_refresh[].path ∪ **本任务已落盘的增量文件**（``task_delta_files``：增量面被
    ``engine_managed_writes`` 以目录前缀放行，可写且不要求声明，若不进提交就只剩
    worktree 未跟踪态，merge 读主树增量目录时必然看不到 ⇒ 静默蒸发）。
    清单扩展不改变门禁：declared_diff / zero_residual / out_of_scope 仍以声明的
    files_to_edit 为准。

    Returns:
        ``(commit_files, delta_files)``；``delta_files`` 供 done 响应透出审计。
    """
    from orchd.surfaces import (
        filter_engine_managed_artifacts, is_snapshot_blocked,
        snapshot_blocked_paths, task_delta_files, task_engine_writes,
    )

    _blocked = snapshot_blocked_paths(project_root) if project_root else None
    exempt_commit = [
        p for p in task_def.get(EXEMPT_FILES_FIELD, [])
        if not (isinstance(p, str) and _blocked is not None
                and is_snapshot_blocked(p, _blocked))
    ]
    commit_files = list(dict.fromkeys([
        *files_to_edit,
        *exempt_commit,
        *[
            str(item.get("path"))
            for item in (task_def.get(SURFACE_REFRESH_FIELD) or [])
            if isinstance(item, dict) and item.get("path")
        ],
    ]))
    if not project_root:
        return commit_files, ()
    # 引擎物化主产物（deps.json / census 基线等）不由 agent 提交；增量目录保留。
    # 写集单一真源 = surfaces.engine_managed_writes（与 pre-commit / 越界守卫同源）。
    commit_files = filter_engine_managed_artifacts(commit_files, project_root)
    delta_files = task_delta_files(project_root, str(task_def.get(ID_FIELD) or ""))
    # task-gate-delta-selfconsistent：提交清单与 hook 允许面同源（task_engine_writes
    # = 本任务精确增量 ∪ docs done 产物）；delta_files 仅保留纯增量，供响应审计。
    engine_writes = task_engine_writes(
        project_root, str(task_def.get(ID_FIELD) or ""))
    if engine_writes:
        commit_files = list(dict.fromkeys([*commit_files, *engine_writes]))
    return commit_files, delta_files


def _commit_and_verify_integrity(
    store: Store,
    task_def: dict[str, Any],
    task_id: str,
    agent_id: str,
    project_root: Path | None,
    files_to_edit: list[str],
    changes_description: str,
    degraded_guards: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """S-A2 阶段 4：锁外自动提交 + 4 个完整性门禁（均 fail-closed）编排器。

    自动提交范围 = 合并后的文件清单 files_to_edit ∪ exempt_files（本函数的 commit_files），
    失败/跳过不影响状态机；扩展仅限提交范围，declared_diff / zero_residual / out_of_scope
    仍以声明的 files_to_edit 为准。随后按序执行三个独立门禁函数（声明 diff / 零残留 /
    越界）+ L1 干净校验。每个门禁跑不起来时 fail-closed 阻断并留痕。对外仅返回
    commit_result（与重构前一致）。
    """
    # task-hook-e039-preflight AC1：done 前置比对 hook 模板哈希（best-effort，
    # owner-aware 重烘焙；失败不阻断 done 主流程）。
    if project_root:
        try:
            from orchd.gitops.hook.install import ensure_hook_current

            ensure_hook_current(
                Path(project_root), task_id, list(files_to_edit),
                list(task_def.get(EXEMPT_FILES_FIELD) or []),
            )
        except Exception:  # noqa: BLE001 - 前置增强项不阻断
            pass
    commit_message = changes_description or task_def.get(
        NAME_FIELD, f"orchd: done {task_id}"
    )

    # task-declare-derive（L2 / AC3）：done 期引擎自生成面（本任务 changelog 片段 /
    _adopt_engine_generated(
        store, task_def, task_id, project_root, degraded_guards,
    )
    # 提交范围 = files_to_edit ∪ exempt_files（task-done-exempt-files-commit）；
    # 声明快照/serial/证据面禁写路径 → 结构化失败且不计入提交范围（名单同源）。
    blocked_declared = _snapshot_blocked_declared(project_root, task_def, files_to_edit)
    if blocked_declared:
        raise OrchdError(
            ErrorCode.E010,
            "file_conflict: 任务写集声明了任务分支禁写路径（快照/串行/证据面）",
            [{
                "task_id": task_id,
                "semantic_label": "snapshot_path_blocked",
                "blocked_paths": blocked_declared,
                "hint": (
                    "快照面只在 merge 点 materialize 单写：请改写为增量 "
                    "（.orchd/shared/deps.d/<task>.json / .orchd/shared/census.d/"
                    "<task>.json），serial 面用 depends_on 串行，或走 surface_refresh "
                    "声明刷新；证据文件只允许 release 点写"
                ),
            }],
        )
    # task-surface-refresh-channel：commit 范围再追加 generated 面受控刷新路径。
    # 允许面 = files_to_edit ∪ surface_refresh；exempt_files 不免面（快照/serial
    # 面照拦），其语义只是「测试等连带文件不受 E020 越界限制」——故提交范围同样
    # 剔除 exempt 中命中快照面的路径（与 hook ALLOWED / merge-continue declared 同源）。
    commit_files, delta_committed = _done_commit_files(
        task_def, files_to_edit, project_root,
    )
    # task-engine-defect-fix-unified-u4：先判后提交。内容门禁（声明完整性 / 零残留 /
    _integrity_preflight(
        task_def,
        task_id,
        project_root,
        files_to_edit,
        commit_files,
        degraded_guards,
    )
    # 本次 done 窗口起点（自动提交前 HEAD）：postflight 用它取真实改动集，
    # 而非声明写集（后者含历史落地面，会把旧改动误判成新越界）。
    window_start = _head_commit_sha(project_root)
    commit_result = _done_auto_commit(project_root, commit_files, commit_message, task_id)
    if commit_result is not None and delta_committed:
        # 响应既有条件键 ``commit`` 内透出实际并入的增量（可审计，不新增顶层键）。
        commit_result["delta_committed"] = list(delta_committed)

    # task-commit-timeout-failure-surface AC4：自动提交硬失败（commit_timeout /
    try:
        _guard_declared_diff(project_root, task_id, files_to_edit, degraded_guards)
        _guard_zero_residual(project_root, task_id, files_to_edit, degraded_guards)
        # postflight 传本次 done 窗口的真实改动集：已落地放行、窗口新越界照拦。
        window = _window_changed_paths(project_root, window_start)
        window_unknown = window is None
        if window_unknown:
            # 布局口径（本来就不是 git 仓库 / 无 git）：窗口由声明集承担，不属于
            # 「git 探测失败」，不上报降级；真正的 git 故障才留痕（fail-closed）。
            from orchd.gitops.query.probe import _probe_git_repo_ready

            layout_mode = (
                project_root is None
                or (_probe_git_repo_ready(Path(project_root)) or {}).get("reason")
                == "not_a_git_repo"
            )
            if not layout_mode:
                # 探测失败不可当作「无越界」：退化到声明集并关闭历史落地面放行
                # （多拦不少拦，fail-closed），同时写 degraded 留痕。
                degraded_guards.append(_degraded_entry(
                    "design_window_probe",
                    task_id=task_id,
                    hint="done 窗口探测失败（git 不可用 / 起点缺失 / 命令失败）："
                         "已退化为声明集 commit_files 且关闭历史落地面放行，"
                         "越界判定可能多拦但不会漏拦",
                ))
            window = list(commit_files)
        _guard_out_of_scope(
            project_root, task_def, task_id, degraded_guards,
            extra_changed=window, window_unknown=window_unknown)

        if project_root:
            _guard_clean_workspace(
                project_root,
                command="done",
                orchd_dir=store.orchd_dir,
                agent_id=agent_id,
                degraded=degraded_guards,
            )
    except OrchdError as exc:
        hard_failed = bool(
            commit_result
            and commit_result.get("reason") in ("commit_timeout", "commit_failed")
        )
        if hard_failed and exc.code is ErrorCode.E017:
            assert commit_result is not None
            base_detail = dict(exc.details[0]) if exc.details else {}
            base_detail.update({
                "auto_commit_reason": commit_result.get("reason"),
                "auto_commit_message": commit_result.get("message"),
                "auto_commit_timeout_seconds": commit_result.get("timeout_seconds"),
                "commit_landed": bool(commit_result.get("performed")),
                "commit_sha": None,
                "hint": (
                    "自动提交失败（"
                    + str(commit_result.get("reason"))
                    + "），工作区改动未落盘；请检查 git 提交错误后重试 done"
                ),
            })
            raise OrchdError(ErrorCode.E017, exc.message, [base_detail])
        # task-engine-defect-fix-unified-u4 AC3：postflight 失败时显式披露提交事实，
        raise OrchdError(
            exc.code,
            exc.message,
            _postflight_failure_details(exc, project_root, commit_result),
        )

    return commit_result

def _done_auto_commit(
    project_root: Path | None,
    files_to_edit: list[str],
    commit_message: str,
    task_id: str | None = None,
) -> dict[str, Any] | None:
    """锁外 best-effort 自动提交（verify 通过后、写 DONE 事件前）。

    提交范围 = 调用方传入的文件清单：done 侧由 :func:`_commit_and_verify_integrity`
    合并 files_to_edit ∪ exempt_files 后传入（本形参名沿用 files_to_edit，但不等于任务
    声明集合）。失败/跳过不影响状态机；扩展仅限提交范围，declared_diff / zero_residual /
    out_of_scope 仍以 files_to_edit 为准（越界 E020）。

    A0b / 单目录无 git（task-nogit-single-dir-pivot）：「提交」= 推进主目录
    committed 快照（:func:`orchd.nogit.take_snapshot`），不经 git commit；
    返回结构与 ``ensure_committed`` 兼容。判据为主目录基线快照存在（claim 已建立）。
    """
    if not project_root:
        return None
    if task_id:
        from orchd.nogit import git_available as _git_avail, take_snapshot

        if not _git_avail(Path(project_root)):
            info = take_snapshot(Path(project_root), task_id, "committed")
            return {
                "performed": True,
                "reason": "committed",
                "message": "nogit: committed snapshot advanced",
                "files": info["files"],
            }
    if not files_to_edit:
        return None
    return ensure_committed(project_root, files_to_edit, commit_message)
