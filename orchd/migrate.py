"""lessons 运行时搬迁（模块名保留；**不是任务 schema 迁移入口**）。

orchd 1.7 只接受 ``schema_version=3``（design/orchd-v17-v3-baseline-design.md D1/D2）：
任务 schema 迁移 API（版本常量 / 迁移函数 / 版本报告）与 CLI 迁移入口
（``orchd migrate`` / ``orchd upgrade``）均已删除，不导入、不升级、不回退 v1/v2
任务定义；旧 master 只由结构校验给出明确 E003 失败。

保留本模块名（不删模块）是为了不改变 ``.orchd/shared/deps.json`` 的模块边与
依赖图生成输入。本模块只承载与任务 schema 无关的 lessons 运行时搬迁：
container 布局下账本根经 ``resolve_store_dir`` 重定向到共享运行时根，flat 时代
写在 ``<main>/.orchd`` 下的 lessons 两文件是旧布局孤儿，由
:func:`migrate_lessons_to_runtime` 幂等迁入运行时根。

本模块顶层仅依赖标准库（orchd 侧依赖一律函数内惰性导入）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# lessons 运行时迁移（task-lessons-runtime-migrate-observe）
# ---------------------------------------------------------------------------
# 背景：container 布局下账本根经 resolve_store_dir 重定向到共享运行时根，
# lessons 读写早已落到运行时根；flat 时代写在 <main>/.orchd 下的两文件遂成
# 旧布局孤儿——开关名义开启、lookup 恒为 0。本函数把旧布局两文件幂等迁入
# 运行时根：目标缺失则原样迁入；目标已存在则只追加缺失行（不覆盖存量、保留
# 源行序）；成功后删除源文件（遗留即消除，可重放）。
# 真实孤儿实例（main/.orchd 42 行测试夹具）已由用户裁决删除（存档与 sha256
# 见任务 notes），此处仅通用通道，不含数据清理。

# 迁移视图表（lessons 两文件名）。canonical 运行时清单是
# doctor._RUNTIME_STATE_FILES（nogit 侧别名引用，单一真源）；此处二元组仅为
# 本通道的文件视图，不另立运行时清单（test_nogit_changedet 负控制只扫
# 7 成员枚举字面量，二元组不在其列）。
_LESSON_RUNTIME_FILES = ("lessons.jsonl", "lessons.staged.jsonl")


def _lessons_same_path(src: Path, dst: Path) -> bool:
    """源与目标是否为同一文件（flat 无重定向时恒真，调用方提前短路）。"""
    try:
        return src.resolve() == dst.resolve()
    except OSError:
        return src == dst


def _migrate_lessons_files(
    orchd_dir: Path, store_dir: Path, dry_run: bool
) -> tuple[list[dict[str, Any]], bool]:
    """迁移两文件的无锁内核（调用方须已持 lessons 锁，见下）。"""
    files: list[dict[str, Any]] = []
    changed = False
    for name in _LESSON_RUNTIME_FILES:
        src = orchd_dir / name
        dst = store_dir / name
        if _lessons_same_path(src, dst):
            files.append({"file": name, "status": "same_path"})
            continue
        if not src.is_file():
            files.append({"file": name, "status": "absent"})
            continue
        try:
            raw = src.read_text(encoding="utf-8")
        except OSError as exc:
            files.append({
                "file": name,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue
        # 逐行原样搬运（含损坏行）：行序即源序，reader 侧跳过语义不变。
        src_lines = [ln for ln in raw.splitlines() if ln.strip()]
        if not dst.is_file():
            if src_lines and not dry_run:
                store_dir.mkdir(parents=True, exist_ok=True)
                from orchd.ledger import _write_bytes_atomic

                _write_bytes_atomic(dst, src.read_bytes())
            if not dry_run:
                try:
                    src.unlink(missing_ok=True)
                except OSError as exc:
                    files.append({
                        "file": name,
                        "status": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                    continue
            files.append({
                "file": name,
                "status": "migrated" if src_lines else "empty_src_removed",
                "moved": len(src_lines),
                "skipped_existing": 0,
            })
            changed = True
            continue
        try:
            dst_text = dst.read_text(encoding="utf-8")
        except OSError as exc:
            files.append({
                "file": name,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue
        seen = {
            ln.strip() for ln in dst_text.splitlines() if ln.strip()
        }
        fresh = [ln for ln in src_lines if ln.strip() not in seen]
        if fresh and not dry_run:
            prefix = "" if (not dst_text or dst_text.endswith("\n")) else "\n"
            with open(dst, "a", encoding="utf-8") as f:
                f.write(prefix + "\n".join(fresh) + "\n")
        if not dry_run:
            try:
                src.unlink(missing_ok=True)
            except OSError as exc:
                files.append({
                    "file": name,
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                })
                continue
        files.append({
            "file": name,
            "status": "merged" if fresh else "already_present",
            "moved": len(fresh),
            "skipped_existing": len(src_lines) - len(fresh),
        })
        changed = True
    return files, changed


def migrate_lessons_to_runtime(
    orchd_dir: Path | str, dry_run: bool = False
) -> dict[str, Any]:
    """把旧布局经验库迁入运行时根（幂等、目标已存在不覆盖、保留原行序）。

    只在账本根重定向生效时扫描（container / ORCHD_HOME；flat 下源即运行
    时，返回 scanned=False 零操作）。持 lessons 锁执行（与 stage/review
    同锁，消除并发窗口；拿不到锁即 reason=lock_busy 跳过，绝不阻塞）。

    Args:
        orchd_dir: 主工作树 .orchd 目录（旧布局源）。
        dry_run: 只算计划，不写目标、不删源。

    Returns:
        JSON 可序列化摘要：{orchd_dir/store_dir/scanned/changed/dry_run/
        files:[{file/status/moved/skipped_existing}]}；未扫描时附 reason。
    """
    # 顶层保持纯标准库（模块契约）：orchd 依赖一律函数内惰性导入（lessons.py
    # _resolve_runtime 同模式——复用 resolve_store_dir 唯一事实源，不另立
    # 账本根解析）。
    from orchd.ledger import resolve_store_dir

    orchd_path = Path(orchd_dir)
    try:
        store_path = Path(resolve_store_dir(orchd_path))
    except Exception as exc:
        return {
            "orchd_dir": str(orchd_path),
            "store_dir": None,
            "scanned": False,
            "changed": False,
            "dry_run": dry_run,
            "reason": f"store_dir_unresolvable: {type(exc).__name__}: {exc}",
        }
    try:
        redirected = store_path.resolve() != orchd_path.resolve()
    except OSError:
        redirected = store_path != orchd_path
    if not redirected:
        return {
            "orchd_dir": str(orchd_path),
            "store_dir": str(store_path),
            "scanned": False,
            "changed": False,
            "dry_run": dry_run,
            "reason": "flat_no_redirect",
        }
    try:
        from orchd.errors import OrchdError
        from orchd.lessons import LOCK_TIMEOUT_S
        from orchd.lockfile import ExclusiveFileLock
    except ImportError as exc:
        return {
            "orchd_dir": str(orchd_path),
            "store_dir": str(store_path),
            "scanned": False,
            "changed": False,
            "dry_run": dry_run,
            "reason": f"lock_import_failed: {exc}",
        }
    lock = ExclusiveFileLock(store_path / "lessons.lock")
    try:
        lock.acquire(blocking=False, timeout_s=LOCK_TIMEOUT_S)
    except OrchdError:
        return {
            "orchd_dir": str(orchd_path),
            "store_dir": str(store_path),
            "scanned": True,
            "changed": False,
            "dry_run": dry_run,
            "reason": "lock_busy",
        }
    try:
        files, changed = _migrate_lessons_files(
            orchd_path, store_path, dry_run
        )
    finally:
        lock.release()
    return {
        "orchd_dir": str(orchd_path),
        "store_dir": str(store_path),
        "scanned": True,
        "changed": changed,
        "dry_run": dry_run,
        "files": files,
    }
