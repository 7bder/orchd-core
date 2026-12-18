# 事件表（生成物，勿手改）

## AMEND

- required: （无）
- optional: fields, hint, rationale, reason

## CLAIMED

- required: （无）
- optional: files_claimed, role

## DECLARATION_REWORK

- required: target_status
- optional: attempt_count, comments, declarations, implementer_agent_id, implementer_session_id, operator_fingerprint, previous_status, reason, review_anchor, review_points, review_type, verdict

## DEGRADED_OVERRIDE

- required: guard
- optional: allowed_by, command, context, error, evidence, guard_status, reason

## DONE

- required: （无）
- optional: attempt_count, changes_description, claim_event_id, concerns, verify

## FORCE_STATUS

- required: （无）
- optional: assignee, cascade_event_ids, evidence_sha, previous_state, reason, superseded_by, target_status, test_data

## FORCE_STATUS_CORRECTION

- required: correction_of, reason
- optional: previous_status, restored_state

## RETRACT

- required: target_event_id
- optional: disposition, reason

## REVIEW_CLAIMED

- required: （无）
- optional: attempt_id, baseline_sha, is_self_review, review_ready_event_id, review_type

## REVIEW_READY

- required: （无）
- optional: attempt_id, review_type

## REVIEW_SUBMITTED

- required: verdict
- optional: attempt_id, baseline_sha, comments, is_self_review, merge_pending, merge_warning, review_claim_event_id, review_points, review_ready_event_id, review_type, reviewed_sha, rework_scope

## WAIVER_GRANTED

- required: kind, waiver_id
- optional: approver, evidence, expires_at, new, old, reason, target

## WAIVER_REVOKED

- required: waiver_id
- optional: reason
