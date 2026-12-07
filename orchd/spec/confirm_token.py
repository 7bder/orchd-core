"""注册确认令牌：与提案文件字节绑定的显式确认凭据。

令牌 = 文件字节 sha256 前 12 位。``draft check --proposal`` 输出它，
``amend --register`` 必须携带；改一个字节即失效（stale）。

诚实边界：令牌保证「显式且可追溯」，不保证「不可伪造」——agent 若自行填入
仍可注册，故规则同时要求令牌必须来自用户消息（行为纪律，靠对话审计）。
"""

from __future__ import annotations

import hashlib
from pathlib import Path


def file_token(path: str | Path) -> str:
    """返回文件字节的确认令牌；文件不可读时抛 ``OSError``。"""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]
