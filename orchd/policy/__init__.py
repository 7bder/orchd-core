"""策略阈值域（residual-convergence 五层之一：policy）。

真源在 :mod:`orchd.policy.limits`；本包只做稳定导入面，不持有第二份阈值表。
"""

from __future__ import annotations

from .limits import (
    LIMITS,
    Limit,
    as_dict,
    check,
    check_limits,
    get,
    render_markdown,
    value,
)
from .waivers import (
    WAIVER_KINDS,
    Waiver,
    get as get_waiver,
    grant,
    is_valid,
    list_active,
    list_all,
    require_valid,
    revoke,
)

__all__ = (
    "LIMITS",
    "Limit",
    "as_dict",
    "check",
    "check_limits",
    "get",
    "render_markdown",
    "value",
    "WAIVER_KINDS",
    "Waiver",
    "get_waiver",
    "grant",
    "is_valid",
    "list_active",
    "list_all",
    "require_valid",
    "revoke",
)
