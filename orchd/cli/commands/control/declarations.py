"""declare 撤回日志与共享面声明判定（_log_decl_withdraw/_decl_withdraw_branch_overlap/
_*_decl_path/_surface_hit/共享面准入与刷新闸门），叶域。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode, OrchdError
from orchd.split.amend_persist import AmendScope, normalize_scope


def _resolve_scope(
    scope: AmendScope | None, scope_task: str | AmendScope | None,
) -> AmendScope | None:
    """兼容旧 ``scope_task`` 字符串，统一返回同一 scope 对象。"""
    return scope if scope is not None else normalize_scope(scope_task)

def _log_decl_withdraw(
    task_id: str,
    withdrawn: list[dict[str, str]],
    not_present: list[dict[str, str]],
    branch_overlap: list[str],
) -> None:
    """声明撤回留痕（stderr，结构化；task-decl-withdraw-channel）。

    撤回是声明域变更，必须可追溯——尤其 ``branch_overlap``：被撤回的声明仍出现在
    该任务分支改动集中时，review 期 E010 声明完整性会反向告警。与 session/amend
    降级留痕同风格，不受 ``ORCHD_QUIET`` 抑制；任何异常静默跳过，不影响补丁主流程。
    """
    import json
    import sys

    payload: dict[str, Any] = {
        "action": "decl_withdraw",
        "task_id": task_id,
        "withdrawn": withdrawn,
    }
    if not_present:
        payload["not_present"] = not_present
    if branch_overlap:
        payload["branch_overlap"] = branch_overlap
        payload["hint"] = ("被撤回的声明仍出现在该任务分支改动集中：撤回会使 review 期 E010 "
                           "声明完整性反向告警，请确认是否应先处理该分支再撤回")
    # getattr 取回 Any，跨 mypy 版本免疫；缺失/异常仍静默跳过。
    _reconfigure = getattr(sys.stderr, "reconfigure", None)
    if callable(_reconfigure):
        try:
            _reconfigure(encoding="utf-8")
        except (AttributeError, ValueError, OSError):
            pass
    try:
        print(
            f"orchd ▸ [amend-decl] {json.dumps(payload, ensure_ascii=False)}",
            file=sys.stderr)
    except Exception:
        pass

def _decl_withdraw_branch_overlap(project_root: Path, task_id: str,
                                  paths: list[str]) -> list[str]:
    """被撤回的声明路径中，仍出现在该任务分支改动集里的部分（best-effort）。

    ``git diff --name-only <base>...task/<id>``（三点 = 自分叉点起的改动）与本批
    撤回路径求交。非 git / 分支不存在 / git 不可用 / 探测超时 → 返回空列表（保守
    跳过：绝不因探测失败而误报重叠）。
    """
    import subprocess

    if not paths:
        return []
    # task-line-diag-wiring：分支名与 base 按当前线解析（单线恒 task/{id} / main）
    from orchd.line_ctx import resolve_task_branch_for, resolve_trunk_for

    branch = resolve_task_branch_for(project_root, task_id)
    try:
        exists = subprocess.run(
            [
                "git", "-C",
                str(project_root), "rev-parse", "--verify", "--quiet", branch
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        if exists.returncode != 0:
            return []
        base = resolve_trunk_for(project_root)
        probe = subprocess.run(
            [
                "git", "-C",
                str(project_root), "rev-parse", "--verify", "--quiet", base
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        if probe.returncode != 0:
            base = "master"
        diff = subprocess.run(
            [
                "git", "-C",
                str(project_root), "diff", "--name-only", "-z", f"{base}...{branch}"
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        if diff.returncode != 0:
            return []
        # ``-z``：NUL 分隔、路径逐字节不做引号转义（非 ASCII 路径在默认
        # core.quotepath 下会被 C 引号八进制转义，行式解析与声明比对会漏判）。
        changed = {item for item in diff.stdout.split("\0") if item.strip()}
        return sorted(changed & set(paths))
    except (OSError, subprocess.SubprocessError):
        return []

# ── 共享面准入闸门（task-shared-surface-admission，S3）──────────────────────
# 只检查**新增**写集声明：fragments / generated / serial 一律硬拒（各带结构化替代
# 通道与指引），--allow-shared-write + reason 仅放行 fragments / serial 的串行例外。
_ACTIVE_SURFACE_DECLARERS = frozenset({"pending", "claimed", "in_review"})

def _normalize_decl_path(raw: Any) -> str:
    """声明路径归一化（薄封装 :func:`orchd.declare.normalize_path`，单一真源）。"""
    from orchd.declare import normalize_path

    return normalize_path(raw)

def _absolute_decl_path(raw: Any) -> bool:
    """绝对路径/盘符路径声明：直接阻断（禁借未归一化路径绕过共享面比对）。"""
    from orchd.declare import is_absolute_decl_path

    return is_absolute_decl_path(raw)

def _declared_paths(task: Any, *, include_exempt: bool = True) -> list[tuple[str, str]]:
    """任务声明的共享面候选路径 → [(原始, 归一化)]。

    ``include_exempt`` 控制是否把 ``exempt_files`` 计入：它是「越界提交豁免」而非
    写集声明。注册新卡时以 ``files_to_edit`` 为本任务的写集真源；对既有任务补登
    豁免仍需检查（见 :func:`_surface_admission_gate` 的 ``exempt_policy``）。
    """
    if not isinstance(task, dict):
        return []
    out: list[tuple[str, str]] = []
    fields = ("files_to_edit", "exempt_files") if include_exempt else ("files_to_edit",)
    for field in fields:
        values = task.get(field)
        if not isinstance(values, list):
            continue
        for raw in values:
            key = _normalize_decl_path(raw)
            if key:
                out.append((str(raw), key))
    return out

def _surface_hit(path_key: str, specs: dict[str, Any]) -> tuple[Any, bool] | None:
    """归一化声明键命中共享面 → (SurfaceSpec, 是否整目录声明)；未命中返回 None。

    AC2：面类型判定收敛到 :func:`orchd.declare.surface_hit_spec`（只读注册表），
    本函数仅为既有调用点保留原名（单一真源，禁止双写）。
    """
    from orchd.declare import surface_hit_spec

    return surface_hit_spec(path_key, specs)

def _active_declarer_statuses(store: Any) -> dict[str, str]:
    """账本投影中的任务状态（无 store / 空账本时为空 dict → 建议面退化为全量）。"""
    if store is None:
        return {}
    try:
        state = store.replay()
    except Exception:
        return {}
    return {tid: getattr(st, "status", "") for tid, st in state.items()}

def _serial_depends_on(
    master: Any, spec: Any, task_id: str, statuses: dict[str, str],
) -> list[str]:
    """serial 面建议 depends_on：其它活动任务中声明了同一路径的任务 id（排序）。"""
    target = _normalize_decl_path(getattr(spec, "path", ""))
    out: list[str] = []
    for other in getattr(master, "tasks", None) or []:
        other_id = other.get("id", "") if isinstance(other, dict) else ""
        if not other_id or other_id == task_id:
            continue
        from orchd.contracts.events import TERMINAL_STATUSES

        other_status = statuses.get(other_id, "") if statuses else ""
        if other_status in TERMINAL_STATUSES:
            continue
        if statuses and other_status not in _ACTIVE_SURFACE_DECLARERS:
            continue
        if any(key == target for _raw, key in _declared_paths(other)):
            out.append(other_id)
    out.sort()
    return out

def _incremental_write_hint(task_id: str, path_key: str) -> str:
    """快照面声明的「写增量」指引（单一措辞，deps/census 按面分流）。"""
    normalized = _normalize_decl_path(path_key)
    if normalized in (".orchd/test_baseline.json", ".orchd/_full_regression.json"):
        return (f"证据文件 {normalized} 只允许 release 点写（full-regression / baseline "
                "记录通道），任务分支不得声明；请从写集中撤回该路径")
    if normalized == DEPS_TRUTH_PATH:
        target = f".orchd/shared/deps.d/{task_id}.json"
    elif normalized == "file-census-baseline.json":
        target = f".orchd/shared/census.d/{task_id}.json"
    else:
        target = (f".orchd/shared/deps.d/{task_id}.json / "
                  f".orchd/shared/census.d/{task_id}.json")
    return ("快照面只在 merge 点 materialize 单写，任务分支禁止整文件声明；"
            f"请改写为增量 {target}（每任务每面一个新增文件，合并时由 merge 点并入），"
            "或走 surface_refresh 声明刷新")

#: deps 真源路径：改它必然连带 generated 面与 conventions 串行面漂移。
DEPS_TRUTH_PATH = ".orchd/shared/deps.json"

#: deps 快照面的默认增量目录（真源优先取 ``SurfaceSpec.delta_dir``）。
DEPS_DELTA_DIR = ".orchd/shared/deps.d"


def _is_deps_delta_path(path: str, specs: Any) -> bool:
    """是否 ``deps.d/<task>.json`` 单文件（不匹配目录本身，也不匹配多级嵌套）。"""
    spec = specs.get("deps") if hasattr(specs, "get") else None
    delta_dir = str(getattr(spec, "delta_dir", "") or DEPS_DELTA_DIR).rstrip("/")
    prefix = delta_dir + "/"
    if not path.startswith(prefix):
        return False
    rest = path[len(prefix):]
    return bool(rest) and "/" not in rest and rest.endswith(".json") and rest != ".json"


def _deps_trigger_provenance(files: set[str], specs: Any) -> str | None:
    """deps 触发面的 provenance（``deps.d`` 更具体，两者并存时取它）。"""
    if any(_is_deps_delta_path(item, specs) for item in files):
        return "derived:surfaces:deps.d"
    if DEPS_TRUTH_PATH in files:
        return "derived:surfaces"
    return None


_DEPS_COMPANION_SURFACES: tuple[tuple[str, str], ...] = (
    ("dependency_graph", "deps.json 边表变更 → 依赖图生成视图须刷新"),
    ("file_census", "deps.json 变更常伴随模块文件增删 → 文件清点基线须刷新"),
)


_DEPS_COMPANION_SHARED: tuple[tuple[str, str], ...] = (
    (
        ".orchd/shared/conventions.md",
        "deps-conventions 生成块（模块/边计数）随 deps.json 变更漂移，serial 面须共享写",
    ),
)

def required_companion_declarations(
    files_to_edit: Any,
    specs: Any,
) -> dict[str, list[dict[str, str]]]:
    """由写集推导必带的连带声明（surface_refresh / shared_writes）。

    触发真源：写集含 ``.orchd/shared/deps.json``（快照）或
    ``.orchd/shared/deps.d/<task>.json``（增量）。两者都派生 generated 面刷新；
    conventions 只随 deps.json 以 shared_writes 进入任务分支写集——deps.d 路径下
    它是 merge-owned companion（由 merge 物化同事务刷新），任务分支仍禁写。
    判定只读面注册表，不新增第二套映射（generated 面的 path/generator 一律取
    ``SurfaceSpec``），返回项可直接并入任务定义交 ``normalize_refresh_entries`` 复核。

    Args:
        files_to_edit: 任务写集（任意可迭代路径）。
        specs: ``{面名: SurfaceSpec}``，来自 ``orchd.surfaces.load_surfaces``。

    Returns:
        ``{"surface_refresh": [...], "shared_writes": [...]}``；无触发文件时两个
        列表均为空（调用方据此跳过，不产生任何 warning）。
    """
    files = {_normalize_decl_path(item) for item in (files_to_edit or [])}
    if _deps_trigger_provenance(files, specs) is None:
        return {"surface_refresh": [], "shared_writes": []}
    refresh: list[dict[str, str]] = []
    for name, reason in _DEPS_COMPANION_SURFACES:
        spec = specs.get(name)
        if spec is None or getattr(spec, "mode", "") != "generated":
            continue
        refresh.append({
            "surface": name,
            "path": str(getattr(spec, "path", "")),
            "generator": str(getattr(spec, "generator", "") or ""),
            "reason": reason,
        })
    shared = [
        {"path": path, "reason": reason} for path, reason in _DEPS_COMPANION_SHARED
    ] if DEPS_TRUTH_PATH in files else []
    return {"surface_refresh": refresh, "shared_writes": shared}

def _companion_declaration_gate(
    *,
    master: Any,
    project_root: Path,
    scope_task: str | AmendScope | None = None,
    scope: AmendScope | None = None,
    allow_shared_write: list[str] | None = None,
    existing_tasks: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[str], dict[str, str]]:
    """连带声明闸门：把 ``required_companion_declarations`` 的结果并入任务定义。

    必须在 ``_surface_admission_gate`` 的准入判定**之前**调用——串行面追加进
    ``files_to_edit`` 的同时要拿到共享写放行，否则会被同一次 amend 判成违禁声明。
    串行面放行**必须带 reason**（``allow_shared_write_reason_missing``），故按路径
    产出派生理由（``{path: reason}``），不做全局覆盖，避免把 deps 理由安到别的面上。

    **作用域硬约束（code 审查实测纠正）**：默认只对「本次新增的任务」派生
    （``task_id`` 不在 ``existing_tasks``），或调用方显式 ``scope_task`` 点名的任务；
    否则全量 amend 会顺带改写数十个历史/终态任务的定义（实测 69 个、其中 42 个终态）。

    Returns:
        ``(warnings, allow_shared_write, allow_reasons)``。warnings 每项 ``type``
        为 ``register_companion_provenance``；第二个为补入串行面后的放行名单
        （返回新列表，入参不变）；第三个为 ``{归一化路径: 派生理由}``。
    """
    from orchd import surfaces as _surfaces

    specs = _surfaces.load_surfaces(project_root)
    allowed = list(allow_shared_write or [])
    allowed_keys = {_normalize_decl_path(item) for item in allowed if item}
    allow_reasons: dict[str, str] = {}
    known = existing_tasks or {}
    _scope = _resolve_scope(scope, scope_task)
    warnings: list[dict[str, Any]] = []
    for task in getattr(master, "tasks", None) or []:
        if not isinstance(task, dict):
            continue
        task_id = task.get("id", "")
        if _scope is not None and not _scope.allows(task_id):
            continue
        if _scope is None and task_id in known:
            # 未点名的既有任务一律不动：派生只服务本次新增声明。
            continue
        files = [str(item) for item in (task.get("files_to_edit") or [])]
        derived = required_companion_declarations(files, specs)
        if not derived["surface_refresh"] and not derived["shared_writes"]:
            continue
        file_keys = {_normalize_decl_path(item) for item in files}
        provenance = _deps_trigger_provenance(file_keys, specs) or "derived:surfaces"
        trigger = (
            DEPS_TRUTH_PATH
            if DEPS_TRUTH_PATH in file_keys
            else f"{DEPS_DELTA_DIR}/<task>.json"
        )
        entries = list(task.get(_surfaces.SURFACE_REFRESH_FIELD) or [])
        have = {
            str(item.get("surface"))
            for item in entries
            if isinstance(item, dict)
        }
        for item in derived["surface_refresh"]:
            if item["surface"] in have:
                warnings.append({
                    "type": "register_companion_provenance",
                    "task_id": task_id,
                    "field": _surfaces.SURFACE_REFRESH_FIELD,
                    "value": item["surface"],
                    "provenance": "explicit",
                    "message": f"{item['surface']} 已显式声明，派生不覆盖",
                })
                continue
            entries.append(item)
            have.add(item["surface"])
            warnings.append({
                "type": "register_companion_provenance",
                "task_id": task_id,
                "field": _surfaces.SURFACE_REFRESH_FIELD,
                "value": item["surface"],
                "provenance": provenance,
                "message": (f"写集含 {trigger} ⇒ 自动补登 {item['surface']}"
                            f"（{item['reason']}）"),
            })
        if entries:
            task[_surfaces.SURFACE_REFRESH_FIELD] = entries
        for item in derived["shared_writes"]:
            path = item["path"]
            key = _normalize_decl_path(path)
            source = "explicit"
            if key not in file_keys:
                files.append(key)
                file_keys.add(key)
                task["files_to_edit"] = files
                source = provenance
            if key not in allowed_keys:
                allowed.append(key)
                allowed_keys.add(key)
                allow_reasons[key] = item["reason"]
            warnings.append({
                "type": "register_companion_provenance",
                "task_id": task_id,
                "field": "shared_writes",
                "value": key,
                "provenance": source,
                "message": (f"写集含 {trigger} ⇒ 自动取得 {key} 共享写放行"
                            f"（{item['reason']}）"),
            })
    return warnings, allowed, allow_reasons

def _surface_refresh_gate(
    *,
    master: Any,
    project_root: Path,
    scope_task: str | AmendScope | None = None,
    scope: AmendScope | None = None,
) -> list[dict[str, Any]]:
    """generated 面刷新声明闸门：归一化 + 全套校验，返回信息型 warning。

    ``surface_refresh`` 只允许 generated 面、reason 非空、path/generator 与注册表
    一致、不与 files_to_edit/exempt_files 重复；不合规聚合 raise E007（不落盘）。
    命中时写 ``surface_refresh_declared`` warning（可审计：哪个任务刷新哪个面）。
    """
    from orchd import surfaces as _surfaces

    specs = _surfaces.load_surfaces(project_root)
    _scope = _resolve_scope(scope, scope_task)
    warnings: list[dict[str, Any]] = []
    blocking: list[dict[str, Any]] = []
    for task in getattr(master, "tasks", None) or []:
        if not isinstance(task, dict):
            continue
        task_id = task.get("id", "")
        if _scope is not None and not _scope.allows(task_id):
            continue
        entries = task.get(_surfaces.SURFACE_REFRESH_FIELD)
        if not entries:
            continue
        try:
            normalized = _surfaces.normalize_refresh_entries(
                specs, entries,
                declared_paths=[raw for raw, _key in _declared_paths(task)],
            )
        except OrchdError as exc:
            details = exc.details if isinstance(exc.details, list) else []
            for detail in details:
                item = dict(detail) if isinstance(detail, dict) else {}
                item.setdefault("task_id", task_id)
                item.setdefault("rule", "surface_refresh")
                blocking.append(item)
            if not details:
                blocking.append({
                    "rule": "surface_refresh",
                    "task_id": task_id,
                    "reason": exc.message,
                })
            continue
        task[_surfaces.SURFACE_REFRESH_FIELD] = normalized
        for entry in normalized:
            warnings.append({
                "type": "surface_refresh_declared",
                "task_id": task_id,
                "surface": entry["surface"],
                "path": entry["path"],
                "reason": entry["reason"],
                "message": (f"generated 面 {entry['path']} 由本任务受控刷新"
                            f"（{entry['generator']}）：{entry['reason']}"),
            })
    if blocking:
        raise OrchdError(
            ErrorCode.E007,
            f"surface_refresh_blocked: {len(blocking)} 条刷新声明未通过校验",
            blocking,
        )
    return warnings

def _runtime_state_blockers(
    *,
    project_root: Path,
    master: Any,
    existing_tasks: dict[str, dict[str, Any]],
    scope_task: str | AmendScope | None = None,
    scope: AmendScope | None = None,
) -> list[dict[str, Any]]:
    """新增声明中的 gitignored 运行态 → 阻断明细（AC2：直接拒绝并说明原因）。

    判据只读声明域 + ``git check-ignore``（:func:`orchd.declare.is_runtime_state_declaration`），
    只查**新增**声明（previous 存量不动，避免历史卡的既有豁免被追溯判红）。
    """
    from orchd.declare import is_runtime_state_declaration

    out: list[dict[str, Any]] = []
    _scope = _resolve_scope(scope, scope_task)
    for task in getattr(master, "tasks", None) or []:
        if not isinstance(task, dict):
            continue
        task_id = task.get("id", "")
        if _scope is not None and not _scope.allows(task_id):
            continue
        previous = existing_tasks.get(task_id) or {}
        previous_keys = {
            key for _raw, key in _declared_paths(previous)
        }
        added = [
            raw for raw, key in _declared_paths(task) if key not in previous_keys
        ]
        for hit in is_runtime_state_declaration(project_root, added):
            out.append({
                "rule": "surface_admission",
                "task_id": task_id,
                "reason": hit["reason"],
                "declared": hit["path"],
                "channel": "amend" if previous else "register",
                "hint": hit["hint"],
            })
    return out

def _register_invariant_gate(
    *,
    master: Any,
    existing_tasks: dict[str, dict[str, Any]] | None,
    project_root: Path | None,
    store: Any = None,
    scope: AmendScope | None = None,
    scope_task: str | AmendScope | None = None,
    companion: bool | None = None,
) -> list[dict[str, Any]]:
    """注册期仓库级不变式：closeout 清单覆盖、提案字段、verify 既有红归因。

    求值面是**变更集**：有 scope 时取 scope 点名任务，无 scope 时取与既有快照
    不同的任务（新增 + 被改动的）。这样既有 ``*-closeout`` 经 amend 修改
    ``depends_on`` 时同样会被复检，清单与依赖集不会漂移。

    写盘（清单派生 + ``depends_on`` 回写）只在 ``store`` 非 None 时发生——
    ``orchd/draft/diagnose.py`` 也走 ``_surface_admission_gate``，预览必须零副作用。

    Returns:
        warning 列表（``closeout_manifest`` / ``closeout_manifest_uncovered`` /
        ``closeout_manifest_pending``）。
    Raises:
        OrchdError(E007): 提案出现未登记字段（details 给 ``$.tasks[id].field``
        路径与修复建议）；清单成员为空；跨 source 依赖无法由单 source 清单表达；
        或连带清单写盘后仍未覆盖。
    """
    from .invariants import (
        CLOSEOUT_SUFFIX,
        companion_enabled as _companion_enabled,
        covered_closeouts,
        ensure_closeout_manifest,
        load_package_manifests,
        uncovered_closeouts,
        unknown_task_fields,
    )

    tasks = [task for task in (getattr(master, "tasks", None) or [])
             if isinstance(task, dict) and task.get("id")]
    scope_obj = _resolve_scope(scope, scope_task)
    known = existing_tasks or {}
    if scope_obj is not None:
        changed = [task for task in tasks if scope_obj.allows(str(task["id"]))]
    else:
        changed = [task for task in tasks if known.get(str(task["id"])) != task]
    if not changed:
        return []

    field_gaps = unknown_task_fields(changed)
    if field_gaps:
        raise OrchdError(
            ErrorCode.E007,
            (f"task_schema_unknown_field: {len(field_gaps)} 个提案字段未在 TASK_FIELDS "
             "登记（按 details 修正提案后重试，本次不写入 .orchd/_master.json）"),
            field_gaps,
        )

    enabled = _companion_enabled() if companion is None else bool(companion)
    writable = store is not None and project_root is not None
    warnings: list[dict[str, Any]] = []
    changed_closeouts = [task for task in changed
                         if str(task["id"]).endswith(CLOSEOUT_SUFFIX)]
    manifests = load_package_manifests(project_root) if changed_closeouts else []
    covered_by: dict[str, set[str]] = {}
    for manifest in manifests:
        manifest_source = str(manifest.get("source") or "")
        for covered_id in covered_closeouts(manifest):
            covered_by.setdefault(covered_id, set()).add(manifest_source)
    for task in changed_closeouts:
        task_id = str(task["id"])
        task_source = str(task.get("source") or "")
        if not enabled or not writable:
            continue
        sources = covered_by.get(task_id) or set()
        if sources and task_source not in sources:
            # 已被别的包清单以 legacy_closeouts 覆盖：不属于本 source 的清单职责。
            continue
        report = ensure_closeout_manifest(
            tasks=tasks, project_root=project_root, closeout_id=task_id)
        action = report.get("action")
        if action == "empty_depends_on":
            raise OrchdError(
                ErrorCode.E007,
                (f"closeout_manifest_empty: {task_id} 无可推导的清单成员，空 tasks "
                 "清单会被 tests/contract/test_package_manifests.py 判红"),
                [report],
            )
        if action == "cross_source":
            raise OrchdError(
                ErrorCode.E007,
                (f"closeout_manifest_cross_source: {task_id} 的依赖跨 source，"
                 "单 source 清单无法表达"),
                [report],
            )
        if action == "unknown_dependency":
            raise OrchdError(
                ErrorCode.E007,
                (f"closeout_manifest_unknown_dependency: {task_id} 的 depends_on 含"
                 "未注册 id 或别的 closeout，清单无法对账"),
                [report],
            )
        if action not in {"created", "updated"}:
            continue
        warnings.append({
            "type": "closeout_manifest",
            "task_id": report["task_id"],
            "action": report["action"],
            "path": report["path"],
            "added_tasks": report.get("added_tasks", []),
            "appended_depends_on": report.get("appended_depends_on", []),
            "message": (f"已按 source 派生 {report['path']}，随本次 amend 一并提交"),
            "hint": ("清单路径已纳入 amend 自动提交（extra_commit_paths）；"
                     "若提交被跳过（非 main 分支），需手动 git add"),
        })
        normalized = report.get("normalized_depends_on") or []
        if normalized:
            warnings.append({
                "type": "closeout_manifest_normalized",
                "task_id": report["task_id"],
                "removed": normalized,
                "message": (f"{task_id} 的 depends_on 含重复或自指 id {normalized}，"
                            "已归一（清单 tasks 必须 id 唯一且不含 closeout 自身）"),
                "hint": "若期望这些依赖生效，请改用不重复的已注册同 source 任务 id",
            })

    gaps = [gap for gap in uncovered_closeouts(tasks, load_package_manifests(project_root))
            if gap["task_id"] in {str(task["id"]) for task in changed_closeouts}]
    if gaps and enabled and writable:
        raise OrchdError(
            ErrorCode.E007,
            (f"closeout_manifest_persist_failed: {len(gaps)} 个 closeout 生成清单后"
             "仍未覆盖（按 details 修复 source 或手写清单）"),
            gaps,
        )
    if gaps and enabled and not writable:
        warnings.append({
            "type": "closeout_manifest_pending",
            "closeouts": gaps,
            "message": "预览路径不落盘：真实注册时会派生清单覆盖这些 closeout",
        })
    elif gaps:
        warnings.append({
            "type": "closeout_manifest_uncovered",
            "closeouts": gaps,
            "message": ("连带清单生成已关闭（--no-companion / ORCHD_NO_COMPANION），"
                        "注册继续但 test_package_manifests.py 将全红"),
            "hint": ("去掉 --no-companion 后重跑注册，或手写 "
                     ".orchd/shared/*-manifest.json 并在同一提交中补齐"),
        })

    return warnings


def _surface_admission_gate(
    *,
    master: Any,
    existing_tasks: dict[str, dict[str, Any]],
    project_root: Path,
    store: Any = None,
    allow_shared_write: list[str] | None = None,
    surface_reason: str | None = None,
    allow_reasons: dict[str, str] | None = None,
    scope_task: str | AmendScope | None = None,
    scope: AmendScope | None = None,
    exempt_policy: str = "all",
    companion: bool | None = None,
) -> list[dict[str, Any]]:
    """共享面准入闸门（只拦本次新增声明），返回放行类 warning 列表。

    硬拒项（fragments / generated / 缺 reason 的 allow）聚合后一次 raise E007；
    details 每项含 surface/mode/path/declared/usage/hint（Windows 声明路径已归一化）。

    ``exempt_policy`` 决定 ``exempt_files`` 的检查口径：

    - ``"all"``（默认）：两个声明域都查（revive / 迁移 / 单测直调的严格口径）；
    - ``"amend_only"``：新注册任务的 ``exempt_files`` 视作「越界提交豁免」而**不是**
      写集声明，只查既有任务的豁免新增。注册期即按整份写集声明的只有
      ``files_to_edit``；否则「信封透传 optional 字段」会被误判为片段面整文件声明。

    连带声明（task-register-companion-derive）在本函数**内部**派生：写集含 deps
    真源时先补登 surface_refresh、把串行面并入写集并取得放行，缺 ``--reason`` 时用
    派生理由补位——不依赖调用方另加一步，删掉这段逻辑即会被准入闸门判红。
    """
    from orchd import surfaces as _surfaces

    _scope = _resolve_scope(scope, scope_task)
    companion_warnings, allow_shared_write, derived_reasons = (
        _companion_declaration_gate(
            master=master, project_root=project_root, scope=_scope,
            allow_shared_write=allow_shared_write,
            existing_tasks=existing_tasks,
        )
    )
    reason_by_path = {
        _normalize_decl_path(key): value
        for key, value in {**(allow_reasons or {}), **derived_reasons}.items()
        if value
    }

    specs = _surfaces.load_surfaces(project_root)
    # 快照/串行/证据面禁写集合与 pre-commit、done 自动提交同源（此处只做准入指引）。
    blocked_paths = _surfaces.snapshot_blocked_paths(project_root)
    allowed = {
        key for key in (_normalize_decl_path(p) for p in (allow_shared_write or []))
        if key
    }
    reason_text = (
        surface_reason.strip() if isinstance(surface_reason, str) else ""
    )
    statuses_cache: dict[str, dict[str, str]] = {}

    def _statuses() -> dict[str, str]:
        if "value" not in statuses_cache:
            statuses_cache["value"] = _active_declarer_statuses(store)
        return statuses_cache["value"]

    warnings: list[dict[str, Any]] = []
    # gitignored 运行态进入声明即拒，与共享面准入同一次 E007 聚合。
    blocking: list[dict[str, Any]] = _runtime_state_blockers(
        project_root=project_root,
        master=master,
        existing_tasks=existing_tasks,
        scope=_scope,
    )

    for task in getattr(master, "tasks", None) or []:
        if not isinstance(task, dict):
            continue
        task_id = task.get("id", "")
        if _scope is not None and not _scope.allows(task_id):
            continue
        previous = existing_tasks.get(task_id) or {}
        check_exempt = exempt_policy == "all" or bool(previous)
        previous_keys = {
            key for _raw, key in _declared_paths(previous, include_exempt=check_exempt)
        }
        added: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw, key in _declared_paths(task, include_exempt=check_exempt):
            if key in previous_keys or key in seen:
                continue
            seen.add(key)
            added.append((raw, key))
        for raw, key in added:
            if _absolute_decl_path(raw):
                blocking.append({
                    "rule": "surface_admission",
                    "task_id": task_id,
                    "reason": "declaration_path_not_relative",
                    "declared": raw,
                    "channel": "amend" if previous else "register",
                    "hint": ("文件写集路径必须是项目内相对路径；绝对路径/盘符路径"
                             "无法与共享面注册表归一化比对，直接阻断"),
                })
                continue
            hit = _surface_hit(key, specs)
            if hit is None:
                # 非注册面但命中禁写集合 ⇒ 证据文件 / deps 真源等固定快照路径。
                if _surfaces.is_snapshot_blocked(key, blocked_paths):
                    blocking.append({
                        "rule": "surface_admission",
                        "task_id": task_id,
                        "reason": "snapshot_path_blocked",
                        "semantic_label": "snapshot_path_blocked",
                        "path": key,
                        "declared": raw,
                        "channel": "amend" if previous else "register",
                        "hint": _incremental_write_hint(task_id, key),
                    })
                continue
            spec, whole_dir = hit
            mode = getattr(spec, "mode", "")
            detail: dict[str, Any] = {
                "rule": "surface_admission",
                "task_id": task_id,
                "surface": spec.name,
                "mode": mode,
                "path": getattr(spec, "path", ""),
                "declared": raw,
                "channel": "amend" if previous else "register",
                "allow_shared_write": key in allowed,
            }
            if whole_dir:
                detail["declared_dir"] = getattr(spec, "dir", "") or ""
            if mode == "generated":
                # 修复命令单一真源（task-design-amend-single-source AC2 返工）：
                # usage 与 fragments/serial/snapshot 同出 declaration_fix_command。
                command = _surfaces.generator_command(getattr(spec, "generator", None))
                detail.update({
                    "reason": "generated_surface_rejected",
                    "allow_shared_write_permitted": False,
                    "generator_command": command,
                    "usage": _surfaces.declaration_fix_command(
                        task_id, mode="generated", path=key,
                        generator=getattr(spec, "generator", None)),
                    "hint": _incremental_write_hint(task_id, key),
                })
                blocking.append(detail)
                continue
            if mode == "snapshot":
                # snapshot 正式面：任务分支只写增量，主产物由 merge 点引擎物化。
                # 修复命令单一真源（task-design-amend-single-source AC2）。
                detail.update({
                    "reason": "snapshot_surface_rejected",
                    "semantic_label": "snapshot_path_blocked",
                    "allow_shared_write_permitted": False,
                    "delta_dir": getattr(spec, "delta_dir", "") or "",
                    "usage": _surfaces.declaration_fix_command(
                        task_id, mode="snapshot", path=key,
                        delta_dir=getattr(spec, "delta_dir", "") or None),
                    "hint": _incremental_write_hint(task_id, key),
                })
                blocking.append(detail)
                continue
            if key in allowed and not (reason_by_path.get(key) or reason_text):
                detail.update({
                    "reason": "allow_shared_write_reason_missing",
                    "hint": ("--allow-shared-write 必须配非空 --reason \"<理由>\"；"
                             "该旗标仅放行 fragments / serial 的串行例外"),
                })
                blocking.append(detail)
                continue
            if mode == "fragments":
                if key in allowed:
                    warnings.append({
                        **detail,
                        "type": "surface_declaration_override",
                        "allow_reason": reason_text,
                        "message": (f"{spec.path} 属 fragments 面，经 --allow-shared-write "
                                    "显式放行（串行例外）"),
                    })
                    continue
                detail.update({
                    "reason": "fragments_surface_rejected",
                    "allow_shared_write_permitted": True,
                    "usage": _surfaces.declaration_fix_command(
                        task_id, mode="fragments", path=raw),
                    "hint": ("fragments 面按片段交付，不得以任务写集声明整份文件；"
                             "确需串行例外时加 --allow-shared-write <path> --reason <理由>"),
                })
                blocking.append(detail)
                continue
            # serial 面：默认只 warning 并给建议 depends_on（rules/surfaces.md §2），
            # 并行才走 --allow-shared-write + 非空 reason 的串行例外。
            if key in allowed:
                warnings.append({
                    **detail,
                    "type": "surface_declaration_override",
                    "allow_reason": reason_text,
                    "message": (f"{spec.path} 属 serial 面，经 --allow-shared-write "
                                "显式放行（串行写入）"),
                })
                continue
            warnings.append({
                **detail,
                "type": "serial_surface_declaration",
                "reason": "serial_surface_declaration",
                "suggested_depends_on": _serial_depends_on(
                    master, spec, task_id, _statuses()),
                "usage": _surfaces.declaration_fix_command(
                    task_id, mode="serial", path=raw),
                "hint": (f"{spec.path} 属 serial 面，建议用 depends_on 与同面写者串行；"
                         "确需并行时加 --allow-shared-write <path> --reason <理由>"),
                "message": (f"{spec.path} 属 serial 面，已放行但须串行写入"
                            "（建议 depends_on，见 suggested_depends_on）"),
            })

    if blocking:
        raise OrchdError(
            ErrorCode.E007,
            (f"surface_admission_blocked: {len(blocking)} 条共享面声明未通过准入"
             "（按 details 改走片段/生成器通道，或撤回该声明后重试）"),
            blocking,
        )
    invariant_warnings = _register_invariant_gate(
        master=master,
        existing_tasks=existing_tasks,
        project_root=project_root,
        store=store,
        scope=_scope,
        companion=companion,
    )
    return companion_warnings + warnings + invariant_warnings

# ── changelog 交付方式（AC4：--require-assembled 与片段互斥消解）────────────
# 写集含 changelog 面且 verify 要求 fragments=0 时摘要内嵌版本节，否则片段交付。
REQUIRE_ASSEMBLED_FLAG = "--require-assembled"
MODE_FRAGMENT = "fragment"
MODE_INLINE = "inline"

def _changelog_face_paths(spec: Any, write_set: Any) -> list[str]:
    """写集中命中 changelog 面的路径（``spec.path`` 精确或 ``spec.dir`` 前缀）。"""
    path_key = _normalize_decl_path(getattr(spec, "path", ""))
    dir_key = _normalize_decl_path(getattr(spec, "dir", "") or "")
    hits: list[str] = []
    for raw in write_set or []:
        key = _normalize_decl_path(raw)
        if key and (key == path_key
                    or (dir_key and (key == dir_key or key.startswith(dir_key + "/")))):
            hits.append(key)
    return hits

def changelog_delivery(
    task_def: Any,
    project_root: Path | None,
    *,
    verify_command: str | None = None,
) -> dict[str, Any]:
    """判定 changelog 摘要交付方式（AC4）。

    写集含 changelog 面 **且** verify 含 ``--require-assembled`` ⇒ ``inline``
    （版本节内嵌，``fragments=0`` 与落地在册才可同时满足）；否则 ``fragment``
    （既有语义：写片段、由 done 纳入本次提交）。
    """
    from orchd import surfaces as _surfaces

    task = task_def if isinstance(task_def, dict) else {}
    spec = None
    if project_root is not None:
        spec = _surfaces.load_surfaces(project_root).get("changelog")
    write_set = [str(item) for item in (task.get("files_to_edit") or [])]
    face_paths = _changelog_face_paths(spec, write_set) if spec is not None else []
    command = verify_command
    if command is None:
        command = str(task.get("verify_command") or "")
    require_assembled = REQUIRE_ASSEMBLED_FLAG in command
    inline = bool(require_assembled and face_paths)
    if inline:
        reason = (f"verify 含 {REQUIRE_ASSEMBLED_FLAG} 且写集含 changelog 面（"
                  + "、".join(face_paths) + "）⇒ 摘要行进版本节、不落片段文件")
    elif require_assembled:
        reason = (f"verify 含 {REQUIRE_ASSEMBLED_FLAG} 但写集未含 changelog 面"
                  " ⇒ 片段交付")
    else:
        reason = "verify 未要求汇编 ⇒ 片段交付（由 done 纳入本次提交）"
    return {
        "mode": MODE_INLINE if inline else MODE_FRAGMENT,
        "surface": "changelog" if spec is not None else "",
        "require_assembled": require_assembled,
        "changelog_face_paths": sorted(face_paths),
        "reason": reason,
    }

def insert_changelog_summary_inline(
    project_root: Path,
    task_id: str,
    category: str,
    summary: str,
    *,
    version: str | None = None,
    spec: Any = None,
) -> dict[str, Any]:
    """把摘要行写入版本节对应 section（**不**落地片段文件，AC4）。

    复用 ``orchd.surface_assembly`` 的定位/插入原语（锚区 / section / 空行收口），
    与 ``surfaces assemble`` 排版单一真源；写盘经 ``surfaces._atomic_write_text``
    （既有原子写入口，不新增裸写点）。幂等：该行已在文件中则不重复写。

    Returns:
        ``{"written", "path", "anchor", "section", "line", "fragments": 0, "reason"?}``。
    """
    from orchd import surfaces as _surfaces
    from orchd.surface_assembly import (
        _anchor_index,
        _find_section,
        _section_end,
        _trim_blank_before,
    )

    root = Path(project_root)
    if spec is None:
        spec = _surfaces.load_surfaces(root)["changelog"]
    line = _surfaces.render_line(spec, task_id, summary)
    _surfaces.validate_fragment(spec, task_id, line)
    path = root / spec.path
    try:
        text = path.read_text(encoding=_surfaces.FRAGMENT_ENCODING)
    except (OSError, UnicodeDecodeError):
        return {"written": False, "path": spec.path,
                "reason": "changelog_unreadable", "fragments": 0}
    anchor = (f"## [{version}]" if version
              else str(getattr(spec, "anchor", "") or ""))
    lines = text.replace("\r\n", "\n").split("\n")
    anchor_index = _anchor_index(lines, anchor)
    if anchor_index is None:
        return {"written": False, "path": spec.path, "anchor": anchor,
                "reason": "anchor_missing", "fragments": 0}
    if line.strip() in {item.strip() for item in lines}:
        return {"written": False, "path": spec.path, "anchor": anchor,
                "line": line, "reason": "already_present", "fragments": 0}
    header = str((getattr(spec, "sections", {}) or {}).get(category) or "")
    if not header:
        return {"written": False, "path": spec.path, "anchor": anchor,
                "reason": "section_unmapped", "category": category, "fragments": 0}
    region_end = len(lines)
    for index in range(anchor_index + 1, len(lines)):
        stripped = lines[index].strip()
        if stripped.startswith("## ") and not stripped.startswith("### "):
            region_end = index
            break
    section_index = _find_section(lines, anchor_index, region_end, header)
    if section_index is not None:
        position = _trim_blank_before(
            lines, _section_end(lines, section_index, region_end), section_index
        )
        payload = [line]
    else:
        position = _trim_blank_before(lines, region_end, anchor_index)
        payload = ["", header.strip(), line]
    lines[position:position] = payload
    _surfaces._atomic_write_text(path, "\n".join(lines))
    return {"written": True, "path": spec.path, "anchor": anchor,
            "section": header.strip(), "line": line, "fragments": 0}
