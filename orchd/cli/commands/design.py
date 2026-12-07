"""orchd CLI 路由：``design`` 设计绑定子命令组（task-design-cli-link / design §7）。

命令面 14 个子命令全部在此注册且落地：

- ``new`` / ``init`` / ``adopt`` / ``link`` / ``unlink`` / ``note`` / ``approve`` /
  ``exception`` / ``revise`` / ``sync`` / ``check`` / ``status`` 复用
  :mod:`orchd.design` 域层（meta / policy / service / check）；
- ``scaffold-cards`` 由 :mod:`orchd.design.scaffold` 出提案 +
  :mod:`orchd.design.reconcile` 出 §8.6 报告，**不写 master**；
- ``apply-cards`` 重跑 reconciliation 后经 amend 注册通道落盘（§9.4），
  已存在同 refs 同范围的卡跳过，提案归档到 ``applied/``。

本模块只做参数装配、任务卡读写与 JSON/退出码收口。

写盘纪律（design §7.1 / §7.4）：设计文档经 :func:`orchd.design.service.write_document`
（ExclusiveFileLock + 原子替换）；卡级字段经 :func:`orchd.design.service.persist_task_fields`
（amend 通道）；本模块不直接写 ``_master.json``。

退出码口径（design §7 / §13）：0 成功；1 业务拒绝（含 ``check`` 的 1 档问题）；
2 配置/结构错误（宿主策略、meta 结构、路径不合规）。
"""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchd.cli._util import _find_orchd_dir
from orchd.design import check as design_check
from orchd.design import meta as design_meta
from orchd.design import policy as design_policy
from orchd.design import reconcile as design_reconcile
from orchd.design import scaffold as design_scaffold
from orchd.design import service as design_service
from orchd.spec.confirm_token import file_token

__all__ = ("register",)


# --------------------------------------------------------------------------- #
# 公共上下文
# --------------------------------------------------------------------------- #
def _orchd_dir() -> Path:
    """定位 ``.orchd/``（与其它命令同口径）。"""
    return Path(_find_orchd_dir())


def _project_root() -> Path:
    """项目根 = ``.orchd/`` 的父目录。"""
    return _orchd_dir().parent


def _commit_doc(path: Path, design_id: str, verb: str) -> dict[str, Any]:
    """设计文档写盘收口：仅提交本次写入的该路径（``ensure_committed`` 永不抛、失败降级）。"""
    from orchd.gitops import ensure_committed

    return ensure_committed(_project_root(), [str(path)],
                            f"docs(design): {verb} {design_id}")


def _load_master() -> Any:
    """加载 canonical master（``resolve_master_path_from_dir`` 单一真源）。"""
    from orchd.spec import load_master
    from orchd.worktree.layout.paths import resolve_master_path_from_dir

    return load_master(resolve_master_path_from_dir(_orchd_dir()))


def _load_task_universe() -> list[dict[str, Any]]:
    """任务定义全集 = live master ∪ ``_master-archive.json``（只读视图）。

    收口包的卡会从 live master 迁入归档台账，但 ``status`` 的账本口径仍枚举它们
    （``status --all`` 即 live+归档的量级）。``design status`` 若只看 live master，
    已归档设计卡会从读面消失、迁移审计的 ``audit_only`` 也会与 ``status.summary``
    对不上（历史缺陷：47 vs 1330），故读面按同一宇宙取数。
    """
    from orchd.worktree.layout.paths import resolve_master_path_from_dir

    tasks = list(_load_master().raw.get("tasks") or [])
    seen = {str(task.get("id")) for task in tasks}
    archive = resolve_master_path_from_dir(_orchd_dir()).with_name(
        "_master-archive.json")
    if archive.exists():
        payload = json.loads(archive.read_text(encoding="utf-8"))
        for task in payload.get("tasks") or []:
            task_id = str(task.get("id"))
            if task_id not in seen:
                tasks.append(task)
                seen.add(task_id)
    return tasks


def _store() -> Any:
    """打开当前项目的账本 Store。"""
    from orchd.ledger import Store

    return Store(_orchd_dir())


def _task(master: Any, task_id: str) -> dict[str, Any]:
    """按 id 取任务定义；不存在抛 ``design_card_missing``（§13 E043）。"""
    for task in (getattr(master, "raw", None) or {}).get("tasks") or []:
        if task.get("id") == task_id:
            return task
    raise design_service.DesignWriteError("design_card_missing", f"任务不存在：{task_id}")


def _policy() -> design_policy.DesignPolicy:
    """加载宿主策略（``.orchd/shared/design.json``，缺失走默认值）。"""
    return design_policy.load_policy(_project_root())


def _doc_path(design_id: str, policy: design_policy.DesignPolicy | None = None) -> Path:
    """设计文档绝对路径（``design/<design_id>.md``，路径口径见 E057）。

    只用于**新建**文档（``design init``）：新卡文档恒落 ``design_dir``。读取/更新
    既有文档请用 :func:`_resolve_doc_path`，否则 legacy_root 文档（如
    ``docs/shared-surfaces.md``）会被误判缺失，approve/revise 还会在 ``design/``
    下写出重复副本。
    """
    pol = policy or _policy()
    return _project_root() / pol.doc_path(design_id)


def _resolve_doc_path(design_id: str,
                      policy: design_policy.DesignPolicy | None = None) -> Path:
    """既有设计文档路径：``design_dir`` 优先，缺失时回退 ``legacy_roots``（§12.3）。

    与门禁侧（claim/done 走 :func:`orchd.design.check.design_documents`）同一口径：
    living baseline 保留在 ``docs/`` 而不搬移，CLI 的 status/check/link/approve/
    revise/sync 必须能按同一路径定位，否则同一个文档在门禁里可见、在 CLI 里
    ``design_doc_missing``。
    """
    return design_check.resolve_document_path(
        _project_root(), design_id, policy or _policy())


def _design_id_of(task: dict[str, Any]) -> str:
    """设计卡的设计 id：显式 ``design_id`` 优先，否则由 ``task-<id>`` 去掉前缀。"""
    if task.get("design_id"):
        return str(task["design_id"])
    tid = str(task.get("id") or "")
    return tid[len("task-"):] if tid.startswith("task-") else tid


def _fingerprint() -> str:
    """当前会话指纹（12 位 hex）；未注入会话时为空串。"""
    from orchd.ledger.identity import resolve_session_identity

    return resolve_session_identity()["fingerprint"]


def _now() -> str:
    """审计时间戳（UTC ISO 8601，秒级）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_doc(path: Path) -> str:
    """读设计文档；缺失即 ``design_doc_missing``（E044）。"""
    if not path.is_file():
        raise design_service.DesignWriteError(
            "design_doc_missing", f"设计文档不存在：{path}")
    return path.read_text(encoding="utf-8")


def _refuse(label: str, message: str, *, hint: str = "") -> tuple[dict, int]:
    """业务拒绝（退出码 1）的统一形态。"""
    payload: dict[str, Any] = {
        "ok": False,
        "error": {"code": label, "message": message},
    }
    if hint:
        payload["error"]["hint"] = hint
    return payload, 1


def _ok(payload: dict[str, Any]) -> tuple[dict, int]:
    """成功响应（退出码 0）。"""
    return {"ok": True, **payload}, 0


def _guard(handler: Any) -> Any:
    """把域层异常收敛成 ``(payload, exit_code)``（§7 退出码口径）。

    - :class:`DesignFormatError`（meta/结构不合法）→ ``design_meta_invalid``，退 2；
    - :class:`DesignWriteError`（业务拒绝，如文档已存在 / note 分级不符）→ 原 label，退 1。

    不捕获 :class:`OrchdError`：amend 门禁拒绝（E003/E007）带结构化 details，
    由 CLI 全局兜底输出，语义比再包一层更清楚。
    """

    def wrapper(args: argparse.Namespace) -> tuple[dict, int]:
        try:
            return handler(args)
        except design_meta.DesignFormatError as exc:
            payload, _ = _refuse("design_meta_invalid", str(getattr(exc, "message", exc)))
            return payload, 2
        except design_service.DesignWriteError as exc:
            return _refuse(exc.label, exc.message)

    return wrapper


# --------------------------------------------------------------------------- #
# 子命令实现
# --------------------------------------------------------------------------- #
def _cmd_new(args: argparse.Namespace) -> tuple[dict, int]:
    """``design new``：输出设计卡提案（只读，不写 master、不建文档）。"""
    design_id = args.id
    card = {
        "id": f"task-{design_id}",
        "kind": "design",
        "design_id": design_id,
        "name": args.title,
        "module": args.module,
        "design_tier": args.tier,
        "files_to_edit": [str(_policy().doc_path(design_id))],
    }
    return _ok({
        "command": "design new",
        "dry_run": True,
        "proposal": {
            "schema": "orchd.design-proposal/1",
            "design_id": design_id,
            "title": args.title,
            "tier": args.tier,
            "card": card,
        },
        "next": [
            f"python .orchd/__main__.py design init --task {card['id']}",
            "python .orchd/__main__.py amend --register <proposal.json>",
        ],
    })


def _cmd_init(args: argparse.Namespace) -> tuple[dict, int]:
    """``design init``：在任务 worktree 创建设计文档骨架（默认不覆盖）。"""
    master = _load_master()
    task = _task(master, args.task)
    design_id = _design_id_of(task)
    tier = str(task.get("design_tier_computed") or task.get("design_tier") or "L2")
    path = _doc_path(design_id)
    text = design_service.initial_document(
        design_id, str(task.get("name") or design_id), tier=tier)
    design_service.write_document(path, text, force=args.force)
    return _ok({"command": "design init", "design_id": design_id, "path": str(path)})


def _cmd_adopt(args: argparse.Namespace) -> tuple[dict, int]:
    """``design adopt``：把存量文档登记为设计卡交付物（不重写正文）。"""
    master = _load_master()
    task = _task(master, args.task)
    design_id = _design_id_of(task)
    source = _project_root() / args.path
    text = _read_doc(source)
    try:
        meta = design_meta.parse_meta(text)
        meta["design_id"] = design_id
        meta["adopted"] = True
        meta["cards"] = sorted(meta.get("cards") or [])
        adopted_text = design_meta.replace_meta(text, meta)
    except design_meta.DesignFormatError:
        # 存量文档（§17 直接 adopt 的对象）没有 meta 块：按 §5.4 现场补一份。
        # split_body 对无 meta 文本会抛错，故正文用 normalize_body 自行规范化、meta
        # 块用 render_meta 追加；正文逐字节保持不变（只在末尾补 meta）。
        body = design_meta.normalize_body(text)
        skeleton: dict[str, Any] = {
            "schema": "orchd.design/1",
            "design_id": design_id,
            "title": design_id,
            "status": "draft",
            "version": "0.1.0",
            "content_hash": "sha256:" + "0" * 64,
            "owner": "orchd",
            "tier": str(task.get("design_tier_computed") or "L2"),
            "adopted": True,
            "supersedes": None,
            "superseded_by": None,
            "decisions": [],
            "sections": [],
            "cards": [],
        }
        draft = body + design_meta.render_meta(skeleton)
        skeleton["decisions"] = design_meta.parse_decisions(draft)
        skeleton["sections"] = design_meta.parse_sections(draft)
        skeleton["content_hash"] = design_meta.content_hash(draft)
        adopted_text = body + design_meta.render_meta(skeleton)
    design_service.write_document(source, adopted_text, force=True)
    result = design_service.persist_task_fields(
        _orchd_dir(), master, _store(), args.task,
        {"kind": "design", "design_id": design_id},
        reason=f"design adopt {args.task}（{args.path}）")
    return _ok({
        "command": "design adopt",
        "design_id": design_id,
        "path": str(source),
        "legacy": bool(args.legacy),
        "amended": result.get("amended"),
    })


def _cmd_link(args: argparse.Namespace) -> tuple[dict, int]:
    """``design link``：给实现卡追加 ``design_refs``（同参幂等）。"""
    master = _load_master()
    task = _task(master, args.task)
    doc = _resolve_doc_path(args.design)
    meta = design_meta.parse_meta(_read_doc(doc))
    ref = {
        "design_id": args.design,
        "sections": list(args.sections),
        "decisions": list(args.decisions or []),
        "version": meta.get("version"),
        "content_hash": meta.get("content_hash"),
    }
    refs = [dict(item) for item in (task.get("design_refs") or [])]
    previous = next((i for i, item in enumerate(refs)
                     if item.get("design_id") == args.design), None)
    if previous is not None and refs[previous] == ref:
        return _ok({"command": "design link", "changed": False, "design_refs": refs})
    if previous is None:
        refs.append(ref)
    else:
        refs[previous] = ref
    design_service.persist_task_fields(
        _orchd_dir(), master, _store(), args.task, {"design_refs": refs},
        reason=f"design link {args.task} ← {args.design}")
    return _ok({"command": "design link", "changed": True, "design_refs": refs})


def _cmd_unlink(args: argparse.Namespace) -> tuple[dict, int]:
    """``design unlink``：移除指定 design_id 的 ``design_refs`` 条目。"""
    master = _load_master()
    task = _task(master, args.task)
    refs = [item for item in (task.get("design_refs") or [])
            if item.get("design_id") != args.design]
    changed = len(refs) != len(task.get("design_refs") or [])
    if changed:
        design_service.persist_task_fields(
            _orchd_dir(), master, _store(), args.task, {"design_refs": refs},
            reason=f"design unlink {args.task} ← {args.design}")
    return _ok({"command": "design unlink", "changed": changed, "design_refs": refs})


def _cmd_note(args: argparse.Namespace) -> tuple[dict, int]:
    """``design note``：写六行码块 note（C/W/R/B/F/U，经 amend 持久化）。"""
    raw = Path(args.file).read_text(encoding="utf-8")
    payload: object = raw
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, str):
        payload = parsed
    elif isinstance(parsed, dict):
        payload = parsed
    result = design_service.write_note(
        _orchd_dir(), _load_master(), _store(), args.task, payload)
    return _ok({"command": "design note", "amended": result.get("amended")})


def _has_independent_design_review(store: Any, task_id: str) -> bool:
    """设计卡是否已有独立设计审查记录（REVIEW_SUBMITTED APPROVED 且非作者）。"""
    state = store.replay().get(task_id)
    author = str(getattr(state, "claimed_by", None) or "")
    for event in store._read_ledger_lines(from_line=1):
        if event.get("type") != "REVIEW_SUBMITTED":
            continue
        if event.get("verdict") != "APPROVED":
            continue
        if str(event.get("task_id")) != str(task_id):
            continue
        agent = str(event.get("agent_id") or "")
        if agent and agent != author:
            return True
    return False


def _cmd_approve(args: argparse.Namespace) -> tuple[dict, int]:
    """``design approve``：记录设计卡批准（作者自批拒绝，§13 E050）。"""
    master = _load_master()
    task = _task(master, args.task)
    store = _store()
    fingerprint = _fingerprint()
    # 作者口径取自账本状态（master 任务定义不含 claimed_by，只有 ledger 有）。
    state = store.replay().get(args.task)
    author = str(getattr(state, "claimed_by", None) or task.get("claimed_by") or "")
    if fingerprint and fingerprint == author:
        return _refuse(
            "design_self_approval_forbidden",
            f"{args.task} 的 claimed_by 与当前会话指纹相同：作者不得自批",
            hint="由 done 响应 review_handoff 交接的 reviewer 会话执行 "
                 f"design approve --task {args.task} --evidence <evidence>")
    design_id = _design_id_of(task)
    path = _resolve_doc_path(design_id)
    meta = design_meta.parse_meta(_read_doc(path))
    # §10.2/AC2：L3 设计卡批准前必须有独立设计审查记录（非作者会话提交的
    # APPROVED review）；缺失即 E050。
    if str(meta.get("tier") or "") == "L3" and not _has_independent_design_review(
            store, args.task):
        return _refuse(
            "design_review_required",
            f"{args.task} 为 L3 设计卡，缺少独立设计审查记录，不得 approve",
            hint=("由本会话 spawn 的独立 subagent 先提交 "
                  f"review --task {args.task} --type spec --verdict APPROVED，"
                  "再由该 reviewer 会话执行 design approve"))
    meta["status"] = "approved"
    meta["approved_by_fingerprint"] = fingerprint
    meta["approved_at"] = _now()
    if args.evidence:
        meta["approval_evidence"] = args.evidence
    design_service.write_document(path, design_meta.replace_meta(_read_doc(path), meta),
                                 force=True)
    return _ok({"command": "design approve", "design_id": design_id,
                "status": "approved", "approved_by_fingerprint": fingerprint,
                "commit": _commit_doc(path, design_id, "approve")})


def _cmd_exception(args: argparse.Namespace) -> tuple[dict, int]:
    """``design exception``：记录 L2/L3 降级例外（effective < computed）。"""
    result = design_service.write_exception(
        _orchd_dir(), _load_master(), _store(), args.task,
        requested_tier=args.requested_tier,
        effective_tier_value=args.effective_tier,
        reason=args.reason,
        reviewer_fingerprint=_fingerprint(),
        approved_at=_now(),
        reason_text=f"design exception {args.task}",
    )
    return _ok({"command": "design exception", "amended": result.get("amended"),
                "evidence": args.evidence})


def _cmd_revise(args: argparse.Namespace) -> tuple[dict, int]:
    """``design revise``：递增 minor 版本并回到 draft（正文不动）。"""
    master = _load_master()
    task = _task(master, args.task)
    design_id = _design_id_of(task)
    path = _resolve_doc_path(design_id)
    text = _read_doc(path)
    meta = design_meta.parse_meta(text)
    old_version = str(meta.get("version") or "0.0.0")
    major, minor, *_ = (old_version.split(".") + ["0", "0"])[:3]
    new_version = f"{major}.{int(minor) + 1}.0"
    meta["version"] = new_version
    meta["status"] = "draft"
    meta["revise_summary"] = args.summary
    design_service.write_document(
        path, design_meta.replace_meta(text, meta), force=True)
    return _ok({"command": "design revise", "design_id": design_id,
                "old_version": old_version, "new_version": new_version,
                "summary": args.summary,
                "commit": _commit_doc(path, design_id, "revise")})


def _cmd_sync(args: argparse.Namespace) -> tuple[dict, int]:
    """``design sync``：刷新 meta 的 cards 视图与哈希（正文逐字节不变）。"""
    master = _load_master()
    design_id = args.design
    cards = sorted({
        str(task.get("id")) for task in (master.raw.get("tasks") or [])
        for item in (task.get("design_refs") or [])
        if item.get("design_id") == design_id
    })
    path = _resolve_doc_path(design_id)
    text = _read_doc(path)
    result = design_service.sync_document(text, cards=cards)
    if args.check:
        return _ok({"command": "design sync", "check": True,
                    "changed": result.changed, **result.as_dict(), "cards": cards})
    if result.changed:
        design_service.write_document(path, result.text, force=True)
    return _ok({"command": "design sync", "design_id": design_id,
                "written": result.changed, "cards": cards, **result.as_dict(),
                "commit": (_commit_doc(path, design_id, "sync") if result.changed
                           else {"performed": False, "reason": "no_changes"})})


def _cmd_check(args: argparse.Namespace) -> tuple[dict, int]:
    """``design check``：结构/哈希/引用/分级/card map 校验（0/1/2）。"""
    master = _load_master()
    policy = _policy()
    if args.host:
        problems = design_policy.validate_policy(policy.raw)
        result = design_check.CheckResult(
            ok=not problems,
            exit_code=0 if not problems else 2,
            issues=tuple(design_check.Issue("design_host_policy_invalid", "policy", p)
                         for p in problems),
        )
        payload = {"command": "design check", "host": True, **result.as_dict()}
        return payload, result.exit_code

    target_ids: list[str] = []
    if args.design:
        target_ids = [args.design]
    elif args.task:
        # 目标解析单一真源（task-design-amend-single-source AC1）：实现卡按
        # design_refs 的 design_id 集合检查（一张实现卡可引用多份设计）；无 refs
        # 的实现卡不再误推 design/<task-id>.md（必然 design_doc_missing），改给
        # design_task_not_design_card 业务拒绝并附 design link / note 修复命令；
        # 设计卡（kind=design）行为不变。
        task = _task(master, args.task)
        refs = [str(item.get("design_id"))
                for item in (task.get("design_refs") or [])
                if item.get("design_id")]
        if str(task.get("kind") or "") != "design":
            if not refs:
                tid = str(task.get("id") or args.task)
                return _refuse(
                    "design_task_not_design_card",
                    f"任务 {tid} 是实现卡（kind≠design）且无 design_refs："
                    "没有可直接检查的设计文档",
                    hint=(f"先绑定设计：python .orchd/__main__.py design link "
                          f"--task {tid} --design <design-id> --sections <n>；"
                          f"或补设计说明：python .orchd/__main__.py design note "
                          f"--task {tid} --file <note.json>"),
                )
            target_ids = list(dict.fromkeys(refs))
        else:
            target_ids = [_design_id_of(task)]
    else:
        target_ids = sorted({_design_id_of(t) for t in (master.raw.get("tasks") or [])
                             if t.get("kind") == "design"})

    results = []
    audit_infos: list[dict[str, Any]] = []
    statuses = _task_statuses()
    for design_id in target_ids:
        texts = {}
        path = _resolve_doc_path(design_id, policy)
        if path.is_file():
            texts[design_id] = path.read_text(encoding="utf-8")
        task = next((t for t in (master.raw.get("tasks") or [])
                     if _design_id_of(t) == design_id and t.get("kind") == "design"), {})
        doc_text = texts.get(design_id, "")
        results.append(design_check.check_document(
            doc_text,
            design_id=design_id,
            policy=policy,
            require_card_map=bool(args.strict),
            allow_adopted_exemption=not bool(args.strict),
            risk_flags=task.get("risk_flags") or (),
            files_to_edit=task.get("files_to_edit") or (),
            declared_tier=task.get("design_tier"),
            exception=task.get("design_exception"),
        ) if doc_text else design_check.CheckResult(
            ok=False, exit_code=1,
            issues=(design_check.Issue("design_doc_missing", str(path),
                                       f"设计文档不存在：{path}"),)))
        refs_by_design = {
            design_id: texts[design_id]
        } if design_id in texts else {}
        for task_item in (master.raw.get("tasks") or []):
            design_refs = [item for item in (task_item.get("design_refs") or [])
                           if item.get("design_id") == design_id]
            if design_refs:
                # 终态卡（completed/cancelled）的 version/hash 漂移只是审计信息：
                # 卡已关闭、不再走 claim/done 门禁，stale 引用不应阻断全量 check
                # （task-design-ref-audit-scope）。其余真实缺陷照旧阻断。
                terminal = str(statuses.get(str(task_item.get("id")), "pending")) in (
                    "completed", "cancelled")
                ref_issues = design_check.check_design_refs(
                    design_refs, refs_by_design, require_version=True, terminal=terminal)
                blocking = [issue for issue in ref_issues
                            if issue.label != "design_ref_stale_audit"]
                for issue in ref_issues:
                    if issue.label == "design_ref_stale_audit":
                        audit_infos.append({
                            "severity": "info",
                            "task_id": str(task_item.get("id")),
                            **issue.as_dict(),
                        })
                results.append(design_check.CheckResult(
                    ok=not blocking,
                    exit_code=0 if not blocking else 1,
                    issues=tuple(blocking)))
    combined = design_check.combine(*results) if results else design_check.CheckResult(
        ok=True, exit_code=0)
    # --strict 的 card map / 伞包缺陷走通道 A（E052/E055），与 §13 的
    # manual-action 处置一致；其余 issue 仍按 0/1/2 结果面返回。
    if args.strict:
        design_check.raise_gate_issues(
            issue for issue in combined.issues
            if issue.label in ("design_card_map_invalid", "design_umbrella_gap"))
    payload = {"command": "design check", "designs": target_ids,
               **combined.as_dict(), "infos": audit_infos}
    return payload, combined.exit_code


def _design_visible(task: dict[str, Any], statuses: dict[str, str]) -> bool:
    """设计源可见性：只排除 cancelled（设计卡状态由账本单一决定，缺省即 pending）。"""
    return design_reconcile._design_visible(task, statuses)


def _attach_design_views(row: dict[str, Any], tasks: list[dict[str, Any]],
                         statuses: dict[str, str]) -> dict[str, Any]:
    """补齐设计源视图字段：``umbrellas`` 差异视图与 ``next_action`` 三态。

    meta 解析失败分支同样调用，保证每行视图字段形状一致（失败行按 ``link_cards``
    收口）。未绑定 coupling 的旧行没有 ``cards``，此时伞包 ``covers`` 由 ``None``
    表达 —— 不推断覆盖关系。
    """
    row["umbrellas"] = design_reconcile.umbrella_view(
        tasks, str(row.get("design_id") or ""), statuses,
        cards=row.get("cards") or [])
    row["next_action"] = design_reconcile.next_action(row)
    return row


def _cmd_status(args: argparse.Namespace) -> tuple[dict, int]:
    """``design status``：列出设计卡版本/分级/关联卡/stale + 设计源视图。"""
    tasks = _load_task_universe()
    statuses = _task_statuses()
    rows: list[dict[str, Any]] = []
    for task in tasks:
        if not design_reconcile._is_design_card(task):
            continue
        if not _design_visible(task, statuses):
            continue
        design_id = _design_id_of(task)
        if args.design and design_id != args.design:
            continue
        if args.task and task.get("id") != args.task:
            continue
        path = _resolve_doc_path(design_id)
        row: dict[str, Any] = {
            "design_id": design_id,
            "task_id": task.get("id"),
            # 状态取账本口径（master 无 status 字段；无事件 → pending），
            # 不再恒为 null。
            "status": statuses.get(str(task.get("id")), "pending"),
            "doc": str(path),
            "exists": path.is_file(),
        }
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            try:
                meta = design_meta.parse_meta(text)
            except design_meta.DesignFormatError as exc:
                row["error"] = {"code": exc.label, "message": exc.message}
                rows.append(_attach_design_views(row, tasks, statuses))
                continue
            row.update({
                "version": meta.get("version"),
                "doc_status": meta.get("status"),
                "tier": meta.get("tier"),
                "content_hash": meta.get("content_hash"),
                "hash_ok": design_meta.check_hash(text),
                "cards": meta.get("cards") or [],
            })
        row["linked_cards"] = sorted({
            str(item.get("id")) for item in tasks
            for ref in (item.get("design_refs") or [])
            if ref.get("design_id") == design_id
        })
        row["stale"] = row.get("exists") and row.get("hash_ok") is False
        rows.append(_attach_design_views(row, tasks, statuses))
    return _ok({
        "command": "design status",
        "designs": rows,
        "count": len(rows),
        # 迁移审计面（§12.1/§12.4 S4）：只读清单，供回填取证与 S5 升档判据。
        "migration": design_check.migration_audit(
            _project_root(),
            tasks,
            statuses,
            _policy(),
        ),
    })


def _master_fingerprint() -> tuple[str | None, str]:
    """master 的 (HEAD, 文件哈希)：提案过期检测基准（§9.4）。"""
    from orchd.gitops.query import get_head_commit

    project_root = _project_root()
    return get_head_commit(project_root), design_scaffold.file_hash(
        _load_master().source_path)


def _task_statuses() -> dict[str, str]:
    """master 任务 → 账本状态（缺失时按 pending；replay 失败降级为空表）。"""
    try:
        state = _store().replay()
    except Exception:
        return {}
    return {str(tid): str(getattr(ts, "status", "pending"))
            for tid, ts in (state or {}).items()}


def _design_task(master: Any, design_id: str) -> dict[str, Any]:
    """设计卡任务定义（缺失返回空 dict，source 由此注入提案）。"""
    return next((task for task in (master.raw.get("tasks") or [])
                 if task.get("kind") == "design"
                 and _design_id_of(task) == design_id), {})


def _scaffold_report(proposal: dict[str, Any], master: Any) -> dict[str, Any]:
    """按当前 master 重跑 reconciliation（scaffold 预览与 apply 共用）。"""
    head, fingerprint = _master_fingerprint()
    return design_reconcile.reconcile(
        proposal=proposal,
        existing_tasks=master.raw.get("tasks") or (),
        statuses=_task_statuses(),
        master_head=head,
        master_hash=fingerprint,
    )


def _rebuild_proposal(
    design_id: str, master: Any, *, head: str | None,
    fingerprint: str | None,
) -> dict[str, Any]:
    """按当前设计正文 + master 指纹重生成提案（scaffold 与 apply 重生成共用）。"""
    text = _read_doc(_resolve_doc_path(design_id))
    return design_scaffold.build_proposal(
        design_id=design_id,
        text=text,
        source=_design_task(master, design_id).get("source"),
        master_head=head,
        master_hash=fingerprint,
        policy=_policy(),
    )


def _cmd_scaffold_cards(args: argparse.Namespace) -> tuple[dict, int]:
    """``design scaffold-cards``：card map → 提案 + reconciliation 报告（不写 master）。"""
    design_id = args.design
    master = _load_master()
    head, fingerprint = _master_fingerprint()
    proposal = _rebuild_proposal(design_id, master, head=head, fingerprint=fingerprint)
    report = design_reconcile.reconcile(
        proposal=proposal,
        existing_tasks=master.raw.get("tasks") or (),
        statuses=_task_statuses(),
        master_head=head,
        master_hash=fingerprint,
    )
    out = Path(args.out) if args.out else design_scaffold.default_proposal_path(
        _project_root(), proposal)
    written = False
    if not args.dry_run:
        design_scaffold.write_proposal(out, proposal)
        written = True
    return _ok({
        "command": "design scaffold-cards",
        "design_id": design_id,
        "dry_run": bool(args.dry_run),
        "proposal": proposal,
        "reconciliation": report,
        "out": str(out),
        "written": written,
    })


def _write_register_proposal(project_root: Path, proposal: dict[str, Any],
                             cards: list[dict[str, Any]]) -> Path:
    """把待注册卡写成 amend ``--register`` 任务数组（单任务/数组契约）。"""
    digest = design_scaffold.proposal_hash(proposal)
    path = (project_root / design_scaffold.PROPOSAL_DIR_REL / "register"
            / f"{proposal['design_id']}-{digest}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [design_scaffold.executable_card(card) for card in cards]
    from orchd.ledger import _write_text_atomic
    _write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return path


def _archive_proposal(path: Path, project_root: Path) -> Path:
    """归档提案副本到 ``applied/``（保留原文件以便重跑幂等核对）。"""
    applied = project_root / design_scaffold.PROPOSAL_DIR_REL / design_scaffold.APPLIED_DIRNAME
    applied.mkdir(parents=True, exist_ok=True)
    target = applied / path.name
    if path.is_file() and path.resolve() != target.resolve():
        shutil.copy2(path, target)
    return target


def _cmd_apply_cards(args: argparse.Namespace) -> tuple[dict, int]:
    """``design apply-cards``：重跑 reconciliation 后经 amend 注册通道落卡（§9.4）。"""
    proposal_path = Path(args.proposal)
    proposal = design_scaffold.load_proposal(proposal_path)
    if not args.yes:
        return _refuse(
            "design_apply_confirmation_required",
            "apply-cards 会写入 master，须 --yes 确认（L3 必须）",
            hint=(f"python .orchd/__main__.py design apply-cards "
                  f"--proposal {proposal_path} --yes --reason <理由>"),
        )
    master = _load_master()
    orchd_dir = _orchd_dir()
    project_root = _project_root()
    # AC2（D2）：提案过期（HEAD / master_hash / content_hash 任一漂移）时按当前
    # 事实重生成，而不是报 stale_conflicts 让 agent 手抄新 HEAD。
    head, fingerprint = _master_fingerprint()
    stale_reason = design_scaffold.proposal_stale_reason(
        proposal, master_head=head, master_hash=fingerprint)
    regenerated: dict[str, Any] | None = None
    if stale_reason:
        old = {"base_sha": proposal.get("base_sha") or proposal.get("master_head"),
               "master_hash": proposal.get("master_hash")}
        proposal = _rebuild_proposal(
            proposal["design_id"], master, head=head, fingerprint=fingerprint)
        regenerated = {
            "reason": stale_reason,
            "from": old,
            "to": {"base_sha": proposal.get("base_sha"),
                   "master_hash": proposal.get("master_hash")},
            "out": str(design_scaffold.default_proposal_path(project_root, proposal)),
        }
        design_scaffold.write_proposal(Path(regenerated["out"]), proposal)
    to_register, skipped, blocked = design_reconcile.pending_cards(
        proposal, master.raw.get("tasks") or ())
    base: dict[str, Any] = {
        "command": "design apply-cards",
        "design_id": proposal["design_id"],
        "skipped": skipped,
        **({"regenerated": regenerated} if regenerated else {}),
    }
    # 幂等优先：全部卡已按同 refs 同范围入库时直接跳过，不再拿当前 master
    # 重判过期（注册本身会推进 master，过期检测只约束"待注册"的提案）。
    if not to_register and not blocked:
        return _ok({**base, "applied": False, "registered": [],
                    "reconciliation": None})
    report = _scaffold_report(proposal, master)
    design_reconcile.raise_conflicts(
        report, reason=args.reason, reviewer=_fingerprint())
    report = design_reconcile.annotate_soft(
        report, reason=args.reason, reviewer=_fingerprint())
    base["reconciliation"] = report
    if not to_register:
        return _ok({**base, "applied": False, "registered": []})

    register_path = _write_register_proposal(project_root, proposal, to_register)
    # 注册与写盘完整委托 amend 通道（§7.1/§9.4）：_amend_impl 内部读提案、
    # 追加内存 master、过注册闸门后经 split.amend + persist commit 落 canonical，
    # 并消费已注册提案；本模块不复制任何注册/写盘逻辑。
    from orchd.cli.commands.control import _amend_impl
    from orchd.cli.parser import _build_parser

    reason = str(args.reason or f"design apply-cards {proposal['design_id']}")
    # ``--yes`` 即显式确认；令牌绑定落盘后的注册提案字节，交给 amend 同口径校验。
    token = file_token(register_path)
    amend_args = _build_parser().parse_args(
        ["amend", "--register", str(register_path), "--reason", reason,
         "--confirm-token", token])
    result = _amend_impl(amend_args, list(master.tasks), orchd_dir, master,
                         _store(), "")
    archived = _archive_proposal(
        Path(regenerated["out"]) if regenerated else proposal_path, project_root)
    return _ok({
        **base,
        "applied": True,
        "registered": result.get("new_tasks") or [],
        "amend": {key: result.get(key) for key in
                  ("new_tasks", "updated_tasks", "unchanged_tasks_count",
                   "register_provenance", "commit")},
        "proposal_archive": str(archived),
    })


# --------------------------------------------------------------------------- #
# parser 注册
# --------------------------------------------------------------------------- #
def register(subparsers: argparse._SubParsersAction) -> None:
    """注册 ``design`` 顶层命令与 14 个子命令（design §7 命令面）。"""
    parser = subparsers.add_parser(
        "design",
        help="设计绑定：design new/init/adopt/link/unlink/note/approve/exception/"
             "revise/sync/check/status/scaffold-cards/apply-cards",
    )
    sub = parser.add_subparsers(dest="design_command", metavar="<子命令>")

    new_p = sub.add_parser("new", help="生成设计卡提案（只读，不写 master、不建文档）")
    new_p.add_argument("--id", required=True, help="design_id（= design/<id>.md 文件名）")
    new_p.add_argument("--title", required=True, help="设计标题")
    new_p.add_argument("--module", required=True, help="归属 module id")
    new_p.add_argument("--tier", default="L2", choices=["L1", "L2", "L3"], help="设计分级")
    new_p.add_argument("--dry-run", action="store_true", help="只输出提案（恒不写盘）")
    new_p.set_defaults(func=_guard(_cmd_new))

    init_p = sub.add_parser("init", help="在任务 worktree 创建设计文档骨架")
    init_p.add_argument("--task", required=True, help="设计卡 task id")
    init_p.add_argument("--force", action="store_true", help="覆盖已存在文档")
    init_p.set_defaults(func=_guard(_cmd_init))

    adopt_p = sub.add_parser("adopt", help="把存量文档登记为设计卡交付物")
    adopt_p.add_argument("--task", required=True, help="设计卡 task id")
    adopt_p.add_argument("--path", required=True, help="存量文档仓库相对路径")
    adopt_p.add_argument("--legacy", action="store_true", help="按存量口径登记（不重写正文结构）")
    adopt_p.set_defaults(func=_guard(_cmd_adopt))

    link_p = sub.add_parser("link", help="给实现卡追加 design_refs")
    link_p.add_argument("--task", required=True, help="实现卡 task id")
    link_p.add_argument("--design", required=True, help="design_id")
    link_p.add_argument("--sections", nargs="+", required=True, help="引用的 section id")
    link_p.add_argument("--decisions", nargs="*", help="引用的 decision id")
    link_p.set_defaults(func=_guard(_cmd_link))

    unlink_p = sub.add_parser("unlink", help="移除 design_refs 条目")
    unlink_p.add_argument("--task", required=True, help="实现卡 task id")
    unlink_p.add_argument("--design", required=True, help="design_id")
    unlink_p.set_defaults(func=_guard(_cmd_unlink))

    note_p = sub.add_parser("note", help="写 design_note 六行码块（C/W/R/B/F/U）")
    note_p.add_argument("--task", required=True, help="实现卡 task id")
    note_p.add_argument("--file", required=True,
                        help="六行块文本（或 JSON {\"text\": \"C: ...\"}）")
    note_p.set_defaults(func=_guard(_cmd_note))

    approve_p = sub.add_parser("approve", help="记录设计卡批准（作者自批拒绝）")
    approve_p.add_argument("--task", required=True, help="设计卡 task id")
    approve_p.add_argument("--evidence", help="批准证据说明")
    approve_p.set_defaults(func=_guard(_cmd_approve))

    exception_p = sub.add_parser("exception", help="记录 L2/L3 降级例外")
    exception_p.add_argument("--task", required=True, help="L2/L3 实现卡 task id")
    exception_p.add_argument("--requested-tier", required=True,
                             choices=["L1", "L2", "L3"], help="申请下调到的分级")
    exception_p.add_argument("--effective-tier", required=True,
                             choices=["L1", "L2", "L3"], help="实际生效分级（须低于 computed）")
    exception_p.add_argument("--reason", required=True, help="下调理由")
    exception_p.add_argument("--evidence", help="证据（JSON 路径或说明）")
    exception_p.set_defaults(func=_guard(_cmd_exception))

    revise_p = sub.add_parser("revise", help="递增 minor 版本并进入 draft")
    revise_p.add_argument("--task", required=True, help="设计卡 task id")
    revise_p.add_argument("--summary", required=True, help="修订摘要")
    revise_p.set_defaults(func=_guard(_cmd_revise))

    sync_p = sub.add_parser("sync", help="刷新文档 cards 视图与哈希（正文不变）")
    sync_p.add_argument("--design", required=True, help="design_id")
    sync_p.add_argument("--check", action="store_true", help="只报告是否需要刷新")
    sync_p.set_defaults(func=_guard(_cmd_sync))

    check_p = sub.add_parser("check", help="校验结构/哈希/引用/分级/card map/宿主策略")
    check_p.add_argument("--task", help="按任务定位设计文档")
    check_p.add_argument("--design", help="按 design_id 校验")
    check_p.add_argument("--host", action="store_true", help="只校验宿主 design.json")
    check_p.add_argument("--strict", action="store_true", help="连 card map 一并严格校验")
    check_p.set_defaults(func=_guard(_cmd_check))

    status_p = sub.add_parser("status", help="列出设计卡版本/分级/关联卡/stale")
    status_p.add_argument("--design", help="只看某个 design_id")
    status_p.add_argument("--task", help="只看某个 task id")
    status_p.add_argument("--json", action="store_true", help="JSON 输出（默认即 JSON）")
    status_p.set_defaults(func=_guard(_cmd_status))

    scaffold_p = sub.add_parser(
        "scaffold-cards", help="从 card map 生成提案 + reconciliation 报告（不写 master）")
    scaffold_p.add_argument("--design", required=True, help="design_id")
    scaffold_p.add_argument("--dry-run", action="store_true", help="只输出提案与报告")
    scaffold_p.add_argument("--out", help="提案输出路径")
    scaffold_p.set_defaults(func=_guard(_cmd_scaffold_cards))

    apply_p = sub.add_parser(
        "apply-cards", help="重跑 reconciliation 后经 amend 注册提案卡")
    apply_p.add_argument("--proposal", required=True, help="提案 JSON 路径")
    apply_p.add_argument("--yes", action="store_true", help="确认执行（L3 必须）")
    apply_p.add_argument("--reason", help="执行理由（soft 冲突确认/审计留痕）")
    apply_p.set_defaults(func=_guard(_cmd_apply_cards))
