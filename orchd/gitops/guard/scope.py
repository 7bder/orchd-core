"""任务投影：把工作区脏文件按任务写集投影（D2 / AC1，task-scope-failure-taxonomy）。

旧缺陷（E017 拿全局状态判任务）：主工作树只要有一个已跟踪改动，claim 就被挡下，
哪怕该文件与本任务 ``files_to_edit`` 毫无关系；agent 学到的是「先提交别人的在途
改动」这种越权动作。本域只回答「哪些脏文件与本任务相交」，无关脏文件降 warning。

与 ``write.py`` 的边界：本域只管**工作区干净度判定的任务投影**，分支守卫、
session 锁与写命令整体编排仍留在 ``write.py``；``write.py`` 以导入别名复用
:func:`_enforce_workspace_clean`，对外符号与调用签名保持不变。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from orchd.errors import ErrorCode, OrchdError

from .core import (
    GUARD_STATUS_NOT_APPLICABLE,
    _sync_lag_exempted,
    commit_hint_for_branch,
    record_degraded_guard,
)


def scoped_dirty_paths(
    project_root: Path,
    files_to_edit: Sequence[str],
) -> tuple[list[str], list[str]]:
    """把已跟踪脏文件投影到任务写集：``(与写集相交, 无关)``（D2 / AC1）。

    Args:
        project_root: 仓库根。
        files_to_edit: 任务声明写集（支持目录式声明）。

    Returns:
        ``(scoped, unscoped)``；git 探测不可用（``list_tracked_changes`` 返回 None）
        时返回 ``([], [])``，调用方据此保持 fail-closed 的旧语义。
    """
    from orchd.gitops.query.workspace import list_tracked_changes
    from orchd.pool import _is_path_covered

    dirty = list_tracked_changes(project_root)
    if dirty is None:
        return [], []
    declared = [str(p) for p in files_to_edit if str(p).strip()]
    scoped = [
        path for path in dirty
        if any(_is_path_covered(d, path) or _is_path_covered(path, d) for d in declared)
    ]
    unscoped = [path for path in dirty if path not in scoped]
    return scoped, unscoped


def _task_projection_block(
    project_root: Path,
    *,
    files_to_edit: Sequence[str],
    command: str,
    degraded: list[dict[str, Any]] | None,
    task_id: str | None,
) -> bool:
    """claim 期脏文件投影：``True``＝已按投影处置（调用方直接放行）。"""
    from orchd.gitops.query.workspace import list_tracked_changes

    scoped, unscoped = scoped_dirty_paths(project_root, files_to_edit)
    if list_tracked_changes(project_root) is None:
        return False
    context = {"command": command, **({"task_id": task_id} if task_id else {})}
    if not scoped:
        record_degraded_guard(
            degraded,
            guard_name="scoped_dirty_paths",
            status=GUARD_STATUS_NOT_APPLICABLE,
            reason=(
                "主工作树有已跟踪改动，但均与本任务 files_to_edit 不相交："
                "按任务投影放行 claim"
            ),
            context={**context, "unrelated_dirty_files": unscoped[:20]},
            hint=(
                "无关脏文件不影响本任务；若它们是他人/他卡的在途改动，"
                "不要代为提交（越权写入），交由归属方处理"
            ),
        )
        return True
    raise OrchdError(
        ErrorCode.E017,
        "dirty_workspace: 主工作树存在与本任务 files_to_edit 相交的未提交改动",
        [{
            **context,
            "overlap_files": scoped,
            "unrelated_dirty_files": unscoped[:20],
            "hint": (
                "这些文件属本任务写集：请在任务 worktree 内修改并由 done 提交，"
                "或用 orchd restore --path <文件> 丢弃主工作树改动"
            ),
        }],
    )


def _enforce_workspace_clean(
    state: dict[str, Any],
    require_clean: bool,
    command: str,
    project_root: Path | None = None,
    files_to_edit: Sequence[str] | None = None,
    degraded: list[dict[str, Any]] | None = None,
    task_id: str | None = None,
) -> None:
    """判定工作区干净度；require_clean 且有已跟踪改动时抛 E017。

    ``command == "done"`` 且传入 ``project_root`` 时，同步滞后文件（工作区字节
    与主分支一致的引擎同步产物）不计入脏（task-done-clean-sync-lag-exempt）；
    其余命令与缺 project_root 时语义不变（零回归）。

    **任务投影（D2 / AC1）**：``command`` 以 ``"claim"`` 开头且给出
    ``files_to_edit`` 时，脏文件先投影到任务写集——只有与写集相交的脏文件才
    E017；无关脏文件降为 ``degraded`` 里的 warning（``guard="scoped_dirty_paths"``），
    不再拿全局状态挡 claim。
    """
    if require_clean and not state.get("clean"):
        exempted: list[str] = []
        if command == "done" and project_root is not None:
            try:
                real, exempted = _sync_lag_exempted(Path(project_root))
            except Exception:
                real, exempted = None, []
            if real is not None and not real:
                return
        if (
            project_root is not None
            and files_to_edit
            and str(command).startswith("claim")
            and _task_projection_block(
                Path(project_root),
                files_to_edit=files_to_edit,
                command=command,
                degraded=degraded,
                task_id=task_id,
            )
        ):
            return
        try:
            from orchd.guide import amend_patch_cmd as _amend_cmd
            _patch_hint = ("；若脏改动系本任务需新增的声明外文件，先在主工作树补声明："
                           + _amend_cmd("<id>", files=["<file>"], entry="orchd"))
        except Exception:
            _patch_hint = ""
        details: dict[str, Any] = {
            "command": command,
            "hint": (commit_hint_for_branch(state.get("branch")) + _patch_hint
                     + "；或执行 orchd restore --path <文件> 丢弃未提交改动"
                       "（仅已跟踪文件，未跟踪新建文件不适用）"),
        }
        if exempted:
            details["sync_lag_exempted"] = exempted
        raise OrchdError(
            ErrorCode.E017,
            f"dirty_workspace: {command} 要求工作区干净（无已跟踪文件改动）",
            [details],
        )
