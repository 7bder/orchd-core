"""派生度量内核（设计 engine-drift-convergence D1）。

真源留在 git 树与 AST；本模块只做「按输入摘要寻址的计算」，不做任何落盘：

- :func:`input_digest`：把输入（文件集合或 AST 边集）规范化后取 sha256，
  文件模式的排除规则与 :data:`orchd.facts.DIGEST_EXCLUDES` 同口径；
- :func:`compute`：调用度量定义的计算函数，返回带输入摘要的值；
- :func:`freshness`：比较缓存摘要与当前摘要，给出 ``Fresh`` / ``Stale`` / ``Unknown``。

本模块是纯只读：不写盘、不读 commit / 时间戳，也不把缓存写进仓库；缓存由调用方
按「输入 digest + 值」自行落盘（设计 §2.3）。P0 阶段不接入任何门禁。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchd.facts import DIGEST_EXCLUDES

__all__ = [
    "Fresh",
    "Metric",
    "MetricValue",
    "Stale",
    "Unknown",
    "canonical_json",
    "compute",
    "freshness",
    "input_digest",
    "metrics",
    "register",
]

_HASH_PREFIX = "sha256:"


# ── 规范化序列化 ────────────────────────────────────────────────────────────


def canonical_json(value: Any) -> str:
    """紧凑、稳定键序的 JSON 文本（跨平台/跨进程逐字节一致）。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _excluded(rel: str) -> bool:
    """元数据目录过滤（与 :func:`orchd.facts._excluded` 同口径，目录前缀语义）。"""
    return any(rel == item.rstrip("/") or rel.startswith(item) for item in DIGEST_EXCLUDES)


def _is_edge_list(value: Any) -> bool:
    """是否为 ``[(src, dst), ...]`` 形态的 AST 边集。"""
    if not isinstance(value, (list, tuple)) or not value:
        return False
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return False
        if not all(isinstance(part, str) for part in item):
            return False
    return True


def file_digest(path: Path | str, *, normalize_eol: bool = False) -> str:
    """单文件内容摘要（``sha256`` hex），跨检出口径一致。

    ``normalize_eol=True`` 先把 ``\\r\\n`` 归一成 ``\\n`` 再摘要——入库 blob 恒为
    LF，但工作副本的换行口径随检出配置而变（``core.autocrlf`` / 历史 CRLF 残留），
    不归一就会让同一份 HEAD 在不同检出位置算出不同摘要。含 NUL 的二进制文件不做
    EOL 替换（行尾语义只对文本成立）。
    """
    raw = Path(path).read_bytes()
    if normalize_eol and b"\x00" not in raw:
        raw = raw.replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def _file_payload(
    root: Path, paths: Sequence[str], *, normalize_eol: bool = False
) -> str:
    """文件集合的规范化载荷：排序去重后取内容摘要，跳过元数据目录。

    摘要口径统一走 :func:`file_digest`（含 ``normalize_eol`` 与二进制保护），
    避免集合口径与单文件口径两套实现漂移。
    """
    chunks: list[str] = []
    for rel in sorted({Path(path).as_posix() for path in paths}):
        if _excluded(rel):
            continue
        digest = file_digest(root / rel, normalize_eol=normalize_eol)
        chunks.append(f"{rel}\0{digest}")
    return "\0".join(chunks)


def input_digest(
    root: Path | str, inputs: Any, *, normalize_eol: bool = False
) -> str:
    """输入摘要（``sha256:<hex>``），与 commit / 时间戳无关。

    支持的输入形态：

    - ``str``：单个仓库相对路径；
    - ``Sequence[str]``：文件集合（排序去重，按内容摘要，元数据目录跳过）；
    - ``[(src, dst), ...]``：AST 边集（排序去重后 canonical JSON）；
    - ``Mapping`` / 其它 JSON 值：canonical JSON（稳定键序、紧凑分隔符）。

    ``normalize_eol`` 只影响文件集合形态：``True`` 时先把 ``\\r\\n`` 归一成
    ``\\n`` 再摘要，使同一份入库内容在 CRLF 工作副本与 LF 检出下得到同一值
    （孤立 ``\\r`` 不处理）；缺省 ``False`` 保持既有「原始字节」契约。采用方：
    ``coverage_baseline.input_digest``、``stable_refs.digest_inputs``、
    ``guards.census.scan_python``。
    """
    base = Path(root)
    if isinstance(inputs, str):
        payload = _file_payload(base, [inputs], normalize_eol=normalize_eol)
    elif isinstance(inputs, Mapping):
        payload = canonical_json(inputs)
    elif _is_edge_list(inputs):
        payload = canonical_json(sorted({(str(a), str(b)) for a, b in inputs}))
    elif isinstance(inputs, (list, tuple, set, frozenset)) and all(
        isinstance(item, str) for item in inputs
    ):
        payload = _file_payload(base, list(inputs), normalize_eol=normalize_eol)
    else:
        payload = canonical_json(inputs)
    return _HASH_PREFIX + hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ── 度量定义与注册 ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Metric:
    """度量定义：名称、算法版本、输入集合（值或 ``root -> inputs`` 函数）、计算函数。"""

    name: str
    version: int
    inputs: Any
    compute: Callable[[Path], Any]


@dataclass(frozen=True)
class MetricValue:
    """一次计算的产物：语义值 + 输入摘要，缓存只需保存即可。"""

    name: str
    version: int
    value: Any
    inputs_digest: str


_REGISTRY: dict[str, Metric] = {}


def register(metric: Metric) -> Metric:
    """登记/替换度量定义；同名只允许版本单调不减。"""
    if not metric.name:
        raise ValueError("度量名不能为空")
    existing = _REGISTRY.get(metric.name)
    if existing is not None and metric.version < existing.version:
        raise ValueError(
            f"度量版本回退：{metric.name} {existing.version} -> {metric.version}"
        )
    _REGISTRY[metric.name] = metric
    return metric


def metrics() -> tuple[Metric, ...]:
    """已登记度量（按名称排序，只读视图）。"""
    return tuple(_REGISTRY[name] for name in sorted(_REGISTRY))


def _resolve_inputs(root: Path, spec: Any) -> Any:
    return spec(root) if callable(spec) else spec


def compute(root: Path | str, name: str) -> MetricValue:
    """计算指定度量；未登记即 ``KeyError``（调用方显式处理，不猜默认值）。"""
    base = Path(root)
    metric = _REGISTRY.get(name)
    if metric is None:
        raise KeyError(f"未注册的度量：{name}")
    digest = input_digest(base, _resolve_inputs(base, metric.inputs))
    return MetricValue(
        name=metric.name,
        version=metric.version,
        value=metric.compute(base),
        inputs_digest=digest,
    )


# ── 缓存新鲜度 ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Fresh:
    """缓存与当前输入一致。"""


@dataclass(frozen=True)
class Stale:
    """缓存过期：``expected`` 为当前摘要，``actual`` 为缓存摘要。"""

    expected: str
    actual: str


@dataclass(frozen=True)
class Unknown:
    """无法判定（无缓存 / 字段不全 / 版本不符 / 未知度量）。"""

    reason: str


def freshness(root: Path | str, name: str, cached: Any) -> Fresh | Stale | Unknown:
    """判定缓存新鲜度；``cached`` 形如 ``{"version": int, "inputs_digest": str}``。"""
    base = Path(root)
    metric = _REGISTRY.get(name)
    if metric is None:
        return Unknown(reason=f"unknown_metric:{name}")
    if not isinstance(cached, Mapping):
        return Unknown(reason="no_cache")
    version = cached.get("version")
    recorded = cached.get("inputs_digest")
    if version is None or not isinstance(recorded, str) or not recorded:
        return Unknown(reason="incomplete_cache")
    if version != metric.version:
        return Unknown(reason=f"version_mismatch:{version}->{metric.version}")
    current = input_digest(base, _resolve_inputs(base, metric.inputs))
    if current == recorded:
        return Fresh()
    return Stale(expected=current, actual=recorded)
