"""orchd/spec/schema.py — v3 任务 schema 解析 / 加载 / 校验器 / 缺依赖降级域。

orchd 1.7 硬切 v3（design/orchd-v17-v3-baseline-design.md D1）：任务 schema 只接受
``schema_version=3``，源码树与安装包只携带 ``schema/v3/_master.schema.json``。
顶层旧 master schema 与 v2 版本目录已删除，加载器**不保留**任何
"没有版本目录就回退顶层文件"的分支——缺失即结构化 E001（fail-closed），不得静默
降低约束。

schema 相关文件布局（仅 v3）：
  <项目根>/schema/v3/_master.schema.json          ← 源码树 v3
  <包根>/resources/schema/v3/_master.schema.json  ← 打包/安装态 v3（存在时优先）

路径锚点为 ``orchd.__file__``（包根），与本文件所在层级解耦（W7-A）：文件在包内
再搬深/搬浅都不会静默错根。

依赖方向：schema.py → errors.py（不新增其它边）。
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import orchd
from orchd.errors import ErrorCode, OrchdError

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查，运行时惰性导入
    import jsonschema

#: orchd 1.7 唯一接受的任务 schema 版本。
_SCHEMA_VERSION = 3

# W7-A：锚点为 ``orchd.__file__``（包根），与本文件所在层级无关——不再按层级回退。
_PACKAGE_DIR = Path(orchd.__file__).resolve().parent
_REPO_SCHEMA_DIR = _PACKAGE_DIR.parent / "schema"
_PACKAGED_SCHEMA_DIR = _PACKAGE_DIR / "resources" / "schema"
#: 选定 schema 根目录：包内 v3 资源存在时优先包内，否则源码树（其下只认 ``v3/``）。
_SCHEMA_DIR = (
    _PACKAGED_SCHEMA_DIR
    if (_PACKAGED_SCHEMA_DIR / f"v{_SCHEMA_VERSION}" / "_master.schema.json").is_file()
    else _REPO_SCHEMA_DIR
)


def _resolve_schema_path(version: int = _SCHEMA_VERSION) -> Path:
    """解析任务 schema 路径：1.7 只解析 v3，无任何顶层/v2 回退。

    包内 ``resources/schema/v3/_master.schema.json`` 存在时优先，否则返回源码树
    ``schema/v3/_master.schema.json``；两者都缺失时仍返回候选路径，由
    :func:`_read_schema_file` 给出结构化 E001（fail-closed）。

    Raises:
        OrchdError E003: ``version`` 不是 orchd 1.7 唯一接受的整数 3。
    """
    if isinstance(version, bool) or version != _SCHEMA_VERSION:
        raise OrchdError(
            ErrorCode.E003,
            f"unsupported schema_version: {version!r}; "
            f"orchd 1.7 accepts only schema_version={_SCHEMA_VERSION}",
        )
    return _SCHEMA_DIR / f"v{_SCHEMA_VERSION}" / "_master.schema.json"


def _read_schema_file(schema_path: Path) -> dict[str, Any]:
    """读取 schema 文件；缺失时给结构化 E001（fail-closed）。

    不得让 FileNotFoundError 逃逸成 CLI 的 E999「unexpected_error」——
    draft/validate/schema_policy 等所有入口共用本函数（单一读取路径）。
    """
    if not schema_path.is_file():
        raise OrchdError(
            ErrorCode.E001,
            f"file not found: {schema_path}",
            [{
                "path": str(schema_path),
                "hint": ("引擎 v3 schema 缺失：请重新安装 orchd 1.7 资源"
                         "（schema/v3/_master.schema.json）后重试；"
                         "1.7 只接受 schema_version=3，不回退旧版 schema"),
            }],
        )
    return json.loads(schema_path.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _load_schema(version: int = _SCHEMA_VERSION) -> dict[str, Any]:
    """加载并缓存 v3 schema 内容（缓存只针对 v3；其它版本拒绝）。"""
    return _read_schema_file(_resolve_schema_path(version))


def load_default_schema() -> dict[str, Any]:
    """加载默认（也是唯一）任务 schema：等价于读取 v3。

    ``schema_policy`` 派生字段集时使用，与 ``validate_structure`` 共用同一
    fail-closed v3 读取路径（缺文件 → E001）。
    """
    return _load_schema(_SCHEMA_VERSION)


@lru_cache(maxsize=1)
def _build_validator(
    version: int = _SCHEMA_VERSION,
) -> jsonschema.Draft202012Validator:
    """构建并缓存 v3 Draft202012Validator（jsonschema 惰性导入）。

    jsonschema 惰性导入（task-spec-lazy-import-degrade）：顶层不再硬依赖，
    缺库时此处抛 ImportError，由 validate_structure 降级处理；模块本身
    （及整条 CLI）可无依赖导入，不再整条崩溃。
    """
    import jsonschema

    return jsonschema.Draft202012Validator(_load_schema(version))


def jsonschema_available() -> bool:
    """jsonschema 是否可用（缺依赖降级探针，task-spec-lazy-import-degrade）。

    Returns:
        True 表示完整结构校验可用；False 表示 validate_structure /
        validate_quality 将走降级路径（跳过 schema 校验但明确留痕）。
    """
    try:
        import jsonschema  # noqa: F401
    except ImportError:
        return False
    return True


def spec_degraded_guard() -> dict[str, Any]:
    """构造 jsonschema 缺依赖降级条目（既有 degraded_guards 通道，不新造字段）。

    形状与 ``orchd.gitops.guard.record_degraded_guard`` 一致
    （guard / code=E030 / severity / status / reason / hint），便于 agent
    与 doctor 按 E030 统一检索「哪些校验没在跑」。此处不导入 guard 模块，
    以保持 spec.py 依赖方向（spec → errors，不新增 spec → gitops 边）。
    """
    return {
        "guard": "jsonschema",
        "code": ErrorCode.E030.name,
        "severity": "warning",
        "status": "not_applicable",
        "reason": "jsonschema 缺依赖，结构校验未执行（已降级跳过）",
        "hint": "pip install jsonschema 后重跑以启用完整结构校验",
    }
