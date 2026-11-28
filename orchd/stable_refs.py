"""稳定引用（living docs 的 ``file:line``）收集 / 规范化 / 精确比较的引擎实现。

原先这些判据只存在于 ``tests/test_stable_refs.py``，宿主无法继承。本模块把它们抽到
引擎，供三方复用同一份语义：

- 开发仓测试路径（``tests/test_stable_refs.py``）薄封装，仍消费仓根
  ``stable-ref-baseline.json``；
- 宿主命令 ``orchd guards baseline init|check|update --kind stable-refs``；
- ``orchd/guards/stable_refs.py`` 的基线构建与棘轮回调。

扫描面默认沿用既有文档漂移面（``docs/`` 单层 + ``.orchd/`` 递归），并排除生成物、
``IDEAS*`` 归档、doctor 备份与宿主运行期提示面；计数口径与历史基线逐字一致，因此
开发仓 ``stable-ref-baseline.json`` 无需迁移或重写。
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from orchd.constants import ORCHD_STABLE_REF_WRITE_ENV

SCHEMA = 1
DEFAULT_BASELINE_REL = "stable-ref-baseline.json"

#: 默认扫描面：与开发仓文档漂移面同源（docs 单层 + .orchd 递归）。
DOC_SCAN_GLOBS: tuple[tuple[str, str], ...] = (("docs", "*.md"), (".orchd", "**/*.md"))

#: 宿主运行期会自更新的提示面（skill-lesson/bootstrap/SKILL）不属活文档。
RUNTIME_PROMPT_DOCS = frozenset(
    {".orchd/SKILL.md", ".orchd/skill-bootstrap.md", ".orchd/skill-lesson.md"}
)

FENCE = "```"
#: 快照词表写死（新增词须改判据，避免「草稿/临时」等词被当成豁免）。
SNAPSHOT_WORDS = ("归档", "冻结", "快照")
SNAPSHOT_HEAD_LINES = 20
#: 名字真源 = orchd.constants（保留局部别名以兼容既有消费方）。
WRITE_ENV = ORCHD_STABLE_REF_WRITE_ENV

#: ``file:line`` 形态：已知后缀 + 至少一个行号位点；`a.py:12,34` 与 `b.py:33,:48`
#: 是两处，`c.py:12-20` 是范围（算一处）。
REF_RE = re.compile(
    r"[A-Za-z0-9_./-]+\.(?:py|md|json|ya?ml|toml|txt|cfg|ini)"
    r":\d+(?:\s*-\s*\d+)?(?:\s*[,，]\s*:?\s*\d+(?:\s*-\s*\d+)?)*"
)
_LOCUS_RE = re.compile(r":\s*\d+|[,，]\s*:?\s*\d+")

__all__ = (
    "DEFAULT_BASELINE_REL",
    "DOC_SCAN_GLOBS",
    "RUNTIME_PROMPT_DOCS",
    "SCHEMA",
    "SNAPSHOT_HEAD_LINES",
    "SNAPSHOT_WORDS",
    "WRITE_ENV",
    "active_lines",
    "baseline_payload",
    "compare_counts",
    "count_refs",
    "count_surface",
    "diff_counts",
    "digest_inputs",
    "doc_surface_excluded",
    "is_snapshot",
    "load_baseline",
    "maybe_write_baseline",
    "read_doc_surface",
    "stable_doc_surface_texts",
    "totals_of",
    "write_baseline",
)


def doc_surface_excluded(rel: str) -> bool:
    """排除面判据：生成物、doctor 备份与 ``IDEAS*`` 归档不属活文档。"""
    parts = rel.split("/")
    if "_generated" in parts:
        return True
    if ".doctor-backup" in parts:
        return True
    return Path(rel).name.startswith("IDEAS")


def read_doc_surface(
    root: Path | str,
    *,
    globs: Iterable[tuple[str, str]] = DOC_SCAN_GLOBS,
) -> dict[str, str]:
    """按 ``(base, pattern)`` 读取文档正文；生成物/归档/备份不进入扫描面。"""
    base_root = Path(root)
    texts: dict[str, str] = {}
    for base, pattern in globs:
        for path in sorted((base_root / base).glob(pattern)):
            rel = path.relative_to(base_root).as_posix()
            if doc_surface_excluded(rel):
                continue
            texts[rel] = path.read_text(encoding="utf-8")
    return texts


def stable_doc_surface_texts(
    root: Path | str,
    *,
    globs: Iterable[tuple[str, str]] = DOC_SCAN_GLOBS,
    exclude_runtime_prompt: bool = True,
) -> dict[str, str]:
    """稳定引用扫描面（默认再排除宿主运行期提示面）。"""
    texts = read_doc_surface(root, globs=globs)
    if not exclude_runtime_prompt:
        return texts
    return {rel: text for rel, text in texts.items() if rel not in RUNTIME_PROMPT_DOCS}


def active_lines(text: str) -> list[str]:
    """去掉代码围栏内的行（围栏示例不计引用）。"""
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return out


def is_snapshot(text: str) -> bool:
    """文档自我声明为归档/冻结/快照（只看前 20 行；非词表词一律不豁免）。"""
    head = "\n".join(text.splitlines()[:SNAPSHOT_HEAD_LINES])
    return any(word in head for word in SNAPSHOT_WORDS)


def count_refs(text: str) -> int:
    """统计一份文档里的引用**位点数**（多行号/范围按既定口径折算）。"""
    return sum(
        len(_LOCUS_RE.findall(match.group(0)))
        for line in active_lines(text)
        for match in REF_RE.finditer(line)
    )


def count_surface(texts: Mapping[str, str]) -> dict[str, int]:
    """对给定文本面计数（纯函数；快照件不计数，零计数不进结果）。"""
    counts: dict[str, int] = {}
    for rel, text in texts.items():
        if is_snapshot(text):
            continue
        n = count_refs(text)
        if n:
            counts[rel] = n
    return counts


def totals_of(counts: Mapping[str, int]) -> dict[str, int]:
    """按扫描根（``docs`` / ``.orchd``）汇总，与 files 同源推导。"""
    totals: dict[str, int] = {}
    for rel, n in counts.items():
        root = rel.split("/")[0]
        totals[root] = totals.get(root, 0) + int(n)
    return totals


def compare_counts(current: Mapping[str, int], baseline: Mapping[str, int]) -> dict[str, Any]:
    """精确比较两组计数，返回结构化差额（新增 / 缺失 / 计数变化）。"""
    added = sorted(set(current) - set(baseline))
    removed = sorted(set(baseline) - set(current))
    changed = [
        {"rel": rel, "current": int(current[rel]), "baseline": int(baseline[rel])}
        for rel in sorted(set(current) & set(baseline))
        if int(current[rel]) != int(baseline[rel])
    ]
    return {"added": added, "removed": removed, "changed": changed}


def diff_counts(current: Mapping[str, int], baseline: Mapping[str, int]) -> list[str]:
    """精确比对，返回问题列表（空 = 通过）。新增与下降都算破坏。"""
    problems: list[str] = []
    for rel in sorted(set(current) | set(baseline)):
        cur = int(current.get(rel, 0))
        base = int(baseline.get(rel, 0))
        if cur > base:
            problems.append(f"[新增] {rel}: 实测 {cur} vs 基线 {base}")
        elif cur < base:
            problems.append(
                f"[下降未重写基线] {rel}: 实测 {cur} vs 基线 {base}"
                f"（{WRITE_ENV}=1 重跑本文件以重写基线）"
            )
    return problems


def _input_rels(root: Path, inputs: Iterable[str] | None, counts: Mapping[str, int]) -> list[str]:
    candidates = sorted(counts) if inputs is None else sorted(set(inputs))
    return [rel for rel in candidates if (root / rel).is_file()]


def digest_inputs(
    root: Path | str,
    inputs: Iterable[str] | None,
    counts: Mapping[str, int],
) -> str:
    """扫描面内容摘要（仅取实存文件；负控假文件降级为空面）。"""
    from orchd.metrics import input_digest

    # 归一换行：文档面摘要同样不得随检出换行口径漂移。
    return input_digest(
        Path(root), _input_rels(Path(root), inputs, counts), normalize_eol=True
    )


def baseline_payload(
    counts: Mapping[str, int],
    *,
    inputs: Iterable[str] | None = None,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """基线结构：schema + files 计数 + totals + 输入摘要（同源推导）。"""
    base = Path(root) if root is not None else Path.cwd()
    normalized = {rel: int(n) for rel, n in sorted(counts.items())}
    return {
        "schema": SCHEMA,
        "files": normalized,
        "totals": totals_of(normalized),
        "inputs_digest": digest_inputs(base, inputs, normalized),
    }


def load_baseline(path: Path | str) -> dict[str, int]:
    """读基线的 files 段（schema / totals / inputs_digest 不参与判据）。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {k: int(v) for k, v in (data.get("files") or {}).items()}


def write_baseline(
    counts: Mapping[str, int],
    path: Path | str,
    *,
    inputs: Iterable[str] | None = None,
    root: Path | str | None = None,
) -> None:
    """写基线（统一 LF，避免 CRLF 幻影 diff）；落盘走 ``orchd.ledger._write_text_atomic``。"""
    from orchd.ledger import _write_text_atomic

    target = Path(path)
    data = baseline_payload(counts, inputs=inputs, root=root)
    _write_text_atomic(target, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def maybe_write_baseline(
    path: Path | str,
    *,
    collect_fn: Any,
    root: Path | str | None = None,
    inputs: Iterable[str] | None = None,
    env: str = WRITE_ENV,
) -> bool:
    """写入口：``env=1`` 时按 ``collect_fn()`` 重写基线，返回是否写入。"""
    if os.environ.get(env) != "1":
        return False
    write_baseline(collect_fn(), path, inputs=inputs, root=root)
    return True
