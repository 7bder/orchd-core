"""设计文档 meta 块解析与正文哈希规范化（design-binding 核心域）。

本模块是“设计文档格式”的唯一真源，只做纯文本变换，不读写磁盘、不碰账本：

- meta 块：文末最后一个 ``<!-- BEGIN DESIGN META -->`` … ``<!-- END DESIGN META -->``
  围栏内的 JSON，由引擎写入；作者只写正文与标记（design §5.4）。
- 正文哈希：取**最后一个** meta 块之前的全部字节，换行统一为 ``\\n``，去末尾空白后
  补一个 ``\\n``，对 UTF-8 字节取 SHA-256。meta 块自身不参与哈希，因此
  ``status`` / ``cards`` 等元数据变化不会让实现卡的 ``content_hash`` 失效。
- 正文标记：section 由 ``<!-- design:section id="5.4" -->`` 声明，decision 由
  ``### D1 …`` 标题声明（design §5.5）。

错误一律以 :class:`DesignFormatError` 抛出，``label`` 取 design §13 的错误码名
（E056 ``design_meta_invalid`` 等）。E043-E058 尚未进入 ``ErrorCode`` 枚举——枚举由
``task-design-gates`` 补齐，故此处只携带稳定标签，不构造 ``OrchdError``。
"""

from __future__ import annotations

import hashlib
import json
import re

from typing import Any

META_BEGIN = "<!-- BEGIN DESIGN META -->"
META_END = "<!-- END DESIGN META -->"
CARD_MAP_BEGIN = "<!-- BEGIN CARD MAP -->"
CARD_MAP_END = "<!-- END CARD MAP -->"

HASH_PREFIX = "sha256:"

#: meta 块必填字段与其类型（design §5.4 字段表）。
REQUIRED_META_FIELDS: dict[str, type] = {
    "schema": str,
    "design_id": str,
    "title": str,
    "status": str,
    "version": str,
    "content_hash": str,
    "owner": str,
    "tier": str,
}

META_STATUSES = ("draft", "approved", "superseded", "abandoned")
META_TIERS = ("L1", "L2", "L3")

_SECTION_RE = re.compile(r'<!--\s*design:section\s+id="([^"]+)"\s*-->')
_DECISION_RE = re.compile(r"^#{2,6}\s+(D\d+)\b", re.MULTILINE)
_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


class DesignFormatError(Exception):
    """设计文档格式错误。

    Attributes:
        label: design §13 的稳定错误码名，如 ``design_meta_invalid``。
        path: 出错位置（文档路径或 JSON 路径）。
        message: 人类可读描述。
    """

    def __init__(self, label: str, path: str, message: str) -> None:
        super().__init__(f"{label}: {message} @ {path}")
        self.label = label
        self.path = path
        self.message = message


def _fail(label: str, path: str, message: str) -> "DesignFormatError":
    return DesignFormatError(label, path, message)


# --------------------------------------------------------------------------- #
# 正文切分与哈希
# --------------------------------------------------------------------------- #
def split_body(text: str) -> tuple[str, str]:
    """把文档切成 ``(正文, meta 块原文)``。

    只认**最后一个** ``<!-- BEGIN DESIGN META -->``；其后再无匹配才合法。
    正文里提到该字面量（例如设计文档自己的示例）不会误判，因为取的是最后一个。

    Raises:
        DesignFormatError: 缺 BEGIN / 缺配对的 END。
    """
    idx = text.rfind(META_BEGIN)
    if idx < 0:
        raise _fail("design_meta_invalid", "meta", f"缺少 {META_BEGIN}")
    end = text.find(META_END, idx)
    if end < 0:
        raise _fail("design_meta_invalid", "meta", f"{META_BEGIN} 缺少配对的 {META_END}")
    if text.find(META_BEGIN, idx + len(META_BEGIN)) >= 0:
        raise _fail("design_meta_invalid", "meta", "meta 块之后不得再出现 BEGIN 字面量")
    return text[:idx], text[idx: end + len(META_END)]


def normalize_body(body: str) -> str:
    """正文规范化：统一 ``\\n`` 换行、去末尾空白、补一个 ``\\n``。"""
    return body.replace("\r\n", "\n").replace("\r", "\n").rstrip() + "\n"


def content_hash(text: str) -> str:
    """计算正文哈希（不含 meta 块），返回 ``sha256:<hex>``。"""
    body, _ = split_body(text)
    digest = hashlib.sha256(normalize_body(body).encode("utf-8")).hexdigest()
    return f"{HASH_PREFIX}{digest}"


# --------------------------------------------------------------------------- #
# meta 块读写
# --------------------------------------------------------------------------- #
def parse_meta(text: str) -> dict[str, Any]:
    """解析文末 meta 块为字典（不做字段校验，校验见 :func:`validate_meta`）。"""
    _, block = split_body(text)
    match = _FENCE_RE.search(block)
    if not match:
        raise _fail("design_meta_invalid", "meta", "meta 块缺少 ```json 围栏")
    try:
        meta = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise _fail("design_meta_invalid", "meta", f"meta JSON 非法：{exc}") from exc
    if not isinstance(meta, dict):
        raise _fail("design_meta_invalid", "meta", "meta 必须是 JSON 对象")
    return meta


def render_meta(meta: dict[str, Any]) -> str:
    """把字典渲染成 meta 块文本（键序固定，便于幂等比对）。"""
    payload = json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=False)
    return f"{META_BEGIN}\n```json\n{payload}\n```\n{META_END}"


def replace_meta(text: str, meta: dict[str, Any]) -> str:
    """只替换 meta 块，正文逐字节不变（design §5.8 ``design sync`` 语义）。"""
    body, _ = split_body(text)
    return body + render_meta(meta)


# --------------------------------------------------------------------------- #
# 正文标记
# --------------------------------------------------------------------------- #
def parse_sections(text: str) -> list[str]:
    """按出现顺序抽取 section id（去重保序）。"""
    body, _ = split_body(text)
    seen: list[str] = []
    for match in _SECTION_RE.finditer(body):
        sid = match.group(1).strip()
        if sid and sid not in seen:
            seen.append(sid)
    return seen


def parse_decisions(text: str) -> list[str]:
    """按出现顺序抽取 decision id（``### D1 …`` 形式，去重保序）。"""
    body, _ = split_body(text)
    seen: list[str] = []
    for match in _DECISION_RE.finditer(body):
        did = match.group(1)
        if did not in seen:
            seen.append(did)
    return seen


def parse_card_map(text: str) -> dict[str, Any] | None:
    """抽取**最后一个**真实 card map（围栏感知，示例不误判）。

    Returns:
        card map 字典；文档未声明 card map 时返回 ``None``。
    """
    idx = text.rfind(CARD_MAP_BEGIN)
    if idx < 0:
        return None
    end = text.find(CARD_MAP_END, idx)
    if end < 0:
        raise _fail("design_card_map_invalid", "card_map",
                    f"{CARD_MAP_BEGIN} 缺少配对的 {CARD_MAP_END}")
    block = text[idx: end + len(CARD_MAP_END)]
    match = _FENCE_RE.search(block)
    if not match:
        raise _fail("design_card_map_invalid", "card_map", "card map 缺少 ```json 围栏")
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise _fail("design_card_map_invalid", "card_map",
                    f"card map JSON 非法：{exc}") from exc
    if not isinstance(payload, dict):
        raise _fail("design_card_map_invalid", "card_map", "card map 必须是 JSON 对象")
    return payload


# --------------------------------------------------------------------------- #
# 字段校验
# --------------------------------------------------------------------------- #
def validate_meta(meta: dict[str, Any], *, expected_design_id: str | None = None) -> list[str]:
    """校验 meta 字段与格式，返回问题描述列表（空列表 = 合法）。

    不做 I/O：哈希一致性由 :func:`check_hash` / ``orchd.design.check`` 负责。
    """
    problems: list[str] = []
    for field, typ in REQUIRED_META_FIELDS.items():
        if field not in meta:
            problems.append(f"缺少字段 {field}")
        elif not isinstance(meta[field], typ):
            problems.append(f"字段 {field} 必须是 {typ.__name__}")
    if meta.get("schema") != "orchd.design/1":
        problems.append("schema 必须是 orchd.design/1")
    status = meta.get("status")
    if isinstance(status, str) and status not in META_STATUSES:
        problems.append(f"status 非法：{status}")
    tier = meta.get("tier")
    if isinstance(tier, str) and tier not in META_TIERS:
        problems.append(f"tier 非法：{tier}")
    version = meta.get("version")
    if isinstance(version, str) and not _SEMVER_RE.match(version):
        problems.append(f"version 必须是 SemVer：{version}")
    digest = meta.get("content_hash")
    if isinstance(digest, str):
        if not digest.startswith(HASH_PREFIX):
            problems.append("content_hash 必须带 sha256: 前缀")
        elif len(digest) != len(HASH_PREFIX) + 64:
            problems.append("content_hash 长度不合法")
    if expected_design_id is not None and meta.get("design_id") != expected_design_id:
        problems.append(
            f"design_id 与文件名不一致：{meta.get('design_id')} != {expected_design_id}")
    for key in ("decisions", "sections", "cards"):
        value = meta.get(key)
        if value is not None and not (
                isinstance(value, list) and all(isinstance(x, str) for x in value)):
            problems.append(f"{key} 必须是字符串数组")
    return problems


def check_hash(text: str, meta: dict[str, Any] | None = None) -> bool:
    """正文哈希与 meta 声明是否一致。"""
    meta = parse_meta(text) if meta is None else meta
    declared = meta.get("content_hash")
    return isinstance(declared, str) and declared == content_hash(text)


__all__ = [
    "CARD_MAP_BEGIN",
    "CARD_MAP_END",
    "DesignFormatError",
    "HASH_PREFIX",
    "META_BEGIN",
    "META_END",
    "META_STATUSES",
    "META_TIERS",
    "check_hash",
    "content_hash",
    "normalize_body",
    "parse_card_map",
    "parse_decisions",
    "parse_meta",
    "parse_sections",
    "render_meta",
    "replace_meta",
    "split_body",
    "validate_meta",
]
