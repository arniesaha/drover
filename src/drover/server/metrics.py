"""Prometheus metrics surface for the Drover runtime."""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import socket
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence
from urllib.parse import quote, urlencode, urlparse

from drover.config import FavoriteCwd, LifecycleConfig
from drover.server.control_store import is_postgres_control_store
from drover.server.db import (
    control_plane_connection,
    control_plane_path,
    copy_analytical_snapshot,
    open_duckdb_connection,
    snapshot_scratch_root,
)
from drover.server.harness.capabilities import InvalidCapabilities
from drover.server.harness.daemon import native_transcript_for_session
from drover.server.harness.liveness import host_liveness
from drover.server.harness.model_catalog import (
    MAX_CATALOG_WIRE_BYTES,
    CatalogEnvelope,
    catalog_wire_bytes,
)
from drover.server.harness.model_catalog.models import MAX_ID_LENGTH
from drover.server.harness.models import effective_awaiting
from drover.server.harness.recap_jobs import LiveRecap
from drover.server.harness.recap_prompt import (
    FALLBACK_RECAP_SOURCE,
    fallback_live_recap,
    normalize_live_recap,
)
from drover.server.harness.registry import (
    HarnessRegistry,
    HostBusyError,
    HostRetiredError,
)
from drover.server.harness.schema import (
    audit_legacy_harness_event_sequences,
    migrate_legacy_harness_event_sequences,
)
from drover.server.jobs import RedisJobStream
from drover.server.observatory import pipeline_observatory_snapshot
from drover.server.quality import format_prometheus, quality_snapshot
from drover.server.readiness import ReadinessProbe

if TYPE_CHECKING:
    from drover.server.advisory.service import InsightFilters, InsightsService
    from drover.server.cockpit.service import CockpitService
    from drover.server.harness.models import HarnessHost
    from drover.server.relay_manager import RelayManager

log = logging.getLogger("drover.metrics")

#: How long a second caller waits for the fleet listing already being built.
#:
#: Short: it exists so concurrent pollers share one render, not so they queue.
#: Past this the honest answer is that the server is busy, which at least tells
#: the client to wait rather than to ask again immediately.
HARNESS_BUSY_WAIT_SECONDS = 2.0


class HarnessRenderBusy(RuntimeError):
    """The fleet listing could not be produced inside its budget."""


#: Ceiling on how many archived sessions a caller may ask a fleet render for.
#: Above this the payload stops being a fleet view and starts being a history
#: export, which belongs on a paged endpoint rather than the 5s poll.
MAX_ARCHIVED_SESSION_LIMIT = 100

#: Distinguishes "caller did not specify" from an explicit ``None`` (meaning
#: no cap at all), so the collector default can apply only to the former.
_UNSET_ARCHIVED_LIMIT: Any = object()


# Floor on any hub->harnessd budget that rides a relay connection.
#
# The tightest budgets in the system (1.0s reconcile, 2.0s native transcript)
# were chosen for a LAN dial, where they are generous. Over a funnel from
# cellular they are not budgets at all: they expire while the spoke's loopback
# call is still running, the hub 502s, and -- because the transcript endpoint
# is polled -- each expiry leaves another orphaned thread on the laptop.
#
# 5s rather than more: this floor stacks with RelayManager.open_channel's own
# 10s on the terminal-attach path (reconcile, then open), so it has to stay
# small enough that the worst case is still a wait a user will sit through.
# Presence is now trustworthy within a minute, so a live relay socket is
# decent evidence the host is really there and worth waiting for.
RELAY_MIN_TIMEOUT_S = 5.0

# How long the hub waits for a host to create a session.
#
# Every other hub->harnessd call reads state and answers in milliseconds. A
# create is the one that does work: it cuts a per-session worktree, starts a
# driver, and delivers the first turn before it can reply. Measured on the hub
# those cost 0.33s, and 3.87s for the whole create-with-prompt, so the 15s
# default is normally ample -- but a create that overruns it leaves the daemon
# writing its reply into a closed socket, and the session it made is then
# known only to the host.
#
# Deliberately generous rather than tuned: the cost of waiting is a slow
# handoff, and the cost of not waiting is a session the hub cannot see.
CREATE_SESSION_TIMEOUT_S = 120.0
# How long creating a session waits for a freshly attached spoke to prove it is
# reading its socket. Only ever spent on a connection that has not yet sent a
# frame; the hub pings on attach, so a working spoke costs a round trip and a
# reconnect does not become a spurious refusal.
RELAY_PROOF_TIMEOUT_S = 2.0

# How long the hub waits for a host to complete a typed path.
#
# The opposite trade to a create: this fires on every keystroke in the working
# directory field, and the reply is a single `os.scandir` on the host. Waiting
# is worthless here -- a completion that arrives after the next keystroke is
# already stale -- so an unreachable or wedged host must fail fast enough that
# the field can show an inline hint and the user can keep typing. Explicitly
# not CREATE_SESSION_TIMEOUT_S: 120s of held connection per keystroke is how a
# suggestion list turns into an outage.
FS_COMPLETE_TIMEOUT_S = 3.0
# Listing opens child directories and checks Git metadata, unlike completion.
FS_LIST_TIMEOUT_S = 15.0
_MAX_CONTENT_BUNDLE_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_CONTENT_VERSION_RESPONSE_BYTES = 256 * 1024

_RECOVERY_UNAVAILABLE = (
    "Session cannot be resumed after the harness restart. "
    "Continue it in a new session."
)

_MEMORY_JOB_STATUSES = (
    "pending",
    "running",
    "retry_wait",
    "dead_lettered",
    "quarantined",
)


def _valid_advisory_target_ids(value: Any) -> bool:
    if not isinstance(value, list) or not value or len(value) > 256:
        return False
    if any(
        not isinstance(item, str)
        or not item
        or len(item) > 256
        or item.strip() != item
        or item in {".", ".."}
        or "/" in item
        or "\\" in item
        for item in value
    ):
        return False
    return len(set(value)) == len(value)


def _validate_advisory_content_bundle(
    payload: Any, *, requested_ids: list[str]
) -> None:
    if not isinstance(payload, dict) or set(payload) != {
        "bundle_hash",
        "created_at",
        "targets",
    }:
        raise ValueError("content bundle response has invalid fields")
    if not _is_sha256(payload["bundle_hash"]):
        raise ValueError("content bundle response has invalid bundle_hash")
    try:
        created_at = datetime.fromisoformat(payload["created_at"])
    except (TypeError, ValueError) as exc:
        raise ValueError("content bundle response has invalid created_at") from exc
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ValueError("content bundle response has invalid created_at")
    targets = payload["targets"]
    if not isinstance(targets, list) or len(targets) != len(requested_ids):
        raise ValueError("content bundle response has invalid targets")
    returned_ids: list[str] = []
    hash_pairs: list[tuple[str, str]] = []
    for target in targets:
        if not isinstance(target, dict) or set(target) != {
            "target_id",
            "content_hash",
            "redacted_content",
        }:
            raise ValueError("content bundle response has invalid target fields")
        if not isinstance(target["target_id"], str):
            raise ValueError("content bundle response has invalid target ID")
        if not _is_sha256(target["content_hash"]):
            raise ValueError("content bundle response has invalid content_hash")
        if not isinstance(target["redacted_content"], str):
            raise ValueError("content bundle response has invalid redacted content")
        computed_content_hash = hashlib.sha256(
            target["redacted_content"].encode("utf-8")
        ).hexdigest()
        if target["content_hash"] != computed_content_hash:
            raise ValueError("content bundle response content_hash does not match")
        returned_ids.append(target["target_id"])
        hash_pairs.append((target["target_id"], target["content_hash"]))
    if returned_ids != requested_ids:
        raise ValueError("content bundle response target IDs do not match request")
    computed_bundle_hash = hashlib.sha256(
        json.dumps(
            hash_pairs,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    if payload["bundle_hash"] != computed_bundle_hash:
        raise ValueError("content bundle response bundle_hash does not match")


def _validate_advisory_content_version(
    payload: Any, *, requested_ids: list[str]
) -> None:
    if not isinstance(payload, dict) or set(payload) != {"bundle_hash", "targets"}:
        raise ValueError("content version response has invalid fields")
    if not _is_sha256(payload["bundle_hash"]):
        raise ValueError("content version response has invalid bundle_hash")
    targets = payload["targets"]
    if not isinstance(targets, list) or len(targets) != len(requested_ids):
        raise ValueError("content version response has invalid targets")
    returned_ids: list[str] = []
    hash_pairs: list[tuple[str, str]] = []
    for target in targets:
        if not isinstance(target, dict) or set(target) != {
            "target_id",
            "content_hash",
        }:
            raise ValueError("content version response has invalid target fields")
        if not isinstance(target["target_id"], str):
            raise ValueError("content version response has invalid target ID")
        if not _is_sha256(target["content_hash"]):
            raise ValueError("content version response has invalid content_hash")
        returned_ids.append(target["target_id"])
        hash_pairs.append((target["target_id"], target["content_hash"]))
    if returned_ids != requested_ids:
        raise ValueError("content version response target IDs do not match request")
    computed_bundle_hash = hashlib.sha256(
        json.dumps(
            hash_pairs,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    if payload["bundle_hash"] != computed_bundle_hash:
        raise ValueError("content version response bundle_hash does not match")


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _read_bounded_http_body(response: Any, *, max_response_bytes: int | None) -> str:
    if max_response_bytes is None:
        return response.read().decode("utf-8")
    if max_response_bytes <= 0:
        raise ValueError("max_response_bytes must be positive")
    content_length = response.getheader("Content-Length")
    if content_length is not None:
        try:
            declared_bytes = int(content_length)
        except ValueError as exc:
            raise ValueError("harness response has invalid Content-Length") from exc
        if declared_bytes < 0:
            raise ValueError("harness response has invalid Content-Length")
        if declared_bytes > max_response_bytes:
            raise ValueError("harness response exceeds byte limit")
    body = response.read(max_response_bytes + 1)
    if len(body) > max_response_bytes:
        raise ValueError("harness response exceeds byte limit")
    return body.decode("utf-8")


def _with_push_status(body: str, *, include_detail: bool) -> str:
    """Add hub push state to a readiness body without touching its verdict.

    Push is a degraded notification path, never a reason to fail readiness,
    but an operator must be able to see that Apple is refusing the key
    (#439's silent-loss shape) without reading server logs.
    """
    from drover.server.push import push_status

    try:
        payload = json.loads(body)
    except ValueError:
        return body
    if not isinstance(payload, dict):
        return body
    push = push_status()
    payload["push"] = push if include_detail else {"state": push.get("state")}
    return json.dumps(payload, sort_keys=True) + "\n"


def _github_provider_ingestion_readiness(worker: Any) -> dict[str, Any]:
    """Return bounded poller counters without exposing provider exceptions."""
    cursor = "none; exact configured sources are rescanned"
    unavailable = {
        "source": "github_api_polling",
        "state": "unavailable",
        "last_error": "github_provider_ingestion_unavailable",
    }
    try:
        health = worker.health()
    except Exception:  # noqa: BLE001 - readiness must stay advisory
        return unavailable
    if not isinstance(health, Mapping) or health.get("source") != "github_api_polling":
        return unavailable
    result = {
        "source": "github_api_polling",
        "cursor": cursor if health.get("cursor") == cursor else "unavailable",
    }
    for key in ("observed", "advanced", "pending", "unavailable", "rejected"):
        value = health.get(key)
        result[key] = (
            value
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0
            else 0
        )
    result["last_error"] = (
        "github_provider_ingestion_unavailable" if health.get("last_error") else None
    )
    return result


def _native_owner_readiness(runner: Any) -> dict[str, Any]:
    """Return bounded native-owner progress without exposing failure text."""
    unavailable = {
        "state": "unavailable",
        "last_error": "native_owner_unavailable",
    }
    try:
        health = runner.observability()
    except Exception:  # noqa: BLE001 - readiness must stay advisory
        return unavailable
    if not isinstance(health, Mapping):
        return unavailable
    state = health.get("state")
    if state not in {"not_run", "running", "complete", "partial_failure"}:
        return unavailable
    result: dict[str, Any] = {
        "state": state,
        "dispatched": (
            health["dispatched"]
            if isinstance(health.get("dispatched"), int)
            and not isinstance(health["dispatched"], bool)
            and health["dispatched"] >= 0
            else 0
        ),
        "process_active": health.get("process_active") is True,
        "process_waiting": (
            health["process_waiting"]
            if isinstance(health.get("process_waiting"), int)
            and not isinstance(health["process_waiting"], bool)
            and health["process_waiting"] >= 0
            else 0
        ),
        "runs": [],
    }
    observed_at = health.get("at")
    if isinstance(observed_at, str) and len(observed_at) <= 64:
        result["at"] = observed_at
    runs = health.get("runs")
    if not isinstance(runs, list):
        return result
    for run in runs[:20]:
        if not isinstance(run, Mapping):
            continue
        safe_run: dict[str, str] = {}
        for key in (
            "goal_id",
            "run_id",
            "state",
            "error_type",
            "blocked_reason",
        ):
            value = run.get(key)
            if isinstance(value, str) and len(value) <= 256:
                safe_run[key] = value
        if {"goal_id", "run_id", "state"}.issubset(safe_run):
            result["runs"].append(safe_run)
    return result


def _label_value(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(**labels: object) -> str:
    if not labels:
        return ""
    rendered = ",".join(
        f'{key}="{_label_value(value)}"' for key, value in labels.items()
    )
    return f"{{{rendered}}}"


def _metric(name: str, value: object, **labels: object) -> str:
    if isinstance(value, bool):
        metric_value = 1 if value else 0
    elif value is None:
        metric_value = 0
    else:
        metric_value = value
    return f"{name}{_labels(**labels)} {metric_value}"


def _append_details_metrics(lines: list[str], snapshot: dict) -> None:
    summary = (
        snapshot.get("categories", {}).get("summary_coverage", {}).get("details", {})
    )
    embedding = (
        snapshot.get("categories", {}).get("embedding_coverage", {}).get("details", {})
    )
    bundle = snapshot.get("categories", {}).get("bundle_quality", {}).get("details", {})
    span_linkability = (
        snapshot.get("categories", {}).get("span_linkability", {}).get("details", {})
    )
    span_coverage = embedding.get("span_embedding_coverage", {})

    lines.extend(
        [
            "# HELP drover_summary_coverage_percent Percent of event sessions with generated summaries.",
            "# TYPE drover_summary_coverage_percent gauge",
            _metric(
                "drover_summary_coverage_percent",
                summary.get("coverage_percent"),
            ),
            "# HELP drover_event_sessions_without_summary Event sessions missing summaries.",
            "# TYPE drover_event_sessions_without_summary gauge",
            _metric(
                "drover_event_sessions_without_summary",
                summary.get("event_sessions_without_summary"),
            ),
            "# HELP drover_session_embedding_coverage_percent Percent of summaries with session embeddings.",
            "# TYPE drover_session_embedding_coverage_percent gauge",
            _metric(
                "drover_session_embedding_coverage_percent",
                embedding.get("session_embedding_coverage_percent"),
            ),
            "# HELP drover_span_embedding_coverage_percent Percent of spans with semantic embeddings.",
            "# TYPE drover_span_embedding_coverage_percent gauge",
            _metric(
                "drover_span_embedding_coverage_percent",
                span_coverage.get("coverage_percent"),
            ),
            "# HELP drover_bundle_ready_percent Percent of generated summaries ready for handoff bundles.",
            "# TYPE drover_bundle_ready_percent gauge",
            _metric(
                "drover_bundle_ready_percent",
                bundle.get("bundle_ready_percent"),
            ),
            "# HELP drover_openclaw_unmatched_spans OpenClaw/AgentWeave-like spans not linked to native sessions.",
            "# TYPE drover_openclaw_unmatched_spans gauge",
            _metric(
                "drover_openclaw_unmatched_spans",
                span_linkability.get("unmatched_spans", 0),
            ),
        ]
    )


def sequence_health_report(db_path: Path, *, apply: bool = False) -> dict[str, int]:
    """Return aggregate legacy-sequence health, optionally applying migration.

    Dry-runs reuse the migration's read-only classification helper. This
    preserves its exact eligibility rules without writing the source database
    or selecting event content.

    ``harness_events`` moved to the control-plane store in #95, so ``db_path``
    is resolved there and read through the control plane's own connection.
    ``/metrics`` calls this in the server process; opening that file with an
    analytical role would reset the control-plane instance's ``memory_limit``
    and ``threads``, which is precisely the coupling the split removes. The
    connection is read-write either way now -- only the ``apply`` branch
    writes, as before.
    """
    source = control_plane_path(db_path)
    if not source.exists() and not is_postgres_control_store(db_path):
        return {
            "null_event_count": 0,
            "all_null_sessions": 0,
            "mixed_sessions": 0,
        }

    with control_plane_connection(source) as con:
        audit = audit_legacy_harness_event_sequences(con)
        if apply:
            report = migrate_legacy_harness_event_sequences(con)
            all_null_sessions = report.migrated_sessions
            mixed_sessions = len(report.mixed_sessions)
        else:
            all_null_sessions = len(audit.all_null_sessions)
            mixed_sessions = len(audit.mixed_sessions)
    return {
        "null_event_count": audit.null_event_count,
        "all_null_sessions": all_null_sessions,
        "mixed_sessions": mixed_sessions,
    }


def _memory_job_stats(db_path: Path) -> dict[str, dict[str, Any]]:
    """Per-kind ledger health, or {} when memory is not on PostgreSQL."""
    if not is_postgres_control_store(db_path):
        return {}
    from drover.server.ledger import ledger_stats

    with control_plane_connection(db_path) as con:
        return ledger_stats(con)


def _append_operational_health_metrics(
    lines: list[str], db_path: Path, snapshot: Mapping[str, Any]
) -> None:
    del snapshot  # job health now comes from the ledger itself (#480)
    source = Path(db_path)
    try:
        jobs = _memory_job_stats(source)
    except Exception as exc:  # noqa: BLE001
        log.warning("failed to render memory job metrics: %s", exc)
        jobs = {}

    try:
        sequences = sequence_health_report(source)
    except Exception as exc:  # noqa: BLE001
        log.warning("failed to render sequence health metrics: %s", exc)
        sequences = {
            "null_event_count": 0,
            "all_null_sessions": 0,
            "mixed_sessions": 0,
        }
    lines.extend(
        [
            "# HELP drover_harness_legacy_unsequenced_events Harness events with no sequence number.",
            "# TYPE drover_harness_legacy_unsequenced_events gauge",
            _metric(
                "drover_harness_legacy_unsequenced_events",
                sequences["null_event_count"],
            ),
            "# HELP drover_harness_mixed_sequence_sessions Sessions mixing sequenced and unsequenced events.",
            "# TYPE drover_harness_mixed_sequence_sessions gauge",
            _metric(
                "drover_harness_mixed_sequence_sessions",
                sequences["mixed_sessions"],
            ),
            "# HELP drover_memory_jobs Derived-memory ledger jobs by kind and live/failed status.",
            "# TYPE drover_memory_jobs gauge",
        ]
    )
    for kind, stats in sorted(jobs.items()):
        for status in _MEMORY_JOB_STATUSES:
            lines.append(
                _metric(
                    "drover_memory_jobs", int(stats[status]), kind=kind, status=status
                )
            )
    for name, key, help_text in (
        (
            "drover_memory_job_oldest_pending_seconds",
            "oldest_pending_age_seconds",
            "Age of the oldest pending or retry-waiting job.",
        ),
        (
            "drover_memory_job_oldest_lease_seconds",
            "oldest_lease_age_seconds",
            "Age of the oldest running lease.",
        ),
        (
            "drover_memory_job_expired_leases",
            "expired_leases",
            "Running jobs whose lease has expired and awaits reclaim.",
        ),
    ):
        lines.extend([f"# HELP {name} {help_text}", f"# TYPE {name} gauge"])
        for kind, stats in sorted(jobs.items()):
            lines.append(_metric(name, float(stats[key] or 0), kind=kind))
    lines.extend(
        [
            "# HELP drover_memory_job_last_success_timestamp Unix time of the newest succeeded job.",
            "# TYPE drover_memory_job_last_success_timestamp gauge",
        ]
    )
    for kind, stats in sorted(jobs.items()):
        last = stats["last_success_at"]
        lines.append(
            _metric(
                "drover_memory_job_last_success_timestamp",
                datetime.fromisoformat(last).timestamp() if last else 0,
                kind=kind,
            )
        )


def _append_continuity_metrics(lines: list[str], db_path: Path) -> None:
    """Export the bounded continuity read model without failing a scrape."""
    from drover.server.continuity_hub import ContinuityHub

    try:
        status = ContinuityHub(db_path).observability_status()
    except Exception:  # noqa: BLE001 - metrics remain available on a bad store
        return
    pending = status["pending_wakes"]
    lines.extend(
        [
            "# HELP drover_continuity_pending_wakes Pending continuity wakes by age.",
            "# TYPE drover_continuity_pending_wakes gauge",
            _metric(
                "drover_continuity_pending_wakes",
                pending["under_2m"],
                age_bucket="under_2m",
            ),
            _metric(
                "drover_continuity_pending_wakes",
                pending["between_2m_and_10m"],
                age_bucket="2m_to_10m",
            ),
            _metric(
                "drover_continuity_pending_wakes",
                pending["over_10m"],
                age_bucket="over_10m",
            ),
            "# TYPE drover_continuity_stuck_wakes gauge",
            _metric("drover_continuity_stuck_wakes", pending["over_10m"]),
            "# HELP drover_continuity_dead_letter Dead-lettered native owner wakes.",
            "# TYPE drover_continuity_dead_letter gauge",
            _metric(
                "drover_continuity_dead_letter",
                status["native_owner"]["dead_lettered_wakes"]["count"],
            ),
            "# HELP drover_continuity_stuck_owner_turn Active native owner turns past their claim deadline.",
            "# TYPE drover_continuity_stuck_owner_turn gauge",
            _metric(
                "drover_continuity_stuck_owner_turn",
                sum(
                    claim["stuck"]
                    for claim in status["native_owner"]["active_turn_claims"]
                ),
            ),
        ]
    )


def _append_summarizer_metrics(lines: list[str], report: Mapping[str, Any]) -> None:
    policy = str(report.get("backend_policy") or "unknown")
    allows_anthropic = policy in {"hybrid", "cloud"}
    allows_harness = policy in {"harness", "hybrid"}
    lines.extend(
        [
            "# HELP drover_summarizer_policy Current summarizer backend policy.",
            "# TYPE drover_summarizer_policy gauge",
        ]
    )
    for candidate in ("harness", "hybrid", "cloud", "unknown"):
        lines.append(
            _metric(
                "drover_summarizer_policy",
                1 if candidate == policy else 0,
                policy=candidate,
            )
        )
    lines.extend(
        [
            "# HELP drover_summarizer_backend_ready Whether each summarizer backend is configured and usable.",
            "# TYPE drover_summarizer_backend_ready gauge",
            _metric(
                "drover_summarizer_backend_ready",
                bool(report.get("anthropic_ready")),
                backend="anthropic",
            ),
            _metric(
                "drover_summarizer_backend_ready",
                bool(report.get("harness_ready")),
                backend="claude-code",
            ),
            "# HELP drover_summarizer_backend_allowed Whether policy allows each summarizer backend.",
            "# TYPE drover_summarizer_backend_allowed gauge",
            _metric(
                "drover_summarizer_backend_allowed",
                allows_anthropic,
                backend="anthropic",
            ),
            _metric(
                "drover_summarizer_backend_allowed",
                allows_harness,
                backend="claude-code",
            ),
        ]
    )


def _append_harness_metrics(lines: list[str]) -> None:
    # Two distinct losses, deliberately counted apart. The first is a local
    # registry write that failed permanently; the second is an event this host
    # recorded fine but could never hand to the hub, which the first counter
    # can by definition never see (#99). Gaps are marked in-band with
    # transcript.gap events.
    from drover.server.harness.daemon import (
        dropped_event_count,
        orphaned_event_count,
        undelivered_event_count,
    )

    lines.extend(
        [
            "# HELP drover_harness_dropped_events_total "
            "Harness events permanently lost after write retries.",
            "# TYPE drover_harness_dropped_events_total counter",
            f"drover_harness_dropped_events_total {dropped_event_count()}",
            "# HELP drover_harness_undelivered_events_total "
            "Harness events the pusher could never deliver to the hub.",
            "# TYPE drover_harness_undelivered_events_total counter",
            f"drover_harness_undelivered_events_total {undelivered_event_count()}",
            "# HELP drover_harness_orphaned_events_total "
            "Harness events acknowledged after their central session expired.",
            "# TYPE drover_harness_orphaned_events_total counter",
            f"drover_harness_orphaned_events_total {orphaned_event_count()}",
        ]
    )


def _append_advisory_metrics(lines: list[str]) -> None:
    # #303: the control-plane window (the findings-commit phase of
    # AdvisoryWorker._execute / ContentAnalysisWorker._record_success) holds
    # control_plane_lock for its whole duration, and every other window on
    # the process queues behind it -- but nothing exported how long it
    # actually takes.
    from drover.server.advisory.worker import plane_window_stats

    last_seconds, max_seconds, windows_total = plane_window_stats()
    lines.extend(
        [
            "# HELP drover_advisory_plane_window_seconds "
            "Duration of the most recent advisory control-plane window.",
            "# TYPE drover_advisory_plane_window_seconds gauge",
            f"drover_advisory_plane_window_seconds {last_seconds}",
            "# HELP drover_advisory_plane_window_max_seconds "
            "Longest advisory control-plane window observed so far.",
            "# TYPE drover_advisory_plane_window_max_seconds gauge",
            f"drover_advisory_plane_window_max_seconds {max_seconds}",
            "# HELP drover_advisory_plane_windows_total "
            "Advisory control-plane windows completed, successful or not.",
            "# TYPE drover_advisory_plane_windows_total counter",
            f"drover_advisory_plane_windows_total {windows_total}",
        ]
    )


def _append_analytics_gate_metrics(lines: list[str]) -> None:
    # Without these, "the rollups stood aside" and "the rollups are broken"
    # look identical from outside the process (#331).
    from drover.server.analytics_maintenance import latest_maintenance_gate_stats

    stats = latest_maintenance_gate_stats()
    lines.extend(
        [
            "# HELP drover_analytics_foreground_requests "
            "Cockpit analytics builds currently in flight.",
            "# TYPE drover_analytics_foreground_requests gauge",
            f"drover_analytics_foreground_requests {stats.foreground_waiters}",
            "# HELP drover_analytics_maintenance_active "
            "Whether a background analytical pass holds the maintenance slot.",
            "# TYPE drover_analytics_maintenance_active gauge",
            f"drover_analytics_maintenance_active {int(stats.maintenance_active)}",
        ]
    )


def _append_usage_rollup_metrics(lines: list[str]) -> None:
    # Track 3 slice 1. The counters live on the rollup module so the worker
    # and this scrape never share a connection; the gauge is the last pass's
    # control-plane window, the number #303 asks every new writer to expose.
    from drover.server.harness.usage_rollup import (
        last_pass_seconds,
        malformed_payload_count,
        rolled_session_count,
    )

    last_pass = last_pass_seconds()
    lines.extend(
        [
            "# HELP drover_usage_rollup_sessions_total "
            "Sessions re-rolled into session_usage since the server started.",
            "# TYPE drover_usage_rollup_sessions_total counter",
            f"drover_usage_rollup_sessions_total {rolled_session_count()}",
            "# HELP drover_usage_rollup_malformed_payloads_total "
            "harness_events payloads the rollup skipped as unparseable.",
            "# TYPE drover_usage_rollup_malformed_payloads_total counter",
            f"drover_usage_rollup_malformed_payloads_total {malformed_payload_count()}",
            "# HELP drover_usage_rollup_last_pass_seconds "
            "Duration of the most recent rollup pass (control-plane window).",
            "# TYPE drover_usage_rollup_last_pass_seconds gauge",
            f"drover_usage_rollup_last_pass_seconds {last_pass if last_pass is not None else 0}",
        ]
    )


def _append_redis_metrics(
    lines: list[str], job_streams: Mapping[str, RedisJobStream]
) -> None:
    lines.extend(
        [
            "# HELP drover_redis_job_stream_length Redis Stream length by Drover derived queue.",
            "# TYPE drover_redis_job_stream_length gauge",
            "# HELP drover_redis_job_stream_pending Redis consumer-group pending entries by Drover derived queue.",
            "# TYPE drover_redis_job_stream_pending gauge",
            "# HELP drover_redis_job_stream_undelivered Redis Stream undelivered entries by Drover derived queue.",
            "# TYPE drover_redis_job_stream_undelivered gauge",
            "# HELP drover_redis_job_stream_dead Redis dead-letter entries by Drover derived queue.",
            "# TYPE drover_redis_job_stream_dead gauge",
            "# HELP drover_redis_job_stream_should_shed Whether Redis queue backlog is past the configured high-water mark.",
            "# TYPE drover_redis_job_stream_should_shed gauge",
            "# HELP drover_redis_job_stream_high_water Redis queue high-water mark.",
            "# TYPE drover_redis_job_stream_high_water gauge",
            "# HELP drover_redis_job_stream_scrape_error Whether Redis stream metrics failed to scrape.",
            "# TYPE drover_redis_job_stream_scrape_error gauge",
        ]
    )
    for queue, stream in sorted(job_streams.items()):
        try:
            backpressure = stream.backpressure()
            lines.extend(
                [
                    _metric(
                        "drover_redis_job_stream_length", stream.length(), queue=queue
                    ),
                    _metric(
                        "drover_redis_job_stream_pending",
                        backpressure.get("pending", 0),
                        queue=queue,
                    ),
                    _metric(
                        "drover_redis_job_stream_undelivered",
                        backpressure.get("undelivered", 0),
                        queue=queue,
                    ),
                    _metric(
                        "drover_redis_job_stream_dead",
                        backpressure.get("dead", 0),
                        queue=queue,
                    ),
                    _metric(
                        "drover_redis_job_stream_should_shed",
                        backpressure.get("should_shed", False),
                        queue=queue,
                    ),
                    _metric(
                        "drover_redis_job_stream_high_water",
                        backpressure.get("high_water", 0),
                        queue=queue,
                    ),
                    _metric("drover_redis_job_stream_scrape_error", 0, queue=queue),
                ]
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to scrape Redis stream metrics for %s: %s", queue, exc)
            lines.append(
                _metric("drover_redis_job_stream_scrape_error", 1, queue=queue)
            )


def _redis_stream_snapshots(
    job_streams: Mapping[str, RedisJobStream],
) -> dict[str, dict[str, Any]]:
    snapshots: dict[str, dict[str, Any]] = {}
    for queue, stream in sorted(job_streams.items()):
        try:
            length = int(stream.length())
            backpressure = stream.backpressure()
            snapshots[queue] = {
                "stream": getattr(stream, "name", queue),
                "length": length,
                "backlog": int(backpressure.get("backlog", 0) or 0),
                "pending": int(backpressure.get("pending", 0) or 0),
                "undelivered": int(backpressure.get("undelivered", 0) or 0),
                "dead": int(backpressure.get("dead", 0) or 0),
                "high_water": int(backpressure.get("high_water", 0) or 0),
                "should_shed": bool(backpressure.get("should_shed", False)),
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to render Redis stream snapshot for %s: %s", queue, exc)
            snapshots[queue] = {"error": str(exc)}
    return snapshots


def _harness_cwd_suggestions(
    sessions: list[Any], favorite_cwds: Sequence[FavoriteCwd | str] = ()
) -> list[dict[str, str]]:
    suggestions: list[dict[str, str]] = []
    seen: set[tuple[str | None, str]] = set()

    def add(path: str | None, *, source: str, host_id: str | None = None) -> None:
        path = (path or "").strip()
        if not path:
            return
        key = (host_id, path)
        if key in seen:
            return
        seen.add(key)
        item = {"path": path, "source": source}
        if host_id:
            item["host_id"] = host_id
        suggestions.append(item)

    for session in sessions:
        add(
            getattr(session, "cwd", None),
            source="recent session",
            host_id=getattr(session, "host_id", None),
        )
    for favorite in favorite_cwds:
        # A bare string is still accepted here (and still means every host):
        # the config file allows one, and so does anything constructing a
        # collector directly.
        if isinstance(favorite, str):
            favorite = FavoriteCwd(favorite)
        add(favorite.path, source="favorite", host_id=favorite.host_id)
    return suggestions[:24]


def _harness_endpoint(host: Any) -> str:
    return (
        getattr(host, "local_url", None) or getattr(host, "tailscale_url", None) or ""
    ).rstrip("/")


def _relay_silence_reason(relay: Any, host_id: str) -> str:
    """Say which kind of silence this is, so the refusal is actionable."""
    if relay is None or not relay.is_live(host_id):
        return "no relay connection is attached"
    silent_for = relay.silent_for(host_id)
    if silent_for is None:
        return "the spoke attached but has never sent a frame"
    return f"the spoke has sent no frames for {silent_for:.0f}s"


def _json_response(status: int, payload: Mapping[str, Any]) -> tuple[int, str]:
    return status, json.dumps(dict(payload), sort_keys=True, default=str) + "\n"


def _model_catalog_failure_reason(status: int, body: str) -> str:
    if status in {401, 403}:
        return "not_authenticated"
    if status == 404:
        return "unsupported"
    lowered = body.lower()
    if "timed out" in lowered or "timeout" in lowered:
        return "timeout"
    if any(
        marker in lowered
        for marker in (
            "byte limit",
            "content-length",
            "framed response capability",
            "decode",
            "utf-8",
        )
    ):
        return "protocol_error"
    if status == 502 or status >= 500:
        return "offline"
    return "protocol_error"


def _model_catalog_exception_reason(exc: Exception) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, (TypeError, ValueError, UnicodeError)):
        return "protocol_error"
    lowered = str(exc).lower()
    return "timeout" if "timed out" in lowered or "timeout" in lowered else "offline"


def _insight_response(render) -> tuple[int, str]:
    try:
        return _json_response(200, render())
    except Exception as exc:  # noqa: BLE001 - advisory failure stays section-local
        return _insight_error_response(exc)


def _insight_error_response(exc: Exception) -> tuple[int, str]:
    from drover.server.advisory.service import (
        InvalidInsightRequest,
        InvalidInsightTransition,
    )

    if isinstance(exc, InvalidInsightRequest):
        return _json_response(400, {"error": str(exc)})
    if isinstance(exc, InvalidInsightTransition):
        return _json_response(409, {"error": str(exc)})
    if isinstance(exc, KeyError):
        return _json_response(404, {"error": "insight not found"})
    log.warning("advisory API failed: %s", exc)
    return _json_response(503, {"error": "insights temporarily unavailable"})


def _error_text(body: str) -> str:
    try:
        error = json.loads(body).get("error")
    except (AttributeError, json.JSONDecodeError, TypeError):
        return ""
    return error if isinstance(error, str) else ""


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_event_timestamp(value: Any) -> datetime | None:
    text = _optional_str(value)
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _wire_datetime(value: Any) -> str | None:
    if value is None:
        return None

    if not isinstance(value, datetime):
        parsed = _parse_event_timestamp(value)
        if parsed is None:
            return str(value)
        value = parsed
    # DuckDB TIMESTAMP columns round-trip aware datetimes as naive local wall
    # time. Attach the process timezone before normalizing to UTC so clients do
    # not reinterpret local Pacific times as UTC and render fresh sessions as
    # seven hours old.
    if value.tzinfo is None:
        value = value.astimezone()
    return value.astimezone(timezone.utc).isoformat()


def _wire_datetimes(item: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    for key in keys:
        if key in item:
            item[key] = _wire_datetime(item.get(key))
    return item


def _command_label(command: Any) -> str:
    if isinstance(command, str):
        return command
    if isinstance(command, list | tuple):
        return " ".join(str(part) for part in command)
    return str(command)


def _native_session_id(native_resume: Any) -> str | None:
    if not isinstance(native_resume, dict):
        return None
    return _optional_str(native_resume.get("session_id"))


def _native_resume_label(native_resume: Any) -> str | None:
    if not isinstance(native_resume, dict):
        return None
    if label := _optional_str(native_resume.get("label")):
        return label
    if session_id := _optional_str(native_resume.get("session_id")):
        return session_id
    if native_resume.get("latest"):
        return "latest"
    return _optional_str(native_resume.get("mode"))


def _harness_host_dict(
    host: Any, relay_manager: "RelayManager | None" = None
) -> dict[str, Any]:
    item = dict(host.__dict__)
    # A relay spoke can attach and then send nothing, and because it
    # reconnects the moment the silence watchdog drops it, attachment reads
    # true almost continuously for a host that has been mute for an hour. Ask
    # whether it is talking back; the heartbeat age does the rest.
    responsive = None
    if item.get("connection_kind") == "relay":
        responsive = (
            relay_manager.is_responsive(host.host_id) if relay_manager else False
        )
    live = host_liveness(host, relay_responsive=responsive)
    # ``status`` stays the field existing clients read, but it is the derived
    # state, never the stored claim; ``liveness`` is the explicit contract.
    item["status"] = live.state
    item["liveness"] = live.state
    item["heartbeat_age_seconds"] = (
        None
        if live.heartbeat_age_seconds is None
        else round(live.heartbeat_age_seconds, 1)
    )
    item["stale_after_seconds"] = live.stale_after_seconds
    item["offline_after_seconds"] = live.offline_after_seconds
    return _wire_datetimes(
        item, ("last_seen_at", "created_at", "updated_at", "retired_at")
    )


def _harness_session_dict(
    session: Any,
    preview: str | None = None,
    recap: LiveRecap | None = None,
    host: Any | None = None,
    notification_kind: str | None = None,
) -> dict[str, Any]:
    item = dict(session.__dict__)
    if notification_kind is not None:
        item["notification_kind"] = notification_kind
    item["awaiting"] = effective_awaiting(item.get("status", ""), item.get("awaiting"))
    if host is not None:
        item["host_display_name"] = host.display_name
        item["host_retired_at"] = _wire_datetime(getattr(host, "retired_at", None))
    # Factory is deliberately not a Drover ledger.  The projection is derived
    # from existing session correlation fields and therefore vanishes with the
    # session; it cannot approve, cancel, or advance a Factory run.
    from drover.server.harness.factory_observer import factory_observer_projection

    factory_observer = factory_observer_projection(session)
    if factory_observer is not None:
        item["factory_observer"] = factory_observer
    _wire_datetimes(
        item,
        ("started_at", "updated_at", "ended_at", "last_activity", "archived_at"),
    )
    item["preview"] = _optional_str(preview)
    # Cleaned on the way out as well as on write, so recaps stored before the
    # subject was dropped do not keep narrating "The user is ..." until every
    # session happens to be re-recapped.
    item["recap"] = _optional_str(
        (
            fallback_live_recap(recap.text)
            if recap.generator_model == FALLBACK_RECAP_SOURCE
            else normalize_live_recap(recap.text)
        )
        if recap and recap.text
        else None
    )
    item["recap_source_seq"] = recap.source_seq if recap else None
    return item


def _append_adoption_metrics(lines: list[str], snapshot: dict) -> None:
    adoption = (
        snapshot.get("categories", {}).get("agent_adoption", {}).get("details", {})
    )
    runtimes = adoption.get("runtimes", []) or []
    lines.extend(
        [
            "# HELP drover_agent_adoption_ready Whether an agent runtime has Drover events, MCP, and skill coverage.",
            "# TYPE drover_agent_adoption_ready gauge",
            "# HELP drover_agent_adoption_observed_events Observed event volume by registered agent runtime.",
            "# TYPE drover_agent_adoption_observed_events gauge",
            "# HELP drover_agent_adoption_unmatched_high_volume_agents High-volume observed agents missing from the adoption registry.",
            "# TYPE drover_agent_adoption_unmatched_high_volume_agents gauge",
        ]
    )
    for row in runtimes:
        runtime = row.get("runtime", "unknown")
        lines.append(
            _metric(
                "drover_agent_adoption_ready",
                bool(row.get("ready")),
                runtime=runtime,
                status=row.get("status", "unknown"),
            )
        )
        lines.append(
            _metric(
                "drover_agent_adoption_observed_events",
                int(row.get("observed_events", 0) or 0),
                runtime=runtime,
            )
        )
    lines.append(
        _metric(
            "drover_agent_adoption_unmatched_high_volume_agents",
            len(adoption.get("unmatched_high_volume_agent_ids", []) or []),
        )
    )


def _quality_unavailable_category(
    warning: str,
    *,
    freshness: bool = False,
    embedding: bool = False,
    attribution: bool = False,
    bundle: bool = False,
    identity: bool = False,
    derived: bool = False,
    adoption: bool = False,
) -> dict[str, Any]:
    """Minimal category shape that keeps Prometheus rendering cheap."""
    details: dict[str, Any] = {}
    if freshness:
        details.update(
            {
                "latest_event_age_hours_by_agent": {},
                "latest_span_age_hours": None,
                "unprocessed_incoming_files": 0,
            }
        )
    if embedding:
        details.update(
            {
                "session_embedding_coverage_percent": None,
                "span_embedding_coverage": {},
            }
        )
    if attribution:
        details["repo_attribution_percent_by_agent"] = {}
    if bundle:
        details.update(
            {
                "recall_usable_percent": None,
                "bundle_ready_percent": None,
                "missing_recall_processing_summaries": None,
                "missing_rich_evidence_summaries": None,
            }
        )
    if identity:
        details.update({"duplicate_id_values": 0, "duplicate_dedup_key_values": 0})
    if derived:
        details["handoff_ready"] = 0
    if adoption:
        details.update({"runtimes": [], "unmatched_high_volume_agent_ids": []})
    return {
        "status": "unknown",
        "score": 0.0,
        "details": details,
        "warnings": [warning],
    }


@dataclass
class MetricsCollector:
    """Cached Drover metrics renderer for Prometheus scrapes."""

    duckdb_path: Path
    incoming_dir: Path
    summarizer_report: Mapping[str, Any]
    job_streams: Mapping[str, RedisJobStream] = field(default_factory=dict)
    ttl_seconds: float = 60.0
    api_token: str = ""
    # Kept only by the hub. It must never reuse a harness bearer token, which
    # would let a host authenticate arbitrary coordinator bindings.
    work_coordinator_continuity_secret: str = ""
    # Installed by the HTTP server from its credential store. Bound host
    # credentials authenticate the spoke to the hub, not the hub to harnessd,
    # so those hosts must use the authenticated relay in both directions.
    host_has_bound_credential: Callable[[str], bool] | None = None
    # New Session sheet "favorite" cwd suggestions, from [harness].favorite_cwds
    # in ~/.drover/config.toml (empty by default — no hardcoded paths). Each
    # carries the host it belongs to, or None for every host.
    favorite_cwds: tuple[FavoriteCwd | str, ...] = ()
    # Set by start_metrics_server; owns live hub<->harnessd relay connections.
    relay_manager: "RelayManager | None" = None
    # Separate from ttl_seconds (60s, Prometheus): a fleet view must feel
    # live, but N polling clients should still share one render.
    harness_ttl_seconds: float = 2.0
    # Newest finished sessions kept in a fleet render. Unbounded, this grew
    # with every session ever run -- 115 of 120 were terminated when the cap
    # was added, at 117KB per poll per client. Live sessions are never capped.
    # Callers may ask for more, up to MAX_ARCHIVED_SESSION_LIMIT.
    archived_session_limit: int = 20
    # How long past ttl_seconds an expired render may still be served while
    # its replacement is built in the background. Serving stale forever would
    # freeze the numbers whenever refreshes keep failing, and frozen metrics
    # read as healthy ones; past this the caller waits and the error surfaces.
    max_stale_seconds: float = 300.0
    # Heavy lakehouse audits are intentionally decoupled from the Prometheus
    # render TTL. A scrape every 30s should refresh cheap counters only; the
    # historical Parquet/data-quality scan is reused for this longer window and
    # refreshed by explicit observability requests.
    audit_ttl_seconds: float = 900.0
    # If a heavy audit fails, keep serving the last completed audit (or an
    # unavailable placeholder) until this backoff expires. Otherwise a broken
    # store turns every scrape/poll into another full snapshot attempt.
    audit_failure_backoff_seconds: float = 300.0
    # Optional span integration (#473). Off, quality audits skip span checks
    # instead of reporting an absent span feed as stale or missing.
    spans_enabled: bool = False
    cockpit_service: "CockpitService | None" = None
    advisory_service: "InsightsService | None" = None
    # API-only role reads this narrow central state without constructing an
    # InsightsService (which owns analytical DuckDB work).  All-in-one and
    # worker collectors keep the established service-backed behavior.
    content_consent_reader: Callable[[], Mapping[str, Any]] | None = None
    content_consent_propagator: Callable[[bool, int], list[dict[str, Any]]] | None = (
        None
    )
    # Where InsightsService reads config and, beside it, the durable
    # content-consent state. None means the real user config path, which is
    # right in production and untestable everywhere else: without an override
    # a test reads the running server's own consent epoch off the machine.
    config_path: Path | None = None
    lifecycle_config: LifecycleConfig = LifecycleConfig()
    _lifecycle_summary: dict = field(
        default_factory=lambda: {"state": "not_scanned"}, init=False
    )
    _lifecycle_scan_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False
    )

    # API readiness is control-store readiness.  The analytical worker is
    # surfaced separately and can be unavailable without ejecting a healthy
    # fleet/control API from a load balancer.
    include_analytical_readiness: bool = True
    analytics_worker_state: str | Callable[[], str] | None = None
    exporter_health: Callable[[], dict] | None = None
    lake_health: Callable[[], dict] | None = None
    # The API role injects the bounded worker RPC resolver.  It is intentionally
    # absent in legacy/all mode until retained history is configured there.
    archive_resolver: Any | None = None
    archive_resolver_factory: Callable[[], Any] | None = None
    # How this process runs session embeddings, for /readyz's memory section:
    # {"enabled": bool, "backend": str | None, "model": str | None}. A hub
    # started with --no-embeddings says so instead of going quiet (#471).
    embeddings_state: Mapping[str, Any] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _cached_text: str | None = field(default=None, init=False)
    _cached_json: str | None = field(default=None, init=False)
    _cached_until: float = field(default=0.0, init=False)
    _audit_quality: dict | None = field(default=None, init=False)
    _audit_observatory: dict | None = field(default=None, init=False)
    _audit_cached_until: float = field(default=0.0, init=False)
    _audit_last_success: float = field(default=0.0, init=False)
    _audit_retry_after: float = field(default=0.0, init=False)
    _audit_last_error: str | None = field(default=None, init=False)
    #: Rendered harness snapshots by variant, each with its expiry. Keyed
    #: because `/harness/hosts` asks for `include_sessions=False` and was
    #: therefore never cached -- while being the endpoint the fleet actually
    #: polls. Bounded: only the default archived cap is cached, so the key
    #: space is the two booleans and no client can grow it.
    _harness_render_lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )
    _harness_render_inflight: dict[tuple[bool, bool], threading.Event] = field(
        default_factory=dict, repr=False, compare=False
    )
    _harness_cache: dict[tuple[bool, bool], tuple[float, str]] = field(
        default_factory=dict, init=False
    )
    _refreshing: bool = field(default=False, init=False)
    _refresh_guard: threading.Lock = field(default_factory=threading.Lock, init=False)
    _session_locks: dict[str, threading.Lock] = field(default_factory=dict, init=False)
    _session_locks_guard: threading.Lock = field(
        default_factory=threading.Lock, init=False
    )
    _readiness: "ReadinessProbe | None" = field(default=None, init=False)
    _readiness_guard: threading.Lock = field(default_factory=threading.Lock, init=False)

    def render_readiness(self, *, include_detail: bool = True) -> tuple[int, str]:
        """Answer ``/readyz``: 200 only while both stores still serve (#175).

        The probe is built once and kept, because it owns the brief cache that
        stops a hot poller turning readiness into load. ``include_detail`` is
        false for an unauthenticated caller: the verdict is public, the
        DuckDB error behind it is not.
        """
        with self._readiness_guard:
            if self._readiness is None:
                self._readiness = ReadinessProbe(
                    self.duckdb_path,
                    include_analytical=self.include_analytical_readiness,
                    embeddings=self.embeddings_state,
                )
            probe = self._readiness
        status, body = probe.check().as_response(include_detail=include_detail)
        body = _with_push_status(body, include_detail=include_detail)
        payload = json.loads(body)
        worker = getattr(self, "work_item_event_worker", None)
        if worker is not None and include_detail:
            try:
                payload["work_item_subscriptions"] = worker.health()
            except Exception:  # noqa: BLE001 - notification health is advisory
                payload["work_item_subscriptions"] = {"state": "unavailable"}
        github_worker = getattr(self, "github_webhook_worker", None)
        if github_worker is not None and include_detail:
            try:
                payload["github_webhook"] = github_worker.health()
            except Exception:  # noqa: BLE001 - receiver health is advisory
                payload["github_webhook"] = {"state": "unavailable"}
        ingestion_worker = getattr(self, "github_provider_ingestion_worker", None)
        if ingestion_worker is not None and include_detail:
            payload["github_provider_ingestion"] = _github_provider_ingestion_readiness(
                ingestion_worker
            )
        native_owner_runner = getattr(self, "native_owner_runner", None)
        if native_owner_runner is not None and include_detail:
            payload["native_owner"] = _native_owner_readiness(native_owner_runner)
        rule_worker = getattr(self, "work_item_rule_worker", None)
        if rule_worker is not None and include_detail:
            payload["work_item_rules"] = dict(rule_worker.health)
        body = json.dumps(payload, sort_keys=True) + "\n"
        if self.exporter_health is not None:
            from drover.server.lake.freshness import freshness_status

            try:
                report = self.exporter_health()
                if "running" in report or "exporter" in report:
                    payload["exporter"] = report.get("exporter", report)
                elif report.get("state") == "unavailable":
                    payload["exporter"] = freshness_status(
                        {}, running=False, last_error="analytics_worker_unavailable"
                    )
                if "running" not in report and report.get("state") in {
                    "ok",
                    "degraded",
                    "unavailable",
                }:
                    payload.setdefault("stores", []).append(
                        {
                            "store": "analytics_worker",
                            "state": report["state"],
                            "detail": "reported separately" if include_detail else "",
                        }
                    )
            except Exception:
                payload["exporter"] = freshness_status(
                    {}, running=False, last_error="lake_export_unavailable"
                )
            body = json.dumps(payload, sort_keys=True) + "\n"
        if self.lake_health is not None:
            payload = json.loads(body)
            try:
                payload["lake"] = self.lake_health()
            except Exception:  # noqa: BLE001 - readiness must stay bounded
                payload["lake"] = {
                    "state": "unavailable",
                    "detail": "lake_health_unavailable",
                }
            body = json.dumps(payload, sort_keys=True) + "\n"
        if self.analytics_worker_state is None:
            return status, body
        try:
            analytics_state = (
                self.analytics_worker_state()
                if callable(self.analytics_worker_state)
                else self.analytics_worker_state
            )
        except Exception:  # noqa: BLE001 - control readiness remains independent
            analytics_state = "unavailable"
        if analytics_state not in {"ok", "degraded", "unavailable"}:
            analytics_state = "unavailable"
        payload = json.loads(body)
        stores = payload.get("stores")
        if isinstance(stores, list):
            stores.append(
                {
                    "store": "analytics_worker",
                    "state": analytics_state,
                    "detail": "" if not include_detail else "reported separately",
                }
            )
        # The aggregate stays the control verdict.  Analytics failure is a
        # degraded feature response, not a reason to stop host lifecycle.
        return status, json.dumps(payload, sort_keys=True) + "\n"

    def render_prometheus(self) -> str:
        self._refresh_if_needed(refresh_audit=False)
        return self._cached_text or ""

    def render_json(self) -> str:
        self._refresh_if_needed(refresh_audit=True)
        return self._cached_json or "{}\n"

    def render_harness_json(
        self,
        *,
        include_hosts: bool = True,
        include_sessions: bool = True,
        archived_limit: int | None = _UNSET_ARCHIVED_LIMIT,
    ) -> str:
        # Only the default full render is cached; partial renders are rare
        # and caching them would need a per-variant key for no real gain.
        # A caller asking for a non-default archived cap counts as partial for
        # the same reason -- serving it the cached default would silently hand
        # back 20 sessions to someone who asked for 100.
        # A caller-supplied archived cap is not cached: serving it the cached
        # default would silently hand back the default number of sessions to
        # someone who asked for 100, and caching per cap would let any client
        # grow the dictionary without bound.
        default_cap = archived_limit is _UNSET_ARCHIVED_LIMIT
        key = (include_hosts, include_sessions)
        now = time.monotonic()
        if default_cap:
            entry = self._harness_cache.get(key)
            if entry is not None and now < entry[0]:
                return entry[1]
        # One render at a time per variant, and a bounded wait for it.
        #
        # When the analytical side starves this endpoint of CPU, every poller
        # that arrives starts its own render of the same data, and each one is
        # more work for a server that is already not keeping up. The phone then
        # times out and immediately asks again, so the load never decays: the hub
        # logged dozens of `client disconnected while sending` per second and did
        # not recover until it was restarted (drover#331).
        #
        # Waiting for the render already running gives the same answer for the
        # cost of one. A caller that cannot be served inside the budget is told
        # so, because an unanswered request reads to a client as "ask again now",
        # which is precisely the wrong instruction to give a saturated server.
        if not default_cap:
            return self._render_harness_uncached(
                include_hosts=include_hosts,
                include_sessions=include_sessions,
                archived_limit=archived_limit,
            )

        with self._harness_render_lock:
            pending = self._harness_render_inflight.get(key)
            leader = pending is None
            if leader:
                pending = threading.Event()
                self._harness_render_inflight[key] = pending

        if not leader:
            assert pending is not None
            if not pending.wait(timeout=HARNESS_BUSY_WAIT_SECONDS):
                raise HarnessRenderBusy(
                    "the fleet listing is still being built for another request"
                )
            entry = self._harness_cache.get(key)
            if entry is not None:
                return entry[1]
            raise HarnessRenderBusy("the fleet listing could not be built in time")

        try:
            rendered = self._render_harness_uncached(
                include_hosts=include_hosts,
                include_sessions=include_sessions,
                archived_limit=archived_limit,
            )
            self._harness_cache[key] = (
                time.monotonic() + self.harness_ttl_seconds,
                rendered,
            )
            return rendered
        finally:
            with self._harness_render_lock:
                self._harness_render_inflight.pop(key, None)
            assert pending is not None
            pending.set()

    def _render_harness_uncached(
        self,
        *,
        include_hosts: bool,
        include_sessions: bool,
        archived_limit: int | None,
    ) -> str:
        snapshot = self.harness_snapshot(
            include_hosts=include_hosts,
            include_sessions=include_sessions,
            archived_limit=archived_limit,
        )
        return json.dumps(snapshot, sort_keys=True, default=str) + "\n"

    def invalidate_harness_cache(self) -> None:
        """Drop every rendered variant.

        All of them, not just the full render: a stale hosts-only answer is
        exactly as wrong as a stale full one, and it is the one being polled.
        """
        self._harness_cache.clear()

    def render_harness_session_json(self, session_id: str) -> tuple[int, str]:
        snapshot = self.harness_session_snapshot(session_id)
        status = 404 if snapshot.get("error") else 200
        return status, json.dumps(snapshot, sort_keys=True, default=str) + "\n"

    def render_cockpit_overview_json(self, filters: Any) -> tuple[int, str]:
        if self.cockpit_service is None:
            return _json_response(503, {"error": "cockpit service unavailable"})
        return _json_response(200, self.cockpit_service.overview(filters))

    def render_session_graph_json(
        self, *, session_id: str | None = None, run_id: str | None = None
    ) -> tuple[int, str]:
        """Delegation tree from recorded launch metadata (#473)."""
        from drover.server.session_graph import delegation_graph_payload

        target = session_id if session_id is not None else run_id
        if not target or "/" in target:
            return _json_response(400, {"error": "invalid graph target"})
        payload = delegation_graph_payload(
            HarnessRegistry(self.duckdb_path), session_id=session_id, run_id=run_id
        )
        if payload is None:
            return _json_response(404, {"error": "harness session not found"})
        return _json_response(200, payload)

    def render_project_activity_json(
        self, *, project_key: str | None, days: int, limit: int
    ) -> tuple[int, str]:
        """Per-project timeline from Drover's own records (#473)."""
        from drover.server.db import (
            attached_control_plane_snapshot,
            require_analytical_store,
        )
        from drover.server.lake.serving import selected_config
        from drover.server.project_activity import project_activity

        if selected_config(self.duckdb_path).backend == "ducklake":
            from drover.server.lake.read_models import read_model
            from drover.server.lake.runtime import LakeError

            try:
                payload = read_model(
                    self.duckdb_path,
                    "project_activity",
                    project_key=project_key,
                    days=days,
                    max_sessions=limit,
                )
                return _json_response(200, payload)
            except ValueError as exc:
                return _json_response(400, {"error": str(exc)})
            except LakeError as exc:
                return _json_response(
                    503, {"status": "unavailable", "reason": exc.code}
                )
        require_analytical_store(self.duckdb_path)
        con = open_duckdb_connection(
            self.duckdb_path, read_only=True, role="diagnostic"
        )
        try:
            with attached_control_plane_snapshot(con, self.duckdb_path):
                payload = project_activity(
                    con,
                    memory_store_path=self.duckdb_path,
                    project_key=project_key,
                    days=days,
                    max_sessions=limit,
                )
        except ValueError as exc:
            return _json_response(400, {"error": str(exc)})
        finally:
            con.close()
        return _json_response(200, payload)

    def render_analytics_json(self, filters: Any) -> tuple[int, str]:
        from drover.server.cockpit.analytics import AnalyticsSnapshotChangedError

        if self.cockpit_service is None:
            return _json_response(503, {"error": "cockpit service unavailable"})
        try:
            return _json_response(200, self.cockpit_service.analytics(filters))
        except AnalyticsSnapshotChangedError:
            return _json_response(
                409,
                {
                    "error": "snapshot_changed",
                    "detail": "Activity changed; reload analytics from the first page.",
                },
            )
        except ValueError as exc:
            return _json_response(400, {"error": str(exc)})

    def _insights(self) -> "InsightsService":
        if self.advisory_service is None:
            from drover.server.advisory.service import InsightsService

            self.advisory_service = InsightsService(
                self.duckdb_path, config_path=self.config_path
            )
        self.advisory_service.set_content_consent_propagator(
            self.content_consent_propagator or self._propagate_content_consent
        )
        return self.advisory_service

    def content_consent_state(self) -> dict[str, Any]:
        if self.content_consent_reader is not None:
            state = self.content_consent_reader()
            enabled = state.get("enabled") is True
            epoch = state.get("epoch")
            if type(epoch) is not int or epoch < 0:
                # An unavailable or malformed central read must close the
                # content gate; a heartbeat must never turn it into consent.
                return {"enabled": False, "epoch": 0}
            return {"enabled": enabled, "epoch": epoch}
        return self._insights().content_consent_state()

    def render_insights_json(self, filters: "InsightFilters") -> tuple[int, str]:
        return _insight_response(lambda: self._insights().list_insights(filters))

    def render_insight_json(self, finding_id: str) -> tuple[int, str]:
        return _insight_response(lambda: self._insights().get_insight(finding_id))

    def render_insight_check_status_json(
        self, finding_id: str, job_id: str
    ) -> tuple[int, str]:
        return _insight_response(
            lambda: self._insights().check_status(finding_id, job_id)
        )

    def render_content_analysis_status_json(self) -> tuple[int, str]:
        try:
            payload = self._insights().content_analysis_status()
            propagation = payload.get("propagation")
            if propagation == "failed":
                status = 503
            elif propagation in {None, "complete"}:
                status = 200
            else:
                status = 207
            return _json_response(status, payload)
        except Exception as exc:
            return _insight_error_response(exc)

    def consent_content_analysis(self, body: Mapping[str, Any]) -> tuple[int, str]:
        from drover.server.advisory.service import (
            InvalidInsightRequest,
            validate_action_body,
        )

        try:
            validate_action_body(
                body, allowed={"backend", "external_disclosure_accepted"}
            )
            backend = body.get("backend")
            if not isinstance(backend, str):
                raise InvalidInsightRequest("backend must be local or cloud")
            disclosure = body.get("external_disclosure_accepted", False)
            payload = self._insights().consent_content_analysis(
                backend=backend,
                external_disclosure_accepted=disclosure,
            )
            return _json_response(
                200 if payload.get("propagation") == "complete" else 207,
                payload,
            )
        except Exception as exc:
            return _insight_error_response(exc)

    def revoke_content_analysis(self, body: Mapping[str, Any]) -> tuple[int, str]:
        from drover.server.advisory.service import validate_action_body

        try:
            validate_action_body(body, allowed=set())
            payload = self._insights().revoke_content_analysis()
            propagation = payload.get("propagation")
            if propagation == "failed":
                status = 503
            elif propagation == "complete":
                status = 200
            else:
                status = 207
            return _json_response(status, payload)
        except Exception as exc:
            return _insight_error_response(exc)

    def purge_content_excerpts(self) -> tuple[int, str]:
        return _insight_response(
            lambda: {"purged_excerpt_count": self._insights().purge_content_excerpts()}
        )

    def act_on_insight(
        self, finding_id: str, action: str, body: Mapping[str, Any]
    ) -> tuple[int, str]:
        from drover.server.advisory.service import (
            InvalidInsightRequest,
            validate_action_body,
        )

        try:
            if action == "acknowledge":
                validate_action_body(body, allowed=set())
                payload = self._insights().acknowledge(finding_id)
                status = 200
            elif action == "dismiss":
                validate_action_body(body, allowed={"reason"})
                payload = self._insights().dismiss(
                    finding_id, reason=body.get("reason")
                )
                status = 200
            elif action == "check":
                validate_action_body(body, allowed=set())
                payload = self._insights().check_again(finding_id)
                status = 202
            else:
                raise InvalidInsightRequest("invalid insight action")
            return _json_response(status, payload)
        except Exception as exc:  # normalized below, isolated from other APIs
            return _insight_error_response(exc)

    def retire_harness_host(
        self, host_id: str, payload: Mapping[str, Any], *, unretire: bool = False
    ) -> tuple[int, str]:
        try:
            registry = HarnessRegistry(self.duckdb_path)
            if unretire:
                host = registry.unretire_host(host_id)
            else:
                if not isinstance(payload.get("force", False), bool):
                    raise ValueError("force must be a boolean")
                host = registry.retire_host(
                    host_id,
                    reason=payload.get("reason"),
                    force=payload.get("force", False),
                )
            self.invalidate_harness_cache()
            return _json_response(
                200, {"host": _harness_host_dict(host, self.relay_manager)}
            )
        except KeyError:
            return _json_response(404, {"error": "unknown harness host"})
        except HostBusyError as exc:
            return _json_response(409, {"error": str(exc)})
        except ValueError as exc:
            return _json_response(400, {"error": str(exc)})

    def register_harness_host(self, payload: Mapping[str, Any]) -> tuple[int, str]:
        host_id = str(payload.get("host_id") or "").strip()
        if not host_id:
            return _json_response(400, {"error": "missing host_id"})
        display_name = str(payload.get("display_name") or host_id)
        kind = str(payload.get("kind") or "unknown")
        status = str(payload.get("status") or "online")
        capabilities = payload.get("capabilities")
        if capabilities is not None and not isinstance(capabilities, dict):
            return _json_response(400, {"error": "capabilities must be an object"})
        # Only a real string counts. `_optional_str` would happily turn a dict
        # into its repr and store that as the fleet's idea of a version, and a
        # malformed heartbeat should cost the version field, not the whole
        # registration -- a host that cannot register is a host you lose.
        raw_version = payload.get("agent_version")
        agent_version = (
            raw_version.strip() or None if isinstance(raw_version, str) else None
        )
        raw_update = payload.get("update")
        update = raw_update if isinstance(raw_update, dict) else None
        try:
            registry = HarnessRegistry(self.duckdb_path)
            host = registry.register_host(
                host_id=host_id,
                display_name=display_name,
                kind=kind,
                local_url=_optional_str(payload.get("local_url")),
                tailscale_url=_optional_str(payload.get("tailscale_url")),
                connection_kind=str(payload.get("connection_kind") or "direct"),
                status=status,
                capabilities=capabilities,
                agent_version=agent_version,
                update=update,
            )
        except HostRetiredError as exc:
            return _json_response(409, {"error": str(exc)})
        except InvalidCapabilities as exc:
            # Validation errors contain only static messages, never wire data.
            return _json_response(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to register harness host %s: %s", host_id, exc)
            return _json_response(500, {"error": str(exc)})
        self.reconcile_pending_stops(host_id)
        body = {
            "host": host.__dict__,
            "content_consent": self.content_consent_state(),
            # The daemon needs an explicit startup signal: its token is opaque,
            # so it cannot otherwise distinguish a bound host credential from
            # a legacy cluster token before it chooses direct or relay mode.
            "relay_required": self._host_requires_relay(host_id),
        }
        # Every harnessd already polls this endpoint every 15 seconds, so the
        # fleet's target version rides this response rather than needing a
        # channel of its own. No planner, or no target, means no extra keys,
        # and a host that sees none simply stays where it is.
        planner = getattr(self, "update_planner", None)
        if planner is not None:
            try:
                body.update(planner.as_heartbeat_payload())
            except Exception:  # noqa: BLE001 - never fail a heartbeat over this
                log.exception("could not attach an update target to a heartbeat")
        return _json_response(200, body)

    def proxy_create_harness_session(
        self, host_id: str, payload: Mapping[str, Any], *, work_item_owner: str = "hub"
    ) -> tuple[int, str]:
        def failed(status: int, body: str) -> tuple[int, str]:
            # The queue persists an intent before this call and intentionally
            # treats a non-2xx as uncertain.  Keep the remote response here:
            # callers must not lose the only evidence of the rejecting check.
            log.warning(
                "harness create failed host_id=%s status=%s body=%r",
                host_id,
                status,
                body,
            )
            return status, body

        host = self._harness_host(host_id)
        if host is None:
            return failed(
                *_json_response(404, {"error": f"unknown harness host: {host_id}"})
            )
        # A silent spoke accepts nothing. Creating anyway produced the worst
        # possible outcome for the phone: a session row that says `running`,
        # records zero events, and reports no error anywhere, because the
        # create was delivered to a socket the host was not reading.
        if getattr(host, "connection_kind", "direct") == "relay":
            relay = self.relay_manager
            if relay is None or not relay.wait_until_responsive(
                host_id, RELAY_PROOF_TIMEOUT_S
            ):
                return failed(
                    *_json_response(
                        502,
                        {
                            "error": f"relay host is not responding: {host_id}",
                            "reason": _relay_silence_reason(relay, host_id),
                        },
                    )
                )
        status, body = self._harness_request(
            host,
            "/sessions",
            method="POST",
            payload=payload,
            timeout_s=CREATE_SESSION_TIMEOUT_S,
        )
        if 200 <= status < 300:
            try:
                self._sync_created_harness_session(
                    host_id, payload, body, work_item_owner=work_item_owner
                )
            except (RuntimeError, ValueError):
                # Never claim a coordinator launch succeeded unless the hub
                # committed the binding and durable ledger first. Best-effort
                # termination keeps a failed binding from becoming an
                # untracked live worker.
                try:
                    session_id = str(json.loads(body).get("session_id") or "")
                    if session_id:
                        self._harness_request(
                            host,
                            f"/sessions/{session_id}/terminate",
                            method="POST",
                            payload={},
                            timeout_s=10,
                        )
                except Exception:  # noqa: BLE001 - fail closed regardless
                    log.exception(
                        "failed to terminate uninitialized coordinator worker"
                    )
                return failed(
                    *_json_response(
                        503, {"error": "hub continuity initialization failed"}
                    )
                )
        if not 200 <= status < 300:
            return failed(status, body)
        return status, body

    def fetch_harness_provider_usage(self, host: Any) -> Mapping[str, Any]:
        """Fetch host-local provider facts through direct or relay routing."""
        status, body = self._harness_request(
            host, "/providers/usage", method="GET", timeout_s=10.0
        )
        if not 200 <= status < 300:
            raise RuntimeError("unavailable")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ValueError("provider usage response must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("provider usage response must be an object")
        return payload

    def fetch_advisory_content_bundle(
        self, host_id: str, target_ids: list[str]
    ) -> Mapping[str, Any]:
        """Fetch one ephemeral, redacted bundle through normal host routing."""
        if not _valid_advisory_target_ids(target_ids):
            raise ValueError("target_ids must be a non-empty list of unique IDs")
        host = self._harness_host(host_id)
        if host is None:
            raise ValueError(f"unknown harness host: {host_id}")
        consent = self.content_consent_state()
        if not consent["enabled"] or int(consent["epoch"]) <= 0:
            raise RuntimeError("content analysis is disabled")
        reconciliation = self._push_content_consent(host, consent)
        if reconciliation["state"] != "acknowledged":
            raise RuntimeError("content consent is not reconciled on host")
        status, body = self._harness_request(
            host,
            "/advisory/content-bundle",
            method="POST",
            payload={"target_ids": target_ids},
            timeout_s=15.0,
            max_response_bytes=_MAX_CONTENT_BUNDLE_RESPONSE_BYTES,
        )
        body_bytes = body.encode("utf-8")
        if len(body_bytes) > _MAX_CONTENT_BUNDLE_RESPONSE_BYTES:
            raise ValueError("content bundle response exceeds byte limit")
        if not 200 <= status < 300:
            raise RuntimeError(f"content bundle request failed with status {status}")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ValueError("content bundle response must be valid JSON") from exc
        _validate_advisory_content_bundle(payload, requested_ids=target_ids)
        log.info(
            "fetched advisory content bundle host=%s targets=%d bytes=%d bundle_hash=%s",
            host_id,
            len(payload["targets"]),
            len(body_bytes),
            payload["bundle_hash"],
        )
        return payload

    def fetch_advisory_content_version(
        self, host_id: str, target_ids: list[str]
    ) -> Mapping[str, Any]:
        """Fetch one bounded hashes-only version through normal host routing."""

        if not _valid_advisory_target_ids(target_ids):
            raise ValueError("target_ids must be a non-empty list of unique IDs")
        host = self._harness_host(host_id)
        if host is None:
            raise ValueError(f"unknown harness host: {host_id}")
        consent = self.content_consent_state()
        if not consent["enabled"] or int(consent["epoch"]) <= 0:
            raise RuntimeError("content analysis is disabled")
        reconciliation = self._push_content_consent(host, consent)
        if reconciliation["state"] != "acknowledged":
            raise RuntimeError("content consent is not reconciled on host")
        status, body = self._harness_request(
            host,
            "/advisory/content-version",
            method="POST",
            payload={"target_ids": target_ids},
            timeout_s=10.0,
            max_response_bytes=_MAX_CONTENT_VERSION_RESPONSE_BYTES,
        )
        body_bytes = body.encode("utf-8")
        if len(body_bytes) > _MAX_CONTENT_VERSION_RESPONSE_BYTES:
            raise ValueError("content version response exceeds byte limit")
        if not 200 <= status < 300:
            raise RuntimeError(f"content version request failed with status {status}")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ValueError("content version response must be valid JSON") from exc
        _validate_advisory_content_version(payload, requested_ids=target_ids)
        log.info(
            "fetched advisory content version host=%s targets=%d bundle_hash=%s",
            host_id,
            len(payload["targets"]),
            payload["bundle_hash"],
        )
        return payload

    def _propagate_content_consent(
        self, enabled: bool, epoch: int
    ) -> list[dict[str, Any]]:
        try:
            hosts = HarnessRegistry(self.duckdb_path).list_hosts()
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to enumerate hosts for content consent: %s", exc)
            return [{"host_id": "fleet", "state": "failed"}]
        consent = {"enabled": enabled, "epoch": epoch}
        results: list[dict[str, Any]] = []
        for host in hosts:
            if not host_liveness(host).usable:
                results.append({"host_id": host.host_id, "state": "disconnected"})
                continue
            results.append(self._push_content_consent(host, consent))
        return results

    def _push_content_consent(
        self, host: Any, consent: Mapping[str, Any]
    ) -> dict[str, Any]:
        status, body = self._harness_request(
            host,
            "/advisory/content-consent",
            method="POST",
            payload={
                "enabled": bool(consent["enabled"]),
                "epoch": int(consent["epoch"]),
            },
            timeout_s=10.0,
        )
        if status == 502:
            return {"host_id": host.host_id, "state": "disconnected"}
        try:
            response = json.loads(body)
        except json.JSONDecodeError:
            response = None
        if (
            status == 409
            and isinstance(response, dict)
            and response.get("error") == "stale consent epoch"
        ):
            sent_epoch = int(consent["epoch"])
            current_epoch = response.get("current_epoch")
            if type(current_epoch) is int and current_epoch >= 0:
                reason = (
                    "stale consent epoch: "
                    f"host at {current_epoch}, central sent {sent_epoch}"
                )
                result: dict[str, Any] = {
                    "host_id": host.host_id,
                    "state": "failed",
                    "error": reason,
                    "reason": reason,
                    "reason_code": "stale_consent_epoch",
                    "current_epoch": current_epoch,
                }
                if response.get("current_enabled") is bool(consent["enabled"]):
                    # The desired policy is already active on this host.  It
                    # is converged even though central still needs to advance
                    # its durable epoch before the one bounded re-propagation.
                    result["state"] = "acknowledged"
                return result
            reason = (
                "stale consent epoch: host epoch unavailable, "
                f"central sent {sent_epoch}"
            )
            return {
                "host_id": host.host_id,
                "state": "failed",
                "error": reason,
                "reason": reason,
                "reason_code": "stale_consent_epoch",
            }
        if not 200 <= status < 300:
            return {"host_id": host.host_id, "state": "failed"}
        acknowledged = response
        expected = {
            "enabled": bool(consent["enabled"]),
            "epoch": int(consent["epoch"]),
        }
        if acknowledged != expected:
            return {"host_id": host.host_id, "state": "failed"}
        return {"host_id": host.host_id, "state": "acknowledged"}

    def lifecycle_report(self) -> tuple[int, str]:
        from drover.server.harness.lifecycle_report import report

        with self._lifecycle_scan_lock:
            payload = report(self, self.lifecycle_config)
            self._lifecycle_summary = dict(
                payload["summary"],
                mode=payload["mode"],
                scanned_at=payload["scanned_at"],
            )
        return _json_response(200, payload)

    def lifecycle_health(self) -> dict:
        return dict(self._lifecycle_summary, mode=self.lifecycle_config.mode)

    def harness_publications(self, session_id: str, payload=None) -> tuple[int, str]:
        from drover.server.harness.lifecycle import LifecycleStore

        store = LifecycleStore(self.duckdb_path)
        try:
            if store.registry.get_session(session_id) is None:
                return _json_response(404, {"error": "unknown harness session"})
            if payload is None:
                return _json_response(
                    200, {"publications": store.publications(session_id)}
                )
            return _json_response(
                200, {"publication": store.report_publication(session_id, payload)}
            )
        except ValueError as exc:
            return _json_response(400, {"error": str(exc)})

    def harness_worker_states(self, session_ids: list[str]) -> tuple[int, str]:
        """Explicit worker states (#785); PostgreSQL control plane only."""
        from drover.server.control_outbox import is_postgres_connection
        from drover.server.harness.registry import HarnessRegistry
        from drover.server.harness.worker_state import worker_states

        if len(session_ids) > 200:
            return _json_response(400, {"error": "at most 200 session ids"})
        with HarnessRegistry(self.duckdb_path)._connect() as con:
            if not is_postgres_connection(con):
                return _json_response(
                    501, {"error": "worker states need the PostgreSQL control plane"}
                )
            rows = worker_states(con, session_ids or None)
        return _json_response(200, {"worker_states": rows})

    def proxy_terminate_harness_session(self, session_id: str) -> tuple[int, str]:
        with self._session_lock_for(session_id):
            return self._proxy_terminate_harness_session(session_id)

    def _proxy_terminate_harness_session(self, session_id: str) -> tuple[int, str]:
        session = self._harness_session(session_id)
        if session is None:
            return _json_response(
                404, {"error": f"unknown harness session: {session_id}"}
            )
        from drover.server.harness.lifecycle import LifecycleStore

        store = LifecycleStore(self.duckdb_path)
        operation_id = store.request_stop(session_id)
        if not store.pending(session_id=session_id):
            return _json_response(
                200,
                {
                    "session_id": session_id,
                    "status": session.status,
                    "operation_id": operation_id,
                },
            )
        host = self._harness_host(session.host_id)
        if host is None:
            status, body = 502, ""
        else:
            try:
                status, body = self._harness_request(
                    host, f"/sessions/{session_id}/terminate", method="POST", payload={}
                )
            except Exception:
                status, body = 502, ""
        store.attempted(
            operation_id, None if 200 <= status < 300 else f"host_status_{status}"
        )
        if (
            status != 202
            and 200 <= status < 300
            and self._sync_terminated_harness_session(session_id, body)
        ):
            return status, body
        if status in (404, 502, 504) or 200 <= status < 300:
            return _json_response(
                202,
                {
                    "session_id": session_id,
                    "operation_id": operation_id,
                    "state": "pending",
                    "status": session.status,
                },
            )
        return status, body

    def reconcile_pending_stops(self, host_id: str) -> None:
        from drover.server.harness.lifecycle import LifecycleStore

        store = LifecycleStore(self.duckdb_path)
        # Bounded work on each heartbeat; repeated requests are idempotent.
        for operation_id, session_id, _, _ in store.pending(host_id=host_id)[:20]:
            with self._session_lock_for(session_id):
                if not any(
                    op[0] == operation_id
                    for op in store.pending(host_id=host_id, session_id=session_id)
                ):
                    continue
                host = self._harness_host(host_id)
                if host is None:
                    return
                try:
                    status, body = self._harness_request(
                        host,
                        f"/sessions/{session_id}",
                        method="GET",
                        payload={},
                        timeout_s=1.0,
                    )
                    if 200 <= status < 300:
                        payload = json.loads(body)
                        payload = payload.get("session", payload)
                        if store.confirm(operation_id, payload):
                            self.invalidate_harness_cache()
                            continue
                        # Replay only explicit user intent, never policy intent.
                        self._proxy_terminate_harness_session(session_id)
                except Exception:
                    store.attempted(operation_id, "reconciliation_unavailable")

    def harness_session_turn_active(self, session_id: str) -> bool | None:
        """Read the host's live structured-turn state without changing it.

        A missing, malformed, or unreachable value is deliberately ``None``:
        callers must keep their durable claim rather than infer idleness from a
        mutable registry projection.
        """
        session = self._harness_session(session_id)
        if session is None:
            return None
        host = self._harness_host(session.host_id)
        if host is None:
            return None
        status, body = self._harness_request(
            host, f"/sessions/{session_id}", method="GET", payload={}, timeout_s=1.0
        )
        if not 200 <= status < 300:
            return None
        try:
            payload = json.loads(body)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        active = payload.get("turn_active")
        return active if isinstance(active, bool) else None

    def proxy_harness_session_action(
        self,
        session_id: str,
        action: str,
        payload: Mapping[str, Any],
        *,
        recovery_payload_factory: Callable[[], Mapping[str, Any] | None] | None = None,
    ) -> tuple[int, str]:
        """Proxy an action, optionally supplying launch-only recovery context.

        The factory is evaluated only after harnessd has authoritatively
        reported this exact structured session missing.  Its result is sent to
        ``/recover`` only; it is never included in the original or replayed
        turn payload, persisted by this collector, or logged here.
        """
        # A turn can spend seconds preparing or recovering. Stop must reach
        # harnessd while that request is still in flight.
        if action == "interrupt":
            return self._proxy_harness_session_action(
                session_id, action, payload, recovery_payload_factory
            )
        with self._session_lock_for(session_id):
            return self._proxy_harness_session_action(
                session_id, action, payload, recovery_payload_factory
            )

    def _proxy_harness_session_action(
        self,
        session_id: str,
        action: str,
        payload: Mapping[str, Any],
        recovery_payload_factory: Callable[[], Mapping[str, Any] | None] | None = None,
    ) -> tuple[int, str]:
        session = self._harness_session(session_id)
        if session is None:
            return _json_response(
                404, {"error": f"unknown harness session: {session_id}"}
            )
        host = self._harness_host(session.host_id)
        if host is None:
            return _json_response(
                404, {"error": f"unknown harness host: {session.host_id}"}
            )
        status, body = self._harness_request(
            host,
            f"/sessions/{session_id}/{action}",
            method="POST",
            payload=payload,
            # Turn bodies can carry base64 images — orders of magnitude
            # larger than any other proxied payload.
            timeout_s=60.0 if action == "turns" else 15.0,
        )
        if (
            action == "turns"
            and status == 404
            and _error_text(body) == f"unknown structured session: {session_id}"
        ):
            native_session_id = self._native_session_id_for_recovery(session_id)
            # Whether the harness can recover is the host adapter's decision
            # (native_resume + recover_after_restart); it answers 409 if not.
            if native_session_id is None:
                return _json_response(409, {"error": _RECOVERY_UNAVAILABLE})
            recovery_payload: dict[str, Any] = {"native_session_id": native_session_id}
            if recovery_payload_factory is not None:
                try:
                    extra = recovery_payload_factory()
                except Exception:  # noqa: BLE001 - no credential diagnostic here
                    return _json_response(409, {"error": _RECOVERY_UNAVAILABLE})
                if not isinstance(extra, Mapping):
                    return _json_response(409, {"error": _RECOVERY_UNAVAILABLE})
                owner_bearer = extra.get("continuity_owner_bearer")
                if not isinstance(owner_bearer, str) or not owner_bearer:
                    return _json_response(409, {"error": _RECOVERY_UNAVAILABLE})
                # The recovery contract intentionally admits no arbitrary
                # caller keys. The bearer exists only on this request.
                recovery_payload["continuity_owner_bearer"] = owner_bearer
            elif session.handoff_mode == "work_coordinator":
                service = getattr(self, "work_control", None)
                bridge = getattr(service, "harness", None)
                factory = getattr(bridge, "recovery_payload_for_session", None)
                try:
                    extra = factory(session_id) if callable(factory) else None
                except Exception:  # noqa: BLE001 - recovery stays fail-closed
                    extra = None
                binding = (
                    extra.get("work_coordinator_continuity")
                    if isinstance(extra, Mapping)
                    else None
                )
                if not isinstance(binding, Mapping):
                    return _json_response(409, {"error": _RECOVERY_UNAVAILABLE})
                # This verified launch envelope reaches only the authenticated
                # paired daemon recovery call; it is never logged or persisted.
                recovery_payload["work_coordinator_continuity"] = binding
            recovery_status, _recovery_body = self._harness_request(
                host,
                f"/sessions/{session_id}/recover",
                method="POST",
                payload=recovery_payload,
                timeout_s=15.0,
            )
            if recovery_status == 409:
                return _json_response(409, {"error": _RECOVERY_UNAVAILABLE})
            if not 200 <= recovery_status < 300:
                return recovery_status, _recovery_body
            try:
                HarnessRegistry(self.duckdb_path).mark_session_recovered(
                    session_id, native_session_id
                )
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "failed to sync recovered harness session %s: %s",
                    session_id,
                    exc,
                )
            self.invalidate_harness_cache()
            status, body = self._harness_request(
                host,
                f"/sessions/{session_id}/{action}",
                method="POST",
                payload=payload,
                timeout_s=60.0,
            )
        if action == "turns" and 200 <= status < 300:
            self._sync_harness_session_preferences(session_id, payload)
        return status, body

    def _native_session_id_for_recovery(self, session_id: str) -> str | None:
        try:
            registry = HarnessRegistry(self.duckdb_path)
            session = registry.get_session(session_id)
            if session is not None and session.native_session_id:
                return session.native_session_id
            for event in reversed(registry.list_events(session_id)):
                payload = event.payload or {}
                candidates = [payload.get("native_session_id")]
                nested = payload.get("payload")
                if isinstance(nested, dict):
                    candidates.append(nested.get("native_session_id"))
                for candidate in candidates:
                    if isinstance(candidate, str) and candidate.strip():
                        return candidate.strip()
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "failed to resolve native session id for %s: %s", session_id, exc
            )
        return None

    def _session_lock_for(self, session_id: str) -> threading.Lock:
        with self._session_locks_guard:
            return self._session_locks.setdefault(session_id, threading.Lock())

    def proxy_harness_native_sessions(
        self,
        host_id: str,
        query: Mapping[str, Any],
    ) -> tuple[int, str]:
        host = self._harness_host(host_id)
        if host is None:
            return _json_response(404, {"error": f"unknown harness host: {host_id}"})
        params = {
            key: value
            for key, value in {
                "harness": query.get("harness"),
                "cwd": query.get("cwd"),
                "limit": query.get("limit") or 20,
            }.items()
            if value not in {None, ""}
        }
        path = "/native-sessions"
        if params:
            path = f"{path}?{urlencode(params)}"
        return self._harness_request(
            host,
            path,
            method="GET",
            payload={},
        )

    def proxy_harness_fs_list(
        self,
        host_id: str,
        path_text: str,
        query: str = "",
        cursor: str = "",
        limit: str = "100",
    ) -> tuple[int, str]:
        """Browse bounded directory metadata on the selected host."""
        return self._proxy_harness_fs(
            host_id,
            "/fs/list?"
            + urlencode(
                {
                    "host_id": host_id,
                    "path": path_text,
                    "filter": query,
                    "cursor": cursor,
                    "limit": limit,
                }
            ),
            method="GET",
            payload={},
        )

    def proxy_harness_fs_create(
        self, host_id: str, payload: Mapping[str, Any]
    ) -> tuple[int, str]:
        return self._proxy_harness_fs(
            host_id,
            "/fs/create",
            method="POST",
            payload={
                "host_id": host_id,
                "path": payload.get("path"),
                "name": payload.get("name"),
            },
        )

    def proxy_harness_fs_complete(
        self, host_id: str, path_text: str
    ) -> tuple[int, str]:
        """Proxy one keystroke's worth of path completion to a host."""
        return self._proxy_harness_fs(
            host_id,
            "/fs/complete?" + urlencode({"path": path_text}),
            method="GET",
            payload={},
        )

    def proxy_harness_fs_exists(
        self, host_id: str, payload: Mapping[str, Any]
    ) -> tuple[int, str]:
        """Proxy a bounded "are these still directories?" batch to a host."""
        return self._proxy_harness_fs(
            host_id, "/fs/exists", method="POST", payload=payload
        )

    def _proxy_harness_fs(
        self,
        host_id: str,
        path: str,
        *,
        method: str,
        payload: Mapping[str, Any],
    ) -> tuple[int, str]:
        """Route an ``/fs/*`` call so each failure stays distinguishable (#232).

        The client turns these failures into different hints, so they must not
        collapse into one "not found". An unknown host is 404 "unknown harness
        host". A registry that could not be read is the hub's fault, and
        transient: 500, never 404 and never 503, which a phone treats as a
        cooldown for every read on the hub. A host that answers 404 runs a
        release older than these routes -- harnessd 404s only unknown paths --
        so the hub answers with its own ``reason: unsupported`` body. That
        status stays 404 on purpose: shipped app builds treat any 404 here as
        "stay quiet" and anything else as "can't reach the host", so a new
        status would make them blame a host that answered. Clients from #232
        on tell it apart from the unknown-host 404 by its text.
        """
        try:
            host = self._harness_host(host_id, raise_errors=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to load harness host %s: %s", host_id, exc)
            return _json_response(500, {"error": "harness registry unavailable"})
        if host is None:
            return _json_response(404, {"error": f"unknown harness host: {host_id}"})
        status, body = self._harness_request(
            host,
            path,
            method=method,
            payload=payload,
            timeout_s=(
                FS_LIST_TIMEOUT_S
                if path.startswith("/fs/list?")
                else FS_COMPLETE_TIMEOUT_S
            ),
            **(
                {"max_response_bytes": 1024 * 1024}
                if path.startswith("/fs/list?")
                else {}
            ),
        )
        if status == 404:
            return _json_response(
                404,
                {
                    "error": f"host does not support path completion: {host_id}",
                    "reason": "unsupported",
                },
            )
        return status, body

    def proxy_harness_model_catalog(
        self, host_id: str, harness: str, *, refresh: bool = False
    ) -> tuple[int, str]:
        """Fetch one host catalog and degrade safely to the central LKG."""
        if (
            not isinstance(host_id, str)
            or not host_id
            or len(host_id) > MAX_ID_LENGTH
            or not isinstance(harness, str)
            or not harness
            or len(harness) > MAX_ID_LENGTH
            or not isinstance(refresh, bool)
        ):
            return _json_response(400, {"error": "invalid model catalog request"})

        host = self._harness_host(host_id)
        if host is None:
            return _json_response(404, {"error": "unknown harness host"})
        advertised = host.capabilities.get("harnesses")
        if not isinstance(advertised, list) or not any(
            isinstance(item, dict)
            and item.get("name") == harness
            and item.get("enabled") is True
            for item in advertised
        ):
            return _json_response(404, {"error": "harness is not enabled"})

        path = "/model-catalog?" + urlencode(
            {"harness": harness, "refresh": "1" if refresh else "0"}
        )
        try:
            status, body = self._harness_request(
                host,
                path,
                method="GET",
                payload={},
                timeout_s=7.0,
                max_response_bytes=MAX_CATALOG_WIRE_BYTES,
            )
        except Exception as exc:  # noqa: BLE001 - normalized to safe metadata
            reason = _model_catalog_exception_reason(exc)
            return self._stale_model_catalog_response(host_id, harness, reason)

        if not isinstance(body, str):
            return self._stale_model_catalog_response(
                host_id, harness, "protocol_error"
            )
        try:
            body_bytes = body.encode("utf-8")
        except UnicodeEncodeError:
            return self._stale_model_catalog_response(
                host_id, harness, "protocol_error"
            )
        if len(body_bytes) > MAX_CATALOG_WIRE_BYTES:
            return self._stale_model_catalog_response(
                host_id, harness, "protocol_error"
            )
        if not 200 <= status < 300:
            reason = _model_catalog_failure_reason(status, body)
            return self._stale_model_catalog_response(host_id, harness, reason)

        try:
            decoded = json.loads(body)
            envelope = CatalogEnvelope.from_wire(decoded, host_id, harness)
            normalized_body = catalog_wire_bytes(envelope).decode("utf-8")
        except (TypeError, json.JSONDecodeError, ValueError):
            return self._stale_model_catalog_response(
                host_id, harness, "protocol_error"
            )

        if envelope.stale:
            return self._stale_model_catalog_response(
                host_id, harness, envelope.stale_reason or "protocol_error"
            )

        if envelope.account_scope_id is not None:
            try:
                HarnessRegistry(self.duckdb_path).save_model_catalog(
                    host_id,
                    harness,
                    envelope.account_scope_id,
                    envelope.to_wire(),
                )
            except Exception as exc:  # noqa: BLE001 - live result remains usable
                log.warning(
                    "failed to persist model catalog host=%s harness=%s: %s",
                    host_id,
                    harness,
                    exc,
                )
        return 200, normalized_body

    def _stale_model_catalog_response(
        self, host_id: str, harness: str, reason: str
    ) -> tuple[int, str]:
        cached = HarnessRegistry(self.duckdb_path).latest_model_catalog(
            host_id, harness
        )
        try:
            if cached is None:
                envelope = CatalogEnvelope.empty_failure(host_id, harness, reason)
            else:
                cached = dict(cached)
                cached["stale"] = True
                cached["stale_reason"] = reason
                envelope = CatalogEnvelope.from_wire(cached, host_id, harness)
            body = catalog_wire_bytes(envelope).decode("utf-8")
        except (TypeError, ValueError):
            envelope = CatalogEnvelope.empty_failure(host_id, harness, "protocol_error")
            body = catalog_wire_bytes(envelope).decode("utf-8")
        return 200, body

    def proxy_harness_auth(
        self,
        host_id: str,
        harness: str,
        action: str,
        *,
        flow_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, str]:
        host = self._harness_host(host_id)
        if host is None:
            return _json_response(404, {"error": f"unknown harness host: {host_id}"})

        if action in {"status", "start"}:
            path = f"/auth/{quote(harness, safe='')}/{action}"
        elif action in {"flow", "cancel", "input"} and flow_id:
            suffix = {"flow": "", "cancel": "/cancel", "input": "/input"}[action]
            path = f"/auth/{quote(harness, safe='')}/flows/{quote(flow_id, safe='')}{suffix}"
        else:
            return _json_response(400, {"error": "invalid auth action"})

        status, body = self._harness_request(
            host,
            path,
            method="GET" if action in {"status", "flow"} else "POST",
            # Only the input action carries one; the rest are bodyless POSTs.
            payload=payload or {},
        )
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return status, body
        if isinstance(payload, dict):
            payload.setdefault("host_id", host_id)
            payload.setdefault("harness", harness)
            return _json_response(status, payload)
        return status, body

    def proxy_harness_native_transcript(self, session_id: str) -> tuple[int, str]:
        session = self._harness_session(session_id)
        if session is None:
            return _json_response(
                404, {"error": f"unknown harness session: {session_id}"}
            )
        host = self._harness_host(session.host_id)
        if host is None:
            return _json_response(
                404, {"error": f"unknown harness host: {session.host_id}"}
            )
        params = {
            key: value
            for key, value in {
                "native_session_id": session.native_session_id,
                "limit": 100,
            }.items()
            if value not in {None, ""}
        }
        path = f"/sessions/{session_id}/native-transcript"
        if params:
            path = f"{path}?{urlencode(params)}"
        # 2.0s: the transcript endpoint is polled, and the sub-second-only
        # rule for RelayManager.request permits any timeout >= 1s.
        status, body = self._harness_request(
            host,
            path,
            method="GET",
            payload={},
            timeout_s=2.0,
        )
        if status == 404 and session.host_id in {"mac-mini", "localhost"}:
            transcript = native_transcript_for_session(
                harness=session.harness,
                cwd=session.cwd,
                native_session_id=session.native_session_id,
                limit=100,
            )
            provider_session_id = transcript.get("session_id")
            transcript.update(
                {
                    "host_id": session.host_id,
                    "session_id": session_id,
                    "native_session_id": provider_session_id,
                    "harness": session.harness,
                    "cwd": session.cwd,
                }
            )
            return _json_response(200, transcript)
        return status, body

    def continue_harness_session(
        self,
        session_id: str,
        payload: Mapping[str, Any],
    ) -> tuple[int, str]:
        source = self._harness_session(session_id)
        if source is None:
            return _json_response(
                404, {"error": f"unknown harness session: {session_id}"}
            )
        target_host_id = str(payload.get("target_host_id") or source.host_id)
        target_harness = str(payload.get("target_harness") or source.harness)
        native_resume = payload.get("native_resume")
        handoff_mode = "native_resume" if native_resume else "nexus_handoff"
        # The target host's advertised matrix is the only routing input: no
        # hub-side adapter list, and no name-based guess for a matrix-less
        # (pre-#418) host, which is metadata only and cannot be continued onto.
        target_host = self._harness_host(target_host_id)
        target_row = next(
            (
                row
                for row in (
                    target_host.capabilities.get("harnesses", []) if target_host else []
                )
                if isinstance(row, dict) and row.get("name") == target_harness
            ),
            None,
        )
        if target_row is None or "capabilities" not in target_row:
            return _json_response(
                400,
                {
                    "error": "target host does not advertise capabilities for this "
                    "harness; upgrade Drover on that host to continue onto it"
                },
            )
        matrix = target_row["capabilities"]
        modes = matrix.get("launch_modes", []) if isinstance(matrix, dict) else []
        if (
            not isinstance(matrix, dict)
            or matrix.get("schema_version") != 1
            or target_row.get("enabled") is not True
            or not modes
        ):
            return _json_response(400, {"error": "target harness is not launchable"})
        if native_resume and matrix.get("native_resume") is not True:
            return _json_response(
                400, {"error": "target harness does not support native resume"}
            )
        handoff_prompt = (
            None
            if native_resume and target_harness == source.harness
            else self._build_handoff_prompt(source, target_harness=target_harness)
        )
        if "structured" in modes:
            # Structured wins when both modes are advertised, as in the clients.
            # A handoff seed becomes the first turn ("prompt"), delivered once
            # the driver is up, so there is no typed-seed race against the
            # CLI's cold start (and no rows/cols/initial_input -- those are PTY
            # concepts). Native resume reopens the provider session through
            # the adapter's own resume operation.
            structured_payload: dict[str, Any] = {
                "mode": "structured",
                "harness": target_harness,
                "cwd": source.cwd,
                "repo_owner": source.repo_owner,
                "repo_name": source.repo_name,
                "branch": source.branch,
                "source_session_id": source.session_id,
                "handoff_mode": (
                    "nexus_handoff" if handoff_prompt is not None else handoff_mode
                ),
            }
            if native_resume:
                structured_payload["native_resume"] = native_resume
            if handoff_prompt is not None:
                structured_payload["prompt"] = handoff_prompt
            return self.proxy_create_harness_session(target_host_id, structured_payload)
        launch_payload: dict[str, Any] = {
            "mode": "pty",
            "harness": target_harness,
            "cwd": source.cwd,
            "repo_owner": source.repo_owner,
            "repo_name": source.repo_name,
            "branch": source.branch,
            "source_session_id": source.session_id,
            "handoff_mode": handoff_mode,
            "native_resume": native_resume,
            "rows": payload.get("rows") or 32,
            "cols": payload.get("cols") or 100,
        }
        if handoff_prompt is not None:
            launch_payload["initial_input"] = handoff_prompt
            launch_payload["handoff_mode"] = "nexus_handoff"
        return self.proxy_create_harness_session(target_host_id, launch_payload)

    def harness_terminal_route(
        self, session_id: str
    ) -> tuple["HarnessHost", str] | None:
        """Resolve a terminal attach to its host + host-relative path.

        Runs the same reconcile/status/host checks
        ``harness_terminal_endpoint`` has always run; split out so callers
        that need the host object itself (to check relay liveness) don't
        have to re-derive it from a joined URL.
        """
        if not self._reconcile_harness_session_from_host(session_id):
            return None
        session = self._harness_session(session_id)
        if session is None:
            return None
        if str(session.status) not in {"created", "starting", "running"}:
            return None
        host = self._harness_host(session.host_id)
        if host is None:
            return None
        return host, f"/sessions/{session_id}/terminal"

    def harness_terminal_endpoint(self, session_id: str) -> str | None:
        route = self.harness_terminal_route(session_id)
        if route is None:
            return None
        host, path = route
        endpoint = _harness_endpoint(host)
        if not endpoint:
            return None
        return f"{endpoint}{path}"

    def _reconcile_harness_session_from_host(self, session_id: str) -> bool:
        session = self._harness_session(session_id)
        if session is None:
            return False
        if str(session.status) not in {"created", "starting", "running"}:
            return True
        host = self._harness_host(session.host_id)
        if host is None:
            return True
        # 1.0s: this gates every terminal attach, so it must fail fast on a
        # hung host; the sub-second-only rule for RelayManager.request
        # permits any timeout >= 1s.
        status, body = self._harness_request(
            host,
            f"/sessions/{session_id}",
            method="GET",
            payload={},
            timeout_s=1.0,
        )
        from drover.server.harness.lifecycle import LifecycleStore

        store = LifecycleStore(self.duckdb_path)
        pending = store.pending(session_id=session_id)
        if pending:
            if 200 <= status < 300:
                self._sync_terminated_harness_session(session_id, body)
            return True
        if 200 <= status < 300:
            return True
        if status == 404:
            self._mark_harness_session_missing_on_host(session_id)
            return False
        log.warning(
            "failed to reconcile harness session %s from %s: %s %s",
            session_id,
            host.host_id,
            status,
            body.strip()[:300],
        )
        return True

    def _tombstone_stale_harness_session(self, session_id: str) -> None:
        # Mirrors _sync_terminated_harness_session's terminal status so the
        # row buckets as done on clients, but records why the daemon never
        # acknowledged the terminate.
        try:
            HarnessRegistry(self.duckdb_path).update_session_status(
                session_id,
                "terminated",
                ended_at=datetime.now(timezone.utc),
                last_error="session missing on host; tombstoned by central terminate",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "failed to tombstone stale harness session %s: %s", session_id, exc
            )

    def _mark_harness_session_missing_on_host(self, session_id: str) -> None:
        try:
            HarnessRegistry(self.duckdb_path).update_session_status(
                session_id,
                "completed",
                ended_at=datetime.now(timezone.utc),
                last_error="host no longer has active PTY session; reconciled before terminal attach",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to mark stale harness session %s: %s", session_id, exc)

    def harness_snapshot(
        self,
        *,
        include_hosts: bool = True,
        include_sessions: bool = True,
        include_retired: bool = False,
        archived_limit: int | None = _UNSET_ARCHIVED_LIMIT,
    ) -> dict[str, Any]:
        from drover.server.cockpit.service import COCKPIT_SECTIONS

        try:
            # Query the live database rather than copying it: the file is
            # ~483MB and this runs on every fleet poll (measured 0.78s per
            # copy against a 5s poll = a 16% disk duty cycle per client, and
            # it grows with the store). Two indexed reads under the
            # registry's connect lock cost microseconds. Live reads beside
            # live writers are the supported path -- see
            # open_duckdb_connection's docstring.
            if archived_limit is _UNSET_ARCHIVED_LIMIT:
                archived_limit = self.archived_session_limit
            # ``duckdb_path`` remains the stable control-store selector.  In
            # PostgreSQL mode its legacy sidecar does not exist, and requiring
            # it here made an API role report an empty fleet even though the
            # registered central store was healthy.  HarnessRegistry resolves
            # the selected control backend without consulting the lake.
            registry = HarnessRegistry(self.duckdb_path)
            # The default listing already excludes retired hosts; pass the
            # opt-in flag only when asked so the live-fleet path keeps the
            # plain ``list_hosts()`` contract every registry implements.
            if not include_hosts:
                hosts = []
            elif include_retired:
                hosts = registry.list_hosts(include_retired=True)
            else:
                hosts = registry.list_hosts()
            sessions = (
                registry.list_sessions(archived_limit=archived_limit)
                if include_sessions
                else []
            )
            # Historical sessions retain the original display name even when
            # their host is no longer part of the live fleet.
            session_hosts = (
                {
                    host.host_id: host
                    for host in registry.list_hosts(include_retired=True)
                }
                if sessions
                else {}
            )
            try:
                turn_kinds = registry.completed_turn_kinds(
                    [
                        session.session_id
                        for session in sessions
                        if session.effective_awaiting == "input"
                    ]
                )
            except Exception as exc:  # noqa: BLE001
                # Optional enrichment must not hide the fleet when an older
                # registry lacks it or its lookup temporarily fails.
                log.warning("failed to load completed turn kinds: %s", exc)
                turn_kinds = {}
            previews = registry.latest_session_previews(
                [session.session_id for session in sessions]
            )
            try:
                recaps = registry.latest_live_recaps(
                    [session.session_id for session in sessions]
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("failed to load live session recaps: %s", exc)
                recaps = {}
            return {
                "lifecycle": self.lifecycle_health(),
                "cockpit_api_version": 1,
                "cockpit_sections": list(COCKPIT_SECTIONS),
                "hosts": [
                    _harness_host_dict(host, self.relay_manager) for host in hosts
                ],
                "sessions": [
                    _harness_session_dict(
                        session,
                        previews.get(session.session_id),
                        recaps.get(session.session_id),
                        session_hosts.get(session.host_id),
                        turn_kinds.get(session.session_id),
                    )
                    for session in sessions
                ],
                "cwd_suggestions": _harness_cwd_suggestions(
                    sessions, self.favorite_cwds
                ),
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to render harness snapshot: %s", exc)
            return {"hosts": [], "sessions": [], "error": str(exc)}

    def harness_session_snapshot(self, session_id: str) -> dict[str, Any]:
        try:
            self._reconcile_harness_session_from_host(session_id)
            # Live read, same reasoning as harness_snapshot above.
            registry = HarnessRegistry(self.duckdb_path)
            session = registry.get_session(session_id)
            if session is None:
                return {"error": f"unknown harness session: {session_id}"}
            host = registry.get_host(session.host_id)
            events = registry.list_events(
                session_id, resolver=self._archive_resolver_for_request()
            )
            native_transcript: dict[str, Any] | None = None
            status, body = self.proxy_harness_native_transcript(session_id)
            if 200 <= status < 300:
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    parsed = {}
                if isinstance(parsed, dict):
                    native_transcript = parsed
            return {
                "session": _harness_session_dict(session),
                "host": host.__dict__ if host else None,
                "events": [event.__dict__ for event in events],
                "native_transcript": native_transcript,
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to render harness session %s: %s", session_id, exc)
            return {"error": str(exc)}

    def _archive_resolver_for_request(self) -> Any | None:
        if self.archive_resolver_factory is not None:
            return self.archive_resolver_factory()
        return self.archive_resolver

    def _harness_host(self, host_id: str, *, raise_errors: bool = False) -> Any | None:
        try:
            registry = HarnessRegistry(self.duckdb_path)
            host = registry.get_host(host_id)
            return (
                host
                if host is not None and getattr(host, "retired_at", None) is None
                else None
            )
        except Exception as exc:  # noqa: BLE001
            if raise_errors:
                raise
            log.warning("failed to load harness host %s: %s", host_id, exc)
            return None

    def _harness_session(self, session_id: str) -> Any | None:
        try:
            registry = HarnessRegistry(self.duckdb_path)
            return registry.get_session(session_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to load harness session %s: %s", session_id, exc)
            return None

    def _sync_created_harness_session(
        self,
        host_id: str,
        request_payload: Mapping[str, Any],
        response_body: str,
        *,
        work_item_owner: str = "hub",
    ) -> None:
        try:
            payload = json.loads(response_body)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "successful harness create response must be valid JSON"
            ) from exc
        if not isinstance(payload, dict):
            raise ValueError("successful harness create response must be an object")
        work_continuity = None
        if request_payload.get("work_coordinator_continuity") is not None:
            from drover.server.harness.work_coordinator import (
                parse_work_coordinator_continuity,
            )

            # Verify the exact hub-issued binding before the hub writes the
            # sole authoritative continuity ledger.
            work_continuity, _ = parse_work_coordinator_continuity(
                request_payload,
                hub_secret=self.work_coordinator_continuity_secret,
            )
        session_id = str(payload.get("session_id") or "").strip()
        if not session_id:
            raise ValueError("successful harness create response lacks session_id")
        if request_payload.get("factory_observer") is not None:
            from drover.server.harness.factory_observer import (
                FactoryObserverRequestError,
                parse_factory_observer_launch,
            )

            # The host already accepted and started this session. A hub whose
            # parser disagrees (mixed versions) must still record the row the
            # host created, rather than fail the proxied create after the fact.
            try:
                _, request_payload = parse_factory_observer_launch(
                    request_payload, host_id=host_id
                )
            except FactoryObserverRequestError as exc:
                log.warning(
                    "factory observer metadata for %s not normalized: %s",
                    session_id,
                    exc,
                )
                request_payload = dict(request_payload)
            # The request names the source checkout. Persist the isolated
            # directory created by the host, including on idempotent retries.
            observer = payload.get("factory_observer")
            worktree = observer.get("worktree") if isinstance(observer, dict) else None
            request_payload["cwd"] = (
                _optional_str(worktree.get("path"))
                if isinstance(worktree, dict)
                else None
            )
        harness = str(
            payload.get("harness") or request_payload.get("harness") or "shell"
        )
        command = payload.get("command") or request_payload.get("command") or harness
        status = str(payload.get("status") or "running")
        mode = str(payload.get("mode") or request_payload.get("mode") or "pty")
        registry = HarnessRegistry(self.duckdb_path)
        try:
            existing = registry.get_session(session_id)
            if (
                work_continuity is not None
                and existing is not None
                and (
                    existing.handoff_mode != "work_coordinator"
                    or existing.source_session_id != work_continuity.source_session_id
                )
            ):
                raise ValueError(
                    "existing session conflicts with hub continuity binding"
                )
            if existing is None:

                def register_work_item(con, created_session_id):
                    service = getattr(self, "work_control", None)
                    if service is not None:
                        service.register_hub_launch(
                            con,
                            session_id=created_session_id,
                            payload=request_payload,
                            owner=work_item_owner,
                        )

                registry.create_session(
                    session_id=session_id,
                    host_id=host_id,
                    harness=harness,
                    mode=mode,
                    command=_command_label(command),
                    repo_owner=_optional_str(request_payload.get("repo_owner")),
                    repo_name=_optional_str(request_payload.get("repo_name")),
                    branch=_optional_str(request_payload.get("branch")),
                    cwd=_optional_str(payload.get("cwd") or request_payload.get("cwd")),
                    status=status,
                    native_session_id=_native_session_id(
                        request_payload.get("native_resume")
                    ),
                    native_resume_label=_native_resume_label(
                        request_payload.get("native_resume")
                    ),
                    source_session_id=(
                        work_continuity.source_session_id
                        if work_continuity is not None
                        else _optional_str(request_payload.get("source_session_id"))
                    ),
                    handoff_mode=(
                        "work_coordinator"
                        if work_continuity is not None
                        else _optional_str(request_payload.get("handoff_mode"))
                    ),
                    permission_mode=_optional_str(
                        payload.get("permission_mode")
                        or request_payload.get("permission_mode")
                    ),
                    model=_optional_str(
                        payload.get("model") or request_payload.get("model")
                    ),
                    thinking_effort=_optional_str(
                        payload.get("thinking_effort")
                        or request_payload.get("thinking_effort")
                    ),
                    client_session_id=_optional_str(
                        payload.get("client_session_id")
                        or request_payload.get("client_session_id")
                    ),
                    parent_session_id=_optional_str(
                        payload.get("parent_session_id")
                        or request_payload.get("parent_session_id")
                    ),
                    on_created=register_work_item,
                )
            else:
                registry.update_session_status(session_id, status)
            if work_continuity is not None:
                from drover.server.harness.continuity import FactoryObserverContinuity

                continuity = FactoryObserverContinuity(self.duckdb_path)
                run_id = continuity.initialize(
                    session_id=session_id,
                    objective=work_continuity.objective,
                    checkpoint="Work coordinator launch recorded",
                    authority_scope=work_continuity.authority_scope,
                    authorized_owner_id=work_continuity.owner_id,
                    delivery_role=work_continuity.delivery_role,
                    repository=work_continuity.repository,
                    serialization_key=work_continuity.serialization_key,
                    expected_effect_artifact=work_continuity.expected_effect_artifact,
                    committed_provenance=work_continuity.committed_provenance,
                    m2_ack_pending=work_continuity.m2_ack_pending,
                )
                continuity.report(
                    run_id,
                    source="drover-work-coordinator",
                    source_event_id="launch:" + session_id,
                    subject=session_id,
                    sequence=0,
                    kind="worker_started",
                    summary="Work coordinator launched the bound worker.",
                )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "failed to sync created harness session %s: %s", session_id, exc
            )
            if work_continuity is not None:
                raise RuntimeError("hub continuity initialization failed") from exc

    def _sync_harness_session_preferences(
        self, session_id: str, payload: Mapping[str, Any]
    ) -> None:
        model = _optional_str(payload.get("model"))
        thinking_effort = _optional_str(payload.get("thinking_effort"))
        if model is None and thinking_effort is None:
            return
        try:
            HarnessRegistry(self.duckdb_path).update_session_preferences(
                session_id,
                model=model,
                thinking_effort=thinking_effort,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "failed to sync harness session preferences %s: %s",
                session_id,
                exc,
            )

    def _sync_terminated_harness_session(
        self,
        session_id: str,
        response_body: str,
    ) -> bool:
        from drover.server.harness.lifecycle import LifecycleStore

        try:
            payload = json.loads(response_body)
        except (json.JSONDecodeError, TypeError):
            return False
        if not isinstance(payload, dict):
            return False
        store = LifecycleStore(self.duckdb_path)
        confirmed = any(
            store.confirm(op[0], payload) for op in store.pending(session_id=session_id)
        )
        if confirmed:
            self.invalidate_harness_cache()
        return confirmed

    def _build_handoff_prompt(self, source: Any, *, target_harness: str) -> str:
        # transcript_text replays harness_events, which is where every
        # session's conversation lives -- structured and PTY alike.
        try:
            registry = HarnessRegistry(self.duckdb_path)
            transcript = registry.transcript_text(source.session_id)
        except Exception:
            transcript = ""
        if len(transcript) > 4000:
            transcript = transcript[-4000:]
        lines = [
            "Continue this Drover Harness session in the current CLI.",
            "",
            f"Source session: {source.session_id}",
            f"Source harness: {source.harness}",
            f"Target harness: {target_harness}",
            f"Host: {source.host_id}",
            f"CWD: {source.cwd or '(not recorded)'}",
            f"Command: {source.command}",
            f"Status at handoff: {source.status}",
            "",
            "Use the context below to continue the work without asking me to restate it.",
        ]
        if transcript:
            lines.extend(["", "Recent transcript:", transcript])
        else:
            lines.extend(
                ["", "Recent transcript: not available in central Drover yet."]
            )
        lines.extend(["", "Start by briefly confirming what you are continuing."])
        return "\n".join(lines).strip() + "\n"

    def _harness_request(
        self,
        host: Any,
        path: str,
        *,
        method: str,
        payload: Mapping[str, Any] | None = None,
        timeout_s: float = 15,
        max_response_bytes: int | None = None,
    ) -> tuple[int, str]:
        """Single routing choke point for every hub->harnessd API call.

        Prefers a live relay connection for ``host``; falls back to a direct
        URL dial when no relay is live *and the host is neither a relay host
        nor a host with a bound credential*;
        reports 502 when neither is available. ``path`` is host-relative (may
        include a query string) and is forwarded verbatim to both the relay
        and the direct-dial path -- callers must not pre-join it to an
        endpoint.
        """
        if self.relay_manager is not None and self.relay_manager.is_live(host.host_id):
            if max_response_bytes is not None:
                return self.relay_manager.request(
                    host.host_id,
                    method,
                    path,
                    dict(payload or {}),
                    timeout_s=max(timeout_s, RELAY_MIN_TIMEOUT_S),
                    max_response_bytes=max_response_bytes,
                )
            return self.relay_manager.request(
                host.host_id,
                method,
                path,
                dict(payload or {}),
                timeout_s=max(timeout_s, RELAY_MIN_TIMEOUT_S),
            )
        if (
            self._host_requires_relay(host)
            or getattr(host, "connection_kind", "direct") == "relay"
        ):
            # A relay host is behind NAT by definition: it has no meaningful
            # inbound URL, and its socket is the only way in. Falling through
            # to a dial would be actively dangerous rather than merely
            # useless, because the default listen address for every host
            # shape in this repo is 127.0.0.1:7081 -- so a stale or
            # mistakenly-set local_url on a relay row resolves against the
            # HUB's own loopback and silently runs the work laptop's commands
            # against the hub's harnessd instead. These are agent sessions
            # with filesystem access; being unreachable is the safe failure.
            return _json_response(
                502,
                {"error": (f"host offline: relay not attached: {host.host_id}")},
            )
        endpoint = _harness_endpoint(host)
        if endpoint:
            return self._proxy_harness_request(
                f"{endpoint}{path}",
                method=method,
                payload=payload,
                timeout_s=timeout_s,
                max_response_bytes=max_response_bytes,
                host_id=getattr(host, "host_id", None),
            )
        return _json_response(
            502, {"error": f"harness host has no reachable endpoint: {host.host_id}"}
        )

    def _host_requires_relay(self, host: Any | str) -> bool:
        """Return whether a bound host may only be reached over its relay."""
        host_id = host if isinstance(host, str) else getattr(host, "host_id", "")
        checker = self.host_has_bound_credential
        return bool(host_id and checker is not None and checker(host_id))

    def _proxy_harness_request(
        self,
        url: str,
        *,
        method: str,
        payload: Mapping[str, Any] | None = None,
        timeout_s: float = 15,
        max_response_bytes: int | None = None,
        host_id: str | None = None,
    ) -> tuple[int, str]:
        body = json.dumps(dict(payload or {}), sort_keys=True)
        parsed = urlparse(url)
        if parsed.scheme != "http" or not parsed.hostname:
            return _json_response(502, {"error": f"unsupported harness URL: {url}"})
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        port = parsed.port or 80
        # A bare URL names a tailnet address, which reads as a machine but is
        # not one the reader can map back to a host (issue #222 -- it sent an
        # investigation after the wrong box). Every failure here says which
        # host it was talking to.
        target_label = f"{host_id} ({url})" if host_id else url
        try:
            conn = http.client.HTTPConnection(parsed.hostname, port, timeout=timeout_s)
            headers = {"Content-Type": "application/json"}
            if self.api_token:
                headers["Authorization"] = f"Bearer {self.api_token}"
            conn.request(
                method,
                path,
                body=body.encode("utf-8") if method != "GET" else None,
                headers=headers,
            )
            response = conn.getresponse()
            return response.status, _read_bounded_http_body(
                response, max_response_bytes=max_response_bytes
            )
        except TimeoutError as exc:
            # Distinct from unreachable, because the host answered and is
            # still working. A create that overran this budget left the daemon
            # writing its reply into a closed socket (BrokenPipeError at
            # daemon.py:2135, after the session existed), and the app told the
            # user to try again -- the one thing that can leave two sessions
            # where they asked for one.
            log.warning(
                "harness request to %s timed out after %ss; the host may still "
                "complete it",
                target_label,
                timeout_s,
            )
            return _json_response(
                504,
                {
                    "error": (
                        f"harness host did not answer within {timeout_s:g}s: {exc}. "
                        "It may still be working, so a session may have been "
                        "created; check the sessions list before retrying."
                    )
                },
            )
        except OSError as exc:
            return _json_response(502, {"error": f"harness host request failed: {exc}"})
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to proxy harness request to %s: %s", target_label, exc)
            return _json_response(502, {"error": str(exc)})
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def warm(self) -> None:
        """Build the first render before anyone asks for it.

        Cold, a refresh copies the whole database and then reads a parquet
        tree DuckDB has never globbed in this instance: 35.6s measured on the
        Mac hub after a restart, against 7-15s warm (#78). Whoever scrapes
        first should not be the one paying that, so the server pays it itself
        -- the same bargain ``_warm_cockpit`` already makes.
        """
        self._refresh_if_needed(refresh_audit=False)

    def _refresh_if_needed(self, *, refresh_audit: bool) -> None:
        now = time.monotonic()
        audit_due = refresh_audit and self._audit_refresh_due(now)
        if self._cached_text is not None:
            if now < self._cached_until and not audit_due:
                return
            if not refresh_audit and now < self._cached_until + self.max_stale_seconds:
                # Expired but still usable. A rebuild is seconds of DuckDB
                # work when an explicit observability request is refreshing
                # the audit; Prometheus only refreshes cheap gauges here.
                self._refresh_in_background(refresh_audit=False)
                return
        with self._lock:
            now = time.monotonic()
            audit_due = refresh_audit and self._audit_refresh_due(now)
            if (
                self._cached_text is not None
                and now < self._cached_until
                and not audit_due
            ):
                return
            self._rebuild(refresh_audit=refresh_audit)

    def _refresh_in_background(self, *, refresh_audit: bool) -> None:
        """Rebuild off the request path, at most one rebuild at a time."""
        with self._refresh_guard:
            if self._refreshing:
                return
            self._refreshing = True

        def run() -> None:
            try:
                with self._lock:
                    self._rebuild(refresh_audit=refresh_audit)
            except Exception as exc:  # noqa: BLE001 - a scrape must not die here
                # The cache keeps its old timestamp, so the next scrape tries
                # again, and once the staleness window closes the failure
                # surfaces to the caller instead of being served as data.
                log.warning("background metrics refresh failed: %s", exc)
            finally:
                with self._refresh_guard:
                    self._refreshing = False

        threading.Thread(target=run, name="drover-metrics-refresh", daemon=True).start()

    def _rebuild(self, *, refresh_audit: bool) -> None:
        """Render every cached payload. Callers must hold ``self._lock``."""
        snapshot, observatory = self._audit_payload(refresh=refresh_audit)
        lines = [format_prometheus(snapshot).rstrip()]
        _append_details_metrics(lines, snapshot)
        _append_operational_health_metrics(lines, self.duckdb_path, snapshot)
        _append_continuity_metrics(lines, self.duckdb_path)
        _append_summarizer_metrics(lines, self.summarizer_report)
        _append_redis_metrics(lines, self.job_streams)
        _append_adoption_metrics(lines, snapshot)
        _append_harness_metrics(lines)
        _append_advisory_metrics(lines)
        _append_usage_rollup_metrics(lines)
        _append_analytics_gate_metrics(lines)
        worker = getattr(self, "work_item_event_worker", None)
        if worker is not None:
            try:
                health = worker.health()
                lines.extend(
                    [
                        "# HELP drover_work_item_delivery_pending Pending durable work-item event deliveries.",
                        "# TYPE drover_work_item_delivery_pending gauge",
                        f"drover_work_item_delivery_pending {health.get('pending', 0)}",
                        "# HELP drover_work_item_delivery_dead_lettered Dead-lettered work-item event deliveries.",
                        "# TYPE drover_work_item_delivery_dead_lettered gauge",
                        f"drover_work_item_delivery_dead_lettered {health.get('dead_lettered_total', 0)}",
                        "# HELP drover_work_item_delivery_sent Successful work-item event deliveries since process start.",
                        "# TYPE drover_work_item_delivery_sent counter",
                        f"drover_work_item_delivery_sent {health.get('sent', 0)}",
                        "# HELP drover_work_item_delivery_failed Failed work-item event delivery attempts since process start.",
                        "# TYPE drover_work_item_delivery_failed counter",
                        f"drover_work_item_delivery_failed {health.get('failed', 0)}",
                        "# HELP drover_work_item_delivery_lag_seconds Age of the oldest pending work-item event delivery.",
                        "# TYPE drover_work_item_delivery_lag_seconds gauge",
                        f"drover_work_item_delivery_lag_seconds {health.get('oldest_lag_seconds', 0)}",
                    ]
                )
            except Exception:  # noqa: BLE001 - metrics must remain available
                pass
        github_worker = getattr(self, "github_webhook_worker", None)
        if github_worker is not None:
            try:
                health = github_worker.health()
                for key in (
                    "received",
                    "rejected_bad_signature",
                    "deduped",
                    "linked",
                    "unlinked",
                    "processing_errors",
                ):
                    lines.extend(
                        [
                            f"# TYPE drover_github_webhook_{key} counter",
                            f"drover_github_webhook_{key} {health.get(key, 0)}",
                        ]
                    )
            except Exception:  # noqa: BLE001 - metrics must remain available
                pass
        rule_worker = getattr(self, "work_item_rule_worker", None)
        if rule_worker is not None:
            for key in ("evaluations", "actions", "skips", "wakes"):
                lines.extend(
                    [
                        f"# TYPE drover_work_item_rules_{key} counter",
                        f"drover_work_item_rules_{key} {rule_worker.health.get(key, 0)}",
                    ]
                )
        execution_worker = getattr(self, "work_queue_execution_worker", None)
        if execution_worker is not None:
            health = execution_worker.coordinator.health
            for key in (
                "launches",
                "cap_denials",
                "budget_denials",
                "execution_disabled_denials",
                "kill_switch_denials",
            ):
                lines.extend(
                    [
                        f"# TYPE drover_work_queue_{key} counter",
                        f"drover_work_queue_{key} {health.get(key, 0)}",
                    ]
                )
            lines.extend(
                [
                    "# TYPE drover_work_queue_kill_switch gauge",
                    f"drover_work_queue_kill_switch {int(execution_worker.service.execution_kill_switch)}",
                ]
            )
        self._append_audit_cache_metrics(lines)
        redis_streams = _redis_stream_snapshots(self.job_streams)
        self._cached_text = "\n".join(lines) + "\n"
        self._cached_json = (
            json.dumps(
                {
                    "quality": snapshot,
                    "observatory": observatory,
                    "redis_streams": redis_streams,
                    "summarizer": dict(self.summarizer_report),
                    "redis_queues": sorted(self.job_streams),
                },
                sort_keys=True,
                default=str,
            )
            + "\n"
        )
        # Timed from when the render landed, not from when it started: the
        # rebuild itself takes seconds, and charging those to the TTL would
        # expire a render that is only just finished.
        self._cached_until = time.monotonic() + self.ttl_seconds

    def _audit_refresh_due(self, now: float) -> bool:
        return self._audit_quality is None or now >= self._audit_cached_until

    def _audit_payload(self, *, refresh: bool) -> tuple[dict, dict]:
        now = time.monotonic()
        if refresh and self._audit_refresh_due(now) and now >= self._audit_retry_after:
            try:
                quality, observatory = self._build_audit_payload()
            except Exception as exc:  # noqa: BLE001
                self._audit_last_error = f"{type(exc).__name__}: {exc}"
                self._audit_retry_after = now + self.audit_failure_backoff_seconds
                log.warning(
                    "metrics audit refresh failed; backing off for %.0fs: %s",
                    self.audit_failure_backoff_seconds,
                    exc,
                )
            else:
                landed = time.monotonic()
                self._audit_quality = quality
                self._audit_observatory = observatory
                self._audit_cached_until = landed + self.audit_ttl_seconds
                self._audit_last_success = landed
                self._audit_retry_after = 0.0
                self._audit_last_error = None
        if self._audit_quality is None:
            return self._unavailable_quality_snapshot(), self._unavailable_observatory()
        return self._audit_quality, self._audit_observatory or {}

    def _memory_kwargs(self) -> dict[str, Any]:
        """Point audits of a snapshot copy at the live memory store (#480).

        Derived memory lives in the PostgreSQL control store registered for
        the live path; a private DuckDB copy has no registration of its own.
        """
        return {
            "memory_store_path": Path(self.duckdb_path),
            "embedding_model": (self.embeddings_state or {}).get("model"),
        }

    def _lake_health_kwargs(self) -> dict[str, Any]:
        if self.lake_health is None:
            return {}
        try:
            return {"lake_health": self.lake_health()}
        except Exception:  # noqa: BLE001 - audits remain observational
            return {
                "lake_health": {
                    "state": "unavailable",
                    "detail": "lake_health_unavailable",
                }
            }

    def _build_audit_payload(self) -> tuple[dict, dict]:
        """Build quality + observatory from one private store snapshot."""
        source = Path(self.duckdb_path)
        if not source.exists():
            quality = quality_snapshot(
                duckdb_path=source,
                incoming_dir=self.incoming_dir,
                deep=False,
                spans_enabled=self.spans_enabled,
                **self._memory_kwargs(),
                **self._lake_health_kwargs(),
            )
            return quality, {}

        with tempfile.TemporaryDirectory(
            prefix="drover-metrics-audit-", dir=snapshot_scratch_root(source)
        ) as tmp:
            snapshot = Path(tmp) / source.name
            copy_analytical_snapshot(source, snapshot)
            quality = quality_snapshot(
                duckdb_path=snapshot,
                incoming_dir=self.incoming_dir,
                deep=False,
                **self._memory_kwargs(),
                **self._lake_health_kwargs(),
                role="snapshot",
                spans_enabled=self.spans_enabled,
            )
            observatory = pipeline_observatory_snapshot(
                duckdb_path=snapshot,
                runtime_audit=quality.get("runtime_audit", {}),
                max_artifacts=10,
                max_projects=10,
                role="snapshot",
                memory_store_path=source,
            )
            return quality, observatory

    def _append_audit_cache_metrics(self, lines: list[str]) -> None:
        now = time.monotonic()
        lines.extend(
            [
                "# HELP drover_metrics_audit_cache_stale Whether the cached data-quality audit is past its refresh TTL.",
                "# TYPE drover_metrics_audit_cache_stale gauge",
                _metric(
                    "drover_metrics_audit_cache_stale",
                    self._audit_quality is None or now >= self._audit_cached_until,
                ),
                "# HELP drover_metrics_audit_last_success_timestamp_seconds Last successful heavy audit refresh as a Unix timestamp.",
                "# TYPE drover_metrics_audit_last_success_timestamp_seconds gauge",
                _metric(
                    "drover_metrics_audit_last_success_timestamp_seconds",
                    (
                        int(time.time() - (now - self._audit_last_success))
                        if self._audit_last_success
                        else 0
                    ),
                ),
                "# HELP drover_metrics_audit_refresh_error Whether the last heavy audit refresh failed.",
                "# TYPE drover_metrics_audit_refresh_error gauge",
                _metric(
                    "drover_metrics_audit_refresh_error",
                    self._audit_last_error is not None,
                ),
                "# HELP drover_metrics_audit_retry_after_seconds Seconds until another failed heavy audit may be retried.",
                "# TYPE drover_metrics_audit_retry_after_seconds gauge",
                _metric(
                    "drover_metrics_audit_retry_after_seconds",
                    max(self._audit_retry_after - now, 0.0),
                ),
            ]
        )

    def _unavailable_quality_snapshot(self) -> dict:
        now = datetime.now(timezone.utc).isoformat()
        warning = self._audit_last_error or "data-quality audit has not run yet"
        category = _quality_unavailable_category(warning)
        return {
            "snapshot_version": 1,
            "generated_at": now,
            "duckdb_path": str(self.duckdb_path),
            "incoming_dir": str(self.incoming_dir),
            "hours": 24,
            "diagnostic_depth": "standard",
            "status": "unknown",
            "score": 0.0,
            "categories": {
                "freshness": _quality_unavailable_category(warning, freshness=True),
                "completeness": category,
                "summary_coverage": category,
                "embedding_coverage": _quality_unavailable_category(
                    warning, embedding=True
                ),
                "attribution": _quality_unavailable_category(warning, attribution=True),
                "bundle_quality": _quality_unavailable_category(warning, bundle=True),
                "identity": _quality_unavailable_category(warning, identity=True),
                "derived_context": _quality_unavailable_category(warning, derived=True),
                "agent_adoption": _quality_unavailable_category(warning, adoption=True),
            },
            "warnings": [warning],
            "runtime_audit": {"table_counts": {}},
        }

    def _unavailable_observatory(self) -> dict:
        payload: dict[str, Any] = {"error": "data-quality audit unavailable"}
        if self._audit_last_error:
            payload["detail"] = self._audit_last_error
        return payload

    def _quality_snapshot(self) -> dict:
        source = Path(self.duckdb_path)
        if not source.exists():
            return quality_snapshot(
                duckdb_path=source,
                incoming_dir=self.incoming_dir,
                deep=False,
                spans_enabled=self.spans_enabled,
                **self._memory_kwargs(),
                **self._lake_health_kwargs(),
            )
        # Deliberately a COPY, unlike harness_snapshot's live read.
        #
        # This is isolation, not caching. quality_snapshot is a heavy
        # analytical scan -- 19.4s measured against a 686MB store, and it
        # spills ~175MB to duckdb_temp_storage. Pointed at the live file it
        # shares one DuckDB instance with the harness registry: it saturates
        # the task scheduler and starves every other DB-backed endpoint, so
        # /harness timed out for minutes while /healthz stayed instant.
        # A separate file is a separate instance, which is the entire point.
        #
        # Do NOT "optimize" this into a live read to save the copy. That was
        # tried (927e446, 2026-08-04) and is exactly what caused the outage.
        # The copy costs ~0.9s behind a 60s TTL; the live read cost the fleet.
        #
        # Owning the instance is also what earns role="snapshot": DuckDB's
        # `threads` is instance-wide, so only a reader with its own instance
        # can raise it without touching the live one. Measured 13.7-14.8s at
        # threads=1 vs 6.6-8.1s here (#78).
        with tempfile.TemporaryDirectory(
            prefix="drover-metrics-", dir=snapshot_scratch_root(source)
        ) as tmp:
            snapshot = Path(tmp) / source.name
            copy_analytical_snapshot(source, snapshot)
            return quality_snapshot(
                duckdb_path=snapshot,
                incoming_dir=self.incoming_dir,
                deep=False,
                **self._memory_kwargs(),
                **self._lake_health_kwargs(),
                role="snapshot",
                spans_enabled=self.spans_enabled,
            )

    def _observatory_snapshot(self, quality: dict) -> dict:
        audit = quality.get("runtime_audit", {})
        source = Path(self.duckdb_path)
        if not source.exists():
            return {}
        try:
            # Copy for the same isolation reason as _quality_snapshot above.
            # This one is fast on its own (0.23s measured), but it runs in the
            # same refresh and must not add live-instance contention either.
            with tempfile.TemporaryDirectory(
                prefix="drover-observatory-", dir=snapshot_scratch_root(source)
            ) as tmp:
                snapshot = Path(tmp) / source.name
                copy_analytical_snapshot(source, snapshot)
                return pipeline_observatory_snapshot(
                    duckdb_path=snapshot,
                    runtime_audit=audit,
                    max_artifacts=10,
                    max_projects=10,
                    role="snapshot",
                    memory_store_path=source,
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to render observatory drilldown: %s", exc)
            return {"error": str(exc)}


from drover.server.web.app import (  # noqa: E402,F401 - compat re-export
    start_metrics_server,
)
