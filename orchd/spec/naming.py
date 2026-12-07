"""任务 id 的确定性派生（唯一真源）。

intent 通道删除后，``amend --register`` 仍需在作者不给 ``id`` 时从 ``name``
派生稳定 id；本模块是该规则的唯一实现，注册核心与任何遗留调用方共用。
"""

from __future__ import annotations

import hashlib
import re


def slug_task_id(name: str) -> str:
    """由任务名派生确定性 ``task-<slug>``（ASCII 不可得时退化为内容哈希）。

    中文任务名而 schema 的 id 正则只接受 ``[a-z0-9-]``；此处保持「同名 → 同 id」
    的确定性：ASCII slug 为空时取 name 的 sha1 前 10 位。
    """
    text = str(name or "").strip()
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not slug:
        slug = "n" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]
    if not re.match(r"^[a-z]", slug):
        slug = "n" + slug
    return "task-" + slug[:60].strip("-")
