"""设计文档与关联引用的只读校验（design §8 / §13）。

``design check`` 是只读命令：不写盘、不改账本，结果以 :class:`CheckResult`
返回，``exit_code`` 取 design §7 的统一口径：

- ``0`` 通过；
- ``1`` 业务拒绝（E044-E055、E059）；
- ``2`` 配置 / 结构错误（E056-E058，按 design §13 通道 B）。

本模块同时是**五处门禁（register/claim/review/done/release）的统一判定入口**：
``gate_*`` 纯函数按 ``design_refs`` / ``design_note`` / 分级策略产出
:class:`Issue`，调用点（spec/quality、claim/precheck、review/record、done 与
release 扫描）经 :func:`raise_gate_issues` 转成通道 A 的 ``OrchdError``。
通道 B 三个码（E056-E058）在 ``design check`` 与注册期结构校验里以
``ValidationError`` 出现；其中 E057/E058 也可能在运行期门禁（done 的设计卡
自检，§8.4）以通道 A 抛出——设计卡 done 的语义是「design check 归零」，
配置类问题不得静默放行（``raise_gate_issues(include_config=True)``）。
E056（宿主策略非法）保持仅 B 通道。
"""

from __future__ import annotations

from pathlib import Path

import re

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

import orchd.design.meta as design_meta
from orchd.design.policy import (
    DesignPolicy,
    compute_tier,
    effective_tier,
    is_valid_exception,
    load_policy,
    TIER_ORDER,
)
from orchd.errors import ErrorCode, OrchdError

#: 走通道 B（配置/结构错误，退出码 2）的标签；其余按业务拒绝（退出码 1）。
CONFIG_LABELS = frozenset({
    "design_host_policy_invalid",   # E056
    "design_meta_invalid",          # E057
    "design_path_invalid",          # E058
})

#: 必填决策段的稳定 section id（备选方案与取舍 / 回退方案）：按 id 判，标题可变。
_REQUIRED_DECISION_SECTIONS: tuple[str, ...] = ("alternatives", "rollback")

#: §13 标签 → 错误码（顺序与设计 §13 表逐行一致）。
DESIGN_ERROR_CODES: dict[str, ErrorCode] = {
    "design_card_missing": ErrorCode.E044,
    "design_doc_missing": ErrorCode.E045,
    "design_not_approved": ErrorCode.E046,
    "design_hash_mismatch": ErrorCode.E047,
    "design_ref_invalid": ErrorCode.E048,
    "design_tier_downgrade_requires_exception": ErrorCode.E049,
    "design_review_required": ErrorCode.E050,
    "design_self_approval_forbidden": ErrorCode.E051,
    "design_card_map_invalid": ErrorCode.E052,
    "design_reconcile_hard_conflict": ErrorCode.E053,
    "design_reconcile_soft_conflict": ErrorCode.E054,
    "design_umbrella_gap": ErrorCode.E055,
    "design_host_policy_invalid": ErrorCode.E056,
    "design_meta_invalid": ErrorCode.E057,
    "design_path_invalid": ErrorCode.E058,
    "design_note_missing": ErrorCode.E059,
}

#: 可 raise 的运行期门禁标签（通道 A）；CONFIG_LABELS 只走 ValidationError。
GATE_LABELS = frozenset(DESIGN_ERROR_CODES) - CONFIG_LABELS

EXIT_OK = 0
EXIT_REJECTED = 1
EXIT_CONFIG = 2


@dataclass(frozen=True)
class Issue:
    """单条校验问题。"""

    label: str
    path: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"label": self.label, "path": self.path, "message": self.message}


@dataclass(frozen=True)
class CheckResult:
    """校验结果：``ok`` / ``exit_code`` / 问题清单 / 解析出的 meta。"""

    ok: bool
    exit_code: int
    issues: tuple[Issue, ...] = ()
    meta: dict[str, Any] | None = None
    tier_computed: str | None = None
    tier_effective: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "issues": [i.as_dict() for i in self.issues],
            "tier_computed": self.tier_computed,
            "tier_effective": self.tier_effective,
        }


def _exit_code(issues: Iterable[Issue]) -> int:
    issues = list(issues)
    if not issues:
        return EXIT_OK
    if any(i.label in CONFIG_LABELS for i in issues):
        return EXIT_CONFIG
    return EXIT_REJECTED


def _result(issues: list[Issue], meta: dict[str, Any] | None = None,
            computed: str | None = None, eff: str | None = None) -> CheckResult:
    code = _exit_code(issues)
    return CheckResult(ok=code == EXIT_OK, exit_code=code,
                       issues=tuple(issues), meta=meta,
                       tier_computed=computed, tier_effective=eff)


# --------------------------------------------------------------------------- #
# card map
# --------------------------------------------------------------------------- #
def check_card_map(card_map: Mapping[str, Any], *, design_id: str,
                   version: str) -> list[Issue]:
    """校验 card map：字段、依赖无环、伞包覆盖、AC/section 非空（E052/E055）。"""
    issues: list[Issue] = []
    if card_map.get("schema") != "orchd.card-map/1":
        issues.append(Issue("design_card_map_invalid", "card_map.schema",
                            "schema 必须是 orchd.card-map/1"))
    if card_map.get("design_id") != design_id:
        issues.append(Issue("design_card_map_invalid", "card_map.design_id",
                            f"design_id 与文档不一致：{card_map.get('design_id')} != {design_id}"))
    if card_map.get("version") != version:
        issues.append(Issue("design_card_map_invalid", "card_map.version",
                            f"version 与 meta 不一致：{card_map.get('version')} != {version}"))
    cards = card_map.get("cards")
    if not isinstance(cards, list) or not cards:
        issues.append(Issue("design_card_map_invalid", "card_map.cards",
                            "cards 必须是非空数组"))
        return issues

    ids: list[str] = []
    umbrella_ids: list[str] = []
    for idx, card in enumerate(cards):
        where = f"card_map.cards[{idx}]"
        if not isinstance(card, dict):
            issues.append(Issue("design_card_map_invalid", where, "卡必须是对象"))
            continue
        cid = card.get("id")
        if not isinstance(cid, str) or not cid:
            issues.append(Issue("design_card_map_invalid", f"{where}.id", "缺少唯一 id"))
            continue
        ids.append(cid)
        for key in ("module", "acceptance_criteria", "sections"):
            value = card.get(key)
            if not value:
                issues.append(Issue("design_card_map_invalid", f"{where}.{key}",
                                    f"{key} 不能为空（每卡至少 1 条）"))
        if card.get("umbrella") is True:
            umbrella_ids.append(cid)

    dup = {x for x in ids if ids.count(x) > 1}
    for cid in sorted(dup):
        issues.append(Issue("design_card_map_invalid", "card_map.cards", f"卡 id 重复：{cid}"))

    # 依赖只能引用卡 map 内或已存在任务；环检测（Kahn）。
    known = set(ids)
    graph: dict[str, list[str]] = {}
    for card in cards:
        if not isinstance(card, dict) or card.get("id") not in known:
            continue
        deps = [d for d in (card.get("depends_on") or []) if isinstance(d, str)]
        graph[card["id"]] = deps
        for dep in deps:
            if dep not in known:
                # 已存在的任务不在本文件可见范围内，视为外部依赖放行。
                continue
    cycle = _find_cycle(graph)
    if cycle:
        issues.append(Issue("design_card_map_invalid", "card_map.cards",
                            "依赖存在环：" + " → ".join(cycle)))

    if len(umbrella_ids) > 1:
        issues.append(Issue("design_umbrella_gap", "card_map.cards",
                            f"umbrella=true 的卡至多一张，实际 {len(umbrella_ids)} 张"))
    elif umbrella_ids:
        umbrella = umbrella_ids[0]
        covered = set(graph.get(umbrella, []))
        missing = sorted(set(ids) - covered - {umbrella})
        if missing:
            issues.append(Issue("design_umbrella_gap", f"card_map.cards[{umbrella}].depends_on",
                                "伞包未覆盖全部卡：" + ", ".join(missing)))
    declared_umbrella = card_map.get("umbrella")
    if declared_umbrella and umbrella_ids and declared_umbrella != umbrella_ids[0]:
        issues.append(Issue("design_umbrella_gap", "card_map.umbrella",
                            f"顶层 umbrella 与卡内 umbrella 不一致：{declared_umbrella} "
                            f"!= {umbrella_ids[0]}"))
    return issues


def _find_cycle(graph: Mapping[str, list[str]]) -> list[str]:
    """返回一个环路径（无环返回空列表）。"""
    state: dict[str, int] = {}          # 0=未访问 1=在栈 2=完成
    stack: list[str] = []

    def visit(node: str) -> list[str]:
        state[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            if nxt not in graph:
                continue
            if state.get(nxt, 0) == 0:
                found = visit(nxt)
                if found:
                    return found
            elif state.get(nxt) == 1:
                idx = stack.index(nxt)
                return stack[idx:] + [nxt]
        stack.pop()
        state[node] = 2
        return []

    for node in graph:
        if state.get(node, 0) == 0:
            found = visit(node)
            if found:
                return found
    return []


# --------------------------------------------------------------------------- #
# 文档
# --------------------------------------------------------------------------- #
def check_document(
    text: str,
    *,
    design_id: str | None = None,
    policy: DesignPolicy | None = None,
    require_card_map: bool = False,
    risk_flags: Iterable[str] = (),
    files_to_edit: Iterable[str] = (),
    declared_tier: str | None = None,
    exception: dict[str, Any] | None = None,
    allow_adopted_exemption: bool = True,
    require_decision_sections: bool | None = None,
) -> CheckResult:
    """校验一份设计文档：meta、哈希、section/decision、card map、tier。

    ``allow_adopted_exemption=False`` 时不放宽 adopted 文档的结构性要求——供
    ``design check --strict`` 这类显式「要完整结构」的入口使用；done 门禁与默认
    检查保留豁免（§12.3 adopt 的正文按原样冻结）。

    ``require_decision_sections`` 缺省与 ``allow_adopted_exemption`` 反向联动（=``--strict``
    打开，显式传值可覆盖）；判据只对新文档与 revise 回 draft 生效，approved/adopted 豁免。
    """
    issues: list[Issue] = []
    meta: dict[str, Any] | None = None

    try:
        meta = design_meta.parse_meta(text)
    except design_meta.DesignFormatError as exc:
        issues.append(Issue(exc.label, exc.path, exc.message))
        return _result(issues)

    for problem in design_meta.validate_meta(meta, expected_design_id=design_id):
        label = "design_path_invalid" if "design_id 与文件名不一致" in problem \
            else "design_meta_invalid"
        issues.append(Issue(label, "meta", problem))

    try:
        declared_hash = meta.get("content_hash")
        actual_hash = design_meta.content_hash(text)
        if declared_hash != actual_hash:
            issues.append(Issue("design_hash_mismatch", "meta.content_hash",
                                f"正文哈希不一致：声明 {declared_hash}，实际 {actual_hash}"))
    except design_meta.DesignFormatError as exc:
        issues.append(Issue(exc.label, exc.path, exc.message))

    # §12.3 存量文档 adopt：正文按原样保留（不补 ``design:section`` 标记、不补
    # card map），「正文未改」是 adopt 的验收依据。此时结构性脚手架要求不适用，
    # 否则 adopt 卡在 done 门禁必然 E047/E051 双红——门禁与 adopt 流程自相矛盾。
    adopted = allow_adopted_exemption and meta.get("adopted") is True

    sections = design_meta.parse_sections(text)
    if not sections and not adopted:
        issues.append(Issue("design_ref_invalid", "sections",
                            "正文没有任何 section 标记"))
    # grandfather：approved / adopted 存量一律不看这条（--strict 关掉 adopted 豁免也不看）。
    require = (not allow_adopted_exemption if require_decision_sections is None
               else require_decision_sections)
    if require and meta.get("adopted") is not True and meta.get("status") != "approved":
        missing = [sid for sid in _REQUIRED_DECISION_SECTIONS if sid not in sections]
        if missing:
            issues.append(Issue("design_note_missing", "sections",
                                f"缺少必填决策段：{'、'.join(missing)}"
                                "（section id 固定为 alternatives / rollback）"))

    try:
        card_map = design_meta.parse_card_map(text)
    except design_meta.DesignFormatError as exc:
        issues.append(Issue(exc.label, exc.path, exc.message))
        card_map = None
    if card_map is None:
        if require_card_map and not adopted:
            issues.append(Issue("design_card_map_invalid", "card_map",
                                "设计要求声明 card map，但文档缺少 CARD MAP 块"))
    else:
        issues.extend(check_card_map(card_map, design_id=str(meta.get("design_id") or ""),
                                     version=str(meta.get("version") or "")))

    computed = compute_tier(files_to_edit, risk_flags, policy)
    declared = declared_tier or meta.get("tier")
    eff = effective_tier(computed, declared if isinstance(declared, str) else None,
                         exception)
    if isinstance(declared, str) and declared in TIER_ORDER and \
            TIER_ORDER[declared] < TIER_ORDER[computed] and \
            not is_valid_exception(exception, computed):
        issues.append(Issue("design_tier_downgrade_requires_exception", "meta.tier",
                            f"声明 {declared} 低于 computed {computed}，且无有效 exception"))

    return _result(issues, meta=meta, computed=computed, eff=eff)


def _check_ref_ids(ref: Mapping[str, Any], sections: Iterable[str],
                   decisions: Iterable[str], where: str,
                   issues: list[Issue]) -> None:
    """ref 的 sections / decisions 必填且逐个存在：register 与 claim 共用一个口径。"""
    wanted = ref.get("sections")
    if not isinstance(wanted, list) or not wanted:
        issues.append(Issue("design_ref_invalid", f"{where}.sections",
                            "sections 至少要有一个 section id"))
    else:
        for sid in wanted:
            if sid not in sections:
                issues.append(Issue("design_ref_invalid", f"{where}.sections",
                                    f"section 不存在：{sid}"))
    for did in ref.get("decisions") or []:
        if did not in decisions:
            issues.append(Issue("design_ref_invalid", f"{where}.decisions",
                                f"decision 不存在：{did}"))


def _note_issue(tier: str) -> Issue:
    """无 refs 的卡缺 note（L1 是 note 或 exception，L2/L3 是四段 note）：同口径。"""
    if tier == "L1":
        return Issue("design_note_missing", "design_note",
                     "L1 实现卡缺少 design_note 四段或 design_exception（未绑定设计卡时）")
    return Issue("design_note_missing", "design_note",
                 f"{tier} 实现卡无 design_refs：需 design_note 四段"
                 "（或 design link 绑定设计文档）")


def check_design_refs(
    refs: Iterable[Mapping[str, Any]],
    documents: Mapping[str, str],
    *,
    require_version: bool = False,
    terminal: bool = False,
) -> list[Issue]:
    """校验实现卡的 ``design_refs`` 能否落到真实文档（E043/E046/E047）。

    Args:
        refs: ``design_refs`` 条目列表。
        documents: ``design_id → 文档全文``；缺失的 design_id 视为卡片不存在。
        require_version: claim/done 阶段为真（version/content_hash 强制）。
        terminal: 该卡已处于终态（completed/cancelled，task-design-ref-audit-
            scope）。终态卡的 version/content_hash **不一致**只作审计信息
            （``design_ref_stale_audit``），不再是阻断项；缺字段/引错 section/
            decision/设计未批准等真实缺陷仍按原标签报出。
    """
    issues: list[Issue] = []
    refs = list(refs)
    if not refs:
        issues.append(Issue("design_card_missing", "design_refs",
                            "实现卡缺少 design_refs（L2/L3 必填）"))
        return issues

    stale_label = "design_ref_stale_audit" if terminal else "design_hash_mismatch"

    for idx, ref in enumerate(refs):
        where = f"design_refs[{idx}]"
        if not isinstance(ref, Mapping):
            issues.append(Issue("design_ref_invalid", where, "引用条目必须是对象"))
            continue
        design_id = ref.get("design_id")
        if not isinstance(design_id, str) or not design_id:
            issues.append(Issue("design_ref_invalid", f"{where}.design_id",
                                "design_id 不能为空"))
            continue
        text = documents.get(design_id)
        if text is None:
            issues.append(Issue("design_card_missing", f"{where}.design_id",
                                f"设计卡不存在：{design_id}"))
            continue
        try:
            sections = set(design_meta.parse_sections(text))
            decisions = set(design_meta.parse_decisions(text))
            doc_meta = design_meta.parse_meta(text)
            doc_hash = design_meta.content_hash(text)
        except design_meta.DesignFormatError as exc:
            issues.append(Issue(exc.label, where, exc.message))
            continue

        _check_ref_ids(ref, sections, decisions, where, issues)

        if require_version:
            if not ref.get("version"):
                issues.append(Issue("design_ref_invalid", f"{where}.version",
                                    "claim 阶段 version 必填"))
            elif ref.get("version") != doc_meta.get("version"):
                issues.append(Issue(stale_label, f"{where}.version",
                                    f"version 不一致：{ref.get('version')} != "
                                    f"{doc_meta.get('version')}"))
            if not ref.get("content_hash"):
                issues.append(Issue("design_ref_invalid", f"{where}.content_hash",
                                    "claim 阶段 content_hash 必填"))
            elif ref.get("content_hash") != doc_hash:
                issues.append(Issue(stale_label, f"{where}.content_hash",
                                    "正文哈希与引用不一致（stale）：先 design revise → "
                                    "check → approve → sync"))

        if doc_meta.get("status") != "approved":
            issues.append(Issue("design_not_approved", f"{where}.design_id",
                                f"设计文档未批准（status={doc_meta.get('status')}）"))
    return issues


def combine(*results: CheckResult) -> CheckResult:
    """合并多个校验结果为单一结果（退出码取最严重者）。"""
    issues: list[Issue] = []
    meta: dict[str, Any] | None = None
    computed = eff = None
    for res in results:
        issues.extend(res.issues)
        meta = meta or res.meta
        computed = computed or res.tier_computed
        eff = eff or res.tier_effective
    code = max((r.exit_code for r in results), default=EXIT_OK)
    if code == EXIT_OK and issues:
        code = _exit_code(issues)
    return CheckResult(ok=code == EXIT_OK, exit_code=code, issues=tuple(issues),
                       meta=meta, tier_computed=computed, tier_effective=eff)


# --------------------------------------------------------------------------- #
# 五处门禁（design §8）：register / claim / review / done / release
# --------------------------------------------------------------------------- #
def gate_level(policy: DesignPolicy, name: str) -> str:
    """门禁档位：全局 ``enforce=off`` 优先（立即降级），否则 ``gates.<name>``
    优先，回落到全局 ``enforce``（off/warn/hard）。"""
    if policy.enforce == "off":
        return "off"
    gates = policy.raw.get("gates")
    level = gates.get(name) if isinstance(gates, Mapping) else None
    return str(level or policy.enforce)


def binding_active(tasks: Sequence[Mapping[str, Any]]) -> bool:
    """设计绑定是否已在本 master 生效（存在 ``kind=design`` 卡即生效）。

    灰度口径（design §12.4）：未注册任何设计卡时门禁整体跳过，避免存量仓库
    被「尚未回填」的历史锁死；一旦设计卡入册，register/claim/done/release
    按 §8 硬阻断。卡自身已带设计字段时不受该开关影响（claim 侧仍逐条校验）。
    """
    return any(t.get("kind") == "design" for t in tasks)


def effective_tier_of(
    task: Mapping[str, Any],
    policy: DesignPolicy | None = None,
) -> str:
    """任务的有效分级：声明字段优先，缺失时按策略现算 computed。"""
    declared_effective = task.get("design_tier_effective")
    if declared_effective in TIER_ORDER:
        return str(declared_effective)
    computed = task.get("design_tier_computed")
    if computed not in TIER_ORDER:
        computed = compute_tier(
            task.get("files_to_edit") or [], task.get("risk_flags") or (), policy)
    return effective_tier(
        str(computed), task.get("design_tier"), task.get("design_exception"))


def resolve_document_path(
    project_root: Any,
    design_id: str,
    policy: DesignPolicy,
) -> "Path":
    """设计文档路径：``design_dir`` 优先，缺失时回退 ``legacy_roots``（§12.3）。

    ``shared-surfaces`` 这类 living baseline 文档按设计保留在 ``docs/``（legacy
    root），迁移期不搬移；claim/done 门禁与 reconcile 共用本解析，保证 legacy
    文档与 ``design_dir`` 文档同一口径（``design_documents`` 亦复用）。
    """
    from pathlib import Path

    root = Path(project_root)
    primary = root / policy.doc_path(design_id)
    if primary.is_file():
        return primary
    for legacy in policy.legacy_roots:
        candidate = root / legacy / policy.naming.format(design_id=design_id)
        if candidate.is_file():
            return candidate
    return primary


def design_documents(
    project_root: Any,
    tasks: Sequence[Mapping[str, Any]],
    policy: DesignPolicy,
) -> dict[str, str]:
    """读取 master 内全部设计文档全文（缺失/不可读的不入表）。

    设计卡 ``kind=design`` 与实现卡 ``design_refs`` 两路取 id：迁移期设计卡尚未
    回填 ``kind`` 时，实现卡的 refs 仍能定位文档，避免门禁因元数据欠账误报
    ``design_doc_missing``。
    """
    from pathlib import Path

    design_ids: list[str] = []
    for task in tasks:
        design_id = task.get("design_id")
        if task.get("kind") == "design" and isinstance(design_id, str) and design_id:
            design_ids.append(design_id)
        for ref in task.get("design_refs") or []:
            if isinstance(ref, Mapping):
                ref_id = ref.get("design_id")
                if isinstance(ref_id, str) and ref_id:
                    design_ids.append(ref_id)
    documents: dict[str, str] = {}
    for design_id in design_ids:
        path = resolve_document_path(project_root, design_id, policy)
        try:
            documents[design_id] = path.read_text(encoding="utf-8")
        except OSError:
            continue
    return documents


#: 「活跃卡」口径（design §12.1）：注册未收口的状态集合。
ACTIVE_STATUSES = ("pending", "claimed", "in_review")


def expected_design_id_for(source: Any) -> str:
    """缺设计源的卡应落盘的设计 id：``<source 尾段>-design``（§12.2 分组口径）。"""
    tail = str(source or "").rsplit(":", 1)[-1].strip()
    return f"{tail or 'unknown'}-design"


def migration_audit(
    project_root: Any,
    tasks: Sequence[Mapping[str, Any]],
    statuses: Mapping[str, str],
    policy: DesignPolicy,
) -> dict[str, Any]:
    """迁移期绑定覆盖清单（design §12.1/§12.4 S4，只读审计面）。

    - ``bound``：活跃 L2/L3 实现卡，``design_refs`` 可解析到已登记文档的 section；
    - ``unbound``：活跃 L2/L3 实现卡缺有效 refs，附 ``source`` 与 ``blocked_by``
      归属（同 ``source`` 的活跃伞包卡；无伞包时回落待落盘的设计 id）；
    - ``audit_only``：``completed`` 卡只审计不回填（§12.1），按带设计字段的
      卡单列，避免把全量终态卡塞进 status 输出。

    本清单**不参与门禁**：S4 灰度期间门禁档位仍由 :func:`gate_level` 决定，
    清单只用于迁移完成度取证与 S5 升档判据（``migration.restore_hard_when``）。
    """
    documents = design_documents(project_root, tasks, policy)
    active_umbrellas: dict[str, list[str]] = {}
    for task in tasks:
        task_id = str(task.get("id") or "")
        if statuses.get(task_id, "pending") not in ACTIVE_STATUSES:
            continue
        if task_id.endswith("-umbrella"):
            active_umbrellas.setdefault(str(task.get("source") or ""), []).append(task_id)

    bound: list[dict[str, Any]] = []
    unbound: list[dict[str, Any]] = []
    completed = 0
    completed_with_fields: list[str] = []
    design_field_names = ("design_refs", "design_note", "design_tier_computed",
                          "design_tier_effective", "design_exception")
    for task in tasks:
        task_id = str(task.get("id") or "")
        status = statuses.get(task_id, "pending")
        if status == "completed":
            completed += 1
            if any(task.get(name) for name in design_field_names):
                completed_with_fields.append(task_id)
            continue
        if status not in ACTIVE_STATUSES or task.get("kind") == "design":
            continue
        tier = effective_tier_of(task, policy)
        if tier not in ("L2", "L3"):
            continue
        entry: dict[str, Any] = {
            "task_id": task_id,
            "tier": tier,
            "source": task.get("source"),
        }
        issues = check_design_refs(task.get("design_refs") or (), documents)
        if not issues:
            bound.append(entry)
            continue
        source = str(task.get("source") or "")
        entry["blocked_by"] = sorted(active_umbrellas.get(source) or [
            f"design/{expected_design_id_for(source)}.md"])
        entry["issues"] = sorted({issue.label for issue in issues})
        unbound.append(entry)
    return {
        "schema": "orchd.design-migration-audit/1",
        "stage": "S4",
        "claim_gate": gate_level(policy, "claim"),
        "bound": bound,
        "unbound": unbound,
        "audit_only": {
            "count": completed,
            "with_design_fields": sorted(completed_with_fields),
        },
        "counts": {
            "bound": len(bound),
            "unbound": len(unbound),
            "audit_only": completed,
        },
    }


def gate_register(
    tasks: Sequence[Mapping[str, Any]],
    policy: DesignPolicy | None = None,
    *,
    scope_ids: Iterable[str] | None = None,
) -> list[Issue]:
    """注册期：L2/L3 必须有 ``design_refs``，L1 必须有 ``design_note``（§8.1）。

    ``design_refs`` 指向的设计卡必须已存在或同批注册（此处以 master 的
    ``kind=design`` 卡为同批视图）。

    灰度（design §12.4）：只对**已声明设计绑定面**的卡强制（带 ``design_refs`` /
    ``design_note`` / 任一 ``design_tier*`` 字段）——迁移期未回填的存量卡走
    grandfather，否则一次 validate 会把全仓历史卡判红；claim 侧仍按单卡的真实
    分级强制（claim 一次只看一张卡，不波及存量）。

    ``scope_ids`` 为 None 时校验全仓（``validate`` 质量视图）；注册硬门传
    本次新增/修订卡 id 集，只对这批卡阻断（见
    :func:`orchd.split.amend_persist._design_register_gate_blocking`）。
    """
    if not binding_active(tasks):
        return []
    scope = None if scope_ids is None else {str(tid) for tid in scope_ids}
    binding_fields = ("design_refs", "design_note", "design_tier",
                      "design_tier_computed", "design_tier_effective")
    design_ids = {
        str(t.get("design_id")) for t in tasks
        if t.get("kind") == "design" and t.get("design_id")
    }
    issues: list[Issue] = []
    for task in tasks:
        if task.get("kind") == "design":
            continue
        in_scope = scope is not None and str(task.get("id")) in scope
        if scope is not None and not in_scope:
            continue
        # 全仓视图（scope=None）保留 grandfather 告警口径：零设计字段的存量卡跳过；
        # 本批 scope 内（new/updated）的卡按生效分级一律校验——不得因「未声明设计
        # 字段」跳过，否则 computed=L3 的新卡可静默绕过 E044。
        if not in_scope and not any(task.get(field) for field in binding_fields):
            continue
        tier = effective_tier_of(task, policy)
        refs = [r for r in (task.get("design_refs") or [])]
        if tier in ("L2", "L3"):
            # 载体只看有没有 refs：无 refs 用四段 note 放行，有 refs 才校验文档落地。
            if not refs and not task.get("design_note"):
                issues.append(_note_issue(tier))
            for idx, ref in enumerate(refs):
                design_id = ref.get("design_id") if isinstance(ref, Mapping) else None
                if design_id not in design_ids:
                    issues.append(Issue(
                        "design_card_missing", f"design_refs[{idx}].design_id",
                        f"设计卡不存在或未同批注册：{design_id}"))
        # L1 的 note 是「未绑定设计卡」时的轻量替代；带 design_refs 的卡已绑定
        # 设计（含 exception 降到 L1 的情形，如 design exception L2→L1），不再强制
        # note，否则降级通道会被自身门禁锁死。降档证据同样可由 design_exception
        # 单值承载（design §11.3 / D8），二者有一即可。
        elif (tier == "L1" and not refs and not task.get("design_note")
              and not task.get("design_exception")):
            issues.append(_note_issue(tier))
    return issues


def gate_claim(
    task: Mapping[str, Any],
    tasks: Sequence[Mapping[str, Any]],
    documents: Mapping[str, str],
    *,
    reviewed_designs: Iterable[str] = (),
    policy: DesignPolicy | None = None,
) -> list[Issue]:
    """claim 期：设计卡存在且 approved、哈希一致、引用有效、分级一致（§8.2）。"""
    if task.get("kind") == "design":
        return []
    refs = [r for r in (task.get("design_refs") or [])]
    if not (binding_active(tasks) or refs or task.get("design_note")
            or task.get("design_tier_effective")):
        return []
    issues: list[Issue] = []
    tier = effective_tier_of(task, policy)
    if tier in ("L2", "L3") and not refs and not task.get("design_note"):
        # claim 期与 register 期同口径：无 refs 用 note 放行，不逼作者申请降级例外。
        issues.append(_note_issue(tier))
    if (tier == "L1" and not refs and not task.get("design_note")
            and not task.get("design_exception")):
        issues.append(_note_issue(tier))
    computed = task.get("design_tier_computed")
    if computed in TIER_ORDER:
        expected = effective_tier(
            str(computed), task.get("design_tier"), task.get("design_exception"))
        declared = task.get("design_tier_effective")
        if declared not in (None, expected):
            issues.append(Issue(
                "design_tier_downgrade_requires_exception", "design_tier_effective",
                f"有效分级与声明不一致：{declared} != {expected}"))
        elif declared is None and tier != expected:
            issues.append(Issue(
                "design_tier_downgrade_requires_exception", "design_tier_effective",
                f"有效分级与策略计算不一致：{tier} != {expected}"))
    reviewed = set(reviewed_designs)
    for idx, ref in enumerate(refs):
        where = f"design_refs[{idx}]"
        if not isinstance(ref, Mapping):
            issues.append(Issue("design_ref_invalid", where, "引用条目必须是对象"))
            continue
        design_id = ref.get("design_id")
        if not isinstance(design_id, str) or not design_id:
            issues.append(Issue("design_ref_invalid", f"{where}.design_id",
                                "design_id 不能为空"))
            continue
        text = documents.get(design_id)
        if text is None:
            issues.append(Issue(
                "design_doc_missing", f"{where}.design_id",
                f"设计文档不存在或未提交：{design_id}"))
            continue
        try:
            doc_meta = design_meta.parse_meta(text)
            doc_hash = design_meta.content_hash(text)
            sections = set(design_meta.parse_sections(text))
            decisions = set(design_meta.parse_decisions(text))
        except design_meta.DesignFormatError as exc:
            issues.append(Issue("design_ref_invalid", where, exc.message))
            continue
        if doc_meta.get("status") != "approved":
            issues.append(Issue(
                "design_not_approved", f"{where}.design_id",
                f"设计文档未批准（status={doc_meta.get('status')}）"))
        if ref.get("content_hash") != doc_hash:
            issues.append(Issue(
                "design_hash_mismatch", f"{where}.content_hash",
                "正文哈希与引用不一致（stale）：先 design revise → check → "
                "approve → sync"))
        if ref.get("version") and ref.get("version") != doc_meta.get("version"):
            issues.append(Issue(
                "design_hash_mismatch", f"{where}.version",
                f"version 不一致：{ref.get('version')} != "
                f"{doc_meta.get('version')}"))
        _check_ref_ids(ref, set(sections), set(decisions), where, issues)
        if tier == "L3" and design_id not in reviewed:
            issues.append(Issue(
                "design_review_required", f"{where}.design_id",
                f"L3 卡引用的设计 {design_id} 缺独立设计审查记录"))
    return issues


def gate_done(
    task: Mapping[str, Any],
    documents: Mapping[str, str],
) -> list[Issue]:
    """done 期：``design_refs`` 哈希必须未变，否则要求 ``design sync``（§8.4）。"""
    refs = [r for r in (task.get("design_refs") or [])]
    issues: list[Issue] = []
    for idx, ref in enumerate(refs):
        where = f"design_refs[{idx}]"
        if not isinstance(ref, Mapping):
            continue
        design_id = ref.get("design_id")
        text = documents.get(design_id) if isinstance(design_id, str) else None
        if text is None:
            issues.append(Issue("design_doc_missing", f"{where}.design_id",
                                f"设计文档不存在或未提交：{design_id}"))
            continue
        try:
            actual = design_meta.content_hash(text)
        except design_meta.DesignFormatError as exc:
            issues.append(Issue("design_ref_invalid", where, exc.message))
            continue
        if ref.get("content_hash") != actual:
            issues.append(Issue(
                "design_hash_mismatch", f"{where}.content_hash",
                "正文哈希与引用不一致（stale）：先 design revise → design check → "
                "design sync 再重跑 done"))
    return issues


def gate_release(
    tasks: Sequence[Mapping[str, Any]],
    documents: Mapping[str, str],
    policy: DesignPolicy | None = None,
) -> list[Issue]:
    """发布前扫描：active L2/L3 必须有 approved 设计、无 stale/例外/superseded（§8.5）。"""
    if not binding_active(tasks):
        return []
    issues: list[Issue] = []
    for task in tasks:
        if task.get("kind") == "design":
            continue
        if task.get("status") in ("completed", "cancelled"):
            continue
        tier = effective_tier_of(task, policy)
        if tier not in ("L2", "L3"):
            continue
        task_id = task.get("id")
        refs = [r for r in (task.get("design_refs") or [])]
        if not refs:
            issues.append(Issue("design_card_missing", f"{task_id}.design_refs",
                                f"{task_id} 为 {tier}，缺 design_refs"))
        if task.get("design_exception"):
            issues.append(Issue(
                "design_tier_downgrade_requires_exception",
                f"{task_id}.design_exception",
                f"{task_id} 存在未关闭的 design_exception，发布前必须清零或由"
                "非作者 owner 复核"))
        for idx, ref in enumerate(refs):
            where = f"{task_id}.design_refs[{idx}]"
            design_id = ref.get("design_id") if isinstance(ref, Mapping) else None
            text = documents.get(design_id) if isinstance(design_id, str) else None
            if text is None:
                issues.append(Issue("design_doc_missing", where,
                                    f"设计文档不存在或未提交：{design_id}"))
                continue
            try:
                doc_meta = design_meta.parse_meta(text)
                actual = design_meta.content_hash(text)
            except design_meta.DesignFormatError as exc:
                issues.append(Issue("design_ref_invalid", where, exc.message))
                continue
            if doc_meta.get("status") == "superseded":
                issues.append(Issue(
                    "design_ref_invalid", where,
                    f"设计 {design_id} 已 superseded 但仍被引用"))
            elif doc_meta.get("status") != "approved":
                issues.append(Issue(
                    "design_not_approved", where,
                    f"设计文档未批准（status={doc_meta.get('status')}）"))
            if ref.get("content_hash") != actual:
                issues.append(Issue(
                    "design_hash_mismatch", where,
                    f"{design_id} 正文已变更（stale）：先 design sync"))
    return issues


_NEGATION_TOKENS = re.compile(r"未|不|待|TODO|TBD|非")
_SEGMENT_SPLIT = re.compile(r"[、,，;；。\n]")


def _decision_recorded(decision: str, comments: str) -> bool:
    """decision 是否被逐条记录：词边界精确匹配 + 邻近窗口否定/占位判定（§8.3）。

    ``D1`` 不得命中 ``D10``；``未核对 D1`` / ``D1 未核对`` / ``TODO D1`` 不算记录；
    并列语境（``已核对 D1、D2 未核对``）按分隔符取邻近段，只让 D2 判 False。
    """
    token = re.escape(decision)
    for match in re.finditer(rf"(?<![A-Za-z0-9]){token}(?![0-9])", comments):
        before = comments[max(0, match.start() - 20):match.start()]
        after = comments[match.end():match.end() + 20]
        prefix = _SEGMENT_SPLIT.split(before)[-1]
        suffix = _SEGMENT_SPLIT.split(after)[0]
        if _NEGATION_TOKENS.search(prefix) or _NEGATION_TOKENS.search(suffix):
            continue
        return True
    return False


def review_checklist(
    task: Mapping[str, Any],
    comments: str | None = None,
) -> list[dict[str, Any]]:
    """实现卡 review checklist：按 ``design_refs.decisions`` 逐条生成（§8.3）。

    ``recorded`` 表示 reviewer 的 ``comments`` 里已出现该 decision id（逐条记录）。
    """
    recorded_text = str(comments or "")
    items: list[dict[str, Any]] = []
    for ref in task.get("design_refs") or []:
        if not isinstance(ref, Mapping):
            continue
        design_id = ref.get("design_id")
        for decision in ref.get("decisions") or []:
            if not isinstance(decision, str):
                continue
            items.append({
                "design_id": design_id,
                "decision": decision,
                "recorded": _decision_recorded(decision, recorded_text),
            })
    return items


def raise_gate_issues(issues: Iterable[Issue], *, include_config: bool = False) -> None:
    """把首条通道 A 门禁问题转成 ``OrchdError`` 抛出（§8.7 结构化拒绝）。

    默认只抛通道 A 标签；``include_config=True`` 时把配置类（E057/E058）也
    按通道 A 抛出——仅供 done 的设计卡自检使用（§8.4「design check 归零」，
    meta 非法/路径非法不得静默放行）。E056 仍只走宿主/注册期结构校验。
    """
    for issue in issues:
        if issue.label in GATE_LABELS or (
            include_config and issue.label in CONFIG_LABELS
        ):
            raise _gate_error(issue)


def _gate_error(issue: Issue) -> OrchdError:
    """构造通道 A 门禁异常（字面量构造位点，guide 通道核对据此实测）。"""
    details = [{
        "label": issue.label,
        "path": issue.path,
        "message": issue.message,
    }]
    label, message = issue.label, issue.message
    if label == "design_card_missing":
        return OrchdError(ErrorCode.E044, message, details)
    if label == "design_doc_missing":
        return OrchdError(ErrorCode.E045, message, details)
    if label == "design_not_approved":
        return OrchdError(ErrorCode.E046, message, details)
    if label == "design_hash_mismatch":
        return OrchdError(ErrorCode.E047, message, details)
    if label == "design_ref_invalid":
        return OrchdError(ErrorCode.E048, message, details)
    if label == "design_tier_downgrade_requires_exception":
        return OrchdError(ErrorCode.E049, message, details)
    if label == "design_review_required":
        return OrchdError(ErrorCode.E050, message, details)
    if label == "design_self_approval_forbidden":
        return OrchdError(ErrorCode.E051, message, details)
    if label == "design_card_map_invalid":
        return OrchdError(ErrorCode.E052, message, details)
    if label == "design_reconcile_hard_conflict":
        return OrchdError(ErrorCode.E053, message, details)
    if label == "design_reconcile_soft_conflict":
        return OrchdError(ErrorCode.E054, message, details)
    if label == "design_umbrella_gap":
        return OrchdError(ErrorCode.E055, message, details)
    if label == "design_meta_invalid":
        # 通道 A/B 双面：注册期/design check 走 B（exit 2）；设计卡 done 自检
        # 经 raise_gate_issues(include_config=True) 走 A。
        return OrchdError(ErrorCode.E057, message, details)
    if label == "design_path_invalid":
        return OrchdError(ErrorCode.E058, message, details)
    if label == "design_note_missing":
        return OrchdError(ErrorCode.E059, message, details)
    raise ValueError(f"非通道 A 的设计标签：{label}")


__all__ = [
    "CONFIG_LABELS",
    "CheckResult",
    "DESIGN_ERROR_CODES",
    "EXIT_CONFIG",
    "EXIT_OK",
    "EXIT_REJECTED",
    "GATE_LABELS",
    "Issue",
    "binding_active",
    "check_card_map",
    "check_design_refs",
    "check_document",
    "combine",
    "design_documents",
    "effective_tier_of",
    "gate_claim",
    "gate_done",
    "gate_level",
    "gate_register",
    "gate_release",
    "raise_gate_issues",
    "review_checklist",
]
