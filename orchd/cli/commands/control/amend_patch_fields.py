"""amend 补丁字段段（_amend_patch_fields），依赖 declarations+patch_validation。"""

from __future__ import annotations

from pathlib import Path

from orchd.errors import ErrorCode, OrchdError
from orchd.parallel_face import VERDICT_SAME_FILE, verdict
from .declarations import _decl_withdraw_branch_overlap, _log_decl_withdraw
from .patch_validation import _validate_additional_sources_patch, _validate_verify_timeout_patch


#: amend 事中门的 ``config.conflict_policy`` 合法取值（与 request 侧常量同源）。
_AMEND_CONFLICT_POLICIES = frozenset({"warn", "serialize", "block"})


def _amend_conflict_policy(master) -> tuple[str, str | None]:
    """解析 ``config.conflict_policy``（设计 D4）：缺省 warn，非法值回退 warn。

    Returns:
        ``(policy, invalid_raw)``；``invalid_raw`` 非空表示读到非法值，调用方必须
        留痕（非法值可达是 schema 的刻意设计，见 ``schema/v3/_master.schema.json``
        对 ``conflict_policy`` 不设 enum 的理由）。
    """
    config = getattr(master, "config", None)
    raw = config.get("conflict_policy") if isinstance(config, dict) else None
    if raw is None:
        return "warn", None
    value = str(raw).strip().lower()
    if not value:
        return "warn", None
    if value in _AMEND_CONFLICT_POLICIES:
        return value, None
    return "warn", str(raw)


def _amend_conflict_entries(*, master, state, patch_task, new_files) -> list[dict]:
    """amend 写集变更时与他人在手任务声明对拍（设计 D4，判据单一真源）。

    只取 :func:`orchd.parallel_face.verdict` 的 ``same_file`` 档：该档是「同一文件
    / 目录声明覆盖」的必拦等级；``same_unit_coarse`` 属可灰度档、``cross_unit`` 放行，
    二者在 amend 门不构成写冲突事实（git 按文件合并）。判据异常 fail-closed（按冲突
    处理），与 claim / request 侧同一口径。
    """
    from orchd.pool import _build_claimed_files

    tasks = list(getattr(master, "tasks", None) or [])
    try:
        peers = _build_claimed_files(state, tasks)
    except Exception:  # noqa: BLE001 - 判据输入不可得时 fail-closed（不假设无冲突）
        return [{
            "task_id": "",
            "files": [],
            "claimed_by": "",
            "reason": "criteria_error",
            "blocking": True,
        }]
    entries: list[dict] = []
    for tid in sorted(peers):
        if tid == patch_task:
            continue
        files, claimed_by = peers[tid]
        try:
            judged = verdict(list(new_files), list(files))
        except Exception:  # noqa: BLE001 - 单 peer 判据异常同样 fail-closed
            entries.append({
                "task_id": tid,
                "files": [],
                "claimed_by": claimed_by,
                "reason": "criteria_error",
                "blocking": True,
            })
            continue
        if judged.kind != VERDICT_SAME_FILE or not judged.blocking:
            continue
        entries.append({
            "task_id": tid,
            "files": list(judged.files) or list(judged.units),
            "claimed_by": claimed_by,
            "reason": judged.kind,
            "blocking": True,
        })
    return entries


def _log_amend_conflict(entries: list[dict], policy: str,
                        invalid: str | None = None) -> list[dict]:
    """amend 事中门留痕（stderr，结构化；与 ``_log_decl_withdraw`` 同风格）。

    记录形态复用 ``orchd/gitops/guard/core.py`` 的 degraded 约定（``guard`` /
    ``reason`` / ``status`` / 定位字段）。**不新增 amend 顶层响应键**：条目由
    :func:`orchd.cli.commands.control.amend_impl._fold_amend_conflict_guards` 折叠进
    amend 响应既有的条件键 ``degraded_guards``（与 ``orchd/split/amend.py`` 同一形态）。
    任何异常静默跳过，不影响补丁主流程；不受 ``ORCHD_QUIET`` 抑制。

    Returns:
        待折叠进响应的 degraded 条目（无留痕时为空列表）。
    """
    import json
    import sys

    payload: dict[str, object] = {"action": "amend_conflict", "policy": policy}
    degraded: list[dict] = []
    if entries:
        payload["conflicts"] = entries
        payload["hint"] = (
            "写集与他人在手任务同文件重叠：warn 只留痕不阻断；"
            "config.conflict_policy=serialize/block 才硬拦")
        degraded.append({
            "guard": "amend_file_conflict",
            "severity": "warning",
            "status": "degraded",
            "reason": "same_file_overlap",
            "policy": policy,
            "tasks": sorted({e.get("task_id") or "" for e in entries}),
            "files": sorted({str(f) for e in entries for f in e.get("files") or []}),
        })
    if invalid is not None:
        degraded.append({
            "guard": "conflict_policy",
            "severity": "warning",
            "status": "degraded",
            "reason": "conflict_policy_invalid",
            "raw": invalid,
            "fallback": "warn",
        })
    if degraded:
        payload["degraded_guards"] = degraded
    _reconfigure = getattr(sys.stderr, "reconfigure", None)
    if callable(_reconfigure):
        try:
            _reconfigure(encoding="utf-8")
        except (AttributeError, ValueError, OSError):
            pass
    try:
        print(
            f"orchd ▸ [amend-conflict] {json.dumps(payload, ensure_ascii=False)}",
            file=sys.stderr)
    except Exception:
        pass
    return degraded


def _apply_text_field_patch(*, store, target, patch_task, patch_brief,
                            patch_name, revise_terminal) -> None:
    """brief / name 文本字段补丁（task-stale-red-guards 自 ``_amend_patch_fields``
    抽出，回收函数级预算；行为逐条保持：空串 E007、非 pending 态须配
    ``--revise-terminal``、命中后 ``target.update``。"""
    # task-amend-text-field-patch-channel：brief / name 文本旗标（E038 的
    # pending 出口）。状态矩阵与 --acceptance-criteria 通道同构（同一
    # _ac_field_routing_hint 生成器，不另写文案）：pending 直接改；
    # claimed/done/in_review E007 并给既有出路；终态按现规则——不带
    # --revise-terminal 拒绝（hint 指向 revise-terminal），带
    # --revise-terminal 且指向本任务时放行（brief/name 本就在
    # _TERMINAL_TEXT_REVISABLE_FIELDS，--reason 必填校验沿用既有通道，
    # AMEND 审计 reason=terminal_spec_revision）。不进
    # schema x-amendable（否则 claimed 白名单连带放行，打穿 E007 矩阵）。
    _text_patches = {
        "brief": patch_brief,
        "name": patch_name,
    }
    _active_text = {k: v for k, v in _text_patches.items() if v is not None}
    if _active_text:
        from orchd.split import _ac_field_routing_hint
        from orchd.ledger.transitions import amend_status_allows

        _empty = sorted(k for k, v in _active_text.items()
                        if not str(v).strip())
        if _empty:
            raise OrchdError(
                ErrorCode.E007,
                "amend_text_empty: --brief/--name 须为非空文本"
                "（schema minLength=1；空值拒绝而非清空）",
                [{
                    "reason": "amend_text_empty",
                    "task_id": patch_task,
                    "fields": _empty,
                    "hint": "文本字段不接受空串/纯空白；确需清空属删除语义，"
                            "不在本通道（无用户裁决不删必填字段）",
                }],
            )
        _txt_state = store.replay().get(patch_task)
        _txt_status = (_txt_state.status
                       if _txt_state is not None else "pending")
        if (not amend_status_allows(_txt_status, {"brief"})
                and revise_terminal != patch_task):
            raise OrchdError(
                ErrorCode.E007,
                f"invalid_state: 任务 {patch_task} 当前为 {_txt_status} 态，"
                "--brief/--name 仅 pending 态直接放行（终态须配 "
                "--revise-terminal + --reason 走纯文本修订）",
                [{
                    "reason": "text_status_invalid",
                    "task_id": patch_task,
                    "status": _txt_status,
                    "hint": _ac_field_routing_hint(_txt_status,
                                                   set(_active_text)),
                }],
            )
        target.update(_active_text)


def _apply_depends_on_patch(*, master, store, target, patch_task,
                           patch_depends, patch_depends_present,
                           patch_remove_depends=(),
                           patch_remove_depends_present=False) -> None:
    """depends_on 结构补丁（task-stale-red-guards 起 ``_amend_patch_fields`` 抽出，
    以回收函数级 300 行预算；行为逐条保持：空值 / 自指 / 非 pending → E007；
    并集追加与集合差撤回，均以 ``validate_references`` 兜底。"""
    # task-amend-depends-on-channel：depends_on 是结构属性，只在 pending 态
    # 定稿；默认并集追加（只增不删）。撤回通道 --remove-depends-on 只做集合差：
    # 用于清理未注册 id / 错拼依赖，不改变默认追加语义。补丁后立即跑 spec 的
    # 引用/环校验兜底——admission 的结构校验发生在 patch 之前，不能覆盖本轮
    # 新增边；校验失败必须在落盘前抛出，canonical master 零修改。
    if patch_depends_present and patch_remove_depends_present:
        clash = sorted(set(patch_depends) & set(patch_remove_depends))
        if clash:
            raise OrchdError(
                ErrorCode.E007,
                "amend_depends_conflict: 同 id 不能同时追加与撤回",
                [{
                    "reason": "amend_depends_conflict",
                    "task_id": patch_task,
                    "clash": clash,
                    "hint": "确认该依赖应保留还是移除后，只带其中一个标志重试",
                }],
            )
    if patch_remove_depends_present and not patch_remove_depends:
        raise OrchdError(
            ErrorCode.E007,
            "amend_depends_remove_empty: --remove-depends-on 至少须给 1 个 task id",
            [{
                "reason": "amend_depends_remove_empty",
                "task_id": patch_task,
                "hint": "给出要撤回的上游任务 id；空值拒绝而非静默 no-op",
            }],
        )
    if patch_depends_present or patch_remove_depends_present:
        if patch_depends_present and not patch_depends:
            raise OrchdError(
                ErrorCode.E007,
                "amend_depends_empty: --depends-on 至少须给 1 个 task id"
                "（空值拒绝而非清空；本通道只增不删）",
                [{
                    "reason": "amend_depends_empty",
                    "task_id": patch_task,
                    "hint": "给出要追加的上游任务 id；清空依赖不在本通道",
                }],
            )
        if patch_task in patch_depends:
            raise OrchdError(
                ErrorCode.E007,
                "amend_depends_self: depends_on 不得包含任务自身",
                [{
                    "reason": "amend_depends_self",
                    "task_id": patch_task,
                    "hint": "依赖必须是有向无环图的上游任务，不能自指",
                }],
            )
        dep_state = store.replay().get(patch_task)
        dep_status = dep_state.status if dep_state is not None else "pending"
        from orchd.ledger.transitions import amend_status_allows

        if not amend_status_allows(dep_status, {"depends_on"}):
            raise OrchdError(
                ErrorCode.E007,
                f"invalid_state: 任务 {patch_task} 当前为 {dep_status} 态，"
                "--depends-on 仅 pending 态放行",
                [{
                    "reason": "dep_status_invalid",
                    "task_id": patch_task,
                    "status": dep_status,
                    "hint": ("depends_on 是结构属性，须在 claim 前定稿；"
                             "claimed/done/in_review 请先 retract 或另开任务"),
                }],
            )
        current_depends = set(target.get("depends_on", []) or [])
        next_depends = current_depends | set(patch_depends)
        next_depends -= set(patch_remove_depends)
        target["depends_on"] = sorted(next_depends)
        from orchd.spec import validate_references

        dep_errors = validate_references(master)
        if dep_errors:
            first = dep_errors[0]
            raise OrchdError(
                first.code,
                f"depends_on_patch_invalid: {first.message}",
                [{
                    "task_id": patch_task,
                    "path": first.path,
                    "hint": ("补登 depends_on 后校验失败（未知引用或依赖环），"
                             "本次未落盘；修正后重试"),
                }],
            )


def _resolve_verify_command_file(*, patch_task, patch_verify, patch_verify_file):
    """``--verify-command-file`` 解析与状态门（task-feedback-verify-win-shell 起）。

    task-feedback-verify-file-scope：该选项只在 ``--task`` 补丁通道生效；``--register``
    / 裸 amend 没有 patch_task，旧实现会静默忽略（用户以为已写入），现显式 E007。
    读失败 / 空文件 / 与 ``--verify-command`` 并用都在内存 master 修改前抛出。
    """
    if patch_verify_file is None:
        return patch_verify
    if patch_task is None:
        raise OrchdError(
            ErrorCode.E007,
            "verify_command_file_requires_task: --verify-command-file 仅 --task 生效",
            [{
                "reason": "verify_command_file_requires_task",
                "path": str(patch_verify_file),
                "hint": ("仅 --task 补丁通道读取文件；--register 请把 verify_command "
                         "写入提案 JSON，裸 amend 请先加 --task <id>"),
            }],
        )
    if patch_verify is not None:
        raise OrchdError(
            ErrorCode.E007,
            "amend_verify_conflict: --verify-command 与 --verify-command-file "
            "不能同时给出",
            [{
                "reason": "verify_command_conflict",
                "task_id": patch_task,
                "hint": ("二选一：短命令用 --verify-command，"
                         "含引号/多段命令用 --verify-command-file"),
            }],
        )
    try:
        # utf-8-sig：Windows PowerShell 5.1 的 UTF-8 输出常带 BOM；
        # UnicodeError（非 UTF-8/UTF-16）也归入不可读，避免 E999 裸崩。
        patch_verify = Path(patch_verify_file).read_text(
            encoding="utf-8-sig").rstrip("\r\n")
    except (OSError, UnicodeError) as exc:
        raise OrchdError(
            ErrorCode.E007,
            f"verify_command_file_unreadable: {exc}",
            [{
                "reason": "verify_command_file_unreadable",
                "task_id": patch_task,
                "path": str(patch_verify_file),
                "hint": "确认文件存在且为 UTF-8；本次未写入任何内容",
            }],
        ) from None
    if not patch_verify.strip():
        raise OrchdError(
            ErrorCode.E007,
            "verify_command_file_empty: verify_command 文件为空",
            [{
                "reason": "verify_command_file_empty",
                "task_id": patch_task,
                "path": str(patch_verify_file),
                "hint": "写入至少一条可执行命令；本次未写入任何内容",
            }],
        )
    return patch_verify


def _amend_patch_fields(*, args, master, store, project_root: Path,
                        revise_terminal: str | None) -> str | None:
    """amend 补丁段：CLI 补丁旗标解析 + 状态矩阵门 + 字段应用（原 L542-822）。

    声明域补登/撤回（并集/集合差）、AC 覆写仅 pending、brief/name 文本旗标（E038 的
    pending 出口）、reviewers/files_to_read 整体替换、verify_command 覆写、追加
    additional_sources 按 spec.validate_source 同口径校验（E025）；全部只改内存 master。
    状态矩阵拒绝码：amend_multi_field / amend_decl_conflict / ac_empty /
    ac_status_invalid / amend_text_empty / text_status_invalid / amend_decl_empty。
    返回 patch_task（落盘段据此判定 --task 路径是否需要写 master）。
    """
    # task-amend-decl-patch-channel：声明域 CLI 补登（--task + --files-to-edit /
    # --exempt-files / --verify-command）。列表类追加为并集语义；verify_command 为覆写。
    # task-decl-withdraw-channel（本任务）：新增撤回语义 --remove-files-to-edit /
    # --remove-exempt-files（集合差）——此前 CLI 表达不了删除，幽灵声明/幽灵豁免
    # 永久常驻（amend 只增不删）。撤回与追加同路径视为语义冲突，fail-fast（E007）。
    patch_task = getattr(args, "task", None)
    patch_files = list(getattr(args, "files_to_edit", None) or [])
    patch_exempt = list(getattr(args, "exempt_files", None) or [])
    patch_remove_files = list(
        getattr(args, "remove_files_to_edit", None) or [])
    patch_remove_exempt = list(
        getattr(args, "remove_exempt_files", None) or [])
    patch_verify = getattr(args, "verify_command", None)
    patch_verify_file = getattr(args, "verify_command_file", None)
    patch_depends_present = getattr(args, "depends_on", None) is not None
    patch_depends = list(getattr(args, "depends_on", None) or [])
    patch_remove_depends_present = (
        getattr(args, "remove_depends_on", None) is not None)
    patch_remove_depends = list(
        getattr(args, "remove_depends_on", None) or [])
    patch_sources = list(getattr(args, "additional_sources", None) or [])
    # task-verify-timeout-amend-channel：任务级 verify 预算补丁（default None = 不改）。
    patch_timeout = getattr(args, "verify_timeout_seconds", None)
    # task-spec-hygiene-flat-sweep AC3：reviewers / files_to_read 补登（覆写语义；
    # 名单/阅读域是整体替换，None=缺席不改，空列表=清空；两者本就在
    # schema_policy.amendable_fields 内，claimed/终态附加通道可补登）。
    patch_reviewers = getattr(args, "reviewers", None)
    patch_files_to_read = getattr(args, "files_to_read", None)
    # task-amend-ac-pending-channel：acceptance_criteria 覆写补丁（整体替换；
    # 显式 pending 校验见下，与白名单通道正交）。
    patch_ac = getattr(args, "acceptance_criteria", None)
    # task-amend-text-field-patch-channel：brief / name 文本旗标（单值覆写；
    # 状态矩阵见下方 gating 块——pending 直接改，终态经 --revise-terminal）。
    patch_brief = getattr(args, "brief", None)
    patch_name = getattr(args, "name", None)
    # task-surface-refresh-channel：刷新/撤回旗标由 amend_impl 的
    # _amend_surface_refresh 在补丁段之前应用；此处只把它们计入「至少一个补丁
    # 字段」判定，避免仅带刷新旗标时被 amend_multi_field 误拦。
    patch_refresh = list(getattr(args, "refresh_surface", None) or [])
    patch_remove_refresh = list(
        getattr(args, "remove_refresh_surface", None) or [])
    patch_verify = _resolve_verify_command_file(
        patch_task=patch_task, patch_verify=patch_verify,
        patch_verify_file=patch_verify_file)
    if patch_task is not None:
        if not (patch_files or patch_exempt or patch_remove_files
                or patch_remove_exempt or patch_verify is not None
                or patch_verify_file is not None
                or patch_depends_present
                or patch_remove_depends_present
                or patch_sources or patch_timeout is not None
                or patch_reviewers is not None
                or patch_files_to_read is not None
                or patch_ac is not None
                or patch_brief is not None
                or patch_name is not None
                or patch_refresh
                or patch_remove_refresh):
            raise OrchdError(
                ErrorCode.E007,
                "amend --task 需至少携带一个补丁字段",
                [{
                    "reason": "amend_multi_field",
                    "task_id":
                    patch_task,
                    "hint":
                    "补登示例：--files-to-edit <file> / --exempt-files <file> / "
                    "--depends-on <task-id...> / --verify-command \"<cmd>\" / "
                    "--verify-timeout-seconds <N> / "
                    "--additional-sources <ref> / --reviewers <id...> / "
                    "--files-to-read <path...> / "
                    "--acceptance-criteria \"<ac>\" ... / --brief \"<text>\" / "
                    "--name \"<text>\"；撤回示例："
                    "--remove-files-to-edit <file> / --remove-exempt-files <file>"
                    "（追加为并集、撤回为集合差，只增不删语义已由撤回通道补齐；"
                    "acceptance_criteria 为整体覆写且仅 pending 态放行；"
                    "brief/name 同为 pending 态直接放行，终态配 --revise-terminal）",
                }],
            )
        # task-feedback-verify-win-shell：文件传参避免 PowerShell 吃引号；
        # 解析/冲突/空值/不可读门已由 _resolve_verify_command_file 统一处理。
        target = next(
            (t for t in master.tasks if t.get("id") == patch_task),
            None,
        )
        if target is None:
            raise OrchdError(
                ErrorCode.E005,
                f"task '{patch_task}' not found in master",
                [{
                    "task_id": patch_task,
                    "hint": f"任务 {patch_task} 在 _master.json 中不存在，检查 id 拼写或注册"
                }],
            )
        # 同一路径同时追加与撤回 → 语义不明（用户意图二义）→ fail-fast，不猜测
        _clash = sorted(set(patch_files) & set(patch_remove_files))
        _clash_ex = sorted(set(patch_exempt) & set(patch_remove_exempt))
        if _clash or _clash_ex:
            raise OrchdError(
                ErrorCode.E007,
                "amend_decl_conflict: 同一路径不能同时追加与撤回声明",
                [{
                    "reason": "amend_decl_conflict",
                    "task_id": patch_task,
                    "files_to_edit_clash": _clash,
                    "exempt_files_clash": _clash_ex,
                    "hint": "追加与撤回互斥：确认该路径应保留还是移除后，只带其中一个标志重试",
                }],
            )
        # task-amend-ac-pending-channel AC1/AC2：acceptance_criteria 覆写补丁。
        # 语义为整体覆写（与 --reviewers / --files-to-read 一致）；空值拒绝而非
        # 清空（AC 必填下限 1 条，见 rules/intake.md 粒度下限）；仅 pending 态
        # 放行，claimed / done / in_review 一律 E007（hint 沿用
        # split._ac_field_routing_hint，终态仍走 --revise-terminal）。状态判定走
        # 独立旗标 + 显式 pending 校验，与白名单通道正交——不得把
        # acceptance_criteria 写进 x-amendable / amendable_fields()，否则
        # split.amend 的 claimed 白名单判定会连带放行 AC，打穿 E007 矩阵。
        if patch_ac is not None:
            from orchd.spec import _GRANULARITY_MAX_AC
            from orchd.split import _ac_field_routing_hint
            from orchd.ledger.transitions import amend_status_allows

            if (not patch_ac or not any(
                    isinstance(a, str) and a.strip() for a in patch_ac)):
                raise OrchdError(
                    ErrorCode.E007,
                    "amend_ac_empty: --acceptance-criteria 至少须给 1 条非空 AC"
                    "（AC 必填下限 1 条，见 rules/intake.md 粒度下限；"
                    "空值拒绝而非清空）",
                    [{
                        "reason": "ac_empty",
                        "task_id":
                        patch_task,
                        "hint":
                        ("acceptance_criteria 为整体覆写：请给出完整的新 AC 列表，"
                         "至少 1 条、不超过 6 条（E029 粒度锚点）；"
                         "确需清空请走用户裁决逃生口，而非空列表覆写"),
                    }],
                )
            _ac_state = store.replay().get(patch_task)
            _ac_status = (_ac_state.status
                          if _ac_state is not None else "pending")
            if not amend_status_allows(_ac_status, {"acceptance_criteria"}):
                raise OrchdError(
                    ErrorCode.E007,
                    f"invalid_state: 任务 {patch_task} 当前为 {_ac_status} 态，"
                    "--acceptance-criteria 仅 pending 态放行",
                    [{
                        "reason": "ac_status_invalid",
                        "task_id": patch_task,
                        "status": _ac_status,
                        "hint": _ac_field_routing_hint(
                            _ac_status, {"acceptance_criteria"}),
                    }],
                )
            if len(patch_ac) > _GRANULARITY_MAX_AC:
                raise OrchdError(
                    ErrorCode.E029,
                    f"granularity_overflow: task '{patch_task}' "
                    f"acceptance_criteria 数量 {len(patch_ac)} 超过粒度锚点 "
                    f"{_GRANULARITY_MAX_AC}（E029，拒绝注册）",
                    [{
                        "task_id": patch_task,
                        "count": len(patch_ac),
                        "limit": _GRANULARITY_MAX_AC,
                        "hint": ("AC 超过 6 条说明任务内聚性不足：请先拆分任务，"
                                 "或删减合并至 6 条以内后重试"),
                    }],
                )
            target["acceptance_criteria"] = list(patch_ac)
        _apply_depends_on_patch(
            master=master, store=store, target=target, patch_task=patch_task,
            patch_depends=patch_depends, patch_depends_present=patch_depends_present,
            patch_remove_depends=patch_remove_depends,
            patch_remove_depends_present=patch_remove_depends_present,
        )
        _apply_text_field_patch(
            store=store, target=target, patch_task=patch_task,
            patch_brief=patch_brief, patch_name=patch_name,
            revise_terminal=revise_terminal,
        )
        withdrawn: list[dict[str, str]] = []
        not_present: list[dict[str, str]] = []
        cur_files = set(target.get("files_to_edit", []))
        cur_exempt = set(target.get("exempt_files", []) or [])
        next_files = sorted((cur_files | set(patch_files)) -
                            set(patch_remove_files))
        next_exempt = sorted((cur_exempt | set(patch_exempt)) -
                             set(patch_remove_exempt))
        next_files_set = set(next_files)
        next_exempt_set = set(next_exempt)
        # task-rework-transaction：返工窗口只允许删/改审查点名的声明项。
        # 窗口未开放时 helper 返回 None（既有 amend 语义不变）；窗口开放但
        # 审查未点名任何路径时 fail-closed，禁止借返工窗口任意删声明。
        if patch_task and (patch_files or patch_remove_files
                           or patch_exempt or patch_remove_exempt):
            from orchd.onboard.lifecycle.rework import (
                validate_declaration_change,
            )

            _removed = (
                sorted(cur_files - next_files_set)
                + sorted(cur_exempt - next_exempt_set)
            )
            _added = (
                sorted(next_files_set - cur_files)
                + sorted(next_exempt_set - cur_exempt)
            )
            _window = validate_declaration_change(
                store,
                patch_task,
                _removed,
                touched_paths=_added,
            )
            if _window is not None:
                # AC5：窗口内的声明改动先暂存，amend 持久化成功后再落
                # DECLARATION_REWORK 审计事件（避免 master 未写成却留下轨迹）。
                _anchor = str(_window.get("review_anchor") or "")
                _changes = [
                    {
                        "path": path,
                        "action": "remove",
                        "before": path,
                        "after": None,
                        "anchor": _anchor,
                    }
                    for path in _removed
                ] + [
                    {
                        "path": path,
                        "action": "add",
                        "before": None,
                        "after": path,
                        "anchor": _anchor,
                    }
                    for path in _added
                ]
                if _changes:
                    args._rework_declaration_changes = _changes
        # schema 要求 files_to_edit 非空：撤回唯一声明会让任务无声明域 → fail-fast
        #（不落盘、不留半成品；整任务作废应走 force-status/retract 而非清空声明）
        if (patch_files or patch_remove_files) and not next_files:
            raise OrchdError(
                ErrorCode.E007,
                "amend_decl_empty: files_to_edit 撤回后为空（schema 要求非空）",
                [{
                    "reason": "amend_decl_empty",
                    "task_id":
                    patch_task,
                    "removed":
                    sorted(set(patch_remove_files)),
                    "declared_before":
                    sorted(cur_files),
                    "hint":
                    "每个任务至少须保留一个 files_to_edit 声明；若整任务作废，"
                    "请用 force-status / retract 处置，而非清空声明域",
                }],
            )
        # write-conflict-concurrency-design D4（task-write-conflict-a3-amend-gate）：
        # amend 是写集变更的**唯一入口**，也是可行动时刻——在此补一道事中门。
        # 判据复用单一真源 verdict()（只取 same_file 档），按 config.conflict_policy
        # 分流：缺省 warn = 结构化留痕不阻断；serialize/block = 复用 E010 硬拦。
        if patch_task and (patch_files or patch_remove_files):
            _policy, _invalid_policy = _amend_conflict_policy(master)
            _conflicts = _amend_conflict_entries(
                master=master, state=store.replay(), patch_task=patch_task,
                new_files=next_files)
            if _conflicts or _invalid_policy is not None:
                args._amend_conflict_guards = _log_amend_conflict(
                    _conflicts, _policy, invalid=_invalid_policy)
            if _conflicts:
                if _policy in ("serialize", "block"):
                    raise OrchdError(
                        ErrorCode.E010,
                        f"amend_file_conflict: 写集与他人在手任务同文件重叠"
                        f"（conflict_policy={_policy}）",
                        _conflicts + [{
                            "reason": "amend_file_conflict",
                            "task_id": patch_task,
                            "hint": (
                                "等对方任务完成或改用串行 depends_on；"
                                "确属合法写集扩充可把 config.conflict_policy 调回 "
                                "warn（缺省即不阻断）"),
                        }],
                    )
        if patch_files or patch_remove_files:
            not_present += [{
                "field": "files_to_edit",
                "path": p
            } for p in sorted(set(patch_remove_files) - cur_files)]
            withdrawn += [{
                "field": "files_to_edit",
                "path": p
            } for p in sorted(set(patch_remove_files) & cur_files)]
            target["files_to_edit"] = next_files
        if patch_exempt or patch_remove_exempt:
            not_present += [{
                "field": "exempt_files",
                "path": p
            } for p in sorted(set(patch_remove_exempt) - cur_exempt)]
            withdrawn += [{
                "field": "exempt_files",
                "path": p
            } for p in sorted(set(patch_remove_exempt) & cur_exempt)]
            target["exempt_files"] = next_exempt
        # task-amend-additional-sources-field：additional_sources 补登（并集追加、
        # 只增不删，与 files_to_edit 补登一致）。写入前按 spec.validate_source
        # 同口径校验补丁引用（_validate_additional_sources_patch），非法引用
        # E025 报错且不写入。
        if patch_sources:
            _validate_additional_sources_patch(
                patch_task, patch_sources, project_root)
            cur_sources = set(target.get("additional_sources", []) or [])
            target["additional_sources"] = sorted(
                cur_sources | set(patch_sources))
        if patch_verify is not None:
            target["verify_command"] = patch_verify
        if patch_reviewers is not None:
            # AC3：reviewers 整体替换（空列表即清空；schema 允空，身份模型已不依赖名单）。
            target["reviewers"] = list(patch_reviewers)
        if patch_files_to_read is not None:
            # AC3：files_to_read 整体替换；CLI 路径形态按 priority=reference 登记
            # （must_read 需走 --register 提案注册，避免 CLI 随手抬高阅读强度）。
            target["files_to_read"] = [
                {"path": p, "priority": "reference"} for p in patch_files_to_read
            ]
        if patch_timeout is not None:
            # task-verify-timeout-amend-channel：任务级 verify 预算通道（默认 120s 不变）。
            # 与 --verify-command 同属 patch 语义（可同一次调用组合生效）；claimed /
            # done / in_review 状态均可 patch——`schema_policy.amendable_fields`
            # 为单一事实源，该字段已在白名单内（前置校验在写盘之前完成）。
            target["verify_timeout_seconds"] = _validate_verify_timeout_patch(
                patch_task, patch_timeout)
        if withdrawn or not_present:
            # 撤回留痕（stderr，不受 ORCHD_QUIET 抑制）：撤回若影响仍在分支 diff 中
            # 的路径，会让 review 期 E010 声明完整性反向告警 → 显式提示而非静默
            overlap = _decl_withdraw_branch_overlap(
                project_root, patch_task, [w["path"] for w in withdrawn])
            _log_decl_withdraw(patch_task, withdrawn, not_present, overlap)
        # task-card-read-set-projection：读集是写集与依赖的投影——写集或
        # depends_on 一变就在这里重算（amend 是写集变更的唯一入口），作者手写
        # 且不属于任何上游写集的条目原样保留；变更经 args 交 amend_impl 落
        # AMEND 事件（fields=files_to_read / reason=derived_projection）并在响应
        # 里列 dropped_reference。值不变时 helper 返回 None，不产生空提交。
        if (patch_files or patch_remove_files
                or patch_depends_present or patch_remove_depends_present):
            from orchd.draft.derive import sync_read_set_projection

            _projection = sync_read_set_projection(target, master)
            if _projection:
                args._read_set_projection = _projection
        # task-amend-patch-write-after-validate：此处仅改内存 master，不落盘。
        # 后续 dry-run 预计算与 amend() 均以内存对象为准（无任何回读文件），落盘
        # 推迟到 amend() 成功之后——失败路径（E007/E025/E028）不留脏 master，
        # 杜绝"失败 amend 污染声明域并致后续 amend 死锁"。

    return patch_task
