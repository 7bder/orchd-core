"""Orchd CLI argparse 解析器构建。

3b 注册表模式：``_build_parser()`` 仅创建顶层 parser 和 subparsers，
具体命令注册由 ``orchd.cli.commands.register(subparsers)`` 统一完成。
各 commands 模块（init/control/workflow/query/misc/ideas/session/lessons）
各自定义 ``register(subparsers)``，注册本模块的子命令。
"""

from __future__ import annotations

import argparse
import sys
from typing import Never

from orchd import __version__
from orchd.cli.commands import register as _register_commands
from orchd.cli.envelope import UsageError
from orchd.cli.manifest import command_names
from orchd.cli._util import (
    _flatten_nargs,
    _resolve_text_arg,
)


class _OrchdArgumentParser(argparse.ArgumentParser):
    """argparse 子类：用法错误分流为 UsageError（task-cli-contract-envelope AC2）。

    ``error()`` 仍把 usage 原文与 ``prog: error: …`` 写入 stderr（人读与既有
    测试口径不变），随后抛 :class:`orchd.cli.envelope.UsageError`，由 CLI 入口
    细分为 unknown_flag / unknown_value / missing_required 并附修复建议。
    """

    #: 本次解析的 argv（直调 ``main([...])`` 时 sys.argv 是宿主进程的）
    orchd_argv: list[str] = []

    def error(self, message: str) -> Never:  # noqa: D401 - argparse 钩子
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {message}\n")
        raise UsageError(message, argv=self.orchd_argv or list(sys.argv[1:]))


def _resolve_version() -> str:
    """--version 显示版本的三级回退（task-installer-hygiene，F1）。

    ``importlib.metadata``（pip 安装态）→ 宿主 ``.orchd/VERSION`` 文件
    （安装器落盘的版本收据，源码裸跑态）→ ``0.0.0.dev0``。查找失败
    （无 .orchd / 文件缺失）静默回退，不阻断 parser 构建。
    """
    if __version__ != "0.0.0.dev0":
        return __version__
    try:
        from orchd.cli._util import _find_orchd_dir

        text = (_find_orchd_dir() / "VERSION").read_text(encoding="utf-8").strip()
        if text:
            return text
    except Exception:
        pass
    return __version__


def _build_parser() -> _OrchdArgumentParser:
    """构建 argparse 解析器并注册全部子命令。

    顶层参数（--version / --guidance）在此定义；子命令注册委托给
    ``orchd.cli.commands.register(subparsers)``，按模块顺序注册
    23 个顶层命令 + 3 个二级子命令组。

    Returns:
        配置完毕的 ArgumentParser 实例（``_OrchdArgumentParser`` 子类，
        用法错误以 :class:`orchd.cli.envelope.UsageError` 分流）。
    """
    parser = _OrchdArgumentParser(
        prog="orchd",
        description="Cross-agent-platform task distribution CLI",
        epilog=(
            f"共 {len(command_names())} 个顶层命令（元数据见 orchd.cli.manifest）；"
            "无感引导：任意命令的 JSON 响应含 guidance 字段（step/command/hint，"
            "指导下一步行动）；运行 'orchd status --text' 查看任务池与下一步引导。"
        ),
    )
    parser.add_argument("--version", action="version", version=f"orchd {_resolve_version()}")
    parser.add_argument("--guidance", choices=["slim", "full"], default="slim",
                        help="guidance 输出模式：slim（默认，仅 step/command/hint 核心三字段，省 token）"
                             " / full（含 read/rules/branch_ctx 全量，调试或弱 LLM 场景）")
    sub = parser.add_subparsers(dest="command")

    # 统一注册全部子命令（按模块顺序）
    _register_commands(sub)

    return parser
