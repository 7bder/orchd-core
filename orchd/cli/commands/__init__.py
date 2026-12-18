"""Orchd CLI 命令注册表（3b 阶段启用）。

统一注册入口：``register(subparsers)`` 按模块顺序调用各 commands 子模块的
``register(subparsers)``，完成全部顶层命令 + 3 个二级子命令组的注册。

模块顺序即 argparse help 中的命令显示顺序：
  1. init      — validate / bootstrap / init
  2. control   — amend / retract / force-status / merge-ack
  3. workflow  — request / claim / done / review
  4. query     — pool / status / watchdog / doctor
  5. misc      — ideas-archive / layout-migrate / full-regression / intake / roadmap-land
                 / master-archive / storage-rollback / storage-recutover
  6. ideas     — idea 二级子命令组
  7. session   — session 二级子命令组
  8. lessons   — lesson 二级子命令组
  9. sync      — sync（账本 git 跨设备同步，task-ledger-git-sync）
 10. line      — line（跨线回移通道 line-sync，task-line-sync）
 11. check     — check（静态门禁 ruff + mypy，task-check-command）
 12. release   — release（发布流程，task-release-tooling）
 13. guards    — guards 二级子命令组（宿主 guard 配置只读展示，task-host-guard-config）
 14. deps      — deps 二级子命令组（依赖图 init / check / sync，task-deps-host-init）
 15. docs      — docs 二级子命令组（契约文档 list / check / write，task-docsgen-manifest）
 16. surfaces  — 落地面命令组（list / validate / check / assemble，task-shared-surface-engine）
 17. draft     — draft（check / compile）；18. package — package（closure）
 19. design    — design 二级子命令组（设计绑定 14 子命令，task-design-cli-link）
 20. policy    — policy 二级子命令组（策略阈值 show / check，residual-convergence 地基）
 21. features  — features 二级子命令组（特性清单 list / check，task-feature-manifest）
"""

from __future__ import annotations

from orchd.cli.commands import (
    init as _init,
    control as _control,
    workflow as _workflow,
    query as _query,
    misc as _misc,
    ideas as _ideas,
    session as _session,
    lessons as _lessons,
    sync as _sync,
    line as _line,
    check as _check,
    release as _release,
    guards as _guards,
    deps as _deps,
    docs as _docs,
    surfaces as _surfaces,
    draft as _draft,
    package as _package,
    design as _design,
    policy as _policy,
    features as _features,
)

_REGISTER_ORDER = [
    _init,
    _control,
    _workflow,
    _query,
    _misc,
    _ideas,
    _session,
    _lessons,
    _sync,
    _line,
    _check,
    _release,
    _guards,
    _deps,
    _docs,
    _surfaces,
    _draft,
    _package,
    _design,
    _policy,
    _features,
]


def register(subparsers) -> None:
    """按模块顺序注册全部 CLI 子命令。

    Args:
        subparsers: ``argparse.ArgumentParser.add_subparsers()`` 返回的
            ``_SubParsersAction`` 实例。
    """
    for mod in _REGISTER_ORDER:
        mod.register(subparsers)
