"""doctor 残留检测的 hook/处置叶域（自 residue.py 拆出）。"""
from __future__ import annotations
from pathlib import Path
from typing import Any, Callable, Mapping, cast
from orchd.names import HOOK_DEGRADED_FILE, HOOK_LOCK_FILE, LAYOUT_FILE
from orchd.constants import (
    ORCHD_BAKED_PY_ENV,
    ORCHD_BAKED_SRC_ENV,
    ORCHD_HOME_ENV,
    ORCHD_LINE_TASK_PREFIX_ENV,
)
from orchd.contracts.events import EVENT_FORCE_STATUS, EVENT_RETRACT, STATUS_CLAIMED
from orchd.doctor.runtime import (
    _DETECTION_UNAVAILABLE_RESIDUE,
    _RUNTIME_STATE_FILES,
    _UNREADABLE_ACTION,
    _probe_is_file,
    _resolve_runtime_dir,
    _run_git,
    _unavailable_residue,
    _unreadable_residue,
)

def _wrap(name):
    def call(*a, **k):
        from orchd.doctor import residue as _m
        return getattr(_m, name)(*a, **k)
    return call

_protected_store_roots = _wrap("_protected_store_roots")

_AUTO_CLEAN_TYPES = frozenset({
    "orphan_session_lock",
    "zombie_session",
    "residual_dir",
    "stale_worktree_registry",
    "stray_ledger",
    # task-cont-autoclean-detectors 五类扩展（均可回滚处置，详见各检测器 docstring）
    "stale_verify_tmp",
    "stale_pid_tmp",
    "merged_review_dir",
    "stale_runtime_log",
    "build_cache",
})

_LEGACY_MOVE_TYPES = frozenset({"legacy_flat_residue"})

_MANUAL_ACTIONS = frozenset({
    "ghost_task_manual", "residual_dir_manual",
    # 草案目录内非普通文件条目（目录 / 断链 symlink）：保守取向，任何目录形态都不
    # 自动搬整树（task-proposals-dir-entry-disposition）。
    "proposals_dir_manual",
    # INV-4a：检测不可用项（无自动通道、只能人工核对；且必须在 fix 分派前被截住，
    # 否则会落入默认删除分支）
    _DETECTION_UNAVAILABLE_RESIDUE,
    # 不可 stat / 不可判定项（task-doctor-master-dir-contract 层 2）：不可判定
    # 的目录项/路径绝不能被自动搬走或删除——登记人工档是硬约束，不是策略选择。
    _UNREADABLE_ACTION,
    # 强制层 hook 自检项（task-enforcement-degrade-audit-trail）：只告警，
    # --fix 与 auto_clean 恒跳过（删 hook 等于自毁强制层）。
    "hook_manual",
    # 孤儿模块快照（debug-pack C2）：已移出 master 的 mod-*/spec.json；清理走
    # re-init 对账（C3）与人工确认，--fix 不自动删（防误删在用快照）。
    "orphan_module_manual",
    # 超 N 份 doctor 备份桶（task-cont-autoclean-detectors）：报告面——真删由
    # auto_clean 收尾的 _prune_stale_backups 统一执行，读路径与 --fix 都不动作。
    "prune_backup_manual",
    # rescue ref 只读报告（task-cont-autoclean-criteria，设计 §6.2）：L2 脏数据
    # 救援的唯一副本不入库不推送，误删不可恢复——先报告暂不自动删，人工确认
    # 后处置（未登记 action 会落 --fix 默认删除分支，登记是硬安全约束）。
    "rescue_ref_manual",
    # worktree 回收降级保全目录（task-worktree-recycle-handle AC3）：L2 ignored
    # 文件 / L3 隔离 / L4 bundle+patch 的唯一数据副本，--fix 与 auto_clean 恒跳过。
    "preserved_worktree_manual",
    # 回收失败登记的自助待办（task-failure-observability D10-1）：失败同一次调用
    # 落表的 red item（errno/winerror/blockers/holder），只能人工处置。
    "worktree_residual_manual",
})

EXECUTABLE_ACTIONS = frozenset({
    "delete",                     # 通用文件删除（auto_clean 与 --fix 的收尾分支）
    "delete_dir",                 # 残留目录 → 备份区（DR-3 可回滚）
    "move_to_backup",             # 整文件搬移 → 备份区/回收桶
    "git_worktree_prune",         # 全局 worktree prune（DR-13）
    "git_rm_cached_then_delete",  # 先 untrack 再删（DR-11）
    "archive_proposal",           # 提案草稿归档（只搬不删）
    "retract_ghost",              # 幽灵任务账本修复（--fix 专用受管通道）
})

def _detect_hook_enforcement_gaps(project_root: Path) -> list[dict[str, Any]]:
    """强制层 hook 安装与烘焙新鲜度自检（task-enforcement-degrade-audit-trail）。

    只告警、不处置：``action`` 取 ``hook_manual``（∈ ``_MANUAL_ACTIONS``），
    --fix 与 auto_clean 恒跳过——删 hook 等于自毁强制层。

    零误报门控：仅当 pre-commit 存在本引擎归属标记（claim 活跃仓）时才检查；
    裸 git 仓 / CI 新克隆（无 hook 安装）直接返回空——未启用引擎 hook 的仓库
    里「强制层不存在」不是异常。

    两项检查（均为可观测留痕，不改变放行语义）：
    - hook_installed：pre-commit 在位但 reference-transaction hook 缺失或无
      引擎归属标记 → 引用事务无强制层，有推送权的 git 直写不受限；
    - hook_baked_fresh：已安装但烘焙值死亡（解释器/源码根已不存在）而当前
      可定位引擎，或项目已多线但缺 ORCHD_LINE_TASK_PREFIX → 重装恢复。
      刻意不比较「烘焙值与当前重算值是否逐字相等」：hooks 目录多 worktree
      共享，逐字比对会在任务 worktree 里恒报（烘焙指向主工作树），属噪声；
      只判「死亡」与「缺失」两类真失效。
    """
    try:
        from orchd.gitops import hook as hook_mod

        root = Path(project_root)
        pre_commit = hook_mod._get_hook_path(root)
        if not (pre_commit.is_file() and hook_mod._is_orchd_hook(pre_commit)):
            return []
        ref_path = hook_mod._get_ref_tx_hook_path(root)
        try:
            head = ref_path.read_text(
                encoding="utf-8", errors="replace").splitlines()
        except OSError:
            head = []
        scan = "\n".join(head[:hook_mod._HOOK_MARKER_SCAN_LINES])
        try:
            head_pc = pre_commit.read_text(
                encoding="utf-8", errors="replace").splitlines()
        except OSError:
            head_pc = []
        if hook_mod._REF_TX_HOOK_MARKER not in scan:
            return [{
                "path": str(ref_path),
                "type": "hook_not_installed",
                "reason": ("强制层 reference-transaction hook 缺失或无引擎归属标记"
                           "（pre-commit 引擎 hook 在位）：引用事务无强制层，"
                           "有推送权的 git 直写不受限；重装 hook 恢复"),
                "action": "hook_manual",
            }]

        def _unquote(value: str) -> str:
            value = value.strip()
            if len(value) >= 2 and value.startswith("'") and value.endswith("'"):
                return value[1:-1].replace("'\\''", "'")
            return value.strip("'\"")

        baked: dict[str, str] = {}
        for line in head:
            if line.startswith(f"{ORCHD_BAKED_PY_ENV}="):
                baked["py"] = _unquote(line.split("=", 1)[1])
            elif line.startswith(f"{ORCHD_BAKED_SRC_ENV}="):
                baked["src"] = _unquote(line.split("=", 1)[1])
        causes: list[str] = []
        exp_py, exp_src = hook_mod._baked_hook_endpoints(root)
        if "py" not in baked and exp_py is not None and exp_src is not None:
            causes.append("安装期未烘焙解释器与引擎路径，而当前可定位（重装恢复快道）")
        else:
            if baked.get("py") and not Path(baked["py"]).is_file():
                causes.append(f"烘焙解释器已不存在：{baked['py']}")
            src = baked.get("src")
            if src and not (Path(src) / "orchd" / "gitops" / "ref_tx_hook.py").is_file():
                causes.append(f"烘焙引擎源码根已失效：{src}")
        exp_line, _exp_trunk = hook_mod._line_ref_tx_env(root)
        if exp_line and ORCHD_LINE_TASK_PREFIX_ENV not in "\n".join(head):
            causes.append("项目已启用多线但 hook 未烘焙线命名空间前缀（回退单线口径）")
        # task-precommit-hook-bake-guard：**pre-commit** 也纳入烘焙新鲜度判据面——
        # 此前只判 ref-tx，pre-commit 的烘焙引擎路径死亡不报警（本卡根因的 doctor 盲区）。
        # 判据按「candidate 链语义」：hook 文本内 ${_ORCHD_SRC:-<baked>} 的兜底值，
        # 或当前仓候选（<root>/.orchd 与仓库根 <root> 两处）任一含 orchd 包即视为可救；
        # 两者皆无才报 stale。镜像 shell 侧候选链第三支 $_ROOT，避免根布局自托管误报。
        import re as _re

        _pc_head = "\n".join(head_pc)
        _m = _re.search(r"\$\{_ORCHD_SRC:-([^}]*)\}", _pc_head)
        if _m:
            _baked_pc = _m.group(1).strip().strip('"').strip("'")
            # 口径（task-hook-degrade-hint-truth ③）：doctor 判「可否救援」取更强证据——
            # 用 `orchd/__init__.py`（文件存在）严格判；与 py 候选链（templates.py 用
            # `orchd/` 目录宽松判）有意不同；两候选都无才报 stale。
            _cur_ok = ((root / ".orchd" / "orchd" / "__init__.py").is_file()
                       or (root / "orchd" / "__init__.py").is_file())
            _baked_ok = bool(_baked_pc) and (
                Path(_baked_pc) / "orchd" / "__init__.py").is_file()
            if _baked_pc and not _cur_ok and not _baked_ok:
                causes.append(f"pre-commit 烘焙引擎路径已失效且当前仓无引擎：{_baked_pc}")

        if not causes:
            return []
        return [{
            "path": str(ref_path),
            "type": "hook_baked_stale",
            "reason": "强制层 hook 烘焙陈旧：" + "；".join(causes),
            "action": "hook_manual",
        }]
    except Exception:
        return []

def _detect_stray_ledgers(project_root: Path) -> list[dict[str, Any]]:
    """空壳/野账本（P2 自愈）：容器根、主工作树根、task worktree 根、孤儿 runtime
    副本与 flat 遗留；canonical 账本根不计（活账本）。auto_clean 移入回收桶，只搬不删。"""
    from orchd.ledger import resolve_store_dir
    from orchd.names import (LEDGER_ARCHIVE_FILE, LEDGER_FILE, LEDGER_SQLITE_FILE,
                             RUNTIME_DIR)
    from orchd.storage import SQLITE_DB_SIDECAR_SUFFIXES
    from orchd.worktree import detect_layout

    def _files(directory: Path) -> list[Path]:
        # sqlite 伴生（-wal/-shm/-journal）与主库同属一份账本：受保护目录整目录
        # 跳过时自然不漏，非受保护目录则须一并进入候选，否则搬走主库后残留伴生。
        names = list((LEDGER_FILE, LEDGER_ARCHIVE_FILE, LEDGER_SQLITE_FILE))
        names += [f"{LEDGER_SQLITE_FILE}{suffix}"
                  for suffix in SQLITE_DB_SIDECAR_SUFFIXES]
        return [p for p in (directory / n for n in names) if p.is_file()]

    def _item(path: Path, reason: str) -> dict[str, Any]:
        return {"path": str(path), "type": "stray_ledger",
                "action": "move_to_backup",
                "reason": f"{reason}；auto_clean 移入 .recycle-journal 回收桶"}

    residues: list[dict[str, Any]] = []
    orchd_dir = (Path(project_root) / ".orchd").resolve()
    try:
        layout = detect_layout(Path(project_root))
        canonical = resolve_store_dir(orchd_dir).resolve()
    except Exception as exc:  # INV-4a：布局/账本根解析不可用
        return [_unavailable_residue("stray_ledgers", exc, orchd_dir)]
    # task-stray-ledger-runtime-root-guard：从 **容器根** 起跑巡检时 orchd_dir 指向
    # 不存在的 <container>/.orchd，resolve_store_dir 会按 flat 回退成 <container>/.orchd，
    # 于是真正的活账本 <container>/.orchd-runtime/<LEDGER_SQLITE_FILE> 被当成「孤儿 runtime
    # 副本」整文件搬走（2026-11-13 实测：5.4MB 账本 + 10.7MB 归档被移入回收桶，
    # 引擎随即读到空账本）。故把「主工作树布局标记推导出的账本根」一并纳入保护：
    # 不论从主工作树还是容器根起跑，活账本都不进 stray 候选。
    protected_store_roots = _protected_store_roots(Path(project_root), canonical)
    if canonical != orchd_dir and orchd_dir not in protected_store_roots:
        residues.extend(
            _item(p, "flat 遗留野账本（账本根已重定向）")
            for p in _files(orchd_dir) if p.name != LEDGER_FILE)
    roots = [Path(project_root).resolve()]
    if layout.get("layout") == "container":
        main_wt = Path(layout["main_worktree"]).resolve()
        roots += [main_wt, main_wt.parent]
        try:
            roots += [p for p in sorted(main_wt.parent.iterdir())
                      if p.is_dir() and p.name.startswith("task-")]
        except OSError:
            pass
    for root in dict.fromkeys(roots):
        dirs = [root]
        if ((root / RUNTIME_DIR).is_dir()
                and (root / RUNTIME_DIR).resolve() not in protected_store_roots):
            dirs.append(root / RUNTIME_DIR)
        for directory in dirs:
            if directory.resolve() in protected_store_roots:
                continue
            residues.extend(
                _item(p, "不在 canonical 账本根的野账本")
                for p in _files(directory))
    return residues

def _ghost_retract_target(events: list[dict[str, Any]]) -> str | None:
    """为幽灵任务挑选可撤回的**最早**事件 id（撤回后其依赖记录一并失效）。

    DR-6 修正（2026-09-15）：旧实现优先返回首个 ``CLAIMED``——若该 CLAIMED 已被
    撤回（撤回后重领场景：``CLAIMED#1 → … → RETRACT(CLAIMED#1) → CLAIMED#2 …``），
    再撤一次已撤回事件只会**追加重复 RETRACT**（账本膨胀），且新链上的事件仍在
    replay 派生结果中 → 幽灵不收敛，每次 ``--fix`` 都再写一轮。

    现判据：
    - 跳过 ``RETRACT`` 事件本身与已被 RETRACT 撤回的事件（``target_event_id`` 集合）；
    - 跳过 ``FORCE_STATUS``（引擎防篡改，retract 恒拒 E007）；
    - 返回**剩余事件中最早的一条**，保证依赖失效后该 ``task_id`` 从 replay 消失。

    事件全为 RETRACT / FORCE_STATUS 时返回 None，调用方降级为需人工处置。
    """
    already_retracted = {
        ev.get("target_event_id")
        for ev in events if ev.get("type") == EVENT_RETRACT
    }
    for ev in events:
        if ev.get("type") in (EVENT_RETRACT, EVENT_FORCE_STATUS):
            continue
        if ev.get("event_id") in already_retracted:
            continue
        return ev.get("event_id")
    return None

def _detect_preserved_worktrees(project_root: Path) -> list[dict[str, Any]]:
    """worktree 回收降级保全目录（L2 ignored 备份 / L3 隔离 / L4 bundle+patch）。

    这些目录是数据保全的唯一副本（手动备份 / 救援提交之外的 ignored 用户文件），
    ``--fix`` 与 ``auto_clean`` 一律不删除；只作为人工处置项列入 doctor 展示，
    让「降级保全后没人知道」的静默残留可被巡检看见。
    """
    base = Path(project_root) / ".orchd" / ".doctor-backup" / "worktrees"
    residues: list[dict[str, Any]] = []
    try:
        if not base.is_dir():
            return residues
        entries = sorted(base.iterdir())
    except OSError:
        return residues
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        residues.append({
            "path": str(entry),
            "type": "preserved_worktree",
            "action": "preserved_worktree_manual",
            "reason": (
                "worktree 回收降级保全目录（L2 ignored 文件 / L3 隔离 / "
                "L4 bundle+patch 产物）：确认不再需要后人工删除，"
                "doctor --fix 不会动它"
            ),
        })
    return residues

def _residue_disposition(rtype: str | None, action: str | None = None) -> str:
    """残留项处置档：``auto_clean`` / ``legacy_move`` / ``manual``。

    判据与自动清理通道同源（``_AUTO_CLEAN_TYPES`` / ``_LEGACY_MOVE_TYPES``）：
    - ``auto_clean``  ：读路径（status / watchdog）的 ``auto_clean`` 会直接处置；
    - ``legacy_move`` ：移入 ``.doctor-backup/legacy/<ts>/`` 滚动备份区；
    - ``manual``      ：无自动通道、仅报告（ghost_task / git_tracked_lock /
      intake_lock，以及 ``action`` 命中 ``_MANUAL_ACTIONS`` 的项）。

    ``action`` 命中 ``_MANUAL_ACTIONS`` 时**恒 manual**，即使其 ``type`` 属 auto_clean
    档——例如含真实内容的残留目录（``residual_dir`` + ``residual_dir_manual``）：检测
    得到、但自动通道明确拒绝处置，若按 type 归入 auto_clean 会被卫生门禁豁免而永久
    静默滞留（「检测说可清、清理器不做」）。故此处以 action 覆盖 type 分级。

    卫生门禁（``scripts/verify_project_hygiene.py``）只对 ``manual`` 档失败，
    避免「检测器报清理器即将删除之物」的抖动（residue-report-autoclean-alignment）。

    ``detection_unavailable``（INV-4a）未登记进 type 分级集合，落默认 ``manual`` 档
    ——「没能判定」不能被当成可自动清理，也不能被卫生门禁豁免。
    """
    if action in _MANUAL_ACTIONS:
        return "manual"
    if rtype in _AUTO_CLEAN_TYPES:
        return "auto_clean"
    if rtype in _LEGACY_MOVE_TYPES:
        return "legacy_move"
    return "manual"

def is_auto_executable(item: Mapping[str, Any]) -> tuple[bool, str]:
    """自动通道处置资格**单一判据**（task-doctor-residue-safety AC3）。

    ``auto_clean``（:func:`orchd.doctor.fix.autoclean._auto_clean_item`）与
    ``doctor --fix``（:func:`orchd.doctor.fix.fixrun._doctor_fix_impl`）共用本
    谓词，不再各自维护 type/action 白名单；返回 ``(True, "")`` = 可执行，
    ``(False, 原因)`` = 拒绝（原因首词即结构化类别，供调用方归档）：

    - ``manual_notice``：action ∈ :data:`_MANUAL_ACTIONS`（恒人工，DR-3——含
      ``residual_dir_manual`` / ``preserved_worktree_manual`` 等全部人工档动作，
      两通道同拒，AC1）；
    - ``unknown_action``：action 不在 :data:`EXECUTABLE_ACTIONS` —— fail-closed，
      未知形态绝不定向到删除/搬移分支（AC2，默认删除分支对其不可达）。

    type 处置档（:func:`_residue_disposition`）**不参与**可执行判定：它是报告面
    分级（manual 档 = 卫生门禁可见），不是执行禁令——既有受管通道
    （``retract_ghost`` 修幽灵账本、``git_rm_cached_then_delete`` 删被追踪锁）
    的 type 都是 manual 档但 --fix 必须照常执行（AC6 零回归）。auto 通道的 type
    分级闸门在 ``_auto_clean_impl`` 的 ``rtype in _AUTO_CLEAN_TYPES`` 分支，与此
    正交。
    """
    action = item.get("action", "delete")
    if action in _MANUAL_ACTIONS:
        return False, (f"manual_notice: action={action} 恒人工处置"
                       "（_MANUAL_ACTIONS，DR-3 自动通道拒绝执行）")
    if action not in EXECUTABLE_ACTIONS:
        return False, (f"unknown_action: {action!r} 不在自动通道显式分支名单"
                       "（fail-closed：默认删除分支对未知 action 不可达）")
    return True, ""

def _detect_hook_guard_gaps(project_root: Path) -> list[dict[str, Any]]:
    """活跃认领期的 hook 守卫缺口（task-debug-doctor-hook-check）。

    与 :func:`_detect_hook_enforcement_gaps` 的分工：那条以「pre-commit 在位」为门控，
    判强制层缺失/烘焙陈旧；本检测器把门控改为**账本是否存在活跃认领**——因为
    「pre-commit 被卸载」恰恰是本类事故的形态，旧门控在这种情况下静默 ``return []``，
    把最该报的状态判成无问题（2026-10-30 实测：并行会话 merge 完成即删共享 hook，
    窗口期 L3 越界校验 fail-open，而 doctor 全程无感）。

    三态（只告警，``action=hook_manual`` 恒手动；--fix / auto_clean 不得删 hook）：
    - **实现者 claimed** + pre-commit 缺失 → ``hook_missing_while_active``；
    - **实现者 claimed** + 在位但内容自检失败 / 无引擎归属标记 / POSIX 下无执行位
      → ``hook_invalid_while_active``；
    - **实现者 claimed** + hook 运行时不可用（无 sh / sh -c 探测失败）或存在
      degraded 认领记录 → ``hook_runtime_unavailable``（不报「缺失」）；
    - **reviewer-only in_review**（实现者已 done）→ 不产项：该阶段不再有实现期提交；
    - 无实现者认领 → 不产项（空池常态）；
    - git 答不出 hooks 目录（权限拒绝 / 超时 / 非仓库）→ 不判「缺失」（那是真相为
      **未配置**时的结论），改以 ``detection_unavailable`` 留痕，人工核对。
    Args:
        project_root: 仓库根（``.orchd`` 所在层）。
    Returns:
        残留项列表（0 或 1 项）；任何异常按 ``_run_detector`` 口径留痕，不在此吞掉。
    """
    import os as _os
    from orchd.gitops import hook as hook_mod
    from orchd.gitops.hook import paths as hook_paths
    # 经已登记的 ``gitops.hook`` 边取 install 域（子模块属性），避免新增依赖边。
    hook_install = hook_mod.install
    HOOK_RUNTIME_UNAVAILABLE = hook_install.HOOK_RUNTIME_UNAVAILABLE
    root = Path(project_root)
    # ``ORCHD_HOME`` 在 ``resolve_store_dir`` 里**无条件短路**（ledger/paths.py），优先于
    # 任何布局推导：此时读到的可能是别仓的账本，用它判本仓 hook 会假红（别仓有活跃认领
    # → 本仓报「缺失」），而 canonical 对齐管不到这条短路。显式不适用，优于误报。
    if _os.environ.get(ORCHD_HOME_ENV):
        return []
    try:
        from orchd.gitops.hook.active_gate import active_claim_tasks
        from orchd.worktree import resolve_canonical_project_root
        # 归位 canonical 主工作树：container 布局下账本真源在容器级 runtime 根，
        # 从任务 worktree 或容器根调用时 `<root>/.orchd` 里没有账本 → 直接判「无活跃」
        # 会恒漏报（正是本卡要消除的盲区）。范式同同文件 `_ghost_detection_store`。
        # 判定谓词单一来源 = active_gate.active_claim_tasks（含只读探测）。
        canonical = resolve_canonical_project_root(root)
        available, active, _error = active_claim_tasks(canonical / ".orchd")
    except Exception:
        return []
    if not available or not active:
        return []
    # AC3：只对**实现者 claimed** 报缺失——reviewer-only in_review 阶段实现者已 done，
    # 不再有实现期提交，报 missing 属误报（旧实现把 in_review+review_claimed 当活跃）。
    implementers = [t for t in active if t.get("status") == STATUS_CLAIMED]
    if not implementers:
        return []
    active_ids = [str(t.get("task_id", "")) for t in implementers]
    # hook 路径按 canonical 主工作树解析：container 下 core.hooksPath 是绝对路径、
    # 各工作树同指一处；从容器根（非 git）调用时按 root 会回退 `<容器>/.git/hooks`
    # 而恒报缺失（假红）。
    hooks_dir, fail = hook_paths._resolve_hooks_dir_checked(canonical, "doctor_hook_guard")
    if fail is not None:
        if not (canonical / ".git").exists():
            # nogit 单目录模式（task-nogit-single-dir-pivot）：无 git hook 强制层可言。
            return []
        # 「检测不可用」而非「hook 缺失」：探测失败时按 .git/hooks 猜，两种真假都可能
        # 误判——AC③ 要求 hook_missing_while_active 只在真相为未配置时触发。
        return [_unavailable_residue("hook_guard_gaps",
                                     RuntimeError(fail.get("error") or "git 探测失败"),
                                     canonical)]
    pre_commit = Path(cast(Path, hooks_dir)) / hook_mod._HOOK_FILENAME
    listed = "、".join(active_ids)
    # 运行时不可用与「缺失」分道（AC3）：hook 由 sh 执行，运行时不可用时即便文件在位
    # git 也会静默跳过（fail-open）——此时报 hook_runtime_unavailable 而非 missing。
    degraded = hook_install.read_hook_runtime_degraded(canonical)
    if degraded is not None and str(degraded.get("task_id") or "") in active_ids:
        return [{
            "path": str(pre_commit),
            "type": HOOK_RUNTIME_UNAVAILABLE,
            "reason": (
                f"账本仍有实现者认领（{listed}），且存在 degraded 认领记录"
                f"（task={degraded.get('task_id')}，recorded_at="
                f"{degraded.get('recorded_at')}）：hook 运行时不可用"
                f"（{degraded.get('error') or 'sh 不可用'}）——L3 越界校验（E020）"
                "当前 fail-open；修复 sh 后重新 claim 重烘焙"
            ),
            "action": "hook_manual",
        }]
    runtime = hook_install.probe_hook_runtime()
    if not runtime.get("ok"):
        return [{
            "path": str(pre_commit),
            "type": HOOK_RUNTIME_UNAVAILABLE,
            "reason": (
                f"账本仍有实现者认领（{listed}），但 hook 运行时不可用"
                f"（{runtime.get('error') or 'sh 不可用'}）：git 会静默跳过 pre-commit，"
                "L3 越界校验（E020）等于 fail-open；安装 sh 或设置 ORCHD_HOOK_SHELL "
                "后重新 claim 重烘焙"
            ),
            "action": "hook_manual",
        }]
    if not pre_commit.is_file():
        return [{
            "path": str(pre_commit),
            "type": "hook_missing_while_active",
            "reason": (
                f"账本仍有活跃认领（{listed}），但共享 pre-commit hook 不存在："
                "活跃期提交的越界校验（E020）等于 fail-open；重新 claim 任意任务即重烘焙"
            ),
            "action": "hook_manual",
        }]
    try:
        content = pre_commit.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [{
            "path": str(pre_commit),
            "type": "hook_invalid_while_active",
            "reason": (f"账本仍有活跃认领（{listed}），但 pre-commit 不可读：{exc}"),
            "action": "hook_manual",
        }]
    problems: list[str] = []
    check = hook_mod._validate_hook_content(content)
    if not check.get("ok"):
        problems.append(
            f"形态自检未通过（{check.get('reason') or 'invalid'}）：{check.get('error', '')}")
    # 注：归属标记 / shebang / NUL / CR 已由 _validate_hook_content 统一判定
    # （missing_marker / missing_shebang / nul_byte / cr_present），此处不得再写一份
    # ——重复判据会让「删掉其一仍全绿」的假守卫（变异自证 M4 实测）。宿主 hook 顶替
    # 的识别因此也走同一判据（missing_marker），不在本检测器另立分支。
    if _os.name == "posix" and not _os.access(pre_commit, _os.X_OK):
        problems.append("无执行位（git 会静默跳过该 hook，等于未启用）")
    if not problems:
        return []
    return [{
        "path": str(pre_commit),
        "type": "hook_invalid_while_active",
        "reason": (f"账本仍有活跃认领（{listed}），但 pre-commit hook 不可用："
                   + "；".join(problems) + "；重装 hook 恢复"),
        "action": "hook_manual",
    }]
