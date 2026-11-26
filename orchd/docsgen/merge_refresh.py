"""merge 后依赖图刷新与回归证据出库（design D7 拆分）。

生成器 / 回滚 / 主工作树解析由调用方注入：三者在 ``orchd.review.merge_run`` 上是既有
monkeypatch 面，实现内直接 import 会让补丁静默失效。
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from orchd.gitops.guard.restore import restore_worktree_paths
from orchd.surface_writer import write_text_surface


def rollback_generated_artifact(root: Path, artifact: str) -> None:
    """把生成物恢复到 HEAD；HEAD 中不存在则从索引与工作树移除。"""
    target = Path(root) / artifact
    probe = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"HEAD:{artifact}"],
        capture_output=True, timeout=30,
    )
    if probe.returncode == 0:
        restore_worktree_paths(Path(root), [artifact])
        return
    subprocess.run(
        ["git", "-C", str(root), "rm", "--cached", "--ignore-unmatch", "--", artifact],
        check=True, capture_output=True, timeout=30,
    )
    target.unlink(missing_ok=True)


def head_sha(root: Path) -> str:
    """当前 HEAD 短哈希（审计记录用；取不到时返回空串，不阻断 merge）。"""
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (completed.stdout or "").strip() if completed.returncode == 0 else ""


def refresh_dependency_graph_after_merge(
    project_root: Path,
    task_id: str,
    degraded: list[dict[str, Any]],
    *,
    resolve_root: Callable[[Path], str],
    generate: Callable[[Path, str], str],
    rollback: Callable[[Path, str], None],
) -> None:
    """merge 成功后刷新 dependency-graph 并提交（引擎仓才执行；失败降级不阻断 merge）。"""
    from orchd.repo_role import is_engine_repo

    try:
        root = resolve_root(project_root)
    except Exception as exc:  # noqa: BLE001 - 定位主工作树失败只降级
        degraded.append({
            "guard": "dependency_graph_refresh",
            "task_id": task_id,
            "error": f"{type(exc).__name__}: {exc}",
            "hint": ("merge 已完成；dependency-graph 未刷新，"
                     "可在主工作树手工执行 docs sync --point merge"),
        })
        return
    if not is_engine_repo(Path(root)):
        return
    try:
        from orchd.nogit import git_available

        if not git_available(Path(root)):
            return  # 无 git 单目录：add/commit 必失败，跳过刷新避免误导性 degraded
    except Exception:  # noqa: BLE001 - 探测失败按原路径继续，由 git 步骤自行降级
        pass
    artifact = ""
    wrote = False
    try:
        from orchd import docs_manifest

        entry = docs_manifest.by_id("dependency-graph")
        if entry is None:
            raise RuntimeError("dependency-graph 产物未登记")
        artifact = entry.artifact
        expected = generate(Path(root), entry.artifact)
        target = Path(root) / entry.artifact
        current = target.read_text(encoding="utf-8") if target.is_file() else None
        if current == expected:
            return
        wrote = True
        write_text_surface(target, expected)
        subprocess.run(["git", "-C", str(root), "add", entry.artifact],
                       check=True, capture_output=True, timeout=30)
        subprocess.run(
            ["git", "-C", str(root), "commit", "-m",
             f"chore(docs): merge 后刷新 {entry.artifact}（{task_id}）",
             "--", entry.artifact],
            check=True, capture_output=True, timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 - 刷新失败不阻断已完成的 merge
        rollback_error = None
        if wrote and artifact:
            try:
                rollback(Path(root), artifact)
            except Exception as rexc:  # noqa: BLE001 - 回滚失败要单独留痕
                rollback_error = f"{type(rexc).__name__}: {rexc}"
        stderr = ""
        if isinstance(exc, subprocess.CalledProcessError):
            raw = exc.stderr or exc.stdout or b""
            stderr = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        hint = (
            "merge 已完成；刷新失败且自动回滚失败，请检查主工作树 "
            "git status，并用 orchd restore --path <artifact> 恢复"
            if rollback_error else
            "merge 已完成；本次刷新已回滚；修复 hook 后可重跑 "
            "docs sync --point merge 并提交"
        )
        degraded.append({
            "guard": "dependency_graph_refresh",
            "task_id": task_id,
            "artifact": artifact,
            "error": f"{type(exc).__name__}: {exc}",
            "stderr": stderr[-500:],
            "rollback_error": rollback_error,
            "hint": hint,
        })


def untrack_regression_evidence(
    root: Path, task_id: str, degraded: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """merge 点把已被忽略的回归证据移出版本库（design D5「证据出库」，幂等 no-op 安全）。"""
    rel = ".orchd/_full_regression.json"
    reset = ["git", "-C", str(root), "reset", "-q", "--", rel]
    try:
        tracked = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--", rel],
            check=True, capture_output=True, text=True, encoding="utf-8", timeout=30,
        ).stdout.strip()
        if not tracked:
            return {"removed": False, "reason": "not_tracked"}
        ignored = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "--no-index", "-q", "--", rel],
            capture_output=True, timeout=30,
        ).returncode == 0
        if not ignored:
            return {"removed": False, "reason": "not_ignored"}
        subprocess.run(["git", "-C", str(root), "rm", "--cached", "--", rel],
                       check=True, capture_output=True, timeout=30)
        staged = subprocess.run(
            ["git", "-C", str(root), "diff", "--cached", "--name-only", "-z"],
            check=True, capture_output=True, text=True, encoding="utf-8", timeout=30,
        ).stdout.split("\0")
        if sorted(p for p in staged if p) != [rel]:
            # 只允许「本次唯一的暂存改动就是证据删除」；否则保守放弃，不误提交他人内容。
            subprocess.run(reset, capture_output=True, timeout=30)
            return {"removed": False, "reason": "unexpected_staged_paths"}
        hooks_dir = Path(tempfile.mkdtemp(prefix="orchd-untrack-hooks-"))
        hook_path = hooks_dir / "pre-commit"
        # 暂存集已断言恰为证据删除（引擎自有面路径），故无需 scope 守卫；
        # 仍走 hooksPath 覆盖，避免 review-freeze / done 期 E017 误拦引擎收口提交。
        write_text_surface(hook_path, "#!/bin/sh\nexit 0\n")
        try:
            hook_path.chmod(0o755)
        except OSError:
            pass
        try:
            # ``git commit -- <path>`` 不提交删除（pathspec 只匹配现存内容），
            # 暂存面已确认为唯一删除项，故无 pathspec 提交。
            subprocess.run(
                ["git", "-C", str(root), "-c", f"core.hooksPath={hooks_dir}",
                 "commit", "-m", f"chore(surface): untrack regression evidence ({task_id})"],
                check=True, capture_output=True, timeout=30,
            )
        finally:
            shutil.rmtree(hooks_dir, ignore_errors=True)
        return {"removed": True, "reason": "untracked"}
    except Exception as exc:  # noqa: BLE001 - 出库失败不阻断 merge，留可检索痕迹
        subprocess.run(reset, capture_output=True, timeout=30)
        detail = getattr(exc, "stderr", b"") or b""
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        reason = f"{type(exc).__name__}: {exc}: {str(detail).strip()[:400]}"
        if degraded is not None:
            degraded.append({
                "guard": "regression_evidence_untrack",
                "task_id": task_id,
                "reason": reason,
                "hint": "证据仍在索引内；主干可执行 git rm --cached .orchd/_full_regression.json",
            })
        return {"removed": False, "reason": reason}