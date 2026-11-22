"""intent 加载与确定性任务 id 派生。"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from .common import INTENT_REQUIRED_FIELDS, DraftInputError, _diag, _read_json_file

def slug_task_id(name: str) -> str:
    """由任务名派生确定性 ``task-<slug>``（ASCII 不可得时退化为内容哈希）。

    intent 允许中文任务名，而 schema 的 id 正则只接受 ``[a-z0-9-]``；此处保持
    「同名 → 同 id」的确定性：ASCII slug 为空时取 name 的 sha1 前 10 位。
    """
    text = str(name or "").strip()
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not slug:
        slug = "n" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]
    if not re.match(r"^[a-z]", slug):
        slug = "n" + slug
    return "task-" + slug[:60].strip("-")


def load_intent(path: str | Path) -> dict[str, Any]:
    """加载 intent JSON（必写字段缺失即 :class:`DraftInputError`）。"""
    data, diags = _read_json_file(path, "intent")
    if diags:
        raise DraftInputError(diags[0]["message"])
    if not isinstance(data, dict):
        raise DraftInputError("intent 顶层必须是 JSON 对象")
    missing = [field for field in INTENT_REQUIRED_FIELDS if field not in data]
    if missing:
        raise DraftInputError("intent 缺必写字段：" + "、".join(missing))
    return dict(data)
