"""账本事件 schema 修复通道（D2）。

设计取舍：
- 修复只改**可选字段类型错误**（已知字段、可无损/可解释回转），原值留在
  ``_schema_repair.original``；不删行、不改事件类型、不回滚状态语义。
- 未知形态（JSON 不可解析 / 必填字段类型无法回转）只能 ``--quarantine``：
  整行移入 ``_ledger.quarantine.jsonl`` 并记 sha256，主账本不静默删行。
- 每次修复/隔离追加 ``SCHEMA_REPAIRED`` / ``SCHEMA_QUARANTINED`` 审计事件；
  同一行已有 ``_schema_repair`` 时幂等拒绝。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchd.contracts.event_schema import field_violations
from orchd.errors import ErrorCode, OrchdError
from orchd.ledger import _write_text_atomic, resolve_store_dir
from orchd.ledger.backend import open_store, resolve_backend_kind
from orchd.storage import sqlite_db_path

LEDGER_FILENAME = "_ledger.jsonl"
QUARANTINE_FILENAME = "_ledger.quarantine.jsonl"


def _ledger_path(project_root: Path | str) -> Path:
    orchd_dir = Path(project_root).resolve() / ".orchd"
    return Path(resolve_store_dir(orchd_dir)) / LEDGER_FILENAME


def _quarantine_path(project_root: Path | str) -> Path:
    return _ledger_path(project_root).with_name(QUARANTINE_FILENAME)


def _read_lines(path: Path) -> list[str]:
    if not path.is_file():
        raise OrchdError(ErrorCode.E003, f"账本不存在：{path}")
    return path.read_text(encoding="utf-8").splitlines(keepends=True)


def _coerce(value: Any, expected: str) -> Any:
    """把值转到声明类型；无法解释时抛 ValueError（调用方转隔离）。"""
    if expected == "str":
        if isinstance(value, str):
            return value
        if isinstance(value, (list, dict, tuple)):
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        return str(value)
    if expected == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "1", "yes"}:
                return True
            if lowered in {"false", "0", "no", ""}:
                return False
        raise ValueError(f"无法把 {value!r} 解释为 bool")
    if expected == "int":
        if isinstance(value, bool):
            raise ValueError("bool 不视为 int")
        return int(value)
    raise ValueError(f"未登记的目标类型：{expected}")


def _append_audit(project_root: Path | str, etype: str, **extra: Any) -> None:
    """把修复审计写入独立 journal（不混入任务账本，避免改变 replay 语义）。"""
    path = _ledger_path(project_root).with_name("_schema_repair.jsonl")
    record = {
        "type": etype,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "actor": "ledger-repair",
        **extra,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _store_dir(project_root: Path | str) -> Path:
    return Path(resolve_store_dir(Path(project_root).resolve() / ".orchd"))


def _rebuild_checkpoint(project_root: Path | str) -> None:
    """删/改事件后重建 checkpoint（同一修复命令内完成，避免计数超前）。"""
    store = open_store(Path(project_root).resolve() / ".orchd")
    state = store.replay_full()
    store.update_checkpoint(state)


def _repair_sqlite(
    project_root: Path | str,
    row: int,
    *,
    dry_run: bool,
    quarantine: bool,
) -> dict[str, Any]:
    """sqlite 后端：按活跃行序定位 rowid，事务内改/删，随后重建 checkpoint。"""
    db_path = sqlite_db_path(_store_dir(project_root))
    if not db_path.is_file():
        raise OrchdError(ErrorCode.E003, f"账本不存在：{db_path}")
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT rowid, payload FROM events ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()
    if row < 1 or row > len(rows):
        raise OrchdError(
            ErrorCode.E003,
            f"行号越界：{row}（活跃事件共 {len(rows)} 行）",
            [{"row": row, "total": len(rows), "backend": "sqlite"}],
        )
    rowid, raw = rows[row - 1]
    raw_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    report: dict[str, Any] = {
        "row": row,
        "rowid": rowid,
        "sha256": raw_sha,
        "dry_run": dry_run,
        "backend": "sqlite",
        "path": str(db_path),
    }
    try:
        event = json.loads(raw)
    except json.JSONDecodeError as exc:
        event = None
        parse_error = str(exc)
    else:
        parse_error = ""

    def _delete() -> None:
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("DELETE FROM events WHERE rowid = ?", (rowid,))
            conn.commit()
        _rebuild_checkpoint(project_root)

    def _quarantine() -> None:
        qpath = _quarantine_path(project_root)
        qpath.parent.mkdir(parents=True, exist_ok=True)
        with qpath.open("a", encoding="utf-8") as handle:
            handle.write(raw if raw.endswith("\n") else raw + "\n")
        _delete()

    if event is None:
        report["status"] = "quarantine_required"
        report["reason"] = f"json_invalid: {parse_error}"
        if not quarantine:
            return report
        report["status"] = "would_quarantine" if dry_run else "quarantined"
        if not dry_run:
            _quarantine()
            _append_audit(project_root, "SCHEMA_QUARANTINED",
                          row=row, rowid=rowid, sha256=raw_sha,
                          reason=report["reason"], backend="sqlite")
            report["quarantine_path"] = str(_quarantine_path(project_root))
        return report

    if event.get("_schema_repair"):
        raise OrchdError(
            ErrorCode.E003,
            f"第 {row} 行已修复过（_schema_repair 已存在），幂等拒绝重复修复",
            [{"row": row, "rowid": rowid, "_schema_repair": event["_schema_repair"]}],
        )
    violations = field_violations(event)
    report["violations"] = violations
    if not violations:
        report["status"] = "ok"
        return report
    repair_fields = [
        v for v in violations
        if not v.get("required") and repr(v.get("actual")) != v.get("expected")
    ]
    if not repair_fields:
        report["status"] = "quarantine_required"
        report["reason"] = "required_field_type_unrecoverable"
        if not quarantine:
            return report
        report["status"] = "would_quarantine" if dry_run else "quarantined"
        if not dry_run:
            _quarantine()
            _append_audit(project_root, "SCHEMA_QUARANTINED",
                          row=row, rowid=rowid, sha256=raw_sha,
                          reason=report["reason"], backend="sqlite")
            report["quarantine_path"] = str(_quarantine_path(project_root))
        return report

    repaired = json.loads(raw)
    originals: dict[str, Any] = {}
    for violation in repair_fields:
        field = violation["field"]
        expected = violation["expected"]
        originals[field] = repaired.get(field)
        try:
            repaired[field] = _coerce(repaired.get(field), expected)
        except (TypeError, ValueError) as exc:
            report["status"] = "quarantine_required"
            report["reason"] = f"coerce_failed:{field}:{exc}"
            if not quarantine:
                return report
            repair_fields = []
            break
    if not repair_fields:
        if not quarantine:
            return report
        report["status"] = "would_quarantine" if dry_run else "quarantined"
        if not dry_run:
            _quarantine()
            _append_audit(project_root, "SCHEMA_QUARANTINED",
                          row=row, rowid=rowid, sha256=raw_sha,
                          reason=report.get("reason", ""), backend="sqlite")
            report["quarantine_path"] = str(_quarantine_path(project_root))
        return report
    repaired["_schema_repair"] = {
        "original": originals,
        "row": row,
        "rowid": rowid,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "by": "orchd ledger repair",
    }
    report["repaired_fields"] = sorted(originals)
    if dry_run:
        report["status"] = "would_repair"
        return report
    payload = json.dumps(repaired, ensure_ascii=False)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("UPDATE events SET payload = ? WHERE rowid = ?", (payload, rowid))
        conn.commit()
    _rebuild_checkpoint(project_root)
    _append_audit(
        project_root, "SCHEMA_REPAIRED",
        row=row, rowid=rowid, field=",".join(sorted(originals)), original=originals,
        repaired={k: repaired.get(k) for k in originals}, sha256=raw_sha,
        backend="sqlite",
    )
    report["status"] = "repaired"
    return report


def repair_row(project_root: Path | str,
               row: int,
               *,
               dry_run: bool = False,
               quarantine: bool = False) -> dict[str, Any]:
    """修复/隔离账本第 ``row`` 行（1-based，物理行号）。

    返回结构化报告；``dry_run=True`` 只报告不落盘。sqlite 后端按活跃事件行序
    映射 rowid，事务内改/删后同命令重建 checkpoint。
    """
    if resolve_backend_kind() == "sqlite" and sqlite_db_path(
        _store_dir(project_root)
    ).is_file():
        return _repair_sqlite(
            project_root, row, dry_run=dry_run, quarantine=quarantine
        )
    path = _ledger_path(project_root)
    lines = _read_lines(path)
    if row < 1 or row > len(lines):
        raise OrchdError(
            ErrorCode.E003,
            f"行号越界：{row}（账本共 {len(lines)} 行）",
            [{"row": row, "total": len(lines)}],
        )
    raw = lines[row - 1]
    raw_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    try:
        event = json.loads(raw)
    except json.JSONDecodeError as exc:
        event = None
        parse_error = str(exc)
    else:
        parse_error = ""

    report: dict[str, Any] = {
        "row": row,
        "sha256": raw_sha,
        "dry_run": dry_run,
        "path": str(path),
    }
    if event is None:
        report.update({
            "status": "quarantine_required",
            "reason": f"json_invalid: {parse_error}",
        })
        if not quarantine:
            return report
        if dry_run:
            report["status"] = "would_quarantine"
            return report
        qpath = _quarantine_path(project_root)
        qpath.parent.mkdir(parents=True, exist_ok=True)
        with qpath.open("a", encoding="utf-8") as handle:
            handle.write(raw if raw.endswith("\n") else raw + "\n")
        new_lines = lines[: row - 1] + lines[row:]
        _write_text_atomic(path, "".join(new_lines))
        _append_audit(project_root, "SCHEMA_QUARANTINED",
                      row=row, sha256=raw_sha, reason=report["reason"])
        report["status"] = "quarantined"
        report["quarantine_path"] = str(qpath)
        return report

    violations = field_violations(event)
    if event.get("_schema_repair"):
        raise OrchdError(
            ErrorCode.E003,
            f"第 {row} 行已修复过（_schema_repair 已存在），幂等拒绝重复修复",
            [{"row": row, "_schema_repair": event["_schema_repair"]}],
        )
    if not violations:
        report.update({"status": "ok", "violations": []})
        return report
    report["violations"] = violations

    repair_fields = [
        v for v in violations
        if not v.get("required") and repr(v.get("actual")) != v.get("expected")
    ]
    if not repair_fields and not quarantine:
        report["status"] = "quarantine_required"
        report["reason"] = "required_field_type_unrecoverable"
        return report

    repaired = json.loads(raw)
    originals: dict[str, Any] = {}
    for violation in repair_fields:
        field = violation["field"]
        expected = violation["expected"]
        originals[field] = repaired.get(field)
        try:
            repaired[field] = _coerce(repaired.get(field), expected)
        except (TypeError, ValueError) as exc:
            report["status"] = "quarantine_required"
            report["reason"] = f"coerce_failed:{field}:{exc}"
            if not quarantine:
                return report
            repair_fields = []
            break
    if not repair_fields:
        if not quarantine:
            return report
        # 无法回转 → 整行隔离（与 JSON 不可解析同路径）
        if dry_run:
            report["status"] = "would_quarantine"
            return report
        qpath = _quarantine_path(project_root)
        qpath.parent.mkdir(parents=True, exist_ok=True)
        with qpath.open("a", encoding="utf-8") as handle:
            handle.write(raw if raw.endswith("\n") else raw + "\n")
        _write_text_atomic(path, "".join(lines[: row - 1] + lines[row:]))
        _append_audit(project_root, "SCHEMA_QUARANTINED",
                      row=row, sha256=raw_sha, reason=report.get("reason", ""))
        report["status"] = "quarantined"
        return report

    repaired["_schema_repair"] = {
        "original": originals,
        "row": row,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "by": "orchd ledger repair",
    }
    new_line = json.dumps(repaired, ensure_ascii=False) + "\n"
    report["repaired_fields"] = sorted(originals)
    if dry_run:
        report["status"] = "would_repair"
        return report
    _write_text_atomic(path, "".join(lines[: row - 1] + [new_line] + lines[row:]))
    _append_audit(
        project_root, "SCHEMA_REPAIRED",
        row=row, field=",".join(sorted(originals)), original=originals,
        repaired={k: repaired.get(k) for k in originals}, sha256=raw_sha,
    )
    report["status"] = "repaired"
    return report
