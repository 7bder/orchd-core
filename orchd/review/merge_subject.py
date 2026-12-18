"""Merge only the commit that was actually reviewed."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def merge_reviewed_subject(
    project_root: Path, task_id: str, reviewed_sha: str | None,
) -> dict[str, Any]:
    if not reviewed_sha:
        return {
            "conflict": False,
            "merge_diagnostic": {
                "kind": "reviewed_commit_missing",
                "stage": "precheck",
                "hint": (
                    "该批准没有记录被审提交；不能按分支当前版本合并，"
                    "请重新认领并审查当前提交"
                ),
            },
        }
    from orchd.gitops_ops import try_git_merge

    return try_git_merge(project_root, task_id, approved_commit=reviewed_sha) or {
        "conflict": False,
        "merge_diagnostic": {
            "kind": "reviewed_commit_missing",
            "stage": "merge",
            "reviewed_sha": reviewed_sha,
            "hint": "无法按已批准提交执行合并，请检查 git 后由原审查者重试",
        },
    }
