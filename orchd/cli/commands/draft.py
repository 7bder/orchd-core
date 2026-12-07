"""orchd CLI 路由：draft 命令组（只保留 check --proposal）。

intent 通道（``--from-intent`` / ``draft compile``）已于 2026-12-05 删除；
``draft check`` 是注册前的唯一只读预览：不写 master、不写账本、不建 worktree，
输出与 ``amend --register`` 同口径的诊断和 ``confirm_token``。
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
        proposal_path=args.proposal_path,
        run_dry_run=not getattr(args, "no_dry_run", False),
    )
    return payload, (0 if payload.get("ok") else 1)


def register(subparsers: argparse._SubParsersAction) -> None:
    """注册 ``draft`` 二级子命令组（仅 check）。"""
    parser = subparsers.add_parser(
        "draft",
        help="任务卡提案只读诊断：draft check --proposal",
    )
    sub = parser.add_subparsers(dest="draft_command", metavar="<子命令>")

    check_parser = sub.add_parser(
        "check",
        help=(
            "对单卡提案输出只读诊断 JSON"
            "（verify/依赖/豁免/粒度/共享面/deps 边/dry-run/confirm_token）"
        ),
    )
    check_parser.add_argument(
        "--proposal", dest="proposal_path", required=True,
        help="单卡提案 JSON 路径",
    )
    check_parser.add_argument(
        "--no-dry-run", dest="no_dry_run", action="store_true",
        help="跳过 verify_command 预演（默认预演，30s 预算）",
    )
    check_parser.set_defaults(func=_cmd_draft_check)
