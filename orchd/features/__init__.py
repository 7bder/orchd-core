"""orchd/features/ — 特性清单域（task-feature-manifest）。

纯重导出聚合入口：真源在 :mod:`orchd.features.manifest`，本入口不持有实现。
外部 ``from orchd.features import X`` 与 ``orchd.features.manifest.X`` 取到同一对象。
"""

from __future__ import annotations

from orchd.features.manifest import (
    ENGINE_ONLY_COMMANDS,
    ENGINE_ONLY_MODULES,
    FEATURES,
    FEATURE_MANIFEST_VERSION,
    HOST_BEHAVIORS,
    Feature,
    check,
    discover_modules,
    list_payload,
    validate_manifest,
)

__all__ = (
    "ENGINE_ONLY_COMMANDS",
    "ENGINE_ONLY_MODULES",
    "FEATURES",
    "FEATURE_MANIFEST_VERSION",
    "HOST_BEHAVIORS",
    "Feature",
    "check",
    "discover_modules",
    "list_payload",
    "validate_manifest",
)
