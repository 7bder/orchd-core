"""任务 worktree 诊断（声明/diff/冲突判定）。

依赖方向：同包 layout 原语 + 懒导入（gitops/line_ctx/pool）。
"""


from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:  # 仅类型标注：叶子模块，运行时不依赖 ledger（防循环）
    from orchd.ledger import Store

from orchd.contracts.task_schema import (
    FILES_TO_EDIT_FIELD,
    ID_FIELD,
    SOURCE_FIELD,
)
from orchd.worktree.layout import _GIT_TIMEOUT

# task-pass9-rev-slug-guard：task_id 中央层白名单（与 split.py module.id 同口径）。
# rev 由 task_id 拼装（main...task/<id>），intake 之后 claim/done 边界不再复验；
# 非法值直接返回空列表（不拼 rev、不调 git），defense-in-depth。
_TASK_SLUG_RE = re.compile(r"[A-Za-z0-9_-]+")


def _git_diff_names(project_root: Path, task_id: str, *,
                    no_renames: bool = False) -> list[str]:
    """git diff --name-only main...task/<id>（best-effort，E010 增强用）。

    返回任务分支相对 main 实际改动的文件路径列表；分支不存在 / 非 git /
    git 不可用返回空列表。

    task-rename-declaration-deadlock-fix：``no_renames=True`` 时加
    ``--no-renames``，重命名展开为删（旧路径）+ 增（新路径)，与 delete-parity
    口径一致（旧路径删除态走“提交删除态后保持声明”，新路径按新增判定），
    杜绝折叠后旧路径 path_not_found 死锁；E020 hook staged 侧同口径。
    缺省 False（调用方显式 opt-in，零回归）。
    """
    if not _TASK_SLUG_RE.fullmatch(task_id or ""):
        return []
    try:
        from orchd.line_ctx import resolve_task_branch_for, resolve_trunk_for

        base = (f"{resolve_trunk_for(project_root)}..."
                f"{resolve_task_branch_for(project_root, task_id)}")
        args = ["git", "diff", "--name-only", "-z"]
        if no_renames:
            args.append("--no-renames")
        args.append(base)
        proc = subprocess.run(
            args,
            cwd=str(project_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT,
        )
        if proc.returncode == 0:
            # -z：NUL 分隔、路径原样不转义（task-pass13-p3-pack-recheck ①：
            # 不加 -z 时 core.quotePath 会把非 ASCII 路径转义，E010 增强判定漏检）。
            return [p for p in proc.stdout.split("\0") if p]
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass
    return []


def task_branch_files(project_root: Path, task_id: str, *,
                      no_renames: bool = False) -> list[str]:
    """返回任务分支相对 main 的实际改动文件清单（best-effort）。

    ``no_renames`` 透传 :func:`_git_diff_names`（重命名展开口径，见该函数）。
    """
    return _git_diff_names(project_root, task_id, no_renames=no_renames)


def main_worktree_dirty_overlap(
    project_root: Path,
    declared_files: list[str] | set[str],
) -> list[str]:
    """检测主工作树中与声明文件重叠的已跟踪脏文件（跨 worktree 漏写防护）。

    flat 单 worktree（project_root == main_worktree_root）不适用，返回空列表。
    """
    try:
        from orchd.gitops import list_tracked_changes, main_worktree_root

        main_root = main_worktree_root(project_root)
        if main_root.resolve() == Path(project_root).resolve():
            return []
        dirty = list_tracked_changes(main_root)
        if dirty is None:
            return []
        from orchd.pool import _prefix_overlap
        return _prefix_overlap(dirty, declared_files)
    except Exception:
        return []


def _is_flat_task_branch(project_root: Path, task_id: str) -> bool:
    """当前检出分支是否为 ``task/<id>``（task-flat-guard-parity，flat 等价门）。

    container 降级（主工作树检出任务分支）同理适用——后续探针（status /
    check-ignore）均以 project_root 为 cwd，与独立任务 worktree 语义一致。
    best-effort：探测失败一律 False（调用方回落跳过，不扩大阻断面）。
    """
    try:
        proc = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=str(project_root),
            capture_output=True, encoding="utf-8", errors="replace",
            timeout=_GIT_TIMEOUT,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return False
    from orchd.line_ctx import resolve_task_branch_for

    expected = resolve_task_branch_for(project_root, task_id)
    return proc.returncode == 0 and (proc.stdout or "").strip() == expected


def is_current_task_branch(project_root: Path, task_id: str) -> bool:
    """当前工作区是否即该任务的分支检出（flat 等价门对外口径，守卫层共用）。

    独立任务 worktree 恒为真（其 HEAD 即任务分支）；flat / 容器降级下以后续
    ``_is_flat_task_branch`` 判定为准。best-effort，异常 False。
    """
    try:
        from orchd.gitops import is_task_worktree

        if is_task_worktree(Path(project_root)):
            return True
    except Exception:
        pass
    return _is_flat_task_branch(Path(project_root), task_id)


def _normalize_change_paths(paths: Iterable[str | Path]) -> set[str]:
    """把若干路径规整为 posix 相对路径集合（空值剔除、去重）。"""
    out: set[str] = set()
    for p in paths:
        rel = str(p).replace("\\", "/").strip()
        if rel:
            out.add(rel)
    return out


def pending_change_paths(project_root: Path | None) -> dict[str, set[str]]:
    """返回工作区尚未提交的改动视图（task-engine-defect-fix-unified-u4）。

    ``{"tracked": 已跟踪的已改/已删/已暂存路径, "untracked": 未跟踪新路径}``。
    done preflight 用它在**提交之前**判定声明完整性与越界改动——未提交 / 未跟踪的
    声明文件在任务分支 diff 里不可见，必须靠本视图等价补齐（否则「先判后提交」会把
    合法的新建文件误判为 not_committed）。非 git / 探测失败返回空 dict，调用方按空
    视图继续，与既有「git 不可见即不计」口径一致，不扩大阻断面。
    """
    if not project_root:
        return {}
    pr = Path(project_root)
    try:
        from orchd.nogit import git_available as _git_avail

        if not _git_avail(pr):
            return {}
    except Exception:
        return {}

    def _run(args: list[str]) -> set[str] | None:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=str(pr),
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=_GIT_TIMEOUT,
            )
        except (subprocess.SubprocessError, FileNotFoundError, OSError):
            return None
        if proc.returncode != 0:
            return None
        raw = (proc.stdout or "").split("\0")
        return _normalize_change_paths(x for x in raw if x)

    staged = _run(["diff", "--name-only", "-z", "--cached"])
    unstaged = _run(["diff", "--name-only", "-z"])
    untracked = _run(["ls-files", "--others", "--exclude-standard", "-z"])
    tracked: set[str] = set()
    if staged is not None:
        tracked |= staged
    if unstaged is not None:
        tracked |= unstaged
    return {
        "tracked": tracked,
        "untracked": untracked if untracked is not None else set(),
    }


def missing_declared_branch_files(
    project_root: Path,
    task_id: str,
    declared_files: list[str] | set[str],
    extra_changed: set[str] | list[str] | None = None,
) -> list[str]:
    """返回任务分支 diff 中缺失的声明文件（best-effort）。

    flat / 非任务 worktree 场景跳过；仅 container 独立任务 worktree 才对比。
    """
    try:
        from orchd.gitops import is_task_worktree

        if not is_task_worktree(Path(project_root)):
            return []
        # task-rename-declaration-deadlock-fix：重命名展开口径（删+增）；旧路径
        # 删除态仍需保持声明（交付分支 diff 已含 D 才放行）。
        # task-engine-defect-fix-unified-u2：删除/ghost 分流已迁至
        # orchd.spec.declarations.path_state（单一判定源），此处不再打 deleted 标记。
        branch_files = set(task_branch_files(Path(project_root), task_id, no_renames=True))
        # task-engine-defect-fix-unified-u4：preflight 在提交前调用，未提交/未跟踪
        # 但已确认属于本任务的改动按「已变更」等价并入视图。
        if extra_changed:
            branch_files |= _normalize_change_paths(extra_changed)
        if not branch_files:
            # 无实际任务分支改动（测试/flat/未实现）不强制比对，避免误伤
            return []
        from orchd.pool import _is_path_covered as is_path_covered
        # 目录式声明感知差集（task-decl-dir-match-conflict）：声明路径若被
        # branch_files 中任一文件覆盖（即目录下有改动），则视为已覆盖。
        declared = list(declared_files)
        missing: list[str] = []
        for dp in declared:
            if dp in branch_files:
                continue
            if any(is_path_covered(dp, bf) for bf in branch_files):
                continue
            missing.append(dp)
        return sorted(missing)
    except Exception:
        return []


def diagnose_missing_branch_files(
    project_root: Path,
    task_id: str,
    declared_files: list[str] | set[str],
    extra_changed: set[str] | list[str] | None = None,
) -> list[dict[str, str]]:
    """返回缺失声明文件的结构化诊断（Bug #20b，2026-08-27）。

    对每个缺失文件做三路判定：
    - path_not_found：文件在磁盘不存在
    - gitignored：文件存在但被 .gitignore 忽略（附命中规则）
    - not_committed：文件存在且未被忽略，但未进入任务分支 diff（漏提交）

    task-flat-guard-parity：独立任务 worktree 之外，flat / 容器降级下当前检出
    分支即任务分支时同样执行（分支 diff + 本 worktree 探针，语义一致）；其余
    （main 上等）返回空列表。
    """
    try:
        pr = Path(project_root)
        if not is_current_task_branch(pr, task_id):
            return []
        # task-rename-declaration-deadlock-fix：同上展开口径
        branch_files = set(task_branch_files(pr, task_id, no_renames=True))
        # task-engine-defect-fix-unified-u4：同上，preflight 的「待提交改动」视图。
        if extra_changed:
            branch_files |= _normalize_change_paths(extra_changed)
        if not branch_files:
            return []
        from orchd.pool import _is_path_covered as is_path_covered
        # 目录式声明感知差集：声明路径若被 branch_files 中任一文件覆盖（即目录下有改动），
        # 则视为已覆盖，不报 missing；精确文件仍用差集判定。
        declared = list(declared_files)
        missing: list[str] = []
        for dp in declared:
            if dp in branch_files:
                continue
            if any(is_path_covered(dp, bf) for bf in branch_files):
                continue
            missing.append(dp)
        missing = sorted(missing)
        if not missing:
            return []

        results: list[dict[str, str]] = []
        for fp in missing:
            full = pr / fp
            if not full.exists():
                # task-engine-defect-fix-unified-u2：删除态 / 幽灵路径的分流已
                # 迁至声明层 path_state（由 _guard_declared_diff 消费），本函数
                # 只报「磁盘不存在」事实——单一判定源，避免 git status 探针与
                # path_state 两套口径漂移。reason 仍保持 path_not_found（未提交
                # 的声明内删除必须被检出，不得因删除语义而漏网）。
                results.append({
                    "file": fp,
                    "reason": "path_not_found",
                    "detail": f"路径 {fp} 在磁盘不存在",
                })
                continue
            # git check-ignore：退出码 0 = 被忽略，1 = 未被忽略
            try:
                proc = subprocess.run(
                    ["git", "check-ignore", "-v", fp],
                    cwd=str(pr),
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    results.append({
                        "file": fp,
                        "reason": "gitignored",
                        "detail": proc.stdout.strip(),
                    })
                    continue
            except (subprocess.SubprocessError, FileNotFoundError, OSError):
                pass
            # task-master-single-copy：区分"漏提交"与"声明未改动"。未进分支
            # diff 的文件若在工作树/暂存区有改动 → 真漏提交（not_committed，
            # 阻断）；完全无改动 → 声明冗余（E020 预防性声明），不阻断。
            try:
                st = subprocess.run(
                    ["git", "status", "--short", "--", fp],
                    cwd=str(pr),
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                has_changes = st.returncode == 0 and bool(st.stdout.strip())
            except (subprocess.SubprocessError, FileNotFoundError, OSError):
                has_changes = True  # 无法判定时保持 fail-closed 语义
            if has_changes:
                results.append({
                    "file": fp,
                    "reason": "not_committed",
                    "detail": "文件存在且未被 .gitignore 忽略，但未出现在任务分支 diff 中"
                              "（工作树/暂存区有改动未提交）",
                })
        return results
    except Exception:
        return []


def actual_changes_conflict(
    project_root: Path | None,
    state: dict[str, Any],
    tasks: list[dict[str, Any]],
    target_task: dict[str, Any],
) -> list[dict[str, Any]]:
    """E010 增强：声明 ∪ 实际改动文件冲突（在途硬拦）。

    write-conflict-concurrency-design D3（task-write-conflict-a2-wiring）：签名**不变**
    （``(project_root, state, tasks, target_task)``，四参替身
    ``tests/test_pool.py:657/761``、``tests/test_misc.py:352`` 照旧可用），函数内改为复用
    ``orchd/onboard/request/gitinfo._inflight_files`` 的**批量探测**（2 次 ``for-each-ref``
    + O(在途数) 次 diff，与候选数无关），覆盖 done / in_review / force-status 悬空态——
    旧实现只比对 claimed 状态且逐任务取 diff，是「后来者只能在 merge 期才撞上」的盲区成因。

    判定只经 :func:`orchd.parallel_face.verdict`，且**只在 ``same_file`` 等级硬拦**：
    在途输入是 git 给出的**实际文件集**，跨文件（``cross_unit``）与粗粒度单元
    （``same_unit_coarse``）都不构成「同一文件写冲突」的事实，粒度回滚不影响本门口径。

    Args:
        project_root: 主工作树根（None / 非 git → 空结果，best-effort）。
        state: Store.replay() 结果。
        tasks: 全部任务定义。
        target_task: 候选目标任务。

    Returns:
        实际改动冲突列表：``[{"task_id", "files", "claimed_by", "reason", "blocking",
        SOURCE_FIELD: "actual"}]``；条目与 claim / request 的等级口径同源。
    """
    if project_root is None:
        return []
    target_files = set(target_task.get(FILES_TO_EDIT_FIELD, []))
    if not target_files:
        return []
    target_id = target_task.get(ID_FIELD, "")
    # 该 import 必须留在函数内并登记为 **delayed**：``onboard._config`` /
    # ``onboard.claim.execute`` / ``onboard.lifecycle.regression`` 等已 hard 依赖
    # ``worktree``，顶层 import 会成硬边环（orchd/guards/deps.py 只报顶层边环）。
    # 边增量落 ``.orchd/shared/deps.d/task-write-conflict-a2-wiring.json``。
    from orchd.onboard.request.gitinfo import _inflight_files
    from orchd.parallel_face import VERDICT_SAME_FILE, verdict
    from orchd.pool import INFLIGHT_MARKER

    inflight = _inflight_files(project_root, tasks)
    conflicts: list[dict[str, Any]] = []
    for tid, actual in sorted(inflight.items()):
        if tid == target_id:
            continue
        # task-rename-declaration-deadlock-fix：在途冲突保持**展开口径**（删+增），重命名
        # 两端皆参与判定（折叠只见新路径会漏旧路径冲突）。批量探测已定出「哪些任务有改动」，
        # 逐任务展开只对在途数 M 取 diff（与旧实现同阶，不随候选数增长）。
        actual = _git_diff_names(project_root, tid, no_renames=True) or actual
        # fail-closed：判据异常 ⇒ 按冲突处理（细节留空），不假设无冲突。
        try:
            judged = verdict(target_files, actual)
        except Exception:
            conflicts.append({
                "task_id": tid,
                "files": [],
                "claimed_by": _inflight_owner(state, tid, INFLIGHT_MARKER),
                SOURCE_FIELD: "actual",
                "reason": "criteria_error",
                "blocking": True,
            })
            continue
        if judged.kind != VERDICT_SAME_FILE or not judged.blocking:
            continue
        conflicts.append({
            "task_id": tid,
            "files": list(judged.files),
            "claimed_by": _inflight_owner(state, tid, INFLIGHT_MARKER),
            SOURCE_FIELD: "actual",
            "reason": judged.kind,
            "blocking": True,
        })
    return conflicts


def _inflight_owner(state: dict[str, Any], task_id: str, fallback: str) -> str:
    """在途任务的归属标识：账本有 claimed_by 就用它，否则退 ``inflight`` 标记。"""
    claimed_by = getattr(state.get(task_id), "claimed_by", "") or ""
    return claimed_by or fallback
