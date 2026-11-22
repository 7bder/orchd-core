"""提案注册消费与校验（_consume_registered_proposal/_apply_register_proposals），叶域。"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode, OrchdError
from orchd.contracts.task_schema import DEPENDS_ON_FIELD, ID_FIELD, SOURCE_FIELD
from orchd.schema_policy import required_task_fields, task_field_defaults


#: 注册成功后的草稿归档目录（同 `.orchd/proposals/` 下；被 `.orchd/*` 忽略，不入库）。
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
    """注册必填字段与 schema 缺省值（唯一真源：``schema/_master.schema.json``）。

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
                "schema": "schema/_master.schema.json",
                "hint": ("确认仓库内 schema/_master.schema.json 存在，且 "
                         "tasks[].items.required / default 可解析后重试"),
            }],
        ) from exc
    if not required:
        raise OrchdError(
            ErrorCode.E001,
            "register_schema_unreadable: schema 的 tasks[].required 为空",
            [{
                "schema": "schema/_master.schema.json",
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
) -> dict[str, dict[str, str]]:
    """task-amend-register-channel：读提案 JSON（单任务对象或任务数组）追加到 master。

    注册契约（proposals/ schema 单一来源）：提案须为单个任务对象、任务数组，或
    ``{tasks, serial_order, closeout}`` 串行包信封。信封存在时先按 serial_order
    展开链式 depends_on，并让 closeout 依赖全部子卡；旧数组含 closeout 时必须显式
    覆盖全部子卡。非法提案 fail-fast（调用方在写盘前抛出 → canonical 零修改）：
      ① 文件不存在 / ② JSON 解析失败 / ③ 提案为整份 master（疑似基于过期 canonical，
      缺已有任务）/ ④ 缺必填字段 / ⑤ 重复 id。坏 source 由后续 amend() 的 E025 口径拒绝。

    task-register-derive-defaults（Phase 1，设计 §5）：在**必填校验之后、schema
    default 补齐之前**为缺失的 ``verify_command`` / ``files_to_read`` / ``exempt_files``
    调 ``derive_register_defaults`` 派生补全（优先级 explicit > derived > schema
    default；显式值恒不覆盖）。派生 provenance 形如 ``{task_id: {field: "derived:<来源>"}}``
    返回给调用方（amend 结果键 ``register_provenance``，仅输出、不落盘）；``derive=False``
    整体关闭派生，``disabled_fields`` 是 ``--no-derive <field>`` 的逐字段逃逸口。
    ``project_root=None`` 时（既有单测直调）跳过派生，行为与旧版一致。

    成功注册后由调用方消费本文件（见 :func:`_consume_registered_proposal`）——上述
    任一路径抛出时调用方尚未落盘，草稿原样保留（批量数组同理：一项失败整批不写不删）。
    """
    import json as _json

    proposal_file = Path(register_path)
    if not proposal_file.is_file():
        archived = _archived_copy(proposal_file)
        if archived.is_file():
            # task-debug-claim-register-ux：注册成功后草稿会被归档；重跑同一命令时
            # 必须报「已注册」而不是「文件不存在」（后者把 agent 引向找错文件）。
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
    try:
        data = _json.loads(proposal_file.read_text(encoding="utf-8"))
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
    existing = {t.get(ID_FIELD) for t in master.tasks}
    # 必填字段 / 缺省值真源 = schema（AC1）：schema 增删 required / default 即时生效。
    required, defaults = _schema_task_contract()
    # task-register-derive-defaults：派生 provenance 集合（仅返回给调用方，不落盘）。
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
        if merged:
            register_provenance[str(prop.get(ID_FIELD))] = merged
    return register_provenance


def _append_registered_task(
    master,
    prop,
    *,
    existing: set,
    required: tuple[str, ...],
    defaults: dict,
    register: str,
    derive: bool,
    project_root: Path | None,
    disabled_fields: tuple[str, ...],
    provenance: dict[str, str] | None = None,
) -> dict[str, str]:
    """单卡注册应用（--register 与 --from-intent 共用同一校验/派生/内存落点）。

    ``provenance`` 是 --from-intent 路径在编译期已算好的逐字段来源标注（声明的派生值
    不再重复派生，只做校验与默认补齐）。返回该卡派生 provenance（字段 → derived:<来源>）。
    """
    if not isinstance(prop, dict):
        raise OrchdError(
            ErrorCode.E007,
            "register_proposal_bad_type: 提案项须为任务对象",
            [{"register": register}],
        )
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
                    "按 schema/_master.schema.json 的 tasks[].required 补齐下列字段后重试："
                    + "、".join(missing)
                    + "（带 default 的字段由注册自动补齐，无需手填）"
                ),
            }],
        )
    tid = prop.get(ID_FIELD)
    if tid in existing:
        raise OrchdError(
            ErrorCode.E007,
            f"register_proposal_dup_id: 任务 id 已存在: {tid}",
            [{"register": register, ID_FIELD: tid}],
        )
    register_provenance: dict[str, str] = {}
    if provenance:
        register_provenance.update(
            {str(field): str(source) for field, source in provenance.items() if source})
    # task-register-derive-defaults：必填校验后、schema default 前派生 Layer B
    # 缺省字段（explicit > derived > default；显式值恒不覆盖；--no-derive 关断）。
    if derive and project_root is not None:
        from orchd.draft.derive import derive_register_defaults

        derived = derive_register_defaults(
            prop, master, project_root, disabled=disabled_fields)
        if derived:
            register_provenance.update(derived)
    # schema default 补齐（AC1）：缺省语义由 schema 决定，不再硬编码。
    for field, default in defaults.items():
        if field not in prop:
            prop[field] = copy.deepcopy(default)
    master.raw.setdefault("tasks", []).append(prop)
    existing.add(tid)
    return register_provenance


def _apply_compiled_proposal(
    master,
    proposal: dict,
    provenance: dict[str, str] | None = None,
    *,
    project_root: Path | None = None,
    disabled_fields: tuple[str, ...] = (),
    register: str = "intent",
) -> dict[str, dict[str, str]]:
    """--from-intent 路径 B2：把内存编译出的任务卡应用到内存 master（不写任何盘）。

    与 :func:`_apply_register_proposals` 共用同一校验与派生助手——单一写盘路径由调用方
    （amend 注册门禁 + split.amend + persist）保证，此处只改内存。
    """
    existing = {t.get(ID_FIELD) for t in master.tasks}
    required, defaults = _schema_task_contract()
    tid = str(proposal.get(ID_FIELD))
    merged = _append_registered_task(
        master,
        proposal,
        existing=existing,
        required=required,
        defaults=defaults,
        register=register,
        derive=project_root is not None,
        project_root=project_root,
        disabled_fields=disabled_fields,
        provenance=provenance,
    )
    return {tid: merged} if merged else {}
