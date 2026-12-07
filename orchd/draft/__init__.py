"""任务卡提案只读诊断域（draft check --proposal）。

intent 通道已删除；本包只保留提案诊断（derive 建议 / 依赖候选 / 豁免候选 /
粒度 / 共享面 / deps 边 / dry-run 分类），零写盘、不建 worktree、不动账本。
"""

from __future__ import annotations

from .payloads import check_payload, render_card_preview

__all__ = (
    "check_payload",
    "render_card_preview",
)
