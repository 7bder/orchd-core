"""shared_entries 的 plan 覆盖率计算叶域（自 shared_entries.py 拆出）。"""
from __future__ import annotations
import re
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any
from orchd.errors import ErrorCode, OrchdError
BaselineTestProbe = Callable[[str], "bool | None"]

def _global_shared_files():
    from orchd import shared_entries as _m
    return _m.GLOBAL_SHARED_FILES

def _wrap(name):
    def call(*a, **k):
        from orchd import shared_entries as _m
        return getattr(_m, name)(*a, **k)
    return call

_pytest_own_args = _wrap("_pytest_own_args")
entry_coverage_gaps = _wrap("entry_coverage_gaps")
registered_test_files = _wrap("registered_test_files")
shared_entry_key_matches = _wrap("shared_entry_key_matches")
verify_command_covers_all_tests = _wrap("verify_command_covers_all_tests")
verify_command_test_targets = _wrap("verify_command_test_targets")

def missing_baseline_test_coverage(
    changed_files: Iterable[str],
    verify_command: str,
    is_baseline_test: BaselineTestProbe,
    registry: Iterable[str] | None = None,
) -> list[dict[str, Any]] | None:
    """形态 A 判定：改了全局共享文件时，verify 是否至少含一个**基线既有**测试。

    Args:
        changed_files: 本次任务实际改动的文件（仓库相对路径，``/`` 或 ``\\`` 皆可）。
        verify_command: 任务定义里的验证命令。
        is_baseline_test: 基线判定谓词（``main`` 上是否存在该文件）；返回 ``None`` 表示
            不可判定（git 不可用 / ref 不可解析）。
        registry: 全局共享文件集合覆盖项（默认 :data:`GLOBAL_SHARED_FILES`）。

    Returns:
        - ``[]``：通过（未触及全局共享文件，或 verify 目标中已有基线既有测试）；
        - ``[{...}]``：缺口（逐文件一条，``required_test`` 为 ``None``——形态 A 不指定
          具体文件，只要求「至少一个基线既有」）；
        - ``None``：**不可判定**（任一目标文件的基线属性未知）——调用方应按 fail-open
          跳过，口径见模块 docstring。
    """
    files = _global_shared_files() if registry is None else registry
    changed = {str(path).replace("\\", "/") for path in changed_files}
    touched = sorted(set(files) & changed)
    if not touched:
        return []
    if verify_command_covers_all_tests(verify_command):
        # 超集逃逸口：跑全量 ⇒ 必然含基线既有测试（谓词无需介入，也避免无谓 git 调用）。
        return []

    targets = verify_command_test_targets(verify_command)
    verdicts = {target: is_baseline_test(target) for target in targets}
    # 判定可用性先于结论：任一目标「未知」，就无法排除它是基线既有文件 ⇒ 不阻断（fail-open）。
    if any(verdict is None for verdict in verdicts.values()):
        return None
    if any(verdict is True for verdict in verdicts.values()):
        return []
    # 走到这里：要么根本没有 pytest 目标，要么目标全是本任务新建文件 ⇒ 既有断言一次没跑。
    return [{
        "shared_entry": path,
        "required_test": None,
        "reason": "pytest 目标中无任一基线既有（本任务动手前已存在于基线分支）测试文件",
        "verify_targets": list(targets),
    } for path in touched]


# ----------------------------------------------------------------------
# R3：VerifyPlan 口径的可执行覆盖证据（task-e039-plan-coverage）
# ----------------------------------------------------------------------

def _narrows(selection: Any) -> bool:
    """选择面是否削减了执行集合。

    复用 :attr:`Selection.narrows` 并补齐 ``--ignore-glob``：后者同属排除项，但
    ``Selection.narrows`` 只覆盖 ``--ignore``。本模块按**执行语义**判定（宁可多取证，
    不把被排除的目录当成已覆盖）。
    """
    return bool(selection.narrows or selection.ignore_globs)


def _executes_whole_suite(selection: Any) -> bool:
    """该选择段是否承诺「执行整个收集面」（超集逃逸口的前提）。

    三条与 legacy 白名单同向的排除项（task-e039-plan-coverage 复审 AC2）：

    - ``--collect-only``：只收集、**零条执行** ⇒ 一条登记测试都不会跑；
    - ``-x`` / ``--maxfail``：首个失败即中止 ⇒ 「目录目标 ⇒ 所有文件都跑过」不成立；
    - 收窄项（``-k`` / ``-m`` / ``--deselect`` / ``--ignore`` / ``--ignore-glob``）。

    ``-o`` / ``--override-ini`` 能改写 ``addopts`` 进而改变收集面，``Selection`` 未留痕，
    由 :func:`_override_ini_used` 在命令层单独拦截。
    """
    return (
        not _narrows(selection)
        and not selection.collect_only
        and selection.maxfail is None
    )


def _override_ini_used(verify_command: str) -> bool:
    """verify_command 的 pytest 段是否带 ``-o`` / ``--override-ini``。

    这两个选项可改写 ``addopts``（含 ``-k`` / ``--ignore`` 等选择参数），使命令的字符串
    形态与实际收集面脱钩；Legacy 白名单同样不认（:data:`_BENIGN_OPTION_TOKENS` 无此项）。
    """
    for segment in re.split(r"&&|;|\|\|", verify_command or ""):
        args = _pytest_own_args(segment)
        if not args:
            continue
        for token in args:
            if token == "--":
                break
            if token.partition("=")[0] in ("-o", "--override-ini"):
                return True
    return False


@dataclass(frozen=True)
class PlanCoverage:
    """一次 verify_command 在 **VerifyPlan 口径**下的覆盖证据（E039 / 形态 A 共用）。

    ``degraded`` 非空 ⇒ 本次证明不可用（命令不可证明），调用方必须回落 legacy 正则
    （:func:`missing_shared_entry_tests` / :func:`missing_baseline_test_coverage`）并记
    降级痕——**不得**把「证不出来」当成「已覆盖」或「有缺口」。
    """

    tier: str = ""
    reason: str = ""
    touched: tuple[str, ...] = ()
    required: tuple[str, ...] = ()
    selected: tuple[str, ...] = ()
    covers_all: bool = False
    gaps: tuple[dict[str, Any], ...] = ()
    degraded: tuple[str, ...] = ()

    @property
    def usable(self) -> bool:
        """本次证据是否可用（不可用 ⇒ 调用方回落 legacy 判定）。"""
        return not self.degraded

    def as_dict(self) -> dict[str, Any]:
        """转成可进 E039 details / 降级上下文的纯 dict（审计用）。"""
        return {
            "tier": self.tier,
            "reason": self.reason,
            "touched": list(self.touched),
            "required": list(self.required),
            "selected": list(self.selected),
            "covers_all": self.covers_all,
            "degraded": list(self.degraded),
        }


#: pytest「收集成功但 0 条被选中」的退出码（``ExitCode.NO_TESTS_COLLECTED``）。
#: ``build_proof`` 把它归入 ``ok=False``（非零退出），但对覆盖判定它恰恰是**有效证据**：
#: 选择参数一条 node 都没选中（AC1 的「0 节点 ⇒ E039」）。若不识破，就会降级回落 legacy
#: 正则，把「文件名写了但被 -k 全过滤」误判成已覆盖。
_PYTEST_NO_TESTS = "collect_failed: exit 5"


def _zero_selected(proof: Any) -> bool:
    """该证明是否表示「收集成功但选择面为空」（而非收集失败）。"""
    return not proof.ok and proof.error == _PYTEST_NO_TESTS


def _selection_proves(
    selection: Any,
    test: str,
    *,
    collect: bool,
    cwd: str | None,
    timeout: float | None,
    runner: Any,
) -> bool | None:
    """该 pytest 段是否真的会执行 ``test`` 的至少一个 node（``None`` = 证不出来）。

    - 目录级 / 无目标且未收窄 ⇒ 全量执行，必然覆盖；
    - 点名文件且未收窄 ⇒ 必然执行（无需起子进程）；
    - 收窄 ⇒ 用同一组选择参数跑 ``--collect-only`` 取证。带 ``--ignore`` /
      ``--ignore-glob`` 时**必须按命令自身路径取证**：pytest 的显式路径参数会压过
      ``--ignore``（实测 ``pytest tests/x.py --ignore=tests/x.py`` 仍收集 122 项），
      只把路径换成被测文件会得到假通过；其余收窄项（``-k`` / ``-m`` / ``--deselect``）
      是 node 级过滤，按被测文件收窄与命令等价且更省时。
    """
    if not selection.is_full_suite and test not in selection.paths:
        return False
    if not _narrows(selection):
        return True
    if not collect:
        return None
    from orchd.verify.coverage import build_proof

    ignore_narrowed = bool(selection.ignored or selection.ignore_globs)
    proof = build_proof(
        selection,
        paths=None if ignore_narrowed else (test,),
        cwd=cwd,
        timeout=timeout,
        runner=runner,
    )
    if _zero_selected(proof):
        return False
    if not proof.ok:
        return None
    return proof.covers(test)


def plan_coverage(
    entries: Mapping[str, Sequence[str]],
    changed_files: Iterable[str],
    verify_command: str,
    *,
    collect: bool = True,
    cwd: str | None = None,
    timeout: float | None = 120.0,
    runner: Any = None,
) -> PlanCoverage:
    """按 VerifyPlan 口径判定「改动的共享入口是否被 verify_command 真正执行」。

    AC1/AC2（task-e039-plan-coverage）：判据不再是「命令里写了哪个文件名」，而是
    「这组选择参数真的会选中登记测试的 node」——``pytest tests/test_gitops.py -k
    merge_parent_side`` 命中 ≥1 节点视为覆盖，0 节点判缺口；``pytest tests/`` 只有在
    **未收窄**（且 ``plan.tier == full``）时才作为超集逃逸口，``pytest tests/ -k cli``
    不再等同于全量。

    返回结构见 :class:`PlanCoverage`：``degraded`` 非空表示命令不可证明（无 pytest 段 /
    未识别选项 / ``--lf`` / 收集失败），调用方回落 legacy 正则并记降级痕。

    ``timeout`` 默认 120s（与 :data:`orchd.verify.coverage.DEFAULT_COLLECT_TIMEOUT_S`
    同档）：done 门禁不得起无上限子进程，``None`` 仅限显式需要不限时的调用方。
    """
    changed = {str(path).replace("\\", "/") for path in changed_files}
    touched = tuple(sorted(
        entry
        for entry in entries
        if any(shared_entry_key_matches(entry, path) for path in changed)
    ))
    required = tuple(sorted({
        test for entry in touched for test in registered_test_files(entry, entries)
    }))
    if not touched:
        # 未触及受管入口 ⇒ 无需取证（也不算降级噪音）。
        return PlanCoverage(reason="no_changed_entry")
    try:
        from orchd.verify.planner import plan_verify
        from orchd.verify.selection import parse_verify_command

        selections = parse_verify_command(verify_command)
        plan = (
            plan_verify(changed, verify_command, registry=entries, collect=False)
            if selections
            else None
        )
    except Exception as exc:  # noqa: BLE001 - plan 基建故障一律回落 legacy（fail-open + 留痕）
        return PlanCoverage(
            touched=touched,
            required=required,
            degraded=(f"plan_unavailable: {type(exc).__name__}: {exc}",),
        )
    if not selections or plan is None:
        return PlanCoverage(
            tier="full",
            reason="no_pytest_segment",
            touched=touched,
            required=required,
            degraded=("no_pytest_segment: verify_command 中没有 pytest 段",),
        )
    if plan.unknown_options:
        return PlanCoverage(
            tier=plan.tier,
            reason="unknown_options",
            touched=touched,
            required=required,
            degraded=(
                "unknown_options: " + ", ".join(plan.unknown_options),
            ),
        )
    if plan.reason == "last_failed_cache_dependent":
        return PlanCoverage(
            tier=plan.tier,
            reason=plan.reason,
            touched=touched,
            required=required,
            degraded=("last_failed_cache_dependent: --lf/--last-failed 依赖缓存",),
        )
    if any(selection.collect_only for selection in selections):
        # 只收集、零执行 ⇒ 一条登记测试都不会跑，不能当覆盖。**必须独立兜住**：
        # planner 在目录 / 无目标形态下先判 ``directory_target``，``collect_only_zero_execution``
        # 的 reason 在 ``pytest tests/ --collect-only`` 上不可达（复审 AC2 实测）。
        return PlanCoverage(
            tier=plan.tier,
            reason="collect_only_zero_execution",
            touched=touched,
            required=required,
            gaps=tuple(entry_coverage_gaps(entries, touched, ())),
        )
    if any(selection.maxfail is not None for selection in selections):
        # ``-x`` / ``--maxfail``：首个失败即中止，「目录目标 ⇒ 所有文件都跑过」不成立；
        # 也不能断言「没跑」——证不出来 ⇒ 回落 legacy（其白名单同样不认该选项）。
        return PlanCoverage(
            tier=plan.tier,
            reason="maxfail_early_exit",
            touched=touched,
            required=required,
            degraded=("maxfail_early_exit: -x/--maxfail 会在首个失败处中止",),
        )
    if _override_ini_used(verify_command):
        # ``-o/--override-ini`` 可改写 addopts 的选择面，命令字符串与实际收集面脱钩。
        return PlanCoverage(
            tier=plan.tier,
            reason="override_ini",
            touched=touched,
            required=required,
            degraded=("override_ini: -o/--override-ini 可改写 addopts 集合",),
        )
    if (
        plan.tier == "full"
        # 超集逃逸口与 legacy 同源：只有 legacy 白名单认下的「真全量」才可放行，
        # 从而一并挡住 ``--collect-only`` / ``-x`` / ``-o`` 等削减项。
        and verify_command_covers_all_tests(verify_command)
        and any(
            selection.is_full_suite and _executes_whole_suite(selection)
            for selection in selections
        )
    ):
        # 超集逃逸口（AC2）：目录级目标且执行语义未被削减 ⇒ 全量执行。
        return PlanCoverage(
            tier=plan.tier,
            reason=plan.reason,
            touched=touched,
            required=required,
            selected=required,
            covers_all=True,
        )
    selected: list[str] = []
    unproven: list[str] = []
    for test in required:
        verdicts = [
            _selection_proves(
                selection,
                test,
                collect=collect,
                cwd=cwd,
                timeout=timeout,
                runner=runner,
            )
            for selection in selections
            if selection.is_full_suite or test in selection.paths
        ]
        if True in verdicts:
            selected.append(test)
        elif None in verdicts:
            # 某段可能覆盖但证不出来 ⇒ 不臆断「有缺口」（回落 legacy）。
            unproven.append(test)
        # verdicts 为空 / 全 False ⇒ 没有任何一段会执行该文件 ⇒ 真实缺口。
    if unproven:
        return PlanCoverage(
            tier=plan.tier,
            reason=plan.reason,
            touched=touched,
            required=required,
            selected=tuple(selected),
            degraded=("collect_unproven: " + ", ".join(unproven),),
        )
    chosen = set(selected)
    return PlanCoverage(
        tier=plan.tier,
        reason=plan.reason,
        touched=touched,
        required=required,
        selected=tuple(selected),
        gaps=tuple(entry_coverage_gaps(entries, touched, chosen)),
    )


def plan_baseline_test_coverage(
    changed_files: Iterable[str],
    verify_command: str,
    is_baseline_test: BaselineTestProbe,
    *,
    registry: Iterable[str] | None = None,
    collect: bool = True,
    cwd: str | None = None,
    timeout: float | None = 120.0,
    runner: Any = None,
) -> list[dict[str, Any]] | None:
    """形态 A 的 VerifyPlan 口径：实测被选中的测试文件里是否至少有一个基线既有。

    与 legacy（:func:`missing_baseline_test_coverage`）相比，判据从「命令里写了哪个
    文件名」升级为「collect-only 证明哪些文件真的会被执行」：``-k`` / ``--ignore`` 剥掉
    的文件不算既有断言。

    Returns:
        - ``[]`` / ``[{...}]``：与 legacy 同形；
        - ``None``：**证明不可用**（无 pytest 段 / 未识别选项 / ``--lf`` / 收集失败）——
          调用方按 legacy 判定并记降级痕。
    """
    files = _global_shared_files() if registry is None else registry
    changed = {str(path).replace("\\", "/") for path in changed_files}
    touched = sorted(set(files) & changed)
    if not touched:
        return []
    try:
        from orchd.verify.coverage import build_proof
        from orchd.verify.selection import parse_verify_command

        selections = parse_verify_command(verify_command)
    except Exception:  # noqa: BLE001 - 解析基建故障 ⇒ 证不出来（回落 legacy）
        return None
    if not selections:
        return None
    if any(selection.unknowns or selection.last_failed for selection in selections):
        return None
    if any(selection.collect_only for selection in selections):
        # 零执行 ⇒ 一条测试都没跑（含目录形态，复审 AC2）：与 legacy 同判缺口，
        # 而不是「全量超集」。
        return [{
            "shared_entry": path,
            "required_test": None,
            "reason": "verify_command 只收集不执行（--collect-only 零条执行）",
            "verify_targets": [],
        } for path in touched]
    if (
        any(selection.maxfail is not None for selection in selections)
        or _override_ini_used(verify_command)
    ):
        # 提前中止 / addopts 可被改写 ⇒ 执行面证不出来，回落 legacy。
        return None
    if (
        # 超集逃逸口与 legacy 白名单同源（见 plan_coverage）。
        verify_command_covers_all_tests(verify_command)
        and any(
            selection.is_full_suite and _executes_whole_suite(selection)
            for selection in selections
        )
    ):
        # 跑全量 ⇒ 必然含基线既有测试（与 legacy 同口径）。
        return []
    selected: set[str] = set()
    unproven = False
    for selection in selections:
        if not _narrows(selection):
            selected.update(path for path in selection.paths if path.endswith(".py"))
            continue
        if not collect:
            unproven = True
            continue
        if selection.is_full_suite or selection.ignored or selection.ignore_globs:
            # 目录级收窄 / 排除项：只能按命令自身路径取证（见 _selection_proves）。
            proof = build_proof(selection, paths=None, cwd=cwd, timeout=timeout, runner=runner)
            if not proof.ok and not _zero_selected(proof):
                unproven = True
                continue
            selected.update(proof.nodes_by_file)
            continue
        for path in (path for path in selection.paths if path.endswith(".py")):
            proof = build_proof(selection, paths=(path,), cwd=cwd, timeout=timeout, runner=runner)
            if proof.covers(path):
                selected.add(path)
            elif not proof.ok and not _zero_selected(proof):
                unproven = True
    if not selected:
        return None if unproven else [{
            "shared_entry": path,
            "required_test": None,
            "reason": "verify_command 未真正执行任何测试文件（collect-only 证据为空）",
            "verify_targets": [],
        } for path in touched]
    verdicts = {target: is_baseline_test(target) for target in sorted(selected)}
    if any(verdict is None for verdict in verdicts.values()):
        return None
    if any(verdict is True for verdict in verdicts.values()):
        return []
    if unproven:
        # 既有部分文件证不出来 ⇒ 不能断言「一个基线既有测试都没跑」。
        return None
    return [{
        "shared_entry": path,
        "required_test": None,
        "reason": "pytest 实际选中的文件里无任一基线既有（本任务动手前已存在于基线分支）测试",
        "verify_targets": sorted(selected),
    } for path in touched]
