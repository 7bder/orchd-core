"""orchd/spec/structure.py — `_master.json` 的结构校验域（W4-S2 拆分，纯搬移）。

来源：``orchd/spec/__init__.py`` 起点 bd808744 的 L57-289（@dataclass ``ValidationError`` /
``Master`` / ``load_master`` / ``_TASK_PHASE_CONTROL_CHARS`` /
``_check_declared_path_control_chars`` / ``_check_task_phase`` / ``validate_structure``），
拆分记录见 design/file-split-program-20261015.md §4.5.2。

依赖方向：structure.py → errors.py / spec.schema（另在 ``load_master`` 内**函数级惰性导入**
``orchd.registry``：保持调用点解析并避免与聚合入口形成加载期环）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode
from orchd.spec.schema import _build_validator, spec_degraded_guard

@dataclass
class ValidationError:
    """单条校验错误。

    Attributes:
        code: 错误码，对应 errors.ErrorCode 中的枚举值（E003/E004/E005/E006）。
        path: 错误定位路径，采用 JSON Path 风格（如 ``$.tasks[0].depends_on[1]``），
              方便前端或日志系统直接定位到 _master.json 中的问题字段。
        message: 人类可读的错误描述。
    """

    code: ErrorCode
    path: str  # JSON Path 风格，如 "$.tasks[0].depends_on"
    message: str


@dataclass
class Master:
    """_master.json 解析后的数据对象。

    封装了从磁盘加载并 JSON 解析后的原始字典（``raw``）以及来源文件路径
    （``source_path``）。各子结构（project / modules / tasks / shared）通过
    ``@property`` 提供延迟访问，避免在不需要时产生额外拷贝。
    """

    raw: dict[str, Any]
    source_path: Path

    @property
    def project(self) -> dict[str, Any]:
        return self.raw.get("project", {})

    @property
    def modules(self) -> list[dict[str, Any]]:
        return self.raw.get("modules", [])

    @property
    def tasks(self) -> list[dict[str, Any]]:
        return self.raw.get("tasks", [])

    @property
    def shared(self) -> dict[str, Any] | None:
        return self.raw.get("shared")

    @property
    def config(self) -> dict[str, Any]:
        """_master.json 顶层 config 段（引擎行为配置，1.1 起支持）。

        当前支持键：
        - ``importance``: derive_importance 阈值覆盖
          （critical/high/normal 三个下界，缺省键回退默认值）。
        """
        return self.raw.get("config", {})


def load_master(path: Path | str) -> Master:
    """加载 _master.json（经注册表抽象层，默认文件后端）。

    保留本入口以兼容既有调用点；实现委托 :func:`orchd.registry.load_registry`，
    切换后端（file / 未来 sqlite）不改调用语义。文件读取与 E001/E002 语义由
    文件后端（``orchd.registry.FileRegistryBackend``）保证。

    Raises:
        OrchdError E001: 文件不存在（由文件后端保证）。
        OrchdError E002: JSON 解析失败（含编码错误，由文件后端保证）。
    """
    from orchd.registry import load_registry

    return load_registry(path)


def _iter_task_dicts(master: Master) -> list[tuple[int, dict[str, Any]]]:
    """安全遍历 tasks 中的对象任务；非数组 tasks / 非对象条目由 schema 报 E003。"""
    raw_tasks = master.raw.get("tasks") if isinstance(master.raw, dict) else None
    if not isinstance(raw_tasks, list):
        return []
    return [
        (index, task)
        for index, task in enumerate(raw_tasks)
        if isinstance(task, dict)
    ]


def _check_declared_path_control_chars(master: Master) -> list[ValidationError]:
    """声明路径控制字符检查（加法式，validate_structure 子步骤）。

    合法路径不可能包含控制字符（L3 pre-commit 钩子按行消费声明列表，
    换行路径可突破生成物注释行注入任意 shell 语句），故归入 E003 结构
    校验（阻断级，fail-closed）。纯 Python 实现，不依赖 jsonschema，
    缺库降级路径下仍执行（见 validate_structure）。
    """
    errors: list[ValidationError] = []
    for i, t in _iter_task_dicts(master):
        tid = t.get("id", "")
        for decl_field in ("files_to_edit", "exempt_files"):
            declared = t.get(decl_field)
            if not isinstance(declared, list):
                continue
            for j, p in enumerate(declared):
                if not isinstance(p, str):
                    continue
                for ch in ("\n", "\r", "\x00"):
                    if ch in p:
                        errors.append(
                            ValidationError(
                                code=ErrorCode.E003,
                                path=f"$.tasks[{i}].{decl_field}[{j}]",
                                message=(
                                    f"task '{tid}': {decl_field}[{j}] contains control "
                                    f"character {ch!r} — declared paths are consumed "
                                    "line-wise by the pre-commit hook "
                                    "(fail-closed, pass9 review F1)"
                                ),
                            ))
    return errors


#: 阶段值不允许出现的控制字符（与声明路径同族：门禁按行消费）。
#: \n/\r 是显式换行；\x00 是 NUL；\v(\x0b)/\f(\x0c) 也是 str.splitlines()
#: 的行边界，会让按行消费的门禁错位——同族风险一并兜底。
_TASK_PHASE_CONTROL_CHARS = ("\n", "\r", "\x00", "\v", "\f")


def _check_task_phase(master: Master) -> list[ValidationError]:
    """任务阶段字段（``tasks[].phase``）值域检查（加法式，接入点见下方）。

    字段非必填；一旦声明则不得为空串、纯空白或含控制字符（换行 / CR / NUL
    会让按行消费的门禁错位，与声明路径控制字符检查同族风险）。非字符串值
    交由 JSON Schema 判类型，本处只拦值域（与声明路径检查同口径）。

    纯 Python 实现、不依赖 jsonschema：schema 层在缺依赖时整体降级跳过
    （``validate_structure`` 的 ImportError 分支），故本函数是阶段值域的
    fail-closed 兜底——降级路径与正常路径**两处均挂载**，任一条路径下非法
    阶段值都会被拦（由 tests/test_spec.py 的降级用例锁定）。

    命名说明：引擎内「阶段」一词已被评审侧语义独占（见 review.py 与
    guide.py 的评审阶段变量），本函数及其局部变量一律以 ``task_`` 前缀与
    之物理隔离，由 tests/contract/test_phase_schema_field.py 用
    ``inspect.getsource`` 断言源码不含评审侧标识符（防后续漂移复用）。
    """
    errors: list[ValidationError] = []
    for i, task in _iter_task_dicts(master):
        task_phase = task.get("phase")
        if task_phase is None:
            continue
        if not isinstance(task_phase, str):
            continue
        if not task_phase.strip():
            errors.append(
                ValidationError(
                    code=ErrorCode.E003,
                    path=f"$.tasks[{i}].phase",
                    message=(
                        f"task '{task.get('id', '')}': phase must not be empty or "
                        f"whitespace-only (got {task_phase!r}); omit the field "
                        f"entirely to opt out of phase gating"
                    ),
                ))
            continue
        for ch in _TASK_PHASE_CONTROL_CHARS:
            if ch in task_phase:
                errors.append(
                    ValidationError(
                        code=ErrorCode.E003,
                        path=f"$.tasks[{i}].phase",
                        message=(
                            f"task '{task.get('id', '')}': phase contains control "
                            f"character {ch!r} — phase values are consumed "
                            f"line-wise by gates (fail-closed)"
                        ),
                    ))
                break
    return errors


#: 设计绑定字段面（task-design-schema）：形状/值域常量集中在 spec 层，
#: 使缺 jsonschema 的降级路径仍能 fail-closed 拒绝非法设计字段。
_DESIGN_TIERS = ("L1", "L2", "L3")
_DESIGN_TIER_RANK = {"L1": 1, "L2": 2, "L3": 3}
_DESIGN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_DESIGN_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_DESIGN_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_DESIGN_DECISION_RE = re.compile(r"^D[1-9][0-9]*$")
_DESIGN_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{12}$")
_DESIGN_REF_KEYS = frozenset(
    {"design_id", "sections", "decisions", "version", "content_hash"}
)
_DESIGN_NOTE_KEYS = frozenset(
    {"problem", "decision", "alternatives", "rollback"}
)
_DESIGN_EXCEPTION_KEYS = frozenset(
    {"reason", "requested_tier", "effective_tier",
     "reviewer_fingerprint", "approved_at"}
)


def _design_field_error(
    index: int, task_id: str, field: str, semantic: str, detail: str
) -> ValidationError:
    """构造设计字段的结构化拒绝（E003 + §13 语义标签）。

    本层只保证 spec 层能拒绝，并把语义写成稳定标签，供后续门禁直接复用。
    E044-E059 码段已由 task-design-gates 落地（E043 已被
    ``package_closure_incomplete`` 占用，设计码段整体顺延一位）。标签对应关系：
    design_card_missing→E044、design_ref_invalid→E048、
    design_tier_downgrade_requires_exception→E049、
    design_note_missing→E059、design_meta_invalid→E057。边界：tier 枚举值非法
    属形状错误，归 design_meta_invalid；只有「有效分级低于 computed 且缺合法
    exception」才用 design_tier_downgrade_requires_exception（避免 E049 的
    hint 误指「申请降级例外」）。
    """
    return ValidationError(
        code=ErrorCode.E003,
        path=f"$.tasks[{index}].{field}",
        message=(
            f"task '{task_id}': {semantic}: {detail} "
            "(design/design-binding-design.md sections 5/13)"
        ),
    )


def _design_errors_for_task(
    task: dict[str, Any], index: int
) -> list[ValidationError]:
    """单任务设计字段形状 + 跨字段约束（纯 Python，不依赖 jsonschema）。"""
    errors: list[ValidationError] = []
    task_id = str(task.get("id", ""))

    def add(field: str, semantic: str, detail: str) -> None:
        errors.append(
            _design_field_error(index, task_id, field, semantic, detail)
        )

    kind = task.get("kind", "implementation")
    if kind not in ("design", "implementation"):
        add("kind", "design_meta_invalid", f"invalid kind {kind!r}")

    if "design_id" in task:
        design_id = task["design_id"]
        if not isinstance(design_id, str) or not _DESIGN_ID_RE.fullmatch(
            design_id
        ):
            add("design_id", "design_ref_invalid",
                f"design_id must match ^[a-z0-9][a-z0-9-]*$ "
                f"(got {design_id!r})")
    if kind == "design":
        card_id = task.get("design_id")
        if not isinstance(card_id, str) or not card_id:
            add("design_id", "design_card_missing",
                "kind=design requires design_id")
        elif task_id != f"task-{card_id}":
            add("design_id", "design_ref_invalid",
                f"design card id must be task-{card_id}")
        if task.get("design_refs"):
            add("design_refs", "design_ref_invalid",
                "design card must not carry design_refs")

    refs = task.get("design_refs")
    if refs is not None:
        if not isinstance(refs, list) or not refs:
            add("design_refs", "design_ref_invalid",
                "design_refs must be a non-empty array")
        else:
            seen: set[str] = set()
            for j, ref in enumerate(refs):
                field = f"design_refs[{j}]"
                if not isinstance(ref, dict):
                    add(field, "design_ref_invalid",
                        "entry must be an object")
                    continue
                unknown = sorted(set(ref) - _DESIGN_REF_KEYS)
                if unknown:
                    add(field, "design_ref_invalid",
                        f"unknown keys {unknown}")
                ref_id = ref.get("design_id")
                if (not isinstance(ref_id, str)
                        or not _DESIGN_ID_RE.fullmatch(ref_id)):
                    add(field + ".design_id", "design_ref_invalid",
                        f"invalid design_id {ref_id!r}")
                elif ref_id in seen:
                    add(field + ".design_id", "design_ref_invalid",
                        f"duplicate design_id {ref_id!r}")
                else:
                    seen.add(ref_id)
                sections = ref.get("sections")
                if (not isinstance(sections, list) or not sections
                        or any(not isinstance(s, str) or not s.strip()
                               for s in sections)):
                    add(field + ".sections", "design_ref_invalid",
                        "sections must be non-empty strings")
                decisions = ref.get("decisions")
                if decisions is not None and (
                    not isinstance(decisions, list)
                    or any(not isinstance(d, str)
                           or not _DESIGN_DECISION_RE.fullmatch(d)
                           for d in decisions)
                ):
                    add(field + ".decisions", "design_ref_invalid",
                        "decisions must be D<n> ids")
                version = ref.get("version")
                if version is not None and (
                    not isinstance(version, str)
                    or not _DESIGN_VERSION_RE.fullmatch(version)
                ):
                    add(field + ".version", "design_ref_invalid",
                        "version must be SemVer")
                content_hash = ref.get("content_hash")
                if content_hash is not None and (
                    not isinstance(content_hash, str)
                    or not _DESIGN_HASH_RE.fullmatch(content_hash)
                ):
                    add(field + ".content_hash", "design_ref_invalid",
                        "content_hash must be sha256:<64 hex>")

    note = task.get("design_note")
    if note is not None:
        if isinstance(note, str):
            # v2 六行块（C6）：单一真源 orchd/spec/note.py；错误带行号。
            from orchd.spec.note import validate as validate_note_v2

            for problem in validate_note_v2(
                    note, brief=str(task.get("brief") or "")):
                add("design_note", "design_note_missing", problem)
        elif isinstance(note, dict):
            # v1 四段对象：存量只读兼容（不迁移、不升级、写入通道拒绝）。
            if set(note) != _DESIGN_NOTE_KEYS:
                add("design_note", "design_note_missing",
                    "note requires exactly problem/decision/"
                    "alternatives/rollback (v1) or a v2 six-line block")
            else:
                for key in ("problem", "decision", "rollback"):
                    value = note[key]
                    if (not isinstance(value, str) or not value.strip()
                            or len(value) > 800):
                        add(f"design_note.{key}", "design_note_missing",
                            f"{key} must be non-empty and <= 800 chars")
                alternatives = note["alternatives"]
                if isinstance(alternatives, str):
                    alt_ok = bool(alternatives.strip()) and len(alternatives) <= 800
                elif isinstance(alternatives, list):
                    alt_ok = bool(alternatives) and all(
                        isinstance(a, str) and bool(a.strip())
                        for a in alternatives
                    )
                else:
                    alt_ok = False
                if not alt_ok:
                    add("design_note.alternatives", "design_note_missing",
                        "alternatives must be non-empty")
        else:
            add("design_note", "design_note_missing",
                "note must be a v2 six-line string (or v1 object for legacy)")

    flags = task.get("risk_flags")
    if flags is not None and (
        not isinstance(flags, list)
        or any(not isinstance(f, str) or not f.strip() for f in flags)
    ):
        add("risk_flags", "design_meta_invalid",
            "risk_flags must be an array of non-empty strings")

    computed = task.get("design_tier_computed")
    effective = task.get("design_tier_effective")
    exception = task.get("design_exception")
    for name in ("design_tier", "design_tier_computed",
                 "design_tier_effective"):
        if name in task and task[name] not in _DESIGN_TIERS:
            add(name, "design_meta_invalid",
                f"{name} must be L1/L2/L3 (got {task[name]!r})")
    if kind != "design" and effective in _DESIGN_TIERS:
        if effective in ("L2", "L3") and not refs and not note:
            # 载体只看有没有 refs（task-design-doc-decision-fields）：无 refs 的
            # L2/L3 与 L1 同口径，四段 note 即可，不再强制补设计文档。
            add("design_note", "design_note_missing",
                f"{effective} implementation card requires design_refs or design_note")
        elif (effective == "L1" and not refs and not note
                and not exception):
            # 降档证据可以是 note（四段）或 exception（五键）任一：exception
            # 自带 reason/reviewer_fingerprint/approved_at，再要求 note 等于同一
            # 事实写两遍（design §11.3 / D8）。
            add("design_note", "design_note_missing",
                "L1 implementation card requires design_note or design_exception")

    if exception is not None:
        if (not isinstance(exception, dict)
                or set(exception) != _DESIGN_EXCEPTION_KEYS):
            add("design_exception", "design_meta_invalid",
                "exception requires exactly the five documented keys")
        else:
            reason = exception["reason"]
            if not isinstance(reason, str) or not reason.strip():
                add("design_exception.reason", "design_meta_invalid",
                    "reason must be non-empty")
            for key in ("requested_tier", "effective_tier"):
                if exception[key] not in _DESIGN_TIERS:
                    add(f"design_exception.{key}", "design_meta_invalid",
                        "tier must be L1/L2/L3")
            fingerprint = exception["reviewer_fingerprint"]
            if (not isinstance(fingerprint, str)
                    or not _DESIGN_FINGERPRINT_RE.fullmatch(fingerprint)):
                add("design_exception.reviewer_fingerprint",
                    "design_meta_invalid",
                    "reviewer_fingerprint must be 12 lowercase hex chars")
            approved = exception["approved_at"]
            if not isinstance(approved, str) or not approved.strip():
                add("design_exception.approved_at", "design_meta_invalid",
                    "approved_at must be non-empty")
            exc_tier = exception["effective_tier"]
            if computed in _DESIGN_TIERS and exc_tier in _DESIGN_TIERS:
                if _DESIGN_TIER_RANK[exc_tier] >= _DESIGN_TIER_RANK[computed]:
                    add("design_exception.effective_tier",
                        "design_tier_downgrade_requires_exception",
                        "exception.effective_tier must be lower than computed")
            else:
                add("design_exception",
                    "design_tier_downgrade_requires_exception",
                    "exception requires design_tier_computed")
            if (effective in _DESIGN_TIERS
                    and exc_tier != effective):
                add("design_tier_effective",
                    "design_tier_downgrade_requires_exception",
                    "effective tier must equal exception.effective_tier")
    if (computed in _DESIGN_TIERS and effective in _DESIGN_TIERS
            and _DESIGN_TIER_RANK[effective] < _DESIGN_TIER_RANK[computed]):
        exc_effective = (
            exception.get("effective_tier")
            if isinstance(exception, dict) else None
        )
        valid = (
            isinstance(exc_effective, str)
            and exc_effective == effective
            and _DESIGN_TIER_RANK.get(exc_effective, 0)
            < _DESIGN_TIER_RANK[computed]
        )
        if not valid:
            add("design_tier_effective",
                "design_tier_downgrade_requires_exception",
                "downgrade requires a valid design_exception")
    return errors


def _check_design_fields(master: Master) -> list[ValidationError]:
    """设计绑定字段检查（加法式，validate_structure 子步骤）。

    纯 Python 实现：schema 层缺 jsonschema 时整体降级跳过，故本检查在降级
    与正常**两条路径均挂载**，保证非法设计字段在任一条路径下都被拦。
    """
    return [
        error
        for index, task in _iter_task_dicts(master)
        for error in _design_errors_for_task(task, index)
    ]


#: orchd 1.7 唯一接受的任务 schema 版本（design D1：v3 单基线，无 v1/v2/未来版本）。
_ACCEPTED_SCHEMA_VERSION = 3


def _check_schema_version(master: Master) -> list[ValidationError]:
    """显式版本门（在调用 jsonschema 之前执行，缺依赖降级路径同样生效）。

    ``schema_version`` 必须是整数且等于 3（``bool`` 不算整数）。缺失、``"3"``、
    1、2、4、``true``、``null`` 等一律返回 E003（path ``$.schema_version``），
    不输出任何迁移/升级提示：orchd 1.7 只接受 v3，不提供任务 schema 迁移或版本
    回退，旧数据须停服归档后用 v3 重新初始化。
    """
    raw = master.raw if isinstance(master.raw, dict) else {}
    missing = "schema_version" not in raw
    version = raw.get("schema_version")
    if (
        not isinstance(version, bool)
        and isinstance(version, int)
        and version == _ACCEPTED_SCHEMA_VERSION
    ):
        return []
    actual = f"{version!r} (missing)" if missing else repr(version)
    return [
        ValidationError(
            code=ErrorCode.E003,
            path="$.schema_version",
            message=(
                f"unsupported schema_version: {actual}; "
                f"orchd 1.7 accepts only schema_version="
                f"{_ACCEPTED_SCHEMA_VERSION}"
            ),
        )
    ]


def validate_structure(
    master: Master,
    degraded_guards: list[dict[str, Any]] | None = None,
) -> list[ValidationError]:
    """基于 JSON Schema（Draft 2020-12）做结构校验（字段类型、必选/可选、枚举值）。

    只看 v3：orchd 1.7 只接受 ``schema_version=3``（整数，``bool`` 不算整数），
    版本门在调用 jsonschema **之前**执行（见 :func:`_check_schema_version`），
    缺失、``"3"``、1、2、4、``true``、``null`` 一律返回 E003（path
    ``$.schema_version``），不输出迁移/升级提示（fail-closed，D1）。
    schema 只从 v3 路径加载（包内 v3 优先，否则源码树 v3），无任何顶层/v2
    回退。返回 E003 错误列表；合法时返回空列表。

    加法式检查（task-pass9-hook-path-injection，pass9 评审 F1）：声明路径
    （files_to_edit / exempt_files）控制字符检查——L3 pre-commit 钩子对声明
    列表按行消费（静态列表与动态允许列表同为行式形态），声明含换行 / CR /
    NUL 会让行式消费错位，换行路径可突破生成物注释行注入任意 shell 语句。
    合法路径不可能包含控制字符，故归入 E003 结构校验（阻断级，fail-closed）。

    加法式检查之二（task-phase-schema-field）：任务阶段字段值域（空串 /
    纯空白 / 控制字符）——schema 层在缺依赖时整体降级，故该检查在降级与
    正常**两条路径均挂载**（见函数体内两处调用），保证 fail-closed。

    加法式检查之三（task-design-schema）：设计绑定字段的形状与跨字段约束
    （kind/design_id/design_refs/design_note/tier/exception）——同样在两条
    路径均挂载；E044-E059 的错误码枚举已由 task-design-gates 落地，本层统一
    以 E003 + §13 语义标签结构化拒绝。

    缺依赖降级（task-spec-lazy-import-degrade）：版本门先行（降级路径同样
    拒绝非 v3）后再尝试构建校验器；jsonschema 缺失时跳过 schema 校验（控制
    字符检查仍执行），返回其错误列表（通常为空）；如传入 ``degraded_guards``
    列表则追加 :func:`spec_degraded_guard` 条目（既有 degraded_guards 通道，
    E030，不新造字段）。依赖齐备时行为与此前逐字一致（E003 错误码零变化）。
    """
    version_errors = _check_schema_version(master)
    if version_errors:
        return version_errors
    try:
        validator = _build_validator(_ACCEPTED_SCHEMA_VERSION)
    except ImportError:
        if degraded_guards is not None:
            degraded_guards.append(spec_degraded_guard())
        return (
            _check_declared_path_control_chars(master)
            + _check_task_phase(master)
            + _check_design_fields(master)
        )
    errors: list[ValidationError] = []
    raw_tasks = master.raw.get("tasks") if isinstance(master.raw, dict) else None
    for err in sorted(validator.iter_errors(master.raw),
                      key=lambda e: list(e.absolute_path)):
        json_path = "$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}"
                                  for p in err.absolute_path)
        # 从 $.tasks[i] 路径解析 task id，增强诊断信息
        tid = None
        for i, p in enumerate(err.absolute_path):
            if isinstance(p, int) and i + 1 < len(err.absolute_path):
                next_p = err.absolute_path[i + 1]
                if (isinstance(next_p, str)
                        and isinstance(raw_tasks, list)
                        and p < len(raw_tasks)
                        and isinstance(raw_tasks[p], dict)):
                    tid = raw_tasks[p].get("id")
                    break
        message = f"task '{tid}': {err.message}" if tid else err.message
        errors.append(
            ValidationError(
                code=ErrorCode.E003,
                path=json_path,
                message=message,
            ))
    # 声明路径控制字符检查（加法式，见 docstring）：非字符串交由上方 JSON
    # Schema 判定类型，这里只拦「合法路径不可能出现的控制字符」。
    errors.extend(_check_declared_path_control_chars(master))
    # 任务阶段字段值域检查（加法式，见 docstring）：两路径同挂载。
    errors.extend(_check_task_phase(master))
    # 设计绑定字段检查（加法式，见 docstring）：两路径同挂载。
    errors.extend(_check_design_fields(master))
    return errors
