"""CLI JSON 契约信封（task-cli-contract-envelope）。

五个主命令（``status`` / ``show`` / ``claim`` / ``done`` / ``review``）在显式
``--json`` 时统一返回稳定信封::

    {"schema_version": 1, "ok": true, "code": "OK", "action": "status",
     "data": {...}, "warnings": [...], "next_action": "..."}

契约要点：

- ``schema_version`` 为整数字面量，信封结构变更时递增；
- ``ok`` 表示命令是否成功（响应含顶层 ``error`` 即 false）；
- ``code`` 成功为 ``"OK"``，失败为错误码字符串（如 ``"E007"``）；
- ``action`` 为命令名（usage 失败时为子命令名或空串）；
- ``data`` 保留命令原始载荷（含 guidance），旧消费者字段一个不删；
- ``warnings`` 恒为列表（缺省空列表），``next_action`` 取载荷
  ``next_action`` 或 guidance 的下一步，缺省 null。

另提供 argparse 用法错误的细分契约（AC2）：``unknown_flag`` /
``unknown_value`` / ``missing_required``，附 ``did_you_mean`` 与
``fix_command``；无法归类时回落 ``invalid_usage``（旧口径）。
"""

from __future__ import annotations

import argparse
import difflib
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = 1

#: 统一信封的五个主命令面
ENVELOPE_COMMANDS = frozenset({"status", "show", "claim", "done", "review"})

#: 成功码（失败时为错误码字符串）
SUCCESS_CODE = "OK"

#: 信封必填字段（golden 契约测试逐项断言）
REQUIRED_FIELDS = (
    "schema_version",
    "ok",
    "code",
    "action",
    "data",
    "warnings",
    "next_action",
)

#: argparse 用法错误细分口径
USAGE_REASONS = ("unknown_flag", "unknown_value", "missing_required", "invalid_usage")


class UsageError(SystemExit):
    """argparse 用法错误。

    继承 ``SystemExit``（code=2）以保持「parse_args 失败即退出」的既有语义——
    ``except SystemExit`` 的旧消费者仍能感知失败；同时承载机器分类所需的原始
    消息与本次 argv，供统一信封输出。
    """

    def __init__(self, message: str, *, argv: Sequence[str] | None = None) -> None:
        super().__init__(2)
        self.message = message
        self.argv = [str(item) for item in (argv or ())]


def requested(args: Any) -> bool:
    """该命令是否请求了信封输出（``--json`` + 命令在白名单内）。"""
    if not bool(getattr(args, "json", False)):
        return False
    command = getattr(args, "command", "") or ""
    return str(command) in ENVELOPE_COMMANDS


def requested_in_argv(argv: Sequence[str]) -> bool:
    """argv 是否显式带 ``--json``（解析失败时仍可判定信封意图）。"""
    return any(str(item) == "--json" for item in argv)


def _next_action(data: Mapping[str, Any]) -> str | None:
    value = data.get("next_action")
    if isinstance(value, str) and value:
        return value
    guidance = data.get("guidance")
    if isinstance(guidance, Mapping):
        for key in ("step", "command", "hint"):
            candidate = guidance.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
    return None


def _task_id_of(data: Mapping[str, Any]) -> str | None:
    """从载荷里提取任务 id（顶层、``task`` 块或其 ``resume`` 子块）。"""
    direct = data.get("task_id")
    if isinstance(direct, str) and direct:
        return direct
    task = data.get("task")
    if isinstance(task, Mapping):
        for key in ("task_id", "id"):
            candidate = task.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
        resume = task.get("resume")
        if isinstance(resume, Mapping):
            nested = resume.get("task_id")
            if isinstance(nested, str) and nested:
                return nested
    return None


def build(
    action: str,
    payload: Any,
    *,
    exit_code: int = 0,
    task_id: str | None = None,
) -> dict[str, Any]:
    """把命令载荷包装成统一信封（幂等：已是信封则原样返回）。"""
    if isinstance(payload, Mapping) and payload.get("schema_version") == SCHEMA_VERSION \
            and all(field in payload for field in REQUIRED_FIELDS):
        return dict(payload)
    data = dict(payload) if isinstance(payload, Mapping) else {"result": payload}
    error = data.get("error")
    ok = not isinstance(error, Mapping)
    error_map = error if isinstance(error, Mapping) else {}
    code = SUCCESS_CODE if ok else str(error_map.get("code") or "E999")
    warnings = data.get("warnings")
    envelope: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "code": code,
        "action": str(action or ""),
        "data": data,
        "warnings": list(warnings) if isinstance(warnings, list) else [],
        "next_action": _next_action(data),
    }
    resolved_task = task_id if isinstance(task_id, str) and task_id else _task_id_of(data)
    if isinstance(resolved_task, str) and resolved_task:
        # status/show 等响应本就带顶层 task_id；信封同样暴露，便于只读消费者
        envelope["task_id"] = resolved_task
    if exit_code:
        envelope["exit_code"] = int(exit_code)
    return envelope


def classify_usage_error(message: str) -> str:
    """把 argparse 的 error() 原文归类到四种 reason。"""
    lowered = (message or "").lower()
    if (
        "invalid choice" in lowered
        or "invalid int value" in lowered
        or "invalid float value" in lowered
        or "expected one argument" in lowered
        or "expected at least one argument" in lowered
        or "not a valid" in lowered
    ):
        return "unknown_value"
    if "the following arguments are required" in lowered or (
        "required" in lowered and "argument" in lowered
    ):
        return "missing_required"
    if "unrecognized arguments" in lowered or "no such option" in lowered:
        return "unknown_flag"
    return "invalid_usage"


def _subparser_action(parser: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    return next(
        (item for item in parser._actions if isinstance(item, argparse._SubParsersAction)),
        None,
    )


def _collect_flags(parser: argparse.ArgumentParser, depth: int = 0) -> set[str]:
    flags = set(getattr(parser, "_option_string_actions", {}))
    action = _subparser_action(parser)
    if action is not None and depth < 2:
        for child in action.choices.values():
            flags |= _collect_flags(child, depth + 1)
    return flags


def candidate_flags(parser: argparse.ArgumentParser, subcommand: str = "") -> list[str]:
    """合法旗标集合：选中的子命令（含二级组）优先，否则全树。"""
    action = _subparser_action(parser)
    if action is not None and subcommand in action.choices:
        flags = _collect_flags(action.choices[subcommand])
        flags |= set(getattr(parser, "_option_string_actions", {}))
        return sorted(flags)
    return sorted(_collect_flags(parser))


def suggest_flags(
    argv: Sequence[str], candidates: Iterable[str], *, limit: int = 3
) -> list[str]:
    """对 argv 中的未知旗标给出最接近的合法旗标（difflib，cutoff 0.6）。"""
    known = set(candidates)
    suggestions: list[str] = []
    for token in argv:
        text = str(token)
        if not text.startswith("-") or text in known:
            continue
        match = difflib.get_close_matches(text, sorted(known), n=1, cutoff=0.6)
        if match and match[0] not in suggestions:
            suggestions.append(match[0])
        if len(suggestions) >= limit:
            break
    return suggestions


def _entry_command() -> str:
    try:
        from orchd.guide import _ENTRY_CMD

        return str(_ENTRY_CMD)
    except Exception:  # 引导面不可用时退回裸命令名（不阻断 CLI）
        return "orchd"


def _option_strings_taking_value(parser: argparse.ArgumentParser) -> set[str]:
    """顶层解析器里需要取值的高层选项（用于跳过它们的值 token）。"""
    out: set[str] = set()
    for action in getattr(parser, "_actions", []):
        if not isinstance(action, argparse._StoreAction):  # noqa: SLF001
            continue
        if action.nargs == 0:
            continue
        out.update(getattr(action, "option_strings", ()) or ())
    return out


def subcommands_of(parser: argparse.ArgumentParser) -> list[str]:
    """顶层子命令名（``dest="command"`` 的 subparsers choices）。"""
    action = _subparser_action(parser)
    if action is None:
        return []
    return [str(name) for name in action.choices]


def detect_subcommand(
    argv: Sequence[str], parser: argparse.ArgumentParser | None = None,
) -> str:
    """从 argv 识别真实子命令；绝不把选项取值（如 ``--guidance bogus``）当命令。

    argparse 失败时无法回读 ``args.command``，这里按「跳过旗标与其取值、首个命中
    解析器 choices 的 token」识别；无法识别时返回空串。
    """
    tokens = [str(item) for item in argv]
    if parser is None:
        return next((t for t in tokens if not t.startswith("-")), "")
    known = set(subcommands_of(parser))
    if not known:
        return ""
    takes_value = _option_strings_taking_value(parser)
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token == "--":
            continue
        if token.startswith("-"):
            if "=" not in token and token in takes_value:
                skip_next = True
            continue
        if token in known:
            return token
    return ""


def fix_command(subcommand: str, suggestions: Sequence[str]) -> str:
    """可直接复制执行的修正命令。

    有近邻建议时给出「子命令 + 建议旗标」；否则回落到该子命令的 ``--help``，
    保证复制执行不会再次落到同一个用法错误。
    """
    entry = _entry_command()
    if suggestions:
        inner = " ".join(filter(None, [subcommand, *suggestions]))
        return f"{entry} {inner}" if inner else f"{entry} --help"
    if subcommand:
        return f"{entry} {subcommand} --help"
    return f"{entry} --help"


def usage_error_payload(
    *,
    message: str,
    argv: Sequence[str],
    parser: argparse.ArgumentParser | None = None,
    subcommand: str = "",
    exit_code: int = 2,
) -> dict[str, Any]:
    """构造细分后的用法错误载荷（details[0] 为机器判据）。"""
    reason = classify_usage_error(message)
    if not subcommand:
        subcommand = detect_subcommand(argv, parser)
    suggestions: list[str] = []
    if parser is not None and reason == "unknown_flag":
        suggestions = suggest_flags(argv, candidate_flags(parser, subcommand))
    hint = (
        f"参数非法（{reason}）：先看 `{_entry_command()} {subcommand} --help` 合法参数面"
        if subcommand
        else f"参数非法（{reason}）：先看 `{_entry_command()} --help` 合法参数面"
    )
    return {
        "error": {
            "code": "E007",
            "message": "invalid_usage: argparse 解析失败（非法参数或缺少必需参数）",
            "details": [{
                "exit_code": exit_code,
                "argv": [str(item) for item in argv],
                "reason": reason,
                "message": message,
                "subcommand": subcommand,
                "did_you_mean": suggestions,
                "fix_command": fix_command(subcommand, suggestions),
                "hint": hint,
            }],
        }
    }
