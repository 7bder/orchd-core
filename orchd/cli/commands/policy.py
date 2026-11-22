"""orchd CLI 路由：policy 策略阈值子命令组（residual-convergence 地基）。

  - ``policy show``：展示阈值注册表；缺省即 markdown 表（人读），``--markdown``
    显式取同一形态（供文档生成器/脚本逐字节比对），``--json`` 输出机器可读列表
    （name/env/default/hard_max/unit/waiver_required/doc_anchor）；
  - ``policy check``：校验注册表（名称/默认值/硬上限/env 唯一/doc 锚点），
    存在违规时非零退出；
  - ``policy waive``：登记一条放宽 waiver（force-raise / verify 预算扩展等
    必须引用有效 waiver id，见 task-waiver-ledger）；
  - ``policy waivers``：列出 active / expired / revoked waiver（``--audit``
    全量；缺省仅 active）。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from orchd.cli._util import _find_orchd_dir
from orchd import policy
from orchd.errors import ErrorCode, OrchdError

__all__ = ("register",)


def _project_root() -> Path:
    """与其它 CLI 命令同口径：``.orchd`` 的父目录即项目根。"""
    return Path(_find_orchd_dir()).parent


def _orchd_dir() -> Path:
    return Path(_find_orchd_dir())


def _cmd_policy_show(args: argparse.Namespace) -> tuple[dict, int] | None:
    """``policy show``：默认（含显式 ``--markdown``）markdown 表；``--json`` 结构化。"""
    if getattr(args, "json", False):
        limits = [policy.as_dict(item) for item in policy.LIMITS.values()]
        return {"ok": True, "count": len(limits), "limits": limits}, 0
    print(policy.render_markdown())
    return None


def _cmd_policy_check(args: argparse.Namespace) -> tuple[dict, int]:
    """``policy check``：违规非空即退出码 1（fail-closed）。"""
    del args  # 当前无参数；保留签名以适配 argparse 分发。
    violations = policy.check(_project_root())
    return (
        {
            "ok": not violations,
            "checked": len(policy.LIMITS),
            "violations": violations,
        },
        0 if not violations else 1,
    )


def register(subparsers: argparse._SubParsersAction) -> None:
    """注册 ``policy`` 二级子命令组（show / check）。"""
    parser = subparsers.add_parser(
        "policy",
        help="策略阈值：policy show / check",
    )
    sub = parser.add_subparsers(dest="policy_command", metavar="<子命令>")

    show_parser = sub.add_parser(
        "show", help="展示阈值注册表（默认/--markdown 表格；--json 机器可读）")
    show_parser.add_argument(
        "--json", action="store_true", help="输出 JSON（name/env/default/hard_max/...）")
    show_parser.add_argument(
        "--markdown", action="store_true",
        help="输出 markdown 表（缺省即此形态，显式旗标供脚本/文档生成器使用）")
    show_parser.set_defaults(func=_cmd_policy_show)

    check_parser = sub.add_parser("check", help="校验阈值注册表（违规非零退出）")
    check_parser.set_defaults(func=_cmd_policy_check)

    waive_parser = sub.add_parser(
        "waive",
        help="登记一条放宽 waiver（force-raise / verify 预算扩展等必须引用）")
    waive_parser.add_argument("--kind", required=True, choices=sorted(policy.WAIVER_KINDS),
                              help="放宽通道")
    waive_parser.add_argument("--target", default=None, help="放宽对象（路径/任务 id 等）；"
                              "--from-report 模式下由报告自动填充")
    waive_parser.add_argument("--old", default=None, help="放宽前数值（审计面）；"
                              "--from-report 模式下由报告自动填充")
    waive_parser.add_argument("--new", default=None, help="放宽后数值（审计面）；"
                              "--from-report 模式下由报告自动填充")
    waive_parser.add_argument("--from-report", dest="from_report", default=None,
                              help="从含 requires_waiver/new_over 的报告自动填 "
                                   "target/old/new（路径或 `-` 读 stdin；"
                                   "task-runtime-cli-contracts AC2）")
    waive_parser.add_argument("--reason", required=True, help="单行理由（非空）")
    waive_parser.add_argument("--approver", default=None, help="审批者指纹（缺省当前 agent）")
    waive_parser.add_argument("--expires-at", dest="expires_at", default=None,
                              help="过期 ISO 时间戳；缺省永不过期")
    waive_parser.add_argument("--evidence", default=None, help="证据（commit sha / 链接）")
    waive_parser.set_defaults(func=_cmd_policy_waive)

    waivers_parser = sub.add_parser(
        "waivers",
        help="列出 waiver（缺省 active；--audit 含 expired/revoked）")
    waivers_parser.add_argument(
        "--audit", action="store_true", help="列出全部 waiver（含过期/撤销）")
    waivers_parser.add_argument("--json", action="store_true", help="输出 JSON")
    waivers_parser.set_defaults(func=_cmd_policy_waivers)


def _cmd_policy_waive(args: argparse.Namespace) -> tuple[dict, int]:
    """``policy waive``：登记一条放宽 waiver，返回 waiver id 供下游通道引用。

    ``--from-report``（task-runtime-cli-contracts AC2）：读 census/verify 报告
    （路径或 ``-`` 即 stdin），从 ``requires_waiver`` / ``new_over`` 自动填
    target/old/new 逐条登记；同一报告重复执行幂等（同 kind+target+old+new 的
    active waiver 已存在即跳过）；报告缺字段给结构化错误。
    """
    orchd_dir = _orchd_dir()
    from_report = getattr(args, "from_report", None)
    if from_report is None:
        if not args.target:
            raise _usage_error("--target 必填（或改用 --from-report 从报告自动填充）")
        waiver = policy.grant(
            orchd_dir,
            kind=args.kind,
            target=args.target,
            old=args.old,
            new=args.new,
            reason=args.reason,
            approver=args.approver,
            expires_at=args.expires_at,
            evidence=args.evidence,
        )
        return {"ok": True, "waiver_id": waiver.waiver_id, "kind": waiver.kind,
                "expires_at": waiver.expires_at}, 0

    # --from-report 模式：报告 → 请求明细 → 逐条登记（幂等去重）
    if from_report == "-":
        import json as _json
        import sys as _sys

        report = _json.loads(_sys.stdin.read())
    else:
        import json as _json

        report = _json.loads(Path(from_report).read_text(encoding="utf-8"))
    from orchd.policy.waivers import waiver_requests_from_report

    requests = waiver_requests_from_report(report)
    existing = {
        (w.kind, w.target, repr(w.old), repr(w.new))
        for w in policy.list_all(orchd_dir)
    }
    granted: list[dict] = []
    skipped: list[dict] = []
    for request in requests:
        signature = (args.kind, request["target"],
                     repr(request["old"]), repr(request["new"]))
        if signature in existing:
            skipped.append({**request, "skipped": "already_waived"})
            continue
        waiver = policy.grant(
            orchd_dir,
            kind=args.kind,
            target=request["target"],
            old=request["old"],
            new=request["new"],
            reason=f"{args.reason}（--from-report：{request['raw']}）",
            approver=args.approver,
            expires_at=args.expires_at,
            evidence=args.evidence,
        )
        existing.add(signature)
        granted.append({
            "waiver_id": waiver.waiver_id,
            "target": waiver.target,
            "old": waiver.old,
            "new": waiver.new,
        })
    return {
        "ok": True,
        "kind": args.kind,
        "count": len(granted) + len(skipped),
        "granted": granted,
        "skipped": skipped,
    }, 0


def _usage_error(message: str) -> OrchdError:
    """waive 参数缺失的结构化错误（E007 载荷，供信封与 --response-file 捕获）。"""
    return OrchdError(ErrorCode.E007, f"waive_usage: {message}", [{"field": "target"}])


def _cmd_policy_waivers(args: argparse.Namespace) -> tuple[dict, int] | None:
    """``policy waivers``：缺省只列 active；``--audit`` 全量。"""
    all_waivers = policy.list_all(_orchd_dir())
    if not args.audit:
        rows = policy.list_active(_orchd_dir())
    else:
        rows = all_waivers
    if getattr(args, "json", False):
        from dataclasses import asdict

        return {
            "ok": True,
            "count": len(rows),
            "waivers": [asdict(w) for w in rows],
        }, 0
    if not rows:
        print("（无 waiver）")
        return None
    print(f"{'id':<16}{'kind':<22}{'status':<10}expires")
    now = None
    for w in rows:
        if not args.audit:
            status = "active"
        else:
            from orchd.policy.waivers import _is_expired
            from datetime import datetime, timezone

            now = now or datetime.now(timezone.utc)
            if w.revoked:
                status = "revoked"
            elif _is_expired(w.expires_at, now):
                status = "expired"
            else:
                status = "active"
        print(f"{w.waiver_id:<16}{w.kind:<22}{status:<10}{w.expires_at or '-'}")
    return None
