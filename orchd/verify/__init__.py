"""验证层（residual-convergence 五层之一：verify）。

真源在 :mod:`orchd.verify.selection` / :mod:`orchd.verify.coverage` /
:mod:`orchd.verify.planner`；本包只做稳定导入面。

接线状态：done/review 已按 plan 执行（``task-verify-budget-unify``：DONE 存证落 plan
摘要，review 复跑沿用同预算）；E039 与宿主 drift guard 已消费 collect-only 可执行证据
（``task-e039-plan-coverage``：判据见 :func:`orchd.shared_entries.plan_coverage`，
plan 不可用时回落 legacy 正则并记降级痕）。
"""

from __future__ import annotations

from .coverage import CoverageProof, build_proof, coverage_gaps, parse_collect_only_output
from .planner import (
    TIER_FULL,
    TIER_SHARED,
    TIER_TARGETED,
    VerifyPlan,
    default_budget,
    plan_verify,
    required_tests,
    touched_shared_entries,
)
from .selection import PYTEST_PROGRAMS, Selection, parse_pytest_args, parse_verify_command

__all__ = (
    "PYTEST_PROGRAMS",
    "Selection",
    "parse_pytest_args",
    "parse_verify_command",
    "CoverageProof",
    "build_proof",
    "coverage_gaps",
    "parse_collect_only_output",
    "TIER_FULL",
    "TIER_SHARED",
    "TIER_TARGETED",
    "VerifyPlan",
    "default_budget",
    "plan_verify",
    "required_tests",
    "touched_shared_entries",
)
