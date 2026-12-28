"""Registry helpers for Drover harness hosts and sessions."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import duckdb

from drover.server.control_outbox import (
    canonical_payload,
    event_archive_join,
    event_ingest_identity,
    event_payload_expression,
    event_payload_join,
    event_payload_reference,
    is_postgres_connection,
    record_event_side_effects,
    resolve_event_payload_reference,
)
from drover.server.db import control_plane_connection, control_plane_path
from drover.server.harness.auth import redact_auth_text
from drover.server.harness.capabilities import validate_capabilities
from drover.server.harness.events import normalize_harness_event
from drover.server.harness.model_catalog import CatalogEnvelope
from drover.server.harness.models import (
    TERMINAL_SESSION_STATUSES,
    EventPayloadStatus,
    HarnessEvent,
    HarnessEventPage,
    HarnessHost,
    HarnessSession,
)
from drover.server.harness.recap_jobs import (
    LiveRecap,
    enqueue_live_recap,
    latest_live_recaps,
    lock_live_recap_sessions,
)
from drover.server.harness.worker_state import project_worker_state


class HostRetiredError(ValueError):
    """A retired identity must be explicitly restored before registration."""


class HostBusyError(ValueError):
    """Retirement requires an explicit override for live sessions."""


_SESSION_PREVIEW_CANDIDATE_LIMIT = 5
_MODEL_CATALOG_CACHE_MAX_BYTES = 512 * 1024
_MODEL_CATALOG_SCOPES_PER_HARNESS = 2
UNKNOWN_SESSION_RETRY_WINDOW_SECONDS = 10 * 60

#: Statuses that mean a session is finished and may therefore be capped out of
#: a listing. Deliberately an allowlist rather than "not running": statuses are
#: written from several places, and a new one appearing must not make a real
#: session silently invisible. Anything unrecognised counts as live.
ARCHIVED_SESSION_STATUSES = TERMINAL_SESSION_STATUSES


def _is_unique_constraint_violation(exc: BaseException) -> bool:
    """Recognize only the backends' specific uniqueness exceptions.

    The client-session idempotency path retries a duplicate-key winner.  It
    must not turn arbitrary PostgreSQL errors into a successful lookup.
    """
    if isinstance(exc, duckdb.ConstraintException):
        return True
    try:
        from psycopg.errors import UniqueViolation
    except ImportError:  # Legacy DuckDB installations do not need psycopg.
        return False
    return isinstance(exc, UniqueViolation)


def _as_utc_datetime(value: Any) -> datetime | None:
    """Normalize an *inbound* timestamp to a UTC-aware datetime.

    The control plane uses UTC-aware datetimes across session activity and event
    projection. Incoming event timestamps (which may be ISO strings, timezone-aware
    datetimes, or timezone-naive datetimes) are normalized to UTC-aware datetimes
    before sorting, comparison, and SQL binding.

    Direction matters, and the two directions disagree. This helper is for values
    arriving from a *caller* (wire payloads, API arguments), where a naive value
    means UTC. Values read back out of a DuckDB TIMESTAMP column are naive
    *process-local* wall time instead -- see the storage note on
    ``_db_timestamp_to_utc`` -- so never route a column value through here.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
                return parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (ValueError, TypeError):
            return None
    return None


def _db_timestamp_to_utc(value: Any) -> datetime | None:
    """Restore UTC timezone from a DuckDB ``TIMESTAMP`` column value.

    DuckDB control-plane timestamps are ``TIMESTAMP`` values. Binding an
    aware datetime converts it to *process-local* wall time and discards the
    offset; binding a naive datetime stores it verbatim. So a naive datetime
    read back out of one of those columns means process-local, not UTC::

        aware 20:00+00:00  ->  stored as 13:00   (in PDT)
        naive 20:00        ->  stored as 20:00

    This helper therefore assumes naive == process-local and attaches the
    process timezone before normalizing to UTC. That is the opposite assumption
    from ``_as_utc_datetime`` above, which handles inbound values where naive
    means UTC. ``drover.server.metrics._wire_datetime`` makes the same
    process-local assumption for the client-facing read path.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.astimezone().astimezone(timezone.utc)
        return value.astimezone(timezone.utc)
    return _as_utc_datetime(value)


def _as_db_timestamp(value: Any) -> datetime | None:
    """Coerce a ``list_events_for_reconciliation`` cursor to a comparable value.

    For the only shape the sole caller ever passes -- ``datetime | None``, taken
    from a previous page's ``created_at`` -- this is deliberately a passthrough.
    The cursor is compared against ``harness_events.created_at``, a naive
    process-local ``TIMESTAMP``, and the value came out of that same column, so
    it is already in the column's own frame. Converting it to UTC here would
    shift the cursor by one UTC offset and silently skip or repeat a page.

    Only the string branch does real work, and note that it is the mirror image
    of ``_as_utc_datetime``'s: this one keeps a naive string naive and keeps an
    aware string aware, rather than forcing UTC. A future caller passing an
    aware value would therefore get an aware datetime bound against a naive
    column -- convert it with ``.astimezone().replace(tzinfo=None)`` first.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
    return None


def _now() -> datetime:
    """Return the process-local clock used by DuckDB control tables.

    Kept as a zero-argument seam for deterministic registry callers.
    """
    return datetime.now()


def _now_for_connection(con: object) -> datetime:
    """Return the timestamp representation required by this control store.

    DuckDB's control tables are ``TIMESTAMP`` columns whose naive values mean
    process-local wall time. PostgreSQL's central control tables are
    ``TIMESTAMPTZ`` and pooled sessions use UTC, so their bindings must remain
    aware UTC values. The clock seam may supply an aware fixture value, so
    normalize both branches at this connection boundary.
    """
    now = _now()
    if is_postgres_connection(con):
        return now.astimezone(timezone.utc)
    return now.astimezone().replace(tzinfo=None) if now.tzinfo is not None else now


#: Awaiting values that mean the agent is blocked on the user, and therefore
#: worth a notification. Anything else (including None) is a clear.
_AWAITING_STATES = ("input", "approval")


def _derive_structured_awaiting(
    *, event_type: str, payload: dict[str, Any], current: str | None
) -> str | None:
    """Apply the structured-session awaiting state machine to one event."""
    if event_type == "approval_prompt":
        return "approval"
    if event_type in {"approval_response", "user_input", "session.exited"}:
        return None
    if event_type == "status" and payload.get("awaiting") == "input":
        return "input"
    return current


def _dispatch_awaiting_push(
    *,
    session_id: str,
    awaiting: str | None,
    harness: str | None,
    cwd: str | None,
    preview: str = "",
    title: str = "",
    status: str = "",
    private: bool = False,
    repo_name: str | None = None,
    host: str = "",
    approval_summary: str = "",
    content_allowed: bool = True,
    badge_count: int | None = None,
    started_at: datetime | None = None,
) -> None:
    """Tell the push layer a session changed awaiting state.

    Imported lazily and wrapped: push is an optional, best-effort add-on, and
    nothing about recording harness activity may fail because APNs is
    misconfigured, unreachable, or not installed.
    """
    try:
        from drover.server.push import AwaitingTransition, dispatch_awaiting_transition

        dispatch_awaiting_transition(
            AwaitingTransition(
                session_id=session_id,
                harness=harness or "",
                cwd=cwd,
                awaiting=awaiting,
                preview=preview,
                title=title,
                status=status,
                private=private,
                repo_name=repo_name,
                host=host,
                approval_summary=approval_summary,
                content_allowed=content_allowed,
                badge_count=badge_count,
                started_at=started_at,
            )
        )
    except Exception:  # noqa: BLE001 - never break activity recording
        pass


def _json_dumps(value: dict[str, Any] | None) -> str:
    return json.dumps(value or {}, sort_keys=True, separators=(",", ":"))


def _looks_like_traceback(value: str) -> bool:
    lowered = value.lower()
    return (
        "traceback (most recent call last)" in lowered
        or lowered.startswith("stack trace")
        or "\n  file " in lowered
    )


def _is_turn_completion_payload(payload: dict[str, Any]) -> bool:
    """Accept both legacy flat payloads and StructuredMessage wire envelopes."""
    if payload.get("turn_complete") is True:
        return True
    inner = payload.get("payload")
    return isinstance(inner, dict) and inner.get("turn_complete") is True


def _completion_turn_id(payload: dict[str, Any]) -> str | None:
    """Return a structured completion's exact submitted-turn correlation.

    A relay can deliver a terminal status before the hub has persisted the
    matching ``user_input`` event.  Only the outer StructuredMessage turn id
    (or its compatibility ``client_turn_id`` spelling) is trustworthy for
    bridging that ordering race; an uncorrelated terminal status remains
    bounded by the ordinary event-order window.
    """
    inner = payload.get("payload")
    for candidate in (payload, inner):
        if not isinstance(candidate, dict):
            continue
        for key in ("turn_id", "client_turn_id"):
            value = candidate.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _project_work_item_lifecycle(
    con: Any,
    *,
    event_id: str,
    session_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    """Keep the hub-owned work item in the same commit as its source event."""
    # Imported lazily so the harness registry remains usable during work-queue
    # bootstrap and on older databases before the additive table exists.
    from drover.server.work_queue.store import apply_hub_lifecycle_event

    apply_hub_lifecycle_event(
        con,
        event_id=event_id,
        session_id=session_id,
        event_type=event_type,
        payload=payload,
    )


def _supports_live_recaps(mode: str | None, harness: str) -> bool:
    return mode == "structured" or (mode is None and harness != "shell")


def _enqueue_recap_if_completion(
    con: duckdb.DuckDBPyConnection,
    *,
    session_id: str,
    event_type: str,
    payload: dict[str, Any] | None,
    seq: int | None,
    store_path: str | Path,
) -> bool:
    """Queue a recap only for a completed turn from a structured session.

    The enqueue joins ``con``'s open transaction, so on the PostgreSQL control
    plane the completion event and its ``recap_session`` ledger job commit
    together (#480). On a DuckDB control plane live recaps are unavailable
    and this is a no-op.
    """
    if (
        event_type != "status"
        or not payload
        or not _is_turn_completion_payload(payload)
        or not isinstance(seq, int)
        or isinstance(seq, bool)
    ):
        return False
    session = con.execute(
        "SELECT mode, harness FROM harness_sessions WHERE session_id = ?",
        [session_id],
    ).fetchone()
    if session is None:
        return False
    mode, harness = session
    if not _supports_live_recaps(mode, harness):
        return False
    return enqueue_live_recap(con, session_id, seq, store_path=store_path)


def _completion_recap_session_ids(
    records: Iterable[dict[str, Any]],
) -> Iterator[str]:
    """Yield sessions whose records can enqueue a live recap.

    This mirrors the cheap, payload-only part of
    :func:`_enqueue_recap_if_completion`. Session mode is intentionally
    deferred to that function, after the globally ordered advisory locks have
    been acquired.
    """
    for record in records:
        sequence = record.get("seq")
        payload = record.get("payload")
        if (
            record.get("event_type") == "status"
            and isinstance(payload, dict)
            and _is_turn_completion_payload(payload)
            and isinstance(sequence, int)
            and not isinstance(sequence, bool)
        ):
            yield str(record["session_id"])


def _lock_completion_recap_sessions(
    con: object,
    records: Iterable[dict[str, Any]],
    *,
    store_path: str | Path,
) -> None:
    """Pre-lock live recap subjects for a bulk delivery in global order."""
    if not is_postgres_connection(con):
        return
    # A session may be created after this event batch begins. Lock all valid
    # completion candidates, not only sessions visible to an early mode
    # lookup, so a newly visible structured session cannot fall back to an
    # input-ordered advisory lock during its eventual enqueue.
    lock_live_recap_sessions(
        con,
        _completion_recap_session_ids(records),
        store_path=store_path,
    )


def _enqueue_latest_stored_completion(
    con: object, session_id: str, *, store_path: str | Path
) -> bool:
    """Recover the newest completion that arrived before session metadata."""
    if is_postgres_connection(con):
        rows = con.execute(
            f"""SELECT {event_payload_expression(con)} AS payload_json, e.seq
                 FROM harness_events e {event_payload_join(con)}
                WHERE e.session_id = ? AND e.event_type = 'status' AND e.seq IS NOT NULL
                ORDER BY e.seq DESC, e.created_at DESC""",
            [session_id],
        ).fetchall()
    else:
        rows = con.execute(
            """SELECT payload_json, seq
                 FROM harness_events
                WHERE session_id = ? AND event_type = 'status' AND seq IS NOT NULL
                ORDER BY seq DESC, created_at DESC""",
            [session_id],
        ).fetchall()
    for payload_json, seq in rows:
        try:
            payload = json.loads(payload_json)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict) or not _is_turn_completion_payload(payload):
            continue
        return _enqueue_recap_if_completion(
            con,
            session_id=session_id,
            event_type="status",
            payload=payload,
            seq=seq,
            store_path=store_path,
        )
    return False


def _rows(
    con: duckdb.DuckDBPyConnection, query: str, params: list[Any]
) -> list[dict[str, Any]]:
    result = con.execute(query, params)
    cols = [desc[0] for desc in result.description]
    return [dict(zip(cols, row)) for row in result.fetchall()]


def _event_select_columns(con: object, alias: str = "e") -> str:
    """Select an event with its PostgreSQL side payload attached last."""
    columns = f"{alias}.*, {event_payload_expression(con, alias)} AS payload_json"
    if is_postgres_connection(con):
        columns += f""",
        CASE
          WHEN p.event_id IS NOT NULL OR {alias}.payload_json IS NOT NULL THEN 'hot'
          WHEN a.event_id IS NOT NULL THEN 'archive'
          ELSE 'unavailable'
        END AS payload_state,
        CASE WHEN a.event_id IS NOT NULL THEN 'archive_resolver_required' END AS payload_reason"""
    return columns


def _event_read_join(con: object, alias: str = "e") -> str:
    return f"{event_payload_join(con, alias)} {event_archive_join(con, alias)}"


class HarnessRegistry:
    """Small DuckDB-backed registry for Drover command-plane state.

    ``duckdb_path`` is the *lakehouse* path every caller already has; the
    registry resolves its own store from it (``control_plane_path``) and never
    opens the lakehouse itself. Passing the control-plane path directly also
    works -- the resolution is idempotent.
    """

    def __init__(self, duckdb_path: str | Path, *, write_outbox: bool = True):
        self.duckdb_path = Path(duckdb_path)
        self.control_plane_path = control_plane_path(duckdb_path)
        # A host ledger reconciles its canonical events directly to the hub.
        # Its local SQL outbox has no consumer, so retaining a second payload
        # copy and export intent only grows the long-lived local spool.
        self.write_outbox = write_outbox

    @contextmanager
    def _connect(self) -> Iterator[duckdb.DuckDBPyConnection]:
        """Yield the control plane's connection for this database.

        This registry *is* the control plane -- ``/harness``,
        ``/harness/hosts`` and ``/harness/sessions`` are all calls on it --
        so every window goes through ``control_plane_connection``: its own
        database file, its own lock, and on the hub server its own pinned
        connection, none of them reachable by an analytical reader (#95).

        The file is the part that matters. PR #104 gave this path its own lock
        and the wedge recurred on ``c7900e7`` anyway, because a connection to
        ``drover.duckdb`` joins ``drover.duckdb``'s DuckDB instance whatever
        lock opened it -- one scheduler, one buffer manager, one
        ``memory_limit`` shared with every parquet scan in the process.

        Windows are still serialized against each other: two threads racing
        ``duckdb.connect()`` on one file raise BinderException ("Unique file
        handle conflict"), and DuckDB's Python connection is not safe for
        concurrent use either. Existing ``with self._connect() as con:`` call
        sites work unchanged.
        """
        with control_plane_connection(self.control_plane_path) as con:
            yield con

    def register_host(
        self,
        *,
        host_id: str,
        display_name: str,
        kind: str,
        local_url: str | None = None,
        tailscale_url: str | None = None,
        connection_kind: str = "direct",
        capabilities: dict[str, Any] | None = None,
        status: str = "online",
        agent_version: str | None = None,
        update: dict[str, Any] | None = None,
    ) -> HarnessHost:
        capabilities = validate_capabilities(capabilities, host_id)
        with self._connect() as con:
            now = _now_for_connection(con)
            con.execute(
                """
                INSERT INTO harness_hosts (
                  host_id, display_name, kind, local_url, tailscale_url,
                  connection_kind, status, capabilities_json, agent_version,
                  update_json, last_seen_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(host_id) DO UPDATE SET
                  display_name = excluded.display_name,
                  kind = excluded.kind,
                  local_url = excluded.local_url,
                  tailscale_url = excluded.tailscale_url,
                  connection_kind = excluded.connection_kind,
                  status = excluded.status,
                  capabilities_json = excluded.capabilities_json,
                  agent_version = excluded.agent_version,
                  update_json = excluded.update_json,
                  last_seen_at = excluded.last_seen_at,
                  updated_at = excluded.updated_at
                WHERE harness_hosts.retired_at IS NULL
                """,
                [
                    host_id,
                    display_name,
                    kind,
                    local_url,
                    tailscale_url,
                    connection_kind,
                    status,
                    _json_dumps(capabilities),
                    agent_version,
                    _json_dumps(update) if update is not None else None,
                    now,
                    now,
                    now,
                ],
            )
        host = self.get_host(host_id)
        if host is None:
            raise RuntimeError(f"failed to register harness host {host_id!r}")
        if host.retired_at is not None:
            raise HostRetiredError("host retired; unretire to rejoin")
        return host

    def get_host(self, host_id: str) -> HarnessHost | None:
        with self._connect() as con:
            rows = _rows(
                con,
                "SELECT * FROM harness_hosts WHERE host_id = ?",
                [host_id],
            )
        return HarnessHost.from_row(rows[0]) if rows else None

    def list_hosts(
        self, *, status: str | None = None, include_retired: bool = False
    ) -> list[HarnessHost]:
        query = "SELECT * FROM harness_hosts WHERE kind IS DISTINCT FROM 'collector'"
        params: list[Any] = []
        if not include_retired:
            query += " AND retired_at IS NULL"
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY display_name, host_id"
        with self._connect() as con:
            return [HarnessHost.from_row(row) for row in _rows(con, query, params)]

    def retire_host(
        self, host_id: str, *, reason: str, force: bool = False
    ) -> HarnessHost:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason is required")
        with self._connect() as con:
            con.execute("BEGIN")
            try:
                lock = " FOR UPDATE" if is_postgres_connection(con) else ""
                row = con.execute(
                    "SELECT host_id FROM harness_hosts WHERE host_id = ?" + lock,
                    [host_id],
                ).fetchone()
                if row is None:
                    raise KeyError(host_id)
                busy = con.execute(
                    "SELECT s.session_id FROM harness_sessions s JOIN harness_hosts h USING (host_id) WHERE host_id = ? "
                    "AND s.command IS DISTINCT FROM 'collector' AND h.kind IS DISTINCT FROM 'collector' "
                    "AND (s.status IN ('running', 'awaiting') OR "
                    "(s.awaiting IS NOT NULL AND s.status NOT IN ('completed', 'terminated', 'errored', 'failed'))) LIMIT 1",
                    [host_id],
                ).fetchone()
                if busy and not force:
                    raise HostBusyError(
                        "host has running/awaiting sessions; use --force to retire"
                    )
                now = _now_for_connection(con)
                con.execute(
                    "UPDATE harness_hosts SET retired_at = COALESCE(retired_at, ?), "
                    "retired_reason = ?, updated_at = ? WHERE host_id = ?",
                    [now, reason.strip(), now, host_id],
                )
                if is_postgres_connection(con):
                    con.execute(
                        "UPDATE control_credentials SET revoked_at = ? "
                        "WHERE scope = 'host' AND host_id = ? AND revoked_at IS NULL",
                        [now, host_id],
                    )
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        return self.get_host(host_id)

    def unretire_host(self, host_id: str) -> HarnessHost:
        with self._connect() as con:
            row = con.execute(
                "SELECT host_id FROM harness_hosts WHERE host_id = ?", [host_id]
            ).fetchone()
            if row is None:
                raise KeyError(host_id)
            con.execute(
                "UPDATE harness_hosts SET retired_at = NULL, retired_reason = NULL, "
                "status = CASE WHEN retired_at IS NOT NULL THEN 'offline' ELSE status END, "
                "updated_at = ? WHERE host_id = ?",
                [_now_for_connection(con), host_id],
            )
        return self.get_host(host_id)

    def save_model_catalog(
        self,
        host_id: str,
        harness: str,
        scope_id: str,
        payload: dict[str, Any],
    ) -> None:
        """Persist one validated live catalog in the host's bounded LKG cache."""
        with self._connect() as con:
            row = con.execute(
                "SELECT model_catalogs_json FROM harness_hosts WHERE host_id = ?",
                [host_id],
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown harness host: {host_id}")

            envelope = CatalogEnvelope.from_wire(payload, host_id, harness)
            if envelope.stale:
                raise ValueError("only non-stale model catalogs may be saved")
            if (
                envelope.account_scope_id is None
                or envelope.account_scope_id != scope_id
            ):
                raise ValueError("model catalog account scope does not match scope_id")

            try:
                catalogs = json.loads(row[0])
            except (TypeError, json.JSONDecodeError):
                catalogs = {}
            if not isinstance(catalogs, dict):
                catalogs = {}

            raw_entry = catalogs.get(harness)
            entry = raw_entry if isinstance(raw_entry, dict) else {}
            raw_scopes = entry.get("scopes")
            scopes = raw_scopes if isinstance(raw_scopes, dict) else {}
            scopes = dict(scopes)
            scopes.pop(scope_id, None)
            scopes[scope_id] = envelope.to_wire()
            while len(scopes) > _MODEL_CATALOG_SCOPES_PER_HARNESS:
                del scopes[next(iter(scopes))]
            catalogs[harness] = {
                "latest_scope_id": scope_id,
                "scopes": scopes,
            }
            serialized = _json_dumps(catalogs)
            if len(serialized.encode("utf-8")) > _MODEL_CATALOG_CACHE_MAX_BYTES:
                raise ValueError("model catalog cache exceeds 512 KiB")
            con.execute(
                "UPDATE harness_hosts SET model_catalogs_json = ?, updated_at = ? "
                "WHERE host_id = ?",
                [serialized, _now_for_connection(con), host_id],
            )

    def latest_model_catalog(self, host_id: str, harness: str) -> dict[str, Any] | None:
        """Return a validated copy of the latest persisted catalog, if any."""
        with self._connect() as con:
            row = con.execute(
                "SELECT model_catalogs_json FROM harness_hosts WHERE host_id = ?",
                [host_id],
            ).fetchone()
        if row is None:
            return None
        try:
            catalogs = json.loads(row[0])
            entry = catalogs[harness]
            latest_scope_id = entry["latest_scope_id"]
            payload = entry["scopes"][latest_scope_id]
            envelope = CatalogEnvelope.from_wire(payload, host_id, harness)
        except (KeyError, TypeError, json.JSONDecodeError, ValueError):
            return None
        if envelope.stale or envelope.account_scope_id != latest_scope_id:
            return None
        return envelope.to_wire()

    def create_session(
        self,
        *,
        host_id: str,
        harness: str,
        command: str,
        session_id: str | None = None,
        repo_owner: str | None = None,
        repo_name: str | None = None,
        branch: str | None = None,
        cwd: str | None = None,
        status: str = "created",
        started_at: datetime | None = None,
        native_session_id: str | None = None,
        native_resume_label: str | None = None,
        source_session_id: str | None = None,
        handoff_mode: str | None = None,
        mode: str = "pty",
        permission_mode: str | None = None,
        model: str | None = None,
        thinking_effort: str | None = None,
        client_session_id: str | None = None,
        parent_session_id: str | None = None,
        on_created: Any | None = None,
    ) -> HarnessSession:
        # Read before writing so the ordinary repeat is a cheap lookup, and
        # catch the constraint below so the concurrent one is still correct.
        # The read alone would be a check-then-act, which is what drover#256
        # was about; the index is what actually decides.
        if client_session_id:
            existing = self.session_by_client_id(client_session_id)
            if existing is not None:
                return existing
        session_id = session_id or f"harness-{uuid4()}"
        with self._connect() as con:
            now = _now_for_connection(con)
            started_at = _as_utc_datetime(started_at) or now
            con.execute("BEGIN TRANSACTION")
            try:
                lock = " FOR UPDATE" if is_postgres_connection(con) else ""
                host_row = con.execute(
                    "SELECT retired_at FROM harness_hosts WHERE host_id = ?" + lock,
                    [host_id],
                ).fetchone()
                if host_row is not None and host_row[0] is not None:
                    raise HostRetiredError("host retired; unretire to rejoin")
                con.execute(
                    """
                    INSERT INTO harness_sessions (
                      session_id, host_id, harness, repo_owner, repo_name, branch, cwd,
                      command, status, started_at, updated_at, native_session_id,
                      native_resume_label, source_session_id, handoff_mode, mode,
                      permission_mode, model, thinking_effort,
                      recap_reconcile_needed, client_session_id, parent_session_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        session_id,
                        host_id,
                        harness,
                        repo_owner,
                        repo_name,
                        branch,
                        cwd,
                        command,
                        status,
                        started_at,
                        now,
                        native_session_id,
                        native_resume_label,
                        source_session_id,
                        handoff_mode,
                        mode,
                        permission_mode,
                        model,
                        thinking_effort,
                        _supports_live_recaps(mode, harness),
                        client_session_id,
                        parent_session_id,
                    ],
                )
                if on_created is not None:
                    on_created(con, session_id)
                con.execute("COMMIT")
            except Exception as exc:
                # Another caller got there between the lookup above and this
                # insert. That is the case the index exists for: re-read and
                # hand back their session rather than failing a request that
                # asked for exactly this.
                con.execute("ROLLBACK")
                if not _is_unique_constraint_violation(exc) or not client_session_id:
                    raise
                # Reuse the just-rolled-back connection. Opening a second
                # pool session here can deadlock an already-full small pool.
                rows = _rows(
                    con,
                    "SELECT * FROM harness_sessions WHERE client_session_id = ?",
                    [client_session_id],
                )
                if rows:
                    return HarnessSession.from_row(rows[0])
                raise
            con.execute("BEGIN TRANSACTION")
            try:
                _enqueue_latest_stored_completion(
                    con, session_id, store_path=self.control_plane_path
                )
                con.execute(
                    "UPDATE harness_sessions SET recap_reconcile_needed = FALSE "
                    "WHERE session_id = ?",
                    [session_id],
                )
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        session = self.get_session(session_id)
        if session is None:
            raise RuntimeError(f"failed to create harness session {session_id!r}")
        return session

    def session_by_client_id(self, client_session_id: str) -> HarnessSession | None:
        """Find a session by the key its creator supplied, if any."""
        if not client_session_id:
            return None
        with self._connect() as con:
            rows = _rows(
                con,
                "SELECT * FROM harness_sessions WHERE client_session_id = ?",
                [client_session_id],
            )
        return HarnessSession.from_row(rows[0]) if rows else None

    def get_event_by_dedup_key(self, dedup_key: str) -> HarnessEvent | None:
        """Find an event by its identity rather than by an insert's identifier."""
        if not dedup_key:
            return None
        with self._connect() as con:
            if is_postgres_connection(con):
                rows = _rows(
                    con,
                    f"""
                    SELECT {_event_select_columns(con)}
                      FROM harness_events e {_event_read_join(con)}
                     WHERE e.dedup_key = ?
                    """,
                    [dedup_key],
                )
            else:
                rows = _rows(
                    con,
                    "SELECT * FROM harness_events WHERE dedup_key = ?",
                    [dedup_key],
                )
        return HarnessEvent.from_row(rows[0]) if rows else None

    def get_session(self, session_id: str) -> HarnessSession | None:
        with self._connect() as con:
            rows = _rows(
                con,
                "SELECT * FROM harness_sessions WHERE session_id = ?",
                [session_id],
            )
        return HarnessSession.from_row(rows[0]) if rows else None

    def session_worktree_provenance(
        self, *, host_id: str, session_id: str, path: str
    ) -> dict[str, Any] | None:
        """Return one exact host-reported Git worktree observation.

        Lifecycle inventory is produced by the harness from Git's worktree
        metadata and retained in the shared control plane. Callers must still
        validate the repository and branch before accepting this as provenance.
        """
        try:
            with self._connect() as con:
                rows = _rows(
                    con,
                    """SELECT host_id, path, session_id, repo, branch, ownership,
                              observed_at
                         FROM session_worktrees
                        WHERE host_id = ? AND session_id = ? AND path = ?""",
                    [host_id, session_id, path],
                )
        except Exception:  # unavailable inventory is never provenance
            return None
        if len(rows) != 1:
            return None
        fields = (
            "host_id",
            "path",
            "session_id",
            "repo",
            "branch",
            "ownership",
            "observed_at",
        )
        return {field: rows[0][field] for field in fields}

    def session_worktree_provenance_at_path(
        self, *, host_id: str, path: str
    ) -> dict[str, Any] | None:
        """Return the one host-reported worktree record for a path, if any.

        The path is the table's host-local key.  Callers use this only to
        distinguish an absent observation from a record bound to another
        session; they must validate every returned field before accepting it.
        """
        try:
            with self._connect() as con:
                rows = _rows(
                    con,
                    """SELECT host_id, path, session_id, repo, branch, ownership,
                              observed_at
                         FROM session_worktrees
                        WHERE host_id = ? AND path = ?""",
                    [host_id, path],
                )
        except Exception:  # unavailable inventory is never provenance
            return None
        if len(rows) != 1:
            return None
        fields = (
            "host_id",
            "path",
            "session_id",
            "repo",
            "branch",
            "ownership",
            "observed_at",
        )
        return {field: rows[0][field] for field in fields}

    def sessions_launched_from(
        self, session_ids: list[str], *, limit: int
    ) -> list[HarnessSession]:
        """Sessions whose recorded launch names one of ``session_ids``.

        Either an explicit delegation parent or a handoff source. Recorded
        launch fields only -- nothing is inferred (#473).
        """
        if not session_ids:
            return []
        placeholders = ", ".join("?" for _ in session_ids)
        with self._connect() as con:
            rows = _rows(
                con,
                f"""SELECT * FROM harness_sessions
                     WHERE command IS DISTINCT FROM 'collector'
                       AND (parent_session_id IN ({placeholders})
                        OR source_session_id IN ({placeholders}))
                     ORDER BY started_at, session_id
                     LIMIT ?""",
                [*session_ids, *session_ids, max(1, int(limit))],
            )
        return [HarnessSession.from_row(row) for row in rows]

    def session_token_totals(self, session_ids: list[str]) -> dict[str, int]:
        """Total tokens per session from ``session_usage``, where reported.

        Cache tokens count once: harnesses that already include them in input
        are not double counted, matching the cockpit's token totals.
        """
        from drover.server.harness.usage import CACHE_INSIDE_INPUT_HARNESSES

        session_ids = [session_id for session_id in session_ids if session_id]
        if not session_ids:
            return {}
        placeholders = ", ".join("?" for _ in session_ids)
        with self._connect() as con:
            rows = _rows(
                con,
                f"""SELECT session_id, harness, input_tokens, output_tokens,
                           cache_read_tokens, cache_write_tokens
                      FROM session_usage
                     WHERE session_id IN ({placeholders})""",
                session_ids,
            )
        totals: dict[str, int] = {}
        for row in rows:
            if row.get("input_tokens") is None and row.get("output_tokens") is None:
                continue
            total = int(row.get("input_tokens") or 0) + int(
                row.get("output_tokens") or 0
            )
            if row.get("harness") not in CACHE_INSIDE_INPUT_HARNESSES:
                total += int(row.get("cache_read_tokens") or 0) + int(
                    row.get("cache_write_tokens") or 0
                )
            totals[str(row["session_id"])] = total
        return totals

    def factory_run_sessions(self, run_id: str, *, limit: int) -> list[HarnessSession]:
        """Every session the Factory observer launched for one run."""
        prefix = f"factory/{run_id}@"
        with self._connect() as con:
            rows = _rows(
                con,
                """SELECT * FROM harness_sessions
                    WHERE command IS DISTINCT FROM 'collector' AND handoff_mode = 'factory_observer'
                      AND substr(source_session_id, 1, ?) = ?
                    ORDER BY started_at, session_id
                    LIMIT ?""",
                [len(prefix), prefix, max(1, int(limit))],
            )
        return [HarnessSession.from_row(row) for row in rows]

    def reconcile_orphan_completions(self, *, limit: int = 100) -> int:
        """Retry derived recap reconciliation left pending by session creation."""
        with self._connect() as con:
            con.execute("BEGIN TRANSACTION")
            try:
                rows = con.execute(
                    """SELECT s.session_id
                         FROM harness_sessions s
                        WHERE s.recap_reconcile_needed
                        ORDER BY s.updated_at, s.session_id
                        LIMIT ?""",
                    [max(1, int(limit))],
                ).fetchall()
                # Reconciliation processes the oldest marker first, which
                # need not be lexical. Pre-acquire its complete recap-subject
                # set through the same global order used by bulk ingestion so
                # it cannot invert a concurrent A/B completion delivery.
                lock_live_recap_sessions(
                    con,
                    (str(session_id) for session_id, in rows),
                    store_path=self.control_plane_path,
                )
                enqueued = 0
                for (session_id,) in rows:
                    enqueued += _enqueue_latest_stored_completion(
                        con, str(session_id), store_path=self.control_plane_path
                    )
                    con.execute(
                        "UPDATE harness_sessions "
                        "SET recap_reconcile_needed = FALSE "
                        "WHERE session_id = ?",
                        [session_id],
                    )
                con.execute("COMMIT")
                return enqueued
            except Exception:
                con.execute("ROLLBACK")
                raise

    def list_sessions(
        self,
        *,
        host_id: str | None = None,
        status: str | None = None,
        archived_limit: int | None = None,
        archived_mode: str | None = None,
        archived_after: tuple[datetime, str] | None = None,
    ) -> list[HarnessSession]:
        """List sessions, optionally keeping only the newest archived ones.

        Every fleet poll returned every session that had ever run -- 115 of
        120 were `terminated` when this was added, and the list only grows.
        ``archived_limit`` bounds the finished ones while leaving live
        sessions untouched: not being able to see a running session is a far
        worse failure than a long list, so the cap only ever applies to
        statuses known to be terminal, and anything unrecognised counts as
        live.

        ``archived_mode`` and ``archived_after`` narrow only the archived rows,
        so a page of history never costs a live session its place either.
        ``archived_mode`` keeps archived rows of that mode (a caller that never
        renders finished PTY rows should not spend its cap on them), and
        ``archived_after`` is the ``(updated_at, session_id)`` of the last
        archived row of the previous page, in this listing's own order.
        """
        filters = ["command IS DISTINCT FROM 'collector'"]
        params: list[Any] = []
        if host_id is not None:
            filters.append("host_id = ?")
            params.append(host_id)
        if status is not None:
            filters.append("status = ?")
            params.append(status)
        if archived_mode is not None or archived_after is not None:
            scope: list[str] = []
            scope_params: list[Any] = []
            if archived_mode is not None:
                scope.append("mode = ?")
                scope_params.append(archived_mode)
            if archived_after is not None:
                # Same frame as the column: the cursor came out of it.
                after_updated_at = _as_db_timestamp(archived_after[0])
                scope.append("(updated_at < ? OR (updated_at = ? AND session_id > ?))")
                scope_params += [after_updated_at, after_updated_at, archived_after[1]]
            placeholders = ", ".join("?" for _ in ARCHIVED_SESSION_STATUSES)
            filters.append(
                f"(status IS NULL OR status NOT IN ({placeholders}) OR "
                f"({' AND '.join(scope)}))"
            )
            params += [*ARCHIVED_SESSION_STATUSES, *scope_params]
        where = (" WHERE " + " AND ".join(filters)) if filters else ""
        order = " ORDER BY updated_at DESC, session_id"

        if archived_limit is None:
            query = f"SELECT * FROM harness_sessions{where}{order}"
        else:
            # Rank archived rows among themselves so the cap cannot consume
            # the budget a live session would have occupied.
            placeholders = ", ".join("?" for _ in ARCHIVED_SESSION_STATUSES)
            query = f"""
                SELECT * FROM (
                  SELECT *,
                         CASE WHEN status IN ({placeholders})
                              THEN row_number() OVER (
                                     PARTITION BY status IN ({placeholders})
                                     ORDER BY updated_at DESC, session_id
                                   )
                         END AS _archived_rank
                    FROM harness_sessions{where}
                )
                 WHERE _archived_rank IS NULL OR _archived_rank <= ?
                {order}
            """
            statuses = list(ARCHIVED_SESSION_STATUSES)
            params = statuses + statuses + params + [max(0, int(archived_limit))]

        with self._connect() as con:
            return [HarnessSession.from_row(row) for row in _rows(con, query, params)]

    def update_session_status(
        self,
        session_id: str,
        status: str,
        *,
        last_error: str | None = None,
        ended_at: datetime | None = None,
        summary_session_id: str | None = None,
    ) -> HarnessSession:
        ended_at = _as_utc_datetime(ended_at)
        with self._connect() as con:
            now = _now_for_connection(con)
            previous = con.execute(
                "SELECT status FROM harness_sessions WHERE session_id = ?", [session_id]
            ).fetchone()
            con.execute(
                """
                UPDATE harness_sessions
                   SET status = ?,
                       attention_id = CASE WHEN ? IN ('completed', 'terminated', 'errored', 'failed') THEN NULL ELSE attention_id END,
                       updated_at = ?,
                       ended_at = COALESCE(?, ended_at),
                       last_error = ?,
                       summary_session_id = COALESCE(?, summary_session_id)
                 WHERE session_id = ?
                """,
                [
                    status,
                    status,
                    now,
                    ended_at,
                    last_error,
                    summary_session_id,
                    session_id,
                ],
            )
        session = self.get_session(session_id)
        if session is None:
            raise KeyError(f"unknown harness session {session_id!r}")
        if previous is not None and previous[0] != status:
            self._dispatch_session_push(
                session_id=session_id, awaiting=session.awaiting, status=status
            )
        return session

    def mark_session_recovered(
        self, session_id: str, native_session_id: str
    ) -> HarnessSession:
        with self._connect() as con:
            now = _now_for_connection(con)
            con.execute(
                """
                UPDATE harness_sessions
                   SET status = 'running',
                       updated_at = ?,
                       ended_at = NULL,
                       end_reason = NULL,
                       lifecycle_generation = lifecycle_generation + 1,
                       last_error = NULL,
                       awaiting = 'input',
                       attention_id = ?,
                       native_session_id = ?
                 WHERE session_id = ?
                """,
                [now, str(uuid4()), native_session_id, session_id],
            )
        session = self.get_session(session_id)
        if session is None:
            raise KeyError(f"unknown harness session {session_id!r}")
        return session

    def update_session_activity(
        self,
        session_id: str,
        *,
        awaiting: str | None,
        last_activity: datetime | None = None,
        structured_startup_input: bool = False,
    ) -> None:
        stamp = _as_utc_datetime(last_activity)
        with self._connect() as con:
            stamp = stamp or _now_for_connection(con)
            # Read the prior value inside the same window as the write: this
            # is the one chokepoint both the local emit() path and the remote
            # /harness/events ingest path funnel through, so a transition seen
            # here is seen exactly once however the event arrived.
            previous = con.execute(
                "SELECT awaiting, harness, cwd, status, attention_id FROM harness_sessions "
                "WHERE session_id = ?",
                [session_id],
            ).fetchone()
            status = str(previous[3] or "") if previous is not None else ""
            effective_awaiting = (
                None if status in ARCHIVED_SESSION_STATUSES else awaiting
            )
            attention_id = (
                (previous[4] if previous[0] == effective_awaiting else str(uuid4()))
                if previous is not None and effective_awaiting in _AWAITING_STATES
                else None
            )
            con.execute(
                """
                UPDATE harness_sessions
                   SET attention_id = ?, awaiting = CASE
                         WHEN status IN ('completed', 'terminated', 'errored', 'failed') THEN NULL
                         ELSE ?
                       END,
                       last_activity = ?
                 WHERE session_id = ?
                """,
                [attention_id, awaiting, stamp, session_id],
            )
            # Only a real change notifies. A harness that re-emits "still
            # awaiting input" every few seconds must not produce a banner every
            # few seconds, and that dedup belongs here rather than in the
            # sender: the state machine is what knows the difference.
            changed = previous is not None and previous[0] != effective_awaiting
            # Read what the agent last said while the window is still open,
            # rather than paying a second serialized _connect() for it. Only
            # for a transition that will actually alert -- a clear costs
            # nothing extra.
            preview = (
                self._attention_preview(con, session_id)
                if changed and effective_awaiting in _AWAITING_STATES
                else ""
            )
            startup_ready = (
                structured_startup_input
                and effective_awaiting == "input"
                and not self._session_has_user_input(con, session_id)
            )
        if not changed or startup_ready:
            return
        self._dispatch_session_push(
            session_id=session_id,
            awaiting=effective_awaiting,
            harness=previous[1],
            cwd=previous[2],
            preview=preview,
        )

    @staticmethod
    def _session_has_user_input(con: Any, session_id: str) -> bool:
        """Whether the session has received a real person turn.

        Structured drivers report ``ready`` as ``awaiting=input`` before a
        person has asked anything. That state is needed for dispatch, but is
        not a request for attention. This small durable fact is shared by the
        local manager and relay/replay ingest paths.
        """
        return (
            con.execute(
                "SELECT 1 FROM harness_events WHERE session_id = ? "
                "AND event_type = 'user_input' LIMIT 1",
                [session_id],
            ).fetchone()
            is not None
        )

    def _dispatch_session_push(
        self,
        *,
        session_id,
        awaiting=None,
        harness=None,
        cwd=None,
        preview="",
        status=None,
    ):
        try:
            with self._connect() as con:
                row = con.execute(
                    """SELECT s.status, s.repo_name, s.cwd, h.display_name,
                               h.capabilities_json, s.started_at
                         FROM harness_sessions s
                    LEFT JOIN harness_hosts h ON h.host_id = s.host_id
                        WHERE s.session_id = ?""",
                    [session_id],
                ).fetchone()
                if row is None:
                    return
                notification_status = status or str(row[0])
                if (
                    awaiting == "input"
                    and notification_status not in ARCHIVED_SESSION_STATUSES
                ):
                    latest = con.execute(
                        "SELECT event_id FROM harness_events WHERE session_id = ? AND event_type = 'status' "
                        "ORDER BY COALESCE(seq, 0) DESC, created_at DESC, event_id DESC LIMIT 1",
                        [session_id],
                    ).fetchone()
                    if latest:
                        # PostgreSQL keeps hot payloads in the side relation;
                        # the legacy inline column is NULL after migration.
                        payloads = self._event_payloads(con, [str(latest[0])])
                        payload = json.loads(payloads.get(str(latest[0])) or "{}")
                        inner = payload.get("payload", payload)
                        if (
                            isinstance(inner, dict)
                            and inner.get("turn_complete") is True
                        ):
                            result = inner.get("result") or {}
                            notification_status = (
                                "failed"
                                if isinstance(result, dict) and result.get("is_error")
                                else "completed"
                            )
                # A finished turn can accept a new prompt, but completion itself
                # is a normal alert. Explicit input/approval states remain urgent.
                # Profile reads taint only the conversation that made the call.
                # Until tools carry result tiers, any profile read is conservative.
                private = self._session_read_profile(con, session_id)
                content_allowed = self._notification_content_allowed(row[4])
                title = ""
                approval_summary = ""
                if not private:
                    prompt = con.execute(
                        "SELECT content_preview FROM harness_events WHERE session_id = ? AND event_type = 'user_input' "
                        "ORDER BY created_at, COALESCE(seq, 0), event_id LIMIT 1",
                        [session_id],
                    ).fetchone()
                    title = (
                        self._safe_session_preview(str(prompt[0] or ""))
                        if prompt
                        else str(row[1] or "")
                    )
                    if awaiting in _AWAITING_STATES or (status or row[0]) in {
                        "completed",
                        "failed",
                        "errored",
                    }:
                        preview = self._attention_preview(con, session_id)
                    if awaiting == "approval":
                        approval_summary = self._approval_notification_summary(
                            con, session_id, str(row[1] or row[2] or "")
                        )
                badge_row = con.execute(
                    """SELECT count(*) FROM harness_sessions
                         WHERE awaiting IN ('input', 'approval')
                           AND status NOT IN ('completed', 'terminated', 'errored', 'failed')"""
                ).fetchone()
                _dispatch_awaiting_push(
                    session_id=session_id,
                    awaiting=awaiting,
                    harness=harness,
                    cwd=cwd or row[2],
                    preview="" if private else preview,
                    title=title,
                    status=notification_status,
                    private=private,
                    repo_name=row[1],
                    host=str(row[3] or harness or ""),
                    approval_summary=approval_summary,
                    content_allowed=content_allowed,
                    badge_count=int(badge_row[0] or 0),
                    started_at=row[5],
                )
        except Exception:  # Notification privacy checks fail closed.
            _dispatch_awaiting_push(
                session_id=session_id,
                awaiting=awaiting,
                harness="",
                cwd=None,
                status=status or "",
                private=True,
                content_allowed=False,
            )

    @staticmethod
    def _approval_notification_summary(con, session_id: str, project: str) -> str:
        """Return the smallest useful approval description, never raw payload.

        Harnesses disagree on the nesting and names of approval fields. This
        intentionally recognizes only command/tool + target shapes and leaves
        the app as the authority for everything else.
        """
        payload_expr = event_payload_expression(con)
        row = con.execute(
            f"""SELECT {payload_expr} FROM harness_events e {event_payload_join(con)}
                  WHERE e.session_id = ? AND e.event_type = 'approval_prompt'
               ORDER BY COALESCE(e.seq, 0) DESC, e.created_at DESC, e.event_id DESC
                  LIMIT 1""",
            [session_id],
        ).fetchone()
        if row is None:
            return ""
        try:
            value = json.loads(str(row[0] or "{}"))
        except (TypeError, ValueError):
            return ""
        while isinstance(value, dict) and isinstance(value.get("payload"), dict):
            value = value["payload"]
        if not isinstance(value, dict):
            return ""
        input_value = value.get("input")
        if not isinstance(input_value, dict):
            input_value = {}
        command = value.get("command") or input_value.get("command")
        tool = value.get("tool") or value.get("tool_name") or value.get("name")
        target = value.get("target") or input_value.get("target") or project
        if isinstance(command, str) and command.strip():
            return f"Approve: run `{command.strip()}`" + (
                f" in {str(target).strip()}" if target else ""
            )
        if isinstance(tool, str) and tool.strip():
            return f"Approve: {tool.strip()}" + (
                f" in {str(target).strip()}" if target else ""
            )
        return ""

    @staticmethod
    def _notification_content_allowed(capabilities: Any) -> bool:
        """Honor an explicit host notification-content consent denial.

        The hub's durable consent reader is the authoritative gate. Hosts
        currently do not normally advertise this optional marker, so an
        absent or malformed capability must defer to that reader rather than
        pretending the host made a consent decision. An explicit false still
        wins as the more-specific restriction.
        """
        try:
            value = (
                json.loads(capabilities)
                if isinstance(capabilities, str)
                else capabilities
            )
        except (TypeError, ValueError):
            return True
        if not isinstance(value, dict):
            return True
        marker = value.get("notification_content_consent", value.get("content_consent"))
        if marker is None:
            return True
        if isinstance(marker, dict):
            marker = marker.get("enabled")
        return marker is not False

    @staticmethod
    def _session_read_profile(con, session_id: str) -> bool:
        payload_expr = event_payload_expression(con)
        rows = con.execute(
            f"""SELECT e.event_type, e.content_preview, {payload_expr}
                  FROM harness_events e {event_payload_join(con)}
                 WHERE e.session_id = ?
                   AND (e.event_type IN ('tool_action', 'tool_result', 'approval_prompt', 'command', 'status')
                        OR e.normalized_type IN ('tool_action', 'tool_result'))
                   AND (lower(COALESCE({payload_expr}, '')) LIKE '%profile%'
                        OR lower(COALESCE(e.content_preview, '')) LIKE '%profile%')""",
            [session_id],
        ).fetchall()
        profile_tool = re.compile(
            r"(?:^|[_.:/-])(?:drover[_-])?profile(?:[_.:/-](?:load|read|get))?$|(?:^|[_.:/-])load_profile$",
            re.I,
        )
        profile_command = re.compile(
            r"\bdrover(?:-server)?\s+profile\s+(?:load|read|show)\b", re.I
        )
        for event_type, preview, raw in rows:
            payload = json.loads(raw or "{}")
            if not isinstance(payload, dict):
                raise ValueError("invalid tool event payload")
            inner = payload.get("payload", payload)
            if not isinstance(inner, dict):
                raise ValueError("invalid tool event envelope")
            # Claude/DeepSeek/AGY expose tool names directly. Codex stores
            # MCP calls as status items, so inspect that item's metadata too.
            item = inner.get("item")
            metadata = [inner]
            if isinstance(item, dict) and item.get("type") == "mcp_tool_call":
                metadata.append(item)
            for fields in metadata:
                for key in ("tool", "tool_name", "name"):
                    name = fields.get(key)
                    if isinstance(name, str) and profile_tool.search(name):
                        return True
                tool_input = fields.get("input")
                command = fields.get("command")
                if isinstance(tool_input, dict):
                    command = tool_input.get("command", command)
                if isinstance(command, str) and profile_command.search(command):
                    return True
            # Old tool events can carry only their name/command preview.
            if event_type != "status" and isinstance(preview, str):
                if profile_tool.search(preview.strip()) or profile_command.search(
                    preview
                ):
                    return True
        return False

    @staticmethod
    def _attention_preview(con: duckdb.DuckDBPyConnection, session_id: str) -> str:
        """The agent's last words, for the body of a "needs you" alert.

        "claude-code needs you" tells you nothing you could act on; what the
        agent actually just said is the whole reason to pick the phone up. The
        newest ``assistant_output`` is that text, and at the moment of an
        awaiting transition it is always present -- unlike a live recap, which
        a worker generates asynchronously and may not have written yet.

        Rows whose ``content_preview`` is just the event type are the harness's
        placeholder for a thinking-only turn with no visible text; they are
        skipped rather than shown, so a few candidates are fetched instead of
        one.
        """
        rows = con.execute(
            """
            SELECT content_preview, event_type
              FROM harness_events
             WHERE session_id = ?
               AND event_type = 'assistant_output'
               AND COALESCE(normalized_type, '') <> 'assistant_delta'
             ORDER BY COALESCE(seq, 0) DESC, created_at DESC, event_id DESC
             LIMIT ?
            """,
            [session_id, _SESSION_PREVIEW_CANDIDATE_LIMIT],
        ).fetchall()
        for content_preview, event_type in rows:
            candidate = str(content_preview or "").strip()
            if not candidate or candidate == str(event_type or ""):
                continue
            # Same redaction and traceback filtering the session list uses --
            # this text leaves the host for Apple's servers, so a leaked token
            # here would be worse than anywhere else it is shown.
            safe = HarnessRegistry._safe_session_preview(candidate)
            if safe:
                return safe
        return ""

    def update_session_native_id(self, session_id: str, native_session_id: str) -> None:
        native_session_id = native_session_id.strip()
        if not native_session_id:
            return
        with self._connect() as con:
            con.execute(
                "UPDATE harness_sessions "
                "SET native_session_id = ?, updated_at = ? "
                "WHERE session_id = ?",
                [native_session_id, _now_for_connection(con), session_id],
            )

    def update_session_preferences(
        self,
        session_id: str,
        *,
        model: str | None = None,
        thinking_effort: str | None = None,
    ) -> None:
        if model is None and thinking_effort is None:
            return
        with self._connect() as con:
            assignments = ["updated_at = ?"]
            params: list[Any] = [_now_for_connection(con)]
            if model is not None:
                assignments.append("model = ?")
                params.append(model)
            if thinking_effort is not None:
                assignments.append("thinking_effort = ?")
                params.append(thinking_effort)
            params.append(session_id)
            con.execute(
                f"UPDATE harness_sessions SET {', '.join(assignments)} WHERE session_id = ?",
                params,
            )

    def _notify_committed_completions(self, candidates: dict) -> None:
        # Host spools never send. Release the control store before dispatch.
        if self.write_outbox and candidates:
            from drover.server.harness.owner_relay import after_commit

            after_commit(self.control_plane_path, candidates)

    def append_event(
        self,
        *,
        session_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        harness: str | None = None,
        normalized_type: str | None = None,
        normalized_source: str | None = None,
        content_preview: str | None = None,
        event_id: str | None = None,
        created_at: datetime | None = None,
        seq: int | None = None,
    ) -> HarnessEvent:
        # transcript.gap is out of band: readers attach NULL-sequence markers
        # after the last sequenced event at or before their creation timestamp.
        # Never reserve a number owned by a remote structured manager.
        event_id = event_id or f"harness-event-{uuid4()}"
        created_at = _as_utc_datetime(created_at)
        normalized = normalize_harness_event(
            event_type=event_type,
            payload=payload,
            harness=harness,
            normalized_type=normalized_type,
            normalized_source=normalized_source,
            content_preview=content_preview,
        )
        payload_json = canonical_payload(payload)
        wake_candidates = {}
        with self._connect() as con:
            created_at = created_at or _now_for_connection(con)
            dedup_key = event_ingest_identity(
                con,
                session_id=session_id,
                seq=seq,
                event_type=event_type,
                created_at=created_at,
                payload=payload,
                normalized_type=normalized["normalized_type"],
                normalized_source=normalized["normalized_source"],
            )
            con.execute("BEGIN TRANSACTION")
            try:
                # An event already here is a re-delivery, not an error. The
                # host daemon retains undelivered batches and re-offers them
                # (#101), so a delivery whose acknowledgement was lost arrives
                # again with the same event_id -- and the mirror path's "have
                # I got this one?" check is a check-then-act that two
                # concurrent deliveries both pass. That raised 195
                # duplicate-key tracebacks in a single server log, every one
                # for an event the hub already held.
                #
                # DO NOTHING rather than an upsert: the stored copy is the one
                # the app has already read, and a replay carries no promise of
                # identical derived fields.
                inserted = (
                    con.execute(
                        """
                        INSERT INTO harness_events (
                          event_id, session_id, event_type, normalized_type,
                          normalized_source, content_preview, payload_json,
                          created_at, seq, dedup_key
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT DO NOTHING
                        RETURNING event_id
                        """,
                        [
                            event_id,
                            session_id,
                            event_type,
                            normalized["normalized_type"],
                            normalized["normalized_source"],
                            normalized["content_preview"],
                            None if is_postgres_connection(con) else payload_json,
                            created_at,
                            seq,
                            dedup_key,
                        ],
                    ).fetchone()
                    is not None
                )
                if inserted:
                    record_event_side_effects(
                        con,
                        event_id=event_id,
                        session_id=session_id,
                        event_type=event_type,
                        content_preview=normalized["content_preview"],
                        payload_json=payload_json,
                        created_at=created_at,
                        seq=seq,
                        write_export=self.write_outbox,
                    )
                    # Only for a genuinely new event: a re-delivered
                    # completion must not enqueue a second recap for work
                    # that was already summarised.
                    _enqueue_recap_if_completion(
                        con,
                        session_id=session_id,
                        event_type=event_type,
                        payload=payload,
                        seq=seq,
                        store_path=self.control_plane_path,
                    )
                    _project_work_item_lifecycle(
                        con,
                        event_id=event_id,
                        session_id=session_id,
                        event_type=event_type,
                        payload=payload or {},
                    )
                    # An initialized Factory observer run has an explicit,
                    # durable session binding.  A real sequenced completion
                    # can therefore become an owner-continuation fact in the
                    # same commit as its source event.  The projection itself
                    # never sends to or otherwise claims an external parent.
                    from drover.server.harness.continuity import (
                        record_observer_worker_completion_batch,
                        record_work_coordinator_state,
                    )

                    record_work_coordinator_state(
                        con,
                        event_id=event_id,
                        session_id=session_id,
                        event_type=event_type,
                        sequence=seq,
                        payload=payload,
                        received_at=created_at,
                    )
                    record_observer_worker_completion_batch(
                        con,
                        [
                            {
                                "event_id": event_id,
                                "session_id": session_id,
                                "event_type": event_type,
                                "sequence": seq,
                                "payload": payload,
                                "received_at": created_at,
                            }
                        ],
                        wake_candidates=wake_candidates,
                    )
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        self._notify_committed_completions(wake_candidates)
        event = self.get_event(event_id)
        if event is None:
            # The insert was a no-op because this event is already stored under
            # a different identifier -- a replay after a harnessd restart, which
            # `wire_payload` stamps with the host's row id (drover#280). Return
            # the copy that is already here; the caller asked for the event to
            # be recorded, and it is.
            event = self.get_event_by_dedup_key(dedup_key)
        if event is None:
            raise RuntimeError(f"failed to append harness event {event_id!r}")
        return event

    def append_events_if_new(self, records: list[dict[str, Any]]) -> int:
        """Insert many events in ONE connection window, skipping known ids.

        ``append_event`` is convenient but expensive: it opens a connection to
        insert and another to read the row back, and callers that dedupe first
        open a third. Every one of those windows holds this database's
        process-wide connect lock, contended with fleet renders and event
        ingestion from every host.

        The terminal mirror is the caller that cannot afford it -- it runs per
        PTY message at burst rates -- so it hands whole batches here and pays
        one window for all of them. Returns the number of rows inserted;
        ``event_id`` collisions (with the table or within the batch) are
        skipped, which is what makes replaying a message stream idempotent.
        """
        unique: dict[str, dict[str, Any]] = {}
        for record in records:
            event_id = str(record.get("event_id") or "").strip()
            if event_id and event_id not in unique:
                unique[event_id] = record
        if not unique:
            return 0
        wake_candidates = {}
        with self._connect() as con:
            placeholders = ", ".join("?" for _ in unique)
            existing = {
                row[0]
                for row in con.execute(
                    "SELECT event_id FROM harness_events "
                    f"WHERE event_id IN ({placeholders})",
                    list(unique),
                ).fetchall()
            }
            params = []
            inserted_records: list[
                tuple[dict[str, Any], int | None, dict[str, Any], datetime, str]
            ] = []
            for event_id, record in unique.items():
                if event_id in existing:
                    continue
                normalized = normalize_harness_event(
                    event_type=record["event_type"],
                    payload=record.get("payload"),
                    harness=record.get("harness"),
                    normalized_type=record.get("normalized_type"),
                    normalized_source=record.get("normalized_source"),
                    content_preview=record.get("content_preview"),
                )
                seq = record.get("seq")
                if not isinstance(seq, int) or isinstance(seq, bool):
                    seq = None
                created_at = _as_utc_datetime(
                    record.get("created_at")
                ) or _now_for_connection(con)
                payload_json = canonical_payload(record.get("payload"))
                params.append(
                    [
                        event_id,
                        record["session_id"],
                        record["event_type"],
                        normalized["normalized_type"],
                        normalized["normalized_source"],
                        normalized["content_preview"],
                        None if is_postgres_connection(con) else payload_json,
                        created_at,
                        seq,
                        event_ingest_identity(
                            con,
                            session_id=record["session_id"],
                            seq=seq,
                            event_type=record["event_type"],
                            created_at=created_at,
                            payload=record.get("payload"),
                            normalized_type=normalized["normalized_type"],
                            normalized_source=normalized["normalized_source"],
                        ),
                    ]
                )
                inserted_records.append(
                    (record, seq, normalized, created_at, payload_json)
                )
            if not params:
                return 0
            con.execute("BEGIN TRANSACTION")
            try:
                completion_records: list[dict[str, Any]] = []
                # ``enqueue_live_recap`` takes a transaction-held advisory
                # lock for its session. Take every possible recap subject in
                # lexical order before processing the batch, rather than in
                # event order, so A->B and B->A deliveries cannot deadlock.
                _lock_completion_recap_sessions(
                    con,
                    (record for record, *_ in inserted_records),
                    store_path=self.control_plane_path,
                )
                # Same reasoning as the single-event path above: the SELECT
                # into `existing` narrows the batch, but it is still a
                # check-then-act, and two batches carrying the same
                # re-delivered event both pass it.
                insert_sql = """
                    INSERT INTO harness_events (
                      event_id, session_id, event_type, normalized_type,
                      normalized_source, content_preview, payload_json, created_at, seq, dedup_key
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO NOTHING
                """
                if is_postgres_connection(con):
                    # PostgreSQL must use the result of *our* inserts. A
                    # post-insert SELECT could mistake a concurrent winner
                    # for this writer and attach this delivery's payload or
                    # recap intent to another immutable event.
                    inserted_ids = {
                        str(row[0])
                        for values in params
                        if (
                            row := con.execute(
                                insert_sql + " RETURNING event_id", values
                            ).fetchone()
                        )
                        is not None
                    }
                else:
                    con.executemany(insert_sql, params)
                    inserted_ids = {
                        str(row[0])
                        for row in con.execute(
                            "SELECT event_id FROM harness_events WHERE event_id IN ("
                            + ", ".join("?" for _ in inserted_records)
                            + ")",
                            [
                                str(record["event_id"])
                                for record, *_ in inserted_records
                            ],
                        ).fetchall()
                    }
                for (
                    record,
                    seq,
                    normalized,
                    created_at,
                    payload_json,
                ) in inserted_records:
                    if str(record["event_id"]) not in inserted_ids:
                        continue
                    record_event_side_effects(
                        con,
                        event_id=str(record["event_id"]),
                        session_id=str(record["session_id"]),
                        event_type=str(record["event_type"]),
                        content_preview=normalized["content_preview"],
                        payload_json=payload_json,
                        created_at=created_at,
                        seq=seq,
                        write_export=self.write_outbox,
                    )
                    _enqueue_recap_if_completion(
                        con,
                        session_id=record["session_id"],
                        event_type=record["event_type"],
                        payload=record.get("payload"),
                        seq=seq,
                        store_path=self.control_plane_path,
                    )
                    _project_work_item_lifecycle(
                        con,
                        event_id=str(record["event_id"]),
                        session_id=str(record["session_id"]),
                        event_type=str(record["event_type"]),
                        payload=(
                            record.get("payload")
                            if isinstance(record.get("payload"), dict)
                            else {}
                        ),
                    )
                    completion_records.append(
                        {
                            "event_id": str(record["event_id"]),
                            "session_id": str(record["session_id"]),
                            "event_type": str(record["event_type"]),
                            "sequence": seq,
                            "payload": record.get("payload"),
                            "received_at": created_at,
                        }
                    )
                from drover.server.harness.continuity import (
                    MAX_COMPLETION_PROJECTION_BATCH,
                    lock_observer_sessions,
                    record_observer_worker_completion_batch,
                )

                # This transaction retains session locks through every chunk.
                # Acquire them once in lexical order so concurrent batches
                # cannot hold the same pair in opposite orders.
                lock_observer_sessions(
                    con, (record["session_id"] for record in completion_records)
                )
                for offset in range(
                    0, len(completion_records), MAX_COMPLETION_PROJECTION_BATCH
                ):
                    record_observer_worker_completion_batch(
                        con,
                        completion_records[
                            offset : offset + MAX_COMPLETION_PROJECTION_BATCH
                        ],
                        wake_candidates=wake_candidates,
                    )
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        self._notify_committed_completions(wake_candidates)
        return len(inserted_ids)

    def ingest_structured_events(self, records: list[dict[str, Any]]) -> int:
        """Atomically insert remote structured events and project session state.

        Central replay is idempotent by ``event_id``. Event rows and their
        derived ``awaiting``/activity/native-session projection share one
        transaction so a crash can never commit one without the other.
        """
        unique: dict[str, dict[str, Any]] = {}
        for record in records:
            event_id = str(record.get("event_id") or "").strip()
            if event_id and event_id not in unique:
                unique[event_id] = record
        if not unique:
            return 0

        notifications: list[tuple[str, str | None, str | None, str | None, str]] = []
        inserted_count = 0
        wake_candidates = {}
        with self._connect() as con:
            con.execute("BEGIN TRANSACTION")
            try:
                placeholders = ", ".join("?" for _ in unique)
                existing_ids = {
                    str(row[0])
                    for row in con.execute(
                        "SELECT event_id FROM harness_events "
                        f"WHERE event_id IN ({placeholders})",
                        list(unique),
                    ).fetchall()
                }
                incoming = [
                    record
                    for event_id, record in unique.items()
                    if event_id not in existing_ids
                ]
                if not incoming:
                    con.execute("COMMIT")
                    return 0

                # Keep recap advisory locks in the same global order across
                # the entire bulk delivery, including records projected in
                # later completion chunks.
                _lock_completion_recap_sessions(
                    con,
                    incoming,
                    store_path=self.control_plane_path,
                )

                session_ids = sorted({str(record["session_id"]) for record in incoming})
                session_placeholders = ", ".join("?" for _ in session_ids)
                session_rows = {
                    str(row["session_id"]): row
                    for row in _rows(
                        con,
                        "SELECT session_id, awaiting, attention_id, last_activity, "
                        "native_session_id, harness, cwd, status "
                        "FROM harness_sessions "
                        f"WHERE session_id IN ({session_placeholders})",
                        session_ids,
                    )
                }
                existing_max = {
                    str(row["session_id"]): int(row["max_seq"] or 0)
                    for row in _rows(
                        con,
                        "SELECT session_id, COALESCE(MAX(seq), 0) AS max_seq "
                        "FROM harness_events "
                        f"WHERE session_id IN ({session_placeholders}) "
                        "GROUP BY session_id",
                        session_ids,
                    )
                }

                inserted_by_session: dict[str, list[dict[str, Any]]] = {}
                completion_records: list[dict[str, Any]] = []
                for record in incoming:
                    event_id = str(record["event_id"])
                    session_id = str(record["session_id"])
                    event_type = str(record["event_type"])
                    payload = (
                        dict(record["payload"])
                        if isinstance(record.get("payload"), dict)
                        else {}
                    )
                    seq = record.get("seq")
                    if not isinstance(seq, int) or isinstance(seq, bool):
                        seq = None
                    created_at = _as_utc_datetime(
                        record.get("created_at")
                    ) or _now_for_connection(con)
                    payload_json = canonical_payload(payload)
                    normalized = normalize_harness_event(
                        event_type=event_type,
                        payload=payload,
                        normalized_source="structured",
                    )
                    inserted = con.execute(
                        """
                        INSERT INTO harness_events (
                          event_id, session_id, event_type, normalized_type,
                          normalized_source, content_preview, payload_json,
                          created_at, seq, dedup_key
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT DO NOTHING
                        RETURNING event_id
                        """,
                        [
                            event_id,
                            session_id,
                            event_type,
                            normalized["normalized_type"],
                            normalized["normalized_source"],
                            normalized["content_preview"],
                            None if is_postgres_connection(con) else payload_json,
                            created_at,
                            seq,
                            event_ingest_identity(
                                con,
                                session_id=session_id,
                                seq=seq,
                                event_type=event_type,
                                created_at=created_at,
                                payload=payload,
                                normalized_type=normalized["normalized_type"],
                                normalized_source=normalized["normalized_source"],
                            ),
                        ],
                    ).fetchone()
                    if inserted is None:
                        continue
                    record_event_side_effects(
                        con,
                        event_id=event_id,
                        session_id=session_id,
                        event_type=event_type,
                        content_preview=normalized["content_preview"],
                        payload_json=payload_json,
                        created_at=created_at,
                        seq=seq,
                        write_export=self.write_outbox,
                    )
                    _enqueue_recap_if_completion(
                        con,
                        session_id=session_id,
                        event_type=event_type,
                        payload=payload,
                        seq=seq,
                        store_path=self.control_plane_path,
                    )
                    _project_work_item_lifecycle(
                        con,
                        event_id=event_id,
                        session_id=session_id,
                        event_type=event_type,
                        payload=payload,
                    )
                    project_worker_state(
                        con,
                        event_id=event_id,
                        session_id=session_id,
                        event_type=event_type,
                        payload=payload,
                        created_at=created_at,
                    )
                    completion_records.append(
                        {
                            "event_id": event_id,
                            "session_id": session_id,
                            "event_type": event_type,
                            "sequence": seq,
                            "payload": payload,
                            "received_at": created_at,
                        }
                    )
                    inserted_count += 1
                    inserted_by_session.setdefault(session_id, []).append(
                        {
                            "event_id": event_id,
                            "event_type": event_type,
                            "payload": payload,
                            "created_at": created_at,
                            "seq": seq,
                        }
                    )

                from drover.server.harness.continuity import (
                    MAX_COMPLETION_PROJECTION_BATCH,
                    lock_observer_sessions,
                    record_observer_worker_completion_batch,
                    record_work_coordinator_state,
                )

                # Relay delivery and durable replay must project the same
                # coordinator state as a locally-originated event before the
                # source event commit becomes visible.
                for record in completion_records:
                    record_work_coordinator_state(
                        con,
                        event_id=str(record["event_id"]),
                        session_id=str(record["session_id"]),
                        event_type=str(record["event_type"]),
                        sequence=record.get("sequence"),
                        payload=record.get("payload"),
                        received_at=record["received_at"],
                    )

                # This transaction retains session locks through every chunk.
                # Acquire them once in lexical order so concurrent batches
                # cannot hold the same pair in opposite orders.
                lock_observer_sessions(
                    con, (record["session_id"] for record in completion_records)
                )
                for offset in range(
                    0, len(completion_records), MAX_COMPLETION_PROJECTION_BATCH
                ):
                    record_observer_worker_completion_batch(
                        con,
                        completion_records[
                            offset : offset + MAX_COMPLETION_PROJECTION_BATCH
                        ],
                        wake_candidates=wake_candidates,
                    )

                for session_id, inserted_events in inserted_by_session.items():
                    previous = session_rows.get(session_id)
                    if previous is None:
                        continue
                    rebuild = any(
                        isinstance(event.get("seq"), int)
                        and event["seq"] <= existing_max.get(session_id, 0)
                        for event in inserted_events
                    )
                    if rebuild:
                        if is_postgres_connection(con):
                            raw_projection_events = _rows(
                                con,
                                f"""
                                SELECT e.event_id, e.event_type,
                                       {event_payload_expression(con)} AS payload_json,
                                       e.created_at, e.seq
                                  FROM harness_events e {event_payload_join(con)}
                                 WHERE e.session_id = ? AND e.seq IS NOT NULL AND e.seq > 0
                                 ORDER BY e.seq, e.created_at, e.event_id
                                """,
                                [session_id],
                            )
                        else:
                            raw_projection_events = _rows(
                                con,
                                "SELECT event_id, event_type, payload_json, "
                                "created_at, seq FROM harness_events "
                                "WHERE session_id = ? AND seq IS NOT NULL AND seq > 0 "
                                "ORDER BY seq, created_at, event_id",
                                [session_id],
                            )
                        projection_events = [
                            {
                                **event,
                                "created_at": _db_timestamp_to_utc(
                                    event.get("created_at")
                                ),
                            }
                            for event in raw_projection_events
                        ]
                        awaiting: str | None = None
                        attention_id = None
                    else:
                        projection_events = sorted(
                            inserted_events,
                            key=lambda event: (
                                event.get("seq") or 0,
                                _as_utc_datetime(event.get("created_at"))
                                or _now_for_connection(con),
                                event["event_id"],
                            ),
                        )
                        awaiting = previous.get("awaiting")
                        attention_id = previous.get("attention_id")

                    latest_activity: datetime | None = None
                    native_session_id: str | None = None
                    terminal_status = None
                    entered_awaiting = False
                    completed_turn = False
                    for event in projection_events:
                        raw_payload = event.get("payload")
                        if raw_payload is None:
                            try:
                                raw_payload = json.loads(
                                    event.get("payload_json") or "{}"
                                )
                            except (TypeError, ValueError):
                                raw_payload = {}
                        inner_payload = (
                            raw_payload.get("payload")
                            if isinstance(raw_payload, dict)
                            else None
                        )
                        if not isinstance(inner_payload, dict):
                            inner_payload = (
                                raw_payload if isinstance(raw_payload, dict) else {}
                            )
                        prior_awaiting = awaiting
                        awaiting = _derive_structured_awaiting(
                            event_type=str(event["event_type"]),
                            payload=inner_payload,
                            current=awaiting,
                        )
                        if (
                            awaiting in _AWAITING_STATES
                            and prior_awaiting not in _AWAITING_STATES
                        ):
                            entered_awaiting = True
                        if awaiting != prior_awaiting:
                            attention_id = (
                                str(event["event_id"])
                                if awaiting in _AWAITING_STATES
                                else None
                            )
                        if event["event_type"] == "session.exited":
                            terminal_status = (
                                "failed"
                                if inner_payload.get("exited", 0) != 0
                                else "completed"
                            )
                        completed_turn = completed_turn or (
                            inner_payload.get("turn_complete") is True
                        )
                        candidate_native_id = inner_payload.get("native_session_id")
                        if (
                            isinstance(candidate_native_id, str)
                            and candidate_native_id.strip()
                        ):
                            native_session_id = candidate_native_id.strip()
                        created_at = _as_utc_datetime(event.get("created_at"))
                        if created_at is not None and (
                            latest_activity is None or created_at > latest_activity
                        ):
                            latest_activity = created_at

                    status = terminal_status or str(previous.get("status") or "")
                    effective_awaiting = (
                        None if status in ARCHIVED_SESSION_STATUSES else awaiting
                    )
                    con.execute(
                        """
                        UPDATE harness_sessions
                           SET attention_id = ?, awaiting = CASE
                                 WHEN status IN ('completed', 'terminated', 'errored', 'failed') THEN NULL
                                 ELSE ?
                               END,
                               last_activity = CASE
                                 WHEN ? IS NULL THEN last_activity
                                 WHEN last_activity IS NULL OR last_activity < ? THEN ?
                                 ELSE last_activity
                               END,
                               native_session_id = COALESCE(?, native_session_id)
                         WHERE session_id = ?
                        """,
                        [
                            (
                                attention_id
                                if effective_awaiting in _AWAITING_STATES
                                else None
                            ),
                            awaiting,
                            latest_activity,
                            latest_activity,
                            latest_activity,
                            native_session_id,
                            session_id,
                        ],
                    )
                    if terminal_status and previous.get("status") != terminal_status:
                        con.execute(
                            "UPDATE harness_sessions SET status = ?, awaiting = NULL, attention_id = NULL WHERE session_id = ?",
                            [terminal_status, session_id],
                        )
                    changed = previous.get("awaiting") != effective_awaiting
                    terminal_changed = (
                        terminal_status and previous.get("status") != terminal_status
                    )
                    reentered_attention = (
                        entered_awaiting
                        and effective_awaiting in _AWAITING_STATES
                        and not terminal_status
                    )
                    startup_ready = (
                        effective_awaiting == "input"
                        and not completed_turn
                        and not self._session_has_user_input(con, session_id)
                    )
                    if (
                        changed or terminal_changed or reentered_attention
                    ) and not startup_ready:
                        preview = (
                            self._attention_preview(con, session_id)
                            if effective_awaiting in _AWAITING_STATES
                            else ""
                        )
                        notifications.append(
                            (
                                session_id,
                                effective_awaiting,
                                previous.get("harness"),
                                previous.get("cwd"),
                                preview,
                            )
                        )
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        self._notify_committed_completions(wake_candidates)

        for session_id, awaiting, harness, cwd, preview in notifications:
            self._dispatch_session_push(
                session_id=session_id,
                awaiting=awaiting,
                harness=harness,
                cwd=cwd,
                preview=preview,
            )
        return inserted_count

    def max_event_seq(self, session_id: str) -> int:
        with self._connect() as con:
            row = con.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM harness_events "
                "WHERE session_id = ?",
                [session_id],
            ).fetchone()
        return int(row[0] or 0)

    @staticmethod
    def _ordered_gap_events(
        con: Any, session_id: str, *, lower: int, upper: int | None = None
    ) -> list[HarnessEvent]:
        """Attach out-of-band gaps to the preceding persisted stream position.

        Gaps do not consume host-owned sequence numbers. Their ordering key
        is (preceding seq, created_at, event_id), after the content at that
        position. Include the cursor's position so a late gap remains visible.
        Page limits count sequenced events; attached gaps travel with their
        position and cannot be cut off by a sequence-only pagination cursor.
        This also admits historical NULL-sequence markers without a migration.
        """
        rows = _rows(
            con,
            f"""SELECT {_event_select_columns(con) if is_postgres_connection(con) else 'e.*'},
                       COALESCE((SELECT MAX(prior.seq) FROM harness_events prior
                                  WHERE prior.session_id = e.session_id
                                    AND prior.seq > 0
                                    AND prior.created_at <= e.created_at), 0) AS gap_after_seq
                  FROM harness_events e {_event_read_join(con) if is_postgres_connection(con) else ''}
                 WHERE e.session_id = ? AND e.event_type = 'transcript.gap'
                   AND (e.seq IS NULL OR e.seq = 0)""",
            [session_id],
        )
        events = []
        for row in rows:
            anchor = int(row.pop("gap_after_seq"))
            if anchor < lower or (upper is not None and anchor > upper):
                continue
            event = HarnessEvent.from_row(row)
            events.append(
                replace(
                    event,
                    seq=anchor,
                    payload={**event.payload, "out_of_band": True},
                )
            )
        return events

    @staticmethod
    def _order_with_gaps(events: list[HarnessEvent]) -> list[HarnessEvent]:
        return sorted(
            events,
            key=lambda event: (
                event.seq or 0,
                bool(event.payload.get("out_of_band")),
                event.created_at or datetime.min.replace(tzinfo=timezone.utc),
                event.event_id,
            ),
        )

    def list_events_after(
        self, session_id: str, after_seq: int, *, resolver: Any | None = None
    ) -> list[HarnessEvent]:
        with self._connect() as con:
            if is_postgres_connection(con):
                rows = _rows(
                    con,
                    f"""
                    SELECT {_event_select_columns(con)}
                      FROM harness_events e {_event_read_join(con)}
                     WHERE e.session_id = ? AND e.seq IS NOT NULL AND e.seq > ?
                     ORDER BY e.seq
                    """,
                    [session_id, after_seq],
                )
            else:
                rows = _rows(
                    con,
                    "SELECT * FROM harness_events WHERE session_id = ? "
                    "AND seq IS NOT NULL AND seq > ? ORDER BY seq",
                    [session_id, after_seq],
                )
            gaps = self._ordered_gap_events(con, session_id, lower=after_seq)
        return self._order_with_gaps(
            self._restore_archived_payloads(
                [HarnessEvent.from_row(row) for row in rows], resolver=resolver
            )
            + gaps
        )

    def list_event_page(
        self,
        session_id: str,
        *,
        after_seq: int | None = None,
        before_seq: int | None = None,
        through_seq: int | None = None,
        limit: int | None = None,
        resolver: Any | None = None,
    ) -> HarnessEventPage:
        page_limit = limit or 200
        with self._connect() as con:
            if through_seq is None:
                row = con.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM harness_events "
                    "WHERE session_id = ?",
                    [session_id],
                ).fetchone()
                max_seq = int(row[0] or 0)
            else:
                max_seq = through_seq

            if after_seq is not None:
                if is_postgres_connection(con):
                    rows = _rows(
                        con,
                        f"""
                        SELECT {_event_select_columns(con)}
                          FROM harness_events e {_event_read_join(con)}
                         WHERE e.session_id = ? AND e.seq > ? AND e.seq <= ?
                         ORDER BY e.seq ASC LIMIT ?
                        """,
                        [session_id, after_seq, max_seq, page_limit + 1],
                    )
                else:
                    rows = _rows(
                        con,
                        "SELECT * FROM harness_events WHERE session_id = ? "
                        "AND seq > ? AND seq <= ? ORDER BY seq ASC LIMIT ?",
                        [session_id, after_seq, max_seq, page_limit + 1],
                    )
                has_newer = len(rows) > page_limit
                rows = rows[:page_limit]
                has_older = after_seq > 0
            else:
                upper_bound = before_seq if before_seq is not None else max_seq + 1
                if is_postgres_connection(con):
                    rows = _rows(
                        con,
                        f"""
                        SELECT * FROM (
                          SELECT {_event_select_columns(con)}
                            FROM harness_events e {_event_read_join(con)}
                           WHERE e.session_id = ? AND e.seq IS NOT NULL
                             AND e.seq > 0 AND e.seq < ?
                           ORDER BY e.seq DESC LIMIT ?
                        ) page ORDER BY seq ASC
                        """,
                        [session_id, upper_bound, page_limit + 1],
                    )
                else:
                    rows = _rows(
                        con,
                        "SELECT * FROM ("
                        "SELECT * FROM harness_events WHERE session_id = ? "
                        "AND seq IS NOT NULL AND seq > 0 AND seq < ? "
                        "ORDER BY seq DESC LIMIT ?"
                        ") page ORDER BY seq ASC",
                        [session_id, upper_bound, page_limit + 1],
                    )
                has_older = len(rows) > page_limit
                if has_older:
                    rows = rows[1:]
                has_newer = before_seq is not None and before_seq <= max_seq

            sequences = [int(row["seq"]) for row in rows]
            lower = min(sequences) if sequences else (after_seq or 0)
            if after_seq is not None:
                lower = after_seq
            elif not has_older:
                lower = 0
            upper = max(sequences) if sequences else max_seq
            if before_seq is not None:
                upper = min(upper, before_seq - 1)
            gaps = self._ordered_gap_events(con, session_id, lower=lower, upper=upper)
        events = self._order_with_gaps(
            self._restore_archived_payloads(
                [HarnessEvent.from_row(row) for row in rows], resolver=resolver
            )
            + gaps
        )
        sequences = [event.seq for event in events if event.seq is not None]
        return HarnessEventPage(
            events=events,
            page_min_seq=min(sequences) if sequences else None,
            page_max_seq=max(sequences) if sequences else None,
            max_seq=max_seq,
            has_older=has_older,
            has_newer=has_newer,
        )

    def get_event(
        self, event_id: str, *, resolver: Any | None = None
    ) -> HarnessEvent | None:
        with self._connect() as con:
            if is_postgres_connection(con):
                rows = _rows(
                    con,
                    f"""
                    SELECT {_event_select_columns(con)}
                      FROM harness_events e {_event_read_join(con)}
                     WHERE e.event_id = ?
                    """,
                    [event_id],
                )
            else:
                rows = _rows(
                    con,
                    "SELECT * FROM harness_events WHERE event_id = ?",
                    [event_id],
                )
        events = self._restore_archived_payloads(
            [HarnessEvent.from_row(row) for row in rows], resolver=resolver
        )
        return events[0] if events else None

    def lookup_event_payload(
        self, event_id: str, *, resolver: Any | None = None
    ) -> Any:
        """Return hot payload bytes or delegate retained history to ``resolver``.

        API-only processes pass their bounded worker RPC resolver here.  The
        registry itself never opens a lake path, keeping cold replay optional
        and explicit when the worker is unavailable.
        """
        # The reference query is short and releases its bounded PG connection
        # before the injected resolver can make a worker RPC.  A worker outage
        # therefore cannot consume API pool slots while cold reads wait.
        with self._connect() as con:
            reference = event_payload_reference(con, event_id)
        return resolve_event_payload_reference(
            reference, event_id=event_id, resolver=resolver
        )

    def _restore_archived_payloads(
        self, events: list[HarnessEvent], *, resolver: Any | None
    ) -> list[HarnessEvent]:
        """Hydrate a cold event only when the caller supplied a worker resolver.

        A normal hot read remains one narrow PostgreSQL query.  API-only
        callers that need cold history opt in with the worker RPC resolver;
        this registry never turns that option into a direct Parquet read.
        """
        hydrated: list[HarnessEvent] = []
        for event in events:
            if event.payload_status.state == "hot":
                hydrated.append(event)
                continue
            if event.payload_status.state == "unavailable":
                hydrated.append(event)
                continue
            lookup = self.lookup_event_payload(event.event_id, resolver=resolver)
            if lookup.state == "archive" and lookup.payload_json is not None:
                try:
                    payload = json.loads(lookup.payload_json)
                except (TypeError, ValueError):
                    payload = None
                if isinstance(payload, dict):
                    hydrated.append(
                        replace(
                            event,
                            payload=payload,
                            payload_status=EventPayloadStatus("archive"),
                        )
                    )
                    continue
                reason = "archive_payload_invalid"
            else:
                reason = lookup.reason or "archive_verification_failed"
            hydrated.append(
                replace(
                    event,
                    payload={},
                    payload_status=EventPayloadStatus("unavailable", reason),
                )
            )
        return hydrated

    def list_events(
        self, session_id: str, *, resolver: Any | None = None
    ) -> list[HarnessEvent]:
        with self._connect() as con:
            if is_postgres_connection(con):
                events = [
                    HarnessEvent.from_row(row)
                    for row in _rows(
                        con,
                        f"""
                        SELECT {_event_select_columns(con)}
                          FROM harness_events e {_event_read_join(con)}
                         WHERE e.session_id = ?
                         ORDER BY e.created_at, e.event_id
                        """,
                        [session_id],
                    )
                ]
            else:
                events = [
                    HarnessEvent.from_row(row)
                    for row in _rows(
                        con,
                        """
                        SELECT * FROM harness_events
                        WHERE session_id = ?
                        ORDER BY created_at, event_id
                        """,
                        [session_id],
                    )
                ]
        return self._restore_archived_payloads(events, resolver=resolver)

    def recent_user_input_turn_ids(self, session_id: str, *, limit: int) -> list[str]:
        """Return a bounded oldest-to-newest window of durable user turn IDs.

        The structured-session manager restores its client-id replay cache
        from this ledger after harnessd restarts. Reading only the tail keeps
        recovery independent of the full transcript size.
        """
        if limit <= 0:
            return []
        with self._connect() as con:
            if is_postgres_connection(con):
                rows = _rows(
                    con,
                    f"""
                    SELECT payload_json FROM (
                      SELECT {event_payload_expression(con)} AS payload_json
                        FROM harness_events e {event_payload_join(con)}
                       WHERE e.session_id = ? AND e.event_type = 'user_input'
                       ORDER BY COALESCE(e.seq, 0) DESC, e.created_at DESC, e.event_id DESC
                       LIMIT ?
                    ) recent
                    """,
                    [session_id, limit],
                )
            else:
                rows = _rows(
                    con,
                    """
                    SELECT payload_json FROM (
                      SELECT payload_json
                      FROM harness_events
                      WHERE session_id = ? AND event_type = 'user_input'
                      ORDER BY COALESCE(seq, 0) DESC, created_at DESC, event_id DESC
                      LIMIT ?
                    ) recent
                    """,
                    [session_id, limit],
                )
        turn_ids: list[str] = []
        # Preserve chronological insertion order for the LRU cache.
        for row in reversed(rows):
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                continue
            turn_id = payload.get("turn_id") if isinstance(payload, dict) else None
            if isinstance(turn_id, str) and turn_id:
                turn_ids.append(turn_id)
        return turn_ids

    def has_user_input_turn_id(self, session_id: str, turn_id: str) -> bool:
        # Exact durable client-turn identity; not a bounded replay-cache window.
        with self._connect() as con:
            rows = con.execute(
                "SELECT event_id FROM harness_events WHERE session_id = ? AND event_type = 'user_input'",
                [session_id],
            ).fetchall()
            payloads = self._event_payloads(con, [str(row[0]) for row in rows])
        for payload_json in payloads.values():
            try:
                payload = json.loads(payload_json or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and payload.get("turn_id") == turn_id:
                return True
        return False

    def has_completed_turn(self, session_id: str, turn_id: str) -> bool:
        """Retain completion evidence for one durably submitted turn.

        Later status/awaiting projections cannot erase completion. A different
        user input closes the turn's event window, so an older completion can
        never settle a successor claim. Read payloads through the control-store
        abstraction, including PostgreSQL's separate payload relation.
        """
        with self._connect() as con:
            rows = con.execute(
                """SELECT event_id, event_type FROM harness_events
                WHERE session_id = ? AND event_type IN ('user_input', 'status')
                ORDER BY created_at, COALESCE(seq, 0), event_id""",
                [session_id],
            ).fetchall()
            payloads = self._event_payloads(con, [str(row[0]) for row in rows])
        submitted = False
        pending_exact_completion = False
        for event_id, event_type in rows:
            try:
                payload = json.loads(payloads.get(str(event_id)) or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            if event_type == "user_input":
                submitted_turn_id = payload.get("turn_id")
                if submitted and submitted_turn_id != turn_id:
                    return False
                submitted = submitted_turn_id == turn_id
                if submitted and pending_exact_completion:
                    return True
                continue

            inner = payload.get("payload", payload)
            is_completion = _is_turn_completion_payload(payload) or (
                isinstance(inner, dict) and "exited" in inner
            )
            if not is_completion:
                continue
            completed_turn_id = _completion_turn_id(payload)
            if completed_turn_id is not None:
                # A terminal status for another submitted turn can never
                # settle this claim.  For our exact turn, retain the
                # correlation until the durable user_input arrives: remote
                # relay delivery may legitimately win that local write race.
                if completed_turn_id != turn_id:
                    continue
                if submitted:
                    return True
                pending_exact_completion = True
            elif submitted:
                # Preserve legacy drivers that do not emit a terminal turn
                # identifier, but only within the ordinary submission window.
                return True
        return False

    def has_successfully_completed_turn(self, session_id: str, turn_id: str) -> bool:
        """Require one exact submitted turn to finish successfully.

        This is stricter than :meth:`has_completed_turn`: deferred work
        verification cannot use a terminal status from an older turn, a newer
        active turn, or a non-zero/unknown terminal outcome as authority.
        """
        with self._connect() as con:
            rows = con.execute(
                """SELECT event_id, event_type FROM harness_events
                WHERE session_id = ? AND event_type IN ('user_input', 'status')
                ORDER BY created_at, COALESCE(seq, 0), event_id""",
                [session_id],
            ).fetchall()
            payloads = self._event_payloads(con, [str(row[0]) for row in rows])
        submitted = False
        successful = False
        pending_success = False
        for event_id, event_type in rows:
            try:
                payload = json.loads(payloads.get(str(event_id)) or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            if event_type == "user_input":
                submitted_turn_id = payload.get("turn_id")
                if submitted and submitted_turn_id != turn_id:
                    return False
                submitted = submitted_turn_id == turn_id
                if submitted and pending_success:
                    successful = True
                continue
            completed_turn_id = _completion_turn_id(payload)
            if completed_turn_id != turn_id:
                continue
            inner = payload.get("payload", payload)
            if not isinstance(inner, dict) or "exited" not in inner:
                continue
            if inner.get("exited") != 0:
                return False
            if submitted:
                successful = True
            else:
                pending_success = True
        return submitted and successful

    def current_declared_state_for_turn(
        self, session_id: str, turn_id: str
    ) -> str | None:
        """Return the current declaration only when it belongs to ``turn_id``.

        ``harness_worker_states`` is deliberately a one-row current projection:
        an intervening input replaces a previous ``done`` declaration with
        ``working``, and a later blocked or approval declaration replaces it
        again.  The continuity inbox is not suitable for this decision because
        its recovery page is bounded and oldest-first.  Bind the projection
        back to the exact submitted input and the event that produced it before
        allowing it to affect a deferred coordinator transition.
        """
        from drover.server.harness.worker_state import _message_text, parse_state_line

        with self._connect() as con:
            rows = _rows(
                con,
                """SELECT event_id, event_type FROM harness_events
                WHERE session_id = ? AND event_type IN ('user_input', 'assistant_output')
                ORDER BY created_at, COALESCE(seq, 0), event_id""",
                [session_id],
            )
            payloads = self._event_payloads(
                con, [str(row.get("event_id") or "") for row in rows]
            )
            state_rows = _rows(
                con,
                """SELECT state, declared, source_event_id
                FROM harness_worker_states WHERE session_id = ?""",
                [session_id],
            )

        if len(state_rows) != 1:
            return None
        state_row = state_rows[0]
        state = state_row.get("state")
        declared = state_row.get("declared")
        source_event_id = state_row.get("source_event_id")
        if (
            not declared
            or not isinstance(state, str)
            or not isinstance(source_event_id, str)
        ):
            return None

        submitted_at = None
        source_at = None
        source_payload: dict[str, Any] | None = None
        for index, event in enumerate(rows):
            event_id = str(event.get("event_id") or "")
            event_type = event.get("event_type")
            try:
                payload = json.loads(payloads.get(event_id) or "{}")
            except (TypeError, ValueError):
                return None
            if not isinstance(payload, dict):
                return None
            if event_type == "user_input":
                if submitted_at is not None:
                    # A later turn (including a duplicate delivery that could
                    # still be active) closes this turn's authority window.
                    return None
                if payload.get("turn_id") == turn_id:
                    submitted_at = index
                continue
            if event_id == source_event_id:
                source_at = index
                source_payload = payload

        if submitted_at is None or source_at is None or source_at <= submitted_at:
            return None
        parsed = parse_state_line(_message_text(source_payload or {}))
        if not parsed or parsed.get("state") != state:
            return None
        return state

    def current_successfully_completed_resumable_turn_id(
        self, session_id: str, *, harness: str
    ) -> str | None:
        """Return one current, successful structured turn without borrowing history.

        A work-coordinator session may be resumed after its original launch
        turn.  The coordinator still owns the signed *session* and run, while
        the resumed input has a newly assigned turn ID.  This reader selects
        only the latest durable input, then reuses the strict resumable reader
        and current worker-state projection for that exact ID.  It never
        promotes an older successful turn after a later input, error, blocked
        report, or approval report.

        This is deliberately a narrow reader for a caller that has already
        authenticated the coordinator session/run binding.  It does not
        change the exact-turn contract of
        :meth:`has_successfully_completed_turn`.
        """
        if harness not in {"codex", "claude-code"}:
            return None
        with self._connect() as con:
            rows = con.execute(
                """SELECT event_id FROM harness_events
                WHERE session_id = ? AND event_type = 'user_input'
                ORDER BY created_at DESC, COALESCE(seq, 0) DESC, event_id DESC
                LIMIT 1""",
                [session_id],
            ).fetchall()
            payloads = self._event_payloads(con, [str(row[0]) for row in rows])
        if len(rows) != 1:
            return None
        try:
            payload = json.loads(payloads.get(str(rows[0][0])) or "{}")
        except (TypeError, ValueError):
            return None
        turn_id = payload.get("turn_id") if isinstance(payload, dict) else None
        if not isinstance(turn_id, str) or not turn_id:
            return None
        if not self.has_successfully_completed_resumable_turn(
            session_id, turn_id, harness=harness
        ):
            return None
        if self.current_declared_state_for_turn(session_id, turn_id) != "done":
            return None
        return turn_id

    def has_successfully_completed_resumable_turn(
        self, session_id: str, turn_id: str, *, harness: str
    ) -> bool:
        """Read a completed turn from an otherwise resumable structured session.

        This deliberately does not relax :meth:`has_successfully_completed_turn`.
        A completed session keeps its legacy ``exited == 0`` contract.  A live
        Codex session has that same correlated exit shape, while Claude's
        persistent protocol emits an uncorrelated result envelope.  The latter
        is accepted only in the exact input window and only for the complete
        success result emitted by the supported Claude driver.
        """
        return (
            self.successfully_completed_resumable_turn_at(
                session_id, turn_id, harness=harness
            )
            is not None
        )

    def successfully_completed_resumable_turn_at(
        self, session_id: str, turn_id: str, *, harness: str
    ) -> datetime | None:
        """Return the exact successful resumable turn's durable event time.

        The timestamp is the terminal event for this exact input, never the
        mutable session activity projection. A later input, error, or status
        closes the authority window exactly as the boolean reader does.
        """
        if harness not in {"codex", "claude-code"}:
            return None
        with self._connect() as con:
            rows = con.execute(
                """SELECT event_id, event_type, created_at FROM harness_events
                WHERE session_id = ? AND event_type IN ('user_input', 'status', 'error')
                ORDER BY created_at, COALESCE(seq, 0), event_id""",
                [session_id],
            ).fetchall()
            payloads = self._event_payloads(con, [str(row[0]) for row in rows])

        submitted = False
        settled_at = None
        for event_id, event_type, created_at in rows:
            try:
                payload = json.loads(payloads.get(str(event_id)) or "{}")
            except (TypeError, ValueError):
                return None
            if not isinstance(payload, dict):
                return None
            if event_type == "user_input":
                submitted_turn_id = payload.get("turn_id")
                if submitted:
                    # A later durable input means work could be queued or in
                    # flight.  Even a duplicate is ambiguous in this recovery
                    # reader and must not borrow the earlier result.
                    return None
                submitted = submitted_turn_id == turn_id
                continue
            if not submitted:
                continue
            if event_type == "error":
                return None
            if settled_at is not None:
                # The terminal result must be the final durable status in its
                # input window; later status is not evidence of an idle turn.
                return None
            if self._is_resumable_turn_success(payload, turn_id, harness=harness):
                settled_at = created_at if isinstance(created_at, datetime) else None
                continue
            if self._is_resumable_turn_failure(payload, turn_id, harness=harness):
                return None
        return settled_at if submitted else None

    @staticmethod
    def _is_resumable_turn_success(
        payload: dict[str, Any], turn_id: str, *, harness: str
    ) -> bool:
        """Recognize only a driver-provided terminal success envelope."""
        inner = payload.get("payload")
        if not isinstance(inner, dict):
            return False
        completed_turn_id = _completion_turn_id(payload)
        if completed_turn_id is not None:
            exited = inner.get("exited")
            return (
                completed_turn_id == turn_id
                and isinstance(exited, int)
                and not isinstance(exited, bool)
                and exited == 0
            )
        if harness != "claude-code":
            return False
        result = inner.get("result")
        return (
            payload.get("type") == "status"
            and payload.get("role") == "system"
            and payload.get("turn_id") is None
            and inner.get("turn_complete") is True
            and inner.get("awaiting") == "input"
            and isinstance(result, dict)
            and result.get("type") == "result"
            and result.get("is_error") is False
            and result.get("subtype") == "success"
            and result.get("terminal_reason") == "completed"
            and isinstance(result.get("queued_turn_count"), int)
            and not isinstance(result.get("queued_turn_count"), bool)
            and result.get("queued_turn_count") == 0
        )

    @staticmethod
    def _is_resumable_turn_failure(
        payload: dict[str, Any], turn_id: str, *, harness: str
    ) -> bool:
        """Fence a known failure or another turn's terminal status."""
        inner = payload.get("payload")
        if not isinstance(inner, dict):
            return False
        completed_turn_id = _completion_turn_id(payload)
        if completed_turn_id is not None:
            if completed_turn_id != turn_id:
                return True
            exited = inner.get("exited")
            return not (
                isinstance(exited, int) and not isinstance(exited, bool) and exited == 0
            )
        if harness != "claude-code" or inner.get("turn_complete") is not True:
            return False
        result = inner.get("result")
        return not (
            payload.get("type") == "status"
            and payload.get("role") == "system"
            and payload.get("turn_id") is None
            and inner.get("awaiting") == "input"
            and isinstance(result, dict)
            and result.get("type") == "result"
            and result.get("is_error") is False
            and result.get("subtype") == "success"
            and result.get("terminal_reason") == "completed"
            and isinstance(result.get("queued_turn_count"), int)
            and not isinstance(result.get("queued_turn_count"), bool)
            and result.get("queued_turn_count") == 0
        )

    def owner_turn_failure_category(self, session_id: str, turn_id: str) -> str | None:
        """Return a bounded structured infrastructure category for one turn.

        Only a persisted tool-result category qualifies.  Legacy events may
        use the exact daemon JSON response or complete HTTP authentication
        response as compatibility shapes; prose, assistant output, and
        arbitrary tool output are never interpreted.
        """
        with self._connect() as con:
            rows = con.execute(
                """SELECT event_id, event_type, content_preview
                     FROM harness_events
                    WHERE session_id = ?
                      AND event_type IN ('user_input', 'tool_result')
                 ORDER BY created_at, COALESCE(seq, 0), event_id""",
                [session_id],
            ).fetchall()
            payloads = self._event_payloads(con, [str(row[0]) for row in rows])
        submitted = False
        failure_category = None
        for event_id, event_type, preview in rows:
            try:
                payload = json.loads(payloads.get(str(event_id)) or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = {}
            if event_type == "user_input":
                if submitted and (
                    not isinstance(payload, dict) or payload.get("turn_id") != turn_id
                ):
                    return None
                submitted = (
                    isinstance(payload, dict) and payload.get("turn_id") == turn_id
                )
                continue
            if not submitted or not isinstance(payload, dict):
                continue
            if payload.get("failure_category") == "authentication_required":
                failure_category = "authentication_required"
                continue
            if self._legacy_authentication_required_response(preview):
                failure_category = "authentication_required"
        return failure_category

    @staticmethod
    def _legacy_authentication_required_response(preview: Any) -> bool:
        """Recognize only retained daemon authentication-response wire shapes.

        The bare JSON branch preserves the existing compatibility for older
        structured events.  The HTTP branch requires a complete 401 JSON
        response with a verified content length and no trailing response or
        prose.  It is not a substring or generic error-text parser.
        """
        if not isinstance(preview, str) or not preview:
            return False
        try:
            return json.loads(preview) == {"error": "authentication required"}
        except (TypeError, ValueError, json.JSONDecodeError):
            pass

        # ``content_preview`` is the retained, terminal-safe projection. It
        # removes carriage returns and blank lines, including HTTP's header
        # separator, so this validates its one-line-per-header form rather
        # than reopening an unbounded raw tool payload.
        lines = preview.splitlines()
        if not lines or lines[0] not in {
            "HTTP/1.0 401 Unauthorized",
            "HTTP/1.1 401 Unauthorized",
        }:
            return False
        if len(lines) < 3:
            return False
        body = lines[-1]
        headers: dict[str, str] = {}
        allowed_headers = {
            "cache-control",
            "connection",
            "content-length",
            "content-type",
            "date",
            "expires",
            "pragma",
            "server",
            "vary",
        }
        for line in lines[1:-1]:
            name, separator, value = line.partition(":")
            name = name.lower()
            if (
                not separator
                or not name
                or name not in allowed_headers
                or name in headers
            ):
                return False
            headers[name] = value.strip()
        if headers.get("content-type") != "application/json":
            return False
        length = headers.get("content-length")
        if length is None or not length.isascii() or not length.isdecimal():
            return False
        # The projection strips a single final newline from the body. Accept
        # only the visible JSON size or that size plus the removed newline.
        if int(length) not in {
            len(body.encode("utf-8")),
            len(body.encode("utf-8")) + 1,
        }:
            return False
        try:
            return json.loads(body) == {"error": "authentication required"}
        except (TypeError, ValueError, json.JSONDecodeError):
            return False

    def coordinator_turn_failure_category(self, session_id: str) -> str | None:
        """Return a typed failure for the most recent coordinator turn.

        A work-coordinator session has one initial submitted turn per launch.
        Recovery may only use the same persisted tool-result category as a
        native-owner turn; assistant text is never an infrastructure signal.
        Selecting the last durable user-input id also prevents an earlier
        failed turn from rearming a session after it has received new work.
        """
        turn_ids = self.recent_user_input_turn_ids(session_id, limit=1)
        if not turn_ids:
            return None
        return self.owner_turn_failure_category(session_id, turn_ids[-1])

    def work_coordinator_expected_effect_artifact(
        self, session_id: str, run_id: str
    ) -> str | None:
        """Read the hub-signed immutable effect binding for one worker run."""
        if not session_id or not run_id:
            return None
        with self._connect() as con:
            row = con.execute(
                """SELECT expected_effect_artifact FROM factory_observer_runs
                     WHERE session_id = ? AND run_id = ?""",
                [session_id, run_id],
            ).fetchone()
        artifact = row[0] if row else None
        return artifact if isinstance(artifact, str) and artifact else None

    def work_coordinator_committed_provenance(
        self, session_id: str, run_id: str
    ) -> bool | None:
        """Read the immutable hub-signed provenance mode for one worker run."""
        if not session_id or not run_id:
            return None
        with self._connect() as con:
            row = con.execute(
                """SELECT committed_provenance FROM factory_observer_runs
                     WHERE session_id = ? AND run_id = ?""",
                [session_id, run_id],
            ).fetchone()
        return row[0] if row is not None and isinstance(row[0], bool) else None

    def work_coordinator_m2_ack_pending(
        self, session_id: str, run_id: str
    ) -> bool | None:
        """Read the immutable hub-signed M2 handoff selection for one worker run."""
        if not session_id or not run_id:
            return None
        with self._connect() as con:
            row = con.execute(
                """SELECT m2_ack_pending FROM factory_observer_runs
                     WHERE session_id = ? AND run_id = ?""",
                [session_id, run_id],
            ).fetchone()
        return row[0] if row is not None and isinstance(row[0], bool) else None

    def completed_turn_kinds(self, session_ids: list[str]) -> dict[str, str]:
        """Classify idle turns without changing the session's resumable state.

        Rank lightweight event IDs first, then fetch a payload only when the
        winning event is a status.  A later typed input or approval supersedes
        a terminal classification.  Historical Codex ``commands_changed``
        records were stored as status events, despite being protocol metadata;
        keep them out of this state decision without opening their payloads.
        Callers pass only sessions currently awaiting input.
        """
        if not session_ids:
            return {}
        placeholders = ", ".join("?" for _ in session_ids)
        with self._connect() as con:
            rows = con.execute(
                f"""SELECT session_id, event_id, event_type FROM (
                    SELECT session_id, event_id, event_type,
                           ROW_NUMBER() OVER (PARTITION BY session_id
                               ORDER BY COALESCE(seq, 0) DESC, created_at DESC, event_id DESC) AS rank
                    FROM harness_events
                    WHERE session_id IN ({placeholders})
                      AND event_type IN ('status', 'user_input', 'approval_prompt', 'approval_response')
                      AND (
                        event_type <> 'status'
                        OR lower(COALESCE(content_preview, '')) <> 'commands_changed'
                      )
                ) latest WHERE rank = 1""",
                session_ids,
            ).fetchall()
            payloads = self._event_payloads(
                con, [str(row[1]) for row in rows if row[2] == "status"]
            )
        kinds = {}
        for session_id, event_id, event_type in rows:
            if event_type != "status":
                continue
            payload = json.loads(payloads.get(str(event_id)) or "{}")
            inner = payload.get("payload", payload)
            if isinstance(inner, dict) and (
                inner.get("turn_complete") is True or "exited" in inner
            ):
                result = inner.get("result") or {}
                is_error = bool(result.get("is_error") or inner.get("exited", 0) != 0)
                kinds[session_id] = "failed" if is_error else "finished"
        return kinds

    def latest_session_previews(self, session_ids: list[str]) -> dict[str, str]:
        """The preview line for each session, cheapest source first.

        `payload_json` is deliberately absent from the candidate window.
        `harness_events` has no index on `session_id`, so that window is a
        full scan, and `payload_json` is the largest column in the store:
        carrying it made every fleet listing read it from disk while holding
        the control-plane lock. On 2026-09-19 that left 72 threads queued on
        the lock and `/harness` answering 503 for eight minutes (drover#331).
        Almost every row has a usable `content_preview`; the few that do not
        get one narrow follow-up query keyed on `event_id`.
        """
        session_ids = [session_id for session_id in session_ids if session_id]
        if not session_ids:
            return {}
        placeholders = ", ".join("?" for _ in session_ids)
        with self._connect() as con:
            if is_postgres_connection(con):
                # PostgreSQL keeps this serving projection current with the
                # event transaction.  Fleet polling therefore stays bounded
                # as history grows and never opens the payload relation unless
                # the projection itself carries no usable text.
                rows = _rows(
                    con,
                    f"""
                    SELECT session_id, event_id, event_type, content_preview
                      FROM harness_session_previews
                     WHERE session_id IN ({placeholders})
                     ORDER BY session_id
                    """,
                    session_ids,
                )
                previews: dict[str, str] = {}
                pending: list[dict[str, Any]] = []
                for row in rows:
                    stored = str(row.get("content_preview") or "").strip()
                    preview = HarnessRegistry._safe_session_preview(stored)
                    if preview:
                        previews[str(row["session_id"])] = preview
                    else:
                        pending.append(row)
                payloads = self._event_payloads(
                    con, [str(row.get("event_id") or "") for row in pending]
                )
                for row in pending:
                    session_id = str(row.get("session_id") or "")
                    preview = self._session_event_preview(
                        {
                            **row,
                            "payload_json": payloads.get(
                                str(row.get("event_id") or "")
                            ),
                        }
                    )
                    if session_id and preview:
                        previews[session_id] = preview
                return previews
            rows = _rows(
                con,
                f"""
                SELECT session_id, event_id, event_type, content_preview
                FROM (
                  SELECT session_id,
                         event_id,
                         event_type,
                         content_preview,
                         row_number() OVER (
                           PARTITION BY session_id
                           ORDER BY CASE event_type
                                      WHEN 'user_input' THEN 0
                                      WHEN 'terminal.input' THEN 1
                                      ELSE 2
                                    END,
                                    COALESCE(seq, 0) DESC,
                                    created_at DESC,
                                    event_id DESC
                         ) AS rn
                  FROM harness_events
                  WHERE session_id IN ({placeholders})
                    AND event_type IN ('user_input', 'assistant_output', 'terminal.input')
                    AND COALESCE(normalized_type, '') <> 'assistant_delta'
                )
                WHERE rn <= ?
                ORDER BY session_id, rn
                """,
                [*session_ids, _SESSION_PREVIEW_CANDIDATE_LIMIT],
            )
            previews: dict[str, str] = {}
            # Candidates whose stored preview was blank, in the same order the
            # window returned them, so the fallback picks what it always did.
            pending: list[dict[str, Any]] = []
            for row in rows:
                session_id = str(row.get("session_id") or "")
                if not session_id or session_id in previews:
                    continue
                stored = str(row.get("content_preview") or "").strip()
                if stored:
                    preview = HarnessRegistry._safe_session_preview(stored)
                    if preview:
                        previews[session_id] = preview
                        continue
                pending.append(row)
            pending = [
                row
                for row in pending
                if str(row.get("session_id") or "") not in previews
            ]
            if not pending:
                return previews
            payloads = self._event_payloads(
                con, [str(row.get("event_id") or "") for row in pending]
            )
        for row in pending:
            session_id = str(row.get("session_id") or "")
            if not session_id or session_id in previews:
                continue
            preview = self._session_event_preview(
                {**row, "payload_json": payloads.get(str(row.get("event_id") or ""))}
            )
            if preview:
                previews[session_id] = preview
        return previews

    @staticmethod
    def _event_payloads(
        con: duckdb.DuckDBPyConnection, event_ids: list[str]
    ) -> dict[str, str]:
        """`payload_json` for the handful of candidates with no preview."""
        event_ids = [event_id for event_id in event_ids if event_id]
        if not event_ids:
            return {}
        placeholders = ", ".join("?" for _ in event_ids)
        if is_postgres_connection(con):
            rows = _rows(
                con,
                f"""
                SELECT e.event_id, {event_payload_expression(con)} AS payload_json
                  FROM harness_events e {event_payload_join(con)}
                 WHERE e.event_id IN ({placeholders})
                """,
                list(event_ids),
            )
        else:
            rows = _rows(
                con,
                f"SELECT event_id, payload_json FROM harness_events "
                f"WHERE event_id IN ({placeholders})",
                list(event_ids),
            )
        return {
            str(row.get("event_id") or ""): str(row.get("payload_json") or "")
            for row in rows
        }

    def latest_live_recaps(self, session_ids: list[str]) -> dict[str, LiveRecap]:
        """Return the live phase of session memory for the requested sessions.

        ``{}`` on a DuckDB control plane, where derived memory is unavailable.
        """
        return latest_live_recaps(self.control_plane_path, session_ids)

    @staticmethod
    def _session_event_preview(row: dict[str, Any]) -> str:
        stored_preview = str(row.get("content_preview") or "").strip()
        if stored_preview:
            return HarnessRegistry._safe_session_preview(stored_preview)
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except (TypeError, ValueError):
            return ""
        if not isinstance(payload, dict):
            return ""
        for key in ("text", "content", "summary", "message", "error", "command"):
            value = payload.get(key)
            if value:
                normalized = normalize_harness_event(
                    event_type=str(row.get("event_type") or ""),
                    payload=payload,
                    content_preview=str(value),
                )
                return HarnessRegistry._safe_session_preview(
                    normalized["content_preview"]
                )
        return ""

    @staticmethod
    def _safe_session_preview(value: str) -> str:
        preview = redact_auth_text(value).strip()
        if _looks_like_traceback(preview):
            return ""
        return preview

    # Session conversation lives entirely in harness_events, for both PTY and
    # structured sessions. PTY output arrives as terminal.output events; the
    # separate transcript-chunk table it used to be duplicated into is gone
    # (the two held byte-identical text).
    _TRANSCRIPT_EVENT_ROLES = {
        "user_input": "user",
        "assistant_output": "assistant",
        "tool_action": "tool",
        "tool_result": "tool-result",
        "terminal.output": "terminal",
    }

    def transcript_text(self, session_id: str, *, limit: int = 200) -> str:
        """Best-effort readable transcript for a session.

        Returns "" when the session has no content-bearing events.
        """
        with self._connect() as con:
            if is_postgres_connection(con):
                rows = _rows(
                    con,
                    f"""
                    SELECT e.event_type, {event_payload_expression(con)} AS payload_json
                      FROM harness_events e {event_payload_join(con)}
                     WHERE e.session_id = ? AND e.event_type IN
                           ('user_input', 'assistant_output', 'tool_action',
                            'tool_result', 'terminal.output')
                       AND COALESCE(e.normalized_type, '') <> 'assistant_delta'
                     ORDER BY COALESCE(e.seq, 0), e.created_at, e.event_id
                    """,
                    [session_id],
                )
            else:
                rows = _rows(
                    con,
                    """
                    SELECT event_type, payload_json
                    FROM harness_events
                    WHERE session_id = ? AND event_type IN
                          ('user_input', 'assistant_output', 'tool_action',
                           'tool_result', 'terminal.output')
                      AND COALESCE(normalized_type, '') <> 'assistant_delta'
                    ORDER BY COALESCE(seq, 0), created_at, event_id
                    """,
                    [session_id],
                )
        lines: list[str] = []
        for row in rows[-limit:]:
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                continue
            text = str(payload.get("text") or "").strip()
            if not text:
                continue
            label = self._TRANSCRIPT_EVENT_ROLES.get(str(row.get("event_type")), "note")
            lines.append(f"[{label}] {text}")
        return "\n".join(lines).strip()

    def list_events_for_reconciliation(
        self,
        *,
        host_id: str | None = None,
        after_created_at: datetime | None = None,
        after_event_id: str | None = None,
        limit: int = 100,
    ) -> list[HarnessEvent]:
        """Return one durable page of structured events for reconciliation.

        The cursor is the final ``(created_at, event_id)`` pair from the prior
        page. No age window or total-row cap is applied: an old interior gap
        is still a gap, and callers page until the local ledger is exhausted.
        """
        page_limit = max(1, int(limit))
        cursor_event_id = after_event_id or ""
        after_created_at = _as_db_timestamp(after_created_at)
        with self._connect() as con:
            event_columns = _event_select_columns(con)
            payload_join = _event_read_join(con)
            rows = _rows(
                con,
                f"""
                SELECT {event_columns}
                FROM harness_events e {payload_join}
                LEFT JOIN harness_sessions s ON e.session_id = s.session_id
                WHERE (
                    e.normalized_source = 'structured'
                    OR s.mode = 'structured'
                    OR (e.seq IS NOT NULL AND e.normalized_source IS NULL)
                  )
                  AND e.reconcile_pending
                  AND e.reconciled_at IS NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM harness_event_quarantine q WHERE q.event_id = e.event_id
                  )
                  AND (CAST(? AS TEXT) IS NULL OR s.host_id IS NULL OR s.host_id = ?)
                  AND (
                    CAST(? AS TIMESTAMPTZ) IS NULL
                    OR e.created_at > ?
                    OR (e.created_at = ? AND e.event_id > ?)
                  )
                ORDER BY e.created_at ASC, e.event_id ASC
                LIMIT ?
                """,
                [
                    host_id,
                    host_id,
                    after_created_at,
                    after_created_at,
                    after_created_at,
                    cursor_event_id,
                    page_limit,
                ],
            )
        return [HarnessEvent.from_row(row) for row in rows]

    def existing_structured_event_ids(self, event_ids: list[str]) -> set[str]:
        """Return supplied event ids already in central's indexed event ledger."""
        unique_ids = list(dict.fromkeys(event_id for event_id in event_ids if event_id))
        if not unique_ids:
            return set()
        placeholders = ", ".join("?" for _ in unique_ids)
        with self._connect() as con:
            return {
                str(row[0])
                for row in con.execute(
                    "SELECT event_id FROM harness_events WHERE event_id IN ("
                    + placeholders
                    + ")",
                    unique_ids,
                ).fetchall()
            }

    def mark_events_reconciled(self, event_ids: list[str]) -> None:
        """Record the hub acknowledgement so durable replay does not re-offer it."""
        unique_ids = list(dict.fromkeys(event_id for event_id in event_ids if event_id))
        quarantined = self.quarantined_event_ids(unique_ids)
        unique_ids = [
            event_id for event_id in unique_ids if event_id not in quarantined
        ]
        if not unique_ids:
            return
        placeholders = ", ".join("?" for _ in unique_ids)
        with self._connect() as con:
            con.execute(
                "UPDATE harness_events SET reconciled_at = now(), reconcile_pending = FALSE "
                "WHERE event_id IN (" + placeholders + ") AND NOT EXISTS ("
                "SELECT 1 FROM harness_event_quarantine q "
                "WHERE q.event_id = harness_events.event_id)",
                unique_ids,
            )
        if not self.write_outbox:
            self.prune_reconciled_events()

    def quarantine_events(self, events: list[dict[str, Any]], reason: str) -> None:
        """Preserve rejected history separately from hub acknowledgements.

        The original event and payload remain durable and are never candidates
        for acknowledged-event pruning. Repeated replies are idempotent.
        """
        with self._connect() as con:
            con.executemany(
                "INSERT INTO harness_event_quarantine (event_id, session_id, reason) "
                "VALUES (?, ?, ?) ON CONFLICT (event_id) DO NOTHING",
                [[e["event_id"], e["session_id"], reason] for e in events],
            )

    def quarantined_event_ids(self, event_ids: list[str]) -> set[str]:
        if not event_ids:
            return set()
        placeholders = ", ".join("?" for _ in event_ids)
        with self._connect() as con:
            return {
                str(row[0])
                for row in con.execute(
                    "SELECT event_id FROM harness_event_quarantine WHERE event_id IN ("
                    + placeholders
                    + ")",
                    event_ids,
                ).fetchall()
            }

    def prune_reconciled_events(self, *, now: datetime | None = None) -> int:
        """Bound acknowledged host-ledger history to D3's retention policy.

        Only reconciled records are candidates: an event which has not reached
        the hub stays durable indefinitely.  Per-session rank keeps the 500
        newest acknowledgements even when they are younger than seven days.
        """
        cutoff = _as_utc_datetime(now)
        with self._connect() as con:
            cutoff = (cutoff or _now_for_connection(con)) - timedelta(days=7)
            rows = con.execute(
                """
                WITH ranked AS MATERIALIZED (
                    SELECT event_id, reconciled_at,
                           row_number() OVER (
                             PARTITION BY session_id
                             ORDER BY reconciled_at DESC, created_at DESC, event_id DESC
                           ) AS retained_rank
                      FROM harness_events
                     WHERE reconcile_pending = FALSE AND reconciled_at IS NOT NULL
                       AND NOT EXISTS (
                         SELECT 1 FROM harness_event_quarantine q
                          WHERE q.event_id = harness_events.event_id
                       )
                ), evicted AS MATERIALIZED (
                    SELECT event_id FROM ranked
                     WHERE reconciled_at < ? OR retained_rank > 500
                )
                SELECT event_id FROM evicted
                """,
                [cutoff],
            ).fetchall()
            event_ids = [str(row[0]) for row in rows]
            if not event_ids:
                return 0
            placeholders = ", ".join("?" for _ in event_ids)
            con.execute("BEGIN TRANSACTION")
            try:
                # Pre-Phase-0 host spools contain these unused duplicates.
                # Delete children first so the retention job is safe for both
                # the DuckDB compatibility schema and PostgreSQL's FK shape.
                con.execute(
                    "DELETE FROM control_outbox_batch_events WHERE event_id IN ("
                    + placeholders
                    + ")",
                    event_ids,
                )
                con.execute(
                    "DELETE FROM control_outbox_events WHERE event_id IN ("
                    + placeholders
                    + ")",
                    event_ids,
                )
                con.execute(
                    "DELETE FROM harness_event_payloads WHERE event_id IN ("
                    + placeholders
                    + ")",
                    event_ids,
                )
                con.execute(
                    "DELETE FROM harness_events WHERE event_id IN ("
                    + placeholders
                    + ")",
                    event_ids,
                )
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        return len(event_ids)

    def unknown_session_retry_expired(
        self, host_id: str, session_id: str, now: float, *, max_entries: int
    ) -> bool:
        """Persist and check the bounded unknown-session observation window."""
        with self._connect() as con:
            row = con.execute(
                "SELECT first_seen_at FROM harness_unknown_session_retries "
                "WHERE host_id = ? AND session_id = ?",
                [host_id, session_id],
            ).fetchone()
            if row is None:
                count = con.execute(
                    "SELECT count(*) FROM harness_unknown_session_retries"
                ).fetchone()[0]
                if int(count) >= max_entries:
                    oldest = con.execute(
                        "SELECT host_id, session_id FROM harness_unknown_session_retries "
                        "ORDER BY first_seen_at, host_id, session_id LIMIT 1"
                    ).fetchone()
                    if oldest is not None:
                        con.execute(
                            "DELETE FROM harness_unknown_session_retries "
                            "WHERE host_id = ? AND session_id = ?",
                            oldest,
                        )
                con.execute(
                    "INSERT INTO harness_unknown_session_retries "
                    "(host_id, session_id, first_seen_at) VALUES (?, ?, ?) "
                    "ON CONFLICT (host_id, session_id) DO NOTHING",
                    [host_id, session_id, now],
                )
                row = con.execute(
                    "SELECT first_seen_at FROM harness_unknown_session_retries "
                    "WHERE host_id = ? AND session_id = ?",
                    [host_id, session_id],
                ).fetchone()
        if row is None:
            return False
        return now - float(row[0]) >= UNKNOWN_SESSION_RETRY_WINDOW_SECONDS

    def forget_unknown_session_retry(self, host_id: str, session_id: str) -> None:
        with self._connect() as con:
            con.execute(
                "DELETE FROM harness_unknown_session_retries "
                "WHERE host_id = ? AND session_id = ?",
                [host_id, session_id],
            )

    def reconcile_unsent_events(
        self,
        pusher: Any,
        *,
        host_id: str | None = None,
        batch_size: int = 100,
    ) -> int | None:
        """Helper to reconcile unsent events to central via pusher."""
        from drover.server.harness.structured.pusher import reconcile_unsent_events

        return reconcile_unsent_events(
            self,
            pusher,
            host_id=host_id,
            batch_size=batch_size,
        )
