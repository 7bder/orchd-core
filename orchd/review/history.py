"""账本审查历史提取（_recent_transitions/extract_review_comments/history/last_done/find_last_done_event/baseline），叶域。"""

from __future__ import annotations

import re
from typing import Any

from orchd.contracts.events import (
    EVENT_DECLARATION_REWORK,
    EVENT_DONE,
    EVENT_RETRACT,
    EVENT_REVIEW_CLAIMED,
    EVENT_REVIEW_SUBMITTED,
)
from orchd.ledger import Store
from orchd.ledger import TaskDerived

#: prior finding 的合法处置标签（reviewer 在后续意见中声明；未声明恒为 open）。
PRIOR_FINDING_STATUSES = ("open", "resolved", "waived")

#: prior finding 摘要上限（只取首段，避免复制整份意见）。
PRIOR_FINDING_EXCERPT_CHARS = 500

#: reviewer 的逐条处置声明行：``- prior#<event_id>: resolved|open|waived — <证据>``。
_PRIOR_DECLARATION_RE = re.compile(
    r"^\s*[-*]\s*prior#([A-Za-z0-9_-]+)\s*:\s*(open|resolved|waived)"
    r"\s*(?:[—–-]\s*(.*))?$"
)


def _recent_transitions(
    store: Store, task_id: str, limit: int = 5, derived: TaskDerived | None = None,
) -> list[dict[str, Any]]:
    """提取任务最近 N 条状态变迁事件（P0-9 E007 信息增强）。

    从 ledger 中提取该任务最近的 type/agent_id/timestamp，用于 E007 报错时
    展示状态迁移轨迹，帮助用户定位"为什么任务不在预期状态"。
    """
    events = store._read_ledger_lines(from_line=1)
    transitions = [
        {
            "type": ev.get("type"),
            "agent_id": ev.get("agent_id"),
            "timestamp": ev.get("timestamp"),
        }
        for ev in events
        if ev.get("task_id") == task_id and ev.get("type")
    ]
    return transitions[-limit:]


def extract_review_comments(
    store: Store, task_id: str, derived: TaskDerived | None = None
) -> list[str]:
    """从 ledger 中提取该任务的所有审查意见（REVIEW_SUBMITTED 的 comments）。

    传入 ``derived`` 时直接从缓存读取（O(1)），否则全扫描 ledger。
    """
    if derived is not None:
        return derived.review_comments.get(task_id, [])
    comments: list[str] = []
    if not store.ledger_exists():
        return comments
    events = store._read_ledger_lines(from_line=1)
    for ev in events:
        if ev.get("task_id") != task_id or ev.get("type") != EVENT_REVIEW_SUBMITTED:
            continue
        body = _review_body(ev)
        if body is not None:
            comments.append(body)
    return comments


#: 历史轮存根：结论句关键词 / 结论截断 / 单条存根上限（design §3.2）。
STUB_CONCLUSION_KEYWORDS = ("结论", "判定", "APPROVED", "CHANGES_REQUESTED")
STUB_CONCLUSION_MAX = 120
STUB_MAX_CHARS = 250

#: 历史空打回占位（与 extract_review_comments 同口径，不另造文本）。
_EMPTY_REVIEW_PLACEHOLDER = (
    "[该次打回未附审查意见（历史数据），请联系审查者补充；"
    "当前版本已强制要求 CHANGES_REQUESTED 必须附意见]"
)


def _review_body(event: dict[str, Any]) -> str | None:
    """单轮意见正文（含历史空打回占位）；非有效轮次返回 ``None``。

    与 :func:`extract_review_comments` 逐字同口径：有 ``comments`` 用原文，
    空打回用占位（task-review-comments-gate-and-stale-timeout B 的历史兜底），
    其他（如无 comments 的 APPROVED）不计入轮次。
    """
    if event.get("comments"):
        return str(event["comments"])
    if event.get("verdict") == "CHANGES_REQUESTED":
        return _EMPTY_REVIEW_PLACEHOLDER
    return None


def _review_rounds(store: Store, task_id: str) -> list[tuple[dict[str, Any], str]]:
    """该任务的有效审查轮次 ``[(event, 正文)]``（账本追加顺序）。

    撤回口径与 replay 逐字一致：收集该任务全部 ``RETRACT`` 的
    ``target_event_id`` 并剔除命中轮次，**不另定义「有效 RETRACT」**。
    **不按 timestamp 排序**：账本混用 ``+08:00`` / ``+00:00``，字符串比较会错序；
    并列由账本位置天然消解。只读活跃账本，与 :func:`extract_review_comments` 同口径。
    """
    if not store.ledger_exists():
        return []
    events = list(store._read_ledger_lines(from_line=1))
    retracted = {
        ev.get("target_event_id")
        for ev in events
        if ev.get("type") == EVENT_RETRACT and ev.get("target_event_id")
    }
    rounds: list[tuple[dict[str, Any], str]] = []
    for ev in events:
        if ev.get("task_id") != task_id or ev.get("type") != EVENT_REVIEW_SUBMITTED:
            continue
        event_id = ev.get("event_id")
        if event_id and event_id in retracted:
            continue
        body = _review_body(ev)
        if body is None:
            continue
        rounds.append((ev, body))
    return rounds


def _stub_conclusion(body: str) -> str | None:
    """存根结论句：跳过身份声明行与纯分隔线，取首个含关键词的句子。

    跳过声明行的理由是实测 44% 的意见首行为身份声明（平均 261 字符、指纹已由
    ``agent_id`` 给出）；跳过分隔线避免存根退化为噪声。取不到返回 ``None``
    （调用方写 ``null``，**不得回退成声明行**）。
    """
    for raw in (body or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("本审查由"):
            continue
        if set(line) <= {"=", "-", "_"}:
            continue
        if any(word in line for word in STUB_CONCLUSION_KEYWORDS):
            if len(line) <= STUB_CONCLUSION_MAX:
                return line
            return line[: STUB_CONCLUSION_MAX - 1] + "…"
    return None


def _render_review_stub(event: dict[str, Any], *, round_no: int) -> str:
    """渲染单条历史轮存根（纯机械，零 LLM；``event_id`` 完整不截断）。"""
    event_id = str(event.get("event_id") or "")
    task_id = str(event.get("task_id") or "")
    review_type = str(event.get("review_type") or "unified")
    verdict = str(event.get("verdict") or "-")
    date = str(event.get("timestamp") or "")[:10]
    chars = len(str(event.get("comments") or ""))
    header = (
        f"[R{round_no} {date} {review_type} {verdict} "
        f"{event_id} chars={chars}] 结论："
    )
    footer = (
        f"——全文 review --show --task {task_id} --event {event_id}"
    )
    conclusion = _stub_conclusion(_review_body(event) or "") or "null"
    room = STUB_MAX_CHARS - len(header) - len(footer)
    if 0 < room < len(conclusion):
        conclusion = conclusion[: max(0, room - 1)] + "…"
    return header + conclusion + footer


def build_review_comments(store: Store, task_id: str) -> list[str]:
    """claim / 返工装配用的审查意见：最后一轮原文 + 其余轮存根（design 层 1）。

    形状与 :func:`extract_review_comments` 完全一致（``list[str]``、长度 = 轮次、
    ``== []`` / ``len()`` / 逐条迭代零破坏）：0 轮 ``[]``、1 轮原文天然等价、
    N 轮前 N-1 项存根、末项原文。全文仍在账本，存根只承担导航职责。
    """
    rounds = _review_rounds(store, task_id)
    if len(rounds) <= 1:
        return [body for _event, body in rounds]
    last = len(rounds) - 1
    comments: list[str] = []
    for index, (event, body) in enumerate(rounds):
        if index == last:
            comments.append(body)
        else:
            comments.append(_render_review_stub(event, round_no=index + 1))
    return comments


def find_review_submitted(
    store: Store, task_id: str, event_id: str
) -> dict[str, Any]:
    """按 ``event_id`` 回读单轮审查意见原文（design 层 3，归档感知）。

    先活跃账本、再 ``_ledger.archive.jsonl``，命中即返回；按 ``event_id`` 去重
    （双后端可能把归档前缀并入逻辑读）。职责单一：只读原文，**不调用**
    :func:`count_changes_requested`（那是计数与熔断锚点的职责），只沿用其
    「活跃 + 归档」读取口径。

    Returns:
        ``{"found": bool, "event": dict | None, "degraded": list[dict]}``。
        ``degraded`` 非空表示存储读失败（活跃 / 归档分段留痕，**不静默吞错**）；
        调用方必须把它与「事件不存在」区分处置，不得把存储故障归因为参数错误。
    """
    result: dict[str, Any] = {"found": False, "event": None, "degraded": []}
    if not event_id:
        return result
    try:
        events = list(store._read_ledger_lines(from_line=1))
    except Exception as exc:  # noqa: BLE001 - 分段留痕，调用方据 degraded 分流
        events = []
        result["degraded"].append(
            {"stage": "active", "error": f"{type(exc).__name__}: {exc}"})
    try:
        from orchd.ledger import resolve_store_dir
        from orchd.storage import read_archive_events

        archived, _corrupt = read_archive_events(resolve_store_dir(store.orchd_dir))
        events.extend(archived)
    except Exception as exc:  # noqa: BLE001 - 分段留痕，不吞存储故障
        result["degraded"].append(
            {"stage": "archive", "error": f"{type(exc).__name__}: {exc}"})
    for ev in events:
        if (
            ev.get("type") == EVENT_REVIEW_SUBMITTED
            and ev.get("task_id") == task_id
            and ev.get("event_id") == event_id
        ):
            body = _review_body(ev)
            result["found"] = True
            result["event"] = {
                "event_id": event_id,
                "review_type": ev.get("review_type"),
                "verdict": ev.get("verdict"),
                "timestamp": ev.get("timestamp"),
                "comments": body or "",
            }
            return result
    return result


def count_changes_requested(store: Store, task_id: str) -> dict[str, Any]:
    """统计该任务被 ``CHANGES_REQUESTED`` 打回的轮次（审查循环熔断的计数口径）。

    口径（task-review-attempt-cap-shortcircuit，§4.1）：= ``REVIEW_SUBMITTED
    verdict=CHANGES_REQUESTED`` 的事件数，与任务字段 ``max_attempts`` 同源；
    **活跃 + 归档** 两段账本都算（``_read_ledger_lines`` 与 ``read_archive_events``
    叠加后按 ``event_id`` 去重），否则账本压实过的老任务会被误判为「没被打回过」。

    被 ``RETRACT`` 撤回的打回不计：与 replay 的状态派生态一致（撤回事件不参与
    状态回退，轮次同样不应回退）。

    返回 ``{"count", "last_event_id", "event_ids", "degraded"}``——``last_event_id``
    是第 N 轮意见的审计锚点（熔断事件据此引用，可回溯）；``degraded`` 是读失败
    留痕（stage=active/archive + error），非空时计数按 fail-closed 口径处理
    （活跃账本读不出即返回 0，不伪造轮次），调用方须把降级写进响应。
    """
    result: dict[str, Any] = {
        "count": 0, "last_event_id": None, "event_ids": [], "degraded": [],
    }
    if not store.ledger_exists():
        return result
    # 活跃账本读同样进容错：本计数已接进 done 热路径，载体级故障（OSError /
    # 查询失败）抛出会打断「DONE 已落账」之后的收口，降级方向必须是 fail-closed。
    try:
        events = list(store._read_ledger_lines(from_line=1))
    except Exception as exc:  # noqa: BLE001 - 计数失败不得打断 done（B1）
        result["degraded"].append(
            {"stage": "active", "error": f"{type(exc).__name__}: {exc}"}
        )
        return result
    # 归档叠加：压实只搬移事件、不改变语义，轮次必须连续。部分后端（filesystem /
    # sqlite）的 ``read_events`` 已把归档前缀并入逻辑读，此处再叠加一份由下方
    # ``event_id`` 去重收敛为一份——宁可双读，也不依赖「哪个后端叠了、哪个没叠」。
    # 归档段单独一个 try（与活跃段各自容错）：归档不可读时降级为仅活跃账本，
    # degraded 记 stage=archive，既不伪造轮次也不打断 DONE 已落账后的收口。
    try:
        from orchd.ledger import resolve_store_dir
        from orchd.storage import read_archive_events

        archived, _meta = read_archive_events(resolve_store_dir(store.orchd_dir))
        events.extend(archived)
    except Exception as exc:  # noqa: BLE001 - 归档不可读时降级为仅活跃账本
        result["degraded"].append(
            {"stage": "archive", "error": f"{type(exc).__name__}: {exc}"}
        )
    retracted = {
        ev.get("target_event_id")
        for ev in events
        if ev.get("type") == EVENT_RETRACT and ev.get("target_event_id")
    }
    seen: set[str] = set()
    event_ids: list[str] = []
    anchor: str | None = None
    anchor_ts = ""
    for ev in events:
        if ev.get("task_id") != task_id or ev.get("type") != EVENT_REVIEW_SUBMITTED:
            continue
        if ev.get("verdict") != "CHANGES_REQUESTED":
            continue
        event_id = ev.get("event_id")
        if event_id and event_id in retracted:
            continue
        if event_id:
            if event_id in seen:
                continue
            seen.add(event_id)
        event_ids.append(event_id or "")
        # 审计锚点取「时间最新」的一轮：归档段是更早的事件，不能按文件顺序取末条。
        timestamp = str(ev.get("timestamp") or "")
        if event_id and timestamp >= anchor_ts:
            anchor, anchor_ts = event_id, timestamp
    result["event_ids"] = event_ids
    result["count"] = len(event_ids)
    result["last_event_id"] = anchor if anchor else (event_ids[-1] if event_ids else None)
    return result


def extract_review_history(store: Store, task_id: str) -> list[dict[str, Any]]:
    """该任务全部 REVIEW_SUBMITTED 的结构化意见（只读回看，task-review-comments-readback）。

    每项 {"review_type", "verdict", "timestamp", "comments"}，与 claim 侧
    extract_review_comments 同源扫描（空打回历史占位口径一致）。
    只读：不写事件、不改任务状态；completed（含归档）任务同样可读。
    """
    history: list[dict[str, Any]] = []
    if not store.ledger_exists():
        return history
    events = store._read_ledger_lines(from_line=1)
    for ev in events:
        if ev.get("task_id") != task_id or ev.get("type") != EVENT_REVIEW_SUBMITTED:
            continue
        body = _review_body(ev)
        if body is None:
            continue
        history.append({
            "review_type": ev.get("review_type"),
            "verdict": ev.get("verdict"),
            "timestamp": ev.get("timestamp"),
            "comments": body,
            # design 层 3：回读锚点（加法键，向后兼容）。
            "event_id": ev.get("event_id"),
        })
    return history


def extract_declaration_history(
    store: Store, task_id: str
) -> list[dict[str, Any]]:
    """返工声明审计轨迹（AC5，只读回看）。

    每条 ``DECLARATION_REWORK`` 事件给出：审查锚点、审查点名声明、
    逐项 before/after、操作者指纹与实现 lineage。``review --show`` 与
    ``status <task>`` 共用本函数，保证两个只读入口同源。
    """

    history: list[dict[str, Any]] = []
    if not store.ledger_exists():
        return history
    for ev in store._read_ledger_lines(from_line=1):
        if ev.get("task_id") != task_id or ev.get("type") != EVENT_DECLARATION_REWORK:
            continue
        history.append({
            "event_id": ev.get("event_id"),
            "timestamp": ev.get("timestamp"),
            "reason": ev.get("reason"),
            "review_anchor": ev.get("review_anchor"),
            "review_points": list(ev.get("review_points") or ()),
            "declarations": list(ev.get("declarations") or ()),
            "operator_fingerprint": ev.get("operator_fingerprint"),
            "implementer_agent_id": ev.get("implementer_agent_id"),
            "attempt_count": ev.get("attempt_count"),
        })
    return history


def extract_last_done(
    store: Store, task_id: str, derived: TaskDerived | None = None
) -> tuple[str | None, str | None]:
    """从 ledger 中提取该任务最近一次 DONE 事件的 (agent_id, changes_description)。

    多轮返工时返回最近一轮的作者与变更描述。
    """
    if derived is not None:
        ev = derived.last_done.get(task_id)
        if ev:
            return ev.get("agent_id"), ev.get("changes_description")
        return None, None
    if not store.ledger_exists():
        return None, None
    events = store._read_ledger_lines(from_line=1)
    author: str | None = None
    changes: str | None = None
    for ev in events:
        if ev.get("task_id") == task_id and ev.get("type") == EVENT_DONE:
            author = ev.get("agent_id")
            changes = ev.get("changes_description")
    return author, changes


def find_last_done_event(
    store: Store, task_id: str, derived: TaskDerived | None = None
) -> dict[str, Any] | None:
    """从 ledger 中查找该任务最近一次 DONE 事件（含 timestamp/agent_id）。

    用于 done 的"假失败消除"：verify 失败但 ledger 已写 DONE 时，
    说明 DONE 已实际落地，应返回成功语义而非 E014。
    """
    if derived is not None:
        return derived.last_done.get(task_id)
    if not store.ledger_exists():
        return None
    events = store._read_ledger_lines(from_line=1)
    last: dict[str, Any] | None = None
    for ev in events:
        if ev.get("task_id") == task_id and ev.get("type") == EVENT_DONE:
            last = ev
    return last


def extract_review_baseline(
    store: Store, task_id: str, agent_id: str, derived: TaskDerived | None = None
) -> str | None:
    """从最近的 REVIEW_CLAIMED 事件提取 baseline_sha（用于漂移检测）。"""
    if derived is not None:
        return derived.review_baselines.get((task_id, agent_id))
    try:
        events = store._read_ledger_lines(from_line=1)
    except Exception:
        return None
    for event in reversed(events):
        if (
            event.get("type") == EVENT_REVIEW_CLAIMED
            and event.get("task_id") == task_id
            and event.get("agent_id") == agent_id
        ):
            return event.get("baseline_sha")
    return None


def extract_task_review_baseline(
    store: Store, task_id: str, review_type: str | None = None
) -> str | None:
    """该任务最近一次 REVIEW_CLAIMED 的 ``baseline_sha``（**按 task 维度**）。

    增量审查（engine-ization 二期 §8.2）不复用 agent 维度的
    :func:`extract_review_baseline`：复审通常换了一个 reviewer 会话，按 agent
    取会把 baseline 丢成 ``None``，复审被迫全量。

    Args:
        store: 账本 Store。
        task_id: 目标任务。
        review_type: 只取该审查阶段（``spec`` / ``code``）的认领；``None`` 只取
            unified 单阶段（事件无 ``review_type``）。阶段过滤保证「code 阶段首审
            仍全量」（§8.4），不会误用 spec 的锚点。

    Returns:
        最近的 ``baseline_sha``；无匹配 / 缺字段 / 账本不可读返回 ``None``。
    """
    try:
        events = store._read_ledger_lines(from_line=1)
    except Exception:
        return None
    for event in reversed(events):
        if event.get("type") != EVENT_REVIEW_CLAIMED:
            continue
        if event.get("task_id") != task_id:
            continue
        if review_type is None:
            if event.get("review_type") is not None:
                continue
        elif event.get("review_type") != review_type:
            continue
        baseline = event.get("baseline_sha")
        return str(baseline) if baseline else None
    return None


def has_prior_review(
    store: Store, task_id: str, review_type: str | None = None
) -> bool:
    """该任务该阶段是否已有 REVIEW_SUBMITTED（**首审判据**，§8.4）。

    ``review_type=None`` 只看 unified 单阶段提交；spec / code 分别只看本阶段。
    code 阶段首审（即使 spec 已审过）返回 False ⇒ handoff 回落全量。
    """
    if not store.ledger_exists():
        return False
    try:
        events = store._read_ledger_lines(from_line=1)
    except Exception:
        return False
    for event in events:
        if event.get("type") != EVENT_REVIEW_SUBMITTED:
            continue
        if event.get("task_id") != task_id:
            continue
        event_type = event.get("review_type")
        if review_type is None:
            if event_type is None:
                return True
        elif event_type == review_type:
            return True
    return False


def parse_prior_finding_declarations(comments: str) -> dict[str, str]:
    """解析 reviewer 的逐条处置声明（``- prior#<id>: resolved|open|waived — 证据``）。

    Returns:
        ``{event_id: status}``；同一 id 多次声明时取最后一次（调用方按时间顺序
        覆盖合并）。只读解析，不校验证据文本（证据只供人读）。
    """
    declared: dict[str, str] = {}
    for line in (comments or "").splitlines():
        matched = _PRIOR_DECLARATION_RE.match(line)
        if matched:
            declared[matched.group(1)] = matched.group(2)
    return declared


def _excerpt(comments: str) -> str:
    """意见摘要：首段 + 截断（不复制整份意见）。"""
    body = (comments or "").strip()
    if not body:
        return ""
    first = body.split("\n\n", 1)[0].strip()
    if len(first) <= PRIOR_FINDING_EXCERPT_CHARS:
        return first
    return first[: PRIOR_FINDING_EXCERPT_CHARS - 1] + "…"


def extract_prior_findings(store: Store, task_id: str) -> list[dict[str, Any]]:
    """该任务历次打回的结构化意见（增量复审的「上轮意见逐条复核」来源）。

    每项 ``{id, review_type, verdict, timestamp, excerpt, status}``：

    - ``id`` = REVIEW_SUBMITTED 的 ``event_id``（reviewer 用 ``prior#<id>`` 声明处置）；
    - ``excerpt`` = 意见首段（≤500 字符）；
    - ``status`` 由**后续**审查意见里的声明行解析，未声明恒为 ``open``；
      ``waived`` 只是 reviewer 声明的处置标签，不依赖 policy waiver 类型。

    只收 ``CHANGES_REQUESTED``（已通过轮次的观察项无需逐条销账）。空意见历史
    沿用 :func:`extract_review_comments` 的占位口径。``review --show`` 的既有输出
    形状不经本函数（:func:`extract_review_history` 保持不变）。
    """
    if not store.ledger_exists():
        return []
    try:
        events = store._read_ledger_lines(from_line=1)
    except Exception:
        return []
    submissions = [
        event for event in events
        if event.get("task_id") == task_id
        and event.get("type") == EVENT_REVIEW_SUBMITTED
    ]
    declarations: dict[str, str] = {}
    for event in submissions:  # 按时间顺序覆盖：后一轮声明生效
        declarations.update(
            parse_prior_finding_declarations(event.get("comments") or ""))
    findings: list[dict[str, Any]] = []
    for event in submissions:
        if event.get("verdict") != "CHANGES_REQUESTED":
            continue
        event_id = str(event.get("event_id") or "")
        if not event_id:
            continue
        body = event.get("comments") or (
            "[该次打回未附审查意见（历史数据），请联系审查者补充；"
            "当前版本已强制要求 CHANGES_REQUESTED 必须附意见]"
        )
        findings.append({
            "id": event_id,
            "review_type": event.get("review_type"),
            "verdict": event.get("verdict"),
            "timestamp": event.get("timestamp"),
            "excerpt": _excerpt(str(body)),
            "status": declarations.get(event_id, "open"),
        })
    return findings
