"""lifecycle core verify 域 — verify_command 执行与 E014 构造。

来源：``orchd/onboard/lifecycle/core.py（1336 行）``（W6-C6 纯搬移）。

覆盖 done 侧 lock-out verify（含假失败消除）与审查侧 ``rerun_verify_at_head``
（注解而非门禁：失败/超时一律降级为记录，不抛）。``_current_head`` 与
``_verify_output_summary`` 是本域的模块级绑定，补丁键随落点迁移。

task-verify-budget-unify：预算单一真源 = :class:`orchd.verify.planner.VerifyPlan`。
done 先取 plan（tier/targets/budget/reason），verify 记录落 plan 摘要；review 复跑
沿用 DONE 存证里的同一份 plan 预算（删除旧的 ``min(..., rerun_timeout_s)`` 硬顶）。
无 plan 的旧存证回退任务级/政策默认预算并**记 degraded**，不静默。
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from orchd import policy
from orchd.errors import ErrorCode, OrchdError
from orchd.gitops_ops import (
    decode_subprocess_output as _decode_subprocess_output,
    verify_output_summary as _verify_output_summary,
)
from orchd.ledger import Store
from orchd.review import find_last_done_event as _find_last_done_event


# 模块级常量：迁移自 orchd/onboard.py（原行号 120-123）。
# 真源 = ``orchd/policy`` 注册表（task-policy-limits-wire）：本域只保留同名绑定，
# 供既有测试与重导出面继续按名取用；数值一律经注册表读取，禁止就地写字面量。
_VERIFY_TIMEOUT = int(policy.value("verify.timeout_s"))


_FULL_REGRESSION_TIMEOUT = int(policy.value("verify.full_regression_timeout_s"))


#: 失败诊断里的输出预览长度（展示面截断，不是执行预算；集中为具名常量，
#: 避免调用点出现裸数字被阈值扫描误判）。
_PREVIEW_STDOUT_BYTES = 300
_PREVIEW_STDERR_BYTES = 500


def _selection_enabled() -> bool:
    """灰度开关 ``verify.selection``（policy switch，缺省 0 = 全量执行）。"""
    return policy.value("verify.selection") >= 1


def _resolve_verify_budget(task_def: dict[str, Any]) -> tuple[int, str]:
    """解析本次 verify 预算（秒）及其来源。

    任务级 ``verify_timeout_seconds`` 优先（超出政策默认时已由 waiver 通道绑定，
    视为政策内预算），缺失回退注册表 ``verify.timeout_s``。返回的来源标签写入
    plan 摘要与 review 降级记录，避免「预算从哪来」只能靠猜。

    Returns:
        ``(预算秒, 来源)``，来源取 ``task`` / ``policy_default``。
    """
    explicit = task_def.get("verify_timeout_seconds")
    if explicit:
        return int(explicit), "task"
    return _VERIFY_TIMEOUT, "policy_default"


def _verify_target_count(verify_command: str) -> int:
    """verify_command 里 pytest 目标文件数（预算递增的计数口径）。

    与 E039 同源（:func:`orchd.shared_entries.verify_command_test_targets`）：目标解析
    只认 pytest 段内的 ``tests/*.py``，``--basetemp`` / 收窄项取值已剥离——两处若各写
    一份解析，「门禁数了 6 个目标、预算按 3 个算」就会静默漂移。
    """
    from orchd.shared_entries import verify_command_test_targets

    try:
        return len(verify_command_test_targets(verify_command))
    except Exception:  # noqa: BLE001 - 解析故障按单目标（不放大预算）
        return 1


def _verify_budget_for_targets(base_budget: int, targets: int) -> int:
    """按目标数递增的 verify 预算：``min(硬顶, 基础 + 增量 × (目标数 - 1))``。

    task-contract-format-single（D3）：固定 120s 对多文件定向 verify 偏紧（第 3 卡实测
    6 文件 ≈ 55s，但 11 文件达 257s），对单目标又过宽。故预算随目标数增长：

    - 第 1 个目标只吃基础预算（单文件 verify 行为零变化，既有 ``verify.timeout_s``
      消费口径不变）；
    - 每多 1 个目标加 ``verify.budget_per_target_s``；
    - 结果封顶 ``verify.budget_hard_cap_s``——递增不是「无限放宽」，超长 verify 仍应
      定向化而不是靠涨预算过关。

    两个默认值都在 :data:`orchd.policy.limits.LIMITS`（不在本模块写裸常量）。
    """
    per_target = int(policy.value("verify.budget_per_target_s"))
    hard_cap = int(policy.value("verify.budget_hard_cap_s"))
    extra = max(0, int(targets) - 1)
    return max(0, min(hard_cap, int(base_budget) + per_target * extra))


def _plan_coverage_sha(plan: Any) -> str:
    """plan 覆盖面的稳定指纹（**不含**执行证据）。

    collect-only 执行证据由 ``task-e039-plan-coverage`` 接入；本卡只保证同一任务
    在 done / review 两侧看到同一份「要覆盖什么」的摘要，故指纹只由 tier /
    targets / 解析出的选择面构成。
    """
    payload = {
        "tier": plan.tier,
        "targets": list(plan.targets),
        "selections": [
            {
                "paths": list(selection.paths),
                "keywords": list(selection.keywords),
                "markers": list(selection.markers),
                "deselected": list(selection.deselected),
                "ignored": list(selection.ignored),
                "ignore_globs": list(selection.ignore_globs),
            }
            for selection in plan.selections
        ],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _plan_summary(
    plan: Any,
    *,
    budget: int,
    budget_source: str,
    waiver: str | None,
    selection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """VerifyPlan → DONE 存证里的 plan 摘要（review 复跑直接回读这一份）。"""
    summary: dict[str, Any] = {
        "tier": plan.tier,
        "targets": list(plan.targets),
        "budget": budget,
        "reason": plan.reason,
        "shared_entries": list(plan.shared_entries),
        "coverage_sha": _plan_coverage_sha(plan),
        "budget_source": budget_source,
    }
    if waiver:
        summary["waiver"] = waiver
    if selection is not None:
        summary["selection"] = selection
    return summary


def _proof_sha(plan: Any) -> str | None:
    """coverage proof 的稳定指纹（node id 排序后摘要；无证据时 ``None``）。"""
    proof = getattr(plan, "coverage_proof", None)
    if proof is None or not proof.ok:
        return None
    blob = json.dumps(sorted(proof.node_ids), ensure_ascii=False,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _selection_summary(
    mode: str,
    plan: Any,
    *,
    targets: tuple[str, ...] = (),
    coverage_sha: str | None = None,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    """DONE 存证里的 selection 摘要（mode / tier / targets / coverage_sha / reason）。"""
    return {
        "mode": mode,
        "tier": getattr(plan, "tier", None),
        "targets": list(targets),
        "coverage_sha": coverage_sha,
        "fallback_reason": fallback_reason,
    }


def _select_verify_command(
    verify_cmd: str,
    plan: Any,
    project_root: Path | None,
) -> tuple[str, dict[str, Any]]:
    """按 ``verify.selection`` 与 :class:`VerifyPlan` 决定本次实际执行面（§7.4）。

    fail-closed：只有 ``tier=targeted`` + coverage proof 成功且无缺口 +
    无未识别选项 + targets 全部存在 + 结构化重建成功时才缩面；其余一律返回原始
    ``verify_command`` 并记 ``fallback_reason``。

    Returns:
        ``(要执行的命令, selection 摘要)``。
    """
    if not _selection_enabled():
        return verify_cmd, _selection_summary(
            "full", plan, fallback_reason="policy_off")

    tier = getattr(plan, "tier", None)
    if tier != "targeted":
        reason = ("shared_entry" if tier == "shared"
                  else str(getattr(plan, "reason", "") or "tier_full"))
        return verify_cmd, _selection_summary(
            "full", plan, fallback_reason=reason)

    if getattr(plan, "unknown_options", ()):
        return verify_cmd, _selection_summary(
            "full", plan, fallback_reason="unknown_options")

    targets = tuple(getattr(plan, "targets", ()) or ())
    if not targets:
        return verify_cmd, _selection_summary(
            "full", plan, fallback_reason="no_targets")

    proof = getattr(plan, "coverage_proof", None)
    if proof is None or not proof.ok:
        return verify_cmd, _selection_summary(
            "full", plan, fallback_reason="no_coverage_proof")

    from orchd.verify.coverage import coverage_gaps

    gaps = coverage_gaps(proof, targets)
    if gaps:
        return verify_cmd, _selection_summary(
            "full", plan, fallback_reason="coverage_gap:" + ",".join(gaps))

    missing = [
        target for target in targets
        if project_root is None or not (Path(project_root) / target).is_file()
    ]
    if missing:
        return verify_cmd, _selection_summary(
            "full", plan, fallback_reason="target_missing:" + ",".join(missing))

    from orchd.verify.selection import rebuild_pytest_command

    rebuilt = rebuild_pytest_command(verify_cmd, targets)
    if rebuilt is None:
        return verify_cmd, _selection_summary(
            "full", plan, fallback_reason="parse_failed")

    return rebuilt, _selection_summary(
        "targeted", plan, targets=targets, coverage_sha=_proof_sha(plan))


def _build_verify_plan(
    task_def: dict[str, Any],
    task_id: str,
    project_root: Path | None,
    *,
    budget: int,
) -> Any:
    """按任务声明构造 :class:`orchd.verify.planner.VerifyPlan`。

    改动集取 ``files_to_edit ∪ exempt_files``（任务声明即本次交付面）。
    ``verify.selection=1`` 且候选 tier 为 ``targeted`` 时补跑 collect-only 取
    coverage proof（A3）；其余情形保持 ``collect=False``，不增加 done 开销。
    """
    from orchd.verify.planner import TIER_TARGETED, plan_verify

    changed = [
        str(item)
        for item in (
            list(task_def.get("files_to_edit") or [])
            + list(task_def.get("exempt_files") or [])
        )
    ]
    verify_command = str(task_def.get("verify_command") or "")
    common = {
        "budget": budget,
        "cwd": str(project_root) if project_root is not None else None,
    }
    plan = plan_verify(changed, verify_command, collect=False, **common)
    if _selection_enabled() and plan.tier == TIER_TARGETED:
        # 只有可能缩面的 targeted 才付 collect-only 的成本；shared / full 直接全量。
        plan = plan_verify(changed, verify_command, collect=True, **common)
    return plan


def _plan_message_suffix(plan: dict[str, Any] | None) -> str:
    """E014 message 的 plan 摘要（tier / targets 数 / budget / reason）。

    无 plan（旧调用面 / 直接构造错误做单测）时返回空串，保持历史消息形状。
    """
    if not plan:
        return ""
    targets = plan.get("targets") or []
    return (
        f"（plan={plan.get('tier') or '-'}, targets={len(targets)}, "
        f"budget={plan.get('budget') or '-'}s, "
        f"reason={plan.get('reason') or '-'}）"
    )


def _plan_error_details(
    plan: dict[str, Any] | None,
    task_id: str,
) -> dict[str, Any]:
    """E014 details 的 plan 段 + waiver 申请通道（单一生成源）。"""
    plan = plan or {}
    return {
        "plan": plan,
        "plan_tier": plan.get("tier"),
        "plan_targets": len(plan.get("targets") or []),
        "plan_budget": plan.get("budget"),
        "plan_reason": plan.get("reason"),
        "waiver_command": (
            "orchd policy waive --kind verify_budget "
            f"--target {task_id} --reason <理由>"
        ),
    }


def _enforce_verify_budget_waiver(
    orchd_dir: Path,
    task_def: dict[str, Any],
    requested: int,
    default: int,
) -> str | None:
    """task-waiver-ledger：verify 预算扩展强绑定 waiver。

    当任务级 ``verify_timeout_seconds`` 超过注册表默认值时，任务定义必须带一条
    有效 ``verify_budget`` waiver id（``task_def["verify_timeout_waiver"]``），
    否则 E007。默认值内（或未设置）不触发，保证无 waiver 时行为与现状一致。

    Returns:
        生效的 waiver id；未超默认值时为 None（调用方据此写 plan 摘要留痕）。
    """
    if requested <= default:
        return None
    waiver_id = task_def.get("verify_timeout_waiver")
    if not waiver_id:
        raise OrchdError(
            ErrorCode.E007,
            "verify_budget_requires_waiver: "
            f"verify_timeout_seconds={requested} 超过注册表默认 {default}，"
            "须在任务定义中声明 verify_timeout_waiver=<id>"
            "（orchd policy waive --kind verify_budget --target <task> --reason <理由>）",
            [{"task_id": task_def.get("id"), "requested": requested,
              "default": default}],
        )
    from orchd import policy as _policy

    _policy.require_valid(
        orchd_dir,
        waiver_id,
        kind="verify_budget",
        apply_command_hint="orchd policy waive --kind verify_budget ...",
    )
    return str(waiver_id)


def _current_head(project_root: Path | None) -> str | None:
    """best-effort 取当前 HEAD sha（verify 记录的**同源锚**）。

    task-review-verify-at-head：DONE 存证与「按 HEAD 复跑」记录都带本值，
    两侧比对才判得出「存证与所审内容是否同源」。取锚失败（非 git 仓库 / git
    不可用）返回 None——**不得因此阻断 done**：锚缺失时比对侧 fail-open，
    行为退化为改动前，比把整条 done 打崩更安全。

    Args:
        project_root: 仓库/工作树根目录；None 直接返回 None。

    Returns:
        HEAD 的完整 sha 字符串；取不到时 None。
    """
    if project_root is None:
        return None
    try:
        from orchd.gitops.query import get_head_commit

        return get_head_commit(project_root)
    except Exception:
        return None


def _executable_verify_command(verify_cmd: str) -> str:
    """执行层自洽（D4-2）：清空宿主 addopts + 补并发度后返回实际执行的命令。

    宿主 ``pyproject.toml`` 的 ``addopts`` 会被 pytest 自读并接管（如 ``-n auto``），
    受限机器上因此起 worker 失败（E014/`3221225725`）。此处统一追加
    ``-o addopts=`` 与 ``-n <verify.xdist_workers>``，宿主怎么配置都不改变 verify 语义。
    """
    from orchd.spec.verify_cmd import harden_pytest_command

    return harden_pytest_command(
        verify_cmd, int(policy.value("verify.xdist_workers")))


def _run_verify(
    store: Store,
    task_def: dict[str, Any],
    task_id: str,
    project_root: Path | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """S-A2 阶段 3：锁外执行 verify_command，返回 verify_record。

    返回二元组 (verify_record, early_done)：
    - verify_record：verify 通过（或无 verify_command）时的结果记录，供 DONE 入库；
    - early_done：假失败消除命中（本次 attempt 的 DONE 已并发落地、任务已离开
      claimed）时，需提前返回的成功响应；否则为 None（继续主流程）。

    P2：verify 结果摘要随 DONE 事件入库（verify_record），供 review claim 注入引用。
    """
    verify_cmd = task_def.get("verify_command")
    if not verify_cmd or not project_root:
        return None, None

    # B3（ROADMAP 1.1.1）：verify 超时可配置——任务级 verify_timeout_seconds 可选字段，
    # 缺失回退引擎默认 _VERIFY_TIMEOUT=120。
    base_budget, budget_source = _resolve_verify_budget(task_def)

    # task-waiver-ledger：**显式**超过注册表默认的预算必须绑定有效 waiver（判的是
    # 任务声明值，不是递增后的值——递增是政策内的口径，不额外要审批）。
    # 任务 worktree 的 .orchd 即为审批账根（container 布局下与主工作树共享）。
    waiver = _enforce_verify_budget_waiver(
        project_root / ".orchd", task_def, base_budget, _VERIFY_TIMEOUT)

    # task-contract-format-single AC2（D3）：预算 = 基础 + 每目标增量，封顶硬顶。
    # 计数口径与 E039 同源（pytest 段内的 tests/*.py 目标）；单目标时与历史默认逐字相同。
    targets = _verify_target_count(str(verify_cmd))
    budget = _verify_budget_for_targets(base_budget, targets)
    verify_timeout = budget

    # task-verify-budget-unify：预算与覆盖面的单一真源 = VerifyPlan。
    # DONE 存证落这份摘要，review 复跑直接回读，两侧预算必然一致。
    plan = _build_verify_plan(task_def, task_id, project_root, budget=budget)
    # engine-ization 二期 A3：verify.selection=1 时按 plan 缩面（fail-closed）；
    # 默认关闭，行为与改动前逐字一致。
    verify_cmd, selection = _select_verify_command(verify_cmd, plan, project_root)
    plan_summary = _plan_summary(
        plan, budget=budget, budget_source=budget_source, waiver=waiver,
        selection=selection)
    # 预算可复核：写清「基础 / 目标数 / 递增量」，避免 220s 从哪来只能靠猜。
    plan_summary["budget_base"] = int(base_budget)
    plan_summary["budget_targets"] = int(targets)
    plan_summary["budget_per_target"] = int(
        policy.value("verify.budget_per_target_s"))
    plan_summary["budget_hard_cap"] = int(policy.value("verify.budget_hard_cap_s"))

    from orchd.spec import verify_command_dangerous_reasons

    _dangerous = verify_command_dangerous_reasons(verify_cmd)
    if _dangerous:
        raise OrchdError(
            ErrorCode.E027,
            "verify_command 含 shell 注入风险，拒绝执行",
            [{
                "task_id": task_id,
                "reasons": _dangerous,
                "hint": (
                    "verify_command 仅允许 pytest / python -c / exit 等，"
                    "禁止命令替换/管道/命令链/重定向/危险命令"
                ),
            }],
        )

    # task-review-verify-at-head AC1：先取 HEAD 锚再执行——锚代表「本次 verify
    # 所覆盖的代码状态」。没有锚就无从判断后续存证与所审内容是否同源（旧行为
    # 下「补交一笔改动再送审」可绕过机器复跑，正是因为存证里只有 cwd）。
    verify_head = _current_head(project_root)
    exec_cmd = _executable_verify_command(str(verify_cmd))
    started = time.monotonic()
    try:
        # 通过包模块获取 run_shell（使测试 monkeypatch 传导到本模块）
        from orchd.onboard import run_shell as _run_shell
        result = _run_shell(exec_cmd, str(project_root), verify_timeout)
        elapsed = round(time.monotonic() - started, 1)
        if result.returncode != 0:
            early = _verify_failure_early_done(store, task_id, elapsed)
            if early is not None:
                early["verify"] = {
                    "returncode": result.returncode,
                    "elapsed_seconds": elapsed,
                    "plan": plan_summary,
                }
                return None, early
            raise _verify_fail_error(verify_cmd, task_id, result, elapsed,
                                     plan_summary)
        verify_record = {
            "ok": True,
            "exit_code": result.returncode,
            "elapsed_seconds": elapsed,
            "output_summary": _verify_output_summary(result.stdout, result.stderr),
            # task-done-root-resolution AC4：记录 verify 实际执行位置（cwd），
            # reviewer 可仅凭 DONE 事件的 verify 摘要辨识 verify 跑在哪个工作树。
            "cwd": str(project_root),
            # task-verify-contract-single AC2（D4-2）：存证实际执行的（已加固）命令，
            # 与任务声明的 verify_command 分开记，避免「存证 ≠ 实执行」无法对账。
            "executed_command": exec_cmd,
            # AC1：DONE 存证落 HEAD 锚。取不到（git 不可用）时为 None，比对侧
            # 见「无锚」即 fail-open，行为退化为改动前（不告警、不阻断）。
            "head": verify_head,
            # task-verify-budget-unify AC1：plan 摘要（tier/targets/budget/
            # coverage_sha/waiver）随存证入库，review 复跑回读同一份预算。
            "plan": plan_summary,
        }
        return verify_record, None
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - started, 1)
        partial_out = _decode_subprocess_output(
            (exc.stdout or b"")[:_PREVIEW_STDOUT_BYTES]
            if hasattr(exc, "stdout") else b""
        )
        early = _verify_failure_early_done(store, task_id, elapsed)
        if early is not None:
            early["note"] = "timeout_but_done_already_written"
            early["verify"] = {
                "timeout": verify_timeout,
                "elapsed_seconds": elapsed,
                "partial_stdout": partial_out,
                "plan": plan_summary,
            }
            return None, early
        raise _verify_timeout_error(verify_cmd, task_id, verify_timeout, elapsed,
                                    partial_out, plan_summary)


def rerun_verify_at_head(
    task_def: dict[str, Any],
    task_id: str,
    project_root: Path | None,
    *,
    plan: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """按**当前**代码状态复跑 verify_command（task-review-verify-at-head AC2）。

    DONE 时跑的那一次 verify 只覆盖 DONE 那一刻的代码；审查认领前若又补交了
    提交，机器视角里那份存证就成了「凭空引用」。本函数产出一份**当前**状态下
    的同构记录，与 DONE 存证并列，让「补交的改动」重新回到机器验证范围内。

    与 :func:`_run_verify` 的三处刻意差异（本函数服务审查侧，不服务 done）：
    - **不写事件、不做假失败消除**（early_done）：只产出一份记录，不改状态机；
    - **失败/超时不抛** ``OrchdError``：复跑是**注解**不是门禁，失败只降级为
      ``ok=False``（超时带 ``timeout`` 字段），由调用方决定呈现方式（本卡口径：
      告警而非阻断，故不得打断「边审边补交」）；
    - 记录带 ``head`` 锚（与 DONE 存证同构），供两侧比对。

    task-verify-budget-unify AC1/AC2：预算取 DONE 存证里的 ``plan["budget"]``
    （两侧同预算），**不再**被 ``verify.rerun_timeout_s`` 截断；无 plan 的旧存证
    回退任务级/政策默认预算并记 degraded（``plan_missing_fallback:<来源>``），
    不静默降级。

    Args:
        task_def: 任务定义（取 ``verify_command`` 与可选 ``verify_timeout_seconds``）。
        task_id: 任务 id（诊断字段；本函数不校验其状态）。
        project_root: 复跑目录，**须为任务 worktree**（container 布局下审查由
            主工作树发起 → 由调用方经 ``_resolve_review_worktree`` 解析后再传入，
            否则 verify 会跑在错误的目录里）。
        plan: DONE 存证里的 plan 摘要（可选）；缺省时走降级回退。

    Returns:
        与 DONE 存证同构的记录（``ok`` / ``exit_code`` / ``elapsed_seconds`` /
        ``output_summary`` / ``cwd`` / ``head`` / ``budget`` / ``plan``）；超时返回
        ``ok=False`` 记录；仅当 ``project_root`` 缺失或任务无 ``verify_command``
        时返回 None。
    """
    verify_cmd = task_def.get("verify_command")
    if not verify_cmd or project_root is None:
        return None
    degraded: list[dict[str, Any]] = []
    if isinstance(plan, dict) and plan.get("budget"):
        verify_timeout = int(plan["budget"])
        budget_source = str(plan.get("budget_source") or "plan")
        plan_record: dict[str, Any] | None = plan
    else:
        # 旧存证（本卡之前的 DONE 没有 plan 摘要）：按任务级/政策默认预算复跑，
        # 并显式记录降级——不允许「悄悄换个预算继续跑」。
        verify_timeout, budget_source = _resolve_verify_budget(task_def)
        plan_record = None
        degraded.append({
            "guard": "verify_plan_missing",
            "status": "degraded",
            "reason": f"plan_missing_fallback:{budget_source}",
            "budget": verify_timeout,
            "hint": (
                "DONE 存证缺 plan 摘要（旧任务）：复跑按任务级/政策默认预算执行；"
                "复查后可 amend 重新 done 以生成 plan 摘要"
            ),
        })
    started = time.monotonic()
    base = {
        "budget": verify_timeout,
        "plan": plan_record,
        "budget_source": budget_source,
    }
    if degraded:
        base["degraded"] = degraded
    try:
        # 经包模块取 run_shell：使测试 monkeypatch 传导到本模块
        from orchd.onboard import run_shell as _run_shell

        result = _run_shell(
            _executable_verify_command(str(verify_cmd)),
            str(project_root), verify_timeout)
        elapsed = round(time.monotonic() - started, 1)
        return {
            "ok": result.returncode == 0,
            "exit_code": result.returncode,
            "elapsed_seconds": elapsed,
            "output_summary": _verify_output_summary(result.stdout, result.stderr),
            "cwd": str(project_root),
            "head": _current_head(project_root),
            **base,
        }
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - started, 1)
        partial = (exc.stdout or b"") if hasattr(exc, "stdout") else b""
        return {
            "ok": False,
            "timeout": verify_timeout,
            "elapsed_seconds": elapsed,
            "output_summary": _verify_output_summary(partial, b""),
            "cwd": str(project_root),
            "head": _current_head(project_root),
            **base,
        }
    except Exception as exc:
        # 复跑是**注解**不是门禁：任何失败都不得逸出（OSError / 执行器内部异常
        # 等）。claim 侧虽由 run_guard 兜底，但本函数可被别处复用——让每个调用
        # 点都记得包 guard 是靠不住的约定，故在此就地降级成一条 ok=False 记录。
        elapsed = round(time.monotonic() - started, 1)
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed_seconds": elapsed,
            "cwd": str(project_root),
            "head": _current_head(project_root),
            **base,
        }


def _verify_fail_error(
    verify_cmd: str,
    task_id: str,
    result: Any,
    elapsed: float,
    plan: dict[str, Any] | None = None,
) -> OrchdError:
    """构造 verify 非零退出的 E014 错误（含诊断增强出口 + plan 摘要）。"""
    _output_l = (
        _decode_subprocess_output(result.stdout).lower()
        + " " + _decode_subprocess_output(result.stderr).lower()
    )
    _hint = (
        "verify 失败可能因断言不匹配或环境问题；若为 pytest 超长执行，"
        "按 SKILL.md 自检约定改用模块定向 verify_command；"
        "若在 Windows 上 verify 失败，请确认已安装 Git Bash"
        "（verify_command 以 POSIX 语法经 Git Bash 执行）"
    )
    # task-pass9-verify-path-guard（pass9 实测）：exit 5 = "no tests ran"——
    # addopts 强制 xdist 下 verify_command 参数含不存在路径时 usage error 被
    # 整吞，合法测试静默不跑。失败已发生，把根因 hint 顶到最前。
    # task-debug-dryrun-classify-order：exit 4（usage error）同样会往 stdout 打
    # "no tests ran in 0.00s"，旧实现无条件写「（exit 5）」⇒ message 的退出码与
    # hint 标签互相矛盾。标签一律取**实际** returncode；两种成因分开说明，避免
    # 在 exit 5 的文案里出现 "exit 4" 之类的交叉噪声。
    _no_tests_prefix = (
        f"未收集到任何测试（exit {result.returncode}）：核对 verify_command 路径拼写——")
    if result.returncode == 5:
        _hint = (
            _no_tests_prefix
            + "addopts 强制 xdist 下参数含不存在路径的 usage error 会被整吞"
            "（task-pass9-verify-path-guard）；" + _hint
        )
    elif "no tests ran" in _output_l:
        _hint = (
            _no_tests_prefix
            + "参数含不存在路径时 pytest 的 usage error 也会打出该行"
            "（常见退出码 4，与 xdist 整吞的 5 不同源）；" + _hint
        )
    return OrchdError(
        ErrorCode.E014,
        f"verify_command_failed: exit code {result.returncode} after {elapsed}s"
        + _plan_message_suffix(plan),
        [{
            "command": verify_cmd,
            "returncode": result.returncode,
            "elapsed_seconds": elapsed,
            "stderr": _decode_subprocess_output(result.stderr)[:_PREVIEW_STDERR_BYTES],
            "stdout": _decode_subprocess_output(result.stdout)[:_PREVIEW_STDOUT_BYTES],
            "hint": _hint,
            **_plan_error_details(plan, task_id),
        }],
    )


def _verify_timeout_error(
    verify_cmd: str,
    task_id: str,
    verify_timeout: int,
    elapsed: float,
    partial_out: str,
    plan: dict[str, Any] | None = None,
) -> OrchdError:
    """构造 verify 超时的 E014 错误（含超时诊断、plan 摘要与 waiver 申请通道）。"""
    return OrchdError(
        ErrorCode.E014,
        f"verify_command_failed: timeout after {verify_timeout}s"
        f"（实际执行 {elapsed}s，未完成）"
        + _plan_message_suffix(plan),
        [{
            "command": verify_cmd,
            "timeout": verify_timeout,
            "elapsed_seconds": elapsed,
            "partial_stdout": partial_out,
            "hint": (
                "verify 超时通常是全量 pytest 累计耗时超上限：按 SKILL.md 自检约定"
                "改用模块定向 verify_command（python -m pytest tests/test_<模块>.py "
                "--basetemp=...），并确认测试不触发沙箱拦截；"
                "确需更长预算时按 details.waiver_command 申请 "
                "verify_budget waiver 并在任务定义声明 verify_timeout_waiver"
            ),
            **_plan_error_details(plan, task_id),
        }],
    )


def _verify_failure_early_done(
    store: Store,
    task_id: str,
    elapsed: float,
) -> dict[str, Any] | None:
    """假失败消除：verify 失败/超时但本次 attempt 的 DONE 已并发落地 → 复用成功。

    仅当任务已离开 claimed（本次 done 已写完 DONE）才复用；rework 场景（仍 claimed，
    ledger 残留上一次旧 DONE）是真实失败 → 返回 None（由调用方抛 E014），避免
    误复用上一次 DONE 掩盖真实失败（2026-08-12 实踩：rework 误触发）。

    注意：此处在 verify 期间实时扫描 ledger——并发落地的 DONE 不在 done 开头的
    缓存内（H2 缓存仅覆盖 claim/request/review_submit 等静态查询场景）。
    """
    fresh_state = store.replay()
    cur_ts = fresh_state.get(task_id)
    if cur_ts is None or cur_ts.status == "claimed":
        return None
    prior_done = _find_last_done_event(store, task_id)
    if prior_done is None:
        return None
    return {
        "done": True,
        "task_id": task_id,
        "status": "done",
        "attempt_count": prior_done.get("attempt_count", cur_ts.attempt_count + 1),
        "note": "verify_failed_but_done_already_written",
        "ledger_timestamp": prior_done.get("timestamp"),
        "event_id": prior_done.get("event_id"),
    }
