"""设计拆解 reconciliation（design §8.6，D5）。

输入是 :mod:`orchd.design.scaffold` 产出的提案与**当前** master 任务集，输出
§8.6 固定结构的报告：``hard_conflicts`` / ``soft_conflicts`` / ``report``。

- hard：不可自动合并，注册必须拒绝（E053；伞包/manifest 缺口走 E055）；
- soft：可自动建议，apply 时需 ``reason`` + ``reviewer``，否则 E054。

冲突的生产位点统一经 :func:`orchd.design.check.raise_gate_issues` 抛 A 通道错误，
错误码字面量 dispatch 只留在该模块（§13 通道口径）。本模块是纯计算：状态由调用方
传入（不读 ledger），master 变更由调用方比对。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from orchd.design import check as design_check

RECONCILE_SCHEMA = "orchd.design-reconcile/1"

_TERMINAL = ("completed", "cancelled")
_IN_FLIGHT = ("claimed", "in_review")
_UMBRELLA_KINDS = ("umbrella_gap", "manifest_gap")

_REPORT_FIELDS = (
    "duplicate_candidates",
    "write_conflicts",
    "dependency_candidates",
    "serial_conflicts",
    "umbrella_gaps",
    "manifest_gaps",
    "in_flight_conflicts",
    "stale_design_refs",
    "recommended_actions",
)


def _key(path: Any) -> str:
    text = str(path).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.strip("/")


def _writes(card: Mapping[str, Any]) -> set[str]:
    return {_key(item) for item in (card.get("files_to_edit") or []) if str(item).strip()}


def _conflict(kind: str, path: str, message: str, card: str | None = None,
              **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"kind": kind, "path": path, "message": message}
    if card:
        payload["card"] = card
    payload.update(extra)
    return payload


def _ref_key(ref: Mapping[str, Any]) -> tuple:
    return (
        str(ref.get("design_id") or ""),
        tuple(str(x) for x in (ref.get("sections") or [])),
        tuple(str(x) for x in (ref.get("decisions") or [])),
        str(ref.get("version") or ""),
        str(ref.get("content_hash") or ""),
    )


def refs_equal(left: Iterable[Mapping[str, Any]],
               right: Iterable[Mapping[str, Any]]) -> bool:
    """两条 ``design_refs`` 是否同源（design_id 集合 + 逐条字段完全一致）。"""
    return sorted(map(_ref_key, left or ())) == sorted(map(_ref_key, right or ()))


def scope_equal(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """两卡写集是否等价（范围相同的判定口径）。"""
    return _writes(left) == _writes(right)


def _graph(tasks: Iterable[Mapping[str, Any]]) -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for task in tasks:
        tid = str(task.get("id") or "")
        if not tid:
            continue
        graph.setdefault(tid, set())
        for dep in task.get("depends_on") or []:
            if isinstance(dep, str) and dep:
                graph[tid].add(dep)
    return graph


def _reachable(graph: Mapping[str, set[str]], start: str, target: str) -> bool:
    seen: set[str] = set()
    stack = [start]
    while stack:
        node = stack.pop()
        if node == target:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(dep for dep in graph.get(node, ()) if dep not in seen)
    return False


def _cycle(graph: Mapping[str, set[str]], candidates: Iterable[str]) -> list[str] | None:
    """返回包含候选卡的依赖环（无则 None）。"""
    wanted = set(candidates)
    stack: list[str] = []
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(node: str) -> list[str] | None:
        visiting.add(node)
        stack.append(node)
        for dep in sorted(graph.get(node, ())):
            if dep in visiting:
                idx = stack.index(dep)
                found = stack[idx:] + [dep]
                return found if wanted & set(found) else None
            if dep in done or dep not in graph:
                continue
            nested = visit(dep)
            if nested:
                return nested
        stack.pop()
        visiting.discard(node)
        done.add(node)
        return None

    for node in sorted(wanted):
        if node in done or node not in graph:
            continue
        found = visit(node)
        if found:
            return found
    return None


def stale_conflicts(proposal: Mapping[str, Any], *, master_head: str | None,
                    master_hash: str | None) -> list[dict[str, Any]]:
    """提案过期判定：master HEAD / 文件哈希与生成时不一致即不可应用（§9.4）。"""
    conflicts: list[dict[str, Any]] = []
    recorded_hash = proposal.get("master_hash")
    if recorded_hash and master_hash and recorded_hash != master_hash:
        conflicts.append(_conflict(
            "stale_proposal", "proposal.master_hash",
            "提案生成后 master 内容已变化：重新执行 design scaffold-cards 生成提案",
            master_hash=master_hash, recorded=recorded_hash))
    recorded_head = proposal.get("master_head")
    if recorded_head and master_head and recorded_head != master_head:
        conflicts.append(_conflict(
            "stale_proposal", "proposal.master_head",
            f"提案生成后 master HEAD 已推进（{recorded_head[:7]} → {master_head[:7]}）："
            "重新执行 design scaffold-cards 生成提案",
            master_head=master_head, recorded=recorded_head))
    return conflicts


def _umbrella_conflicts(proposal: Mapping[str, Any],
                        existing: Mapping[str, Mapping[str, Any]],
                        cards: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    umbrella = proposal.get("umbrella")
    if not isinstance(umbrella, str) or umbrella not in existing:
        return []
    covered = {str(item) for item in (existing[umbrella].get("depends_on") or [])}
    card_ids = {str(card.get("id")) for card in cards}
    missing = sorted(card_ids - {umbrella} - covered)
    if not missing:
        return []
    return [_conflict(
        "umbrella_gap", f"task:{umbrella}.depends_on",
        f"伞包 {umbrella} 未覆盖提案卡：{', '.join(missing)}", umbrella)]


def _manifest_gaps(cards: Sequence[Mapping[str, Any]],
                   existing: Mapping[str, Mapping[str, Any]],
                   statuses: Mapping[str, str]) -> list[dict[str, Any]]:
    sources = {str(card.get("source")) for card in cards if card.get("source")}
    if not sources:
        return []
    gaps: list[dict[str, Any]] = []
    for tid in sorted(existing):
        task = existing[tid]
        if str(task.get("source") or "") not in sources:
            continue
        if not str(tid).endswith(("-umbrella", "-closeout")):
            continue
        if statuses.get(tid, "pending") not in _TERMINAL:
            continue
        gaps.append(_conflict(
            "manifest_gap", f"task:{tid}",
            f"同 source 收口卡 {tid} 已完成，仍新增子卡：更新 manifest/伞包 depends_on 后再注册",
            str(tid)))
    return gaps


def reconcile(
    *,
    proposal: Mapping[str, Any],
    existing_tasks: Iterable[Mapping[str, Any]],
    statuses: Mapping[str, str] | None = None,
    master_head: str | None = None,
    master_hash: str | None = None,
) -> dict[str, Any]:
    """重跑 reconciliation：提案 vs 当前 master，返回 §8.6 报告（不抛错）。"""
    statuses = dict(statuses or {})
    existing = {
        str(task.get("id")): dict(task) for task in existing_tasks
        if isinstance(task, Mapping) and task.get("id")
    }
    cards = [dict(card) for card in (proposal.get("cards") or ())
             if isinstance(card, Mapping) and card.get("id")]
    proposal_ids = {str(card["id"]) for card in cards}
    graph = _graph([*existing.values(), *cards])

    hard: list[dict[str, Any]] = list(stale_conflicts(
        proposal, master_head=master_head, master_hash=master_hash))
    soft: list[dict[str, Any]] = []
    duplicate_candidates: list[dict[str, Any]] = []

    for card in cards:
        cid = str(card["id"])
        old = existing.get(cid)
        if old is not None:
            if refs_equal(old.get("design_refs") or (),
                          card.get("design_refs") or ()) \
                    and scope_equal(old, card):
                continue    # 同 refs 同范围 → apply 跳过，不算冲突
            hard.append(_conflict(
                "duplicate_id", f"cards[{cid}]",
                f"卡 {cid} 已存在且 design_refs/范围不同，不能自动合并", cid))
            continue

        writes = _writes(card)
        for tid, task in existing.items():
            overlap = writes & _writes(task)
            if not overlap:
                continue
            status = statuses.get(tid, "pending")
            detail = ", ".join(sorted(overlap))
            if status in _TERMINAL:
                item = _conflict(
                    "completed_overlap", f"task:{tid}",
                    f"与 {status} 卡 {tid} 写集重叠：{detail}", cid)
                soft.append(item)
                duplicate_candidates.append(item)
                continue
            schedulable = (_reachable(graph, cid, tid)
                           or _reachable(graph, tid, cid))
            if status in _IN_FLIGHT and not schedulable:
                hard.append(_conflict(
                    "in_flight_conflict", f"task:{tid}",
                    f"与 {status} 卡 {tid} 写集重叠且无串行关系：{detail}", cid))
            elif schedulable:
                soft.append(_conflict(
                    "serial_conflict", f"task:{tid}",
                    f"与 {status} 卡 {tid} 写集重叠但可串行：{detail}", cid))
            elif status == "pending":
                hard.append(_conflict(
                    "write_conflict", f"task:{tid}",
                    f"与 pending 卡 {tid} 写同一文件且无串行关系：{detail}", cid))

        for dep in card.get("depends_on") or []:
            upstream = existing.get(str(dep))
            if upstream is None:
                continue
            if str(upstream.get("module") or "") != str(card.get("module") or ""):
                soft.append(_conflict(
                    "cross_package_dependency", f"task:{dep}",
                    f"跨包依赖 {dep}（{upstream.get('module')} → {card.get('module')}）"
                    "未建 program design", cid))

    cycle = _cycle(graph, proposal_ids)
    if cycle:
        hard.append(_conflict(
            "dependency_cycle", "proposal.cards", "依赖存在环：" + " → ".join(cycle)))
    hard.extend(_umbrella_conflicts(proposal, existing, cards))
    hard.extend(_manifest_gaps(cards, existing, statuses))

    design_id = str(proposal.get("design_id") or "")
    content_hash = str(proposal.get("content_hash") or "")
    stale_refs = [
        {"card": tid, "path": f"task:{tid}.design_refs",
         "message": f"卡 {tid} 的 design_refs 正文 hash 不一致（需 revise→sync）"}
        for tid, task in existing.items()
        for ref in (task.get("design_refs") or ())
        if design_id and ref.get("design_id") == design_id
        and content_hash and ref.get("content_hash") != content_hash
    ]

    report: dict[str, Any] = {field: [] for field in _REPORT_FIELDS}
    report["duplicate_candidates"] = duplicate_candidates
    report["write_conflicts"] = [i for i in hard if i["kind"] == "write_conflict"]
    report["dependency_candidates"] = [
        i for i in soft if i["kind"] == "cross_package_dependency"]
    report["serial_conflicts"] = [
        i for i in soft if i["kind"] == "serial_conflict"]
    report["umbrella_gaps"] = [i for i in hard if i["kind"] == "umbrella_gap"]
    report["manifest_gaps"] = [i for i in hard if i["kind"] == "manifest_gap"]
    report["in_flight_conflicts"] = [
        i for i in hard if i["kind"] == "in_flight_conflict"]
    report["stale_design_refs"] = stale_refs
    actions: list[str] = []
    if hard:
        actions.append(
            f"python .orchd/__main__.py design scaffold-cards --design {design_id} --dry-run"
            "（核对冲突后调整 card map）")
    if soft:
        actions.append(
            "soft 冲突人工确认后重跑 apply-cards 并带 --reason（提案条目也可补 reason/reviewer）")
    if stale_refs:
        actions.append(f"对 stale 卡执行 design sync --design {design_id}")
    report["recommended_actions"] = actions

    return {
        "schema": RECONCILE_SCHEMA,
        "design_id": design_id,
        "hard_conflicts": hard,
        "soft_conflicts": soft,
        "report": report,
    }


def annotate_soft(report: Mapping[str, Any], *, reason: str | None,
                  reviewer: str | None) -> dict[str, Any]:
    """把 apply 的全局 reason/reviewer 补进 soft 冲突条目（返回新报告）。"""
    payload = dict(report)
    refined: list[dict[str, Any]] = []
    for item in report.get("soft_conflicts") or ():
        entry = dict(item)
        if not str(entry.get("reason") or "").strip() and str(reason or "").strip():
            entry["reason"] = str(reason).strip()
        if not str(entry.get("reviewer") or "").strip() and str(reviewer or "").strip():
            entry["reviewer"] = str(reviewer).strip()
        refined.append(entry)
    payload["soft_conflicts"] = refined
    return payload


def raise_conflicts(report: Mapping[str, Any], *, reason: str | None = None,
                    reviewer: str | None = None) -> None:
    """冲突 → A 通道错误（hard=E053/伞包=E055，soft 缺 reason/reviewer=E054）。"""
    issues: list[design_check.Issue] = []
    for item in report.get("hard_conflicts") or ():
        label = ("design_umbrella_gap" if item.get("kind") in _UMBRELLA_KINDS
                 else "design_reconcile_hard_conflict")
        issues.append(design_check.Issue(
            label, str(item.get("path") or "proposal"),
            str(item.get("message") or "")))
    soft = list(report.get("soft_conflicts") or ())
    if soft:
        confirmed = all(
            str(item.get("reason") or "").strip()
            and str(item.get("reviewer") or "").strip() for item in soft)
        global_confirmed = (str(reason or "").strip()
                            and str(reviewer or "").strip())
        if not confirmed and not global_confirmed:
            issues.append(design_check.Issue(
                "design_reconcile_soft_conflict", "proposal.soft_conflicts",
                f"{len(soft)} 条 soft 冲突未带 reason/reviewer："
                "apply-cards 需 --reason（reviewer 由会话指纹补齐）或先在提案条目补字段"))
    if issues:
        design_check.raise_gate_issues(issues)


def pending_cards(
    proposal: Mapping[str, Any],
    existing_tasks: Iterable[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """返回 ``(待注册卡, 同 refs 同范围而跳过的卡 id, 已存在但范围不同的卡 id)``。"""
    existing = {
        str(task.get("id")): task for task in existing_tasks
        if isinstance(task, Mapping) and task.get("id")
    }
    to_register: list[dict[str, Any]] = []
    skipped: list[str] = []
    blocked: list[str] = []
    for card in proposal.get("cards") or ():
        if not isinstance(card, Mapping) or not card.get("id"):
            continue
        cid = str(card["id"])
        old = existing.get(cid)
        if old is None:
            to_register.append(dict(card))
        elif refs_equal(old.get("design_refs") or (),
                        card.get("design_refs") or ()) \
                and scope_equal(old, card):
            skipped.append(cid)
        else:
            blocked.append(cid)   # 由 reconcile 的 hard duplicate 冲突拦
    return to_register, skipped, blocked


# --------------------------------------------------------------------------- #
# 设计源视图（design status 的可见性 / umbrellas 差异 / next_action 三态）
# --------------------------------------------------------------------------- #
DESIGN_VIEW_SCHEMA = "orchd.design-view/1"

# 设计卡状态 → 视图可见性口径。设计卡是「设计源」而不是可领取工作：它通常不进
# DAG、不 claim，注册后账本无事件 → replay 不产出 TaskState → 行内状态恒为
# pending。可见性因此不以任务状态为主判据，只排除 cancelled，其余一律可见，
# 否则 design status 会漏列 pending 设计卡（residual 包踩过的坑）。
DESIGN_VISIBLE_STATES = ("pending", "claimed", "in_review", "completed")


def _is_design_card(task: Mapping[str, Any]) -> bool:
    return task.get("kind") == "design" or bool(task.get("design_id"))


def _design_id(task: Mapping[str, Any]) -> str:
    """与 CLI ``_design_id_of`` 同口径：显式 design_id 优先，否则去 ``task-`` 前缀。"""
    if task.get("design_id"):
        return str(task["design_id"])
    tid = str(task.get("id") or "")
    return tid[len("task-"):] if tid.startswith("task-") else tid


def _design_visible(task: Mapping[str, Any], statuses: Mapping[str, str]) -> bool:
    """设计源是否可见：只排除 cancelled（缺失/未知状态按 pending 处理，可见）。"""
    tid = str(task.get("id") or "")
    status = str(statuses.get(tid) or task.get("status") or "pending")
    return status != "cancelled"


def _active(task: Mapping[str, Any], statuses: Mapping[str, str]) -> bool:
    tid = str(task.get("id") or "")
    return statuses.get(tid, str(task.get("status") or "pending")) not in _TERMINAL


def umbrella_view(tasks: Iterable[Mapping[str, Any]], design_id: str,
                  statuses: Mapping[str, str] | None = None,
                  cards: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """与设计源同 ``source`` 的活跃伞包卡（``id`` 以 ``-umbrella`` 结尾）差异视图。

    「差异视图」口径：只暴露关系 —— 伞包是否覆盖设计 card map 的每张卡，不做
    覆盖判定以外的推断；``missing`` 非空即说明 card map 与伞包 ``depends_on``
    尚未对齐。``cards`` 缺省时取设计卡任务自带的 card map；仍无则 ``covers=None``
    且不给 ``missing``。
    """
    statuses = dict(statuses or {})
    pool = [dict(task) for task in tasks
            if isinstance(task, Mapping) and task.get("id")]
    design_task = next(
        (task for task in pool
         if _is_design_card(task) and _design_id(task) == design_id), {})
    source = str(design_task.get("source") or "")
    if cards is None:
        raw_cards = design_task.get("cards") or design_task.get("card_map") or ()
        card_map = {str(item) for item in raw_cards if str(item).strip()}
    else:
        card_map = {str(item) for item in cards if str(item).strip()}
    view: list[dict[str, Any]] = []
    for task in pool:
        tid = str(task["id"])
        if not tid.endswith("-umbrella") or not _active(task, statuses):
            continue
        task_source = str(task.get("source") or "")
        if source and task_source and task_source != source:
            continue
        covered = {str(dep) for dep in (task.get("depends_on") or [])}
        entry: dict[str, Any] = {
            "task_id": tid,
            "source": task_source or None,
            "status": statuses.get(tid, str(task.get("status") or "pending")),
            "covers": len(covered & card_map) if card_map else None,
        }
        if card_map:
            entry["missing"] = sorted(card_map - covered - {tid})
        view.append(entry)
    return sorted(view, key=lambda item: item["task_id"])


def next_action(design: Mapping[str, Any]) -> str:
    """设计源就绪度三态：``link_cards`` / ``approve`` / ``none``。

    优先级：先补齐 card map 绑定（缺绑定时 approve 后的门禁没有对象），再等独立
    评审会话把文档状态推到 ``approved``；两者都满足才是 ``none``。
    """
    card_map = {str(item) for item in (design.get("cards") or []) if str(item).strip()}
    linked = {str(item) for item in (design.get("linked_cards") or [])
              if str(item).strip()}
    if design.get("error") or not card_map or not card_map <= linked:
        return "link_cards"
    if str(design.get("doc_status") or "") != "approved":
        return "approve"
    return "none"


__all__ = [
    "DESIGN_VIEW_SCHEMA",
    "DESIGN_VISIBLE_STATES",
    "RECONCILE_SCHEMA",
    "annotate_soft",
    "next_action",
    "pending_cards",
    "raise_conflicts",
    "reconcile",
    "refs_equal",
    "scope_equal",
    "stale_conflicts",
    "umbrella_view",
]