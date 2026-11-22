"""orchd CLI 路由：draft 命令组 handler（task-draft-check-command）。

  - ``draft check``：intent / 提案只读诊断（Phase 0，零写盘）
  - ``draft compile``：intent → 候选任务卡（内存编译；``--out`` 仅允许写
    ``.orchd/proposals/``）

薄封装：全部推导/门禁在 :mod:`orchd.draft`（复用既有单一真源），本模块只做
参数解析与项目定位。check 是只读命令：不写 master、不写账本、不建 worktree。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from orchd.cli._util import _load_tasks

__all__ = ("register",)


def _project_and_master():
    """定位仓库根并加载 canonical master（与其它命令同口径）。"""
    _tasks, orchd_dir, master = _load_tasks()
    return Path(orchd_dir).parent, master


def _cmd_draft_check(args: argparse.Namespace):
    """``draft check``：只读诊断，返回 (payload, exit_code)。"""
    from orchd.draft import check_payload

    project_root, master = _project_and_master()
    payload = check_payload(
        project_root,
        master,
        intent_path=getattr(args, "intent_path", None),
        proposal_path=getattr(args, "proposal_path", None),
        run_dry_run=not getattr(args, "no_dry_run", False),
    )
    return payload, (0 if payload.get("ok") else 1)


def _cmd_draft_compile(args: argparse.Namespace):
    """``draft compile``：intent → 候选任务卡（默认零写盘）。"""
    from orchd.draft import compile_payload

    project_root, master = _project_and_master()
    return compile_payload(
        project_root,
        master,
        args.intent_path,
        out_path=getattr(args, "out_path", None),
        run_dry_run=not getattr(args, "no_dry_run", False),
    )


def register(subparsers: argparse._SubParsersAction) -> None:
    """注册 ``draft`` 二级子命令组（check / compile）。"""
    parser = subparsers.add_parser(
        "draft",
        help="任务卡草案诊断/编译：draft check（只读）/ draft compile（内存编译）",
    )
    sub = parser.add_subparsers(dest="draft_command", metavar="<子命令>")

    def _common(target: argparse.ArgumentParser) -> None:
        target.add_argument(
            "--no-dry-run", dest="no_dry_run", action="store_true",
            help="跳过 verify_command 预演（默认预演，30s 预算）",
        )

    check_parser = sub.add_parser(
        "check",
        help=(
            "对 intent 或单卡提案输出只读诊断 JSON"
            "（verify/依赖/豁免/粒度/共享面/deps 边/dry-run）"
        ),
    )
    source = check_parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--intent", dest="intent_path", default=None,
                        help="语义意图 JSON 路径（Layer A 必写，Layer B 由引擎派生）")
    source.add_argument("--proposal", dest="proposal_path", default=None,
                        help="既有单卡提案 JSON 路径（逐字段 declared 诊断）")
    _common(check_parser)
    check_parser.set_defaults(func=_cmd_draft_check)

    compile_parser = sub.add_parser(
        "compile",
        help="把 intent 编译为 schema-legal 候选任务卡（默认只打印，--out 写 .orchd/proposals/）",
    )
    compile_parser.add_argument("--intent", dest="intent_path", required=True,
                                help="语义意图 JSON 路径")
    compile_parser.add_argument("--out", dest="out_path", default=None,
                                help="输出提案路径（必须在 .orchd/proposals/ 下）")
    _common(compile_parser)
    compile_parser.set_defaults(func=_cmd_draft_compile)
