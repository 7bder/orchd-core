"""worktree recycle cleanup 域（W6-C5 纯搬移）。

来源：``orchd/worktree/recycle.py``（1023 行，W6-C5 纯搬移）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import sys
from pathlib import Path
from typing import Any

from orchd.worktree.bindings import (
    _TASK_WT_PREFIX, _task_wt_name, load_bindings, unbind_task_wt,
)
from orchd.worktree.layout import _GIT_TIMEOUT, detect_layout

#: 回收残留登记表文件名（D10-1：失败同一次调用自动登记 red item）。
_RESIDUAL_REGISTRY_NAME = "worktree-residual-registry.jsonl"

#: 登记表里每条待办的固定动作名（doctor 侧按此判处置档，恒人工）。
RESIDUAL_ACTION = "worktree_residual_manual"

#: 失败诊断字段名（D10-1：errno / winerror / blockers / holder 至少一项非空）。
_FAILURE_FIELD_KEYS = ("errno", "winerror", "blockers", "holder")

#: 登记表条目的**生命周期元数据**键：诊断字段（含统一失败面的 ``status=failed``）
#: 不得覆盖它们，否则 ``status`` 被写成 failed，读取端（只认 open）会把刚登记的
#: 待办当成已关闭而静默丢弃（D10-1 根因）。
_RESIDUAL_ENTRY_META_KEYS = (
    "action", "status", "task_id", "path", "doctor_check", "registered_at",
)

_ERRNO_TEXT_RE = re.compile(r"\[Errno\s+(-?\d+)\]")
_WINERROR_TEXT_RE = re.compile(r"winerror\s+(\d+)", re.IGNORECASE)


def _failure_diagnostics(
    exc: BaseException | None = None,
    *,
    error_text: str | None = None,
    blockers: list[str] | None = None,
    holder: str | None = None,
    stage: str | None = None,
) -> dict[str, Any]:
    """把失败翻译成可追诊断字段（D10-1 / D2 统一失败面）。

    取值优先级：异常对象（``errno`` / ``winerror``）→ 错误文本（``[Errno 13]`` /
    ``WinError 32``）→ 调用方给的 ``blockers`` / ``holder``。**绝不返回全空**：
    三者都没有时兜底 ``blockers=["unknown_failure"]``，保证响应里至少有一项非空
    （旧缺陷：回收失败只给一句 error，没有可定位的 errno/占用者）。

    D2（task-scope-failure-taxonomy AC4）补齐统一失败面：``status`` / ``reason`` /
    ``error``（调用方拼装）/ ``retryable`` / ``hint`` 与 errno/winerror/blockers/holder
    同处产出，使「回收失败」不再只有 error 一句话。回收失败恒 ``retryable=True``
    （句柄释放后重跑即可，数据已由 L2 rescue / 备份保留）。

    Args:
        exc: 捕获到的异常（``PermissionError`` 在 Windows 只有 ``winerror``）。
        error_text: 无异常对象时的错误文本（git stderr / 降级梯 error 字符串）。
        blockers: 调用方已知的阻塞项（失败文件清单 / 降级阶段名）。
        holder: 已知占用者（相对路径 / 进程名）。
        stage: 降级梯阶段名（L2/L3/L4/L5），写进 ``reason`` 便于定位。

    Returns:
        诊断字段 dict（键取自 :data:`_FAILURE_FIELD_KEYS` 加统一失败面字段）。
    """
    fields: dict[str, Any] = {}
    candidates: list[Any] = []
    if exc is not None:
        candidates.append(exc)
    if error_text:
        parsed = _ERRNO_TEXT_RE.search(str(error_text))
        if parsed:
            candidates.append(parsed.group(1))
        parsed = _WINERROR_TEXT_RE.search(str(error_text))
        if parsed:
            candidates.append(("winerror", int(parsed.group(1))))
    for candidate in candidates:
        if isinstance(candidate, tuple):
            if fields.get(candidate[0]) is None:
                fields[candidate[0]] = candidate[1]
            continue
        errno_value = getattr(candidate, "errno", None) if not isinstance(candidate, str) \
            else int(candidate)
        if isinstance(errno_value, int):
            fields["errno"] = errno_value
        winerror = getattr(candidate, "winerror", None)
        if isinstance(winerror, int):
            fields["winerror"] = winerror
    if holder:
        fields["holder"] = str(holder)
    cleaned_blockers = [str(b) for b in (blockers or []) if str(b).strip()]
    if cleaned_blockers:
        fields["blockers"] = cleaned_blockers[:5]
    if not any(fields.get(key) not in (None, "", [], {}) for key in _FAILURE_FIELD_KEYS):
        fields["blockers"] = ["unknown_failure"]
    # D2 统一失败面：status / reason / retryable / hint 一并产出。
    fields["status"] = "failed"
    if stage:
        fields["stage"] = str(stage)
        fields["reason"] = f"回收在 {stage} 阶段失败"
    elif cleaned_blockers:
        fields["reason"] = f"回收失败，阻塞项：{cleaned_blockers[0]}"
    else:
        fields["reason"] = "回收失败"
    fields["retryable"] = True
    fields["hint"] = (
        "回收失败多为句柄/权限占用（Windows 常见 WinError 32）：不要 cd 进待删目录，"
        "释放占用进程后从主工作树重跑回收；数据已由 L2 rescue ref / .doctor-backup 保留"
    )
    return fields


def _residual_registry_path(store_root: Path) -> Path:
    """回收残留登记表路径（与账本同根：``<store_root>/worktree-residual-registry.jsonl``）。"""
    return Path(store_root) / _RESIDUAL_REGISTRY_NAME


def _read_worktree_residual_registry(store_root: Path) -> list[dict[str, Any]]:
    """读回收残留登记表（坏行/缺失/不可读一律跳过，返回 open 条目列表）。

    读取端只认 ``status=open`` 的条目：登记表是**追加式**留痕，人工处置后由人
    把对应行删掉或改 ``status``（doctor 侧对已消失目录自动不再报出）。
    """
    path = _residual_registry_path(store_root)
    entries: list[dict[str, Any]] = []
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return entries
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            entry = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "open") != "open":
            continue
        entries.append(entry)
    return entries


def _register_worktree_residual(
    store_root: Path,
    *,
    task_id: str,
    path: str | Path,
    record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """回收失败**同一次调用**内登记一条 red item（D10-1，action=worktree_residual_manual）。

    旧缺陷：失败只写响应体，``red_items`` 看不到，只能人工翻响应。这里把失败落成
    一条追加式待办，doctor/status 读同一张表即可看到（登记表与账本同根，不新增
    第二真源：条目只保存失败证据与处置指引）。

    幂等：同一 ``(task_id, path)`` 已有 open 条目时不再追加（重复回收同一目录
    不会把待办条数刷高）。

    Args:
        store_root: 共享账本根（与 ``Store`` 同根）。
        task_id: 任务 id。
        path: 回收失败的 worktree 目录。
        record: 失败记录（``residual`` / 降级梯条目）；读取 errno/winerror/
            blockers/holder/error/reason/hint/ladder 等可追字段。

    Returns:
        ``{"registered": bool, "count": int, "entry": dict, "error": str|None}``。
        落盘失败不抛异常（回收主流程不得因登记失败中断），以 ``error`` 留痕。
    """
    record = record or {}
    target = str(path)
    try:
        existing = _read_worktree_residual_registry(store_root)
    except Exception:  # 读取端永不阻断登记（坏表按空表处理）
        existing = []
    for existing_entry in existing:
        if existing_entry.get("task_id") == task_id and existing_entry.get("path") == target:
            return {"registered": False, "duplicate": True,
                    "count": len(existing), "entry": existing_entry, "error": None}
    diagnostics: dict[str, Any] = {
        key: record.get(key)
        for key in _FAILURE_FIELD_KEYS if record.get(key) not in (None, "", [], {})
    }
    if not any(diagnostics.get(key) not in (None, "", [], {})
               for key in _FAILURE_FIELD_KEYS):
        diagnostics = _failure_diagnostics(
            error_text=str(record.get("error") or ""),
            blockers=[str(record.get("ladder") or "recycle_failed")],
            holder=str(record.get("holder") or "") or None,
        )
    entry: dict[str, Any] = {
        "action": RESIDUAL_ACTION,
        "status": "open",
        "task_id": task_id,
        "path": target,
        "doctor_check": "worktree_residual",
        "registered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    for key in ("error", "reason", "hint", "ladder", "cause"):
        value = record.get(key)
        if value not in (None, ""):
            entry[key] = value
    entry.update({
        key: value for key, value in diagnostics.items()
        if key not in _RESIDUAL_ENTRY_META_KEYS
    })
    if "hint" not in entry:
        entry["hint"] = (
            "运行 python .orchd/__main__.py doctor 查看 worktree_residual 项；"
            "释放句柄后重跑回收或按 doctor 指引人工处置"
        )
    try:
        with open(_residual_registry_path(store_root), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
    except OSError as exc:
        return {"registered": False, "count": len(existing), "entry": entry,
                "error": f"{type(exc).__name__}: {exc}"[:300]}
    return {"registered": True, "count": len(existing) + 1, "entry": entry,
            "error": None}



def _cleanup_stale_session_locks(store_root: Path, task_wt_root: Path) -> list[str]:
    """清理 worktree 已不存在的会话锁残留（best-effort）。

    task-workspace-docs-isolation：任务 worktree 终态回收后，其会话锁标记
    （``.session-<wt>.lock`` / ``.session-gate-<wt>.lock``）残留在共享账本根。
    仅清理 worktree 名以 ``task-`` 开头且对应目录已不存在的锁；删除前探活
    flock（他人仍持活锁则跳过，防 flock-unlink 竞态，见
    ``gitops._probe_session_lock_os_active``）。主 worktree 锁
    （``.session.lock`` / ``.session.gate.lock``）不在匹配范围，不触碰。

    Returns:
        已清理的锁文件名清单。
    """
    from orchd.gitops import _probe_session_lock_os_active

    cleaned: list[str] = []
    try:
        for pattern in (".session-*.lock", ".session-gate-*.lock"):
            for p in sorted(store_root.glob(pattern)):
                name = p.name
                if pattern == ".session-*.lock" and name.startswith(".session-gate-"):
                    # review W-17：``.session-*.lock`` 通配也会命中门锁
                    # （``.session-gate-<wt>.lock``），门锁交由专用 pattern 处理，
                    # 避免同一文件在一轮回收里被访问两次。
                    continue
                if name.startswith(".session-gate-"):
                    wt = name[len(".session-gate-"):-len(".lock")]
                elif name.startswith(".session-"):
                    wt = name[len(".session-"):-len(".lock")]
                else:
                    continue
                if not wt.startswith(_TASK_WT_PREFIX):
                    continue  # 仅任务 worktree 维度锁；主 worktree / 其他锁不碰
                if (task_wt_root / wt).exists():
                    continue  # worktree 仍存在 → 活跃，跳过
                if _probe_session_lock_os_active(p).get("active"):
                    continue  # 他人仍持活锁 → 不删（flock-unlink 竞态）
                try:
                    p.unlink()
                    cleaned.append(name)
                except OSError:
                    pass
    except OSError:
        pass
    return cleaned



def _rmtree_force(path: Path) -> bool:
    """删除目录树；Windows 下先清只读属性再删（git 对象文件只读导致 rmtree 失败）。

    task-workspace-docs-isolation：测试残留（如 .pytest-tmp 内 git 仓库）对象文件
    带只读属性，``shutil.rmtree`` 在 Windows 上删除失败（PermissionError WinError 5）。
    onerror 回调清只读后重试单文件删除，其余错误静默跳过。

    Returns:
        ``True`` 目录已不存在（删除成功或本就不存在）。
    """
    from orchd.gitops import _os_delete_tree

    return _os_delete_tree(path)



# task-cont-dirty-worktree-ladder：脏 worktree 五级降级回收。
# L1 干净/仅 ignored → 普通 remove；L2 脏 → 救援提交 + orchd/rescue ref；
# L3 救援失败 → 整目录隔离到 .orchd/.doctor-backup/worktrees/；L4 移动失败 →
# bundle+patch 备份；L5 仍失败 → 原地保留 + manual notice。仅
# discard_uncommitted + discard_confirmed 双旗标（CLI --discard-uncommitted
# --confirm）才允许 force 丢弃；普通 --force-recycle 只删未合并分支。
_RESCUE_REF_PREFIX = "refs/heads/orchd/rescue"
_DIRTY_REFUSAL_MARKER = "modified or untracked"
_DIRTY_FILE_SNAPSHOT_CAP = 50
# task-cont-dirty-ladder-zero-loss（SC1）：ignored 文件分两类——
# 可重建缓存（删了能再生成，不触发脏梯）与用户文件（默认按用户文件处理，
# 触发 L2 救援复制）。判定不了的路径一律按用户文件处理。
_REBUILDABLE_CACHE_DIRS = frozenset({
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "node_modules",
    ".tox",
    ".venv",
    "dist",
    "build",
})
_REBUILDABLE_CACHE_SUFFIXES = (".pyc",)
# L4 镜像文件数上限：超限视为镜像失败（调用方继续 L5，不 rmtree）。
_L4_MIRROR_FILE_CAP = 5000


def _is_rebuildable_cache_path(rel: str) -> bool:
    """ignored 路径是否属于可重建缓存（目录段命中或 ``*.pyc`` 后缀）。"""
    norm = rel.replace("\\", "/").strip()
    if not norm:
        return False
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return False
    if any(p in _REBUILDABLE_CACHE_DIRS for p in parts):
        return True
    return parts[-1].endswith(_REBUILDABLE_CACHE_SUFFIXES)


def _porcelain_path(raw: str) -> str | None:
    """porcelain 行路径解码：去掉引号转义，保留 git 的 ``/`` 分隔、去尾斜杠。"""
    text = raw.strip()
    if not text:
        return None
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        try:
            text = json.loads(text)
        except (ValueError, TypeError):
            # 非 JSON 可解析的引号形态：无法判定 → 去掉引号按用户文件处理。
            text = text[1:-1]
    return text.rstrip("/") or None


def _wt_dirty_snapshot(wt_path: Path) -> dict[str, Any] | None:
    """worktree 脏快照（porcelain v1，含 untracked 与 ignored）。

    清单来源：
    ``git status --porcelain=v1 --ignored=matching --untracked-files=all``。
    输出区分 tracked 改动、untracked、ignored 缓存与 ignored 用户文件；
    无法判定属于哪类的 ignored 路径一律归入用户文件。

    Returns:
        结构化快照；``None`` = status 不可得（git 失败/超时）。
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(wt_path), "status", "--porcelain=v1",
             "--ignored=matching", "--untracked-files=all"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return None
    if proc.returncode != 0:
        return None
    tracked: list[str] = []
    untracked: list[str] = []
    ignored: list[str] = []
    for line in (proc.stdout or "").splitlines():
        if not line.strip():
            continue
        code = line[:2]
        rel = _porcelain_path(line[3:])
        if rel is None:
            continue
        if code == "??":
            untracked.append(rel)
        elif code.strip() == "!!":
            ignored.append(rel)
        else:
            tracked.append(rel)
    cache_ignored = [p for p in ignored if _is_rebuildable_cache_path(p)]
    user_ignored = [p for p in ignored if not _is_rebuildable_cache_path(p)]
    files = (tracked + untracked + ignored)[:_DIRTY_FILE_SNAPSHOT_CAP]
    return {
        "ok": True,
        "tracked": tracked,
        "untracked": untracked,
        "ignored": ignored,
        "cache_ignored": cache_ignored,
        "user_ignored": user_ignored,
        "files": files,
        # 仅缓存 ignored 不触梯；tracked / untracked / ignored 用户文件均判脏。
        "dirty": bool(tracked) or bool(untracked) or bool(user_ignored),
    }


def _wt_dirty_files(wt_path: Path) -> list[str] | None:
    """worktree 脏文件快照（兼容入口，含 ignored；截断到 50 条用于留痕）。

    Returns:
        非空列表 = 有未提交改动或 ignored 文件（含缓存）；空列表 = 干净；
        ``None`` = status 不可得（git 失败/超时），调用方回退 stderr 归因。
    """
    snapshot = _wt_dirty_snapshot(wt_path)
    if snapshot is None:
        return None
    return snapshot["files"]


def _ladder_timestamp() -> str:
    """UTC 时间戳（ref/目录名安全形态），同一秒内多次调用也保持单调可读。"""
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _rescue_ref_name(task_id: str) -> str:
    """L2 救援 ref 名：refs/heads/orchd/rescue/<task_id>-<UTC>。"""
    return f"{_RESCUE_REF_PREFIX}/{task_id}-{_ladder_timestamp()}"


def _backup_root(stable_wt: Path) -> Path:
    """隔离/备份桶根：<主工作树>/.orchd/.doctor-backup/worktrees/。"""
    return Path(stable_wt) / ".orchd" / ".doctor-backup" / "worktrees"


def _l2_rescue_commit(
    stable_wt: Path,
    wt_path: Path,
    task_id: str,
    recycle_log: list[dict[str, Any]],
) -> dict[str, Any]:
    """L2：脏工作区救援提交（纯 plumbing，不动 HEAD / 任务分支 / 工作区文件）。

    临时索引（``GIT_INDEX_FILE`` 指向系统临时目录，不触碰 worktree 自身 index）
    ``read-tree HEAD`` 播种 → ``add -A`` 收编改动与 untracked（ignored 除外）→
    ``write-tree`` → ``commit-tree -p HEAD`` → ``update-ref`` 写入
    ``refs/heads/orchd/rescue/<task_id>-<UTC>``。此后 ``--force`` 移除不再丢数据。
    任一步失败即整体失败（返回 ``ok=False``），调用方降级 L3。
    """
    fd, tmp_index = tempfile.mkstemp(prefix="orchd-rescue-", suffix=".index")
    os.close(fd)
    ref = _rescue_ref_name(task_id)
    env = dict(os.environ)
    env["GIT_INDEX_FILE"] = tmp_index

    def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            argv, cwd=str(cwd), capture_output=True, encoding="utf-8",
            errors="replace", timeout=30, env=env,
        )

    def _err(proc: subprocess.CompletedProcess) -> str:
        return ((proc.stderr or "") or (proc.stdout or "")).strip()[:300]

    def _fail(stage: str, error: str) -> dict[str, Any]:
        """L2 救援失败分支：附可追诊断字段（errno/winerror/blockers，D10-1）。

        git 失败没有 errno（只有 stderr），故 blockers 记阶段名，保证响应里
        ``blockers`` 非空、失败点可定位。
        """
        return {"ok": False, "error": error, "ref": ref,
                **_failure_diagnostics(
                    error_text=error, blockers=[stage], stage=stage)}

    try:
        head = _run(["git", "rev-parse", "--verify", "HEAD"], wt_path)
        if head.returncode != 0:
            return _fail("l2_rescue_commit:rev_parse_head", _err(head))
        read_tree = _run(["git", "read-tree", "HEAD"], wt_path)
        if read_tree.returncode != 0:
            return _fail("l2_rescue_commit:read_tree", _err(read_tree))
        add = _run(["git", "add", "-A", "--", "."], wt_path)
        if add.returncode != 0:
            return _fail("l2_rescue_commit:add", _err(add))
        wtree = _run(["git", "write-tree"], wt_path)
        if wtree.returncode != 0:
            return _fail("l2_rescue_commit:write_tree", _err(wtree))
        tree = (wtree.stdout or "").strip()
        msg = (
            f"orchd rescue: preserve uncommitted changes of {task_id} "
            f"before worktree recycle"
        )
        cmt = _run(["git", "commit-tree", tree, "-p", "HEAD", "-m", msg], wt_path)
        if cmt.returncode != 0:
            return _fail("l2_rescue_commit:commit_tree", _err(cmt))
        commit = (cmt.stdout or "").strip()
        upd = _run(["git", "update-ref", ref, commit], stable_wt)
        if upd.returncode != 0:
            return _fail("l2_rescue_commit:update_ref", _err(upd))
        return {"ok": True, "ref": ref, "commit": commit}
    except (subprocess.SubprocessError, FileNotFoundError, OSError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300],
                "ref": ref,
                **_failure_diagnostics(exc, blockers=["l2_rescue_commit:exception"])}
    finally:
        try:
            os.unlink(tmp_index)
        except OSError:
            pass


def _l2_backup_root(backup_root: Path, task_id: str) -> Path:
    """L2 用户 ignored 文件救援目录：``<backup_root>/<task>-<UTC>-l2-files/``。"""
    target = backup_root / f"{task_id}-{_ladder_timestamp()}-l2-files"
    while target.exists():  # 同秒碰撞：后缀化，绝不嵌套进已有桶
        target = target.with_name(f"{target.name}-{os.getpid() % 10000:04d}")
    return target


def _l2_backup_ignored_files(
    wt_path: Path,
    backup_root: Path,
    task_id: str,
    rel_paths: list[str],
) -> dict[str, Any]:
    """L2：在 ``git worktree remove --force`` 前复制 ignored 用户文件。

    保留相对路径（目录条目整棵 copytree，文件条目 copy2）；复制失败即
    ``ok=False``——调用方不得 force remove，必须降级 L3 整目录隔离。
    """
    target = _l2_backup_root(backup_root, task_id)
    copied: list[str] = []
    failed: list[str] = []
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            "ok": False,
            "dir": str(target),
            "copied": copied,
            "failed": failed,
            "error": f"{type(exc).__name__}: {exc}"[:300],
            **_failure_diagnostics(exc, blockers=["l2_backup_ignored_files:mkdir"]),
        }
    for rel in rel_paths:
        src = wt_path / rel
        dst = target / rel
        try:
            if src.is_dir():
                shutil.copytree(str(src), str(dst))
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(src), str(dst))
            else:
                # 符号链接 / 已消失 / 非普通文件：无法判定 → 按失败处理。
                failed.append(f"{rel}: not_regular_file")
                continue
        except (OSError, shutil.Error) as exc:
            failed.append(f"{rel}: {type(exc).__name__}: {exc}"[:300])
            continue
        copied.append(rel)
    result: dict[str, Any] = {
        "ok": not failed,
        "dir": str(target),
        "copied": copied,
        "failed": failed,
        "error": (f"copy_failed: {failed[0]}"[:300] if failed else None),
    }
    if failed:
        # D10-1：复制失败同样要能「谁占了什么」——failed 清单即 blockers，
        # 首项相对路径即已知占用者/失败文件（holder）。成功路径不加噪声字段。
        result.update(_failure_diagnostics(
            error_text=failed[0],
            blockers=failed,
            holder=failed[0].split(":", 1)[0],
            stage="l2_backup_ignored_files",
        ))
    return result


def _l3_isolate_dir(wt_path: Path, backup_root: Path, task_id: str) -> dict[str, Any]:
    """L3：整目录隔离——把 worktree 目录原样搬进备份桶（同卷 rename 优先）。

    搬走后对 recorded path 而言目录已消失，``git worktree prune``（调用方执行）
    即可收敛陈旧登记；目录内容逐字节保留、可人工回捞。
    """
    target = backup_root / f"{task_id}-{_ladder_timestamp()}"
    while target.exists():  # 同秒碰撞：后缀化，绝不嵌套进已有桶
        target = target.with_name(f"{target.name}-{os.getpid() % 10000:04d}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(wt_path), str(target))
        return {"ok": True, "target": target}
    except (OSError, shutil.Error) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300],
                "target": target,
                # D10-1：Windows 句柄占用（WinError 32）在此暴露 winerror，
                # POSIX 暴露 errno；两者皆无时 blockers 兜底非空。
                **_failure_diagnostics(
                    exc if isinstance(exc, OSError) else None,
                    error_text=str(exc),
                    blockers=["l3_isolate_dir:move"],
                    holder=str(wt_path.name),
                )}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    """字节级 sha256（task-worktree-mutation-guard：diff patch 备份校验用）。"""
    return hashlib.sha256(data).hexdigest()


def _l4_mirror_files(
    wt_path: Path,
    backup_dir: Path,
    rel_paths: list[str],
) -> dict[str, Any]:
    """L4：把 untracked + ignored 用户文件镜像到 ``<backup>/files/``。

    同步产出 ``manifest.json``（相对路径 / 大小 / sha256）。镜像失败或文件数
    超过 ``_L4_MIRROR_FILE_CAP`` 即 ``ok=False``——调用方不得 rmtree，继续 L5。
    """
    files_root = backup_dir / "files"
    manifest: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        files_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            "ok": False,
            "files_dir": None,
            "manifest": None,
            "entries": [],
            "errors": [f"{type(exc).__name__}: {exc}"[:300]],
            **_failure_diagnostics(exc, blockers=["l4_mirror_files:mkdir"]),
        }

    cap_exceeded = False

    def _mirror_one(rel: str) -> None:
        nonlocal cap_exceeded
        if cap_exceeded:
            return
        if len(manifest) >= _L4_MIRROR_FILE_CAP:
            cap_exceeded = True
            errors.append(
                f"mirror_file_cap_exceeded(>{_L4_MIRROR_FILE_CAP}): {rel}"[:300])
            return
        src = wt_path / rel
        dst = files_root / rel
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src), str(dst))
            manifest.append({
                "path": rel.replace("\\", "/"),
                "size": dst.stat().st_size,
                "sha256": _sha256_file(dst),
            })
        except (OSError, shutil.Error) as exc:
            errors.append(f"{rel}: {type(exc).__name__}: {exc}"[:300])

    for rel in rel_paths:
        src = wt_path / rel
        if src.is_symlink():
            # 设计 §6.5：非普通文件、符号链接不碰；跳过并留痕，不阻断镜像。
            continue
        if src.is_dir():
            for dirpath, _dirnames, filenames in os.walk(str(src)):
                for name in filenames:
                    child = Path(dirpath) / name
                    if child.is_symlink():
                        continue
                    _mirror_one(child.relative_to(wt_path).as_posix())
        elif src.is_file():
            _mirror_one(rel.replace("\\", "/"))
        else:
            # 快照里有、落盘已消失：无法判定 → 镜像失败（保守，不删）。
            errors.append(f"{rel}: missing_at_mirror_time")

    manifest_path = backup_dir / "manifest.json"
    try:
        manifest_path.write_text(
            json.dumps(
                {"file_count": len(manifest), "files": manifest},
                ensure_ascii=False, indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        errors.append(f"manifest.json: {type(exc).__name__}: {exc}"[:300])
        manifest_path = None  # type: ignore[assignment]

    result: dict[str, Any] = {
        "ok": not errors,
        "files_dir": str(files_root),
        "manifest": str(manifest_path) if manifest_path else None,
        "entries": manifest,
        "errors": errors,
    }
    if errors:
        # D10-1：镜像失败列出 blockers（失败文件清单前 5 项）+ 首个失败文件
        # 作 holder；errno/winerror 需要从错误文本解析（copy2 的 PermissionError
        # 已被压成字符串，此处按文本还原 code）。
        result.update(_failure_diagnostics(
            error_text=errors[0],
            blockers=errors,
            holder=errors[0].split(":", 1)[0],
            stage="l4_mirror_files",
        ))
    return result
