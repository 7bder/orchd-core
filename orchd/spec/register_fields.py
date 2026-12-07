"""注册期可派生字段的唯一名单（Phase 1 派生与幂等比较共用）。"""

from __future__ import annotations

#: 注册期缺省派生字段：只在提案缺该键时补齐。
REGISTER_DERIVED_FIELDS: tuple[str, ...] = (
    "verify_command",
    "files_to_read",
    "exempt_files",
)
