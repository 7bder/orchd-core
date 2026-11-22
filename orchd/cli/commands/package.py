"""orchd CLI 路由：``package`` 分发层子命令组（task-closure-host-parity / L5）。

- ``package closure``：输出 ``C-CLOSURE@1`` 闭包报告（entries / closure / planned /
  tiers / gaps / skipped），只读；``--check`` 为门禁档，缺口非空返回退出码 1。
- 缺口 ``fix`` 指向 ``.orchd/shared/package-plan.json`` 真源编辑（不提供写命令，
  避免第二写入口绕过 amend 声明面）。

只读边界：本模块不写盘，不 import 被分析模块（推导全部在
:mod:`orchd.package_closure` 内静态完成）。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from orchd import package_closure
from orchd.cli._util import _find_orchd_dir

__all__ = ("register",)


def _project_root() -> Path:
    """与其它 CLI 命令同口径：先找 ``.orchd``，项目根为其父目录。"""
    return Path(_find_orchd_dir()).parent


def _cmd_package_closure(args: argparse.Namespace) -> tuple[dict, int]:
    """``package closure [--check]``：一次推导返回全量缺口（不截断）。"""
    result = package_closure.closure_check(_project_root())
    result["command"] = "package closure"
    code = 0 if result["ok"] or not args.check else 1
    return result, code


def register(subparsers: argparse._SubParsersAction) -> None:
    """注册 ``package`` 二级子命令组（closure）。"""
    parser = subparsers.add_parser(
        "package", help="分发闭包与宿主等价门禁：package closure [--check]"
    )
    sub = parser.add_subparsers(dest="package_command", metavar="<子命令>")
    closure_parser = sub.add_parser(
        "closure", help="静态闭包推导与三类缺口检查（unplanned / untiered / stale-planned）"
    )
    closure_parser.add_argument(
        "--check", action="store_true", help="门禁档：存在缺口时返回退出码 1"
    )
    closure_parser.set_defaults(func=_cmd_package_closure)
