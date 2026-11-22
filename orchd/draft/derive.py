"""Layer B 机械派生（只编排既有真源，不新增推导实现）。"""

from __future__ import annotations

from collections.abc import Collection
from pathlib import Path
from typing import Any

from orchd.schema_policy import task_field_defaults
from orchd.spec.declarations import derive_related_test_files_wide, is_concession_file
from orchd.spec.verify_cmd import render_pytest_command

from .common import CROSS_PLATFORM_BASETEMP, _CODE_SUFFIX, _or_empty_list
from .intent import slug_task_id


# 注册期缺省派生字段（Phase 1，设计 §5）：只在提案缺该键时补齐。
REGISTER_DERIVED_FIELDS: tuple[str, ...] = (
    "verify_command",
    "files_to_read",
    "exempt_files",
)

def _related_tests(files_to_edit: list[str], project_root: Path) -> list[str]:
    """宽口径测试连带候选（纯字符串推导，允许测试尚未创建）。

    只保留「可声明」候选：同 stem 连带测试（is_concession_file，可进
    exempt_files）或磁盘上已存在的测试文件（E037 允许引用）。宽口径多出的
    域级测试仅作 E026 声明提示，不进入 verify 建议，避免 E037 误报。
    """
    tests: list[str] = []
    for fe in files_to_edit:
        fe = str(fe)
        if not fe.endswith(_CODE_SUFFIX):
            continue
        try:
            candidates = derive_related_test_files_wide(fe)
        except Exception:  # noqa: BLE001 - 推导失败退化为无候选，不阻断诊断
            candidates = []
        for candidate in candidates:
            if candidate in tests:
                continue
            if not is_concession_file(candidate, files_to_edit) and not (
                project_root / candidate
            ).is_file():
                continue
            tests.append(candidate)
    return tests


def _verify_workers() -> int:
    """定向档并发度：策略默认 ``verify.xdist_workers``（0 = 串行）。"""
    from orchd.policy import value as policy_value

    return int(policy_value("verify.xdist_workers"))


def _synthesize_verify_command(tests: list[str]) -> str:
    """按 D4-1 单源渲染 verify_command（定向 pytest，参数全部来自 verify_cmd）。"""
    return render_pytest_command(
        tests, _verify_workers(), basetemp=CROSS_PLATFORM_BASETEMP)


def _derive_layer_b(
    card: dict[str, Any],
    provenance: dict[str, str],
    project_root: Path,
) -> list[str]:
    """补齐缺失的 Layer B 字段并标注 provenance；返回派生出的字段名。"""
    derived: list[str] = []
    files = [str(item) for item in _or_empty_list(card.get("files_to_edit"))]
    declared = {field for field, source in provenance.items() if source == "declared"}

    def _fillable(field: str) -> bool:
        """AC2：作者显式声明（provenance=declared）的值恒不覆盖，provenance 亦不改写。"""
        return field not in card and field not in declared

    if _fillable("id"):
        card["id"] = slug_task_id(str(card.get("name") or ""))
        provenance["id"] = f"derived:slug({card.get('name')})"
        derived.append("id")

    if _fillable("depends_on"):
        card["depends_on"] = []
        provenance["depends_on"] = "derived:candidates_only"
        derived.append("depends_on")

    if _fillable("files_to_read"):
        card["files_to_read"] = []
        provenance["files_to_read"] = "derived:default(empty)"
        derived.append("files_to_read")

    if _fillable("estimated_hours"):
        card["estimated_hours"] = 1
        provenance["estimated_hours"] = "derived:default(1)"
        derived.append("estimated_hours")

    related = _related_tests(files, project_root)

    if _fillable("exempt_files"):
        exemptions = [
            candidate
            for candidate in related
            if candidate not in files and is_concession_file(candidate, files)
        ]
        card["exempt_files"] = exemptions
        provenance["exempt_files"] = (
            "derived:declarations" if exemptions else "derived:empty"
        )
        derived.append("exempt_files")

    if _fillable("verify_command"):
        if related:
            card["verify_command"] = _synthesize_verify_command(related)
            provenance["verify_command"] = "derived:declarations+verify_cmd"
            derived.append("verify_command")
        else:
            provenance["verify_command"] = "missing"

    return derived


def _is_code_task(files_to_edit: list[str]) -> bool:
    return any(str(fe).endswith(_CODE_SUFFIX) for fe in files_to_edit)


def derive_register_defaults(
    task: dict[str, Any],
    master: Any,
    project_root: Path,
    *,
    disabled: Collection[str] = (),
) -> dict[str, str]:
    """注册期缺省补齐（Phase 1，设计 §5）：只在字段缺失时派生，显式值恒不覆盖。

    补全来源全部走既有单一真源（§3.5 登记真源），本函数只做编排：
      - ``files_to_read``：本卡写集（must_read）+ ``depends_on`` 上游写集（reference）；
      - ``exempt_files``：宽口径测试连带中可声明（``is_concession_file``）且不在写集者；
      - ``verify_command``：宽口径测试连带合成定向 pytest（仅代码类任务且存在候选）。

    非代码任务无候选测试**不硬补** verify_command，留给既有 E022 门；``disabled``
    是 ``--no-derive <field>`` 逃逸口（字段名集合）。返回 ``{field: "derived:<来源>"}``
    供 amend 结果键 ``register_provenance``（仅输出、不落盘，见设计 §3.6-5）。
    本函数只改内存 ``task``，不写盘。
    """
    files = [str(item) for item in _or_empty_list(task.get("files_to_edit"))]
    if not files:
        return {}
    related = _related_tests(files, project_root)
    provenance: dict[str, str] = {}

    if "files_to_read" not in task and "files_to_read" not in disabled:
        raw_tasks = getattr(master, "raw", {}).get("tasks", [])
        by_id = {
            item.get("id"): item for item in raw_tasks if isinstance(item, dict)
        }
        entries: list[dict[str, str]] = []
        seen: set[str] = set()

        def _add(path: str, priority: str, hint: str) -> None:
            if path in seen:
                return
            seen.add(path)
            entries.append({"path": path, "priority": priority, "hint": hint})

        for path in files:
            _add(path, "must_read", "本卡写集")
        for dep in _or_empty_list(task.get("depends_on")):
            upstream = by_id.get(str(dep)) or {}
            for path in _or_empty_list(upstream.get("files_to_edit")):
                _add(str(path), "reference", f"上游任务 {dep} 写集")
        if entries:
            task["files_to_read"] = entries
            provenance["files_to_read"] = "derived:declarations"

    if "exempt_files" not in task and "exempt_files" not in disabled:
        exemptions = [
            candidate
            for candidate in related
            if candidate not in files and is_concession_file(candidate, files)
        ]
        if exemptions:
            task["exempt_files"] = exemptions
            provenance["exempt_files"] = "derived:declarations"

    if "verify_command" not in task and "verify_command" not in disabled:
        runnable = _runnable_tests(related, files, project_root)
        if _is_code_task(files) and runnable:
            task["verify_command"] = _synthesize_verify_command(runnable)
            provenance["verify_command"] = "derived:declarations+verify_cmd"

    return provenance


def _runnable_tests(
    candidates: list[str],
    files_to_edit: list[str],
    project_root: Path | None,
) -> list[str]:
    """只保留可运行候选：磁盘已存在，或已声明于写集（注册期属 expected_pending）。"""
    if project_root is None:
        return list(candidates)
    root = Path(project_root)
    return [
        candidate
        for candidate in candidates
        if candidate in files_to_edit or (root / candidate).is_file()
    ]
