"""任务卡的语义等价比较（注册幂等唯一判据）。

从 ``orchd/draft/payloads.py`` 下沉：intent 编译期删除后，同 id 重放判定
（``already_registered`` no-op vs E007 差异）仍需要同一套「集合字段顺序不敏感」
的规范化比较。
"""

from __future__ import annotations

import json
from typing import Any, Iterable


#: 幂等比对时按「集合语义」规范化的列表字段（顺序不敏感）。
SET_LIKE_FIELDS: tuple[str, ...] = (
    "files_to_edit", "depends_on", "exempt_files", "requires",
    "additional_sources", "reviewers", "surface_refresh", "files_to_read",
)


def _normalized_value(field: str, value: Any) -> Any:
    """把字段值归一为可稳定比较的形态（集合字段排序后序列化）。"""
    if field in SET_LIKE_FIELDS and isinstance(value, list):
        return sorted(
            json.dumps(item, sort_keys=True, ensure_ascii=False) for item in value
        )
    return value


def canonical_task_fields(task: dict[str, Any]) -> dict[str, Any]:
    """整卡规范化视图。"""
    return {
        str(key): _normalized_value(str(key), value)
        for key, value in task.items()
    }


def semantic_view(task: dict[str, Any], derived_fields: Iterable[str]) -> dict[str, Any]:
    """剔除引擎派生字段后的作者语义面（用于同 id 比较）。"""
    drop = {str(field) for field in derived_fields}
    return canonical_task_fields(
        {key: value for key, value in task.items() if str(key) not in drop})


def tasks_equivalent(
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    derived_fields: Iterable[str] = (),
) -> bool:
    """两张任务卡在语义上是否等价（集合字段顺序不敏感）。"""
    return semantic_view(left, derived_fields) == semantic_view(right, derived_fields)


def tasks_diff_fields(
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    derived_fields: Iterable[str] = (),
) -> list[str]:
    """返回两张任务卡不等价的字段名（供 E007 重复 id 的 diff hint 使用）。"""
    drop = {str(field) for field in derived_fields}
    left_fields = canonical_task_fields(
        {k: v for k, v in left.items() if str(k) not in drop})
    right_fields = canonical_task_fields(
        {k: v for k, v in right.items() if str(k) not in drop})
    keys = sorted(set(left_fields) | set(right_fields))
    return [key for key in keys if left_fields.get(key) != right_fields.get(key)]
