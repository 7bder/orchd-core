"""提案注册消费与校验（_consume_registered_proposal/_apply_register_proposals），叶域。"""

from __future__ import annotations

import copy
import json as _json
from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode, OrchdError
from orchd.contracts.task_schema import (
    DEPENDS_ON_FIELD, ID_FIELD, NAME_FIELD, SOURCE_FIELD,
)
from orchd.schema_policy import required_task_fields, task_field_defaults
from orchd.spec.confirm_token import file_token
from orchd.spec.engine_fields import rejected_engine_fields
from orchd.spec.naming import slug_task_id
from orchd.spec.register_fields import REGISTER_DERIVED_FIELDS
from orchd.spec.task_compare import tasks_diff_fields, tasks_equivalent


#: 注册成功后的草稿归档目录（`.orchd/proposals/registered/`）。
_REGISTERED_DIRNAME = "registered"


def _archived_copy(proposal_file: Path) -> Path:
    """返回该提案的归档路径（`proposals/registered/<原名>`）。"""
    return proposal_file.parent / _REGISTERED_DIRNAME / proposal_file.name


def _consume_registered_proposal(proposal_file: Path,
                                project_root: Path) -> dict[str, Any]:
    """注册成功后消费提案草稿（task-hygiene-gate-executor-and-proposal-lifecycle AC1）。

    可逆性依据（不是口头假设，由 tests/test_hygiene_gate_wiring.py 断言）：
    ① 草稿正文已逐字段进 ``_master.json``（同一 JSON 对象 append，非字段映射）；
    ② ``_master.json`` 被 ``.gitignore`` 的 ``!.orchd/_master.json`` 显式反忽略并随注册
       自动提交入库，而草稿本身被 ``.orchd/*`` 规则忽略、零跟踪 ⇒ 注册成功后草稿不含
       独立信息量，删除不丢事实。（引用规则文本而非行号：行号正是本域一直在收口的
       漂移形态。）

    删除走 :func:`orchd.gitops.cleanup._safe_delete`（沙箱把裸 ``Path.unlink`` 劫持为
    「移入回收站」，回收站不可用时 FAIL_CLOSED 抛 OSError → 静默不清理）。幂等：路径
    已不存在视为已消费。

    Args:
        proposal_file: ``--register`` 传入的提案路径。
        project_root: 删除降级的唯一命名基准。

    Returns:
        ``{"path", "consumed", ...}``：``consumed=False`` 时附 ``error`` 与 ``hint``。
        不抛异常——注册已成功（master 已原子落盘），草稿滞留会被卫生门禁
        ``[proposals]`` 检查与 ``doctor --fix`` 再点名一次，故只留痕不反噬注册结果。
    """
    import shutil

    archived = _archived_copy(proposal_file)
    if not proposal_file.exists():
        reason = "already_archived" if archived.exists() else "already_absent"
        return {"path": str(proposal_file), "consumed": True, "reason": reason,
                "archived": str(archived) if archived.exists() else None}
    # task-debug-claim-register-ux：由「删除」改为**归档移动**。删除让重跑同一命令只能
    # 得到「提案文件不存在」；归档后重试可命中原名归档 → 报 register_proposal_dup_id
    # 这句真话，且草稿正文可回溯（原先零信息量丢失）。
    try:
        archived.parent.mkdir(parents=True, exist_ok=True)
        if archived.exists():
            archived.unlink()
        shutil.move(str(proposal_file), str(archived))
    except OSError as exc:
        return {
            "path": str(proposal_file),
            "consumed": False,
            "error": f"{type(exc).__name__}: {exc}",
            "hint": ("注册已成功（任务已入 _master.json），仅草稿未归档；"
                     "可运行 orchd doctor --fix 受管移入 .doctor-backup 后清理"),
        }
    return {
        "path": str(proposal_file),
        "consumed": True,
        "archived": str(archived),
    }


def _closeout_ids(proposals: list[Any]) -> list[str]:
    """本批中 id 以 ``-closeout`` 结尾的任务（收口卡识别口径）。"""
    return [
        str(prop.get(ID_FIELD))
        for prop in proposals
        if isinstance(prop, dict) and str(prop.get(ID_FIELD, "")).endswith("-closeout")
    ]


def _validate_closeout_coverage(
    proposals: list[Any], register: str,
) -> None:
    """旧数组/单任务提案的收口覆盖门：closeout 须显式依赖全部同批子卡。

    ``serial_order`` 信封由 :func:`_expand_serial_order` 自动生成覆盖，不走本函数。
    含 closeout 的批量提案若漏覆盖，注册期直接拒绝（防 2026-10-24 的提前收口事故）。
    """
    closeouts = _closeout_ids(proposals)
    if not closeouts:
        return
    if len(closeouts) > 1:
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_closeout_ambiguous: 同批提案含多个 *-closeout 任务",
            [{
                "register": register,
                "closeouts": closeouts,
                "hint": "一个包只能有一张收口卡；请拆分为多个提案或修正 id",
            }],
        )
    if len(proposals) < 2:
        return
    closeout_id = closeouts[0]
    closeout = next(p for p in proposals if p.get(ID_FIELD) == closeout_id)
    others = {
        str(p.get(ID_FIELD)) for p in proposals
        if isinstance(p, dict) and p.get(ID_FIELD) != closeout_id
    }
    missing = others - set(closeout.get(DEPENDS_ON_FIELD) or [])
    if missing:
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_closeout_uncovered: closeout 未显式依赖本批全部子卡",
            [{
                "register": register,
                "closeout": closeout_id,
                "missing": sorted(missing),
                "hint": ("含 closeout 的批量提案须让 closeout 覆盖全部非 closeout 任务；"
                         "或改用 {tasks, serial_order, closeout} 信封自动展开"),
            }],
        )


def _expand_serial_order(data: dict, register: str) -> list[dict]:
    """校验并展开 ``{tasks, serial_order, closeout}`` 串行包信封。

    触发条件（全部满足）：唯一 ``*-closeout``、同 source、全为新任务（由调用方
    的重复 id 检查兜底）、``serial_order`` 是除 closeout 外全部 id 的排列、各卡
    无非空显式 ``depends_on``。展开为链：首张 []，第 N 张 [N-1]；closeout 依赖
    ``serial_order`` 全部任务。
    """
    tasks = data.get("tasks")
    order = data.get("serial_order")
    closeout = data.get("closeout")
    if not isinstance(tasks, list) or not tasks:
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_tasks_invalid: serial_order 信封缺少非空 tasks 数组",
            [{"register": register}],
        )
    if not isinstance(order, list) or not order:
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_order_invalid: serial_order 须为非空数组",
            [{"register": register}],
        )
    if not isinstance(closeout, str) or not closeout:
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_closeout_missing: serial_order 信封缺少 closeout id",
            [{"register": register}],
        )
    if not all(isinstance(prop, dict) for prop in tasks):
        raise OrchdError(
            ErrorCode.E007,
            "register_proposal_bad_type: tasks 项须为任务对象",
            [{"register": register}],
        )
    ids = [str(prop.get(ID_FIELD, "")) for prop in tasks]
    if not all(ids):
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_task_id_missing: tasks 中有任务缺 id",
            [{"register": register}],
        )
    closeouts = _closeout_ids(tasks)
    if closeouts != [closeout]:
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_closeout_ambiguous: closeout 须为本批唯一 *-closeout",
            [{
                "register": register,
                "closeout": closeout,
                "closeouts": closeouts,
            }],
        )
    others = [tid for tid in ids if tid != closeout]
    if not all(isinstance(tid, str) for tid in order):
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_order_type: serial_order 项须为字符串 id",
            [{"register": register}],
        )
    if len(set(order)) != len(order):
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_order_duplicate: serial_order 含重复 id",
            [{"register": register}],
        )
    if len(order) != len(others) or set(order) != set(others):
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_order_mismatch: serial_order 须为除 closeout 外全部 id 的排列",
            [{
                "register": register,
                "missing": sorted(set(others) - set(order)),
                "extra": sorted(set(order) - set(others)),
            }],
        )
    sources = {prop.get(SOURCE_FIELD) for prop in tasks}
    if len(sources) != 1 or not next(iter(sources)):
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_source_mismatch: serial_order 包须同 source 且 source 非空",
            [{"register": register, "sources": sorted(str(s) for s in sources)}],
        )
    explicit = [prop.get(ID_FIELD) for prop in tasks if prop.get(DEPENDS_ON_FIELD)]
    if explicit:
        raise OrchdError(
            ErrorCode.E007,
            "register_serial_depends_conflict: serial_order 与显式 depends_on 不可混用",
            [{"register": register, "tasks": explicit}],
        )
    by_id = {str(prop[ID_FIELD]): prop for prop in tasks}
    previous: list[str] = []
    for tid in order:
        by_id[tid][DEPENDS_ON_FIELD] = list(previous)
        previous = [tid]
    by_id[closeout][DEPENDS_ON_FIELD] = list(order)
    return tasks


def _schema_task_contract() -> tuple[tuple[str, ...], dict[str, Any]]:
    """注册必填字段与 schema 缺省值（唯一真源：``schema/v3/_master.schema.json``）。

    task-engine-defect-fix-unified-u8 AC1：旧实现把 11 字段清单硬编码在代码里，
    与 schema ``tasks[].required``（6 项）及 ``rules/intake.md`` 三处漂移。改为
    直接读 schema；schema 不可读时 fail-closed（E001）——退化成手写清单会重新
    制造第二真源。

    Returns:
        ``(required, defaults)``：必填字段名（排序稳定）与带 default 的缺省值表。
    """
    try:
        required = tuple(sorted(required_task_fields()))
        defaults = dict(task_field_defaults())
    except Exception as exc:  # noqa: BLE001 —— schema 缺失/损坏都必须显式失败
        raise OrchdError(
            ErrorCode.E001,
            f"register_schema_unreadable: 无法读取 schema 的 tasks[] 契约: {exc}",
            [{
                "schema": "schema/v3/_master.schema.json",
                "hint": ("确认仓库内 schema/v3/_master.schema.json 存在，且 "
                         "tasks[].items.required / default 可解析后重试"),
            }],
        ) from exc
    if not required:
        raise OrchdError(
            ErrorCode.E001,
            "register_schema_unreadable: schema 的 tasks[].required 为空",
            [{
                "schema": "schema/v3/_master.schema.json",
                "hint": "schema 的 properties.tasks.items.required 必须列出注册必填字段",
            }],
        )
    return required, defaults


def _apply_register_proposals(
    master,
    register_path: str,
    *,
    derive: bool = True,
    project_root: Path | None = None,
    disabled_fields: tuple[str, ...] = (),
    confirm_token: str | None = None,
) -> dict[str, dict[str, str]]:
    """读提案 JSON（单任务对象 / 数组 / 串行包信封）并注册进 master。

    顺序：令牌校验 → 解析 → 结构校验 → 必填 → 引擎字段 → 幂等/追加。
    同 id 语义等价返回 ``{"_already_registered": "true"}``（no-op），不等抛 E007。
    派生 provenance 仅返回调用方，不落盘；``project_root=None`` 时跳过派生。
    """
    proposal_file = Path(register_path)
    if not proposal_file.is_file():
        archived = _archived_copy(proposal_file)
        if archived.is_file():
            raise OrchdError(
                ErrorCode.E007,
                f"register_proposal_dup_id: 提案 {proposal_file.name} 此前已注册成功"
                "（草稿已归档，非文件缺失）",
                [{
                    "register": str(proposal_file),
                    "archived": str(archived),
                    "reason": "register_proposal_dup_id",
                    "hint": ("该提案已入库：先用 status 核对该任务是否已存在；确需重新注册"
                             "请改写 id 后新建提案，不要重跑旧路径"),
                }],
            )
        raise OrchdError(
            ErrorCode.E007,
            "register_proposal_missing: 提案文件不存在",
            [{
                "register": str(proposal_file),
                "reason": "register_proposal_missing",
                "hint": ("传入 proposals/<id>.json（单任务对象）路径；若此前已注册成功，"
                         f"草稿会被归档到 {proposal_file.parent / _REGISTERED_DIRNAME}/，"
                         "请用 status 核对任务是否已入库"),
            }],
        )

    # 令牌先于解析：缺失时不产生任何诊断/读取副作用。
    try:
        digest = file_token(proposal_file)
    except OSError as exc:
        raise OrchdError(
            ErrorCode.E001,
            f"register_proposal_unreadable: {exc}",
            [{"register": str(proposal_file)}],
        ) from exc
    provided = str(confirm_token or "").strip()
    if not provided:
        raise OrchdError(
            ErrorCode.E007,
            "register_confirmation_missing: 注册必须携带 --confirm-token（显式确认）",
            [{
                "reason": "register_confirmation_missing",
                "register": str(proposal_file),
                "confirm_token": digest,
                "hint": ("先运行 python .orchd/__main__.py draft check --proposal "
                         f"{proposal_file} 取得 confirm_token；令牌必须来自用户消息，"
                         "沉默/未表态/推定同意均不构成确认"),
            }],
        )
    if provided != digest:
        raise OrchdError(
            ErrorCode.E007,
            "register_confirmation_stale: 提案字节已变化，确认令牌过期",
            [{
                "reason": "register_confirmation_stale",
                "register": str(proposal_file),
                "expected_token": digest,
                "provided_token": provided,
                "hint": ("提案在确认后被改动或令牌抄错：重新运行 draft check "
                         f"--proposal {proposal_file}，确认最新内容后再注册"),
            }],
        )

    raw_bytes = proposal_file.read_bytes()
    try:
        data = _json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise OrchdError(
            ErrorCode.E002,
            f"register_proposal_invalid_json: {exc}",
            [{"register": str(proposal_file)}],
        )
    if isinstance(data, dict) and "serial_order" in data:
        proposals = _expand_serial_order(data, str(proposal_file))
    elif isinstance(data, dict) and "tasks" in data:
        raise OrchdError(
            ErrorCode.E007,
            "register_proposal_is_master: 提案应为单个任务对象、任务数组或 "
            "{tasks, serial_order, closeout} 串行包信封；收到整份 master"
            "（疑似基于过期 canonical，缺已有任务）",
            [{
                "register": str(proposal_file),
                "hint": "请把单任务定义写入 proposals/<id>.json 后重试",
            }],
        )
    else:
        proposals = data if isinstance(data, list) else [data]
        _validate_closeout_coverage(proposals, str(proposal_file))
    existing = {
        str(t.get(ID_FIELD)): t
        for t in master.tasks
        if isinstance(t, dict) and t.get(ID_FIELD)
    }
    # 必填/缺省真源 = schema（AC1）。
    required, defaults = _schema_task_contract()
    register_provenance: dict[str, dict[str, str]] = {}
    for prop in proposals:
        merged = _append_registered_task(
            master,
            prop,
            existing=existing,
            required=required,
            defaults=defaults,
            register=str(proposal_file),
            derive=derive,
            project_root=project_root,
            disabled_fields=disabled_fields,
        )
        tid = str(prop.get(ID_FIELD) or "")
        if merged.pop("_already_registered", None):
            register_provenance[tid] = {"_already_registered": "true"}
        else:
            register_provenance[tid] = merged
    return register_provenance


def _append_registered_task(
    master,
    prop,
    *,
    existing: dict[str, dict],
    required: tuple[str, ...],
    defaults: dict,
    register: str,
    derive: bool,
    project_root: Path | None,
    disabled_fields: tuple[str, ...],
    provenance: dict[str, str] | None = None,
) -> dict[str, str]:
    """单卡注册：id 派生 / 引擎字段封锁 / 语义幂等；返回派生 provenance。"""
    if not isinstance(prop, dict):
        raise OrchdError(
            ErrorCode.E007,
            "register_proposal_bad_type: 提案项须为任务对象",
            [{"register": register}],
        )
    # 引擎所有权字段只能由引擎/design exception 写入。
    rejected = rejected_engine_fields(prop)
    if rejected:
        raise OrchdError(
            ErrorCode.E007,
            "engine_owned_field: 提案不得携带引擎计算字段：" + "、".join(rejected),
            [{
                "reason": "engine_owned_field",
                "register": register,
                "fields": rejected,
                "hint": ("删掉这些键：design_tier* 由引擎按写集计算，"
                         "design_exception 走 design exception 通道；"
                         "design_note / design_refs 可保留，由注册门禁校验"),
            }],
        )
    # id 缺省派生：name → 确定性 task-<slug>。
    derived_id = not str(prop.get(ID_FIELD) or "").strip()
    if derived_id:
        name = str(prop.get(NAME_FIELD) or "").strip()
        if name:
            prop[ID_FIELD] = slug_task_id(name)
    missing = [f for f in required if f not in prop]
    if missing:
        raise OrchdError(
            ErrorCode.E007,
            "register_proposal_missing_fields: 提案缺 schema 必填字段",
            [{
                "register": register,
                "reason": "register_proposal_missing_fields",
                "missing": missing,
                "required": list(required),
                "hint": (
                    "按 schema/v3/_master.schema.json 的 tasks[].required 补齐下列字段后重试："
                    + "、".join(missing)
                    + "（id 可由 name 自动派生；带 default 的字段由注册自动补齐，无需手填）"
                ),
            }],
        )
    tid = str(prop.get(ID_FIELD) or "")
    register_provenance: dict[str, str] = {}
    if derived_id:
        register_provenance[ID_FIELD] = f"derived:slug({prop.get(NAME_FIELD)})"
    if provenance:
        register_provenance.update(
            {str(field): str(source) for field, source in provenance.items() if source})
    existing_task = existing.get(tid)
    if existing_task is not None:
        # 语义级幂等：剔除机械派生字段后比较；等价 no-op，不等 E007+diff_fields。
        derived_fields = {
            field for field in REGISTER_DERIVED_FIELDS if field not in prop
        }
        derived_fields.update(field for field in defaults if field not in prop)
        if derived_id:
            derived_fields.add(ID_FIELD)
        if tasks_equivalent(existing_task, prop, derived_fields=derived_fields):
            return {"_already_registered": "true"}
        diff_fields = tasks_diff_fields(
            existing_task, prop, derived_fields=derived_fields)
        raise OrchdError(
            ErrorCode.E007,
            f"register_proposal_dup_id: 任务 id 已存在且提案与既有定义不一致: {tid}",
            [{
                "reason": "register_proposal_dup_id",
                "register": register,
                ID_FIELD: tid,
                "diff_fields": diff_fields,
                "hint": (f"同 id 语义变更请走既有 `amend --task {tid}` 更新通道；"
                         "幂等重放应保持语义一致。不一致字段："
                         + "、".join(diff_fields)),
            }],
        )
    # 派生 Layer B 缺省字段（explicit > derived > default）。
    if derive and project_root is not None:
        from orchd.draft.derive import derive_register_defaults

        derived = derive_register_defaults(
            prop, master, project_root, disabled=disabled_fields)
        if derived:
            register_provenance.update(derived)
    # schema default 补齐（AC1）。
    for field, default in defaults.items():
        if field not in prop:
            prop[field] = copy.deepcopy(default)
    master.raw.setdefault("tasks", []).append(prop)
    existing[tid] = prop
    return register_provenance
