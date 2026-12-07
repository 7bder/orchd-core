"""注册通道采纳侧车遥测（task-intake-from-intent-switch，设计 §5.4）。

一次注册尝试落一行到 runtime 侧车 ``register-telemetry.jsonl``：只记渠道、任务 id、
来源条目、成败、阻断码与字段来源标签，不记文件路径、不记 intent 正文、不写 master
与账本（注册本身仍不产 AMEND 事件，phase_gate 口径不变）。

best-effort：任何异常都退化为 ``None``，绝不阻断注册。根目录走
``orchd.ledger.resolve_store_dir``（容器布局 → `.orchd-runtime/`；flat 布局回落到
orchd 目录），与 lessons 侧车同源，不在 flat 宿主上新建伪 runtime 目录。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from orchd.lockfile import ExclusiveFileLock

TELEMETRY_FILE = "register-telemetry.jsonl"
CHANNEL_FROM_INTENT = "from-intent"
CHANNEL_REGISTER = "register"
LOCK_TIMEOUT_S = 5.0


def resolve_telemetry_path(orchd_dir: str | Path) -> Path:
    """侧车路径：runtime 根下 register-telemetry.jsonl（解析失败退化为 orchd 目录）。"""
    from orchd.ledger import resolve_store_dir

    try:
        root = Path(resolve_store_dir(Path(orchd_dir)))
    except Exception:  # 布局标记缺失/损坏：退化为平铺目录，绝不新建 runtime 目录
        root = Path(orchd_dir)
    return root / TELEMETRY_FILE


def _now() -> str:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return stamp.replace("+00:00", "Z")


def _sort_codes(codes: Iterable[Any] | None) -> list[str]:
    return sorted({str(code) for code in (codes or ()) if code})


def _field_groups(
    provenance: Mapping[str, Any] | None,
) -> tuple[list[str], list[str], list[str]]:
    """provenance 标签 → (derived, defaulted, overrides) 三组字段名（交互裁决面）。"""
    derived: set[str] = set()
    defaulted: set[str] = set()
    overrides: set[str] = set()
    for field, raw in (provenance or {}).items():
        source = str(raw)
        if source == "declared:override":
            overrides.add(str(field))
        elif source == "default:schema":
            defaulted.add(str(field))
        elif source.startswith("derived:"):
            derived.add(str(field))
    return sorted(derived), sorted(defaulted), sorted(overrides)


def build_entry(
    *,
    channel: str,
    task_ids: Iterable[Any] | None,
    source: Any = None,
    ok: bool,
    applied: bool = False,
    block_codes: Iterable[Any] | None = None,
    provenance: Mapping[str, Any] | None = None,
    confirm_token: str | None = None,
    proposal_digest: str | None = None,
) -> dict[str, Any]:
    """构造一行遥测（纯函数，无 IO）：字段集固定，值里不含路径与正文。"""
    derived, defaulted, overrides = _field_groups(provenance)
    ids = [str(task_id) for task_id in (task_ids or ()) if task_id]
    return {
        "ts": _now(),
        "channel": channel,
        "task_ids": ids,
        "source": None if source is None else str(source),
        "ok": bool(ok),
        "applied": bool(applied),
        "block_codes": _sort_codes(block_codes),
        "confirm_token": confirm_token,
        "proposal_digest": proposal_digest,
        "derived": derived,
        "defaulted": defaulted,
        "overrides": overrides,
    }


def append_entry(path: str | Path, entry: Mapping[str, Any]) -> bool:
    """加锁后追加一行；返回是否写入（异常一律 False，调用方不得据此改注册结果）。"""
    target = Path(path)
    lock = ExclusiveFileLock(Path(str(target) + ".lock"))
    try:
        lock.acquire(blocking=False, timeout_s=LOCK_TIMEOUT_S)
    except Exception:
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(entry), ensure_ascii=False, sort_keys=True)
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
        return True
    except Exception:
        return False
    finally:
        try:
            lock.release()
        except Exception:
            pass


def record_registration(
    orchd_dir: str | Path,
    *,
    channel: str,
    task_ids: Iterable[Any] | None,
    source: Any = None,
    ok: bool,
    applied: bool = False,
    block_codes: Iterable[Any] | None = None,
    provenance: Mapping[str, Any] | None = None,
    confirm_token: str | None = None,
    proposal_digest: str | None = None,
) -> dict[str, Any] | None:
    """写一行注册遥测；成功返回条目，任何失败返回 None（best-effort）。"""
    try:
        entry = build_entry(
            channel=channel,
            task_ids=task_ids,
            source=source,
            ok=ok,
            applied=applied,
            block_codes=block_codes,
            provenance=provenance,
            confirm_token=confirm_token,
            proposal_digest=proposal_digest,
        )
        return entry if append_entry(resolve_telemetry_path(orchd_dir), entry) else None
    except Exception:
        return None


def record_from_intent(
    orchd_dir: str | Path,
    proposal: Mapping[str, Any] | None,
    provenance: Mapping[str, Any] | None,
    *,
    ok: bool,
    block_codes: Iterable[Any] | None = None,
) -> dict[str, Any] | None:
    """from-intent 渠道一行（成功 applied=True；block 失败 applied=False）。"""
    card = proposal or {}
    return record_registration(
        orchd_dir,
        channel=CHANNEL_FROM_INTENT,
        task_ids=[card.get("id")],
        source=card.get("source"),
        ok=ok,
        applied=ok,
        block_codes=block_codes,
        provenance=provenance,
    )


def record_register(
    orchd_dir: str | Path,
    task_ids: Iterable[Any] | None,
    *,
    source: Any = None,
    confirm_token: str | None = None,
    proposal_digest: str | None = None,
) -> dict[str, Any] | None:
    """--register 成功一行（失败路径刻意不埋点）。"""
    return record_registration(
        orchd_dir,
        channel=CHANNEL_REGISTER,
        task_ids=task_ids,
        source=source,
        ok=True,
        applied=True,
        confirm_token=confirm_token,
        proposal_digest=proposal_digest,
    )
