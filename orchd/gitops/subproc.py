"""orchd/gitops/subproc.py — 子进程失败的结构化描述（单一真源）。

背景（task-materialize-failure-diagnostics，2026-11-14 现场）：

``orchd/review/merge_run.py::_commit_materialize`` 以
``subprocess.run(..., check=True, capture_output=True)`` 提交生成物；失败时异常
上抛到 ``_materialize_error``，而后者只写 ``f"{类型}: {exc}"``。
``CalledProcessError.__str__`` **不含** stderr（捕获结果挂在 ``exc.stderr``），
``TimeoutExpired`` **不含** 实际超时值，于是「hook 拒绝 / 索引锁竞争 / 超时」
三种完全不同的故障在 error JSON 里长得一模一样：

    CalledProcessError: Command '[...]' returned non-zero exit status 1.

现场由此只能盲重试（同一任务连续两次重试，error 字段逐字相同）。本模块把
子进程失败收敛为一处可审计描述，禁止各站点再自拼字符串。

设计约束：
- 只读、纯函数：不做 IO、不改调用方语义；
- stderr/stdout 按行截断 + 总量截断（``truncated`` 标记），避免响应越过
  ``resolve_return_budget``；
- 分类走**规则表**而非散落 if，新增判据只改 :data:`CLASSIFY_RULES`；
- 不吞异常、不改错误码：调用方决定出口（本卡消费方仍是 E007）。
"""

from __future__ import annotations

import subprocess
from typing import Any

#: 单个捕获流的行数上限（与字节预算并行生效，先按行再按字节）。
MAX_CAPTURE_LINES = 20

#: 预算在三个流之间的分配比例（stderr 优先：判据与越界清单都在 stderr）。
_BUDGET_SHARE = (("stderr", 0.6), ("stdout", 0.2), ("cmd", 0.2))


def _budget_bytes() -> int:
    """单条错误详情可用的捕获预算（字节），真源 = ``review.handoff.resolve_return_budget``。

    惰性导入：``orchd.review`` 依赖 ``orchd.gitops``，模块级导入会成环。
    """
    try:
        from orchd.review.handoff import resolve_return_budget

        return max(64, int(resolve_return_budget()))
    except Exception:  # noqa: BLE001 - 预算不可得时退回保守默认（与 handoff 默认一致）
        return 4096


def _clip_bytes(text: str, budget: int) -> tuple[str, bool]:
    """按**字节**预算截断（UTF-8 安全，不产生半个字符），并保留行数上限。"""
    if not text:
        return "", False
    lines = text.splitlines()
    truncated = False
    if len(lines) > MAX_CAPTURE_LINES:
        lines = lines[:MAX_CAPTURE_LINES]
        truncated = True
    clipped = "\n".join(lines)
    encoded = clipped.encode("utf-8")
    if len(encoded) > budget:
        # errors="ignore" 丢弃被截断的半个多字节字符
        clipped = encoded[:budget].decode("utf-8", "ignore")
        truncated = True
    return clipped, truncated

#: 分类规则表：(分类, 判据子串元组)。**顺序即优先级**，判据按小写子串比对。
#: 新增故障类别时在此登记，并同步 tests/test_materialize_diagnostics.py 的正/负控。
CLASSIFY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # pre-commit hook 拒收（E020 产物：判据与越界清单都写在 stderr）。
    ("hook_blocked", ("orchd e020", "out-of-scope", "e020:")),
    # 索引锁竞争（并发 git 进程 / 被强杀残留）。
    ("index_locked", ("index.lock", "unable to create", "file exists")),
    # 无改动可提交：``git commit -- <pathspec>`` 在工作树与 HEAD 一致时 exit 1。
    ("nothing_to_commit", ("nothing added to commit", "no changes added to commit")),
    # 路径不存在 / pathspec 错误。
    ("pathspec_invalid", ("did not match any file", "pathspec")),
)

#: 分类 → 给人看的一句话原因模板（``{detail}`` 由首个判据行填充）。
_CLASS_HUMAN: dict[str, str] = {
    "hook_blocked": "hook 拒收",
    "index_locked": "索引锁竞争",
    "nothing_to_commit": "无改动可提交",
    "pathspec_invalid": "路径/匹配式非法",
    "timeout": "子进程超时",
    "other": "子进程失败",
}


def _as_text(value: Any) -> str:
    """把 ``bytes`` / ``str`` / ``None`` 归一为文本（坏字节替换，不抛）。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def classify(exc: BaseException, stderr_text: str) -> str:
    """按 :data:`CLASSIFY_RULES` 判定故障类别（timeout 优先于文本规则）。"""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "timeout"
    haystack = stderr_text.casefold()
    for name, needles in CLASSIFY_RULES:
        if any(needle in haystack for needle in needles):
            return name
    return "other"


def _first_meaningful_line(text: str) -> str:
    """取首条非空行（判据行），供 ``human_reason`` 拼人可读摘要。"""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def describe_failure(exc: BaseException) -> dict[str, Any]:
    """把子进程失败结构化为可审计字段（唯一实现，禁止各站点自拼）。

    Returns:
        ``git_classification`` / ``git_returncode`` / ``git_stderr`` /
        ``git_cmd`` / ``truncated``；``git_stdout`` 与 ``timeout_s`` 按需出现
        （空值不写入，避免响应出现无意义键）。
    """
    stderr_text = _as_text(getattr(exc, "stderr", None))
    stdout_text = _as_text(getattr(exc, "output", None)) or _as_text(
        getattr(exc, "stdout", None)
    )
    cmd = getattr(exc, "cmd", None)
    if isinstance(cmd, (list, tuple)):
        cmd_text = " ".join(str(part) for part in cmd)
    else:
        cmd_text = _as_text(cmd)

    # AC2：按**字节**预算分配（resolve_return_budget 为真源），三流合计不超预算，
    # 使完整 error 响应不越过既有 return_budget（中文判据场景 1 字符 3 字节，
    # 只按字符截断会实测超 3 倍）。
    budget = _budget_bytes()
    # 预算分两段：捕获三流只拿 70%，余量留给 message/hint 等非捕获字段，
    # 使「完整 error 响应」也落在同一预算内（AC2 原文口径）。
    stream_budget = max(3, int(budget * 0.7))
    stderr_budget = max(1, int(stream_budget * dict(_BUDGET_SHARE)["stderr"]))
    stdout_budget = max(1, int(stream_budget * dict(_BUDGET_SHARE)["stdout"]))
    cmd_budget = max(1, stream_budget - stderr_budget - stdout_budget)

    stderr_clipped, stderr_truncated = _clip_bytes(stderr_text, stderr_budget)
    stdout_clipped, stdout_truncated = _clip_bytes(stdout_text, stdout_budget)
    cmd_clipped, cmd_truncated = _clip_bytes(cmd_text, cmd_budget)

    # 兜底再裁：整数分配 + 行上限可能让合计仍略超 stream_budget（小预算尤甚），
    # 统一从 stderr 尾部回收差额，保证「合计 ≤ 预算」是无条件不变量。
    total = sum(
        len(t.encode("utf-8")) for t in (stderr_clipped, stdout_clipped, cmd_clipped)
    )
    if total > stream_budget:
        overflow = total - stream_budget
        keep = max(0, len(stderr_clipped.encode("utf-8")) - overflow)
        stderr_clipped = stderr_clipped.encode("utf-8")[:keep].decode("utf-8", "ignore")
        stderr_truncated = True

    desc: dict[str, Any] = {
        "git_classification": classify(exc, stderr_text),
        "git_returncode": getattr(exc, "returncode", None),
        "git_stderr": stderr_clipped,
        "git_cmd": cmd_clipped,
        "truncated": bool(stderr_truncated or stdout_truncated or cmd_truncated),
    }
    if stdout_clipped:
        desc["git_stdout"] = stdout_clipped
    if isinstance(exc, subprocess.TimeoutExpired):
        desc["timeout_s"] = getattr(exc, "timeout", None)
    return desc


def human_reason(desc: dict[str, Any]) -> str:
    """把描述压成一句话（进 ``OrchdError.message``，便于人直接看）。"""
    classification = str(desc.get("git_classification") or "other")
    label = _CLASS_HUMAN.get(classification, _CLASS_HUMAN["other"])
    detail = _first_meaningful_line(str(desc.get("git_stderr") or ""))
    if not detail:
        code = desc.get("git_returncode")
        detail = f"exit {code}" if code is not None else ""
    return f"{label}：{detail}" if detail else label


def hint_for(desc: dict[str, Any]) -> str | None:
    """按分类给出可执行修复指引（None 表示沿用调用方既有 hint）。"""
    classification = desc.get("git_classification")
    if classification == "hook_blocked":
        return (
            "提交被 pre-commit hook 拒收：stderr 的越界清单即被拒路径。若属引擎物化"
            "提交，检查 engine_managed_writes 写集是否覆盖该面；人工提交请把路径补进"
            "任务声明（files_to_edit / surface_refresh），不要用 --no-verify 绕过。"
        )
    if classification == "index_locked":
        return (
            "索引锁被占用：先确认无并发 git 进程，再清理残留的 .git/index.lock / "
            ".git/next-index-*.lock（确认无进程持有后可删），然后原样重试。"
        )
    if classification == "nothing_to_commit":
        return (
            "生成物与 HEAD 无差异：materialize 可能是空操作。属预期时可直接重试；"
            "持续出现说明生成器未产出新内容，需检查面配置。"
        )
    if classification == "timeout":
        return (
            "子进程超时：确认是否被并发重活拖慢（hook 解析、杀软扫描）；"
            "必要时提高该站点的写操作超时预算，而不是反复重试。"
        )
    return None
