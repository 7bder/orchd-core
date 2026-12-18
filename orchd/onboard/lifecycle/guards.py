"""Orchd 任务生命周期管理 - lifecycle/guards 域。

迁移自 orchd/onboard.py（task-split-onboard-lifecycle-guards）：
  - _guard_cross_worktree_dirty: 跨 worktree 脏写检测（S-A2 阶段 2，fail-closed）
  - _guard_declared_diff: 声明文件必须进入任务分支 diff（红线 #13 硬门禁）
  - _guard_zero_residual: 提交零残留门禁（task-engine-done-integrity-gate）
  - _guard_out_of_scope: 越界改动检测（红线 #3 引擎兜底，task-concurrency-hardening）

每个门禁含嵌套 guard 函数（_dirty_overlap_guard / _declared_diff_guard /
_residual_guard / _out_of_scope_guard），随外层一并迁移。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchd.contracts.events import (
    EVENT_AMEND,
)
from orchd.errors import ErrorCode, NotApplicableError, OrchdError
from orchd.gitops import (
    GUARD_FAIL_CLOSED,
    branch_exists,
    check_workspace_state,
    get_default_branch as _get_default_branch,
    is_task_worktree,
    list_tracked_changes,
    main_worktree_root,
    run_guard,
)
from orchd.contracts.responses import (
    COMMAND_KEY,
    ERROR_KEY,
    HINT_KEY,
    STATUS_KEY,
    TASK_ID_KEY,
)
from orchd.contracts.task_schema import (
    EXEMPT_FILES_FIELD,
    FILES_TO_EDIT_FIELD,
    KIND_FIELD,
    SURFACE_REFRESH_FIELD,
)

def _guard_cross_worktree_dirty(
    project_root: Path | None,
    files_to_edit: list[str],
    task_id: str,
    degraded_guards: list[dict[str, Any]],
) -> None:
    """S-A2 阶段 2（fail-closed 门禁）：跨 worktree 脏写检测。

    task-engine-done-integrity-gate：active 任务的声明文件不应出现在主工作树未提交
    改动中（防止测试/实现写在 main 而任务分支漏提交）。跑不起来时放行 = 主工作树
    脏写漏检；done 可安全重试，故选择阻断并留痕。
    """
    if not project_root:
        return

    def _dirty_overlap_guard() -> list[str]:
        if not is_task_worktree(project_root):
            raise NotApplicableError(
                "非独立任务 worktree（flat 单工作树 / 容器降级模式）："
                "跨 worktree 脏写检测不适用（无独立主工作树可比对）"
            )
        from orchd.worktree import main_worktree_dirty_overlap

        return main_worktree_dirty_overlap(project_root, files_to_edit)

    overlap = run_guard(
        _dirty_overlap_guard,
        guard_name="main_worktree_dirty_overlap",
        on_error=GUARD_FAIL_CLOSED,
        fallback=[],
        context={TASK_ID_KEY: task_id, COMMAND_KEY: "done"},
        hint="检测未生效，已 fail-closed 阻断 done；确认 git 环境后重试 done",
        degraded=degraded_guards,
    ) or []
    if overlap:
        raise OrchdError(
            ErrorCode.E017,
            "dirty_workspace: 主工作树存在与当前任务 files_to_edit 重叠的未提交改动",
            [{
                TASK_ID_KEY: task_id,
                "overlap_files": overlap,
                FILES_TO_EDIT_FIELD: files_to_edit,
                HINT_KEY: (
                    "这些文件应在任务 worktree 内修改并由 done 提交；"
                    "请先提交/还原主工作树改动后重试"
                ),
            }],
        )

def _guard_declared_diff(
    project_root: Path | None,
    task_id: str,
    files_to_edit: list[str],
    degraded_guards: list[dict[str, Any]],
    extra_changed: set[str] | list[str] | None = None,
) -> None:
    """声明文件必须进入任务分支 diff（红线 #13 硬门禁）。

    门禁自身出故障 → fail-closed 抛 E030 留痕；声明文件缺失 → 抛 E010。
    """
    if not (project_root and files_to_edit):
        return

    def _declared_diff_guard() -> list[dict[str, str]]:
        from orchd.nogit import git_available as _git_avail

        if not _git_avail(Path(project_root)):
            # 单目录无 git：done 期不做声明完整性校验（与 flat 同口径降级留痕）；
            # 无 git 的有效门禁是 out-of-scope 与 residual。
            raise NotApplicableError(
                "单目录无 git：声明文件分支 diff 门禁不适用（本次未生效，声明完整性"
                "仅由 review 期诊断兜底，与 flat 口径一致）"
            )
        # task-flat-guard-parity：独立任务 worktree 走既有口径；flat / 降级下当前
        # 即任务分支时走等价口径；其余（main 上等）保持跳过留痕。
        from orchd.worktree import (
            diagnose_missing_branch_files,
            is_current_task_branch,
        )

        if not is_task_worktree(Path(project_root)):
            if not is_current_task_branch(Path(project_root), task_id):
                raise NotApplicableError(
                    "非任务分支工作区（main 上等）：声明文件分支 diff 门禁不适用"
                    "（本次未生效，声明完整性仅由 review 期诊断兜底）"
                )
        # task-engine-defect-fix-unified-u4：extra_changed 是「待提交改动」等价
        # 视图（preflight 用），空则不传，保持既有调用缝线零回归。
        if extra_changed:
            return diagnose_missing_branch_files(
                project_root, task_id, files_to_edit, extra_changed=extra_changed
            )
        return diagnose_missing_branch_files(project_root, task_id, files_to_edit)

    diagnosed = run_guard(
        _declared_diff_guard,
        guard_name="diagnose_missing_branch_files",
        on_error=GUARD_FAIL_CLOSED,
        fallback=[],
        context={TASK_ID_KEY: task_id, COMMAND_KEY: "done"},
        hint="声明文件 diff 校验未生效，已 fail-closed 阻断 done；确认 git 环境后重试",
        degraded=degraded_guards,
    ) or []
    if not diagnosed:
        return

    missing_names = [d["file"] for d in diagnosed]
    reason_summary = {d["file"]: d["reason"] for d in diagnosed}
    reasons = {d["reason"] for d in diagnosed}
    hints = []
    if "path_not_found" in reasons:
        # task-engine-defect-fix-unified-u2：删除态与幽灵路径的分流不再依赖
        # diagnosis 的 git status 探针标记，改由声明层 path_state 单一分类判定
        # （与 commit 层可提交性判定同源，杜绝两套磁盘存在性判定）：
        # - tracked-deleted（已被删除且仍跟踪）→ 引导「重跑 done 由引擎自动提交
        #   删除态并保持声明」——与 _guard_out_of_scope 的 D 感知口径对齐；不再
        #   引导「从声明中移除」（那会令删除变声明外改动，反向触发 out_of_scope
        #   E010，双向夹击），也不再指引被代理拒的 `git add -A`。
        # - ghost（磁盘不存在且未跟踪）→ 引导修正路径或 claimed 态撤回 ghost。
        from orchd.spec.declarations import (
            PATH_STATE_GHOST,
            PATH_STATE_TRACKED_DELETED,
            git_tracked_files,
            path_state,
        )

        tracked = git_tracked_files(project_root)
        not_found_files = sorted(
            d["file"] for d in diagnosed if d.get("reason") == "path_not_found"
        )
        deleted_files = [
            fp for fp in not_found_files
            if path_state(fp, project_root, tracked_files=tracked)
            == PATH_STATE_TRACKED_DELETED
        ]
        ghost_files = [
            fp for fp in not_found_files
            if path_state(fp, project_root, tracked_files=tracked) == PATH_STATE_GHOST
        ]
        if deleted_files:
            hints.append(
                "path_not_found(删除态): 声明文件已从磁盘删除但删除态未进入任务"
                "分支——重跑 done 由引擎自动提交删除态并保持声明（可提交性判定"
                "已把 tracked-deleted 纳入暂存）；勿从声明中移除该文件（否则删除"
                "将变声明外改动，触发 out_of_scope"
                f" E010）：{'; '.join(deleted_files)}"
            )
        if ghost_files:
            hints.append(
                "path_not_found(ghost): 文件在磁盘不存在且未被 git 跟踪——"
                "请修正 files_to_edit 路径，或在主工作树执行 amend "
                "--remove-files-to-edit 撤回该声明（claimed 态允许移除 ghost）："
                f"{'; '.join(ghost_files)}"
            )
    if "gitignored" in reasons:
        ignored = [
            f"{d['file']} ({d['detail']})"
            for d in diagnosed if d["reason"] == "gitignored"
        ]
        hints.append(
            f"gitignored: 文件被 .gitignore 忽略 — {'; '.join(ignored)}。"
            "请调整 ignore 规则或从 files_to_edit 移除"
        )
    if "not_committed" in reasons:
        hints.append(
            "not_committed: 文件已修改但未进入任务分支 diff——请在任务 worktree "
            "内保存改动后重跑 done（引擎自动提交声明范围，无需手工 git add）"
        )
    raise OrchdError(
        ErrorCode.E010,
        "file_conflict: 声明文件未进入任务分支 diff",
        [{
            TASK_ID_KEY: task_id,
            "missing_declared_files": missing_names,
            "reasons": reason_summary,
            FILES_TO_EDIT_FIELD: files_to_edit,
            HINT_KEY: " | ".join(hints),
        }],
    )

def _guard_zero_residual(
    project_root: Path | None,
    task_id: str,
    files_to_edit: list[str],
    degraded_guards: list[dict[str, Any]],
    pending_commit: set[str] | list[str] | None = None,
) -> None:
    """提交零残留门禁（task-engine-done-integrity-gate）。

    git 探测故障 ≠ git 不可用，一律按三态区分：故障 → fail-closed E030；
    不适用（非 git）→ 降级留痕；残留存在 → 抛 E017。
    """
    if not (project_root and files_to_edit):
        return

    def _residual_guard() -> list[str]:
        from orchd.nogit import git_available as _git_avail, maindir_residual_paths

        if not _git_avail(Path(project_root)):
            # 单目录无 git：committed 快照之后又发生的改动必须被检出。
            from orchd.pool import _is_path_covered

            residual = maindir_residual_paths(project_root, task_id)
            return [f for f in residual if any(_is_path_covered(d, f) for d in files_to_edit)]
        st = check_workspace_state(project_root)
        if st.get("state") == "error":
            raise RuntimeError(
                f"git 探测故障: {st.get('error') or st.get('reason')}"
            )
        if not st.get("available"):
            raise NotApplicableError(
                f"git {st.get('reason') or 'unavailable'}：提交零残留校验不适用"
            )
        tracked = list_tracked_changes(project_root)
        if tracked is None:
            raise RuntimeError(
                "git status 探测失败（list_tracked_changes 返回 None）"
            )
        from orchd.pool import _is_path_covered
        return [f for f in tracked if any(_is_path_covered(d, f) for d in files_to_edit)]

    residual = run_guard(
        _residual_guard,
        guard_name="commit_zero_residual",
        on_error=GUARD_FAIL_CLOSED,
        fallback=[],
        context={TASK_ID_KEY: task_id, COMMAND_KEY: "done"},
        hint="零残留校验未生效，已 fail-closed 阻断 done；确认 git 环境后重试",
        degraded=degraded_guards,
    ) or []
    if pending_commit:
        # task-engine-defect-fix-unified-u4：preflight 判定时，本次自动提交范围内的
        # 待提交改动即将入库，不算残留（提交后 postflight 用空参获得权威结论）。
        from orchd.pool import _is_path_covered

        pending = {str(p).replace("\\", "/") for p in pending_commit if p}
        residual = [
            f for f in residual
            if not any(_is_path_covered(p, f) for p in pending)
        ]
    if not residual:
        return
    raise OrchdError(
        ErrorCode.E017,
        "dirty_workspace: files_to_edit 范围内仍有未提交跟踪改动",
        [{
            TASK_ID_KEY: task_id,
            "residual_files": residual,
            HINT_KEY: (
                "引擎自动提交未覆盖这些文件——请重跑 done（引擎会按 "
                "files_to_edit ∪ exempt_files 重新自动提交，无需手工 git add）；"
                "若文件确属本任务但未声明，先在主工作树 amend 补声明；"
                "若属误改，用 orchd restore --path 还原"
            ),
        }],
    )

def _landed_paths(project_root: Path | str, task_id: str) -> set[str] | None:
    """本任务分支相对基线已落地的改动路径（反斜杠归一 + casefold）。

    不可判定（无 git、探测故障）→ ``None``，调用方保持原判（fail-closed）。
    """
    try:
        from orchd.gitops.repo import for_project

        return {
            str(p).replace("\\", "/").casefold()
            for p in for_project(project_root).changed_paths(task_id)
        }
    except Exception:  # noqa: BLE001 - 落地事实不可判定
        return None


def snapshot_blocked_declared(
    project_root: Path | None,
    task_def: dict[str, Any],
    task_id: str,
    declared: list[str],
    *,
    include_exempt: bool = True,
) -> list[str]:
    """声明中命中快照/serial 面禁写路径、且尚未由本任务受管 commit 落地的路径。

    task-snapshot-write-guard 判据收敛：E020 提交层对允许面放行，受管 commit 落地后
    done 层若无条件拒，serial 面就永远无法完成「提交 → done」闭环（例如
    ``.orchd/shared/conventions.md``：commit 成功而 done 必 E010）。故此处只在路径
    **未落地**时报 E010；写权限不放松——真正越界仍由 E020 与 merge 点单写
    （``deps sync`` / ``docs write``）把关。

    允许面 = files_to_edit ∪ surface_refresh；exempt_files 不免面（快照/serial 面
    照拦），其语义只是「测试等连带文件不受 E020 越界限制」——exempt_files 命中
    快照面无条件阻断，历史落地不例外。

    docs done 产物豁免（task-docs-engine-managed-landing）：``docs_manifest.
    done_sync_document_paths`` 的路径由 done 链内 ``docs write --changed``（引擎
    自生成）落盘，受管身份等同 fragments/generated——不再按快照/serial 面拒绝
    声明（消除「E039 要求声明 → E010 拒绝声明」死锁）；写内容仍由 docs 门禁
    （E039 重生成比对）与 E020 声明域把关，非 docs manifest 的 serial 面
    （如 ``.orchd/SKILL.md``）照拦不变。
    """
    if not project_root:
        return []
    from orchd.surfaces import is_snapshot_blocked, snapshot_blocked_paths

    blocked = snapshot_blocked_paths(project_root)
    managed = _docs_done_managed_paths()
    hits = sorted({
        str(p) for p in declared
        if is_snapshot_blocked(p, blocked)
        and p.replace("\\", "/").casefold() not in managed
    })
    if not hits:
        return []
    exempt_hits = {
        str(p) for p in (task_def.get(EXEMPT_FILES_FIELD) or [])
        if is_snapshot_blocked(str(p), blocked)
        and p.replace("\\", "/").casefold() not in managed
    } if include_exempt else set()
    landed = _landed_paths(project_root, task_id)
    if landed is None:  # 无法判定落地事实 → 保持原判（fail-closed）
        return hits
    unlanded = [p for p in hits if p.replace("\\", "/").casefold() not in landed]
    return sorted(set(unlanded) | exempt_hits)


def _docs_done_managed_paths() -> frozenset[str]:
    """docs done 产物受管路径（小写归一）；真源不可用时空集（fail-closed 旧判据）。"""
    try:
        from orchd.docs_manifest import done_sync_document_paths
    except Exception:  # noqa: BLE001 - 降级留痕由调用方既有 degraded 通道承载
        return frozenset()
    return frozenset(p.replace("\\", "/").casefold()
                     for p in done_sync_document_paths())


def _guard_out_of_scope(
    project_root: Path | None,
    task_def: dict[str, Any],
    task_id: str,
    degraded_guards: list[dict[str, Any]],
    extra_changed: set[str] | list[str] | None = None,
    window_unknown: bool = False,
) -> None:
    """越界改动检测（红线 #3 引擎兜底，task-concurrency-hardening）。

    ``window_unknown=True`` 表示本次 done 提交窗口不可判定（git 探测失败）：此时
    不做「历史落地面放行」，snapshot/serial 面越界一律照拦——多拦不少拦、
    fail-closed；调用方须同时写 degraded 留痕。

    对任务分支相对 main 的「实际改动文件」与 files_to_edit ∪ exempt_files 显式
    比照；detected 越界 → 抛 E010。仅"环境不适用"允许降级且必须留痕，校验故障
    （git 超时 / 解析失败）fail-closed 阻断。

    task-decl-concession-autoregister：引入**越界分诊**——连带类（同名测试
    ``tests/test_<stem>.py``、``docs/*.md``，经 spec.is_concession_file 单一
    来源白名单）自动登记（写 AMEND 审计事件，复用既有事件类型与 amend 语义，
    不新增事件类型、不改 _apply_event 语义）、不阻断 done；高风险类（引擎核心
    ``orchd/`` 既有文件、约定文件、他人声明或在途文件）仍 E010 拒绝。
    """
    if not project_root:
        return
    # task-snapshot-write-guard：声明命中快照/serial/证据面禁写路径且未落地 →
    # 结构化拒绝（done 层沿用 E010 + 语义标签）；名单与 pre-commit、
    # done 自动提交同源，落地判据见 ``snapshot_blocked_declared``。
    declared = [str(p) for p in (*task_def.get(FILES_TO_EDIT_FIELD, []),
                                 *task_def.get(EXEMPT_FILES_FIELD, []))
                if isinstance(p, str)]
    blocked = snapshot_blocked_declared(project_root, task_def, task_id, declared)
    if blocked:
        raise OrchdError(ErrorCode.E010, "file_conflict: 任务写集声明了任务分支禁写路径",
                         [{TASK_ID_KEY: task_id, "semantic_label": "snapshot_path_blocked",
                           "blocked_paths": blocked,
                           HINT_KEY: "快照面只在 merge 点 materialize 单写：改写为增量 "
                           f"（.orchd/shared/deps.d/{task_id}.json / .orchd/shared/"
                           f"census.d/{task_id}.json）；serial 面用 depends_on 串行；"
                           "快照刷新走 surface_refresh 声明；证据文件只允许 release 点写"}])
    allowed: set[str] = set(task_def.get(FILES_TO_EDIT_FIELD, []))
    # 允许面 = files_to_edit ∪ surface_refresh；exempt_files 不免面（快照/serial
    # 面照拦），其语义只是「测试等连带文件不受 E020 越界限制」。
    from orchd.surfaces import (
        filter_engine_managed_artifacts,
        is_snapshot_blocked,
        snapshot_blocked_paths,
        task_engine_writes,
    )

    _blocked_names = snapshot_blocked_paths(project_root)
    _docs_done = _docs_done_managed_paths()
    allowed |= {
        str(p) for p in (task_def.get(EXEMPT_FILES_FIELD, []) or [])
        if isinstance(p, str)
        and (not is_snapshot_blocked(p, _blocked_names)
             or p.replace("\\", "/").casefold() in _docs_done)
    }
    # task-surface-refresh-channel：generated 面受控刷新路径不属于写集声明，
    # 但 done 会代任务提交它，故越界守卫须允许（申报矩阵已在 amend 期校验）。
    refresh_paths = {
        str(item.get("path"))
        for item in (task_def.get(SURFACE_REFRESH_FIELD) or [])
        if isinstance(item, dict) and item.get("path")
    }
    allowed |= refresh_paths
    # 固定资产豁免（对齐 L3 hook 的 amend 自动提交豁免）
    allowed |= {".orchd/_master.json", ".orchd/IDEAS.md"}
    # 引擎物化主产物只允许 merge 点 materialize 写；agent 主体即使声明也不放行
    # （增量目录仍可写）。写集单一真源 = engine_managed_writes。
    # surface_refresh 是**受控**例外（amend 期已校验申报矩阵）：刷新目标本就是
    # 物化主产物，一旦被剔除，放行就只能靠 snapshot 面历史豁免（D8 后 blocked
    # 不再含 generator 路径，豁免链断裂）——故按申报原值保留。
    allowed = set(filter_engine_managed_artifacts(
        allowed - refresh_paths, project_root)) | refresh_paths
    # task-gate-delta-selfconsistent：本任务精确增量（deps.d/<task>.json、
    # census.d/<task>.json）与 docs done 产物由 done 自动提交，越界守卫须同源放行；
    # 不放行 delta 目录前缀，他任务增量仍在 out_of_scope 内。
    allowed |= {str(p) for p in task_engine_writes(project_root, task_id)}
    # task-feedback-session-runtime-gate：引擎自己的 session runtime 不是任务
    # 内容。flat / no-git 布局下它落在 <store>/sessions/，若项目的 .gitignore
    # 未覆盖 .orchd/*（测试临时工程常见），会被越界守卫误判；按 store 相对
    # 路径加入豁免。container 布局 runtime 在工作树外，relative_to 失败即跳过。
    try:
        from orchd.ledger import session_runtime_dir
        _rt = session_runtime_dir(Path(project_root) / ".orchd")
        _rel = _rt.resolve().relative_to(Path(project_root).resolve()).as_posix()
        allowed.add(_rel.rstrip("/") + "/")
    except (ValueError, OSError, ImportError):
        # 工作树外 / store 不可解析：不阻断越界守卫，保持原判定。
        pass

    def _out_of_scope_guard() -> list[str]:
        state = check_workspace_state(project_root)
        state_name = state.get("state")
        if state_name == "error":
            raise RuntimeError(
                f"git 探测故障（{state.get('reason')}）：越界改动检测无法执行"
            )
        # 变更检测单一真源：经 RepositoryBackend 端口分发（git / 快照差分），D/R
        # 口径一致；无 git 不整体降级（红线 #3 不因环境退化），基线策略留在调用方。
        if state_name == "unavailable":
            from orchd.gitops.repo import SnapshotBackend
            from orchd.nogit import read_manifest, snapshot_dir

            base = read_manifest(snapshot_dir(Path(project_root), task_id, "base"))
            if base is None:
                # 无基线快照 → 无法判定（A0b 起由 claim 建立基线，届时恒非空）；
                # 显式降级留痕，不做静默放行以外的任何假设。
                raise NotApplicableError(
                    f"git {state.get('reason')} 且无基线快照：越界改动检测不适用"
                    "（基线由 claim 建立，见 A0b）"
                )
            # 单目录无 git（task-nogit-single-dir-pivot）：只比照基线快照中已存在
            # 的路径。基线中不存在的新增文件（如 --changes-file 这类运行辅助文件）
            # 在 git 模式下同属不可见（未提交即不在分支 diff 内），此处同样跳过；
            # 已知边界：改名落入声明外新路径的极端情形可能漏检（窄口径，需刻意跨
            # 范围改名；单目录下 done 期声明门禁与 flat 同口径降级）。
            changed = SnapshotBackend(project_root).changed_paths(task_id)
            actual_modified = [p for p in changed if p in base]
        else:
            from orchd.line_ctx import resolve_task_branch_for

            default = _get_default_branch(project_root)
            if not default:
                raise NotApplicableError(
                    "无默认分支（main/master）引用：越界改动检测不适用"
                )
            branch = resolve_task_branch_for(project_root, task_id)
            exists = branch_exists(project_root, branch)
            if exists is None:
                raise RuntimeError(
                    f"git 探测故障：无法确认任务分支 {branch} 是否存在"
                )
            if not exists:
                raise NotApplicableError(
                    f"任务分支 {branch} 不存在：越界改动检测不适用"
                )
            from orchd.gitops.repo import for_project

            # task-rename-declaration-deadlock-fix：重命名展开口径（删+增），
            # 与 delete-parity/E020 hook 同口径，不死锁
            actual_modified = for_project(project_root).changed_paths(
                task_id, no_renames=True)
        from orchd.pool import _is_path_covered
        allowed_list = list(allowed)
        # task-engine-defect-fix-unified-u4：preflight 的「待提交改动」并入实际改动
        # 视图（提交前分支 diff 不含它们），空则保持既有口径零回归。
        window: set[str] = set()
        if extra_changed:
            window = {
                str(p).replace("\\", "/").casefold() for p in extra_changed if p
            }
            extra = {str(p).replace("\\", "/") for p in extra_changed if p}
            actual_modified = sorted(set(actual_modified) | extra)
        out = [
            f for f in actual_modified
            if not any(_is_path_covered(a, f) for a in allowed_list)
        ]
        # task-snapshot-write-guard 收敛（与 snapshot_blocked_declared 同源）：
        # 越界守卫只拦「本次 done 提交窗口新增的越界」，不追溯历史落地面——历史快照/
        # serial 面改动已由受管 commit（E020 声明内放行）与 merge 点 materialize 双重
        # 把关；窗口内（extra_changed）路径仍照拦，写权限不放松。
        from orchd.surfaces import (
            engine_managed_writes,
            is_engine_managed_artifact,
            is_snapshot_blocked,
            snapshot_blocked_paths,
        )

        if window_unknown:
            # 窗口不可判定：不做历史落地面放行，全部 snapshot/serial 越界照拦。
            return out
        face = snapshot_blocked_paths(project_root)
        writes = engine_managed_writes(project_root)
        # 只豁免**引擎自己物化**的历史落地面改动（deps/census 主产物、docs done
        # 产物）；serial 约定面（``.orchd/SKILL.md`` 等）不在引擎写集内，历史提交
        # 同样 E010——done 是红线 #3 的兜底，不能因“提交早于本次窗口”就放过。
        return [
            f for f in out
            if not (
                is_snapshot_blocked(f, face)
                and is_engine_managed_artifact(f, writes)
                and f.replace("\\", "/").casefold() not in window
            )
        ]

    out_of_scope = run_guard(
        _out_of_scope_guard,
        guard_name="out_of_scope_changes",
        on_error=GUARD_FAIL_CLOSED,
        fallback=[],
        context={TASK_ID_KEY: task_id, COMMAND_KEY: "done"},
        hint="越界改动检测未生效，已 fail-closed 阻断 done；确认 git 环境后重试",
        degraded=degraded_guards,
    ) or []
    if not out_of_scope:
        return

    # task-decl-concession-autoregister：越界分诊——连带类自动登记放行，
    # 高风险类仍 E010 拒绝（护栏强度不下降）。
    from orchd.spec import is_concession_file

    files_to_edit = [f for f in (task_def.get(FILES_TO_EDIT_FIELD) or []) if isinstance(f, str)]
    concession: list[str] = []
    high_risk: list[str] = []
    for f in out_of_scope:
        if is_concession_file(f, files_to_edit):
            concession.append(f)
        else:
            high_risk.append(f)

    if concession:
        _auto_register_concession(project_root, task_id, concession)
    if not high_risk:
        return

    # done 前置优先级（task-v163-claim-budget-and-errors）：越界文件中若仍有
    # **未提交的已跟踪改动**，同一现场同时命中「脏工作区」(E017) 与「越界」(E010)。
    # 先报 E017——否则 agent 会被引导去 amend 补声明，而真正的阻塞是未提交/未还原
    # 的脏改动（amend 也消不掉它）。已提交的越界改动仍走下方 E010 主路径。
    dirty_high: list[str] = []
    try:
        from orchd.pool import _is_path_covered

        dirty = list_tracked_changes(project_root)
        if dirty is not None:
            dirty_high = sorted(
                f for f in high_risk
                if any(_is_path_covered(d, f) for d in dirty))
    except Exception:  # noqa: BLE001 - 探测失败不改变既有 E010 主路径
        dirty_high = []
    if dirty_high:
        raise OrchdError(
            ErrorCode.E017,
            "dirty_workspace: done 检测到越界文件仍是未提交的已跟踪改动",
            [{
                TASK_ID_KEY: task_id,
                "out_of_scope_files": dirty_high,
                "declared_files": sorted(allowed),
                HINT_KEY: (
                    "先提交或还原这些已跟踪改动（orchd restore --path <文件> / "
                    "git 提交）后重跑 done；越界声明问题在脏工作区清除后再按 E010 "
                    "引导处理"
                ),
            }],
        )

    # task-amend-guidance-mainwt：定位主工作树，生成带绝对路径的可执行 amend 命令
    try:
        main_wt = str(main_worktree_root(project_root))
        from orchd.guide import amend_mainwt_command
        patch_cmd = amend_mainwt_command(
            task_id, main_wt, files=high_risk[:3])
    except Exception:
        main_wt = "<主工作树路径>"
        patch_cmd = f'cd "{main_wt}"; python .orchd/__main__.py amend --task {task_id} --files-to-edit <file>'
    raise OrchdError(
        ErrorCode.E010,
        "file_conflict: 实现改动超出任务 files_to_edit∪exempt_files 声明范围",
        [{
            TASK_ID_KEY: task_id,
            "out_of_scope_files": sorted(high_risk),
            "auto_registered_files": sorted(concession),
            "declared_files": sorted(allowed),
            "main_worktree": main_wt,
            HINT_KEY: (
                "实现只允许改动 files_to_edit/exempt_files 声明内的文件。"
                "若确有必要连带修改，请回到主工作树补 files_to_edit 声明并执行 amend"
                "（任务 worktree 不保留 _master.json，唯一权威 = 主工作树；"
                "claimed 状态任务允许 files_to_edit 只增不删，需记录原因，不重置 attempt_count）。"
                f"可执行命令：{patch_cmd}"
            ),
        }],
    )

def _auto_register_concession(
    project_root: Path | None,
    task_id: str,
    files: list[str],
) -> None:
    """连带类自动登记：写 AMEND 审计事件（task-decl-concession-autoregister）。

    复用既有 AMEND 事件类型与 amend 语义（**不新增事件类型、不改
    ``ledger._apply_event`` 语义**）：AMEND 为纯审计事件（``_event_target_status``
    返回 None → 跳过状态机校验，``_apply_event`` 无 AMEND 分支 → 不影响任务状态），
    审计明细随事件落账，用既有 ledger/status 入口即可回查。

    **幂等（code review R1 修复）**：``_guard_out_of_scope`` 在真实 CLI 路径会被
    调用两次（``cli/commands/workflow.py`` 的 done 早检 + ``lifecycle/core.py``
    的 done 完整性门禁），若各自登记将产生重复 AMEND 事件（且随 done 重试累积）。
    故写事件前先扫描 ledger 已存在的 ``reason=auto_concession_registration`` 事件，
    按其 ``files`` 集合去重——同批连带文件只会落账一条审计。

    best-effort：store 不可用或写事件失败不阻断 done（自动登记为增益而非护栏，
    护栏 = 高风险类仍 E010，与登记动作解耦）。身份经会话环境解析（与 claim/done
    同一会话级指纹），无需调用方透传——保持 ``_guard_out_of_scope`` 签名稳定。
    """
    if not project_root or not files or not task_id:
        return
    try:
        from orchd.ledger import Store, resolve_agent_id

        orchd_dir = project_root / ".orchd"
        store = Store(orchd_dir)
        agent_id = resolve_agent_id(orchd_dir)
        from orchd.gitops_ops import make_event

        # 幂等：已登记的同 reason 连带文件不再重复写事件（防 CLI 早检 + done 双调用双写）
        already_registered: set[str] = set()
        try:
            for ev in store._read_ledger_lines(from_line=1):
                if (
                    ev.get("task_id") == task_id
                    and ev.get("type") == EVENT_AMEND
                    and ev.get("reason") == "auto_concession_registration"
                ):
                    already_registered.update(ev.get("files") or [])
        except Exception:
            already_registered = set()
        pending = [f for f in files if f not in already_registered]
        if not pending:
            return

        store.acquire_lock()
        try:
            for f in pending:
                ev = make_event(
                    task_id, agent_id, EVENT_AMEND,
                    reason="auto_concession_registration",
                    files=[f],
                    hint=(
                        "done 越界分诊：连带类自动登记（同名测试 / docs/*.md 白名单），"
                        "原 files_to_edit 无需人工 amend 补声明"
                    ),
                )
                store.append_event(ev)
            new_state = store.replay()
            store.update_checkpoint(new_state)
        finally:
            store.release_lock()
    except Exception:
        # best-effort：登记失败不影响 done（护栏已由高风险 E010 独立保证）
        return





def _git_baseline_measurable(project_root: Path, task_id: str) -> bool:
    """git 后端改动集前提：两 ref 可解析且 diff 基线可计算（三态探测，fail-closed）。

    ``orchd.worktree._git_diff_names`` 对「任务分支缺失 / diff 失败」一律返回空列表，
    单看返回值无法区分「确实零改动」与「环境不可测」。这里分两层预检：
    ``branch_exists`` 三态确认 trunk 与任务分支存在，再用 ``git merge-base`` 确认两
    ref 有共同祖先——orphan 历史 / 浅克隆截断时 ``git diff A...B`` 会以
    ``fatal: no merge base`` 失败（rc=128）而被吞成空列表。任一前提不成立（含探测
    异常/超时）都按不可测处理，交由调用方回退声明并留痕。
    """
    from orchd.gitops import _run_git, branch_exists
    from orchd.line_ctx import resolve_task_branch_for, resolve_trunk_for

    try:
        trunk = resolve_trunk_for(project_root)
        task_branch = resolve_task_branch_for(project_root, task_id)
    except Exception:  # noqa: BLE001 - 基线名不可解析 ⇒ 不可测
        return False
    if branch_exists(project_root, trunk) is not True:
        return False
    if branch_exists(project_root, task_branch) is not True:
        return False
    try:
        # 两 ref 都存在也可能没有共同祖先（no merge base）；此时三点 diff 不可算。
        merge_base = _run_git(project_root, ["merge-base", trunk, task_branch])
    except Exception:  # noqa: BLE001 - 探测故障/超时 ⇒ 不可测
        return False
    return merge_base.returncode == 0




# 发布前扫描面（design-binding-design §8.5）：触达发布面的收口卡在 done 前对全仓
# active L2/L3 实现卡做设计绑定体检——approved / 无 stale / 无未关闭 exception /
# 无 superseded 引用。判据集中在 ``orchd.design.check.gate_release``，本处只做
# 档位分派与留痕（与 _guard_landing_precheck 同形态）。
_RELEASE_SURFACE_FILES = frozenset({"CHANGELOG.md", "VERSION"})
_RELEASE_SURFACE_PREFIXES = ("release/", "changelog.d/")


def _is_release_surface(files_to_edit: list[str]) -> bool:
    """任务是否触达发布面（release/、changelog.d/、CHANGELOG.md、VERSION）。"""
    for path in files_to_edit or []:
        normalized = str(path).replace("\\", "/")
        if normalized in _RELEASE_SURFACE_FILES:
            return True
        if normalized.startswith(_RELEASE_SURFACE_PREFIXES):
            return True
    return False


def _guard_design_release_scan(
    project_root: Path,
    task_def: dict[str, Any],
    tasks: list[dict[str, Any]],
    degraded_guards: list[dict[str, Any]],
) -> None:
    """done 收口前的设计绑定体检（design §8.5）：只体检本卡；未开工卡的 register/
    claim 责任由 amend 注册硬门与 claim 门禁承担，不阻断当前卡收口。"""
    from orchd.design import check as design_check
    from orchd.design.policy import PolicyError, load_policy

    orchd_dir = Path(project_root) / ".orchd"
    try:
        policy = load_policy(orchd_dir)
    except PolicyError as exc:
        degraded_guards.append({
            "guard": "design_release",
            "code": ErrorCode.E030.name,
            "severity": "warning",
            STATUS_KEY: "not_applicable",
            "reason": str(exc)[:300],
            ERROR_KEY: str(exc),
            HINT_KEY: "宿主 .orchd/shared/design.json 不合法：运行 "
                    "python .orchd/__main__.py design check --host 修正",
        })
        return
    level = design_check.gate_level(policy, "release")
    if level == "off":
        return
    scope = [task_def] + [t for t in tasks if t.get(KIND_FIELD) == "design"]
    issues = design_check.gate_release(
        scope,
        design_check.design_documents(project_root, [task_def], policy),
        policy)
    if not issues:
        return
    if level == "warn":
        degraded_guards.append({
            "guard": "design_release",
            "code": ErrorCode.E030.name,
            "severity": "warning",
            STATUS_KEY: "not_applicable",
            "reason": "发布前设计绑定告警（enforce=warn）",
            "issues": [issue.as_dict() for issue in issues],
            HINT_KEY: "发布前设计绑定告警（enforce=warn）：按 rules/design.md 补齐后发布",
        })
        return
    design_check.raise_gate_issues(issues)

def _docs_changed_paths(project_root: Path, task_id: str) -> tuple[list[str], bool]:
    """本任务改动集（分支 diff ∪ 工作树未提交/暂存改动），返回 ``(paths, measurable)``。

    ``measurable=False`` 表示后端无法给出可信改动集（无 git 且快照基线缺失 / git 基线
    分支缺失或 diff 失败 / 后端异常），调用方回退声明的 ``files_to_edit`` 并留痕——
    不得静默按空集放行。
    """
    from orchd.gitops.repo import for_project

    backend = for_project(project_root)
    changed: list[str] = []
    try:
        changed += list(backend.changed_paths(task_id))
    except Exception:  # noqa: BLE001 - 后端不可用 ⇒ 调用方回退声明
        return [], False
    if backend.backend_name == "git" and not _git_baseline_measurable(project_root, task_id):
        # diff 失败会被 _git_diff_names 吞成空列表；基线不可解析必须显式降级，
        # 否则「无任务分支」场景会以 changed=[]/measurable=True 静默放行。
        return [], False
    measurable = not (backend.backend_name == "snapshot" and not changed)
    if backend.backend_name != "snapshot":
        try:
            from orchd.worktree.diagnosis import pending_change_paths

            pending = pending_change_paths(project_root)
            changed += list(pending.get("tracked") or ())
            changed += list(pending.get("untracked") or ())
        except Exception:  # noqa: BLE001 - 工作树不可读 ⇒ 已取到的分支 diff 仍有效
            pass
    normalized = [str(path).replace("\\", "/").strip().removeprefix("./") for path in changed]
    return list(dict.fromkeys(path for path in normalized if path)), measurable

def _guard_docs_declarations(project_root, task_def, task_id, files_to_edit, degraded_guards, changed=None):
    from orchd.onboard.lifecycle import guards_declarations as _gd
    return _gd._guard_docs_declarations(project_root, task_def, task_id, files_to_edit, degraded_guards, changed)

from orchd.onboard.lifecycle.guards_declarations import (
    _guard_landing_precheck, _prevalidate_task_fragments, _surface_landing_hint,
)
