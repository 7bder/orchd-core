"""Orchd CLI 路由：入口 + 辅助。

迁移自 orchd/cli.py（task-split-cli-init-skeleton）：
  - main: CLI 入口
  - _load_tasks: 加载 master 并返回 (tasks, orchd_dir, master)
  - _maybe_archive_ideas: 任务进入终态后触发 IDEAS 归档
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from orchd import __version__
from orchd.constants import ORCHD_TEST_STORE_ENV
from orchd.errors import ErrorCode, OrchdError, to_json_response

# 从同模块子包导入
from orchd.cli.skeleton import (
    _cli_skeleton,
    _output,
    _fix_windows_console_encoding,
)
from orchd.cli.identity import (
    _auto_inject_session_id,
    _resolve_agent_id,
    _require_agent_id,
    _detect_claim_role,
    _identity_warning,
    _is_fingerprint_agent_id,
    _current_task_from_branch,
    _session_collision_warning,
    _session_collision_warn_dict,
    record_session_command,
)
# 3a 收尾（task-split-cli-remove-legacy）：从子包导入全部符号，
# 替代原 legacy cli.py importlib 透传段。
from orchd.cli.guidance import (
    _attach_guidance,
    _emit_guidance,
)
from orchd.cli._util import (
    _command_name,
    _find_orchd_dir,
    _flatten_nargs,
    _reject_container_root_cwd,
    _resolve_text_arg,
)
from orchd.cli.parser import (
    _build_parser,
)
from orchd.cli import envelope as _envelope
from orchd.cli.commands.workflow import (
    _cmd_claim,
    _cmd_done,
    _cmd_request,
    _cmd_review,
    claim_preview,
)
from orchd.cli.commands.control import (
    _cmd_amend,
    _cmd_force_status,
    _cmd_merge_ack,
    _cmd_retract,
)
from orchd.cli.commands.query import (
    _cmd_doctor,
    _cmd_pool,
    _cmd_status,
    _cmd_watchdog,
)
from orchd.cli.commands.init import (
    _cmd_bootstrap,
    _cmd_init,
    _cmd_validate,
)
# W6-C7：misc 已子包化为 orchd/cli/commands/misc/（入口纯重导出），本导入路径不变
from orchd.cli.commands.misc import (
    _cmd_context_digest,
    _cmd_full_regression,
    _cmd_intake,
    _cmd_layout_migrate,
    _cmd_roadmap_land,
)
from orchd.cli.commands.ideas import (
    _cmd_idea_confirm,
    _cmd_idea_close,
    _cmd_idea_propose,
    _cmd_ideas_archive,
)
from orchd.cli.commands.session import (
    _cmd_session_current,
    _cmd_session_end,
    _cmd_session_start,
)
from orchd.cli.commands.lessons import (
    _cmd_lesson_add,
    _cmd_lesson_archive,
    _cmd_lesson_list,
    _cmd_lesson_report,
    _cmd_lesson_resolve,
    _cmd_lesson_review,
    _cmd_lesson_show,
    _cmd_lesson_stage,
)



# 从 _util.py 重新导出（打破 commands -> __init__ 循环依赖）
from orchd.cli._util import (
    _load_tasks,
    _maybe_archive_ideas,
)


def _init_guide_routing_best_effort() -> None:
    """初始化引导路由缓存（task-guide-routing-meta）。

    - 找到 .orchd 且含 rules/ → 加载宿主规则路由；
    - .orchd 缺失 → 空降级（bootstrap 形态，输出本就无 read）；
    - rules/ 缺失 → 已有缓存保留（fixture 极简项目与 legacy 并存）；缓存未初始化时写空降级缓存；
    - front-matter 损坏（ValueError 点名文件）→ 直接抛出（fail-closed：
      坏元数据静默丢路由比崩更糟，文件名行号随异常给出）。
    其他异常 → 空降级（启动优先；结构问题由合入门禁拦截）。
    """
    from orchd.guide import init_routing

    try:
        try:
            orchd_dir = _find_orchd_dir()
        except Exception:
            orchd_dir = None
        init_routing(orchd_dir, Path.cwd())
    except ValueError:
        raise
    except Exception:
        try:
            init_routing(None)
        except Exception:
            pass


# E007 信封 argv 脱敏上限（task-pass9-cli-envelope-hygiene，pass9 F16）：
# 命令行传入的密钥会随信封进入被捕获的日志——条数与总长双上限截断，
# 截断以 marker 留痕，保留排障可用性（子命令与参数形态可见）。
_E007_ARGV_MAX_ITEMS = 8
_E007_ARGV_MAX_CHARS = 200
_E007_ARGV_TRUNCATED = "…(truncated)"


def _redact_argv(argv: list[str]) -> list[str]:
    total = 0
    redacted: list[str] = []
    for arg in argv[:_E007_ARGV_MAX_ITEMS]:
        if total + len(arg) > _E007_ARGV_MAX_CHARS:
            redacted.append(_E007_ARGV_TRUNCATED)
            return redacted
        redacted.append(arg)
        total += len(arg)
    if len(argv) > _E007_ARGV_MAX_ITEMS:
        redacted.append(_E007_ARGV_TRUNCATED)
    return redacted


# ------------------------------------------------------------------
# task-test-store-isolation-guard（批次 3b）：测试会话写命令 fail-fast。
# ------------------------------------------------------------------
# ORCHD_TEST_STORE=1（tests/conftest.py 会话 fixture 以非 monkeypatch 方式安装）时，
# 若命令解析出的账本根**不在系统临时目录下**，说明测试隔离已失效（典型：用例调
# monkeypatch.undo() 连带撤掉 conftest 的 cwd 隔离）——此时**写命令**一律拒绝，防静默
# 污染真实主工作树的共享账本 / _master.json。只读命令放行；判定 fail-closed（不在只读
# 白名单即视为写命令）。路径判定失败 best-effort 放行，不误伤正常会话。
_READ_ONLY_COMMANDS = frozenset({
    "status", "show", "pool", "watchdog", "doctor", "validate",
    "request", "context-digest", "check", "ideas-list",
    "session-current", "lesson-list", "lesson-show",
})


def _is_within(path: Path, root: Path) -> bool:
    try:
        resolved = path.resolve()
        root_resolved = root.resolve()
    except Exception:
        return True  # 判定失败 best-effort 放行（不误伤正常会话）
    return resolved == root_resolved or root_resolved in resolved.parents


def _guard_test_store(command: str) -> None:
    """测试会话（ORCHD_TEST_STORE=1）下，写命令禁指向非临时目录的账本根。"""
    if os.environ.get(ORCHD_TEST_STORE_ENV) != "1":
        return
    if command in _READ_ONLY_COMMANDS:
        return
    from orchd.ledger import resolve_store_dir

    orchd_dir = _find_orchd_dir()
    if orchd_dir is None:
        return
    store_root = Path(resolve_store_dir(orchd_dir))
    temp_root = Path(tempfile.gettempdir())
    if _is_within(store_root, temp_root):
        return
    raise OrchdError(
        ErrorCode.E036,
        "test_store_guard: 测试会话（ORCHD_TEST_STORE=1）下写命令拒绝指向非临时目录的"
        "账本根（疑似测试隔离失效，防污染真实主工作树共享账本 / _master.json）",
        [{
            "command": command,
            "store_root": str(store_root),
            "temp_root": str(temp_root),
            "hint": ("用例若调用 monkeypatch.undo() 会连带撤掉 conftest 的 cwd 隔离；"
                     "请改用精确 setattr 单点还原（勿整体 undo()），或对被隔离的写命令"
                     "打 uses_real_cwd 标记并注明理由"),
        }],
    )


def _emit_usage_error(
    exc: _envelope.UsageError,
    parser: Any,
    eff_argv: list[str],
) -> int:
    """argparse 用法错误：细分 reason + 修复建议，stdout 保持 JSON（exit 2）。"""
    from orchd.guide import attach_error_guidance

    raw_argv = _redact_argv(eff_argv)
    # 子命令只认解析器 choices 命中的 token；不把选项取值（如 --guidance bogus）当命令。
    sub = _envelope.detect_subcommand(raw_argv, parser)
    resp: dict[str, Any] = _envelope.usage_error_payload(
        message=exc.message,
        argv=raw_argv,
        parser=parser,
        subcommand=sub,
    )
    resp = attach_error_guidance(resp, "E007", _find_orchd_dir())
    if _envelope.requested_in_argv(eff_argv):
        # --json 显式请求意图：用法错误同样走统一信封（ok=false / code=E007）
        resp = _envelope.build(sub or "cli", resp, exit_code=2)
    _output(resp)
    _emit_guidance(resp)
    return 2


def _write_response_file(args: argparse.Namespace, data: Any) -> None:
    """``--response-file``：最终响应 JSON 原子落盘（task-runtime-cli-contracts AC1）。

    done 的响应在长流水线里可能因外层 shell/tool 超时丢失（stdout 不可回放）；
    本函数在 main() 组装完最终载荷（含 guidance 附着 / 信封包装，成功与结构化
    失败路径同源）后，把**与 stdout 逐字段一致**的 JSON 原子写入指定路径：
    UTF-8、LF 行尾（``newline="\\n"`` 压平 Windows CRLF）、走统一
    ``_write_text_atomic`` 入口。仅注册了 ``--response-file`` 的命令（当前 done）
    会携带该属性，其余命令 ``getattr`` 得 ``None`` 零开销跳过。
    """
    from orchd.ledger import _write_text_atomic
    path_value = getattr(args, "response_file", None)
    if not path_value:
        return
    target = Path(path_value)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    _write_text_atomic(target, text)


def main(argv: list[str] | None = None) -> int:
    """CLI 入口。返回 exit code。

    命令处理函数可返回 dict（自动 JSON 输出，exit code 0）或
    ``(dict, exit_code)`` 元组（JSON 输出 + 自定义 exit code），
    例如 watchdog 在检测到僵死任务时返回 ``(result, 1)``。

    stdout 恒为纯 JSON 契约（task-cli-json-error-envelope）：裸跑无子命令时
    help 改写 stderr；非法/缺参时捕获 argparse 的 SystemExit，在 stderr 保留
    argparse 原文的同时向 stdout 输出 E007 JSON 错误封套（exit code 保持 2）。
    ``--help`` / ``--version`` 的 SystemExit(0) 原样放行（显式请求，既有测试
    以 stdout 承载其输出）。
    """
    _fix_windows_console_encoding()
    eff_argv = list(argv) if argv is not None else list(sys.argv[1:])
    # 身份注入来源必须可区分：``session`` 生命周期命令观测宿主**真实**注入值，
    # 不使用引擎的 TRAE 旧会话码兜底（``ICUBE_CODEMAIN_SESSION`` 搬运）。
    # 否则 ``session start --adopt`` 在 TRAE 宿主上会把被搬运的项目级码当成
    # 「宿主已注入的 token」，按 malformed 报错——同一用例 CI 绿、宿主红。
    if not eff_argv or eff_argv[0] != "session":
        _auto_inject_session_id()
    _init_guide_routing_best_effort()
    parser = _build_parser()
    parser.orchd_argv = eff_argv
    try:
        args = parser.parse_args(argv)
    except _envelope.UsageError as exc:
        # task-cli-contract-envelope AC2：用法错误细分为 unknown_flag /
        # unknown_value / missing_required，附 did_you_mean 与 fix_command；
        # stderr 已由 argparse 钩子保留原文。
        return _emit_usage_error(exc, parser, eff_argv)
    except SystemExit as exc:
        # task-cli-json-error-envelope AC2：argparse 的 error() 已把 usage/error
        # 写入 stderr（原文保留）；这里补 stdout 的 JSON 错误封套，退出码沿用 2。
        # SystemExit(0) 是 --help/--version 的正常出口，原样放行。
        code = exc.code if isinstance(exc.code, int) else 2
        if code == 0:
            raise
        from orchd.guide import _ENTRY_CMD, attach_error_guidance

        # invalid_usage 分流（task-e007-invalid-usage-split）：argparse 封套带
        # reason + 子命令感知的 --help hint（沿 restore 站点的 hint 惯例），供
        # attach_error_guidance 把恢复面分流到 usage 面——不得套状态机模板
        # （占位符外漏 + 指错文档）。子命令取本次调用 argv（直调 main([...]) 时
        # sys.argv 是宿主进程的，不得用），首个非旗标 token。
        raw_argv = _redact_argv(eff_argv)
        sub = next(
            (a for a in raw_argv
             if isinstance(a, str) and not a.startswith("-")
             and a != _E007_ARGV_TRUNCATED),
            "",
        )
        usage_hint = (
            f"参数非法或缺参：先看 `{_ENTRY_CMD} {sub} --help` 合法参数面"
            f"（stderr 已保留 argparse 原文），再重组命令" if sub else
            f"参数非法或缺参：先看 `{_ENTRY_CMD} --help`"
            f"（stderr 已保留 argparse 原文），再重组命令"
        )
        resp: dict[str, Any] = {
            "error": {
                "code": "E007",
                "message": "invalid_usage: argparse 解析失败（非法参数或缺少必需参数）",
                "details": [{"exit_code": code, "argv": raw_argv,
                             "reason": "invalid_usage", "hint": usage_hint}],
            }
        }
        resp = attach_error_guidance(resp, "E007", _find_orchd_dir())
        _output(resp)
        _emit_guidance(resp)
        return 2

    if not hasattr(args, "func"):
        # task-cli-json-error-envelope AC1：裸跑无子命令——help 改写 stderr，
        # stdout 不再混入非 JSON（退出码保持 2）。
        parser.print_help(sys.stderr)
        return 2

    command = _command_name(args)
    try:
        _reject_container_root_cwd()   # 纪律护栏：容器根拒绝（E036）
        _guard_test_store(command)     # 纪律护栏：测试会话写命令禁指向真实账本（E036）
        try:
            # 会话命令记录（task-ref-tx-hook-cost）：E035 colliding_command
            # 数据源；best-effort，不阻断主流程。
            record_session_command(_find_orchd_dir(), command)
        except Exception:
            pass
        result = args.func(args)
        if result is None:
            return 0
        json_envelope = _envelope.requested(args)
        # 支持命令返回 (dict, exit_code) 元组
        if isinstance(result, tuple):
            data, code = result
            data = _attach_guidance(data, command, guidance_mode=getattr(args, "guidance", "slim"))
            if json_envelope:
                data = _envelope.build(command, data, exit_code=code)
            _write_response_file(args, data)
            _output(data)
            _emit_guidance(data)
            return code
        data = _attach_guidance(result, command, guidance_mode=getattr(args, "guidance", "slim"))
        # task-cli-exit-honesty：软失败必须体现在退出码——顶层含 error 键的
        # 纯 dict 响应（如 request E032 拒绝、retract 用法错误）此前恒返回 0，
        # 下游脚本只读退出码即静默失败（E-13）。成功响应无顶层 error 键
        # （check 命令的 error 嵌在 checks 条目内，不触发本规则）。
        failed = isinstance(data, dict) and "error" in data
        # task-cli-contract-envelope AC1：--json 显式请求时统一信封（data 保留原载荷，
        # 旧消费者字段不删；信封外层增加 schema_version/ok/code/action/warnings/next_action）。
        if json_envelope:
            data = _envelope.build(command, data, exit_code=1 if failed else 0)
        _write_response_file(args, data)
        _output(data)
        _emit_guidance(data)
        return 1 if failed else 0
    except OrchdError as exc:
        resp = to_json_response(exc)
        # task-guidance-rule-summary：错误响应也附加恢复指引（只提示不代行）
        from orchd.guide import attach_error_guidance
        resp = attach_error_guidance(resp, exc.code.name, _find_orchd_dir())
        if _envelope.requested(args):
            resp = _envelope.build(_command_name(args), resp, exit_code=1)
        _write_response_file(args, resp)
        _output(resp)
        _emit_guidance(resp)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # P1-6：兜底捕获意外异常，保证 stdout 恒为可解析 JSON
        import traceback
        traceback.print_exc()  # traceback 只进 stderr，不污染 stdout
        # task-pysource-bom-crash：E999 是枚举外兜底码（见 guide/errors.py::
        # OUT_OF_ENUM_CODES），不进 ERROR_GUIDANCE 表；此处内联 guidance，
        # 让 agent 至少拿到 exit_type 与处置方向，而不是只看到一个码。
        resp = {
            "error": {
                "code": "E999",
                "message": f"unexpected_error: {exc}",
                "details": [
                    {
                        "exception": type(exc).__name__,
                        "hint": (
                            "引擎未分类异常：把 stderr 的 traceback 与 command 一并"
                            "附到 issues 报障；重试前先 status 核对本次操作是否已生效。"
                        ),
                    }
                ],
            },
            "guidance": {
                "step": "recover",
                "exit_type": "manual-action",
                "recovery": (
                    "引擎未分类异常：本次操作可能未生效也可能已部分生效——"
                    "先用 status 核对状态，再把 stderr 的 traceback 与 command 报障；"
                    "不要原命令重试。"
                ),
            },
        }
        if _envelope.requested(args):
            resp = _envelope.build(_command_name(args), resp, exit_code=1)
        _write_response_file(args, resp)
        _output(resp)
        _emit_guidance(resp)
        return 1
