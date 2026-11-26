"""L0 事实层：``.orchd/_facts.json`` 的**唯一生产入口**（派生投影，task-facts-single-source）。

设计真源：``design/agent-efficiency-redesign-20261110.md`` §5.1 —— 事实层是**派生投影
（projection）**，不是可变存储：

- **唯一写入入口**：只有 :func:`build_facts` 构造事实字典、只有 :func:`refresh_facts`
  整份覆盖写缓存；**不存在可独立写单字段的 API**（无 setter / 无部分更新）。
- **缓存刷新必须整体重算**：:func:`refresh_facts` 先丢弃旧缓存再全量派生，绝不在旧值
  上做增量合并（旧缓存里的额外字段会被整体替换掉）。
- **输入降级为输入**：``_release_state.json`` / ``test_baseline.json`` /
  ``_full_regression.json`` 只由 :func:`read_input` 归一化读取，供事实层聚合；CLI 门禁面
  不再各自读它们做独立判定。
- **``code_digest`` 绑定代码树**（§5.1 ㊺）：git 树对象按 ``DIGEST_EXCLUDES`` 过滤后摘要，
  纯元数据提交（只改 ``.orchd/`` / ``changelog.d/`` / ``docs/_generated/``）不改变
  ``code_digest``，回归证据因此不再失效。
- **``metrics_scope`` 按卡归一化**（task-metrics-per-card）：``metrics`` 是**范围合计**
  （全账本/单卡/批次的总量，兼容面）；批次判定面 ``metrics_scope`` 提供
  ``scope``（mode / task_id / task_ids / unknown_task_ids）+ ``per_task``（逐卡五项）+
  ``summary``（mean / median / p90 / max，缺值卡跳过、无值显式 ``None`` 不伪造 0）。
  ``task_ids``（批次）/ ``task_id``（单卡）二选一；集合外事件不参与聚合。
  :func:`select_task_ids` 是 ``--batch`` / ``--since`` / ``--last`` 的唯一语义入口。

默认不落盘（计算型，沿用 ``orchd/report/resume.py`` 先例）；``--refresh`` 显式落
``.orchd/_facts.json`` 时仅作缓存，键绑 ``code_digest``。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import statistics
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from orchd.constants import (
    ORCHD_FULL_REGRESSION_EVIDENCE_ENV,
    ORCHD_FULL_REGRESSION_FILE_ENV,
)

__all__ = (
    "DIGEST_EXCLUDES",
    "INPUT_FILES",
    "INPUT_KEYS",
    "SCHEMA_VERSION",
    "build_facts",
    "code_digest",
    "facts_path",
    "read_input",
    "refresh_facts",
    "select_task_ids",
)

SCHEMA_VERSION = 1

#: ``code_digest`` 排除的元数据目录（设计 §5.1：纯元数据提交不得使回归证据失效）。
DIGEST_EXCLUDES = (".orchd/", "changelog.d/", "docs/_generated/")

#: 事实层的三份**输入**文件（降级为输入，不再被门禁各自独立判定）。
INPUT_KEYS = ("regression", "release", "baseline")
INPUT_FILES: dict[str, str] = {
    "regression": "_full_regression.json",
    "release": "_release_state.json",
    "baseline": "test_baseline.json",
}

#: 事件类型（与 ``orchd/contracts/events.py`` 同词表；此处只做字符串聚合，不引依赖）。
_EVENT_DONE = "DONE"
_EVENT_AMEND = "AMEND"
_EVENT_REVIEW_SUBMITTED = "REVIEW_SUBMITTED"

_GIT_TIMEOUT = 30


def facts_path(orchd_dir: Path | str) -> Path:
    """事实缓存的落盘路径（派生投影缓存；默认不写）。"""
    return Path(orchd_dir) / "_facts.json"


# ── 输入读取（唯一归一化读取点）────────────────────────────────────────────


def _read_json(path: Path) -> dict[str, Any] | None:
    """读 JSON 对象；缺失/损坏/非对象 → ``None``（调用方显式降级，不猜）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_input(orchd_dir: Path | str, key: str) -> dict[str, Any] | None:
    """读取一份事实输入（``regression`` / ``release`` / ``baseline``）。

    这是三份输入文件的**唯一读取点**：门禁与命令面一律经本函数（或经
    :func:`build_facts` 的归一化视图）取值，不得自行 ``read_text + json.loads``
    做独立判定。

    ``regression`` 支持 CI / 异机发布落点：环境变量
    ``ORCHD_FULL_REGRESSION_EVIDENCE`` 指向下载的 artifact 时优先读它；
    该路径缺失/损坏即视为「无证据」（返回 ``None``，调用方回退全量执行），
    不再偷偷回读仓库内旧文件——避免把远端缺失伪装成本机已覆盖。
    """
    name = INPUT_FILES.get(key)
    if name is None:
        raise KeyError(f"未知的事实输入：{key}（合法：{sorted(INPUT_FILES)}）")
    if key == "regression":
        override = os.environ.get(ORCHD_FULL_REGRESSION_EVIDENCE_ENV) or os.environ.get(
            ORCHD_FULL_REGRESSION_FILE_ENV
        )
        if override:
            return _read_json(Path(override))
    return _read_json(Path(orchd_dir) / name)


# ── code_digest（git 树对象，排除元数据目录）────────────────────────────────


def _git(project_root: Path, *args: str) -> tuple[int, str]:
    """只读 git 调用；git 缺失/超时/非仓库返回 ``(1, "")``（不抛）。"""
    try:
        proc = subprocess.run(
            ["git", *args], cwd=str(project_root), capture_output=True,
            encoding="utf-8", errors="replace", timeout=_GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return proc.returncode, (proc.stdout or "")


def _excluded(rel: str) -> bool:
    """元数据目录过滤（``DIGEST_EXCLUDES`` 为目录前缀语义）。"""
    return any(rel == item.rstrip("/") or rel.startswith(item) for item in DIGEST_EXCLUDES)


def _tree_entries(project_root: Path, revision: str | None) -> list[tuple[str, str]] | None:
    """``git ls-tree -r`` 的 ``(path, blob)``；git 不可用/该 revision 无树 → ``None``。"""
    target = f"{revision}^{{tree}}" if revision else "HEAD^{tree}"
    rc, out = _git(project_root, "ls-tree", "-r", "-z", "--full-tree", target)
    if rc != 0:
        return None
    entries: list[tuple[str, str]] = []
    for item in out.split("\0"):
        if not item.strip():
            continue
        meta, _, path = item.partition("\t")
        parts = meta.split()
        if len(parts) < 3 or not path:
            continue
        entries.append((path, parts[2]))
    return entries


def _walk_entries(project_root: Path) -> list[tuple[str, str]]:
    """无 git 回退：按工作树文件内容摘要（同口径排除元数据目录与 ``.git``）。"""
    entries: list[tuple[str, str]] = []
    for path in sorted(Path(project_root).rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(project_root).as_posix()
        if rel.startswith(".git/") or rel == ".git" or _excluded(rel):
            continue
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append((rel, digest))
    return entries


def code_digest(project_root: Path | str, *, revision: str | None = None) -> str:
    """代码树内容摘要（``sha256:<hex>``），排除 :data:`DIGEST_EXCLUDES`。

    ``revision=None`` 取当前 HEAD 的树对象（纯元数据提交不改变结果）；给出
    ``revision``（如回归证据里的 ``last_pass_commit``）时取该提交的树——这是
    「同一份代码树是否已被回归覆盖」的结构性判据。git 不可用时回退工作树文件摘要。
    """
    root = Path(project_root)
    entries = _tree_entries(root, revision)
    if entries is None:
        if revision:
            # 指定 revision 无法解析（未知 sha / git 不可用）→ 不可判定，返回空串，
            # 绝不回退工作树冒充「该提交的树」（否则会给出假覆盖）。
            return ""
        entries = _walk_entries(root)
    kept = sorted((path, blob) for path, blob in entries if not _excluded(path))
    payload = "\0".join(f"{path}\0{blob}" for path, blob in kept).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _revision(project_root: Path) -> str:
    """当前 HEAD 完整 sha（git 不可用 → 空串，不伪造）。"""
    rc, out = _git(project_root, "rev-parse", "HEAD")
    return out.strip() if rc == 0 else ""


def _upstream(project_root: Path) -> dict[str, Any]:
    """上游现场：追踪分支 + ahead 计数（未设置上游 → ``state=no_upstream``）。"""
    rc, ref = _git(project_root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if rc != 0 or not ref.strip():
        return {"state": "no_upstream", "ref": None, "ahead": None}
    upstream_ref = ref.strip()
    rc_ahead, ahead = _git(project_root, "rev-list", "--count", f"{upstream_ref}..HEAD")
    return {
        "state": "pushed" if ahead.strip() == "0" else "ahead",
        "ref": upstream_ref,
        "ahead": int(ahead.strip()) if rc_ahead == 0 and ahead.strip().isdigit() else None,
    }


# ── 各字段派生 ─────────────────────────────────────────────────────────────


def _release_block(project_root: Path, orchd_dir: Path) -> dict[str, Any]:
    """发版事实：快照（输入）+ tag/HEAD/upstream 现场对账（§5.1 ㊼）。

    ``stale_snapshot`` = 快照与现场**不一致**（tag 快照缺失于现场 / tag 已位移 /
    快照 tag 与 HEAD 不符）。upstream 明细单列，不混入 stale 判据（快照本身不记录推送）。
    """
    snapshot = read_input(orchd_dir, "release") or {}
    tag = snapshot.get("tag")
    head = _revision(project_root)
    upstream = _upstream(project_root)
    tag_commit = ""
    if tag:
        rc, out = _git(project_root, "rev-parse", f"{tag}^{{commit}}")
        tag_commit = out.strip() if rc == 0 else ""
    reasons: list[str] = []
    if tag and not tag_commit:
        reasons.append("tag_missing")
    if tag_commit and head and tag_commit != head:
        reasons.append("tag_moved")
    if not tag:
        reasons.append("snapshot_without_tag")
    # 凭据可能被手改/旧版本写坏：steps 必须是「key → 对象」；非对象项丢弃（丢弃即重跑，
    # fail-closed），否则下游 .get 会抛 AttributeError。
    raw_steps: object = snapshot.get("steps")
    raw_steps = raw_steps if isinstance(raw_steps, dict) else {}
    steps = {
        str(key): value for key, value in raw_steps.items() if isinstance(value, dict)
    }
    statuses = {key: value.get("status") for key, value in steps.items()}
    state = "absent"
    if snapshot:
        if snapshot.get("failed_step"):
            state = "failed"
        elif snapshot.get("awaiting_step"):
            state = "awaiting_admin"
        elif statuses and all(value == "ok" for value in statuses.values()):
            state = "ready"
        else:
            state = "running"
    return {
        "state": state,
        "tag": tag,
        "stale_snapshot": bool(reasons),
        "reasons": reasons,
        "reconcile": {
            "snapshot_tag": tag,
            "tag_commit": tag_commit,
            "head": head,
            "tag_matches_head": bool(tag_commit and head and tag_commit == head),
            "upstream": upstream,
        },
        "steps": statuses,
        "failed_step": snapshot.get("failed_step"),
        "awaiting_step": snapshot.get("awaiting_step"),
    }


def _regression_block(project_root: Path, orchd_dir: Path) -> dict[str, Any]:
    """回归事实：证据输入归一化 + 以 ``code_digest`` 判定覆盖（§5.1 ㊺）。

    旧证据无 ``code_digest`` 时用 ``last_pass_commit`` 的树反算——判据可离线复现，
    不依赖写入时的额外字段。
    """
    record = read_input(orchd_dir, "regression") or {}
    last_pass = str(record.get("last_pass_commit") or "")
    recorded_digest = str(record.get("code_digest") or "")
    current = code_digest(project_root)
    if not recorded_digest and last_pass:
        recorded_digest = code_digest(project_root, revision=last_pass)
    covers = bool(recorded_digest) and recorded_digest == current
    reason = None
    if not last_pass:
        reason = "no_regression_record"
    elif not recorded_digest:
        reason = "digest_unavailable"
    elif not covers:
        reason = "code_digest_mismatch"
    counts = {
        key: record.get(key)
        for key in ("passed", "skipped", "failed", "errors")
    }
    return {
        "last_pass_commit": last_pass,
        "passed_at": record.get("passed_at"),
        "command": record.get("command"),
        "passed": counts["passed"],
        "skipped": counts["skipped"],
        "failed": counts["failed"],
        "errors": counts["errors"],
        "counts_available": all(value is not None for value in counts.values()),
        "elapsed_s": record.get("elapsed_seconds"),
        "ci_conclusion": record.get("ci_conclusion"),
        "code_digest": recorded_digest,
        "covers_code_digest": covers,
        "stale": bool(last_pass) and not covers,
        "reason": reason,
    }


def _baseline_block(orchd_dir: Path) -> dict[str, Any]:
    """全量测试基线事实（输入归一化；``commit`` 缺失即显式 stale）。"""
    record = read_input(orchd_dir, "baseline")
    if record is None:
        return {"exists": False, "commit": None, "passed": None, "failed": None,
                "created_at": None, "stale": True, "reason": "baseline_missing"}
    return {
        "exists": True,
        "commit": record.get("commit"),
        "passed": record.get("passed"),
        "failed": record.get("failed"),
        "created_at": record.get("created_at"),
        "stale": not bool(record.get("commit")),
        "reason": None if record.get("commit") else "baseline_without_commit",
    }


def _event_filter(events: Iterable[dict[str, Any]], task_id: str | None) -> list[dict[str, Any]]:
    if not task_id:
        return list(events)
    return [item for item in events if str(item.get("task_id") or "") == task_id]


def _claims_block(state: dict[str, Any]) -> dict[str, Any]:
    """认领聚合（状态单一真源 = 引擎 replay 的 TaskState）。"""
    by_status: dict[str, int] = {}
    for item in (state or {}).values():
        status = str(getattr(item, "status", None) or "unknown")
        by_status[status] = by_status.get(status, 0) + 1
    active = sum(count for status, count in by_status.items()
                 if status in {"claimed", "in_review"})
    return {"active": active, "by_status": dict(sorted(by_status.items()))}


#: 度量五项的键集（``metrics`` 与 ``metrics_scope.per_task`` / ``summary`` 共用同一词表）。
_METRIC_KEYS = ("amend", "done_attempts", "review_bounces", "verify_s", "output_bytes")


def _metrics_of(events: list[dict[str, Any]]) -> dict[str, Any]:
    """单任务集度量五项（设计 §7 采集点；全部由账本事件即时聚合，无独立写入口）。

    口径：
    - ``amend``：``AMEND`` 事件数；
    - ``done_attempts``：``DONE`` 事件的 ``attempt_count`` 最大值（无则按事件数）；
    - ``review_bounces``：``REVIEW_SUBMITTED`` 中 ``verdict=CHANGES_REQUESTED`` 数；
    - ``verify_s``：最后一次 ``DONE`` 的 ``verify.elapsed_seconds``（单卡耗时语义）；
    - ``output_bytes``：上述事件 JSON 的 UTF-8 字节总量（对话内大对象量级）。
    """
    amend = 0
    done_attempts = 0
    done_events = 0
    review_bounces = 0
    verify_s: float | None = None
    output_bytes = 0
    for event in events:
        kind = str(event.get("type") or "")
        output_bytes += len(json.dumps(event, ensure_ascii=False).encode("utf-8"))
        if kind == _EVENT_AMEND:
            amend += 1
        elif kind == _EVENT_DONE:
            done_events += 1
            attempt = event.get("attempt_count")
            if isinstance(attempt, int):
                done_attempts = max(done_attempts, attempt)
            verify = event.get("verify")
            if isinstance(verify, dict) and isinstance(verify.get("elapsed_seconds"), (int, float)):
                verify_s = float(verify["elapsed_seconds"])
        elif kind == _EVENT_REVIEW_SUBMITTED and event.get("verdict") == "CHANGES_REQUESTED":
            review_bounces += 1
    return {
        "amend": amend,
        "done_attempts": done_attempts or done_events,
        "review_bounces": review_bounces,
        "verify_s": verify_s,
        "output_bytes": output_bytes,
    }


def _metrics_block(events: list[dict[str, Any]]) -> dict[str, Any]:
    """范围合计度量（兼容面：键集不变；批次判定请用 ``metrics_scope.summary``）。"""
    return _metrics_of(events)


def _empty_metrics() -> dict[str, Any]:
    """空行（未知/未开卡任务的 per_task 行）：全 ``None``，不伪造 0。"""
    return {key: None for key in _METRIC_KEYS}


def _numeric(value: Any) -> float | None:
    """可聚合数值（bool 不算）；其余 → ``None``（跳过，不补 0）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _p90(values: list[float]) -> float | None:
    """最近秩 p90（``ceil(0.9n)`` 第 n 个）；空集 ``None``。"""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]


def _round6(value: float) -> float:
    """聚合浮点统一 6 位小数（报表/JSON 可读；判定失真可忽略）。"""
    return round(value, 6)


def _summary_block(per_task: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """跨卡聚合（mean / median / p90 / max）；缺值卡跳过，无值 → ``None``（不伪造 0）。"""
    out: dict[str, Any] = {}
    for key in _METRIC_KEYS:
        values = [
            number for number in (_numeric(row.get(key)) for row in per_task.values())
            if number is not None
        ]
        p90 = _p90(values) if values else None
        out[key] = {
            "count": len(values),
            "mean": _round6(statistics.fmean(values)) if values else None,
            "median": _round6(float(statistics.median(values))) if values else None,
            "p90": _round6(p90) if p90 is not None else None,
            "max": max(values) if values else None,
        }
    return out


def _per_task_metrics(
    events: list[dict[str, Any]],
    requested: list[str] | None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """按卡聚合：``requested=None`` = 账本内全部有事件任务；否则按请求序给行。

    Returns:
        ``(per_task, unknown_task_ids)``：未知/未开卡任务给**全 ``None`` 空行**（不伪造 0），
        并列入 ``unknown_task_ids`` 显式标记。
    """
    by_task: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        task_id = str(event.get("task_id") or "")
        if not task_id:
            continue
        by_task.setdefault(task_id, []).append(event)
    if requested is None:
        return {task_id: _metrics_of(group) for task_id, group in by_task.items()}, []
    unknown = [task_id for task_id in requested if task_id not in by_task]
    rows = {
        task_id: _metrics_of(by_task[task_id]) if task_id in by_task else _empty_metrics()
        for task_id in requested
    }
    return rows, unknown


def _load_events(orchd_dir: Path) -> list[dict[str, Any]]:
    """只读读取账本事件（唯一读法 = 引擎存储后端；不解析底层文件格式）。"""
    try:
        from orchd.ledger import Store

        return list(Store(orchd_dir, readonly=True).backend.read_events())
    except Exception:  # noqa: BLE001 - 事实层只读：账本缺失/后端不可用 → 空投影
        return []


def _load_state(orchd_dir: Path) -> dict[str, Any]:
    """只读 replay 出任务状态（引擎状态机单一真源；不做第二套状态推断）。"""
    try:
        from orchd.ledger import Store

        return Store(orchd_dir, readonly=True).replay() or {}
    except Exception:  # noqa: BLE001 - 账本缺失/损坏 → 空状态（不伪造）
        return {}


def _parse_iso(value: str | None) -> datetime | None:
    """解析 ISO 时间戳；naive 视为 UTC。不可解析 → ``None``（调用方显式处置）。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def select_task_ids(
    orchd_dir: Path | str,
    *,
    source: str | None = None,
    since: str | None = None,
    last: int | None = None,
) -> list[str]:
    """批次任务集解析（``--batch`` / ``--since`` / ``--last`` 的唯一语义入口）。

    三个过滤器可组合（依次收窄）；全部缺省时返回账本中出现过事件的全部任务 id
    （按账本首次出现序）。

    - ``source``：任务注册表（``_master.json``）中 ``source`` 精确相等的任务
      （含未开卡任务——其 per_task 行为空行）；
    - ``since``：ISO 时刻——只保留**首个事件 ≥ since** 的任务（按时间窗开的新卡）；
    - ``last``：正整数——按**最近事件时间**倒序取前 N 卡（无事件任务排最后）。

    Raises:
        ValueError: ``since`` 非法 ISO、``last`` 非正整数、或任务注册表不可读。
    """
    orchd = Path(orchd_dir)
    since_dt = _parse_iso(since)
    if since is not None and since_dt is None:
        raise ValueError(f"--since 非法 ISO 时间戳：{since!r}")
    if last is not None and (not isinstance(last, int) or last <= 0):
        raise ValueError(f"--last 必须为正整数：{last!r}")

    first_ts: dict[str, str] = {}
    last_ts: dict[str, str] = {}
    order: list[str] = []
    for event in _load_events(orchd):
        task_id = str(event.get("task_id") or "")
        if not task_id:
            continue
        timestamp = str(event.get("timestamp") or "")
        if task_id not in first_ts:
            first_ts[task_id] = timestamp
            last_ts[task_id] = timestamp
            order.append(task_id)
        else:
            last_ts[task_id] = timestamp

    if source is not None:
        try:
            # master 读路径单一真源：本地优先 → canonical 主工作树回退
            # （container 布局下任务 worktree 的副本被 skip-worktree 抑制）。
            from orchd.registry import load_registry
            from orchd.worktree.layout.paths import resolve_master_path_from_dir

            master_path = resolve_master_path_from_dir(orchd)
            master = load_registry(master_path)
            # 定义全集 = live master ∪ 归档台账：收口批次迁入 archive 后
            # `--batch <source>` 仍须解析到原卡，否则批次统计静默变空。
            tasks = list(master.tasks)
            archive_path = master_path.with_name("_master-archive.json")
            if archive_path.is_file():
                payload = json.loads(archive_path.read_text(encoding="utf-8"))
                seen = {str(task.get("id") or "") for task in tasks}
                for task in payload.get("tasks") or []:
                    task_id = str(task.get("id") or "")
                    if task_id and task_id not in seen:
                        tasks.append(task)
                        seen.add(task_id)
            master_tasks = tasks
        except Exception as exc:  # noqa: BLE001 - 批次解析失败显式上抛（不静默降级）
            raise ValueError(f"批次来源解析失败（任务注册表不可读）：{exc}") from exc
        candidates = [
            str(task.get("id") or "")
            for task in master_tasks
            if str(task.get("source") or "") == source and task.get("id")
        ]
    else:
        candidates = list(order)

    if since_dt is not None:
        candidates = [
            task_id for task_id in candidates
            if (first := _parse_iso(first_ts.get(task_id))) is not None and first >= since_dt
        ]

    if last is not None:
        timed: list[tuple[str, datetime]] = [
            (task_id, ts)
            for task_id in candidates
            if (ts := _parse_iso(last_ts.get(task_id))) is not None
        ]
        timed.sort(key=lambda item: item[1], reverse=True)
        recent = {task_id for task_id, _ts in timed}
        rest = [task_id for task_id in candidates if task_id not in recent]
        candidates = [task_id for task_id, _ts in timed] + rest
        candidates = candidates[:last]

    return candidates


def build_facts(
    orchd_dir: Path | str,
    *,
    task_id: str | None = None,
    task_ids: list[str] | None = None,
    project_root: Path | str | None = None,
) -> dict[str, Any]:
    """构造整份事实投影（**唯一生产入口**；纯派生，无副作用）。

    Args:
        orchd_dir: 项目 ``.orchd`` 目录（事实输入的所在目录）。
        task_id: 可选单卡范围（仅影响 ``claims`` / ``metrics`` / ``metrics_scope``）；
            ``None`` = 全量聚合。
        task_ids: 可选批次范围（卡集合；与 ``task_id`` 互斥）。集合外事件不参与聚合；
            空集/未知任务在 ``metrics_scope`` 给空行与显式 scope，不伪造 0。
        project_root: 代码树根（默认 ``orchd_dir.parent``）。

    Returns:
        schema 化事实字典（键集固定；``metrics`` 五项恒存在；批次判定面见
        ``metrics_scope``：scope / per_task / summary）。

    Raises:
        ValueError: ``task_id`` 与 ``task_ids`` 同时指定。
    """
    if task_id is not None and task_ids is not None:
        raise ValueError("task_id 与 task_ids 互斥（单卡与批次范围二选一）")
    orchd = Path(orchd_dir)
    root = Path(project_root) if project_root is not None else orchd.parent
    events_all = _load_events(orchd)
    if task_ids is not None:
        requested = list(dict.fromkeys(str(item) for item in task_ids))
        wanted = set(requested)
        events = [item for item in events_all if str(item.get("task_id") or "") in wanted]
        mode = "batch"
    elif task_id:
        events = _event_filter(events_all, task_id)
        requested = [task_id]
        mode = "task"
    else:
        events = events_all
        requested = None
        mode = "all"
    state = _load_state(orchd)
    if requested is not None:
        wanted = set(requested)
        state = {key: value for key, value in (state or {}).items() if key in wanted}
    per_task, unknown = _per_task_metrics(events, requested)
    return {
        "schema": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "revision": _revision(root),
        "code_digest": code_digest(root),
        "digest_excludes": list(DIGEST_EXCLUDES),
        "claims": _claims_block(state),
        "regression": _regression_block(root, orchd),
        "release": _release_block(root, orchd),
        "baseline": _baseline_block(orchd),
        "metrics": _metrics_block(events),
        "metrics_scope": {
            "scope": {
                "mode": mode,
                "task_id": task_id,
                "task_ids": requested,
                "unknown_task_ids": unknown,
            },
            "per_task": per_task,
            "summary": _summary_block(per_task),
        },
        "scope": {"task_id": task_id},
    }


def refresh_facts(
    orchd_dir: Path | str,
    *,
    task_id: str | None = None,
    task_ids: list[str] | None = None,
    project_root: Path | str | None = None,
) -> tuple[dict[str, Any], Path]:
    """**整体重算**并整份覆盖事实缓存（无部分写路径，§5.1 验收判据）。

    旧缓存一律丢弃（不做增量合并），新内容 = :func:`build_facts` 的完整输出；
    写入走统一原子写入口 ``orchd.ledger.atomic._write_text_atomic``。
    """
    facts = build_facts(
        orchd_dir, task_id=task_id, task_ids=task_ids, project_root=project_root,
    )
    path = facts_path(orchd_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    from orchd.ledger import _write_text_atomic

    _write_text_atomic(path, json.dumps(facts, ensure_ascii=False, indent=2) + "\n")
    return facts, path