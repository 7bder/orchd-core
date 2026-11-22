"""L3 裁决层：一次求值入口（``task-gate-single-pass`` / 设计 §5.4、I3）。

- **一次求值，返回全部缺口**：:func:`evaluate` 跑该 scope 的全部规则，缺口不截断
  （设计 §5.4 ``{"ok", "gaps", "evaluated", "skipped"}``）。
- **确定性**：缺口按 ``(code, path, rule)`` 排序去重；:func:`evaluate_json` 用
  ``sort_keys`` + 紧凑分隔符，同入参重放**逐字节一致**（I3「规则纯函数、一次求值」）。
- **不静默**：规则抛异常 → 记 ``skipped(rule, reason="rule_error:...")``；上下文采集
  失败 → 记 ``skipped(rule, reason="input_unavailable:<字段>")`` 并回显 ``input_errors``。
- **不改既有门禁**：本模块只做「何时求值、一次给几条」；E 码触发判据仍由既有守卫
  实现（AC3 冻结，见 ``tests/contract/test_gate_single_pass.py``）。

上下文构建（:func:`build_context`）允许 IO（采集事实），**规则求值不允许**（见
:mod:`orchd.gate.rules`）。
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from orchd.gate.rules import (
    RULES,
    SCOPES,
    SCOPE_DONE,
    SCOPE_MERGE,
    SCOPE_RELEASE,
    Gap,
    GateContext,
    REVIEW_SCHEMA,
    RuleSpec,
    validate_review_output,
)

__all__ = (
    "Gap",
    "GateContext",
    "REVIEW_SCHEMA",
    "RULES",
    "RuleSpec",
    "SCOPES",
    "SCOPE_DONE",
    "SCOPE_MERGE",
    "SCOPE_RELEASE",
    "build_context",
    "evaluate",
    "evaluate_json",
    "validate_review_output",
)


def evaluate(scope: str, ctx: GateContext) -> dict[str, Any]:
    """一次求值：跑 ``scope`` 下全部规则，返回全部缺口（不因首个缺口提前返回）。

    Args:
        scope: ``done`` / ``merge`` / ``release``。
        ctx: 上下文（由 :func:`build_context` 采集；规则本身不读盘）。

    Returns:
        ``{"ok", "scope", "gaps", "gap_count", "evaluated", "skipped", "input_errors"}``；
        ``gaps`` 每项含 ``code`` / ``rule`` / ``fix_command`` 与可选 ``path``/``detail``。
    """
    if scope not in SCOPES:
        raise ValueError(f"未知 gate scope：{scope}（合法：{'/'.join(SCOPES)}）")
    active = ctx if ctx.scope == scope else replace(ctx, scope=scope)
    gaps: list[Gap] = []
    skipped: list[dict[str, str]] = []
    evaluated = 0
    for spec in RULES:
        if spec.scope != scope:
            skipped.append({"rule": spec.name, "reason": "scope_not_applicable"})
            continue
        try:
            produced = spec.evaluate(active)
        except Exception as exc:  # noqa: BLE001 - 规则异常必须留痕，不得静默成「无缺口」
            skipped.append(
                {"rule": spec.name, "reason": f"rule_error:{type(exc).__name__}"}
            )
            continue
        evaluated += 1
        gaps.extend(produced)
    unique: dict[tuple[str, str, str], Gap] = {}
    for gap in gaps:
        unique[(gap.code, gap.path or "", gap.rule)] = gap
    ordered = [unique[key].as_dict() for key in sorted(unique)]
    for field in active.input_errors:
        skipped.append({"rule": "*", "reason": f"input_unavailable:{field}"})
    return {
        "ok": not ordered,
        "scope": scope,
        "gaps": ordered,
        "gap_count": len(ordered),
        "evaluated": evaluated,
        "skipped": skipped,
        "input_errors": list(active.input_errors),
    }


def evaluate_json(scope: str, ctx: GateContext) -> str:
    """确定性序列化（同入参逐字节一致；供缓存与重放比对）。"""
    return json.dumps(
        evaluate(scope, ctx), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _task_paths(task_def: Mapping[str, Any], field: str) -> frozenset[str]:
    """任务字段 → 路径集合（容忍字符串/列表两种形态）。"""
    raw = task_def.get(field) or ()
    if isinstance(raw, str):
        raw = [raw]
    items = [item.get("path") if isinstance(item, Mapping) else item for item in raw]
    return frozenset(str(item).replace("\\", "/") for item in items if item)


def _verify_targets(verify_command: str | None) -> frozenset[str]:
    """从 verify_command 提取 pytest 目标（best-effort，纯文本分词）。"""
    if not verify_command:
        return frozenset()
    tokens = verify_command.replace("\\", "/").split()
    return frozenset(
        token for token in tokens
        if token.startswith(("tests/", "./tests/")) or token.endswith(".py")
    )


def build_context(
    project_root: Path,
    task_def: Mapping[str, Any] | None,
    task_id: str,
    *,
    scope: str = "done",
    state_status: str | None = None,
    dirty_paths: frozenset[str] | set[str] = frozenset(),
    uncommitted_paths: frozenset[str] | set[str] = frozenset(),
) -> GateContext:
    """采集一次裁决所需的上下文（IO 只在此处发生；失败项进 ``input_errors``）。

    best-effort 采集：任一项失败都**不**伪装成「无缺口」，而是落 ``input_errors``，
    由 :func:`evaluate` 显式回显在 ``skipped`` / ``input_errors`` 中。
    """
    task = task_def or {}
    errors: list[str] = []
    diff: frozenset[str] = frozenset()
    try:
        from orchd.worktree import task_branch_files

        diff = frozenset(
            str(item).replace("\\", "/")
            for item in task_branch_files(Path(project_root), task_id)
        )
    except Exception:  # noqa: BLE001 - 采集失败必须留痕
        errors.append("diff_paths")

    verify_command = task.get("verify_command")
    shared_tests: frozenset[str] = frozenset()
    try:
        from orchd.shared_entries import missing_shared_entry_tests

        shared_tests = frozenset(
            str(item.get("required_test") or "")
            for item in missing_shared_entry_tests(diff, verify_command or "")
            if item.get("required_test")
        )
    except Exception:  # noqa: BLE001
        errors.append("shared_entry_tests")

    engine_managed: frozenset[str] = frozenset()
    try:
        from orchd.gate.rules import engine_managed_paths as _engine_managed_paths

        engine_managed = _engine_managed_paths(str(Path(project_root)))
    except Exception:  # noqa: BLE001 - 采集失败必须留痕
        errors.append("engine_managed_paths")

    verify_unsafe = False
    try:
        from orchd.spec import verify_command_dangerous_reasons

        verify_unsafe = bool(verify_command_dangerous_reasons(verify_command or ""))
    except Exception:  # noqa: BLE001
        errors.append("verify_unsafe")

    return GateContext(
        scope=scope,
        task_id=task_id,
        declared_files=_task_paths(task, "files_to_edit"),
        exempt_files=_task_paths(task, "exempt_files"),
        surface_files=_task_paths(task, "surface_refresh"),
        diff_paths=diff,
        engine_managed_paths=engine_managed,
        uncommitted_paths=frozenset(uncommitted_paths),
        dirty_paths=frozenset(dirty_paths),
        verify_command=verify_command if isinstance(verify_command, str) else None,
        verify_targets=_verify_targets(verify_command),
        verify_unsafe=verify_unsafe,
        shared_entry_tests=shared_tests,
        state_status=state_status,
        input_errors=tuple(errors),
    )