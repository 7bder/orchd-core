"""任务卡编译器 Phase 0 只读诊断域（task-draft-check-command）。

``orchd draft check`` 对 intent 或既有提案做纯只读诊断：derive 建议 / 依赖候选 /
豁免候选 / 粒度 / 共享面 / deps 边 / dry-run 分类，不写任何文件、不建 worktree、
不动账本。设计约束见 ``main/design/task-card-compiler-design-20261110.md``
§3.5 / §5 Phase 0：所有推导复用既有单一真源，本包只做「编排 + 汇总」。

``orchd draft compile`` 仅在显式 ``--out`` 且目标位于 ``.orchd/proposals/`` 内时
写一份草案（设计 §3.2 允许的唯一写入面），其余情况零写盘。
"""

from __future__ import annotations

from .common import CROSS_PLATFORM_BASETEMP, INTENT_REQUIRED_FIELDS, DraftInputError
from .intent import load_intent, slug_task_id
from .payloads import check_payload, compile_payload, render_card_preview

__all__ = (
    "CROSS_PLATFORM_BASETEMP",
    "INTENT_REQUIRED_FIELDS",
    "DraftInputError",
    "check_payload",
    "compile_payload",
    "load_intent",
    "render_card_preview",
    "slug_task_id",
)
