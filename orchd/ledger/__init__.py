"""Orchd 事件存储引擎 —— 基于 Event Sourcing 的持久化层（聚合入口，纯 re-export）。

按职责域拆分子模块（file-split-program W1）：``atomic`` 原子写与行式文本原语、``identity``
身份与会话身份原语、``locks`` intake 准入锁、``paths`` 路径解析、``backend`` 后端选择、
``events`` 状态迁移白矩阵、``envelope`` 通道 C 错误封套、``session`` session
runtime/lifecycle、``store`` ``Store`` 与派生状态。本模块只重导出：``from orchd.ledger import
<符号>`` 与 ``monkeypatch.setattr("orchd.ledger.<符号>", ...)`` 的调用面 / 补丁面零断裂。
"""

from __future__ import annotations
from orchd.contracts.events import (
    TASK_STATUSES, TERMINAL_STATUSES, normalize_event, validate_event,
)
from orchd.errors import ErrorCode, OrchdError
from orchd.lockfile import ExclusiveFileLock, _depth_registry, _flock_op, read_locked_text
from orchd.storage import StorageBackend
from orchd.storage.filesystem import FilesystemBackend
from orchd.ledger.atomic import (
    _ATOMIC_REPLACE_BACKOFF_S, _ATOMIC_REPLACE_RETRIES, _atomic_replace, _fsync_dir,
    _is_transient_replace_error, _write_bytes_atomic, _write_text_atomic, read_text_or_error,
    single_line,
)
from orchd.ledger.backend import (
    _STORAGE_BACKEND_ENV, _checkpoint_has_state, _select_backend, _sqlite_has_state,
    ledger_status_available, open_store, resolve_backend_kind,
)
from orchd.ledger.identity import (
    _ORCHD_SESSION_ID_ENV, _PARENT_SESSION_ID_RE, _SESSION_TOKEN_RE,
    _derive_session_identity_from_token, _lineage_text, _parse_session_ts,
    _validate_parent_session_id, derive_identity, event_sort_key, identity_derive_mode,
    identity_warnings, is_fingerprint_agent_id, mask_host_conversation_id, parse_event_time,
    resolve_agent_id, resolve_host_conversation_id, resolve_identity_context,
    resolve_identity_for_token, resolve_session_identity, _discover_orchd_dir,
    _session_runtime_dir, pin_identity_to_minted_session,
)
from orchd.ledger.session import (
    _SESSION_RUNTIME_ACTIVE, _SESSION_RUNTIME_DIRNAME, _SESSION_TTL_DEFAULT_MIN,
    _SESSION_TTL_MIN_ENV, _malformed_session_runtime, _session_runtime_path,
    _touch_session_last_seen, _REVIEW_LINEAGE_KIND, _review_lineage_error, require_review_lineage,
    active_claims_for_session, is_session_expired, require_session_runtime, session_current,
    session_end, session_heartbeat, session_lineage, session_runtime_dir, session_start,
    session_ttl_minutes, SESSION_KINDS,
)
from orchd.ledger.locks import (
    _AUTO_RETRY_ATTEMPTS, _AUTO_RETRY_WAIT_CAP_S, _INTAKE_LOCK_FILENAME, _INTAKE_LOCK_TIMEOUT,
    _INTAKE_LOCK_WAIT_SECS, _intake_lock_acquire_once, _intake_lock_registry,
    _intake_lock_registry_guard, _intake_lock_wait_secs, _mark_intake_lock_released,
    _reclaim_stale_lock_atomically, _retry_after_secs, _with_retry_after, intake_lock_acquire,
    intake_lock_check, intake_lock_clear, intake_lock_path, intake_lock_release,
    reclaim_orphan_intake_locks,
)
from orchd.ledger.paths import (
    _ROADMAP_DOC, _WORKSPACE_DOCS, _find_orchd_dir, _legacy_roadmap_actionable,
    _log_legacy_roadmap, resolve_review_mode, resolve_roadmap_path, resolve_store_dir,
    resolve_store_sqlite_path, resolve_workspace_root,
)
from orchd.ledger.envelope import _attach_structured_guidance, structured_error
from orchd.ledger.events import (
    _TRANSITION_WHITELIST, _UNGATED_TRANSITIONS, _event_target_status, latest_rework_scope,
    validate_transition,
)
from orchd.ledger.store import (
    Store, TaskDerived, TaskState, _CHECKPOINT_SCHEMA_VERSION, _REVIEW_STALE_DEFAULT_S,
    generate_event_id, review_claim_age_s, review_stale_timeout_s, stale_review_claims,
)
from orchd.ledger.lease import (
    LEASE_KIND_IMPLEMENT, LEASE_KIND_REVIEW, LEASE_STATE_ACTIVE, LEASE_STATE_RELEASED,
    LEASE_STATE_STALE, SECONDS_PER_MINUTE, STALE_CLOCK_CLAIM_AGE, STALE_CLOCK_LEASE_TTL,
    STALE_CLOCK_REVIEW_AGE, STALE_CLOCK_SESSION, STALE_CLOCK_STUCK, STALE_REASON_CLAIM_AGE,
    STALE_REASON_HEARTBEAT_EXPIRED, STALE_REASON_INACTIVE, STALE_REASON_MISSING_RUNTIME,
    STALE_REASON_REVIEW_AGE, STALE_REASON_SESSION_EXPIRED, STALE_REASON_STUCK_CLAIM,
    STALE_REASON_STUCK_REVIEW, STALE_REASON_UNKNOWN, STALE_SESSION_ACTIVE, STALE_SESSION_REASONS,
    Lease, _age_s, _build_lease, _claim_events, _claimed_at_hint, _heartbeat_at, _now, _owns,
    _parse_ts, busy_leases, claim_stale_timeout_s, classify_stale_claim, derive_leases,
    derive_leases_from_state, find_lease_for_event, lease_for_task, lease_ttl_s,
    load_session_runtimes, session_state_of, stale_claim_snapshot, stale_clock_thresholds,
    stale_leases, stale_review_leases,
)
from orchd.ledger.repair import (
    LEDGER_FILENAME, QUARANTINE_FILENAME, _append_audit, _coerce, _ledger_path, _quarantine_path,
    _read_lines, _rebuild_checkpoint, _repair_sqlite, _store_dir, repair_row,
)
from orchd.ledger.store_apply import (
    REVIEW_FREEZE_FILENAME, REVIEW_FREEZE_SCHEMA_VERSION, _REVIEW_FREEZE_EVENT_TYPES,
    _apply_review_freeze_event, _freeze_entry, _read_review_freeze_file, _write_review_freeze_file,
    build_review_freeze, latest_force_status_event, materialize_review_freeze, review_freeze_path,
    review_freeze_snapshot,
)
from orchd.ledger.transitions import (
    AMEND_CLAIMED_FIELDS, AMEND_STRUCTURAL_FIELDS, CLAIM_ROLE_IMPLEMENTER, CLAIM_ROLE_REVIEWER,
    FORCE_ESCAPE_HATCHES, FORCE_STATUS_ALLOWED_FROM, SURFACE_REFRESH_STATUSES,
    _CLAIM_ROLES_BY_STATUS, amend_field_policy, amend_status_allows, claim_roles_for_status,
    force_status_allowed_from, force_status_allows, force_status_escape_allowed,
    normalize_claim_role, resolve_claim_role, rework_target_status, surface_refresh_statuses,
)
