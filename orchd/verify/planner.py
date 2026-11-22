"""验证计划模型：changed paths ∩ 共享入口登记表 → :class:`VerifyPlan`。

``tier`` 语义（与设计文档 R2 对齐）：

- ``targeted``：只改了普通文件，验证面就是命令里点名的测试文件；
- ``shared``：改动命中 :data:`orchd.shared_entries.SHARED_ENTRY_TESTS`，验证面取该入口
  登记的全部测试文件，并要求 coverage proof 证明每个文件至少 1 个 selected node；
- ``full``：目录级 / 无目标 / 存在无法证明的削减（未识别选项、``--lf``、收集失败、
  coverage 缺口）——一律**加宽**，不把「证不出来」当成「已经覆盖」。

``budget`` 取自 policy 注册表（:func:`orchd.policy.value`，``verify.timeout_s``），不在
本模块写裸常量。

本卡只产模型与黄金用例，**不接门禁**：done/review 的接线在
``task-verify-budget-unify``，E039 的消费在 ``task-e039-plan-coverage``。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterable, Mapping, Sequence

from orchd import policy
from orchd.shared_entries import (
    SHARED_ENTRY_TESTS,
    registered_test_file,
    shared_entry_key_matches,
)

from .coverage import CoverageProof, Runner, build_proof, coverage_gaps
from .selection import Selection, parse_verify_command

__all__ = (
    "TIER_FULL",
    "TIER_SHARED",
    "TIER_TARGETED",
    "VerifyPlan",
    "default_budget",
    "plan_verify",
    "required_tests",
    "touched_shared_entries",
)

#: 仅普通文件改动。
TIER_TARGETED = "targeted"
#: 命中共享入口登记表。
TIER_SHARED = "shared"
#: 目录级 / 无目标 / 无法证明覆盖 ⇒ 加宽。
TIER_FULL = "full"


@dataclass(frozen=True)
class VerifyPlan:
    """一次验证的结构化计划。

    Attributes:
        tier: ``targeted`` / ``shared`` / ``full``。
        targets: 需要覆盖的测试文件（排序去重；``full`` 时为空表示按 rootdir 全量）。
        budget: 预算秒数（取自 policy 注册表）。
        reason: 结构化原因（分号分隔的判定依据，便于审计）。
        coverage_proof: collect-only 证据（未收集 / 全量 verifies 时为 ``None``）。
        shared_entries: 命中的登记入口键（排序）。
        selections: 解析出的 pytest 选择面（保序）。
        unknown_options: 未识别选项（上层保守处理的依据）。
    """

    tier: str
    targets: tuple[str, ...]
    budget: float
    reason: str
    coverage_proof: CoverageProof | None = None
    shared_entries: tuple[str, ...] = ()
    selections: tuple[Selection, ...] = ()
    unknown_options: tuple[str, ...] = ()


def default_budget() -> float:
    """默认预算（policy 注册表 ``verify.timeout_s`` 的生效值）。"""
    return policy.value("verify.timeout_s")


def _normalize(paths: Iterable[str]) -> tuple[str, ...]:
    """改动集归一化（共用 registry 键的 POSIX 口径）。"""
    return tuple(sorted({str(path).strip().replace("\\", "/") for path in paths}))


def touched_shared_entries(
    changed_files: Iterable[str],
    registry: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str, ...]:
    """改动集命中的登记入口键（排序、去重）。

    Args:
        changed_files: 本次改动的仓库相对路径。
        registry: 登记表（缺省 :data:`SHARED_ENTRY_TESTS`）。

    Returns:
        命中的键元组；空元组 = 未触及共享入口。
    """
    entries = SHARED_ENTRY_TESTS if registry is None else registry
    changed = _normalize(changed_files)
    hits = {
        entry
        for entry in entries
        if any(shared_entry_key_matches(entry, path) for path in changed)
    }
    return tuple(sorted(hits))


def required_tests(
    entries: Iterable[str],
    registry: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str, ...]:
    """登记入口集合 → 必须覆盖的测试文件（排序、去重、POSIX 口径）。

    task-contract-format-single（D3）：登记值可带 ``path::node`` 切片，取值按**文件**
    归一（``registered_test_file``）——切片是「优先跑哪个 node」的提示，覆盖判定的
    最小单元仍是文件（否则切片字符串与 ``selection.paths`` 永不相等，会被误判为缺口）。
    """
    table = SHARED_ENTRY_TESTS if registry is None else registry
    required: set[str] = set()
    for entry in entries:
        required.update(
            registered_test_file(test).replace("\\", "/")
            for test in table.get(entry, ())
            if registered_test_file(test)
        )
    return tuple(sorted(required))


def _merge_proofs(proofs: Sequence[CoverageProof]) -> CoverageProof:
    """合并多段 collect-only 证据：node id 取并集，任一段失败则整体失败。"""
    failed = [proof for proof in proofs if not proof.ok]
    if failed:
        return CoverageProof(
            ok=False,
            node_ids=tuple(node_id for proof in proofs for node_id in proof.node_ids),
            command=failed[0].command,
            error=failed[0].error,
        )
    seen: dict[str, None] = {}
    for proof in proofs:
        for node_id in proof.node_ids:
            seen.setdefault(node_id, None)
    commands = tuple(command for proof in proofs for command in proof.command)
    return CoverageProof(
        ok=True,
        node_ids=tuple(seen),
        nodes_by_file={
            path: tuple(nodes)
            for path, nodes in sorted(
                (
                    (path, nodes)
                    for proof in proofs
                    for path, nodes in proof.nodes_by_file.items()
                )
            )
        },
        command=commands,
    )


def _prove(
    selections: Sequence[Selection],
    files: Sequence[str],
    *,
    cwd: str | None,
    timeout: float | None,
    runner: Runner | None,
) -> CoverageProof:
    """对目标文件按每一段 pytest 选择面分别取证，再合并。"""
    proofs = [
        build_proof(
            replace(selection, paths=tuple(files)),
            paths=tuple(files),
            cwd=cwd,
            timeout=timeout,
            runner=runner,
        )
        for selection in selections
    ]
    return _merge_proofs(proofs)


def plan_verify(
    changed_files: Iterable[str],
    verify_command: str,
    *,
    registry: Mapping[str, Sequence[str]] | None = None,
    budget: float | None = None,
    collect: bool = True,
    cwd: str | None = None,
    timeout: float | None = None,
    runner: Runner | None = None,
) -> VerifyPlan:
    """把「改动集 + verify_command」翻译成 :class:`VerifyPlan`。

    判定顺序（先加宽后细化，任一「证不出来」都回落 ``full``）：

    1. 无 pytest 段 ⇒ ``full``（无法证明任何执行面）；
    2. 未识别选项 / ``--lf`` / 目录级或无目标 ⇒ ``full``（削减或覆盖面不可证）；
    3. 命中共享入口 ⇒ ``shared``，目标 = 登记测试文件；coverage 缺口或收集失败 ⇒ ``full``；
    4. 其余 ⇒ ``targeted``，目标 = 命令点名的测试文件；收集失败 ⇒ ``full``。

    Args:
        changed_files: 本次改动的仓库相对路径。
        verify_command: 任务定义的验证命令。
        registry: 共享入口登记表（缺省 :data:`SHARED_ENTRY_TESTS`）。
        budget: 预算秒数（缺省取 policy 注册表）。
        collect: 是否真的执行 collect-only 取证（测试可关掉）。
        cwd: collect-only 的工作目录（仓库根）。
        timeout: collect-only 超时（秒）。
        runner: 子进程注入点（测试用）。

    Returns:
        :class:`VerifyPlan`；``tier=full`` 时 ``targets`` 为空、``reason`` 说明加宽依据。
    """
    selections = parse_verify_command(verify_command)
    changes = _normalize(changed_files)
    entries = touched_shared_entries(changes, registry)
    unknown_options = tuple(
        sorted({unknown for selection in selections for unknown in selection.unknowns})
    )
    resolved_budget = default_budget() if budget is None else budget

    def widened(reason: str, proof: CoverageProof | None = None) -> VerifyPlan:
        return VerifyPlan(
            tier=TIER_FULL,
            targets=(),
            budget=resolved_budget,
            reason=reason,
            coverage_proof=proof,
            shared_entries=entries,
            selections=selections,
            unknown_options=unknown_options,
        )

    if not selections:
        return widened("no_pytest_segment")
    if unknown_options:
        return widened("unknown_options")
    if any(selection.last_failed for selection in selections):
        return widened("last_failed_cache_dependent")
    if any(selection.is_full_suite for selection in selections):
        return widened("directory_target")
    if any(selection.collect_only for selection in selections):
        # ``--collect-only`` 零执行 ⇒ 一条测试都不会跑，绝不能当成已覆盖。
        return widened("collect_only_zero_execution")

    if entries:
        targets = required_tests(entries, registry)
        proof = (
            _prove(selections, targets, cwd=cwd, timeout=timeout, runner=runner)
            if collect
            else None
        )
        if proof is not None and not proof.ok:
            return widened("collect_failed", proof)
        if proof is not None:
            gaps = coverage_gaps(proof, targets)
            if gaps:
                return widened("coverage_gap:" + ",".join(gaps), proof)
        return VerifyPlan(
            tier=TIER_SHARED,
            targets=targets,
            budget=resolved_budget,
            reason="shared_entry:" + ",".join(entries),
            coverage_proof=proof,
            shared_entries=entries,
            selections=selections,
            unknown_options=unknown_options,
        )

    targets = tuple(
        sorted(
            {
                path
                for selection in selections
                for path in selection.paths
                if path.endswith(".py")
            }
        )
    )
    reason = "no_changed_files" if not changes else "targeted_files"
    proof = (
        _prove(selections, targets, cwd=cwd, timeout=timeout, runner=runner)
        if collect and targets
        else None
    )
    if proof is not None and not proof.ok:
        return widened("collect_failed", proof)
    return VerifyPlan(
        tier=TIER_TARGETED,
        targets=targets,
        budget=resolved_budget,
        reason=reason,
        coverage_proof=proof,
        shared_entries=entries,
        selections=selections,
        unknown_options=unknown_options,
    )
