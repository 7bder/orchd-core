"""同 source 串行包的忙态兄弟判定（旧导入面，纯重导出）。

判定真源已迁至中立低层模块 :mod:`orchd.packages`（供 onboard / guide 共用且不产生
越层边）；本模块只保留旧导入路径（claim / request / cli 仍从 ``orchd.onboard.serial_source``
取），不重复实现——两份实现会让 claim 与 request 的口径漂移。

口径真源：``.orchd/rules/intake.md`` serial-package 节——同 source 多卡逐张推进，
只有兄弟全终态（completed / cancelled）才放行下一张。本模块只做判定，不做剔除与
报错：claim 侧据此抛 E041（唯一强制点），request 侧据此前置剔除候选（减少无效推送，
仍受 TOCTOU 约束）。
"""

from __future__ import annotations

from orchd.packages import SERIAL_BUSY_STATUSES, serial_busy_siblings

__all__ = ["SERIAL_BUSY_STATUSES", "serial_busy_siblings"]
