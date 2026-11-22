"""残留处置：桶内唯一落点分配、目录移入备份区、文件移入备份区。"""

from __future__ import annotations

from typing import Any
from pathlib import Path
import os
import shutil

from orchd.doctor.residue import _classify_residual_dir


# 同名冲突时递增后缀的上限；耗尽即结构化失败，绝不覆盖桶内既有内容。
_MAX_DEST_SUFFIX = 1000


def reserve_unique_dest(backup_root: Path, rel: Path,
                        *, reserve_file: bool = False) -> Path:
    """在备份桶内为 ``rel`` 分配唯一落点（auto-clean 命名去重单一真源）。

    旧实现以 ``int(time.time())`` 作同名后缀：同一轮 auto_clean 内多个同名
    ``__pycache__`` 落在同一秒，得到完全相同的 ``__pycache__-<ts>``，
    ``shutil.move`` 随即报 already exists 并 fail-closed 保留源。这里改为
    ``-1`` / ``-2`` / … 递增后缀，与桶内既有文件/目录做精确判重。

    - ``reserve_file=True``：以 ``O_CREAT|O_EXCL`` 原子占位空文件（**文件源**），
      随后 ``shutil.move`` 只覆盖本函数刚创建的空占位，不会覆盖桶内既有回收物；
      move 失败时调用方须 ``unlink`` 释放占位。
    - ``reserve_file=False``：只返回尚不存在的路径（**目录源**）。目录源不能
      占位成已存在的实体，否则 ``shutil.move`` 会把源目录移进目标目录内部，
      退化成 ``__pycache__-N/__pycache__`` 嵌套。
    - 两种模式都要求调用方持账本锁串行执行（``auto_clean`` / ``doctor --fix``
      均满足），故「分配不存在的名字」不存在并发抢占窗口。

    Raises:
        RuntimeError: 递增 1000 次仍无空位（调用方按 fail-closed 降级）。
    """
    base = backup_root / rel
    base.parent.mkdir(parents=True, exist_ok=True)
    for index in range(_MAX_DEST_SUFFIX):
        candidate = (base if index == 0
                     else base.with_name(f"{base.name}-{index}"))
        if reserve_file:
            try:
                os.close(os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            except FileExistsError:
                continue
            return candidate
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"备份桶内无法为 {rel} 分配唯一落点")


def _blockers(path: Path) -> list[str]:
    """列出目录内疑似持有句柄的锁文件（Windows 占用定位线索，best-effort）。"""
    try:
        return [str(p) for p in path.rglob("*")
                if p.is_file() and p.name.endswith(".lock")][:20]
    except OSError:
        return []


def _dispose_residual_dir(path: Path,
                          backup_root: Path) -> tuple[bool, dict[str, Any]]:
    """处置残留任务目录：先移入备份区（可回滚），含真实内容则拒绝处置（DR-3）。

    顺序：① :func:`_classify_residual_dir` 分级——``has_content`` 直接拒绝（不删也
    不移），由调用方归入人工处置档；② ``empty`` / ``junk_only`` 先 ``shutil.move``
    到 :func:`reserve_unique_dest` 分配的唯一落点（可回滚，且完全避开递归删除）。

    NEW-DR3（task-doctor-fail-open-blindspots）：搬移失败（跨设备 copy+rm 中途
    失败等）→ 显式标记失败并保留源，**绝不**降级为 ``_rmtree_force`` 强删——
    否则源已删、备份残缺，宣称的「可回滚」失真。Windows 句柄占用等搬移失败
    同样走失败标记（留待下轮/人工），不静默强删。

    Args:
        path: 待处置的残留目录。
        backup_root: 备份落点目录（调用方给出，按轮分桶）。

    Returns:
        ``(ok, record)``：``ok=True`` 时 record 含 ``path`` / ``disposition``
        （``moved_to_backup``）与 ``backup``；``ok=False`` 时 record 含
        ``path`` / ``error`` 与原因（``move_failed=True`` + ``source_preserved``
        标记源是否仍存在）。不抛异常（调用方按处置档归类）。
    """
    content = _classify_residual_dir(path)
    if content == "has_content":
        return False, {
            "path":
            str(path),
            "content":
            content,
            "status": "skipped",
            "reason": "has_content",
            "error": ("含非杂项内容（疑似真实工作残留）——拒绝自动删除；"
                      "请人工确认后处置（确认无用可手工移入 .doctor-backup 或删除）"),
            # D2 统一失败面：拒绝处置 ≠ 可重试；人工确认后才可再跑。
            "error_text": "has_content",
            "blockers": ["has_content"],
            "retryable": False,
            "hint": "确认内容无用后手工移入 .doctor-backup 或删除；引擎不做强删",
        }
    try:
        dest = reserve_unique_dest(backup_root, Path(path.name))
        shutil.move(str(path), str(dest))
        return True, {
            "path": str(path),
            "content": content,
            "backup": str(dest),
            "disposition": "moved_to_backup",
        }
    except (OSError, RuntimeError) as exc:
        return False, {
            "path": str(path),
            "content": content,
            "status": "failed",
            "error": (f"备份迁移失败（{type(exc).__name__}: {exc}）——源已保留，"
                      "未执行强删；请人工确认后处置"),
            "errno": getattr(exc, "errno", None),
            "winerror": getattr(exc, "winerror", None),
            "blockers": _blockers(path),
            "hint": "释放占用句柄后重跑 doctor --fix；勿直接 force 丢弃",
            "move_failed": True,
            "reason": "backup_move_failed",
            "retryable": True,
            "source_preserved": path.exists(),
        }


def _dispose_file_to_backup(path: Path, backup_root: Path,
                            project_root: Path) -> tuple[bool, dict[str, Any]]:
    """单文件整份搬入备份桶（``action=move_to_backup`` 的执行体，可回滚）。

    与通用 ``delete`` 档（:func:`_doctor_fix_impl` 内 copy2 后删除）的差别是**副本
    份数**：move 全程只有一份内容存在（先在桶内、后源消失），copy2 则先落两份。
    陈旧提案草稿属准入产物、注册前含独立信息量（草稿正文尚未入库，``.orchd/*`` 被
    gitignore），不得出现「备份未写成而源已删」的窗口，也不得落到 :func:`_safe_delete`
    的降级重命名（那会把内容推进系统 temp 的 ``orchd-trash-*``，脱离 ``.doctor-backup``
    既有保留期——本桶由 :func:`_prune_stale_backups` 收敛，不新造无界目录）。

    落点保持相对 ``project_root`` 的路径结构，同名冲突由
    :func:`reserve_unique_dest` 以原子占位 + 递增后缀解决。搬移失败
    （OSError，含跨设备 copy+rm 中途失败）→ 释放占位、显式失败 + ``source_preserved``，
    绝不降级强删（NEW-DR3 同语义）。

    Args:
        path: 待搬移文件。
        backup_root: 桶内基准目录（调用方按轮分桶给出）。
        project_root: 相对路径基准。

    Returns:
        ``(ok, record)``：``ok=True`` 时 record 含 ``path`` / ``backup`` /
        ``disposition=moved_to_backup``；``ok=False`` 时含 ``error`` +
        ``move_failed`` + ``source_preserved``。不抛异常。
    """
    try:
        try:
            rel = path.relative_to(project_root)
        except ValueError:
            rel = Path(path.name)
        dest = reserve_unique_dest(backup_root, rel, reserve_file=True)
        try:
            shutil.move(str(path), str(dest))
        except OSError:
            dest.unlink(missing_ok=True)  # 释放占位；源仍在，交给上层 move_failed
            raise
        return True, {
            "path": str(path),
            "backup": str(dest),
            "disposition": "moved_to_backup",
        }
    except (OSError, RuntimeError) as exc:
        return False, {
            "path": str(path),
            "status": "failed",
            "error": (f"备份迁移失败（{type(exc).__name__}: {exc}）——源已保留，"
                      "未执行强删；请人工确认后处置"),
            "errno": getattr(exc, "errno", None),
            "winerror": getattr(exc, "winerror", None),
            "blockers": _blockers(path.parent),
            "hint": "释放占用句柄后重跑 doctor --fix；勿直接 force 丢弃",
            "move_failed": True,
            "reason": "backup_move_failed",
            "retryable": True,
            "source_preserved": path.exists(),
        }
