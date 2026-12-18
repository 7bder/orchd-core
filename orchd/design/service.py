"""设计文档与卡级字段的写入服务（design §6 / §7 / §7.4）。

分工：本模块负责**生成与校验**待写入的内容，并把元数据块与正文的改写做成
纯文本变换（可单测、可幂等）；真正落到 ``_master.json`` 的持久化统一走
``orchd.split.amend.amend``（:func:`persist_task_fields` 为薄封装，函数内延迟
导入，避免 design 核心域在导入期反向依赖 split 层）。

写入纪律（design §7.1）：

- 设计文档用 ``ExclusiveFileLock``（``.orchd-runtime/design.lock``）+ 原子替换，
  失败不留半文件；锁路径由 :func:`design_lock_path` 从项目根派生，测试可用
  ``lock_path=None`` 显式跳过（无 ``.git``/``.orchd-runtime`` 的裸目录）；
- ``design sync`` 只改 meta 块，正文逐字节不变；
- 任何路径都不得直接手改 ``_master.json``。

标签口径补充：design §13 没有「文档已存在」专用码，:func:`write_document` 的覆盖
拒绝用稳定标签 ``design_doc_exists`` 承载，语义属 CLI 用法错误（未带 ``--force``），
由 ``task-design-cli-link`` 映射为 argparse 用法错误（退出 2）；它不占用
E043-E058 码段，也不与 ``design_doc_missing``（文档缺失，E044）混用。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import orchd.design.meta as design_meta
from orchd.design.policy import (
    TIER_ORDER,
    effective_tier,
    is_valid_exception,
    load_policy,
)
from orchd.lockfile import ExclusiveFileLock

NOTE_SECTIONS = ("problem", "decision", "alternatives", "rollback")
NOTE_MAX_CHARS = 800

EXCEPTION_FIELDS = ("reason", "requested_tier", "effective_tier",
                    "reviewer_fingerprint", "approved_at")


class DesignWriteError(Exception):
    """写入被业务规则拒绝。

    Attributes:
        label: design §13 稳定标签（如 ``design_note_missing``）。
    """

    def __init__(self, label: str, message: str) -> None:
        super().__init__(f"{label}: {message}")
        self.label = label
        self.message = message


# --------------------------------------------------------------------------- #
# L1 note
# --------------------------------------------------------------------------- #
def validate_note(payload: Mapping[str, Any] | str | None) -> list[str]:
    """校验 note：v2 为六行码块（C/W/R/B/F/U），v1 四段对象仅存量只读。

    写入通道只接受 v2；v1 对象返回明确的退役提示，避免「看起来通过、写不进去」。
    """
    from orchd.spec import note as note_v2

    if isinstance(payload, str):
        return note_v2.validate(payload)
    if isinstance(payload, Mapping):
        for key in ("text", "note"):
            text = payload.get(key)
            if isinstance(text, str):
                return note_v2.validate(text)
        return [
            "design_note 已升级为六行码块（C/W/R/B/F/U）；"
            "四段对象仅存量只读兼容，写入请改用 --text 六行块"
        ]
    return ["note 必须是六行字符串（C/W/R/B/F/U）"]


def build_note(payload: object) -> str:
    """把外部输入规范化为 v2 ``design_note`` 字符串。

    Raises:
        DesignWriteError: 格式不合法或仍是 v1 四段对象（E059）。
    """
    from orchd.spec import note as note_v2

    if isinstance(payload, str):
        text = payload
    elif isinstance(payload, Mapping):
        text = str(payload.get("text") or payload.get("note") or "")
        if not text:
            raise DesignWriteError(
                "design_note_missing",
                "design_note 已升级为六行码块：文件须为纯文本，或 JSON "
                '{"text": "C: ...\\nW: ..."}；四段对象已退役')
    else:
        raise DesignWriteError("design_note_missing", "note 必须是六行字符串")
    problems = note_v2.validate(text)
    if problems:
        raise DesignWriteError("design_note_missing", "；".join(problems))
    return note_v2.parse(text).text


# --------------------------------------------------------------------------- #
# L2/L3 降级例外
# --------------------------------------------------------------------------- #
def build_exception(
    *,
    requested_tier: str,
    effective_tier_value: str,
    reason: str,
    reviewer_fingerprint: str,
    approved_at: str,
    computed_tier: str,
) -> dict[str, Any]:
    """构造 ``design_exception`` 字段值。

    Raises:
        DesignWriteError: ``effective_tier`` 不严格低于 computed（E048），
            或 reviewer 身份缺失（E050 自批禁止的口径前置）。
    """
    for name, value in (("requested_tier", requested_tier),
                        ("effective_tier", effective_tier_value)):
        if value not in TIER_ORDER:
            raise DesignWriteError(
                "design_tier_downgrade_requires_exception",
                f"{name} 非法：{value}（允许 L1/L2/L3）")
    if not str(reason or "").strip():
        raise DesignWriteError("design_tier_downgrade_requires_exception",
                               "reason 不能为空")
    if not str(reviewer_fingerprint or "").strip():
        raise DesignWriteError("design_self_approval_forbidden",
                               "reviewer_fingerprint 缺失：必须由审查会话派生")
    if TIER_ORDER[effective_tier_value] >= TIER_ORDER[computed_tier]:
        raise DesignWriteError(
            "design_tier_downgrade_requires_exception",
            f"effective_tier {effective_tier_value} 必须严格低于 computed "
            f"{computed_tier}")
    payload = {
        "reason": str(reason).strip(),
        "requested_tier": requested_tier,
        "effective_tier": effective_tier_value,
        "reviewer_fingerprint": str(reviewer_fingerprint).strip(),
        "approved_at": approved_at,
    }
    if not is_valid_exception(payload, computed_tier):
        raise DesignWriteError("design_tier_downgrade_requires_exception",
                               "例外字段不完整或 tier 关系不成立")
    return payload


# --------------------------------------------------------------------------- #
# 文档骨架与原子写
# --------------------------------------------------------------------------- #
def initial_document(
    design_id: str,
    title: str,
    *,
    owner: str = "orchd",
    tier: str = "L2",
    version: str = "0.1.0",
    status: str = "draft",
) -> str:
    """生成新设计文档骨架（空正文 + 文末 meta 块，哈希自洽）。"""
    if tier not in TIER_ORDER:
        raise DesignWriteError("design_meta_invalid", f"tier 非法：{tier}")
    body = (
        f"# {title}\n\n"
        "## 1. 问题\n\n"
        "<!-- design:section id=\"1\" -->\n"
        "（待填写）\n\n"
        "## 2. 目标与非目标\n\n"
        "<!-- design:section id=\"2\" -->\n"
        "（待填写）\n\n"
        "## 3. 备选方案与取舍\n\n"
        "<!-- design:section id=\"alternatives\" -->\n"
        "（每个被否方案写清为什么被否；没有备选就写「无备选」并给理由）\n\n"
        "## 4. 回退方案\n\n"
        "<!-- design:section id=\"rollback\" -->\n"
        "（指名文件 / 命令 / 数据迁移方向，可照着做）\n"
    )
    skeleton = body + design_meta.META_BEGIN + "\n```json\n{}\n```\n" + design_meta.META_END + "\n"
    payload = {
        "schema": "orchd.design/1",
        "design_id": design_id,
        "title": title,
        "status": status,
        "version": version,
        "content_hash": "sha256:" + "0" * 64,
        "owner": owner,
        "tier": tier,
        "adopted": False,
        "supersedes": None,
        "superseded_by": None,
        "decisions": design_meta.parse_decisions(skeleton),
        "sections": design_meta.parse_sections(skeleton),
        "cards": [],
    }
    payload["content_hash"] = design_meta.content_hash(skeleton)
    return design_meta.replace_meta(skeleton, payload)


DESIGN_LOCK_NAME = "design.lock"


def design_lock_path(path: Path) -> Path | None:
    """从文档路径派生 ``.orchd-runtime/design.lock``（design §7.1）。

    向上找到最近的 ``.orchd-runtime`` 或 ``.git`` 目录所在层作为项目根；两者都没有
    时返回 ``None``（裸临时目录，无可锁的运行时目录，调用方跳过加锁）。

    Args:
        path: 设计文档路径。

    Returns:
        锁文件路径；无法定位项目根时为 ``None``。
    """
    current = Path(path).resolve().parent
    for parent in (current, *current.parents):
        runtime = parent / ".orchd-runtime"
        if runtime.is_dir():
            return runtime / DESIGN_LOCK_NAME
        if (parent / ".git").exists():
            runtime.mkdir(parents=True, exist_ok=True)
            return runtime / DESIGN_LOCK_NAME
    return None


def write_document(
    path: Path,
    text: str,
    *,
    force: bool = False,
    lock_path: Path | str | None = None,
    lock_timeout_s: float = 10.0,
) -> Path:
    """原子写设计文档；默认不覆盖已存在文件（需显式 ``force``）。

    写入全程持 ``ExclusiveFileLock``（缺省由 :func:`design_lock_path` 派生，
    传 ``lock_path=None`` 且项目根不可定位时退化为无锁写，仅用于裸临时目录）。

    Raises:
        DesignWriteError: 目标已存在且未指定 ``force``（``design_doc_exists``）。
        OrchdError: 锁被其他进程占用超过 ``lock_timeout_s``（E012）。
    """
    path = Path(path)
    if path.exists() and not force:
        raise DesignWriteError("design_doc_exists",
                               f"文档已存在：{path}（需覆盖请带 --force）")
    resolved_lock = Path(lock_path) if lock_path is not None else design_lock_path(path)
    lock = ExclusiveFileLock(resolved_lock) if resolved_lock is not None else None
    if lock is not None:
        lock.acquire(timeout_s=lock_timeout_s)
    try:
        if path.exists() and not force:
            raise DesignWriteError("design_doc_exists",
                                   f"文档已存在：{path}（需覆盖请带 --force）")
        path.parent.mkdir(parents=True, exist_ok=True)
        from orchd.ledger import _write_text_atomic

        _write_text_atomic(path, text)
    finally:
        if lock is not None:
            lock.release()
    return path


# --------------------------------------------------------------------------- #
# sync
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SyncResult:
    """``design sync`` 结果：是否改动、正文是否逐字节保持、旧/新哈希。"""

    text: str
    changed: bool
    body_unchanged: bool
    old_hash: str
    new_hash: str

    def as_dict(self) -> dict[str, Any]:
        return {"changed": self.changed, "body_unchanged": self.body_unchanged,
                "old_hash": self.old_hash, "new_hash": self.new_hash}


def sync_document(
    text: str,
    *,
    cards: list[str] | None = None,
    status: str | None = None,
    version: str | None = None,
) -> SyncResult:
    """刷新 meta 块（``cards`` 视图 / ``status`` / ``version``），正文不动。

    幂等：同样的输入重复调用返回的 ``text`` 完全相同，``changed=False``。
    正文哈希在 meta 之外计算，故只改 meta 不会让 ``content_hash`` 失效
    （design §5.4 哈希规范化口径）。
    """
    old_body, _ = design_meta.split_body(text)
    old_meta = design_meta.parse_meta(text)
    old_hash = design_meta.content_hash(text)

    new_meta = dict(old_meta)
    if cards is not None:
        new_meta["cards"] = list(cards)
    if status is not None:
        new_meta["status"] = status
    if version is not None:
        new_meta["version"] = version
    new_meta["decisions"] = design_meta.parse_decisions(text)
    new_meta["sections"] = design_meta.parse_sections(text)
    new_meta["content_hash"] = old_hash

    new_text = design_meta.replace_meta(text, new_meta)
    new_body, _ = design_meta.split_body(new_text)
    return SyncResult(
        text=new_text,
        changed=new_text != text,
        body_unchanged=new_body == old_body,
        old_hash=old_hash,
        new_hash=design_meta.content_hash(new_text),
    )


# --------------------------------------------------------------------------- #
# 持久化（薄封装，延迟导入 amend）
# --------------------------------------------------------------------------- #
#: design 元数据可写的任务状态（task-design-meta-write-window）。
#: 只看**当前状态**，不看历史 DONE：DONE 在返工时不撤回，若按「是否曾落 DONE」
#: 判定，一次 CHANGES_REQUESTED 打回就会让返工期永久不可写（审查实测的回归点）。
#: ``in_review`` 不在窗口内——正常跃迁下它只能由 done 进入（届时属「审查进行中」），
#: 而 amend 的 in_review 分支亦不放行 design_* 字段，列入窗口只会是死分支。
DESIGN_WRITABLE_STATUSES: tuple[str, ...] = ("pending", "claimed")


def design_write_allowed(status: str) -> bool:
    """design 元数据（design_refs / note / exception）的写窗口判定。

    背景（task-design-meta-write-window，2026-11-14 现场）：E044「L2/L3 实现卡缺少
    design_refs」在 ``done`` 才判定，而旧口径把写入锁在 ``pending``——中间态
    ``claimed`` 恰好是全部实现期，于是唯一出路是 ``retract`` 撤认领、清空工作区、
    补设计关联、重新认领，实测往返约 40 分钟。**发现点晚于唯一可写点**才是根因。

    现行口径：
    - ``pending`` / ``claimed`` 可写（含返工期——返工后状态回到 pending）；
    - 终态（completed / cancelled）与 ``in_review``（审查进行中）拒绝：前者是已审结
      的事实，后者改写等于给审查者换掉被判定对象；
    - **不看历史 DONE**：返工态下账本里的最近 DONE 仍然存在，用它判定会把返工路径
      永久锁死。
    """
    return status in DESIGN_WRITABLE_STATUSES


def persist_task_fields(
    orchd_dir: Path,
    master: Any,
    store: Any,
    task_id: str,
    fields: Mapping[str, Any],
    *,
    reason: str,
    actor: str = "orchd.design",
) -> dict[str, Any]:
    """把 ``fields`` 合并进目标任务定义并经 ``amend`` 持久化。

    只允许 :data:`DESIGN_WRITABLE_STATUSES`（pending / claimed）整字段改写
    （amend 的状态矩阵负责拒绝其余情形）；终态与 in_review 由本函数前置拒绝；
    本函数不复制注册逻辑，也不直接写 ``_master.json``——落到 canonical 的路径与
    CLI 同档：intake 准入锁 → store 锁 → ``amend``（校验 + 重写派生快照）→
    ``_write_text_atomic`` 写 master → ``AMEND`` 审计事件 → checkpoint 前移。

    先 amend 后落盘的序是 ``test_amend_write_order`` 的不变式：amend 拒绝
    （E007/E025/E028）时 canonical 一个字节都不动。

    Args:
        orchd_dir: ``.orchd/`` 目录。
        master: 当前 master（``raw`` / ``source_path`` 会被读取）。
        store: 账本 Store。
        task_id: 目标任务 id。
        fields: 要合并的字段（如 ``design_note`` / ``design_exception``）。
        reason: 审计理由（写入 ``AMEND`` 事件）。
        actor: 审计 actor（CLI 应传当前会话指纹）。

    Raises:
        DesignWriteError: 任务不存在（``design_card_missing``）。
        OrchdError: amend 门禁拒绝（状态矩阵 / 校验失败 / 锁竞争）。
    """
    from orchd.contracts.events import EVENT_AMEND
    from orchd.errors import ErrorCode, OrchdError
    from orchd.gitops_ops import make_event
    from orchd.ledger import intake_lock_acquire, intake_lock_release
    from orchd.ledger.atomic import _write_text_atomic  # 叶域原子写原语
    from orchd.split.amend import amend  # 延迟导入：避免 import 期反向依赖

    raw = json.loads(json.dumps(master.raw))
    tasks = raw.get("tasks") or []
    target = next((t for t in tasks if t.get("id") == task_id), None)
    if target is None:
        raise DesignWriteError("design_card_missing", f"任务不存在：{task_id}")

    # 状态矩阵前置：amend 的矩阵只识既有字段，design_note/design_exception 属新增
    # 字段，变更可能不被其比对器看见；此处按 design_write_allowed 兜底（E007）。
    # task-design-meta-write-window：原口径「仅 pending」已放宽到「未落 DONE 的非终态」，
    # 因为 E044 的判定点在 done、而实现期全程处于 claimed/in_review。
    state = store.replay().get(task_id)
    status = getattr(state, "status", None) or "pending"
    if not design_write_allowed(status):
        if status in ("completed", "cancelled"):
            reason = "（终态任务的设计归属已审结，不可改写）"
        elif status == "in_review":
            reason = "（审查进行中，改写设计归属等于换掉被判定对象；请等本轮审查结束）"
        else:
            reason = "（仅 pending / claimed 可写）"
        raise OrchdError(
            ErrorCode.E007,
            f"design 字段写入不允许 {status} 任务：{task_id}{reason}")

    # 派生层唯一落盘点（task-design-tier-persist）：tier 两字段由
    # ``apply_tier_fields`` 按当前 files_to_edit/risk_flags/exception 现算后写入。
    # 与本次显式 ``fields`` 同批落盘，关闭「写了 exception、computed 仍未落盘」
    # 导致 structure 侧 `exception requires design_tier_computed` 恒红的缺口。
    # 顺序：派生字段先写、显式字段后覆盖——exception 的 effective_tier 因此不会被
    # design_tier 声明覆盖。
    derived = apply_tier_fields(
        target,
        files_to_edit=list(target.get("files_to_edit") or []),
        risk_flags=list(target.get("risk_flags") or []),
    )
    target.update(derived)
    target.update(dict(fields))
    written = sorted(set(fields) | set(derived))
    updated = type(master)(raw=raw, source_path=master.source_path)
    master_path = Path(getattr(master, "source_path", None) or
                       (Path(orchd_dir) / "_master.json"))

    intake_lock = intake_lock_acquire(Path(orchd_dir), actor)
    store.acquire_lock()
    try:
        result = amend(orchd_dir, updated, store, reason=reason, scope_task=task_id)
        original = master_path.read_bytes() if master_path.is_file() else None
        _write_text_atomic(
            master_path, json.dumps(raw, ensure_ascii=False, indent=2))
        # D9-1 写即提交：设计元数据写同样收口成一笔提交（否则 main 常驻
        # ``M .orchd/_master.json``，随后 claim 撞 E017）；D9-3 提交失败回滚到
        # 调用前字节，不留「已改未提交」半态。
        _commit_after_design_write(result, master_path, original, reason)
        # D9-3：提交失败已回滚 master（改动不存在）时不落 AMEND 事件，否则
        # store.replay() 与 canonical 分叉。
        if not result.get("commit_rollback"):
            store.append_event(make_event(
                task_id, actor, EVENT_AMEND,
                reason=reason,
                fields=written,
                channel="design",
                rationale="design note/exception 经 amend 持久化（design §7.4）",
            ))
            store.update_checkpoint(store.replay())
    finally:
        store.release_lock()
        intake_lock_release(intake_lock)
    result["master_path"] = str(master_path)
    return result


def _commit_after_design_write(
    result: dict[str, Any],
    master_path: Path,
    original: bytes | None,
    reason: str,
) -> None:
    """设计域 master 写的提交收口（失败回滚；非 main / 无改动不视为失败）。

    Args:
        result: ``amend`` 返回体（就地补 ``commit`` / ``commit_rollback``）。
        master_path: canonical master 路径。
        original: 写盘前字节（``None`` 表示调用前不存在该文件）。
        reason: 本次写入理由（提交信息用）。
    """
    from orchd.gitops import ensure_committed, get_current_branch, get_default_branch

    project_root = master_path.parent.parent
    try:
        current = get_current_branch(project_root)
    except Exception:  # noqa: BLE001 - 非 git 工作树时按「无分支信息」降级
        current = None
    try:
        if current is not None:
            default = get_default_branch(project_root) or "main"
            if current != default:
                result["commit"] = {
                    "performed": False, "reason": "not_on_main", "branch": current,
                }
                return
        commit = ensure_committed(
            project_root, [str(master_path)], f"chore(design): {reason}")
    except Exception as exc:  # noqa: BLE001 - 提交通道异常一律按失败处置
        commit = {"performed": False, "reason": "commit_failed", "error": str(exc)}
    result["commit"] = commit
    commit = result.get("commit") or {}
    if commit.get("performed") is False and commit.get("reason") not in (
            "no_changes", "not_on_main", "not_a_git_repo", "git_unavailable",
            "no_paths"):
        if original is None:
            restored = False
        else:
            try:
                master_path.write_bytes(original)
                restored = True
            except OSError:
                restored = False
        result["commit_rollback"] = {
            "reason": commit.get("reason"),
            "restored": restored,
            "hint": "确认 git 环境后重跑该 design 命令；回滚后改动不存在",
        }


def _task_by_id(master: Any, task_id: str) -> Mapping[str, Any]:
    """从 master 取任务定义；不存在即 ``design_card_missing``。"""
    tasks = (getattr(master, "raw", None) or {}).get("tasks") or []
    for task in tasks:
        if task.get("id") == task_id:
            return task
    raise DesignWriteError("design_card_missing", f"任务不存在：{task_id}")


def task_tier(task: Mapping[str, Any], policy: Any = None) -> str:
    """取任务的有效分级：优先 ``design_tier_effective``，回落到现算 computed。

    ``policy`` 必须与门禁侧（``gate_register`` / ``gate_claim``）用同一份宿主
    策略，否则同一张卡会在两处得出不同档位（历史缺陷：write_note 走无策略的
    默认阈值，gate 走宿主 policy，同一张卡一个 L1 一个 L2）。
    """
    declared = task.get("design_tier_effective") or task.get("design_tier_computed")
    if declared in TIER_ORDER:
        return declared
    from orchd.design.policy import compute_tier

    return compute_tier(list(task.get("files_to_edit") or []),
                        list(task.get("risk_flags") or []),
                        policy)


def write_note(
    orchd_dir: Path,
    master: Any,
    store: Any,
    task_id: str,
    payload: object,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    """``design note`` 写入通道：载体只看有没有 ``design_refs``，不看分级。

    design §7.4 口径（本卡改后）：无 ``design_refs`` 的实现卡一律可写六行码块
    note，L1/L2/L3 同口径；已绑定设计文档的卡按 ``design_note_missing``
    （E059）拒绝，必须改走 ``design link``——否则同一事实两处真源。

    Raises:
        DesignWriteError: 任务缺失（``design_card_missing``）、已带 design_refs、
            或 note 不合法（v1 四段对象在此明确拒绝）。
    """
    task = _task_by_id(master, task_id)
    refs = [r for r in (task.get("design_refs") or []) if isinstance(r, Mapping)]
    if refs:
        from orchd.design.policy import load_policy

        tier = task_tier(task, load_policy(orchd_dir))
        ids = ", ".join(str(r.get("design_id")) for r in refs)
        raise DesignWriteError(
            "design_note_missing",
            f"{task_id} 分级为 {tier} 且已绑定设计文档（design_refs: {ids}）："
            f"载体以文档为准，不得再写 design note，请改走 design link")
    note = build_note(payload)
    return persist_task_fields(
        orchd_dir, master, store, task_id, {"design_note": note},
        reason=reason or f"design note {task_id}")



def write_exception(
    orchd_dir: Path,
    master: Any,
    store: Any,
    task_id: str,
    *,
    requested_tier: str,
    effective_tier_value: str,
    reason: str,
    reviewer_fingerprint: str,
    approved_at: str,
    reason_text: str | None = None,
) -> dict[str, Any]:
    """``design exception`` 写入通道：只允许 L2/L3，经 ``amend`` 持久化。

    同时把 ``design_tier_effective`` 落到 ``exception.effective_tier``（design §10.3）。

    Raises:
        DesignWriteError: 任务缺失、分级为 L1（无需例外）或例外字段不合法（E048/E050）。
    """
    task = _task_by_id(master, task_id)
    computed = task.get("design_tier_computed") or task_tier(task)
    if computed not in TIER_ORDER:
        computed = task_tier(task)
    if computed == "L1":
        raise DesignWriteError(
            "design_tier_downgrade_requires_exception",
            f"{task_id} 分级为 L1：无需降级例外")
    exception = build_exception(
        requested_tier=requested_tier,
        effective_tier_value=effective_tier_value,
        reason=reason,
        reviewer_fingerprint=reviewer_fingerprint,
        approved_at=approved_at,
        computed_tier=computed,
    )
    fields = {
        "design_exception": exception,
        "design_tier_effective": exception["effective_tier"],
        # 显式写入 computed：exception 的合法性判定（structure 的
        # `exception requires design_tier_computed`）读的就是这个落盘字段，
        # 只写 exception 会让降级通道永远被自己的 schema 拒掉。
        # 与 design_exception 同一字段字典 ⇒ 同一次 persist_task_fields ⇒ 原子。
        "design_tier_computed": computed,
    }
    return persist_task_fields(
        orchd_dir, master, store, task_id, fields,
        reason=reason_text or f"design exception {task_id}")


def apply_tier_fields(
    task: Mapping[str, Any],
    *,
    files_to_edit: list[str],
    risk_flags: list[str],
    policy: Any = None,
) -> dict[str, Any]:
    """算出并返回 ``design_tier_computed`` / ``design_tier_effective`` 字段。"""
    from orchd.design.policy import compute_tier

    computed = compute_tier(files_to_edit, risk_flags, policy)
    declared = task.get("design_tier")
    exception = task.get("design_exception")
    return {
        "design_tier_computed": computed,
        "design_tier_effective": effective_tier(computed, declared, exception),
    }


def _shortcircuit_approval_record(
    result: dict[str, Any] | None, approval: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """把设计自动批准结果并入 done 响应；失败写降级留痕，不改调用结果。"""
    if result is not None and approval is not None:
        result["design_auto_approval"] = approval
        if approval.get("status") == "failed":
            guards = result.setdefault("degraded_guards", [])
            if isinstance(guards, list):
                guards.append({
                    "guard": "review_shortcircuit",
                    "code": "E030",
                    "severity": "warning",
                    "status": "failed",
                    "reason": "design_approval_error",
                    "hint": (
                        "熔断已完成并合入，但设计卡 approved 写入失败；请人工补齐 "
                        "design approve 后再展开依赖该设计的实现卡"
                    ),
                    "context": {"command": "done"},
                    "details": [{
                        "reason": "design_approval_error",
                        "error": str(approval.get("error") or ""),
                    }],
                })
    return approval


def approve_design_after_shortcircuit(
    orchd_dir: Any,
    task_def: Mapping[str, Any],
    task_id: str,
    agent_id: str,
    decision: Mapping[str, Any],
    audit_comments: str,
    *,
    main_root: Any = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """熔断收口后为设计卡补写 approved meta（不再另起 reviewer 会话）。

    设计卡的 ``review_shortcircuit`` 免审通过会写作者指纹的 APPROVED，但
    ``design approve`` 只接受非作者 reviewer，实现卡 claim 因而一直 E046。
    本函数只在短路的 merge 成功后调用：仅处理 ``kind=design`` 的任务，
    写 meta 不改正文；重复调用幂等，已由真实 reviewer 批准的设计不覆盖。
    失败不抛异常，返回 ``status=failed`` 供 done 响应留痕。
    """
    if str(task_def.get("kind") or "") != "design" and not task_def.get("design_id"):
        return None
    design_id = str(task_def.get("design_id") or "")
    if not design_id:
        preview = task_id[len("task-"):] if task_id.startswith("task-") else task_id
        design_id = preview
    try:
        from datetime import datetime, timezone

        from orchd.design.check import resolve_document_path
        from orchd.gitops import ensure_committed

        root = Path(main_root) if main_root is not None else Path(orchd_dir).parent
        policy = load_policy(root / ".orchd")
        path = resolve_document_path(root, design_id, policy)
        if not path.is_file():
            raise FileNotFoundError(f"design document missing: {path}")
        text = path.read_text(encoding="utf-8")
        meta = design_meta.parse_meta(text)
        if meta.get("status") == "approved":
            return _shortcircuit_approval_record(result, {
                "status": "already_approved",
                "performed": False,
                "design_id": design_id,
                "path": str(path),
                "approval_source": meta.get("approval_source"),
                "approved_by_fingerprint": meta.get("approved_by_fingerprint"),
            })

        meta["status"] = "approved"
        # 熔断 APPROVED 事件的作者就是实现者；显式留 approval_source，避免
        # 把它误读成普通 reviewer 批准。
        meta["approved_by_fingerprint"] = agent_id
        meta["approved_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        meta["approval_source"] = "review_shortcircuit"
        meta["approval_evidence"] = audit_comments
        write_document(path, design_meta.replace_meta(text, meta), force=True)
        commit = ensure_committed(
            root, [str(path)],
            f"docs(design): approve {design_id} (review_shortcircuit)",
        )
        if commit.get("reason") in ("commit_failed", "commit_timeout"):
            raise OSError(f"design approval commit failed: {commit.get('message') or commit}")
        return _shortcircuit_approval_record(result, {
            "status": "approved",
            "performed": True,
            "design_id": design_id,
            "path": str(path),
            "approval_source": "review_shortcircuit",
            "approved_by_fingerprint": agent_id,
            "source_event_id": decision.get("source_event_id"),
            "changes_requested_count": decision.get("changes_requested_count"),
            "max_attempts": decision.get("max_attempts"),
            "commit": commit,
        })
    except Exception as exc:  # noqa: BLE001 - merge 已完成，失败交给 done 降级留痕
        return _shortcircuit_approval_record(result, {
            "status": "failed",
            "performed": False,
            "design_id": design_id,
            "reason": "design_approval_error",
            "error": f"{type(exc).__name__}: {exc}",
        })


__all__ = [
    "DESIGN_WRITABLE_STATUSES",
    "design_write_allowed",
    "DESIGN_LOCK_NAME",
    "DesignWriteError",
    "EXCEPTION_FIELDS",
    "NOTE_MAX_CHARS",
    "NOTE_SECTIONS",
    "SyncResult",
    "apply_tier_fields",
    "approve_design_after_shortcircuit",
    "build_exception",
    "build_note",
    "design_lock_path",
    "initial_document",
    "persist_task_fields",
    "sync_document",
    "task_tier",
    "validate_note",
    "write_document",
    "write_exception",
    "write_note",
]
