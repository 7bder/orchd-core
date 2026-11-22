"""Orchd CLI 路由：init 命令 handler。

迁移自 orchd/cli.py（task-split-cli-cmds-query-init-misc）：
  - _cmd_validate: validate 命令（校验 _master.json）
  - _cmd_bootstrap: bootstrap 命令（输出分解套件 JSON）
  - _cmd_init: init 命令（初始化 .orchd/ 并生成 snapshot）

3a 收尾已完成（task-split-cli-remove-legacy）：orchd/cli.py 已删除，本模块即
init 域运行时主实现（函数体迁移时与旧实现逐字一致，AST 校验 IDENTICAL，
仅允许 import 行变化，零逻辑变化）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from orchd.errors import ErrorCode, OrchdError
from orchd.contracts.events import TERMINAL_STATUSES
from orchd.cli._util import (
    _command_name,
    _find_orchd_dir,
    _flatten_nargs,
    _reject_container_root_cwd,
    _resolve_text_arg,
)
from orchd.worktree.layout.paths import MASTER_REL_PATH
from orchd.contracts.responses import (
    ERRORS_KEY,
    HINT_KEY,
    MESSAGE_KEY,
    VALID_KEY,
    WARNINGS_KEY,
)



def _aggregate_validation_items(
    items: list[dict[str, Any]], top_n: int = 5
) -> dict[str, Any]:
    """validate 聚合视图（task-diagnostics-aggregate-budget）。

    按 code 计数 + top-N（保持输入序头部），复用 validate 自身 code 分档，
    不另立分档表。manual 档优先语义由 watchdog 侧 doctor disposition 承载，
    此处仅按 code 分组计数。
    """
    total = len(items)
    counts: dict[str, int] = {}
    for it in items:
        code = str(it.get("code", "unknown"))
        counts[code] = counts.get(code, 0) + 1
    return {
        "total": total,
        "truncated": total > top_n,
        "top": items[:top_n],
        "by_code": counts,
    }


def _cmd_validate(args) -> dict | tuple[dict, int]:
    """校验 _master.json 的结构与引用完整性。

    CLI 参数: args.path — master 文件路径（默认 .orchd/_master.json）。
    返回: {"valid": True/False, "errors": [...], "warnings": [...]}。

    注（2026-08-14 发版清理批次）：对终态（completed/cancelled）任务豁免
    E029（粒度拆分建议）与 E023（模糊词）历史残留——拆分/改写验收标准对
    已完成任务无意义，且其核心字段（files_to_edit / acceptance_criteria）
    受 E007 终态保护无法改写。豁免按当前状态动态生效：任务被 force-status
    重置回 pending 后豁免自动失效，不掩盖新任务的质量问题。
    口径统一（task-amend-quality-warning-terminal-filter）：终态豁免判据收敛到
    orchd.spec.filter_terminal_quality_warnings 单一真源（E023/E026/E027/E029
    一律豁免），与 amend 共用；--include-terminal 可回放全部历史缺陷。
    """
    from orchd.ledger import Store
    from orchd.spec import (
        filter_terminal_quality_warnings,
        layout_marker_warnings,
        load_master,
        roadmap_landing_warnings,
        validate_quality,
        validate_references,
        validate_structure,
    )
    from orchd.worktree import resolve_master_path_from_dir

    # task-master-single-copy：container 任务 worktree 已抑制副本，本地无 _master.json
    # 时回退 canonical 主工作树（唯一权威）；flat 布局 canonical == 本地，零回归。
    # （task-cli-master-rule-single-source：回退规则收敛到底座；显式 --master 路径
    # 存在时仍优先使用，不改变 CLI 参数语义。）
    master_path = Path(args.path)
    if not master_path.exists():
        cand = resolve_master_path_from_dir(master_path.parent)
        if cand.exists():
            master_path = cand

    master = load_master(str(master_path))
    structure_errors = validate_structure(master) + validate_references(master)
    quality_warnings: list[Any] = list(validate_quality(master))  # E022/E023/E024 为质量告警，不判 invalid

    # 终态任务集合；账本不可重建（新项目 / replay 失败 / 空载体）时**不再静默按「不豁免」
    # 处理**——那会把终态任务的历史缺陷整片误报（task-terminal-exemption-availability
    # 实测 CI 新克隆 E037×16）。改为显式降级：终态类告警整体判「不适用」，由下方
    # terminal_exemption 字段承载留痕（不误报、不静默）。
    # --include-terminal 逃生口：回放全部历史任务定义缺陷（含终态）。
    # task-validate-readonly：只读构造——validate 是只读入口，不得建库/迁移/改名。
    terminal_ids: set[str] | None = None
    terminal_unavailable_reason: str | None = None
    # 可用性判定与脚本侧同源（orchd.ledger.ledger_status_available）：**空载体**
    # （0 事件 jsonl / 构造即建库的空库 / 仅 checkpoint）同样走降级——只看 replay 异常
    # 不够，因为无载体时 Store 往往返回空集而不抛错，那会静默变成「不豁免」。
    from orchd.ledger import ledger_status_available, resolve_store_dir

    _store_dir = resolve_store_dir(master_path.parent)
    if not ledger_status_available(_store_dir):
        terminal_unavailable_reason = f"账本不可重建（载体缺失或为空）：{_store_dir}"
    else:
        try:
            state = Store(master_path.parent, readonly=True).replay()
            terminal_ids = {
                tid for tid, ts in state.items() if ts.status in TERMINAL_STATUSES
            }
        except Exception as exc:
            terminal_ids = None
            terminal_unavailable_reason = f"{type(exc).__name__}: {exc}"
    if getattr(args, "include_terminal", False):
        terminal_ids = set()
        terminal_unavailable_reason = None

    if terminal_ids is None:
        # 账本不可重建 ⇒ 无法逐条判定哪些任务已终态。**不剔除**告警（剔除会静默
        # 漏掉活跃任务的真实缺陷，实测踩到：无账本项目里 pending 任务的 E037 被吞），
        # 而是把「本批告警未按终态豁免过滤」显式化——读者据此知道其中可能含终态
        # 任务的历史缺陷，而非把 16 条当现役缺陷追（task-terminal-exemption-availability）。
        exempted_terminal_warnings = 0
        terminal_exemption: dict[str, Any] = {
            "state": "unavailable",
            "reason": terminal_unavailable_reason or "账本不可重建",
            "unfiltered": len(quality_warnings),
        }
    else:
        quality_warnings, exempted_terminal_warnings = filter_terminal_quality_warnings(
            quality_warnings, master.tasks, terminal_ids
        )
        terminal_exemption = {
            "state": "available",
            "exempted": exempted_terminal_warnings,
        }

    # intake-dual-path（2026-08-15）：ROADMAP 规划章节落地兜底（E031 告警，不判 invalid）。
    # 独立追加：E031 非任务级质量项，不参与终态豁免过滤；dict 结构，与 ValidationError 并存。
    quality_warnings += roadmap_landing_warnings(master_path.parent)
    # task-14-worktree-layout：双布局标记校验（LAYOUT 告警，不判 invalid；缺失自动探测 + 告警）。
    # 入参为项目根（master 目录的父级）；container 下为 <容器>/main。
    quality_warnings += layout_marker_warnings(master_path.parent.parent)

    def _warn_dict(e) -> dict:
        """把 ValidationError 或告警 dict 归一化为输出结构（含 roadmap-land E031 dict）。"""
        if isinstance(e, dict):
            return {"code": e.get("code"), "path": e.get("path"), MESSAGE_KEY: e.get("message")}
        return {"code": e.code.name, "path": e.path, MESSAGE_KEY: e.message}

    from orchd.guide import annotate_validation_items

    errors_list = [{"code": e.code.name, "path": e.path, MESSAGE_KEY: e.message} for e in structure_errors]
    warnings_list = [_warn_dict(e) for e in quality_warnings]
    full = bool(getattr(args, "full", False))

    errors_annot = annotate_validation_items(errors_list, master_path.parent)
    warnings_annot = annotate_validation_items(warnings_list, master_path.parent)
    errors_summary = _aggregate_validation_items(errors_annot)
    warnings_summary = _aggregate_validation_items(warnings_annot)
    if not full:
        errors_out = errors_summary["top"]
        warnings_out = warnings_summary["top"]
    else:
        errors_out = errors_annot
        warnings_out = warnings_annot

    if structure_errors:
        # task-cli-exit-honesty：结构错误是硬失败——返回 (dict, 1) 使退出码非零，
        # 脚本只读退出码时不再把 valid:false 误判为通过（B3）。
        return ({
            VALID_KEY: False,
            ERRORS_KEY: errors_out,
            WARNINGS_KEY: warnings_out,
            "errors_summary": errors_summary,
            "warnings_summary": warnings_summary,
            "exempted_terminal_warnings": exempted_terminal_warnings,
            "terminal_exemption": terminal_exemption,
        }, 1)
    return {
        VALID_KEY: True,
        ERRORS_KEY: errors_out,
        WARNINGS_KEY: warnings_out,
        "errors_summary": errors_summary,
        "warnings_summary": warnings_summary,
        "exempted_terminal_warnings": exempted_terminal_warnings,
        "terminal_exemption": terminal_exemption,
    }

def _cmd_bootstrap(args) -> dict:
    """输出任务分解套件 JSON（供新 agent 接入时使用）。

    CLI 参数: 无。
    返回: bootstrap() 生成的套件字典。
    """
    from orchd.onboard import bootstrap

    return bootstrap()

def _cmd_init(args) -> dict:
    """初始化 .orchd/ 目录：从 master 生成 snapshot + 空 ledger + checkpoint。

    CLI 参数: args.master — master 文件路径（默认 .orchd/_master.json）；
    args.root — 显式项目根（可选；--master 在当前项目外时必填）。
    返回: {"initialized": True, "created_files": [...]}。

    越界守卫（task-init-master-guard，E-21）：无 --root 时推断根必须落在
    cwd 所属 git 仓库边界内，否则 E007 拒绝（防跨目录静默写入）。

    1.4 双布局（task-14-worktree-layout，AC2/AC3/AC5）：
    - 新项目（master 不存在）→ 默认 container：自建默认 master + ``main/`` +
      ``.orchd-runtime/`` + 布局标记（零额外操作）；
    - 既有项目（master 已存在）→ flat：维持现状零回归，仅补写 flat 布局标记。
    """
    from orchd.spec import load_master
    from orchd.split import init
    from orchd.worktree import (
        bootstrap_container,
        nearest_git_root,
        read_layout,
        write_layout,
    )
    from orchd.ledger import (
        intake_lock_acquire,
        intake_lock_release,
        resolve_agent_id,
    )

    master_path = Path(args.master).resolve()
    orchd_dir = master_path.parent
    project_root = orchd_dir.parent

    # task-init-master-guard（E-21）：--master 指向项目外即静默跨目录写。
    # 显式 --root 声明目标根时以其为准（须与 master 路径自洽）；否则推断根
    # 必须落在 cwd 所属 git 仓库边界内（与
    # find_orchd_dir_within_git_boundary 同源：仓库内不越顶，非 git 则不
    # 越出 cwd）。越界即 E007 结构化拒绝——在写任何文件之前拦截。
    explicit_root = getattr(args, "root", None)
    if explicit_root:
        declared = Path(explicit_root).resolve()
        if orchd_dir.parent != declared:
            raise OrchdError(
                ErrorCode.E007,
                "init_root_mismatch: --root 与 --master 路径不一致",
                [{
                    "master": str(master_path),
                    "root": str(declared),
                    HINT_KEY: (
                        "--root 须为 master 所在 .orchd/ 的父目录；"
                        "如 --master <root>/.orchd/_master.json --root <root>，"
                        "或去掉 --root 改从目标目录内执行"
                    ),
                }],
            )
        project_root = declared
    else:
        anchor = nearest_git_root(Path.cwd())
        if anchor is None:
            anchor = Path.cwd().resolve()
        try:
            project_root.relative_to(anchor)
        except ValueError:
            raise OrchdError(
                ErrorCode.E007,
                "init_master_out_of_project: --master 指向当前项目之外，拒绝跨目录写入",
                [{
                    "master": str(master_path),
                    "inferred_root": str(project_root),
                    "cwd": str(Path.cwd().resolve()),
                    HINT_KEY: (
                        "请 cd 到目标项目目录内再执行 init，或显式声明目标根："
                        "python .orchd/__main__.py init"
                        f" --master {args.master} --root <目标项目根>"
                    ),
                }],
            ) from None

    # 初始化串行化（task-admission-lock-engine：E 项）—— 并发 orchd init 竞态防护。
    # 关键约束：锁必须加在「稳定、不会被 shutil.move 搬动」的路径上，否则 Windows
    # 会因锁文件被持有时无法 rename 目录而报 WinError 5/33（E999）。
    # - 新项目（无 master）→ 串行化交由 bootstrap_container：它锁最终稳定的
    #   main/.orchd/.intake.lock（该目录在 git init / move 之后才存在，move 前尚无）；
    # - 既有项目（master 已存在）→ 对稳定存在的 orchd_dir 加 .intake.lock。
    # 两路径不同、互不嵌套，既避免自死锁，也避免锁文件被 move 搬动。
    if getattr(args, "snapshots_only", False) and not master_path.exists():
        raise OrchdError(
            ErrorCode.E007,
            "init_snapshots_only_requires_master: --snapshots-only 需要已有 master",
            [{"reason": "init_snapshots_only_requires_master",
              "master_path": str(master_path)}],
        )
    if not master_path.exists():
        # 新项目（无 master）→ 默认 container（AC3）；串行化交予 bootstrap_container。
        boot = bootstrap_container(project_root, master_path)
        orchd_dir = Path(boot["main_worktree"]) / ".orchd"
        master = load_master(orchd_dir / "_master.json")
        result = init(orchd_dir, master)
        result["container"] = boot["container"]
        result["main_worktree"] = boot["main_worktree"]
        result["runtime_root"] = boot["runtime_root"]
        result["marker"] = boot["marker"]
        result["created_files"] = boot["created"] + result.get("created_files", [])
        # A0c：无 git 模式的落地基础——init 一并备好快照根（接入门槛「有目录即可」）
        from orchd.nogit import ensure_snapshot_root

        result["snapshot_root"] = ensure_snapshot_root(orchd_dir.parent)
        return result

    # 既有项目（master 已存在）→ flat（AC5 零回归）；标记缺失时补写 flat 标记（AC2）。
    # 串行化：对稳定存在的 orchd_dir 加 .intake.lock（不会被移动）。
    lk = None
    try:
        lk = intake_lock_acquire(orchd_dir, resolve_agent_id(orchd_dir))
        if read_layout(orchd_dir) is None:
            write_layout(orchd_dir, "flat", project_root)
        master = load_master(master_path)
        result = init(
            orchd_dir, master,
            snapshots_only=bool(getattr(args, "snapshots_only", False)),
        )
        # A0c：flat 同样备好快照根（无 git 模式下 claim/done 直接可用）
        from orchd.nogit import ensure_snapshot_root

        result["snapshot_root"] = ensure_snapshot_root(project_root)
        return result
    finally:
        if lk is not None:
            intake_lock_release(lk)


def register(sub) -> None:
    """注册 init 模块的子命令。"""
    # validate
    p = sub.add_parser("validate", help="校验 _master.json")
    p.add_argument("path", nargs="?", default=MASTER_REL_PATH)
    p.add_argument("--include-terminal", action="store_true",
                   help="回放终态任务定义缺陷（含 completed/cancelled，不做终态豁免）")
    p.add_argument("--full", action="store_true",
                   help="输出全量明细（默认聚合视图 total/truncated/top，--full 回退全量数组）")
    p.set_defaults(func=_cmd_validate)

    # bootstrap
    p = sub.add_parser("bootstrap", help="输出分解套件 JSON")
    p.set_defaults(func=_cmd_bootstrap)

    # init
    p = sub.add_parser("init", help="初始化 .orchd/ 并生成 snapshot")
    p.add_argument("--master", default=MASTER_REL_PATH)
    p.add_argument("--root", default=None,
                   help="显式声明项目根（--master 在项目外时必填，须为其 .orchd/ 父目录）")
    p.add_argument(
        "--snapshots-only", action="store_true", dest="snapshots_only",
        help="按现有 master 重建 mod-*/spec.json（自愈通道；不建/不清账本与 checkpoint）",
    )
    p.set_defaults(func=_cmd_init)

