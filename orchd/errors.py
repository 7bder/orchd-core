"""Orchd 统一错误处理模块。

本模块提供四个核心组件：
- ErrorCode 枚举：定义 E001–E062 码段的错误码（含 E031/E032/E035
  告警/拒绝码与 E061/E062 卡面完备性告警，统一纳入枚举以保证错误响应契约完整性）。**成员数量以枚举成员
  为准，本处不记账**——历史教训：此处写死的计数与成员数漂移（写 36 实为 38），
  根治见 task-contract-drift-and-metatest-sync，契约由
  tests/test_errors.py::TestErrorCodeDocContract 机器校验。
- OrchdError 异常类：携带错误码、人类可读消息及结构化详情的业务异常基类。
- NotApplicableError 异常类：门禁「环境不适用」信号，与 OrchdError（业务拒绝）
  和普通 Exception（校验故障）共同构成门禁三分类。
- to_json_response 格式化函数：将 OrchdError 转换为 CLI 统一 JSON 错误响应字典。

依赖方向：errors.py 为最底层模块，不导入项目内其他模块。
"""

from __future__ import annotations

from enum import Enum
from typing import Any


class ErrorCode(Enum):
    """全码段错误码枚举（E001–E062，无空洞）。

    成员数量以本枚举成员为准：注释与文档不重复记账，避免与枚举漂移
    （写死计数曾出现「注释 36 / 实际 38」）。码段范围同样由本类 docstring
    声明并被 tests/test_errors.py::TestErrorCodeDocContract 机器校验——
    调整码段时必须同步本行，否则该守卫转红。
    """

    E001 = "file_not_found"
    E002 = "invalid_json"
    E003 = "schema_validation_failed"
    E004 = "dag_cycle"
    E005 = "reference_not_found"
    E006 = "duplicate_id"
    E007 = "invalid_state"
    E008 = "task_not_ready"
    E009 = "already_claimed"
    E010 = "file_conflict"
    E011 = "agent_busy"
    E012 = "lock_timeout"
    E013 = "not_initialized"
    E014 = "verify_command_failed"
    E015 = "merge_conflict"
    E016 = "self_review_blocked"
    E017 = "dirty_workspace"
    E018 = "wrong_branch"
    E019 = "workspace_busy"
    E020 = "out_of_scope_commit"
    E021 = "identity_mismatch"
    E022 = "missing_verify_command"
    E023 = "vague_acceptance_criteria"
    E024 = "verify_command_missing_basetemp"
    # E025 与 task-source-field-schema 同源（该任务 in_review 未 merge，
    # 本任务为保证码序完整同步补充；merge 时定义一致不冲突）
    E025 = "source_reference_not_found"
    E026 = "unexempted_test_coupling"
    E027 = "verify_command_unsafe"  # 含不安全/不兼容段；2026-08-12 起含 --basetemp 路径非跨平台
    E028 = "dry_run_assertion_mismatch"
    E029 = "granularity_overflow"  # 任务拆解粒度越界（R4，warning 级）
    E030 = "runtime_file_integrity"  # 运行时文件完整性校验失败（红线 8 R3，warning 级）
    E031 = "roadmap_landing_warning"  # validate 阶段 ROADMAP 规划章节未落地 IDEAS（warning 级，不判 invalid）
    E032 = "auto_claim_disabled"  # 自动认领被拒（--auto-claim 默认禁用，需 config.allow_auto_claim）
    E033 = "session_identity_missing"  # 写命令需会话身份，但宿主未注入 ORCHD_SESSION_ID（session-id-fingerprint）
    E034 = "retract_not_authorized"  # 撤认归属守卫：仅事件作者本人或 admin 可撤回，跨 agent 撤认他人事件被拒（task-retract-ownership-guard）
    E035 = "session_collision_warning"  # 会话冲突告警（同一工作区多会话碰撞，不阻断命令）
    E036 = "container_root_cwd"  # 纪律护栏：在容器根执行引擎命令被拒（task-container-root-cwd-guard）
    E037 = "verify_reference_drift"  # 声明口径校验：verify_command 引用路径未声明且不存在（阻断级，task-decl-consistency-error-code）
    E038 = "brief_decl_count_mismatch"  # 声明口径校验：brief「files_to_edit 控 N」与实际声明数不一致（warning 级，task-decl-consistency-error-code）
    E039 = "shared_entry_verify_gap"  # 共享入口改动的 verify 覆盖缺口（done 前置阻断，channel A，task-shared-entry-verify-gate）
    E040 = "ac_verify_gap"  # AC 声称「零残留 / 全仓」可判定性质但 verify_command 未覆盖（warning 级，task-ac-verify-coverage）
    E041 = "serial_source_claim_conflict"  # 同 source 串行门：同 source 存在在手（claimed/done/in_review）任务时拒绝 claim 该 source 其他卡（channel A，engine-discipline-hardening 停服施工 2026-10-23）
    E042 = "deps_edge_undeclared"  # 注册期/done 期依赖边未登记（channel A，task-deps-hard-gate）
    E043 = "package_closure_incomplete"  # 分发闭包不完整 / 宿主等价用例缺失（done 前置阻断，语义码 E-PKG-CLOSURE，task-closure-host-parity）
    # 设计绑定码段（design-binding-design §13）：整体顺延一位——E043 已被
    # package_closure_incomplete 占用，故 design 卡从 E044 起；顺序/名称与
    # §13 表逐行一致。
    E044 = "design_card_missing"  # 实现卡 L2/L3 无 design_refs，或 refs 指向不存在的设计卡
    E045 = "design_doc_missing"  # 设计卡声明的文档不存在/未提交
    E046 = "design_not_approved"  # 设计文档 meta.status 不是 approved
    E047 = "design_hash_mismatch"  # 正文哈希与 refs/meta 不一致（stale）
    E048 = "design_ref_invalid"  # section/decision/version 不存在或为空
    E049 = "design_tier_downgrade_requires_exception"  # 无有效 exception 且 effective < computed
    E050 = "design_review_required"  # L3 缺独立设计审查记录
    E051 = "design_self_approval_forbidden"  # 批准指纹等于设计卡作者/claimed_by
    E052 = "design_card_map_invalid"  # card map JSON/依赖/伞包/AC 不合法
    E053 = "design_reconcile_hard_conflict"  # 拆解 reconciliation hard 冲突
    E054 = "design_reconcile_soft_conflict"  # soft 冲突未带 reason/reviewer
    E055 = "design_umbrella_gap"  # 伞包未覆盖全部卡或覆盖越界
    E056 = "design_host_policy_invalid"  # 宿主 design.json 不合法（通道 B）
    E057 = "design_meta_invalid"  # meta JSON/字段/哈希格式不合法（通道 B）
    E058 = "design_path_invalid"  # 文档路径不符合 design_dir/naming（通道 B）
    E059 = "design_note_missing"  # L1 缺四段 note 或为空
    E060 = "source_unparsable"  # Python 源码不可读取/解析（BOM、编码 cookie、语法错误；通道 A，task-pysource-bom-crash）
    E061 = "files_to_read_hint_missing"  # must_read 条目缺 hint（卡面完备性，warning）
    E062 = "brief_too_thin"  # L1 实现卡 brief 不足 80 字（卡面完备性，warning）


# warning 级错误码（设计 §5）：不阻断操作，默认不触发 lesson 注入，仅 agent 主动打点。
WARNING_CODES = frozenset({
    ErrorCode.E023.name,  # vague_acceptance_criteria
    ErrorCode.E026.name,  # unexempted_test_coupling
    ErrorCode.E028.name,  # dry_run_assertion_mismatch
    ErrorCode.E029.name,  # granularity_overflow
    ErrorCode.E030.name,  # runtime_file_integrity
    ErrorCode.E031.name,  # roadmap_landing_warning
    ErrorCode.E035.name,  # session_collision_warning
    ErrorCode.E038.name,  # brief_decl_count_mismatch
    ErrorCode.E040.name,  # ac_verify_gap
    ErrorCode.E061.name,  # files_to_read_hint_missing（卡面完备性）
    ErrorCode.E062.name,  # brief_too_thin（卡面完备性）
})

# 引擎预判「值得上报」的 warning 码（设计 §5.1 信号 A：suggest_report=true）。
SUGGEST_REPORT_CODES = frozenset({
    ErrorCode.E030.name,  # runtime_file_integrity：深层问题征兆，允许主动 lesson 沉淀
})

# L3 裁决层（task-gate-single-pass，设计 §5.4）：gate 规则的适用 scope 词表。
# **纯增量**：不新增、不改动任何 ErrorCode 成员——E 码语义与
# docs/_generated/error-codes.md 均保持原样；gate 只把既有码当作缺口分类键
# （规则库见 orchd/gate/rules.py，判据冻结由 tests/contract/test_gate_single_pass.py 锁定）。
GATE_SCOPES = ("done", "merge", "release")

# 双语境码登记（task-channel-a-severity-param-raise ①）：既属 ``WARNING_CODES``
# （语义上「建议修」）又拥有**通道 A** 位点（可硬阻断）。``to_json_response`` 的
# ``severity`` 由本码表语义决定，**不**由本次响应是否阻断决定 —— 故消费方**不得**据
# ``severity == "warning"`` 推断「本次未阻断」；是否阻断看通道登记（ERROR_CODE_CHANNELS）
# 与调用是否 raise。
# 集合口径由 tests/test_channel_a_severity.py 钉住：
#   == WARNING_CODES ∩ {码 | "A" ∈ ERROR_CODE_CHANNELS[码]}
SEVERITY_WARNING_BUT_BLOCKING = frozenset({
    ErrorCode.E028.name,  # dry_run_assertion_mismatch（A 通道下阻断注册）
    ErrorCode.E029.name,  # granularity_overflow（A 通道下拒绝注册）
    ErrorCode.E030.name,  # runtime_file_integrity（A 通道下阻断回收）
})


def is_warning_code(code_name: str) -> bool:
    """错误码是否为 warning 级（§5）。"""
    return code_name in WARNING_CODES


def is_suggest_report_code(code_name: str) -> bool:
    """错误码是否引擎预判值得上报（§5.1 信号 A）。"""
    return code_name in SUGGEST_REPORT_CODES


class OrchdError(Exception):
    """Orchd 业务异常。

    Attributes:
        code: ErrorCode 枚举成员。
        message: 人类可读的错误描述。
        details: 结构化上下文列表，每项为 dict（如 {"path": ..., "message": ...}）。

    Example:
        >>> raise OrchdError(
        ...     ErrorCode.E001,
        ...     "找不到任务文件",
        ...     [{"path": "/tasks/t1.json"}],
        ... )
        orchd.errors.OrchdError: [E001] 找不到任务文件
    """

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        details: list[dict[str, Any]] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details: list[dict[str, Any]] = details if details is not None else []
        super().__init__(f"[{code.name}] {message}")


class NotApplicableError(Exception):
    """门禁「环境不适用」——该门禁在本环境本就不该执行，属合法降级。

    门禁异常的三分类之一（另见 :class:`OrchdError`）：

    - ``OrchdError``：业务拒绝，携带错误码，原样向上抛、错误码不被改写。
    - ``NotApplicableError``：**环境不适用**（非 git 仓库、非独立任务 worktree、
      任务分支不存在等前提不成立），引擎允许降级跳过，但必须留痕。
    - 其他 ``Exception``：**校验故障**（前提成立但门禁没能跑起来，如 git 超时、
      IO 错误、模块导入失败），必须阻断或至少升级为 E030 告警，绝不静默。

    与「校验故障」严格区分：不适用 = 前提不成立，故障 = 前提成立但门禁没能跑起来。
    抛出后由 :func:`orchd.gitops.run_guard` 捕获并记入 ``degraded`` 列表（可审计），
    不会像 ``except Exception: pass`` 那样静默消失。

    Note:
        为什么放 errors.py 而不是就近定义在 gitops.py：本类是**全引擎通用**的
        门禁语义类型，属错误类型体系成员，而非 git 领域类型。依赖方向
        ``gitops → errors`` 本就存在（``from orchd.errors import ErrorCode,
        OrchdError``），本类归位不新增任何依赖边。
    """


def to_json_response(error: OrchdError) -> dict[str, Any]:
    """将 OrchdError 转换为 CLI 统一 JSON 错误响应格式。

    注意：该函数由 cli.py 统一调用，用于将所有业务异常转换为标准 JSON 输出，
    确保 CLI 的退出码与响应体格式一致。

    设计 §5 扩展：错误响应附加 ``severity``（warning/error）与 ``suggest_report``
    （引擎预判是否值得上报）字段，供 warning 级错误走独立指引、agent 决策是否
    打点 lesson（§5.1 信号 A）。

    返回:
        {"error": {"code": ErrorCode.E003.name, "message": "...", "details": [...],
                   "severity": "error", "suggest_report": false}}
    """
    code_name = error.code.name
    return {
        "error": {
            "code": code_name,
            "message": error.message,
            "details": error.details,
            "severity": "warning" if is_warning_code(code_name) else "error",
            "suggest_report": is_suggest_report_code(code_name),
        }
    }
