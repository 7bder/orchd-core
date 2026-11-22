"""生成面单一写入口（task-surface-writer-format，design R4）。

生成面（census 基线、``deps.json``、docs 生成物、worktree 救援产物）此前各自
拼字符串、各自决定缩进/行尾，唯一显式 LF 契约只存在于
``orchd/ledger/atomic.py::_write_text_atomic``。本模块把「序列化契约」与「落盘
时机」收敛到一处：

- **编码与行尾**：UTF-8，落盘恒为 LF（``newline="\\n"``），Windows 上不留 ``\\r``；
- **尾换行**：默认为「恰好一个 ``\\n``」；运行态原文（git 输出）可用
  :data:`EXACT_TEXT` 关闭补写，空内容仍是空文件；
- **JSON 形态**：``ensure_ascii=False`` + 紧凑分隔符 ``(",", ":")`` + 按面固定
  ``sort_keys``/``indent``（:data:`CENSUS_JSON` / :data:`DEPS_JSON`），同一入参
  两次生成逐字节一致；
- **内容哈希**：写前算新旧内容 sha256；相同则**不写盘**（幂等），调用方可传
  ``expected_hash`` 做 CAS 前置校验；
- **原子性**：落盘委托调用方注入的原子写（默认
  ``orchd.ledger._write_text_atomic``：tmp + fsync + ``os.replace`` + Windows
  句柄争用重试），失败时旧文件保持不变并向上抛错。

调用方保留自己的 ``_write_text_atomic`` 模块符号并显式传入 ``writer=``：既有
契约测试按模块 monkeypatch 该符号（``tests/test_file_census_ratchet.py``、
``tests/test_deps_delta.py``、``tests/test_docs_manifest.py``），补丁点不能因
收敛而消失。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode, OrchdError

__all__ = (
    "CENSUS_JSON",
    "DEPS_JSON",
    "DOCS_JSON",
    "EXACT_TEXT",
    "TEXT",
    "AtomicTextWriter",
    "JsonFormat",
    "SurfaceWrite",
    "TextFormat",
    "canonical_text",
    "digest_bytes",
    "digest_text",
    "file_digest",
    "render_json",
    "write_bytes_surface",
    "write_json_surface",
    "write_text_surface",
)

#: 原子文本写签名（与 ``orchd.ledger._write_text_atomic`` 一致）。
AtomicTextWriter = Callable[[Path, str], None]

#: 契约 JSON 的分隔符：不写空格，跨平台字节一致。
JSON_SEPARATORS = (",", ":")


@dataclass(frozen=True)
class TextFormat:
    """文本面契约：行尾归一 + 尾换行策略。"""

    #: 是否把 CRLF/CR 归一为 LF（生成面恒 True）。
    normalize_newlines: bool = True
    #: 是否保证恰好一个尾 ``\\n``（运行态原文设 False）。
    ensure_trailing_newline: bool = True


@dataclass(frozen=True)
class JsonFormat:
    """JSON 面契约：按面固定缩进与键序，避免同一入参两种字节形态。"""

    indent: int | None = 1
    sort_keys: bool = True
    compact_separators: bool = True


#: 生成面文本默认契约（docs md、pre-commit 脚本等）。
TEXT = TextFormat()

#: 运行态原文（git diff / status 输出）：保留原始尾态，空内容仍是空文件。
EXACT_TEXT = TextFormat(ensure_trailing_newline=False)

#: census 基线：2 空格缩进、按构造顺序（``build_baseline`` 已排序）。
CENSUS_JSON = JsonFormat(indent=2, sort_keys=False)

#: deps.json：1 空格缩进保留行级 diff 粒度，键序沿用生成器插入序。
DEPS_JSON = JsonFormat(indent=1, sort_keys=False)

#: 其它生成 JSON（快照面模板等）：稳定键序 + 1 空格缩进。
DOCS_JSON = JsonFormat(indent=1, sort_keys=True)


@dataclass(frozen=True)
class SurfaceWrite:
    """一次写盘的判定结果（``written=False`` 表示内容未变而跳过）。"""

    path: Path
    written: bool
    digest: str
    previous_digest: str | None


def digest_bytes(data: bytes) -> str:
    """内容哈希口径：sha256 十六进制（与 ``deps``/材料化 CAS 同口径）。"""
    return hashlib.sha256(data).hexdigest()


def digest_text(text: str) -> str:
    """文本按 UTF-8 求 sha256；与落盘字节一一对应。"""
    return digest_bytes(text.encode("utf-8"))


def file_digest(path: Path) -> str | None:
    """读现有文件字节哈希；不存在返回 ``None``（不做异常兜底）。"""
    try:
        return digest_bytes(Path(path).read_bytes())
    except FileNotFoundError:
        return None


def canonical_text(text: str, *, format: TextFormat = TEXT) -> str:
    """把文本折成契约形态：LF + 恰好一个尾换行（可关闭）。"""
    if format.normalize_newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    if format.ensure_trailing_newline:
        text = text.rstrip("\n") + "\n"
    return text


def render_json(
    data: Mapping[str, Any] | list[Any],
    *,
    format: JsonFormat = DOCS_JSON,
) -> str:
    """按面契约渲染 JSON 文本（不含落盘）。"""
    separators = JSON_SEPARATORS if format.compact_separators else None
    text = json.dumps(
        data,
        ensure_ascii=False,
        indent=format.indent,
        sort_keys=format.sort_keys,
        separators=separators,
    )
    return text + "\n"


def _default_text_writer(path: Path, text: str) -> None:
    """默认原子文本写：延迟导入账本原语，避免 ``orchd.ledger`` 反向成环。"""
    from orchd.ledger import _write_text_atomic

    _write_text_atomic(path, text)


def _default_bytes_writer(path: Path, data: bytes) -> None:
    from orchd.ledger import _write_bytes_atomic

    _write_bytes_atomic(path, data)


def _cas_check(path: Path, actual: str | None, expected_hash: str | None) -> None:
    """写前 CAS：调用方声明的旧摘要必须与现文件一致。"""
    if expected_hash is None or actual == expected_hash:
        return
    raise OrchdError(
        ErrorCode.E007,
        "surface_hash_mismatch: 生成面现文件与调用方声明的哈希不一致",
        [
            {
                "reason": "surface_hash_mismatch",
                "path": str(path),
                "expected": expected_hash,
                "actual": actual,
                "hint": "重新读取现文件后再写入；若确认要覆盖，请省略 expected_hash",
            }
        ],
    )


def write_text_surface(
    path: Path,
    text: str,
    *,
    format: TextFormat = TEXT,
    writer: AtomicTextWriter | None = None,
    expected_hash: str | None = None,
) -> SurfaceWrite:
    """按文本契约写生成面；内容未变则跳过，失败时旧文件保持原样。"""
    target = Path(path)
    payload = canonical_text(text, format=format)
    digest = digest_text(payload)
    previous = file_digest(target)
    _cas_check(target, previous, expected_hash)
    if previous == digest:
        return SurfaceWrite(target, False, digest, previous)
    target.parent.mkdir(parents=True, exist_ok=True)
    (writer or _default_text_writer)(target, payload)
    return SurfaceWrite(target, True, digest, previous)


def write_json_surface(
    path: Path,
    data: Mapping[str, Any] | list[Any],
    *,
    format: JsonFormat = DOCS_JSON,
    writer: AtomicTextWriter | None = None,
    expected_hash: str | None = None,
) -> SurfaceWrite:
    """按 JSON 面契约渲染并写盘（幂等 + CAS + 原子替换）。"""
    return write_text_surface(
        path,
        render_json(data, format=format),
        format=TEXT,
        writer=writer,
        expected_hash=expected_hash,
    )


def write_bytes_surface(
    path: Path,
    data: bytes,
    *,
    writer: Callable[[Path, bytes], None] | None = None,
    expected_hash: str | None = None,
) -> SurfaceWrite:
    """字节面（回滚恢复等）：不做格式改写，只做幂等 + CAS + 原子替换。"""
    target = Path(path)
    digest = digest_bytes(data)
    previous = file_digest(target)
    _cas_check(target, previous, expected_hash)
    if previous == digest:
        return SurfaceWrite(target, False, digest, previous)
    target.parent.mkdir(parents=True, exist_ok=True)
    (writer or _default_bytes_writer)(target, data)
    return SurfaceWrite(target, True, digest, previous)
