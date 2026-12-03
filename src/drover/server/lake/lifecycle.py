"""One explicit exporter lifecycle; startup never provisions or retries legacy."""

import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from drover.server.runtime_observability import activity

from .export_guard import GUARD_SCHEMA
from .exporter import LakeOutboxExporter
from .freshness import freshness_status, read_freshness
from .runtime import LakeError, sanitize_detail
from .serving import HistoryConnection, lake_spec, selected_config
from .serving_proof import catalog_identity

log = logging.getLogger(__name__)

# Exports between serving-proof checkpoints: ~5 min at prod's peak rate of
# ~11/min. Every serving child re-checks the receipts since the checkpoint;
# at 500 that averaged ~0.5 s of each MCP read (drover#778). A checkpoint is
# one maintenance-lane child, so this costs ~1.5 s per 50 exports.
CHECKPOINT_EVERY_EXPORTS = 50
CONTEXT_REFRESH_SECONDS = 60
MAX_RESTARTS = 5
RESTART_BACKOFF_SECONDS = 1
RECOVERY_RETRY_INITIAL_SECONDS = 5 * 60
RECOVERY_RETRY_MAX_SECONDS = 60 * 60
FRESHNESS_POLL_SECONDS = 10
CANCELLATION_GRACE_SECONDS = 35

# SQLSTATEs for a missing schema (3F000) or function (42883).
_MISSING_GUARD_SQLSTATES = {"3F000", "42883"}


def _guard_missing(exc: BaseException) -> bool:
    """True when the catalog lacks the drover_lake_export schema or activate()."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if getattr(
            exc, "sqlstate", None
        ) in _MISSING_GUARD_SQLSTATES and GUARD_SCHEMA in str(exc):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _cause(exc: BaseException, config) -> str:
    """Sanitized exception class and first line; never a DSN or password."""
    secrets = [
        os.environ.get(value)
        for name in ("exporter_dsn_env", "reader_dsn_env", "catalog_dsn_env")
        if isinstance(value := getattr(config.analytics, name, None), str)
    ]
    cause = (
        RuntimeError(exc.detail) if isinstance(exc, LakeError) and exc.detail else exc
    )
    return sanitize_detail(cause, *secrets)


class ExporterLifecycle:
    def __init__(self, config):
        self.config = config
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = None
        self._error = None
        self._running = False
        self._exports_since_checkpoint = 0
        self._restarts = 0
        self._snapshot = {"freshness_error": "lake_freshness_unavailable"}
        self._monitor = None
        self._started = False
        self._recovering = False
        self._owner_lock = threading.Lock()
        self._owner = None
        self._maintenance_requested = threading.Event()
        self._maintenance_paused = threading.Event()
        self._maintenance_lock = threading.Lock()
        self._batch_started_at = None
        self._cancel_requested_at = None
        self._cancellation_stuck = False
        self._attempt_started_at = None
        self._recovery_exhausted = False
        self._recovery_escalations = 0
        self._recovery_retry_count = 0
        self._recovery_retry_delay_seconds = RECOVERY_RETRY_INITIAL_SECONDS
        self._recovery_retry_next_delay_seconds = RECOVERY_RETRY_INITIAL_SECONDS
        self._next_recovery_retry_at = None
        self._next_recovery_retry_monotonic = None
        self._batch_deadline = (
            getattr(config.analytics, "exporter_recovery_deadline_seconds", 120)
            if hasattr(config, "analytics")
            else 120
        )
        self._context_writer = None
        self._next_context_refresh_monotonic = 0.0

    def start(self, *, shutdown_event):
        if self._thread is not None:
            raise LakeError("lake_exporter_already_started")
        self._thread = threading.Thread(
            target=self._supervise,
            args=(shutdown_event,),
            name="ducklake-exporter",
            daemon=True,
        )
        self._monitor = threading.Thread(
            target=self._watch_freshness,
            args=(shutdown_event,),
            name="ducklake-freshness",
            daemon=True,
        )
        self._monitor.start()
        self._thread.start()
        if not self._ready.wait(10):
            self._stop.set()
            raise LakeError("lake_exporter_start_deadline")
        if self._error and not self._started:
            self.stop()
            raise LakeError(self._error)

    def _watch_batch(self):
        now = time.monotonic()
        cancellation_stuck = False
        with self._owner_lock:
            owner = self._owner
            started = self._batch_started_at
            if owner is None or self._stop.is_set():
                return
            if self._cancel_requested_at is not None:
                if now - self._cancel_requested_at >= CANCELLATION_GRACE_SECONDS:
                    # Python threads cannot be force-killed safely. Request a
                    # exporter shutdown; never overlap fence owners.
                    self._cancellation_stuck = True
                    self._error = "lake_export_cancellation_stuck"
                    cancellation_stuck = True
                else:
                    return
            if cancellation_stuck:
                owner = None
            elif started is None or now - started < self._batch_deadline:
                return
            else:
                self._cancel_requested_at = now
        if cancellation_stuck:
            self._schedule_recovery_retry()
            return
        log.warning("DuckLake batch recovery deadline exceeded; cancelling owner")
        # Older libpq cancellation can block despite the supplied timeout.
        # Keep the watchdog responsive while the captured owner pins its borrow
        # until cancellation returns. No replacement can enter before it exits.
        threading.Thread(
            target=self._cancel_owner,
            args=(owner,),
            name="ducklake-export-cancel",
            daemon=True,
        ).start()

    @staticmethod
    def _cancel_owner(owner):
        try:
            owner.cancel()
        except Exception:
            log.warning("DuckLake exporter cancellation request failed")

    def _watch_freshness(self, shutdown):
        while not self._stop.is_set() and not shutdown.is_set():
            self._watch_attempt(shutdown)
            self._watch_batch()
            try:
                self._snapshot = read_freshness(self.config.duckdb_path)
            except Exception:
                self._snapshot = {
                    **self._snapshot,
                    "freshness_error": "lake_freshness_unavailable",
                }
            self._stop.wait(FRESHNESS_POLL_SECONDS)

    def _watch_attempt(self, shutdown):
        """Fail fast if recovery wedges before it owns a cancellable batch.

        Ownership acquisition and the serving proof happen before ``_owner`` is
        registered. A catalog lock in either step used to leave the supervisor
        thread alive forever, so neither the batch watchdog nor the restart cap
        could make progress.
        """
        now = time.monotonic()
        with self._owner_lock:
            started = self._attempt_started_at
            owner = self._owner
            expired = (
                started is not None
                and owner is None
                and now - started >= self._batch_deadline
            )
            if expired:
                self._error = "lake_export_recovery_deadline"
        if expired:
            self._schedule_recovery_retry()

    def _supervise(self, shutdown):
        while not self._stop.is_set() and not shutdown.is_set():
            if self._maintenance_requested.is_set():
                # Only acknowledge after _run's context has released its
                # lifetime catalog fence, never while an export is in flight.
                self._maintenance_paused.set()
                while self._maintenance_requested.is_set():
                    if self._stop.wait(0.1) or shutdown.is_set():
                        return
                self._maintenance_paused.clear()
                continue
            self._run(shutdown)
            if not self._started or self._stop.is_set() or shutdown.is_set():
                return
            if self._maintenance_requested.is_set():
                continue
            if self._recovery_exhausted:
                with self._owner_lock:
                    retry_due = self._next_recovery_retry_monotonic is None
                if retry_due:
                    self._schedule_recovery_retry(reschedule=True)
                if self._wait_for_recovery_retry(shutdown):
                    return
                continue
            if self._restarts >= MAX_RESTARTS:
                self._schedule_recovery_retry()
                if self._wait_for_recovery_retry(shutdown):
                    return
                continue
            self._recovering = True
            self._restarts += 1
            # Ownership has exited before a replacement acquires a new fence.
            delay = min(30, RESTART_BACKOFF_SECONDS * 2 ** (self._restarts - 1))
            if self._stop.wait(delay) or shutdown.is_set():
                self._recovering = False
                return
            self._recovering = False

    def _schedule_recovery_retry(self, *, reschedule=False):
        """Degrade analytics and schedule one capped retry without stopping the hub."""
        with self._owner_lock:
            if self._recovery_exhausted and not reschedule:
                return False
            previously_exhausted = self._recovery_exhausted
            delay = self._recovery_retry_next_delay_seconds
            self._recovery_exhausted = True
            self._recovering = True
            self._recovery_escalations += 1
            self._recovery_retry_count += 1
            self._recovery_retry_delay_seconds = delay
            self._recovery_retry_next_delay_seconds = min(
                RECOVERY_RETRY_MAX_SECONDS, delay * 2
            )
            self._next_recovery_retry_monotonic = time.monotonic() + delay
            self._next_recovery_retry_at = (
                datetime.now(timezone.utc) + timedelta(seconds=delay)
            ).isoformat()
        if previously_exhausted:
            log.warning(
                "DuckLake recovery retry failed: error=%s; "
                "next analytics retry scheduled in %ss; API and relay remain available",
                self._error,
                delay,
            )
        else:
            log.warning(
                "DuckLake recovery exhausted: error=%s restarts=%s; "
                "analytics retry scheduled in %ss; API and relay remain available",
                self._error,
                self._restarts,
                delay,
            )
        return True

    def _wait_for_recovery_retry(self, shutdown):
        with self._owner_lock:
            due = self._next_recovery_retry_monotonic
        delay = max(0.0, due - time.monotonic()) if due is not None else 0.0
        if self._stop.wait(delay) or shutdown.is_set():
            return True
        with self._owner_lock:
            self._restarts = 0
            self._next_recovery_retry_at = None
            self._next_recovery_retry_monotonic = None
        return False

    def _record_recovery_success(self):
        with self._owner_lock:
            if not self._recovery_exhausted:
                return
            self._recovery_exhausted = False
            self._recovering = False
            self._restarts = 0
            self._cancellation_stuck = False
            self._error = None
            self._recovery_retry_count = 0
            self._recovery_retry_delay_seconds = RECOVERY_RETRY_INITIAL_SECONDS
            self._recovery_retry_next_delay_seconds = RECOVERY_RETRY_INITIAL_SECONDS
            self._next_recovery_retry_at = None
            self._next_recovery_retry_monotonic = None
        log.warning("DuckLake exporter recovery succeeded; normal exports resumed")

    def _run(self, shutdown):
        with self._owner_lock:
            self._attempt_started_at = time.monotonic()
        try:
            # Create, use and release the dedicated fence on this owner thread.
            with LakeOutboxExporter(
                control_path=self.config.duckdb_path,
                spec=lake_spec(self.config.analytics, exporter=True),
            ) as exporter:
                # Both explicitly configured credentials must address the same
                # catalog. Do not rely on ambient path registration for startup.
                _check_export_catalog(self.config, exporter)
                if self.config.analytics.retire_legacy_writers:
                    from .writer_gate import activate_retirement

                    if (
                        selected_config(self.config.duckdb_path)
                        != self.config.analytics
                    ):
                        raise LakeError("lake_retirement_config_mismatch")
                    activate_retirement(self.config.duckdb_path)
                from .task_projection import refresh_if_provisioned

                refresh_if_provisioned(
                    self.config.duckdb_path, lake_fence=getattr(exporter, "fence", None)
                )
                with self._owner_lock:
                    self._owner = exporter
                    self._cancel_requested_at = None
                self._started = True
                self._running = True
                self._ready.set()
                self._refresh_context_source(exporter, force=True)
                # A restart after a long run must not wait 500 exports to bound
                # the serving check again.
                self._checkpoint(exporter)
                while (
                    not self._stop.is_set()
                    and not shutdown.is_set()
                    and not self._maintenance_requested.is_set()
                ):
                    if self.config.analytics.retire_legacy_writers:
                        from .writer_gate import legacy_derived_write

                        with legacy_derived_write(self.config.duckdb_path) as allowed:
                            if (
                                selected_config(self.config.duckdb_path)
                                != self.config.analytics
                            ):
                                raise LakeError("lake_retirement_config_mismatch")
                            if allowed:
                                raise LakeError("lake_retirement_lost")
                            result = self._export_batch(exporter)
                            if result and (
                                result.get("exported") or result.get("acknowledged")
                            ):
                                refresh_if_provisioned(
                                    self.config.duckdb_path,
                                    lake_fence=getattr(exporter, "fence", None),
                                )
                            self._advance_context_coverage(
                                exporter,
                                exported=bool(
                                    result
                                    and (
                                        result.get("exported")
                                        or result.get("acknowledged")
                                    )
                                ),
                            )
                    else:
                        result = self._export_batch(exporter)
                        if result and (
                            result.get("exported") or result.get("acknowledged")
                        ):
                            refresh_if_provisioned(
                                self.config.duckdb_path,
                                lake_fence=getattr(exporter, "fence", None),
                            )
                        self._advance_context_coverage(
                            exporter,
                            exported=bool(
                                result
                                and (
                                    result.get("exported") or result.get("acknowledged")
                                )
                            ),
                        )
                    self._record_recovery_success()
                    if result and result.get("acknowledged"):
                        self._exports_since_checkpoint += 1
                        if self._exports_since_checkpoint >= CHECKPOINT_EVERY_EXPORTS:
                            self._checkpoint(exporter)
                    self._stop.wait(0.25)
        except BaseException as exc:
            if self._cancellation_stuck:
                self._error = "lake_export_cancellation_stuck"
            elif self._cancel_requested_at is not None:
                self._error = "lake_export_recovery_deadline"
            elif isinstance(exc, LakeError):
                self._error = exc.code
            elif _guard_missing(exc):
                self._error = "lake_export_not_provisioned"
            else:
                self._error = "lake_export_unavailable"
            log.warning(
                "DuckLake exporter stopped: %s (%s)",
                self._error,
                _cause(exc, self.config),
            )
        finally:
            with self._owner_lock:
                self._owner = None
                self._batch_started_at = None
                self._cancel_requested_at = None
                self._attempt_started_at = None
            self._running = False
            self._ready.set()

    def _export_batch(self, exporter):
        # Only this operation owns the registered cancellable control borrow
        # and isolated publisher. Projection/checkpoint have separate deadlines.
        with activity("ducklake_export_batch", kind="background"):
            with self._owner_lock:
                self._batch_started_at = time.monotonic()
            try:
                result = exporter.run_once()
                with self._owner_lock:
                    cancelled = self._cancel_requested_at is not None
                    self._batch_started_at = None
                if cancelled:
                    # Cancellation may race a completed acknowledgement. The
                    # durable ack is retained, but this owner must still unwind.
                    raise LakeError("lake_export_recovery_deadline")
                return result
            finally:
                with self._owner_lock:
                    self._batch_started_at = None

    def _refresh_context_source(self, exporter, *, force):
        """Publish an opted-in source through the exporter's existing fence.

        This preserves the former worker's sixty-second cadence for derived
        memory changes.  It is deliberately not called for every export: a
        complete immutable source can be recertified against a new lake
        binding without duplicating its rows.
        """
        if not getattr(self.config, "context_containers_enabled", False):
            return
        now = time.monotonic()
        if not force and now < self._next_context_refresh_monotonic:
            return
        self._next_context_refresh_monotonic = now + CONTEXT_REFRESH_SECONDS
        from drover.server.context_writer import ContextContainerWriter

        if self._context_writer is None:
            self._context_writer = ContextContainerWriter(self.config.duckdb_path)
        with activity("ducklake_context_refresh", kind="background"):
            try:
                self._context_writer.run_once(apply=True, lake_fence=exporter.fence)
            except Exception as exc:  # noqa: BLE001 - exporter remains authoritative
                log.warning("context container pass failed (%s)", type(exc).__name__)

    def _advance_context_coverage(self, exporter, *, exported):
        """Certify a retained source after export, then keep its normal cadence."""
        if not getattr(self.config, "context_containers_enabled", False):
            return
        if exported:
            from . import coverage

            with activity("ducklake_context_recertify", kind="background"):
                try:
                    coverage.certify(
                        self.config.duckdb_path,
                        "contexts",
                        lake_fence=exporter.fence,
                    )
                except LakeError as exc:
                    # An initially missing source is produced below. Other
                    # failures remain observable and never make an export
                    # claim a context receipt it could not certify.
                    if exc.code != "analytics_coverage_absent":
                        log.warning(
                            "context coverage recertification failed (%s)", exc.code
                        )
                except Exception as exc:  # noqa: BLE001 - exporter stays authoritative
                    log.warning(
                        "context coverage recertification failed (%s)",
                        type(exc).__name__,
                    )
        self._refresh_context_source(exporter, force=False)

    def _checkpoint(self, exporter):
        """Advance the serving checkpoint; a failure leaves serving to the
        full check and never stops exports."""
        from .serving_proof import advance_checkpoint

        self._exports_since_checkpoint = 0
        with activity("ducklake_serving_checkpoint", kind="background"):
            try:
                record = advance_checkpoint(
                    lake_spec(self.config.analytics),
                    self.config.analytics.verification_sha256,
                    fence=exporter.fence,
                )
            except Exception as exc:  # noqa: BLE001 - exports must keep running
                log.warning(
                    "serving proof checkpoint not advanced: %s (%s)",
                    exc.code if isinstance(exc, LakeError) else "unexpected",
                    _cause(exc, self.config),
                )
                return
        if record is not None:
            log.info(
                "serving proof checkpoint at snapshot %s (%s exports since proof)",
                record["snapshot"],
                record["exports"],
            )

    @contextmanager
    def pause_for_maintenance(self, *, timeout_seconds=180):
        """Finish the current batch and relinquish ownership, then resume.

        A deadline is not permission to cancel a live writer or compact beside
        it. The maintenance process must still acquire its database fences.
        """
        if not self._maintenance_lock.acquire(blocking=False):
            raise LakeError("lake_maintenance_already_requested")
        self._maintenance_paused.clear()
        self._maintenance_requested.set()
        try:
            if not self._maintenance_paused.wait(timeout_seconds):
                raise LakeError("lake_exporter_maintenance_pause_deadline")
            if self._stop.is_set():
                raise LakeError("lake_exporter_stopping")
            yield
        finally:
            self._maintenance_requested.clear()
            self._maintenance_lock.release()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            if self._recovery_exhausted and self._thread.is_alive():
                # A wedged exporter is a daemon. A later administrative hub
                # shutdown must not block behind it.
                return
            self._thread.join(35)
            if self._thread.is_alive():
                raise LakeError("lake_exporter_stop_deadline")

        if self._monitor is not None:
            self._monitor.join(5)

    def health(self):
        health = freshness_status(
            self._snapshot,
            running=self._running and not self._cancellation_stuck,
            last_error=self._error,
            restarts=self._restarts,
        )
        health["recovery_deadline_seconds"] = self._batch_deadline
        health["recovery_pending"] = self._recovering or (
            self._cancel_requested_at is not None and not self._cancellation_stuck
        )
        with self._owner_lock:
            attempt_age = (
                max(0.0, time.monotonic() - self._attempt_started_at)
                if self._attempt_started_at is not None
                else 0.0
            )
        health["recovery_attempt_age_seconds"] = attempt_age
        health["recovery_escalation_count"] = self._recovery_escalations
        health["recovery_exhausted"] = self._recovery_exhausted
        health["recovery_retry_count"] = self._recovery_retry_count
        health["recovery_retry_delay_seconds"] = self._recovery_retry_delay_seconds
        health["recovery_next_retry_at"] = self._next_recovery_retry_at
        # Keep the former service-manager fields while callers migrate to
        # recovery_exhausted. Exporter recovery no longer restarts the hub.
        health["restart_requested"] = False
        health["recovery_crash_loop_guarded"] = False
        health["recovery_restart_requests_last_hour"] = 0
        health["recovery_next_restart_at"] = self._next_recovery_retry_at
        if self._recovery_exhausted:
            health["recovery_action"] = (
                "Analytics retry scheduled after recovery exhaustion; API and relay "
                "remain available."
            )
        elif health["recovery_pending"]:
            health["recovery_action"] = (
                "Supervised restart scheduled; check exporter logs and connectivity."
            )
        return health


def selected_exporter(config):
    if config.analytics.backend == "legacy":
        from drover.server.control_exporter import ControlOutboxExporter

        return ControlOutboxExporter(
            control_path=config.duckdb_path,
            analytical_path=config.duckdb_path,
            parquet_dir=config.parquet_dir,
            acknowledgement_retention_days=config.control_store.outbox_retention_days,
        )
    # Restart-selected DuckLake is a complete read/write selection. A separate
    # opt-in bit used to leave a hub serving the lake while silently not
    # exporting new control events; do not permit that split brain.
    return ExporterLifecycle(config)


def _check_export_catalog(config, exporter):
    reader = lake_spec(config.analytics)
    if catalog_identity(reader) != catalog_identity(exporter.spec):
        raise LakeError("lake_export_catalog_mismatch")
    with HistoryConnection(config.analytics, exporter_check=True) as history:
        history.execute("SELECT 1")


def export_ingested_events(config, dedup_keys, *, timeout_seconds=30, max_passes=100):
    """Synchronously publish a CLI file, bounded by passes and elapsed time.

    Check canonical dedup keys rather than incoming IDs: a retry may name an
    already committed event differently. Never report success for rejected or
    still outstanding rows. Each pass retains the normal byte/count limits.
    """
    import time
    from contextlib import nullcontext

    from drover.server.db import control_plane_connection

    keys = sorted(set(dedup_keys))
    if not keys:
        return
    if config.analytics.backend == "legacy":
        owner = nullcontext(selected_exporter(config))
    else:
        owner = LakeOutboxExporter(
            control_path=config.duckdb_path,
            spec=lake_spec(config.analytics, exporter=True),
        )
    deadline = time.monotonic() + timeout_seconds
    with owner as exporter:
        if config.analytics.backend == "ducklake":
            _check_export_catalog(config, exporter)
        for _ in range(max_passes):
            # CLI publication bypasses only the legacy flush delay, retaining
            # its byte/count limits and the hub's default 5s background age.
            if config.analytics.backend == "legacy":
                exporter.run_once(force_flush=True)
            else:
                exporter.run_once()
            outstanding = 0
            with control_plane_connection(config.duckdb_path) as control:
                for offset in range(0, len(keys), 1000):
                    chunk = keys[offset : offset + 1000]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = control.execute(
                        f"""SELECT o.state, o.rejection_reason
                        FROM harness_events e JOIN control_outbox_events o
                        ON o.event_id=e.event_id
                        WHERE e.dedup_key IN ({placeholders})""",
                        chunk,
                    ).fetchall()
                    outstanding += len(chunk) - len(rows)
                    for state, reason in rows:
                        if state == "rejected":
                            raise RuntimeError(f"incoming event rejected: {reason}")
                        outstanding += state != "acknowledged"
            if not outstanding:
                if config.analytics.backend == "ducklake":
                    from .task_projection import refresh_if_provisioned

                    refresh_if_provisioned(
                        config.duckdb_path, lake_fence=exporter.fence
                    )
                return
            if time.monotonic() >= deadline:
                break
    raise RuntimeError("incoming export deadline: events remain unacknowledged")
