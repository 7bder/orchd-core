"""Layer B 机械派生（只编排既有真源，不新增推导实现）。"""

from __future__ import annotations

import re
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


# 读集投影（task-card-read-set-projection）：``files_to_read`` 拆成「投影子集」与
# 「作者声明」两段。投影子集是写集与依赖的纯函数——``must_read`` ≡ 写集、
# ``reference`` ≡ 上游写集，写集/依赖一变就跟着变；作者手写、path 从不属于任何
# 上游写集的条目字节不动。hint 文案沿用注册期派生口径（同一文案即同一投影来源）。
_WRITE_SET_HINT = "本卡写集"
_UPSTREAM_HINT_TEMPLATE = "上游任务 {dep} 写集"
_UPSTREAM_HINT_RE = re.compile(r"^上游任务 .+ 写集$")


def _upstream_write_sets(task: dict[str, Any], master: Any) -> dict[str, str]:
    """``depends_on`` 上游写集投影：path → 首个声明它的上游任务 id（保持声明序）。"""
    raw_tasks = getattr(master, "raw", {}).get("tasks", []) if master else []
    by_id = {
        item.get("id"): item for item in raw_tasks if isinstance(item, dict)
    }
    upstream: dict[str, str] = {}
    for dep in _or_empty_list(task.get("depends_on")):
        upstream_task = by_id.get(str(dep)) or {}
        for path in _or_empty_list(upstream_task.get("files_to_edit")):
            upstream.setdefault(str(path), str(dep))
    return upstream


def project_read_set(
    task: dict[str, Any], master: Any
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str]]:
    """按写集与 ``depends_on`` 重算读集投影。

    返回 ``(读集, 新增条目, 丢弃的 reference, 丢弃的 must_read)``。

    边界（设计口径）：
      - 只碰投影：写集路径恒为 ``must_read``；上游写集路径恒为 ``reference``；
      - ``must_read`` 优先：同一 path 既在写集又在某个上游写集时只留 must_read；
      - 作者声明保留：不在写集、也不属于任何上游写集的条目原样返回（同一 dict
        对象，保证序列化后字节不变）；
      - 丢弃可见：命中「上游任务 X 写集」投影文案但 path 已不属于任何上游写集
        的条目才移除，并逐条回传供调用方落 ``dropped_reference``。
    """
    files = [str(item) for item in _or_empty_list(task.get("files_to_edit"))]
    upstream = _upstream_write_sets(task, master)
    write_set = set(files)

    entries: list[dict[str, Any]] = []
    covered: set[str] = set()
    dropped_must: list[str] = []
    dropped_reference: list[str] = []
    for entry in _or_empty_list(task.get("files_to_read")):
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path") or "")
        hint = str(entry.get("hint") or "")
        if path in write_set:
            # 写集成员：优先级恒 must_read；作者自定义文案保留，投影文案归一。
            changed = dict(entry)
            changed["priority"] = "must_read"
            if not hint or _UPSTREAM_HINT_RE.match(hint):
                changed["hint"] = _WRITE_SET_HINT
            entries.append(changed)
            covered.add(path)
        elif path in upstream:
            changed = dict(entry)
            changed["priority"] = "reference"
            if not hint or _UPSTREAM_HINT_RE.match(hint):
                changed["hint"] = _UPSTREAM_HINT_TEMPLATE.format(dep=upstream[path])
            entries.append(changed)
            covered.add(path)
        elif _UPSTREAM_HINT_RE.match(hint):
            # 曾属上游写集的投影条目，上游已移出依赖 → 丢弃并留痕。
            dropped_reference.append(path)
        elif hint == _WRITE_SET_HINT:
            # 曾属本卡写集的投影条目，写集已删该文件 → 丢弃（同一留痕口径）。
            dropped_must.append(path)
        else:
            entries.append(entry)

    added: list[str] = []
    for path in files:
        if path in covered:
            continue
        entries.append(
            {"path": path, "priority": "must_read", "hint": _WRITE_SET_HINT})
        covered.add(path)
        added.append(path)
    for path, dep in upstream.items():
        if path in covered:
            continue
        entries.append({
            "path": path,
            "priority": "reference",
            "hint": _UPSTREAM_HINT_TEMPLATE.format(dep=dep),
        })
        covered.add(path)
        added.append(path)
    return entries, added, dropped_reference, dropped_must


def sync_read_set_projection(
    task: dict[str, Any], master: Any
) -> dict[str, Any] | None:
    """把读集投影同步进 ``task``；值不变返回 ``None``（幂等、零空提交）。

    返回 ``{"fields": ["files_to_read"], "reason": "derived_projection",
    "added": [...], "dropped_reference": [...], "dropped_must_read": [...]}``
    供 amend 侧落 AMEND 事件与响应。
    """
    if not _or_empty_list(task.get("files_to_edit")):
        return None
    before = task.get("files_to_read")
    entries, added, dropped_reference, dropped_must = project_read_set(task, master)
    if before == entries:
        return None
    task["files_to_read"] = entries
    return {
        "fields": ["files_to_read"],
        "reason": "derived_projection",
        "added": added,
        "dropped_reference": dropped_reference,
        "dropped_must_read": dropped_must,
    }


def derive_register_defaults(
    task: dict[str, Any],
    master: Any,
    project_root: Path,
    *,
    disabled: Collection[str] = (),
) -> dict[str, str]:
    """注册期缺省补齐（Phase 1，设计 §5）：缺省补齐，显式值恒不覆盖。

    **唯一例外是 ``files_to_read`` 的投影子集**（task-card-read-set-projection）：
    ``must_read`` ≡ 写集、``reference`` ≡ ``depends_on`` 上游写集，即使作者显式
    声明过也会被重算；作者手写且 path 不属于任何上游写集的条目原样保留。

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

    if "files_to_read" not in disabled:
        # 注册期不再「只补空缺」：投影子集（must_read ≡ 写集、reference ≡ 上游
        # 写集）与 amend 侧共用同一实现，作者声明条目原样保留。
        declared_read = "files_to_read" in task
        change = sync_read_set_projection(task, master)
        if change is not None:
            provenance["files_to_read"] = (
                "derived:projection" if declared_read else "derived:declarations"
            )
        elif not declared_read:
            provenance["files_to_read"] = "derived:default(empty)"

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
