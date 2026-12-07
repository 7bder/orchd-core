"""设计卡 → 实现卡提案（design §9.1/§9.3，D3/D4）。

提案是**临时文件**：默认落 ``.orchd-runtime/design-proposals/<design_id>-<hash>.json``，
不写 master、不进 git（§9.3）。卡实体由 :mod:`orchd.design.reconcile` 比对后经
amend 注册通道落盘（§9.4）。

本模块只做「文档 → 提案」的纯变换：解析设计正文的 meta 与 card map，按 §5.2
``design_refs`` 结构补齐引用、按 §10 算出 tier 底档、按依赖拓扑给出注册序；
不做 reconciliation，也不读写 master。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from orchd.design import check as design_check
from orchd.design import meta as design_meta
from orchd.design import policy as design_policy
from orchd.spec.engine_fields import ENGINE_OWNED_REJECT
from orchd.design.service import DesignWriteError

PROPOSAL_SCHEMA = "orchd.design-proposal/1"
PROPOSAL_DIR_REL = Path(".orchd-runtime") / "design-proposals"
APPLIED_DIRNAME = "applied"

#: master 任务卡可注册字段（schema ``tasks[].properties`` 的镜像）。
#: card map 的 ``serial_group`` / ``umbrella`` / ``shared_writes`` 是拆解视图字段，
#: 只留在提案里供人工审阅，注册前由 :func:`executable_card` 剥离。
MASTER_TASK_FIELDS: frozenset[str] = frozenset({
    "id", "name", "brief", "module", "kind", "depends_on", "files_to_edit",
    "exempt_files", "files_to_read", "acceptance_criteria", "verify_command",
    "verify_timeout_seconds", "estimated_hours", "difficulty", "importance",
    "requires", "reviewers", "risk_flags", "source", "surface_refresh",
    "additional_sources", "design_id", "design_refs", "design_note",
    "design_tier", "design_tier_computed", "design_tier_effective",
    "design_exception", "require_independent_review", "max_attempts",
    "backport", "phase", "deliverables",
})

_PROPOSAL_ONLY_FIELDS = ("serial_group", "umbrella", "shared_writes")


def file_hash(path: str | Path) -> str:
    """文件字节哈希（提案过期检测的 content_hash 侧）。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def proposal_hash(proposal: Mapping[str, Any]) -> str:
    """提案内容哈希（幂等与文件名口径，忽略生成时间）。"""
    payload = {key: value for key, value in proposal.items()
               if key != "generated_at"}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def default_proposal_path(project_root: str | Path, proposal: Mapping[str, Any]) -> Path:
    """默认提案路径：``.orchd-runtime/design-proposals/<design_id>-<hash>.json``。"""
    design_id = str(proposal.get("design_id") or "design")
    return Path(project_root) / PROPOSAL_DIR_REL / f"{design_id}-{proposal_hash(proposal)}.json"


def build_proposal(
    *,
    design_id: str,
    text: str,
    source: str | None = None,
    master_head: str | None = None,
    master_hash: str | None = None,
    policy: design_policy.DesignPolicy | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """由设计正文 + 设计卡来源生成实现卡提案（不写盘）。

    Raises:
        design_meta.DesignFormatError: meta / card map 结构不合法（通道 B）。
        OrchdError: card map 违反 §5.6 约束（E052/E055，通道 A）。
    """
    meta = design_meta.parse_meta(text)
    card_map = design_meta.parse_card_map(text)
    if card_map is None:
        design_check.raise_gate_issues([
            design_check.Issue("design_card_map_invalid", "card_map",
                               "文档缺少 CARD MAP 块（design §5.6/§9.1）"),
        ])
        raise AssertionError("unreachable")  # raise_gate_issues 恒抛
    version = str(meta.get("version") or "")
    design_check.raise_gate_issues(design_check.check_card_map(
        card_map, design_id=design_id, version=version))

    content_hash = design_meta.content_hash(text)
    ref = {
        "design_id": design_id,
        "version": version,
        "content_hash": content_hash,
    }
    cards: list[dict[str, Any]] = []
    warnings: list[str] = []
    for raw in card_map.get("cards") or []:
        card = {key: raw[key] for key in MASTER_TASK_FIELDS if key in raw}
        for key in _PROPOSAL_ONLY_FIELDS:
            if key in raw:
                card[key] = raw[key]
        card.setdefault("kind", "implementation")
        card.setdefault("depends_on", [])
        card["name"] = card.get("name") or card["id"]
        card["brief"] = card.get("brief") or card["name"]
        card["design_refs"] = [{
            **ref,
            "sections": list(raw.get("sections") or []),
            "decisions": list(raw.get("decisions") or []),
        }]
        computed = design_policy.compute_tier(
            card.get("files_to_edit") or [], card.get("risk_flags") or (), policy)
        card["design_tier_computed"] = computed
        card["design_tier_effective"] = design_policy.effective_tier(computed)
        if source and not card.get("source"):
            card["source"] = source
        if not card.get("source"):
            warnings.append(
                f"{card['id']}：无 source 声明，注册 E025 拒绝（先补 source）")
        if not card.get("verify_command"):
            warnings.append(f"{card['id']}：缺 verify_command，注册期按定向档需补")
        if card.get("shared_writes"):
            warnings.append(
                f"{card['id']}：声明 shared_writes，落盘时须另行 amend --allow-shared-write")
        cards.append(card)

    if meta.get("status") != "approved":
        warnings.append(
            f"设计 meta.status={meta.get('status')}，卡注册前须由 reviewer 执行 design approve")

    return {
        "schema": PROPOSAL_SCHEMA,
        "design_id": design_id,
        "version": version,
        "content_hash": content_hash,
        "generated_at": generated_at or datetime.now(timezone.utc).isoformat(
            timespec="seconds"),
        "master_head": master_head,
        # task-scope-failure-taxonomy AC2（D2）：提案的派生基线单一字段名 base_sha，
        # 与 ``master_head`` 同值（后者为既有消费方字段，保留兼容）。
        "base_sha": master_head,
        "master_hash": master_hash,
        "umbrella": card_map.get("umbrella"),
        "order": dependency_order(cards),
        "cards": cards,
        "warnings": warnings,
    }


def proposal_stale_reason(
    proposal: Mapping[str, Any],
    *,
    master_head: str | None,
    master_hash: str | None,
    content_hash: str | None = None,
) -> str | None:
    """提案是否过期 → 原因串（过期）/ None（新鲜）。

    D2：``apply-cards`` 以 ``base_sha``（缺省回退 ``master_head``）判 HEAD 漂移，
    以 ``master_hash`` 判 master 结构漂移，以 ``content_hash`` 判设计正文漂移；
    任一漂移即过期，调用方应**按当前 HEAD 重生成**而不是让 agent 手抄新 HEAD。
    """
    recorded_head = proposal.get("base_sha") or proposal.get("master_head")
    if recorded_head and master_head and str(recorded_head) != str(master_head):
        return f"master_head 漂移：{recorded_head} → {master_head}"
    if (proposal.get("master_hash") and master_hash
            and str(proposal["master_hash"]) != str(master_hash)):
        return "master_hash 漂移（_master.json 结构已变化）"
    if (content_hash and proposal.get("content_hash")
            and str(proposal["content_hash"]) != str(content_hash)):
        return "content_hash 漂移（设计正文已修改）"
    return None


def dependency_order(cards: Iterable[Mapping[str, Any]]) -> list[str]:
    """依赖拓扑序（被依赖卡先出现）；card map 无环由 check 保证。"""
    cards = [dict(card) for card in cards]
    ids = [str(card.get("id")) for card in cards]
    pending = {str(card.get("id")): {
        str(dep) for dep in (card.get("depends_on") or [])
        if str(dep) in ids and str(dep) != str(card.get("id"))
    } for card in cards}
    ordered: list[str] = []
    while pending:
        ready = sorted(cid for cid, deps in pending.items() if not deps)
        if not ready:
            # 有环时保留剩余卡按 id 排序（环已由 check_card_map 拒绝）。
            ordered.extend(sorted(pending))
            break
        for cid in ready:
            ordered.append(cid)
            pending.pop(cid, None)
        for deps in pending.values():
            deps.difference_update(ready)
    return ordered


def executable_card(card: Mapping[str, Any]) -> dict[str, Any]:
    """提案卡 → 可注册 master 卡（剥离拆解视图与引擎所有权字段）。

    ``design_tier*`` / ``design_exception`` 由引擎按写集计算或走专门通道，
    注册核心对提案携带这些字段一律 E007；scaffold 只把它们留在预览报告里，
    不进入可执行载荷。
    """
    return {
        key: value for key, value in card.items()
        if key in MASTER_TASK_FIELDS and key not in ENGINE_OWNED_REJECT
    }


def changelog_fragment_path(
    project_root: str | Path, task_id: str, category: str,
) -> str:
    """卡的 changelog 片段豁免路径（D5-2 单源命名，后缀随分类）。

    卡/提案侧一律经本函数登记 ``exempt_files``，不得硬写固定分类后缀：
    实际文件名由落地面注册表的 ``filename`` 模板与 ``categories`` 决定，
    ``fragment_path`` 是唯一命名器。
    """
    from orchd import surfaces

    specs = surfaces.load_surfaces(project_root)
    spec = specs.get("changelog")
    if spec is None or spec.mode != "fragments":
        raise DesignWriteError(
            "design_fragment_path_invalid",
            "changelog 落地面不是 fragments 模式，无法派生片段路径",
        )
    return surfaces.fragment_path(spec, task_id, category)


def write_proposal(path: str | Path, proposal: Mapping[str, Any]) -> Path:
    """原子写提案文件（统一 ``_write_text_atomic`` 入口，失败不留半文件）。"""
    from orchd.ledger import _write_text_atomic

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(target, json.dumps(proposal, ensure_ascii=False, indent=2) + "\n")
    return target


def load_proposal(path: str | Path) -> dict[str, Any]:
    """读并校验提案文件（schema/design_id/cards 非空）。

    Raises:
        DesignWriteError: 文件缺失或结构非法（负控入口，§9.3 契约）。
    """
    target = Path(path)
    if not target.is_file():
        raise DesignWriteError(
            "design_proposal_invalid", f"提案文件不存在：{target}")
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise DesignWriteError(
            "design_proposal_invalid", f"提案 JSON 非法：{exc}") from exc
    if not isinstance(payload, dict):
        raise DesignWriteError("design_proposal_invalid", "提案顶层必须是对象")
    if payload.get("schema") != PROPOSAL_SCHEMA:
        raise DesignWriteError(
            "design_proposal_invalid",
            f"schema 必须是 {PROPOSAL_SCHEMA}：{payload.get('schema')!r}")
    if not isinstance(payload.get("design_id"), str) or not payload["design_id"]:
        raise DesignWriteError("design_proposal_invalid", "design_id 不能为空")
    cards = payload.get("cards")
    if not isinstance(cards, list) or not cards:
        raise DesignWriteError("design_proposal_invalid", "cards 必须是非空数组")
    for index, card in enumerate(cards):
        if not isinstance(card, dict) or not isinstance(card.get("id"), str) \
                or not card["id"]:
            raise DesignWriteError(
                "design_proposal_invalid", f"cards[{index}] 缺少唯一 id")
        if not card.get("files_to_edit") or not card.get("acceptance_criteria"):
            raise DesignWriteError(
                "design_proposal_invalid",
                f"cards[{index}] 的 files_to_edit/acceptance_criteria 不能为空")
    return payload


__all__ = [
    "APPLIED_DIRNAME",
    "MASTER_TASK_FIELDS",
    "PROPOSAL_DIR_REL",
    "PROPOSAL_SCHEMA",
    "build_proposal",
    "changelog_fragment_path",
    "default_proposal_path",
    "dependency_order",
    "executable_card",
    "file_hash",
    "load_proposal",
    "proposal_hash",
    "proposal_stale_reason",
    "write_proposal",
]