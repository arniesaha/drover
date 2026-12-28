"""Durable report consumption at the Factory observer/owner adapter boundary.

Uses the existing control store and outbox conventions: immutable identities,
transactional intent, bounded leases, at-least-once delivery, fenced ack. There
is no executor, scheduler, TaskFlow client, or permission/approval mutation.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from drover.server.control_outbox import (
    canonical_payload,
    event_payload_expression,
    event_payload_join,
    is_postgres_connection,
)
from drover.server.db import control_plane_connection
from drover.server.harness.factory_observer import factory_observer_projection
from drover.server.harness.owner_relay import Binding, Candidates
from drover.server.harness.registry import HarnessRegistry

MAX_DELIVERIES = 3
MAX_LEASE_SECONDS = 300
MAX_COMPLETION_PROJECTION_BATCH = 100
OWNER_TELEMETRY_SOURCE = "owner-telemetry"


def _observation_retry_delay(event_id: str, attempts: int) -> int:
    """Return a capped deterministic retry delay for a start observation.

    A start observation never performs the worker's effect.  It can therefore
    retain its durable identity and retry after a transient owner failure.  The
    first three delays preserve the historical 5/10/20-second cadence; later
    retries add deterministic jitter inside the capped exponential window so
    recovering owners do not synchronize on the same wake.
    """
    # Bound the exponent before calculating it: this path intentionally has
    # no fixed attempt cutoff, so a pathological durable counter must never
    # turn retry scheduling into unbounded arithmetic.
    base = 5 * 2 ** min(attempts - 1, 6)
    base = min(base, MAX_LEASE_SECONDS)
    if attempts <= MAX_DELIVERIES:
        return base
    spread = max(1, min(base // 5, 30))
    seed = int.from_bytes(
        hashlib.sha256(f"{event_id}:{attempts}".encode()).digest()[:2], "big"
    )
    return base - spread + seed % (spread + 1)


SCOPES = {
    "implementation": "commit_only",
    "integration": "publish_review",
    "deployment": "explicit_approval_required",
}
ACTION_TYPES = {
    "worker_started": "observe_worker_start",
    "worker_awaiting_input": "request_input",
    "worker_brief_completed": "review_worker_result",
    "worker_done": "review_worker_result",
    "worker_blocked": "resolve_worker_block",
    "worker_needs_approval": "request_approved_gate",
    "ci_red": "correct_ci",
    "ci_green": "review_ci",
    # This fact is emitted only by the GitHub coordinator after its separate
    # provider-verified close outcome.  It deliberately creates an owner wake
    # rather than treating that outcome as an acknowledgement.
    "github_acceptance_verified": "acknowledge_github_acceptance",
}
# An integration reservation covers the whole worker lifecycle. A start/input
# observation can checkpoint independently, but only a terminal worker report
# with its normal completed action receipt may release the serialized key.
TERMINAL_WORKER_REPORT_KINDS = frozenset(
    {
        "worker_brief_completed",
        "worker_done",
        "worker_blocked",
        "worker_needs_approval",
    }
)


class ContinuityConflict(ValueError):
    """An owner fence or immutable identity does not match."""


class IntegrationReservationHeld(ContinuityConflict):
    """A different signed integration launch currently owns the key."""


def continuity_request(store: FactoryObserverContinuity, body: dict) -> dict:
    """Fixed boundary operations for OpenClaw and future owner adapters."""
    contracts = {
        "initialize": (
            {"session_id", "objective", "checkpoint"},
            {"authority_scope", "authorized_owner_id", "handoff_token"},
        ),
        "issue_handoff": (
            {"session_id", "objective", "checkpoint", "authorized_owner_id"},
            {"authority_scope", "issued_by"},
        ),
        "lease": ({"run_id", "owner_id"}, {"owner_epoch", "lease_seconds"}),
        "report": (
            {
                "run_id",
                "source",
                "source_event_id",
                "subject",
                "sequence",
                "kind",
                "summary",
            },
            set(),
        ),
        "consume": ({"run_id", "owner_id", "owner_epoch"}, set()),
        "acknowledge": (
            {"run_id", "owner_id", "owner_epoch", "event_id", "checkpoint"},
            set(),
        ),
        "action_intent": (
            {"run_id", "owner_id", "owner_epoch", "wake_id", "action_fingerprint"},
            {"artifact"},
        ),
    }
    operation = body.get("operation")
    if not isinstance(operation, str) or operation not in contracts:
        raise ValueError("unsupported continuity operation")
    required, optional = contracts[operation]
    args = {key: value for key, value in body.items() if key != "operation"}
    if not required <= args.keys() or args.keys() - (required | optional):
        raise ValueError("missing or unsupported continuity fields")
    # getattr is fenced by the fixed operation allowlist above.
    result = getattr(store, operation)(**args)
    run_id = (
        result["run_id"]
        if operation == "issue_handoff"
        else result if operation == "initialize" else args["run_id"]
    )
    response = {"continuity": store.status(run_id)}
    if operation == "issue_handoff":
        response["handoff_token"] = result["handoff_token"]
    if operation == "report":
        response["event_id"] = result
    if operation == "consume":
        response["delivery"] = result
    if operation == "action_intent":
        response["action_intent"] = result
    return response


def _text(value: str, name: str, limit: int = 4000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{name} must be non-empty text of at most {limit} characters")
    return value


def _handoff_token_sha256(token: str) -> str:
    _text(token, "handoff_token", 512)
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _integer(value: int, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer in {minimum}..{maximum}")
    return value


def _telemetry_timestamp(value: str | None) -> str | None:
    """Accept a bounded, offset-aware owner activity timestamp.

    The value is telemetry rather than a control-plane clock, so retain the
    sender's ISO representation after validating it. It must never advance a
    lease or any other authority fence.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 64:
        raise ValueError("session_activity_at must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("session_activity_at must be an ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError("session_activity_at must be an ISO timestamp")
    return value


def _telemetry_error(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 1000:
        raise ValueError("last_error must be non-empty text of at most 1000 characters")
    return value


def _row(con, sql, params):
    result = con.execute(sql, params)
    row = result.fetchone()
    return dict(zip((col[0] for col in result.description), row)) if row else None


def _serialization_binding(
    delivery_role: str, repository: str | None, serialization_key: str | None
) -> tuple[str, str | None, str | None]:
    """Validate the signed logical serialization extension.

    It fences a conflicting delivery under implementation authority; it is not
    the broader integration/publish authority scope.
    """
    if delivery_role == "standard":
        if repository is not None or serialization_key is not None:
            raise ValueError("standard delivery cannot carry serialization metadata")
        return delivery_role, None, None
    if delivery_role != "integration_serialized":
        raise ValueError("unknown delivery role")
    import re

    if (
        not isinstance(repository, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or not isinstance(serialization_key, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,190}", serialization_key)
    ):
        raise ValueError("invalid integration serialization binding")
    return delivery_role, repository, serialization_key


def _intent_wire(row: dict) -> dict:
    return {
        "wake_id": row["wake_id"],
        "action_fingerprint": row["action_fingerprint"],
        "state": row["state"],
        "artifact": row["artifact"],
    }


def _lock_observer_session(con, session_id: str):
    """Lock the stable observer key shared by projection and first handoff."""
    lock = " FOR UPDATE" if is_postgres_connection(con) else ""
    return _row(
        con,
        "SELECT handoff_mode, host_id FROM harness_sessions WHERE session_id = ?"
        + lock,
        [session_id],
    )


def lock_observer_sessions(con, session_ids) -> None:
    """Acquire all observer-session locks in one global order for a batch."""
    for session_id in sorted({str(session_id) for session_id in session_ids}):
        _lock_observer_session(con, session_id)


def _validate_report(
    *,
    source: str,
    source_event_id: str,
    subject: str,
    sequence: int,
    kind: str,
    summary: str,
) -> str:
    """Validate one immutable report and return its canonical payload."""
    for name, value in {
        "source": source,
        "source_event_id": source_event_id,
        "subject": subject,
    }.items():
        _text(value, name, 191)
    _integer(sequence, "sequence", 0, 2**63 - 1)
    _text(summary, "summary", 2000)
    if kind not in ACTION_TYPES:
        raise ValueError("unsupported report kind")
    payload = canonical_payload(
        dict(
            source=source,
            source_event_id=source_event_id,
            subject=subject,
            sequence=sequence,
            kind=kind,
            summary=summary,
        )
    )
    return payload


def _report_event_id(run_id: str, source: str, source_event_id: str) -> str:
    return hashlib.sha256(
        canonical_payload(
            {"run_id": run_id, "source": source, "source_event_id": source_event_id}
        ).encode()
    ).hexdigest()


def _record_report(
    con,
    *,
    run_id: str,
    source: str,
    source_event_id: str,
    subject: str,
    sequence: int,
    kind: str,
    summary: str,
    received_at: datetime,
    wake_candidates: Candidates | None = None,
    wake_binding: Binding | None = None,
) -> str:
    """Insert a report using the caller's already-open control transaction."""
    payload = _validate_report(
        source=source,
        source_event_id=source_event_id,
        subject=subject,
        sequence=sequence,
        kind=kind,
        summary=summary,
    )
    event_id = _report_event_id(run_id, source, source_event_id)
    existing = _row(
        con,
        "SELECT payload_json FROM factory_observer_inbox WHERE event_id = ?",
        [event_id],
    )
    if existing:
        if existing["payload_json"] != payload:
            raise ContinuityConflict("source event identity has divergent content")
        return event_id
    con.execute(
        """INSERT INTO factory_observer_inbox
        (event_id, run_id, source, subject, sequence, payload_json, received_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)""",
        [event_id, run_id, source, subject, sequence, payload, received_at],
    )
    if wake_candidates is not None and wake_binding is not None:
        current = wake_candidates.get(wake_binding)
        if current is None or current[0] < sequence:
            wake_candidates[wake_binding] = (sequence, event_id)
    return event_id


def _record_completion_receipt(
    con,
    *,
    harness_event_id: str,
    run_id: str | None,
    session_id: str,
    sequence: int | None,
    state: str,
    reason: str | None,
    continuity_event_id: str | None,
    recorded_at: datetime,
) -> str:
    """Durably retain one completion-projection result by harness event ID."""
    existing = _row(
        con,
        "SELECT state FROM factory_observer_completion_receipts WHERE harness_event_id = ?",
        [harness_event_id],
    )
    if existing is not None:
        # A completion received before the run was initialized or its owner
        # handoff was authorized is a durable pending fact, not a terminal
        # rejection. Once the authorized handoff exists, reconcile that exact
        # existing harness event to its one projected action. Other outcomes
        # are immutable, so replay cannot mutate history.
        if (
            existing["state"] != "pending_authorization"
            or state == "pending_authorization"
        ):
            return existing["state"]
        con.execute(
            """UPDATE factory_observer_completion_receipts
               SET run_id = ?, session_id = ?, sequence = ?, state = ?, reason = ?,
                   continuity_event_id = ?, recorded_at = ?
             WHERE harness_event_id = ?""",
            [
                run_id,
                session_id,
                sequence,
                state,
                reason,
                continuity_event_id,
                recorded_at,
                harness_event_id,
            ],
        )
        return state
    con.execute(
        """INSERT INTO factory_observer_completion_receipts
        (harness_event_id, run_id, session_id, sequence, state, reason,
         continuity_event_id, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            harness_event_id,
            run_id,
            session_id,
            sequence,
            state,
            reason,
            continuity_event_id,
            recorded_at,
        ],
    )
    return state


def _completion_payload(payload: dict | None) -> dict | None:
    """Return the completion member from flat or EventPusher wire payloads."""
    if not isinstance(payload, dict):
        return None
    inner = payload.get("payload")
    if isinstance(inner, dict) and "turn_complete" in inner:
        return inner
    return payload if "turn_complete" in payload else None


def record_observer_worker_completion(
    con,
    *,
    event_id: str,
    session_id: str,
    event_type: str,
    sequence: int | None,
    payload: dict | None,
    received_at: datetime,
    wake_candidates: Candidates | None = None,
) -> str | None:
    """Project one Drover completion and retain its truthful durable outcome.

    Only Factory observer sessions enter this ledger.  Each relevant source
    event has one receipt, including a malformed completion or a completion
    received before an authorized owner handoff.  The caller keeps all writes
    in its existing event transaction, so an inserted event cannot lose a
    successful projection and a failed projection cannot disappear silently.
    """
    completion = _completion_payload(payload)
    if completion is None:
        return None
    session = _lock_observer_session(con, session_id)
    if session is None or session["handoff_mode"] != "factory_observer":
        return None
    # Serialize projection with owner-handoff redemption. The session row
    # exists before a run does, so it also protects the first-run gap where a
    # missing run cannot be locked. Without it, ingestion can commit a pending
    # receipt after redemption's recovery scan and strand a valid completion.
    lock = " FOR UPDATE" if is_postgres_connection(con) else ""
    run = _row(
        con,
        "SELECT run_id FROM factory_observer_runs WHERE session_id = ?" + lock,
        [session_id],
    )
    if run is None:
        return _record_completion_receipt(
            con,
            harness_event_id=event_id,
            run_id=None,
            session_id=session_id,
            sequence=sequence if type(sequence) is int else None,
            state="pending_authorization",
            reason="observer_run_not_initialized",
            continuity_event_id=None,
            recorded_at=received_at,
        )
    # Only the literal completion flag authorizes a completed-worker fact.
    if completion.get("turn_complete") is not True:
        return _record_completion_receipt(
            con,
            harness_event_id=event_id,
            run_id=run["run_id"],
            session_id=session_id,
            sequence=sequence if type(sequence) is int else None,
            state="rejected",
            reason="completion_requires_true_turn_complete",
            continuity_event_id=None,
            recorded_at=received_at,
        )
    if event_type != "status":
        return _record_completion_receipt(
            con,
            harness_event_id=event_id,
            run_id=run["run_id"],
            session_id=session_id,
            sequence=sequence if type(sequence) is int else None,
            state="rejected",
            reason="completion_requires_status_event",
            continuity_event_id=None,
            recorded_at=received_at,
        )
    if type(sequence) is not int or sequence < 0:
        return _record_completion_receipt(
            con,
            harness_event_id=event_id,
            run_id=run["run_id"],
            session_id=session_id,
            sequence=None,
            state="rejected",
            reason="completion_requires_nonnegative_sequence",
            continuity_event_id=None,
            recorded_at=received_at,
        )
    owner = _row(
        con,
        "SELECT authorized_owner_id, authority_scope FROM factory_observer_runs WHERE run_id = ?",
        [run["run_id"]],
    )
    if not owner or not owner["authorized_owner_id"]:
        return _record_completion_receipt(
            con,
            harness_event_id=event_id,
            run_id=run["run_id"],
            session_id=session_id,
            sequence=sequence,
            state="pending_authorization",
            reason="authorized_owner_handoff_required",
            continuity_event_id=None,
            recorded_at=received_at,
        )
    continuity_event_id = _record_report(
        con,
        run_id=run["run_id"],
        source="drover",
        source_event_id=event_id,
        subject=session_id,
        sequence=sequence,
        wake_candidates=wake_candidates,
        wake_binding=(
            Binding(
                owner["authorized_owner_id"],
                run["run_id"],
                session["host_id"],
                session_id,
            )
            if owner["authority_scope"] == "implementation"
            else None
        ),
        kind="worker_brief_completed",
        summary="Drover harness session reported a completed turn.",
        received_at=received_at,
    )
    return _record_completion_receipt(
        con,
        harness_event_id=event_id,
        run_id=run["run_id"],
        session_id=session_id,
        sequence=sequence,
        state="projected",
        reason=None,
        continuity_event_id=continuity_event_id,
        recorded_at=received_at,
    )


def record_work_coordinator_state(
    con,
    *,
    event_id: str,
    session_id: str,
    event_type: str,
    sequence: int | None,
    payload: dict | None,
    received_at: datetime,
) -> str | None:
    """Project explicit coordinator worker states into the same durable inbox.

    Factory sessions retain their TaskFlow completion contract. Coordinator
    sessions opt in only through their committed launch binding, and all state
    reports use the immutable harness event identity for replay safety.
    """
    if event_type != "assistant_output" or type(sequence) is not int or sequence < 0:
        return None
    session = _lock_observer_session(con, session_id)
    if session is None or session["handoff_mode"] != "work_coordinator":
        return None
    run = _row(
        con,
        "SELECT run_id FROM factory_observer_runs WHERE session_id = ?",
        [session_id],
    )
    if run is None:
        return None
    from drover.server.harness.events import is_text_stream_delta
    from drover.server.harness.worker_state import _message_text, parse_state_line

    # The persisted envelope carries the message in ``text`` next to an empty
    # ``payload`` object, so an inner-payload-first lookup misses every
    # declaration (#809's worker declared done and nobody heard).
    if is_text_stream_delta(payload):
        return None
    parsed = parse_state_line(_message_text(payload))
    if not parsed or parsed["state"] not in _DECLARED_KINDS:
        return None
    return _record_declared_state(
        con,
        run_id=run["run_id"],
        event_id=event_id,
        session_id=session_id,
        sequence=sequence,
        parsed=parsed,
        received_at=received_at,
    )


_DECLARED_KINDS = {
    "done": "worker_done",
    "blocked": "worker_blocked",
    "needs_approval": "worker_needs_approval",
}


def _record_declared_state(
    con, *, run_id, event_id, session_id, sequence, parsed, received_at
) -> str:
    """One identity for a declared state, shared by ingest and the sweep."""
    detail = parsed.get("reason") or parsed.get("sha") or parsed["state"]
    return _record_report(
        con,
        run_id=run_id,
        source="drover-work-coordinator",
        source_event_id=event_id,
        subject=session_id,
        sequence=sequence,
        kind=_DECLARED_KINDS[parsed["state"]],
        summary=f"Worker declared {parsed['state']}: {detail}",
        received_at=received_at,
    )


IDLE_SOURCE = "drover-work-coordinator-idle"
DEFAULT_IDLE_UNDECLARED_SECONDS = 300
_IDLE_SWEEP_LIMIT = 50
_IDLE_EVENT_SCAN = 200
_IDLE_EXCERPT = 1200
_ENDED = ("completed", "terminated", "errored", "failed")


def _final_turn_output(
    con, session_id: str
) -> tuple[str, int, str, dict | None] | None:
    """Event id, sequence, text and declared state of the turn's last output.

    None when the turn produced no final output. A declared terminal state
    anywhere in the turn wins over the last message.
    """
    from drover.server.harness.events import is_text_stream_delta
    from drover.server.harness.worker_state import _message_text, parse_state_line

    rows = con.execute(
        f"""SELECT e.event_id, e.event_type, e.seq,
                   {event_payload_expression(con)} AS payload_json
              FROM harness_events e {event_payload_join(con)}
             WHERE e.session_id = ? AND e.event_type IN ('assistant_output', 'user_input')
             ORDER BY e.created_at DESC, e.seq DESC, e.event_id DESC
             LIMIT {_IDLE_EVENT_SCAN}""",
        [session_id],
    ).fetchall()
    final = None
    for event_id, event_type, seq, payload_json in rows:
        if event_type == "user_input":
            break
        try:
            payload = json.loads(payload_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or is_text_stream_delta(payload):
            continue
        text = _message_text(payload)
        if not text or not text.strip():
            continue
        entry = (str(event_id), seq if type(seq) is int and seq >= 0 else 0, text)
        parsed = parse_state_line(text)
        if parsed and parsed["state"] in _DECLARED_KINDS:
            return (*entry, parsed)
        if final is None:
            final = (*entry, None)
    return final


def sweep_idle_undeclared(
    con,
    *,
    now: datetime,
    deadline_seconds: int = DEFAULT_IDLE_UNDECLARED_SECONDS,
    limit: int = _IDLE_SWEEP_LIMIT,
) -> list[str]:
    """Return the new report ids for workers idle at ``awaiting: input``.

    Real workers routinely finish and stop without a ``Drover-State`` line. Once
    such a worker has produced output and been idle for the deadline, one
    ``worker_brief_completed`` fact carrying its final output wakes the bound
    owner, who decides done or blocked. A turn that did declare done, blocked or
    needs-approval but whose ingest-time projection was missed is reconciled to
    the same fact the projection would have written. The identity is the worker's last output
    event, so repeated sweeps and replays are no-ops while a new turn that ends
    idle again is a new fact. Runs inside the caller's transaction.
    """
    _integer(deadline_seconds, "deadline_seconds", 1, 7 * 24 * 3600)
    cutoff = now - timedelta(seconds=deadline_seconds)
    lock = " FOR UPDATE OF s, r SKIP LOCKED" if is_postgres_connection(con) else ""
    placeholders = ", ".join("?" for _ in _ENDED)
    candidates = con.execute(
        f"""SELECT s.session_id, r.run_id
              FROM harness_sessions s
              JOIN factory_observer_runs r ON r.session_id = s.session_id
             WHERE s.handoff_mode = 'work_coordinator' AND s.awaiting = 'input'
               AND s.status NOT IN ({placeholders})
               AND s.last_activity <= ?
               AND r.authorized_owner_id IS NOT NULL
             ORDER BY s.last_activity, s.session_id
             LIMIT ?{lock}""",
        [*_ENDED, cutoff, limit],
    ).fetchall()
    recorded = []
    for session_id, run_id in candidates:
        final = _final_turn_output(con, str(session_id))
        if final is None:
            continue
        source_event_id, sequence, text, declared = final
        source = "drover-work-coordinator" if declared else IDLE_SOURCE
        if _row(
            con,
            "SELECT 1 AS present FROM factory_observer_inbox WHERE event_id = ?",
            [_report_event_id(run_id, source, source_event_id)],
        ):
            continue
        if declared:
            # Ingest-time projection missed this declaration (it is the same
            # identity, so a later replay of the event is a no-op).
            try:
                recorded.append(
                    _record_declared_state(
                        con,
                        run_id=run_id,
                        event_id=source_event_id,
                        session_id=str(session_id),
                        sequence=sequence,
                        parsed=declared,
                        received_at=now,
                    )
                )
            except ContinuityConflict:
                pass
            continue
        excerpt = " ".join(text.split())[:_IDLE_EXCERPT]
        try:
            recorded.append(
                _record_report(
                    con,
                    run_id=run_id,
                    source=IDLE_SOURCE,
                    source_event_id=source_event_id,
                    subject=str(session_id),
                    sequence=sequence,
                    kind="worker_brief_completed",
                    summary=(
                        f"idle_undeclared: worker idle at awaiting:input for "
                        f"{deadline_seconds}s without declaring done, blocked or "
                        f"needs-approval. Decide which from its final output: {excerpt}"
                    ),
                    received_at=now,
                )
            )
        except ContinuityConflict:
            continue
    return recorded


def finalised_session_ids(
    path: str | Path,
    session_ids,
    *,
    idle_awaiting_input_seconds: int | None = None,
    now: datetime | None = None,
) -> set[str]:
    """Sessions that are finalised or have outlived their capacity claim.

    A worker that declared done, or that the idle-undeclared sweep reported, has
    nothing left to run. Independently, an ``awaiting: input`` worker with no
    activity beyond the configured bound releases *capacity* without losing its
    resumable execution link. Callers use ``release_finalised=False`` for
    duplicate-execution checks, so this never permits a second execution of the
    same item. Blocked and needs-approval declarations keep their slot unless
    they later become stale under the configured bound.
    """
    ids = sorted({str(session_id) for session_id in session_ids})
    released: set[str] = set()
    if not ids:
        return released
    if idle_awaiting_input_seconds is not None:
        _integer(
            idle_awaiting_input_seconds, "idle_awaiting_input_seconds", 1, 7 * 24 * 3600
        )
    placeholders = ", ".join("?" for _ in ids)
    ended = ", ".join("?" for _ in _ENDED)
    with control_plane_connection(Path(path), timeout=5) as con:
        if idle_awaiting_input_seconds is not None:
            cutoff = (now or datetime.now(timezone.utc)) - timedelta(
                seconds=idle_awaiting_input_seconds
            )
            stale = con.execute(
                f"""SELECT session_id FROM harness_sessions
                      WHERE awaiting = 'input' AND status NOT IN ({ended})
                        AND last_activity <= ? AND session_id IN ({placeholders})""",
                [*_ENDED, cutoff, *ids],
            ).fetchall()
            released.update(str(session_id) for (session_id,) in stale)
        rows = con.execute(
            f"""SELECT s.session_id, r.run_id
                  FROM harness_sessions s
                  JOIN factory_observer_runs r ON r.session_id = s.session_id
                 WHERE s.handoff_mode = 'work_coordinator' AND s.awaiting = 'input'
                   AND s.status NOT IN ({ended})
                   AND s.session_id IN ({placeholders})""",
            [*_ENDED, *ids],
        ).fetchall()
        for session_id, run_id in rows:
            final = _final_turn_output(con, str(session_id))
            if final is None:
                continue
            source_event_id, _, _, declared = final
            if declared is None:
                source = IDLE_SOURCE
            elif declared["state"] == "done":
                source = "drover-work-coordinator"
            else:
                continue
            if _row(
                con,
                "SELECT 1 AS present FROM factory_observer_inbox WHERE event_id = ?",
                [_report_event_id(run_id, source, source_event_id)],
            ):
                released.add(str(session_id))
    return released


def record_observer_worker_completion_batch(
    con, records: list[dict], *, wake_candidates: Candidates | None = None
) -> dict[str, int]:
    """Project one bounded batch in source order using the caller transaction."""
    if len(records) > MAX_COMPLETION_PROJECTION_BATCH:
        raise ValueError("completion projection batch exceeds maximum")
    outcomes: dict[str, int] = {}
    for record in sorted(
        records,
        key=lambda item: (
            str(item["session_id"]),
            (
                item["sequence"]
                if type(item.get("sequence")) is int and item["sequence"] >= 0
                else 2**63
            ),
            item["received_at"],
            str(item["event_id"]),
        ),
    ):
        state = record_observer_worker_completion(
            con,
            event_id=str(record["event_id"]),
            session_id=str(record["session_id"]),
            event_type=str(record["event_type"]),
            sequence=record.get("sequence"),
            payload=record.get("payload"),
            received_at=record["received_at"],
            wake_candidates=wake_candidates,
        )
        if state is not None:
            outcomes[state] = outcomes.get(state, 0) + 1
    return outcomes


def _recover_pending_completions(con, *, session_id: str) -> None:
    """Reproject pending source facts after their first authorized handoff.

    Harness-event ingestion cannot reinsert an already durable event ID, so
    authorization must reconcile the retained pending receipt from the stored
    immutable event instead of waiting for an unreliable duplicate delivery.
    This caller is already inside initialize's transaction.
    """
    rows = con.execute(
        f"""SELECT e.event_id, e.session_id, e.event_type,
                   {event_payload_expression(con)} AS payload_json,
                   e.seq, e.created_at
              FROM factory_observer_completion_receipts r
              JOIN harness_events e ON e.event_id = r.harness_event_id
                   {event_payload_join(con)}
             WHERE r.session_id = ? AND r.state = 'pending_authorization'
             ORDER BY CASE WHEN e.seq IS NULL THEN 1 ELSE 0 END,
                      e.seq, e.created_at, e.event_id""",
        [session_id],
    ).fetchall()
    records = []
    for (
        event_id,
        event_session_id,
        event_type,
        payload_json,
        sequence,
        created_at,
    ) in rows:
        try:
            payload = json.loads(payload_json)
        except (TypeError, ValueError):
            payload = None
        records.append(
            {
                "event_id": str(event_id),
                "session_id": str(event_session_id),
                "event_type": str(event_type),
                "sequence": sequence,
                "payload": payload,
                "received_at": created_at,
            }
        )
    for offset in range(0, len(records), MAX_COMPLETION_PROJECTION_BATCH):
        record_observer_worker_completion_batch(
            con, records[offset : offset + MAX_COMPLETION_PROJECTION_BATCH]
        )


class FactoryObserverContinuity:
    """Local continuity facts correlated to an existing observer launch."""

    def __init__(
        self, path: str | Path, *, clock: Callable[[], datetime] | None = None
    ):
        self.path = Path(path)
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @contextmanager
    def _transaction(self, run_id: str | None = None):
        with control_plane_connection(self.path, timeout=5) as con:
            con.execute("BEGIN")
            try:
                run = None
                if run_id is not None:
                    _text(run_id, "run_id", 191)
                    lock = " FOR UPDATE" if is_postgres_connection(con) else ""
                    run = _row(
                        con,
                        "SELECT * FROM factory_observer_runs WHERE run_id = ?" + lock,
                        [run_id],
                    )
                    if run is None:
                        raise KeyError(run_id)
                yield con, run
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise

    def sweep_idle_undeclared(
        self, deadline_seconds: int = DEFAULT_IDLE_UNDECLARED_SECONDS
    ) -> list[str]:
        """One bounded sweep; see :func:`sweep_idle_undeclared`."""
        with self._transaction() as (con, _):
            return sweep_idle_undeclared(
                con, now=self.clock(), deadline_seconds=deadline_seconds
            )

    @staticmethod
    def _reserve_integration(con, run: dict, now: datetime) -> None:
        """Acquire one repository/key reservation or reject the live holder."""
        if run["delivery_role"] != "integration_serialized":
            return
        repository = run["serialization_repository"]
        key = run["serialization_key"]
        owner_id = run["authorized_owner_id"]
        if not repository or not key or not owner_id:
            raise ContinuityConflict("integration serialization binding is incomplete")
        con.execute(
            """INSERT INTO continuity_integration_reservations
            (repository, serialization_key, owner_id, run_id, generation,
             owner_epoch, state, acquired_at)
            VALUES (?, ?, ?, ?, 1, 0, 'reserved', ?)
            ON CONFLICT (repository, serialization_key) DO NOTHING""",
            [repository, key, owner_id, run["run_id"], now],
        )
        lock = " FOR UPDATE" if is_postgres_connection(con) else ""
        reservation = _row(
            con,
            """SELECT * FROM continuity_integration_reservations
            WHERE repository = ? AND serialization_key = ?""" + lock,
            [repository, key],
        )
        if reservation is None:
            raise ContinuityConflict("integration reservation is unavailable")
        if reservation["state"] == "reserved":
            if (
                reservation["run_id"] != run["run_id"]
                or reservation["owner_id"] != owner_id
            ):
                raise IntegrationReservationHeld("integration reservation is held")
        elif reservation["state"] == "released":
            reservation = _row(
                con,
                """UPDATE continuity_integration_reservations SET
                owner_id = ?, run_id = ?, generation = generation + 1,
                owner_epoch = 0, state = 'reserved', acquired_at = ?, released_at = NULL
                WHERE repository = ? AND serialization_key = ? AND state = 'released'
                RETURNING *""",
                [owner_id, run["run_id"], now, repository, key],
            )
            if reservation is None:
                raise ContinuityConflict("integration reservation changed")
        elif reservation["run_id"] != run["run_id"]:
            raise ContinuityConflict("integration reservation is unavailable")
        generation = reservation["generation"]
        if run.get("serialization_generation") not in {None, generation}:
            raise ContinuityConflict("integration reservation generation changed")
        con.execute(
            """UPDATE factory_observer_runs SET serialization_generation = ?
            WHERE run_id = ? AND serialization_generation IS NULL""",
            [generation, run["run_id"]],
        )
        run["serialization_generation"] = generation

    def reserve_integration_launch(
        self,
        *,
        run_id: str,
        owner_id: str,
        authority_scope: str,
        delivery_role: str,
        repository: str | None,
        serialization_key: str | None,
    ) -> bool:
        """Fence a signed serialized launch before creating its daemon session.

        The reservation row itself is the durable pre-create intent.  It may
        name a run that has not received a daemon session yet; ``initialize``
        later verifies that same immutable run before reporting its first
        worker event.  A competing run is therefore deferred before a daemon
        side effect, rather than becoming an unbound session after create.
        """
        _text(run_id, "run_id", 191)
        _text(owner_id, "owner_id", 191)
        if authority_scope not in SCOPES:
            raise ValueError("unsupported authority_scope")
        delivery_role, repository, serialization_key = _serialization_binding(
            delivery_role, repository, serialization_key
        )
        if delivery_role != "integration_serialized":
            return False
        if authority_scope != "implementation" or not owner_id.startswith(
            "drover:owner/"
        ):
            raise ValueError(
                "integration serialization requires a native implementation owner"
            )
        with self._transaction() as (con, _):
            existing = _row(
                con,
                "SELECT run_id FROM factory_observer_runs WHERE run_id = ?",
                [run_id],
            )
            if existing is not None:
                # A known run must be recovered through its session/ledger,
                # never re-reserved as a new pre-create launch.
                raise ContinuityConflict(
                    "integration launch already has a continuity run"
                )
            launch = {
                "run_id": run_id,
                "delivery_role": delivery_role,
                "serialization_repository": repository,
                "serialization_key": serialization_key,
                "authorized_owner_id": owner_id,
                "serialization_generation": None,
            }
            self._reserve_integration(con, launch, self.clock())
        return True

    @staticmethod
    def _fence_integration(
        con,
        run: dict,
        owner_id: str,
        owner_epoch: int,
        *,
        github_receipt_wake_id: str | None = None,
    ) -> None:
        if run["delivery_role"] != "integration_serialized":
            return
        changed = con.execute(
            """UPDATE continuity_integration_reservations SET owner_epoch = ?
            WHERE repository = ? AND serialization_key = ? AND run_id = ?
              AND owner_id = ? AND generation = ? AND state = 'reserved'
              AND owner_epoch <= ? RETURNING generation""",
            [
                owner_epoch,
                run["serialization_repository"],
                run["serialization_key"],
                run["run_id"],
                owner_id,
                run["serialization_generation"],
                owner_epoch,
            ],
        ).fetchone()
        if changed is not None:
            return
        if github_receipt_wake_id is None:
            raise ContinuityConflict("integration reservation fence changed")

        # The hint is not authority by itself. It must name the delivery this
        # operation would consume now, rather than another eligible receipt on
        # the same run.
        try:
            current_action = (
                json.loads(run["next_action_json"]) if run["next_action_json"] else None
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            current_action = None
        if isinstance(current_action, dict):
            current_wake_id = current_action.get("event_id")
        else:
            current = _row(
                con,
                """SELECT event_id FROM factory_observer_inbox
                WHERE run_id = ? AND state = 'pending'
                ORDER BY received_at, event_id LIMIT 1""",
                [run["run_id"]],
            )
            current_wake_id = current["event_id"] if current is not None else None
        if current_wake_id != github_receipt_wake_id:
            raise ContinuityConflict("github receipt fence does not match delivery")

        # A terminal work acknowledgement may correctly release the serialized
        # key before the separate provider-verified receipt reaches its native
        # owner.  That receipt cannot reserve or advance a successor: it may
        # pass only when it is the exact pending/delivered GitHub receipt for
        # the same released reservation generation and owner.
        reservation = _row(
            con,
            """SELECT owner_id, run_id, generation, state
            FROM continuity_integration_reservations
            WHERE repository = ? AND serialization_key = ?""",
            [run["serialization_repository"], run["serialization_key"]],
        )
        event = _row(
            con,
            """SELECT state, source, payload_json, action_json
            FROM factory_observer_inbox WHERE run_id = ? AND event_id = ?""",
            [run["run_id"], github_receipt_wake_id],
        )
        try:
            report = json.loads(event["payload_json"]) if event is not None else None
            action = json.loads(event["action_json"] or "null") if event else None
        except (TypeError, ValueError, json.JSONDecodeError):
            report = action = None
        if not (
            reservation is not None
            and reservation["state"] == "released"
            and reservation["run_id"] == run["run_id"]
            and reservation["owner_id"] == owner_id
            and reservation["generation"] == run["serialization_generation"]
            and event is not None
            and event["state"] in {"pending", "delivered"}
            and event["source"] == "github-provider-verdict"
            and isinstance(report, dict)
            and report.get("kind") == "github_acceptance_verified"
            and (
                event["state"] == "pending"
                or isinstance(action, dict)
                and action.get("type") == "acknowledge_github_acceptance"
            )
        ):
            raise ContinuityConflict("integration reservation fence changed")

    @staticmethod
    def _release_integration(
        con, run: dict, owner_id: str, owner_epoch: int, now: datetime
    ) -> None:
        if run["delivery_role"] != "integration_serialized":
            return
        changed = con.execute(
            """UPDATE continuity_integration_reservations
            SET state = 'released', released_at = ?
            WHERE repository = ? AND serialization_key = ? AND run_id = ?
              AND owner_id = ? AND generation = ? AND owner_epoch = ?
              AND state = 'reserved' RETURNING generation""",
            [
                now,
                run["serialization_repository"],
                run["serialization_key"],
                run["run_id"],
                owner_id,
                run["serialization_generation"],
                owner_epoch,
            ],
        ).fetchone()
        if changed is None:
            raise ContinuityConflict("integration reservation fence changed")

    def release_terminal_failure(self, run_id: str, *, session_id: str) -> bool:
        """Release one untouched serialized run after its bound daemon errors.

        The caller must first prove the exact coordinator session reached a
        terminal failed/errored state. This method only releases that run's
        still-reserved key; it never releases a successor, an owner action, or
        an integration that has already produced a non-observational delivery
        receipt. A completed observe-worker-start receipt records only that
        the owner observed startup; it is not the candidate's final effect.
        """
        _text(run_id, "run_id", 191)
        _text(session_id, "session_id", 191)
        with self._transaction(run_id) as (con, run):
            if run["session_id"] != session_id:
                raise ContinuityConflict("terminal failure session changed")
            if run["delivery_role"] != "integration_serialized":
                return False
            if run["next_action_json"]:
                raise ContinuityConflict("terminal failure has owner action")
            receipts = con.execute(
                """SELECT receipt.wake_id, receipt.action_fingerprint, receipt.state,
                inbox.state, inbox.action_json
                FROM continuity_owner_action_intents AS receipt
                LEFT JOIN factory_observer_inbox AS inbox
                  ON inbox.event_id = receipt.wake_id AND inbox.run_id = receipt.run_id
                WHERE receipt.run_id = ?""",
                [run_id],
            ).fetchall()
            for (
                wake_id,
                fingerprint,
                receipt_state,
                inbox_state,
                action_json,
            ) in receipts:
                try:
                    action = json.loads(action_json or "null")
                except (TypeError, ValueError, json.JSONDecodeError):
                    action = None
                # A completed, acknowledged start observation is durable
                # bookkeeping, not a candidate effect. Every other receipt is
                # an owner action whose externally visible result must retain
                # the serialized reservation.
                if not (
                    receipt_state == "complete"
                    and inbox_state == "acknowledged"
                    and isinstance(action, dict)
                    and action.get("type") == "observe_worker_start"
                    and action.get("event_id") == wake_id
                    and action.get("action_id") == fingerprint
                ):
                    raise ContinuityConflict("terminal failure has owner receipt")
            reservation = _row(
                con,
                "SELECT * FROM continuity_integration_reservations WHERE repository = ? AND serialization_key = ?"
                + (" FOR UPDATE" if is_postgres_connection(con) else ""),
                [run["serialization_repository"], run["serialization_key"]],
            )
            if reservation is None:
                raise ContinuityConflict("integration reservation is unavailable")
            if reservation["state"] == "released":
                if reservation["run_id"] == run_id:
                    return False
                raise ContinuityConflict("integration reservation changed")
            if (
                reservation["state"] != "reserved"
                or reservation["run_id"] != run_id
                or reservation["owner_id"] != run["authorized_owner_id"]
                or reservation["generation"] != run["serialization_generation"]
            ):
                raise ContinuityConflict("integration reservation changed")
            changed = con.execute(
                """UPDATE continuity_integration_reservations
                   SET state = 'released', released_at = ?
                 WHERE repository = ? AND serialization_key = ? AND run_id = ?
                   AND owner_id = ? AND generation = ? AND state = 'reserved'
                 RETURNING generation""",
                [
                    self.clock(),
                    run["serialization_repository"],
                    run["serialization_key"],
                    run_id,
                    run["authorized_owner_id"],
                    run["serialization_generation"],
                ],
            ).fetchone()
            if changed is None:
                raise ContinuityConflict("integration reservation changed")
            return True

    def initialize(
        self,
        *,
        session_id: str,
        objective: str,
        checkpoint: str,
        authority_scope: str = "implementation",
        authorized_owner_id: str | None = None,
        handoff_token: str | None = None,
        delivery_role: str = "standard",
        repository: str | None = None,
        serialization_key: str | None = None,
        expected_effect_artifact: str | None = None,
        committed_provenance: bool | None = None,
        m2_ack_pending: bool | None = None,
    ) -> str:
        """Idempotent opt-in; never launch or change the correlated session."""
        _text(session_id, "session_id", 191)
        _text(objective, "objective")
        _text(checkpoint, "checkpoint")
        if authorized_owner_id is not None:
            _text(authorized_owner_id, "authorized_owner_id", 191)
        if handoff_token is not None:
            _handoff_token_sha256(handoff_token)
            if authorized_owner_id is None:
                raise PermissionError("handoff redemption requires an owner identity")
        if authority_scope not in SCOPES:
            raise ValueError("unsupported authority_scope")
        delivery_role, repository, serialization_key = _serialization_binding(
            delivery_role, repository, serialization_key
        )
        if expected_effect_artifact is not None:
            _text(expected_effect_artifact, "expected_effect_artifact", 2000)
        if committed_provenance is not None and not isinstance(
            committed_provenance, bool
        ):
            raise ValueError("committed_provenance must be boolean or null")
        if committed_provenance is True and expected_effect_artifact is None:
            raise ValueError("committed provenance requires expected effect")
        if m2_ack_pending is not None and not isinstance(m2_ack_pending, bool):
            raise ValueError("m2_ack_pending must be boolean or null")
        if m2_ack_pending is True and (
            authority_scope != "implementation" or expected_effect_artifact is None
        ):
            raise ValueError("M2 handoff requires implementation expected effect")
        if (
            delivery_role == "integration_serialized"
            and authority_scope != "implementation"
        ):
            raise ValueError(
                "integration serialization requires implementation authority"
            )
        if delivery_role == "integration_serialized" and not (
            isinstance(authorized_owner_id, str)
            and authorized_owner_id.startswith("drover:owner/")
        ):
            raise ValueError("integration serialization requires a native owner")
        session = HarnessRegistry(self.path).get_session(session_id)
        projection = factory_observer_projection(session)
        if projection is None:
            raise ValueError("an existing Factory observer session is required")
        run_id = projection["run_id"]
        with self._transaction() as (con, _):
            _lock_observer_session(con, session_id)
            con.execute(
                """INSERT INTO factory_observer_runs
                (run_id, session_id, expected_revision, objective, checkpoint,
                 authority_scope, authorized_owner_id, delivery_role,
                 serialization_repository, serialization_key, expected_effect_artifact,
                 committed_provenance, m2_ack_pending, updated_at)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (run_id) DO NOTHING""",
                [
                    run_id,
                    session_id,
                    projection["expected_revision"],
                    objective,
                    checkpoint,
                    authority_scope,
                    authorized_owner_id,
                    delivery_role,
                    repository,
                    serialization_key,
                    expected_effect_artifact,
                    committed_provenance,
                    m2_ack_pending,
                    self.clock(),
                ],
            )
            lock = " FOR UPDATE" if is_postgres_connection(con) else ""
            existing = _row(
                con,
                "SELECT * FROM factory_observer_runs WHERE run_id = ?" + lock,
                [run_id],
            )
            # A replay must not replace an advanced checkpoint or broaden scope.
            for name, value in {
                "session_id": session_id,
                "objective": objective,
                "authority_scope": authority_scope,
                "expected_revision": projection["expected_revision"],
                "delivery_role": delivery_role,
                "serialization_repository": repository,
                "serialization_key": serialization_key,
                "expected_effect_artifact": expected_effect_artifact,
                "committed_provenance": committed_provenance,
                "m2_ack_pending": m2_ack_pending,
            }.items():
                if existing[name] != value:
                    raise ContinuityConflict(f"run {name} is immutable")
            existing_owner = existing.get("authorized_owner_id")
            if handoff_token is not None:
                handoff_owner = existing.get("handoff_owner_id")
                token_sha256 = existing.get("handoff_token_sha256")
                if (
                    handoff_owner != authorized_owner_id
                    or not token_sha256
                    or not hmac.compare_digest(
                        token_sha256, _handoff_token_sha256(handoff_token)
                    )
                ):
                    # A bearer has proved its identity at the HTTP edge, but
                    # not that it was named by the observer-session handoff.
                    raise PermissionError("owner is not authorized for this handoff")
                if existing_owner is None:
                    con.execute(
                        """UPDATE factory_observer_runs
                        SET authorized_owner_id = ?, handoff_redeemed_at = ?, updated_at = ?
                        WHERE run_id = ?""",
                        [authorized_owner_id, self.clock(), self.clock(), run_id],
                    )
                    _recover_pending_completions(con, session_id=session_id)
                elif existing_owner != authorized_owner_id:
                    raise PermissionError("owner is not authorized for this handoff")
            elif existing_owner is None and authorized_owner_id is not None:
                # An existing local observer can receive its first explicit
                # trusted-adapter handoff. The HTTP boundary requires the
                # separately issued bearer-bound token path above.
                con.execute(
                    "UPDATE factory_observer_runs SET authorized_owner_id = ?, updated_at = ? WHERE run_id = ?",
                    [authorized_owner_id, self.clock(), run_id],
                )
            elif existing_owner != authorized_owner_id and (
                existing_owner is not None or authorized_owner_id is not None
            ):
                raise ContinuityConflict("run authorized owner is immutable")
            self._reserve_integration(con, existing, self.clock())
            if authorized_owner_id is not None:
                _recover_pending_completions(con, session_id=session_id)
        return run_id

    def issue_handoff(
        self,
        *,
        session_id: str,
        objective: str,
        checkpoint: str,
        authorized_owner_id: str,
        issued_by: str,
        authority_scope: str = "implementation",
    ) -> dict[str, str]:
        """Persist a one-time host/operator handoff for a named device owner.

        Only the HTTP boundary may identify a host-bound issuer.  The raw
        token is returned once to that trusted caller; the ledger retains only
        its digest and the target identity until the target bearer redeems it.
        """
        _text(session_id, "session_id", 191)
        _text(objective, "objective")
        _text(checkpoint, "checkpoint")
        _text(authorized_owner_id, "authorized_owner_id", 191)
        _text(issued_by, "issued_by", 191)
        if authority_scope not in SCOPES:
            raise ValueError("unsupported authority_scope")
        session = HarnessRegistry(self.path).get_session(session_id)
        projection = factory_observer_projection(session)
        if projection is None:
            raise ValueError("an existing Factory observer session is required")
        run_id = projection["run_id"]
        handoff_token = secrets.token_urlsafe(32)
        token_sha256 = _handoff_token_sha256(handoff_token)
        with self._transaction() as (con, _):
            _lock_observer_session(con, session_id)
            con.execute(
                """INSERT INTO factory_observer_runs
                (run_id, session_id, expected_revision, objective, checkpoint,
                 authority_scope, updated_at)
                 VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (run_id) DO NOTHING""",
                [
                    run_id,
                    session_id,
                    projection["expected_revision"],
                    objective,
                    checkpoint,
                    authority_scope,
                    self.clock(),
                ],
            )
            lock = " FOR UPDATE" if is_postgres_connection(con) else ""
            existing = _row(
                con,
                "SELECT * FROM factory_observer_runs WHERE run_id = ?" + lock,
                [run_id],
            )
            for name, value in {
                "session_id": session_id,
                "objective": objective,
                "authority_scope": authority_scope,
                "expected_revision": projection["expected_revision"],
            }.items():
                if existing[name] != value:
                    raise ContinuityConflict(f"run {name} is immutable")
            if existing.get("authorized_owner_id"):
                raise ContinuityConflict("run authorized owner is immutable")
            previous_target = existing.get("handoff_owner_id")
            if previous_target not in {None, authorized_owner_id}:
                raise ContinuityConflict("run handoff owner is immutable")
            con.execute(
                """UPDATE factory_observer_runs
                SET handoff_owner_id = ?, handoff_token_sha256 = ?,
                    handoff_issued_by = ?, handoff_issued_at = ?, updated_at = ?
                WHERE run_id = ?""",
                [
                    authorized_owner_id,
                    token_sha256,
                    issued_by,
                    self.clock(),
                    self.clock(),
                    run_id,
                ],
            )
        return {"run_id": run_id, "handoff_token": handoff_token}

    def lease(
        self,
        run_id: str,
        *,
        owner_id: str,
        lease_seconds: int = 60,
        owner_epoch: int | None = None,
        github_receipt_wake_id: str | None = None,
    ) -> dict:
        _text(owner_id, "owner_id", 191)
        _integer(lease_seconds, "lease_seconds", 0, MAX_LEASE_SECONDS)
        if github_receipt_wake_id is not None:
            _text(github_receipt_wake_id, "github_receipt_wake_id", 64)
        with self._transaction(run_id) as (con, run):
            now = self.clock()
            self._authorized_owner(run, owner_id)
            if lease_seconds == 0:
                # Release is deliberately not a new claim. A caller must
                # still hold the exact live lease it is releasing, so a stale
                # owner cannot clear a successor's fence.
                self._fence(run, owner_id, owner_epoch, now)
                con.execute(
                    """UPDATE factory_observer_runs SET lease_until = NULL,
                    updated_at = ? WHERE run_id = ? AND owner_id = ?
                    AND owner_epoch = ? AND lease_until > ?""",
                    [now, run_id, owner_id, owner_epoch, now],
                )
                return {
                    "owner_id": owner_id,
                    "owner_epoch": run["owner_epoch"],
                    "lease_until": None,
                }
            # A delayed renewal is a compare-and-swap even after expiry. It
            # must not silently reacquire after a newer owner epoch expired.
            if owner_epoch is not None and (
                type(owner_epoch) is not int or owner_epoch != run["owner_epoch"]
            ):
                raise ContinuityConflict("owner epoch changed; read recovery status")
            live = run["lease_until"] is not None and run["lease_until"] > now
            if live:
                self._fence(run, owner_id, owner_epoch, now)
                epoch = run["owner_epoch"]
            else:
                epoch = run["owner_epoch"] + 1
            until = now + timedelta(seconds=lease_seconds)
            con.execute(
                """UPDATE factory_observer_runs SET owner_id = ?,
                owner_epoch = ?, lease_until = ?, updated_at = ? WHERE run_id = ?""",
                [owner_id, epoch, until, now, run_id],
            )
            self._fence_integration(
                con,
                run,
                owner_id,
                epoch,
                github_receipt_wake_id=github_receipt_wake_id,
            )
        return {
            "owner_id": owner_id,
            "owner_epoch": epoch,
            "lease_until": until.isoformat(),
        }

    def record_owner_telemetry(
        self,
        run_id: str,
        *,
        owner_id: str,
        session_activity_at: str | None = None,
        last_error: str | None = None,
    ) -> None:
        """Durably retain bounded owner telemetry without creating a wake.

        A deployed control plane already has the inbox table, while adding a
        run column would require a PostgreSQL migration. The record is kept
        acknowledged and excluded from operational inbox counts, so it cannot
        become a delivery or affect recovery decisions.
        """
        _text(owner_id, "owner_id", 191)
        activity = _telemetry_timestamp(session_activity_at)
        error = _telemetry_error(last_error)
        if activity is None and error is None:
            raise ValueError(
                "owner telemetry requires session_activity_at or last_error"
            )
        payload = canonical_payload(
            {
                "owner_id": owner_id,
                "session_activity_at": activity,
                "last_error": error,
            }
        )
        with self._transaction(run_id) as (con, run):
            self._authorized_owner(run, owner_id)
            event_id = _report_event_id(run_id, OWNER_TELEMETRY_SOURCE, owner_id)
            now = self.clock()
            existing = _row(
                con,
                "SELECT event_id FROM factory_observer_inbox WHERE event_id = ?",
                [event_id],
            )
            if existing is None:
                con.execute(
                    """INSERT INTO factory_observer_inbox
                    (event_id, run_id, source, subject, sequence, payload_json,
                     state, acknowledged_at, received_at)
                    VALUES (?, ?, ?, ?, 0, ?, 'acknowledged', ?, ?)""",
                    [
                        event_id,
                        run_id,
                        OWNER_TELEMETRY_SOURCE,
                        owner_id,
                        payload,
                        now,
                        now,
                    ],
                )
            else:
                con.execute(
                    """UPDATE factory_observer_inbox SET payload_json = ?,
                    acknowledged_at = ?, received_at = ? WHERE event_id = ?""",
                    [payload, now, now, event_id],
                )

    def fence_owner(
        self,
        run_id: str,
        *,
        owner_id: str,
        expected_epoch: int | None = None,
        recovery_wake_id: str | None = None,
        recovery_executor_id: str | None = None,
        routed_recovery: bool = False,
    ) -> int | None:
        """Invalidate a lost native-owner session before its replacement runs.

        This is a hub-only recovery primitive. The owner identity remains the
        same, but every lease token held by the replaced harness session is
        stale before the runner launches its successor.
        """
        if (recovery_wake_id is None) != (recovery_executor_id is None):
            raise ValueError("recovery fence requires wake and executor identity")
        if routed_recovery and recovery_wake_id is None:
            raise ValueError("routed recovery fence requires wake identity")
        recovery_table = (
            "continuity_owner_routed_recoveries"
            if routed_recovery
            else "continuity_owner_recoveries"
        )
        now = self.clock()
        with self._transaction(run_id) as (con, run):
            self._authorized_owner(run, owner_id)
            if expected_epoch is not None and run["owner_epoch"] != expected_epoch:
                return None
            epoch = run["owner_epoch"] + 1
            clauses = ["run_id = ?", "owner_id = ?", "owner_epoch = ?"]
            params: list[object] = [
                epoch,
                now,
                now,
                run_id,
                owner_id,
                run["owner_epoch"],
            ]
            if recovery_wake_id is not None:
                clauses.append(f"""EXISTS (SELECT 1 FROM {recovery_table} r
                        WHERE r.wake_id = ? AND r.state = 'fencing'
                          AND r.executor_id = ? AND r.executor_until > ?)""")
                params.extend([recovery_wake_id, recovery_executor_id, now])
            changed = con.execute(
                """UPDATE factory_observer_runs SET owner_epoch = ?, lease_until = ?,
                updated_at = ? WHERE """
                + " AND ".join(clauses)
                + " RETURNING owner_epoch",
                params,
            ).fetchone()
            if changed is None:
                return None
            if recovery_wake_id is not None:
                marked = con.execute(
                    f"""UPDATE {recovery_table} SET fenced_at = ?
                    WHERE wake_id = ? AND state = 'fencing' AND executor_id = ?
                      AND executor_until > ? RETURNING wake_id""",
                    [now, recovery_wake_id, recovery_executor_id, now],
                ).fetchone()
                if marked is None:
                    raise RuntimeError("recovery executor changed during owner fence")
            self._fence_integration(con, run, owner_id, epoch)
        return epoch

    @staticmethod
    def _authorized_owner(run, owner_id):
        authorized = run.get("authorized_owner_id")
        if not authorized:
            raise ContinuityConflict("authorized owner handoff is required")
        if authorized != owner_id:
            raise ContinuityConflict("owner is not authorized for this run")

    @staticmethod
    def _fence(run, owner_id, owner_epoch, now):
        if (
            not run["owner_id"]
            or run["owner_id"] != owner_id
            or type(owner_epoch) is not int
            or run["owner_epoch"] != owner_epoch
            or run["lease_until"] is None
            or run["lease_until"] <= now
        ):
            raise ContinuityConflict("current owner lease and epoch are required")

    def report(
        self,
        run_id: str,
        *,
        source: str,
        source_event_id: str,
        subject: str,
        sequence: int,
        kind: str,
        summary: str,
    ) -> str:
        """Accept only bounded report facts; retries must retain source identity."""
        with self._transaction(run_id) as (con, _):
            return _record_report(
                con,
                run_id=run_id,
                source=source,
                source_event_id=source_event_id,
                subject=subject,
                sequence=sequence,
                kind=kind,
                summary=summary,
                received_at=self.clock(),
            )

    def consume(
        self,
        run_id: str,
        *,
        owner_id: str,
        owner_epoch: int,
        github_receipt_wake_id: str | None = None,
    ) -> dict | None:
        """Commit one action intent before delivery; never perform that action.

        The same outstanding action is redelivered with bounded backoff. A new
        lease recovers it without resetting attempts or changing its identity.
        """
        with self._transaction(run_id) as (con, run):
            now = self.clock()
            self._authorized_owner(run, owner_id)
            self._fence(run, owner_id, owner_epoch, now)
            if github_receipt_wake_id is not None:
                _text(github_receipt_wake_id, "github_receipt_wake_id", 64)
            self._fence_integration(
                con,
                run,
                owner_id,
                owner_epoch,
                github_receipt_wake_id=github_receipt_wake_id,
            )
            action = (
                json.loads(run["next_action_json"]) if run["next_action_json"] else None
            )
            if (
                github_receipt_wake_id is not None
                and isinstance(action, dict)
                and action.get("event_id") != github_receipt_wake_id
            ):
                raise ContinuityConflict("github receipt fence does not match delivery")
            if action:
                event = _row(
                    con,
                    "SELECT * FROM factory_observer_inbox WHERE event_id = ?",
                    [action["event_id"]],
                )
                # The durable action on the run is the canonical delivery
                # identity.  A native owner can additionally retain one safe
                # first-failure category on the inbox row.  Carry that
                # diagnostic through retries and exhaustion without allowing
                # it to alter the action ID or delivery semantics.
                try:
                    delivered_action = json.loads(event["action_json"] or "null")
                except (TypeError, ValueError, json.JSONDecodeError):
                    delivered_action = None
                if (
                    isinstance(delivered_action, dict)
                    and isinstance(delivered_action.get("delivery_diagnostic"), dict)
                    and "delivery_diagnostic" not in action
                ):
                    action["delivery_diagnostic"] = delivered_action[
                        "delivery_diagnostic"
                    ]
                if event["state"] == "exhausted" or event["next_delivery_at"] > now:
                    return None
                # A later terminal report for this exact worker supersedes a
                # stalled start observation. Preserve the original delivery as
                # a durable non-acknowledged record, then allow the terminal,
                # effect-bound result to progress.
                if action.get("type") == "observe_worker_start":
                    successor = None
                    rows = con.execute(
                        """SELECT event_id, sequence, payload_json FROM factory_observer_inbox
                        WHERE run_id = ? AND state = 'pending' AND source = ? AND subject = ?
                          AND sequence > ? ORDER BY sequence, received_at, event_id""",
                        [run_id, event["source"], event["subject"], event["sequence"]],
                    ).fetchall()
                    for successor_id, _, successor_payload in rows:
                        try:
                            successor_report = json.loads(successor_payload)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            continue
                        if successor_report.get("kind") in {
                            "worker_done",
                            "worker_brief_completed",
                            "worker_blocked",
                            "worker_needs_approval",
                        }:
                            successor = successor_id
                            break
                    if successor is not None:
                        action["escalation"] = {
                            "state": "superseded_by_terminal",
                            "wake_id": event["event_id"],
                            "successor_wake_id": successor,
                        }
                        con.execute(
                            """UPDATE factory_observer_inbox SET state = 'exhausted',
                            action_json = ? WHERE event_id = ? AND state = 'delivered'""",
                            [canonical_payload(action), event["event_id"]],
                        )
                        con.execute(
                            """UPDATE factory_observer_runs SET next_action_json = NULL,
                            updated_at = ? WHERE run_id = ?""",
                            [now, run_id],
                        )
                        action = None
                if action is not None and event["attempts"] >= MAX_DELIVERIES:
                    # A native ``worker_started`` delivery is a durable
                    # observation, never the worker's final effect.  A
                    # transient owner/lease outage must not fabricate a human
                    # block or discard that exact source event after three
                    # attempts.  Keep its immutable wake/action identity and
                    # surface a durable stalled-delivery record instead.
                    if action.get("type") in {
                        "observe_worker_start",
                        "acknowledge_github_acceptance",
                    }:
                        prior_escalation = action.get("escalation")
                        if not (
                            isinstance(prior_escalation, dict)
                            and prior_escalation.get("state") == "delivery_stalled"
                            and prior_escalation.get("wake_id") == event["event_id"]
                        ):
                            # Persist one stable health signal for this wake.
                            # Later retries update delivery state, never create
                            # another alert identity or another owner action.
                            action["escalation"] = {
                                "state": "delivery_stalled",
                                "wake_id": event["event_id"],
                                "attempts": event["attempts"],
                            }
                        con.execute(
                            """UPDATE factory_observer_runs SET next_action_json = ?,
                            updated_at = ? WHERE run_id = ?""",
                            [canonical_payload(action), now, run_id],
                        )
                    else:
                        action["escalation"] = {
                            "state": "blocked:human",
                            "wake_id": event["event_id"],
                        }
                        con.execute(
                            "UPDATE factory_observer_inbox SET state = 'exhausted', action_json = ? WHERE event_id = ?",
                            [canonical_payload(action), event["event_id"]],
                        )
                        con.execute(
                            """UPDATE factory_observer_runs SET next_action_json = NULL,
                            worker_state = 'blocked:human', updated_at = ? WHERE run_id = ?""",
                            [now, run_id],
                        )
                        return None
            if action is None:
                event = _row(
                    con,
                    """SELECT * FROM factory_observer_inbox
                    WHERE run_id = ? AND state = 'pending'
                    ORDER BY received_at, event_id LIMIT 1""",
                    [run_id],
                )
                if event is None:
                    return None
                report = json.loads(event["payload_json"])
                latest = con.execute(
                    """SELECT max(sequence) FROM factory_observer_inbox
                    WHERE run_id = ? AND source = ? AND subject = ? AND state <> 'pending'""",
                    [run_id, event["source"], event["subject"]],
                ).fetchone()[0]
                late = latest is not None and event["sequence"] <= latest
                scope = run["authority_scope"]
                action = {
                    "action_id": "observer-action-" + event["event_id"],
                    "event_id": event["event_id"],
                    "type": (
                        "review_late_report" if late else ACTION_TYPES[report["kind"]]
                    ),
                    "authority_scope": scope,
                    "authorized": scope != "deployment",
                }
                if scope == "deployment":
                    action["type"] = "request_explicit_approval"
                # A worker-start observation is not settlement of the
                # candidate's final effect.  It may use ordinary owner
                # evidence, while the terminal worker result remains bound to
                # the signed candidate artifact below.
                if (
                    run.get("expected_effect_artifact") is not None
                    and action["type"] != "observe_worker_start"
                ):
                    action["expected_effect_artifact"] = run["expected_effect_artifact"]
                    if run.get("m2_ack_pending") is True:
                        action["m2_ack_pending"] = True
                if not late and report["kind"].startswith("worker_"):
                    con.execute(
                        "UPDATE factory_observer_runs SET worker_state = ? WHERE run_id = ?",
                        [report["kind"].removeprefix("worker_"), run_id],
                    )
                con.execute(
                    "UPDATE factory_observer_runs SET next_action_json = ?, updated_at = ? WHERE run_id = ?",
                    [canonical_payload(action), now, run_id],
                )
            if (
                github_receipt_wake_id is not None
                and action["event_id"] != github_receipt_wake_id
            ):
                raise ContinuityConflict("github receipt fence does not match delivery")
            attempts = event["attempts"] + 1
            con.execute(
                """UPDATE factory_observer_inbox SET state = 'delivered',
                action_json = ?, attempts = ?, next_delivery_at = ? WHERE event_id = ?""",
                [
                    canonical_payload(action),
                    attempts,
                    now
                    + timedelta(
                        seconds=(
                            _observation_retry_delay(event["event_id"], attempts)
                            if action.get("type") == "observe_worker_start"
                            else 5 * 2 ** (attempts - 1)
                        )
                    ),
                    event["event_id"],
                ],
            )
            receipt = _row(
                con,
                """SELECT wake_id, action_fingerprint, state, artifact
                FROM continuity_owner_action_intents
                WHERE wake_id = ? AND action_fingerprint = ?""",
                [action["event_id"], action["action_id"]],
            )
            if receipt is not None:
                action["action_intent"] = _intent_wire(receipt)
        return action

    def action_intent(
        self,
        run_id: str,
        *,
        owner_id: str,
        owner_epoch: int,
        wake_id: str,
        action_fingerprint: str,
        artifact: str | None = None,
        github_receipt_wake_id: str | None = None,
    ) -> dict:
        """Write or reconcile one fenced external-action intent receipt."""
        _text(wake_id, "wake_id", 64)
        _text(action_fingerprint, "action_fingerprint", 191)
        if github_receipt_wake_id is not None:
            _text(github_receipt_wake_id, "github_receipt_wake_id", 64)
            if github_receipt_wake_id != wake_id:
                raise ContinuityConflict("github receipt fence does not match delivery")
        if artifact is not None:
            _text(artifact, "artifact", 2000)
        with self._transaction(run_id) as (con, run):
            now = self.clock()
            self._authorized_owner(run, owner_id)
            self._fence(run, owner_id, owner_epoch, now)
            self._fence_integration(
                con,
                run,
                owner_id,
                owner_epoch,
                github_receipt_wake_id=github_receipt_wake_id,
            )
            event = _row(
                con,
                """SELECT state, action_json FROM factory_observer_inbox
                WHERE run_id = ? AND event_id = ?""",
                [run_id, wake_id],
            )
            if event is None:
                raise KeyError(wake_id)
            action = json.loads(event["action_json"] or "null")
            if (
                event["state"] != "delivered"
                or not isinstance(action, dict)
                or action.get("action_id") != action_fingerprint
            ):
                raise ContinuityConflict(
                    "action intent must match the consumed delivery"
                )
            expected_effect_artifact = action.get("expected_effect_artifact")
            if (
                expected_effect_artifact is not None
                and artifact != expected_effect_artifact
            ):
                raise ContinuityConflict(
                    "action intent artifact must match the expected effect"
                )
            existing = _row(
                con,
                """SELECT wake_id, action_fingerprint, state, artifact
                FROM continuity_owner_action_intents
                WHERE wake_id = ? AND action_fingerprint = ?""",
                [wake_id, action_fingerprint],
            )
            if existing is None:
                con.execute(
                    """INSERT INTO continuity_owner_action_intents
                    (wake_id, action_fingerprint, run_id, owner_id, owner_epoch,
                     state, artifact, created_at)
                    VALUES (?, ?, ?, ?, ?, 'intent', ?, ?)""",
                    [
                        wake_id,
                        action_fingerprint,
                        run_id,
                        owner_id,
                        owner_epoch,
                        artifact,
                        now,
                    ],
                )
                existing = {
                    "wake_id": wake_id,
                    "action_fingerprint": action_fingerprint,
                    "state": "intent",
                    "artifact": artifact,
                }
            elif artifact is not None and existing["artifact"] not in {None, artifact}:
                raise ContinuityConflict("action intent artifact is immutable")
            if artifact is not None and existing["state"] == "intent":
                con.execute(
                    """UPDATE continuity_owner_action_intents
                    SET state = 'complete', artifact = ?, completed_at = ?
                    WHERE wake_id = ? AND action_fingerprint = ?""",
                    [artifact, now, wake_id, action_fingerprint],
                )
                existing.update(state="complete", artifact=artifact)
        return _intent_wire(existing)

    def acknowledge(
        self,
        run_id: str,
        *,
        owner_id: str,
        owner_epoch: int,
        event_id: str,
        checkpoint: str,
        github_receipt_wake_id: str | None = None,
    ) -> None:
        """Atomically ack an owner continuation and persist its new checkpoint."""
        _text(event_id, "event_id", 64)
        _text(checkpoint, "checkpoint")
        if github_receipt_wake_id is not None:
            _text(github_receipt_wake_id, "github_receipt_wake_id", 64)
            if github_receipt_wake_id != event_id:
                raise ContinuityConflict("github receipt fence does not match delivery")
        with self._transaction(run_id) as (con, run):
            now = self.clock()
            self._authorized_owner(run, owner_id)
            self._fence(run, owner_id, owner_epoch, now)
            event = _row(
                con,
                "SELECT * FROM factory_observer_inbox WHERE run_id = ? AND event_id = ?",
                [run_id, event_id],
            )
            if event is None:
                raise KeyError(event_id)
            if event["state"] == "acknowledged":
                return  # A replay must never clobber a newer checkpoint/action.
            self._fence_integration(
                con,
                run,
                owner_id,
                owner_epoch,
                github_receipt_wake_id=github_receipt_wake_id,
            )
            if not event["action_json"]:
                raise ContinuityConflict("consume the report before acknowledging")
            action = json.loads(event["action_json"])
            if not action["authorized"]:
                raise ContinuityConflict(
                    "explicit deployment approval is required outside this bridge"
                )
            receipt = None
            if owner_id.startswith("drover:owner/"):
                receipt = _row(
                    con,
                    """SELECT owner_epoch FROM continuity_owner_action_intents
                    WHERE wake_id = ? AND action_fingerprint = ? AND run_id = ?
                    AND owner_id = ? AND state = 'complete'""",
                    [event_id, action["action_id"], run_id, owner_id],
                )
                if receipt is None:
                    raise ContinuityConflict(
                        "completed action intent receipt is required"
                    )
            if action.get("m2_ack_pending") is True:
                if receipt is None or owner_epoch <= int(receipt["owner_epoch"]):
                    raise ContinuityConflict(
                        "M2 receipt recovery requires successor epoch"
                    )
            con.execute(
                "UPDATE factory_observer_inbox SET state = 'acknowledged', acknowledged_at = ? WHERE event_id = ?",
                [now, event_id],
            )
            con.execute(
                """UPDATE factory_observer_runs SET checkpoint = ?,
                next_action_json = NULL, updated_at = ? WHERE run_id = ?""",
                [checkpoint, now, run_id],
            )
            if run["delivery_role"] == "integration_serialized":
                try:
                    report = json.loads(event["payload_json"])
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise ContinuityConflict(
                        "terminal integration release requires a valid report"
                    ) from exc
                if not isinstance(report, dict):
                    raise ContinuityConflict(
                        "terminal integration release requires a valid report"
                    )
                if report.get("kind") in TERMINAL_WORKER_REPORT_KINDS:
                    self._release_integration(con, run, owner_id, owner_epoch, now)

    def pending_deployment_gate_runs(
        self, owner_id: str, *, limit: int = 20
    ) -> list[str]:
        """Return signed deployment runs that need one non-executor gate delivery.

        Deployment authority is deliberately excluded from :meth:`owner_runs`:
        a native owner must never turn an unanswered human approval into a
        provider turn.  The runner can still lease and consume one durable
        ``request_explicit_approval`` action so status exposes the gate.  Once
        that action is stored, ``next_action_json`` prevents a second source
        event from being consumed until an authorized human decision exists.
        """
        _text(owner_id, "owner_id", 191)
        _integer(limit, "limit", 1, 50)
        with self._transaction() as (con, _):
            rows = con.execute(
                """SELECT r.run_id FROM factory_observer_runs r
                WHERE r.authorized_owner_id = ? AND r.authority_scope = 'deployment'
                  AND r.next_action_json IS NULL
                  AND EXISTS (
                    SELECT 1 FROM factory_observer_inbox i
                    WHERE i.run_id = r.run_id AND i.state = 'pending'
                  )
                ORDER BY r.updated_at, r.run_id LIMIT ?""",
                [owner_id, limit],
            ).fetchall()
        return [row[0] for row in rows]

    def owner_runs(
        self,
        owner_id: str,
        *,
        authority_scope: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[str]:
        """Run ids with undelivered or unacknowledged work for one authorized owner."""
        _text(owner_id, "owner_id", 191)
        _integer(limit, "limit", 1, 50)
        _integer(offset, "offset", 0, 10_000)
        if authority_scope is not None and authority_scope not in SCOPES:
            raise ValueError("unknown authority_scope")
        with self._transaction() as (con, _):
            scope_filter = "AND r.authority_scope = ?" if authority_scope else ""
            args = [owner_id, *filter(None, [authority_scope]), limit, offset]
            rows = con.execute(
                f"""SELECT r.run_id FROM factory_observer_runs r
                WHERE r.authorized_owner_id = ? AND r.authority_scope <> 'deployment'
                {scope_filter}
                AND (r.next_action_json IS NOT NULL OR EXISTS (
                    SELECT 1 FROM factory_observer_inbox i WHERE i.run_id = r.run_id
                    AND i.state IN ('pending', 'delivered')))
                ORDER BY r.updated_at, r.run_id LIMIT ? OFFSET ?""",
                args,
            ).fetchall()
        return [row[0] for row in rows]

    def status(self, run_id: str, *, limit: int = 20) -> dict:
        """Bounded recovery projection; polling neither delivers nor acknowledges."""
        _integer(limit, "limit", 1, 50)
        with self._transaction(run_id) as (con, run):
            now = self.clock()
            live = run["lease_until"] is not None and run["lease_until"] > now
            counts = dict(
                con.execute(
                    """SELECT state, count(*) FROM factory_observer_inbox
                    WHERE run_id = ? AND source <> ? GROUP BY state""",
                    [run_id, OWNER_TELEMETRY_SOURCE],
                ).fetchall()
            )
            telemetry_row = _row(
                con,
                """SELECT payload_json FROM factory_observer_inbox
                WHERE run_id = ? AND source = ? AND subject = ?""",
                [run_id, OWNER_TELEMETRY_SOURCE, run.get("authorized_owner_id")],
            )
            owner_telemetry = (
                json.loads(telemetry_row["payload_json"])
                if telemetry_row is not None
                else None
            )
            # Counts drive health and recovery decisions, so they must not
            # depend on the bounded event page returned to this caller. A
            # superseded start remains auditable in ``events`` but is not an
            # exhausted final action and must not make a later terminal wake
            # appear lost.
            superseded = 0
            for (action_payload,) in con.execute(
                """SELECT action_json FROM factory_observer_inbox
                WHERE run_id = ? AND state = 'exhausted'""",
                [run_id],
            ).fetchall():
                try:
                    escalation = json.loads(action_payload or "null").get("escalation")
                except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
                    escalation = None
                if (
                    isinstance(escalation, dict)
                    and escalation.get("state") == "superseded_by_terminal"
                    and isinstance(escalation.get("successor_wake_id"), str)
                ):
                    superseded += 1
            if superseded:
                counts["exhausted"] = max(0, counts.get("exhausted", 0) - superseded)
                if not counts["exhausted"]:
                    counts.pop("exhausted")
            visible_total = con.execute(
                "SELECT count(*) FROM factory_observer_inbox WHERE run_id = ? AND state <> 'acknowledged'",
                [run_id],
            ).fetchone()[0]
            result = con.execute(
                """SELECT event_id, state, attempts, next_delivery_at,
                payload_json, action_json FROM factory_observer_inbox
                WHERE run_id = ? AND state <> 'acknowledged'
                ORDER BY received_at, event_id LIMIT ?""",
                [run_id, limit],
            )
            events = []
            for eid, state, attempts, due, payload, action_payload in result.fetchall():
                try:
                    event_action = json.loads(action_payload or "null")
                except (TypeError, ValueError, json.JSONDecodeError):
                    event_action = None
                escalation = (
                    event_action.get("escalation")
                    if isinstance(event_action, dict)
                    else None
                )
                diagnostic = (
                    event_action.get("delivery_diagnostic")
                    if isinstance(event_action, dict)
                    else None
                )
                successor = (
                    escalation.get("successor_wake_id")
                    if isinstance(escalation, dict)
                    and escalation.get("state") == "superseded_by_terminal"
                    else None
                )
                events.append(
                    {
                        "event_id": eid,
                        "state": state,
                        "attempts": attempts,
                        "next_delivery_at": due.isoformat() if due else None,
                        "report": json.loads(payload),
                        **(
                            {"superseded_by_terminal": successor}
                            if successor is not None
                            else {}
                        ),
                        **(
                            {"delivery_diagnostic": diagnostic}
                            if isinstance(diagnostic, dict)
                            else {}
                        ),
                    }
                )
            # Acknowledged deliveries are deliberately omitted from ``events``
            # so a recovery page cannot mistake historical success for work
            # still needing delivery.  Aggregate counts alone cannot identify
            # which wake was acknowledged, though, nor prove that the native
            # action receipt for that wake reached ``complete``.  Keep a
            # bounded, read-only correlation page for operators investigating a
            # later exhausted wake.  It never participates in delivery,
            # acknowledgement, or recovery decisions.
            acknowledged_events = []
            acknowledged_rows = con.execute(
                """SELECT event_id, attempts, acknowledged_at, payload_json, action_json
                FROM factory_observer_inbox
                WHERE run_id = ? AND state = 'acknowledged' AND source <> ?
                ORDER BY acknowledged_at DESC, event_id DESC LIMIT ?""",
                [run_id, OWNER_TELEMETRY_SOURCE, limit],
            ).fetchall()
            has_claim_epoch = con.execute(
                """SELECT count(*) FROM information_schema.columns
                WHERE table_name = 'continuity_owner_turn_claims'
                AND column_name = 'owner_epoch'"""
            ).fetchone()[0]
            claim_epoch = "owner_epoch" if has_claim_epoch else "NULL"
            for (
                eid,
                attempts,
                acknowledged_at,
                payload,
                action_payload,
            ) in acknowledged_rows:
                try:
                    event_action = json.loads(action_payload or "null")
                except (TypeError, ValueError, json.JSONDecodeError):
                    event_action = None
                entry = {
                    "event_id": eid,
                    "attempts": attempts,
                    "acknowledged_at": (
                        acknowledged_at.isoformat() if acknowledged_at else None
                    ),
                    "report": json.loads(payload),
                    "action": (
                        {
                            "type": event_action.get("type"),
                            "action_id": event_action.get("action_id"),
                        }
                        if isinstance(event_action, dict)
                        else None
                    ),
                    "action_intent": None,
                    "owner_claim": None,
                }
                action_id = (
                    event_action.get("action_id")
                    if isinstance(event_action, dict)
                    else None
                )
                if isinstance(action_id, str):
                    receipt = _row(
                        con,
                        """SELECT wake_id, action_fingerprint, state, artifact, owner_epoch
                        FROM continuity_owner_action_intents
                        WHERE wake_id = ? AND action_fingerprint = ?""",
                        [eid, action_id],
                    )
                    if receipt is not None:
                        entry["action_intent"] = {
                            **_intent_wire(receipt),
                            "owner_epoch": receipt["owner_epoch"],
                            "effect_recorded": receipt["state"] == "complete",
                        }
                claim = _row(
                    con,
                    f"""SELECT wake_id, client_turn_id, state, {claim_epoch} AS owner_epoch,
                    created_at, updated_at FROM continuity_owner_turn_claims
                    WHERE wake_id = ?""",
                    [eid],
                )
                if claim is not None:
                    entry["owner_claim"] = {
                        "wake_id": claim["wake_id"],
                        "client_turn_id": claim["client_turn_id"],
                        "state": claim["state"],
                        "owner_epoch": claim["owner_epoch"],
                        "created_at": claim["created_at"].isoformat(),
                        "updated_at": claim["updated_at"].isoformat(),
                    }
                acknowledged_events.append(entry)
            action = (
                json.loads(run["next_action_json"]) if run["next_action_json"] else None
            )
            if action:
                receipt = _row(
                    con,
                    """SELECT wake_id, action_fingerprint, state, artifact
                    FROM continuity_owner_action_intents
                    WHERE wake_id = ? AND action_fingerprint = ?""",
                    [action["event_id"], action["action_id"]],
                )
                if receipt is not None:
                    action["action_intent"] = _intent_wire(receipt)
            blocked = run["authority_scope"] == "deployment"
            integration_serialization = None
            if run.get("delivery_role") == "integration_serialized":
                reservation = _row(
                    con,
                    """SELECT owner_id, run_id, generation, owner_epoch, state
                    FROM continuity_integration_reservations
                    WHERE repository = ? AND serialization_key = ?""",
                    [run["serialization_repository"], run["serialization_key"]],
                )
                if reservation is None:
                    raise ContinuityConflict("integration reservation is missing")
                integration_serialization = {
                    "repository": run["serialization_repository"],
                    "key": run["serialization_key"],
                    "generation": reservation["generation"],
                    "owner_epoch": reservation["owner_epoch"],
                    "state": reservation["state"],
                    "held_by_run": reservation["run_id"] == run_id,
                }
            receipt_counts = dict(
                con.execute(
                    "SELECT state, count(*) FROM factory_observer_completion_receipts "
                    "WHERE run_id = ? GROUP BY state",
                    [run_id],
                ).fetchall()
            )
            receipt_errors = [
                {"harness_event_id": event_id, "state": state, "reason": reason}
                for event_id, state, reason in con.execute(
                    """SELECT harness_event_id, state, reason
                    FROM factory_observer_completion_receipts
                    WHERE run_id = ? AND state <> 'projected'
                    ORDER BY recorded_at, harness_event_id LIMIT ?""",
                    [run_id, limit],
                ).fetchall()
            ]
            if receipt_counts.get("rejected"):
                handoff_state = "failed"
            elif not run.get("authorized_owner_id"):
                handoff_state = "authorization_required"
            elif action:
                handoff_state = "acknowledgement_required"
            elif counts.get("pending") or counts.get("delivered"):
                handoff_state = "owner_lease_required"
            elif counts.get("exhausted"):
                # An acknowledgement for an earlier wake cannot settle a
                # different exhausted delivery.  Keep this distinct from a
                # successful handoff so an owner never treats aggregate
                # counts as proof that its exact wake was acknowledged.
                handoff_state = "delivery_exhausted"
            elif counts.get("acknowledged"):
                handoff_state = "acknowledged"
            else:
                handoff_state = "awaiting_completion"
            recovery = (
                "manual_attention"
                if counts.get("exhausted")
                else (
                    ("claim_owner" if not run["owner_id"] else "reclaim_expired_owner")
                    if not live
                    else ("approval_required" if blocked else "continue_owner")
                )
            )
            return {
                "version": 1,
                "run_id": run_id,
                "session_id": run["session_id"],
                "expected_revision": run["expected_revision"],
                "authority": "taskflow",
                "objective": run["objective"],
                "checkpoint": run["checkpoint"],
                "authority_scope": run["authority_scope"],
                "scope_limit": SCOPES[run["authority_scope"]],
                "delivery_role": run.get("delivery_role", "standard"),
                "expected_effect_artifact": run.get("expected_effect_artifact"),
                # A migration-44 legacy row has no immutable signed mode.
                # Do not collapse that unknown into marker-only authority.
                "committed_provenance": (
                    run.get("committed_provenance")
                    if isinstance(run.get("committed_provenance"), bool)
                    else None
                ),
                "m2_ack_pending": (
                    run.get("m2_ack_pending")
                    if isinstance(run.get("m2_ack_pending"), bool)
                    else None
                ),
                "integration_serialization": integration_serialization,
                "owner_handoff": {
                    "authorized_owner_id": run.get("authorized_owner_id"),
                    "state": handoff_state,
                },
                "owner": {
                    "id": run["owner_id"],
                    "epoch": run["owner_epoch"],
                    "lease_until": (
                        run["lease_until"].isoformat() if run["lease_until"] else None
                    ),
                    "live": live,
                },
                "owner_telemetry": owner_telemetry,
                "worker_state": run["worker_state"],
                "terminal_release": False,
                "next_action": action,
                "recovery": recovery,
                "owner_wake": bool(
                    live
                    and not blocked
                    and not counts.get("exhausted")
                    and (action or counts.get("pending"))
                ),
                "inbox_counts": counts,
                "completion_receipts": {
                    "counts": receipt_counts,
                    "errors": receipt_errors,
                },
                "events": events,
                "acknowledged_events": acknowledged_events,
                # ``inbox_counts`` intentionally coalesces superseded start
                # observations; pagination still exposes each durable event.
                "has_more": visible_total > len(events),
            }
