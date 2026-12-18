"""提案只读诊断入口（draft check --proposal）。

intent 通道删除后，本模块只接受单张任务卡提案：逐字段 ``declared``，跑与
``amend --register`` 同一套结构/质量/source/设计门禁/dry-run 诊断，零写盘。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .common import _diag, _or_empty_list, _read_json_file
from .diagnose import _diagnose_card, _run_preview


def _load_proposal(
    proposal_path: str | Path | None,
    diags: list[dict],
) -> dict[str, Any] | None:
    """加载单卡提案；``{tasks: [...]}`` 信封与非对象一律 block。"""
    if proposal_path is None:
        diags.append(_diag("E007", "block", "proposal 路径缺失",
                           hint="draft check --proposal <file>"))
        return None
    data, load_diags = _read_json_file(proposal_path, "proposal")
    diags.extend(load_diags)
    if data is None:
        return None
    if isinstance(data, list):
        if len(data) != 1:
            diags.append(_diag(
                "E007", "block",
                "draft check --proposal 只接受单张任务卡（批量请走 amend --register）"))
            return None
        data = data[0]
    if not isinstance(data, dict):
        diags.append(_diag("E007", "block", "proposal 顶层必须是 JSON 对象（单张任务卡）"))
        return None
    if "tasks" in data and "id" not in data:
        diags.append(_diag(
            "E007", "block",
            "register_proposal_is_master：{tasks: [...]} 信封不是单卡提案",
            hint="改用 JSON 数组批量提案并走 amend --register"))
        return None
    return dict(data)


def check_payload(
    project_root: Path,
    master,
    *,
    proposal_path: str | Path,
    run_dry_run: bool = True,
) -> dict[str, Any]:
    """只读诊断一份提案（零写盘）；``ok`` False 表示存在 block 级诊断。"""
    diags: list[dict] = []
    schema_missing = _schema_missing_diag(diags)
    card = None if schema_missing is not None else _load_proposal(proposal_path, diags)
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
        if not str(card.get("id") or "").strip() and str(card.get("name") or "").strip():
            from orchd.spec.naming import slug_task_id

            card["id"] = slug_task_id(str(card["name"]))
        extras = _diagnose_card(card, project_root, master, diags)
        dry_run = _run_preview(card, project_root, diags, run_dry_run)
        extras["verify"]["preview"] = dry_run

    ok = not any(item.get("level") == "block" for item in diags)
    confirm_token = None
    if proposal_path is not None:
        from orchd.spec.confirm_token import file_token

        try:
            confirm_token = file_token(proposal_path)
        except OSError:
            confirm_token = None
    payload: dict[str, Any] = {
        "ok": ok,
        "mode": "proposal",
        "input": {"path": str(proposal_path) if proposal_path else None},
        "proposal": card,
        "confirm_token": confirm_token,
        "diagnostics": diags,
        "verify": extras["verify"],
        "depends_on": extras["depends_on"],
        "exempt_files": extras["exempt_files"],
        "granularity": extras["granularity"],
        "surfaces": extras["surfaces"],
        "deps_edges": extras["deps_edges"],
        "dry_run": dry_run,
        "hint": (
            (f"草案通过只读诊断：amend --register {proposal_path} "
             f"--confirm-token {confirm_token}")
            if ok else "草案存在 block 级诊断：按 diagnostics 修正后重跑 draft check"
        ),
    }
    return payload


def _schema_missing() -> Path | None:
    from orchd.spec import schema as _schema_module

    path = Path(_schema_module._resolve_schema_path())
    return None if path.is_file() else path


def _schema_missing_diag(diags: list[dict]) -> Path | None:
    missing = _schema_missing()
    if missing is not None:
        diags.append(_diag(
            "E001", "block", f"file not found: {missing}",
            hint=("引擎 v3 schema 缺失：请重新安装 orchd 1.7 资源"
                  "（schema/v3/_master.schema.json）后重试；"
                  "1.7 只接受 schema_version=3；"
                  "draft 诊断对资源缺失 fail-closed（E001），不升级为 E999")))
    return missing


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
