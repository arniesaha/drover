"""Owns live structured-session drivers for one harnessd instance.

Each entry pumps every driver-emitted ``StructuredMessage`` through a
per-session ``seq`` counter into the registry, tracks the derived
``awaiting`` state, and forwards the event to an ``on_message`` callback
(the Task 7 event pusher). See ``send_turn``/``answer_permission`` for the
"verify-then-record" ordering: the driver call happens first, and the
corresponding ``user_input``/``approval_response`` message is only recorded
after it succeeds, so a rejected call (e.g. "turn already in flight", or
Codex/Agy's unconditional approval-channel ``RuntimeError``) never
leaves a phantom event in the registry.
"""

from __future__ import annotations

import sys
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Callable
from uuid import uuid4

from drover.server.harness.adapters import (
    HarnessAdapter,
    HarnessAdapterRegistry,
    LaunchRequest,
    UnsupportedHarnessOperation,
)
from drover.server.harness.registry import HarnessRegistry
from drover.server.harness.structured.adapters import BUILTIN_ADAPTERS
from drover.server.harness.structured.driver import StructuredMessage

_MAX_ACCEPTED_CLIENT_TURNS = 128
_DRAINING_ERROR = "host is restarting for an update; send the turn again in a minute"


class _Entry:
    def __init__(self, driver: Any, harness: str, adapter: HarnessAdapter) -> None:
        self.driver = driver
        self.harness = harness
        self.adapter = adapter
        self.seq = 0
        self.awaiting: str | None = None
        # Reentrant: `answer_permission` holds this across dispatch *and* the
        # emit that records the decision, and `emit` acquires it too. A plain
        # Lock would deadlock on that re-entry; a different thread still
        # blocks, which is the whole point.
        self.lock = threading.RLock()
        self.turn_lock = threading.Lock()
        self.turn_active = False
        self.control_lock = threading.Lock()
        self.preparing = False
        self.interrupt_pending = False
        # A client can lose the response after a driver has accepted a turn.
        # Retrying that same client-generated key must return the original
        # turn instead of steering the harness a second time. Keep this
        # deliberately bounded: live sessions can be long-running and the
        # key is supplied by an untrusted client.
        self.accepted_client_turns: OrderedDict[str, str] = OrderedDict()
        self.emit: Callable[[StructuredMessage], None] | None = None
        self.model: str | None = None
        self.host_id: str | None = None


class StructuredSessionManager:
    """Thread-safe registry of live structured-session driver instances."""

    def __init__(self, adapters: HarnessAdapterRegistry | None = None) -> None:
        self.adapters = adapters if adapters is not None else BUILTIN_ADAPTERS
        self._entries: dict[str, _Entry] = {}
        self._entries_lock = threading.Lock()
        # Monotonic deadline until which new turns are refused, or None. Set by
        # the updater *before* its last quiescence check, so a turn cannot be
        # dispatched between "idle" and the restart (drover#236). A deadline
        # rather than a flag: if the restart never happens, turns resume on
        # their own instead of being refused for the life of the process.
        self._drain_until: float | None = None

    def begin_drain(self, seconds: float) -> None:
        """Refuse new turns for `seconds` while the host restarts for an update.

        Turns are checked under each entry's dispatch lock, and `is_busy`
        reports a held dispatch lock as busy. So once this returns, a
        quiescence check either sees any turn that got in first, or that turn
        is refused: nothing lands in between.
        """
        with self._entries_lock:
            self._drain_until = time.monotonic() + seconds

    def end_drain(self) -> None:
        with self._entries_lock:
            self._drain_until = None

    def is_draining(self) -> bool:
        with self._entries_lock:
            until = self._drain_until
        return until is not None and time.monotonic() < until

    def has(self, session_id: str) -> bool:
        with self._entries_lock:
            return session_id in self._entries

    def is_alive(self, session_id: str) -> bool:
        with self._entries_lock:
            entry = self._entries.get(session_id)
        return bool(entry and entry.driver.is_alive())

    def is_busy(self, session_id: str) -> bool:
        """Whether restarting harnessd now would cut work off (drover#236).

        Liveness is the wrong question for per-turn drivers (Codex, Agy,
        DeepSeek): they stay "alive" between turns while owning no process, so
        a session parked on user input blocked host updates forever. Those
        drivers report `has_turn_in_flight`; a driver that does not is a
        persistent process and stays busy for as long as it is alive.

        A parked session is only safe to restart past when its adapter can
        recover it afterwards (Codex, DeepSeek, Agy). One that cannot would
        come back errored with its conversation lost, so it stays busy.
        """
        with self._entries_lock:
            entry = self._entries.get(session_id)
        if entry is None or not entry.driver.is_alive():
            return False
        if not getattr(entry.adapter, "recover_after_restart", False):
            return True
        has_turn_in_flight = getattr(entry.driver, "has_turn_in_flight", None)
        if not callable(has_turn_in_flight):
            return True
        # A send_turn/answer_permission dispatch or an event write holds
        # entry.lock; any of those in progress is work, even before the
        # driver has registered a turn.
        if not entry.lock.acquire(blocking=False):
            return True
        try:
            if entry.awaiting == "approval":
                return True
            return bool(has_turn_in_flight())
        finally:
            entry.lock.release()

    def turn_in_flight(self, session_id: str) -> bool | None:
        """Whether this session has a structured turn in flight right now.

        This is deliberately separate from :meth:`is_busy`, which answers
        "would a restart cut work off?" and therefore reports any live
        persistent driver as busy even while it is parked on user input.
        Hub continuity settlement needs the narrower live-turn question, so
        reusing ``is_busy`` there fenced every reused Claude Code (or other
        persistent) owner session forever.

        ``None`` means unknown: no live manager entry for the session.
        """
        with self._entries_lock:
            entry = self._entries.get(session_id)
        if entry is None:
            return None
        if not entry.driver.is_alive():
            return False
        # A dispatch or an event write in progress holds entry.lock.
        if not entry.lock.acquire(blocking=False):
            return True
        try:
            if entry.awaiting == "approval":
                return True
            if getattr(entry.adapter, "persistent_turn_guard", False):
                with entry.turn_lock:
                    return bool(entry.turn_active)
            has_turn_in_flight = getattr(entry.driver, "has_turn_in_flight", None)
            if callable(has_turn_in_flight):
                return bool(has_turn_in_flight())
            # No adapter-level turn signal: fall back to the live driver
            # stream, which sets ``awaiting=input`` when a turn completes.
            return entry.awaiting != "input"
        finally:
            entry.lock.release()

    def harness_for(self, session_id: str) -> str | None:
        with self._entries_lock:
            entry = self._entries.get(session_id)
        return entry.harness if entry else None

    def awaiting(self, session_id: str) -> str | None:
        with self._entries_lock:
            entry = self._entries.get(session_id)
        return entry.awaiting if entry else None

    def session_ids(self) -> list[str]:
        with self._entries_lock:
            return list(self._entries.keys())

    def start(
        self,
        session_id: str,
        *,
        harness: str,
        cwd: str | None,
        command: list[str] | None,
        registry: HarnessRegistry,
        on_message: Callable[[str, dict[str, Any]], None],
        finalize: Callable[[str, int], None],
        native_session_id: str | None = None,
        environment: dict[str, str] | None = None,
        fork_native_session: bool = False,
    ) -> None:
        try:
            adapter = self.adapters.resolve(harness, operation="structured")
        except (KeyError, ValueError):
            raise ValueError(f"harness has no structured driver: {harness}")
        if native_session_id:
            # Raises UnsupportedHarnessOperation before any driver exists.
            self.adapters.resolve(harness, operation="native_resume")
        entry = _Entry(None, harness, adapter)
        entry.seq = registry.max_event_seq(session_id)
        # The process-local map prevents duplicate dispatches while a daemon is
        # running. Populate it from the bounded durable user-input ledger as
        # well, so a retry that follows harnessd recovery stays idempotent.
        for turn_id in registry.recent_user_input_turn_ids(
            session_id, limit=_MAX_ACCEPTED_CLIENT_TURNS
        ):
            entry.accepted_client_turns[turn_id] = turn_id

        def emit(message: StructuredMessage) -> None:
            payload = message.payload or {}
            # Only a genuine process-level exit ends this entry's life.
            # ProcessDriver.on_exit() leaves turn_id=None on its "process
            # exited" status message, but Codex/Agy's per-turn respawn
            # drivers emit an "exited" status with turn_id SET after every
            # single turn -- gating on turn_id is None keeps those from
            # prematurely finalizing (and vanishing from listings) after
            # their first turn.
            process_exited = (
                message.type == "status"
                and "exited" in payload
                and message.turn_id is None
            )
            # Discard BEFORE recording the event, not after. The exit event is
            # what makes the session look finished to everything else --
            # recovery reads the registry and then asks the manager -- so an
            # entry still listed as live at that moment is exactly the dead
            # entry recovery must never mistake for an idempotently recovered
            # session. Discarding afterwards left that window open for the
            # whole duration of the write, and the write contends for the
            # registry's process-wide connect lock with every other session's
            # pump thread, so it is not a micro-window.
            if process_exited:
                self._discard_entry(session_id, entry)
            # entry.lock serializes the ENTIRE per-message side effect
            # sequence, not just the awaiting-state mutation: emit() runs
            # from multiple threads for the same session (a driver's own
            # stdout-pump thread emitting wire messages, concurrently with
            # an HTTP-handler thread calling send_turn/answer_permission,
            # which synchronously emits the recorded user_input/
            # approval_response message). Two threads calling
            # registry.append_event/update_session_activity for the same
            # session_id at the same time -- each on its own DuckDB
            # connection -- can hit a write-write TransactionException, so
            # the registry writes must be inside the same lock that
            # serializes seq/awaiting.
            with entry.lock:
                entry.seq += 1
                seq = entry.seq
                if message.type == "approval_prompt":
                    entry.awaiting = "approval"
                elif message.type == "approval_response":
                    entry.awaiting = None
                elif message.type == "status" and payload.get("awaiting") == "input":
                    entry.awaiting = "input"
                elif message.type == "user_input":
                    entry.awaiting = None
                if message.type == "status" and (
                    payload.get("turn_complete") or "exited" in payload
                ):
                    with entry.turn_lock:
                        entry.turn_active = False
                if entry.harness == "agy" and message.type in ("error", "status"):
                    from drover.server.providers.agy import (
                        model_group_from_model,
                        parse_agy_quota_exhaustion,
                        record_observed_exhaustion,
                    )

                    reset_time = parse_agy_quota_exhaustion(message.text or "")
                    if reset_time is None and isinstance(payload, dict):
                        for val in payload.values():
                            if isinstance(val, str):
                                reset_time = parse_agy_quota_exhaustion(val)
                                if reset_time is not None:
                                    break
                    if reset_time is not None:
                        # Best effort: a quota observation must never break
                        # event delivery. The host id has to match the one
                        # harnessd's /providers/usage reads with, so it comes
                        # from the session row, never a "local" default.
                        try:
                            host = entry.host_id
                            model_name = entry.model
                            if not host or not model_name:
                                sess = registry.get_session(session_id)
                                if sess is not None:
                                    host = host or sess.host_id
                                    model_name = model_name or sess.model
                            if host:
                                record_observed_exhaustion(
                                    host_id=host,
                                    model_group=model_group_from_model(
                                        model_name, hint_text=message.text
                                    ),
                                    resets_at=reset_time,
                                )
                        except Exception:  # noqa: BLE001
                            pass
                awaiting = entry.awaiting
                event_payload = message.to_payload()
                event_payload["seq"] = seq
                event_payload["session_id"] = session_id
                # Imported here, not at module scope: daemon imports this
                # module, so a top-level import would be circular.
                from drover.server.harness.daemon import record_dropped_events

                recorded = False
                seq_checked = False
                for attempt in range(3):
                    try:
                        if not seq_checked:
                            # Another writer may have advanced the stream since
                            # start() (or our last emit). Keep the local floor
                            # too: failed local writes may still reach central.
                            seq = max(seq, registry.max_event_seq(session_id) + 1)
                            entry.seq = event_payload["seq"] = seq
                            seq_checked = True
                        native_session_id = payload.get("native_session_id")
                        if (
                            isinstance(native_session_id, str)
                            and native_session_id.strip()
                        ):
                            registry.update_session_native_id(
                                session_id, native_session_id
                            )
                        registry.append_event(
                            session_id=session_id,
                            event_type=message.type,
                            payload=event_payload,
                            seq=seq,
                            harness=harness,
                            normalized_source="structured",
                            # Store under the id that was pushed to central,
                            # not a fresh one. Without this the host keeps a
                            # different id than the hub holds for the same
                            # event, and `reconcile_unsent_events` -- which
                            # replays from this table via
                            # `HarnessEvent.wire_payload`, stamping the row's
                            # own id -- offers central an id it has never seen.
                            # Central inserts it, and one event becomes two
                            # rows that differ only by identifier. That was
                            # 46% of all stored events (drover#270).
                            event_id=message.event_id,
                        )
                        registry.update_session_activity(
                            session_id,
                            awaiting=awaiting,
                            structured_startup_input=(
                                message.type == "status"
                                and not (
                                    payload.get("turn_complete") or "exited" in payload
                                )
                            ),
                        )
                        recorded = True
                        break
                    except Exception as exc:  # noqa: BLE001
                        # A registry failure must never propagate: emit()
                        # runs on the driver's stdout-pump thread, and an
                        # escaped exception silently kills that thread,
                        # freezing the session (seen live with DuckDB's
                        # concurrent-connect BinderException before
                        # HarnessRegistry._connect() was serialized).
                        # Write-write conflicts are transient, so retry
                        # before giving up.
                        if attempt < 2:
                            time.sleep(0.05 * (attempt + 1))
                            continue
                        # Counts only -- no event text, it may contain
                        # sensitive content. on_message still runs below,
                        # so the central copy can still succeed.
                        print(
                            "drover structured manager: registry write failed "
                            f"for session {session_id} seq {seq} "
                            f"({type(exc).__name__}); event not recorded "
                            "locally",
                            file=sys.stderr,
                        )
                if not recorded:
                    record_dropped_events(1)
            on_message(session_id, event_payload)
            # Finalize stays after the write: it records the exit code against
            # a session whose last event has already landed.
            if process_exited:
                finalize(session_id, int(payload["exited"]))

        entry.emit = emit
        request = LaunchRequest(
            command=tuple(command or adapter.default_command()),
            cwd=cwd,
            native_session_id=native_session_id,
            environment=environment,
            fork_native_session=fork_native_session,
        )
        entry.driver = (
            adapter.resume(request, emit)
            if native_session_id
            else adapter.start(request, emit)
        )
        with self._entries_lock:
            self._entries[session_id] = entry
        try:
            entry.driver.start()
        except Exception:
            # A launch that never started must not stay listed as live: the
            # daemon turns this into a 400 and marks the session errored, but
            # has()/session_ids() would still claim the session for the rest
            # of the process's life (DeepSeek refuses to start against a cwd
            # it cannot use as a sandbox workspace root, and the Web RPC
            # service being down raises here too).
            self._discard_entry(session_id, entry)
            raise

    def record_recovered(self, session_id: str, native_session_id: str) -> None:
        entry = self._require_entry(session_id)
        assert entry.emit is not None
        entry.emit(
            StructuredMessage(
                type="session.recovered",
                role="system",
                text="session recovered after harness restart",
                payload={"native_session_id": native_session_id},
            )
        )

    def send_turn(
        self,
        session_id: str,
        text: str,
        images: list | None = None,
        model: str | None = None,
        thinking_effort: str | None = None,
        client_turn_id: str | None = None,
    ) -> str:
        entry = self._require_entry(session_id)
        # The driver call and its recorded user_input already need the same
        # ordering lock (as approval answers do below). It also gives a retry
        # a single atomic boundary: a duplicate waits for the first dispatch
        # to either fail, or publish the turn ID it must return.
        with entry.lock:
            accepted = self._accepted_turn_id(entry, client_turn_id)
            if accepted is not None:
                return accepted
            with self._preparing_turn(entry):
                return self._send_turn_locked(
                    entry,
                    text,
                    images=images,
                    model=model,
                    thinking_effort=thinking_effort,
                    client_turn_id=client_turn_id,
                )

    def submit_turn(
        self,
        session_id: str,
        *,
        prepare: Callable[[], tuple[str, list | None]],
        model: str | None = None,
        thinking_effort: str | None = None,
        client_turn_id: str | None = None,
    ) -> tuple[str, bool]:
        """Prepare and dispatch a turn behind the client-ID admission lock.

        HTTP requests persist image attachments while preparing a turn. Keeping
        that work inside this lock means a duplicate retry returns before it
        can create orphaned files or update preferences a second time.
        """
        entry = self._require_entry(session_id)
        with entry.lock:
            accepted = self._accepted_turn_id(entry, client_turn_id)
            if accepted is not None:
                return accepted, True
            # Refuse before preparing, so a refused turn leaves no files.
            if self.is_draining():
                raise RuntimeError(_DRAINING_ERROR)
            with self._preparing_turn(entry):
                text, images = prepare()
                return (
                    self._send_turn_locked(
                        entry,
                        text,
                        images=images,
                        model=model,
                        thinking_effort=thinking_effort,
                        client_turn_id=client_turn_id,
                    ),
                    False,
                )

    @staticmethod
    def _accepted_turn_id(entry: _Entry, client_turn_id: str | None) -> str | None:
        if not client_turn_id:
            return None
        accepted = entry.accepted_client_turns.get(client_turn_id)
        if accepted is not None:
            entry.accepted_client_turns.move_to_end(client_turn_id)
        return accepted

    @staticmethod
    def _remember_accepted_turn(
        entry: _Entry, client_turn_id: str | None, turn_id: str
    ) -> None:
        if not client_turn_id:
            return
        entry.accepted_client_turns[client_turn_id] = turn_id
        entry.accepted_client_turns.move_to_end(client_turn_id)
        if len(entry.accepted_client_turns) > _MAX_ACCEPTED_CLIENT_TURNS:
            entry.accepted_client_turns.popitem(last=False)

    def _send_turn_locked(
        self,
        entry: _Entry,
        text: str,
        *,
        images: list | None,
        model: str | None,
        thinking_effort: str | None,
        client_turn_id: str | None,
    ) -> str:
        if entry.awaiting == "approval":
            raise PermissionError("approval pending; answer it first")
        if self.is_draining():
            raise RuntimeError(_DRAINING_ERROR)
        if images and not entry.adapter.capabilities.attachments:
            raise UnsupportedHarnessOperation(
                f"{entry.harness} does not support attachments"
            )
        guard_persistent_turn = bool(
            getattr(entry.adapter, "persistent_turn_guard", False)
        )
        if guard_persistent_turn:
            with entry.turn_lock:
                if entry.turn_active:
                    raise RuntimeError("turn already in flight")
                entry.turn_active = True
        if model:
            entry.model = model
        turn_id = client_turn_id or f"turn-{uuid4()}"
        # Dispatch first: Codex/Agy raise RuntimeError here ("turn already in
        # flight" / "driver is closed") when a turn cannot be accepted, and
        # we must not record a user_input event for a turn that was never sent.
        try:
            if images:
                entry.adapter.send_attachments(
                    entry.driver,
                    text,
                    turn_id,
                    images,
                    model=model,
                    thinking_effort=thinking_effort,
                )
            else:
                entry.adapter.send_turn(
                    entry.driver,
                    text,
                    turn_id,
                    images=images,
                    model=model,
                    thinking_effort=thinking_effort,
                )
        except Exception:
            if guard_persistent_turn:
                with entry.turn_lock:
                    entry.turn_active = False
            raise
        self._remember_accepted_turn(entry, client_turn_id, turn_id)
        payload: dict = {}
        if images:
            # Metadata only — the base64 payload never enters the event stream
            # (events are pushed to the hub and replayed later).
            payload["attachments"] = [
                {"path": image["path"], "media_type": image["media_type"]}
                for image in images
            ]
        entry.driver.emit(
            StructuredMessage(
                type="user_input",
                role="user",
                text=text,
                turn_id=turn_id,
                payload=payload,
            )
        )
        return turn_id

    def answer_permission(
        self, session_id: str, request_id: str, decision: str, note: str | None
    ) -> None:
        entry = self._require_entry(session_id)
        # Dispatch and record under one lock hold.
        #
        # Dispatch still comes first: Codex/Agy/DeepSeek always raise here (no
        # wire-level approval channel), and a driver that rejected the decision
        # must not leave a phantom approval_response behind.
        #
        # What changed is the lock. Releasing it between the two let the CLI
        # produce its next output while the approval_response was still
        # unrecorded, and `emit` assigns sequence numbers under this lock -- so
        # the driver's stdout-pump thread could take the lower seq and a
        # transcript could show the assistant acting before the approval that
        # allowed it (drover#273). Holding it across both closes that window
        # without reordering anything: the pump waits, and the failure case
        # still records nothing because the raise happens before the emit.
        with entry.lock:
            entry.adapter.answer_permission(entry.driver, request_id, decision, note)
            entry.driver.emit(
                StructuredMessage(
                    type="approval_response",
                    role="user",
                    text=decision,
                    payload={
                        "request_id": request_id,
                        "decision": decision,
                        "note": note,
                    },
                )
            )

    @contextmanager
    def _preparing_turn(self, entry: _Entry):
        with entry.control_lock:
            entry.preparing = True
        accepted = False
        try:
            yield
            accepted = True
        finally:
            with entry.control_lock:
                entry.preparing = False
                pending = entry.interrupt_pending
                entry.interrupt_pending = False
            if accepted and pending:
                entry.adapter.interrupt(entry.driver)

    def interrupt(self, session_id: str) -> None:
        entry = self._require_entry(session_id)
        with entry.control_lock:
            if entry.preparing:
                entry.interrupt_pending = True
                return
        entry.adapter.interrupt(entry.driver)

    def end(self, session_id: str) -> None:
        entry = self._require_entry(session_id)
        entry.driver.emit(
            StructuredMessage(
                type="status",
                role="system",
                text="session.terminated",
                payload={"session_status": "terminated", "turn_complete": True},
            )
        )

    def close(self, session_id: str) -> None:
        with self._entries_lock:
            entry = self._entries.pop(session_id, None)
        if entry is not None:
            entry.adapter.close(entry.driver)

    def _require_entry(self, session_id: str) -> _Entry:
        with self._entries_lock:
            entry = self._entries.get(session_id)
        if entry is None:
            raise KeyError(f"unknown structured session {session_id!r}")
        return entry

    def _discard_entry(self, session_id: str, expected: _Entry) -> None:
        with self._entries_lock:
            if self._entries.get(session_id) is expected:
                self._entries.pop(session_id, None)
