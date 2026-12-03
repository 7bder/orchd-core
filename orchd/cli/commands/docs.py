"""orchd CLI 路由：docs 契约文档产物子命令组（task-docsgen-manifest / gate）。

  - ``docs list``：输出 manifest 清单（id/kind/artifact/generator/sources/sync/gate/host）
    与命令元数据（name/args/read_only/requires_lock/purpose），只读。
  - ``docs check``：逐产物比对生成器输出与磁盘内容（``file`` 整文件 / ``block`` 生成块）；
    退出码 0 干净 / 1 漂移 / 2 配置错。宿主布局读 ``<host>/.orchd/docs/_generated``，
    无 deps.json 时跳过 dependency-graph（不误报空图漂移）。
  - ``docs write``：按 manifest 写回 **done 同步点**产物；``--changed`` 只写受影响产物；
    merge-only 产物（如 dependency-graph）结构化拒绝，只在合并点由 ``docs sync`` 写。
  - ``docs sync --point {done,merge}``：按同步点单写（done = 稳定产物与正文生成块；
    merge = dependency-graph，避免 done 抢写波动数据）。``--point merge`` 带分支守卫：
    非默认分支（含 ``task/*``）硬拒绝，``--dry-run`` 同样拒绝。

只读边界：``list`` / ``check`` 不写盘；``write`` / ``sync`` 只写 manifest 登记的产物，
且写盘统一走 ``orchd.ledger._write_text_atomic``（tmp + fsync + 原子替换，显式 LF）。
"""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

from orchd import docs_manifest
from orchd.cli._util import _find_orchd_dir
from orchd.cli.manifest import command_payload
from orchd.docsgen import blocks
from orchd.drift_closure import DOCS_DRIFT_CONFIG, classify_docs_drift
from orchd.gitops.query import get_current_branch, get_default_branch
from orchd.ledger import _write_text_atomic
from orchd.repo_role import is_engine_repo

__all__ = ("register",)

#: 无 deps.json 时不做内容比对的产物（空图与真图必然不同，避免宿主误报）。
_DEPS_DEPENDENT = frozenset({"dependency-graph"})
#: 宿主安装器快照清单（相对 ``.orchd/`` 的 path → sha256）。
_INSTALL_MANIFEST = ".install-manifest.json"


def _with_drift_class(item: dict) -> dict:
    """给 docs check 记录补 ``class``（分类唯一真源：``drift_closure.classify_docs_drift``）。

    task-contract-format-single AC5：``drift`` / ``pending_materialize`` / ``skipped``
    三类记录都带同一套 ``class``——命令层**不得**再按 reason 字面量自行分支
    （退出码判定同样读 ``class``，见 :func:`_is_config_error`）。
    """
    return {**item, "class": classify_docs_drift(item.get("reason"))}


def _is_config_error(item: dict) -> bool:
    """该记录是否属配置错（生成块协议非法）；判定只认分类函数的结论。"""
    return (
        item.get("class")
        or classify_docs_drift(item.get("reason"))
    ) == DOCS_DRIFT_CONFIG


def _project_root_from_cwd() -> Path:
    """与其它 CLI 命令同口径：先找 ``.orchd``，项目根为其父目录。

    container 布局归一（task-host-inheritance-closeout）：主工作树内的 ``.orchd``
    只是 master 目录（无 ``orchd/`` 引擎载体），引擎与分发资源在同级父目录的
    ``.orchd``——以「承载 orchd/ 的 .orchd」的父目录为准，否则 docs 产物寻址双重嵌套。
    """
    found = Path(_find_orchd_dir())
    if not (found / "orchd").is_dir():
        outer = found.parent.parent / ".orchd"
        if (outer / "orchd").is_dir():
            return outer.parent
    return found.parent


def _host_layout(project_root: Path) -> bool:
    """是否宿主布局（引擎装在 ``.orchd/orchd``，产物快照在 ``.orchd/docs``）。"""
    return not is_engine_repo(project_root) and (project_root / ".orchd" / "orchd").is_dir()


def _artifact_root(project_root: Path) -> Path:
    """产物根：引擎仓 = 项目根；宿主布局 = ``<host>/.orchd``。"""
    return project_root / ".orchd" if _host_layout(project_root) else project_root


def _artifact_path(project_root: Path, entry: docs_manifest.DocArtifact) -> Path:
    """单产物落盘路径（宿主布局自动落到 ``.orchd/docs/_generated``）。

    宿主布局归一（task-host-inheritance-closeout）：注册表里引擎仓形态的产物路径
    （``.orchd/rules/*.md`` 等）在宿主落在 ``<host>/.orchd/rules/*.md``——已处于
    宿主产物根内，须去掉前导 ``.orchd/`` 再拼接，否则双重嵌套寻址必然 artifact_missing。
    """
    artifact_root = _artifact_root(project_root)
    artifact = entry.artifact
    if artifact_root != project_root and artifact.startswith(".orchd/"):
        artifact = artifact[len(".orchd/"):]
    return artifact_root / artifact


def _deps_json_path(project_root: Path) -> Path:
    """deps 真源路径（宿主同样在 ``.orchd/shared/deps.json``）。"""
    return project_root / ".orchd" / "shared" / "deps.json"


def _skip_without_deps(project_root: Path, entry: docs_manifest.DocArtifact) -> bool:
    """是否跳过该产物。

    - ``engine-only`` 产物（dependency-graph）：宿主仓一律跳过——即使宿主跑了
      ``deps init`` 生成了 deps.json，也不执行 engine-only 生成器；
    - 其余产物：无 deps.json 时同样跳过（空图与真图不可比）。
    """
    if entry.host == "engine-only" and _host_layout(project_root):
        return True
    return entry.id in _DEPS_DEPENDENT and not _deps_json_path(project_root).is_file()


def _install_manifest_files(project_root: Path) -> dict[str, str] | None:
    """读宿主安装器快照清单；缺失/损坏返回 ``None``（调用方按缺快照 skip）。"""
    path = project_root / ".orchd" / _INSTALL_MANIFEST
    try:
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    files = data.get("files") if isinstance(data, dict) else None
    return files if isinstance(files, dict) else None


def _file_sha256(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest()


def _check_host_entry(entry: docs_manifest.DocArtifact, root: Path) -> dict | None:
    """宿主只读快照校验：只比对安装器清单 sha256，不执行生成器。

    清单核对先于磁盘读取：缺安装清单 / 清单无该路径 → ``docs_snapshot_missing``
    （调用方按 skip 处理）。正文生成块不进安装器快照清单（随安装文档分发），
    无键一律 skip，不因宿主文档缺失误报漂移。

    清单键在、但磁盘缺失时按 package-plan 分档：``host-required`` 记
    ``artifact_missing``（drift）；其余档记 ``host_optional_missing``（调用方
    计入 skipped、不计 checked），合法缺省在输出可见且不虚增比对计数。
    """
    files = _install_manifest_files(root) or {}
    # 宿主清单键为 .orchd/ 相对路径（rules/*.md 等），注册表产物路径为引擎仓形态
    # （.orchd/rules/*.md）：两形态归一后再查表（task-host-inheritance-closeout）。
    expected = None
    manifest_key = None
    for candidate in (entry.artifact,
                      entry.artifact.removeprefix(".orchd/")):
        if candidate and files.get(candidate):
            expected = files[candidate]
            manifest_key = candidate
            break
    if not expected:
        return {
            "id": entry.id, "artifact": entry.artifact,
            "reason": "docs_snapshot_missing",
            "hint": (
                f"安装器快照清单缺少 {entry.artifact}；"
                "重新运行安装器（或 --update）生成 .orchd/.install-manifest.json"
            ),
        }
    path = _artifact_path(root, entry)
    actual = _file_sha256(path)
    if actual is None:
        # 分档判定（task-host-inheritance-closeout）：宿主只分发 host-required 档；
        # 非 host-required 产物缺失属合法缺省（skip，不误报 artifact_missing）。
        # 返回结构化 skip 项（非 None）：调用方据此计入 skipped 而非 checked，
        # 使「清单键在、磁盘缺失」的合法缺省在输出可见且不虚增比对计数。
        plan, _problems = docs_manifest.read_package_plan(root)
        tier = docs_manifest.tier_for_path(
            manifest_key or entry.artifact, plan or {})
        if tier is not None and tier != "host-required":
            return {
                "id": entry.id, "artifact": entry.artifact,
                "reason": "host_optional_missing",
                "tier": tier,
                "hint": (
                    "host-optional 产物未随安装分发：合法缺省，不计入 drift 与 checked"
                ),
            }
        return {
            "id": entry.id, "artifact": entry.artifact,
            "reason": "artifact_missing",
            "hint": "host-required 产物缺失：重新运行安装器（或 --update）补齐",
        }
    if actual == expected:
        return None
    return {
        "id": entry.id,
        "artifact": entry.artifact,
        "reason": "content_drift",
        "expected_sha256": expected,
        "actual_sha256": actual,
        "hint": "宿主产物已被修改；重新运行安装器 --update 覆盖快照",
    }


def _read_text(path: Path) -> str | None:
    """只读文本；缺失 / 不可读 / 非 UTF-8 返回 ``None``。"""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _extract_block(text: str, artifact_id: str) -> str | None:
    """取生成块内容（不含标记行；缺失标记返回 ``None``）。"""
    return blocks.extract_block(text, artifact_id)


def _replace_block(text: str, artifact_id: str, body: str) -> str:
    """替换生成块内容（保留标记；协议非法时抛 :class:`blocks.BlockError`）。"""
    return blocks.replace_block(text, artifact_id, body)


def _unique(items: list[str]) -> list[str]:
    """保序去重：同一路径可承载多个生成块（如 runtime-spec 的命令表 + 阈值表）。"""
    return list(dict.fromkeys(items))


def _artifact_payload(entry: docs_manifest.DocArtifact, root: Path) -> dict:
    path = _artifact_path(root, entry)
    return {
        "id": entry.id,
        "kind": entry.kind,
        "artifact": entry.artifact,
        "generator": entry.generator,
        "sources": list(entry.sources),
        "sync": list(entry.sync),
        "gate": entry.gate,
        "host": entry.host,
        "exists": path.is_file(),
    }


def _expected(entry: docs_manifest.DocArtifact) -> str:
    func = docs_manifest.generator_for(entry.generator)
    if func is None:
        raise ValueError(f"生成器不可用：{entry.generator}")
    return func()


def _check_entry(entry: docs_manifest.DocArtifact, root: Path) -> dict | None:
    """单产物比对；一致返回 ``None``，否则返回 drift 条目。"""
    expected = _expected(entry)
    path = _artifact_path(root, entry)
    disk = _read_text(path)
    if disk is None:
        return {
            "id": entry.id, "artifact": entry.artifact,
            "reason": "artifact_missing",
        }
    if entry.kind == "block":
        problems = blocks.validate_blocks(disk)
        if problems:
            return {
                "id": entry.id, "artifact": entry.artifact,
                "reason": "block_invalid",
                "message": "; ".join(problems[:8]),
            }
    try:
        actual = _extract_block(disk, entry.id) if entry.kind == "block" else disk
    except blocks.BlockError as exc:
        return {
            "id": entry.id, "artifact": entry.artifact,
            "reason": "block_invalid", "message": str(exc),
        }
    if actual is None:
        return {
            "id": entry.id, "artifact": entry.artifact,
            "reason": "block_markers_missing",
        }
    if actual == expected:
        return None
    return {
        "id": entry.id,
        "artifact": entry.artifact,
        "reason": "content_drift",
        "expected_sha256": _sha(expected),
        "actual_sha256": _sha(actual),
    }


def _cmd_docs_list(args: argparse.Namespace) -> tuple[dict, int]:
    """``docs list``：只读输出清单与命令元数据。"""
    del args
    root = _project_root_from_cwd()
    entries, problems = docs_manifest.resolve_manifest()
    payload = {
        "ok": not problems,
        "command": "docs list",
        "artifacts": [_artifact_payload(entry, root) for entry in entries],
        "commands": command_payload(),
    }
    if problems:
        payload["errors"] = problems
    return payload, 0 if not problems else 2


def _deps_freshness(root: Path) -> dict:
    """deps 面新鲜度（D4）：与 deps check/sync 共用扫描面，stale 只 warn 不阻断。

    扫描面必须与 ``deps check`` 同源（``orchd.cli.commands.deps.resolve_face``）：
    退回 ``surfaces_delta.face_config`` 的默认根 ``orchd`` 时，宿主包根非 ``orchd``
    （如 container 布局 ``apps/server``）会扫空目录、得到空边集摘要，与快照里按
    真实根算出的 ``inputs_digest`` 永不相等，形成修不掉的固定 stale。
    """
    from orchd.cli.commands.deps import resolve_face
    from orchd.surfaces_delta import Stale, Unknown, freshness

    face = resolve_face(root)
    try:
        scan_root = face.root_dir.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        scan_root = face.root_dir.as_posix()
    scan = {"root": scan_root, "package": face.package}
    try:
        state = freshness(root, "deps", face)
    except Exception as exc:  # noqa: BLE001 - 新鲜度不可算即降级，不影响内容比对
        return {"face": "deps", "status": "unknown",
                "reason": f"{type(exc).__name__}: {exc}", "scan": scan}
    if isinstance(state, Stale):
        return {
            "face": "deps",
            "status": "stale",
            "reason": "inputs_digest_mismatch",
            "expected": state.expected,
            "actual": state.actual,
            "scan": scan,
            "fix_command": (
                "python .orchd/__main__.py deps sync --point merge --apply；"
                "python .orchd/__main__.py docs sync --point merge"
            ),
        }
    if isinstance(state, Unknown):
        payload = {
            "face": "deps",
            "status": "unknown",
            "reason": state.reason,
            "scan": scan,
        }
        if state.reason == "root_missing":
            payload["hint"] = (
                "扫描根不存在：核对 guards.json 的 guards.deps.root/package 是否指向"
                "实际包根；未声明时宿主按布局推断，可能落到仓根"
            )
        return payload
    return {"face": "deps", "status": "fresh", "scan": scan}


def _cmd_docs_check(args: argparse.Namespace) -> tuple[dict, int]:
    """``docs check``：逐产物内容比对（0 干净 / 1 漂移 / 2 配置错）。

    宿主布局只读比对安装器快照（``.orchd/.install-manifest.json`` 的 sha256），
    不执行任何生成器；缺快照的产物按 skip 处理并给 ``docs_snapshot_missing`` 提示。
    生成块协议非法（``block_invalid`` / ``block_markers_missing``）属配置错，退出码 2。
    """
    root = _project_root_from_cwd()
    strict = bool(getattr(args, "strict", False))
    branch = get_current_branch(root)
    on_task_branch = str(branch or "").startswith("task/")
    entries, problems = docs_manifest.resolve_manifest()
    if problems:
        return {"ok": False, "command": "docs check", "errors": problems}, 2
    host = _host_layout(root)
    # 先判新鲜度、再判内容（D4）：stale 只进 warnings 与 fix_command，不改退出码。
    fresh_state = _deps_freshness(root)
    drift: list[dict] = []
    pending: list[dict] = []
    skipped: list[str] = []
    snapshot_warnings: list[dict] = []
    checked = 0
    for entry in entries:
        if _skip_without_deps(root, entry):
            skipped.append(entry.artifact)
            continue
        try:
            item = (
                _check_host_entry(entry, root)
                if host
                else _check_entry(entry, root)
            )
        except Exception as exc:  # noqa: BLE001 - 生成器/产物求值错误按配置错
            return {
                "ok": False,
                "command": "docs check",
                "errors": [f"{entry.id}: {type(exc).__name__}: {exc}"],
            }, 2
        if item is not None and item.get("reason") == "docs_snapshot_missing":
            skipped.append(entry.artifact)
            snapshot_warnings.append(_with_drift_class(item))
            continue
        # task-host-inheritance-closeout：host-optional 清单键在而磁盘缺失属合法
        # 缺省 —— 计入 skipped 与 warnings（可见），**不进 checked**，绝不入 drift。
        if item is not None and item.get("reason") == "host_optional_missing":
            skipped.append(entry.artifact)
            snapshot_warnings.append(_with_drift_class(item))
            continue
        # 只统计真正完成比对的产物：快照缺失按 skip 计，不进 checked。
        checked += 1
        if item is not None:
            if (on_task_branch and not strict
                    and docs_manifest.sync_point(entry) == "merge"):
                pending.append(_with_drift_class({
                    **item,
                    "status": "pending_materialize",
                    "reason": "pending_materialize",
                    "sync": "merge",
                    "branch": branch,
                }))
            else:
                drift.append(_with_drift_class(item))
    block_config_error = any(_is_config_error(item) for item in drift)
    payload: dict = {
        "ok": not drift,
        "command": "docs check",
        "mode": "host-snapshot" if host else "engine-generated",
        "checked": checked,
        "skipped": _unique(skipped),
        "drift": drift,
        "pending_materialize": pending,
        "branch": branch,
        "strict": strict,
        "freshness": fresh_state,
    }
    if snapshot_warnings:
        payload["warnings"] = snapshot_warnings
    if fresh_state.get("status") == "stale":
        payload.setdefault("warnings", []).append({
            **fresh_state,
            "check": "freshness",
            "message": "deps 快照的 inputs_digest 与当前 AST 不一致（快照可能陈旧）",
        })
    if block_config_error:
        payload["errors"] = [
            f"{item['id']}: {item.get('reason')} {item.get('message', '')}".strip()
            for item in drift
            if _is_config_error(item)
        ]
    code = 0
    if block_config_error:
        code = 2
    elif drift:
        code = 1
    return payload, code


def _entries_for_changed(
    args: argparse.Namespace, entries: list[docs_manifest.DocArtifact]
) -> list[docs_manifest.DocArtifact]:
    changed = [str(item) for item in (getattr(args, "changed", None) or [])]
    if not changed:
        return entries
    return [entry for entry in entries if docs_manifest.matches_changed(entry, changed)]


def _write_entry(entry: docs_manifest.DocArtifact, root: Path) -> str:
    expected = _expected(entry)
    path = _artifact_path(root, entry)
    if entry.kind == "block":
        disk = _read_text(path)
        text = blocks.upsert_block(disk or "", entry.id, expected)
    else:
        text = expected
    path.parent.mkdir(parents=True, exist_ok=True)
    # 原子写：tmp + flush + fsync + os.replace（Windows 句柄争用有界重试），
    # 且以 newline="\n" 打开——生成物行尾恒为 LF，不随平台翻译成 CRLF。
    _write_text_atomic(path, text)
    return entry.artifact


def _merge_point_guard(project_root: Path) -> dict | None:
    """``docs sync --point merge`` 的分支守卫（设计 D12 / §5.1 docs 阶段守卫）。

    每份产物只允许一个同步点：merge-only 产物（现为 dependency-graph）只能由
    合并点（默认分支）单写，避免任务分支并行抢写同一共享面。判定口径：

    - 非 git / git 不可用（``get_current_branch`` 返回 ``None``）→ 放行：宿主
      快照没有任务分支概念，纯文件写入仍安全；
    - 默认分支不可判定（``get_default_branch`` 返回 ``None``）→ 拒绝（无证据
      表明当前处于合并点）；
    - 当前分支 ≠ 默认分支（含 ``task/*``）→ 拒绝；``--dry-run`` 也拒绝。
    """
    branch = get_current_branch(project_root)
    if branch is None:
        return None
    default = get_default_branch(project_root)
    if default is None:
        return {
            "reason": "merge_branch_unresolved",
            "branch": branch,
            "message": "无法判定默认分支：docs sync --point merge 仅在默认分支（合并点）可写",
            "hint": "在 main/master 工作树执行，或改用 docs sync --point done",
        }
    if branch != default:
        return {
            "reason": "merge_point_requires_default_branch",
            "branch": branch,
            "default": default,
            "message": (
                "docs sync --point merge 仅允许在默认分支执行"
                f"（当前 {branch}，默认 {default}）；任务分支只能写 done 同步点产物"
            ),
            "hint": "merge-only 产物在合并点由默认分支 materialize；任务分支勿写",
        }
    return None


def _cmd_docs_write(args: argparse.Namespace) -> tuple[dict, int]:
    """``docs write``：按 manifest 写回 done 同步点产物；``--changed`` 只写受影响产物。

    ``sync`` 过滤：merge-only 产物不在此阶段写（单写点原则，D12），以
    ``rejected`` 结构化列出；``--dry-run`` 只输出计划、零落盘。
    """
    root = _project_root_from_cwd()
    entries, problems = docs_manifest.resolve_manifest()
    if problems:
        return {"ok": False, "command": "docs write", "errors": problems}, 2
    selected = _entries_for_changed(args, entries)
    writeable = [
        entry for entry in selected if docs_manifest.sync_point(entry) == "done"
    ]
    rejected = [
        {
            "id": entry.id,
            "artifact": entry.artifact,
            "sync": docs_manifest.sync_point(entry),
            "reason": "sync_point_not_done",
        }
        for entry in selected
        if docs_manifest.sync_point(entry) != "done"
    ]
    dry_run = bool(getattr(args, "dry_run", False))
    written: list[str] = []
    errors: list[str] = []
    if not dry_run:
        for entry in writeable:
            try:
                written.append(_write_entry(entry, root))
            except Exception as exc:  # noqa: BLE001 - 单产物写失败结构化返回
                errors.append(f"{entry.id}: {type(exc).__name__}: {exc}")
    planned = _unique([entry.artifact for entry in writeable])
    written = _unique(written) if not dry_run else []
    payload = {
        "ok": not errors,
        "command": "docs write",
        "dry_run": dry_run,
        "written": written,
        "planned": planned,
        # 同一路径可承载多个生成块（runtime-spec = 命令表 + 阈值表）：未命中的
        # 条目不再重复记 skipped（该路径已被 plan 写入时跳过它是块级差异，不是整条跳过）。
        "skipped": _unique([
            entry.artifact for entry in entries
            if entry not in selected and entry.artifact not in set(planned)
        ]),
        "rejected": rejected,
    }
    if errors:
        payload["errors"] = errors
        return payload, 2
    return payload, 0


def _cmd_docs_sync(args: argparse.Namespace) -> tuple[dict, int]:
    """``docs sync --point <done|merge>``：按同步点单写产物。

    ``done`` 写稳定 file 产物与正文生成块；``merge`` 只写 dependency-graph
    （波动数据不在 done 抢写）。``--point merge`` 先过分支守卫（设计 §5.1），
    非默认分支硬拒绝（``--dry-run`` 也拒绝）；``--dry-run`` 只输出计划。
    无 deps.json 时 dependency-graph 跳过（宿主快照保持只读）。
    """
    root = _project_root_from_cwd()
    entries, problems = docs_manifest.resolve_manifest()
    if problems:
        return {"ok": False, "command": "docs sync", "errors": problems}, 2
    point = args.point
    dry_run = bool(getattr(args, "dry_run", False))
    if point == "merge":
        guard = _merge_point_guard(root)
        if guard is not None:
            return {
                "ok": False,
                "command": "docs sync",
                "point": point,
                "dry_run": dry_run,
                "written": [],
                "planned": [],
                "skipped": [],
                "errors": [guard["message"]],
                **guard,
            }, 2
    selected = [
        entry for entry in entries if docs_manifest.sync_point(entry) == point
    ]
    written: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    for entry in selected:
        if _skip_without_deps(root, entry):
            skipped.append(entry.artifact)
            continue
        if dry_run:
            continue
        try:
            written.append(_write_entry(entry, root))
        except Exception as exc:  # noqa: BLE001 - 单产物写失败结构化返回
            errors.append(f"{entry.id}: {type(exc).__name__}: {exc}")
    planned = _unique([
        entry.artifact
        for entry in selected
        if not _skip_without_deps(root, entry)
    ])
    payload = {
        "ok": not errors,
        "command": "docs sync",
        "point": point,
        "dry_run": dry_run,
        "written": _unique(written) if not dry_run else [],
        "planned": planned,
        # 已写入 / 已计划的路径不重复记 skipped（同一路径可承载多个生成块）。
        "skipped": _unique([
            item for item in skipped if item not in set(planned)
        ]),
    }
    if errors:
        payload["errors"] = errors
        return payload, 2
    return payload, 0


def register(subparsers: argparse._SubParsersAction) -> None:
    """注册 ``docs`` 二级子命令组（list / check / write / sync）。"""
    parser = subparsers.add_parser(
        "docs",
        help="契约文档产物清单与生成：docs list / check / write / sync",
    )
    sub = parser.add_subparsers(dest="docs_command", metavar="<子命令>")

    list_parser = sub.add_parser("list", help="输出 manifest 清单与命令元数据（只读）")
    list_parser.set_defaults(func=_cmd_docs_list)

    check_parser = sub.add_parser(
        "check", help="逐产物比对（0 干净 / 1 漂移 / 2 配置错）"
    )
    check_parser.add_argument(
        "--strict", action="store_true",
        help="任何分支都把 merge-sync 漂移硬判为失败（默认任务分支降为 pending_materialize）",
    )
    check_parser.set_defaults(func=_cmd_docs_check)

    write_parser = sub.add_parser("write", help="按 manifest 写回产物")
    write_parser.add_argument(
        "--changed", nargs="*", default=[],
        help="只写受影响产物（产物自身或真源命中改动集）",
    )
    write_parser.add_argument(
        "--dry-run", action="store_true", help="只输出计划，零落盘"
    )
    write_parser.set_defaults(func=_cmd_docs_write)

    sync_parser = sub.add_parser(
        "sync", help="按同步点单写产物（done = 稳定产物与正文生成块；merge = dependency-graph）"
    )
    sync_parser.add_argument(
        "--point",
        choices=sorted(docs_manifest.SYNC_POINTS - {"manual"}),
        required=True,
        help="同步点（done / merge）",
    )
    sync_parser.add_argument(
        "--dry-run", action="store_true",
        help="只输出计划，零落盘（分支守卫照常生效并先于 dry-run）",
    )
    sync_parser.set_defaults(func=_cmd_docs_sync)
