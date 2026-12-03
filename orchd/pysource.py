"""Python 源码读取原语：统一 BOM 与 PEP 263 coding cookie。

为什么需要本模块：``Path.read_text(encoding="utf-8")`` 会把 UTF-8 BOM 保留为
``\\ufeff``，而 ``ast.parse`` 将其视为非法字符并抛 ``SyntaxError``；宿主侧
（Windows 终端重定向、部分编辑器默认「UTF-8 with BOM」）写入的 ``.py`` 常带
BOM，于是 deps / 包契约等扫描链在读取阶段即崩。

``tokenize.open`` 是标准库为此提供的原语：它同时识别 BOM 与 PEP 263
coding cookie（如 ``# -*- coding: gbk -*-``），返回已解码文本。本模块把
「读取 + 解析」收敛为两个函数，并把失败统一收敛为 ``E060 source_unparsable``
（details 带 path / line / offset / reason），使调用方拿到可路由的业务异常，
而不是裸 ``SyntaxError`` / ``UnicodeDecodeError``。

依赖方向：仅 ``orchd.errors``（最底层）+ 标准库，不引入引擎内其它依赖，
可被 deps / guards 等低层模块安全复用。
"""

from __future__ import annotations

import ast
import tokenize
from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode, OrchdError

__all__ = (
    "read_source", "parse_source", "source_error", "record_degraded",
    "degraded_sources", "clear_degraded",
)

#: 降级痕迹上限：进程内只保留最近 N 条，避免长跑进程无限增长。
_DEGRADED_LIMIT = 100
_DEGRADED: list[dict[str, Any]] = []


def record_degraded(error: OrchdError) -> dict[str, Any]:
    """记录一次「读取/解析失败但调用方已降级」的痕迹。

    聚合类站点（census / declarations / package_closure / subpackage_guard /
    checks_repo）在单个文件不可解析时选择降级而非中断，但**不得静默消失**：
    调用本函数把结构化痕迹（path/line/offset/reason）留在进程内，供诊断面与
    回归用例读取。返回值即入库的那条 dict。

    Args:
        error: ``parse_source`` / ``read_source`` 抛出的 E060。

    Returns:
        记录的结构化痕迹（``code`` 键补 E060）。
    """
    detail = dict(error.details[0]) if error.details else {"message": error.message}
    detail.setdefault("code", error.code.name)
    if len(_DEGRADED) < _DEGRADED_LIMIT:
        _DEGRADED.append(detail)
    return detail


def degraded_sources() -> tuple[dict[str, Any], ...]:
    """本进程内已记录的降级痕迹快照（只读副本）。"""
    return tuple(dict(item) for item in _DEGRADED)


def clear_degraded() -> None:
    """清空降级痕迹（测试夹具用）。"""
    _DEGRADED.clear()


def read_source(path: str | Path) -> str:
    """按 Python 源码语义读取文本（识别 BOM 与 coding cookie）。

    Args:
        path: 源码文件路径。

    Returns:
        解码后的源码文本（BOM 已被剥离）。

    Raises:
        OrchdError: E060 source_unparsable，details 含 path / reason=decode。
    """
    target = Path(path)
    try:
        with tokenize.open(target) as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        raise source_error(target, exc, reason="decode") from exc


def parse_source(path: str | Path) -> ast.Module:
    """读取并解析 Python 源码。

    Args:
        path: 源码文件路径。

    Returns:
        解析后的 AST 模块节点。

    Raises:
        OrchdError: E060 source_unparsable，details 含 path / line / offset /
            reason（decode / syntax）。
    """
    target = Path(path)
    text = read_source(target)
    try:
        return ast.parse(text, filename=str(target))
    except (SyntaxError, ValueError) as exc:
        # ValueError：NUL 字节等非法输入，与 SyntaxError 同按不可解析处理
        # （口径与 orchd/drift_closure.py 一致）。
        raise source_error(target, exc, reason="syntax") from exc


def source_error(path: Path, exc: BaseException, *, reason: str) -> OrchdError:
    """把读取/解析异常收敛为 E060（带可定位 details）。"""
    line = getattr(exc, "lineno", None)
    offset = getattr(exc, "offset", None)
    detail = getattr(exc, "msg", None) or str(exc)
    location = f"{path}:{line if line is not None else '?'}"
    return OrchdError(
        ErrorCode.E060,
        f"source_unparsable: {location}: {detail}",
        [
            {
                "path": str(path),
                "line": line,
                "offset": offset,
                "reason": reason,
                "message": detail,
            }
        ],
    )
