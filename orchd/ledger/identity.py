"""orchd 身份派生与事件时间原语（file-split-program W1-L3；2026-11-01 再拆）。

本模块保留与 session runtime 无关的叶子原语：

- 身份派生：``resolve_agent_id`` / ``resolve_session_identity`` /
  ``is_fingerprint_agent_id``（``ORCHD_SESSION_ID`` 注入 → 64 位 session_id +
  12 位兼容指纹）；
- 事件时间序：``_parse_session_ts`` / ``parse_event_time`` / ``event_sort_key``。

session runtime / lifecycle / TTL / lineage 已迁至 ``orchd/ledger/session.py``
（task-residuals-ledger-identity-split），聚合入口 ``orchd.ledger`` 的重导出面
保持不变。依赖方向：顶层只依赖标准库与 ``orchd.constants``。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchd.constants import (
    HOST_CONVERSATION_ID_ENVS,
    IDENTITY_DERIVE_MODES,
    ORCHD_CONVERSATION_ID_ENV,
    ORCHD_HOST_CONV_ENVS,
    ORCHD_IDENTITY_DERIVE_ENV,
    ORCHD_SESSION_ID_ENV,
)
from orchd.errors import ErrorCode, OrchdError

# 宿主注入的每对话唯一会话标识环境变量（session-id-fingerprint）。
_ORCHD_SESSION_ID_ENV = ORCHD_SESSION_ID_ENV  # 变量名真源：orchd.constants


def resolve_agent_id(orchd_dir: Path | None = None) -> str:
    """解析当前 agent 身份，返回 12 位 hex 指纹（会话级，session-id-fingerprint）。

    会话身份与宿主注入的 ``ORCHD_SESSION_ID`` 一一对应：
    - 有值 → 确定性派生 ``sha256("orchd-session:" + SESSION_ID)[:12]``：
      同一对话内所有命令返回同一指纹，切换对话（注入新值）即换指纹，
      实现「一个对话一个永久指纹」。派生函数恒为 hex，天然满足 12 位指纹
      形态判定（E021 豁免自动生效）。
    - 无值（宿主未注入）→ 返回空字符串：引擎不生成、不借用、不落盘任何身份，
      杜绝把工作区历史身份误当成当前会话。

    用途（session-id-fingerprint）：
    - 依据宿主注入的每对话唯一码锚定身份，实现者对话与审查者对话身份不同，
      审查须由**当前实现会话主动 spawn 的独立 subagent** 携带自己的 session token
      领取（异指纹只是 E016 的下限，不足以证明「是子代理」；三条禁止与无 subagent
      能力即中断见 rules/review.md「审查者身份约定」）。
    - 各 agent 宿主（TRAE / codex / opencode / workbuddy 等）在启动 orchd 前
      统一把各自会话唯一码注入 ``ORCHD_SESSION_ID``，本函数只认该标准化变量。

    Note:
        单一事实源为 :func:`resolve_session_identity`，本函数取其 ``fingerprint``。
    """
    return resolve_session_identity(orchd_dir)["fingerprint"]


def _derive_session_identity_from_token(sid: str) -> dict[str, str]:
    """由会话 token 确定性派生 session_id/fingerprint（与 resolve 同算法）。"""
    import hashlib

    full = hashlib.sha256(("orchd-session:" + sid).encode("utf-8")).hexdigest()
    return {"session_id": full, "fingerprint": full[:12]}


_SESSION_RUNTIME_DIRNAME = "sessions"


def _discover_orchd_dir() -> "Path | None":
    """从 cwd 逐级向上查找 ``.orchd``（最多 5 层）；找不到返回 ``None``。"""
    current = Path.cwd()
    for _ in range(5):
        candidate = current / ".orchd"
        if candidate.is_dir():
            return candidate
        parent = current.parent
        if parent == current:
            break
        current = parent
    return None


def _session_runtime_dir(orchd_dir: "Path | None") -> "Path | None":
    """定位 session runtime 目录；布局解析失败一律 ``None``（不阻断身份解析）。"""
    base = Path(orchd_dir) if orchd_dir is not None else _discover_orchd_dir()
    if base is None:
        return None
    try:
        # 延迟导入：本模块是叶子域，不在 import 期反向依赖 orchd.ledger 包入口。
        from orchd.ledger import resolve_store_dir

        return Path(resolve_store_dir(base)) / _SESSION_RUNTIME_DIRNAME
    except Exception:
        return None


def pin_identity_to_minted_session(
    context: dict[str, Any],
    token: str,
    orchd_dir: "Path | None" = None,
) -> dict[str, Any]:
    """把「已 mint 会话」钉定到 runtime 里落盘的 ``session_token``。

    背景（task-review-handoff-identity-pin）：``session start`` 的 mint 分支按
    **mint 进程当时**的宿主对话码派生身份，而 ``review_handoff`` 只把 token 交给
    subagent。两侧环境不一致时（mint 侧无 ``CODEBUDDY_SESSION_ID``、消费侧有），
    同一 token 派生出两个 session_id，消费侧读到的是不存在的 runtime
    （E033 ``session_not_found``）。

    判据只用 runtime JSON 里落盘的 ``session_token``（不新增索引、不改 schema、不写库）：
    派生路径没有 runtime 时，扫 runtime 目录找 ``session_token`` 与当前 token 相等的
    会话，唯一命中即以它的 ``session_id`` 为当前身份；多候选不猜（退回派生值交 E033）。
    两个方向对称（扫描不依赖当前对话码）。终态不在此判定——钉定只回答「身份是哪个」，
    active / TTL 仍由 :func:`orchd.ledger.session.require_session_runtime` 拒绝。

    Args:
        context: :func:`resolve_identity_for_token` 的派生上下文。
        token: 当前 ``ORCHD_SESSION_ID`` 原值。
        orchd_dir: ``.orchd/`` 目录；``None`` 时按 cwd 向上发现。

    Returns:
        新上下文（不原地改入参）。命中钉定时 ``identity_pinned=True``、
        ``identity_pinned_from="workspace"`` 且 session_id / fingerprint 换成
        已 mint 会话的值；未命中时仅补 ``identity_pinned=False``。
    """
    pinned_off = {**context, "identity_pinned": False}
    if not token or not context.get("session_id"):
        return pinned_off
    runtime_dir = _session_runtime_dir(orchd_dir)
    if runtime_dir is None:
        return pinned_off
    derived_path = runtime_dir / f"{context['session_id']}.json"
    if derived_path.is_file():
        # 正常路径：派生出来的身份本来就有 runtime，不需要钉定（零额外 I/O）。
        return pinned_off
    # 派生路径缺失才扫 runtime（错误路径上的成本，正常命令只多一次 stat）。判据
    # 只认落盘的 session_token：唯一命中才钉定，多候选一律不猜。
    matched: tuple[str, str] | None = None
    for path in sorted(runtime_dir.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or doc.get("session_token") != token:
            continue
        # 只钉引擎 mint 的会话：宿主注入 token 的 adopt 会话必须保持 I-ID-2
        # （同 token 两个对话码 = 两个身份），不能被钉回上一次的会话。
        # 历史 minted runtime 没有 session_origin，按 kind=reviewer 认领。
        origin = str(doc.get("session_origin") or "")
        if origin != "mint" and not (
            not origin and str(doc.get("kind") or "") == "reviewer"
        ):
            continue
        session_id = str(doc.get("session_id") or "").strip()
        if not session_id:
            continue
        scope = str(doc.get("identity_scope") or "")
        if matched is not None and matched[0] != session_id:
            return pinned_off
        matched = (session_id, scope)
    if matched is None:
        return pinned_off
    session_id, scope = matched
    return {
        **context,
        "session_id": session_id,
        "fingerprint": session_id[:12],
        "identity_source": "pinned",
        "identity_pinned": True,
        "identity_pinned_from": scope or "workspace",
    }


def resolve_session_identity(orchd_dir: Path | None = None) -> dict[str, str]:
    """解析当前会话的引擎级身份，返回 ``{"session_id": ..., "fingerprint": ...}``。

    Session Identity Layer：
    - ``session_id`` 为会话级身份主键（64 位 SHA-256 十六进制），同一
      ``(ORCHD_SESSION_ID, 宿主对话码)`` 会话内恒定，不同会话不同；
    - ``fingerprint`` 为兼容旧的 12 位 hex 指纹（取 ``session_id`` 前 12 位）；
    - 未注入 ``ORCHD_SESSION_ID`` 时返回 ``{"session_id": "", "fingerprint": ""}``，
      引擎不生成、不借用、不落盘任何身份（I-ID-5：有对话码也不造身份）。

    派生统一走 :func:`derive_identity`（task-identity-composite-derive）：
    宿主对话码为空时逐字节退化为旧单源公式（I-ID-3 零回归）。

    与 :func:`resolve_agent_id` 的区别：后者只返回指纹；本函数同时返回
    session_id，供事件账本写入和 session 级并发判定使用。

    已 mint 会话的钉定（task-review-handoff-identity-pin）也收敛在本函数：派生
    结果先过 :func:`pin_identity_to_minted_session`，因此 host token 与 minted
    token 走同一条解析路径，claim / review / 事件写入不会各自拿到不同身份。
    """
    sid = os.environ.get(_ORCHD_SESSION_ID_ENV) or None
    if not sid:
        return {"session_id": "", "fingerprint": ""}
    context = pin_identity_to_minted_session(
        resolve_identity_for_token(sid), sid, orchd_dir)
    return {
        "session_id": context["session_id"],
        "fingerprint": context["fingerprint"],
    }


def derive_identity(token: str, host_conv_id: str = "") -> dict[str, str]:
    """由会话 token 与宿主对话码确定性派生复合身份（单函数，三处共用）。

    公式（design/conversation-identity-design-20261111.md §2.2）::

        suffix     = (":" + host_conv_id) if host_conv_id else ""
        session_id = sha256("orchd-session:" + token + suffix)
        fingerprint = session_id[:12]

    ``host_conv_id`` 为空串时结果与旧单源公式逐字节一致（I-ID-3 零回归：固定
    token 夹具 ``0123…cdef`` 必得 ``2b71cb2fb820…``；恒拼冒号的实现会得到
    ``97161d36e1e1…``，出现即回归）。非空时同一 token 在不同对话得到不同身份
    （I-ID-2），同对话恒定（I-ID-1）。输入全部来自调用方传入的宿主值，函数
    自身不读环境、不生成 token（I-ID-4）。

    Args:
        token: 会话 token（``ORCHD_SESSION_ID`` 原值；adopt/mint 时为 session_token）。
        host_conv_id: 宿主每对话码；空串表示无对话码（走旧公式）。

    Returns:
        ``{"session_id", "fingerprint", "legacy_token_fingerprint"}``：前两项为
        复合身份；``legacy_token_fingerprint`` 恒为旧单源公式的 12 位指纹，
        供 runtime 迁移对账（design §3.1）。
    """
    import hashlib

    base = "orchd-session:" + token
    suffix = (":" + host_conv_id) if host_conv_id else ""
    full = hashlib.sha256((base + suffix).encode("utf-8")).hexdigest()
    legacy = hashlib.sha256(base.encode("utf-8")).hexdigest()
    return {
        "session_id": full,
        "fingerprint": full[:12],
        "legacy_token_fingerprint": legacy[:12],
    }


def identity_derive_mode() -> str:
    """当前身份派生模式：``ORCHD_IDENTITY_DERIVE`` 的 auto（默认）/ host / legacy。

    非法值不阻断，按 ``auto`` 解释；``session current`` 另行输出
    ``identity_derive_invalid`` 告警（见 :func:`identity_warnings`）。
    """
    raw = (os.environ.get(ORCHD_IDENTITY_DERIVE_ENV) or "").strip().lower()
    return raw if raw in IDENTITY_DERIVE_MODES else "auto"


def identity_warnings() -> list[str]:
    """身份相关告警码（供 ``session current`` 的 ``warnings`` 输出，均不阻断）。"""
    raw = (os.environ.get(ORCHD_IDENTITY_DERIVE_ENV) or "").strip().lower()
    if raw and raw not in IDENTITY_DERIVE_MODES:
        return ["identity_derive_invalid"]
    return []


def resolve_host_conversation_id(mode: str | None = None) -> str:
    """解析当前宿主对话码（S2 显式覆盖 > S1 allowlist 首个非空；legacy 档恒空）。

    来源优先级（design §2.1/§2.4）：

    - ``ORCHD_CONVERSATION_ID``：显式最高优先（identity_source=explicit+override）；
    - ``HOST_CONVERSATION_ID_ENVS`` 默认清单（``CODEBUDDY_SESSION_ID`` →
      ``CLAUDE_SESSION_ID``，首个非空），``ORCHD_HOST_CONV_ENVS``（逗号分隔）在
      运行时追加到清单末尾；**不读取清单之外的任何 ``*_SESSION_ID``**；
    - ``ORCHD_IDENTITY_DERIVE=legacy`` → 恒返回空串（强制旧单源公式）。

    Args:
        mode: 派生模式覆盖；缺省按 :func:`identity_derive_mode` 解析。
    """
    resolved_mode = mode if mode is not None else identity_derive_mode()
    if resolved_mode == "legacy":
        return ""
    override = (os.environ.get(ORCHD_CONVERSATION_ID_ENV) or "").strip()
    if override:
        return override
    extra_names: list[str] = []
    for part in (os.environ.get(ORCHD_HOST_CONV_ENVS) or "").split(","):
        name = part.strip()
        if name and name not in extra_names and name not in HOST_CONVERSATION_ID_ENVS:
            extra_names.append(name)
    for name in (*HOST_CONVERSATION_ID_ENVS, *extra_names):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def mask_host_conversation_id(host_conv_id: str) -> str:
    """对外脱敏宿主对话码：``前 8 位…（原长度）``（design §3.1 的 runtime 形态）。"""
    value = (host_conv_id or "").strip()
    if not value:
        return ""
    return f"{value[:8]}…（{len(value)}）"


def resolve_identity_for_token(
    token: str,
    host_conv_id: str | None = None,
    *,
    mode: str | None = None,
) -> dict[str, Any]:
    """按给定 token 派生完整复合身份上下文（adopt / mint / resolve 共用入口）。

    Args:
        token: 会话 token。
        host_conv_id: 宿主对话码；缺省（None）按当前环境解析，传空串表示强制无对话码。
        mode: 派生模式覆盖；缺省按 :func:`identity_derive_mode` 解析。

    Returns:
        复合身份上下文：``session_id`` / ``fingerprint`` / ``identity_source``
        （explicit / explicit+host / explicit+override）/ ``identity_scope``
        （conversation / workspace）/ ``host_conversation_id``（已脱敏）/
        ``legacy_token_fingerprint`` / ``mode``。
    """
    resolved_mode = mode if mode is not None else identity_derive_mode()
    conv_id = (
        resolve_host_conversation_id(resolved_mode)
        if host_conv_id is None
        else host_conv_id.strip()
    )
    derived = derive_identity(token, conv_id)
    if not conv_id:
        source = "explicit"
    elif resolved_mode == "host":
        # B 档（host）：对话码优先，来源统一标 explicit+override（design §6）。
        source = "explicit+override"
    elif (os.environ.get(ORCHD_CONVERSATION_ID_ENV) or "").strip():
        source = "explicit+override"
    else:
        source = "explicit+host"
    return {
        "session_id": derived["session_id"],
        "fingerprint": derived["fingerprint"],
        "identity_source": source,
        "identity_scope": "conversation" if conv_id else "workspace",
        "host_conversation_id": mask_host_conversation_id(conv_id),
        "legacy_token_fingerprint": derived["legacy_token_fingerprint"],
        "mode": resolved_mode,
    }


def resolve_identity_context(orchd_dir: Path | None = None) -> dict[str, Any]:
    """解析当前会话的复合身份上下文（附 ``warnings``）；无 token 时身份为空串。

    ``orchd_dir`` 参数保留与 :func:`resolve_session_identity` 一致的调用形状
    （当前不参与派生；单一事实源仍是环境变量）。
    """
    token = os.environ.get(_ORCHD_SESSION_ID_ENV) or ""
    warnings = identity_warnings()
    if not token:
        return {
            "session_id": "",
            "fingerprint": "",
            "identity_source": "explicit",
            "identity_scope": "workspace",
            "host_conversation_id": "",
            "legacy_token_fingerprint": "",
            "identity_pinned": False,
            "mode": identity_derive_mode(),
            "warnings": warnings,
        }
    context = pin_identity_to_minted_session(
        resolve_identity_for_token(token), token, orchd_dir)
    context["warnings"] = warnings
    return context


def is_fingerprint_agent_id(agent_id: str) -> bool:
    """判断 agent_id 是否为指纹形态身份（12 位 hex，task-fp-identity-engine）。

    :func:`resolve_agent_id` 派生的稳定身份指纹为 12 位 SHA-256 短哈希（恒为 hex）。
    指纹身份由引擎自动识别、无法预写入静态 reviewers 名单，故在名单门禁
    （claim E007 / request review_priority / request_reviewer）与 E021 身份
    warning 中豁免——审查独立性仍由 E016 防自审 + E011 忙度兜底。

    **单一事实源（task-fp-identity-single-source，2026-08-22）**：onboard.py /
    review.py / cli.py 统一由此导入，消除三处副本的判定逻辑同步漂移风险。

    Args:
        agent_id: 待判定身份字符串。

    Returns:
        True：恰为 12 位 hex（指纹形态）；False：空 / None / 长度不符 / 非 hex。
    """
    if not agent_id or not isinstance(agent_id, str) or len(agent_id) != 12:
        return False
    try:
        int(agent_id, 16)
        return True
    except ValueError:
        return False


def _lineage_text(value: Any) -> str:
    """lineage 字段归一：**只有真字符串**才回显，其余脏值一律按「未声明」处理。

    task-session-runtime-dirty-input：旧实现 ``str(value or "")`` 会把手写
    runtime 里的 ``{"a":1}`` / ``123`` / ``True`` 变成 ``"{'a': 1}"`` / ``"123"``
    / ``"True"`` 这类非空垃圾，令 ``review_lineage_unverified`` 的「缺声明」告警
    被静默压制——观测面因此失去可信度。此处类型判定优先于真值判定：非 ``str``
    直接返回空串，``strip()`` 后为空（纯空白）同样算未声明。
    """
    return value.strip() if isinstance(value, str) else ""


# --parent 取值域（12–64 位小写 hex）：12 位 = 兼容指纹形态，64 位 = session_id 全形态。
_PARENT_SESSION_ID_RE = re.compile(r"^[0-9a-f]{12,64}$")

# --adopt 注入 token 的合法形态：session start 生成的 ``uuid4().hex``。
_SESSION_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")


def _validate_parent_session_id(parent_session_id: str | None) -> str:
    """校验并归一 ``--parent``：空值合法（未声明），非空须 12–64 位小写 hex。"""
    value = (parent_session_id or "").strip()
    if value and not _PARENT_SESSION_ID_RE.fullmatch(value):
        raise OrchdError(
            ErrorCode.E007,
            "invalid_parent_session_id: --parent 仅接受 12–64 位小写 hex"
            "（12 位指纹或 64 位 session_id）",
            [{
                "field": "parent_session_id",
                "observed_length": len(value),
                "hint": (
                    "用 'orchd session current'（在实现会话内执行）获取完整 "
                    "session_id 后原样传入；不要传指纹以外的自造标识"
                ),
            }],
        )
    return value


def _parse_session_ts(value: Any) -> datetime | None:
    """解析 ISO-8601 时间戳为 aware datetime；缺失 / 非法返回 None（naive 视为 UTC）。"""
    if not value or not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def parse_event_time(value: Any) -> datetime:
    """把事件 ``timestamp`` 解析为 aware 绝对时刻（L-2 归并排序第一元）。

    兼容两类形态（不重写历史事件）：

    - 旧事件：本地时区 + 秒精度（``2026-09-01T10:00:00+08:00``）；
    - 新事件：UTC + 微秒（``2026-09-15T05:40:12.123456+00:00``）。

    无法解析（缺失 / 非字符串 / 格式非法）→ 返回 ``datetime.min``（UTC aware），
    使其稳定地排在最前且不抛异常（归并是 best-effort 路径，一条脏事件不应中断
    整个合并）。naive 时间戳（无 offset 的历史脏数据）按 UTC 解释，避免依赖
    本机时区导致两台设备得到不同的序。
    """
    parsed = _parse_session_ts(value)
    if parsed is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return parsed


def event_sort_key(ev: dict[str, Any]) -> tuple[datetime, str, str]:
    """跨设备归并排序键（L-2，用户裁决 A）：``(绝对时刻, 写入方标识, event_id)``。

    第二元取 ``session_id``（缺失回退 ``agent_id``）：事件格式内没有设备 id，
    以事件里真实存在、稳定、跨设备一致的**写入方标识**作平局键（不新增事件字段，
    无 §9.1 事件格式变更；口径差异已在任务变更描述 / 设计文档 / 审查意见留痕）。

    第三元 ``event_id`` **仅对亚秒精度事件启用**：秒精度旧事件第三元留空，依赖
    Python 稳定排序保留其输入顺序（= 该写入方的追加顺序，各设备一致）。依据（实测）：
    当前账本 3289 事件全为秒精度，757 组共享 ``(timestamp, writer)``（覆盖 1595
    事件，48%），其中 382 组「按 event_id 排序会打乱追加序」（样例：
    ``DONE evt-6e320a0a`` → ``REVIEW_READY evt-13cfb06f`` 会被倒置），无条件启用
    第三元将复现 2026-09-10 已修的同秒乱序实锤。新事件因 ``now_iso`` 的进程内严格
    单调保证不会同秒并列，第三元仅作跨写入方同瞬间的确定性兜底。

    Returns:
        ``(aware 绝对时刻, 写入方标识, event_id 或 "")``。
    """
    raw = ev.get("timestamp")
    raw_str = raw if isinstance(raw, str) else ""
    fine_precision = "." in raw_str
    return (
        parse_event_time(raw),
        str(ev.get("session_id") or ev.get("agent_id") or ""),
        str(ev.get("event_id") or "") if fine_precision else "",
    )
