"""策略阈值单一真源（residual-convergence 五层之一：policy）。

所有数值阈值的**真源**都在本模块的 :data:`LIMITS` 注册表：消费方经
``orchd.policy.get(name)`` / :func:`value` 取值，禁止在消费模块直接写字面量
（接线由 ``task-policy-limits-wire`` 完成：verify/regression/control/store/
filesystem/lockfile/locks/census 八处已改为本模块取值）。

每条 :class:`Limit` 逐字记录注册时的现状默认值，来源行号见各条
``description``/模块注释：

- verify 默认 120s —— ``orchd/onboard/lifecycle/core/verify.py:27``；
- verify 递增预算每目标 20s / 硬顶 600s —— ``task-contract-format-single``
  （:func:`orchd.onboard.lifecycle.core.verify._verify_budget_for_targets`）；
- verify 并发度默认 0（串行）—— ``task-verify-contract-single`` D4-3
  （:func:`orchd.spec.verify_cmd.render_pytest_params` 的唯一取值口）；
- 审查复跑封顶 120s —— ``verify.py:183-184``；
- verify 侧存档全量回归 300s —— ``verify.py:30``（域内无消费点，不重导出）；
- 全量回归 600s —— ``orchd/onboard/lifecycle/regression.py:32``；
- control 侧全量回归 300s —— ``orchd/onboard/control.py:93``；
- claim stale 600s —— ``orchd/onboard/control.py:104``；
- review stale 300s —— ``orchd/ledger/store_types.py:130``；
- store 锁 10s —— ``orchd/storage/filesystem.py:246``；
- lockfile 默认 10s —— ``orchd/lockfile.py:84``；
- intake 持有 120s / 等待 60s —— ``orchd/ledger/locks.py:52-55``；
- census 文件 500 / 函数 300 / 类 500 —— ``orchd/guards/census.py:52-54``；
- session TTL 1440min —— ``orchd/ledger/session.py:77``；
- handoff 4096B —— ``orchd/review/handoff.py:241``。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping

from orchd.constants import (
    ORCHD_CLAIM_STALE_SECS_ENV,
    ORCHD_INTAKE_LOCK_WAIT_SECS_ENV,
    ORCHD_LEASE_TTL_SECS_ENV,
    ORCHD_REVIEW_STALE_SECS_ENV,
    ORCHD_SESSION_TTL_MIN_ENV,
)

__all__ = (
    "LIMITS",
    "LIMIT_KINDS",
    "RATCHET_BLOCK",
    "RATCHET_OK",
    "RATCHET_STATUSES",
    "RATCHET_WAIVER_REQUIRED",
    "RATCHET_WARN",
    "Limit",
    "RatchetDecision",
    "as_dict",
    "check",
    "check_limits",
    "get",
    "ratchet_decide",
    "render_markdown",
    "value",
)

#: 阈值名的合法形态：小写点分（``<域>.<项>``）。
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")

#: handoff 阈值环境变量名（真源在 ``orchd/review/handoff.py:242``；此处只读镜像，
#: 避免 policy（低层）导入 review（上层）形成越层边）。
_HANDOFF_MAX_BYTES_ENV = "ORCHD_HANDOFF_MAX_BYTES"


@dataclass(frozen=True)
class Limit:
    """单条阈值的完整声明（只读）。

    ``kind`` 区分两种语义（engine-ization 二期 §7.4）：

    - ``limit``（缺省）：普通数值阈值，默认值必须为正；
    - ``switch``：灰度开关，只允许 0 / 1（``default=0`` 合法，``hard_max=1``），
      用于「默认关闭、显式开启」的行为开关，如 ``verify.selection``。
    """

    name: str
    default: float
    hard_max: float
    unit: str
    waiver_required: bool
    doc_anchor: str
    description: str
    env: str | None = None
    kind: str = "limit"
    #: 允许的下限（``None`` = 沿用历史口径「普通阈值须为正」）。仅当某条阈值的
    #: 语义上「0 是合法默认」时显式声明（如 ``verify.xdist_workers`` 的 0=串行）。
    min_value: float | None = None


#: ``Limit.kind`` 的合法取值。
LIMIT_KINDS: frozenset[str] = frozenset({"limit", "switch"})


#: 策略阈值注册表（顺序即 ``policy show`` 的展示顺序）。
LIMITS: dict[str, Limit] = {
    "verify.timeout_s": Limit(
        name="verify.timeout_s",
        default=120,
        hard_max=600,
        unit="s",
        waiver_required=True,
        doc_anchor=".orchd/rules/verify.md",
        description="done 前置 verify 默认预算；任务级 verify_timeout_seconds 可配到硬上限",
    ),
    "verify.budget_per_target_s": Limit(
        name="verify.budget_per_target_s",
        default=20,
        hard_max=120,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/verify.md",
        description=(
            "verify 预算按 pytest 目标数递增的每目标增量（第 2 个目标起计，"
            "task-contract-format-single D3）"
        ),
    ),
    "verify.budget_hard_cap_s": Limit(
        name="verify.budget_hard_cap_s",
        default=600,
        hard_max=900,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/verify.md",
        description=(
            "verify 递增预算的硬顶（基础 + 每目标增量不得超过本值，"
            "task-contract-format-single D3）"
        ),
    ),
    "verify.xdist_workers": Limit(
        name="verify.xdist_workers",
        default=0,
        hard_max=16,
        unit="workers",
        waiver_required=False,
        doc_anchor=".orchd/rules/verify.md",
        description=(
            "verify 定向档的 pytest 并发度（0=串行主进程；宿主 pyproject addopts "
            "在执行前被 -o addopts= 清空，故宿主怎么写都不改变 verify 语义，"
            "task-verify-contract-single D4-3）"
        ),
        env="ORCHD_VERIFY_XDIST_WORKERS",
        min_value=0,
    ),
    "verify.rerun_timeout_s": Limit(
        name="verify.rerun_timeout_s",
        default=120,
        hard_max=120,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/verify.md",
        description="审查认领侧复跑封顶（min(任务级预算, 本值)，不得挂住审查动作）",
    ),
    "verify.full_regression_timeout_s": Limit(
        name="verify.full_regression_timeout_s",
        default=300,
        hard_max=600,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/verify.md",
        description=(
            "verify 域存档常量（域内无消费点，仅作搬移前后对照）；"
            "真源仍是 regression.full_timeout_s 的 600s"
        ),
    ),
    "verify.selection": Limit(
        name="verify.selection",
        default=0,
        hard_max=1,
        unit="bool",
        waiver_required=False,
        doc_anchor="docs/runtime-spec.md",
        description=(
            "影响域测试选择灰度开关（0=原始 verify_command 全量执行，"
            "1=targeted 且 coverage proof 完整时按 VerifyPlan 缩面）"
        ),
        env="ORCHD_VERIFY_SELECTION",
        kind="switch",
    ),
    "regression.full_timeout_s": Limit(
        name="regression.full_timeout_s",
        default=600,
        hard_max=600,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/verify.md",
        description="lifecycle 全量回归冒烟超时（失败仅告警不阻断 done）",
    ),
    "control.full_regression_timeout_s": Limit(
        name="control.full_regression_timeout_s",
        default=300,
        hard_max=300,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/verify.md",
        description="control 侧全量回归冒烟超时（与 lifecycle 侧口径分离，保持现状）",
    ),
    "claim.stale_s": Limit(
        name="claim.stale_s",
        default=600,
        hard_max=3600,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/session.md",
        description="实现认领失联判定窗口（跨 agent 撤认放行阈值）",
        env=ORCHD_CLAIM_STALE_SECS_ENV,
    ),
    "watchdog.timeout_min": Limit(
        name="watchdog.timeout_min",
        default=60,
        hard_max=1440,
        unit="min",
        waiver_required=False,
        doc_anchor=".orchd/rules/session.md",
        description="watchdog / status 的 stuck 级僵死判定窗口（--timeout 覆盖）",
    ),
    "review.stale_s": Limit(
        name="review.stale_s",
        default=300,
        hard_max=1800,
        unit="s",
        waiver_required=True,
        doc_anchor=".orchd/rules/review.md",
        description="审查认领失联判定窗口（僵尸审查认领接管阈值）",
        env=ORCHD_REVIEW_STALE_SECS_ENV,
    ),
    # task-claim-lease-heartbeat：租约心跳 TTL（实现/审查共用）。心跳由
    # ``session heartbeat`` / ``review --heartbeat`` 只写 runtime，不写账本事件；
    # 心跳超过该值才判 stale（长时间读文件按节奏续租即不会误伤）。
    "lease.ttl_s": Limit(
        name="lease.ttl_s",
        default=1800,
        hard_max=3600,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/session.md",
        description="租约心跳 TTL（实现/审查共用；心跳超过该值判 stale）",
        env=ORCHD_LEASE_TTL_SECS_ENV,
    ),
    "retract.cooldown_s": Limit(
        name="retract.cooldown_s",
        default=300,
        hard_max=1800,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/session.md",
        description="retract 认领冷却期（区分「主动放弃」与「临时撤回」，--force 可绕过）",
    ),
    "store.lock_timeout_s": Limit(
        name="store.lock_timeout_s",
        default=10,
        hard_max=60,
        unit="s",
        waiver_required=False,
        doc_anchor="docs/runtime-spec.md",
        description="账本 Store 排他锁阻塞等待上限（超时 E012）",
    ),
    "lockfile.default_timeout_s": Limit(
        name="lockfile.default_timeout_s",
        default=10,
        hard_max=60,
        unit="s",
        waiver_required=False,
        doc_anchor="docs/runtime-spec.md",
        description="ExclusiveFileLock.acquire 默认阻塞超时",
    ),
    "lockfile.poll_interval_s": Limit(
        name="lockfile.poll_interval_s",
        default=0.05,
        hard_max=1,
        unit="s",
        waiver_required=False,
        doc_anchor="docs/runtime-spec.md",
        description="ExclusiveFileLock 阻塞获取时的轮询间隔（重试退避基数）",
    ),
    "lockfile.retry_after_s": Limit(
        name="lockfile.retry_after_s",
        default=5,
        hard_max=30,
        unit="s",
        waiver_required=False,
        doc_anchor="docs/runtime-spec.md",
        description="E012 锁超时响应里的 retry_after_s（幂等命令自动等待后再试一次）",
    ),
    "intake.lock_timeout_s": Limit(
        name="intake.lock_timeout_s",
        default=120,
        hard_max=600,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/intake.md",
        description="准入写持有 .intake.lock 的超时（超时视为僵死锁，watchdog 可巡检）",
    ),
    "intake.lock_wait_s": Limit(
        name="intake.lock_wait_s",
        default=60,
        hard_max=300,
        unit="s",
        waiver_required=True,
        doc_anchor=".orchd/rules/intake.md",
        description="准入写获取锁的阻塞等待上限（超时 E012）",
        env=ORCHD_INTAKE_LOCK_WAIT_SECS_ENV,
    ),
    "census.file_max_lines": Limit(
        name="census.file_max_lines",
        default=500,
        hard_max=1000,
        unit="lines",
        waiver_required=True,
        doc_anchor=".orchd/shared/conventions.md",
        description="file_census 单文件行数上限（棘轮只降不升，放宽须 waiver）",
    ),
    "census.function_max_lines": Limit(
        name="census.function_max_lines",
        default=300,
        hard_max=500,
        unit="lines",
        waiver_required=True,
        doc_anchor=".orchd/shared/conventions.md",
        description="file_census 单函数行数上限（仅报告；放宽须 waiver）",
    ),
    "census.class_max_lines": Limit(
        name="census.class_max_lines",
        default=500,
        hard_max=1000,
        unit="lines",
        waiver_required=True,
        doc_anchor=".orchd/shared/conventions.md",
        description="file_census 单类行数上限",
    ),
    # task-ratchet-tiered：分级棘轮噪声带（默认 50 行，覆盖存量/legacy/总量小幅增长）。
    "ratchet.census_noise_lines": Limit(
        name="ratchet.census_noise_lines",
        default=50,
        hard_max=50,
        unit="lines",
        waiver_required=False,
        doc_anchor=".orchd/shared/conventions.md",
        description="census 存量/legacy/总量增长判 ok 的噪声带（默认 50 行）",
        min_value=0,
    ),
    "ratchet.coverage_noise_pct": Limit(
        name="ratchet.coverage_noise_pct",
        default=0.1,
        hard_max=5,
        unit="%",
        waiver_required=False,
        doc_anchor="docs/runtime-spec.md",
        description=(
            "覆盖率下限判定的统计抖动噪声带（对齐 "
            "scripts/check_coverage_baseline.py 的 tolerance）"
        ),
        min_value=0,
    ),
    "ratchet.verify_noise_s": Limit(
        name="ratchet.verify_noise_s",
        default=0,
        hard_max=60,
        unit="s",
        waiver_required=False,
        doc_anchor=".orchd/rules/verify.md",
        description="verify 预算增长判 ok 的噪声带（默认 0）",
        min_value=0,
    ),
    "session.ttl_minutes": Limit(
        name="session.ttl_minutes",
        default=1440,
        hard_max=10080,
        unit="min",
        waiver_required=True,
        doc_anchor=".orchd/rules/session.md",
        description="会话身份 TTL（默认 24h；判死口径单一真源）",
        env=ORCHD_SESSION_TTL_MIN_ENV,
    ),
    "handoff.max_bytes": Limit(
        name="handoff.max_bytes",
        default=4096,
        hard_max=65536,
        unit="bytes",
        waiver_required=True,
        doc_anchor="docs/runtime-spec.md",
        description="审查交接/返回负载体积上限（超出裁剪，ref 二次取回）",
        env=_HANDOFF_MAX_BYTES_ENV,
    ),
}


def _env_value(limit: Limit) -> float | None:
    """环境变量覆盖值：未声明 env / 未设置 / 非法值 / 解析失败一律 ``None``（回退默认）。

    - ``kind="switch"``：只接受 ``0`` / ``1``（灰度开关，0 是合法值）；
    - 普通 ``limit``：只接受正数（与原接线前口径逐字一致）；声明了 ``min_value``
      的条目按该下限判定（如 ``verify.xdist_workers`` 的 0=串行）。

    只做取值合法性判定，**不在此按硬上限钳制**——硬上限用于 ``policy check`` 与
    waiver 判定，钳制动作留给 ``task-waiver-ledger``。
    """
    if not limit.env:
        return None
    raw = os.environ.get(limit.env)
    if not raw:
        return None
    try:
        parsed = float(raw)
    except ValueError:
        return None
    if limit.kind == "switch":
        return parsed if parsed in (0.0, 1.0) else None
    if limit.min_value is not None:
        return parsed if parsed >= limit.min_value else None
    return parsed if parsed > 0 else None


def get(name: str) -> Limit:
    """按名取阈值声明；未知名称抛 ``KeyError``（fail-closed，不容拼写漂移）。

    返回的 ``default`` 是**生效值**：该条声明了 ``env`` 且环境变量给出合法覆盖时，
    用覆盖值替换（见 :func:`_env_value`）；否则为注册表现值。
    """
    limit = LIMITS[name]
    override = _env_value(limit)
    return limit if override is None else replace(limit, default=override)


def value(name: str) -> float:
    """按名取生效值（消费点接线用；env 覆盖语义同 :func:`get`）。"""
    return get(name).default


RATCHET_OK = "ok"
RATCHET_WARN = "warn"
RATCHET_WAIVER_REQUIRED = "waiver_required"
RATCHET_BLOCK = "block"
RATCHET_STATUSES: frozenset[str] = frozenset(
    {RATCHET_OK, RATCHET_WARN, RATCHET_WAIVER_REQUIRED, RATCHET_BLOCK}
)


@dataclass(frozen=True)
class RatchetDecision:
    """一次棘轮判定的纯结果（census / coverage / verify 共用）。

    ``status`` 四态：``ok``（未增长或落在噪声带内）/ ``warn``（读路径增长提示，
    不阻断只读检查）/ ``waiver_required``（写路径增长，须有效 waiver）/
    ``block``（越过 ``hard_max``，waiver 也不放行）。
    """

    kind: str
    old: float
    new: float
    status: str
    direction: str
    growth: float
    noise_band: float
    hard_limit: float | None
    waived: bool
    next_action: str

    def as_dict(self) -> dict[str, Any]:
        """机器可读形态（报告 / CLI JSON 复用；键序稳定）。"""
        return {
            "kind": self.kind,
            "old": self.old,
            "new": self.new,
            "status": self.status,
            "direction": self.direction,
            "growth": self.growth,
            "noise_band": self.noise_band,
            "hard_limit": self.hard_limit,
            "waived": self.waived,
            "next_action": self.next_action,
        }


def _default_noise_band(kind: str) -> float:
    """按域名取注册表噪声带；未登记域名回退 0（只降不升的默认口径）。"""
    if kind.startswith("census."):
        return float(value("ratchet.census_noise_lines"))
    if kind.startswith("coverage."):
        return float(value("ratchet.coverage_noise_pct"))
    if kind.startswith("verify."):
        return float(value("ratchet.verify_noise_s"))
    return 0.0


def ratchet_decide(
    kind: str,
    old: float,
    new: float,
    context: Mapping[str, Any] | None = None,
) -> RatchetDecision:
    """统一分级棘轮判定（纯函数，不读盘、不写账本、不抛业务异常）。

    Args:
        kind: 阈值名（登记过的名字从 :data:`LIMITS` 取 ``hard_max``；
            未登记的名字须由 ``context`` 给出硬边界）。
        old: 基线值；``new``: 本次实测/拟写入值。
        context: 可选项——
            ``direction``：``"up"``（默认，变大即放宽，如行数/预算）或
            ``"down"``（变小即放宽，如覆盖率下限）；
            ``noise_band``：覆盖默认噪声带；``hard_max`` / ``hard_min``：
            覆盖注册表硬边界（显式 ``None`` 表示无硬边界）；
            ``write``：True 表示写基线路径（增长需 waiver），False 为读路径
            （只 warn）；``waived``：调用方已校验到有效 waiver；
            ``waiver_command``：申请命令提示。

    Returns:
        :class:`RatchetDecision`；``status`` 必在 :data:`RATCHET_STATUSES` 中。
    """
    ctx: Mapping[str, Any] = context or {}
    direction = str(ctx.get("direction", "up"))
    if direction not in ("up", "down"):
        raise ValueError(f"ratchet direction 须为 up/down（当前 {direction!r}）")
    old_v = float(old)
    new_v = float(new)
    growth = new_v - old_v if direction == "up" else old_v - new_v
    band = ctx.get("noise_band")
    noise_band = float(band) if band is not None else _default_noise_band(kind)
    if "hard_max" in ctx or "hard_min" in ctx:
        raw_hard = ctx.get("hard_max") if direction == "up" else ctx.get("hard_min")
        hard_limit = float(raw_hard) if raw_hard is not None else None
    else:
        limit = LIMITS.get(kind)
        if limit is None:
            hard_limit = None
        elif direction == "up":
            hard_limit = float(limit.hard_max)
        else:
            hard_limit = float(limit.min_value) if limit.min_value is not None else 0.0
    waived = bool(ctx.get("waived", False))
    write = bool(ctx.get("write", False))
    command = str(
        ctx.get("waiver_command")
        or f"orchd policy waive --kind {kind} --target <...> --reason <...>"
    )
    beyond_hard = hard_limit is not None and (
        new_v > hard_limit if direction == "up" else new_v < hard_limit
    )
    # 历史基线可能已高于后来收紧的 hard_max；噪声带内增长（含从硬顶下带内跨越
    # 硬顶）仍放行，超出噪声带或新条目越过硬顶才判 block，避免硬顶被存量条目穿透。
    # 存量与 legacy 条目共用 noise_band，见 ratchet.census_noise_lines。
    was_beyond = hard_limit is not None and (
        old_v > hard_limit if direction == "up" else old_v < hard_limit
    )
    unchanged_legacy = was_beyond and (
        new_v <= old_v if direction == "up" else new_v >= old_v
    )
    if beyond_hard and not (unchanged_legacy or growth <= noise_band):
        status = RATCHET_BLOCK
        next_action = f"超出硬上限 {hard_limit:g}，waiver 也不放行"
    elif growth <= noise_band:
        status = RATCHET_OK
        next_action = "未增长或落在噪声带内"
    elif waived:
        status = RATCHET_OK
        next_action = "已由有效 waiver 放行"
    elif write:
        status = RATCHET_WAIVER_REQUIRED
        next_action = command
    else:
        status = RATCHET_WARN
        next_action = f"增长 {growth:g} 超出噪声带 {noise_band:g}；写基线须 waiver：{command}"
    return RatchetDecision(
        kind=kind,
        old=old_v,
        new=new_v,
        status=status,
        direction=direction,
        growth=growth,
        noise_band=noise_band,
        hard_limit=hard_limit,
        waived=waived,
        next_action=next_action,
    )


def as_dict(limit: Limit) -> dict[str, Any]:
    """单条阈值的机器可读形态（``policy show --json`` 的条目契约）。"""
    return {
        "name": limit.name,
        "kind": limit.kind,
        "env": limit.env,
        "default": limit.default,
        "hard_max": limit.hard_max,
        "unit": limit.unit,
        "waiver_required": limit.waiver_required,
        "doc_anchor": limit.doc_anchor,
        "description": limit.description,
    }


def render_markdown(limits: Mapping[str, Limit] | None = None) -> str:
    """渲染 markdown 阈值表（``policy show`` 人读形态 / 文档引用同源）。"""
    table = LIMITS if limits is None else limits
    lines = [
        "| 阈值 | 类型 | 环境变量 | 默认 | 硬上限 | 单位 | 需 waiver | 文档锚点 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for limit in table.values():
        kind = "开关" if limit.kind == "switch" else "阈值"
        lines.append(
            f"| `{limit.name}` | {kind} "
            f"| {('`' + limit.env + '`') if limit.env else '—'} "
            f"| {limit.default} | {limit.hard_max} | {limit.unit} "
            f"| {'是' if limit.waiver_required else '否'} | `{limit.doc_anchor}` |"
        )
    return "\n".join(lines)


def check_limits(
    limits: Mapping[str, Limit] | None = None,
    project_root: Path | str | None = None,
) -> list[str]:
    """校验注册表并返回违规清单（空即通过）。

    判据：
    1. 名称须为小写点分形态；
    2. ``kind`` 须为 ``limit`` / ``switch``；普通 ``limit`` 默认值须为正，
       ``switch`` 默认值须为 0 或 1；两者都不得超过硬上限；
    3. ``env`` 全局唯一（环境变量重名会让覆盖语义分叉）；
    4. ``doc_anchor`` 非空；给出 ``project_root`` 时锚点文件必须存在
       （锚点可带 ``:行号``，校验时只取文件部分）。

    Args:
        limits: 待校验注册表；缺省为 :data:`LIMITS`（``policy check`` 的正式形态）。
        project_root: 项目根；给出时额外校验锚点文件存在。

    Returns:
        违规描述列表（``"<阈值名>: <原因>"``）；空列表表示通过。
    """
    table = LIMITS if limits is None else limits
    root = Path(project_root) if project_root is not None else None
    violations: list[str] = []
    seen_env: dict[str, str] = {}
    for name, limit in table.items():
        if not _NAME_RE.match(name):
            violations.append(f"{name}: 名称须为小写点分形态（<域>.<项>）")
        if limit.kind not in LIMIT_KINDS:
            violations.append(
                f"{name}: kind 须为 limit 或 switch（当前 {limit.kind!r}）")
        elif limit.kind == "switch":
            if limit.default not in (0, 1):
                violations.append(
                    f"{name}: switch 默认值须为 0 或 1（当前 {limit.default}）")
        elif limit.min_value is not None:
            if limit.min_value < 0:
                violations.append(
                    f"{name}: 下限须 ≥ 0（当前 {limit.min_value}）")
            elif limit.default < limit.min_value:
                violations.append(
                    f"{name}: 默认值须 ≥ 下限 {limit.min_value}（当前 {limit.default}）")
        elif limit.default <= 0:
            violations.append(f"{name}: 默认值须为正（当前 {limit.default}）")
        if limit.default > limit.hard_max:
            violations.append(
                f"{name}: 默认值 {limit.default} 超过硬上限 {limit.hard_max}")
        if limit.env:
            if limit.env in seen_env:
                violations.append(
                    f"{name}: 环境变量 {limit.env} 与 {seen_env[limit.env]} 重名")
            else:
                seen_env[limit.env] = name
        if not limit.doc_anchor or not limit.doc_anchor.strip():
            violations.append(f"{name}: 缺少文档锚点")
        elif root is not None:
            anchor_file = limit.doc_anchor.split(":", 1)[0].strip()
            if not (root / anchor_file).is_file():
                violations.append(
                    f"{name}: 文档锚点文件不存在（{limit.doc_anchor}）")
    return violations


def check(project_root: Path | str | None = None) -> list[str]:
    """校验正式注册表 :data:`LIMITS`（``policy check`` 入口）。"""
    return check_limits(LIMITS, project_root)
