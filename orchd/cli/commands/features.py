"""orchd CLI 路由：``features`` 特性清单子命令组（task-feature-manifest）。

- ``features list``：输出特性清单全量载荷（稳定 id + 宿主行为声明 + engine_only），
  只读；stdout 恒为 JSON（命令输出通道契约），``--json`` 为显式确认档。
- ``features check``：全覆盖门禁档——每个 orchd 顶层模块与 CLI 顶层命令必须映射到
  特性或 engine_only 声明，新增未登记或清单 stale 即退出码 1（fail-closed）。

只读边界：本模块不写盘、不改清单真源（真源编辑走 ``orchd/features/manifest.py``
的任务管线，不提供写命令）。
"""

from __future__ import annotations

import argparse

from orchd import features

__all__ = ("register",)


def _cmd_features_list(args: argparse.Namespace) -> tuple[dict, int]:
    """``orchd features list``：返回清单全量载荷（稳定 id）。"""
    del args  # --json 为显式确认档：stdout 恒 JSON，缺省与 --json 同形
    return features.list_payload(), 0


def _cmd_features_check(args: argparse.Namespace) -> tuple[dict, int]:
    """``orchd features check``：全覆盖门禁，缺口非空退出码 1（fail-closed）。"""
    del args
    result = features.check()
    result["command"] = "features check"
    return result, 0 if result["ok"] else 1


def register(subparsers: argparse._SubParsersAction) -> None:
    """注册 ``features`` 二级子命令组（list / check）。"""
    parser = subparsers.add_parser(
        "features", help="特性清单：features list / check（模块与命令映射全覆盖门禁）"
    )
    sub = parser.add_subparsers(dest="features_command", metavar="<子命令>")
    list_parser = sub.add_parser(
        "list", help="列出特性清单（稳定 id、引擎模块/命令映射、宿主行为声明）"
    )
    list_parser.add_argument(
        "--json", action="store_true",
        help="显式 JSON 输出（stdout 恒为 JSON 通道，缺省与 --json 同形）",
    )
    list_parser.set_defaults(func=_cmd_features_list)
    check_parser = sub.add_parser(
        "check", help="全覆盖门禁：模块/命令 100% 映射或 engine_only；缺口退出码 1"
    )
    check_parser.set_defaults(func=_cmd_features_check)
