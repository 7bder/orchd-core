"""设计绑定核心域（design-binding）：meta / policy / service / check。

模块边界（design §5-§8）：

- :mod:`orchd.design.meta` —— 设计文档 meta 块解析、正文哈希规范化、正文标记解析；
- :mod:`orchd.design.policy` —— 宿主策略 ``.orchd/shared/design.json`` 与 tier 计算；
- :mod:`orchd.design.service` —— ``init`` / ``note`` / ``exception`` / ``sync`` 的
  内容生成与原子写，持久化统一经 ``amend``；
- :mod:`orchd.design.check` —— 只读校验（结构 / 哈希 / 引用 / 分级 / card map），
  退出码 0/1/2 与 design §13 一致。

包 ``__init__`` 显式沉淀本包公开面（四个子模块），理由有二：① 子模块之间已是
``import orchd.design.meta`` 形式的绝对导入，包级再导出不引入循环；② 闭合包门禁
（``orchd package closure``）按「入口可达性」判定 ``orchd/**`` 是否为死登记，空
``__init__`` 会让本域在命令面接入前整包判死（4 条 stale-planned）。命令面
（``design <subcommand>`` 的 parser/help）由 ``task-design-cli-link`` 承担，错误码
枚举由 ``task-design-gates`` 补齐——在此之前校验问题以 design §13 的稳定标签承载。
"""

from orchd.design import check, meta, policy, service

__all__ = ["check", "meta", "policy", "service"]
