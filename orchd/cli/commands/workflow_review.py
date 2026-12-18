from __future__ import annotations
from pathlib import Path
from typing import Any
from orchd.errors import ErrorCode, OrchdError
from orchd.contracts.events import STATUS_COMPLETED, STATUS_IN_REVIEW
from orchd.cli._util import _find_orchd_dir, _resolve_text_arg
from orchd.contracts.task_schema import ID_FIELD, PHASE_FIELD
from orchd.cli.identity import _identity_warning, _require_agent_id
from orchd.contracts.responses import (
    COMMENTS_KEY, COUNT_KEY, DONE_KEY, ERROR_KEY, HINT_KEY, MESSAGE_KEY,
    TASK_ID_KEY, VERDICT_KEY,
)
from orchd.cli.commands.workflow_done_gates import HANDOFF_REF_KEY, _budget_done_result

def _wrap(name):
    def call(*a, **k):
        from orchd.cli.commands import workflow as _m
        return getattr(_m, name)(*a, **k)
    return call

_handoff_summary = _wrap("_handoff_summary")

def _attach_review_handoff(
    result: dict[str, Any],
    store: Any,
    orchd_dir: Path,
    task_def: dict[str, Any] | None,
    task_id: str,
    master: Any,
    review_created: dict[str, Any] | None = None,
    apply_budget: bool = True,
) -> None:
    """done / spec APPROVED 成功后挂 ``review_handoff``（交接失败只降级，不改提交语义）。

    two_phase 的 spec APPROVED 分支只写 REVIEW_READY(code)、不会再次 done，故由
    review 提交侧以 ``review_created={"type": "code"}`` 显式调用本函数补挂 code
    阶段交接；身份仍由引擎 mint（parent=最后一次 DONE 的 session_id），prompt
    仍由引擎渲染，lineage 硬门口径不变。

    task-review-handoff-engine AC1 / AC6 + P4：mint 审查会话、渲染 prompt 后
    **自动落盘**完整交接（``<runtime>/handoff/<task>-<phase>.json``）；对话响应只给
    路径与摘要（含 ``ref`` 供二次取回），完整对象不进入对话负载。任何环节失败
    （渲染/持久化/超阈值落盘）都收敛为结构化 ``error``，调用方 fail-closed，done 不变失败。

    Args:
        result: done 响应（原地并入 ``review_handoff`` / ``return_budget``）。
        store: 账本 Store（取最后一次 DONE 的 session_id 作 lineage 父）。
        orchd_dir: ``<项目>/.orchd``（mint 审查会话的 runtime 根）。
        task_def: 任务定义（取 files_to_edit 组审查清单）；None 时按空定义降级。
        task_id: 任务 id。
        master: 已加载的 master（取 shared 上下文；缺失按 None 处理）。
        review_created: 显式阶段信封；None 表示沿用 done 响应的 ``review_created``。
            非 None 时即使响应无 ``done`` 键也执行（review 提交路径专用）。
        apply_budget: 是否执行 done 专用的超阈值引用化；review 提交路径传 False。
    """
    explicit_phase = review_created is not None
    effective_review_created = (
        review_created if explicit_phase else result.get("review_created")
    )
    if not (result.get(DONE_KEY) or explicit_phase):
        return
    try:
        # import 也必须在 try 内：DONE 已落账，模块导入失败同样只能降级，
        # 不得把 done 翻成失败（AC6）。
        from orchd.review.handoff import (
            build_review_handoff,
            persist_artifact,
            persist_review_handoff,
            review_phase_of,
        )

        handoff = build_review_handoff(
            store,
            orchd_dir,
            task_def or {},
            task_id,
            project_root=orchd_dir.parent,
            review_created=effective_review_created,
            shared=getattr(master, "shared", None),
        )
        if not handoff.get(ERROR_KEY):
            phase = review_phase_of(effective_review_created)
            stored = persist_review_handoff(handoff, orchd_dir, task_id, phase)
            if stored.get("path"):
                view = _handoff_summary(handoff, stored["path"])
                view["persisted"] = True
                view["read_cmd"] = (
                    f"python .orchd/__main__.py status --handoff {task_id} "
                    f"--handoff-phase {view[PHASE_FIELD]}"
                )
                # 摘要永远不含 prompt/token；完整对象另存 artifacts，给 ref 二次取回。
                artifact = persist_artifact(handoff, orchd_dir, "handoff", task_id)
                if artifact.get("ref"):
                    view["ref"] = artifact["ref"]
                    view[HINT_KEY] = (
                        "把 path 文件里的 prompt 原样交给当前会话 spawn 的独立 subagent；"
                        "完整对象也可按 ref 二次取回"
                    )
                handoff = view
            else:
                handoff["persist"] = stored
    except Exception as exc:  # noqa: BLE001 —— done 已落账，交接异常一律降级
        handoff = {
            ERROR_KEY: {
                "code": "review_handoff_failed",
                "reason": "unexpected_exception",
                MESSAGE_KEY: f"{type(exc).__name__}: {exc}",
                HINT_KEY: "done 已成功；交接生成失败，请人工取号后再领审并核对 lineage",
            }
        }
    result["review_handoff"] = handoff
    if isinstance(handoff, dict):
        # 顶层稳定句柄：即使 review_handoff 被预算裁剪，调用方仍能按 ref 取回完整交接。
        ref = handoff.get("ref")
        if ref:
            result[HANDOFF_REF_KEY] = ref
    if apply_budget:
        _budget_done_result(result, orchd_dir, task_id)

def _cmd_review_show(args) -> dict:
    """只读回看任务全部历史审查意见（task-review-comments-readback）。
    与 --verdict 互斥（同时提供直接拒绝）；不写任何事件、不改任务状态、
    不要求会话身份；completed（含归档）与无意见任务均可调用（无意见返回空列表）。
    --type 在回看模式下不作过滤（回看全部历史）。
    """
    from orchd.ledger import Store
    from orchd.cli import _load_tasks
    from orchd.review import extract_declaration_history, extract_review_history
    if getattr(args, "verdict", None) is not None:
        raise OrchdError(
            ErrorCode.E007,
            "--show 与 --verdict 只能二选一",
            [{"arguments": ["--show", "--verdict"]}],
        )
    tasks, orchd_dir, _ = _load_tasks()
    task_map = {t.get(ID_FIELD, ""): t for t in tasks}
    if task_map.get(args.task) is None:
        raise OrchdError(
            ErrorCode.E005,
            f"task '{args.task}' not found in master",
            [{TASK_ID_KEY: args.task,
              HINT_KEY: f"任务 {args.task} 在 _master.json 中不存在，检查 id 拼写或注册"}],
        )
    store = Store(orchd_dir)
    event_id = getattr(args, "event", None)
    if event_id:
        from orchd.review import find_review_submitted
        found = find_review_submitted(store, args.task, event_id)
        if found["degraded"]:
            raise OrchdError(
                ErrorCode.E030,
                "review --show --event 回读降级：账本或归档不可读",
                found["degraded"],
            )
        if not found["found"]:
            raise OrchdError(
                ErrorCode.E005,
                f"event '{event_id}' not found for task '{args.task}'",
                [{"arguments": ["--event"],
                  HINT_KEY: "该 event_id 不属于此任务、写错或账本中不存在；"
                            "本任务全部轮次可用 review --show --task <id> 查看"}],
            )
        event = found["event"] or {}
        return {
            TASK_ID_KEY: args.task,
            COMMENTS_KEY: event.get("comments", ""),
            COUNT_KEY: 1,
            "event": event,
        }
    history = extract_review_history(store, args.task)
    declarations = extract_declaration_history(store, args.task)
    return {
        TASK_ID_KEY: args.task,
        COMMENTS_KEY: history,
        COUNT_KEY: len(history),
        "declarations": declarations,
    }

def _cmd_review_heartbeat(args) -> dict:
    """刷新审查租约心跳（task-claim-lease-heartbeat）。
    只更新 session runtime 的 ``review_heartbeat_at`` / ``last_seen``，**不写
    账本事件、不提交审查结论**；租约派生据此避免「长时间读文件」被误判 stale。
    ``holds_review_claim`` 是 best-effort 回显（非门禁）。
    """
    from orchd.ledger import Store
    from orchd.ledger.session import session_heartbeat
    orchd_dir = _find_orchd_dir()
    result = session_heartbeat(orchd_dir, review=True)
    result[TASK_ID_KEY] = args.task
    holds = False
    try:
        state = Store(orchd_dir).replay()
        ts = state.get(args.task)
        holds = bool(
            ts is not None
            and getattr(ts, "status", None) == STATUS_IN_REVIEW
            and getattr(ts, "review_claimed_session", None) == result["session_id"]
        )
    except Exception:
        holds = False
    result["holds_review_claim"] = holds
    return result

def _cmd_review(args) -> dict:
    from orchd.cli import _load_tasks
    from orchd.cli import _maybe_archive_ideas
    from orchd.cli._util import _preimport_archive_deps
    """提交审查结果（spec review 或 code review）。
    CLI 参数: args.task（必需）、args.type（spec/code）、
    args.verdict（APPROVED/CHANGES_REQUESTED）、
    args.comments / args.comments_file（可选，二选一）。agent 身份由引擎自动按
    宿主注入的 ORCHD_SESSION_ID 派生（session-id-fingerprint），不再有 --agent。
    返回: 审查事件信息。
    """
    from orchd.ledger import Store
    from orchd.review import review_submit
    if getattr(args, "reclaim", False) and (
        getattr(args, "verdict", None) is not None
        or getattr(args, "show", False) or getattr(args, "heartbeat", False)
    ):
        raise OrchdError(
            ErrorCode.E007,
            "--reclaim 与 --verdict/--show/--heartbeat 互斥",
            [{"arguments": ["--reclaim", "--verdict", "--show", "--heartbeat"]}],
        )
    if getattr(args, "heartbeat", False):
        return _cmd_review_heartbeat(args)
    if getattr(args, "show", False):
        return _cmd_review_show(args)
    if getattr(args, "reclaim", False):
        tasks, orchd_dir, _ = _load_tasks()
        task_map = {t.get(ID_FIELD, ""): t for t in tasks}
        if task_map.get(args.task) is None:
            raise OrchdError(
                ErrorCode.E005,
                f"task '{args.task}' not found in master",
                [{TASK_ID_KEY: args.task, HINT_KEY: f"任务 {args.task} 在 _master.json 中不存在"}],
            )
        from orchd.review.reclaim import reclaim_review
        store = Store(orchd_dir)
        agent = _require_agent_id(orchd_dir)
        return reclaim_review(
            store, agent_id=agent, task_id=args.task, project_root=orchd_dir.parent
        )
    if getattr(args, "verdict", None) is None:
        raise OrchdError(
            ErrorCode.E007,
            "必须提供 --verdict（提交模式），或改用 --show 只读回看",
            [{"arguments": ["--verdict", "--show"]}],
        )
    comments = _resolve_text_arg(
        args.comments, args.comments_file, "--comments", "--comments-file",
        required=False,
    )
    # AC4（设计 ⑫）：审查输出 schema **双向校验**——结构非法（缺字段/未知字段/类型错）
    # 与语义不可能（APPROVED 却带 items、coverage 为空）都直接拒绝，并给可执行修复命令；
    # 不进入人恢复流程（不写事件、不落审查记录）。错误码用 E003（schema 校验），
    # 不动 E007/E010/E017/E020/E039/E014/E016 的既有判据（AC3 冻结）。
    from orchd.gate import validate_review_output
    _schema_gaps = validate_review_output(
        {
            TASK_ID_KEY: args.task,
            VERDICT_KEY: args.verdict,
            COMMENTS_KEY: comments or "",
            PHASE_FIELD: args.type or "code",
        }
    )
    if _schema_gaps:
        raise OrchdError(
            ErrorCode.E003,
            "审查输出 schema 非法：已拒绝（按 fix_command 修正后重试）",
            [gap.as_dict() for gap in _schema_gaps],
        )
    tasks, orchd_dir, master = _load_tasks()
    task_map = {t.get(ID_FIELD, ""): t for t in tasks}
    if task_map.get(args.task) is None:
        raise OrchdError(
            ErrorCode.E005,
            f"task '{args.task}' not found in master",
            [{TASK_ID_KEY: args.task,
              HINT_KEY: f"任务 {args.task} 在 _master.json 中不存在，检查 id 拼写或注册"}],
        )
    store = Store(orchd_dir)
    agent_id = _require_agent_id(orchd_dir)
    # 终态归档依赖预导入（task-review-archive-selfdelete-fix AC1）：review_submit
    # 成功（code APPROVED）会终态回收任务 worktree，连带删除本进程 orchd 源码
    # 目录；归档唯一懒加载点 orchd.ideas 必须在源码尚存时绑定进 sys.modules，
    # 否则回收后再导入即 ModuleNotFoundError（归档静默失效）。预导入失败不阻断
    # ——_maybe_archive_ideas 的子进程兜底会接管。
    _preimport_archive_deps()
    result = review_submit(
        store, tasks, agent_id=agent_id, task_id=args.task,
        review_type=args.type, verdict=args.verdict, comments=comments,
        project_root=orchd_dir.parent,
        rework_scope=getattr(args, "rework_scope", None),
    )
    warning = _identity_warning(agent_id, orchd_dir)
    if warning:
        result["warning"] = warning
    # 任务进入终态后自动触发 IDEAS 归档（best-effort，用户无感）
    if result.get("task_status") == STATUS_COMPLETED:
        result["ideas_archive"] = _maybe_archive_ideas(orchd_dir)
    # two_phase：spec APPROVED 只写 REVIEW_READY(code)，不会再次 done，
    # 故在此按 done 同款链路补挂 code 阶段交接（引擎 mint 身份 + 渲染 prompt +
    # 落盘 <task>-code.json）。review 响应不走 done 专用的预算引用化。
    if result.get("next_review") == "code":
        _attach_review_handoff(
            result, store, orchd_dir, task_map.get(args.task), args.task, master,
            review_created={"type": "code"},
            apply_budget=False,
        )
    return result
