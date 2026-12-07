"""misc.evidence —— 自 ``orchd/cli/commands/misc.py`` 拆出。

全量回归证据与 CI 记录（full-regression / ci-record）。

纯搬移（W6-C7）：函数体逐字保留，仅 import 头与落点变化。
"""

from __future__ import annotations

from orchd.names import (
    FULL_REGRESSION_FILE,
)


import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

def _write_regression_evidence(
    project_root: Path,
    *,
    last_pass_commit: str,
    command: str,
    passed_at: str | None = None,
) -> Path:
    """纯写盘：把一次**真跑过的全量回归**通过证据写到 ``.orchd/_full_regression.json``。

    证据已出库（design D5 / task-release-evidence-digest）：文件由 ``.gitignore``
    忽略，本函数只写盘、不提交；门禁按 ``code_digest`` + 祖先判定覆盖，元数据提交
    不再使证据失效。CI / 异机可经 ``ORCHD_FULL_REGRESSION_EVIDENCE`` 指向 artifact。

    调用方负责保证 ``last_pass_commit`` 对应的运行是全量等价且零失败——本函数
    不校验、不猜，避免把子集运行写成「全量已过」。返回写入路径；payload 字段与
    ``full-regression`` 命令保持同源。
    """
    from datetime import datetime, timezone

    from orchd import facts as facts_mod
    from orchd.ledger import _write_text_atomic

    payload = {
        "last_pass_commit": last_pass_commit,
        # task-facts-single-source（设计 §5.1 ㊺）：回归证据绑定**代码树 digest** 而非
        # 裸 commit sha ——纯元数据提交（.orchd/ / changelog.d/ / docs/_generated/）不再
        # 使证据失效；判据由 orchd/facts.py 统一给出（此处只落输入）。
        "code_digest": facts_mod.code_digest(project_root),
        "passed_at": passed_at or datetime.now(timezone.utc).isoformat(
            timespec="seconds"),
        "command": command,
    }
    path = project_root / ".orchd" / FULL_REGRESSION_FILE
    path.parent.mkdir(exist_ok=True)
    _write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2))
    return path


def _commit_regression_evidence(project_root: Path) -> dict:
    """**已停用**：证据出库后不再有任何自动提交路径（保留符号供契约面过渡）。

    design D5 / task-release-evidence-digest 删除了「全量通过就把证据提交进
    default 分支」的旧行为：证据文件被 ``.gitignore`` 忽略，提交它只会把 HEAD
    推过 ``last_pass_commit``（旧门禁据此判红）。现在写盘即完成，不再调用本函数。
    """
    return {
        "performed": False,
        "reason": "evidence_out_of_repo",
        "hint": "证据已出库：仅写盘，不再自动提交（design D5）",
    }


# 「按设计就不提交」的降级原因（不发假绿告警）；不在此列且 performed=false 即
# 意味着证据没进 HEAD，而命令仍回 ok=true——发版门只剩 stdout 一个出口。
_EVIDENCE_NONCOMMIT_OK = frozenset({
    "not_on_main", "detached_head", "no_changes", "not_a_git_repo", "git_unavailable",
})


def _warn_evidence_not_committed(commit_result: dict) -> None:
    """把「全量通过但证据未入库」打到 stderr（stdout 仍是纯 JSON 契约）。"""
    _reconfigure = getattr(sys.stderr, "reconfigure", None)
    if callable(_reconfigure):
        try:
            _reconfigure(encoding="utf-8")
        except (AttributeError, ValueError, OSError):
            pass
    try:
        print(
            f"orchd ▸ [full-regression] 全量通过但回归证据未入库"
            f"（commit.reason={commit_result.get('reason')!r}）：HEAD 上仍是上一版 "
            f"last_pass_commit，sync_orchd_core.sh 的发版覆盖检查会据旧值判定；"
            f"判语全文见响应 commit.message。",
            file=sys.stderr)
    except Exception:
        pass


def _cmd_full_regression(args) -> tuple[dict, int]:
    """跑全量 pytest 并通过后写 .orchd/_full_regression.json（task-full-regression-gate-r2）。

    全量回归通过 → 记录 last_pass_commit=当前 HEAD + passed_at；失败不写通过标记、
    返回非零退出码（供 sync_orchd_core.sh 发版前检查消费）。

    test-suite-slim §5.3 修复三处缺陷：
    - Python 解释器路径反斜杠转正斜杠，避免 Git Bash 双引号内反斜杠被当转义符吞掉（嵌套引号 bug）；
    - basetemp 落系统临时目录固定子目录（task-release-chain-hardening），不得放项目内：旧版
      ``build/fullreg-basetemp`` 让 ``tmp_path`` 进仓库，canonical root 解析爬到真实 ``.orchd``，
      同命令实测 140 failed；出仓后 0 failed。固定而非 ``$$``：一次一人跑，路径可复用即不复清。
    - 显式 ``-c pyproject.toml`` 确保读到 addopts 的 ``-n auto --dist=loadscope``
      并行配置，不依赖 shell cwd 推断 rootdir。
    - 显式 ``-n 8 --max-worker-restart=5``（task-suite-slow-guard，对齐
      design/full-regression-parallel-crash-fix-20260830.md §三B/C）：addopts 的
      ``-n auto`` 在本机起 16 worker，Windows 文件系统竞争下单次 git 操作可被拖过
      超时且历史上批量 worker down 挂死；回归是独占通道，固定 8 worker + 崩溃自愈。
      命令行参数后于 ini addopts 生效，故 ``-n 8`` 覆盖 ``-n auto``。
      ``ORCHD_PYTEST_WORKERS`` 可显式降到 4（Windows 高并发仍偶发 worker down 时）。
    """
    import subprocess
    import time
    from orchd.guards.release_policy import pytest_workers
    from orchd.subproc import run_shell
    from orchd.gitops_ops import (
        verify_output_summary as _verify_output_summary,
    )
    project_root = Path(args.path).resolve() if args.path else Path.cwd()
    # basetemp 出仓到系统临时目录（task-release-chain-hardening）：若落在项目内，
    # pytest tmp_path 进入仓库会污染 canonical root 解析（实测 140 failed）。
    basetemp = Path(tempfile.gettempdir()) / "orchd-fullreg-basetemp"
    # 固定路径可复用 ⇒ 跨轮累积（v1.6.8 实测累积 34,404 子目录 / 415MB，建 tmp_path
    # 与 conftest 清理都要穿一遍，单轮 ~15min → >30min）。故起跑前整树清空，保留
    # 「固定路径、不进仓、一次一人跑」语义，只去掉累积。
    # 但测试进程内调用与被测全量回归共用同一路径：嵌套调用若也清树会把外层 tmp_path 删光
    # （v1.6.8 实测 22 failed）⇒ pytest 上下文（PYTEST_CURRENT_TEST）只建目录不清空。
    if basetemp.exists() and "PYTEST_CURRENT_TEST" not in os.environ:
        import shutil as _shutil

        _shutil.rmtree(basetemp, ignore_errors=True)
    basetemp.mkdir(parents=True, exist_ok=True)
    # Git Bash 双引号内反斜杠会被当转义符；统一正斜杠（POSIX 路径本无反斜杠，无副作用）
    py = sys.executable.replace("\\", "/")
    basetemp_arg = str(basetemp).replace("\\", "/")
    reg_cmd = (
        f'"{py}" -m pytest tests/ -q -c pyproject.toml '
        f'-m "not slow" --basetemp={basetemp_arg} -n {pytest_workers()} --max-worker-restart=5'
    )
    if sys.platform == "win32":
        # cmd 的引号启发式：命令行以引号开头且含多对引号时，首尾一对被当外层剥掉 ⇒
        # `"<带空格的 py>" ... -m "not slow"` 被拆成 `C:/Users/.../User`（实测 rc=1、
        # 0.0s）。前置 `call` 使其不再以引号开头；call 不在 subproc 的 quoting-builtin
        # 回落名单，仍走 cmd 快速通道。POSIX 侧 bash 本就能处理多对引号，不加前缀。
        reg_cmd = "call " + reg_cmd
    reg_started = time.monotonic()
    # 预算（发版门禁单次预算，非测试自身超时；超时仍显式失败不留假绿）。
    # 2026-09-22：旧 600s < 16 worker 实测 528~646s，M1 冻结从未盖章 ⇒ 抬至 2.5x。
    # 2026-12-04：规模 10,925 条、干净 basetemp + 8 worker 实测 27~30 分钟，1500/1800
    # 两档连续被打爆（第三次已是每轮清空 basetemp）⇒ 单轮本身就慢。两道收口：
    # ① 门禁只跑常规集 `-m "not slow"`（40 条分钟级长尾仍可 `pytest -m slow` 单跑）；
    # ② 预算 1800 → 2700，按全量实测给 1.5x 余量。
    regression_budget = 2700
    try:
        reg_result = run_shell(reg_cmd, str(project_root), regression_budget)
    except subprocess.TimeoutExpired:
        reg_elapsed = round(time.monotonic() - reg_started, 1)
        return {
            "ok": False,
            "code": "full_regression_timeout",
            "message": f"全量回归超时（{regression_budget}s）after {reg_elapsed}s",
        }, 1
    reg_elapsed = round(time.monotonic() - reg_started, 1)
    if reg_result.returncode != 0:
        # task-recycle-observability：失败透传 output_summary（与
        # onboard/lifecycle/regression.py 同源复用 _verify_output_summary）——
        #此前仅 exit code，失败原因须另跑全量才可见。
        return {
            "ok": False,
            "code": "full_regression_failed",
            "message": f"exit code {reg_result.returncode} after {reg_elapsed}s",
            "details": {
                "returncode": reg_result.returncode,
                "elapsed_seconds": reg_elapsed,
                "output_summary": _verify_output_summary(
                    reg_result.stdout, reg_result.stderr),
            },
        }, 1
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(project_root),
        capture_output=True, encoding="utf-8", errors="replace",
    ).stdout.strip()
    evidence_path = _write_regression_evidence(
        project_root,
        last_pass_commit=head,
        command=(
            "python -m pytest tests/ -q -c pyproject.toml "
            f'-m "not slow" -n {pytest_workers()} --max-worker-restart=5'
        ),
    )
    response = {
        "ok": True,
        "last_pass_commit": head,
        "elapsed_seconds": reg_elapsed,
        "output_summary": _verify_output_summary(
            reg_result.stdout, reg_result.stderr),
        "note": f"已写入 {evidence_path}（证据出库：不自动提交）",
        # task-milestone-check-gate：本次记录是 M1（单机内核冻结）B 组判据的输入，
        # 刷新后可直接查门禁（避免"刷了记录却不知道下一步判什么"）。
        "milestone_gate": "python .orchd/__main__.py milestone-check freeze",
    }
    return response, 0


def _cmd_ci_record(args) -> tuple[dict, int]:
    """把当前 HEAD 的**远端 CI 结论**写入 .orchd/_full_regression.json（卡 A）。

    task-ci-evidence-authority：里程碑 F1 此前只认本地 ``last_pass_commit``，于是
    「本地绿 + 提交未推 + CI 停在旧 HEAD」也能盖章。本命令提供远端权威字段的**唯一写入口**：
    结论一律来自 ``gh run list --commit <HEAD>``，不接受手工值；写入是「读-改-写 + 原子替换」
    且保留既有字段（不覆盖 ``last_pass_commit`` / ``last_done_run``）。

    非零退出的三类（均**不写半截字段**）：gh 缺失、查询失败（网络/未登录/非仓库）、
    该 HEAD 尚无 CI run 或 run 未完成。判据侧对缺字段是 fail-closed（nil 即 not_ready），
    故本命令绝不落一个「看起来有值实则未验证」的记录。

    CLI 参数: args.path（项目根，默认 cwd）。
    返回: (结构化结果, 退出码)；成功 ``{"ok": True, ci_head_sha, ci_run_id,
    ci_conclusion, ci_recorded_at, note, milestone_gate}``。
    """
    import json as _json
    import shutil as _shutil
    import subprocess
    from datetime import datetime, timezone

    from orchd.ledger import _write_text_atomic

    project_root = Path(args.path).resolve() if args.path else Path.cwd()
    orchd_dir = project_root / ".orchd"
    if _shutil.which("gh") is None:
        return {
            "ok": False,
            "code": "gh_unavailable",
            "message": "未找到 gh CLI——远端 CI 结论的唯一权威来源",
            "hint": "安装 GitHub CLI 并 gh auth login 后重试；本字段不接受手工值",
        }, 1
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(project_root),
        capture_output=True, encoding="utf-8", errors="replace",
    )
    if head.returncode != 0:
        return {
            "ok": False,
            "code": "head_unresolved",
            "message": (head.stderr or "").strip()[:200] or "git rev-parse HEAD 失败",
        }, 1
    sha = (head.stdout or "").strip()
    try:
        proc = subprocess.run(
            ["gh", "run", "list", "--commit", sha, "--limit", "1",
             "--json", "databaseId,conclusion,status,headSha"],
            cwd=str(project_root), capture_output=True, encoding="utf-8",
            errors="replace", timeout=60,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError) as exc:
        return {
            "ok": False, "code": "ci_query_failed",
            "message": f"{type(exc).__name__}: {exc}",
            "hint": "网络/gh 会话不可用时不落记录：缺 ci 字段时 F1 判 not_ready（fail-closed）",
        }, 1
    if proc.returncode != 0:
        return {
            "ok": False, "code": "ci_query_failed",
            "message": (proc.stderr or "").strip()[:200] or "gh run list 失败",
        }, 1
    try:
        runs = _json.loads(proc.stdout or "[]")
    except ValueError:
        return {
            "ok": False, "code": "ci_query_failed",
            "message": "gh run list 输出不是 JSON",
        }, 1
    if not runs:
        return {
            "ok": False, "code": "ci_run_not_found", "ci_head_sha": sha,
            "hint": "该 HEAD 尚无 CI run：确认已推送到上游且 workflow 已触发",
        }, 1
    run = runs[0]
    if str(run.get("status") or "") != "completed":
        return {
            "ok": False, "code": "ci_run_incomplete", "ci_head_sha": sha,
            "status": run.get("status"),
            "hint": "CI 仍在跑：等该 HEAD 的 run 结束后重跑 ci-record（不落半截字段）",
        }, 1
    path = orchd_dir / FULL_REGRESSION_FILE
    # task-facts-single-source：回归证据已降级为 L0 事实层**输入**，读取统一走
    # orchd.facts.read_input（本命令只做「读-改-写 + 原子替换」，不另立读取口径）。
    from orchd import facts as facts_mod

    data: dict[str, Any] = facts_mod.read_input(orchd_dir, "regression") or {}
    recorded_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    data.update({
        "ci_head_sha": sha,
        "ci_run_id": run.get("databaseId"),
        "ci_conclusion": run.get("conclusion"),
        "ci_recorded_at": recorded_at,
    })
    orchd_dir.mkdir(exist_ok=True)
    _write_text_atomic(path, _json.dumps(data, ensure_ascii=False, indent=2))
    return {
        "ok": True,
        "ci_head_sha": sha,
        "ci_run_id": run.get("databaseId"),
        "ci_conclusion": run.get("conclusion"),
        "ci_recorded_at": recorded_at,
        "note": f"已写入 {path}",
        "milestone_gate": "python .orchd/__main__.py milestone-check split-ready",
    }, 0
