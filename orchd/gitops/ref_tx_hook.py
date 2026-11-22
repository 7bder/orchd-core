"""orchd/gitops/ref_tx_hook.py — git ``reference-transaction`` hook：红线 #1/#2 **强制层**。

**分层定位（承 D1a）**：

- **便捷层** = ``orchd git <args>`` 代理（``orchd/gitops/proxy.py``）：agent 走它得到
  结构化放行/拒绝与替代通道提示；
- **强制层** = 本 hook（本模块）：即使 agent **绕过代理**直接敲 ``git``，只要发生
  ref 事务（建分支 / 删分支 / 改引用 / 打 tag / 移动 main），git 会调用本 hook，
  在 **prepared 阶段**（引用尚未落盘）拒绝事务 ⇒ 红线 #1/#2 由"靠人记得"变为
  "由 git 强制"。

**分层语义一致**：两层的**允许集合**同源（任务分支提交是唯一豁免），实现方式不同
（代理=命令级白名单，hook=引用事务级白名单）。

**hook 协议**（git 官方）：``reference-transaction <prepared|committed|aborted>``，
stdin 每行 ``<old-value> <new-value> <ref-name>``。非零退出仅对 **prepared** 生效
（committed / aborted 一律放行，避免中断已开始的提交）。

**判定表**（fail-closed 于受管命名空间，fail-open 于未知命名空间以避免打断引擎流程）：

+----------------------------------+-------------------------------------------+
| ref                              | 处置                                       |
+==================================+===========================================+
| ``refs/heads/task/**``           | 放行（任务分支是唯一豁免；删除亦放行——引擎   |
|                                  | merge 后自动清理）                          |
| ``refs/heads/orchd/**``          | 放行（引擎账本同步 ref，rules/git.md 既定）  |
| ``refs/remotes/**``              | 放行（fetch 更新远端跟踪引用，非写操作）      |
| ``refs/heads/<默认分支>``         | **仅放行快进/后代更新**（引擎 merge、intake  |
|                                  | 提交）；非快进（reset --hard / 强制移动 /    |
|                                  | rebase 改写）⇒ 拒绝（红线 #②破坏性）        |
| 其它 ``refs/heads/**``            | 拒绝（红线 #④：分支由引擎管理，用 orchd claim）|
| ``refs/tags/**`` / ``refs/stash`` | 拒绝（红线 #①：手动 tag / stash）           |
| 其它                              | 放行并记录（避免打断 fetch / 引擎内部引用）   |
+----------------------------------+-------------------------------------------+

**逃生口**：``ORCHD_ALLOW_REF_TX=1``（人工修复 / 仓库迁移；与
``ORCHD_ALLOW_CONTAINER_ROOT`` 同类，需显式设置，不留后门）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Callable

# **本模块禁止 import orchd.***：hook 以 ``spec_from_file_location`` 按文件路径独立加载
# （生成脚本里 ``python -c`` 只把源码根放在 argv，不进 sys.path），任何包内 import 都会
# 让强制层在宿主侧加载失败、静默失去拦截力。故环境变量名在此就地声明，由
# tests/test_gitops.py::TestEnvVarVocabulary 与 ``orchd.constants`` 双向对拍防漂移。
_LINE_TRUNK_ENV = "ORCHD_LINE_TRUNK"
_LINE_TASK_PREFIX_ENV = "ORCHD_LINE_TASK_PREFIX"
_ALLOW_REF_TX_ENV = "ORCHD_ALLOW_REF_TX"

# 引用命名空间
TASK_PREFIX = "refs/heads/task/"
ENGINE_REF_PREFIX = "refs/heads/orchd/"
REMOTE_PREFIX = "refs/remotes/"
HEADS_PREFIX = "refs/heads/"
TAG_PREFIX = "refs/tags/"
STASH_REF = "refs/stash"
# git 伪引用（不是 refs/ 命名空间下的真实引用）：merge/cherry-pick/rebase 的
# 状态指针，以及 ORIG_HEAD/FETCH_HEAD。它们由 git 内部写入，不构成红线操作。
PSEUDO_REFS = frozenset({
    "AUTO_MERGE", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
    "REBASE_HEAD", "ORIG_HEAD", "FETCH_HEAD",
})

_ZERO = "0" * 40

# 允许集合（与代理层同源的"唯一豁免"）
_ALLOW_TASK = "task_branch"
_ALLOW_ENGINE = "engine_ref"
_ALLOW_REMOTE = "remote_tracking"
_ALLOW_FF_DEFAULT = "default_branch_fast_forward"
_ALLOW_PSEUDO = "pseudo_ref"
_ALLOW_UNCLASSIFIED = "unclassified_allow"

# 拒绝集合
_REFUSE_NON_FF = "non_fast_forward_default"
_REFUSE_FOREIGN_BRANCH = "foreign_branch"
_REFUSE_TAG = "tag_write"
_REFUSE_STASH = "stash_write"

_REFUSAL_HINTS = {
    _REFUSE_NON_FF: (
        "默认分支只接受快进/后代更新（引擎 merge、intake 提交）；"
        "reset --hard / 强制移动 / rebase 改写属红线 #2 破坏性操作。"
        "如需丢弃进度请用 orchd retract / force-status 并重新 claim"
    ),
    _REFUSE_FOREIGN_BRANCH: (
        "分支由引擎管理（红线 #④）：请用 orchd claim 获取 task/<id> 分支，"
        "不要手动创建/移动非任务分支"
    ),
    _REFUSE_TAG: "手动打 tag 属红线 #①：发版 tag 由项目管理员执行（见 rules/git.md）",
    _REFUSE_STASH: "git stash 属红线 #①：请用任务分支提交保留细粒度进度",
}

# 阈值：默认分支名的兜底（拿不到 git 配置时）
_FALLBACK_DEFAULT_BRANCH = "main"


def parse_updates(text: str) -> list[dict[str, str]]:
    """解析 hook stdin：每行 ``<old> <new> <ref>``（空行 / 畸形行跳过）。"""
    updates: list[dict[str, str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(maxsplit=2)
        if len(parts) != 3:
            continue
        old, new, ref = parts
        updates.append({"old": old, "new": new, "ref": ref})
    return updates


def _is_delete(update: dict[str, str]) -> bool:
    return update["new"] == _ZERO


def _is_create(update: dict[str, str]) -> bool:
    return update["old"] == _ZERO


def classify_update(
    update: dict[str, str],
    *,
    default_branch: str,
    task_prefix: str = TASK_PREFIX,
    is_ancestor: Callable[[str, str], bool] | None = None,
) -> dict[str, Any]:
    """单条引用更新的分类（纯函数；``is_ancestor`` 由调用方注入以隔离 git 依赖）。

    Returns:
        ``{"ref", "action": "allow"|"refuse", "rule", "reason"?, "hint"?, "degraded"?}``。
        ``degraded`` 只在 fail-open 类放行上出现（未纳入受管命名空间的 allow、
        快进探针不可用时的 allow），供 :func:`evaluate` 聚合成顶层留痕；
        放行语义不变。
    """
    ref = update["ref"]
    base: dict[str, Any] = {"ref": ref}

    if ref.startswith(task_prefix):
        return {**base, "action": "allow", "rule": _ALLOW_TASK}
    if ref.startswith(ENGINE_REF_PREFIX):
        return {**base, "action": "allow", "rule": _ALLOW_ENGINE}
    if ref.startswith(REMOTE_PREFIX):
        return {**base, "action": "allow", "rule": _ALLOW_REMOTE}
    if ref in PSEUDO_REFS:
        # task-feedback-ref-tx-auto-merge：伪引用是 git 内部状态（AUTO_MERGE 等），
        # 显式放行且不打 degraded；未知命名空间仍走兜底 fail-open + 留痕。
        return {**base, "action": "allow", "rule": _ALLOW_PSEUDO,
                "reason": "git 伪引用（索引/merge 状态指针，非受管命名空间）"}
    if ref == STASH_REF:
        return {
            **base, "action": "refuse", "rule": _REFUSE_STASH,
            "reason": "refs/stash 更新（git stash）", "hint": _REFUSAL_HINTS[_REFUSE_STASH],
        }
    if ref.startswith(TAG_PREFIX):
        return {
            **base, "action": "refuse", "rule": _REFUSE_TAG,
            "reason": "tag 引用更新（git tag / push --tags）",
            "hint": _REFUSAL_HINTS[_REFUSE_TAG],
        }
    if ref == f"{HEADS_PREFIX}{default_branch}":
        # 创建（old=0）放行：仓库初始化 / 首次提交；非快进更新拒绝（红线 #②）
        if _is_create(update) or is_ancestor is None:
            verdict = {
                **base, "action": "allow", "rule": _ALLOW_FF_DEFAULT,
                "reason": "默认分支创建" if _is_create(update) else "快进判定不可用（放行）",
            }
            if not _is_create(update):
                verdict["degraded"] = [{
                    "guard": "ref_tx_ancestor_probe_unavailable",
                    "status": "allowed_by_default",
                    "reason": "快进探针不可用（未注入），默认分支更新放行未做快进校验",
                }]
            return verdict
        if is_ancestor(update["old"], update["new"]):
            return {**base, "action": "allow", "rule": _ALLOW_FF_DEFAULT,
                    "reason": "快进/后代更新"}
        if _is_delete(update):
            return {
                **base, "action": "refuse", "rule": _REFUSE_FOREIGN_BRANCH,
                "reason": "删除默认分支引用",
                "hint": _REFUSAL_HINTS[_REFUSE_FOREIGN_BRANCH],
            }
        return {
            **base, "action": "refuse", "rule": _REFUSE_NON_FF,
            "reason": f"默认分支非快进更新 {update['old'][:7]} → {update['new'][:7]}",
            "hint": _REFUSAL_HINTS[_REFUSE_NON_FF],
        }
    if ref.startswith(HEADS_PREFIX):
        return {
            **base, "action": "refuse", "rule": _REFUSE_FOREIGN_BRANCH,
            "reason": (
                f"非任务分支引用操作（{'删除' if _is_delete(update) else '创建/更新'} "
                f"{ref[len(HEADS_PREFIX):]}）"
            ),
            "hint": _REFUSAL_HINTS[_REFUSE_FOREIGN_BRANCH],
        }
    return {**base, "action": "allow", "rule": _ALLOW_UNCLASSIFIED,
            "reason": "未纳入受管命名空间（放行以免打断 fetch / 引擎内部引用）",
            "degraded": [{
                "guard": "ref_tx_unclassified_namespace",
                "status": "allowed_by_default",
                "reason": f"未纳入受管命名空间的引用更新按默认放行：{ref}",
            }]}


def evaluate(
    updates: list[dict[str, str]],
    *,
    state: str,
    default_branch: str = _FALLBACK_DEFAULT_BRANCH,
    task_prefix: str = TASK_PREFIX,
    is_ancestor: Callable[[str, str], bool] | None = None,
) -> dict[str, Any]:
    """对一个引用事务做判定（纯函数）。

    ``state != "prepared"`` 一律放行：committed / aborted 阶段拒绝无意义且会打断
    已开始的提交（git 官方语义：prepared 是唯一可拒绝点）。
    """
    if state != "prepared":
        return {
            "state": state, "blocked": False, "refusals": [],
            "allowed": [{"ref": u["ref"], "rule": "phase_not_prepared"} for u in updates],
            "reason": f"{state} 阶段不可拒绝（仅 prepared 可拒绝）",
        }
    refusals: list[dict[str, Any]] = []
    allowed: list[dict[str, Any]] = []
    degraded: list[dict[str, Any]] = []
    for update in updates:
        verdict = classify_update(
            update, default_branch=default_branch, task_prefix=task_prefix,
            is_ancestor=is_ancestor,
        )
        (refusals if verdict["action"] == "refuse" else allowed).append(verdict)
        degraded.extend(verdict.get("degraded") or [])
    # _git_ancestor_check 的 fail-open 侧信道（真 git 探针异常/超时/不可用码）：
    # 纯函数签名只传 bool，留痕经闭包属性带出；普通 lambda/None 无该属性即跳过。
    probe_trail = getattr(is_ancestor, "degraded", None)
    if isinstance(probe_trail, list):
        degraded.extend(probe_trail)
    return {
        "state": state,
        "blocked": bool(refusals),
        "refusals": refusals,
        "allowed": allowed,
        "degraded": degraded,
        "reason": (
            "红线 #1/#2 强制层：引用事务被拒（详见 refusals）" if refusals else "全部放行"
        ),
    }


# ----------------------------------------------------------------------
# 进程入口（hook 由 git 调用）
# ----------------------------------------------------------------------


def _git_ancestor_check(project_root: Path) -> Callable[[str, str], bool]:
    """构造 ``is_ancestor(old, new)``：``git merge-base --is-ancestor``（best-effort）。

    拿不到结论（非 git / 对象缺失 / git 不可用）时返回 True（**放行**）——强制层
    优先不打断引擎流程；非快进判定的兜底由 ``classify_update`` 的显式分支承担。
    task-pass9-ref-tx-sync-hardening（pass9 F8）：indeterminate 时 stderr 留痕——
    此前 git 出错/超时静默放行，非快进保护失效无迹可查；告警不改变放行语义
    （fail-closed 会打断合法流程），只保证「保护失效」可观测。
    """
    import subprocess

    trail: list[dict[str, Any]] = []

    def _record(cause: str) -> None:
        trail.append({
            "guard": "ref_tx_ancestor_probe_indeterminate",
            "status": "allowed_by_default",
            "reason": f"非快进判定不可用（{cause}），本次放行",
        })

    def _check(old: str, new: str) -> bool:
        try:
            proc = subprocess.run(
                ["git", "-C", str(project_root), "merge-base", "--is-ancestor", old, new],
                capture_output=True, timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(
                f"[orchd ref-tx] 非快进判定不可用（git 异常：{type(exc).__name__}），"
                "本次放行（留痕）",
                file=sys.stderr,
            )
            _record(f"git 异常：{type(exc).__name__}")
            return True
        if proc.returncode == 0:
            return True
        if proc.returncode == 1:
            return False
        print(
            f"[orchd ref-tx] 非快进判定不可用（git 退出码 {proc.returncode}），"
            "本次放行（留痕）",
            file=sys.stderr,
        )
        _record(f"git 退出码 {proc.returncode}")
        return True

    # 侧信道经 setattr 挂载（避免各 mypy 版本对函数属性赋值的分歧判定）。
    setattr(_check, "degraded", trail)
    return _check


def _resolve_default_branch(project_root: Path) -> str:
    """默认分支名（best-effort；失败回退 ``main``）。

    task-ref-tx-hook-cost：本地轻量实现，不再 ``from orchd.gitops import
    get_default_branch``——该包导入会拉起整包引擎面（hook 每次调用付一次
    import 成本）。判定口径与 ``query.get_default_branch`` 逐字同源
    （非工作树→None / 显式配置优先 / 本地 main→master），仅改用裸 subprocess。
    """
    import subprocess

    def _git(*args: str) -> subprocess.CompletedProcess[bytes] | None:
        try:
            return subprocess.run(
                ["git", "-C", str(project_root), *args],
                capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    try:
        inside = _git("rev-parse", "--is-inside-work-tree")
        if inside is None or inside.returncode != 0:
            return _FALLBACK_DEFAULT_BRANCH
        out = (inside.stdout or b"").decode("utf-8", errors="replace").strip()
        if out != "true":
            return _FALLBACK_DEFAULT_BRANCH
        cfg = _git("config", "--get", "init.defaultBranch")
        if cfg is not None and cfg.returncode == 0:
            name = (cfg.stdout or b"").decode("utf-8", errors="replace").strip()
            if name:
                return name
        names = _git("branch", "--list", "main", "master", "--format=%(refname:short)")
        if names is not None and names.returncode == 0:
            have = set((names.stdout or b"").decode("utf-8", errors="replace").split())
            if "main" in have:
                return "main"
            if "master" in have:
                return "master"
    except Exception:  # noqa: BLE001 - hook 环境最小依赖，任何失败都回退
        pass
    return _FALLBACK_DEFAULT_BRANCH


def _layout_master_path(orchd_dir: Path) -> Path | None:
    """按 ``.orchd/.layout.json`` 的 ``main_worktree`` 解析主工作树 master。

    本模块按文件路径独立加载、禁止 import ``orchd.*``，故这里只做布局契约
    的最小复刻；与 ``orchd.worktree.layout.paths.resolve_master_path_from_dir``
    的同源性由 ``tests/test_layout_single_source.py`` 对拍。旧实现硬编码
    ``project_root/"main"``，主工作树改名（或 ``main_worktree`` 指向别处）即失效。
    """
    try:
        import json

        raw = json.loads((orchd_dir / ".layout.json").read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict) or raw.get("layout") != "container":
            return None
        main_worktree = raw.get("main_worktree")
        if not isinstance(main_worktree, str) or not main_worktree.strip():
            return None
        return Path(main_worktree.strip()) / ".orchd" / "_master.json"
    except Exception:  # noqa: BLE001 - 观测通道永不抛错
        return None


def _master_candidates(project_root: Path) -> list[Path]:
    """master 候选：canonical 主工作树（布局声明）优先，其次本地副本。"""
    out: list[Path] = []
    for orchd_dir in (project_root / ".orchd", project_root.parent / ".orchd"):
        canonical = _layout_master_path(orchd_dir)
        if canonical is not None and canonical not in out:
            out.append(canonical)
        local = orchd_dir / "_master.json"
        if local not in out:
            out.append(local)
    return out


def _maybe_warn_unbaked_multiline(project_root: Path) -> None:
    """多线已启用但 hook env 未烘焙时 stderr 留痕（可观测，不阻断）。

    pass7 P1-4 残留收口：运行时不直读 project.lines 做判定（hook 最小依赖），
    但“后启用多线未重装 → 回退单线口径”是静默的。在此 best-effort 探测并提示
    重装，任何异常静默跳过，永不影响放行/拒绝 verdict。
    """
    if os.environ.get(_LINE_TRUNK_ENV) or os.environ.get(_LINE_TASK_PREFIX_ENV):
        return
    try:
        import json

        candidates = _master_candidates(project_root)
        # task-pass9-ref-tx-sync-hardening（pass9 F19）：return 原在循环体内，
        # 只检查首个可解析候选；改为扫描全部候选、命中即告警一次。
        warned = False
        for cand in candidates:
            try:
                raw = json.loads(cand.read_text(encoding="utf-8"))
            except Exception:
                continue
            project = raw.get("project", {}) if isinstance(raw, dict) else {}
            lines = project.get("lines", {}) if isinstance(project, dict) else {}
            if isinstance(lines, dict) and lines and not warned:
                print(
                    "[orchd ref-tx] 多线项目但 ORCHD_LINE_TRUNK/PREFIX 未烘焙："
                    "当前按单线回退判定，请重装 hook（orchd --agent）后再试",
                    file=sys.stderr,
                )
                warned = True
        return
    except Exception:  # noqa: BLE001 - 观测通道永不抛错
        return


def main(argv: list[str] | None = None, *, stdin_text: str | None = None,
         degraded: list[dict[str, Any]] | None = None) -> int:
    """hook 入口：返回 0 放行 / 1 拒绝（非零仅在 prepared 阶段有意义）。

    Args:
        argv: ``["reference-transaction", "<state>"]``（缺省取 ``sys.argv``）。
        stdin_text: 引用更新文本；缺省从 stdin 读取（便于测试注入）。
        degraded: 留痕外参；非 ``None`` 时本次的降级条目（逃生口生效、
            聚合判据的 fail-open 面）追加进该列表。进程外可观测性不依赖
            本参数——降级条目恒打印 stderr。
    """
    args = list(sys.argv if argv is None else argv)
    state = args[1] if len(args) > 1 else ""
    if os.environ.get(_ALLOW_REF_TX_ENV):
        entry = {
            "guard": "ref_tx_escape_hatch",
            "status": "enforcement_bypassed",
            "reason": "逃生口 ORCHD_ALLOW_REF_TX 生效，本次放行未做任何判定",
        }
        if degraded is not None:
            degraded.append(entry)
        print("[orchd ref-tx degraded] 逃生口生效，本次放行未判定", file=sys.stderr)
        return 0
    try:
        text = stdin_text if stdin_text is not None else sys.stdin.read()
    except Exception:  # noqa: BLE001 - 读 stdin 失败视作无更新（放行）
        text = ""
    updates = parse_updates(text)
    if not updates:
        return 0
    project_root = Path.cwd()
    _maybe_warn_unbaked_multiline(project_root)
    # task-line-ref-tx-per-line：多线下命名空间前缀与 trunk 由**安装期烘焙 env** 提供
    # （未启用多线时不烘焙 → 与历史口径逐字一致，零额外 git 子进程）。
    line_prefix = os.environ.get(_LINE_TASK_PREFIX_ENV) or TASK_PREFIX
    line_trunk = os.environ.get(_LINE_TRUNK_ENV) or ""
    need_default = any(
        u["ref"].startswith(HEADS_PREFIX)
        and not u["ref"].startswith((line_prefix, ENGINE_REF_PREFIX))
        for u in updates
    )
    default_branch = (
        (line_trunk or _resolve_default_branch(project_root))
        if need_default else _FALLBACK_DEFAULT_BRANCH
    )
    verdict = evaluate(
        updates,
        state=state,
        default_branch=default_branch,
        task_prefix=line_prefix,
        is_ancestor=_git_ancestor_check(project_root),
    )
    if degraded is not None:
        degraded.extend(verdict.get("degraded") or [])
    for entry in verdict.get("degraded") or []:
        try:
            print(f"[orchd ref-tx degraded] {entry.get('guard')}: "
                  f"{entry.get('reason')}", file=sys.stderr)
        except Exception:  # noqa: BLE001 - 输出失败不影响放行语义
            pass
    if not verdict["blocked"]:
        return 0
    try:
        for refusal in verdict["refusals"]:
            print(
                f"[orchd ref-tx] 拒绝引用更新 {refusal['ref']}：{refusal.get('reason')}",
                file=sys.stderr,
            )
            print(f"[orchd ref-tx] 处置建议：{refusal.get('hint')}", file=sys.stderr)
        print(
            "[orchd ref-tx] 红线 #1/#2 强制层拦截（代理被绕过亦生效）；"
            "agent 请走 orchd claim / done / review 等引擎命令",
            file=sys.stderr,
        )
    except Exception:  # noqa: BLE001 - 输出失败不影响拒绝语义
        pass
    return 1


if __name__ == "__main__":  # pragma: no cover - 由 git hook 以 -m 调用
    sys.exit(main())
