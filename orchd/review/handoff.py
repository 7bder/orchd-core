"""done 后的审查交接（review_handoff）：mint 审查会话 + 渲染 spawn prompt。

引擎在 done 成功后 mint ``kind=reviewer``、``parent=最后一次 DONE`` 的会话并渲染
spawn prompt（实现方不再拼取号命令，避免撞 lineage 硬门 E016）；同时负责交接物
落盘与对话负载阈值化（P4 / design §5.5）。

依赖方向：只依赖 ``orchd.contracts`` / ``orchd.ledger`` 与本包 ``history``；
``orchd.guide`` / ``orchd.worktree`` 按需延迟导入，避免与聚合入口成环。
消费方：``orchd.onboard.claim.review_face``（files_to_review 同源）、
``orchd.cli.commands.workflow``（done 挂载点）、``orchd.cli.commands.query``（读取）。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchd.contracts.task_schema import FILES_TO_EDIT_FIELD
from orchd.ledger import Store

from .history import (
    count_changes_requested,
    extract_prior_findings,
    extract_task_review_baseline,
    find_last_done_event,
    has_prior_review,
)

# 审查阶段取值域（与 claim/review 的 ``--type`` 一致；None = unified 单阶段）。
PHASE_SPEC = "spec"
PHASE_CODE = "code"
REVIEW_PHASES = (PHASE_SPEC, PHASE_CODE)

#: 审查循环熔断的缺省轮次上限（任务字段 ``max_attempts`` 缺省，与 schema 一致）。
DEFAULT_MAX_ATTEMPTS = 3


def resolve_shortcircuit_decision(
    store: Store,
    task_def: dict[str, Any] | None,
    task_id: str,
) -> dict[str, Any]:
    """审查循环熔断决策（task-review-attempt-cap-shortcircuit 的单一真源）。

    done 用它决定「是否跳过 mint reviewer / 挂 handoff」，review 提交侧用它做落账前
    复核——两处必须同一函数，禁止各写一份阈值判断。

    放行条件（同时满足）：
    1. 任务 ``require_independent_review`` 非真（独立审查卡是红线 4，**零回归**）；
    2. 账本（活跃 + 归档）中 ``CHANGES_REQUESTED`` 轮次 ≥ ``max_attempts``；
    3. 至少存在一轮可引用的打回事件（审计锚点）。

    返回 dict（不抛错、不写账本），``reason`` 三态：
    ``attempt_cap_reached`` / ``below_cap`` / ``independent_review_required``。
    """
    from orchd.contracts.task_schema import (
        MAX_ATTEMPTS_FIELD,
        REQUIRE_INDEPENDENT_REVIEW_FIELD,
    )

    definition = task_def
    if not isinstance(definition, dict):
        # 任务定义缺失 → fail-closed：没有 require_independent_review / max_attempts，
        # 就无法证明「该免审」，一律不放行。
        return {
            "eligible": False,
            "reason": "task_definition_missing",
            "changes_requested_count": 0,
            "max_attempts": DEFAULT_MAX_ATTEMPTS,
            "require_independent_review": False,
            "source_event_id": None,
            "event_ids": [],
            "degraded": [],
        }
    summary = count_changes_requested(store, task_id)
    try:
        max_attempts = int(definition.get(MAX_ATTEMPTS_FIELD) or DEFAULT_MAX_ATTEMPTS)
    except (TypeError, ValueError):
        max_attempts = DEFAULT_MAX_ATTEMPTS
    independent = bool(definition.get(REQUIRE_INDEPENDENT_REVIEW_FIELD))
    count = int(summary["count"])
    anchor = summary["last_event_id"]
    if independent:
        eligible, reason = False, "independent_review_required"
    elif count < max_attempts or not anchor:
        eligible, reason = False, "below_cap"
    else:
        eligible, reason = True, "attempt_cap_reached"
    return {
        "eligible": eligible,
        "reason": reason,
        "changes_requested_count": count,
        "max_attempts": max_attempts,
        "require_independent_review": independent,
        "source_event_id": anchor,
        "event_ids": list(summary["event_ids"]),
        # 计数读的降级留痕（stage=active/archive）：调用方必须写进响应，
        # 「降级不静默」——否则 done 的收口方式变化无从追溯。
        "degraded": list(summary.get("degraded") or []),
    }

# 交接失败的结构化错误码（响应字段，不是异常；done 语义优先，调用方 fail-closed）。
HANDOFF_ERROR_CODE = "review_handoff_failed"


def files_to_review(
    task_def: dict[str, Any],
    shared: dict[str, Any] | None = None,
    phase: str | None = None,
) -> list[dict[str, Any]]:
    """审查清单单一真源（claim 与 handoff 共用，禁止各写一份 phase 映射）。

    映射：``files_to_edit`` 全部 must_read；spec 附 ``shared/architecture.md``
    （reference）；code 附 ``shared/conventions.md``（must_read）；unified 两者都附。
    """
    files: list[dict[str, Any]] = [
        {"path": path, "priority": "must_read"}
        for path in task_def.get(FILES_TO_EDIT_FIELD, [])
    ]
    if not shared:
        return files
    if phase == PHASE_SPEC:
        arch = shared.get("architecture")
        if arch:
            files.append({"path": arch, "priority": "reference", "hint": "arch"})
        return files
    if phase == PHASE_CODE:
        conv = shared.get("conventions")
        if conv:
            files.append({"path": conv, "priority": "must_read", "hint": "conv"})
        return files
    arch = shared.get("architecture")
    if arch:
        files.append({"path": arch, "priority": "reference", "hint": "arch"})
    conv = shared.get("conventions")
    if conv:
        files.append({"path": conv, "priority": "must_read", "hint": "conv"})
    return files


def review_phase_of(review_created: dict[str, Any] | None) -> str | None:
    """由 done 的 ``review_created`` 推导审查阶段（None = unified 单阶段）。

    ``mode=unified`` 时**省略** ``--type``；``two_phase`` 与
    ``two_phase_single_stage_doc`` 取 ``type``（后者为 ``code``）。
    """
    if not review_created:
        return None
    if review_created.get("mode") == "unified":
        return None
    review_type = review_created.get("type")
    return review_type if review_type in REVIEW_PHASES else None


def template_for_phase(phase: str | None) -> str:
    """审查模板路径（单一真源：``orchd.guide.template_for`` 的模板路由）。

    ``spec`` / ``code`` 取对应阶段的模板；unified 取单阶段模板。路由表为空或路由
    抛异常时返回空串——调用方（``build_review_handoff``）据此降级为
    ``handoff_render_failed``，不再静默退回「见 rules/review.md」。
    """
    from orchd.guide import template_for

    mode = "unified" if phase is None else "two_phase"
    try:
        candidates = template_for("reviewer", mode)
    except Exception:  # 路由缓存不可用不阻断交接
        return ""
    if phase is not None:
        for rel in candidates:
            if f"{phase}-reviewer" in rel:
                return rel
    return candidates[0] if candidates else ""


def _type_arg(phase: str | None) -> str:
    """claim/review 的 ``--type`` 片段（unified 省略，与 guide 口径一致）。"""
    return f" --type {phase}" if phase in REVIEW_PHASES else ""


def _phase_label(phase: str | None) -> str:
    if phase == PHASE_SPEC:
        return "spec（规格审查）"
    if phase == PHASE_CODE:
        return "code（代码审查）"
    return "unified（单阶段审查）"


def _bullets(files: list[dict[str, Any]], priority: str) -> list[str]:
    """按 priority 分组的清单项（must_read 之外统一归 reference 段）。"""
    if priority == "must_read":
        picked = [item for item in files if item.get("priority") == "must_read"]
    else:
        picked = [item for item in files if item.get("priority") != "must_read"]
    return [f"- {item.get('path')}" for item in picked if item.get("path")]


#: review handoff 的设计绑定清单章节标题（reviewer 逐条填写，E050 判据不变）。
DESIGN_CHECKLIST_HEADING = "## design checklist（design_refs.decisions）"

#: 占位行模板：**格式提示**而非结论——不让 reviewer 原样照抄就通过 E050。
#: 否定词（``未``）紧贴 decision id 之后（E050 的 ``_decision_recorded`` 只取 id 后
#: 20 字窗口，长 design_id 若前置会把否定词推出窗口导致“照抄即通过”）；正例文本
#: （``已核对，结论＝落实且通过``）一律不预置，reviewer 必须自己写结论与证据。
_DESIGN_CHECKLIST_TEMPLATE = (
    "- decision {decision}：<未填写即 E050 缺口：核对结论 + 证据（文件:行）；"
    "填写时替换本段尖括号>（design: {design_id}）"
)


def design_decision_placeholders(task_def: dict[str, Any]) -> list[str]:
    """``design_refs.decisions`` → checklist 预填占位行（task-contract-format-single D3）。

    与 E050 的清单真源同源（:func:`orchd.design.check.review_checklist` 读同一份
    ``design_refs.decisions``）：handoff 只是把「要审哪几条决策」提前抄给 reviewer，
    **判据不动**——E050 仍只看 reviewer 在 comments 里是否逐条记录。

    空集合返回空列表（无 design_refs 的卡不追加该章节，prompt 形状与历史一致）。
    """
    lines: list[str] = []
    for ref in task_def.get("design_refs") or []:
        if not isinstance(ref, dict):
            continue
        design_id = str(ref.get("design_id") or "").strip() or "design"
        for decision in ref.get("decisions") or []:
            if not isinstance(decision, str) or not decision.strip():
                continue
            lines.append(_DESIGN_CHECKLIST_TEMPLATE.format(
                decision=decision.strip(), design_id=design_id))
    return lines


def _same_path(left: str, right: str) -> bool:
    """路径相等判定（不触盘；Windows 大小写与分隔符归一）。"""
    if not left or not right:
        return False
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(
        os.path.abspath(right)
    )


# ── 增量审查范围（engine-ization 二期 §8）──────────────────────────────────

#: review_scope 的 artifact 事件名（超预算时 ``ref#review-scope-...``）。
REVIEW_SCOPE_ARTIFACT = "review-scope"

#: git 只读探测超时（秒）：增量范围是**提示**，探测失败必须回落全量而不是挂住 done。
_SCOPE_GIT_TIMEOUT = 15


def _git(root: str | Path, *args: str) -> subprocess.CompletedProcess[str]:
    """只读 git 调用（cwd = 任务 worktree；失败由调用方处理）。"""
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True,
        encoding="utf-8", errors="replace", timeout=_SCOPE_GIT_TIMEOUT,
    )


def _empty_stat() -> dict[str, int]:
    return {"files": 0, "insertions": 0, "deletions": 0}


def _full_scope(
    current_head: str | None,
    reason: str,
    prior_findings: list[dict[str, Any]],
) -> dict[str, Any]:
    """全量回落形态（字段集与增量一致，供模板与测试统一消费）。"""
    return {
        "mode": "full",
        "baseline_sha": None,
        "current_head": current_head,
        "changed_files": [],
        "diff_stat": _empty_stat(),
        "prior_findings": prior_findings,
        "fallback_reason": reason,
    }


def _diff_stat(root: str | Path, baseline: str, head: str) -> dict[str, int]:
    """``git diff --numstat`` 汇总（二进制文件 ``-`` 计 0）。"""
    proc = _git(root, "diff", "--numstat", f"{baseline}..{head}")
    stat = _empty_stat()
    if proc.returncode != 0:
        return stat
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        stat["files"] += 1
        for key, value in (("insertions", parts[0]), ("deletions", parts[1])):
            if value.isdigit():
                stat[key] += int(value)
    return stat


def build_review_scope(
    store: Store,
    task_id: str,
    worktree: str | Path,
    phase: str | None = None,
) -> dict[str, Any]:
    """生成增量审查范围（**只读提示，不降低审查标准**；§8.2–§8.3）。

    baseline 优先级：该任务同阶段最近 ``REVIEW_CLAIMED.baseline_sha`` →
    最近 ``DONE.verify.head`` → ``mode=full`` + ``no_baseline``。**首审**（该阶段
    尚无 REVIEW_SUBMITTED）一律 full——即使存在 DONE 锚点也不缩面（§8.4：code 阶段
    首审同样 full，复用 spec 的 prior_findings 作参考）。baseline 必须满足
    ``git merge-base --is-ancestor baseline current_head``，否则回落 full +
    ``baseline_not_ancestor``（分支重写 / rebase / 不可比）。git 不可用时 full +
    ``git_unavailable``。

    失败语义：本函数**不抛异常**——范围只是阅读提示，任何探测失败都回落全量，
    不影响 handoff 生成与 done 语义。
    """
    try:
        prior_findings = extract_prior_findings(store, task_id)
    except Exception:  # noqa: BLE001 —— 历史不可读不阻断交接
        prior_findings = []
    try:
        head_proc = _git(worktree, "rev-parse", "HEAD")
        if head_proc.returncode != 0:
            return _full_scope(None, "git_unavailable", prior_findings)
        current_head = head_proc.stdout.strip()
        baseline = extract_task_review_baseline(store, task_id, review_type=phase)
        if not baseline:
            if not has_prior_review(store, task_id, review_type=phase):
                # 该阶段首审：DONE 锚点存在也不缩面（§8.4）。
                return _full_scope(current_head, "no_baseline", prior_findings)
            done_event = find_last_done_event(store, task_id) or {}
            baseline = str((done_event.get("verify") or {}).get("head") or "")
        if not baseline:
            return _full_scope(current_head, "no_baseline", prior_findings)
        ancestor = _git(
            worktree, "merge-base", "--is-ancestor", baseline, current_head)
        if ancestor.returncode != 0:
            return _full_scope(
                current_head, "baseline_not_ancestor", prior_findings)
        changed_proc = _git(
            worktree, "diff", "--name-only", f"{baseline}..{current_head}")
        changed_files = sorted(
            line.strip() for line in changed_proc.stdout.splitlines()
            if line.strip()
        ) if changed_proc.returncode == 0 else []
        return {
            "mode": "incremental",
            "baseline_sha": baseline,
            "current_head": current_head,
            "changed_files": changed_files,
            "diff_stat": (
                _diff_stat(worktree, baseline, current_head)
                if changed_proc.returncode == 0 else _empty_stat()
            ),
            "prior_findings": prior_findings,
            "fallback_reason": None,
        }
    except Exception:  # noqa: BLE001 —— 超时 / OSError / 解析异常一律全量
        return _full_scope(None, "git_unavailable", prior_findings)


def _review_scope_lines(scope: dict[str, Any] | None) -> list[str]:
    """review_scope → prompt 章节（增量范围 / 全量 fallback / 上轮意见复核）。"""
    if not scope:
        return []
    lines: list[str] = []
    if scope.get("truncated"):
        lines.extend([
            "",
            "## 增量范围",
            f"- 完整范围已落盘：{scope.get('ref')}"
            f"（{scope.get('bytes')}B 超过 {scope.get('threshold')}B 预算）",
        ])
        if scope.get("hint"):
            lines.append(f"- {scope['hint']}")
        lines.append("- 按引用二次取回完整范围后再判定；不得据此缩面。")
        return lines
    if scope.get("mode") == "incremental":
        stat = scope.get("diff_stat") or _empty_stat()
        changed = list(scope.get("changed_files") or [])
        lines.extend([
            "",
            "## 增量范围",
            "- 本次只读 baseline..current_head 的增量 diff；增量只减少阅读面，"
            "不降低审查标准，verdict 语义不变。",
            f"- baseline：{scope.get('baseline_sha')}",
            f"- current_head：{scope.get('current_head')}",
            f"- diff_stat：files={stat.get('files')} "
            f"+{stat.get('insertions')} -{stat.get('deletions')}",
            f"- 改动文件（{len(changed)}）：",
            *[f"  - {path}" for path in changed],
        ])
    else:
        lines.extend([
            "",
            "## 审查范围",
            "- 本次全量审查（mode=full，"
            f"fallback_reason={scope.get('fallback_reason') or 'n/a'}）："
            "按原模板全量取证，不缩面。",
        ])
    findings = list(scope.get("prior_findings") or [])
    if findings:
        lines.extend([
            "",
            "## 上轮意见逐条复核",
            "- 必须逐条复核上轮意见，并在本次 comments 中按 "
            "`- prior#<event_id>: resolved|open|waived — <证据>` 逐条声明；"
            "未声明视为 open。",
            "- waived 仅是本次审查的处置标签，不依赖 policy waiver 类型。",
        ])
        lines.extend(
            f"- {finding.get('id')}（{finding.get('verdict')}，"
            f"{finding.get('status')}）：{finding.get('excerpt')}"
            for finding in findings
        )
    return lines


def render_handoff_prompt(
    *,
    task_id: str,
    phase: str | None,
    worktree: str,
    session_token: str,
    reviewer_session_id: str,
    parent_session_id: str,
    implementer_fingerprint: str,
    reviewer_fingerprint: str,
    files: list[dict[str, Any]],
    template: str,
    entry_cmd: str,
    project_root: str = "",
    review_scope: dict[str, Any] | None = None,
    design_checklist: list[str] | None = None,
) -> str:
    """渲染可直接交给 subagent 的 spawn prompt（纯函数，无 IO / 无副作用）。

    prompt 覆盖任务/阶段/worktree、PowerShell 与 bash token 注入、claim 与 review
    命令、审查模板、must_read / reference 清单、双 12 位指纹首句、只读约束与 JSON
    输出契约。**不含任何取号命令**（身份由引擎 mint 并在此交接），不复制 AC 原文；
    token 只进环境变量，project_root 与 worktree 相同时省略该行。

    ``review_scope``（engine-ization 二期 §8.4）：增量模式注入「增量范围」与
    「上轮意见逐条复核」；full 注明确全量审查与 ``fallback_reason``。载荷超预算时
    调用方传入 ``compact_payload`` 的 ref 块，prompt 只给引用。
    """
    claim_cmd = f"{entry_cmd} claim --task {task_id}{_type_arg(phase)} --confirm"
    review_cmd = (
        f"{entry_cmd} review --task {task_id}{_type_arg(phase)} "
        "--verdict APPROVED|CHANGES_REQUESTED --comments-file <第 4 步意见文件>"
    )
    template_line = template or "见 .orchd/rules/review.md（模板路由不可用）"
    optional_sections: list[str] = []
    must_read_lines = _bullets(files, "must_read")
    if must_read_lines:
        optional_sections.extend(["", "## must_read", *must_read_lines])
    reference_lines = _bullets(files, "reference")
    if reference_lines:
        optional_sections.extend(["", "## reference", *reference_lines])
    if design_checklist:
        # task-contract-format-single AC3：design_refs.decisions 的 checklist 占位行
        # 由引擎预填，reviewer 只补证据；E050 判据不变（仍看 comments 是否逐条记录）。
        optional_sections.extend([
            "",
            DESIGN_CHECKLIST_HEADING,
            "- 逐条核对并写进 comments（E050 逐条判定，格式见下）；"
            "括号内为设计 id，证据取 文件:行 或用例名。",
            *design_checklist,
        ])
    optional_sections.extend(_review_scope_lines(review_scope))
    lines = [
        "你是一次独立审查的 subagent。以下内容由引擎在 done 成功时生成，按原文执行。",
        "",
        "## 交接信息",
        f"- 任务：{task_id}",
        f"- 阶段：{_phase_label(phase)}",
        f"- 工作树：{worktree}（所有命令都在此目录执行）",
        *(
            [f"- 项目根：{project_root}"]
            if project_root and not _same_path(project_root, worktree)
            else []
        ),
        f"- 审查会话：{reviewer_session_id}",
        f"- 父会话（执行 done 的实现会话）：{parent_session_id}",
        "",
        "## 身份（已由引擎交接，勿再取号）",
        "kind=reviewer，父会话即上列实现会话；token 仅用于设置 ORCHD_SESSION_ID，"
        "不要写入意见文件、JSON、命令行或日志。",
        f'PowerShell：$env:ORCHD_SESSION_ID="{session_token}" ｜ '
        f'bash：export ORCHD_SESSION_ID="{session_token}"（token 是引擎 mint 的会话凭据，'
        "引擎按 runtime 落盘的 session_token 归一身份，无需清理宿主对话码变量）",
        "",
        "## 步骤",
        f'1. cd "{worktree}"',
        f"2. {claim_cmd}",
        "   - claim 响应的 acceptance_criteria 是唯一验收标准："
        "逐条给出“满足/不满足/需人工 + 证据”，不要复制 AC 原文。",
        "   - claim 响应自带 verify 摘要与 rerun_command；默认不重跑，"
        "仅在 head 漂移 / degraded / 需要复现时重跑。",
        f"3. 读模板 {template_line}，并按下面 must_read / reference 取证。",
        "4. 把意见写到仓库外临时文件（UTF-8）："
        f"PowerShell `$env:TEMP\\orchd-review-{task_id}.md`；"
        f"bash `${{TMPDIR:-/tmp}}/orchd-review-{task_id}.md`。"
        "这是唯一允许写的文件。",
        f"5. {review_cmd}",
        "6. 最终回复只输出 JSON；不要把 JSON 写进意见文件。",
        "",
        "## 约束（硬性）",
        "- 只读审查：不改仓库文件、不 git commit、不 git push、不切换分支、不 merge",
        "- 不手改账本 / _master / checkpoint；不跑全量回归（只评审本任务范围）",
        "- comments 首句固定为：",
        f"  本审查由实现会话 {implementer_fingerprint} spawn 的独立 subagent 执行，"
        f"审查指纹 {reviewer_fingerprint}",
        "- claim 若因 E016/E033 失败：不要自行 session start、不换 token、"
        "不改用其它身份；停止并把错误原文回报给实现会话",
        *optional_sections,
        "",
        "## 输出契约（JSON）",
        '{"verdict": "APPROVED|CHANGES_REQUESTED",'
        ' "comments": "<首句 + 逐条证据>", "task_id": "' + task_id + '"}',
    ]
    return "\n".join(lines)


def _handoff_error(reason: str, message: str, hint: str) -> dict[str, Any]:
    """结构化交接错误（响应字段；调用方 fail-closed，done 语义不受影响）。"""
    return {
        "error": {
            "code": HANDOFF_ERROR_CODE,
            "reason": reason,
            "message": message,
            "hint": hint,
        }
    }


# P4（design §5.5 / I4）：交接落盘 + 对话负载阈值化
HANDOFF_DIR = "handoff"
ARTIFACTS_DIR = "artifacts"
UNIFIED_PHASE = "unified"
REF_PREFIX, HANDOFF_MAX_BYTES = "ref#", 4096
HANDOFF_MAX_BYTES_ENV = "ORCHD_HANDOFF_MAX_BYTES"


def _runtime_root(orchd_dir: Path) -> Path:
    from orchd.ledger import resolve_store_dir

    return Path(resolve_store_dir(Path(orchd_dir)))


def _safe_name(value: str) -> str:
    name = str(value).strip()
    if not name or name in (".", "..") or any(c in name for c in "/\\"):
        raise ValueError(f"非法路径分量：{value!r}")
    return name


def json_bytes(payload: Any) -> int:
    """payload 的 UTF-8 JSON 字节数（紧凑、键排序，供阈值判定复用）。"""
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return len(blob.encode("utf-8"))


def resolve_return_budget() -> int:
    """阈值优先级：``ORCHD_HANDOFF_MAX_BYTES``（正整数）> 常量 4096。"""
    raw = os.environ.get(HANDOFF_MAX_BYTES_ENV, "").strip()
    try:
        value = int(raw) if raw else 0
    except ValueError:
        value = 0
    return value if value > 0 else HANDOFF_MAX_BYTES


def handoff_path(orchd_dir: Path, task_id: str, phase: str | None = None) -> Path:
    """``<runtime>/handoff/<task>-<phase>.json``（None → unified）。"""
    return _runtime_root(orchd_dir) / HANDOFF_DIR / (
        f"{_safe_name(task_id)}-{phase or UNIFIED_PHASE}.json")


def _write(path: Path, text: str) -> None:
    from orchd.ledger import _write_text_atomic

    path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(path, text)


def _error(code: str, exc: Any) -> dict[str, Any]:
    return {"error": {"code": code, "message": str(exc), "reason": type(exc).__name__}}


def persist_review_handoff(
    handoff: dict[str, Any], orchd_dir: Path, task_id: str, phase: str | None = None
) -> dict[str, Any]:
    """落盘完整交接（prompt/token/lineage）；失败不抛（done 语义优先）。"""
    try:
        path = handoff_path(orchd_dir, task_id, phase)
        payload = {
            **dict(handoff),
            "schema": 1,
            "task_id": task_id,
            "phase": phase or UNIFIED_PHASE,
            "persisted_at": datetime.now(timezone.utc).isoformat(),
        }
        _write(path, json.dumps(payload, ensure_ascii=False, indent=2))
        return {"path": str(path), "bytes": json_bytes(payload)}
    except Exception as exc:  # noqa: BLE001 —— done 已落账，持久化失败只降级
        return _error("handoff_persist_failed", exc)



def persist_artifact(
    payload: Any, orchd_dir: Path, event: str, task_id: str
) -> dict[str, Any]:
    """落 ``<runtime>/artifacts/<event>-<task>-<digest>.json`` 并返回 ref。"""
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
    name = f"{_safe_name(event)}-{_safe_name(task_id)}-{digest}"
    try:
        path = _runtime_root(orchd_dir) / ARTIFACTS_DIR / f"{name}.json"
        if not path.is_file():
            _write(path, blob)
        return {"ref": REF_PREFIX + name, "path": str(path), "bytes": json_bytes(payload)}
    except Exception as exc:  # noqa: BLE001
        return _error("artifact_persist_failed", exc)


def load_ref(orchd_dir: Path, ref: str) -> Any:
    """按 ``ref#id`` 二次取回完整对象（仅运行态 artifacts 普通文件名）。"""
    name = ref[len(REF_PREFIX):] if isinstance(ref, str) and ref.startswith(REF_PREFIX) else ""
    if not name or any(not (c.isalnum() or c in "._-") for c in name):
        return _error("ref_invalid", f"非法引用：{ref!r}")
    path = _runtime_root(orchd_dir) / ARTIFACTS_DIR / f"{name}.json"
    if not path.is_file():
        return _error("ref_not_found", f"引用不存在：{ref}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return _error("ref_unreadable", exc)


def compact_payload(
    payload: Any, orchd_dir: Path, event: str, task_id: str, *, budget: int | None = None
) -> Any:
    """超阈值负载由引擎落盘并返回 ``ref#id`` 引用块（I4）。"""
    limit = budget if budget and budget > 0 else resolve_return_budget()
    size = json_bytes(payload)
    if size <= limit:
        return payload
    stored = persist_artifact(payload, orchd_dir, event, task_id)
    block: dict[str, Any] = {"truncated": True, "bytes": size, "threshold": limit}
    if stored.get("ref"):
        block.update({"ref": stored["ref"], "path": stored.get("path")})
        block["hint"] = f"完整对象已落盘：python .orchd/__main__.py status --ref {stored['ref']}"
    else:
        block["error"] = stored.get("error")
    return block


def _public_root(root: Path | str) -> tuple[Path, Path]:
    """``(project_root, orchd_dir)``：同时接受项目根与 ``.orchd`` 目录。"""
    from orchd.worktree.layout.paths import ORCHD_DIR_NAME

    path = Path(root).expanduser().resolve()
    if path.name == ORCHD_DIR_NAME:
        orchd_dir = path
        project_root = path.parent
    else:
        project_root = path
        orchd_dir = path / ORCHD_DIR_NAME
    return project_root, orchd_dir


def _load_public_task(
    orchd_dir: Path, task_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """读取 master 里的任务定义与 shared（``(task, shared, error)``）。"""
    from orchd.worktree.layout.paths import resolve_master_path_from_dir

    master_path = resolve_master_path_from_dir(orchd_dir)
    if not master_path.is_file():
        return None, None, _handoff_error(
            "master_missing",
            f"未找到任务池：{master_path}",
            f"确认 {orchd_dir} 是编排目录；或在项目根执行 orchd init 初始化",
        )
    try:
        data = json.loads(master_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, None, _handoff_error(
            "master_unreadable",
            f"任务池不可读：{type(exc).__name__}: {exc}",
            f"修复 {master_path} 的 JSON 后重试（orchd validate 可定位问题）",
        )
    tasks = data.get("tasks") if isinstance(data, dict) else None
    for task in tasks or []:
        if isinstance(task, dict) and task.get("id") == task_id:
            shared = data.get("shared") if isinstance(data.get("shared"), dict) else None
            return task, shared, None
    return None, None, _handoff_error(
        "task_not_found",
        f"任务 {task_id} 不在 {master_path}",
        "检查任务 id 拼写；或用 orchd status 查看在册任务",
    )


def build_review_handoff(
    task_id: str | Store,
    root: Path | str | None = None,
    phase: str | dict[str, Any] | None = None,
    *args: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    """公共 API：``build_review_handoff(task_id, root, phase=None)``。

    调用方只需任务 id、项目根（或 ``.orchd`` 目录）与阶段，不必先
    ``init_routing`` / ``_load_tasks``：本函数内部解析 master、打开账本、
    初始化模板路由，并复用 done 的 mint 链路（lineage 父 = 最后一次 DONE）。

    兼容旧签名（``Store`` 为第一参数）。旧调用方请逐步迁移到三参数形态。
    """
    if isinstance(task_id, Store):  # 兼容旧签名
        return _build_review_handoff_impl(task_id, root, phase, *args, **kwargs)  # type: ignore[arg-type]
    if phase is not None and phase not in REVIEW_PHASES:
        return _handoff_error(
            "phase_invalid",
            f"未知审查阶段：{phase!r}",
            "phase 仅支持 spec / code；单阶段审查传 None（或省略）",
        )
    project_root, orchd_dir = _public_root(root if root is not None else ".")
    try:  # 路由不可用时由 template_for_phase 降级，不阻断公共 API
        from orchd.guide import init_routing

        init_routing(orchd_dir)
    except Exception:  # noqa: BLE001
        pass
    task_def, shared, error = _load_public_task(orchd_dir, str(task_id))
    if error is not None:
        return error
    review_created: dict[str, Any] = (
        {"mode": UNIFIED_PHASE} if phase is None else {"type": phase, "mode": "two_phase"}
    )
    return _build_review_handoff_impl(
        Store(orchd_dir),
        orchd_dir,
        task_def or {},
        str(task_id),
        project_root=project_root,
        review_created=review_created,
        shared=shared,
    )


def _build_review_handoff_impl(
    store: Store,
    orchd_dir: Path,
    task_def: dict[str, Any],
    task_id: str,
    project_root: Path | None = None,
    review_created: dict[str, Any] | None = None,
    shared: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """done 成功后生成审查交接：mint reviewer 会话 + 渲染 prompt（失败不抛）。

    失败降级为 ``{"error": {code, reason, message, hint}}``，``reason`` ∈
    ``done_session_id_missing`` / ``reviewer_session_start_failed`` /
    ``handoff_render_failed``；调用方原样挂到 done 响应并 fail-closed。
    成功返回 ``{prompt, session_token, reviewer_session_id, parent_session_id,
    implementer_fingerprint, reviewer_fingerprint, worktree, hint, phase,
    template, files_to_review}``。
    """
    phase = review_phase_of(review_created)
    done_event = find_last_done_event(store, task_id)
    if not done_event:
        return _handoff_error(
            "done_session_id_missing",
            f"任务 {task_id} 无 DONE 事件，无法推导审查 lineage 父会话",
            "确认 done 已落账后重试；或人工取号并按 DONE session_id 声明 parent",
        )
    parent_session_id = str(done_event.get("session_id") or "").strip()
    if not parent_session_id:
        return _handoff_error(
            "done_session_id_missing",
            f"任务 {task_id} 的 DONE 事件缺 session_id（旧账本）",
            "lineage 硬门对缺 session_id 的 DONE fail-closed；请人工取号后"
            "停在本响应，不要伪造 parent",
        )
    # 实现者指纹 = DONE 的 agent_id（= claimed_by，12 位 hex）；缺失则首句无从固定，
    # 按渲染失败降级（禁止退回 64 位 session_id 或占位符）。
    implementer_fingerprint = str(done_event.get("agent_id") or "").strip()
    root = Path(project_root) if project_root is not None else Path(orchd_dir).parent

    # strict=True：container 布局下解析不到任务 worktree 即降级为结构化 error，
    # 不回退主工作树（否则 prompt 会把 subagent 指到错误目录，且在错误目录 claim）。
    # 延迟 import 一并纳入 try：DONE 已落账，任何准备步骤失败都只能是
    # handoff_render_failed，不得冒到 CLI 兜底变成未登记的第 4 种 reason。
    try:
        from orchd.gitops_ops.reconcile import resolve_task_worktree

        resolved = resolve_task_worktree(root, task_id, strict=True)
    except Exception as exc:
        return _handoff_error(
            "handoff_render_failed",
            f"任务 worktree 解析失败：{type(exc).__name__}: {exc}",
            "done 已成功；请人工确认任务 worktree 存在后再取号领审",
        )
    if resolved is None:
        return _handoff_error(
            "handoff_render_failed",
            "任务 worktree 解析为空（strict 解析未返回路径）",
            "done 已成功；请人工确认任务 worktree 存在后再取号领审",
        )
    worktree = str(resolved)
    try:
        from orchd.guide import _ENTRY_CMD
        from orchd.ledger.session import session_start

        # 先做全部「不需要 token」的准备与校验：模板路由 / 清单 / 范围 / 指纹
        # 任何一项失败都不得 mint，否则会留下永远无法被领审的孤儿 reviewer session。
        if not implementer_fingerprint:
            return _handoff_error(
                "handoff_render_failed",
                "comments 首句所需实现者指纹缺失"
                f"（implementer={implementer_fingerprint!r}）",
                "done 已成功；请人工核对 DONE 事件后取号领审",
            )
        template = template_for_phase(phase)
        if not template:
            return _handoff_error(
                "handoff_render_failed",
                "审查模板路由不可达（orchd.guide.template_for 未返回候选）",
                "done 已成功；请检查 templates/ 与模板路由后人工取号领审",
            )
        files = files_to_review(task_def, shared, phase)
        review_scope = build_review_scope(store, task_id, worktree, phase)
        scope_for_prompt = compact_payload(
            review_scope, orchd_dir, REVIEW_SCOPE_ARTIFACT, task_id)
        design_checklist = design_decision_placeholders(task_def)

        try:
            minted = session_start(
                orchd_dir,
                agent_name=f"reviewer-{task_id}",
                kind="reviewer",
                parent_session_id=parent_session_id,
            )
        except Exception as exc:  # mint 失败（runtime 不可写 / 会话层拒绝）
            return _handoff_error(
                "reviewer_session_start_failed",
                f"审查会话 mint 失败：{type(exc).__name__}: {exc}",
                "done 已成功；请人工取号（kind=reviewer、parent 取上列 DONE 会话）后再领审",
            )
        reviewer_fingerprint = str(minted.get("fingerprint") or "").strip()
        if not reviewer_fingerprint:
            return _handoff_error(
                "handoff_render_failed",
                f"comments 首句所需审查者指纹缺失（reviewer={reviewer_fingerprint!r}）",
                "首句必须含实现者与审查者 12 位指纹；请人工核对会话 runtime",
            )
        prompt = render_handoff_prompt(
            task_id=task_id,
            phase=phase,
            worktree=worktree,
            session_token=minted["session_token"],
            reviewer_session_id=minted["session_id"],
            parent_session_id=parent_session_id,
            implementer_fingerprint=implementer_fingerprint,
            reviewer_fingerprint=reviewer_fingerprint,
            files=files,
            template=template,
            entry_cmd=_ENTRY_CMD,
            project_root=str(root),
            review_scope=scope_for_prompt,
            design_checklist=design_checklist,
        )
    except Exception as exc:  # 准备/渲染阶段任何异常都归 handoff_render_failed
        return _handoff_error(
            "handoff_render_failed",
            f"交接准备或渲染失败：{type(exc).__name__}: {exc}",
            "done 已成功；请人工取号领审并反馈该缺陷",
        )
    return {
        "prompt": prompt,
        "session_token": minted["session_token"],
        "reviewer_session_id": minted["session_id"],
        "parent_session_id": parent_session_id,
        "implementer_fingerprint": implementer_fingerprint,
        "reviewer_fingerprint": reviewer_fingerprint,
        "worktree": worktree,
        "hint": (
            "把 prompt 原样交给当前会话 spawn 的独立 subagent（token 已含在 prompt 内）；"
            "实现会话不得自己领审，无 subagent 能力请 retract 后停止并上报"
        ),
        "phase": phase,
        "template": template,
        "files_to_review": files,
        "review_scope": review_scope,
    }


__all__ = (
    "DESIGN_CHECKLIST_HEADING",
    "HANDOFF_ERROR_CODE", "HANDOFF_DIR", "HANDOFF_MAX_BYTES", "HANDOFF_MAX_BYTES_ENV",
    "PHASE_CODE", "PHASE_SPEC", "REVIEW_PHASES", "REVIEW_SCOPE_ARTIFACT",
    "UNIFIED_PHASE", "REF_PREFIX",
    "build_review_handoff", "build_review_scope", "compact_payload",
    "design_decision_placeholders",
    "files_to_review", "handoff_path", "json_bytes", "load_ref",
    "persist_artifact", "persist_review_handoff", "render_handoff_prompt",
    "resolve_return_budget", "review_phase_of", "template_for_phase",
)
