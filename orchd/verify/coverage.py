"""collect-only coverage proof：把 ``pytest --collect-only -q`` 的输出映射为 node id → 文件。

设计意图（R2）：门禁要回答的**不是**「命令里写了哪个文件名」，而是「这组选择参数真的会
执行哪些 node」。用同一组 :class:`~orchd.verify.selection.Selection` 参数跑一次
``--collect-only -q``，就能得到「每个被要求覆盖的测试文件至少有一个 selected node」的
可执行证据——``-k`` 从「门禁看不见的隐形削减」变成「可证明的缩小」。

失败语义：收集失败（非零退出 / 超时 / 无法启动）⇒ :class:`CoverageProof` ``ok=False``，
由上层（planner）保守回落全量，而不是当作「零节点也算通过」。
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass, field
from typing import Callable, Mapping, Sequence

from .selection import Selection

__all__ = (
    "CoverageProof",
    "build_proof",
    "collect_command",
    "coverage_gaps",
    "parse_collect_only_output",
)

#: node id 的文件段分隔符。
_NODE_SEPARATOR = "::"

#: 收集输出里带 ``::`` 但**不是** node id 的行前缀（错误行会把路径带进来）。
_NON_NODE_PREFIXES = ("ERROR", "FAILED", "E   ")

#: 默认收集超时（秒）。只收集不执行，留足冷导入时间即可。
DEFAULT_COLLECT_TIMEOUT_S = 120.0

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class CoverageProof:
    """一次 collect-only 的覆盖证据。

    Attributes:
        ok: 收集是否成功（失败时其余字段无证明力）。
        node_ids: 收集到的 node id（保序去重）。
        nodes_by_file: 文件 → 其 node id 元组。
        command: 实际执行的命令行（排障用）。
        error: 失败原因（``ok=False`` 时非空）。
    """

    ok: bool
    node_ids: tuple[str, ...] = ()
    nodes_by_file: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    command: tuple[str, ...] = ()
    error: str | None = None

    def nodes_for(self, path: str) -> tuple[str, ...]:
        """某个文件被选中的 node id（未知文件返回空元组）。"""
        return tuple(self.nodes_by_file.get(_normalize(path), ()))

    def covers(self, path: str) -> bool:
        """该文件是否至少有一个 selected node。"""
        return bool(self.nodes_for(path))


def _normalize(path: str) -> str:
    """路径归一化为仓库相对 POSIX 形态（与 registry 键同口径）。"""
    return str(path).strip("\"'").replace("\\", "/")


def collect_command(
    selection: Selection,
    *,
    paths: Sequence[str] | None = None,
    python: str | None = None,
) -> tuple[str, ...]:
    """构造 ``python -m pytest ... --collect-only -q`` 命令行。

    Args:
        selection: 选择面（``-k`` / ``-m`` / ``--deselect`` / ``--ignore`` / ``--maxfail``）。
        paths: 覆盖目标（缺省用 selection 自己的路径）。
        python: 解释器（缺省同当前进程）。

    Returns:
        命令元组；已带 ``-p no:cacheprovider`` 保证不写缓存、结果稳定。
    """
    targets = tuple(selection.paths if paths is None else paths)
    return (
        python or sys.executable,
        "-m",
        "pytest",
        *targets,
        *selection.to_args(),
        "--collect-only",
        "-q",
        "-p",
        "no:cacheprovider",
    )


def parse_collect_only_output(stdout: str) -> tuple[str, ...]:
    """从 ``--collect-only -q`` 输出提取 node id（保序去重）。

    Args:
        stdout: pytest 标准输出。

    Returns:
        形如 ``("tests/test_a.py::TestX::test_y", ...)`` 的 node id 元组；错误行与
        汇总行（``N tests collected``）不进入结果。
    """
    seen: dict[str, None] = {}
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if _NODE_SEPARATOR not in line:
            continue
        if line.startswith(_NON_NODE_PREFIXES):
            continue
        seen.setdefault(line, None)
    return tuple(seen)


def _group_by_file(node_ids: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """node id → 文件分组的不可变视图。"""
    grouped: dict[str, list[str]] = {}
    for node_id in node_ids:
        path = _normalize(node_id.split(_NODE_SEPARATOR, 1)[0])
        grouped.setdefault(path, []).append(node_id)
    return {path: tuple(nodes) for path, nodes in sorted(grouped.items())}


def build_proof(
    selection: Selection,
    *,
    paths: Sequence[str] | None = None,
    cwd: str | None = None,
    timeout: float | None = DEFAULT_COLLECT_TIMEOUT_S,
    runner: Runner | None = None,
) -> CoverageProof:
    """执行 collect-only 并构造 :class:`CoverageProof`。

    Args:
        selection: 选择面。
        paths: 覆盖目标（缺省用 selection 自己的路径）。
        cwd: 工作目录（仓库根）。
        timeout: 子进程超时（秒）；``None`` 表示不限。
        runner: 注入点（测试用）；缺省 ``subprocess.run``。

    Returns:
        成功时 ``ok=True`` 并带 node id 证据；失败（非零退出 / 超时 / 启动异常）时
        ``ok=False`` 且 ``error`` 给出原因——调用方必须按「无法证明」处理。
    """
    command = collect_command(selection, paths=paths)
    run = runner or subprocess.run
    try:
        completed = run(
            list(command),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return CoverageProof(ok=False, command=command, error="collect_timeout")
    except OSError as exc:  # 解释器不存在 / 无法启动
        return CoverageProof(ok=False, command=command, error=f"collect_unavailable: {exc}")

    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip().splitlines()
        detail = stderr[-1] if stderr else f"exit {completed.returncode}"
        return CoverageProof(
            ok=False, command=command, error=f"collect_failed: {detail}"
        )

    node_ids = parse_collect_only_output(completed.stdout or "")
    return CoverageProof(
        ok=True,
        node_ids=node_ids,
        nodes_by_file=_group_by_file(node_ids),
        command=command,
    )


def coverage_gaps(proof: CoverageProof, required_files: Sequence[str]) -> tuple[str, ...]:
    """返回「被要求覆盖但零 selected node」的文件（排序、去重）。

    Args:
        proof: collect-only 证据（``ok=False`` 时调用方应先按全量回落，不要用本函数）。
        required_files: 要求覆盖的文件（注册测试文件）。

    Returns:
        缺口文件元组；空元组 = 每个文件至少 1 个 selected node。
    """
    missing = {_normalize(path) for path in required_files if not proof.covers(path)}
    return tuple(sorted(missing))
