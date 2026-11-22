"""共用的常量、诊断项构造、JSON 读取工具（任务卡编译器 Phase 0 只读域）。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode

CROSS_PLATFORM_BASETEMP = "${TMPDIR:-/tmp}/orchd-vf-$$"


INTENT_REQUIRED_FIELDS = ("name", "brief", "module", "acceptance_criteria", "files_to_edit")


_TASK_ID_RE = re.compile(r"^task-[a-z0-9-]+$")


_CODE_SUFFIX = ".py"


_BLOCKING_QUALITY_CODES = {
    ErrorCode.E022,
    ErrorCode.E027,
    ErrorCode.E037,
}


_BLOCKING_PREVIEW_CLASSES = {
    "assertion_mismatch",
    "usage_error",
    "invalid_shell",
    "internal_error",
}


class DraftInputError(ValueError):
    """草案输入不可用（缺文件 / 非法 JSON / 形状不合法）。"""


def _diag(
    code: str,
    level: str,
    message: str,
    *,
    task: str | None = None,
    path: str | None = None,
    hint: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """构造一条诊断项（code / level / message 为必备三元）。"""
    item: dict[str, Any] = {"code": code, "level": level, "message": message}
    if task:
        item["task"] = task
    if path:
        item["path"] = path
    if hint:
        item["hint"] = hint
    item.update(extra)
    return item


def _or_empty_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _read_json_file(path: str | Path, label: str) -> tuple[Any | None, list[dict]]:
    """读取 JSON 文件；失败返回 (None, block 诊断)，不抛异常。"""
    p = Path(path)
    if not p.is_file():
        return None, [_diag("E001", "block", f"{label} 文件不存在：{p}",
                            hint="传入存在的 JSON 草案路径（intent 或 proposal）")]
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        return None, [_diag("E001", "block", f"{label} 不可读：{exc}")]
    try:
        return json.loads(text), []
    except json.JSONDecodeError as exc:
        return None, [_diag("E002", "block", f"{label} 不是合法 JSON：{exc}",
                            hint="修正 JSON 语法后重跑 draft check")]
