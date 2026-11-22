"""L3 裁决层：失败模式规则库（纯函数，``task-gate-single-pass`` / 设计 §5.4、I3）。

每条规则声明「判据 / 修复命令 / 适用 scope」。硬约束：**纯函数**（只读 frozen 的
:class:`GateContext`，不读盘/环境/时钟、无模块级可变状态、重放一致）、**门禁强度不变**
（七码判据仍由既有守卫实现）、**可执行修复**（每缺口带 ``fix_command``）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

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
    "validate_review_output",
)

#: 规则/命令适用 scope（与 ``orchd.errors.GATE_SCOPES`` 同词表）。
SCOPE_DONE = "done"
SCOPE_MERGE = "merge"
SCOPE_RELEASE = "release"
SCOPES = (SCOPE_DONE, SCOPE_MERGE, SCOPE_RELEASE)


@dataclass(frozen=True)
class Gap:
    """一条缺口：``code`` 分类 + ``path``/``detail`` 定位 + 可执行 ``fix_command``。"""

    code: str
    rule: str
    fix_command: str
    path: str | None = None
    detail: str | None = None

    def as_dict(self) -> dict[str, str]:
        """响应形态（可选字段缺省不输出）。"""
        payload = {"code": self.code, "rule": self.rule, "fix_command": self.fix_command}
        for key in ("path", "detail"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload


@dataclass(frozen=True)
class GateContext:
    """一次裁决的**全部入参**（由调用方采集；规则不自行读盘）。字段均是值类型。"""

    scope: str = SCOPE_DONE
    task_id: str = "<id>"
    declared_files: frozenset[str] = frozenset()
    exempt_files: frozenset[str] = frozenset()
    surface_files: frozenset[str] = frozenset()
    runtime_state_paths: frozenset[str] = frozenset()
    declared_count: int = 0
    brief_decl_count: int | None = None
    diff_paths: frozenset[str] = frozenset()
    engine_managed_paths: frozenset[str] = frozenset()
    uncommitted_paths: frozenset[str] = frozenset()
    dirty_paths: frozenset[str] = frozenset()
    deps_undeclared: tuple[str, ...] = ()
    verify_command: str | None = None
    verify_targets: frozenset[str] = frozenset()
    verify_status: str | None = None
    verify_elapsed_s: float | None = None
    verify_budget_s: float | None = None
    verify_unsafe: bool = False
    unresolved_verify_refs: tuple[str, ...] = ()
    shared_entry_tests: frozenset[str] = frozenset()
    ac_claims_full: bool = False
    state_status: str | None = None
    implementer: str | None = None
    reviewer: str | None = None
    changelog_required: bool = False
    changelog_paths: frozenset[str] = frozenset()
    changelog_assembled: bool = True
    unresolved_conflict_markers: tuple[str, ...] = ()
    branch_behind_trunk: bool = False
    regression_covers: bool | None = None
    regression_reason: str | None = None
    baseline_commit: str | None = None
    head: str | None = None
    release_stale: bool | None = None
    release_reasons: tuple[str, ...] = ()
    upstream_state: str | None = None
    generated_stale: tuple[str, ...] = ()
    #: 上下文采集失败项（best-effort 输入缺失必须显式留痕，不得静默当成「无缺口」）。
    input_errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuleSpec:
    """一条规则：``name`` + 适用 ``scope`` + 纯函数 ``evaluate``。"""

    name: str
    scope: str
    evaluate: Callable[[GateContext], tuple[Gap, ...]]


def _amend(task_id: str, *, files: Iterable[str] = (), exempt: Iterable[str] = (),
           shared_write: Iterable[str] = (), reason: str | None = None) -> str:
    """``orchd amend`` 修复命令模板（可直接执行）。

    ``shared_write`` / ``reason``（task-docs-engine-managed-landing AC4）：fragments
    / serial 面的声明必须与 ``--allow-shared-write <path>`` 成对并给非空理由
    （准入闸门 ``_surface_admission_gate`` 同源口径）——只给 ``--exempt-files``
    的旧模板会被 fragments_surface_rejected 拒绝，属不可执行建议。
    """
    parts = [f"orchd amend --task {task_id}"]
    parts += [f"--files-to-edit {path}" for path in files]
    parts += [f"--exempt-files {path}" for path in exempt]
    parts += [f"--allow-shared-write {path}" for path in shared_write]
    if reason:
        quoted = reason if not any(ch in reason for ch in ' \t"\'') \
            else '"' + reason.replace('"', '\\"') + '"'
        parts.append(f"--reason {quoted}")
    return " ".join(parts)


def _declared(ctx: GateContext) -> frozenset[str]:
    return ctx.declared_files | ctx.exempt_files | ctx.surface_files


def engine_managed_paths(project_root: str) -> frozenset[str]:
    """采集引擎物化写集（E020 剔除口径的唯一采集点，供 ``build_context`` 调用）。

    放在本模块是为守住依赖方向：``gate.rules -> surfaces`` 已是声明边，无需为
    ``gate.__init__`` 新增一条到 ``surfaces`` 的依赖。本模块须保持 AST 纯函数
    契约（禁止 import pathlib/os 等 IO 模块），故入参用字符串路径。

    Args:
        project_root: 仓库根（字符串路径）。

    Returns:
        引擎物化写集（含 ``delta_dir/`` 目录前缀）。
    """
    from orchd.surfaces import engine_managed_writes

    return frozenset(engine_managed_writes(project_root))


def _rule_declared_scope(ctx: GateContext) -> tuple[Gap, ...]:
    """E020：分支实际改动必须落在写集声明内（逐个路径给修复命令）。

    ``diff_paths`` 先剔除引擎物化写集（``engine_managed_paths``，含 ``delta_dir/``
    目录前缀，D8-2）再与声明比对：``<delta_dir>/<task>.json`` 这类由引擎派生、
    任务卡按面约定不声明整文件的增量，不再被误报越界；普通越界文件仍逐条报。
    """
    from orchd.surfaces import is_engine_managed_write

    allowed = _declared(ctx)
    writes = ctx.engine_managed_paths
    return tuple(
        Gap("E020", "done.declared_scope", _amend(ctx.task_id, files=[p]), path=p,
            detail="改动路径未在 files_to_edit/exempt_files/surface_refresh 声明")
        for p in sorted(ctx.diff_paths - allowed)
        if not is_engine_managed_write(p, writes)
    )


def _rule_runtime_state_declared(ctx: GateContext) -> tuple[Gap, ...]:
    """E020：运行时状态文件（gitignored）禁止进入声明。"""
    return tuple(
        Gap("E020", "done.runtime_state_declared", f"orchd restore --path {p}", path=p,
            detail="runtime-state 文件由引擎维护，不得声明为交付物")
        for p in sorted(ctx.declared_files & ctx.runtime_state_paths)
    )


def _rule_dirty_workspace(ctx: GateContext) -> tuple[Gap, ...]:
    """E017：done 前工作区必须干净（已跟踪文件无未提交改动）。"""
    if not ctx.dirty_paths:
        return ()
    return (Gap("E017", "done.dirty_workspace", "orchd restore --path <file>  # 或先提交",
                detail="脏改动：" + "、".join(sorted(ctx.dirty_paths))),)


def _rule_uncommitted_changes(ctx: GateContext) -> tuple[Gap, ...]:
    """E017：写集内改动必须先提交（未提交即中断）。"""
    if not ctx.uncommitted_paths:
        return ()
    return (Gap("E017", "done.uncommitted_changes", 'orchd git commit -m "<说明>"',
                detail="未提交文件：" + "、".join(sorted(ctx.uncommitted_paths))),)


def _rule_invalid_state(ctx: GateContext) -> tuple[Gap, ...]:
    """E007：任务状态不允许 done（必须 claimed）。"""
    if ctx.state_status in (None, "claimed"):
        return ()
    return (Gap("E007", "done.invalid_state",
                f"orchd status {ctx.task_id}  # 按 guidance 恢复状态",
                detail=f"当前状态 {ctx.state_status} 不允许 done"),)


def _rule_self_review(ctx: GateContext) -> tuple[Gap, ...]:
    """E016：实现者不得自审（须本会话 spawn 的独立 subagent）。"""
    if not ctx.implementer or not ctx.reviewer or ctx.implementer != ctx.reviewer:
        return ()
    return (Gap("E016", "done.self_review",
                "orchd session start  # 起独立 subagent 领审（不得自审）",
                detail="审查者与实现者同一会话指纹"),)


def _rule_shared_entry_verify(ctx: GateContext) -> tuple[Gap, ...]:
    """E039：共享入口改动必须覆盖登记的既有测试。"""
    missing = sorted(ctx.shared_entry_tests - ctx.verify_targets)
    return tuple(
        Gap("E039", "done.shared_entry_verify",
            f"orchd amend --task {ctx.task_id} --verify-add {test}", path=test,
            detail="共享入口的登记测试未出现在 verify_command 目标里")
        for test in missing
    )


def _rule_verify_failed(ctx: GateContext) -> tuple[Gap, ...]:
    if ctx.verify_status != "failed":
        return ()
    return (Gap("E014", "done.verify_failed",
                ctx.verify_command or "python -m pytest <定向测试>",
                detail="verify_command 失败"),)


def _rule_verify_budget(ctx: GateContext) -> tuple[Gap, ...]:
    if ctx.verify_elapsed_s is None or ctx.verify_budget_s is None:
        return ()
    if ctx.verify_elapsed_s <= ctx.verify_budget_s:
        return ()
    return (Gap("E014", "done.verify_budget",
                f"orchd amend --task {ctx.task_id} --verify <缩小后的命令>",
                detail=f"verify 耗时 {ctx.verify_elapsed_s:.1f}s > 预算 "
                       f"{ctx.verify_budget_s:.0f}s"),)


def _rule_verify_missing_command(ctx: GateContext) -> tuple[Gap, ...]:
    if ctx.verify_command:
        return ()
    return (Gap("E022", "done.verify_missing",
                f"orchd amend --task {ctx.task_id} --verify <定向测试命令>",
                detail="未声明 verify_command（done 前须有一次可复跑的定向验证）"),)


def _rule_verify_missing_basetemp(ctx: GateContext) -> tuple[Gap, ...]:
    from orchd.spec.verify_cmd import (
        _CROSS_PLATFORM_BASETEMP,
        _runs_pytest,
        basetemp_placeholder_issues,
    )

    cmd = ctx.verify_command or ""
    if not cmd or not _runs_pytest(cmd):
        return ()
    if "--basetemp" not in cmd:
        return (Gap("E024", "done.verify_missing_basetemp",
                    f'orchd amend --task {ctx.task_id} --verify "{cmd} {_CROSS_PLATFORM_BASETEMP}"',
                    detail="missing: verify_command 未带 --basetemp（固定目录易被残留句柄占用）"),)
    issues = basetemp_placeholder_issues(cmd)
    if not issues:
        return ()
    return (Gap("E024", "done.verify_missing_basetemp",
                f"orchd amend --task {ctx.task_id} --verify "
                f"<把占位值改为 {_CROSS_PLATFORM_BASETEMP}>",
                detail="placeholder: --basetemp 取值不可用 —— " + "; ".join(issues)),)


def _rule_verify_unsafe(ctx: GateContext) -> tuple[Gap, ...]:
    if not ctx.verify_unsafe:
        return ()
    return (Gap("E027", "done.verify_unsafe",
                f"orchd amend --task {ctx.task_id} --verify <无管道/重定向/分号的命令>",
                detail="verify_command 含管道/重定向/分号等不安全形态（易吞掉退出码）"),)


def _rule_verify_reference_drift(ctx: GateContext) -> tuple[Gap, ...]:
    """E037：verify_command 引用的路径未声明且不存在。"""
    return tuple(
        Gap("E037", "done.verify_reference_drift",
            f"orchd amend --task {ctx.task_id} --files-to-edit {p}", path=p,
            detail="verify_command 引用路径未声明且不存在")
        for p in ctx.unresolved_verify_refs
    )


def _rule_decl_count_mismatch(ctx: GateContext) -> tuple[Gap, ...]:
    """E038：brief 声称的写集数量与实际声明不一致。"""
    if ctx.brief_decl_count is None or ctx.brief_decl_count == ctx.declared_count:
        return ()
    return (Gap("E038", "done.decl_count_mismatch",
                f"orchd amend --task {ctx.task_id} --files-to-edit <缺失文件>",
                detail=f"brief 声称 {ctx.brief_decl_count} 个，实际声明 "
                       f"{ctx.declared_count} 个"),)


def _rule_ac_verify_gap(ctx: GateContext) -> tuple[Gap, ...]:
    """E040：AC 声称「零残留/全仓」但 verify 未覆盖该面。"""
    if not ctx.ac_claims_full or ctx.verify_targets:
        return ()
    return (Gap("E040", "done.ac_verify_gap",
                f"orchd amend --task {ctx.task_id} --verify <覆盖全仓口径的命令>",
                detail="AC 声称「零残留/全仓」但 verify 未覆盖任何目标"),)


def _rule_changelog_fragment(ctx: GateContext) -> tuple[Gap, ...]:
    """E020：需要 changelog 片段而片段未声明（否则 landing precheck 会拦）。

    修复命令与 fragments/serial 准入同源（task-docs-engine-managed-landing AC4）：
    changelog.d 属 fragments 面，整文件声明必须 ``--exempt-files`` 与
    ``--allow-shared-write`` 成对并给 ``--reason``——只给 exempt 的旧模板会被
    准入闸门以 fragments_surface_rejected 拒绝（建议不可执行）。
    """
    if not ctx.changelog_required or ctx.changelog_paths:
        return ()
    path = f"changelog.d/{ctx.task_id}.added.md"
    # 修复命令单一真源（task-design-amend-single-source AC2）：fragments 面的
    # 建议由 surfaces.declaration_fix_command 生成（与 declarations.py 准入详情、
    # surfaces 错误响应共用；生成的命令喂回准入闸门不再 fragments_surface_rejected）。
    from orchd.surfaces import declaration_fix_command

    command = declaration_fix_command(
        ctx.task_id, mode="fragments", path=path,
        reason=f"changelog 片段 {path}（fragments 面成对声明）")
    return (Gap("E020", "done.changelog_fragment", command,
                path=path,
                detail="缺 changelog 片段声明（用 --changelog-category/--changelog-summary "
                       "让引擎写片段，或把片段登记进写集）"),)


def _rule_deps_undeclared(ctx: GateContext) -> tuple[Gap, ...]:
    """E042：实际 import 边未登记到依赖真源。"""
    return tuple(
        Gap("E042", "done.deps_undeclared",
            "python .orchd/__main__.py deps sync --apply", path=edge,
            detail="依赖边未声明（不得改白名单）")
        for edge in ctx.deps_undeclared
    )


# ── merge 规则（4 条）──────────────────────────────────────────────────────


def _rule_merge_state(ctx: GateContext) -> tuple[Gap, ...]:
    if ctx.state_status in ("done", "in_review", "completed"):
        return ()
    return (Gap("E007", "merge.state_invalid",
                f"orchd status {ctx.task_id}  # 等 done 后再合并",
                detail=f"当前状态 {ctx.state_status} 不可合并"),)


def _rule_merge_conflict_markers(ctx: GateContext) -> tuple[Gap, ...]:
    """E015：残留冲突标记不得入库。"""
    return tuple(
        Gap("E015", "merge.conflict_markers", f"orchd restore --path {p}", path=p,
            detail="文件含 <<<<<<< / >>>>>>> 冲突标记")
        for p in ctx.unresolved_conflict_markers
    )


def _rule_merge_branch_behind(ctx: GateContext) -> tuple[Gap, ...]:
    if not ctx.branch_behind_trunk:
        return ()
    return (Gap("E015", "merge.branch_behind",
                "python .orchd/__main__.py git merge main",
                detail="分支落后于 trunk，合并前须先同步 main"),)


def _rule_merge_decl_closure(ctx: GateContext) -> tuple[Gap, ...]:
    undeclared = sorted(ctx.diff_paths - _declared(ctx))
    if not undeclared:
        return ()
    return (Gap("E020", "merge.decl_closure", _amend(ctx.task_id, files=undeclared),
                detail="diff 未在声明闭包内：" + "、".join(undeclared)),)


# ── release 规则（6 条）────────────────────────────────────────────────────


def _rule_release_regression_not_covering(ctx: GateContext) -> tuple[Gap, ...]:
    if ctx.regression_covers is not False:
        return ()
    return (Gap("E014", "release.regression_not_covering",
                "python .orchd/__main__.py full-regression",
                detail=f"回归证据不覆盖当前 code_digest（{ctx.regression_reason or 'unknown'}）"),)


def _rule_release_baseline_stale(ctx: GateContext) -> tuple[Gap, ...]:
    if not ctx.baseline_commit or not ctx.head or ctx.baseline_commit == ctx.head:
        return ()
    return (Gap("E014", "release.baseline_stale",
                "python scripts/check_test_baseline.py --record "
                ".orchd/test_baseline.json -- tests/",
                detail=f"基线 {ctx.baseline_commit[:8]} ≠ HEAD {ctx.head[:8]}"),)


def _rule_release_snapshot_stale(ctx: GateContext) -> tuple[Gap, ...]:
    if not ctx.release_stale:
        return ()
    return (Gap("E007", "release.snapshot_stale",
                "python .orchd/__main__.py release status",
                detail="快照与现场不一致：" + "、".join(ctx.release_reasons)),)


def _rule_release_changelog_unassembled(ctx: GateContext) -> tuple[Gap, ...]:
    if ctx.changelog_assembled:
        return ()
    return (Gap("E039", "release.changelog_unassembled",
                "python .orchd/__main__.py surfaces assemble",
                detail="changelog 片段未汇编进发布说明"),)


def _rule_release_upstream_not_pushed(ctx: GateContext) -> tuple[Gap, ...]:
    if ctx.upstream_state in (None, "pushed"):
        return ()
    return (Gap("E017", "release.upstream_not_pushed", "git push",
                detail=f"上游状态 {ctx.upstream_state}"),)


def _rule_release_generated_stale(ctx: GateContext) -> tuple[Gap, ...]:
    return tuple(
        Gap("E039", "release.generated_stale",
            "python .orchd/__main__.py docs sync --point merge", path=p,
            detail="生成物过期")
        for p in ctx.generated_stale
    )


#: 规则集（顺序固定；scope 分布 done 17 / merge 4 / release 6，共 27 条 ≥ 20）。
#: 设计 D4（task-write-conflict-a3-amend-gate）：原 ``done.file_conflict`` 已删除——
#: 它注册在 SCOPE_DONE 但 done 主流程从不阻断（面板撒谎），并发强制点改为
#: claim（进入）与 amend（写集变更）两处可行动时刻。
RULES: tuple[RuleSpec, ...] = (
    RuleSpec("done.declared_scope", SCOPE_DONE, _rule_declared_scope),
    RuleSpec("done.runtime_state_declared", SCOPE_DONE, _rule_runtime_state_declared),
    RuleSpec("done.dirty_workspace", SCOPE_DONE, _rule_dirty_workspace),
    RuleSpec("done.uncommitted_changes", SCOPE_DONE, _rule_uncommitted_changes),
    RuleSpec("done.invalid_state", SCOPE_DONE, _rule_invalid_state),
    RuleSpec("done.self_review", SCOPE_DONE, _rule_self_review),
    RuleSpec("done.shared_entry_verify", SCOPE_DONE, _rule_shared_entry_verify),
    RuleSpec("done.verify_failed", SCOPE_DONE, _rule_verify_failed),
    RuleSpec("done.verify_budget", SCOPE_DONE, _rule_verify_budget),
    RuleSpec("done.verify_missing", SCOPE_DONE, _rule_verify_missing_command),
    RuleSpec("done.verify_missing_basetemp", SCOPE_DONE, _rule_verify_missing_basetemp),
    RuleSpec("done.verify_unsafe", SCOPE_DONE, _rule_verify_unsafe),
    RuleSpec("done.verify_reference_drift", SCOPE_DONE, _rule_verify_reference_drift),
    RuleSpec("done.decl_count_mismatch", SCOPE_DONE, _rule_decl_count_mismatch),
    RuleSpec("done.ac_verify_gap", SCOPE_DONE, _rule_ac_verify_gap),
    RuleSpec("done.changelog_fragment", SCOPE_DONE, _rule_changelog_fragment),
    RuleSpec("done.deps_undeclared", SCOPE_DONE, _rule_deps_undeclared),
    RuleSpec("merge.state_invalid", SCOPE_MERGE, _rule_merge_state),
    RuleSpec("merge.conflict_markers", SCOPE_MERGE, _rule_merge_conflict_markers),
    RuleSpec("merge.branch_behind", SCOPE_MERGE, _rule_merge_branch_behind),
    RuleSpec("merge.decl_closure", SCOPE_MERGE, _rule_merge_decl_closure),
    RuleSpec("release.regression_not_covering", SCOPE_RELEASE,
             _rule_release_regression_not_covering),
    RuleSpec("release.baseline_stale", SCOPE_RELEASE, _rule_release_baseline_stale),
    RuleSpec("release.snapshot_stale", SCOPE_RELEASE, _rule_release_snapshot_stale),
    RuleSpec("release.changelog_unassembled", SCOPE_RELEASE,
             _rule_release_changelog_unassembled),
    RuleSpec("release.upstream_not_pushed", SCOPE_RELEASE, _rule_release_upstream_not_pushed),
    RuleSpec("release.generated_stale", SCOPE_RELEASE, _rule_release_generated_stale),
)


# ── 审查输出 schema 双向校验（AC4）────────────────────────────────────────

#: 审查输出 schema（双向：既拒绝结构非法，也拒绝语义不可能）。
REVIEW_SCHEMA = {
    "required": ("task_id", "verdict", "comments"),
    "optional": ("phase", "items", "coverage"),
    "verdicts": ("APPROVED", "CHANGES_REQUESTED"),
    "item_required": ("code", "severity", "file"),
    "severities": ("blocker", "major", "minor", "nit"),
}


def _schema_gap(detail: str, *, fix: str, path: str | None = None) -> Gap:
    return Gap("E003", "review.schema", fix, path=path, detail=detail)


def validate_review_output(
    payload: Mapping[str, object] | None,
    *,
    task_id: str | None = None,
    phase: str | None = None,
) -> tuple[Gap, ...]:
    """审查输出 schema 双向校验；返回全部问题（空 = 合法）。

    形态：``{"task_id", "verdict", "comments", "phase"?, "items"?, "coverage"?}``。
    结构侧拒绝：非对象/未知字段/缺必需字段/类型错/``items`` 元素缺字段/``verdict`` 非枚举；
    语义侧拒绝：``APPROVED`` 带非空 ``items``（结论与证据矛盾）、``coverage`` 为空集合
    （空覆盖的「通过」不成立）；不收紧既有口径——``CHANGES_REQUESTED`` 允许空 ``comments``
    （由 ``tests/test_cli_review_show.py`` 锁定）。
    """
    fix = (
        "orchd review --task %s --type %s --verdict <APPROVED|CHANGES_REQUESTED> "
        "--comments-file <意见.json>" % (task_id or "<id>", phase or "code")
    )
    if not isinstance(payload, Mapping):
        return (_schema_gap("审查输出必须是 JSON 对象", fix=fix),)

    gaps: list[Gap] = []
    keys = set(payload)
    required = set(REVIEW_SCHEMA["required"])
    allowed = required | set(REVIEW_SCHEMA["optional"])
    for key in sorted(required - keys):
        gaps.append(_schema_gap(f"缺必需字段 {key}", fix=fix, path=key))
    for key in sorted(keys - allowed):
        gaps.append(_schema_gap(f"未知字段 {key}（schema 不含该键）", fix=fix, path=key))
    for key in sorted(required & keys):
        if not isinstance(payload[key], str):
            gaps.append(_schema_gap(f"字段 {key} 必须是字符串", fix=fix, path=key))
    verdict = payload.get("verdict")
    if isinstance(verdict, str) and verdict not in REVIEW_SCHEMA["verdicts"]:
        gaps.append(_schema_gap(
            f"verdict 非法：{verdict!r}（合法：{'/'.join(REVIEW_SCHEMA['verdicts'])}）",
            fix=fix, path="verdict"))

    items = payload.get("items")
    if items is not None:
        if not isinstance(items, (list, tuple)):
            gaps.append(_schema_gap("items 必须是数组", fix=fix, path="items"))
        else:
            for index, item in enumerate(items):
                if not isinstance(item, Mapping):
                    gaps.append(_schema_gap(
                        f"items[{index}] 必须是对象", fix=fix, path=f"items[{index}]"))
                    continue
                for key in REVIEW_SCHEMA["item_required"]:
                    if key not in item:
                        gaps.append(_schema_gap(
                            f"items[{index}] 缺字段 {key}", fix=fix,
                            path=f"items[{index}].{key}"))
                severity = item.get("severity")
                if severity is not None and severity not in REVIEW_SCHEMA["severities"]:
                    gaps.append(_schema_gap(
                        f"items[{index}].severity 非法：{severity!r}", fix=fix,
                        path=f"items[{index}].severity"))
            if verdict == "APPROVED" and items:
                gaps.append(_schema_gap(
                    "verdict=APPROVED 但 items 非空（结论与证据矛盾）",
                    fix=f"orchd review --task {task_id or '<id>'} --type {phase or 'code'} "
                        "--verdict CHANGES_REQUESTED --comments-file <意见.json>",
                    path="items"))

    coverage = payload.get("coverage")
    if isinstance(coverage, (list, tuple, set, frozenset, Mapping)) and not coverage:
        gaps.append(_schema_gap(
            "coverage 为空（覆盖范围为空的通过不成立）", fix=fix, path="coverage"))
    return tuple(gaps)