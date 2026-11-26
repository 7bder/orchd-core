"""E039 共享入口覆盖预检（task-hook-e039-preflight AC2）。

done 的 E039 判据只在收尾阶段暴露（agent 跑完 verify 才被打回）；本模块把同一
判据抽成**纯函数**，供 claim / amend 前置调用并返回结构化 warning（**不阻断**，
done 仍 E039 硬阻断）：

- 覆盖判据复用 :func:`orchd.shared_entries.missing_shared_entry_tests`（done
  门禁的同一实现，登记表 ``SHARED_ENTRY_TESTS`` 无第二份副本、无第二套正则）；
- 适用范围与 done 同源：仅引擎仓（:func:`orchd.repo_role.is_engine_repo`）评估，
  宿主布局登记测试不随包 → ``applicable=False`` 直接跳过（不留噪音）；
- 改动集口径：claim/amend 尚无分支 diff，取**声明写集** ``files_to_edit`` 作输入（done
  门禁在 diff 不可得时同样回退到声明判定，口径一致）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

__all__ = ("shared_entry_preflight", "preflight_warning")


def _amend_command(verify_command: str) -> str:
    """补登 verify_command 的可执行 amend 命令（guide 单一生成；零根入口不加裸别名）。"""
    from orchd.guide import amend_patch_cmd

    return amend_patch_cmd("<id>", verify=verify_command)


def shared_entry_preflight(
    project_root: Path | str | None,
    files_to_edit: Iterable[str],
    verify_command: str | None,
) -> dict[str, Any]:
    """共享入口覆盖预检（done E039 同源判据的 warning 档）。

    判定序与 done 的 :func:`_guard_shared_entry_coverage` **完全同源**（AC2 返工）：

    1. VerifyPlan 口径优先——``shared_entries.plan_coverage`` 用命令自身选择参数跑
       collect，``-k`` 零选中即缺口；
    2. plan 不可证明（``degraded``）时回落 legacy ``missing_shared_entry_tests``（与 done 同实现）；
    3. 形态 A（``GLOBAL_SHARED_FILES``）复刻 done 的
       ``plan_baseline_test_coverage`` / ``missing_baseline_test_coverage`` + 基线
       谓词（同源 ``_baseline_test_predicate``）。

    结果只作为 warning 返回，不阻断 claim/amend；done 仍 E039 硬阻断。
    """
    from orchd.repo_role import is_engine_repo

    if project_root is not None and not is_engine_repo(Path(project_root)):
        return {"ok": True, "applicable": False, "gaps": [],
                "hint": "宿主布局：共享入口登记测试不随包，E039 预检不适用"}
    from orchd.shared_entries import (
        GLOBAL_SHARED_FILES,
        SHARED_ENTRY_TESTS,
        missing_baseline_test_coverage,
        missing_shared_entry_tests,
        plan_baseline_test_coverage,
        plan_coverage,
    )

    changed = [str(item) for item in files_to_edit]
    verify_cmd = verify_command or ""
    root = Path(project_root) if project_root is not None else None
    if not verify_cmd:
        touched = sorted({p.replace("\\", "/") for p in changed}
                         & (set(SHARED_ENTRY_TESTS) | set(GLOBAL_SHARED_FILES)))
        if touched:
            early_gaps = [{"shared_entry": path, "required_test": None} for path in touched]
            return {"ok": False, "applicable": True, "plan_usable": False, "gaps": early_gaps,
                    "hint": "任务缺少 verify_command：done 覆盖门禁无从判定（E030 降级）",
                    "fix_command": _amend_command("<verify_command>")}
        return {"ok": True, "applicable": True, "plan_usable": False,
                "gaps": [], "hint": ""}
    coverage = plan_coverage(
        SHARED_ENTRY_TESTS, changed, verify_cmd,
        cwd=str(root) if root is not None else None, timeout=30.0,
    )
    plan_usable = bool(coverage.usable)
    if plan_usable:
        gaps: list[dict[str, Any]] = list(coverage.gaps)
    else:
        gaps = missing_shared_entry_tests(changed, verify_cmd)
    rule = "registry"
    if not gaps:
        changed_posix = {p.replace("\\", "/") for p in changed}
        touches_global = bool(changed_posix & set(GLOBAL_SHARED_FILES))
        baseline_gaps: list[dict[str, Any]] | None = []
        if root is not None and touches_global:
            from orchd.onboard.lifecycle.core.entry_guard import (
                _baseline_test_predicate,
            )

            probe = _baseline_test_predicate(root, [])
            if plan_usable:
                baseline_gaps = plan_baseline_test_coverage(
                    changed, verify_cmd, probe, cwd=str(root))
                if baseline_gaps is None:
                    baseline_gaps = missing_baseline_test_coverage(
                        changed, verify_cmd, probe)
            else:
                baseline_gaps = missing_baseline_test_coverage(
                    changed, verify_cmd, probe)
        if baseline_gaps:
            gaps, rule = baseline_gaps, "global_shared_file"
    if gaps:
        # 条目与补登命令都从 gaps 派生（gaps 经登记表单一读取出口产出），不另写文件名清单。
        missing = [f"{g['shared_entry']} → {g.get('required_test') or '至少一个基线既有测试'}"
                   for g in gaps]
        extra: list[str] = [str(g["required_test"]) for g in gaps if g.get("required_test")]
        sync_cmd = _amend_command(" ".join([verify_cmd, *extra]) if extra
                                  else f"{verify_cmd} <至少一个基线既有测试>")
        return {
            "ok": False, "applicable": True, "plan_usable": plan_usable, "rule": rule,
            "gaps": gaps,
            "hint": (f"共享入口改动的登记测试未出现在 pytest 目标（登记表 "
                     f"orchd/shared_entries.py::SHARED_ENTRY_TESTS）：缺失 {', '.join(missing)}；"
                     f"同步命令 {sync_cmd}；done 时 E039 硬阻断（本预检不阻断 claim/amend）"),
            "fix_command": sync_cmd,
        }
    return {"ok": True, "applicable": True, "plan_usable": plan_usable,
            "gaps": [], "hint": ""}


def preflight_warning(result: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    """把预检结果转成响应 warning（无缺口 / 不适用 → ``None``）。"""
    if result.get("ok") or not result.get("applicable"):
        return None
    return {
        "type": "e039_preflight_gap",
        "task_id": task_id,
        "rule": result.get("rule", "registry"),
        "gaps": [{"shared_entry": gap.get("shared_entry"),
                  "required_test": gap.get("required_test")}
                 for gap in (result.get("gaps") or [])],
        "fix_command": result.get("fix_command") or _amend_command("<verify_command>"),
        "message": result.get("hint", ""),
    }
