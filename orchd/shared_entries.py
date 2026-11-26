"""共享入口改动的 verify 覆盖门禁（task-shared-entry-verify-gate）。

背景（2026-09-19 一夜三次同源事故）：任务改了「共享入口」——被**多个既有测试文件**
断言的公共文件 / 脚本（``orchd/cli/__init__.py``、``.githooks/pre-push``、
``tests/conftest.py``）——却只把自己新写的测试文件放进 verify_command，既有断言静默
变红、双审仍 APPROVED 入库，main 红只能靠事后全量发现（实测三次：prepush-tag-gate、
cli-json-envelope、canonical-root-dedup）。

本模块把「共享入口 → 必须出现在 verify_command 的既有测试文件」显式登记为机器可读
映射，供 done 前置门禁（E039）强制；判定为纯函数，便于测试正负控制。

维护约定：

- 新增 / 删除条目 = **引擎代码改动**，必须走任务管线（含审查），不得手改运行时文件；
- 登记值取「断言该入口行为的既有测试文件」，不是「碰巧 import 它的无关测试」——
  登记过宽会让每个触及者被迫跑大量用例，过窄则拦不住事故；
- 影响面**无法枚举**的全局共享文件（如 ``tests/conftest.py``：改它影响全量用例，没有
  有限的「断言它的测试文件」集合）不适用登记表形态，改用 :data:`GLOBAL_SHARED_FILES`
  的**形态 A**（verify 至少含一个基线既有测试文件），见下方。

**形态 A：全局共享文件（task-global-shared-file-verify-rule）**。形态选择依据是硬约束：
全量 pytest 禁入 verify_command（rules/verify.md，120s 上限），故无法要求「改 conftest 就
跑全量」；形态 A 退一步要求 pytest 目标中**至少有一个「基线既有」测试文件**（本任务动手前
就存在于基线分支，判据见 ``missing_baseline_test_coverage`` 的 ``is_baseline_test``
谓词）——让既有断言至少被真实执行一次，同时把「本任务新建的测试」排除在外（新建文件必然
不在基线）。兼容「修改既有测试文件」：只要该文件在基线上存在即计为基线既有。
基线分支**不硬编码**：由 ``orchd.onboard.lifecycle.core._resolve_baseline_ref`` 按
``origin/HEAD`` → ``main`` → ``master`` 次序解析（task-e039-escape-hatch-bypass-fix，pass6
Q-2：硬编码 ``main`` 在默认分支非 main 的宿主上会让形态 A 静默失效），全不可解析时记
E030 降级痕迹而非静默跳过。

**保证面（显式契约，task-shared-entry-gate-coverage-hardening）**：门禁覆盖
「**(已登记入口 ∪ 全局共享文件) × (分支已提交 diff ∪ 工作树未提交改动)**」——未提交改动
必须计入，因为引擎直到 ``done`` 靠后阶段（``_commit_and_verify_integrity`` →
``ensure_committed``）才 auto-commit，只看已提交 diff 会让「未提交的共享入口改动」整段
逃出视野（实测：同一仓库 ``task_branch_files=['other.py']`` 而
``list_tracked_changes=['orchd/cli/__init__.py']``）。

**「覆盖」的判定口径**（task-e039-gate-self-injury-fix，pass5 N-1/N-2；
task-e039-escape-hatch-bypass-fix，pass6 Q-1）：

1. **超集视为覆盖——但仅限「执行语义未被削减」**：pytest 段为目录级全收集（``tests/`` /
   ``tests``，且处于**目标位**）**且 pytest 自身参数全部落在良性白名单**内时，视为全覆盖
   （:func:`verify_command_covers_all_tests`）——否则「恰需宽域 verify」的任务会被自己的
   门禁卡死；
2. **白名单方向（未知即从严）**：判定不是「命中若干坏选项就否」，而是「只有确认为良性才
   认」。黑名单对抗 pytest 的开放选项集**构造性不完备**——pass6 Q-1 实测 8 个旁路
   （``--collect-only`` / ``--co`` / ``-m "not slow"`` / ``--lf`` / ``-x`` / ``--setup-plan``
   / 多段混合），其中 ``--collect-only`` 一条测试都没跑却被判「已覆盖」并**短路放行**（一次
   同时放掉登记表规则与形态 A）。白名单的失败模式是「多要一次显式声明」（安全），黑名单的
   失败模式是「静默放行」（事故类）；
3. **排除项不算覆盖**：``--ignore`` / ``--deselect`` / ``--ignore-glob`` 的**取值**不进入
   目标集合（被排除的登记测试判未覆盖）；
4. **目标集合**只取 pytest 段内、且非排除项取值的 ``tests/*.py`` 路径（非 pytest 段的
   静态检查目标不计入）。
5. **R3（task-e039-plan-coverage）：优先消费 VerifyPlan 的可执行证据**——
   :func:`plan_coverage` / :func:`plan_baseline_test_coverage` 用命令自身的选择参数跑
   ``pytest --collect-only``，要求登记测试文件至少有一个 selected node（``-k`` 命中 ≥1
   节点即算覆盖，0 节点判缺口）；目录级目标只有在**未收窄**（且非 ``--collect-only`` 零
   执行、无 ``-x/--maxfail`` 早停、无 ``-o/--override-ini`` 改写 addopts，并经
   :func:`verify_command_covers_all_tests` 白名单确认）时才作为超集逃逸口。证明不可用
   （无 pytest 段 / 未识别选项 / ``--lf`` / 收集失败 / 上述削减项）时回落上述 legacy 正则
   判据并记降级痕，不把「证不出来」当成「已覆盖」或「有缺口」。
6. **登记值支持 ``path::node`` 切片（D3）**：登记表的值可写成
   ``tests/test_x.py::test_node``——覆盖判定的最小单元仍是**文件**（pytest 的切片目标必然
   执行该文件），切片出现即视为该文件已覆盖；不带切片的值保持历史的精确匹配语义。切片
   只给「优先跑哪个 node」的提示，不放宽门禁（:func:`registered_test_covered`）。

已知**不**覆盖面（写在此处避免把门禁名当全覆盖）：

1. 形态 A 只约束「至少一个基线既有测试」，**不保证**该测试真的覆盖被改动行为（弱约束的
   固有代价；评估见 task-global-shared-file-verify-rule 的形态取舍）；
2. 判定取不到改动清单时按 fail-open 跳过（退化为用声明 ``files_to_edit`` 判定）——该故障
   场景由越界 / 声明门禁 fail-closed 兜底，既有锁定用例 =
   ``tests/test_done.py::TestDoneGuardFailClosed``（``_git_diff_names`` 抛异常 ⇒ E030
   阻断 done）；形态 A 的基线 ref 全不可解析时同样不阻断，但**不静默**：记
   ``degraded_guards``（E030 / not_applicable），可被 doctor 按码检索。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from orchd.errors import ErrorCode, OrchdError

# 共享入口（仓库相对 POSIX 路径）→ 必须出现在 verify_command 的既有测试文件。
SHARED_ENTRY_TESTS: dict[str, tuple[str, ...]] = {
    # 2026-11-11 task-gate-single-pass：L3 裁决层子包，行为面由本卡契约测试覆盖（尾斜杠=包级通配）。
    "orchd/gate/": ("tests/contract/test_gate_single_pass.py",),
    # 2026-10-23 task-release-command-skeleton：新增 release 命令模块，其行为面由
    # tests/test_cli_release.py 覆盖；改它须把该测试放进 verify_command。
    "orchd/cli/commands/release.py": ("tests/test_cli_release.py",),
    # 2026-09-19 task-cli-json-envelope：改 main() 的 argparse 错误出口后只跑了
    # tests/test_cli_contract.py，漏了断言同一 CLI 行为的 test_cli_workflow.py。
    "orchd/cli/__init__.py": (
        "tests/test_cli_workflow.py",
        "tests/test_cli_contract.py",
    ),
    # 2026-09-19 task-prepush-tag-gate：改门禁条件后只跑了新文件
    # tests/test_prepush_gate.py，漏了同样断言该 hook 的 test_gate_ci_wiring.py。
    ".githooks/pre-push": (
        "tests/test_gate_ci_wiring.py",
        "tests/test_prepush_gate.py",
        # 2026-11-23 task-release-evidence-digest：freshness 段由 warn-only 升
        # fail-closed，既有断言该段的测试必须随 hook 改动一起跑。
        "tests/test_surface_freshness.py",
    ),
    # 2026-09-19 task-shared-entry-gate-coverage-hardening（自举）：规则文件自身即被
    # 多个既有测试断言的共享入口——两个文件名带「drift」的护栏读它并断言已登记内容，
    # 改规则文件而不跑它们 = 护栏静默失效。
    ".orchd/rules/verify.md": (
        "tests/test_docs_drift_batch.py",
        "tests/test_gate_ci_wiring.py",
    ),
    # 2026-09-19 task-lint-scope-and-registry-hygiene：review.md 内容同样被 drift 断言
    # 锁定（自审口径 / 门禁必查清单等章节），改它而不跑护栏 = 规则静默漂移。
    ".orchd/rules/review.md": (
        "tests/test_docs_drift_batch.py",
        "tests/test_gate_ci_wiring.py",
    ),
    # 2026-09-24 task-shared-entry-init-mapping：改 validate 退出码后只跑了新文件，
    # 漏了同样断言 init/validate 行为的 test_cli_init.py（2 处旧断言在主分支上
    # 变红入库）。init/validate 行为由三文件直接断言，改 commands/init.py 须全跑。
    "orchd/cli/commands/init.py": (
        "tests/test_cli_init.py",
        "tests/test_cli_query.py",
        "tests/test_nogit_init_layout.py",
    ),
    # 2026-11-12 task-design-cli-link：design 命令组（14 子命令）的行为面由
    # tests/test_design_cli.py 独占断言；manifest 的命令元数据被 test_docs 的命令
    # 总览表对账断言。两条都进 E039 登记面（改它们必须跑对应测试）。
    "orchd/cli/commands/design.py": ("tests/test_design_cli.py",),
    # 2026-11-13 task-policy-limits-registry：policy 命令组（show/check）的 JSON 契约由
    # tests/test_cli_contract.py 的 COMMAND_ARGV 对拍，命令总览表由 tests/test_docs.py 对账；
    # 阈值注册表行为面由 tests/test_policy_limits.py 独占。三者都进 E039 登记面。
    # 2026-11-13 task-waiver-ledger：policy waive/waivers 子命令的审批账行为由
    # tests/test_policy_waivers.py 独占。
    "orchd/cli/commands/policy.py": (
        "tests/test_policy_limits.py",
        "tests/test_policy_waivers.py",
        "tests/test_cli_contract.py",
        "tests/test_docs.py",
    ),
    # 2026-11-14 task-feature-manifest：features list/check 命令组的行为面由
    # tests/test_feature_manifest.py 独占断言（清单真源 + 全覆盖门禁）；JSON 契约由
    # tests/test_cli_contract.py 的 COMMAND_ARGV 对拍，命令总览表由 tests/test_docs.py 对账。
    "orchd/cli/commands/features.py": (
        "tests/test_feature_manifest.py",
        "tests/test_cli_contract.py",
        "tests/test_docs.py",
    ),
    "orchd/cli/manifest.py": ("tests/test_docs.py",),
    # 2026-11-13 task-verify-plan-model：验证层模型（selection / coverage proof / planner）
    # 的行为面由 tests/test_verify_plan.py 独占断言；包级通配键防拆分子模块后失明。
    "orchd/verify/": ("tests/test_verify_plan.py",),
    # 2026-11-03 task-host-guard-config：新增只读宿主 guard CLI 入口（guards list），
    # 行为面由 tests/test_host_guard_config.py 独占断言；改它须跑该测试。
    "orchd/cli/commands/guards.py": (
        "tests/test_host_guard_config.py",
    ),
    # 2026-11-10 task-draft-check-command：新增 draft 命令组（check 只读诊断 /
    # compile 内存编译），行为面由 tests/test_draft.py 独占断言；改它须跑该测试。
    "orchd/cli/commands/draft.py": (
        "tests/test_draft.py",
    ),
    # task-deps-graph-truth-source / task-docsgen-manifest：两个命令组的 argparse 出口与
    # 退出码契约被专属测试直接断言（deps 的 init/check/sync 与 docs 的 list/check/write）；
    # 改它们只跑通用门不够，须带登记测试。
    "orchd/cli/commands/deps.py": (
        "tests/test_deps.py",
        "tests/contract/test_dependency_direction.py",
    ),
    "orchd/cli/commands/docs.py": (
        "tests/test_docs_manifest.py",
        "tests/test_docs.py",
    ),
    # 2026-09-27 task-pass9-shared-entry-registry（pass9 实测）：hook 生成物形态
    # （case 模式 / scope-check 行）被 test_decl_dir_match_guards.py 的断言钉住，
    # 改生成层而不跑它 = 断言漂移只能靠全量回归兜底（实测漏 3 条红）。生成行为
    # 由三文件直接断言，改 hook.py 须全跑。
    # W6-C8：`orchd/gitops/hook.py` 拆为子包 ⇒ 原单文件键不再命中任何改动（E039 对该域
    # 静默失明），改为逐子域登记（精确匹配语义不变，保守地都要求三文件全跑）。
    # 审查返修：拆包后**包入口**是最易碎的面（重导出面 / `__all__` 都在这），漏掉它等于
    # 该入口改动不触发 E039；同样补上 `cli/_util/` 四域（拆前亦无键，一并收口）。
    "orchd/gitops/hook/__init__.py": (
        "tests/test_gitops.py",
        "tests/test_hook_template_external.py",
    ),
    "orchd/gitops/hook/paths.py": (
        "tests/test_gitops.py",
        "tests/test_decl_dir_match_guards.py",
        "tests/test_hook_path_injection.py",
    ),
    "orchd/gitops/hook/content.py": (
        "tests/test_gitops.py",
        "tests/test_decl_dir_match_guards.py",
        "tests/test_hook_path_injection.py",
        "tests/test_hook_template_external.py",
    ),
    "orchd/gitops/hook/install.py": (
        "tests/test_gitops.py",
        "tests/test_decl_dir_match_guards.py",
        "tests/test_hook_path_injection.py",
    ),
    "orchd/gitops/hook/templates.py": (
        "tests/test_hook_template_external.py",
        "tests/test_gitops.py",
    ),
    "orchd/gitops/hook/precommit_template.py": (
        "tests/test_hook_template_external.py",
        "tests/test_gitops.py",
    ),
    # task-debug-hook-active-gate：活跃认领门控叶域的行为测试 + 包结构/AST 面。
    "orchd/gitops/hook/active_gate.py": (
        "tests/test_hook_active_gate.py", "tests/test_pkg_contract.py",
    ),
    # T18 拆包新增叶域（task-v163-pkg-registry-convergence）：运行时探测 / 写盘双检 /
    # 解释器烘焙三处判据随 install.py 搬入；行为面由 hook 三件套覆盖，结构与绑定
    # 关系由 test_pkg_contract 守卫（install 需保留自身 __globals__ 绑定）。
    "orchd/gitops/hook/runtime.py": (
        "tests/test_gitops.py",
        "tests/test_gitops_hook_shell_resolve.py",
        "tests/test_pkg_contract.py",
    ),
    "orchd/cli/_util/__init__.py": (
        "tests/test_cli_workflow.py",
        "tests/test_cli_ideas.py",
    ),
    "orchd/cli/_util/paths.py": (
        "tests/test_cli_workflow.py",
        "tests/test_cli_ideas.py",
    ),
    "orchd/cli/_util/archive.py": (
        "tests/test_cli_workflow.py",
        "tests/test_cli_ideas.py",
    ),
    "orchd/cli/_util/fallback.py": (
        "tests/test_cli_workflow.py",
    ),
    # 2026-09-27 task-pass9-shared-entry-registry（pass9 实测）：session 锁回收/
    # 探活链路被 test_concurrency.py 的 W-17 断言钉住；锁协议属高风险区（verify.md
    # 第三环），改 session_lock.py 须全跑四个同域测试文件。
    # W8-5：`orchd/gitops/session_lock.py` 拆为子包 ⇒ 单文件键替换为逐子模块键（照 hook 先例）。
    "orchd/gitops/session_lock/__init__.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/constants.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/degrade.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/state.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/gate.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/paths.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/payload.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/write.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/probe.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/reclaim.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/acquire.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/check.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/release.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    "orchd/gitops/session_lock/ensure.py": (
        "tests/test_concurrency.py",
        "tests/test_session_lock_observe.py",
        "tests/test_session_lock_acquire_respect.py",
        "tests/test_session_lock_unlink_race.py",
    ),
    # task-caliber-residue-and-surface-gate：CLI 注册面与命令模块入表。此前
    # 「改子命令却忘把对拍测试放进 verify」只能靠 verify.md 的散文约束——E039 不会拦，
    # 因为这两处根本不在表里（`idea archive` 上线时手册行 help 与 parser 漂移就是这么漏的）。
    "orchd/cli/parser.py": (
        "tests/test_docs_single_source.py",
        "tests/test_cli_contract.py",
    ),
    "orchd/cli/commands/ideas.py": (
        "tests/test_cli_ideas.py",
        "tests/test_docs.py",
    ),
}

# ``orchd/cli/commands/`` 下**显式豁免**入表的模块（task-caliber-residue-and-surface-gate）：
# ``{仓库相对 POSIX 路径: 理由}``。豁免必须在此写明理由——新增命令文件若不决策（既不登记
# 也不豁免）即由 :func:`cli_command_modules_unaccounted` 判红。这些模块的对外面没有独立
# 行为测试，其 help 文案与命令名由 tests/test_docs.py 的 AST 守卫 + tests/test_cli_contract.py
# 的名字集对拍覆盖（通用门），故不逐个登记成"改它就要求跑某个专属测试"。
CLI_COMMAND_MODULE_EXEMPT: dict[str, str] = {
    "orchd/cli/commands/__init__.py": "仅注册顺序表（_REGISTER_ORDER），无独立行为面",
    "orchd/cli/commands/check.py": "只读体检命令，对外面由通用门（help AST + 名字集对拍）覆盖",
    "orchd/cli/commands/control/__init__.py": (
        "事件写入类命令（W8-3 子包化，入口纯重导出），"
        "行为面由 tests/test_cli_workflow.py 覆盖"
    ),
    "orchd/cli/commands/lessons.py": "经验回灌命令组，行为面由 tests/test_lessons*.py 覆盖",
    "orchd/cli/commands/line.py": "分线只读命令，对外面由通用门覆盖",
    "orchd/cli/commands/package.py": "分发闭包只读命令组（薄封装，不写盘），"
                                     "判据真源在 orchd/package_closure.py，对外面由通用门覆盖",
    "orchd/cli/commands/misc/__init__.py": "零散运维命令（W6-C7 子包化，入口纯重导出），"
                                           "对外面由通用门覆盖",
    "orchd/cli/commands/query.py": "只读查询命令，对外面由通用门覆盖",
    "orchd/cli/commands/session.py": "会话命令组，行为面由 tests/test_session*.py 覆盖",
    "orchd/cli/commands/sync.py": "账本同步命令，行为面由 tests/test_sync*.py 覆盖",
    "orchd/cli/commands/workflow.py": "任务流程命令组，行为面由 tests/test_cli_workflow.py 覆盖",
    # task-shared-surface-engine：落地面命令组（list/validate/check/assemble）只做注册表
    # 与片段协议的薄封装，判据真源在 orchd/surfaces.py / orchd/surface_assembly.py，
    # 行为面由 tests/test_surfaces*.py 与 test_shared_surfaces_e2e.py 覆盖；对外面由通用门覆盖。
    "orchd/cli/commands/surfaces.py": "落地面命令组（薄封装），对外面由通用门覆盖，"
                                      "判据面见 tests/test_surfaces*.py",
}


# ``commands_dir`` 入参契约（W7-A）：形状必须是 ``<repo>/orchd/cli/commands``。
# 旧写法 ``commands_dir.resolve().parents[2]`` 按「本目录在第几层」反推仓库根——调用方
# 一旦换了层深（工程搬迁 / 传错目录），仓库根静默偏两级，完备性判据扫错面并「可信地」
# 返回空列表（与 C8 的 ``parent.parent.parent`` 同族：看起来在守，实际守空）。
_COMMANDS_DIR_NAME = "commands"
_CLI_DIR_NAME = "cli"

# 契约判别键（W7-A 审查返修 F11/F12）：错误码取 E007（invalid_state，阻断级）——E030 是
# ``runtime_file_integrity``（warning 级 + suggest_report + doctor 话术），把「调用方传错
# 目录」渲染成「引擎文件异常、建议上报」会同时误导严重度与补救方向；E007 是仓库既有的
# 「入参 / 状态校验失败」同族码（lessons 等模块已有先例）。details 两支共用同一键集并带
# 稳定判别键 ``contract`` / ``reason``，便于机器检索（不依赖 message 文本）。
_CONTRACT_ID = "commands_dir_shape"


def _contract_details(resolved: Path, reason: str) -> dict[str, Any]:
    """形状契约失败时的结构化 details（三分支键集相同，只有 ``reason`` 取值不同）。

    ``hint`` 是给 guidance 层的**可执行指引**（F17）：``attach_error_guidance`` 的模板覆盖
    只认 ``details[].hint``，缺它就会套用 E007 的状态机模板（「当前 <current> 不允许
    <event_type>→<target>」，占位符无处代入、方向错误导向 ``orchd status``）。
    """
    return {
        "contract": _CONTRACT_ID,
        "reason": reason,
        "commands_dir": str(resolved),
        "name": resolved.name,
        "parent_name": resolved.parent.name,
        "expected_name": _COMMANDS_DIR_NAME,
        "expected_parent_name": _CLI_DIR_NAME,
        "is_dir": resolved.is_dir(),
        "hint": (
            f"把 commands_dir 传成 <repo>/orchd/cli/commands（目录名 {_COMMANDS_DIR_NAME!r}、"
            f"父目录 {_CLI_DIR_NAME!r}）；不要按「本目录在第几层」反推仓库根"
        ),
    }


def _resolve_repo_root(commands_dir: Path) -> Path:
    """从 ``commands_dir`` 反推仓库根；形状不符即 E007 结构化报错（不静默退层级）。

    契约（三条都满足才返回仓库根）：解析后是**目录**、目录名 == ``commands``、其父目录名
    == ``cli``。拒绝「按层数硬退」：那会把形状错误变成静默的空扫描结果，而不是可检索的
    故障。

    覆盖边界（宣称与能力对齐，审查返修 F13）：本条只判「名字 + 是否目录」；**仓库根是否
    真是仓库**（其下有 ``orchd/__init__.py``）不在此判——由调用方与守卫的落点判据另判
    （``tests/test_w7_depth_paths.py`` 的等值判据）。
    """
    resolved = commands_dir.resolve()
    if not resolved.is_dir():
        raise OrchdError(
            ErrorCode.E007,
            "shared_entry_path_contract: commands_dir 必须是已存在的目录"
            f"（实际 {resolved}，is_dir=False），拒绝按层级反推仓库根",
            [_contract_details(resolved, "not_a_dir")],
        )
    if resolved.name != _COMMANDS_DIR_NAME:
        raise OrchdError(
            ErrorCode.E007,
            "shared_entry_path_contract: commands_dir 目录名必须是 "
            f"{_COMMANDS_DIR_NAME!r}（实际 {resolved.name!r}），拒绝按层级反推仓库根",
            [_contract_details(resolved, "dir_name")],
        )
    if resolved.parent.name != _CLI_DIR_NAME:
        raise OrchdError(
            ErrorCode.E007,
            "shared_entry_path_contract: commands_dir 的父目录必须是 "
            f"{_CLI_DIR_NAME!r}（实际 {resolved.parent.name!r}），拒绝按层级反推仓库根",
            [_contract_details(resolved, "parent_dir_name")],
        )
    return resolved.parent.parent.parent


def cli_command_modules_unaccounted(commands_dir: Path) -> list[str]:
    """``commands_dir`` 下既未登记进 ``SHARED_ENTRY_TESTS`` 也不在豁免集内的模块。

    完备性判据（task-caliber-residue-and-surface-gate AC4）：新命令文件必须**做出决定**
    ——登记入表（则改它就必须把登记测试放进 verify_command，否则 E039 拦）或写进
    :data:`CLI_COMMAND_MODULE_EXEMPT` 并给出理由。两者都不做即非空列表 ⇒ 判红。
    返回值用仓库相对 POSIX 路径（与登记表键同口径）。
    """
    unaccounted: list[str] = []
    repo_root = _resolve_repo_root(commands_dir)
    decided = set(SHARED_ENTRY_TESTS) | set(CLI_COMMAND_MODULE_EXEMPT)
    for path in sorted(commands_dir.iterdir()):
        if path.is_dir():
            # W6-C7：命令模块子包化后，`glob("*.py")` 永远扫不到目录 ⇒ 整棵子树
            # （含承载实现的各域）掉出「必须登记或豁免」的完备性判据（覆盖 1→0 的
            # fail-open）。包目录以**包入口**为决策单元：入口在表内即视为已决策。
            if not (path / "__init__.py").is_file():
                continue
            rel = (path / "__init__.py").resolve().relative_to(repo_root).as_posix()
            if rel in decided:
                continue
            unaccounted.append(rel)
            continue
        if path.suffix != ".py":
            continue
        rel = path.resolve().relative_to(repo_root).as_posix()
        if rel in decided:
            continue
        unaccounted.append(rel)
    return unaccounted


# 全局共享文件（形态 A）：影响面无法枚举的共享入口——改它影响**全量**用例，因此不存在
# 「断言它的有限测试文件集合」可登记。对这些文件，门禁退一步要求 verify_command 的 pytest
# 目标中至少有一个「基线既有」测试文件（见 missing_baseline_test_coverage）。
# 维护约定同登记表：增删 = 引擎代码改动（须走任务管线）；入库门槛 = 「改它会改变其它测试
# 文件的行为」且「其影响面无法枚举」，二者缺一不可（否则应进 SHARED_ENTRY_TESTS）。
GLOBAL_SHARED_FILES: frozenset[str] = frozenset({
    # 全仓测试共享 fixture/helper（session 级模板、store、git_repo 等）——改它同时影响
    # 所有测试文件的行为，2026-09-19 前有 8 个任务声明改过它且无任何覆盖。
    "tests/conftest.py",
})

# 基线判定谓词：True=基线既有 / False=非基线（本任务新增）/ None=不可判定（git 不可用等，
# 调用方按 fail-open 跳过）。
BaselineTestProbe = Callable[[str], "bool | None"]

# verify_command 里的测试目标（``tests/**/*.py``）。前后边界防误吞形如 ``x/tests/a.py``
# 的其它路径。
_TEST_PATH_RE = re.compile(r"(?<![\w/.-])(tests/[\w./-]+\.py)")

# ``--basetemp`` 的取值形态：``--basetemp=<值>`` / ``--basetemp <值>``，值可能是
# ``"${TMPDIR:-/tmp}/orchd-vf-$$"``（带引号）或裸 token。必须在扫描前剥离——否则
# 模板里的路径会被当测试目标，门禁形同虚设 / 误报。
_BASETEMP_RE = re.compile(r"--basetemp(?:=|\s+)(?:\"[^\"]*\"|'[^']*'|\S+)")

# pytest 程序 token（取 basename 比对，兼容 venv 绝对路径与 ``py.test`` 别名）。
_PYTEST_PROGRAM_TOKENS = frozenset({"pytest", "pytest.exe", "py.test"})

# 良性选项白名单：**不改变「跑哪些测试 / 跑多少」**的选项（报告、并发、临时目录、插件禁用）。
# 判定方向是「只有确认为良性才认全量」——未知 / 削减类一律从严回落逐字面匹配
# （task-e039-escape-hatch-bypass-fix，pass6 Q-1：此前的 4 条黑名单对 pytest 开放选项集
# 构造性不完备，``--collect-only`` 零执行亦被判「已覆盖」）。
_BENIGN_OPTION_TOKENS = frozenset({
    "-q", "-v", "-vv", "-s", "-n",
    "--basetemp", "--tb", "--max-worker-restart", "--durations",
    "--color", "--no-header", "--import-mode",
    "-p",   # 仅放行 ``-p no:...``；加载插件可改变集合，见 _has_only_benign_options
})

# 目录级目标的合法 token 形态（须处于**目标位**，判定见 _is_directory_target_in_segment）。
_DIR_TARGET_TOKENS = frozenset({"tests", "tests/"})


def _is_directory_target_in_segment(segment: str) -> bool:
    """pytest 段内是否存在**处于目标位**的目录级目标（``tests/`` / ``tests``）。

    只认 token 形态不够——``--rootdir tests/`` / ``--cov tests/`` / ``--cov=tests/`` 里的
    ``tests/`` 是**选项取值**而非「跑哪些测试」的目标：按形态识别会把「只跑单个文件」误判为
    「跑全量」，逃逸口反成旁路（rework R-1，2026-09-19 审查打回项）。故按位置判定：

    1. token 自身不含 ``=`` ⇒ 排除 ``--opt=value`` 形态；
    2. 前一 token 不以 ``-`` 开头 ⇒ 排除「选项 取值」形态；
    3. 去掉包裹引号后必须精确等于 ``tests`` / ``tests/``（``./tests/`` 之类保守不认）。
    """
    tokens = segment.split()
    for index, token in enumerate(tokens):
        if token.strip("\"'") not in _DIR_TARGET_TOKENS:
            continue
        if "=" in token:
            continue
        if index and tokens[index - 1].startswith("-"):
            continue
        return True
    return False


def _pytest_own_args(segment: str) -> list[str] | None:
    """取 pytest 段里 **pytest 自身**的参数；找不到 pytest 程序 token ⇒ ``None``。

    ``python -m pytest`` 的 ``-m`` 属 **python**（模块开关），不是 pytest 的 marker 选择器。
    若整段扫选项，现网 419/441 条该形态的 verify_command 会被白名单误判为「非全量」
    （task-e039-escape-hatch-bypass-fix 实施期实测）。故先定位 pytest 程序 token（basename
    比对，兼容 venv 绝对路径与 ``py.test``），只取其后的参数。
    """
    tokens = segment.split()
    for index, token in enumerate(tokens):
        program = token.strip("\"'").replace("\\", "/").rsplit("/", 1)[-1]
        if program in _PYTEST_PROGRAM_TOKENS:
            return tokens[index + 1:]
    return None


def _has_only_benign_options(args: Sequence[str]) -> bool:
    """pytest 自身参数是否**全部**为良性白名单项（``--`` 之后是测试参数，停止扫描）。

    ``-p`` 只看取值：``-p no:<plugin>`` 放行（禁用插件不改变集合），``-p <plugin>`` 拒绝
    （加载插件可能改变集合，如注入 ``addopts``）。
    """
    for index, token in enumerate(args):
        if token == "--":
            break
        name, has_eq, value = token.partition("=")
        if not token.startswith("-") or token == "-":
            continue
        if name not in _BENIGN_OPTION_TOKENS:
            return False
        if name == "-p":
            inline = value if has_eq else (args[index + 1] if index + 1 < len(args) else "")
            if not inline.strip("\"'").startswith("no:"):
                return False
    return True

# 收窄选项的**取值**（可能是路径）：扫描目标前剥离，否则「被 --ignore 排除掉的登记测试」
# 会因字面出现而被当成「已覆盖的目标」（pass5 N-2 旁路）。
_NARROWING_VALUE_RE = re.compile(
    r"(--ignore|--deselect|--ignore-glob)(?:=|\s+)(?:\"[^\"]*\"|'[^']*'|\S+)"
)


def verify_command_test_targets(verify_command: str) -> tuple[str, ...]:
    """提取 verify_command 中 **pytest 段**的目标测试文件（去重、保序）。

    只扫描含 ``pytest`` 的命令段（按 ``&&`` / ``;`` 切分）。**非 pytest 段里的
    ``tests/*.py`` 路径不算测试目标**——否则 ``python -m ruff check tests/conftest.py``
    这类「只静态检查、一次测试都没跑」的命令也会满足覆盖判定（假通过；task-global-
    shared-file-verify-rule 实施期实测到该路径，登记表规则同样受影响）。

    Args:
        verify_command: 任务定义里的验证命令（单命令串，可含 ``&&`` 链）。

    Returns:
        形如 ``("tests/a.py", "tests/b.py")`` 的目标文件元组；``--basetemp`` 取值
        已剥离，不会出现在结果中。
    """
    seen: dict[str, None] = {}
    for segment in re.split(r"&&|;", verify_command or ""):
        if "pytest" not in segment:
            continue
        # 顺序要紧：先剥离收窄选项取值（排除项不是目标），再剥离 basetemp 取值。
        scrubbed = _NARROWING_VALUE_RE.sub(" ", segment)
        scrubbed = _BASETEMP_RE.sub(" ", scrubbed)
        for match in _TEST_PATH_RE.finditer(scrubbed):
            seen.setdefault(match.group(1), None)
    return tuple(seen)


def verify_command_covers_all_tests(verify_command: str) -> bool:
    """verify 是否「跑全量测试」——目录级全收集且**执行语义未被削减**（超集逃逸口）。

    用途：登记表规则与形态 A 的**超集逃逸口**（task-e039-gate-self-injury-fix，pass5 N-1）。
    全量 / 超集覆盖必然包含登记测试与基线既有测试，若仍判缺口，会让「恰需宽域 verify」的
    任务被卡死——而 verify 红线一边禁全量入 verify_command、一边不认全量为合法覆盖，属自相
    矛盾。

    判定 = 下列三条件同时成立（任一不成立即回落逐字面匹配，从严）：

    1. pytest 段内存在**处于目标位**的目录级目标（``tests/`` / ``tests``；``--rootdir tests/``
       之类选项取值位不算，rework R-1）；
    2. 能定位 pytest 程序 token，且取其**自身参数**（``python -m pytest`` 的 ``-m`` 属 python，
       不计——现网 419/441 条命令是该形态）；
    3. 这些参数**全部**落在良性白名单内（:data:`_BENIGN_OPTION_TOKENS`）。

    方向说明（task-e039-escape-hatch-bypass-fix，pass6 Q-1）：此处原为 4 条黑名单（``-k`` /
    ``--ignore`` / ``--deselect`` / ``--ignore-glob``），对 pytest 的开放选项集构造性不完备
    ——实测 ``--collect-only``（只收集、**零条执行**）、``--co``、``-m "not slow"``、``--lf``、
    ``-x``、``--setup-plan`` 与多段混合均被判「全量」并**短路放行**（一次同时放掉登记表规则与
    形态 A）。故改为「确认为良性才算」：未知选项只会让门禁多要一次显式声明，不会静默放行。

    只识别显式目录目标（``tests/`` / ``tests``）；``pytest .`` 这类仓库根目标不在识别范围
    （保守方向：宁可多判缺口，不误判为已覆盖）。
    """
    for segment in re.split(r"&&|;", verify_command or ""):
        if "pytest" not in segment:
            continue
        scrubbed = _BASETEMP_RE.sub(" ", segment)
        if not _is_directory_target_in_segment(scrubbed):
            continue
        args = _pytest_own_args(scrubbed)
        if args is None or not _has_only_benign_options(args):
            continue
        return True
    return False


#: 登记值的 node 切片分隔符（``tests/test_x.py::test_node``）。
NODE_SEPARATOR = "::"


def registered_test_file(required: str) -> str:
    """登记值的**文件部分**：``tests/a.py::test_x`` → ``tests/a.py``。

    登记表现在允许 ``path::node`` 切片（D3）：切片只是「取证时优先跑这个 node」的提示，
    覆盖判定的最小单元仍是**文件**——pytest 的 ``path::node`` 目标必然执行该文件，
    因此切片出现即视为该文件已覆盖（E039 与宿主 drift guard 同口径）。
    """
    return str(required).split(NODE_SEPARATOR, 1)[0].strip()


def registered_test_covered(required: str, targets: Iterable[str]) -> bool:
    """登记值是否被 verify 的测试目标覆盖（切片按文件判、非切片按精确匹配判）。

    ``targets`` 为 :func:`verify_command_test_targets` 解析出的文件目标集合；登记值
    带 ``::node`` 时只比对文件部分，不带切片时保持历史的精确匹配语义（零回归）。
    """
    files = {str(target).replace("\\", "/") for target in targets}
    required_file = registered_test_file(required).replace("\\", "/")
    if not required_file:
        return False
    return required_file in files


def registered_test_files(entry: str, registry: Mapping[str, Sequence[str]] | None = None,
                          ) -> tuple[str, ...]:
    """入口 → 登记测试文件（``::node`` 归一、去重保序）；检查与提示共用的唯一真源。"""
    table = SHARED_ENTRY_TESTS if registry is None else registry
    files: dict[str, None] = {}
    for test in table.get(entry, ()):
        files.setdefault(registered_test_file(test).replace("\\", "/"), None)
    files.pop("", None)
    return tuple(files)


def entry_coverage_gaps(entries: Mapping[str, Sequence[str]], touched: Iterable[str],
                        covered: Iterable[str]) -> list[dict[str, str]]:
    """登记入口 × 已覆盖目标 → 缺口行（缺失名单只取自 :func:`registered_test_files`）。"""
    covered_set = {str(path).replace("\\", "/") for path in covered}
    return [{"shared_entry": entry, "required_test": test} for entry in touched
            for test in registered_test_files(entry, entries) if test not in covered_set]


def shared_entry_key_matches(entry: str, path: str) -> bool:
    """登记键是否命中某个仓库相对路径（尾斜杠键 = 包级通配）。

    task-decl-subpackage-test-anchor：**单一真源**——``missing_shared_entry_tests``
    与 :func:`orchd.subpackage_guard.subpackage_entries_unaccounted` 的锚点判定共用本
    函数（code 审查 Q2a：同一语义若两处各自实现，改口径必然漂移）。尾斜杠键
    （``orchd/gitops/hook/``）命中该包下任意文件，防拆包后「原单文件键失明」
    （W6-C8 实测；E039 会对整棵子树静默失明）；其余键精确匹配——现有 32 个精确键
    行为零变化。
    """
    if entry.endswith("/"):
        return path.startswith(entry)
    return entry == path


def shared_entry_coverage_gaps(
    entries: Mapping[str, Sequence[str]],
    changed_files: Iterable[str],
    verify_command: str,
) -> list[dict[str, str]]:
    """给定登记表，返回「入口改动但 verify_command 未覆盖登记测试」的缺口清单。

    判定本体（目标解析、全量逃逸口、尾斜杠通配键匹配）在此单点实现：引擎 E039
    （:func:`missing_shared_entry_tests`，registry 缺省 = :data:`SHARED_ENTRY_TESTS`）与宿主
    ``drift`` guard（registry = 宿主 ``.orchd/shared/guards.json`` 的 ``shared_entries``）
    共用本函数，避免两套覆盖判据各写一遍而漂移。

    Args:
        entries: 登记表（入口键 → 登记测试文件序列；尾 ``/`` 键按包级前缀匹配）。
        changed_files: 本次改动集（仓库相对路径，``/`` 或 ``\\`` 皆可）。
        verify_command: 验证命令（done 期传任务 ``verify_command``）。

    Returns:
        ``[{"shared_entry": ..., "required_test": ...}, ...]``；空列表 = 通过。
    """
    changed = {str(path).replace("\\", "/") for path in changed_files}
    if verify_command_covers_all_tests(verify_command):
        # 超集逃逸口：跑全量 ⇒ 每个登记测试都被执行（无论是否逐个列出）。
        return []
    targets = set(verify_command_test_targets(verify_command))
    # 键匹配语义（精确 / 尾斜杠通配）收敛在 shared_entry_key_matches 单一真源；
    # 缺口行与提示面同源（entry_coverage_gaps + registered_test_files）。
    touched = [
        entry for entry in sorted(entries)
        if any(shared_entry_key_matches(entry, path) for path in changed)
    ]
    return entry_coverage_gaps(entries, touched, targets)


def missing_shared_entry_tests(
    changed_files: Iterable[str],
    verify_command: str,
    registry: Mapping[str, Sequence[str]] | None = None,
) -> list[dict[str, str]]:
    """返回「改了共享入口但 verify_command 未覆盖其登记测试」的缺口清单。

    Args:
        changed_files: 本次任务分支实际改动的文件（仓库相对路径，``/`` 或 ``\\`` 皆可）。
        verify_command: 任务定义里的验证命令。
        registry: 登记表覆盖项（默认 :data:`SHARED_ENTRY_TESTS`）；测试可注入以做负控制。

    Returns:
        缺口列表 ``[{"shared_entry": ..., "required_test": ...}, ...]``；空列表 = 通过。
    """
    entries = SHARED_ENTRY_TESTS if registry is None else registry
    return shared_entry_coverage_gaps(entries, changed_files, verify_command)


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
    files = GLOBAL_SHARED_FILES if registry is None else registry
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
    files = GLOBAL_SHARED_FILES if registry is None else registry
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
