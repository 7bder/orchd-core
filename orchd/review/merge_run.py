"""review merge 执行段（_review_submit_merge_run），依赖 branch+resolve_markers。

merge 点统一 materialize（``design/shared-surface-snapshot-design.md`` §5.2 / §7 L4）：

- entries 由 :func:`orchd.docs_manifest.merge_entries` 与共享面注册表（含
  ``delta_dir`` + ``materialize`` 声明的 snapshot/generated 面）统一给出；
- 每面单写快照后做一次提交 ``chore(surface): materialize <face> (<task_id>)``；
- 失败硬失败（merge 不回滚）：回滚生成物并抛既有错误码 + 结构化 details；
- 入口拒绝任务分支，锁与 ``surfaces assemble`` 共用仓库级 ``LOCK_REL``。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchd import surfaces
from orchd.errors import ErrorCode, OrchdError
from orchd.gitops import main_worktree_root
from orchd.gitops.guard.restore import restore_worktree_paths
from orchd.gitops.subproc import describe_failure, hint_for, human_reason
from orchd.line_ctx import resolve_task_branch_for
from orchd.line_ctx import resolve_trunk_for
from orchd.gitops_ops import try_auto_resolve_conflict
from orchd.gitops_ops import try_git_merge
from orchd.lockfile import ExclusiveFileLock
from orchd.surface_assembly import LOCK_REL as SURFACE_LOCK_REL
from orchd.surface_assembly import assert_not_task_branch
from orchd.surface_writer import EXACT_TEXT, write_bytes_surface, write_text_surface
from orchd.surfaces_delta import DeltaError
from .branch import _wt_dir_name
from .resolve_markers import _resolve_review_resolve_markers

#: materialize 结构化失败标签（details.rule）。
MATERIALIZE_RULE = "surface_materialize"

#: census 生成器脚本（merge 物化与 dev 手工收基线共用同一实现）。
CENSUS_SCRIPT_REL = "scripts/file_census.py"

#: 审计记录文件名（落在账本根，gitignored 运行态，不参与 merge 提交）。
MATERIALIZE_RECORD_NAME = "surface-materialize.json"

#: 审计记录保留条数（只留最近若干次 merge，避免运行态文件无限增长）。
MATERIALIZE_RECORD_LIMIT = 50

#: deps-conventions 生成块 id（正文生成块，随 deps 面同事务刷新）。
DEPS_CONVENTIONS_BLOCK = "deps-conventions"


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


def _generate_docs_artifacts(root: Path, artifacts: list[str]) -> dict[str, str]:
    """在主工作树上下文里一次生成多份 docsgen 产物（返回 产物→内容）。"""
    with tempfile.TemporaryDirectory(prefix="orchd-merge-docsgen-") as tmp:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run(
            [sys.executable, "-m", "orchd.docsgen", "--write", tmp],
            cwd=str(root), env=env, capture_output=True, text=True,
            encoding="utf-8", timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"docsgen 生成失败（rc={proc.returncode}）：{(proc.stderr or '')[-300:]}"
            )
        return {
            artifact: (Path(tmp) / Path(artifact).name).read_text(encoding="utf-8")
            for artifact in artifacts
        }


def _generate_in_main_worktree(root: Path, artifact: str) -> str:
    """在主工作树上下文里生成单份产物内容（避免用任务 worktree 的包根求值）。

    生成器的 ``ROOT`` 由被导入的 ``orchd`` 包位置推导；本进程内直接调用会锚定到
    任务 worktree（其行数/文件集与 main 不同，导致 merge 后 docs check 仍漂移）。
    故以 ``cwd=root`` + ``PYTHONPATH`` 指向主工作树的子进程生成到临时目录，
    再只读取目标产物。
    """
    return _generate_docs_artifacts(root, [artifact])[artifact]


def _rollback_generated_artifact(root: Path, artifact: str) -> None:
    """把生成物恢复到 HEAD；HEAD 中不存在则从索引与工作树移除。

    merge 后刷新是独立提交：失败时不能把 staged 生成物留在主工作树，否则
    当前活跃任务的 hook 会持续拦截后续无关提交。tracked 文件走受管还原
    （``git checkout HEAD --``）；首次生成的新文件没有 HEAD 版本，改为从
    索引移除并删除工作树文件。
    """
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


# ---------------------------------------------------------------------------
# merge 点统一 materialize（§5.2 / §7 L4）
# ---------------------------------------------------------------------------


def _display_rel(path: Path, root: Path) -> str:
    """仓库内相对路径（POSIX）；越界时退回绝对路径。"""
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _entry_kind(spec: surfaces.SurfaceSpec) -> str:
    """注册表 materialize 声明 → 材料化实现类别（未知声明由执行层硬失败）。"""
    if spec.materialize == "file_census:write":
        return "census"
    if spec.materialize == "deps:write":
        return "deps"
    return "unknown"


def materialize_entries(root: Path) -> list[MaterializeEntry]:
    """merge 点材料化条目（docs_manifest merge 产物 ∪ 注册表增量面）。

    快照/增量面（含 deps）只由注册表给出，不再保留任何 ``face_config`` 旁路。
    """
    from orchd import docs_manifest

    entries: list[MaterializeEntry] = []
    specs = surfaces.load_surfaces(root)
    surfaces.validate_surfaces(specs)
    companions = {
        path for spec in specs.values() for path in spec.companions
    }
    for item in docs_manifest.merge_entries():
        if item.kind == "file":
            entries.append(
                MaterializeEntry(
                    face=item.id,
                    artifact=item.artifact,
                    kind="docsgen",
                    generator=item.generator,
                )
            )
            continue
        # kind=block 且真源是 deps.json 的产物（deps-conventions）由 deps 面
        # companion 同事务刷新，不单独生成 docsgen entry（避免重复写与双 commit）。
        if item.kind == "block" and item.artifact in companions:
            continue
    for spec in specs.values():
        if not (spec.delta_dir and spec.materialize):
            continue
        entries.append(
            MaterializeEntry(
                face=spec.name,
                artifact=spec.path,
                kind=_entry_kind(spec),
                delta_dir=spec.delta_dir,
                generator=str(spec.generator or ""),
                materialize=str(spec.materialize),
                companions=tuple(spec.companions),
            )
        )
    # deps 面必须先于 docsgen 执行：依赖图等生成物读合并后的 deps.json。
    entries.sort(key=lambda entry: 0 if entry.kind == "deps" else 1)
    return entries


def _snapshot_delta_files(root: Path, delta_dir: str) -> dict[str, bytes]:
    """材料化前备份增量文件内容（失败时恢复，避免抹掉待并真源）。"""
    directory = root / delta_dir if delta_dir else None
    if directory is None or not directory.is_dir():
        return {}
    return {
        _display_rel(path, root): path.read_bytes()
        for path in sorted(directory.glob("*.json"))
    }


def _materialize_deps(root: Path):
    """复用 L2 的 deps 面 materialize（快照 CAS + 删除已并入增量）。"""
    from orchd.surfaces_delta import face_config
    from orchd.surfaces_delta_materialize import materialize as deps_materialize

    return deps_materialize(root, "deps", config=face_config(root, "deps"))


def _generate_deps_conventions_body(root: Path) -> str:
    """在主工作树上下文里生成 deps-conventions 块体（避免任务 worktree 锚定）。

    ``gen_deps_summary_md`` 读模块级 ``ROOT``（由被导入包位置推导）；review merge
    由任务 worktree 发起时，进程内调用会把任务分支的 deps.json 写进 main 的块。
    与 :func:`_generate_docs_artifacts` 同法：以 ``cwd=root`` + ``PYTHONPATH``
    指向主工作树的子进程生成，只取 stdout。
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from orchd.docsgen import gen_deps_summary_md; "
            "import sys; sys.stdout.buffer.write("
            "gen_deps_summary_md().encode('utf-8'))",
        ],
        cwd=str(root),
        env=env,
        capture_output=True,
        timeout=60,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace")[-300:]
        raise RuntimeError(
            f"deps-conventions 生成失败（rc={proc.returncode}）：{stderr}"
        )
    return proc.stdout.decode("utf-8", "replace")


def _refresh_deps_conventions(root: Path, companion: str, body: str) -> bool:
    """按合并后的 deps.json 重刷 deps-conventions 生成块（只替换块内区段）。

    ``docsgen.write_docs`` 只处理整文件 ``kind=file`` 产物；本块必须走
    :func:`orchd.docsgen.blocks.replace_block`，块外正文逐字节不动。块标记缺失 /
    生成器异常一律硬失败（不退回整文件覆盖），由调用方回滚。仅引擎仓调用（宿主
    仓没有 engine-only 块，由调用方按 ``is_engine_repo`` 跳过）。
    """
    from orchd.docsgen import blocks

    target = root / companion
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"companion 不可读（{companion}）：{exc}") from exc
    updated = blocks.replace_block(text, DEPS_CONVENTIONS_BLOCK, body)
    if updated == text:
        return False
    write_text_surface(target, updated)
    return True


def _census_policy(root: Path, entry: MaterializeEntry):
    """census 面策略：宿主 guards 配置优先，缺省引擎默认；路径以注册表声明为准。"""
    from dataclasses import replace

    from orchd.guards import census as census_guard

    policy = census_guard.ENGINE_POLICY
    try:
        config = census_guard.load_guards_config(root)
        declared = next((item for item in config.entries if item.name == "census"), None)
        if declared is not None and declared.options:
            policy = census_guard.parse_policy(declared.options)
    except Exception:  # noqa: BLE001 - 配置不可读按默认策略，棘轮裁决仍由 write_baseline 兜底
        policy = census_guard.ENGINE_POLICY
    return replace(policy, baseline_rel=entry.artifact, delta_dir=entry.delta_dir)


def _census_problems_error(problems: tuple[Any, ...]) -> OrchdError:
    first = problems[0]
    return OrchdError(
        ErrorCode.E039,
        f"census 增量不可用：{first.message}",
        [
            {
                "rule": "census",
                "reason": problem.reason,
                "path": problem.path,
                "task_id": problem.task_id,
                "message": problem.message,
            }
            for problem in problems
        ],
    )


def _verify_census_deltas(root: Path, loaded: Any) -> None:
    """增量登记与磁盘对拍：新增文件必须存在、摘除文件必须不存在。"""
    mismatches: list[str] = []
    for delta in loaded.deltas:
        document = delta.document
        for rel in document.get("added_files") or {}:
            if not (root / rel).is_file():
                mismatches.append(f"added_files 未落地：{rel}")
        for rel in document.get("removed_files") or {}:
            if (root / rel).is_file():
                mismatches.append(f"removed_files 仍存在：{rel}")
    if mismatches:
        raise RuntimeError("census 增量与磁盘不一致：" + "; ".join(mismatches[:8]))


def _census_script_path(root: Path) -> Path:
    """census 生成器脚本：宿主仓自带优先，回退引擎包同级的 ``scripts/``。

    合并物化必须走「生成器子进程」（与 docsgen 同模式）：棘轮判定与基线形态只有
    :data:`CENSUS_SCRIPT_REL` 一份实现，engine 与宿主仓共用同一脚本；tmp 仓库
    （既有单测）没有 scripts 时回退到 ``orchd`` 包所在仓。
    """
    candidate = root / CENSUS_SCRIPT_REL
    if candidate.is_file():
        return candidate
    import orchd

    return Path(orchd.__file__).resolve().parent.parent / CENSUS_SCRIPT_REL


def _census_force_raise_waiver(root: Path, entry: MaterializeEntry) -> str | None:
    """活动中的 ``census_force_raise`` waiver（target 精确命中基线或其文件名）。

    物化首次启用时主树基线可能停在旧快照（新文件超 ``file_max`` / 既有条目增长），
    一次性追赶必须走审批账而不是静默放宽：命中有效 waiver 才带 ``--force-raise``
    重试，未命中保持结构化 E039。目标必须是单一路径（或该文件名），多路径拼接的
    waiver（如 ``a.py + b.py + file-census-baseline.json``）不算命中，避免记错号。
    """
    try:
        from orchd import policy as policy_module
        from orchd.ledger import resolve_store_dir
    except Exception:  # noqa: BLE001 - 策略账不可读按「无 waiver」处理
        return None
    try:
        orchd_dir = Path(resolve_store_dir(root / ".orchd"))
    except Exception:  # noqa: BLE001 - 布局不可解析时不放宽
        return None
    if not orchd_dir.is_dir():
        return None
    try:
        waivers = policy_module.list_active(orchd_dir)
    except Exception:  # noqa: BLE001 - 账本不可读不放宽
        return None
    rel = str(entry.artifact).replace("\\", "/")
    name = Path(rel).name
    for waiver in waivers:
        if waiver.kind != "census_force_raise":
            continue
        target = str(waiver.target or "").replace("\\", "/").strip()
        if not target or target.endswith("/") or " + " in target:
            continue
        if target in (rel, name):
            return waiver.waiver_id
    return None


def _run_census_materialize(root: Path, entry: MaterializeEntry) -> dict[str, Any]:
    """子进程按合并后全树重算基线；返回 ``{ok, written, delta}``（不吸收增量）。"""
    from orchd.guards.census import CensusWriteBlocked

    policy = _census_policy(root, entry)
    script = _census_script_path(root)
    if not script.is_file():
        raise RuntimeError(f"census 生成器缺失：{script.as_posix()}")
    command = [
        sys.executable,
        str(script),
        "--materialize",
        "--json",
        "--root",
        str(root),
        "--baseline",
        str(root / entry.artifact),
        "--delta-dir",
        entry.delta_dir,
        "--file-max",
        str(policy.file_max),
        "--function-max",
        str(policy.function_max),
        "--class-max",
        str(policy.class_max),
        "--roots",
        ",".join(policy.roots),
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")

    def _invoke(extra: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*command, *extra],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            env=env,
            check=False,
        )

    completed = _invoke([])
    payload = _census_payload(completed)
    delta = payload.get("delta") or {}
    waiver_id: str | None = None
    if completed.returncode == 3 and payload.get("code") == "waiver_required":
        waiver_id = _census_force_raise_waiver(root, entry)
        if waiver_id is not None:
            completed = _invoke(["--force-raise", "--waiver", waiver_id])
            payload = _census_payload(completed)
            delta = payload.get("delta") or {}
    if completed.returncode == 3 and payload.get("code") == "waiver_required":
        raise CensusWriteBlocked(
            f"合并后基线含 {len(delta.get('requires_waiver') or [])} 项需 waiver 的新文件",
            raised=list(delta.get("raised") or []),
            new_over=list(delta.get("requires_waiver") or []),
        )
    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()
        raise RuntimeError(
            f"census materialize 子进程失败（rc={completed.returncode}）：{stderr[:800]}"
        )
    if not payload.get("ok"):
        raise RuntimeError(
            f"census materialize 输出非法：{(completed.stdout or '')[:800]}"
        )
    if waiver_id is not None:
        delta["waiver_id"] = waiver_id
        payload["delta"] = delta
    return payload


def _census_payload(completed: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """取子进程 stdout 里最后一行 JSON（脚本可能先打印人读摘要）。"""
    for line in reversed((completed.stdout or "").splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _materialize_census(
    root: Path, entry: MaterializeEntry
) -> tuple[list[str], list[str], dict[str, Any]]:
    """census 面 materialize：按合并后全树重算基线 + 吸收并删除增量。

    与历史实现的差别（design R4）：**没有增量也要重算**——合并树可能新增/删除了
    受普查文件，基线必须与合并后事实一致，否则 ``--check`` 在 merge 后立刻判红。
    写盘后吸收增量失败时用 before 字节恢复基线（不留半成品），再交给外层回滚。
    """
    from orchd.guards import census as census_guard

    loaded = census_guard.load_deltas(root, entry.delta_dir)
    if loaded.problems:
        raise _census_problems_error(loaded.problems)
    if loaded.deltas:
        _verify_census_deltas(root, loaded)
    baseline_path = root / entry.artifact
    before = _read_bytes(baseline_path)
    try:
        payload = _run_census_materialize(root, entry)
        deleted: tuple[str, ...] = ()
        if loaded.deltas:
            deleted, problems = census_guard.absorb_deltas(root, entry.delta_dir)
            if problems:
                raise _census_problems_error(problems)
    except BaseException:
        if _read_bytes(baseline_path) != before:
            if before is None:
                baseline_path.unlink(missing_ok=True)
            else:
                write_bytes_surface(baseline_path, before)
        raise
    after = _read_bytes(baseline_path)
    written = [entry.artifact] if before != after else []
    delta = dict(payload.get("delta") or {})
    delta["written"] = bool(written)
    return written, list(deleted), delta


def _head_sha(root: Path) -> str:
    """当前 HEAD 短哈希（审计记录用；取不到时返回空串，不阻断 merge）。"""
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (completed.stdout or "").strip() if completed.returncode == 0 else ""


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


def _materialize_hooks_dir(root: Path, task_id: str) -> Path:
    """为引擎物化提交烘焙受控 hooksPath（升级现场不依赖已安装 hook）。

    背景：``core.hooksPath`` 是本地配置，指向全仓共享目录；升级后首次 merge 时
    该目录里的 pre-commit 可能仍是旧模板（不认 ``ORCHD_SURFACE_MATERIALIZE``）。
    更关键的是 review submit 的时序：merge 先于 ``REVIEW_SUBMITTED`` 落账，此时
    任务仍处于 review-freeze，完整 pre-commit 会在 E017 冻结检查处退出，引擎
    物化提交永远到不了写集白名单。

    因此物化提交使用专用临时 hook：只做一件事——把本次 staged 路径与
    :func:`orchd.surfaces.engine_managed_writes` 派生写集比对（主产物精确匹配、
    增量目录按前缀），越界即拒绝。它不读 ledger/review-freeze，也不改变人工
    提交路径；允许集仍来自注册表，不是第二份白名单。

    允许集在父进程算好后内嵌进脚本：hook 由 git 以仓库根为 cwd 启动，子进程
    ``sys.path`` 既不含引擎工作树也不保证 ``orchd`` 可导入（临时仓库/安装态
    直跑测试都会踩），在 hook 里 import 注册表会让合法物化提交被 E020 误拒。
    """
    import shlex

    writes_literal = json.dumps(
        sorted(surfaces.engine_managed_writes(root)), ensure_ascii=True
    )
    hooks_dir = Path(tempfile.mkdtemp(prefix="orchd-materialize-hooks-"))
    hook_path = hooks_dir / "pre-commit"
    write_text_surface(
        hook_path,
        f"""#!/bin/sh
exec {shlex.quote(sys.executable)} - {shlex.quote(root.as_posix())} <<'ORCHD_MATERIALIZE_GUARD'
import json
import subprocess
import sys
from pathlib import Path

_root = Path(sys.argv[1])
_out = subprocess.check_output(
    ["git", "-C", str(_root), "diff", "--cached", "--name-only", "-z"]
)
_paths = [p for p in _out.decode("utf-8", "surrogateescape").split("\\0") if p]
_writes = json.loads({writes_literal!r})


def _allowed(path: str) -> bool:
    candidate = path.replace("\\\\", "/").casefold()
    for write in _writes:
        normalized = write.replace("\\\\", "/").casefold()
        if normalized.endswith("/"):
            if candidate.startswith(normalized):
                return True
        elif candidate == normalized:
            return True
    return False


def _generated_doc(path: str) -> bool:
    return path.replace("\\\\", "/").casefold().startswith("docs/_generated/")


_blocked = [p for p in _paths if not _allowed(p) and not _generated_doc(p)]
if _blocked:
    sys.stderr.write(
        "orchd E020: engine materialize commit outside derived write set: "
        + ", ".join(_blocked)
        + "\\n"
    )
    sys.exit(1)
ORCHD_MATERIALIZE_GUARD
""",
    )
    try:
        hook_path.chmod(0o755)
    except OSError:
        pass
    return hooks_dir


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
        return outcomes
    finally:
        lock.release()


def _refresh_dependency_graph_after_merge(
    project_root: Path,
    task_id: str,
    degraded: list[dict[str, Any]],
) -> None:
    """（legacy 兼容入口）merge 成功后刷新 dependency-graph 并提交。

    新链路改由 :func:`_materialize` 统一材料化（硬失败语义）；本函数保留旧
    degraded 行为供既有调用方/单测兼容，不再由 ``_finish_merge_run`` 调用。


    仅在引擎仓执行：以主工作树为 cwd 重生成 ``docs/_generated/dependency-graph.md``；
    内容有变化才写盘并做一次引擎提交（``chore(docs): ...``）。宿主仓 / 非引擎仓
    直接跳过，避免误触 engine-only 生成器；无 git 单目录同样跳过（无提交通道）。
    """
    from orchd.repo_role import is_engine_repo

    try:
        root = main_worktree_root(project_root)
    except Exception as exc:  # noqa: BLE001 - 定位主工作树失败只降级
        degraded.append({
            "guard": "dependency_graph_refresh",
            "task_id": task_id,
            "error": f"{type(exc).__name__}: {exc}",
            "hint": (
                "merge 已完成；dependency-graph 未刷新，"
                "可在主工作树手工执行 docs sync --point merge"
            ),
        })
        return
    if not is_engine_repo(root):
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
        expected = _generate_in_main_worktree(Path(root), entry.artifact)
        target = Path(root) / entry.artifact
        current = target.read_text(encoding="utf-8") if target.is_file() else None
        if current == expected:
            return
        wrote = True
        write_text_surface(target, expected)
        subprocess.run(
            ["git", "-C", str(root), "add", entry.artifact],
            check=True, capture_output=True, timeout=30,
        )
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
                _rollback_generated_artifact(Path(root), artifact)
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


def branch_already_merged(project_root: Path, task_id: str) -> dict[str, Any] | None:
    """任务分支是否**已经**并入 trunk（纯读，返回 ``{"merge_commit": sha}``）。

    task-materialize-failure-diagnostics（R2）：merge 已落地但 materialize 失败时，
    引擎的设计是「重试 review merge」。若重试仍跑一次 ``try_git_merge``，得到的是
    ``Already up to date``，随后在**可能已被其它任务推进的 trunk** 上补记——账本
    无法回溯「审查通过的到底是哪棵树」。

    因此重试前先判定祖先关系（``git merge-base --is-ancestor``）：命中即跳过
    merge 与 checkout，只做 materialize + 补记，并把 ``merge_commit`` 落进事件。

    Returns:
        ``{"merge_commit": <short sha>}``；未合并 / 分支不存在 / git 不可用时 None
        （调用方退回既有 merge 路径，语义零变化）。
    """
    branch = resolve_task_branch_for(project_root, task_id)
    trunk = resolve_trunk_for(project_root)
    workdir = main_worktree_root(project_root)
    try:
        # 前置：主工作树必须**已在 trunk 上**。flat 布局下 project_root 可能就是
        # 任务 worktree（HEAD=task/<id>），此时「祖先关系」对无独有提交的分支恒成立，
        # 若据此走补记会绕过 merge 语义并把 materialize 落到任务分支（守卫拒绝）。
        # 只有「主工作树在 trunk」才是真正的「merge 已落地」现场。
        current = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        if current.returncode != 0 or (current.stdout or "").strip() != trunk:
            return None
        probe = subprocess.run(
            ["git", "-C", str(workdir), "merge-base", "--is-ancestor", branch, trunk],
            capture_output=True, timeout=30,
        )
        if probe.returncode != 0:
            return None
        head = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--short", trunk],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        return {"merge_commit": (head.stdout or "").strip() or None}
    except (OSError, subprocess.SubprocessError):
        return None


def _review_submit_merge_run(
    *,
    project_root: Path | None,
    task_id: str,
    result: dict[str, Any],
    degraded: list[dict[str, Any]],
    authorize_reviewer_resolve: bool,
) -> tuple[dict[str, Any] | None, bool, bool]:
    """merge 执行段（原嵌套 try 体 L955-1049，6 条语句）。

    git 可用性探测 → try_git_merge → 冲突处理（自动化解 / 审查者授权解冲突兜底）→
    merge_env_error 与 merge_diagnostic 分支；冲突失败路径写 result 的 error/guidance/
    action 并保持 in_review。返回 (merge_result, auto_resolved, _nogit_single_dir)。
    """
    merge_result = None
    _nogit_single_dir = False
    if project_root:
        from orchd.nogit import git_available as _git_avail

        if not _git_avail(Path(project_root)):
            # 单目录无 git（task-nogit-single-dir-pivot）：无合并动作
            # （工作已在主目录），直接走完成路径（与 merge 成功同后续）。
            _nogit_single_dir = True
        else:
            # task-materialize-failure-diagnostics：先判祖先关系——merge 已落地
            # 时不再重跑 merge，避免在已推进的 trunk 上做 "Already up to date"
            # 补记（审的是哪棵树不可判定）。未合并且探测失败则退回原路径。
            already = branch_already_merged(Path(project_root), task_id)
            if already is not None:
                merge_result = {
                    "conflict": False,
                    "already_merged": True,
                    "merge_commit": already.get("merge_commit"),
                }
                result["recorded_after_merge"] = True
                if already.get("merge_commit"):
                    result["merge_commit"] = already["merge_commit"]
            else:
                # task-hook-e039-preflight AC1：merge 前置比对 hook 模板哈希并按
                # owner-aware 规则重烘焙（best-effort；失败不阻断 merge 主流程）。
                try:
                    import json as _json

                    from orchd.gitops.hook.install import ensure_hook_current
                    from orchd.worktree import resolve_master_path_from_dir

                    # merge 前置带声明上下文（AC1 返工）：从 canonical master 读取
                    # 该任务定义，哈希不同时按 owner-aware 规则真正重烘焙；读取失败
                    # 时退化为仅比较（不重建空回退列表）。
                    task_files = task_exempt = None
                    try:
                        _master_path = resolve_master_path_from_dir(
                            Path(project_root) / ".orchd")
                        _tasks = _json.loads(
                            Path(_master_path).read_text(encoding="utf-8")
                        ).get("tasks") or []
                        _td = next((i for i in _tasks
                                    if isinstance(i, dict)
                                    and i.get("id") == task_id), None)
                        if isinstance(_td, dict):
                            task_files = list(_td.get("files_to_edit") or [])
                            task_exempt = list(_td.get("exempt_files") or [])
                    except Exception:  # noqa: BLE001 - 上下文不可得则仅比较
                        pass
                    ensure_hook_current(Path(project_root), task_id,
                                        task_files, task_exempt)
                except Exception:  # noqa: BLE001 - 前置增强项不阻断
                    pass
                merge_result = try_git_merge(project_root, task_id)

    auto_resolved = False
    conflict_files: list[str] = []
    if merge_result is not None and merge_result.get("conflict"):
        # task-degraded-trace-visibility：union 取 verify_command 失败经
        # degraded 透到响应；2 参测试替身向后兼容（TypeError 回退 2 参）。
        if project_root:
            try:
                auto = try_auto_resolve_conflict(project_root, task_id, degraded)
            except TypeError as _te:
                if "positional" in str(_te) or "takes" in str(_te):
                    auto = try_auto_resolve_conflict(project_root, task_id)
                else:
                    raise
        else:
            auto = None
        if auto and auto.get("resolved"):
            auto_resolved = True
        else:
            fallback_files = ((auto or {}).get("conflict_files")
                              or merge_result.get("files", []))
            conflict_files = (
                [str(item) for item in fallback_files]
                if isinstance(fallback_files, list) else []
            )
            # task-merge-tests-union-and-reviewer-fallback [fallback]：
            # 审查者显式授权解冲突兜底。仅在 authorize_reviewer_resolve=True
            # 时尝试解 REVIEW-RESOLVE 标记段，保留双方内容；只提交冲突文件。
            # 无授权或解冲突失败 → 回退 E015（默认仍要求实现者解）。
            reviewer_resolved = False
            if authorize_reviewer_resolve and project_root and conflict_files:
                _rr_workdir = main_worktree_root(project_root)
                _rr_trunk = resolve_trunk_for(project_root)
                _rr_branch = resolve_task_branch_for(project_root, task_id)
                # 重新触发 merge 以获得冲突工作树状态（try_git_merge 已 abort）
                subprocess.run(["git", "-C", str(_rr_workdir), "merge", "--abort"],
                               capture_output=True, timeout=10)
                subprocess.run(["git", "-C", str(_rr_workdir), "checkout", _rr_trunk],
                               capture_output=True, timeout=10)
                _rr_merge = subprocess.run(
                    ["git", "-C", str(_rr_workdir), "merge", _rr_branch],
                    capture_output=True, timeout=30,
                )
                if _rr_merge.returncode != 0:
                    reviewer_resolved = _resolve_review_resolve_markers(
                        _rr_workdir, conflict_files
                    )
            if reviewer_resolved:
                auto_resolved = True
                result["reviewer_resolve"] = "Both sides preserved"
            else:
                result["merged"] = False
                result["reason"] = "merge_conflict"
                result["conflict_files"] = conflict_files
                result["task_status"] = "in_review"
            # 通道 D：E015 merge_conflict 指引挂载（structured_error 收敛）
            # 加法式：保留原 reason/conflict_files/action，新增 error 字段
            # 使 guide.py E015 静态表指引(recovery/command/exit_type=git-diagnose)可达
            try:
                from orchd.ledger import structured_error
                _cf_text = ", ".join(conflict_files) if conflict_files else "未知"
                _e015_resp = structured_error(
                    "E015",
                    f"merge 冲突：{_cf_text}（main 已恢复，需人工裁决）",
                    [{
                        "conflict_files": conflict_files,
                        "hint": (
                            "进入任务 worktree 执行 orchd git merge main，解决冲突后 commit，"
                            "再由同一 reviewer 重试 code APPROVED"
                        ),
                    }],
                    project_root,
                )
                result["error"] = _e015_resp.get("error")
                if "guidance" in _e015_resp:
                    result["guidance"] = _e015_resp["guidance"]
            except Exception:
                pass  # best-effort：指引挂接失败不阻断冲突上报
            # P0-18：增强冲突指引——worktree 位置、文件清单、重试路径、回退命令
            _auto_action = (auto or {}).get("action")
            if _auto_action:
                result["action"] = _auto_action
            else:
                _cf_list = ", ".join(conflict_files) if conflict_files else "未知"
                result["action"] = (
                    f"merge 冲突（main 已恢复）。冲突文件：{_cf_list}。\n"
                    f"【解决步骤】\n"
                    f"  1. 进入任务 worktree 目录：cd ../{_wt_dir_name(task_id)}/\n"
                    f"     （container 布局下主工作树内无法 checkout task/{task_id} 分支）\n"
                    f"  2. 执行 orchd git merge main（受管通道，任务分支放行），"
                    f"解决冲突后 git commit\n"
                    f"  3. 由同一 reviewer 重试 code APPROVED\n"
                    f"【放弃本次审查】\n"
                    f"  orchd retract --task {task_id} --type REVIEW_CLAIMED "
                    f"--reason 'merge冲突放弃'\n"
                    f"  orchd force-status --task {task_id} --status pending "
                    f"--reason 'merge冲突回退'"
                )

    # 段体保持基线 6 条语句（段体拼接守卫）：merge 成功判定 + 依赖图刷新由尾随
    # return 表达式承载——见 `_finish_merge_run`，不得写回段体。
    return _finish_merge_run(
        merge_result=merge_result,
        auto_resolved=auto_resolved,
        nogit_single_dir=_nogit_single_dir,
        project_root=project_root,
        task_id=task_id,
        degraded=degraded,
    )


def _finish_merge_run(
    *,
    merge_result: dict[str, Any] | None,
    auto_resolved: bool,
    nogit_single_dir: bool,
    project_root: Path | None,
    task_id: str,
    degraded: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, bool, bool]:
    """merge 成功判定 + 成功后统一 materialize（原段体尾部两条语句的承载点）。

    merge 已落 main 后按 entries 材料化共享面；失败硬失败（既有错误码 +
    ``rule=surface_materialize`` 结构化 details 上抛），merge 不回滚。``degraded``
    只承载观测项（task-delta-integrity：零增量 deps 快照漂移经
    ``deps_snapshot_drift`` 进 review 响应的 ``degraded_guards``），不阻断 merge。
    """
    merged_ok = (
        nogit_single_dir
        or auto_resolved
        or (
            merge_result is not None
            and not merge_result.get("conflict")
            and not merge_result.get("merge_diagnostic")
        )
    )
    if project_root and merged_ok:
        _materialize(Path(project_root), task_id, degraded=degraded)
    return merge_result, auto_resolved, nogit_single_dir
