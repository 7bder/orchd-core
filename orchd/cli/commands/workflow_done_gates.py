from __future__ import annotations
import json
from pathlib import Path
from typing import Any
from orchd.errors import ErrorCode, OrchdError
from orchd.contracts.events import STATUS_COMPLETED
from orchd.contracts.task_schema import (
    EXEMPT_FILES_FIELD, FILES_TO_EDIT_FIELD, MAX_ATTEMPTS_FIELD, MODULE_FIELD,
)
from orchd.contracts.responses import (
    COUNT_KEY, DONE_KEY, ERROR_KEY, EVENT_ID_KEY, HINT_KEY, MERGED_KEY, MESSAGE_KEY,
    OK_KEY, STATUS_KEY, SUMMARY_KEY, TASK_ID_KEY, TASK_STATUS_KEY, VERDICT_KEY,
)

_DONE_BUDGET_FIELDS = (
    "auto_clean", "previous_changes", "surface_changes", "gate", "degraded_guards",
    "review_handoff",
)
HANDOFF_REF_KEY = "handoff_ref"
_DONE_BUDGET_PROTECTED = (
    DONE_KEY, "task_id", "status", "attempt_count", "review_created", "commit",
    "event_id", "return_budget", HANDOFF_REF_KEY,
)

def _wrap(name):
    def call(*a, **k):
        from orchd.cli.commands import workflow as _m
        return getattr(_m, name)(*a, **k)
    return call

_shortcircuit_degraded = _wrap("_shortcircuit_degraded")
_surface_summary_fallback = _wrap("_surface_summary_fallback")

def _done_deps_gate(
    project_root: Path, task_id: str, task_def: dict | None,
) -> None:
    """done 期依赖边复检（task-deps-hard-gate）：实际 diff 的未登记边阻断 done。

    口径与注册期同源（orchd.deps.undeclared_edges_for_files）；diff 取
    ``orchd.nogit.changed_paths``（git 优先、快照兜底），并叠加``pending_change_paths``
    中**已声明但未提交**的改动（done 的 auto-commit 在本门禁之后，只读已提交 diff
    会留下未提交窗口绕过路径）。

    仅引擎仓在本函数硬阻断（E042）；宿主仓的 deps 判定统一由宿主 guard
    （``orchd/guards/deps.py``，按 ``guards.json`` 的 ``warn``/``hard`` 档位与
    ``root``/``package`` 配置分流，``off``/无图跳过）在 done 链路接管，避免两套口径。
    引擎仓坏图（坏 JSON / 坏 schema）不再 fail-open：统一判定走
    ``decide_gate``，status=hard 时以 E007 + reason ``deps_graph_unavailable`` 阻断。
    """
    from orchd import deps as _deps
    from orchd.guards.deps import (
        GATE_HARD,
        GATE_OFF,
        GATE_SKIPPED,
        REASON_GRAPH_UNAVAILABLE,
        decide_gate,
    )
    from orchd.nogit import changed_paths
    from orchd.repo_role import is_engine_repo

    if not is_engine_repo(Path(project_root)):
        return

    decision = decide_gate(project_root)
    if decision.status in (GATE_SKIPPED, GATE_OFF):
        return
    if decision.status == GATE_HARD:
        hint = (
            "修复 .orchd/shared/deps.json 后重试；引擎仓坏图必须 "
            "fail-closed，不允许以告警放行"
        )
        payload: dict[str, Any] = {
            "code": ErrorCode.E007.name,
            TASK_ID_KEY: task_id,
            "reason": REASON_GRAPH_UNAVAILABLE,
            "path": decision.error_path or decision.policy.deps_rel,
            MESSAGE_KEY: decision.message,
            HINT_KEY: hint,
        }
        if decision.problems:
            payload["problems"] = list(decision.problems)
        if decision.error_is_delta:
            from orchd.surfaces_delta import delta_template

            payload["template"] = json.dumps(
                delta_template(task_id), ensure_ascii=False, indent=2
            )
            payload[HINT_KEY] = (
                f"按上面的 template 修正 {decision.error_path}（task_id 必须与文件名一致，"
                "added / removed 至少一侧非空，removed 不接受 dynamic_imports）；"
                "改完重跑 done"
            )
        raise OrchdError(
            ErrorCode.E007,
            f"deps_graph_unavailable: {decision.message}",
            [payload],
        )
    graph = decision.graph
    if graph is None:  # GATE_OK 保证图非空；其余状态已在上面分流
        return
    declared = set((task_def or {}).get(FILES_TO_EDIT_FIELD) or []) | set(
        (task_def or {}).get(EXEMPT_FILES_FIELD) or [],
    )
    pending: set[str] = set()
    try:
        from orchd.worktree.diagnosis import pending_change_paths

        view = pending_change_paths(Path(project_root))
        pending = {
            p for p in view.get("tracked", set()) | view.get("untracked", set())
            if p in declared
        }
    except Exception:
        pending = set()
    changed = sorted(
        {
            p for p in changed_paths(Path(project_root), task_id)
            if p.endswith(".py")
        }
        | {p for p in pending if p.endswith(".py")}
    )
    missing = _deps.undeclared_edges_for_files(
        changed, project_root=Path(project_root), graph=graph,
        exclude=(task_def or {}).get(EXEMPT_FILES_FIELD) or (),
    )
    if not missing:
        return
    fix_command = "python .orchd/__main__.py deps sync --point task --apply"
    details = [
        {
            "code": ErrorCode.E042.name,
            TASK_ID_KEY: task_id,
            MODULE_FIELD: owner,
            COUNT_KEY: len(edges),
            "edges": [f"{owner} -> {edge}" for edge in edges],
            MESSAGE_KEY: f"模块 {owner} 有 {len(edges)} 条依赖边未登记",
            "fix_command": fix_command,
            HINT_KEY: f"在任务 worktree 运行 {fix_command} 生成 deps.d 增量后重跑 done",
        }
        for owner, edges in sorted(missing.items())
    ]
    raise OrchdError(
        ErrorCode.E042,
        "deps_edge_undeclared: done 期检测到本任务 diff 含未登记依赖边"
        "（done 已阻断，未提交）",
        details,
    )

def _budget_done_result(result: dict[str, Any], orchd_dir: Path, task_id: str) -> None:
    """把超过阈值的 done 结构化返回截断为 ``ref#id``（I4：引擎主动截断）。

    阈值优先级见 :func:`orchd.review.handoff.resolve_return_budget`；完整原样响应先落
    ``<runtime>/artifacts``，再按字段实际字节**降序**引用化直到 ≤ 预算（仅当确实变小，
    否则回滚保留摘要），保证调用方可二次取回。基础状态字段永不引用化。
    """
    from orchd.review.handoff import json_bytes, persist_artifact, resolve_return_budget

    budget = resolve_return_budget()
    size = json_bytes(result)
    result["return_budget"] = {"max_bytes": budget, "bytes": size, "truncated": size > budget}
    if size <= budget:
        return
    stored = persist_artifact(result, orchd_dir, "done-response", task_id)
    if not stored.get("ref"):
        result["return_budget"]["ref_error"] = stored.get("error")
        return
    result["return_budget"].update({"ref": stored["ref"], "path": stored.get("path"),
                                    "truncated": True})
    for key in sorted(  # 降序：最大字段（auto_clean）第一轮即把总量压回预算内
        (k for k in _DONE_BUDGET_FIELDS if result.get(k) and k not in _DONE_BUDGET_PROTECTED),
        key=lambda k: json_bytes(result[k]), reverse=True,
    ):
        if json_bytes(result) <= budget:
            break
        value, before = result[key], json_bytes(result)
        result[key] = block = {"ref": stored["ref"], "field": key, "bytes": json_bytes(value),
                               "truncated": True,
                               HINT_KEY: ("完整响应已落盘：python .orchd/__main__.py "
                                          f"status --ref {stored['ref']}")}
        if key == "degraded_guards" and isinstance(value, list):  # 保留数量 + guard 名
            block.update({COUNT_KEY: len(value),
                          "guards": [i.get("guard") for i in value[:20] if isinstance(i, dict)]})
        elif key == "review_handoff" and isinstance(value, dict):
            # AC1 对话可见面（path/phase/摘要计数）保留；ref 仍指向完整 handoff 对象。
            block.update({k: value.get(k) for k in
                          ("path", "phase", "persisted", "files_to_review_count")})
            block["ref"] = value.get("ref") or block["ref"]
        if json_bytes(result) >= before:
            result[key] = value  # 字段过小，引用化无正收益：回滚保持摘要可读
    result["return_budget"]["bytes"] = json_bytes(result)
    if json_bytes(result) > budget:
        result["return_budget"]["budget_exceeded"] = True

def _resolve_surface_entries(
    args: Any,
    task_def: dict[str, Any] | None,
    changes: str | None,
    project_root: Path | None = None,
) -> list[dict[str, Any]] | None:
    """解析 done 期落地面片段入参（``--surface-entry`` JSON + ``--changelog-*`` 糖）。"""
    entries: list[dict[str, Any]] = []
    for raw in getattr(args, "surface_entry", None) or []:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise OrchdError(
                ErrorCode.E007,
                f"--surface-entry 不是合法 JSON：{raw!r}",
                [{"detail": str(exc)}],
            ) from exc
        if not isinstance(payload, dict):
            raise OrchdError(
                ErrorCode.E007,
                "--surface-entry 必须是 JSON 对象",
                [{"detail": raw}],
            )
        entries.append(payload)
    category = getattr(args, "changelog_category", None)
    summary = getattr(args, "changelog_summary", None)
    if category is not None or summary is not None:
        if summary is None:
            # AC4「默认 summary 可安全截断」：只有派生摘要做截断，显式摘要不截断
            # （超长由 surfaces.prepare_entries → validate_fragment 报 E007）。
            summary = _surface_summary_fallback(changes, task_def)
            try:
                from orchd import surfaces as _surface_mod
                specs = _surface_mod.load_surfaces(project_root or Path("."))
                changelog_spec = specs.get("changelog")
                task_id = str(getattr(args, "task", "") or "")
                if changelog_spec is not None and task_id:
                    summary = _surface_mod.truncate_summary(
                        changelog_spec, task_id, summary
                    )
            except Exception:  # noqa: BLE001 - 截断失败不得阻断 done 参数解析
                pass
        entries.append(
            {
                "surface": "changelog",
                "category": category or "changed",
                SUMMARY_KEY: summary,
            }
        )
    return entries or None

def _gate_done_report(
    project_root: Path, task_def: dict | None, task_id: str, tasks, store,
) -> dict:
    """L3 裁决层（task-gate-single-pass）：done 前置**一次求值**全部规则。
    返回 ``{"ok", "scope", "gaps", "gap_count", "evaluated", "skipped"}``，随 done
    响应附在 ``gate`` 段。**不改变既有 E 码判据与 raise 顺序**（AC3 冻结）：既有
    early guard / deps gate / verify 仍按原语义逐项阻断，本段只提供一次性全景与
    可直接执行的修复命令（设计 §5.4「门禁强度不变，只改何时求值与一次给几条」）。
    """
    try:
        from orchd.gate import SCOPE_DONE, build_context, evaluate
        state = store.replay() if store is not None else {}
        status = getattr((state or {}).get(task_id), "status", None)
        # 设计 D4（task-write-conflict-a3-amend-gate）：此处原有一段只为
        # ``done.file_conflict`` 存在 的 declared 交集计算（claimed/in_review 兄弟
        # 声明与目标声明求交）。该规则已删除——done 主流程从不阻断，并发强制点
        # 改为 claim（进入）与 amend（写集变更）。故连同计算一并移除。
        ctx = build_context(
            project_root, task_def, task_id, state_status=status,
        )
        report = evaluate(SCOPE_DONE, ctx)
    except Exception as exc:  # noqa: BLE001 - 附带报告失败不得影响 done 主流程，但必须留痕
        return {
            OK_KEY: False, "available": False,
            ERROR_KEY: f"{type(exc).__name__}: {exc}",
            HINT_KEY: "gate 全景不可用；既有门禁判据不受影响",
        }
    report["available"] = True
    report["advisory"] = True
    report[HINT_KEY] = "一次性缺口全景；既有 E 码判据与阻断顺序不变（AC3 冻结）"
    return report

def _maybe_shortcircuit_review(
    result: dict,
    tasks: list,
    orchd_dir,
    store,
    agent_id: str,
    task_def,
    task_id: str,
) -> bool:
    """done 后的审查循环熔断（task-review-attempt-cap-shortcircuit）。
    命中条件由 :func:`resolve_shortcircuit_decision` 单一判定（账本活跃+归档的
    ``CHANGES_REQUESTED`` 轮次 ≥ ``max_attempts`` 且任务不要求独立审查）。命中时
    **不再** mint reviewer、**不再**挂 ``review_handoff``，改由 review 的熔断通道
    写 ``REVIEW_SUBMITTED(APPROVED, shortcircuit=true)`` 并走既有受管 merge。
    **可失败但不伤 done**（B1）：本函数接入的是每一次 done 的收尾，且此刻 DONE
    已落账。故两条失败路径都只降级、不抛出——
    ① 决策/计数读失败 → 只留痕（``degraded_guards``）；决策读失败按不命中回落常规
       交接，计数降级则仍按现有口径判定是否够上限（够则照常熔断）；
    ② 熔断提交抛出（E010 声明门 / 材料化 / 生成面失败等）→ 捕获后回落。
    返回 True = 已收口为 completed（调用方不得再挂 handoff）；False 一律交给调用方
    回落常规 handoff（标准审查路径不被熔断尝试堵死）。
    """
    from orchd.review.handoff import resolve_shortcircuit_decision
    from orchd.review import review_submit
    try:
        decision = resolve_shortcircuit_decision(store, task_def, task_id)
    except Exception as exc:  # noqa: BLE001 - 统计失败不得打断 done（B1 ①）
        _shortcircuit_degraded(
            result, "decision_error", f"{type(exc).__name__}: {exc}"
        )
        return False
    if decision.get("degraded"):
        # 计数读降级（活跃/归档段读失败）：只留痕，不改变判定走向——口径不完整只会
        # 让计数偏小，故仍照常判「够不够上限」：够到上限照常熔断，不够则回落常规交接。
        _shortcircuit_degraded(
            result, "count_degraded", str(decision["degraded"]),
            hint=(
                "计数读降级（口径不完整）；已留痕，若计数仍达上限将照常熔断，"
                "否则回落常规审查交接"
            ),
        )
    if not decision["eligible"]:
        return False
    from orchd.design.service import approve_design_after_shortcircuit
    from orchd.worktree import resolve_canonical_project_root
    approval_root = resolve_canonical_project_root(Path(orchd_dir).parent)
    audit_comments = (
        f"[review_shortcircuit] 返修轮次已达上限（已打回 "
        f"{decision['changes_requested_count']} 次 / max_attempts="
        f"{decision[MAX_ATTEMPTS_FIELD]}，require_independent_review=false）："
        f"按审查循环熔断免审收口，引用最近一轮意见 "
        f"{decision['source_event_id']} 复核。"
    )
    try:
        submitted = review_submit(
            store, tasks, agent_id, task_id, None, "APPROVED",
            comments=audit_comments,
            project_root=orchd_dir.parent,
            shortcircuit=True,
        )
    except Exception as exc:  # noqa: BLE001 - 熔断提交抛出不得让 done 失败（B1 ②）
        _shortcircuit_degraded(
            result, "submit_error", f"{type(exc).__name__}: {exc}"
        )
        return False
    block = dict(submitted.get("shortcircuit") or {})
    block[TASK_STATUS_KEY] = submitted.get("task_status")
    block[MERGED_KEY] = submitted.get("merged")
    block[VERDICT_KEY] = submitted.get("verdict")
    if submitted.get("reason"):
        block["reason"] = submitted["reason"]
    result["review_shortcircuit"] = block
    completed = submitted.get("task_status") == STATUS_COMPLETED
    if completed:
        result[STATUS_KEY] = STATUS_COMPLETED
        result["review_handoff_skipped"] = "review_shortcircuit"
        approve_design_after_shortcircuit(
            orchd_dir, task_def, task_id, agent_id, decision, audit_comments,
            main_root=approval_root, result=result,
        )
    else:
        # 熔断尝试失败不得静默：账本没写、任务仍在 in_review，回落常规审查交接。
        block["fallback"] = "review_handoff"
        result["review_shortcircuit"] = block
    return completed

def _record_degraded_overrides(
    store, task_id: str, agent_id: str, names: list[str],
    degraded: list[dict] | None,
) -> dict:
    """把 ``--allow-degraded`` 真正越过的门禁写成 ``DEGRADED_OVERRIDE`` 审计事件。
    D2 / AC5：越过 failed 门禁必须留痕（账本事件），且只能点名**本次确实 failed**
    的门禁；未失败/未出现/``not_applicable`` 的名字不算越过，记入 ``unused``。
    Returns:
        ``{"matched": [...], "unused": [...], "events": [{"guard", "event_id"?}]}``
    """
    from orchd.contracts.events import EVENT_DEGRADED_OVERRIDE
    from orchd.gitops.guard.core import split_degraded_overrides
    from orchd.gitops_ops.events import make_event
    matched, unused = split_degraded_overrides(names, degraded)
    entries = {
        str(entry.get("guard")): entry
        for entry in (degraded or [])
        if isinstance(entry, dict) and entry.get("status") == "overridden"
    }
    written: list[dict] = []
    for name in matched:
        event = make_event(
            task_id,
            agent_id,
            EVENT_DEGRADED_OVERRIDE,
            guard=name,
            guard_status="failed",
            command="done",
            reason="agent 以 --allow-degraded 精确点名放行 failed 门禁",
            evidence={
                key: (entries.get(name) or {}).get(key)
                for key in ("reason", ERROR_KEY, "context")
                if (entries.get(name) or {}).get(key) is not None
            },
        )
        store.append_event(event)
        written.append({"guard": name, EVENT_ID_KEY: event.get("event_id")})
    return {"matched": matched, "unused": unused, "events": written}
