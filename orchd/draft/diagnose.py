"""把「注册期会发生什么」渲染成诊断项（复用结构/质量/source/共享面/deps/预演真源）。"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode, OrchdError, WARNING_CODES
from orchd.schema_policy import required_task_fields
from orchd.spec.quality import validate_quality
from orchd.spec.sources import (
    NEW_TASK_SOURCE_MISSING_MESSAGE,
    new_task_source_missing,
    validate_source,
)
from orchd.spec.structure import Master, validate_structure
from orchd.spec.verify_cmd import _basetemp_platform_issues
from orchd.spec.verify_preview import preview_verify_command
from orchd.surface_role import enabled_faces

from .common import (
    _BLOCKING_PREVIEW_CLASSES,
    _BLOCKING_QUALITY_CODES,
    CROSS_PLATFORM_BASETEMP,
    _TASK_ID_RE,
    _diag,
    _or_empty_list,
)
from .derive import _is_code_task, _related_tests, _synthesize_verify_command

def _patched_master(master: Master, card: dict[str, Any]) -> Master:
    raw = copy.deepcopy(master.raw)
    tasks = raw.setdefault("tasks", [])
    if not isinstance(tasks, list):
        tasks = []
    tasks.append(copy.deepcopy(card))
    raw["tasks"] = tasks
    return Master(raw=raw, source_path=master.source_path)


def _new_task_path(master: Master, card: dict[str, Any]) -> str:
    """新任务在 patched master 中的 JSON Path 前缀。"""
    try:
        idx = len(master.tasks) - 1
    except Exception:  # noqa: BLE001
        idx = 0
    return f"$.tasks[{idx}]"


def _collect_validation_diags(
    errors: list[Any],
    task_path: str,
    *,
    task_id: str | None,
    level_by_code: dict[ErrorCode, str] | None = None,
) -> list[dict]:
    """把 ValidationError 过滤到新任务并转成诊断项。"""
    level_by_code = level_by_code or {}
    out: list[dict] = []
    for err in errors:
        path = str(getattr(err, "path", "") or "")
        if not (path == task_path or path.startswith(task_path + ".") or
                path.startswith(task_path + "[")):
            continue
        code = getattr(getattr(err, "code", None), "name", "E007")
        raw_code = getattr(err, "code", None)
        level = level_by_code.get(raw_code, "block") if isinstance(raw_code, ErrorCode) else "block"
        out.append(_diag(code, level, str(getattr(err, "message", "")),
                         task=task_id, path=path))
    return out


def _quality_level(code: Any) -> str:
    return "block" if code in _BLOCKING_QUALITY_CODES else "warn"


def _diagnose_card(
    card: dict[str, Any],
    project_root: Path,
    master: Master,
    diags: list[dict],
) -> dict[str, Any]:
    """跑全部只读门禁，返回诊断扩展（verify / depends / exempt / 粒度 / 面 / 边）。"""
    extras: dict[str, Any] = {
        "verify": {"proposed_command": None, "tests": [], "basetemp_issues": [],
                   "preview": None},
        "depends_on": {"candidates": []},
        "exempt_files": {"candidates": [], "declared": []},
        "granularity": {"files": 0, "hours": 0, "ac": 0, "over_limit": []},
        "surfaces": {"warnings": [], "blocked": []},
        "deps_edges": {"warnings": [], "blocked": []},
    }

    task_id = str(card.get("id") or "")
    files = [str(item) for item in _or_empty_list(card.get("files_to_edit"))]
    acs = _or_empty_list(card.get("acceptance_criteria"))

    # 0a) 资源 fail-closed：schema 缺失时不得把 FileNotFoundError 升级成 E999；
    #     deps.json 缺失时不得静默跳过依赖边诊断（两边都给 block 级诊断）。
    from orchd.spec.schema import _resolve_schema_path

    schema_file = Path(_resolve_schema_path())
    if not schema_file.is_file():
        diags.append(_diag(
            "E001", "block", f"缺 schema 文件：{schema_file}",
            task=task_id or None,
            hint=("引擎 v3 schema 缺失：请重新安装 orchd 1.7 资源"
                  "（schema/v3/_master.schema.json）后重试；"
                  "1.7 只接受 schema_version=3"),
        ))
        return extras
    deps_file = Path(project_root) / ".orchd" / "shared" / "deps.json"
    deps_missing = not deps_file.is_file()
    # deps 面是否生效按仓角色判定：宿主默认关闭，显式声明后启用；引擎仓恒开。
    deps_face_on = "deps" in enabled_faces(project_root)
    deps_required = deps_face_on and _is_code_task(files)
    if deps_missing and deps_required:
        diags.append(_diag(
            "E007", "block",
            "缺 .orchd/shared/deps.json：依赖边诊断无法执行（fail-closed，不再静默跳过）",
            task=task_id or None,
            hint="恢复 .orchd/shared/deps.json 后重试；无依赖图时不得输出 ok=true",
        ))
    elif deps_missing:
        degraded = "deps_missing" if deps_face_on else "deps_face_off"
        extras["deps_edges"]["degraded"] = degraded
        diags.append(_diag(
            "E042" if deps_face_on else "deps_face_off", "warn",
            ("缺 .orchd/shared/deps.json：本卡未触及代码根，依赖边诊断降级（deps_missing）"
             if deps_face_on else
             "deps 面未启用：跳过依赖边诊断（deps_face_off；需要时在 "
             ".orchd/shared/surfaces.json 显式声明 deps）"),
            task=task_id or None,
        ))

    # 0) verify 面（合成建议 / 跨平台 basetemp）
    verify_cmd = str(card.get("verify_command") or "")
    related = _related_tests(files, project_root)
    suggested = verify_cmd or (
        _synthesize_verify_command(related)
        if related and _is_code_task(files)
        else None
    )
    extras["verify"] = {
        "proposed_command": suggested,
        "proposed_source": (
            "declared" if verify_cmd
            else ("derived_suggestion" if suggested else None)
        ),
        "tests": related,
        "basetemp_issues": [],
        "preview": None,
    }
    if verify_cmd:
        extras["verify"]["basetemp_issues"] = list(_basetemp_platform_issues(verify_cmd))
        for issue in extras["verify"]["basetemp_issues"]:
            diags.append(_diag("E027", "block", f"verify_command basetemp 非跨平台：{issue}",
                               task=task_id,
                               hint=f"改用 {CROSS_PLATFORM_BASETEMP} 模板"))
    elif _is_code_task(files):
        diags.append(_diag("E022", "block",
                           "缺 verify_command 且本卡含代码文件：注册会被 E022 阻断",
                           task=task_id,
                           hint=(f"建议 verify_command：{suggested}" if suggested
                                 else "补充可推导的测试文件声明，或显式给出 verify_command")))

    # 1) id 形状 / 重复（缺省由 check_payload 按 name 派生后再进本函数）
    if not task_id:
        diags.append(_diag(
            "E007", "block",
            "任务缺少 id：未给 name 无法派生 task-<slug>",
            task=task_id or None,
            hint="补 name（注册时自动派生 id）或显式写 id"))
    elif not _TASK_ID_RE.match(task_id):
        diags.append(_diag("E007", "block", f"id 不符合 ^task-[a-z0-9-]+$：{task_id}",
                           task=task_id))
    else:
        existing_ids = {
            str(task.get("id"))
            for task in master.tasks
            if isinstance(task, dict) and task.get("id")
        }
        if task_id in existing_ids:
            diags.append(_diag("E007", "block",
                               f"register_proposal_dup_id：id 已存在于 _master.json：{task_id}",
                               task=task_id,
                               hint="换 name/显式 id，或确认是既有任务而非新注册"))

    # 2) 必填字段
    required = sorted(required_task_fields())
    missing = [
        field for field in required
        if field not in card or card.get(field) in (None, "", [])
    ]
    if missing:
        diags.append(_diag("E007", "block",
                           "缺必填字段：" + "、".join(missing),
                           task=task_id or None,
                           hint="补齐 Layer A 语义核后重跑 draft check"))
        return extras

    if new_task_source_missing(card):
        diags.append(_diag(
            "E025", "block", NEW_TASK_SOURCE_MISSING_MESSAGE,
            task=task_id or None,
            hint=("补齐 source（idea:<ref> / roadmap:<ref> 或外部来源 "
                  "debug:manual）后重跑 draft check"),
        ))

    # 3) 结构 / 质量 / source（在 patched master 上按 $.tasks[last] 过滤）
    patched = _patched_master(master, card)
    task_path = _new_task_path(patched, card)

    diags.extend(_collect_validation_diags(
        validate_structure(patched), task_path, task_id=task_id or None))
    diags.extend(_collect_validation_diags(
        validate_quality(patched), task_path, task_id=task_id or None,
        level_by_code={code: ("warn" if code.name in WARNING_CODES else "block")
                       for code in ErrorCode}))
    try:
        diags.extend(_collect_validation_diags(
            validate_source(patched, project_root), task_path, task_id=task_id or None))
    except Exception as exc:  # noqa: BLE001 - source 面异常降级为诊断，不炸整份报告
        diags.append(_diag("E025", "warn", f"source 校验执行异常：{exc}", task=task_id))

    # 3b) 设计注册门禁（C4：与 amend --register 同口径）
    # 旧版预览只跑 structure/quality/source，``gate_register`` 从未调用，导致
    # 「draft check 绿灯、register E059」两套口径。此处以 scope=本卡调用同一门禁，
    # 级别取 gate_level("register")（hard→block / warn→warn），设计卡再补 card map。
    try:
        from orchd.design import check as design_check
        from orchd.design import meta as design_meta
        from orchd.design.policy import PolicyError, load_policy

        orchd_dir = Path(project_root) / ".orchd"
        if not orchd_dir.is_dir():
            orchd_dir = Path(project_root)
        policy = load_policy(orchd_dir)
        gate = design_check.gate_level(policy, "register")
        if gate != "off":
            issues = design_check.gate_register(
                patched.tasks, policy, scope_ids={task_id} if task_id else None)
            if card.get("kind") == "design":
                design_id = str(
                    card.get("design_id")
                    or (task_id[5:] if task_id.startswith("task-") else ""))
                documents = design_check.design_documents(
                    project_root, patched.tasks, policy)
                text = documents.get(design_id)
                if text:
                    try:
                        meta = design_meta.parse_meta(text)
                        card_map = design_meta.parse_card_map(text)
                    except design_meta.DesignFormatError:
                        card_map = None
                    if card_map is not None:
                        issues.extend(design_check.check_card_map(
                            card_map, design_id=design_id,
                            version=str(meta.get("version") or "")))
            for issue in issues:
                code = design_check.DESIGN_ERROR_CODES.get(issue.label)
                diags.append(_diag(
                    code.name if code is not None else "E044",
                    "block" if gate == "hard" else "warn",
                    f"{issue.label}: {issue.message}",
                    task=task_id or None,
                    path=issue.path,
                    hint=("与 amend --register 同一门禁：先按 rules/design.md 补齐"
                          "设计载体后重跑 draft check")))
    except PolicyError as exc:
        diags.append(_diag(
            "E056", "block", f"设计策略非法：{exc}", task=task_id or None,
            hint="修正 .orchd/shared/design.json 后重试"))
    except OrchdError:
        raise
    except Exception as exc:  # noqa: BLE001 - 预览诊断降级为可见告警，不炸整份报告
        diags.append(_diag(
            "E044", "warn", f"设计门禁执行异常：{exc}", task=task_id or None))

    # 4) 共享面闸门（新声明只登记 files_to_edit；exempt 视作越界豁免）
    try:
        from orchd.cli.commands.control.declarations import _surface_admission_gate

        warnings = _surface_admission_gate(
            master=patched,
            existing_tasks={str(t.get("id")): t for t in master.tasks
                            if isinstance(t, dict) and t.get("id")},
            project_root=project_root,
            exempt_policy="amend_only",
            scope_task=task_id or None,
        )
        for warning in warnings:
            extras["surfaces"]["warnings"].append(warning)
            diags.append(_diag("E007", "warn",
                               f"共享面 warning：{warning.get('type', 'surface')}",
                               task=task_id, detail=warning))
    except OrchdError as exc:
        items = list(exc.details or [])
        for item in items:
            extras["surfaces"]["blocked"].append(item)
            diags.append(_diag(exc.code.name, "block",
                               "surface_admission_blocked："
                               f"{item.get('surface', '')} {item.get('path', '')}",
                               task=task_id,
                               hint=item.get("hint"), detail=item))
        if not items:
            diags.append(_diag(exc.code.name, "block", str(exc.message), task=task_id))

    # 5) deps 边硬门（E042）：仅 deps 面启用且真源存在时执行
    if deps_face_on and not deps_missing:
        try:
            from orchd.cli.commands.control.amend_register_gate import (
                _register_precheck_warnings,
            )

            warnings = _register_precheck_warnings(patched, [task_id], project_root)
            for warning in warnings:
                extras["deps_edges"]["warnings"].append(warning)
                kind = str(warning.get("type") or "deps_edge")
                level = "info" if "defer" in kind else "warn"
                diags.append(_diag("E042", level, f"依赖边预检：{kind}", task=task_id,
                                   detail=warning))
        except OrchdError as exc:
            detail = {"code": exc.code.name, "message": str(exc.message),
                      "details": exc.details or []}
            extras["deps_edges"]["blocked"].append(detail)
            diags.append(_diag(exc.code.name, "block",
                               f"deps 边预检阻断：{exc.message}", task=task_id,
                               hint="登记 .orchd/shared/deps.json 对应边，或把该文件放进 "
                                    "files_to_edit（deferred 放行）"))

    # 6) 依赖 / 豁免候选（只给候选，不自动声明 depends_on）
    existing = [t for t in master.tasks if isinstance(t, dict) and t.get("id")]
    for task in existing:
        overlap = sorted(set(files) & {str(f) for f in _or_empty_list(task.get("files_to_edit"))})
        if overlap:
            extras["depends_on"]["candidates"].append({
                "task_id": str(task.get("id")),
                "overlap": overlap,
                "reason": "files_to_edit 重叠（E010 候选）",
            })
    extras["exempt_files"]["declared"] = [str(item) for item in
                                          _or_empty_list(card.get("exempt_files"))]
    extras["exempt_files"]["candidates"] = [
        candidate for candidate in related if candidate not in files
    ]

    # 7) 粒度只读诊断（与 E029 同锚点）
    try:
        from orchd.spec.quality_terms import (
            _GRANULARITY_MAX_AC,
            _GRANULARITY_MAX_FILES,
            _GRANULARITY_MAX_HOURS,
        )

        hours = card.get("estimated_hours") or 0
        over = []
        if len(files) > _GRANULARITY_MAX_FILES:
            over.append("files")
        if isinstance(hours, (int, float)) and hours > _GRANULARITY_MAX_HOURS:
            over.append("hours")
        if len(acs) > _GRANULARITY_MAX_AC:
            over.append("ac")
        extras["granularity"] = {
            "files": len(files),
            "hours": hours,
            "ac": len(acs),
            "over_limit": over,
        }
    except Exception:  # noqa: BLE001 - 锚点不可读时保留空粒度信息
        pass

    return extras


def _run_preview(
    card: dict[str, Any],
    project_root: Path,
    diags: list[dict],
    run_dry_run: bool,
) -> dict[str, Any]:
    """dry-run 预演（复用 verify_preview 单一实现），返回 dry_run 段。"""
    info: dict[str, Any] = {"executed": False, "classification": None,
                            "reason": None, "hint": ""}
    verify_cmd = str(card.get("verify_command") or "")
    if not run_dry_run or not verify_cmd:
        return info
    task_id = str(card.get("id") or "")
    files = [str(item) for item in _or_empty_list(card.get("files_to_edit"))]
    exempt = [str(item) for item in _or_empty_list(card.get("exempt_files"))]
    preview = preview_verify_command(
        verify_cmd, project_root, files_to_edit=[*files, *exempt])
    classification = str(preview.get("classification") or "")
    info.update({
        "executed": True,
        "classification": classification,
        "reason": preview.get("reason"),
        "hint": preview.get("hint") or "",
        "exit_code": preview.get("exit_code"),
        "blocking": bool(preview.get("blocking")),
    })
    if classification == "unsafe_shell":
        diags.append(_diag("E027", "block", "verify_command 含 shell 注入风险段，预演拒绝执行",
                           task=task_id, hint=str(preview.get("hint") or "")))
    elif classification == "timeout":
        diags.append(_diag("E028", "warn", "dry-run 预演超时（>30s）：verify 命令过重",
                           task=task_id, hint=str(preview.get("hint") or "")))
    elif classification == "ok":
        diags.append(_diag("E028", "info", "dry-run 预演通过", task=task_id))
    elif classification in _BLOCKING_PREVIEW_CLASSES or preview.get("blocking"):
        diags.append(_diag("E028", "block",
                           f"dry-run 阻断分类：{classification}",
                           task=task_id, hint=str(preview.get("hint") or "")))
    else:
        diags.append(_diag("E028", "warn",
                           f"dry-run 非阻断失败分类：{classification}",
                           task=task_id, hint=str(preview.get("hint") or "")))
    return info
