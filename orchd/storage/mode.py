"""Persistent storage-mode receipt.

The receipt remembers which backend owns an existing store.  It is not a
second ledger: switching requires an explicit transfer command that verifies
the exported sequence before changing this file.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from orchd.errors import ErrorCode, OrchdError

MODE_FILENAME = ".storage-backend.json"
_KINDS = frozenset({"sqlite", "file"})


def mode_path(store_dir: Path) -> Path:
    return Path(store_dir) / MODE_FILENAME


def read_storage_mode(store_dir: Path) -> str | None:
    path = mode_path(store_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OrchdError(
            ErrorCode.E007, f"storage_mode_receipt_invalid: {path}",
            [{"path": str(path), "reason": str(exc),
              "hint": "不要删除或手改存储方式记录；先核对实际账本，再运行受支持的恢复命令"}],
        ) from exc
    kind = data.get("backend") if isinstance(data, dict) else None
    if kind not in _KINDS:
        raise OrchdError(
            ErrorCode.E007, f"storage_mode_receipt_invalid: {path}",
            [{"path": str(path), "backend": kind,
              "hint": "存储方式记录只接受 file 或 sqlite"}],
        )
    return str(kind)


def write_storage_mode(store_dir: Path, kind: str) -> None:
    if kind not in _KINDS:
        raise ValueError(f"unknown storage backend: {kind!r}")
    path = mode_path(store_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    payload = json.dumps({"schema_version": 1, "backend": kind}) + "\n"
    with open(tmp, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def backend_locked_error(store_dir: Path, recorded: str, requested: str) -> OrchdError:
    hint = (
        "使用 storage-rollback 导出并复验后切回 file；"
        "使用 storage-recutover 并验后切回 sqlite"
    )
    return OrchdError(
        ErrorCode.E007,
        f"storage_backend_locked: 账本由 {recorded} 保存，拒绝用 {requested} 隐式打开",
        [{"path": str(mode_path(store_dir)), "recorded": recorded,
          "requested": requested, "hint": hint}],
    )
