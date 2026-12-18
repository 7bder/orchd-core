"""Review-attempt bindings and retraction dependencies.

An implementation attempt is the ``DONE`` event that submitted it.  Review
events created by this engine point at that event (``attempt_id``) and at the
review step they were produced from.  Withdrawing a parent does not withdraw
another author's event; it only removes that event from the effective history.

Older ledgers have no explicit bindings.  For those events the nearest earlier
event of the required type is used, including a withdrawn one: otherwise
withdrawing the latest DONE would accidentally resurrect an even older review
cycle.
"""

from __future__ import annotations

from typing import Any

from orchd.contracts.events import (
    EVENT_CLAIMED,
    EVENT_DONE,
    EVENT_RETRACT,
    EVENT_REVIEW_CLAIMED,
    EVENT_REVIEW_READY,
    EVENT_REVIEW_SUBMITTED,
)

_REVIEW_EVENTS = frozenset({
    EVENT_REVIEW_READY, EVENT_REVIEW_CLAIMED, EVENT_REVIEW_SUBMITTED,
})


def retracted_event_ids(events: list[dict[str, Any]]) -> set[str]:
    """Return every target explicitly withdrawn by a RETRACT event."""
    return {
        str(event.get("target_event_id"))
        for event in events
        if isinstance(event, dict)
        and event.get("type") == EVENT_RETRACT
        and event.get("target_event_id")
    }


def bind_event_to_attempt(
    events: list[dict[str, Any]], event: dict[str, Any]
) -> None:
    """Add causal references to a new event before it is persisted.

    Missing references are deliberate for legacy-shaped events (for example a
    short-circuit approval with no REVIEW_CLAIMED).  The replay fallback then
    applies the same nearest-predecessor rule as for old ledgers.
    """
    task_id = str(event.get("task_id") or "")
    if not task_id:
        return
    relevant: list[dict[str, Any]] = []
    for prior in events:
        if not isinstance(prior, dict) or str(prior.get("task_id") or "") != task_id:
            continue
        relevant.append(prior)

    etype = event.get("type")
    if etype == EVENT_DONE:
        claims = [e for e in relevant if e.get("type") == EVENT_CLAIMED]
        if claims and claims[-1].get("event_id"):
            event.setdefault("claim_event_id", str(claims[-1]["event_id"]))
        return
    if etype not in _REVIEW_EVENTS:
        return

    done_indices = [
        i for i, prior in enumerate(relevant) if prior.get("type") == EVENT_DONE
    ]
    if not done_indices:
        return
    done_idx = done_indices[-1]
    attempt_id = str(relevant[done_idx]["event_id"])
    after_done = relevant[done_idx + 1:]
    event.setdefault("attempt_id", attempt_id)
    ready = [e for e in after_done if e.get("type") == EVENT_REVIEW_READY]
    if ready and ready[-1].get("event_id"):
        event.setdefault("review_ready_event_id", str(ready[-1]["event_id"]))
    if etype == EVENT_REVIEW_SUBMITTED:
        claims = [e for e in after_done if e.get("type") == EVENT_REVIEW_CLAIMED]
        if claims and claims[-1].get("event_id"):
            event.setdefault("review_claim_event_id", str(claims[-1]["event_id"]))


def filter_effective_events(
    events: list[dict[str, Any]], retracted: set[str]
) -> list[dict[str, Any]]:
    """Return events still effective after explicit and inherited withdrawal.

    RETRACT events themselves are omitted: callers already hold the complete
    set of targets.  A review event whose implementation attempt, ready step,
    or review claim is no longer effective is kept in the ledger for audit but
    omitted from state replay.
    """
    effective_claims: set[str] = set()
    effective_dones: set[str] = set()
    effective_ready: set[str] = set()
    effective_review_claims: set[str] = set()
    raw_last: dict[tuple[str, str], str] = {}
    ready_by_attempt: dict[tuple[str, str], str] = {}
    claim_by_attempt: dict[tuple[str, str], str] = {}
    out: list[dict[str, Any]] = []

    for event in events:
        if not isinstance(event, dict) or event.get("type") == EVENT_RETRACT:
            continue
        task_id = str(event.get("task_id") or "")
        eid = str(event.get("event_id") or "")
        etype = event.get("type")
        active = bool(eid) and eid not in retracted

        if etype == EVENT_CLAIMED:
            raw_last[(task_id, etype)] = eid
            if active:
                effective_claims.add(eid)
                out.append(event)
            continue

        if etype == EVENT_DONE:
            parent = event.get("claim_event_id") or raw_last.get(
                (task_id, EVENT_CLAIMED)
            )
            raw_last[(task_id, etype)] = eid
            if active and (not parent or str(parent) in effective_claims):
                effective_dones.add(eid)
                out.append(event)
            continue

        if etype not in _REVIEW_EVENTS:
            if active:
                out.append(event)
            continue

        attempt = event.get("attempt_id") or raw_last.get((task_id, EVENT_DONE))
        attempt_key = str(attempt) if attempt else ""
        ready = event.get("review_ready_event_id") or ready_by_attempt.get(
            (task_id, attempt_key)
        )
        review_claim = event.get("review_claim_event_id") or claim_by_attempt.get(
            (task_id, attempt_key)
        )

        # Update nearest-predecessor state even for an ineffective event, so a
        # later legacy event cannot silently attach itself to an older cycle.
        if etype == EVENT_REVIEW_READY:
            raw_last[(task_id, etype)] = eid
        elif etype == EVENT_REVIEW_CLAIMED:
            raw_last[(task_id, etype)] = eid

        parent_ok = (
            (not attempt or str(attempt) in effective_dones)
            and (not ready or str(ready) in effective_ready)
            and (
                etype != EVENT_REVIEW_SUBMITTED
                or not review_claim
                or str(review_claim) in effective_review_claims
            )
        )
        if not active or not parent_ok:
            continue
        if etype == EVENT_REVIEW_READY:
            effective_ready.add(eid)
            ready_by_attempt[(task_id, attempt_key)] = eid
        elif etype == EVENT_REVIEW_CLAIMED:
            effective_review_claims.add(eid)
            claim_by_attempt[(task_id, attempt_key)] = eid
        out.append(event)

    return out
