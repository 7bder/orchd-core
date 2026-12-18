"""review merge 材料化执行叶域（自 merge_run.py 拆出）。"""
from __future__ import annotations
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import os
import shutil
import subprocess
from orchd import surfaces
from orchd.errors import ErrorCode, OrchdError
from orchd.gitops import main_worktree_root
from orchd.gitops.subproc import describe_failure, hint_for, human_reason
from orchd.lockfile import ExclusiveFileLock
from orchd.surface_assembly import LOCK_REL as SURFACE_LOCK_REL
from orchd.surface_assembly import assert_not_task_branch
from orchd.surface_writer import write_bytes_surface, write_text_surface
from orchd.surfaces_delta import DeltaError
MATERIALIZE_RULE = "surface_materialize"
MATERIALIZE_RECORD_NAME = "surface-materialize.json"
MATERIALIZE_RECORD_LIMIT = 50

def _wrap(name):
    def call(*a, **k):
        from orchd.review import merge_run as _m
        return getattr(_m, name)(*a, **k)
    return call

_generate_deps_conventions_body = _wrap("_generate_deps_conventions_body")
_generate_docs_artifacts = _wrap("_generate_docs_artifacts")
_materialize_census = _wrap("_materialize_census")
_materialize_deps = _wrap("_materialize_deps")
_materialize_hooks_dir = _wrap("_materialize_hooks_dir")
_read_bytes = _wrap("_read_bytes")
_refresh_deps_conventions = _wrap("_refresh_deps_conventions")
_snapshot_delta_files = _wrap("_snapshot_delta_files")
materialize_entries = _wrap("materialize_entries")
_head_sha = _wrap("_head_sha")
_rollback_generated_artifact = _wrap("_rollback_generated_artifact")
_untrack_regression_evidence = _wrap("_untrack_regression_evidence")

@dataclass(frozen=True)
class MaterializeEntry:
    """merge 点单个物的材料化登记项（面名 + 主产物 + 材料化实现类别）。"""

    face: str
    artifact: str
    kind: str  # docsgen | deps | census
    delta_dir: str = ""
    generator: str = ""
    materialize: str = ""
    companions: tuple[str, ...] = ()

def _record_materialize(root: Path, task_id: str, outcomes: list[dict[str, Any]]) -> None:
    """把本次 merge 物化结果写到运行时记录（status --audit-merge 可回看）。

    记录落在账本根（gitignored 运行态），保留最近
    :data:`MATERIALIZE_RECORD_LIMIT` 条；写失败不影响 merge 结果——真实生成物
    已提交，审计面 best-effort。
    """
    from orchd.ledger import resolve_store_dir
    from orchd.surface_writer import DOCS_JSON, write_json_surface

    try:
        store_root = Path(resolve_store_dir(root / ".orchd"))
    except Exception:  # noqa: BLE001 - 无账本目录时不写审计面
        return
    path = store_root / MATERIALIZE_RECORD_NAME
    try:
        existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        existing = {}
    records = [
        item for item in (existing.get("records") or []) if isinstance(item, dict)
    ]
    records.append({"task_id": task_id, "head": _head_sha(root), "surfaces": outcomes})
    try:
        write_json_surface(
            path,
            {"schema_version": 1, "records": records[-MATERIALIZE_RECORD_LIMIT:]},
            format=DOCS_JSON,
        )
    except Exception:  # noqa: BLE001 - 审计记录失败不改变 merge 结果
        return

def _commit_materialize(
    root: Path, entry: MaterializeEntry, task_id: str, paths: list[str]
) -> None:
    """单面一次提交：``chore(surface): materialize <face> (<task_id>)``。"""
    unique = sorted({path for path in paths if path})
    if not unique:
        return
    present = [path for path in unique if (root / path).exists()]
    removed = [path for path in unique if not (root / path).exists()]
    if present:
        subprocess.run(
            ["git", "-C", str(root), "add", "-A", "--", *present],
            check=True, capture_output=True, timeout=30,
        )
    if removed:
        # 已并入的增量由生成器删除：只清索引，未跟踪路径由 --ignore-unmatch 兜底。
        subprocess.run(
            ["git", "-C", str(root), "rm", "--cached", "--ignore-unmatch", "--", *removed],
            check=True, capture_output=True, timeout=30,
        )
    staged = subprocess.run(
        ["git", "-C", str(root), "diff", "--cached", "--name-only", "-z"],
        check=True, capture_output=True, text=True, encoding="utf-8", timeout=30,
    ).stdout.split("\0")
    # ``-z``：NUL 分隔、路径逐字节不做引号转义（非 ASCII 生成物在默认
    # core.quotepath 下行式解析会失配 → 物化提交漏 target）。
    targets = [path for path in unique if path in {item for item in staged if item.strip()}]
    if not targets:
        return
    env = dict(os.environ)
    env[surfaces.ENGINE_MATERIALIZE_ENV] = entry.face
    hooks_dir = _materialize_hooks_dir(root, task_id)
    try:
        subprocess.run(
            ["git", "-C", str(root), "-c",
             f"core.hooksPath={hooks_dir}", "commit", "-m",
             f"chore(surface): materialize {entry.face} ({task_id})", "--", *targets],
            check=True, capture_output=True, timeout=30, env=env,
        )
    finally:
        shutil.rmtree(hooks_dir, ignore_errors=True)

def _rollback_materialize(
    root: Path, paths: list[str], backups: dict[str, bytes]
) -> list[str]:
    """回滚本次面 materialize 的生成物与索引；返回失败明细（空 = 回滚完整）。"""
    unique = sorted({path for path in paths if path})
    if not unique:
        return []
    errors: list[str] = []
    try:
        subprocess.run(
            ["git", "-C", str(root), "reset", "-q", "--", *unique],
            capture_output=True, timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 - 索引回滚失败留痕，继续恢复工作树
        errors.append(f"git reset: {type(exc).__name__}: {exc}")
    for rel in unique:
        try:
            if rel in backups:
                target = Path(root) / rel
                write_bytes_surface(target, backups[rel])
            else:
                _rollback_generated_artifact(Path(root), rel)
        except Exception as exc:  # noqa: BLE001 - 单路径回滚失败汇总上报
            errors.append(f"{rel}: {type(exc).__name__}: {exc}")
    return errors

def _materialize_error(
    entry: MaterializeEntry,
    task_id: str,
    exc: Exception,
    rollback_errors: list[str],
) -> OrchdError:
    """结构化失败：沿用既有错误码，details 记录面/生成物/回滚结果（可审计 JSON）。

    task-materialize-failure-diagnostics：子进程失败（``CalledProcessError`` /
    ``TimeoutExpired``）额外携带 :func:`orchd.gitops.subproc.describe_failure` 的
    结构化描述——历史实现只写 ``f"{类型}: {exc}"``，而 ``CalledProcessError.__str__``
    不含 stderr，导致「hook 拒绝 / 索引锁 / 超时」在 error JSON 里无法区分。
    """
    desc = (
        describe_failure(exc)
        if isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired))
        else None
    )
    context = {
        "rule": MATERIALIZE_RULE,
        "face": entry.face,
        "artifact": entry.artifact,
        "task_id": task_id,
        "reason": getattr(exc, "reason", "") or type(exc).__name__,
        "error": f"{type(exc).__name__}: {exc}",
        "rollback_ok": not rollback_errors,
        "rollback_errors": rollback_errors,
        "hint": (desc and hint_for(desc))
        or "merge 已完成且不回滚；本次生成物已回滚，修复后重试 review merge",
    }
    if desc is not None:
        context.update(desc)
    if isinstance(exc, OrchdError):
        return OrchdError(exc.code, exc.message, [*exc.details, context])
    if isinstance(exc, DeltaError):
        return OrchdError(ErrorCode.E007, exc.message, [*exc.details(), context])
    from orchd.guards.census import CensusWriteBlocked

    if isinstance(exc, CensusWriteBlocked):
        return OrchdError(
            ErrorCode.E039,
            f"census materialize 失败：{exc}",
            [
                {
                    "rule": "census",
                    "raised": list(exc.raised),
                    "new_over": list(exc.new_over),
                },
                context,
            ],
        )
    readable = human_reason(desc) if desc is not None else str(exc)
    return OrchdError(ErrorCode.E007, f"materialize 失败（{entry.face}）：{readable}", [context])

def _materialize_entry(
    root: Path,
    task_id: str,
    entry: MaterializeEntry,
    *,
    generated: dict[str, str] | None = None,
    engine_repo: bool = False,
    degraded: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """材料化单个面（幂等；内容无变化不写盘不提交）。

    ``degraded`` 非空列表时，零增量快照漂移追加一条
    ``{"guard": "deps_snapshot_drift", ...}``（AC3 指定的既有留痕通道）。
    """
    written: list[str] = []
    deleted: list[str] = []
    backups: dict[str, bytes] = {}
    census_delta: dict[str, Any] | None = None
    conventions_refreshed = False
    try:
        if entry.kind == "docsgen":
            expected = (generated or {})[entry.artifact]
            target = root / entry.artifact
            current = target.read_text(encoding="utf-8") if target.is_file() else None
            if current != expected:
                write_text_surface(target, expected)
                written.append(entry.artifact)
        elif entry.kind == "deps":
            backups = _snapshot_delta_files(root, entry.delta_dir)
            for companion in entry.companions:
                before = _read_bytes(root / companion)
                if before is not None:
                    backups[companion] = before
            plan = _materialize_deps(root)
            deleted = list(plan.deleted)
            if plan.applied or deleted:
                written.append(entry.artifact)
            # deps-conventions 是 engine-only 块：宿主仓没有该块，刷新会 BlockError；
            # 与 docsgen 同口径按 is_engine_repo 跳过（宿主只物化 deps.json）。
            body = (
                _generate_deps_conventions_body(root)
                if entry.companions and engine_repo
                else None
            )
            if body is not None:
                for companion in entry.companions:
                    if _refresh_deps_conventions(root, companion, body):
                        written.append(companion)
                        conventions_refreshed = True
        elif entry.kind == "census":
            backups = _snapshot_delta_files(root, entry.delta_dir)
            written, deleted, census_delta = _materialize_census(root, entry)
        else:
            raise RuntimeError(
                f"未实现的 materialize 声明：{entry.materialize or entry.kind!r}"
                f"（面 {entry.face}）"
            )
        if written or deleted:
            _commit_materialize(root, entry, task_id, [*written, *deleted])
        outcome: dict[str, Any] = {
            "face": entry.face,
            "artifact": entry.artifact,
            "changed": bool(written or deleted),
            "written": written,
            "deleted": deleted,
        }
        if census_delta is not None:
            outcome["delta"] = census_delta
        if entry.kind == "deps":
            outcome["conventions_refreshed"] = conventions_refreshed
            drift = tuple(getattr(plan, "drift", ()) or ())
            if drift:
                # task-delta-integrity：零增量时快照与 AST 真源的观测差（只报不写）。
                outcome["drift"] = list(drift)
                if degraded is not None:
                    degraded.append({
                        "guard": "deps_snapshot_drift",
                        "task_id": task_id,
                        "artifact": entry.artifact,
                        "detail": "; ".join(drift),
                        "hint": (
                            "merge 已完成；deps 快照与 AST 真源存在漂移，"
                            "可在主工作树执行 docs sync --point merge / deps sync 复核"
                        ),
                    })
        return outcome
    except BaseException as exc:
        rollback_errors = _rollback_materialize(
            root, [*written, *deleted, *backups], backups
        )
        if not isinstance(exc, Exception):
            raise
        raise _materialize_error(entry, task_id, exc, rollback_errors) from exc

def _materialize(
    project_root: Path,
    task_id: str,
    *,
    entries: list[MaterializeEntry] | None = None,
    degraded: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """merge 点统一材料化：任务分支拒绝 → 仓库级锁 → 逐面 materialize + 单提交。

    ``degraded`` 为 merge 响应里的 ``degraded_guards`` 收集器（零增量快照漂移等
    观测项经它透出，不阻断 merge；为 None 时不收集）。

    Raises:
        OrchdError: 任一环节失败（既有错误码 + ``rule=surface_materialize`` 结构化
            details）；merge 本身不回滚，生成物按面回滚。
    """
    try:
        root = Path(main_worktree_root(project_root))
    except Exception as exc:  # noqa: BLE001 - 定位主工作树失败也走硬失败
        raise _materialize_error(
            MaterializeEntry(face="<root>", artifact="", kind="unknown"),
            task_id,
            exc,
            [],
        ) from exc
    assert_not_task_branch(root, action="materialize")
    try:
        from orchd.nogit import git_available

        if not git_available(root):
            return []  # 无 git 单目录：无提交通道
    except Exception:  # noqa: BLE001 - 探测失败按原路径继续，由 git 步骤自行失败
        pass
    resolved = list(entries) if entries is not None else materialize_entries(root)
    if not resolved:
        return []
    from orchd.repo_role import is_engine_repo
    engine_repo = is_engine_repo(root)
    lock_path = root / SURFACE_LOCK_REL
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = ExclusiveFileLock(lock_path)
    lock.acquire(blocking=True, timeout_s=30.0)
    try:
        docs_entries = [item for item in resolved if item.kind == "docsgen"]
        outcomes: list[dict[str, Any]] = []
        # deps 快照必须先于依赖图生成（后者读新快照）；其余面保持注册表顺序。
        for entry in resolved:
            if entry.kind == "deps":
                outcomes.append(
                    _materialize_entry(root, task_id, entry, engine_repo=engine_repo,
                                       degraded=degraded)
                )
        generated: dict[str, str] = {}
        if docs_entries and engine_repo:
            try:
                generated = _generate_docs_artifacts(
                    root, [item.artifact for item in docs_entries]
                )
            except Exception as exc:  # noqa: BLE001 - 批量生成失败 = 整批 docsgen 硬失败
                raise _materialize_error(
                    MaterializeEntry(
                        face="docsgen",
                        artifact=",".join(item.artifact for item in docs_entries),
                        kind="docsgen",
                    ),
                    task_id,
                    exc,
                    [],
                ) from exc
        for entry in resolved:
            if entry.kind == "deps":
                continue
            if entry.kind == "docsgen" and not engine_repo:
                continue  # engine-only 生成面：宿主仓不抢写
            outcomes.append(
                _materialize_entry(
                    root, task_id, entry, generated=generated,
                    engine_repo=engine_repo, degraded=degraded,
                )
            )
        _record_materialize(root, task_id, outcomes)
        # 证据出库（design D5）：任务分支禁写证据面，故索引移除落在 merge 点。
        _untrack_regression_evidence(root, task_id, degraded)
        return outcomes
    finally:
        lock.release()
