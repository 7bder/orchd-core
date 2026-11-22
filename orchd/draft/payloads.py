"""诊断/编译公共入口（对 intent 或既有提案）。"""

from __future__ import annotations

import copy
import json
from collections.abc import Collection
from pathlib import Path
from typing import Any

from orchd.spec.structure import Master

from orchd.schema_policy import task_field_defaults, task_schema_fields

from .common import DraftInputError, INTENT_REQUIRED_FIELDS, _diag, _or_empty_list, _read_json_file
from .derive import _derive_layer_b
from .diagnose import _diagnose_card, _run_preview
from .intent import load_intent, slug_task_id

#: 幂等比对时按「集合语义」规范化的列表字段（顺序不敏感）。
_SET_LIKE_FIELDS: tuple[str, ...] = (
    "files_to_edit", "depends_on", "exempt_files", "requires",
    "additional_sources", "reviewers", "surface_refresh", "files_to_read",
)

#: 只进 provenance、不进 master 的作者语义字段（AC2：为何现在做/范围裁量）。
_PROVENANCE_ONLY_FIELDS: tuple[str, ...] = ("why", "scope")

#: 引擎执行侧只读字段（分级与设计引用）：intent 写其一即 block 并丢弃，防作者自证低风险。
ENGINE_READONLY_FIELDS: tuple[str, ...] = (
    "design_tier", "design_tier_computed", "design_tier_effective", "design_exception",
    "design_id", "design_refs", "design_note",
)


def _normalized_value(field: str, value: Any) -> Any:
    """把字段值归一为可稳定比较的形态（集合字段排序后序列化）。"""
    if field in _SET_LIKE_FIELDS and isinstance(value, list):
        return sorted(
            json.dumps(item, sort_keys=True, ensure_ascii=False) for item in value
        )
    return value


def _canonical_task_fields(task: dict[str, Any]) -> dict[str, Any]:
    return {
        str(key): _normalized_value(str(key), value)
        for key, value in task.items()
    }


def tasks_equivalent(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """两张任务卡在语义上是否等价（--from-intent 幂等重放判据；集合字段顺序不敏感）。"""
    return _canonical_task_fields(left) == _canonical_task_fields(right)


def tasks_diff_fields(left: dict[str, Any], right: dict[str, Any]) -> list[str]:
    """返回两张任务卡不等价的字段名（供 E007 重复 id 的 diff hint 使用）。"""
    left_fields = _canonical_task_fields(left)
    right_fields = _canonical_task_fields(right)
    keys = sorted(set(left_fields) | set(right_fields))
    return [key for key in keys if left_fields.get(key) != right_fields.get(key)]



def _schema_missing() -> Path | None:
    """返回缺失的 schema 文件路径；schema 正常时返回 None。"""
    from orchd.spec import schema as _schema_module
    path = Path(_schema_module._SCHEMA_DIR) / "_master.schema.json"
    return None if path.is_file() else path


def _schema_missing_diag(diags: list[dict]) -> Path | None:
    missing = _schema_missing()
    if missing is not None:
        diags.append(_diag(
            "E001", "block", f"file not found: {missing}",
            hint=("引擎 schema 缺失：恢复 schema/_master.schema.json 后重试；"
                  "draft 诊断对资源缺失 fail-closed（E001），不升级为 E999")))
    return missing

def _load_card(
    *,
    intent_path: str | Path | None,
    proposal_path: str | Path | None,
    diags: list[dict],
) -> tuple[str, dict[str, Any] | None, dict[str, str]]:
    """加载输入并归一为候选任务卡 + provenance。"""
    if bool(intent_path) == bool(proposal_path):
        diags.append(_diag("E007", "block",
                           "必须且只能提供 --intent 或 --proposal 之一",
                           hint="draft check --proposal <file> 或 draft check --intent <file>"))
        return "", None, {}

    if intent_path:
        data, load_diags = _read_json_file(intent_path, "intent")
        diags.extend(load_diags)
        if data is None:
            return "intent", None, {}
        if not isinstance(data, dict):
            diags.append(_diag("E007", "block", "intent 顶层必须是 JSON 对象"))
            return "intent", None, {}
        card: dict[str, Any] = {}
        provenance: dict[str, str] = {}
        known = task_schema_fields()
        readonly = [f for f in ENGINE_READONLY_FIELDS if f in data]
        for field, value in data.items():
            if field in known and field not in ENGINE_READONLY_FIELDS:
                card[field] = value
                provenance[field] = "declared"
        for field in _PROVENANCE_ONLY_FIELDS:
            if field in data:
                provenance[field] = "declared"
        missing = [field for field in INTENT_REQUIRED_FIELDS if field not in card]
        if missing:
            diags.append(_diag("E007", "block",
                               "intent 缺必写字段：" + "、".join(missing),
                               hint="补齐 name/brief/module/acceptance_criteria/files_to_edit"))
        if readonly:
            diags.append(_diag(
                "E007", "block", "intent 不得写引擎只读字段：" + "、".join(readonly),
                hint=("删掉这些键（分级/设计引用由引擎与 design 通道写入）；"
                      "确需人工声明分级请走 amend --register 完整提案")))
        overrides = data.get("overrides")
        if isinstance(overrides, dict):
            for field, value in overrides.items():
                if field in ENGINE_READONLY_FIELDS:
                    continue
                card[field] = value
                provenance[str(field)] = "declared:override"
        elif overrides is not None:
            diags.append(_diag("E007", "warn", "intent.overrides 必须是 JSON 对象"))
        return "intent", card, provenance

    if proposal_path is None:
        diags.append(_diag("E007", "block", "proposal 路径缺失"))
        return "proposal", None, {}
    data, load_diags = _read_json_file(proposal_path, "proposal")
    diags.extend(load_diags)
    if data is None:
        return "proposal", None, {}
    if isinstance(data, list):
        if len(data) != 1:
            diags.append(_diag(
                "E007", "block",
                "draft check --proposal 只接受单张任务卡（批量请走 amend --register）"))
            return "proposal", None, {}
        data = data[0]
    if not isinstance(data, dict):
        diags.append(_diag("E007", "block", "proposal 顶层必须是 JSON 对象（单张任务卡）"))
        return "proposal", None, {}
    if "tasks" in data and "id" not in data:
        diags.append(_diag("E007", "block",
                           "register_proposal_is_master：{tasks: [...]} 信封不是单卡提案",
                           hint="改用 JSON 数组批量提案并走 amend --register"))
        return "proposal", None, {}
    return "proposal", dict(data), {str(k): "declared" for k in data}


def check_payload(
    project_root: Path,
    master: Master,
    *,
    intent_path: str | Path | None = None,
    proposal_path: str | Path | None = None,
    run_dry_run: bool = True,
) -> dict[str, Any]:
    """只读诊断一份 intent 或提案（零写盘）；``ok`` False 表示存在 block 级诊断。"""
    diags: list[dict] = []
    schema_missing = _schema_missing_diag(diags)
    if schema_missing is None:
        mode, card, provenance = _load_card(
            intent_path=intent_path,
            proposal_path=proposal_path,
            diags=diags,
        )
    else:
        # schema 缺失已 fail-closed（E001）：不再解析输入卡（派生依赖 schema 字段集）。
        mode, card, provenance = None, None, {}
    extras: dict[str, Any] = {
        "verify": {"proposed_command": None, "tests": [], "basetemp_issues": [],
                   "preview": None},
        "depends_on": {"candidates": []},
        "exempt_files": {"candidates": [], "declared": []},
        "granularity": {"files": 0, "hours": 0, "ac": 0, "over_limit": []},
        "surfaces": {"warnings": [], "blocked": []},
        "deps_edges": {"warnings": [], "blocked": []},
    }
    dry_run: dict[str, Any] = {"executed": False, "classification": None,
                               "reason": None, "hint": ""}

    if card is not None:
        if mode == "intent":
            _derive_layer_b(card, provenance, project_root)
            for field, value in task_field_defaults().items():
                if field not in card:
                    card[field] = copy.deepcopy(value)
                    provenance[str(field)] = "default:schema"
        extras = _diagnose_card(card, project_root, master, diags)
        dry_run = _run_preview(card, project_root, diags, run_dry_run)
        extras["verify"]["preview"] = dry_run

    ok = not any(item.get("level") == "block" for item in diags)
    input_path = intent_path if intent_path else proposal_path
    payload: dict[str, Any] = {
        "ok": ok,
        "mode": mode or None,
        "input": {"path": str(input_path) if input_path else None},
        "proposal": card,
        "provenance": provenance,
        "diagnostics": diags,
        "verify": extras["verify"],
        "depends_on": extras["depends_on"],
        "exempt_files": extras["exempt_files"],
        "granularity": extras["granularity"],
        "surfaces": extras["surfaces"],
        "deps_edges": extras["deps_edges"],
        "dry_run": dry_run,
        "hint": (
            "草案通过只读诊断：可进入 amend --from-intent <intent.json> --apply"
            if ok
            else "草案存在 block 级诊断：按 diagnostics 修正后重跑 draft check"
        ),
    }
    return payload


def render_card_preview(card: dict[str, Any]) -> str:
    """渲染人类可读的任务卡预览（对标 review handoff 的卡片视图）。"""
    files = _or_empty_list(card.get("files_to_edit"))
    acs = _or_empty_list(card.get("acceptance_criteria"))
    deps = _or_empty_list(card.get("depends_on"))
    lines = [
        f"任务卡预览：{card.get('id') or '(id 待派生)'}",
        f"- name: {card.get('name') or ''}",
        f"- module: {card.get('module') or ''}",
        f"- brief: {card.get('brief') or ''}",
        f"- depends_on: {', '.join(str(item) for item in deps) or '(无)'}",
        f"- files_to_edit（{len(files)}）：",
    ]
    lines.extend(f"  - {item}" for item in files)
    lines.append(f"- acceptance_criteria（{len(acs)}）：")
    lines.extend(f"  {index}. {item}" for index, item in enumerate(acs, 1))
    lines.append(f"- verify_command: {card.get('verify_command') or '(缺失)'}")
    return "\n".join(lines)


def compile_payload(
    project_root: Path,
    master: Master,
    intent_path: str | Path,
    *,
    out_path: str | Path | None = None,
    run_dry_run: bool = True,
    disabled_fields: Collection[str] = (),
) -> dict[str, Any]:
    """intent → 候选任务卡（内存编译；``--out`` 仅允许写 ``.orchd/proposals/``）。

    ``disabled_fields`` 是 ``--no-derive <field>`` 的编译期逃逸口：被关断的字段不派生、
    不补 schema default（整段留给注册期/作者），语义与 ``amend --register --no-derive``
    逐字段一致（设计 §3.7 B6）。

    Args:
        project_root: 仓库根。
        master: canonical master（用于查重与门禁诊断）。
        intent_path: 语义意图 JSON 路径。
        out_path: 可选输出路径；必须落在 ``.orchd/proposals/`` 下才会写盘。
        run_dry_run: 是否执行 verify 预演。

    Returns:
        ``{"ok", "proposal", "provenance", "preview", "diagnostics", "write_path"}``。
    """
    diags: list[dict] = []
    schema_missing = _schema_missing_diag(diags)
    mode, card, provenance = _load_card(
        intent_path=intent_path, proposal_path=None, diags=diags)
    if schema_missing is not None or card is None:
        return {"ok": False, "proposal": card, "provenance": provenance,
                "preview": "", "diagnostics": diags, "write_path": None}
    disabled = tuple(disabled_fields or ())
    _derive_layer_b(card, provenance, project_root)
    for field in disabled:
        if str(provenance.get(field, "")).startswith("derived:"):
            card.pop(field, None)
            provenance.pop(field, None)
    for field, value in task_field_defaults().items():
        if field not in card and field not in disabled:
            card[field] = copy.deepcopy(value)
            provenance[str(field)] = "default:schema"
    _diagnose_card(card, project_root, master, diags)
    _run_preview(card, project_root, diags, run_dry_run)
    ok = not any(item.get("level") == "block" for item in diags)

    write_path: str | None = None
    if out_path is not None:
        target = Path(out_path)
        if not target.is_absolute():
            target = project_root / target
        proposals_root = (project_root / ".orchd" / "proposals").resolve()
        try:
            target_resolved = target.resolve()
        except OSError:
            target_resolved = target
        if proposals_root not in target_resolved.parents and target_resolved != proposals_root:
            diags.append(_diag("E007", "block",
                               f"--out 只能写 .orchd/proposals/ 下：{target_resolved}",
                               hint="草案过程产物放 .orchd/proposals/（已被 git 忽略）"))
            ok = False
        elif not ok:
            diags.append(_diag("E007", "warn", "存在 block 级诊断，--out 未写盘"))
        else:
            target_resolved.parent.mkdir(parents=True, exist_ok=True)
            from orchd.ledger import _write_text_atomic

            text = json.dumps(card, ensure_ascii=False, indent=2) + "\n"
            _write_text_atomic(target_resolved, text)
            write_path = str(target_resolved)

    return {
        "ok": ok,
        "proposal": card,
        "provenance": provenance,
        "preview": render_card_preview(card),
        "diagnostics": diags,
        "write_path": write_path,
    }
