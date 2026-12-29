"""drover-server HTTP entry point: routing, auth gate, and the WS terminal proxy.

Business logic lives on MetricsCollector in drover.server.metrics; this module
is the thin HTTP shim around it.
"""

from __future__ import annotations

import contextlib
import gzip
import hmac
import json
import logging
import os
import queue
import select
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, unquote_to_bytes, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from drover.server.analytics_boundary import (
    ANALYTICS_ADMISSION_WAIT_SECONDS,
    ANALYTICS_METRICS_CONCURRENCY,
    ANALYTICS_MUTATION_CONCURRENCY,
    ANALYTICS_UNAVAILABLE_BODY,
    ANALYTICS_UNAVAILABLE_HEADERS,
    HOST_BRIDGE_RELAY_NOT_ATTACHED_BODY,
    AnalyticsBoundaryClient,
    AnalyticsBoundaryRequestInvalid,
    AnalyticsBoundaryUnavailable,
    BoundaryResponse,
    analytics_request_lane,
)
from drover.server.db import (
    AnalyticalStoreBusy,
    AnalyticalStoreUnavailable,
    analytical_store_health,
    control_plane_checkpoint_health,
    require_analytical_store,
)
from drover.server.harness.capabilities import unique_capability_keys
from drover.server.harness.model_catalog.models import MAX_ID_LENGTH
from drover.server.harness.registry import (
    UNKNOWN_SESSION_RETRY_WINDOW_SECONDS,
    HarnessRegistry,
)
from drover.server.harness.relay_protocol import (
    RELAY_CONTROL_FRAME_BYTES,
    RelayProtocolError,
    parse_frame,
)
from drover.server.harness.websocket import (
    OPCODE_CLOSE,
    OPCODE_PING,
    OPCODE_PONG,
    OPCODE_TEXT,
    WebSocketClosed,
    accept_key,
    client_handshake,
    client_send_json,
    recv_frame,
    recv_json,
    send_close,
    send_frame,
    send_json,
)
from drover.server.push import push_available
from drover.server.release_identity import load_release_identity
from drover.server.web.auth import (
    DISABLED,
    AuthSettings,
    bearer_credential,
    credential_allows_request,
    credential_matches_host,
    credential_principal,
    request_authorized,
    session_cookie_value,
    token_matches,
)
from drover.server.web.listener import DroverHTTPServer, ResilientListener
from drover.server.web.pairing import PairingCodes, ThrottledSource, UnknownCode
from drover.server.web.ui import load_client_asset, load_page

if TYPE_CHECKING:
    from drover.server.harness.models import HarnessHost
    from drover.server.metrics import MetricsCollector
    from drover.server.relay_manager import RelayManager

log = logging.getLogger("drover.metrics")

# Event timestamps can predate registration by years during replay. Only
# elapsed hub-observed retries can establish a missing session as an orphan.
_UNKNOWN_SESSION_RETRY_WINDOW_SECONDS = UNKNOWN_SESSION_RETRY_WINDOW_SECONDS
_MAX_UNKNOWN_SESSION_RETRIES = 4096
# ``EventPusher`` retries ownership races, so one malformed or unusually large
# replay can otherwise make the hub retain its raw bytes, decoded text, and
# JSON object graph at once.  Keep enough room for a normal 100-event
# reconciliation page while rejecting it before ``rfile.read()`` allocates.
MAX_HARNESS_EVENT_REQUEST_BYTES = 16 * 1024 * 1024
_ownership_retry_clock = time.time


class _UnknownSessionRetries:
    """Bounded, host-scoped observation window, shared by request threads.

    The central control store persists the production window, so a hub restart
    cannot indefinitely extend a missing session's retry period.  The optional
    in-memory mode exists only for focused unit tests.
    """

    def __init__(self, registry: HarnessRegistry | None = None) -> None:
        self._registry = registry
        self._first_seen: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()

    def expired(self, host_id: str, session_id: str) -> bool:
        key = (host_id, session_id)
        now = _ownership_retry_clock()
        if self._registry is not None:
            return self._registry.unknown_session_retry_expired(
                host_id, session_id, now, max_entries=_MAX_UNKNOWN_SESSION_RETRIES
            )
        with self._lock:
            if key not in self._first_seen:
                if len(self._first_seen) >= _MAX_UNKNOWN_SESSION_RETRIES:
                    self._first_seen.pop(next(iter(self._first_seen)))
                self._first_seen[key] = now
                return False
            return now - self._first_seen[key] >= _UNKNOWN_SESSION_RETRY_WINDOW_SECONDS

    def forget(self, host_id: str, session_id: str) -> None:
        if self._registry is not None:
            self._registry.forget_unknown_session_retry(host_id, session_id)
            return
        with self._lock:
            self._first_seen.pop((host_id, session_id), None)


# /auth/pair is the one public write in the system: a device that has no
# credential yet is exactly the caller it exists for. It is hardened inside
# _redeem_pairing_code (single-use codes, TTL, per-source throttle) rather
# than by this gate.
_PUBLIC_PATHS = {
    "/healthz",
    "/readyz",
    "/auth/login",
    "/auth/pair",
    "/harness/probe",
    "/integrations/github/webhook",
}

# The initial shell has no inline code or remote resources. Keep the hub's
# trust boundary explicit before P1 adds Markdown, attachments or terminals.
_WEB_CLIENT_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self' blob: data:; font-src 'self'; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)

# Total budget for a spoke to send its hello after the 101, across every
# frame it sends -- not per recv. See _accept_relay_websocket.
RELAY_HELLO_TIMEOUT_S = 10.0
# Mirror records buffered for one terminal attach before the newest are
# dropped. Generous, because the worker below amortizes a whole backlog into a
# single DuckDB window: filling this means the database has been unavailable
# for a long time, not that a burst arrived.
MIRROR_QUEUE_MAX = 2048
# Cap on one batched write, so a huge backlog is drained in several bounded
# windows rather than one that holds the connect lock for seconds.
MIRROR_BATCH_MAX = 128
MIRROR_WRITE_ATTEMPTS = 3
# Teardown drain budget for a closing relay terminal channel. Both bounds are
# safety rails, not the expected path: the drain stops as soon as the channel
# has nothing buffered, which is immediately in the common case. They exist
# because teardown runs on a request-handler thread that a still-chattering
# peer must not be able to hold open.
MIRROR_DRAIN_MAX = 256
MIRROR_DRAIN_SECONDS = 2.0
_MESSAGE_PAGE_DEFAULT = 200
_MESSAGE_PAGE_MAX = 500
# The app-facing stream polls the durable registry. Keep its bounded wait
# below the structured pusher's live batch window so it does not add a visible
# one-second cadence after central has accepted a delta.
_SESSION_STREAM_POLL_INTERVAL_S = 0.2
_HISTORY_PATH = "/sessions/history"
_GZIP_MIN_BYTES = 1024


@dataclass(frozen=True)
class MessagePageQuery:
    after_seq: int | None
    before_seq: int | None
    through_seq: int | None
    limit: int | None


def _parse_optional_nonnegative_int(
    params: dict[str, list[str]], name: str
) -> int | None:
    values = params.get(name)
    if not values:
        return None
    if len(values) != 1:
        raise ValueError(f"{name} must appear once")
    try:
        value = int(values[0])
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < 0:
        raise ValueError(f"{name} must be nonnegative")
    return value


def _archived_limit_kwargs(params: dict[str, list[str]]) -> dict[str, int]:
    """Read ``?archived=N`` for a fleet render, or nothing if absent.

    Returning an empty dict rather than a default keeps "caller said nothing"
    distinct from "caller asked for the same number the default happens to
    be" -- only the former may be served from the shared render cache.

    A malformed or out-of-range value is clamped rather than rejected: this
    sits on the 5s poll path, and failing a whole fleet render over a stray
    query string would turn a cosmetic mistake into an outage.
    """
    from drover.server.metrics import MAX_ARCHIVED_SESSION_LIMIT

    raw = params.get("archived")
    if not raw:
        return {}
    try:
        value = int(raw[0])
    except (TypeError, ValueError):
        return {}
    return {"archived_limit": max(0, min(value, MAX_ARCHIVED_SESSION_LIMIT))}


def _parse_message_page_query(params: dict[str, list[str]]) -> MessagePageQuery:
    query = MessagePageQuery(
        after_seq=_parse_optional_nonnegative_int(params, "after_seq"),
        before_seq=_parse_optional_nonnegative_int(params, "before_seq"),
        through_seq=_parse_optional_nonnegative_int(params, "through_seq"),
        limit=_parse_optional_nonnegative_int(params, "limit"),
    )
    if query.after_seq is not None and query.before_seq is not None:
        raise ValueError("after_seq and before_seq are mutually exclusive")
    if query.through_seq is not None and query.after_seq is None:
        raise ValueError("through_seq requires after_seq")
    if (
        query.through_seq is not None
        and query.after_seq is not None
        and query.through_seq < query.after_seq
    ):
        raise ValueError("through_seq must not precede after_seq")
    if query.limit == 0 or (
        query.limit is not None and query.limit > _MESSAGE_PAGE_MAX
    ):
        raise ValueError(f"limit must be between 1 and {_MESSAGE_PAGE_MAX}")
    return query


_COCKPIT_QUERY_FIELDS = frozenset(
    {
        "days",
        "host_id",
        "harness",
        "provider",
        "model",
        "project_key",
        "limit",
        "metric",
        "project_cursor",
        "harness_cursor",
        "host_cursor",
        "model_cursor",
        "include_provider_capacity",
    }
)


def _parse_cockpit_query(query: str):
    """Parse only the bounded, documented cockpit filter surface."""
    from drover.server.cockpit.analytics import AnalyticsFilters

    params = parse_qs(query, keep_blank_values=True)
    unknown = sorted(set(params) - _COCKPIT_QUERY_FIELDS)
    if unknown:
        raise ValueError(f"unsupported query field: {unknown[0]}")
    values: dict[str, Any] = {}
    for name, entries in params.items():
        if len(entries) != 1:
            raise ValueError(f"{name} must appear once")
        value = entries[0].strip()
        if not value:
            raise ValueError(f"{name} must not be empty")
        max_length = 2048 if name.endswith("_cursor") else 256
        if len(value) > max_length:
            raise ValueError(f"{name} is too long")
        values[name] = value
    for numeric in ("days", "limit"):
        if numeric not in values:
            continue
        try:
            values[numeric] = int(values[numeric])
        except ValueError as exc:
            raise ValueError(f"{numeric} must be an integer") from exc
    if "include_provider_capacity" in values:
        value = values["include_provider_capacity"]
        if value not in {"true", "false"}:
            raise ValueError("include_provider_capacity must be true or false")
        values["include_provider_capacity"] = value == "true"
    return AnalyticsFilters(**values)


_PROJECT_ACTIVITY_QUERY_FIELDS = frozenset({"project", "days", "limit"})


def _parse_project_activity_query(query: str) -> dict[str, Any]:
    """``project`` (owner/name), ``days`` (1-30) and ``limit`` (1-200)."""
    from drover.server.project_activity import MAX_DAYS, MAX_SESSIONS

    params = parse_qs(query, keep_blank_values=True)
    unknown = sorted(set(params) - _PROJECT_ACTIVITY_QUERY_FIELDS)
    if unknown:
        raise ValueError(f"unsupported query field: {unknown[0]}")
    values: dict[str, Any] = {"project_key": None, "days": 7, "limit": 50}
    for name, entries in params.items():
        if len(entries) != 1:
            raise ValueError(f"{name} must appear once")
        value = entries[0].strip()
        if not value or len(value) > 256:
            raise ValueError(f"{name} must be 1-256 characters")
        if name == "project":
            values["project_key"] = value
            continue
        try:
            number = int(value)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer") from exc
        upper = MAX_DAYS if name == "days" else MAX_SESSIONS
        if not 1 <= number <= upper:
            raise ValueError(f"{name} must be within [1, {upper}]")
        values[name] = number
    return values


def _render_project_activity(collector: Any, query: str) -> tuple[int, str]:
    try:
        values = _parse_project_activity_query(query)
    except ValueError as exc:
        return 400, json.dumps({"error": str(exc)}) + "\n"
    return collector.render_project_activity_json(**values)


_INSIGHT_QUERY_FIELDS = frozenset(
    {
        "state",
        "severity",
        "confidence",
        "analyzer_class",
        "host",
        "harness",
        "target_type",
        "target_id",
        "cursor",
        "limit",
    }
)


def _parse_insight_query(query: str):
    from drover.server.advisory.service import InsightFilters

    params = parse_qs(query, keep_blank_values=True)
    unknown = sorted(set(params) - _INSIGHT_QUERY_FIELDS)
    if unknown:
        raise ValueError(f"unsupported query field: {unknown[0]}")
    values: dict[str, Any] = {}
    for name, entries in params.items():
        if len(entries) != 1:
            raise ValueError(f"{name} must appear once")
        value = entries[0].strip()
        if not value:
            raise ValueError(f"{name} must not be empty")
        if len(value) > 512:
            raise ValueError(f"{name} is too long")
        values[name] = value
    if "limit" in values:
        try:
            values["limit"] = int(values["limit"])
        except ValueError as exc:
            raise ValueError("limit must be an integer") from exc
    return InsightFilters(**values)


def _parse_insight_route(path: str) -> tuple[str, str | None] | None:
    parts = path.strip("/").split("/")
    if len(parts) not in {2, 3} or parts[0] != "insights":
        return None
    finding_id = unquote(parts[1])
    action = parts[2] if len(parts) == 3 else None
    return finding_id, action


def _parse_insight_check_status_route(path: str) -> tuple[str, str] | None:
    parts = path.strip("/").split("/")
    if len(parts) != 4 or parts[0] != "insights" or parts[2] != "checks":
        return None
    return unquote(parts[1]), unquote(parts[3])


def _harness_event_record(session_id: str, message: object) -> dict[str, Any] | None:
    """Extract the mirrorable event out of a terminal message, or ``None``.

    Pure and cheap on purpose: terminal forwarding threads run this inline and
    hands the result to a worker, so nothing that touches the database may
    happen here.
    """
    from drover.server.metrics import _optional_str, _parse_event_timestamp

    if not isinstance(message, dict) or message.get("type") != "event":
        return None
    event = message.get("event")
    if not isinstance(event, dict):
        return None
    event_id = str(event.get("event_id") or "").strip()
    event_type = str(event.get("event_type") or "").strip()
    if not event_id or not event_type:
        return None
    payload = event.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    return {
        "event_id": event_id,
        "session_id": session_id,
        "event_type": event_type,
        "payload": payload,
        "normalized_type": _optional_str(event.get("normalized_type")),
        "normalized_source": _optional_str(event.get("normalized_source")),
        "content_preview": _optional_str(event.get("content_preview")),
        "created_at": _parse_event_timestamp(event.get("created_at")),
    }


def _harness_event_frame_record(session_id: str, frame: Any) -> dict[str, Any] | None:
    """Extract a mirror record from a raw direct-terminal WebSocket frame."""
    if frame.opcode != OPCODE_TEXT:
        return None
    try:
        message = json.loads(frame.payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return _harness_event_record(session_id, message)


def _drain_channel_into_mirror(
    channel: Any, session_id: str, mirror: "_EventMirror"
) -> int:
    """Rescue events still buffered on a terminal channel that is closing.

    harnessd deliberately sends a PTY read's raw ``output`` frame *before*
    the ``terminal.output`` event frame that records it ("echo first — wire
    delivery never waits on registry bookkeeping"), so the trailing event
    frame is the single most likely thing to be in flight at any detach.

    The forwarding loop exits the instant the app side goes away: the reader
    thread sets ``stop`` and ``channel_to_browser`` returns from the top of
    its ``while``, without reading what the channel already has. Closing the
    channel then discarded it -- events harnessd had already generated,
    assigned an ``event_id``, and durably recorded in its own registry, gone
    from the hub's copy forever and with nothing counting them. Detaching
    promptly after output is the normal client behaviour, so this was a
    routine gap in the hub's event log, not a rare race.

    Draining is safe precisely because mirroring is idempotent on
    ``event_id`` (see ``append_events_if_new``): re-offering a record the
    loop already handled costs a skipped insert, never a duplicate.

    Returns the number of mirrorable records rescued.
    """
    rescued = 0
    deadline = time.monotonic() + MIRROR_DRAIN_SECONDS
    while rescued < MIRROR_DRAIN_MAX and time.monotonic() < deadline:
        try:
            message = channel.recv(timeout_s=0.05)
        except Exception:  # noqa: BLE001 - teardown must never raise
            break
        if message is None:
            # Nothing buffered: the backlog is drained (or the channel is
            # already closed). Either way there is nothing left to rescue.
            break
        record = _harness_event_record(session_id, message)
        if record is not None:
            mirror.offer(record)
            rescued += 1
    if rescued:
        log.debug(
            "rescued %d harness event(s) from closing terminal channel for %s",
            rescued,
            session_id,
        )
    return rescued


def _drain_socket_into_mirror(
    upstream: socket.socket, session_id: str, mirror: "_EventMirror"
) -> int:
    """Rescue event frames buffered on a closing direct terminal socket."""
    rescued = 0
    deadline = time.monotonic() + MIRROR_DRAIN_SECONDS
    upstream.settimeout(0.05)
    while rescued < MIRROR_DRAIN_MAX and time.monotonic() < deadline:
        try:
            frame = recv_frame(upstream)
        except Exception:  # noqa: BLE001 - teardown must never raise
            break
        record = _harness_event_frame_record(session_id, frame)
        if record is not None:
            mirror.offer(record)
            rescued += 1
        if frame.opcode == OPCODE_CLOSE:
            break
    if rescued:
        log.debug(
            "rescued %d harness event(s) from closing direct terminal for %s",
            rescued,
            session_id,
        )
    return rescued


class _EventMirror:
    """Batching, off-thread writer for one terminal attach's events.

    Why this exists: terminal forwarding used to mirror inline, and every
    mirror opens DuckDB connections under a process-wide per-path lock that
    is contended with fleet renders and every host's event ingestion. At PTY
    output rates the drain thread could not keep up, the channel's bounded
    inbound queue overflowed, and it dropped the oldest messages -- silently
    losing *terminal output the user was watching* in order to finish a
    database write nobody was waiting on.

    So the two are decoupled: the drain thread only parses and enqueues, and
    this worker does the writing, batching whatever has piled up into one
    connection window. A failed batch stays pending while the attach is live,
    preserving order across transient outages. The queue remains bounded so a
    prolonged registry outage cannot consume unbounded memory or stall terminal
    output; overflow is counted, marked as a transcript gap when possible, and
    logged rather than blocking the interactive stream.
    """

    def __init__(self, registry: HarnessRegistry) -> None:
        self._registry = registry
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
            maxsize=MIRROR_QUEUE_MAX
        )
        self._dropped = 0
        self._drop_lock = threading.Lock()
        self._gap_counts: dict[str, int] = {}
        self._closed = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="terminal-event-mirror", daemon=True
        )
        self._thread.start()

    def offer(self, record: dict[str, Any]) -> None:
        """Never blocks: the caller is holding up a live terminal stream."""
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            self._dropped += 1
            self._note_dropped([record])
            if self._dropped == 1 or self._dropped % 1000 == 0:
                log.warning(
                    "harness event mirror dropped %d event(s): writer behind",
                    self._dropped,
                )

    def close(self) -> None:
        """Signal the worker to finish its backlog and stop.

        Not joined: the attach is over and the caller is a request handler.
        The worker is a daemon thread draining a bounded queue, so it ends on
        its own -- but the sentinel `put_nowait` is best-effort: if the queue
        is exactly full (the overload state this class exists for), it is
        dropped under `suppress(queue.Full)`. Relying on the sentinel alone
        would then park the worker forever in a blocking `get()` once it
        drains the backlog, leaking a thread and the registry it closes over
        for the life of the process. `_closed` is the guarantee: `_run`'s
        wait is bounded, and once the queue is empty and `_closed` is set it
        stops on its own even with no sentinel in sight.
        """
        self._closed.set()
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)

    def _run(self) -> None:
        pending: tuple[list[dict[str, Any]], bool] | None = None
        while True:
            if pending is None:
                batch, stopping = self._next_batch()
            else:
                batch, stopping = pending
                if self._closed.is_set():
                    self._note_dropped(batch)
                    self._flush_gap_markers()
                    pending = None
                    if stopping:
                        return
                    continue
            if batch:
                if self._write_batch(batch):
                    pending = None
                    self._flush_gap_markers()
                elif self._closed.is_set():
                    self._note_dropped(batch)
                    pending = None
                    self._flush_gap_markers()
                else:
                    # Keep the exact batch and re-offer it on a later cycle.
                    # This preserves ordering and turns a multi-second central
                    # outage into delayed history rather than missing history.
                    pending = (batch, stopping)
                    self._closed.wait(0.25)
                    continue
            if stopping:
                self._flush_gap_markers()
                return

    def _write_batch(self, batch: list[dict[str, Any]]) -> bool:
        for attempt in range(MIRROR_WRITE_ATTEMPTS):
            try:
                self._registry.append_events_if_new(batch)
                return True
            except Exception as exc:  # noqa: BLE001 - never kill the worker
                log.debug(
                    "failed to mirror %d harness event(s), attempt %d/%d: %s",
                    len(batch),
                    attempt + 1,
                    MIRROR_WRITE_ATTEMPTS,
                    exc,
                )
                if attempt + 1 < MIRROR_WRITE_ATTEMPTS:
                    time.sleep(0.05 * (attempt + 1))
        return False

    def _note_dropped(self, records: list[dict[str, Any]]) -> None:
        from drover.server.harness.daemon import record_dropped_events

        record_dropped_events(len(records))
        with self._drop_lock:
            for record in records:
                session_id = str(record.get("session_id") or "").strip()
                if session_id:
                    self._gap_counts[session_id] = (
                        self._gap_counts.get(session_id, 0) + 1
                    )

    def _flush_gap_markers(self) -> None:
        with self._drop_lock:
            pending, self._gap_counts = self._gap_counts, {}
        for session_id, count in pending.items():
            try:
                self._registry.append_event(
                    session_id=session_id,
                    event_type="transcript.gap",
                    payload={"dropped": count},
                    normalized_type="status",
                )
            except Exception as exc:  # noqa: BLE001 - best-effort gap marker
                with self._drop_lock:
                    self._gap_counts[session_id] = (
                        self._gap_counts.get(session_id, 0) + count
                    )
                log.debug(
                    "failed to record terminal mirror gap for %s: %s",
                    session_id,
                    exc,
                )

    def _next_batch(self) -> tuple[list[dict[str, Any]], bool]:
        """Block for one record, then sweep up everything already queued."""
        first = self._next_record()
        if first is None:
            return [], True
        batch = [first]
        stopping = False
        while len(batch) < MIRROR_BATCH_MAX:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                stopping = True
                break
            batch.append(item)
        return batch, stopping

    def _next_record(self) -> dict[str, Any] | None:
        """Block for the next record, waking periodically to check `_closed`.

        A plain `self._queue.get()` would hang forever if `close()`'s
        sentinel was dropped for arriving on a full queue. Polling with a
        timeout costs nothing on the common path -- every real record wakes
        this immediately -- and bounds the worst case to one poll interval
        past the backlog draining.
        """
        while True:
            try:
                return self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._closed.is_set() and self._queue.empty():
                    return None


class _BrowserSocket:
    """The app-facing websocket of a terminal proxy, with a write lock.

    Two threads write here: the forwarding thread sends terminal messages
    while the reader thread answers pings. Unsynchronized, those interleave
    mid-frame and desync the stream to the app permanently -- the exact
    hazard every other socket in this codebase is meticulous about (see the
    relay_client module docstring). It was the one socket left unguarded, and
    the trigger becomes materially more likely once this path runs through
    Tailscale Funnel: a new intermediary that has not been verified not to
    ping. The iOS client itself never sends one.

    Acquiring the lock is bounded without a timeout parameter because the
    socket carries one (``settimeout(0.25)``), so no holder can sit in
    ``sendall`` indefinitely.
    """

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._write_lock = threading.Lock()

    def send_json(self, payload: dict[str, Any]) -> None:
        with self._write_lock:
            send_json(self.sock, payload)

    def send_frame(self, opcode: int, payload: bytes = b"") -> None:
        with self._write_lock:
            send_frame(self.sock, opcode, payload)

    def send_close(self) -> None:
        with self._write_lock:
            send_close(self.sock)

    def recv_json(self) -> dict[str, Any] | None:
        """``recv_json``, except the pong goes through the write lock.

        Reads with ``recv_frame`` rather than delegating, because the module
        level ``recv_json`` answers a ping by writing unlocked -- which is the
        whole bug.
        """
        frame = recv_frame(self.sock)
        if frame.opcode == OPCODE_CLOSE:
            raise WebSocketClosed()
        if frame.opcode == OPCODE_PING:
            self.send_frame(OPCODE_PONG, frame.payload)
            return None
        if frame.opcode != OPCODE_TEXT:
            return None
        loaded = json.loads(frame.payload.decode("utf-8"))
        return loaded if isinstance(loaded, dict) else None


def _parse_host_auth_route(path: str) -> dict[str, str] | None:
    parts = [unquote(part) for part in path.strip("/").split("/") if part]
    if (
        len(parts) == 6
        and parts[:2] == ["harness", "hosts"]
        and parts[3] == "auth"
        and parts[5] in {"status", "start"}
    ):
        return {
            "host_id": parts[2],
            "harness": parts[4],
            "action": parts[5],
            "method": "GET" if parts[5] == "status" else "POST",
        }
    if (
        len(parts) == 7
        and parts[:2] == ["harness", "hosts"]
        and parts[3] == "auth"
        and parts[5] == "flows"
    ):
        return {
            "host_id": parts[2],
            "harness": parts[4],
            "flow_id": parts[6],
            "action": "flow",
            "method": "GET",
        }
    if (
        len(parts) == 8
        and parts[:2] == ["harness", "hosts"]
        and parts[3] == "auth"
        and parts[5] == "flows"
        and parts[7] == "input"
    ):
        return {
            "host_id": parts[2],
            "harness": parts[4],
            "flow_id": parts[6],
            "action": "input",
            "method": "POST",
        }
    if (
        len(parts) == 8
        and parts[:2] == ["harness", "hosts"]
        and parts[3] == "auth"
        and parts[5] == "flows"
        and parts[7] == "cancel"
    ):
        return {
            "host_id": parts[2],
            "harness": parts[4],
            "flow_id": parts[6],
            "action": "cancel",
            "method": "POST",
        }
    return None


def _parse_model_catalog_route(path: str, query: str) -> tuple[str, str, bool] | None:
    prefix = "/harness/hosts/"
    suffix = "/model-catalog"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return None
    encoded_host_id = path[len(prefix) : -len(suffix)]
    if (
        not encoded_host_id
        or "/" in encoded_host_id
        or len(encoded_host_id) > MAX_ID_LENGTH * 3
        or len(query) > 4_096
    ):
        raise ValueError("invalid model catalog route")
    _validate_percent_encoding(encoded_host_id)
    _validate_percent_encoding(query)
    try:
        host_id = unquote_to_bytes(encoded_host_id).decode("utf-8")
        params = parse_qs(
            query,
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=4,
            errors="strict",
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid model catalog route") from exc
    if not host_id or len(host_id) > MAX_ID_LENGTH:
        raise ValueError("invalid model catalog host")
    if set(params) - {"harness", "refresh"}:
        raise ValueError("unexpected model catalog query parameter")
    harness_values = params.get("harness")
    if (
        harness_values is None
        or len(harness_values) != 1
        or not harness_values[0]
        or len(harness_values[0]) > MAX_ID_LENGTH
    ):
        raise ValueError("harness must appear once")
    refresh_values = params.get("refresh")
    if refresh_values is None:
        refresh = False
    elif len(refresh_values) == 1 and refresh_values[0] in {"0", "1"}:
        refresh = refresh_values[0] == "1"
    else:
        raise ValueError("refresh must appear once and be 0 or 1")
    return host_id, harness_values[0], refresh


def _validate_percent_encoding(value: str) -> None:
    index = 0
    while index < len(value):
        if value[index] != "%":
            index += 1
            continue
        if (
            index + 2 >= len(value)
            or value[index + 1] not in "0123456789abcdefABCDEF"
            or value[index + 2] not in "0123456789abcdefABCDEF"
        ):
            raise ValueError("invalid percent encoding")
        index += 3


def _request_slots(name: str, default: int) -> threading.BoundedSemaphore:
    value = int(os.environ.get(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return threading.BoundedSemaphore(value)


def _analytical_foreground(collector: "MetricsCollector"):
    service = getattr(collector, "cockpit_service", None)
    gate = getattr(service, "maintenance_gate", None)
    return gate.foreground() if gate is not None else contextlib.nullcontext()


class _MetricsHandler(BaseHTTPRequestHandler):
    collector: "MetricsCollector"
    auth: AuthSettings = DISABLED
    pairing: PairingCodes | None = None
    analytics_boundary: AnalyticsBoundaryClient | None = None
    host_data_bridge_token: str = ""
    unknown_session_retries: _UnknownSessionRetries
    analytical_slots: threading.BoundedSemaphore
    fleet_slots: threading.BoundedSemaphore
    history_slots: threading.BoundedSemaphore
    metrics_slots: threading.BoundedSemaphore
    mutation_slots: threading.BoundedSemaphore

    def _gate(self, path: str) -> bool:
        """Authorize the request or write the refusal response.

        Returns True when handling may proceed.
        """
        if path in _PUBLIC_PATHS or not self.auth.enabled:
            return True
        credential = bearer_credential(self.auth, self.headers)
        if (
            credential is not None
            and credential.scope == "host"
            and path.startswith("/harness/hosts/")
        ):
            host_id = unquote(path.removeprefix("/harness/hosts/").split("/", 1)[0])
            if not self._authorize_host(host_id):
                return False
        if (
            credential is not None
            and credential.scope == "host"
            and path.startswith("/harness/sessions/")
        ):
            session_id = unquote(
                path.removeprefix("/harness/sessions/").split("/", 1)[0]
            )
            session = self._harness_registry().get_session(session_id)
            if not self._authorize_host(
                session.host_id if session else "", session_id=session_id
            ):
                return False
        if request_authorized(self.auth, self.headers, method=self.command, path=path):
            return True
        if path in {"/", "/ui"} or path.startswith("/ui/"):
            self.send_response(302)
            self.send_header("Location", "/auth/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(
                401, "application/json", '{"error": "authentication required"}\n'
            )
        return False

    def _authorize_host(self, host_id: str, *, session_id: str = "") -> bool:
        if not self.auth.enabled:
            return True
        credential = bearer_credential(self.auth, self.headers)
        if credential_matches_host(credential, host_id):
            return True
        reason = (
            "host credential identity mismatch"
            if credential and credential.scope == "host" and credential.host_id
            else "bound host credential required"
        )
        log.warning(
            "host authorization rejected: %s route=%s session_id=%s "
            "expected_host_id=%s credential_host_id=%s",
            reason,
            urlparse(self.path).path,
            session_id,
            host_id,
            credential.host_id if credential else "",
        )
        self._send(403, "application/json", json.dumps({"error": reason}) + "\n")
        return False

    def _operator_credential(self) -> bool:
        import hmac

        allowed = (
            self.auth.enabled
            and self.auth.legacy_token_enabled
            and self.auth.api_token
            and hmac.compare_digest(
                self.headers.get("Authorization", ""), f"Bearer {self.auth.api_token}"
            )
        )
        if not allowed:
            self._send(
                403, "application/json", '{"error": "operator scope required"}\n'
            )
        return bool(allowed)

    def _dispatch_request(self, dispatch: Callable[[], None]) -> None:
        from drover.server.runtime_observability import activity

        path = urlparse(self.path).path
        # Deliberately omit the query: it may contain an opaque cursor and is
        # unnecessary to identify the route responsible for a memory delta.
        with activity(f"{self.command} {path}", kind="request"):
            self._dispatch_request_attributed(dispatch, path)

    def _dispatch_request_attributed(
        self, dispatch: Callable[[], None], path: str
    ) -> None:
        from drover.server.metrics import HarnessRenderBusy

        # Profile bearers must pass their allowlist before any dispatch, including
        # public pairing/login routes, internal bridges and device self-revocation.
        # Those handlers can deliberately bypass the ordinary authentication gate.
        credential = (
            bearer_credential(self.auth, self.headers) if self.auth.enabled else None
        )
        if credential is not None and credential.scope == "profile":
            if not credential_allows_request(
                credential, method=self.command, path=path
            ):
                self._send(
                    401, "application/json", '{"error": "authentication required"}\n'
                )
                return
        analytical = self._is_analytics_public_path(path)
        lane = analytics_request_lane(self.command, path)
        heavy = analytical and lane == "heavy"
        slots = (
            {
                "heavy": self.analytical_slots,
                "metrics": self.metrics_slots,
                "mutation": self.mutation_slots,
            }[lane]
            if analytical
            else (
                self.fleet_slots
                if path in {"/harness", "/harness/hosts"}
                else self.history_slots if path.startswith(_HISTORY_PATH) else None
            )
        )
        # Authenticate before exposing saturation. ThreadingHTTPServer already
        # gives control requests their own threads. Only heavy requests wait
        # briefly; scrapes and user actions have separate bounded capacity.
        if slots is not None and not self._gate(path):
            return
        wait = ANALYTICS_ADMISSION_WAIT_SECONDS if heavy else 0.0
        if slots is not None and not slots.acquire(timeout=wait):
            self._send(
                503,
                "application/json",
                json.dumps(
                    {
                        "error": (
                            "analytics busy"
                            if analytical
                            else (
                                "history busy"
                                if path.startswith(_HISTORY_PATH)
                                else "fleet listing busy"
                            )
                        )
                    }
                )
                + "\n",
                extra_headers={"Retry-After": "1"},
            )
            return
        try:
            foreground = (
                _analytical_foreground(self.collector)
                if heavy and self.analytics_boundary is None
                else contextlib.nullcontext()
            )
            with foreground:
                dispatch()
        except AnalyticalStoreUnavailable:
            self._send_analytical_unavailable()
        except AnalyticalStoreBusy:
            self._send_analytical_busy()
        except HarnessRenderBusy:
            self._send(
                503,
                "application/json",
                '{"error":"fleet listing busy"}\n',
                extra_headers={"Retry-After": "2"},
            )
        finally:
            if heavy and self.analytics_boundary is None:
                from drover.server.memory import release_idle_arrow_memory

                release_idle_arrow_memory()
            if slots is not None:
                slots.release()

    def do_GET(self) -> None:  # noqa: N802 - stdlib method name
        self._dispatch_request(self._do_GET)

    def _do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/_internal/analytics/"):
            self._handle_host_data_bridge(path, parsed.query)
            return
        # The shell must be reachable before a browser has paired. This narrow
        # route runs before the general auth gate; its asset loader admits only
        # names emitted by the client build manifest, never arbitrary package
        # files. Everything else under /ui keeps the existing auth boundary.
        if path in {"/ui", "/ui/"}:
            self._send_client_asset("index.html")
            return
        if path.startswith("/ui/assets/"):
            self._send_client_asset(path.removeprefix("/ui/"))
            return
        if not self._gate(path):
            return
        if self.analytics_boundary is None and self._is_analytics_public_path(path):
            require_analytical_store(self.collector.duckdb_path)
        if path == "/auth/device/notifications":
            self._device_notification_settings()
            return
        if path == "/healthz" and parse_qs(parsed.query).get("detail") == ["1"]:
            self._send(
                200,
                "application/json",
                json.dumps(
                    {"ok": True, "lifecycle": self.collector.lifecycle_health()}
                ),
            )
            return
        if path in {"/work/list", "/work/get"}:
            args = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            for name in ("number", "limit"):
                if name in args:
                    try:
                        args[name] = int(args[name])
                    except ValueError:
                        self._send(
                            400, "application/json", '{"error":"invalid work request"}'
                        )
                        return
            self._work_tool(path.rsplit("/", 1)[1], args)
            return
        if path in {
            "/work-items",
            "/work-items/export",
            "/work-items/events",
            "/work-items/subscriptions",
        } or path.startswith("/work-items/"):
            if path == "/work-items":
                args = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                self._work_items("list", args)
            elif path == "/work-items/export":
                self._work_items("export", {})
            elif path == "/work-items/events":
                self._work_items(
                    "events", {k: v[0] for k, v in parse_qs(parsed.query).items()}
                )
            elif path == "/work-items/subscriptions":
                self._work_items("subscriptions_list", {})
            else:
                self._work_items(
                    "get", {"id": unquote(path.removeprefix("/work-items/"))}
                )
            return
        if path == "/work-queue/report":
            credential = bearer_credential(self.auth, self.headers)
            if credential is None or credential.scope != "device":
                self._send(
                    403,
                    "application/json",
                    json.dumps({"error": "paired device credential required"}),
                )
                return
            service = getattr(self.collector, "work_queue", None)
            payload = (
                service.report() if service else {"enabled": False, "shadow_mode": True}
            )
            self._send(
                200,
                "application/json",
                json.dumps(payload),
                extra_headers={"Cache-Control": "no-store"},
            )
            return
        if path == "/harness/lifecycle":
            status, body = self.collector.lifecycle_report()
            self._send(status, "application/json", body)
            return
        if path == "/profile/proposals":
            from drover.server.profile import http_actor, list_proposals

            try:
                params = parse_qs(parsed.query)
                if set(params) - {"status", "limit"} or any(
                    len(v) != 1 for v in params.values()
                ):
                    raise ValueError("invalid proposal query")
                payload = list_proposals(
                    self.collector.duckdb_path,
                    actor=http_actor(
                        self.collector.duckdb_path, self.auth, self.headers
                    ),
                    status=params.get("status", ["pending"])[0],
                    limit=int(params.get("limit", ["25"])[0]),
                )
            except PermissionError as exc:
                self._send(403, "application/json", json.dumps({"error": str(exc)}))
                return
            except ValueError as exc:
                self._send(400, "application/json", json.dumps({"error": str(exc)}))
                return
            self._send(200, "application/json", json.dumps(payload))
            return
        if path == "/profile":
            from drover.server.profile import http_actor, read_profile

            try:
                params = parse_qs(parsed.query)
                if set(params) - {"scope"} or len(params.get("scope", [])) > 1:
                    raise ValueError("unsupported profile query")
                payload = read_profile(
                    self.collector.duckdb_path,
                    params.get("scope", ["first_turn"])[0],
                    actor=http_actor(
                        self.collector.duckdb_path, self.auth, self.headers
                    ),
                )
            except ValueError as exc:
                self._send(400, "application/json", json.dumps({"error": str(exc)}))
                return
            self._send(200, "application/json", json.dumps(payload))
            return
        if path == "/healthz":
            health = analytical_store_health(self.collector.duckdb_path)
            analytical_status = str(health["status"])
            if analytical_status not in {"ok", "recovering", "failed-retrying"}:
                analytical_status = "failed-retrying"
            # Liveness stays 200 and the body stays byte-for-byte what the
            # cutover gate and smoke checks compare against; /readyz is what
            # goes red on a failing control-plane checkpoint. The header is
            # for whoever is looking at why.
            control_plane_status = str(
                control_plane_checkpoint_health(self.collector.duckdb_path)["status"]
            )
            self._send(
                200,
                "text/plain; charset=utf-8",
                f"ok\nanalytical={analytical_status}\n",
                extra_headers={
                    "X-Drover-Analytical": analytical_status,
                    "X-Drover-Control-Plane": control_plane_status,
                },
            )
            return
        if path == "/release-identity":
            try:
                identity = load_release_identity(os.environ)
            except ValueError:
                self._send(
                    503,
                    "application/json",
                    '{"error": "staging release identity unavailable"}\n',
                )
                return
            self._send(200, "application/json", json.dumps(identity.as_json()) + "\n")
            return
        if path == "/readyz":
            # Answers 503 when a store this hub serves from can no longer be
            # queried. See drover.server.readiness -- #175, where readiness
            # said ok for hours while every query failed.
            status, body = self.collector.render_readiness(
                include_detail=(
                    not self.auth.enabled or request_authorized(self.auth, self.headers)
                )
            )
            self._send(status, "application/json", body)
            return
        if path == "/auth/login":
            self._send(200, "text/html; charset=utf-8", load_page("login.html"))
            return
        if path == "/auth/credentials":
            self._list_credentials()
            return
        if path in {"/", "/ui/observatory"}:
            self._send(200, "text/html; charset=utf-8", load_page("observatory.html"))
            return
        if path == "/ui/harness":
            self._send(200, "text/html; charset=utf-8", load_page("harness.html"))
            return
        if path == "/ui/history":
            self._send(200, "text/html; charset=utf-8", load_page("history.html"))
            return
        if path in {_HISTORY_PATH, f"{_HISTORY_PATH}/facets"}:
            self._send_session_history(path, parsed.query)
            return
        if path.startswith("/ui/harness/sessions/"):
            session_id = unquote(path.removeprefix("/ui/harness/sessions/").strip("/"))
            if not session_id:
                self._send(
                    404,
                    "text/html; charset=utf-8",
                    "<!doctype html><title>Harness session not found</title>"
                    "<p>Missing harness session id.</p>"
                    '<p><a href="/ui/harness">Back to sessions</a></p>',
                )
                return
            self._send(
                200, "text/html; charset=utf-8", load_page("harness_terminal.html")
            )
            return
        if self._is_analytics_public_path(path) and self._forward_analytics(
            parsed.path, parsed.query, b""
        ):
            return
        if path == "/observability":
            self._send(200, "application/json", self.collector.render_json())
            return
        if path in {"/cockpit/overview", "/analytics"}:
            try:
                filters = _parse_cockpit_query(parsed.query)
            except ValueError as exc:
                self._send(
                    400,
                    "application/json",
                    json.dumps({"error": str(exc)}) + "\n",
                )
                return
            if path == "/cockpit/overview":
                status, body = self.collector.render_cockpit_overview_json(filters)
            else:
                status, body = self.collector.render_analytics_json(filters)
            self._send(status, "application/json", body)
            return
        if path == "/projects/activity":
            status, body = _render_project_activity(self.collector, parsed.query)
            self._send(status, "application/json", body)
            return
        if path == "/insights":
            try:
                filters = _parse_insight_query(parsed.query)
                status, body = self.collector.render_insights_json(filters)
            except ValueError as exc:
                status, body = 400, json.dumps({"error": str(exc)}) + "\n"
            self._send(status, "application/json", body)
            return
        if path == "/insights/content-analysis":
            status, body = self.collector.render_content_analysis_status_json()
            self._send(status, "application/json", body)
            return
        check_status_route = _parse_insight_check_status_route(path)
        if check_status_route is not None:
            status, body = self.collector.render_insight_check_status_json(
                *check_status_route
            )
            self._send(status, "application/json", body)
            return
        insight_route = _parse_insight_route(path)
        if insight_route and insight_route[1] is None:
            status, body = self.collector.render_insight_json(insight_route[0])
            self._send(status, "application/json", body)
            return
        if path == "/harness":
            # Imported here rather than at module scope: metrics re-exports
            # `start_metrics_server` from this module at the bottom of its own
            # file, so a top-level import would close that cycle. It was under
            # TYPE_CHECKING for that reason -- which left the name undefined at
            # runtime, so the `except` below raised NameError instead of
            # catching, and the request died with no usable answer under
            # exactly the saturation the 503 exists for (drover#372).
            from drover.server.metrics import HarnessRenderBusy

            try:
                body = self.collector.render_harness_json(
                    **_archived_limit_kwargs(parse_qs(parsed.query))
                )
            except HarnessRenderBusy:
                # Answer, rather than leave the client waiting on a server that
                # is not going to get to it. An unanswered request reads as "ask
                # again now", and that retry is what kept the hub saturated until
                # it was restarted (drover#331). A 503 with Retry-After is the
                # one response that tells the client to wait.
                self._send(
                    503,
                    "application/json",
                    json.dumps({"error": "fleet listing busy"}) + "\n",
                    extra_headers={"Retry-After": "2"},
                )
                return
            self._send(200, "application/json", body)
            return
        if path == "/harness/hosts":
            self._send(
                200,
                "application/json",
                (
                    json.dumps(
                        self.collector.harness_snapshot(
                            include_sessions=False, include_retired=True
                        ),
                        default=str,
                    )
                    + "\n"
                    if parse_qs(parsed.query).get("include_retired") == ["1"]
                    else self.collector.render_harness_json(include_sessions=False)
                ),
            )
            return
        try:
            model_catalog_route = _parse_model_catalog_route(path, parsed.query)
        except ValueError as exc:
            self._send(
                400,
                "application/json",
                json.dumps({"error": str(exc)}) + "\n",
            )
            return
        if model_catalog_route is not None:
            host_id, harness, refresh = model_catalog_route
            status, body = self.collector.proxy_harness_model_catalog(
                host_id, harness, refresh=refresh
            )
            self._send(status, "application/json", body)
            return
        auth_route = _parse_host_auth_route(path)
        if auth_route and auth_route["method"] == "GET":
            status, body = self.collector.proxy_harness_auth(
                auth_route["host_id"],
                auth_route["harness"],
                auth_route["action"],
                flow_id=auth_route.get("flow_id"),
            )
            self._send(status, "application/json", body)
            return
        if path.startswith("/harness/hosts/") and path.endswith("/fs/list"):
            if not self.auth.enabled:
                self._send(
                    401, "application/json", '{"error": "authentication required"}\n'
                )
                return
            host_id = unquote(
                path.removeprefix("/harness/hosts/").removesuffix("/fs/list").strip("/")
            )
            if not host_id or "/" in host_id:
                self._send(400, "application/json", '{"error": "invalid host_id"}\n')
                return
            params = parse_qs(parsed.query)
            status, body = self.collector.proxy_harness_fs_list(
                host_id,
                (params.get("path") or [""])[-1],
                (params.get("filter") or [""])[-1],
                (params.get("cursor") or [""])[-1],
                (params.get("limit") or ["100"])[-1],
            )
            self._send(status, "application/json", body)
            return
        if path.startswith("/harness/hosts/") and path.endswith("/fs/complete"):
            host_id = unquote(
                path.removeprefix("/harness/hosts/")
                .removesuffix("/fs/complete")
                .strip("/")
            )
            if not host_id:
                self._send(400, "application/json", '{"error": "missing host_id"}\n')
                return
            typed = parse_qs(parsed.query).get("path") or [""]
            status, body = self.collector.proxy_harness_fs_complete(host_id, typed[-1])
            self._send(status, "application/json", body)
            return
        if path.startswith("/harness/hosts/") and path.endswith("/native-sessions"):
            host_id = unquote(
                path.removeprefix("/harness/hosts/")
                .removesuffix("/native-sessions")
                .strip("/")
            )
            status, body = self.collector.proxy_harness_native_sessions(
                host_id,
                {
                    key: values[-1]
                    for key, values in parse_qs(parsed.query).items()
                    if values
                },
            )
            self._send(status, "application/json", body)
            return
        if path.startswith("/harness/sessions/") and path.endswith("/publications"):
            session_id = unquote(
                path.removeprefix("/harness/sessions/")
                .removesuffix("/publications")
                .strip("/")
            )
            status, body = self.collector.harness_publications(session_id)
            self._send(status, "application/json", body)
            return
        if path == "/harness/sessions":
            self._send(
                200,
                "application/json",
                self.collector.render_harness_json(include_hosts=False),
            )
            return
        if path == "/harness/worker-states":
            ids = [
                part
                for value in parse_qs(parsed.query).get("session_id", [])
                for part in value.split(",")
                if part.strip()
            ]
            status, body = self.collector.harness_worker_states(ids)
            self._send(status, "application/json", body)
            return
        if path == "/harness/factory-observer/continuity":
            self._factory_observer_continuity(parsed.query)
            return
        if path == "/continuity":
            self._continuity_hub(query=parsed.query)
            return
        if path == "/continuity/status":
            self._continuity_status()
            return
        if path == "/harness/relay":
            self._accept_relay_websocket()
            return
        if path.startswith("/harness/sessions/") and path.endswith("/terminal"):
            session_id = unquote(
                path.removeprefix("/harness/sessions/")
                .removesuffix("/terminal")
                .strip("/")
            )
            self._proxy_terminal_websocket(session_id)
            return
        if path.startswith("/harness/sessions/") and path.endswith(
            "/native-transcript"
        ):
            session_id = unquote(
                path.removeprefix("/harness/sessions/")
                .removesuffix("/native-transcript")
                .strip("/")
            )
            status, body = self.collector.proxy_harness_native_transcript(session_id)
            self._send(status, "application/json", body)
            return
        if path == "/integrations/github/events/stream":
            self._stream_github_signals(parse_qs(parsed.query))
            return
        if path.startswith("/harness/sessions/") and path.endswith("/stream"):
            session_id = unquote(
                path.removeprefix("/harness/sessions/").removesuffix("/stream")
            ).strip("/")
            params = parse_qs(parsed.query)
            raw_after = (params.get("after_seq") or ["0"])[0]
            try:
                after_seq = int(raw_after)
            except ValueError:
                self._send(
                    400,
                    "application/json",
                    '{"error": "after_seq must be an integer"}\n',
                )
                return
            if (self.headers.get("Upgrade") or "").lower() != "websocket":
                self._send(
                    400,
                    "application/json",
                    '{"error": "websocket upgrade required"}\n',
                )
                return
            self._stream_session_messages(session_id, after_seq=after_seq)
            return
        if path.startswith("/harness/sessions/") and path.endswith("/messages"):
            session_id = unquote(
                path.removeprefix("/harness/sessions/").removesuffix("/messages")
            ).strip("/")
            try:
                query = _parse_message_page_query(parse_qs(parsed.query))
            except ValueError as exc:
                self._send(
                    400,
                    "application/json",
                    json.dumps({"error": str(exc)}) + "\n",
                )
                return
            registry = self._harness_registry()
            compatibility_mode = (
                query.limit is None
                and query.before_seq is None
                and query.through_seq is None
            )
            if compatibility_mode:
                events = registry.list_events_after(
                    session_id,
                    query.after_seq if query.after_seq is not None else 0,
                    resolver=self._archive_resolver_for_request(),
                )
                payload = {
                    "messages": [event.wire_payload() for event in events],
                    "max_seq": registry.max_event_seq(session_id),
                }
            else:
                page = registry.list_event_page(
                    session_id,
                    after_seq=query.after_seq,
                    before_seq=query.before_seq,
                    through_seq=query.through_seq,
                    limit=query.limit or _MESSAGE_PAGE_DEFAULT,
                    resolver=self._archive_resolver_for_request(),
                )
                payload = {
                    "messages": [event.wire_payload() for event in page.events],
                    "page_min_seq": page.page_min_seq,
                    "page_max_seq": page.page_max_seq,
                    "max_seq": page.max_seq,
                    "has_older": page.has_older,
                    "has_newer": page.has_newer,
                }
            self._send(
                200,
                "application/json",
                json.dumps(payload) + "\n",
                allow_gzip=True,
                route_class="session_messages",
            )
            return
        if path.startswith("/harness/sessions/") and path.endswith("/graph"):
            session_id = unquote(
                path.removeprefix("/harness/sessions/").removesuffix("/graph")
            ).strip("/")
            status, body = self.collector.render_session_graph_json(
                session_id=session_id
            )
            self._send(status, "application/json", body)
            return
        if path.startswith("/harness/runs/") and path.endswith("/graph"):
            run_id = unquote(
                path.removeprefix("/harness/runs/").removesuffix("/graph")
            ).strip("/")
            status, body = self.collector.render_session_graph_json(run_id=run_id)
            self._send(status, "application/json", body)
            return
        if path.startswith("/harness/sessions/"):
            session_id = unquote(path.removeprefix("/harness/sessions/").strip("/"))
            status, body = self.collector.render_harness_session_json(session_id)
            self._send(status, "application/json", body)
            return
        if path == "/metrics":
            self._send(
                200,
                "text/plain; version=0.0.4; charset=utf-8",
                self.collector.render_prometheus(),
            )
            return
        self._send(404, "text/plain; charset=utf-8", "not found\n")

    def do_POST(self) -> None:  # noqa: N802 - stdlib method name
        self._dispatch_request(self._do_POST)

    def do_PATCH(self) -> None:  # noqa: N802 - stdlib method name
        self._dispatch_request(self._do_PATCH)

    def _do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if not self._gate(path):
            return
        if not path.startswith("/work-items/") or path == "/work-items/export":
            self._send(404, "application/json", '{"error":"not found"}')
            return
        body = self._read_json()
        if not isinstance(body, dict):
            self._send(400, "application/json", '{"error":"JSON object required"}')
            return
        body["id"] = unquote(path.removeprefix("/work-items/"))
        self._work_items("patch", body)

    def _do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/_internal/owner-wake/redeem":
            from drover.server.harness.owner_relay import redeem

            self.close_connection = True
            permit = None
            if (
                self.auth.enabled
                and os.getenv("DROVER_OWNER_WAKE") == "1"
                and self.client_address[0] == "127.0.0.1"
                and "Authorization" not in self.headers
                and self.path == path
                and self.headers.get_all("Content-Length") == ["128"]
                and "Transfer-Encoding" not in self.headers
                and len(self.headers.get_all("X-Drover-Wake", [])) == 1
            ):
                self.connection.settimeout(3)
                permit = redeem(
                    self.collector.duckdb_path,
                    self.rfile.read(128),
                    self.headers["X-Drover-Wake"].encode(),
                )
            self._send(200 if permit else 404, "text/plain", permit or "")
            return
        if path.startswith("/_internal/analytics/"):
            self._handle_host_data_bridge(path, parsed.query)
            return
        if path == "/integrations/github/webhook":
            self._github_webhook()
            return
        if not self._gate(path):
            return
        if path == "/work-items/subscriptions":
            try:
                content_length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                content_length = -1
            if not 0 <= content_length <= 16 * 1024:
                self.close_connection = True
                self._send(
                    400, "application/json", '{"error":"invalid subscription body"}'
                )
                return
            body = self._read_json()
            if not isinstance(body, dict):
                self._send(400, "application/json", '{"error":"JSON object required"}')
                return
            self._work_items("subscriptions_create", body)
            return
        if self.analytics_boundary is None and self._is_analytics_public_path(path):
            require_analytical_store(self.collector.duckdb_path)
        if path.startswith("/profile/"):
            self._profile_write(path)
            return
        if path == "/auth/login":
            self._handle_login()
            return
        if self.analytics_boundary is not None and self._is_analytics_public_path(path):
            body = self._read_boundary_body()
            if body is None:
                return
            if self._forward_analytics(parsed.path, parsed.query, body):
                return
        if path == "/insights/content-analysis/consent":
            body = self._read_json()
            if body is None:
                self._send(
                    400,
                    "application/json",
                    '{"error": "request body must be a JSON object"}\n',
                )
                return
            status, payload = self.collector.consent_content_analysis(body)
            self._send(status, "application/json", payload)
            return
        if path in {
            "/work/launch",
            "/work/recover",
            "/work/link",
            "/work/bind_existing",
            "/work/update",
            "/work/question",
            "/work/decide",
            "/work/delegate",
            "/work/revoke_delegation",
        }:
            body = self._read_json()
            if not isinstance(body, dict):
                self._send(400, "application/json", '{"error":"JSON object required"}')
                return
            self._work_tool(path.rsplit("/", 1)[1], body)
            return
        if path == "/insights/content-analysis/revoke":
            body = self._read_json()
            if body is None:
                self._send(
                    400,
                    "application/json",
                    '{"error": "request body must be a JSON object"}\n',
                )
                return
            status, payload = self.collector.revoke_content_analysis(body)
            self._send(status, "application/json", payload)
            return
        insight_route = _parse_insight_route(path)
        if insight_route and insight_route[1] in {
            "acknowledge",
            "dismiss",
            "check",
        }:
            body = self._read_json()
            if body is None:
                self._send(
                    400,
                    "application/json",
                    '{"error": "request body must be a JSON object"}\n',
                )
                return
            status, payload = self.collector.act_on_insight(
                insight_route[0], insight_route[1], body
            )
            self._send(status, "application/json", payload)
            return
        if path == "/auth/pair":
            self._redeem_pairing_code()
            return
        if path == "/harness/probe":
            self._probe_join_candidate()
            return
        if path == "/auth/pair-codes":
            self._mint_pairing_code()
            return
        if path == "/auth/credentials":
            self._issue_credential()
            return
        if path == "/harness/events":
            self._ingest_harness_events()
            return
        if path == "/harness/factory-observer/continuity":
            self._factory_observer_continuity()
            return
        if path == "/continuity":
            self._continuity_hub()
            return
        if path == "/continuity/shadow-compare":
            self._continuity_shadow_compare()
            return
        if path.startswith("/harness/hosts/") and path.rsplit("/", 1)[-1] in {
            "retire",
            "unretire",
        }:
            # The cluster bearer is the existing operator credential. Device,
            # host, preflight and browser sessions do not carry operator scope.
            authorization = self.headers.get("Authorization", "") or ""
            import hmac

            if not (
                self.auth.enabled
                and self.auth.legacy_token_enabled
                and self.auth.api_token
                and hmac.compare_digest(authorization, f"Bearer {self.auth.api_token}")
            ):
                self._send(
                    403, "application/json", '{"error": "operator scope required"}\n'
                )
                return
            encoded_host, action = path.removeprefix("/harness/hosts/").rsplit("/", 1)
            if not encoded_host or "/" in encoded_host:
                self._send(400, "application/json", '{"error": "invalid host_id"}\n')
                return
            host_id = unquote(encoded_host)
            body = self._read_json()
            if body is None:
                self._send(
                    400,
                    "application/json",
                    '{"error": "request body must be a JSON object"}\n',
                )
                return
            status, payload = self.collector.retire_harness_host(
                host_id, body, unretire=action == "unretire"
            )
            if (
                status == 200
                and action == "retire"
                and self.auth.credentials is not None
            ):
                for credential in self.auth.credentials.list_all():
                    if (
                        credential.scope == "host"
                        and credential.host_id == host_id
                        and credential.revoked_at is None
                    ):
                        self.auth.credentials.revoke(credential.id)
            self._send(status, "application/json", payload)
            return
        if path == "/harness/hosts":
            body = self._read_json(capability_registration=True)
            if body is None:
                self._send(
                    400,
                    "application/json",
                    '{"error": "request body must be valid JSON"}\n',
                )
                return
            if not self._authorize_host(str(body.get("host_id") or "").strip()):
                return
            status, payload = self.collector.register_harness_host(body)
            self._send(status, "application/json", payload)
            return
        if path.startswith("/harness/hosts/") and path.endswith("/heartbeat"):
            host_id = unquote(
                path.removeprefix("/harness/hosts/")
                .removesuffix("/heartbeat")
                .strip("/")
            )
            if not host_id:
                self._send(400, "application/json", '{"error": "missing host_id"}\n')
                return
            body = self._read_json(capability_registration=True)
            if body is None:
                self._send(
                    400,
                    "application/json",
                    '{"error": "request body must be valid JSON"}\n',
                )
                return
            if "host_id" in body and body["host_id"] != host_id:
                if not self._authorize_host(str(body["host_id"])):
                    return
                self._send(
                    400, "application/json", '{"error": "host identity mismatch"}\n'
                )
                return
            body["host_id"] = host_id
            if not self._authorize_host(str(body.get("host_id") or "").strip()):
                return
            status, payload = self.collector.register_harness_host(body)
            self._send(status, "application/json", payload)
            return
        auth_route = _parse_host_auth_route(path)
        if auth_route and auth_route["method"] == "POST":
            payload = None
            if auth_route["action"] == "input":
                payload = self._read_json()
                if payload is None:
                    self._send(
                        400,
                        "application/json",
                        '{"error": "request body must be valid JSON"}\n',
                    )
                    return
            status, body = self.collector.proxy_harness_auth(
                auth_route["host_id"],
                auth_route["harness"],
                auth_route["action"],
                flow_id=auth_route.get("flow_id"),
                payload=payload,
            )
            self._send(status, "application/json", body)
            return
        if path.startswith("/harness/hosts/") and path.endswith("/fs/create"):
            if not self.auth.enabled:
                self._send(
                    401, "application/json", '{"error": "authentication required"}\n'
                )
                return
            host_id = unquote(
                path.removeprefix("/harness/hosts/")
                .removesuffix("/fs/create")
                .strip("/")
            )
            if not host_id or "/" in host_id:
                self._send(400, "application/json", '{"error": "invalid host_id"}\n')
                return
            body = self._read_json()
            if body is None:
                self._send(400, "application/json", '{"error": "invalid body"}\n')
                return
            status, response = self.collector.proxy_harness_fs_create(host_id, body)
            self._send(status, "application/json", response)
            return
        if path.startswith("/harness/hosts/") and path.endswith("/fs/exists"):
            host_id = unquote(
                path.removeprefix("/harness/hosts/")
                .removesuffix("/fs/exists")
                .strip("/")
            )
            if not host_id:
                self._send(400, "application/json", '{"error": "missing host_id"}\n')
                return
            body = self._read_json()
            if body is None:
                self._send(
                    400,
                    "application/json",
                    '{"error": "request body must be valid JSON"}\n',
                )
                return
            status, payload = self.collector.proxy_harness_fs_exists(host_id, body)
            self._send(status, "application/json", payload)
            return
        if path.startswith("/harness/hosts/") and path.endswith("/sessions"):
            host_id = unquote(
                path.removeprefix("/harness/hosts/")
                .removesuffix("/sessions")
                .strip("/")
            )
            if not host_id:
                self._send(400, "application/json", '{"error": "missing host_id"}\n')
                return
            body = self._read_json()
            if body is None:
                self._send(
                    400,
                    "application/json",
                    '{"error": "request body must be valid JSON"}\n',
                )
                return
            credential = bearer_credential(self.auth, self.headers)
            owner = credential.label if credential is not None else "control"
            status, payload = self.collector.proxy_create_harness_session(
                host_id, body, work_item_owner=owner
            )
            self._send(status, "application/json", payload)
            return
        if path.startswith("/harness/sessions/") and path.endswith("/publications"):
            session_id = unquote(
                path.removeprefix("/harness/sessions/")
                .removesuffix("/publications")
                .strip("/")
            )
            body = self._read_json()
            if body is None:
                self._send(400, "application/json", '{"error":"invalid JSON"}')
                return
            status, response = self.collector.harness_publications(session_id, body)
            self._send(status, "application/json", response)
            return
        for action in ("turns", "permission", "interrupt"):
            suffix = f"/{action}"
            if path.startswith("/harness/sessions/") and path.endswith(suffix):
                session_id = unquote(
                    path.removeprefix("/harness/sessions/")
                    .removesuffix(suffix)
                    .strip("/")
                )
                if not session_id:
                    self._send(
                        400, "application/json", '{"error": "missing session_id"}\n'
                    )
                    return
                body = self._read_json() if action != "interrupt" else {}
                if body is None:
                    self._send(
                        400,
                        "application/json",
                        '{"error": "request body must be valid JSON"}\n',
                    )
                    return
                status, payload = self.collector.proxy_harness_session_action(
                    session_id, action, body
                )
                self._send(status, "application/json", payload)
                return
        if path.startswith("/harness/sessions/") and path.endswith("/terminate"):
            session_id = unquote(
                path.removeprefix("/harness/sessions/")
                .removesuffix("/terminate")
                .strip("/")
            )
            if not session_id:
                self._send(400, "application/json", '{"error": "missing session_id"}\n')
                return
            status, payload = self.collector.proxy_terminate_harness_session(session_id)
            self._send(status, "application/json", payload)
            return
        if path.startswith("/harness/sessions/") and path.endswith("/continue"):
            session_id = unquote(
                path.removeprefix("/harness/sessions/")
                .removesuffix("/continue")
                .strip("/")
            )
            if not session_id:
                self._send(400, "application/json", '{"error": "missing session_id"}\n')
                return
            body = self._read_json()
            if body is None:
                self._send(
                    400,
                    "application/json",
                    '{"error": "request body must be valid JSON"}\n',
                )
                return
            status, payload = self.collector.continue_harness_session(session_id, body)
            self._send(status, "application/json", payload)
            return
        self._send(404, "text/plain; charset=utf-8", "not found\n")

    def do_PUT(self) -> None:  # noqa: N802 - stdlib method name
        self._dispatch_request(self._do_PUT)

    def _do_PUT(self) -> None:
        path = urlparse(self.path).path
        if path == "/auth/device/notifications":
            self._device_notification_settings()
            return
        if path == "/auth/device/apns":
            self._set_device_apns_registration()
            return
        if not self._gate(path):
            return
        if self.analytics_boundary is None and self._is_analytics_public_path(path):
            require_analytical_store(self.collector.duckdb_path)
        self._send(404, "text/plain; charset=utf-8", "not found\n")

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib method name
        self._dispatch_request(self._do_DELETE)

    def _do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/auth/device/credential":
            self._revoke_own_device_credential()
            return
        if path == "/auth/device/apns":
            self._clear_device_apns_registration()
            return
        if not self._gate(path):
            return
        if self.analytics_boundary is None and self._is_analytics_public_path(path):
            require_analytical_store(self.collector.duckdb_path)
        if path.startswith("/work-items/subscriptions/"):
            subscription_id = unquote(path.removeprefix("/work-items/subscriptions/"))
            if not subscription_id or "/" in subscription_id:
                self._send(404, "application/json", '{"error":"not found"}')
                return
            self._work_items("subscriptions_delete", {"id": subscription_id})
            return
        if path.startswith("/auth/credentials/"):
            self._revoke_credential(unquote(path.removeprefix("/auth/credentials/")))
            return
        if self._is_analytics_public_path(path) and self._forward_analytics(
            parsed.path, parsed.query, b""
        ):
            return
        if path == "/insights/content-excerpts":
            status, payload = self.collector.purge_content_excerpts()
            self._send(status, "application/json", payload)
            return
        self._send(404, "text/plain; charset=utf-8", "not found\n")

    def log_message(self, fmt: str, *args: object) -> None:
        log.debug("metrics http: " + fmt, *args)

    def _proxy_terminal_websocket(self, session_id: str) -> None:
        if not session_id:
            self._send(404, "application/json", '{"error": "missing session_id"}\n')
            return
        if self.headers.get("Upgrade", "").lower() != "websocket":
            self._send(
                426,
                "application/json",
                '{"error": "terminal attach requires websocket upgrade"}\n',
            )
            return
        if not self.headers.get("Sec-WebSocket-Key"):
            self._send(
                400,
                "application/json",
                '{"error": "missing Sec-WebSocket-Key"}\n',
            )
            return

        route = self.collector.harness_terminal_route(session_id)
        if route is None:
            self._send(
                404,
                "application/json",
                '{"error": "unknown terminal session or host endpoint"}\n',
            )
            return
        host, path = route

        relay_manager = self.collector.relay_manager
        if relay_manager is not None and relay_manager.is_live(host.host_id):
            self._proxy_terminal_over_relay(
                session_id, host.host_id, path, relay_manager
            )
            return
        if (
            self.collector._host_requires_relay(host)
            or getattr(host, "connection_kind", "direct") == "relay"
        ):
            # Same rule as _harness_request: never dial a relay host by URL.
            # Its socket is the only way in, and the default listen address
            # everywhere in this repo is 127.0.0.1:7081 -- so a stray URL on a
            # relay row would attach the user's terminal to the HUB's own
            # harnessd. Unreachable is the safe failure.
            self._send(
                502,
                "application/json",
                json.dumps(
                    {"error": f"host offline: relay not attached: {host.host_id}"}
                )
                + "\n",
            )
            return
        self._proxy_terminal_direct(session_id, host, path)

    def _proxy_terminal_direct(
        self, session_id: str, host: "HarnessHost", path: str
    ) -> None:
        from drover.server.metrics import _harness_endpoint

        endpoint = _harness_endpoint(host)
        if not endpoint:
            self._send(
                404,
                "application/json",
                '{"error": "unknown terminal session or host endpoint"}\n',
            )
            return

        parsed = urlparse(f"{endpoint}{path}")
        upstream_host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        upstream_path = parsed.path or "/"
        upstream: socket.socket | None = None
        try:
            upstream = socket.create_connection((upstream_host, port), timeout=10)
            upstream_headers = (
                {"Authorization": f"Bearer {self.collector.api_token}"}
                if self.collector.api_token
                else None
            )
            client_handshake(
                upstream,
                host=f"{upstream_host}:{port}",
                path=upstream_path,
                headers=upstream_headers,
            )
        except Exception as exc:  # noqa: BLE001
            if upstream is not None:
                upstream.close()
            self._send(
                502,
                "application/json",
                json.dumps({"error": f"harness websocket upstream failed: {exc}"})
                + "\n",
            )
            return

        raw_browser = self._upgrade_browser_websocket()
        if raw_browser is None:
            upstream.close()
            return

        stop = threading.Event()
        raw_browser.settimeout(0.25)
        upstream.settimeout(0.25)
        browser = _BrowserSocket(raw_browser)
        mirror = _EventMirror(self._harness_registry())

        def browser_to_upstream() -> None:
            try:
                while not stop.is_set():
                    try:
                        message = browser.recv_json()
                    except socket.timeout:
                        continue
                    if message is not None:
                        client_send_json(upstream, message)
            except Exception:
                stop.set()

        def upstream_to_browser() -> None:
            try:
                while not stop.is_set():
                    try:
                        frame = recv_frame(upstream)
                    except socket.timeout:
                        continue
                    record = _harness_event_frame_record(session_id, frame)
                    if record is not None:
                        mirror.offer(record)
                    browser.send_frame(frame.opcode, frame.payload)
                    if frame.opcode == OPCODE_CLOSE:
                        stop.set()
                        return
            except Exception:
                stop.set()

        thread = threading.Thread(target=browser_to_upstream, daemon=True)
        try:
            thread.start()
            upstream_to_browser()
        finally:
            stop.set()
            _drain_socket_into_mirror(upstream, session_id, mirror)
            upstream.close()
            mirror.close()

    def _proxy_terminal_over_relay(
        self,
        session_id: str,
        host_id: str,
        path: str,
        relay_manager: "RelayManager",
    ) -> None:
        from drover.server.relay_manager import RelayUnavailable

        try:
            channel = relay_manager.open_channel(host_id, path)
        except RelayUnavailable as exc:
            self._send(
                502,
                "application/json",
                json.dumps({"error": f"harness websocket upstream failed: {exc}"})
                + "\n",
            )
            return

        mirror: _EventMirror | None = None
        try:
            raw_browser = self._upgrade_browser_websocket()
            if raw_browser is None:
                return

            stop = threading.Event()
            raw_browser.settimeout(0.25)
            browser = _BrowserSocket(raw_browser)
            # Off-thread and batched: mirroring inline here is what let a slow
            # DuckDB write turn into dropped terminal output (see _EventMirror).
            mirror = _EventMirror(self._harness_registry())

            def browser_to_channel() -> None:
                try:
                    while not stop.is_set():
                        try:
                            message = browser.recv_json()
                        except socket.timeout:
                            continue
                        if message is not None:
                            channel.send(message)
                except Exception:
                    stop.set()

            def channel_to_browser() -> None:
                try:
                    while not stop.is_set():
                        message = channel.recv(timeout_s=0.25)
                        if message is None:
                            if channel.closed:
                                stop.set()
                                try:
                                    browser.send_close()
                                except Exception:  # noqa: BLE001
                                    pass
                                return
                            continue
                        record = _harness_event_record(session_id, message)
                        if record is not None:
                            mirror.offer(record)
                        browser.send_json(message)
                except Exception:
                    stop.set()

            thread = threading.Thread(target=browser_to_channel, daemon=True)
            thread.start()
            channel_to_browser()
            stop.set()
        finally:
            # Drain BEFORE closing: whatever the forwarding loop had not read
            # yet is still recoverable until the channel goes away.
            if mirror is not None:
                _drain_channel_into_mirror(channel, session_id, mirror)
            channel.close()
            if mirror is not None:
                mirror.close()

    def _upgrade_browser_websocket(self) -> socket.socket | None:
        """Send the browser-side 101 upgrade and hijack the connection.

        Shared by the direct and relay terminal-proxy flavors. Must only be
        called once the upstream (direct socket or relay channel) is already
        established -- a browser must never see a successful upgrade for a
        session the hub could not actually reach; the caller sends a normal
        HTTP error response instead in that case.
        """
        websocket_key = self.headers.get("Sec-WebSocket-Key")
        if not websocket_key:
            self._send(
                400,
                "application/json",
                '{"error": "missing Sec-WebSocket-Key"}\n',
            )
            return None
        # BaseHTTPRequestHandler defaults to HTTP/1.0; strict WebSocket
        # clients (URLSessionWebSocketTask) reject an "HTTP/1.0 101" status
        # line. Scoped to the upgrade response only — the socket is hijacked
        # after this, so HTTP/1.1 keep-alive semantics never apply.
        self.protocol_version = "HTTP/1.1"
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_key(websocket_key))
        self.end_headers()
        self.close_connection = True
        return self.connection

    def _accept_relay_websocket(self) -> None:
        """Upgrade a spoke's connection and hand it to RelayManager.

        The Bearer check already ran in ``_gate`` (called at the top of
        ``do_GET``) -- this route is never reachable without it, same as
        every other non-public path.
        """
        if self.headers.get("Upgrade", "").lower() != "websocket":
            self._send(
                426,
                "application/json",
                '{"error": "relay attach requires websocket upgrade"}\n',
            )
            return
        websocket_key = self.headers.get("Sec-WebSocket-Key")
        if not websocket_key:
            self._send(
                400,
                "application/json",
                '{"error": "missing Sec-WebSocket-Key"}\n',
            )
            return

        credential = bearer_credential(self.auth, self.headers)
        declared_host = self.headers.get("X-Drover-Host-ID")
        # Older bound daemons declare identity in hello only.
        expected_host = (
            declared_host
            if declared_host is not None
            else (credential.host_id if credential else "")
        )
        if not self._authorize_host(expected_host):
            return

        # See _proxy_terminal_websocket: HTTP/1.1 status line required by
        # strict WebSocket clients; scoped to this hijacked upgrade only.
        self.protocol_version = "HTTP/1.1"
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_key(websocket_key))
        self.end_headers()
        self.close_connection = True

        sock = self.connection
        # One deadline for the whole handshake, not per recv. settimeout() is
        # per socket operation, and recv_json returns None for a ping, a pong,
        # or any non-text opcode -- so a peer sending a ping every 9 seconds
        # used to loop here forever, pinning a ThreadingHTTPServer thread with
        # no cap on how many. Reachable from the internet by anyone holding
        # the shared token once the funnel is up, and unbounded thread growth
        # takes the whole hub down, not just the relay.
        deadline = time.monotonic() + RELAY_HELLO_TIMEOUT_S
        try:
            frame = None
            while frame is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RelayProtocolError(
                        f"no hello frame within {RELAY_HELLO_TIMEOUT_S}s"
                    )
                sock.settimeout(max(0.1, remaining))
                frame = recv_json(sock, max_frame_bytes=RELAY_CONTROL_FRAME_BYTES)
            parsed = parse_frame(frame)
            if parsed.get("kind") != "hello":
                raise RelayProtocolError(
                    f"expected hello frame, got kind={parsed.get('kind')!r}"
                )
            host_id = str(parsed.get("host_id") or "").strip()
            if not host_id:
                raise RelayProtocolError("hello frame missing host_id")
            if self.auth.enabled and not credential_matches_host(
                bearer_credential(self.auth, self.headers), host_id
            ):
                log.warning(
                    "host authorization rejected: relay hello host credential identity mismatch"
                )
                send_frame(
                    sock, OPCODE_CLOSE, b"\x03\xf0host credential identity mismatch"
                )
                sock.close()
                return
            raw_capabilities = parsed.get("capabilities") or []
            if not isinstance(raw_capabilities, list) or any(
                not isinstance(item, str) for item in raw_capabilities
            ):
                raise RelayProtocolError("hello capabilities must be a string list")
            capabilities = set(raw_capabilities)
        except (OSError, WebSocketClosed, RelayProtocolError, ValueError) as exc:
            log.info("relay handshake for %s failed: %s", self.client_address, exc)
            sock.close()
            return

        # RelayManager owns a blocking socket -- a leftover read timeout
        # would tear a healthy idle connection down (socket.timeout is an
        # OSError, indistinguishable from a real failure to the reader).
        sock.settimeout(None)

        # The socket must outlive this handler: BaseRequestHandler.finish()
        # (called when this method returns) closes rfile/wfile, and
        # ThreadingHTTPServer's shutdown_request() then calls shutdown()
        # and close() on the *same* socket object RelayManager is about to
        # own. detach() extracts the live fd without closing it and marks
        # this socket object closed, so those later calls become no-ops
        # (shutdown raises EBADF, caught by socketserver; close is a
        # no-op) while the fd itself, rewrapped below, keeps working.
        fd = sock.detach()
        relay_sock = socket.socket(fileno=fd)
        self.collector.relay_manager.attach(
            host_id,
            relay_sock,
            capabilities=capabilities,
            authorized=(
                (
                    lambda: credential_matches_host(
                        self.auth.credentials.find_active(
                            self.headers.get("Authorization", "")
                            .removeprefix("Bearer ")
                            .strip()
                        ),
                        host_id,
                    )
                )
                if self.auth.enabled
                else None
            ),
        )

    def _work_tool(self, operation, args):
        from drover.server.work_queue.runtime import dispatch

        status, result = dispatch(
            getattr(self.collector, "work_control", None),
            self.auth,
            self.headers,
            operation,
            args,
        )
        self._send(
            status,
            "application/json",
            json.dumps(result, default=str),
            extra_headers={"Cache-Control": "no-store"},
        )

    def _work_items(self, operation, args):
        from drover.server.work_queue.runtime import dispatch_hub_items

        status, result = dispatch_hub_items(
            getattr(self.collector, "work_control", None),
            self.auth,
            self.headers,
            operation,
            args,
        )
        self._send(
            status,
            "application/json",
            json.dumps(result, default=str),
            extra_headers={"Cache-Control": "no-store"},
        )

    def _github_webhook(self):
        service = getattr(self.collector, "work_control", None)
        receiver = getattr(service, "github_webhooks", None)
        if receiver is None:
            self._send(
                503, "application/json", '{"error":"github webhook unavailable"}'
            )
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > receiver.config.max_body_bytes:
            self.close_connection = True
            self._send(413, "application/json", '{"error":"webhook body too large"}')
            return
        body = self.rfile.read(length)
        status, result = receiver.accept(self.headers, body)
        self._send(status, "application/json", json.dumps(result))

    def _harness_registry(self) -> HarnessRegistry:
        return HarnessRegistry(self.collector.duckdb_path)

    def _factory_observer_continuity(self, query: str | None = None) -> None:
        from drover.server.db import ControlPlaneBusy
        from drover.server.harness.continuity import (
            ContinuityConflict,
            FactoryObserverContinuity,
            continuity_request,
        )

        store = FactoryObserverContinuity(self.collector.duckdb_path)
        try:
            if query is not None:
                params = parse_qs(query, keep_blank_values=True)
                telemetry_fields = {"session_activity_at", "last_error"}
                if (
                    set(params)
                    - {
                        "run_id",
                        "owner_id",
                        "authority_scope",
                        "limit",
                        "offset",
                        *telemetry_fields,
                    }
                    or ("run_id" not in params and "owner_id" not in params)
                    or any(len(values) != 1 for values in params.values())
                ):
                    raise ValueError("run_id or owner_id is required")
                if "run_id" in params and params.keys() & {
                    "authority_scope",
                    "offset",
                }:
                    raise ValueError(
                        "authority_scope and offset apply to owner_id only"
                    )
                if "run_id" not in params and params.keys() & telemetry_fields:
                    raise ValueError("owner telemetry requires run_id")
                if (
                    "run_id" in params
                    and "owner_id" not in params
                    and params.keys() & telemetry_fields
                ):
                    raise ValueError("owner telemetry requires owner_id")
                if (
                    "run_id" in params
                    and "owner_id" in params
                    and not params.keys() & telemetry_fields
                ):
                    raise ValueError("owner_id applies to telemetry or owner listing")
                limit = int(params.get("limit", ["20"])[0])
                if "run_id" not in params:
                    listed_owner = params["owner_id"][0]
                    if listed_owner != self._continuity_owner_principal() and (
                        self._continuity_coordinator_principal() is None
                    ):
                        raise PermissionError(
                            "owner listing requires the owner principal or a coordinator"
                        )
                    result = {
                        "owner_runs": store.owner_runs(
                            listed_owner,
                            authority_scope=params.get("authority_scope", [None])[0],
                            limit=limit,
                            offset=int(params.get("offset", ["0"])[0]),
                        )
                    }
                else:
                    if params.keys() & telemetry_fields:
                        principal = self._continuity_owner_principal()
                        owner_id = params["owner_id"][0]
                        authorization = {
                            "run_id": params["run_id"][0],
                            "owner_id": owner_id,
                        }
                        if principal is None or (
                            owner_id != principal
                            and not self._coordinator_acts_for_bound_owner(
                                store, authorization, principal
                            )
                        ):
                            raise PermissionError(
                                "owner identity does not match bearer credential"
                            )
                        store.record_owner_telemetry(
                            params["run_id"][0],
                            owner_id=owner_id,
                            session_activity_at=params.get(
                                "session_activity_at", [None]
                            )[0],
                            last_error=params.get("last_error", [None])[0],
                        )
                    result = {
                        "continuity": store.status(params["run_id"][0], limit=limit)
                    }
            else:
                length = int(self.headers.get("Content-Length") or "0")
                if not 0 < length <= 16384:
                    self.close_connection = True
                    raise ValueError("continuity body must be 1..16384 bytes")
                body = self._read_json()
                if body is None:
                    raise ValueError("request body must be a JSON object")
                operation = body.get("operation") if isinstance(body, dict) else None
                if operation == "report" and body.get("source") == "drover":
                    # Harness completion projection owns this identity namespace.
                    # A caller-supplied report must not be able to occupy a
                    # pending completion's durable source identity.
                    raise PermissionError("drover report source is reserved")
                if operation in {
                    "initialize",
                    "issue_handoff",
                    "lease",
                    "consume",
                    "acknowledge",
                    "action_intent",
                }:
                    principal = self._continuity_owner_principal()
                    if principal is None:
                        raise PermissionError("bound bearer credential required")
                    body = dict(body)
                    if operation == "initialize":
                        if "authorized_owner_id" in body:
                            raise PermissionError(
                                "authorized owner is derived from the bearer credential"
                            )
                        if not body.get(
                            "handoff_token"
                        ) and not self._continuity_owner_is_bound(
                            store, body.get("session_id"), principal
                        ):
                            raise PermissionError(
                                "host-issued owner handoff token is required"
                            )
                        body["authorized_owner_id"] = principal
                    elif operation == "issue_handoff":
                        if "issued_by" in body:
                            raise PermissionError(
                                "handoff issuer is derived from the bearer credential"
                            )
                        body["issued_by"] = self._continuity_handoff_issuer(
                            body.get("session_id")
                        )
                    elif body.get(
                        "owner_id"
                    ) != principal and not self._coordinator_acts_for_bound_owner(
                        store, body, principal
                    ):
                        raise PermissionError(
                            "owner identity does not match bearer credential"
                        )
                result = continuity_request(store, body)
            status = 200
        except ContinuityConflict as exc:
            status, result = 409, {"error": str(exc)}
        except KeyError:
            status, result = 404, {"error": "continuity run or event not found"}
        except PermissionError as exc:
            status, result = 403, {"error": str(exc)}
        except (ValueError, TypeError) as exc:
            status, result = 400, {"error": str(exc)}
        except ControlPlaneBusy:
            status, result = 503, {"error": "continuity store busy"}
        self._send(status, "application/json", json.dumps(result) + "\n")

    def _continuity_hub(self, query: str | None = None) -> None:
        """Hub-owned decide/enqueue and fenced owner wake operations."""
        from drover.server.continuity_hub import ContinuityHub
        from drover.server.continuity_wakes import ContinuityWakeConflict
        from drover.server.db import ControlPlaneBusy

        try:
            principal = self._continuity_coordinator_principal()
            if principal is None:
                raise PermissionError("bound bearer credential required")
            hub = ContinuityHub(self.collector.duckdb_path)
            if query is not None:
                params = parse_qs(query, keep_blank_values=True)
                if (
                    set(params) - {"issue_key", "limit"}
                    or not {"issue_key"} <= set(params)
                    or any(len(v) != 1 for v in params.values())
                ):
                    raise ValueError("issue_key and optional limit are required")
                result = {
                    "continuity": hub.status(
                        params["issue_key"][0],
                        limit=int(params.get("limit", ["20"])[0]),
                    )
                }
            else:
                length = int(self.headers.get("Content-Length") or "0")
                if not 0 < length <= 32 * 1024:
                    self.close_connection = True
                    raise ValueError("continuity body must be 1..32768 bytes")
                body = self._read_json()
                if not isinstance(body, dict):
                    raise ValueError("request body must be a JSON object")
                operation = body.get("operation")
                contracts = {
                    "decide": ({"issue_key", "facts"}, {"now", "policy"}),
                    "lease": ({"issue_key"}, {"owner_epoch", "lease_seconds"}),
                    "consume": ({"issue_key", "owner_epoch"}, set()),
                    "acknowledge": (
                        {"issue_key", "owner_epoch", "wake_id", "delivery_token"},
                        set(),
                    ),
                }
                if operation not in contracts:
                    raise ValueError("unsupported continuity operation")
                required, optional = contracts[operation]
                args = {k: v for k, v in body.items() if k != "operation"}
                if not required <= args.keys() or args.keys() - (required | optional):
                    raise ValueError("missing or unsupported continuity fields")
                if operation == "decide":
                    now = args.get("now")
                    if isinstance(now, str):
                        now = datetime.fromisoformat(now.replace("Z", "+00:00"))
                    if now is not None and not isinstance(now, datetime):
                        raise ValueError("now must be an ISO timestamp")
                    result = hub.decide(
                        issue_key=args["issue_key"],
                        facts=args["facts"],
                        now=now,
                        policy=args.get("policy"),
                    )
                elif operation == "lease":
                    result = {
                        "lease": hub.lease(
                            args["issue_key"],
                            owner_id=principal,
                            lease_seconds=args.get("lease_seconds", 60),
                            owner_epoch=args.get("owner_epoch"),
                        )
                    }
                elif operation == "consume":
                    result = {
                        "delivery": hub.consume(
                            args["issue_key"],
                            owner_id=principal,
                            owner_epoch=args["owner_epoch"],
                        )
                    }
                else:
                    hub.acknowledge(
                        args["issue_key"],
                        owner_id=principal,
                        owner_epoch=args["owner_epoch"],
                        wake_id=args["wake_id"],
                        delivery_token=args["delivery_token"],
                    )
                    result = {"acknowledged": True}
            status = 200
        except ContinuityWakeConflict as exc:
            status, result = 409, {"error": str(exc)}
        except KeyError:
            status, result = 404, {"error": "continuity wake not found"}
        except PermissionError as exc:
            status, result = 403, {"error": str(exc)}
        except (TypeError, ValueError) as exc:
            status, result = 400, {"error": str(exc)}
        except ControlPlaneBusy:
            status, result = 503, {"error": "continuity store busy"}
        self._send(status, "application/json", json.dumps(result) + "\n")

    def _continuity_status(self) -> None:
        """Authenticated aggregate continuity read model."""
        from drover.server.continuity_hub import ContinuityHub

        try:
            if self._continuity_coordinator_principal() is None:
                raise PermissionError("bound bearer credential required")
            result = ContinuityHub(self.collector.duckdb_path).observability_status()
            status = 200
        except PermissionError as exc:
            status, result = 403, {"error": str(exc)}
        except Exception:  # bounded operational read must not leak store details
            status, result = 503, {"error": "continuity status unavailable"}
        self._send(status, "application/json", json.dumps(result) + "\n")

    def _continuity_shadow_compare(self) -> None:
        """Compare legacy and hub decisions without granting provider write access."""
        from drover.server.continuity_loop import shadow_compare_service

        try:
            length = int(self.headers.get("Content-Length") or "0")
            if not 0 < length <= 32 * 1024:
                self.close_connection = True
                raise ValueError("shadow compare body must be 1..32768 bytes")
            body = self._read_json()
            if not isinstance(body, dict) or set(body) - {
                "facts",
                "local_decision",
                "now",
                "policy",
            }:
                raise ValueError("facts and local_decision are required")
            if not isinstance(body.get("facts"), dict) or not isinstance(
                body.get("local_decision"), dict
            ):
                raise ValueError("facts and local_decision are required")
            now = body.get("now")
            if now is None:
                now = datetime.now(timezone.utc)
            elif isinstance(now, str):
                now = datetime.fromisoformat(now.replace("Z", "+00:00"))
            if not isinstance(now, datetime):
                raise ValueError("now must be an ISO timestamp")
            policy = body.get("policy")
            service = shadow_compare_service(self.collector)
            result = service.compare(
                body["facts"], body["local_decision"], now=now, policy=policy
            )
            status = 200
        except (TypeError, ValueError) as exc:
            status, result = 400, {"error": str(exc)}
        self._send(status, "application/json", json.dumps(result) + "\n")

    def _coordinator_acts_for_bound_owner(self, store, body, principal) -> bool:
        """A Work-coordinator may act only for an agent-session owner.

        A native owner has its own scoped bearer and must match it exactly;
        allowing the generic coordinator/operator bearer there would defeat
        owner-session fencing. Agent session keys cannot have a matching
        bearer, so they retain the narrow coordinator exception.
        """
        owner = body.get("owner_id")
        if (
            not isinstance(owner, str)
            or not owner.startswith("agent:")
            or principal != self._continuity_coordinator_principal()
        ):
            return False
        try:
            handoff = store.status(body["run_id"])["owner_handoff"]
        except (KeyError, TypeError, ValueError):
            return False
        return handoff["authorized_owner_id"] == owner

    def _continuity_owner_principal(self) -> str | None:
        """Derive the bearer identity; observer handoffs enforce its authority."""
        credential = bearer_credential(self.auth, self.headers)
        if credential is not None:
            return credential_principal(credential)
        return self._continuity_coordinator_principal()

    def _continuity_coordinator_principal(self) -> str | None:
        """Allow only an explicitly configured coordinator or legacy operator."""
        credential = bearer_credential(self.auth, self.headers)
        if credential is not None:
            principal = "credential:" + credential.id
            service = getattr(self.collector, "work_control", None)
            config = getattr(service, "config", None)
            role = (
                getattr(config, "principal_roles", {}).get(principal)
                if config is not None
                else None
            )
            if role is not None:
                from drover.server.work_queue.config import load_policy

                coordinators = {
                    load_policy(goal.policy_path).authority.coordinator
                    for goal in config.goals
                }
                if role in coordinators:
                    return principal
            return None
        authorization = self.headers.get("Authorization", "") or ""
        if (
            self.auth.enabled
            and self.auth.legacy_token_enabled
            and self.auth.api_token
            and hmac.compare_digest(authorization, f"Bearer {self.auth.api_token}")
        ):
            return "legacy:operator"
        return None

    def _continuity_handoff_issuer(self, session_id: object) -> str:
        """Authorize an explicit handoff from its observer host or operator."""
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id is required")
        credential = bearer_credential(self.auth, self.headers)
        session = HarnessRegistry(self.collector.duckdb_path).get_session(session_id)
        if session is not None and credential_matches_host(credential, session.host_id):
            return "credential:" + credential.id
        authorization = self.headers.get("Authorization", "") or ""
        if (
            self.auth.enabled
            and self.auth.legacy_token_enabled
            and self.auth.api_token
            and hmac.compare_digest(authorization, f"Bearer {self.auth.api_token}")
        ):
            return "legacy:operator"
        raise PermissionError(
            "observer host credential or legacy operator is required for owner handoff"
        )

    @staticmethod
    def _continuity_owner_is_bound(store, session_id: object, principal: str) -> bool:
        """Allow a bound owner to repeat its idempotent initialization safely."""
        if not isinstance(session_id, str) or not session_id:
            return False
        from drover.server.harness.factory_observer import factory_observer_projection

        session = HarnessRegistry(store.path).get_session(session_id)
        projection = factory_observer_projection(session)
        if projection is None:
            return False
        try:
            status = store.status(projection["run_id"])
        except KeyError:
            return False
        return status["owner_handoff"]["authorized_owner_id"] == principal

    def _send_session_history(self, path: str, query: str) -> None:
        """``GET /sessions/history[/facets]`` from the PostgreSQL control plane."""
        from drover.server.db import ControlPlaneBusy
        from drover.server.session_history import (
            HistoryUnavailable,
            fetch_history_facets,
            fetch_history_page,
            parse_history_query,
        )

        try:
            if path.endswith("/facets"):
                body = fetch_history_facets(self.collector.duckdb_path)
            else:
                params = parse_qs(query, keep_blank_values=False)
                body = fetch_history_page(
                    self.collector.duckdb_path, parse_history_query(params)
                )
        except ValueError as exc:
            self._send(400, "application/json", json.dumps({"error": str(exc)}) + "\n")
            return
        except HistoryUnavailable as exc:
            # Permanent for this hub's configuration, so not 503: a client
            # would read that as "busy, retry" and back off the whole hub.
            self._send(501, "application/json", json.dumps({"error": str(exc)}) + "\n")
            return
        except ControlPlaneBusy:
            self._send(
                503,
                "application/json",
                '{"error": "history busy"}\n',
                extra_headers={"Retry-After": "1"},
            )
            return
        self._send(
            200,
            "application/json",
            json.dumps(body, separators=(",", ":")) + "\n",
            route_class="session_history",
        )

    def _archive_resolver_for_request(self) -> Any | None:
        factory = getattr(self.collector, "archive_resolver_factory", None)
        if callable(factory):
            return factory()
        return getattr(self.collector, "archive_resolver", None)

    def _stream_github_signals(self, params: dict[str, list[str]]) -> None:
        """WS handler: push a hint for each verified GitHub delivery for a repo.

        Woken by the receiver, not by polling storage. The one-second wait only
        bounds how long a client close or ping goes unanswered.
        """
        credential = bearer_credential(self.auth, self.headers)
        if credential is not None and credential.scope != "device":
            self._send(
                403, "application/json", '{"error": "operator scope required"}\n'
            )
            return
        repos = params.get("repo") or []
        if len(repos) != 1 or not repos[0]:
            self._send(400, "application/json", '{"error": "one repo is required"}\n')
            return
        key = self.headers.get("Sec-WebSocket-Key")
        if (self.headers.get("Upgrade") or "").lower() != "websocket" or not key:
            self._send(
                400, "application/json", '{"error": "websocket upgrade required"}\n'
            )
            return
        service = getattr(self.collector, "work_control", None)
        receiver = getattr(service, "github_webhooks", None)
        cursor = receiver.signals.join() if receiver is not None else None
        if cursor is None:
            self._send(
                503, "application/json", '{"error": "github events unavailable"}\n'
            )
            return
        try:
            # HTTP/1.1 status line: see _stream_session_messages.
            self.protocol_version = "HTTP/1.1"
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", accept_key(key))
            self.end_headers()
            self.close_connection = True
            sock = self.connection
            sock.settimeout(5)
            while True:
                cursor, signals = receiver.signals.wait(cursor, 1.0)
                for signal in signals:
                    if signal["repo"] == repos[0]:
                        send_frame(sock, OPCODE_TEXT, json.dumps(signal).encode())
                while select.select([sock], [], [], 0)[0]:
                    frame = recv_frame(sock, max_frame_bytes=4096)
                    if frame.opcode == OPCODE_CLOSE:
                        return
                    if frame.opcode == OPCODE_PING:
                        send_frame(sock, OPCODE_PONG, frame.payload)
        except (OSError, WebSocketClosed):
            pass
        finally:
            receiver.signals.leave()

    def _stream_session_messages(self, session_id: str, *, after_seq: int = 0) -> None:
        """WS handler: push new structured events for a session as they land.

        Handshakes at 101, then polls the registry up to five times per second,
        emitting each new event (seq order) as its own JSON text frame.
        Breaks cleanly on a client close frame, a socket timeout is just an
        empty poll (not an error), and any other socket/protocol failure
        (abrupt disconnect, reset, etc.) ends the loop without raising.
        """
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self._send(
                400,
                "application/json",
                '{"error": "missing Sec-WebSocket-Key"}\n',
            )
            return
        # See _proxy_terminal_websocket: HTTP/1.1 status line required by
        # strict WebSocket clients; scoped to this hijacked upgrade only.
        self.protocol_version = "HTTP/1.1"
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_key(key))
        self.end_headers()
        self.close_connection = True
        sock = self.connection
        sock.settimeout(_SESSION_STREAM_POLL_INTERVAL_S)
        registry = self._harness_registry()
        last_seq = after_seq
        sent_gaps: set[str] = set()
        try:
            while True:
                for event in registry.list_events_after(
                    session_id,
                    last_seq,
                    resolver=self._archive_resolver_for_request(),
                ):
                    if event.payload.get("out_of_band"):
                        if event.event_id in sent_gaps:
                            continue
                        sent_gaps.add(event.event_id)
                    elif event.seq is not None:
                        last_seq = event.seq
                    send_frame(
                        sock,
                        OPCODE_TEXT,
                        json.dumps(event.wire_payload()).encode("utf-8"),
                    )
                try:
                    frame = recv_frame(sock)
                except socket.timeout:
                    continue
                if frame.opcode == OPCODE_CLOSE:
                    break
                if frame.opcode == OPCODE_PING:
                    send_frame(sock, OPCODE_PONG, frame.payload)
                    continue
                if frame.opcode == OPCODE_PONG:
                    continue
        except (OSError, WebSocketClosed):
            pass

    def _ingest_harness_events(self) -> None:
        """POST /harness/events: bulk ingest from a remote host's EventPusher.

        Idempotent by event_id (skips events already recorded, e.g. one that
        the terminal-websocket mirror already wrote). Malformed bodies get a
        400; a well-formed body always responds 200 with the count of newly
        recorded events, even if some/all were already present.

        On split-DB deployments (central and harnessd each with their own
        DuckDB file) this is the ONLY place central's copy of the session row
        learns about `awaiting`/`last_activity` -- the daemon's own
        StructuredSessionManager.emit() only ever updates its local registry.
        So after recording each new event, replay the same awaiting-
        derivation rules emit() uses, and persist the final result once per
        session touched in this batch (not once per event, to avoid N
        redundant writes for a large batch).
        """
        from drover.server.metrics import _parse_event_timestamp

        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_HARNESS_EVENT_REQUEST_BYTES:
            # Do not consume an oversized request: reading it first would
            # materialize unbounded bytes in the long-lived hub.  Closing
            # also prevents its remaining bytes from being parsed as a later
            # keep-alive request.
            self.close_connection = True
            self._send(
                413,
                "application/json",
                '{"error":"harness event request exceeds byte limit"}\n',
            )
            return
        body = self._read_json()
        if body is None:
            self._send(
                400,
                "application/json",
                '{"error": "request body must be valid JSON"}\n',
            )
            return
        events = body.get("events")
        if not isinstance(events, list) or not all(
            isinstance(event, dict)
            and event.get("event_id")
            and event.get("session_id")
            and event.get("type")
            for event in events
        ):
            self._send(
                400,
                "application/json",
                '{"error": "events must be a list of objects with '
                'event_id, session_id, and type"}\n',
            )
            return
        registry = self._harness_registry()
        skipped = 0
        pending_sessions: list[str] = []
        rejected_sessions: dict[str, str] = {}
        if self.auth.enabled:
            credential = bearer_credential(self.auth, self.headers)
            if not self._authorize_host(credential.host_id if credential else ""):
                return
            if "host_id" in body and not self._authorize_host(str(body["host_id"])):
                return
            # Validate owners before any write. Pending ownership holds back
            # only that session; expired orphans are skipped without trusting
            # their claimed owner.
            known_events = []
            duplicate_ids = registry.existing_structured_event_ids(
                [str(event["event_id"]) for event in events]
            )
            duplicates = 0
            orphaned_sessions: list[str] = []
            skipped = 0
            for event in events:
                session_id = str(event["session_id"])
                if "host_id" in event and not self._authorize_host(
                    str(event["host_id"]), session_id=session_id
                ):
                    return
                session = registry.get_session(session_id)
                if session is None:
                    if str(event["event_id"]) in duplicate_ids:
                        duplicates += 1
                        continue
                    if not self.unknown_session_retries.expired(
                        credential.host_id, session_id
                    ):
                        if session_id not in pending_sessions:
                            pending_sessions.append(session_id)
                        continue
                    skipped += 1
                    rejected_sessions[session_id] = (
                        "session_missing_after_registration_window"
                    )
                    if session_id not in orphaned_sessions:
                        orphaned_sessions.append(session_id)
                    log.debug(
                        "skipping expired orphan event route=/harness/events "
                        "session_id=%s credential_host_id=%s",
                        session_id,
                        credential.host_id,
                    )
                    continue
                if not credential_matches_host(credential, session.host_id):
                    # Old clients treat every unlisted session in a 200 as
                    # delivered. Preserve their atomic 403 contract during a
                    # rolling upgrade rather than silently discarding history.
                    if self.headers.get("X-Drover-Event-Delivery") != "quarantine-v1":
                        self._authorize_host(session.host_id, session_id=session_id)
                        return
                    rejected_sessions[session_id] = "session_owned_by_another_host"
                    skipped += 1
                    log.warning(
                        "host authorization rejected: route=/harness/events session_id=%s "
                        "expected_host_id=%s credential_host_id=%s",
                        session_id,
                        session.host_id,
                        credential.host_id,
                    )
                    continue
                self.unknown_session_retries.forget(credential.host_id, session_id)
                known_events.append(event)
            if rejected_sessions:
                from drover.server.harness.event_delivery import (
                    record_ownership_rejection,
                )

                for session_id, reason in rejected_sessions.items():
                    record_ownership_rejection(
                        registry.duckdb_path, credential.host_id, session_id, reason
                    )
                if not known_events and not pending_sessions and not orphaned_sessions:
                    response = {
                        "error": "session ownership rejected",
                        "rejected": rejected_sessions,
                    }
                    log.warning(
                        "structured event ownership response: status=403 body=%s",
                        json.dumps(response),
                    )
                    self._send(403, "application/json", json.dumps(response) + "\n")
                    return
            # Preserve the single-session pre-registration error contract.
            # Mixed batches acknowledge writes/skips and list only held sessions.
            if pending_sessions and not known_events and not skipped:
                response = {
                    "error": "session ownership not registered",
                    "pending": pending_sessions,
                }
                log.warning(
                    "structured event ownership pending: route=/harness/events "
                    "credential_host_id=%s status=403 body=%s",
                    credential.host_id,
                    json.dumps(response),
                )
                self._send(
                    403,
                    "application/json",
                    json.dumps(
                        {
                            "error": "session ownership not registered",
                            "pending": pending_sessions,
                        }
                    )
                    + "\n",
                )
                return
            events = known_events
            if skipped:
                log.info(
                    "structured event ingest acknowledged orphan sessions: "
                    "route=/harness/events events=%d credential_host_id=%s",
                    skipped,
                    credential.host_id,
                )
        ingested = 0
        # Sort defensively by seq: the derivation rules are order-sensitive
        # (e.g. approval_prompt then approval_response must land as "not
        # awaiting", not the reverse), and a batch is not guaranteed to
        # arrive in seq order.
        ordered = sorted(
            events,
            key=lambda event: (
                event.get("seq") if isinstance(event.get("seq"), int) else 0
            ),
        )
        prepared: list[dict[str, Any]] = []
        for event in ordered:
            created_at = _parse_event_timestamp(event.get("ts")) or datetime.now(
                timezone.utc
            )
            prepared.append(
                {
                    "event_id": str(event["event_id"]),
                    "session_id": str(event["session_id"]),
                    "event_type": str(event["type"]),
                    "payload": event,
                    "seq": event.get("seq"),
                    "created_at": created_at,
                }
            )
        ingested = registry.ingest_structured_events(prepared)
        # Source events and inbox projections are committed before delivery.
        # Replay also retries a failed kick; existing claims fence duplicates.
        if prepared:
            terminal_sessions = {
                record["session_id"]
                for record in prepared
                if record["event_type"] == "status"
            }
            if terminal_sessions:
                try:
                    advance = getattr(
                        getattr(self.collector, "work_control", None),
                        "advance_github_terminal_sessions",
                        None,
                    )
                    if callable(advance):
                        advance(terminal_sessions)
                except Exception:  # noqa: BLE001 - polling retries committed work
                    log.exception("post-ingest GitHub completion continuation failed")
            try:
                worker = getattr(self.collector, "idle_undeclared_worker", None)
                runner = getattr(worker, "owner_runner", None)
                if runner is not None:
                    runner.process_once()
            except Exception:  # noqa: BLE001 - polling retries committed work
                log.exception("post-ingest native continuity owner kick failed")
        result = {"ingested": ingested}
        if pending_sessions:
            result["pending"] = pending_sessions
        if rejected_sessions:
            result["rejected"] = rejected_sessions
        if skipped:
            result["skipped"] = skipped
        if self.auth.enabled and duplicates:
            result["duplicates"] = duplicates
        if self.auth.enabled and orphaned_sessions:
            result["orphaned"] = orphaned_sessions
        if pending_sessions or rejected_sessions:
            log.info(
                "structured event ownership response: status=200 body=%s",
                json.dumps(result),
            )
        self._send(200, "application/json", json.dumps(result) + "\n")

    def _handle_login(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        raw = (
            self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        )
        fields = parse_qs(raw)
        candidate = (fields.get("token") or [""])[0].strip()
        credential = (
            self.auth.credentials.find_active(candidate)
            if self.auth.credentials
            else None
        )
        if credential is not None and credential.scope == "host":
            log.warning(
                "host authorization rejected: host credential cannot create browser session"
            )
            self._send(
                403,
                "application/json",
                '{"error": "host credential cannot create browser session"}\n',
            )
            return
        if self.auth.enabled and not token_matches(self.auth, candidate):
            self.send_response(302)
            self.send_header("Location", "/auth/login?error=1")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(302)
        self.send_header("Location", "/ui/observatory")
        if self.auth.enabled:
            self.send_header("Set-Cookie", session_cookie_value(self.auth))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _pair_source(self) -> str:
        return self.client_address[0] if self.client_address else "unknown"

    def _pairing_ready(self) -> bool:
        if self.pairing is not None and self.auth.credentials is not None:
            return True
        self._send(404, "application/json", '{"error": "pairing is not enabled"}\n')
        return False

    def _probe_join_candidate(self) -> None:
        """Can the hub reach the machine that is joining?

        Gated by an unburned host code rather than a bearer token, because the
        joining machine has no credential yet. Deliberately does not burn the
        code: the installer redeems it immediately afterwards, so consuming it
        here would make a failed probe cost a fresh code.

        This is the only route that makes the server dial an address a caller
        supplied, so the address bounds below are load-bearing.
        """
        import ipaddress
        import socket
        import urllib.error
        import urllib.request

        if not self._pairing_ready():
            return
        body = self._read_json()
        if body is None:
            self._send(
                400,
                "application/json",
                '{"error": "request body must be valid JSON"}\n',
            )
            return
        try:
            entry = self.pairing.peek(
                str(body.get("code") or ""), source=self._pair_source()
            )
        except ThrottledSource:
            self._send(429, "application/json", '{"error": "too many attempts"}\n')
            return
        except UnknownCode:
            self._send(
                410, "application/json", '{"error": "unknown or expired code"}\n'
            )
            return
        if entry.scope != "host":
            self._send(400, "application/json", '{"error": "host code required"}\n')
            return

        target = str(body.get("url") or "")
        parsed = urlparse(target)
        if parsed.scheme != "http" or not parsed.hostname:
            self._send(400, "application/json", '{"error": "http url required"}\n')
            return
        # Only ever dial private space. Without this the route is an
        # unauthenticated request forwarder pointed anywhere the hub can
        # reach. ipaddress.is_private returns False for Tailscale's
        # 100.64.0.0/10 (shared address space, not private), so the CGNAT
        # range is allowed explicitly or every tailnet join would be refused.
        try:
            resolved = socket.gethostbyname(parsed.hostname)
            address = ipaddress.ip_address(resolved)
            in_cgnat = address in ipaddress.ip_network("100.64.0.0/10")
            if not (address.is_private or in_cgnat):
                raise ValueError("public address")
        except (OSError, ValueError):
            self._send(400, "application/json", '{"error": "private url required"}\n')
            return

        reachable = True
        try:
            with urllib.request.urlopen(target, timeout=3):
                pass
        except urllib.error.HTTPError:
            # It answered. The status says nothing about reachability.
            reachable = True
        except Exception:  # noqa: BLE001 - any transport failure means no route
            reachable = False
        self._send(200, "application/json", json.dumps({"reachable": reachable}) + "\n")

    def _mint_pairing_code(self) -> None:
        if not self._pairing_ready():
            return
        body = self._read_json()
        if body is None:
            self._send(
                400,
                "application/json",
                '{"error": "request body must be valid JSON"}\n',
            )
            return
        scope = str(body.get("scope") or "device")
        if scope not in {"device", "host"}:
            self._send(400, "application/json", '{"error": "unknown scope"}\n')
            return
        default_label = "New host" if scope == "host" else "New device"
        label = str(body.get("label") or "").strip() or default_label
        raw_host_id = body.get("host_id")
        host_id = str(raw_host_id).strip() if raw_host_id else None
        if scope == "host":
            if not self._operator_credential():
                return
            if not host_id:
                self._send(400, "application/json", '{"error": "host_id required"}\n')
                return
        entry = self.pairing.mint(scope=scope, label=label, host_id=host_id)
        remaining = max(int(entry.expires_at - time.monotonic()), 0)
        payload = {
            "code": entry.formatted,
            "scope": entry.scope,
            "label": entry.label,
            "expires_in_seconds": remaining,
            "fleet_name": self.auth.credentials.fleet_name,
            "server_id": self.auth.credentials.server_id,
        }
        self._send(201, "application/json", json.dumps(payload, sort_keys=True) + "\n")

    def _redeem_pairing_code(self) -> None:
        if not self._pairing_ready():
            return
        body = self._read_json()
        if body is None:
            self._send(
                400,
                "application/json",
                '{"error": "request body must be valid JSON"}\n',
            )
            return
        try:
            entry = self.pairing.redeem(
                str(body.get("code") or ""), source=self._pair_source()
            )
        except ThrottledSource:
            self._send(
                429, "application/json", '{"error": "too many pairing attempts"}\n'
            )
            return
        except UnknownCode:
            # Deliberately identical for unknown, burned, and expired codes.
            self._send(
                410, "application/json", '{"error": "unknown or expired code"}\n'
            )
            return
        store = self.auth.credentials
        label = str(body.get("device_name") or "").strip() or entry.label
        # Scope comes from the code, never from the body: a device code must
        # not be redeemable into a host credential.
        if entry.scope == "host" and not entry.host_id:
            self._send(
                410,
                "application/json",
                '{"error": "reissue a bound host pairing code"}\n',
            )
            return
        credential, token = store.issue(
            scope=entry.scope, label=label, host_id=entry.host_id
        )
        payload = {
            "token": token,
            "credential_id": credential.id,
            "scope": credential.scope,
            "host_id": credential.host_id,
            "server_id": store.server_id,
            "fleet_name": store.fleet_name,
        }
        self._send(201, "application/json", json.dumps(payload, sort_keys=True) + "\n")

    def _issue_credential(self) -> None:
        """Issue a credential inside the process that must honour it.

        `CredentialStore` reads the file once, in `__init__`, and the server
        holds that instance for its whole life. A credential minted by any
        other process is therefore invisible here -- and erased from disk by
        this server's next write, which rebuilds the file from what it still
        has in memory. Host issuance requires the operator bearer and replaces
        only the named host's active credentials.
        """
        if not self._pairing_ready():
            return
        body = self._read_json()
        if body is None:
            self._send(
                400,
                "application/json",
                '{"error": "request body must be a JSON object"}\n',
            )
            return
        if body.get("scope") == "host":
            if not self._operator_credential():
                return
            host_id = body.get("host_id")
            if not isinstance(host_id, str) or not host_id.strip():
                self._send(400, "application/json", '{"error": "host_id required"}\n')
                return
            credential, token = self.auth.credentials.issue(
                scope="host", label=str(body.get("label") or host_id), host_id=host_id
            )
            self._send(
                201,
                "application/json",
                json.dumps(
                    {
                        "token": token,
                        "credential_id": credential.id,
                        "scope": "host",
                        "host_id": host_id,
                    }
                )
                + "\n",
            )
            return
        if body.get("scope") != "preflight":
            self._send(
                400,
                "application/json",
                '{"error": "only preflight credentials are issued here"}\n',
            )
            return
        label = str(body.get("label") or "").strip()
        if not label:
            self._send(400, "application/json", '{"error": "label is required"}\n')
            return
        credential, token = self.auth.credentials.issue(scope="preflight", label=label)
        payload = {
            "token": token,
            "credential_id": credential.id,
            "scope": credential.scope,
            "host_id": credential.host_id,
        }
        self._send(201, "application/json", json.dumps(payload, sort_keys=True) + "\n")

    def _list_credentials(self) -> None:
        if not self._pairing_ready():
            return
        payload = {
            "credentials": [
                item.as_public_json() for item in self.auth.credentials.list_all()
            ]
        }
        self._send(200, "application/json", json.dumps(payload, sort_keys=True) + "\n")

    def _revoke_credential(self, credential_id: str) -> None:
        caller = bearer_credential(self.auth, self.headers)
        if caller is not None and caller.scope == "device":
            self._send(
                403, "application/json", '{"error": "use device self-revocation"}\n'
            )
            return
        if not self._pairing_ready():
            return
        target = self.auth.credentials.get(credential_id)
        if (
            target is not None
            and target.scope == "host"
            and not self._operator_credential()
        ):
            return
        if self.auth.credentials.revoke(credential_id):
            self._send(204, "application/json", "")
            return
        self._send(404, "application/json", '{"error": "unknown credential"}\n')

    def _revoke_own_device_credential(self) -> None:
        # This is the only route allowed to recognize a revoked verifier.
        # No caller-supplied ID or APNs token is accepted or logged.
        authorization = self.headers.get("Authorization", "") or ""
        store = self.auth.credentials
        credential = (
            store.find_for_revocation(authorization.removeprefix("Bearer ").strip())
            if store is not None and authorization.startswith("Bearer ")
            else None
        )
        if credential is None:
            # A valid shared token cannot be revoked as one device. Distinguish
            # it from an already unusable bearer so clients surface failure.
            if authorization.startswith("Bearer ") and token_matches(
                self.auth, authorization.removeprefix("Bearer ").strip()
            ):
                self._send(
                    403, "application/json", '{"error": "device credential required"}\n'
                )
                return
            self._send(
                401, "application/json", '{"error": "authentication required"}\n'
            )
            return
        if credential.scope != "device":
            self._send(
                403, "application/json", '{"error": "device credential required"}\n'
            )
            return
        # Store revocation atomically clears both APNs fields. A repeat is a
        # successful no-op, including after a response was lost in transit.
        store.revoke(credential.id)
        self._send(204, "application/json", "")

    def _device_bearer_credential(self):
        credential = bearer_credential(self.auth, self.headers)
        if credential is None:
            self._send(
                401, "application/json", '{"error": "authentication required"}\n'
            )
            return None
        if credential.scope != "device":
            self._send(
                403, "application/json", '{"error": "device credential required"}\n'
            )
            return None
        return credential

    def _device_notification_settings(self) -> None:
        credential = self._device_bearer_credential()
        if credential is None:
            return
        if self.command == "PUT":
            body = self._read_json()
            if (
                not isinstance(body, dict)
                or not isinstance(body.get("mode"), str)
                or body["mode"] not in {"all", "action", "digest"}
            ):
                self._send(
                    400, "application/json", '{"error":"invalid notification mode"}\n'
                )
                return
            zone = body.get("timezone", "UTC")
            hour = body.get("hour")
            if not isinstance(zone, str):
                self._send(
                    400,
                    "application/json",
                    '{"error":"invalid notification timezone"}\n',
                )
                return
            try:
                ZoneInfo(zone)
            except ZoneInfoNotFoundError:
                self._send(
                    400,
                    "application/json",
                    '{"error":"invalid notification timezone"}\n',
                )
                return
            if hour is not None and (type(hour) is not int or not 0 <= hour <= 23):
                self._send(
                    400, "application/json", '{"error":"invalid notification hour"}\n'
                )
                return
            self.auth.credentials.set_notification_preferences(
                credential.id, body["mode"], timezone=zone, hour=hour
            )
            self._send(204, "application/json", "")
        else:
            self._send(
                200,
                "application/json",
                json.dumps(
                    {
                        "mode": credential.notification_mode,
                        "timezone": credential.notification_timezone,
                        "hour": credential.notification_hour,
                    }
                ),
            )

    def _set_device_apns_registration(self) -> None:
        credential = self._device_bearer_credential()
        if credential is None:
            return
        body = self._read_json()
        if body is None:
            self._send(
                400,
                "application/json",
                '{"error": "request body must be a JSON object"}\n',
            )
            return
        raw_token = body.get("token")
        environment = body.get("environment")
        if not isinstance(raw_token, str) or environment not in {
            "sandbox",
            "production",
        }:
            self._send(
                400, "application/json", '{"error": "invalid APNs registration"}\n'
            )
            return
        token = raw_token.strip()
        if not token:
            self._send(
                400, "application/json", '{"error": "invalid APNs registration"}\n'
            )
            return
        # Same 503 for "push is off", "Apple refused our key for this
        # environment", and "Apple refused this very token": each one means
        # the app must keep its local notifications (#439's contract).
        if not push_available(environment) or credential.apns_registration_rejected(
            token, environment
        ):
            self.auth.credentials.clear_apns_registration(credential.id)
            self._send(
                503,
                "application/json",
                '{"error": "hub push is unavailable"}\n',
            )
            return
        self.auth.credentials.set_apns_registration(
            credential.id, token=token, environment=environment
        )
        self._send(204, "application/json", "")

    def _clear_device_apns_registration(self) -> None:
        credential = self._device_bearer_credential()
        if credential is None:
            return
        self.auth.credentials.clear_apns_registration(credential.id)
        self._send(204, "application/json", "")

    def _profile_write(self, path):
        from drover.server.profile import (
            ProfileConflict,
            act_on_proposal,
            http_actor,
            propose_profile,
            register_agent,
        )

        body = self._read_json(capability_registration=True)
        if body is None:
            self._send(400, "application/json", '{"error":"JSON object required"}')
            return
        actor = http_actor(self.collector.duckdb_path, self.auth, self.headers)
        try:
            if path == "/profile/proposals":
                if set(body) - {
                    "layer",
                    "kind",
                    "tier",
                    "body",
                    "session_id",
                    "item_id",
                    "expires_at",
                }:
                    raise ValueError("unsupported proposal field")
                payload = propose_profile(
                    self.collector.duckdb_path,
                    {
                        k: v
                        for k, v in body.items()
                        if k not in {"session_id", "item_id"}
                    },
                    actor=actor,
                    session_id=body.get("session_id"),
                    item_id=body.get("item_id"),
                )
            elif path == "/profile/agents":
                if not actor.user:
                    raise PermissionError("operator scope required")
                if set(body) != {"credential_id", "agent_id", "tier"}:
                    raise ValueError("credential_id, agent_id and tier required")
                credential = (
                    self.auth.credentials.get(body["credential_id"])
                    if self.auth.credentials
                    else None
                )
                if not (
                    credential is not None
                    and credential.is_active
                    and credential.scope == "profile"
                ):
                    raise ValueError("active profile credential required")
                payload = register_agent(
                    self.collector.duckdb_path, actor=actor, **body
                )
            else:
                parts = path.strip("/").split("/")
                if len(parts) != 4 or parts[:2] != ["profile", "proposals"] or body:
                    raise ValueError("invalid proposal action route or body")
                payload = act_on_proposal(
                    self.collector.duckdb_path, parts[2], parts[3], actor=actor
                )
        except PermissionError as exc:
            self._send(403, "application/json", json.dumps({"error": str(exc)}))
            return
        except ProfileConflict as exc:
            self._send(409, "application/json", json.dumps({"error": str(exc)}))
            return
        except (ValueError, TypeError) as exc:
            self._send(400, "application/json", json.dumps({"error": str(exc)}))
            return
        self._send(200, "application/json", json.dumps(payload))

    def _read_json(
        self, *, capability_registration: bool = False
    ) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self.close_connection = True
            return None
        # Registration has a small, bounded envelope. Reject before reading
        # oversized input; leave unrelated APIs' existing body limits alone.
        if length < 0 or (capability_registration and length > 128 * 1024):
            self.close_connection = True
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            value = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=(
                    unique_capability_keys if capability_registration else None
                ),
            )
        except (ValueError, RecursionError):
            return None
        return value if isinstance(value, dict) else None

    def _handle_host_data_bridge(self, path: str, query: str) -> None:
        """Serve only the worker's fixed relay-sensitive host operations."""

        token = self.host_data_bridge_token
        if (
            not token
            or self.client_address[0] not in {"127.0.0.1", "::1", "localhost"}
            or not hmac.compare_digest(
                self.headers.get("X-Drover-Analytics-To-Api", ""), token
            )
        ):
            self._send(401, "application/json", '{"error":"unauthorized"}\n')
            return
        if query:
            self._send(404, "application/json", '{"error":"not found"}\n')
            return
        parts = [part for part in path.split("/") if part]
        try:
            if (
                self.command == "GET"
                and len(parts) == 5
                and parts[:3] == ["_internal", "analytics", "hosts"]
                and parts[4] == "provider-usage"
            ):
                host = self._harness_registry().get_host(unquote(parts[3]))
                if host is None:
                    self._send(404, "application/json", '{"error":"not found"}\n')
                    return
                relay_required = getattr(
                    host, "connection_kind", "direct"
                ) == "relay" or self.collector._host_requires_relay(host)
                relay = getattr(self.collector, "relay_manager", None)
                if relay_required and (
                    relay is None or not relay.is_live(host.host_id)
                ):
                    # Registry heartbeats are durable, whereas relay sockets
                    # belong to this API process. After a restart, tell the
                    # authenticated worker to defer this refresh instead of
                    # turning the short admission gap into provider failure.
                    self._send(
                        503,
                        "application/json",
                        HOST_BRIDGE_RELAY_NOT_ATTACHED_BODY,
                    )
                    return
                payload = self.collector.fetch_harness_provider_usage(host)
                self._send(200, "application/json", json.dumps(payload) + "\n")
                return
            if (
                self.command == "POST"
                and len(parts) == 5
                and parts[:3] == ["_internal", "analytics", "hosts"]
                and parts[4] in {"content-bundle", "content-version"}
            ):
                body = self._read_boundary_body_for_host_bridge()
                if body is None:
                    return
                target_ids = body.get("target_ids")
                if (
                    not isinstance(target_ids, list)
                    or not 1 <= len(target_ids) <= 256
                    or len(set(target_ids)) != len(target_ids)
                    or any(
                        not isinstance(target_id, str)
                        or not target_id
                        or len(target_id) > 256
                        or target_id.strip() != target_id
                        for target_id in target_ids
                    )
                ):
                    raise ValueError("target_ids must be a list")
                host_id = unquote(parts[3])
                payload = (
                    self.collector.fetch_advisory_content_bundle(host_id, target_ids)
                    if parts[4] == "content-bundle"
                    else self.collector.fetch_advisory_content_version(
                        host_id, target_ids
                    )
                )
                self._send(200, "application/json", json.dumps(payload) + "\n")
                return
            if self.command == "POST" and parts == [
                "_internal",
                "analytics",
                "content-consent",
            ]:
                body = self._read_boundary_body_for_host_bridge()
                if body is None:
                    return
                enabled, epoch = body.get("enabled"), body.get("epoch")
                if type(enabled) is not bool or type(epoch) is not int or epoch < 0:
                    raise ValueError("invalid content consent")
                self._send(
                    200,
                    "application/json",
                    json.dumps(
                        {
                            "hosts": self.collector._propagate_content_consent(
                                enabled, epoch
                            )
                        }
                    )
                    + "\n",
                )
                return
        except Exception:  # noqa: BLE001 - worker only needs bounded unavailable
            self._send(503, "application/json", '{"error":"host bridge unavailable"}\n')
            return
        self._send(404, "application/json", '{"error":"not found"}\n')

    def _read_boundary_body_for_host_bridge(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if not 0 <= length <= 262_144:
            self._send(
                400, "application/json", '{"error":"invalid host bridge request"}\n'
            )
            return None
        try:
            value = (
                json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            )
        except (UnicodeDecodeError, json.JSONDecodeError):
            value = None
        if not isinstance(value, dict):
            self._send(
                400, "application/json", '{"error":"invalid host bridge request"}\n'
            )
            return None
        return value

    def _read_boundary_body(self) -> bytes | None:
        """Read one bounded raw body for an allowlisted internal route.

        The worker retains ownership of JSON action validation, so this is raw
        by design.  It exists only to enforce the cross-process byte limit
        before a public client can make the API buffer an arbitrary body.
        """

        boundary = self.analytics_boundary
        assert boundary is not None
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send(
                400, "application/json", '{"error":"invalid analytics request"}\n'
            )
            return None
        if length < 0 or length > boundary.config.max_request_bytes:
            self._send(
                400, "application/json", '{"error":"invalid analytics request"}\n'
            )
            return None
        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            self._send(
                400, "application/json", '{"error":"invalid analytics request"}\n'
            )
            return None
        return body

    @staticmethod
    def _is_analytics_public_path(path: str) -> bool:
        if path in {
            "/metrics",
            "/observability",
            "/cockpit/overview",
            "/analytics",
            "/insights",
            "/insights/content-analysis",
            "/insights/content-analysis/consent",
            "/insights/content-analysis/revoke",
            "/insights/content-excerpts",
            "/projects/activity",
        }:
            return True
        return path.startswith("/insights/")

    def _forward_analytics(self, path: str, query: str, body: bytes) -> bool:
        """Use the fixed worker boundary when this is an API-only listener."""

        boundary = self.analytics_boundary
        if boundary is None:
            return False
        try:
            response = boundary.request(
                self.command,
                path,
                query,
                body,
                public_headers=self.headers,
            )
            text = response.body.decode("utf-8")
        except AnalyticsBoundaryRequestInvalid:
            self._send(
                400, "application/json", '{"error":"invalid analytics request"}\n'
            )
        except (AnalyticsBoundaryUnavailable, UnicodeDecodeError):
            self._send(
                503,
                "application/json",
                ANALYTICS_UNAVAILABLE_BODY,
                extra_headers=dict(ANALYTICS_UNAVAILABLE_HEADERS),
            )
        else:
            # BoundaryResponse has already been capped and only carries this
            # one response metadata field.  Never mirror worker or caller
            # authorization, cookies, forwarding, or hop-by-hop headers.
            content_type = response.content_type.split(";", 1)[0].strip().lower()
            if content_type not in {"application/json", "text/plain"}:
                self._send(
                    503,
                    "application/json",
                    ANALYTICS_UNAVAILABLE_BODY,
                    extra_headers=dict(ANALYTICS_UNAVAILABLE_HEADERS),
                )
            else:
                self._send(response.status, response.content_type, text)
        return True

    def _send_analytical_unavailable(self) -> None:
        self._send(
            503,
            "application/json",
            '{"error":"analytical_store_unavailable"}\n',
            extra_headers={"Retry-After": "1"},
        )

    def _send_client_asset(self, name: str) -> None:
        """Serve a static web-client artifact with shell or hashed-asset cache rules."""

        try:
            asset, body = load_client_asset(name)
        except FileNotFoundError:
            self._send(404, "text/plain; charset=utf-8", "not found\n")
            return
        self.send_response(200)
        self.send_header("Content-Type", asset.content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", asset.cache_control)
        self.send_header("Content-Security-Policy", _WEB_CLIENT_CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            log.info(
                "client disconnected while sending web client asset %s", asset.name
            )

    def _send_analytical_busy(self) -> None:
        """Make bounded analytical admission visible instead of dropping HTTP."""
        self._send(
            503,
            "application/json",
            '{"error":"analytical_store_busy","detail":"analytical connect lock is busy"}\n',
            extra_headers={"Retry-After": "1"},
        )

    def _send(
        self,
        status: int,
        content_type: str,
        body: str,
        *,
        allow_gzip: bool = False,
        route_class: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        path = urlparse(self.path).path
        if _MetricsHandler._is_analytics_public_path(path) and status not in {401, 403}:
            if (
                not 200 <= status < 300
                and self.analytics_boundary is None
                and analytical_store_health(self.collector.duckdb_path)["status"]
                != "ok"
            ):
                status, content_type, body = (
                    503,
                    "application/json",
                    '{"error":"analytical_store_unavailable"}\n',
                )
            if status == 503:
                extra_headers = {"Retry-After": "1", **(extra_headers or {})}
        started = time.monotonic()
        # Every JSON response is compressible, and the ones the phone polls
        # are the largest things this server sends: the fleet listing is about
        # 41 KB and is fetched every few seconds. Only `session_messages` had
        # opted in, so everything else went out raw. Compression is negotiated
        # -- it applies only when the client offered `Accept-Encoding: gzip`
        # and the body is over the threshold -- so this cannot surprise a
        # client that cannot decode it (#224).
        allow_gzip = allow_gzip or content_type.startswith("application/json")
        payload = body.encode("utf-8")
        uncompressed_bytes = len(payload)
        headers = getattr(self, "headers", {})
        accepts_gzip = "gzip" in {
            encoding.split(";", 1)[0].strip().lower()
            for encoding in (headers.get("Accept-Encoding") or "").split(",")
        }
        compressed = allow_gzip and accepts_gzip and len(payload) >= _GZIP_MIN_BYTES
        if compressed:
            payload = gzip.compress(payload)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if allow_gzip:
            self.send_header("Vary", "Accept-Encoding")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(payload)))
        for header, value in (extra_headers or {}).items():
            self.send_header(header, value)
        if self.path.startswith(
            ("/ui/harness", "/harness", "/ui/history", "/sessions")
        ):
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        try:
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            log.info(
                "client disconnected while sending %s bytes for %s",
                len(payload),
                route_class or self.path,
            )
        if route_class:
            log.info(
                "http_response route_class=%s status=%d uncompressed_bytes=%d "
                "transferred_bytes=%d elapsed_ms=%.3f",
                route_class,
                status,
                uncompressed_bytes,
                len(payload),
                (time.monotonic() - started) * 1000,
            )


def _metrics_handler(
    *,
    collector: "MetricsCollector",
    auth: AuthSettings | None,
    pairing: PairingCodes | None,
    analytics_boundary: AnalyticsBoundaryClient | None,
    host_data_bridge_token: str,
) -> type[_MetricsHandler]:
    """Build the handler class once; every (re)bound listener shares it."""
    from drover.server.relay_manager import RelayManager

    collector.relay_manager = RelayManager()
    registry_path = getattr(collector, "duckdb_path", None)
    return type(
        "DroverMetricsHandler",
        (_MetricsHandler,),
        {
            "collector": collector,
            "auth": auth or DISABLED,
            "pairing": pairing,
            "analytics_boundary": analytics_boundary,
            "host_data_bridge_token": host_data_bridge_token,
            "unknown_session_retries": _UnknownSessionRetries(
                HarnessRegistry(registry_path) if registry_path is not None else None
            ),
            "analytical_slots": _request_slots("DROVER_ANALYTICAL_HTTP_CONCURRENCY", 1),
            "metrics_slots": threading.BoundedSemaphore(ANALYTICS_METRICS_CONCURRENCY),
            "mutation_slots": threading.BoundedSemaphore(
                ANALYTICS_MUTATION_CONCURRENCY
            ),
            "fleet_slots": _request_slots("DROVER_FLEET_HTTP_CONCURRENCY", 4),
            "history_slots": _request_slots("DROVER_HISTORY_HTTP_CONCURRENCY", 4),
        },
    )


def start_metrics_server(
    *,
    host: str,
    port: int,
    collector: "MetricsCollector",
    auth: AuthSettings | None = None,
    pairing: PairingCodes | None = None,
    analytics_boundary: AnalyticsBoundaryClient | None = None,
    host_data_bridge_token: str = "",
) -> ThreadingHTTPServer:
    """Start the Drover metrics HTTP server in a daemon thread."""
    if auth is not None and auth.credentials is not None:
        collector.host_has_bound_credential = (
            auth.credentials.has_active_host_credential
        )
    handler = _metrics_handler(
        collector=collector,
        auth=auth,
        pairing=pairing,
        analytics_boundary=analytics_boundary,
        host_data_bridge_token=host_data_bridge_token,
    )
    server = DroverHTTPServer((host, port), handler)
    thread = threading.Thread(
        target=server.serve_forever, name="drover-metrics", daemon=True
    )
    thread.start()
    return server


def start_resilient_metrics_server(
    *,
    host: str,
    port: int,
    collector: "MetricsCollector",
    auth: AuthSettings | None = None,
    pairing: PairingCodes | None = None,
    analytics_boundary: AnalyticsBoundaryClient | None = None,
    host_data_bridge_token: str = "",
) -> ResilientListener:
    """Start the hub's public listener so a missing bind address is survivable.

    Unlike ``start_metrics_server`` this does not raise when ``host`` is not
    assigned to the machine yet (a VPN that is down): it logs, retries with
    capped backoff, and rebinds if the address later disappears and returns
    (#457). Configuration errors still raise immediately.
    """
    if auth is not None and auth.credentials is not None:
        collector.host_has_bound_credential = (
            auth.credentials.has_active_host_credential
        )
    handler = _metrics_handler(
        collector=collector,
        auth=auth,
        pairing=pairing,
        analytics_boundary=analytics_boundary,
        host_data_bridge_token=host_data_bridge_token,
    )
    return ResilientListener(
        host=host,
        port=port,
        factory=lambda: DroverHTTPServer((host, port), handler),
        name="cockpit",
    ).start()


def analytics_boundary_dispatcher(
    collector: "MetricsCollector",
):
    """Return the worker-side implementation of the fixed analytics surface.

    The public handler and the internal listener deliberately call the same
    collector methods, so route status/body contracts remain identical while
    only the internal listener receives analytical work in a split install.
    """

    def response(status: int, content_type: str, body: str) -> BoundaryResponse:
        return BoundaryResponse(status, content_type, body.encode("utf-8"))

    def body_object(body: bytes) -> dict[str, Any] | None:
        try:
            value = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    lanes = {
        "heavy": _request_slots("DROVER_ANALYTICAL_HTTP_CONCURRENCY", 1),
        "metrics": threading.BoundedSemaphore(ANALYTICS_METRICS_CONCURRENCY),
        "mutation": threading.BoundedSemaphore(ANALYTICS_MUTATION_CONCURRENCY),
    }

    def dispatch(method: str, path: str, query: str, body: bytes) -> BoundaryResponse:
        lane = analytics_request_lane(method, path)
        slots = lanes[lane]
        wait = ANALYTICS_ADMISSION_WAIT_SECONDS if lane == "heavy" else 0.0
        if not slots.acquire(timeout=wait):
            return response(503, "application/json", '{"error":"analytics busy"}\n')
        try:
            require_analytical_store(collector.duckdb_path)
            foreground = (
                _analytical_foreground(collector)
                if lane == "heavy"
                else contextlib.nullcontext()
            )
            with foreground:
                result = dispatch_available(method, path, query, body)
            if not 200 <= result.status < 300:
                require_analytical_store(collector.duckdb_path)
            return result
        except AnalyticalStoreUnavailable:
            return response(
                503, "application/json", '{"error":"analytical_store_unavailable"}\n'
            )
        except AnalyticalStoreBusy:
            return response(
                503,
                "application/json",
                '{"error":"analytical_store_busy","detail":"analytical connect lock is busy"}\n',
            )
        finally:
            if lane == "heavy":
                from drover.server.memory import release_idle_arrow_memory

                release_idle_arrow_memory()
            slots.release()

    def dispatch_available(
        method: str, path: str, query: str, body: bytes
    ) -> BoundaryResponse:
        if method == "GET":
            if path == "/metrics":
                return response(
                    200,
                    "text/plain; version=0.0.4; charset=utf-8",
                    collector.render_prometheus(),
                )
            if path == "/observability":
                return response(200, "application/json", collector.render_json())
            if path in {"/cockpit/overview", "/analytics"}:
                try:
                    filters = _parse_cockpit_query(query)
                except ValueError as exc:
                    return response(
                        400, "application/json", json.dumps({"error": str(exc)}) + "\n"
                    )
                status, rendered = (
                    collector.render_cockpit_overview_json(filters)
                    if path == "/cockpit/overview"
                    else collector.render_analytics_json(filters)
                )
                return response(status, "application/json", rendered)
            if path == "/projects/activity":
                status, rendered = _render_project_activity(collector, query)
                return response(status, "application/json", rendered)
            if path == "/insights":
                try:
                    status, rendered = collector.render_insights_json(
                        _parse_insight_query(query)
                    )
                except ValueError as exc:
                    status, rendered = 400, json.dumps({"error": str(exc)}) + "\n"
                return response(status, "application/json", rendered)
            if path == "/insights/content-analysis":
                status, rendered = collector.render_content_analysis_status_json()
                return response(status, "application/json", rendered)
            check_route = _parse_insight_check_status_route(path)
            if check_route is not None:
                status, rendered = collector.render_insight_check_status_json(
                    *check_route
                )
                return response(status, "application/json", rendered)
            insight_route = _parse_insight_route(path)
            if insight_route is not None and insight_route[1] is None:
                status, rendered = collector.render_insight_json(insight_route[0])
                return response(status, "application/json", rendered)
        if method == "POST":
            decoded = body_object(body)
            if decoded is None:
                return response(
                    400,
                    "application/json",
                    '{"error": "request body must be a JSON object"}\n',
                )
            if path == "/insights/content-analysis/consent":
                status, rendered = collector.consent_content_analysis(decoded)
                return response(status, "application/json", rendered)
            if path == "/insights/content-analysis/revoke":
                status, rendered = collector.revoke_content_analysis(decoded)
                return response(status, "application/json", rendered)
            insight_route = _parse_insight_route(path)
            if insight_route is not None and insight_route[1] in {
                "acknowledge",
                "dismiss",
                "check",
            }:
                status, rendered = collector.act_on_insight(
                    insight_route[0], insight_route[1], decoded
                )
                return response(status, "application/json", rendered)
        if method == "DELETE" and path == "/insights/content-excerpts":
            status, rendered = collector.purge_content_excerpts()
            return response(status, "application/json", rendered)
        # The server revalidates before dispatch, but a defensive 404 here
        # means a future caller cannot turn this closure into a generic proxy.
        return response(404, "application/json", '{"error":"not found"}\n')

    return dispatch
