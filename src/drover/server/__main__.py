"""drover-server CLI."""

from __future__ import annotations

import faulthandler
import json
import logging
import os
import re
import shlex
import shutil
import signal
import sys
import tempfile
import textwrap
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit

# This opt-in timer must precede third-party and server-wide imports.
from drover.server.startup_diagnostics import arm_startup_diagnostics

_startup_diagnostics = arm_startup_diagnostics()

# isort: split
import click
import duckdb
from mcp.server.fastmcp import FastMCP

import drover
from drover.agent_aliases import canonicalize
from drover.config import (
    ACTIVATION_IN_PLACE,
    AdvisoryContentConfig,
    DroverConfig,
    SetupCheckConfig,
    config_home,
    default_config,
    default_config_path,
    default_token_file,
    load_config,
    resolve_api_token_env,
)
from drover.schema import (
    EXPECTED_TABLES,
    bootstrap,
    bootstrap_control_plane_store,
    prune_legacy_control_plane_tables,
)
from drover.server.advisory import span_facts as advisory_span_facts
from drover.server.advisory.content_targets import content_bundle_from_payload
from drover.server.advisory.jobs import AdvisoryScheduler, enqueue_operational_checks
from drover.server.advisory.model_analyzer import build_configured_analysis_backend
from drover.server.advisory.repository import AdvisoryRepository
from drover.server.advisory.service import InsightsService
from drover.server.advisory.worker import (
    AdvisoryWorker,
    ContentAnalysisScheduler,
    ContentAnalysisWorker,
    load_operational_snapshot,
    operational_analyzers,
    operational_snapshot_source_version,
)
from drover.server.analytics_boundary import (
    AnalyticsBoundaryClient,
    HostDataBridgeClient,
    start_analytics_boundary_server,
)
from drover.server.analytics_maintenance import (
    AnalyticalMaintenanceGate,
    MaintenanceAdmission,
)
from drover.server.archive import (
    assess_metadata_only_source,
    discover_native_history_inventory,
    native_inventory_summary,
    source_eligibility_summary,
    write_private_json,
)
from drover.server.briefs.worker import (
    BriefWorker,
    enqueue_brief,
    enqueue_briefs_for_active_projects,
)
from drover.server.cockpit.analytics import AnalyticsFilters
from drover.server.cockpit.service import CockpitService, ProviderRefreshLoop
from drover.server.compact import compact_table
from drover.server.context_catalog import (
    diff_bundle,
    format_diff,
    format_validation_issues,
    import_bundle,
    load_bundle,
)
from drover.server.control_consent import CentralContentConsent
from drover.server.control_exporter import ControlOutboxExporter
from drover.server.control_migration import (
    control_store_status,
    import_legacy_snapshot,
    initialize_empty_control_store,
    require_control_store_ready,
    verify_legacy_import,
)
from drover.server.control_outbox import LocalVerifiedArchiveResolver, published_batches
from drover.server.control_store import (
    close_all_postgres_control_stores,
    configure_control_store,
)
from drover.server.db import (
    CONTROL_PLANE_TABLES,
    AnalyticalStoreLocked,
    _is_lock_conflict,
    close_analytical_connections,
    close_control_plane_connections,
    control_plane_connection,
    control_plane_path,
    open_duckdb_connection,
    pin_analytical_connection,
    pin_control_plane_connection,
    startup_control_plane_checkpoint,
    sweep_orphaned_snapshot_scratch,
)
from drover.server.decisions import derive_decisions
from drover.server.doctor import audit_lakehouse, format_runtime_audit, runtime_audit
from drover.server.embeddings.client import EmbeddingBackendConfig
from drover.server.embeddings.worker import EmbedWorker
from drover.server.harness.recap_worker import LiveRecapWorker
from drover.server.harness.registry import HarnessRegistry
from drover.server.harness.schema import (
    audit_duplicate_harness_events,
    bootstrap_harness_tables,
    migrate_duplicate_harness_events,
)
from drover.server.harness.usage_rollup import UsageRollupWorker
from drover.server.lake.cli import lake_cmd
from drover.server.lake.cutover_cli import cutover_cmd, gate_cmd
from drover.server.ledger import (
    EMBED_SESSION,
    JobLedger,
    ledger_stats,
    memory_store_available,
)
from drover.server.mcp import tools as mcp_tools
from drover.server.mcp.server import build_mcp_server
from drover.server.memory_requeue import requeue_memory
from drover.server.memory_store import EmbeddingStore, MemoryRepository, vector_status
from drover.server.metrics import (
    MetricsCollector,
    sequence_health_report,
)
from drover.server.native_usage_rollup import NativeUsageRollupWorker
from drover.server.observatory import pipeline_observatory_snapshot
from drover.server.otlp.receiver import OTLPReceiver
from drover.server.planned_stop import (
    PlannedStopStore,
    readyz,
    recover_planned_stop,
    valid_marker,
)
from drover.server.profile_cli import profile as profile_commands
from drover.server.providers.service import ProviderUsageService
from drover.server.quality import format_prometheus, quality_snapshot
from drover.server.rollup import rollup_tasks
from drover.server.runtime import RuntimeLayout
from drover.server.runtime_observability import (
    FootprintWatchdog,
    StartupFootprintSampler,
    activity,
)
from drover.server.session_graph import (
    delegation_graph_payload,
    format_ascii,
    format_dot,
    format_graph_ascii,
    format_graph_dot,
    session_graph_payload,
)
from drover.server.setup_readiness import (
    SetupTarget,
    evaluate_setup,
    unavailable_setup_report,
)
from drover.server.setup_readiness_transport import (
    run_setup_check_http_request,
    suppress_setup_check_transport_logs,
)
from drover.server.summarizer.backends import SummarizerBackendConfig
from drover.server.summarizer.diagnostics import summarize_backend_auth
from drover.server.summarizer.retry import retry_errored_jobs
from drover.server.summarizer.worker import SummarizerWorker
from drover.server.update_planner import UpdatePlanner
from drover.server.watcher import (
    IncomingWatcher,
    ingest_incoming_file_once,
    sweep_processed,
)
from drover.server.web.app import (
    analytics_boundary_dispatcher,
    start_resilient_metrics_server,
)
from drover.server.web.auth import load_auth
from drover.server.web.pairing import PairingCodes
from drover.server.web.qr import pairing_url, qr_lines
from drover.session_audit import audit_session_consistency_db, format_session_audit
from drover.task_id import compute_task_id

log = logging.getLogger("drover.server")


def _bind_legacy_parquet_views(cfg: DroverConfig) -> bool:
    """Bind legacy Parquet views only when the legacy backend serves reads.

    The bounded catalog/control bootstrap has already completed before the
    listener starts.  Binding legacy views afterwards is intentionally a
    separate step because DuckDB resolves the broad parquet globs and the
    span-activity refresh scans every historical span.  A DuckLake-selected
    hub neither serves these views nor exports through the legacy exporter, so
    doing that scan only creates a large parent-process startup peak.
    """
    if cfg.analytics.backend == "ducklake":
        log.info("legacy Parquet view bootstrap skipped (DuckLake selected)")
        return False

    from drover.server.lake.writer_gate import legacy_derived_write

    with legacy_derived_write(cfg.duckdb_path) as allowed:
        if not allowed:
            return False
        bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)
    return True


def _summarizer_backend_available(backend_cfg: SummarizerBackendConfig) -> bool:
    """Return whether starting summarizer-like workers can make progress.

    Checked before the workers start, so a host with no usable backend leaves
    its jobs pending rather than burning each one's retry budget discovering
    the same thing per job.
    """
    return (backend_cfg.allows_anthropic and backend_cfg.has_anthropic_creds) or (
        backend_cfg.allows_harness_backend and backend_cfg.has_harness_backend
    )


def _register_stack_dump() -> None:
    """Dump every thread's Python stack to stderr on SIGUSR1.

    The fleet listing has wedged behind a render that never finished, more
    than once (#331), and each time the only mitigation was a restart that
    destroyed the evidence. py-spy needs root on macOS; this does not.
    `kill -USR1 <pid>` writes the stacks to the server's stderr log.

    The process's own stderr (`sys.__stderr__`), not `sys.stderr`: that is the
    descriptor launchd points at the log, and a replaced stream -- click's
    CliRunner, for one -- has no descriptor for faulthandler to write to.
    Diagnostics must never stop the server, so a failure is logged and ignored.
    """
    stream = sys.__stderr__
    if stream is None:
        log.debug("no stderr to dump stacks to; SIGUSR1 dump not registered")
        return
    try:
        faulthandler.register(signal.SIGUSR1, file=stream, all_threads=True)
    except (OSError, ValueError) as exc:
        log.debug("SIGUSR1 stack dump not registered: %s", exc)


def _warm_cockpit(service: "CockpitService") -> None:
    """Prime the cockpit's DuckDB handles in the background at startup.

    Cold, the first overview spends its time opening the database and reading
    parquet view metadata rather than answering. Doing that here means the cost
    lands before any client asks, not on the client that asks first.
    """

    def run() -> None:
        with activity("cockpit_warmup", kind="background"):
            try:
                service.overview(AnalyticsFilters(days=7))
            except Exception:  # noqa: BLE001 - warming is best effort
                log.debug("cockpit warm-up failed; the first request pays instead")

    threading.Thread(target=run, name="cockpit-warmup", daemon=True).start()


def _warm_metrics(collector: MetricsCollector) -> None:
    """Build the first /metrics render in the background at startup.

    Same bargain as ``_warm_cockpit``, for the other cold path: the first
    scrape after a restart copies the database and globs a parquet tree this
    DuckDB instance has never seen, measured at 35.6s against 7-15s warm
    (#78). Once this lands, scrapes are served from cache and refreshed
    behind the request.
    """

    def run() -> None:
        with activity("metrics_warmup", kind="background"):
            try:
                collector.warm()
            except Exception:  # noqa: BLE001 - warming is best effort
                log.debug("metrics warm-up failed; the first scrape pays instead")

    threading.Thread(target=run, name="metrics-warmup", daemon=True).start()


def _create_content_analysis_worker(
    *,
    cfg: DroverConfig,
    metrics_collector: MetricsCollector,
    backend_config: SummarizerBackendConfig,
    consent_reader: Callable[[], AdvisoryContentConfig],
    host_bridge: HostDataBridgeClient | None = None,
) -> ContentAnalysisWorker:
    """Compose the content worker from production routing and backend policy."""

    def _fetch(host_id: str, target_ids: tuple[str, ...]):
        payload = (
            host_bridge.fetch_content_bundle(host_id, list(target_ids))
            if host_bridge is not None
            else metrics_collector.fetch_advisory_content_bundle(
                host_id, list(target_ids)
            )
        )
        return content_bundle_from_payload(
            payload, host_id=host_id, requested_ids=target_ids
        )

    def _probe(host_id: str, target_ids: tuple[str, ...]) -> str:
        payload = (
            host_bridge.fetch_content_version(host_id, list(target_ids))
            if host_bridge is not None
            else metrics_collector.fetch_advisory_content_version(
                host_id, list(target_ids)
            )
        )
        bundle_hash = payload.get("bundle_hash")
        if not isinstance(bundle_hash, str):
            raise ValueError("content version response has invalid bundle_hash")
        return bundle_hash

    scheduler = ContentAnalysisScheduler(
        duckdb_path=cfg.duckdb_path,
        registry=HarnessRegistry(cfg.duckdb_path),
        consent_reader=consent_reader,
        version_fetcher=_probe,
        interval_seconds=cfg.advisory_full_review_interval_seconds,
    )
    return ContentAnalysisWorker(
        consent_reader=consent_reader,
        bundle_fetcher=_fetch,
        backend_factory=lambda content_cfg: build_configured_analysis_backend(
            config=backend_config,
            backend_policy=content_cfg.backend_policy,
            external_consent=content_cfg.external_consent,
        ),
        duckdb_path=cfg.duckdb_path,
        repository=AdvisoryRepository(cfg.duckdb_path),
        scheduler=scheduler,
    )


_DEFAULT_CONFIG_PATH = default_config_path()

_DEFAULT_CONFIG_TEMPLATE = """\
# Drover runtime config — see docs/architecture.md

[paths]
incoming_dir = "{home}/.drover/incoming"
parquet_dir  = "{home}/.drover/parquet"
duckdb_path  = "{home}/.drover/drover.duckdb"
processed_retention_days = 7

[control_store]
# New central installations use PostgreSQL. Put its DSN in the named
# environment variable before initializing the empty control store. Choose
# `drover-server init --control-store duckdb` only for legacy compatibility.
backend = "{control_store_backend}"
dsn_env = "{control_store_dsn_env}"
pool_min_size = 1
pool_max_size = 4
acquire_timeout_seconds = 2.0
statement_timeout_seconds = 5.0
schema = "drover_control"

[runtime]
# all preserves legacy startup. api owns fleet/control/relay serving; analytics
# owns ingest, maintenance, derived work, export, and the internal boundary.
role = "all"

[analytics_boundary]
# Split roles communicate only on loopback with distinct service-environment
# tokens. These names reference environment variables; never paste secrets here.
worker_url = "http://127.0.0.1:7082"
api_url = "http://127.0.0.1:7080"
api_to_worker_token_env = "DROVER_API_TO_ANALYTICS_TOKEN"
worker_to_api_token_env = "DROVER_ANALYTICS_TO_API_TOKEN"
connect_timeout_seconds = 0.25
request_timeout_seconds = 10.0
max_request_bytes = 262144
max_response_bytes = 4194304
max_concurrent_requests = 8

[memory]
# This server process only; disposable query children retain a 2 GiB ceiling.
rss_budget_bytes = 4294967296
sample_interval_seconds = 1.0
warn_fraction = 0.8

[server]
otlp_grpc_port = 4317  # only bound when [telemetry] spans_enabled = true
mcp_http_port  = 7077
metrics_http_port = 7080  # cockpit HTTP API and Prometheus metrics

[telemetry]
# Optional span integration (OTLP traces from an external proxy). Off by
# default; no core feature depends on it. Historical span data stays on disk.
spans_enabled = false

[auth]
# Central API auth. Token resolution order: DROVER_API_TOKEN env var,
# then api_token below, then auto-generated ~/.drover/api_token (created
# 0600 on first start). Set enabled = false only for local development.
enabled = true
api_token = ""

[agent]
agent_id     = "{default_agent_id}"
principal_id = "unknown"

[provider]
# Provider fetches run every five minutes. Retain provider-reported quota facts,
# but label them stale when no successful fetch has completed within this age.
# This value must be a finite positive integer or float in seconds.
freshness_threshold_seconds = 600

[context_containers]
# Hub-only derived-memory producer. Explicit opt-in; no model calls.
enabled = false

[summarizer]
# backend_policy:
#   harness = summarize with the local claude-code CLI (no API key needed)
#   hybrid  = prefer the Anthropic API, fall back to claude-code when cloud auth fails
#   cloud   = require the Anthropic API; never fall back
#   local   = retired; treated as "harness" with a warning
backend_policy  = "harness"
api_model        = "claude-haiku-4-5-20251001"
harness_model    = "haiku"  # model alias passed to `claude --model`
local_model      = "qwen3.5:35b-a3b"  # embeddings/advisory only; not summaries
local_ollama_url = ""   # e.g. "http://127.0.0.1:11435" — no wake relay
gpu_relay_url    = ""   # e.g. "http://gpu-host.local:9753" — optional WoL relay
gpu_ollama_url   = ""   # e.g. "http://gpu-host.local:11434" — optional Ollama host
wake_timeout_s   = 120  # GPU relay only
batch_size       = 8    # drain N jobs per batch

[embeddings]
# Prefer a remote OpenAI/Voyage-compatible embeddings API when configured;
# then Mac-local Ollama; then GPU/Ollama only as a final fallback.
# Anthropic/Claude does not expose a native embeddings endpoint.
api_base_url    = ""   # e.g. "https://api.openai.com/v1" or a proxy endpoint
api_key         = ""   # or set DROVER_EMBEDDINGS_API_KEY in the service env
api_model       = "text-embedding-3-small"
mac_ollama_url  = ""   # e.g. "http://127.0.0.1:11435" for Mac-local Ollama
local_model     = "nomic-embed-text"

[advisory]
# Local deterministic checks only. Advisory actions never mutate configuration.
full_review_interval_seconds = 86400
poll_interval_seconds = 5

[advisory_content]
# Content-sensitive checks are separately opt-in and local by default. Cloud
# analysis also requires external_consent = true. Targets and roots are empty
# until the operator explicitly allowlists them.
enabled = false
backend_policy = "local"
external_consent = false
targets = []
allowed_roots = []
max_file_bytes = 131072
max_bundle_bytes = 524288
excerpt_max_chars = 320

[redis_jobs]
# Optional production coordination for derived workers. Off by default; when
# enabled, workers consume Redis Streams and keep DuckDB as the durable serving
# store / compatibility queue.
enabled = false
url = "redis://127.0.0.1:6379/0"
stream_prefix = "drover:jobs"
group = "workers"
max_deliveries = 5
visibility_timeout_ms = 60000
maxlen = 100000
high_water = 1000
"""


def _load_private_control_dsn(config_path: Path, cfg: DroverConfig) -> None:
    """Load only the configured control DSN from the service environment file.

    The hub's service manager sources this private file. An SSH-launched CLI
    does not inherit it, and pairing is a control-plane operation, so use the
    same DSN without evaluating arbitrary shell from a user-owned file.
    """
    if cfg.control_store.backend != "postgres":
        return
    name = cfg.control_store.dsn_env
    if os.environ.get(name):
        return
    environment_file = config_path.parent / "server.env"
    try:
        lines = environment_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        key, separator, value = line.partition("=")
        if separator != "=" or key != name:
            continue
        try:
            values = shlex.split(value, posix=True)
        except ValueError:
            break
        if len(values) == 1 and values[0]:
            os.environ[name] = values[0]
            return
        break
    raise click.ClickException(
        f"PostgreSQL control store DSN is missing from {name}; set {name} or "
        f"restore {environment_file}"
    )


def _resolve_config(
    path: Optional[str],
    *,
    allow_missing_default: bool = False,
    validate_analytics: bool = True,
) -> DroverConfig:
    p = Path(path) if path else _DEFAULT_CONFIG_PATH
    if not p.exists():
        if path is None and allow_missing_default:
            cfg = default_config()
            configure_control_store(cfg.duckdb_path, cfg.control_store)
            from drover.server.lake.serving import configure_analytics

            configure_analytics(cfg.duckdb_path, cfg.analytics)
            return cfg
        raise click.ClickException(
            f"config does not exist: {p}; run drover-server init first"
        )
    cfg = load_config(p)
    # The central API process explicitly registers its configured path. This
    # is deliberately absent from harnessd, which keeps its host-local DuckDB
    # store even when a hub has PostgreSQL credentials in its environment.
    _load_private_control_dsn(p, cfg)
    configure_control_store(cfg.duckdb_path, cfg.control_store)
    if validate_analytics:
        from drover.server.lake.serving import (
            configure_analytics,
            validate_startup_config,
        )

        validate_startup_config(cfg.analytics)
        configure_analytics(cfg.duckdb_path, cfg.analytics)
    return cfg


SPANS_DISABLED_MESSAGE = (
    "span integration is disabled; set [telemetry] spans_enabled = true "
    "to use span commands (historical span data is kept on disk)"
)


def _require_spans(cfg: DroverConfig) -> None:
    """Span-only commands are optional integration surface (#473)."""
    if not cfg.spans_enabled:
        raise click.ClickException(SPANS_DISABLED_MESSAGE)


def _advertised_host_port(cfg: DroverConfig) -> str:
    """Where clients should dial this hub.

    ``[server] advertised_url`` is written by the installer once it has
    detected a private address. Until then this falls back to loopback, which
    is correct for a simulator on the same machine and useless for a phone,
    so callers warn when they see it.
    """
    configured = cfg.server_advertised_url.strip()
    if configured:
        for scheme in ("http://", "https://"):
            if configured.startswith(scheme):
                configured = configured[len(scheme) :]
        return configured.rstrip("/")
    return f"127.0.0.1:{cfg.metrics_http_port}"


def _is_pairable_private_ip(value: str) -> bool:
    """Whether an address is safe and useful to put into a pairing QR."""
    import ipaddress

    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return (
        address.version == 4 and address in ipaddress.ip_network("100.64.0.0/10")
    ) or (address.is_private and not address.is_loopback)


def _private_pairing_ip(cfg: DroverConfig) -> str | None:
    """Find the best dialable private IP without resolving a MagicDNS name.

    A plain-HTTP fully-qualified host is not valid under the Store ATS policy.
    Prefer a Tailscale IP because it keeps working off LAN, then an explicit
    private bind, then the LAN source address selected by the routing table.
    All probes are local and failure simply leaves the configured URL alone.
    """
    import socket
    import subprocess

    tailscale = shutil.which("tailscale")
    if tailscale:
        try:
            result = subprocess.run(
                [tailscale, "ip", "-4"],
                capture_output=True,
                check=False,
                text=True,
                timeout=1,
            )
            for line in result.stdout.splitlines():
                candidate = line.strip()
                if _is_pairable_private_ip(candidate) and candidate.startswith("100."):
                    return candidate
        except (OSError, subprocess.SubprocessError):
            pass

    configured_bind = (cfg.server_metrics_host or "").strip()
    if _is_pairable_private_ip(configured_bind):
        return configured_bind

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            # UDP connect selects the outbound LAN interface but sends no
            # packet, so this does not turn `pair` into a network operation.
            probe.connect(("192.0.2.1", 9))
            candidate = probe.getsockname()[0]
            return candidate if _is_pairable_private_ip(candidate) else None
    except OSError:
        return None


def _tailscale_serve_https_endpoint(tailscale: str | None = None) -> str | None:
    """Return the tailnet-only HTTPS authority published by Tailscale Serve.

    ``tailscale serve status`` is local-only and safe to probe while printing a
    pairing code. Its human-readable output has kept the public HTTPS URL
    stable across versions, so extract only a ``*.ts.net`` URL and leave all
    other output deliberately uninterpreted.
    """
    import subprocess

    tailscale = tailscale or shutil.which("tailscale")
    if not tailscale:
        return None
    try:
        result = subprocess.run(
            [tailscale, "serve", "status"],
            capture_output=True,
            check=False,
            text=True,
            timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    match = re.search(
        r"https://([a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net)(?::(\d{1,5}))?",
        result.stdout,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    host, port = match.groups()
    return f"{host}:{port}" if port and port != "443" else host


def _tailscale_serve_has_existing_config(tailscale: str) -> bool | None:
    """Return whether Serve already has any routing configuration.

    The helper owns no pre-existing Serve routes.  Refusing a non-empty
    configuration is safer than replacing a user's unrelated routes (including
    a route already bound to HTTPS 443).  ``None`` means the state could not be
    inspected and must likewise block a mutation.
    """
    import subprocess

    try:
        result = subprocess.run(
            [tailscale, "serve", "status", "--json"],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return None
        status = json.loads(result.stdout)
    except (json.JSONDecodeError, OSError, subprocess.SubprocessError):
        return None
    if not isinstance(status, dict):
        return None
    return bool(status.get("Web") or status.get("TCP") or status.get("AllowFunnel"))


def _hub_serve_upstream(cfg: DroverConfig) -> str:
    """Return the local HTTP listener that Tailscale Serve should proxy.

    The normal hub listener is loopback or wildcard-bound, for which loopback
    is both the narrowest and most reliable upstream. A hub deliberately bound
    to one private address remains supported without changing its listener.
    ``tailscale serve`` itself provides the HTTPS termination; this helper
    must never make the hub responsible for TLS.
    """
    host = (cfg.server_metrics_host or "").strip()
    if host in {"", "0.0.0.0", "::", "127.0.0.1", "::1", "localhost"}:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{cfg.metrics_http_port}"


def _advertised_pairing_endpoint(cfg: DroverConfig) -> tuple[str, bool]:
    """Return the QR authority and whether it is HTTPS.

    Preserve a configured HTTPS URL. Otherwise, prefer a tailnet-only URL
    published by Tailscale Serve, because Store ATS rejects plain HTTP to
    Tailscale CGNAT addresses. If Serve is not configured, retain the legacy
    private-IP fallback for a plain HTTP FQDN.
    """
    configured = cfg.server_advertised_url.strip()
    tls = configured.lower().startswith("https://")
    host_port = _advertised_host_port(cfg)
    parsed = urlsplit(f"//{host_port}")
    host = parsed.hostname
    if host:
        try:
            import ipaddress

            ipaddress.ip_address(host)
            is_ip_literal = True
        except ValueError:
            is_ip_literal = False
    else:
        is_ip_literal = False
    is_fqdn = bool(
        host and "." in host and not host.endswith(".local") and not is_ip_literal
    )
    if tls:
        return host_port, tls

    served_https = _tailscale_serve_https_endpoint()
    if served_https:
        return served_https, True

    if not is_fqdn:
        return host_port, False

    replacement = _private_pairing_ip(cfg)
    if not replacement:
        return host_port, False
    # `urlsplit` already validates the configured port. Preserve its absence
    # too: an operator who intentionally uses port 80 should not get 7080.
    return (
        f"{replacement}:{parsed.port}" if parsed.port is not None else replacement,
        False,
    )


def _local_api_token(cfg: DroverConfig) -> str:
    token = resolve_api_token_env() or cfg.auth_api_token.strip()
    if token:
        return token
    try:
        return default_token_file().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise click.ClickException(
            f"no API token available: set DROVER_API_TOKEN or start "
            f"drover-server once to create {default_token_file()} ({exc})"
        ) from exc


def _local_api_host(cfg: DroverConfig) -> str:
    """The address this machine's own hub is listening on.

    Not always loopback. install.sh writes the address it detected for the
    phone into `[server].metrics_host`, and the server binds exactly that, so
    on a machine with a LAN address loopback is refused. Assuming 127.0.0.1
    here made every CLI call report "could not reach drover-server -- is it
    running?" about a server that was running and serving, and it is what
    failed the published release's own install verification for v0.2.0 and
    v0.3.0.

    A wildcard bind does answer on loopback, and loopback is the better
    choice there: it does not leave the machine and does not depend on which
    interface happens to be up.
    """

    host = (cfg.server_metrics_host or "").strip()
    if not host or host in {"0.0.0.0", "::", "*"}:
        return "127.0.0.1"
    return host


def _local_api_request(
    cfg: DroverConfig,
    method: str,
    path: str,
    payload: Optional[dict] = None,
    *,
    allow_unready: bool = False,
) -> dict:
    """Call the locally running hub.

    Pairing codes live in the hub's memory, and this CLI is a different
    process, so minting has to go over HTTP rather than in-process.
    """
    import urllib.error
    import urllib.request

    url = f"http://{_local_api_host(cfg)}:{cfg.metrics_http_port}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", f"Bearer {_local_api_token(cfg)}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        if allow_unready and exc.code == 503:
            return json.loads(exc.read().decode("utf-8"))
        raise click.ClickException(
            f"drover-server refused {method} {path}: HTTP {exc.code}"
        ) from exc
    except urllib.error.URLError as exc:
        raise click.ClickException(
            f"could not reach drover-server on "
            f"{_local_api_host(cfg)}:{cfg.metrics_http_port} "
            f"-- is it running? ({exc.reason})"
        ) from exc


#: How often the day-summary backfill looks for partitions to summarise.
#: Long, because it exists to catch a day re-ingested since it was summarised and
#: the watcher does that about hourly. A sweep that finds nothing is one indexed
#: query.
_DAY_SUMMARY_REFRESH_SECONDS = 900.0
_DAY_SUMMARY_RETRY_SECONDS = 30.0


def _backfill_day_summaries(
    duckdb_path: Path,
    analytics_gate: AnalyticalMaintenanceGate,
    stop: threading.Event,
) -> None:
    """Retry deferred summaries promptly; refresh completed passes every 15m."""
    from drover.schema import backfill_agent_event_day_summary
    from drover.server.lake.writer_gate import legacy_derived_write

    admission = MaintenanceAdmission(analytics_gate)
    while not stop.is_set():
        delay = _DAY_SUMMARY_REFRESH_SECONDS
        try:
            with activity("day_summary_backfill", kind="background"):
                with admission.admit() as admitted:
                    if admitted:
                        with legacy_derived_write(duckdb_path) as allowed:
                            if not allowed:
                                return
                            summarised = backfill_agent_event_day_summary(duckdb_path)
                        if summarised:
                            log.info("summarised %d event partition(s)", summarised)
                    else:
                        # A busy cockpit must not postpone the projection that
                        # makes its next build cheap by another full 15 minutes.
                        delay = _DAY_SUMMARY_RETRY_SECONDS
        except Exception:  # noqa: BLE001 - a cold cache only costs speed
            log.exception("event day summary backfill failed; reads will scan")
        stop.wait(delay)


_SETUP_CHECK_MAX_RESPONSE_BYTES = 1_048_576


def _setup_check_liveness(url: str, *, budgets: SetupCheckConfig) -> bool:
    """Probe one configured listener without authenticating or decoding its body."""
    try:
        status, _ = _setup_check_http_request(
            url, "GET", None, {}, budgets=budgets, max_response_bytes=None
        )
        return 200 <= status < 300
    except TimeoutError:
        raise
    except (OSError, RuntimeError, ValueError):
        return False


def _setup_check_request_json(
    cfg: DroverConfig,
    method: str,
    path: str,
    payload: Optional[dict],
    *,
    budgets: SetupCheckConfig,
) -> dict:
    """Make one bounded authenticated control-plane read for ``setup-check``."""
    url = f"http://{_local_api_host(cfg)}:{cfg.metrics_http_port}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {_local_api_token(cfg)}",
    }
    status, raw = _setup_check_http_request(
        url,
        method,
        data,
        headers,
        budgets=budgets,
        max_response_bytes=_SETUP_CHECK_MAX_RESPONSE_BYTES,
    )
    if not 200 <= status < 300:
        raise ValueError("setup-check request returned a non-success status")
    if len(raw) > _SETUP_CHECK_MAX_RESPONSE_BYTES:
        raise ValueError("setup-check response exceeds the configured bound")
    parsed = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    if not isinstance(parsed, dict):
        raise ValueError("setup-check response must be a JSON object")
    return parsed


def _setup_check_http_request(
    url: str,
    method: str,
    data: bytes | None,
    headers: dict[str, str],
    *,
    budgets: SetupCheckConfig,
    max_response_bytes: int | None,
) -> tuple[int, bytes]:
    """Perform one no-redirect request with independent startup and request budgets."""
    return run_setup_check_http_request(
        url,
        method,
        data,
        headers,
        timeout=budgets.request_timeout_seconds,
        spawn_timeout=budgets.spawn_timeout_seconds,
        max_response_bytes=max_response_bytes,
    )


def _bootstrap_if_missing(cfg: DroverConfig) -> None:
    """Create the local store for first-run commands without taking live locks."""
    if not cfg.duckdb_path.exists():
        bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)


def _configure_push(cfg: DroverConfig, auth, content_consent_reader=None) -> None:
    """Register the APNs sender, if one is configured and auth is on.

    Push targets device credentials, which only exist when auth is enabled --
    with auth off there is nothing paired to push to.
    """
    if not getattr(auth, "enabled", False) or auth.credentials is None:
        return
    try:
        from drover.server.push import configure as configure_push

        configure_push(cfg, auth.credentials, content_consent_reader)
    except Exception:  # noqa: BLE001
        log.exception("APNs push failed to configure; continuing without it")


def _summarizer_backend_config(cfg: DroverConfig) -> SummarizerBackendConfig:
    return SummarizerBackendConfig.from_runtime(
        api_model=cfg.summarizer_api_model,
        backend_policy=cfg.summarizer_backend_policy,
        harness_model=cfg.summarizer_harness_model,
        local_model=cfg.summarizer_local_model,
        local_ollama_url=cfg.summarizer_local_ollama_url or None,
        gpu_relay_url=cfg.summarizer_gpu_relay_url or None,
        gpu_ollama_url=cfg.summarizer_gpu_ollama_url or None,
        wake_timeout_s=cfg.summarizer_wake_timeout_s,
        local_ollama_launchd_label=cfg.summarizer_local_ollama_launchd_label or None,
        local_ollama_launchd_plist=cfg.summarizer_local_ollama_launchd_plist or None,
    )


def _build_runtime_mcp_server(
    *,
    cfg: DroverConfig,
    host: str,
    backend_config: SummarizerBackendConfig,
    provider_usage: ProviderUsageService | None = None,
    provider_fetch: Any | None = None,
) -> FastMCP:
    """Inject resolved runtime dependencies into the FastMCP server."""
    return build_mcp_server(
        duckdb_path=cfg.duckdb_path,
        host=host,
        port=cfg.mcp_http_port,
        backend_config=backend_config,
        spans_enabled=cfg.spans_enabled,
        embedding_model=_configured_embedding_model(cfg),
        auth=load_auth(cfg),
        provider_usage=provider_usage,
        provider_fetch=provider_fetch,
        work_control_url=cfg.analytics_boundary.api_url,
    )


def _embedding_backend_config(
    cfg: DroverConfig, backend_cfg: SummarizerBackendConfig
) -> EmbeddingBackendConfig:
    return EmbeddingBackendConfig.from_runtime(
        api_base_url=cfg.embeddings_api_base_url or None,
        api_key=cfg.embeddings_api_key or None,
        api_model=cfg.embeddings_api_model or None,
        mac_ollama_url=cfg.embeddings_mac_ollama_url or None,
        gpu_rig=backend_cfg.gpu_rig,
        local_model=cfg.embeddings_local_model or None,
    )


def _configured_embedding_model(cfg: DroverConfig) -> str:
    """The embedding space session vectors are written and searched in.

    The API embedder wins when it is configured, exactly as
    ``EmbeddingBackendConfig.select_embedder`` chooses; otherwise the local
    Ollama model. ``EmbeddingStore`` rejects a vector from any other model, so
    switching models is an explicit re-embed rather than a mixed index.
    """
    embeddings_cfg = EmbeddingBackendConfig.from_runtime(
        api_base_url=cfg.embeddings_api_base_url or None,
        api_key=cfg.embeddings_api_key or None,
        api_model=cfg.embeddings_api_model or None,
        mac_ollama_url=cfg.embeddings_mac_ollama_url or None,
        local_model=cfg.embeddings_local_model or None,
    )
    if embeddings_cfg.has_api_embedder:
        return embeddings_cfg.api_model
    return embeddings_cfg.local_model


def _embeddings_state(cfg: DroverConfig, *, enabled: bool) -> dict[str, Any]:
    """What /readyz says about embeddings on this hub (#471)."""
    embeddings_cfg = EmbeddingBackendConfig.from_runtime(
        api_base_url=cfg.embeddings_api_base_url or None,
        api_key=cfg.embeddings_api_key or None,
        api_model=cfg.embeddings_api_model or None,
        mac_ollama_url=cfg.embeddings_mac_ollama_url or None,
        local_model=cfg.embeddings_local_model or None,
    )
    if embeddings_cfg.has_api_embedder:
        backend = "api"
    elif embeddings_cfg.mac_ollama_url:
        backend = "mac_ollama"
    elif cfg.summarizer_gpu_ollama_url or cfg.summarizer_gpu_relay_url:
        backend = "gpu_rig"
    else:
        backend = None
    if not enabled:
        detail = "embeddings disabled on this hub (--no-embeddings)"
    elif backend is None:
        detail = "no embedding backend configured; embed jobs wait in the ledger"
    else:
        detail = f"embedding with {backend}"
    return {
        "enabled": enabled,
        "configured": backend is not None,
        "backend": backend,
        "model": _configured_embedding_model(cfg),
        "detail": detail,
    }


def _default_mcp_url(cfg: DroverConfig) -> str:
    return f"http://127.0.0.1:{cfg.mcp_http_port}/mcp"


def _parse_json_arg_pairs(pairs: tuple[str, ...]) -> dict[str, Any]:
    args: dict[str, Any] = {}
    for pair in pairs:
        key, sep, raw_value = pair.partition("=")
        if not sep or not key:
            raise click.ClickException(f"--arg must be key=value, got: {pair}")
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError:
            value = raw_value
        args[key] = value
    return args


@contextmanager
def _diagnostic_db_path(path: Path):
    """Yield a short-lived DB snapshot for CLI diagnostics.

    DuckDB allows either one writer or multiple readers across processes. Even
    read-only live diagnostics can briefly block Drover workers that need a
    write connection. The diagnostic commands below only need a point-in-time
    view, so they query a copied catalog and leave the live DB lock-free.
    """
    path = Path(path)
    if not path.exists():
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="drover-diagnostic-") as tmp:
        snapshot = Path(tmp) / path.name
        shutil.copy2(path, snapshot)
        yield snapshot


class _ServerCLI(click.Group):
    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except duckdb.IOException as exc:
            if isinstance(exc, AnalyticalStoreLocked):
                raise click.ClickException(str(exc)) from exc
            if _is_lock_conflict(exc):
                raise click.ClickException(
                    "DuckDB is locked by another process (possibly the running hub). "
                    "The command cannot open this file, even read-only. "
                    f"Lock conflict: {exc}"
                ) from exc
            raise
        finally:
            # Click context teardown also runs on failures and Ctrl-C, before
            # Python finalization makes psycopg_pool worker joins unsafe.
            close_all_postgres_control_stores()


@click.group(cls=_ServerCLI)
# Load-bearing beyond convenience. `drover-server --version` is the smoke test
# install.sh runs before it will activate a freshly installed version, so
# without this flag every install downloads, verifies, installs, and then
# refuses itself. Verified against a real v0.1.1 artifact, which failed
# exactly that way.
@click.version_option(version=drover.__version__, prog_name="drover-server")
@click.option("--config", "config_path", default=None, help="Path to config TOML")
@click.option("-v", "--verbose", is_flag=True, help="Enable DEBUG logging")
@click.pass_context
def main(ctx: click.Context, config_path: Optional[str], verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path
    if _startup_diagnostics is not None:
        ctx.call_on_close(_startup_diagnostics.close)


main.add_command(profile_commands)


@main.group(name="hub")
def hub_cmd() -> None:
    """Operate the local hub's explicit network integrations."""


@hub_cmd.command(name="serve")
@click.option(
    "--tailscale",
    is_flag=True,
    help="Publish the hub through private Tailscale Serve HTTPS.",
)
@click.pass_context
def hub_serve_cmd(ctx: click.Context, tailscale: bool) -> None:
    """Configure private Tailscale Serve HTTPS for the existing hub listener."""
    if not tailscale:
        raise click.UsageError("pass --tailscale to configure private Tailscale Serve")

    binary = shutil.which("tailscale")
    if not binary:
        raise click.ClickException(
            "Tailscale CLI is not available; install Tailscale, sign in, then retry"
        )

    cfg = _resolve_config(ctx.obj["config_path"])
    upstream = _hub_serve_upstream(cfg)

    existing_config = _tailscale_serve_has_existing_config(binary)
    if existing_config is None:
        raise click.ClickException(
            "could not inspect existing Tailscale Serve configuration; refusing "
            "to overwrite a possibly unrelated route"
        )
    if existing_config:
        raise click.ClickException(
            "Tailscale Serve already has configuration; refusing to overwrite "
            "unrelated routes. Inspect it with `tailscale serve status` and "
            "configure this listener manually."
        )

    import subprocess

    try:
        result = subprocess.run(
            [binary, "serve", "--bg", "--https=443", upstream],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise click.ClickException(f"could not run Tailscale Serve: {exc}") from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "unknown Tailscale error").strip()
        raise click.ClickException(f"Tailscale Serve failed: {detail}")

    endpoint = _tailscale_serve_https_endpoint(binary)
    if not endpoint:
        raise click.ClickException(
            "Tailscale Serve was configured, but its HTTPS MagicDNS URL could not "
            "be read; run `tailscale serve status` locally to inspect it"
        )

    click.echo(f"Private Tailscale Serve URL: https://{endpoint}")
    click.echo(f"Upstream: {upstream}")
    click.echo("Tailnet-only: Tailscale Funnel was not enabled.")
    click.echo(
        "Set [server] advertised_url to this HTTPS URL, then run "
        "`drover pair` (or `drover-server pair`) to make a fresh QR code."
    )


def _planned_stop_state_dir(ctx: click.Context, state_dir: Path | None) -> Path:
    """Use the config's directory as its state directory, unless explicit."""
    if state_dir is not None:
        return state_dir
    config_path = ctx.obj.get("config_path")
    return (Path(config_path) if config_path else _DEFAULT_CONFIG_PATH).parent


def _planned_stop_ready_url(ctx: click.Context) -> str:
    """Load only enough config to reach readiness, even after a startup failure."""
    config_path = (
        Path(ctx.obj["config_path"])
        if ctx.obj.get("config_path")
        else _DEFAULT_CONFIG_PATH
    )
    try:
        cfg = load_config(config_path)
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"cannot read recovery config: {exc}") from None
    host = cfg.server_metrics_host
    if host in {"", "0.0.0.0", "::"}:
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{cfg.metrics_http_port}/readyz"


@main.group(name="planned-stop")
def planned_stop_cmd() -> None:
    """Record and close bounded, operator-authorized hub stops."""


@planned_stop_cmd.command(name="begin")
@click.option("--step", required=True, help="The rollout or maintenance step.")
@click.option("--actor", required=True, help="Who or what is performing the step.")
@click.option(
    "--expires-in",
    type=click.IntRange(1, 2 * 60 * 60),
    default=2 * 60 * 60,
    show_default=True,
    help="Maximum seconds this stop may authorize recovery.",
)
@click.option("--state-dir", type=click.Path(path_type=Path), default=None)
@click.pass_context
def planned_stop_begin_cmd(
    ctx: click.Context, step: str, actor: str, expires_in: int, state_dir: Path | None
) -> None:
    """Write the marker before intentionally stopping the hub."""
    store = PlannedStopStore(_planned_stop_state_dir(ctx, state_dir))
    store.record(step=step, actor=actor, expires_in_seconds=expires_in)
    click.echo("planned stop recorded")


@planned_stop_cmd.command(name="complete")
@click.option("--state-dir", type=click.Path(path_type=Path), default=None)
@click.pass_context
def planned_stop_complete_cmd(ctx: click.Context, state_dir: Path | None) -> None:
    """Clear a marker only after the hub is ready again."""
    ready_url = _planned_stop_ready_url(ctx)
    if not readyz(ready_url):
        click.echo("hub is not healthy; marker retained")
        ctx.exit(1)
    PlannedStopStore(_planned_stop_state_dir(ctx, state_dir)).clear()
    click.echo("healthy")


@main.command(name="recover-planned-stop")
@click.option("--dry-run", is_flag=True, help="Report whether recovery is authorized.")
@click.option("--state-dir", type=click.Path(path_type=Path), default=None)
@click.pass_context
def recover_planned_stop_cmd(
    ctx: click.Context, dry_run: bool, state_dir: Path | None
) -> None:
    """Make one bounded restart attempt for an active planned-stop marker."""
    state = _planned_stop_state_dir(ctx, state_dir)
    ready_url = _planned_stop_ready_url(ctx)
    code, message = recover_planned_stop(
        PlannedStopStore(state),
        ready_url=ready_url,
        log_path=Path.home() / "Library" / "Logs" / "drover" / "server.err.log",
        dry_run=dry_run,
    )
    click.echo(message)
    if code:
        ctx.exit(code)


@main.command(name="setup-check")
@click.option("--host", "host_id", required=True, help="Host id to check")
@click.option("--harness", required=True, help="Harness to check")
@click.option("--project", required=True, help="Project directory to check")
@click.option("--json", "as_json", is_flag=True, help="Print the safe JSON report")
@click.pass_context
def setup_check(
    ctx: click.Context,
    host_id: str,
    harness: str,
    project: str,
    as_json: bool,
) -> None:
    """Report read-only first-computer setup readiness."""
    try:
        cfg = _resolve_config(ctx.obj["config_path"], allow_missing_default=True)
        budgets = cfg.setup_check
        with suppress_setup_check_transport_logs():
            report = evaluate_setup(
                cfg,
                SetupTarget(host_id=host_id, harness=harness, project=project),
                liveness=lambda url: _setup_check_liveness(url, budgets=budgets),
                request_json=lambda method, path, payload: _setup_check_request_json(
                    cfg, method, path, payload, budgets=budgets
                ),
            )
    except Exception:  # noqa: BLE001 - setup reports never disclose local details
        report = unavailable_setup_report()
    if as_json:
        click.echo(json.dumps(report.as_dict(), sort_keys=True))
    else:
        for check in report.checks:
            click.echo(f"{check.key}: {check.state} — {check.action}")
    if not report.ready:
        ctx.exit(2)


@main.command(name="harnessd")
@click.option("--host-id", required=True, help="Stable host id, e.g. workstation")
@click.option("--display-name", default=None, help="Human-readable host label")
@click.option("--kind", default="linux", show_default=True, help="Host kind")
@click.option(
    "--listen",
    default="127.0.0.1:7081",
    show_default=True,
    help="Listen address as host:port",
)
@click.option("--local-url", default=None, help="Advertised LAN URL")
@click.option("--tailscale-url", default=None, help="Advertised Tailscale URL")
@click.option(
    "--central-url", default=None, help="Central Drover base URL for host registration"
)
@click.option(
    "--host-token",
    default=None,
    help=(
        "Shared Drover API token (falls back to DROVER_API_TOKEN, "
        "then ~/.drover/api_token)"
    ),
)
@click.pass_context
def harnessd_cmd(
    ctx: click.Context,
    host_id: str,
    display_name: Optional[str],
    kind: str,
    listen: str,
    local_url: Optional[str],
    tailscale_url: Optional[str],
    central_url: Optional[str],
    host_token: Optional[str],
) -> None:
    """Run the Drover host daemon."""
    from drover.server.harness.cli import run_harnessd_from_options

    run_harnessd_from_options(
        config_path=ctx.obj["config_path"],
        host_id=host_id,
        display_name=display_name,
        kind=kind,
        listen=listen,
        local_url=local_url,
        tailscale_url=tailscale_url,
        central_url=central_url,
        host_token=host_token,
    )


def _bootstrap_harnessd_schema(cfg: DroverConfig) -> bool:
    from drover.server.harness.cli import bootstrap_harnessd_schema

    return bootstrap_harnessd_schema(cfg)


def _reject_legacy_control_store_replacement(cfg: DroverConfig) -> None:
    """Keep an empty PostgreSQL initialization from bypassing migration.

    The registry companion is the authoritative pre-PostgreSQL serving store.
    Its presence means the operator must take a fenced snapshot and use the
    explicit import/verify lifecycle instead of treating the target as empty.
    """
    registry_path = control_plane_path(cfg.duckdb_path)
    if registry_path.exists():
        raise click.ClickException(
            "legacy control-store data may exist at "
            f"{registry_path}; use control-store import and verify with a "
            "fenced snapshot instead of control-store init"
        )


def _parse_listen_address(value: str) -> tuple[str, int]:
    from drover.server.harness.cli import parse_listen_address

    return parse_listen_address(value)


main.add_command(lake_cmd)
main.add_command(gate_cmd)
main.add_command(cutover_cmd)


@main.group(name="session")
def session_cmd() -> None:
    """Inspect recorded session data."""


@main.group(name="work-items")
def work_items_cmd() -> None:
    """Read hub-owned continuity work items."""


@work_items_cmd.command(name="export")
@click.pass_context
def work_items_export_cmd(ctx: click.Context) -> None:
    """Emit the reconciler-compatible hub work-item projection as JSON."""
    from drover.server.work_queue.store import WorkStore

    cfg = _resolve_config(ctx.obj["config_path"])
    if not cfg.work_queue.workspace_id:
        raise click.ClickException("work queue workspace_id is required")
    bootstrap_control_plane_store(cfg.duckdb_path)
    click.echo(
        json.dumps(
            WorkStore(cfg.duckdb_path, cfg.work_queue.workspace_id).hub_export(),
            default=str,
        )
    )


@main.group(name="harness")
def harness_cmd() -> None:
    """Audit and migrate Drover harness data."""


@main.group(name="outbox")
def outbox_cmd() -> None:
    """Temporary v2 rollback operations on the durable control outbox."""


@outbox_cmd.command(name="replay")
@click.option(
    "--since", type=float, default=0, help="Inclusive commit epoch (seconds)."
)
@click.option("--sink", type=click.Choice(["legacy"]), required=True)
@click.pass_context
def outbox_replay_cmd(ctx: click.Context, since: float, sink: str) -> None:
    from drover.server.legacy_outbox import replay_legacy

    cfg = _resolve_config(ctx.obj["config_path"])
    bootstrap_control_plane_store(cfg.duckdb_path)
    count = replay_legacy(cfg.duckdb_path, cfg.parquet_dir, since=since)
    click.echo(f"Replayed {count} events to legacy parquet")


@main.group(name="archive")
def archive_cmd() -> None:
    """Capture and compare local archive inventories."""


@main.group(name="control-store")
def control_store_cmd() -> None:
    """Operate an explicit PostgreSQL serving-store lifecycle offline."""


@control_store_cmd.command(name="status")
@click.pass_context
def control_store_status_cmd(ctx: click.Context) -> None:
    """Print readiness and forward-recovery status without changing state."""
    cfg = _resolve_config(ctx.obj["config_path"])
    click.echo(
        json.dumps(control_store_status(cfg.duckdb_path), default=str, sort_keys=True)
    )


@control_store_cmd.command(name="init")
@click.pass_context
def control_store_init_cmd(ctx: click.Context) -> None:
    """Explicitly initialize a new, verified-empty PostgreSQL control store."""
    cfg = _resolve_config(ctx.obj["config_path"])
    if cfg.control_store.backend == "postgres":
        _reject_legacy_control_store_replacement(cfg)
    bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)
    try:
        report = initialize_empty_control_store(cfg.duckdb_path)
    except (RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(report, default=str, sort_keys=True))


def _control_store_import_options(command):
    command = click.option(
        "--source-snapshot",
        type=click.Path(path_type=Path, exists=True, dir_okay=False),
        required=True,
        help="Read-only fenced legacy control-store snapshot.",
    )(command)
    command = click.option(
        "--source-timezone",
        required=True,
        help="IANA timezone used by legacy naive TIMESTAMP values.",
    )(command)
    command = click.option(
        "--credentials",
        "credential_document",
        type=click.Path(path_type=Path, exists=True, dir_okay=False),
        default=None,
        help="Explicit JSON export of server identity and credential verifiers.",
    )(command)
    return command


@control_store_cmd.command(name="import")
@_control_store_import_options
@click.pass_context
def control_store_import_cmd(
    ctx: click.Context,
    source_snapshot: Path,
    source_timezone: str,
    credential_document: Path | None,
) -> None:
    """Import and verify a fenced snapshot; never discover a live source."""
    cfg = _resolve_config(ctx.obj["config_path"])
    bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)
    try:
        report = import_legacy_snapshot(
            cfg.duckdb_path,
            source_snapshot=source_snapshot,
            source_timezone=source_timezone,
            credential_document=credential_document,
        )
    except (RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(report, default=str, sort_keys=True))


@control_store_cmd.command(name="verify")
@_control_store_import_options
@click.pass_context
def control_store_verify_cmd(
    ctx: click.Context,
    source_snapshot: Path,
    source_timezone: str,
    credential_document: Path | None,
) -> None:
    """Compare an explicit source snapshot and target without mutating either."""
    cfg = _resolve_config(ctx.obj["config_path"])
    try:
        report = verify_legacy_import(
            cfg.duckdb_path,
            source_snapshot=source_snapshot,
            source_timezone=source_timezone,
            credential_document=credential_document,
        )
    except (RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(report, default=str, sort_keys=True))
    if not report["ok"]:
        ctx.exit(2)


@control_store_cmd.command(name="recovery")
@click.pass_context
def control_store_recovery_cmd(ctx: click.Context) -> None:
    """State the post-cutover recovery boundary without touching data."""
    cfg = _resolve_config(ctx.obj["config_path"])
    status = control_store_status(cfg.duckdb_path)
    click.echo(
        json.dumps(
            {
                "state": status.get("state"),
                "recovery": "forward-recovery-only-after-postgresql-writes",
                "action": "retain the fenced source backup; do not point a written target back at it",
            },
            sort_keys=True,
        )
    )


@archive_cmd.command(name="source-inventory")
@click.option("--host-id", required=True, metavar="HOST")
@click.option(
    "--output",
    required=True,
    type=click.Path(path_type=Path),
    metavar="FILE",
)
def archive_source_inventory_cmd(host_id: str, output: Path) -> None:
    """Capture supported native session-source metadata."""
    try:
        inventory = discover_native_history_inventory(Path.home(), host_id)
        summary = native_inventory_summary(inventory)
        write_private_json(output, inventory.to_wire())
    except Exception:
        raise click.ClickException("archive source inventory failed") from None
    click.echo(json.dumps(summary, sort_keys=True))


@archive_cmd.command(name="source-eligibility")
@click.option("--host-id", required=True, metavar="HOST")
@click.option(
    "--source",
    required=True,
    type=click.Path(path_type=Path),
    metavar="FILE",
)
@click.option(
    "--output",
    required=True,
    type=click.Path(path_type=Path),
    metavar="FILE",
)
def archive_source_eligibility_cmd(
    host_id: str,
    source: Path,
    output: Path,
) -> None:
    """Classify one bounded metadata-only Claude source."""
    try:
        receipt = assess_metadata_only_source(Path.home(), source, host_id)
        summary = source_eligibility_summary(receipt)
        write_private_json(output, receipt.to_wire())
    except Exception:
        raise click.ClickException("archive source eligibility failed") from None
    click.echo(json.dumps(summary, sort_keys=True))


@main.group(name="hosts")
def hosts_cmd() -> None:
    """List and manage fleet host lifecycle."""


@hosts_cmd.command(name="list")
@click.pass_context
def hosts_list_cmd(ctx: click.Context) -> None:
    cfg = _resolve_config(ctx.obj["config_path"], allow_missing_default=True)
    result = _local_api_request(cfg, "GET", "/harness/hosts?include_retired=1")
    click.echo("ID\tSTATUS\tLAST SEEN\tRETIRED")
    for host in result.get("hosts", []):
        click.echo(
            "\t".join(
                str(host.get(key) or "-")
                for key in ("host_id", "status", "last_seen_at", "retired_at")
            )
        )


@hosts_cmd.command(name="retire")
@click.argument("host_id")
@click.option("--reason", required=True, help="Why the host is being retired")
@click.option("--yes", is_flag=True, help="Skip confirmation")
@click.option(
    "--force", is_flag=True, help="Allow retirement with running/awaiting sessions"
)
@click.pass_context
def hosts_retire_cmd(
    ctx: click.Context, host_id: str, reason: str, yes: bool, force: bool
) -> None:
    from urllib.parse import quote

    if not reason.strip():
        raise click.ClickException("reason is required")
    if not yes:
        click.confirm(
            f"Retire host {host_id}? Its host credentials will be revoked", abort=True
        )
    cfg = _resolve_config(ctx.obj["config_path"], allow_missing_default=True)
    _local_api_request(
        cfg,
        "POST",
        f"/harness/hosts/{quote(host_id, safe='')}/retire",
        {"reason": reason, "force": force},
    )
    click.echo(f"Retired {host_id}")


@hosts_cmd.command(name="unretire")
@click.argument("host_id")
@click.pass_context
def hosts_unretire_cmd(ctx: click.Context, host_id: str) -> None:
    from urllib.parse import quote

    cfg = _resolve_config(ctx.obj["config_path"], allow_missing_default=True)
    _local_api_request(
        cfg, "POST", f"/harness/hosts/{quote(host_id, safe='')}/unretire", {}
    )
    click.echo(f"Unretired {host_id}; pair-host again if its credential was revoked")


@main.command(name="pair")
@click.option("--label", default="New device", show_default=True, help="Device label")
@click.pass_context
def pair_cmd(ctx: click.Context, label: str) -> None:
    """Print a QR code that pairs a phone with this fleet."""
    cfg = _resolve_config(
        ctx.obj["config_path"], allow_missing_default=True, validate_analytics=False
    )
    minted = _local_api_request(
        cfg, "POST", "/auth/pair-codes", {"scope": "device", "label": label}
    )
    host_port, tls = _advertised_pairing_endpoint(cfg)
    url = pairing_url(host_port, minted["code"], minted["fleet_name"], tls=tls)

    click.echo("")
    click.echo("  Scan with the Drover app:")
    click.echo("")
    for line in qr_lines(url):
        click.echo("  " + line)
    click.echo("")
    click.echo(f"  Or enter the code manually: {minted['code']}")
    click.echo(f"  {url}")
    minutes = max(minted["expires_in_seconds"] // 60, 1)
    click.echo(f"  Expires in {minutes} min. Single use.")
    if host_port.startswith("127.0.0.1") or host_port.startswith("localhost"):
        click.echo("")
        click.echo(
            "  Warning: this address is only reachable from this machine. Set "
            "[server] advertised_url in ~/.drover/config.toml to a private LAN "
            "or Tailscale address before pairing a phone."
        )
    click.echo("")


@main.command(name="pair-host")
@click.option("--name", required=True, help="Host id for the machine being added")
@click.option(
    "--join-url",
    "join_url_only",
    is_flag=True,
    help="Print only the single-use join URL for installer automation.",
)
@click.pass_context
def pair_host_cmd(ctx: click.Context, name: str, join_url_only: bool) -> None:
    """Print the one-liner that joins another machine to this fleet."""
    cfg = _resolve_config(
        ctx.obj["config_path"], allow_missing_default=True, validate_analytics=False
    )
    minted = _local_api_request(
        cfg,
        "POST",
        "/auth/pair-codes",
        {"scope": "host", "label": name, "host_id": name},
    )
    host_port, tls = _advertised_pairing_endpoint(cfg)
    url = pairing_url(host_port, minted["code"], minted["fleet_name"], tls=tls)
    if join_url_only:
        click.echo(url)
        return
    minutes = max(minted["expires_in_seconds"] // 60, 1)

    click.echo("")
    click.echo(f"  Run this on the machine you are adding (expires in {minutes} min):")
    click.echo("")
    click.echo(
        "    curl -fsSL https://raw.githubusercontent.com/arniesaha/drover/main/"
        "install.sh \\"
    )
    click.echo(f"      | bash -s -- --join '{url}'")
    click.echo("")


def _start_update_checker(planner, cfg: DroverConfig, stop) -> None:
    """Poll the release feed on a timer, jittered, until shutdown.

    Refreshing only decides a target; hosts converge on their own heartbeat.
    The hub's own convergence is deliberately left out of this thread: it
    would have to restart the process it is running in, and doing that from a
    daemon thread while requests are in flight is worse than telling the
    operator to run `drover-server update --check` and act.
    """
    import random
    import threading

    interval = max(cfg.update_check_interval_hours, 1) * 3600

    def loop() -> None:
        # Jitter the first check so a fleet restarted together does not poll
        # GitHub in lockstep.
        if stop.wait(random.uniform(0, 60)):
            return
        while not stop.is_set():
            try:
                planner.refresh()
            except Exception:  # noqa: BLE001 - a timer must outlive a bad poll
                log.exception("update check failed; will retry")
            if stop.wait(interval + random.uniform(0, 300)):
                return

    threading.Thread(target=loop, name="drover-update-check", daemon=True).start()


@main.command(name="rollback")
@click.option("--to", "target", default=None, help="Version to activate")
@click.pass_context
def rollback_cmd(ctx: click.Context, target: str | None) -> None:
    """Point the runtime symlink at an earlier installed version.

    The watchdog already handles a version that cannot come up at all. This is
    for the other case: it starts, registers, and is still wrong.
    """
    cfg = _resolve_config(ctx.obj["config_path"], allow_missing_default=True)
    layout = RuntimeLayout(config_home(), root=cfg.update_runtime_root)
    installed = layout.installed_versions()
    active = layout.active_version()

    if target is None:
        earlier = [version for version in installed if version != active]
        if not earlier:
            raise click.ClickException(
                "no earlier version is installed "
                f"(have: {', '.join(installed) or 'none'})"
            )
        target = earlier[-1]
    elif target.lstrip("v") not in installed:
        raise click.ClickException(
            f"{target} is not installed (have: {', '.join(installed) or 'none'})"
        )
    else:
        target = target.lstrip("v")

    if cfg.update_activation == ACTIVATION_IN_PLACE:
        from drover.server.harness.updater import resolve_activation
        from drover.server.updates import install_cached_into_venv

        activation, in_place_venv = resolve_activation(cfg)
        if activation != ACTIVATION_IN_PLACE:
            raise click.ClickException("in-place rollback needs update.in_place_venv")
        # The symlink only records the version on this host. Restore the wheel
        # into the executable venv before changing that record.
        layout.write_marker(active or "", target)
        if not install_cached_into_venv(layout, target, in_place_venv):
            raise click.ClickException(
                f"could not install {target} into {in_place_venv}; "
                "the runtime record was not changed"
            )

    layout.flip(target)
    # Otherwise the next start sees a marker for a flip we just undid and
    # rolls back again on top of this.
    layout.clear_marker()
    click.echo(f"Activated {target} (was {active or 'unknown'}).")
    click.echo("Restart drover-server and drover-harnessd to pick it up.")


@main.command(name="update")
@click.option("--check", is_flag=True, help="Report the target version and exit")
@click.pass_context
def update_cmd(ctx: click.Context, check: bool) -> None:
    """Report what version this fleet is converging on."""
    cfg = _resolve_config(ctx.obj["config_path"], allow_missing_default=True)
    layout = RuntimeLayout(config_home(), root=cfg.update_runtime_root)
    planner = UpdatePlanner(cfg, layout)
    planner.refresh()
    target = planner.target()

    click.echo(f"installed: {', '.join(layout.installed_versions()) or 'none'}")
    click.echo(f"active:    {layout.active_version() or 'unknown'}")
    click.echo(f"target:    {target.version if target else 'up to date'}")
    if cfg.update_pinned_version:
        click.echo(f"pinned:    {cfg.update_pinned_version}")
    if not cfg.update_enabled:
        click.echo("updates:   disabled in config")


@main.group(name="credentials")
def credentials_cmd() -> None:
    """List and revoke paired devices and hosts."""


@credentials_cmd.command(name="list")
@click.pass_context
def credentials_list_cmd(ctx: click.Context) -> None:
    cfg = _resolve_config(
        ctx.obj["config_path"], allow_missing_default=True, validate_analytics=False
    )
    listing = _local_api_request(cfg, "GET", "/auth/credentials")
    rows = listing.get("credentials") or []
    if not rows:
        click.echo("No credentials are paired. Run `drover-server pair` to add one.")
        return
    for row in rows:
        state = "revoked" if row.get("revoked_at") else "active"
        last_used = row.get("last_used_at") or "never"
        click.echo(
            f"{row['id']}  {row['scope']:<6}  {state:<7}  "
            f"last used {last_used}  {row['label']}"
        )


@credentials_cmd.command(name="issue-preflight")
@click.option(
    "--label", required=True, help="Local label for this preflight credential"
)
@click.pass_context
def credentials_issue_preflight_cmd(ctx: click.Context, label: str) -> None:
    """Issue one locally-scoped credential for TestFlight preflight checks.

    Minted by the running hub, like pair codes and revocations, because the
    credential store is loaded once per process: a token written to the file
    from here would never be honoured by the server the staging gate calls,
    and that server's next write would delete it again.
    """
    cfg = _resolve_config(
        ctx.obj["config_path"], allow_missing_default=True, validate_analytics=False
    )
    minted = _local_api_request(
        cfg, "POST", "/auth/credentials", {"scope": "preflight", "label": label}
    )
    click.echo(minted["token"])


@credentials_cmd.command(name="issue-host")
@click.option("--host-id", required=True, help="Exact enrolled harness host identity")
@click.pass_context
def credentials_issue_host_cmd(ctx: click.Context, host_id: str) -> None:
    """Issue a bound host token, replacing any active token for this host."""
    cfg = _resolve_config(
        ctx.obj["config_path"], allow_missing_default=True, validate_analytics=False
    )
    issued = _local_api_request(
        cfg,
        "POST",
        "/auth/credentials",
        {"scope": "host", "host_id": host_id, "label": host_id},
    )
    click.echo(issued["token"])


@credentials_cmd.command(name="rotate-host")
@click.option("--host-id", required=True, help="Exact enrolled harness host identity")
@click.pass_context
def credentials_rotate_host_cmd(ctx: click.Context, host_id: str) -> None:
    """Replace one host's credential and print its new token once."""
    ctx.invoke(credentials_issue_host_cmd, host_id=host_id)


@credentials_cmd.command(name="revoke")
@click.argument("credential_id")
@click.pass_context
def credentials_revoke_cmd(ctx: click.Context, credential_id: str) -> None:
    cfg = _resolve_config(
        ctx.obj["config_path"], allow_missing_default=True, validate_analytics=False
    )
    _local_api_request(cfg, "DELETE", f"/auth/credentials/{credential_id}")
    click.echo(f"Revoked {credential_id}.")


def _sequence_command_payload(db_path: Path, *, apply: bool) -> dict[str, Any]:
    report = sequence_health_report(db_path, apply=apply)
    return {"database": str(db_path), **report, "applied": apply}


def _emit_sequence_command_result(
    ctx: click.Context, payload: Mapping[str, Any], *, as_json: bool
) -> None:
    if as_json:
        click.echo(json.dumps(payload, sort_keys=True))
    else:
        click.echo(" ".join(f"{key}={value}" for key, value in payload.items()))
    if payload["mixed_sessions"]:
        ctx.exit(1)


def _duplicate_events_payload(db_path: Path, *, apply: bool) -> dict[str, Any]:
    """Audit, and optionally collapse, duplicate harness events.

    Opens the control-plane store beside the given path, the same resolution
    the sequence commands use, because harness events live there.
    """
    store = control_plane_path(db_path)
    # Read-only for an audit, and no bootstrap either way.
    #
    # `bootstrap_harness_tables` writes: it drops and recreates the client-key
    # index around its column migrations. Calling it from an audit would take a
    # write lock on a store the hub is serving from, and would mutate a store
    # the operator was only asking about. The tables already exist on any store
    # worth auditing; if they do not, the query says so.
    con = duckdb.connect(str(store), read_only=not apply)
    try:
        if apply:
            # The migration writes `dedup_key`, so the column has to exist.
            # #279 removed this call from both paths to make the audit
            # read-only, and took it off the apply path too -- which left the
            # migration failing on a store that predates the column, which is
            # every store it is meant to fix.
            bootstrap_harness_tables(con)
            result = migrate_duplicate_harness_events(con)
            payload: dict[str, Any] = {
                "collapsed_groups": result.collapsed_groups,
                "removed_rows": result.removed_rows,
                "divergent_groups": result.divergent_groups,
            }
        else:
            audit = audit_duplicate_harness_events(con)
            payload = {
                "duplicate_groups": audit.duplicate_groups,
                "collapsible_groups": audit.collapsible_groups,
                "removable_rows": audit.removable_rows,
                "divergent_groups": audit.divergent_groups,
                "divergent_examples": [
                    f"{session_id}#{seq}"
                    for session_id, seq in audit.divergent_examples
                ],
            }
    finally:
        con.close()
    return {"database": str(store), **payload, "applied": apply}


@harness_cmd.command(name="audit-duplicate-events")
@click.option(
    "--db",
    "db_path",
    required=True,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help=(
        "Exact DuckDB path to audit. Either the lakehouse path or the "
        "control-plane store beside it; harness events live in the latter."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
def harness_audit_duplicate_events_cmd(db_path: Path, as_json: bool) -> None:
    """Report duplicate harness events without mutating the database."""
    payload = _duplicate_events_payload(db_path, apply=False)
    if as_json:
        click.echo(json.dumps(payload, sort_keys=True))
    else:
        click.echo(" ".join(f"{key}={value}" for key, value in payload.items()))


@harness_cmd.command(name="dedupe-events")
@click.option(
    "--db",
    "db_path",
    required=True,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help=(
        "Exact DuckDB path to deduplicate. Either the lakehouse path or the "
        "control-plane store beside it; harness events live in the latter."
    ),
)
@click.option(
    "--apply",
    "apply",
    is_flag=True,
    help=(
        "Actually delete. Without it this reports what would go, which is the "
        "same output as audit-duplicate-events."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
def harness_dedupe_events_cmd(db_path: Path, apply: bool, as_json: bool) -> None:
    """Collapse duplicate harness events. Deliberately not run at bootstrap.

    Removing tens of thousands of rows from a live control-plane store is not
    something a service start should do on its own, so this is a command an
    operator runs, having first taken a backup. Deduplication is idempotent, so
    running it twice is safe; running it never is also safe, because the events
    it removes are copies.
    """
    payload = _duplicate_events_payload(db_path, apply=apply)
    if as_json:
        click.echo(json.dumps(payload, sort_keys=True))
    else:
        click.echo(" ".join(f"{key}={value}" for key, value in payload.items()))


@harness_cmd.command(name="prune-legacy-tables")
@click.option(
    "--db",
    "db_path",
    required=True,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help=(
        "The lakehouse path -- the pre-split copy lives in the analytical "
        "store, not the control-plane store beside it."
    ),
)
@click.option(
    "--apply",
    "apply",
    is_flag=True,
    help="Actually drop the complete tables. Without it this only reports.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def harness_prune_legacy_tables_cmd(
    ctx: click.Context, db_path: Path, apply: bool, as_json: bool
) -> None:
    """Drop pre-split control-plane copies once the control plane holds them.

    The control-plane split left the old tables in the analytical store as a
    cheap rollback. That copy is also where drover#280 resurrects deleted rows
    from on every start, so once the control plane demonstrably holds a table
    -- tested on identity for harness_events, on the primary key for the rest
    -- this removes it. A table with anything still missing is left alone.

    A legacy row past `advisory_occurrence_retention_days` does not count as
    missing: the watcher sweep already deletes rows that old from the control
    plane, so without this exemption that table could never demonstrate
    completeness and would never be dropped.
    """
    cfg = _resolve_config(ctx.obj["config_path"])
    retention_days = None
    if cfg.advisory_occurrence_retention_days > 0:
        retention_days = {
            "advisory_occurrences": cfg.advisory_occurrence_retention_days
        }
    con = duckdb.connect(str(db_path), read_only=not apply)
    try:
        payload = prune_legacy_control_plane_tables(
            con, db_path, apply=apply, retention_days=retention_days
        )
    finally:
        con.close()
    if as_json:
        click.echo(json.dumps(payload, sort_keys=True))
    else:
        click.echo(" ".join(f"{key}={value}" for key, value in payload.items()))


@harness_cmd.command(name="audit-sequences")
@click.option(
    "--db",
    "db_path",
    required=True,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help=(
        "Exact DuckDB path to audit. Either the lakehouse path or the "
        "control-plane store beside it; harness events live in the latter."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def harness_audit_sequences_cmd(
    ctx: click.Context, db_path: Path, as_json: bool
) -> None:
    """Audit legacy harness event sequences without mutating the database."""
    _emit_sequence_command_result(
        ctx, _sequence_command_payload(db_path, apply=False), as_json=as_json
    )


@harness_cmd.command(name="migrate-sequences")
@click.option(
    "--db",
    "db_path",
    required=True,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help=(
        "Exact DuckDB path to migrate. Either the lakehouse path or the "
        "control-plane store beside it; harness events live in the latter."
    ),
)
@click.option(
    "--apply", is_flag=True, help="Apply sequence migration. Default is dry-run."
)
@click.pass_context
def harness_migrate_sequences_cmd(
    ctx: click.Context, db_path: Path, apply: bool
) -> None:
    """Preview or apply deterministic legacy event sequencing."""
    _emit_sequence_command_result(
        ctx, _sequence_command_payload(db_path, apply=apply), as_json=True
    )


@main.group(name="mcp")
def mcp_cmd() -> None:
    """Call Drover's streamable HTTP MCP endpoint from the CLI."""


@mcp_cmd.command(name="tools")
@click.option(
    "--url",
    default=None,
    help="MCP endpoint URL (default: configured localhost mcp_http_port)",
)
@click.option("--timeout", default=10.0, show_default=True, type=float)
@click.pass_context
def mcp_tools_cmd(ctx: click.Context, url: Optional[str], timeout: float) -> None:
    """List tools exposed by the Drover MCP server."""
    from drover.server.mcp.client import list_tools

    cfg = _resolve_config(ctx.obj["config_path"], allow_missing_default=True)
    tools = list_tools(url or _default_mcp_url(cfg), timeout=timeout)
    click.echo(json.dumps(tools, indent=2, sort_keys=True))


@mcp_cmd.command(name="call")
@click.argument("tool_name")
@click.option(
    "--url",
    default=None,
    help="MCP endpoint URL (default: configured localhost mcp_http_port)",
)
@click.option(
    "--args-json",
    default="{}",
    help="JSON object to pass as the tool arguments",
)
@click.option(
    "--arg",
    "arg_pairs",
    multiple=True,
    help="Extra key=value argument; JSON values are accepted",
)
@click.option("--timeout", default=30.0, show_default=True, type=float)
@click.pass_context
def mcp_call_cmd(
    ctx: click.Context,
    tool_name: str,
    url: Optional[str],
    args_json: str,
    arg_pairs: tuple[str, ...],
    timeout: float,
) -> None:
    """Call one Drover MCP tool and print the raw MCP result JSON."""
    from drover.server.mcp.client import call_tool

    try:
        arguments = json.loads(args_json)
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"--args-json is not valid JSON: {exc}") from exc
    if not isinstance(arguments, dict):
        raise click.ClickException("--args-json must decode to an object")
    arguments.update(_parse_json_arg_pairs(arg_pairs))

    cfg = _resolve_config(ctx.obj["config_path"], allow_missing_default=True)
    result = call_tool(
        url or _default_mcp_url(cfg), tool_name, arguments, timeout=timeout
    )
    click.echo(json.dumps(result, indent=2, sort_keys=True))


@session_cmd.command(name="graph")
@click.argument("session_id", required=False)
@click.option(
    "--run",
    "run_id",
    default=None,
    help="Show every session launched for this Factory run instead.",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["ascii", "json", "dot"]),
    default="ascii",
    show_default=True,
    help="Output format",
)
@click.option(
    "--spans",
    "show_spans",
    is_flag=True,
    help="Legacy span tree (needs [telemetry] spans_enabled = true).",
)
@click.option(
    "--max-spans",
    default=5000,
    show_default=True,
    type=click.IntRange(min=1),
    help="Maximum spans to read for this session (with --spans)",
)
@click.pass_context
def session_graph_cmd(
    ctx: click.Context,
    session_id: Optional[str],
    run_id: Optional[str],
    output_format: str,
    show_spans: bool,
    max_spans: int,
) -> None:
    """Show what is working on a piece of work and where it is stuck.

    Builds the tree containing SESSION_ID from recorded launch metadata:
    delegation parents, handoffs, and Factory runs. Nothing is inferred.
    """
    if (session_id is None) == (run_id is None):
        raise click.UsageError("pass exactly one of SESSION_ID or --run RUN_ID")
    cfg = _resolve_config(ctx.obj["config_path"])
    if not show_spans:
        graph = delegation_graph_payload(
            HarnessRegistry(cfg.duckdb_path), session_id=session_id, run_id=run_id
        )
        if graph is None:
            target = f"run {run_id}" if run_id else f"session_id={session_id}"
            raise click.ClickException(f"no harness session found for {target}")
        if output_format == "json":
            click.echo(json.dumps(graph, indent=2, sort_keys=True))
        elif output_format == "dot":
            click.echo(format_graph_dot(graph), nl=False)
        else:
            click.echo(format_graph_ascii(graph), nl=False)
        return
    if session_id is None:
        raise click.UsageError("--spans needs SESSION_ID")
    _require_spans(cfg)
    bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)
    payload = session_graph_payload(
        cfg.duckdb_path, cfg.parquet_dir, session_id, max_spans=max_spans
    )
    if payload["span_count"] == 0:
        raise click.ClickException(f"no spans found for session_id={session_id}")
    if output_format == "json":
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
    elif output_format == "dot":
        click.echo(format_dot(payload), nl=False)
    else:
        click.echo(format_ascii(payload), nl=False)


@main.group(name="decisions")
def decisions_cmd() -> None:
    """Derive and inspect decision records."""


@main.group(name="embeddings")
def embeddings_cmd() -> None:
    """Operate embedding queues and backfills."""


@main.group(name="context")
def context_cmd() -> None:
    """Curate metadata bundles and backfill resumable containers."""


@main.group(name="incoming")
def incoming_cmd() -> None:
    """Operate incoming JSONL ingestion."""


@incoming_cmd.command(name="ingest-once")
@click.argument("jsonl_path", type=click.Path(path_type=Path, exists=True))
@click.option(
    "--apply",
    is_flag=True,
    help="Actually ingest and move the file. Default is dry-run.",
)
@click.pass_context
def incoming_ingest_once_cmd(ctx: click.Context, jsonl_path: Path, apply: bool) -> None:
    """Ingest one pending incoming JSONL through the watcher path."""
    cfg = _resolve_config(ctx.obj["config_path"])
    if jsonl_path.suffix != ".jsonl" or ".processed" in jsonl_path.parts:
        raise click.ClickException(
            "JSONL_PATH must be an unprocessed *.jsonl incoming file"
        )
    if not apply:
        click.echo(f"mode=dry-run path={jsonl_path} size={jsonl_path.stat().st_size}")
        return
    from drover.server.ingest import _iter_events
    from drover.server.lake.lifecycle import export_ingested_events

    dedup_keys = [
        row["dedup_key"] for row, _ in _iter_events(jsonl_path, None) if row is not None
    ]
    bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)
    ingest_incoming_file_once(
        jsonl_path,
        parquet_dir=cfg.parquet_dir,
        duckdb_path=cfg.duckdb_path,
    )
    if jsonl_path.exists():
        raise click.ClickException("incoming ingest failed; file remains pending")
    try:
        export_ingested_events(cfg, dedup_keys)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"mode=apply ingested={jsonl_path}")


@embeddings_cmd.command(name="drain-once")
@click.option("--limit", default=16, show_default=True, type=click.IntRange(min=1))
@click.option(
    "--apply", is_flag=True, help="Drain pending embed jobs once. Default is dry-run."
)
@click.pass_context
def embeddings_drain_once_cmd(ctx: click.Context, limit: int, apply: bool) -> None:
    """Drain pending embedding jobs once without starting the daemon loop."""
    cfg = _resolve_config(ctx.obj["config_path"])
    _require_memory_store(cfg)
    if not apply:
        stats = JobLedger(cfg.duckdb_path).stats()[EMBED_SESSION]
        click.echo(
            f"mode=dry-run pending_sessions={stats['pending']} "
            f"retry_wait={stats['retry_wait']} limit={limit}"
        )
        return
    backend_cfg = _summarizer_backend_config(cfg)
    embeddings_cfg = _embedding_backend_config(cfg, backend_cfg)
    worker = EmbedWorker(
        duckdb_path=cfg.duckdb_path,
        backend_config=backend_cfg,
        embedding_config=embeddings_cfg,
        batch_size=limit,
        spans_enabled=cfg.spans_enabled,
    )
    processed = worker.drain_batch(max_jobs=limit)
    click.echo(f"mode=apply processed={processed} limit={limit}")


@decisions_cmd.command(name="derive")
@click.pass_context
def decisions_derive_cmd(ctx: click.Context) -> None:
    """Derive decisions from explicitly marked span attributes."""
    cfg = _resolve_config(ctx.obj["config_path"])
    _require_spans(cfg)
    inserted = derive_decisions(
        duckdb_path=cfg.duckdb_path, parquet_dir=cfg.parquet_dir
    )
    noun = "decision" if inserted == 1 else "decisions"
    click.echo(f"inserted {inserted} {noun}")


@context_cmd.command(name="backfill-containers")
@click.option(
    "--apply/--dry-run",
    default=False,
    help="Write containers and certify lake publication. Default is dry-run.",
)
@click.option(
    "--max-containers",
    type=click.IntRange(1, 100_000),
    default=1000,
    show_default=True,
    help="Reject larger source or container snapshots; never truncate.",
)
@click.pass_context
def context_backfill_containers_cmd(
    ctx: click.Context, apply: bool, max_containers: int
) -> None:
    """Build resumable containers from hub summaries and project briefs."""
    from drover.server.context_writer import ContextContainerWriter
    from drover.server.lake.runtime import LakeError

    cfg = _resolve_config(ctx.obj["config_path"])
    try:
        outcome = ContextContainerWriter(
            cfg.duckdb_path, max_containers=max_containers
        ).run_once(apply=apply)
    except (ValueError, LakeError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(json.dumps(outcome, sort_keys=True))


@context_cmd.command(name="validate")
@click.argument("bundle_path", type=click.Path(path_type=Path, exists=True))
def context_validate_cmd(bundle_path: Path) -> None:
    """Validate Markdown/YAML context bundle files without a live Drover server."""
    result = load_bundle(bundle_path)
    if result.issues:
        raise click.ClickException(format_validation_issues(result.issues))
    click.echo(
        f"context validate ok files={result.scanned_files} records={len(result.entries)}"
    )


@context_cmd.command(name="diff")
@click.argument("bundle_path", type=click.Path(path_type=Path, exists=True))
@click.pass_context
def context_diff_cmd(ctx: click.Context, bundle_path: Path) -> None:
    """Diff curated bundle files against imported Drover curated records."""
    result = load_bundle(bundle_path)
    if result.issues:
        raise click.ClickException(format_validation_issues(result.issues))
    cfg = _resolve_config(ctx.obj["config_path"])
    _bootstrap_if_missing(cfg)
    summary = diff_bundle(entries=result.entries, duckdb_path=cfg.duckdb_path)
    click.echo(format_diff(summary, heading="context diff"))


@context_cmd.command(name="import")
@click.argument("bundle_path", type=click.Path(path_type=Path, exists=True))
@click.option(
    "--apply",
    is_flag=True,
    help="Persist created/updated curated records. Default is dry-run.",
)
@click.pass_context
def context_import_cmd(ctx: click.Context, bundle_path: Path, apply: bool) -> None:
    """Dry-run or apply curated bundle imports into Drover curated tables."""
    result = load_bundle(bundle_path)
    if result.issues:
        raise click.ClickException(format_validation_issues(result.issues))
    cfg = _resolve_config(ctx.obj["config_path"])
    _bootstrap_if_missing(cfg)
    outcome = import_bundle(
        entries=result.entries, duckdb_path=cfg.duckdb_path, apply=apply
    )
    click.echo(
        format_diff(outcome["summary"], heading=f"context import ({outcome['mode']})")
    )
    click.echo(
        f"applied={outcome['applied']} provenance_rows={outcome['provenance_rows']}"
    )


@main.group(name="memory")
def memory_cmd() -> None:
    """Operate derived memory: the job ledger, summaries and embeddings."""


def _require_memory_store(cfg: DroverConfig) -> None:
    if not memory_store_available(cfg.duckdb_path):
        raise click.ClickException(
            "derived memory requires control_store.backend = 'postgres'"
        )
    bootstrap_control_plane_store(cfg.duckdb_path)


@memory_cmd.command(name="status")
@click.pass_context
def memory_status_cmd(ctx: click.Context) -> None:
    """Print per-kind job health, memory counts and pgvector status as JSON."""
    cfg = _resolve_config(ctx.obj["config_path"])
    _require_memory_store(cfg)
    model = _configured_embedding_model(cfg)
    with control_plane_connection(cfg.duckdb_path) as con:
        vector_ready, vector_detail = vector_status(con)
        payload = {
            "jobs": ledger_stats(con),
            "memory": MemoryRepository(cfg.duckdb_path).counts(con=con),
            "embeddings": {
                "model": model,
                **EmbeddingStore(cfg.duckdb_path, model=model).count(con=con),
            },
            "vector": {"ready": vector_ready, "detail": vector_detail},
        }
    click.echo(json.dumps(payload, indent=2, sort_keys=True, default=str))


@memory_cmd.command(name="requeue")
@click.option(
    "--since",
    required=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="Regenerate memory for sessions with canonical activity on or after this date.",
)
@click.option(
    "--substantive-only",
    is_flag=True,
    help="Skip sessions without a non-empty user and assistant message.",
)
@click.option(
    "--dry-run", is_flag=True, help="Count what would be enqueued; change nothing."
)
@click.option(
    "--session",
    "session_ids",
    multiple=True,
    help="Only these sessions, forcing a fresh generation even if current.",
)
@click.option(
    "--rate",
    default=20.0,
    show_default=True,
    type=click.FloatRange(min=0.0),
    help="Maximum jobs enqueued per second (0 = unlimited).",
)
@click.pass_context
def memory_requeue_cmd(
    ctx: click.Context,
    since: datetime,
    substantive_only: bool,
    dry_run: bool,
    session_ids: tuple[str, ...],
    rate: float,
) -> None:
    """Enqueue summarize/embed jobs from canonical sessions (#480 rebuild).

    Derived memory is rebuilt, not migrated: after the upgrade the PostgreSQL
    memory tables are empty and this refills them. Sessions without a current
    summary get a summarize job (embedding and brief follow on success);
    sessions with a current summary but no embedding get an embed job.
    Requeued work runs below live sessions' priority.
    Reads PostgreSQL control sessions/events; file-only native sessions are excluded.
    """
    cfg = _resolve_config(ctx.obj["config_path"])
    _require_memory_store(cfg)
    report = requeue_memory(
        cfg.duckdb_path,
        since=since.date(),
        substantive_only=substantive_only,
        dry_run=dry_run,
        embedding_model=_configured_embedding_model(cfg),
        session_ids=session_ids or None,
        rate_per_second=rate,
    )
    click.echo(json.dumps(report.as_dict(), indent=2, sort_keys=True))


#: DuckDB relations Phase 3 retired. Their rows were derived; nothing reads
#: them any more and `memory requeue` regenerates the content in PostgreSQL.
_LEGACY_MEMORY_TABLES = (
    "summarize_jobs",
    "embed_jobs",
    "brief_jobs",
    "span_embed_jobs",
    "session_summaries",
    "project_briefs",
    "session_embeddings",
    "span_embeddings",
)
_LEGACY_CONTROL_PLANE_MEMORY_TABLES = ("live_recap_jobs", "live_session_recaps")


@memory_cmd.command(name="purge-legacy")
@click.option("--apply", is_flag=True, help="Drop the tables. Default is dry-run.")
@click.pass_context
def memory_purge_legacy_cmd(ctx: click.Context, apply: bool) -> None:
    """Drop the retired DuckDB memory queues and derived tables.

    Run once after `memory requeue` has refilled PostgreSQL. Dry-run lists
    what exists and how many rows each holds.
    """
    cfg = _resolve_config(ctx.obj["config_path"])
    _require_memory_store(cfg)
    mode = "apply" if apply else "dry-run"
    click.echo(f"memory purge-legacy ({mode})")
    targets: list[tuple[str, Path, tuple[str, ...]]] = [
        ("analytical", cfg.duckdb_path, _LEGACY_MEMORY_TABLES)
    ]
    control_path = control_plane_path(cfg.duckdb_path)
    if not memory_store_available(cfg.duckdb_path) and control_path.exists():
        targets.append(
            ("control_plane", control_path, _LEGACY_CONTROL_PLANE_MEMORY_TABLES)
        )
    for label, path, tables in targets:
        if not path.exists():
            continue
        con = (
            open_duckdb_connection(path, read_only=not apply, role="diagnostic")
            if label == "analytical"
            else duckdb.connect(str(path), read_only=not apply)
        )
        try:
            existing = {
                row[0]
                for row in con.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_type = 'BASE TABLE'"
                ).fetchall()
            }
            for table in tables:
                if table not in existing:
                    continue
                rows = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                if apply:
                    con.execute(f"DROP TABLE {table}")
                verb = "dropped" if apply else "would drop"
                click.echo(f"  {label}.{table}: {verb} ({rows} rows)")
        finally:
            con.close()


@main.command()
@click.option(
    "--control-store",
    type=click.Choice(["postgres", "duckdb"], case_sensitive=False),
    default="postgres",
    show_default=True,
    help="Central control-store backend for the generated config.",
)
@click.pass_context
def init(ctx: click.Context, control_store: str) -> None:
    """Write a default config file at --config (defaults to ~/.drover/config.toml)."""
    p = Path(ctx.obj["config_path"]) if ctx.obj["config_path"] else _DEFAULT_CONFIG_PATH
    if p.exists():
        click.echo(f"config already exists: {p}", err=True)
        sys.exit(1)
    p.parent.mkdir(parents=True, exist_ok=True)
    home = os.path.expanduser("~")
    default_agent_id = os.uname().nodename.split(".")[0] + "-agent"
    selected_store = control_store.lower()
    p.write_text(
        _DEFAULT_CONFIG_TEMPLATE.format(
            home=home,
            default_agent_id=default_agent_id,
            control_store_backend=selected_store,
            control_store_dsn_env=(
                "DROVER_CONTROL_DSN" if selected_store == "postgres" else ""
            ),
        )
    )
    click.echo(f"wrote {p}")
    if selected_store == "postgres":
        click.echo(
            "Next: export DROVER_CONTROL_DSN, then run "
            f"drover-server --config {p} control-store init"
        )


@main.command()
@click.pass_context
def status(ctx: click.Context) -> None:
    """Print effective config and table row counts."""
    cfg = _resolve_config(ctx.obj["config_path"])
    _bootstrap_if_missing(cfg)

    click.echo(textwrap.dedent(f"""\
        drover-server status
        ===================
        incoming_dir : {cfg.incoming_dir}
        parquet_dir  : {cfg.parquet_dir}
        duckdb_path  : {cfg.duckdb_path}
        control_plane_duckdb_path : {control_plane_path(cfg.duckdb_path)}
        spans_enabled  : {str(cfg.spans_enabled).lower()}
        otlp_grpc_port : {cfg.otlp_grpc_port if cfg.spans_enabled else "disabled"}
        mcp_http_port  : {cfg.mcp_http_port}
        metrics_http_port : {cfg.metrics_http_port}
        agent_id     : {cfg.agent_id}
        principal_id : {cfg.principal_id}
    """))

    with _diagnostic_db_path(cfg.duckdb_path) as db_path:
        con = open_duckdb_connection(db_path, read_only=True, role="diagnostic")
        try:
            for t in EXPECTED_TABLES:
                try:
                    n = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                except duckdb.Error as e:
                    n = f"error: {e}"
                click.echo(f"  {t:20s} {n}")
            views = ("agent_events", "spans", "pr_events", "routing")
            if not cfg.spans_enabled:
                views = tuple(v for v in views if v != "spans")
            for v in views:
                try:
                    n = con.execute(f"SELECT count(*) FROM {v}").fetchone()[0]
                except duckdb.Error as e:
                    n = f"error: {e}"
                click.echo(f"  {v:20s} {n}")
        finally:
            con.close()

    # Counted separately because they live in a separate database (#95).
    try:
        with control_plane_connection(cfg.duckdb_path) as con:
            for t in CONTROL_PLANE_TABLES:
                try:
                    n = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                except duckdb.Error as e:
                    n = f"error: {e}"
                click.echo(f"  {t:20s} {n}")
    except duckdb.Error as exc:
        click.echo(f"  control plane        error: {exc}")

    # Derived memory lives in the PostgreSQL control store (#480).
    if not memory_store_available(cfg.duckdb_path):
        click.echo(
            "  session_summaries    unavailable (requires control_store.backend = 'postgres')"
        )
        return
    try:
        counts = MemoryRepository(cfg.duckdb_path).counts()
    except Exception as exc:  # noqa: BLE001 - status reports, never raises
        click.echo(f"  memory store         error: {exc}")
        return
    for name, n in counts.items():
        click.echo(f"  {name:20s} {n}")


@main.command(name="export-bundle")
@click.option(
    "--repo-owner",
    default=None,
    help="Repository owner for task-scoped export (required unless --task-id missing).",
)
@click.option(
    "--repo-name",
    default=None,
    help="Repository name for task-scoped export (required unless --task-id missing).",
)
@click.option(
    "--branch", default=None, help="Repository branch for task-scoped export."
)
@click.option(
    "--task-id",
    default=None,
    help="16-char task hash. If omitted, computed from repo_owner/repo_name/branch.",
)
@click.option(
    "--session-id",
    default=None,
    help="Build a session-focused export for this session.",
)
@click.option(
    "--max-summaries",
    default=3,
    show_default=True,
    type=click.IntRange(min=1),
    help="How many summaries to include for task-scoped output.",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["markdown", "yaml"]),
    default="markdown",
    show_default=True,
)
@click.option(
    "--with-events",
    is_flag=True,
    help="Include session replay events when exporting a session ID.",
)
@click.option(
    "--session-events",
    default=30,
    type=click.IntRange(min=1),
    show_default=True,
    help="How many events to include when --with-events is set.",
)
@click.option(
    "--output",
    "output_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Optional output path. Defaults to stdout.",
)
@click.pass_context
def export_bundle_cmd(
    ctx: click.Context,
    repo_owner: Optional[str],
    repo_name: Optional[str],
    branch: Optional[str],
    task_id: Optional[str],
    session_id: Optional[str],
    max_summaries: int,
    output_format: str,
    with_events: bool,
    session_events: int,
    output_path: Optional[Path],
) -> None:
    """Export markdown or YAML handoff bundles for a task or session."""
    if not session_id and not task_id and not (repo_owner and repo_name):
        raise click.ClickException(
            "either --session-id or one of: --task-id | (--repo-owner and --repo-name)"
        )

    cfg = _resolve_config(ctx.obj["config_path"])
    bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)

    if session_id:
        bundle = _build_session_bundle(
            duckdb_path=cfg.duckdb_path,
            session_id=session_id,
            with_events=with_events,
            session_events=session_events,
            max_summaries=max_summaries,
        )
    else:
        if not repo_owner or not repo_name:
            raise click.ClickException(
                "--repo-owner and --repo-name are required when --session-id is not set"
            )
        bundle = _build_task_bundle(
            duckdb_path=cfg.duckdb_path,
            repo_owner=repo_owner,
            repo_name=repo_name,
            branch=branch,
            task_id=task_id,
            max_summaries=max_summaries,
        )

    if output_format == "yaml":
        text = _yaml_dump(bundle)
    else:
        text = _format_bundle_markdown(bundle)

    if output_path is None:
        click.echo(text)
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(text)
        click.echo(f"wrote {output_path}")


def _run_api_role(
    *,
    cfg: DroverConfig,
    config_path: Path,
    metrics_host: str,
    analytics_failure: str | None = None,
) -> None:
    """Run the public/control role without opening any analytical resource."""
    bootstrap_control_plane_store(cfg.duckdb_path)
    require_control_store_ready(cfg.duckdb_path)
    consent = CentralContentConsent(cfg.duckdb_path, legacy_config_path=config_path)
    # An existing file can be migrated once. Missing or malformed state is
    # inserted disabled, so separating roles never expands content consent.
    consent.initialize(cfg.advisory_content)
    auth = load_auth(cfg)
    _configure_push(cfg, auth, lambda: consent.state().heartbeat())
    stop = threading.Event()
    boundary = AnalyticsBoundaryClient(
        cfg.analytics_boundary,
        token=(
            ""
            if analytics_failure
            else os.environ.get(cfg.analytics_boundary.api_to_worker_token_env, "")
        ),
    )
    collector = MetricsCollector(
        duckdb_path=cfg.duckdb_path,
        incoming_dir=cfg.incoming_dir,
        summarizer_report={},
        api_token=auth.api_token if auth.enabled else "",
        work_coordinator_continuity_secret=os.environ.get(
            "DROVER_WORK_COORDINATOR_CONTINUITY_SECRET", ""
        ).strip(),
        lifecycle_config=cfg.lifecycle,
        favorite_cwds=cfg.harness_favorite_cwds,
        content_consent_reader=lambda: consent.state().heartbeat(),
        include_analytical_readiness=False,
        exporter_health=(
            (lambda: {"state": "unavailable", "detail": analytics_failure})
            if analytics_failure
            else boundary.health_report
        ),
        archive_resolver=boundary,
        archive_resolver_factory=boundary.page_resolver,
    )
    from drover.server.harness.lifecycle_report import start_reporter

    start_reporter(collector, stop)
    from drover.server.work_queue.reconciler import start_shadow_reconciler

    # Recovery keeps auth and control reachable, without admitting background
    # work whose analytical prerequisites have not passed.
    if analytics_failure is None:
        start_shadow_reconciler(collector, cfg.work_queue, stop, auth=auth)
        from drover.server.work_queue.runtime import (
            start_github_webhook_worker,
            start_idle_undeclared_worker,
            start_queue_execution_worker,
            start_work_item_event_worker,
            start_work_item_rule_worker,
            start_work_service,
        )

        start_work_service(collector, cfg.work_queue)
        start_work_item_event_worker(collector, cfg.work_queue, stop)
        start_github_webhook_worker(collector, cfg.work_queue, stop)
        start_work_item_rule_worker(collector, cfg.work_queue, stop)
        start_queue_execution_worker(collector, cfg.work_queue, stop)
        start_idle_undeclared_worker(
            collector, cfg.work_queue, stop, credential_store=auth.credentials
        )
    if cfg.update_enabled and analytics_failure is None:
        planner = UpdatePlanner(
            cfg, RuntimeLayout(config_home(), root=cfg.update_runtime_root)
        )
        collector.update_planner = planner
        _start_update_checker(planner, cfg, stop)
    pairing = PairingCodes()
    # A bind address that is not there yet (a VPN that is down) is retried in
    # the background rather than exiting into a launchd restart loop (#457).
    metrics_server = start_resilient_metrics_server(
        host=metrics_host,
        port=cfg.metrics_http_port,
        collector=collector,
        auth=auth,
        pairing=pairing,
        analytics_boundary=boundary,
        host_data_bridge_token=os.environ.get(
            cfg.analytics_boundary.worker_to_api_token_env, ""
        ),
    )

    def _on_signal(signum, _frame):
        log.info("received signal %d; shutting down", signum)
        stop.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    try:
        stop.wait()
    finally:
        metrics_server.shutdown()
        metrics_server.server_close()
        close_control_plane_connections()


def _worker_archive_payload_resolver(
    cfg: DroverConfig,
) -> LocalVerifiedArchiveResolver | None:
    """Return a local verifier only for the analytics-capable roles.

    The manifest query is its own short pooled control window; the resolver
    then opens archive bytes after that connection has been returned.  The
    API role never calls this helper, so it cannot fall back to direct lake
    access during a worker outage.
    """
    if cfg.control_store.backend != "postgres":
        return None

    def manifest_reader() -> set[str]:
        with control_plane_connection(cfg.duckdb_path) as control:
            return {batch.batch_id for batch in published_batches(control)}

    return LocalVerifiedArchiveResolver(cfg.parquet_dir, manifest_reader)


def _analytics_worker_health(
    exporter: ControlOutboxExporter | None,
) -> dict[str, Any]:
    """Expose export lag separately from API control readiness."""
    if exporter is None:
        return {"state": "degraded", "outbox": {"enabled": False}}
    health = exporter.health()
    if "running" in health:
        return {
            "state": "ok" if health["state"] == "ok" else "degraded",
            "exporter": health,
        }
    oldest = health.get("oldest_outstanding_at")
    outbox = {
        key: health.get(key)
        for key in (
            "enabled",
            "pending",
            "claimed",
            "published_unacknowledged",
            "retention_pruned",
            "retention_verification_failed",
            "last_error",
        )
    }
    outbox["oldest_outstanding_at"] = (
        oldest.isoformat() if isinstance(oldest, datetime) else None
    )
    return {"state": "degraded" if health.get("last_error") else "ok", "outbox": outbox}


@contextmanager
def _startup_phase(name: str):
    """Emit phase names and elapsed time without exception/query payloads."""
    started = time.monotonic()
    identity = (
        f"pid={os.getpid()} runtime={sys.executable!r} version={drover.__version__}"
    )
    log.info("startup phase %s starting (%s)", name, identity)
    try:
        yield
    except Exception as exc:
        log.error(
            "startup phase %s failed after %.3fs (%s; %s)",
            name,
            time.monotonic() - started,
            type(exc).__name__,
            identity,
        )
        raise
    else:
        from drover.server.process_memory import memory_note

        log.info(
            "startup phase %s completed in %.3fs (%s; %s)",
            name,
            time.monotonic() - started,
            identity,
            memory_note(),
        )


@main.command()
@click.option(
    "--role",
    type=click.Choice(["all", "api", "analytics"], case_sensitive=False),
    default=None,
    help="Runtime role. Defaults to [runtime] role, then legacy all-in-one mode.",
)
@click.option("--no-otlp", is_flag=True, help="Skip starting the OTLP gRPC receiver")
@click.option(
    "--otlp-host",
    default="127.0.0.1",
    show_default=True,
    help="OTLP bind host (set explicitly for a trusted private network)",
)
@click.option("--no-mcp", is_flag=True, help="Skip starting the MCP HTTP server")
@click.option(
    "--mcp-host",
    default="127.0.0.1",
    show_default=True,
    help="MCP HTTP bind host (set explicitly for a trusted private network)",
)
@click.option(
    "--no-metrics", is_flag=True, help="Skip starting the metrics HTTP server"
)
@click.option(
    "--metrics-host",
    default=None,
    help=(
        "Cockpit/metrics HTTP bind host. Overrides [server] metrics_host in "
        "config.toml, which defaults to 127.0.0.1."
    ),
)
@click.option(
    "--no-summarizer", is_flag=True, help="Skip starting the summarizer worker"
)
@click.option(
    "--no-briefs", is_flag=True, help="Skip starting the project-brief worker"
)
@click.option(
    "--no-embeddings", is_flag=True, help="Skip starting the embeddings worker"
)
@click.pass_context
def run(
    ctx: click.Context,
    role: str | None,
    no_otlp: bool,
    otlp_host: str,
    no_mcp: bool,
    mcp_host: str,
    no_metrics: bool,
    metrics_host: Optional[str],
    no_summarizer: bool,
    no_briefs: bool,
    no_embeddings: bool,
) -> None:
    """Run the selected all, API, or analytics role in the foreground."""
    _register_stack_dump()
    with _startup_phase("resolve_startup_config"):
        cfg = _resolve_config(ctx.obj["config_path"], validate_analytics=False)
    from drover.server.process_memory import configure_memory_guard

    configure_memory_guard(cfg.memory)
    footprint_watchdog = FootprintWatchdog()
    footprint_watchdog.start()
    startup_footprint_sampler = StartupFootprintSampler()
    startup_footprint_sampler.start()
    runtime_config_path = (
        Path(ctx.obj["config_path"]) if ctx.obj["config_path"] else _DEFAULT_CONFIG_PATH
    )
    selected_role = (role or cfg.runtime.role).lower()
    if selected_role != "all" and cfg.control_store.backend != "postgres":
        raise click.ClickException(
            "--role api or analytics requires [control_store] backend = 'postgres'"
        )
    if (
        selected_role == "analytics"
        and not os.environ.get(
            cfg.analytics_boundary.api_to_worker_token_env, ""
        ).strip()
    ):
        raise click.ClickException(
            "--role analytics requires "
            f"{cfg.analytics_boundary.api_to_worker_token_env}"
        )
    if (
        selected_role == "analytics"
        and not os.environ.get(
            cfg.analytics_boundary.worker_to_api_token_env, ""
        ).strip()
    ):
        raise click.ClickException(
            "--role analytics requires "
            f"{cfg.analytics_boundary.worker_to_api_token_env}"
        )
    if selected_role == "api":
        ignored = [
            name
            for name, present in {
                "--no-otlp": no_otlp,
                "--no-mcp": no_mcp,
                "--no-summarizer": no_summarizer,
                "--no-briefs": no_briefs,
                "--no-embeddings": no_embeddings,
            }.items()
            if present
        ]
        if ignored or no_metrics:
            flags = ", ".join([*ignored, *(["--no-metrics"] if no_metrics else [])])
            raise click.UsageError(f"{flags} does not apply to --role api")
        api_metrics_host = metrics_host or cfg.server_metrics_host
        _run_api_role(
            cfg=cfg, config_path=runtime_config_path, metrics_host=api_metrics_host
        )
        return
    if selected_role == "analytics" and (no_metrics or metrics_host is not None):
        raise click.UsageError(
            "--no-metrics and --metrics-host do not apply to --role analytics"
        )
    if cfg.analytics.backend == "ducklake":
        from drover.server.lake.runtime import LakeError
        from drover.server.lake.serving import (
            check_selected,
            configure_analytics,
            validate_startup_config,
        )

        try:
            with _startup_phase("preflight_ducklake_serving"):
                # Resolution deliberately skips analytics for the no-touch API
                # role. Register here before checking: an unregistered path
                # otherwise selects the legacy backend and silently skips proof.
                configure_analytics(cfg.duckdb_path, cfg.analytics)
                validate_startup_config(cfg.analytics)
                check_selected(cfg.duckdb_path)
        except LakeError as exc:
            if selected_role != "all" or cfg.control_store.backend != "postgres":
                raise
            # Reuse the tested split-role boundary. An empty boundary token
            # forbids proxy reads and archived-content fallback, even if a
            # stale local analytics worker is still listening. No lake worker
            # or exporter starts in this explicitly degraded control runtime.
            log.error(
                "analytics unavailable (%s); starting recovery control API", exc.code
            )
            _run_api_role(
                cfg=cfg,
                config_path=runtime_config_path,
                metrics_host=metrics_host or cfg.server_metrics_host,
                analytics_failure=exc.code,
            )
            return
    # Bring up durable tables/control state first, but do not bind the
    # historical Parquet views yet. DuckDB resolves read_parquet(...,
    # union_by_name=true) metadata while creating those views; on a degraded
    # external SSD that blocked all-role startup for >10 minutes before MCP or
    # OTLP could bind. The analytical views are finalized after the network
    # surfaces are listening.
    from drover.server.lake.writer_gate import activate_retirement

    if cfg.analytics.retire_legacy_writers:
        # Existing PG and a fully verified catalog are prerequisites; startup
        # does not rebuild or migrate either store.
        with _startup_phase("activate_legacy_writer_retirement"):
            require_control_store_ready(cfg.duckdb_path)
            activate_retirement(cfg.duckdb_path)
        # DuckLake serving work is disposable, but the advisory ledger still
        # has short, in-process windows against the analytical database.  If
        # the last one closes, DuckDB tears down the instance and checkpoints
        # the whole legacy store.  On the Studio that happened repeatedly at
        # startup, creating the multi-GiB native spike.  This hub owns the
        # retired analytical file exclusively, so retain one bounded handle
        # for its lifetime; the normal shutdown path releases it last.
        with _startup_phase("pin_retired_analytical_connection"):
            pin_analytical_connection(cfg.duckdb_path, enabled=True)
    else:
        with _startup_phase("pin_analytical_connection"):
            # DuckLake serving and legacy-writer retirement are independent.
            # Even before retirement, provider refresh enqueues advisory jobs
            # in this file. Keep those short windows from repeatedly closing
            # the last handle and checkpointing the whole legacy store (#702).
            pin_analytical_connection(
                cfg.duckdb_path,
                enabled=True if cfg.analytics.backend == "ducklake" else None,
            )
        with _startup_phase("bootstrap_catalog_and_control_store"):
            bootstrap(
                parquet_dir=cfg.parquet_dir,
                duckdb_path=cfg.duckdb_path,
                bind_parquet_views=False,
            )
    central_consent: CentralContentConsent | None = None
    if cfg.control_store.backend == "postgres":
        with _startup_phase("require_control_store_ready"):
            require_control_store_ready(cfg.duckdb_path)
        with _startup_phase("initialize_central_consent"):
            central_consent = CentralContentConsent(
                cfg.duckdb_path, legacy_config_path=runtime_config_path
            )
            central_consent.initialize(cfg.advisory_content)
    if cfg.analytics.backend == "ducklake":
        # Validate the selected serving catalog before any watcher or worker
        # can start. A bad cutover config is a startup failure, never a read
        # fallback to the legacy analytical store.
        with _startup_phase("validate_ducklake_serving"):
            from drover.server.lake.runtime import LakeError
            from drover.server.lake.serving import check_selected

            try:
                check_selected(cfg.duckdb_path)
            except LakeError as exc:
                if exc.code == "lake_verification_file_limit":
                    env_name = (
                        cfg.analytics.maintenance_dsn_env
                        or "<catalog-admin-dsn-environment-variable>"
                    )
                    log.error(
                        "DuckLake referenced-file limit exceeded; compact before restart: "
                        "drover-server lake compact --data-root %s --catalog-dsn-env %s "
                        "--i-have-a-backup",
                        cfg.analytics.data_root,
                        env_name,
                    )
                raise
    host_bridge = (
        HostDataBridgeClient(
            cfg.analytics_boundary,
            token=os.environ.get(cfg.analytics_boundary.worker_to_api_token_env, ""),
        )
        if selected_role == "analytics"
        else None
    )
    with _startup_phase("build_worker_archive_resolver"):
        worker_archive_resolver = _worker_archive_payload_resolver(cfg)
    # After bootstrap, which is what creates and migrates the control-plane
    # store, and before any worker starts, so the one moment the control plane
    # touches a connect lock is a moment when nothing is scanning. Pins the
    # control-plane store, not the lakehouse. Off by default -- it would hold
    # DuckDB's file lock against a co-resident harnessd, which shares that
    # store -- and db.py logs which way it went. The lock split and the
    # separate database in control_plane_connection apply regardless (#95).
    # A WAL left by checkpoints that failed is folded in first, under its own
    # higher limit, so the pin (or the first window) does not start by
    # replaying and failing it again. Failure is recorded for /readyz.
    with _startup_phase("startup_control_plane_checkpoint"):
        startup_control_plane_checkpoint(cfg.duckdb_path)
    with _startup_phase("pin_control_plane_connection"):
        pin_control_plane_connection(cfg.duckdb_path)
    # Snapshot copies are only cleaned up when a process exits gracefully, and a
    # hub that is killed or restarted by launchd does not. They accumulated
    # across every restart until the volume ran out (#171), so startup is where
    # the previous process's leavings get collected. Anything recent belongs to
    # a co-resident process still using it and is left alone.
    with _startup_phase("sweep_orphaned_snapshot_scratch"):
        sweep_orphaned_snapshot_scratch(cfg.duckdb_path)

    # An explicit --metrics-host wins; otherwise the bind comes from
    # [server] metrics_host in config.toml. Keeping it in config matters
    # because a service unit's argv is one regenerated unit away from
    # silently reverting the server to loopback, and that failure is
    # invisible until the app stops loading any screen.
    if metrics_host is None:
        metrics_host = cfg.server_metrics_host
    log.info("cockpit HTTP binding to %s:%s", metrics_host, cfg.metrics_http_port)

    stop = threading.Event()

    watcher = IncomingWatcher(
        incoming_dir=cfg.incoming_dir,
        parquet_dir=cfg.parquet_dir,
        duckdb_path=cfg.duckdb_path,
        # The setting has existed since the beginning; until now nothing read
        # it, and the audit copies grew without bound (9.7GB on this hub).
        retention_days=cfg.processed_retention_days,
        receipt_retention_days=cfg.receipt_retention_days,
        advisory_occurrence_retention_days=cfg.advisory_occurrence_retention_days,
    )
    with _startup_phase("watcher_start_and_backlog"):
        watcher.start()

    # PostgreSQL events become analytical input only through the durable
    # manifest relation.  This starts after bootstrap and before derived jobs,
    # so a worker can resume a published-but-unacknowledged batch before any
    # analytical reader observes the next pass.
    outbox_exporter: ControlOutboxExporter | None = None
    if cfg.control_store.backend == "postgres" or cfg.analytics.backend == "legacy":
        try:
            with _startup_phase("start_control_outbox_exporter"):
                from drover.server.lake.lifecycle import selected_exporter

                outbox_exporter = selected_exporter(cfg)
                if outbox_exporter is None:
                    log.info("DuckLake exporter disabled until explicit activation")
                else:
                    outbox_exporter.start(shutdown_event=stop)
                    log.info("control outbox exporter ready")
        except Exception:  # noqa: BLE001 - legacy export remains best effort
            log.exception("control outbox exporter failed to start")
            outbox_exporter = None
            if cfg.analytics.backend == "ducklake":
                raise

    # One gate per process, shared by the foreground cockpit build and every
    # background analytical pass (#331).
    analytics_gate = AnalyticalMaintenanceGate()
    lake_compactor = None
    if cfg.analytics.backend == "ducklake":
        from drover.server.lake.maintenance import (
            CompactionPolicy,
            LakeCompactionScheduler,
        )
        from drover.server.lake.serving import lake_spec

        planned_stop_store = PlannedStopStore(runtime_config_path.parent)

        def _exporter_backlog_high() -> bool:
            if outbox_exporter is None:
                return True
            try:
                return outbox_exporter.health().get("state") != "ok"
            except Exception:  # noqa: BLE001 - maintenance must stand aside
                return True

        lake_compactor = LakeCompactionScheduler(
            reader_spec=lake_spec(cfg.analytics),
            maintenance_dsn_env=cfg.analytics.maintenance_dsn_env,
            policy=CompactionPolicy(
                soft_file_limit=cfg.analytics.auto_compaction_soft_file_limit,
                daily_window_hour=cfg.analytics.auto_compaction_daily_window_hour,
            ),
            max_runtime_seconds=cfg.analytics.auto_compaction_max_runtime_seconds,
            maintenance_admission=MaintenanceAdmission(analytics_gate),
            exporter_pause=(
                outbox_exporter.pause_for_maintenance if outbox_exporter else None
            ),
            planned_stop_active=lambda: valid_marker(planned_stop_store.read()),
            exporter_backlog_high=_exporter_backlog_high,
        )
        lake_compactor.refresh_health()

        def _run_lake_compaction() -> None:
            while not stop.is_set():
                try:
                    lake_compactor.tick()
                except Exception:  # noqa: BLE001 - next quiet tick may recover
                    log.exception("scheduled DuckLake compaction failed")
                stop.wait(60)

        threading.Thread(
            target=_run_lake_compaction,
            name="ducklake-compaction",
            daemon=True,
        ).start()
    advisory_worker: AdvisoryWorker | None = None
    # Before any analyzer is built or fact read: decides whether advisory
    # loaders may touch span Parquet at all (#473).
    advisory_span_facts.configure(cfg.spans_enabled)
    try:
        advisory_analyzers = operational_analyzers()
        advisory_scheduler = AdvisoryScheduler(
            duckdb_path=cfg.duckdb_path,
            analyzer_ids=(item.analyzer_id for item in advisory_analyzers),
            full_review_interval_seconds=cfg.advisory_full_review_interval_seconds,
            source_version_factory=lambda analyzer_id, target_id: operational_snapshot_source_version(
                cfg.duckdb_path, analyzer_id, target_id, isolated_snapshots=True
            ),
        )
        advisory_worker = AdvisoryWorker(
            duckdb_path=cfg.duckdb_path,
            maintenance_gate=analytics_gate,
            repository=AdvisoryRepository(cfg.duckdb_path),
            isolated_snapshots=True,
            snapshot_factory=lambda analyzer_id, target_id, source_version: load_operational_snapshot(
                cfg.duckdb_path, analyzer_id, target_id, source_version
            ),
        )
        with _startup_phase("start_advisory_worker"):
            advisory_worker.start(
                analyzers=advisory_analyzers,
                scheduler=advisory_scheduler,
                shutdown_event=stop,
                poll_interval_seconds=cfg.advisory_poll_interval_seconds,
            )
        log.info(
            "advisory worker ready (full_review_interval=%.0fs)",
            cfg.advisory_full_review_interval_seconds,
        )
    except Exception:  # noqa: BLE001
        log.exception("advisory worker failed to start; continuing without it")
        advisory_worker = None

    # Summarise event partitions in the background, one connection per day.
    # Bootstrap does at most one day because it holds the write connection and
    # cannot reconnect underneath itself; this finishes the rest. Reads fall back
    # to scanning any day that is not summarised yet, so a hub is correct from
    # the first second and merely gets faster as this proceeds.
    #
    # Only when the cockpit is actually being served: these summaries exist to
    # keep its activity query off the raw partitions, and a run without the
    # metrics server has nothing to make faster.
    if not no_metrics:

        threading.Thread(
            target=_backfill_day_summaries,
            args=(cfg.duckdb_path, analytics_gate, stop),
            name="agent-event-day-summary",
            daemon=True,
        ).start()

    usage_rollup: UsageRollupWorker | None = None
    try:
        usage_rollup = UsageRollupWorker(
            duckdb_path=cfg.duckdb_path,
            archive_resolver=worker_archive_resolver,
        )
        with _startup_phase("start_usage_rollup"):
            usage_rollup.start()
        log.info(
            "usage rollup worker ready (interval=%.0fs)", usage_rollup.poll_interval_s
        )
    except Exception:  # noqa: BLE001
        log.exception("usage rollup worker failed to start; continuing without it")
        usage_rollup = None

    native_usage_rollup: NativeUsageRollupWorker | None = None
    try:
        native_usage_rollup = NativeUsageRollupWorker(
            duckdb_path=cfg.duckdb_path, maintenance_gate=analytics_gate
        )
        with _startup_phase("start_native_usage_rollup"):
            native_usage_rollup.start()
        log.info(
            "native usage rollup worker ready (interval=%.0fs)",
            native_usage_rollup.poll_interval_s,
        )
    except Exception:  # noqa: BLE001
        log.exception(
            "native usage rollup worker failed to start; continuing without it"
        )
        native_usage_rollup = None

    receiver: OTLPReceiver | None = None
    if not cfg.spans_enabled:
        # Optional integration (#473): nothing core depends on spans, so the
        # receiver only binds when [telemetry] spans_enabled = true.
        log.info("OTLP receiver disabled ([telemetry] spans_enabled = false)")
    elif not no_otlp:
        try:
            receiver = OTLPReceiver(
                host=otlp_host,
                port=cfg.otlp_grpc_port,
                parquet_dir=cfg.parquet_dir,
                duckdb_path=cfg.duckdb_path,
            )
            receiver.start()
        except Exception:  # noqa: BLE001
            log.exception("OTLP receiver failed to start; continuing with watcher only")
            receiver = None

    metrics_collector: MetricsCollector | None = None
    provider_usage = ProviderUsageService(
        duckdb_path=cfg.duckdb_path,
        parquet_dir=cfg.parquet_dir,
        freshness_threshold_seconds=cfg.provider_freshness_threshold_seconds,
    )

    def fetch_provider_usage(host):
        if host_bridge is not None:
            return host_bridge.fetch_provider_usage(host.host_id)
        if metrics_collector is None:
            raise RuntimeError("unavailable")
        return metrics_collector.fetch_harness_provider_usage(host)

    mcp_thread: threading.Thread | None = None
    if not no_mcp:
        try:
            mcp_backend_cfg = SummarizerBackendConfig.from_runtime(
                api_model=cfg.summarizer_api_model,
                backend_policy=cfg.summarizer_backend_policy,
                harness_model=cfg.summarizer_harness_model,
                local_model=cfg.summarizer_local_model,
                local_ollama_url=cfg.summarizer_local_ollama_url or None,
                gpu_relay_url=cfg.summarizer_gpu_relay_url or None,
                gpu_ollama_url=cfg.summarizer_gpu_ollama_url or None,
                wake_timeout_s=cfg.summarizer_wake_timeout_s,
            )
            mcp = _build_runtime_mcp_server(
                cfg=cfg,
                host=mcp_host,
                backend_config=mcp_backend_cfg,
                provider_usage=provider_usage,
                provider_fetch=fetch_provider_usage,
            )

            def _run_mcp() -> None:
                try:
                    mcp.run(transport="streamable-http")
                except Exception:  # noqa: BLE001
                    log.exception("MCP server thread crashed")

            mcp_thread = threading.Thread(
                target=_run_mcp, name="drover-mcp", daemon=True
            )
            mcp_thread.start()
            log.info("MCP server starting on %s:%d", mcp_host, cfg.mcp_http_port)
        except Exception:  # noqa: BLE001
            log.exception("MCP server failed to start; continuing without it")
            mcp_thread = None

    def _finish_analytical_bootstrap() -> None:
        with activity("analytical_bootstrap", kind="background"):
            try:
                if not _bind_legacy_parquet_views(cfg):
                    return
                from drover.server.process_memory import memory_note

                # Legacy startup may bind broad parquet globs. Record its physical
                # footprint cost where this path is still selected.
                log.info("analytical Parquet views ready (%s)", memory_note())
            except Exception:  # noqa: BLE001
                log.exception("analytical Parquet view bootstrap failed")

    threading.Thread(
        target=_finish_analytical_bootstrap,
        name="analytical-bootstrap",
        daemon=True,
    ).start()

    metrics_server = None
    provider_refresh: ProviderRefreshLoop | None = None
    with _startup_phase("embeddings_configuration"):
        embeddings_state = _embeddings_state(cfg, enabled=not no_embeddings)
    config_path = (
        Path(ctx.obj["config_path"]) if ctx.obj["config_path"] else _DEFAULT_CONFIG_PATH
    )

    def push_content_consent_state():
        if central_consent is not None:
            return central_consent.state().heartbeat()
        return InsightsService(
            cfg.duckdb_path,
            config_path=config_path,
            isolated_snapshots=True,
        ).content_consent_state()

    if not no_metrics and cfg.metrics_http_port > 0:
        try:
            with _startup_phase("load_metrics_auth"):
                auth = load_auth(cfg)
            # Register the push sender before the HTTP surface starts taking
            # harness events, so the first awaiting transition after boot is
            # already deliverable.
            with _startup_phase("configure_metrics_push"):
                _configure_push(cfg, auth, push_content_consent_state)
            with _startup_phase("construct_metrics_services"):
                metrics_collector = MetricsCollector(
                    duckdb_path=cfg.duckdb_path,
                    incoming_dir=cfg.incoming_dir,
                    summarizer_report=summarize_backend_auth(
                        backend_policy=cfg.summarizer_backend_policy,
                        api_model=cfg.summarizer_api_model,
                        harness_model=cfg.summarizer_harness_model,
                        local_model=cfg.summarizer_local_model,
                        local_ollama_url=cfg.summarizer_local_ollama_url or None,
                        gpu_relay_url=cfg.summarizer_gpu_relay_url or None,
                        gpu_ollama_url=cfg.summarizer_gpu_ollama_url or None,
                    ),
                    exporter_health=(
                        outbox_exporter.health
                        if cfg.analytics.backend == "ducklake" and outbox_exporter
                        else None
                    ),
                    lake_health=lake_compactor.health if lake_compactor else None,
                    embeddings_state=embeddings_state,
                    api_token=auth.api_token if auth.enabled else "",
                    work_coordinator_continuity_secret=os.environ.get(
                        "DROVER_WORK_COORDINATOR_CONTINUITY_SECRET", ""
                    ).strip(),
                    lifecycle_config=cfg.lifecycle,
                    favorite_cwds=cfg.harness_favorite_cwds,
                    advisory_service=InsightsService(
                        cfg.duckdb_path,
                        config_path=config_path,
                        central_consent=central_consent,
                        isolated_snapshots=True,
                    ),
                    content_consent_propagator=(
                        (
                            lambda enabled, epoch: host_bridge.propagate_content_consent(
                                enabled=enabled, epoch=epoch
                            )
                        )
                        if host_bridge is not None
                        else None
                    ),
                    archive_resolver=worker_archive_resolver,
                )
                metrics_collector.spans_enabled = cfg.spans_enabled
                metrics_collector.cockpit_service = CockpitService(
                    duckdb_path=cfg.duckdb_path,
                    provider_usage=provider_usage,
                    maintenance_gate=analytics_gate,
                    spans_enabled=cfg.spans_enabled,
                )
                # The first cockpit request after a restart pays to open DuckDB and
                # read the parquet views' metadata: measured at 15.6s cold against
                # 3.9-5.3s warm, and the iOS client abandons the whole response at
                # 15s. Whoever asks first should not be the one paying that, so the
                # server pays it itself, off the request path.
                _warm_cockpit(metrics_collector.cockpit_service)
                # Pairing codes live only in this process's memory, which is why
                # `drover-server pair` reaches the hub over loopback rather than
                # minting in-process. A restart invalidates outstanding codes.
                pairing = PairingCodes()

            from drover.server.harness.lifecycle_report import start_reporter

            if selected_role != "analytics":
                start_reporter(metrics_collector, stop)
                from drover.server.work_queue.reconciler import start_shadow_reconciler

                start_shadow_reconciler(
                    metrics_collector, cfg.work_queue, stop, auth=auth
                )
                from drover.server.work_queue.runtime import (
                    start_github_webhook_worker,
                    start_idle_undeclared_worker,
                    start_queue_execution_worker,
                    start_work_item_event_worker,
                    start_work_item_rule_worker,
                    start_work_service,
                )

                start_work_service(metrics_collector, cfg.work_queue)
                start_work_item_event_worker(metrics_collector, cfg.work_queue, stop)
                start_github_webhook_worker(metrics_collector, cfg.work_queue, stop)
                start_work_item_rule_worker(metrics_collector, cfg.work_queue, stop)
                start_queue_execution_worker(metrics_collector, cfg.work_queue, stop)
                start_idle_undeclared_worker(
                    metrics_collector,
                    cfg.work_queue,
                    stop,
                    credential_store=auth.credentials,
                )
            # The hub decides what the fleet converges on and publishes it on
            # the heartbeat every harnessd already sends. Attached to the
            # collector rather than threaded through, because the only thing
            # that reads it is the registration response.
            if cfg.update_enabled:
                planner = UpdatePlanner(
                    cfg, RuntimeLayout(config_home(), root=cfg.update_runtime_root)
                )
                metrics_collector.update_planner = planner
                _start_update_checker(planner, cfg, stop)

            with _startup_phase("start_http_listener"):
                if selected_role == "analytics":
                    worker_url = urlsplit(cfg.analytics_boundary.worker_url)
                    metrics_server = start_analytics_boundary_server(
                        host=worker_url.hostname or "127.0.0.1",
                        port=worker_url.port or 7082,
                        token=os.environ[
                            cfg.analytics_boundary.api_to_worker_token_env
                        ],
                        config=cfg.analytics_boundary,
                        dispatch=analytics_boundary_dispatcher(metrics_collector),
                        archive_payload_resolver=(
                            worker_archive_resolver.resolve
                            if worker_archive_resolver is not None
                            else None
                        ),
                        health_provider=lambda: _analytics_worker_health(
                            outbox_exporter
                        ),
                    )
                else:
                    # Retries a missing bind address and rebinds if it vanishes
                    # while serving, so a VPN going down no longer leaves the hub
                    # running with no listener until someone restarts it (#457).
                    metrics_server = start_resilient_metrics_server(
                        host=metrics_host,
                        port=cfg.metrics_http_port,
                        collector=metrics_collector,
                        auth=auth,
                        pairing=pairing,
                    )
            _warm_metrics(metrics_collector)
            provider_refresh = ProviderRefreshLoop(
                provider_usage=provider_usage,
                registry=HarnessRegistry(cfg.duckdb_path),
                shutdown_event=stop,
                fetch=fetch_provider_usage,
                operational_source_version=provider_usage.operational_source_version,
                on_operational_change=lambda host_id, source_version: enqueue_operational_checks(
                    cfg.duckdb_path,
                    target_id=host_id,
                    source_version=source_version,
                ),
            )
            provider_refresh.start()
            if selected_role == "analytics":
                log.info(
                    "analytics boundary starting on %s",
                    cfg.analytics_boundary.worker_url,
                )
            else:
                log.info(
                    "metrics server starting on %s:%d",
                    metrics_host,
                    cfg.metrics_http_port,
                )
            if auth.enabled:
                click.echo(
                    "metrics API auth: enabled "
                    "(token from DROVER_API_TOKEN / config [auth] / ~/.drover/api_token)"
                )
            else:
                click.echo("metrics API auth: DISABLED via [auth] enabled=false")
        except Exception:  # noqa: BLE001
            log.exception("metrics server failed to start; continuing without it")
            metrics_server = None

    content_advisory_worker: ContentAnalysisWorker | None = None
    try:
        if metrics_collector is None:
            auth = load_auth(cfg)
            # Metrics off, but harnessd's local emit() path still records
            # awaiting transitions through the registry, so push still applies.
            _configure_push(cfg, auth, push_content_consent_state)
            metrics_collector = MetricsCollector(
                duckdb_path=cfg.duckdb_path,
                incoming_dir=cfg.incoming_dir,
                summarizer_report={},
                exporter_health=(
                    outbox_exporter.health
                    if cfg.analytics.backend == "ducklake" and outbox_exporter
                    else None
                ),
                lake_health=lake_compactor.health if lake_compactor else None,
                embeddings_state=embeddings_state,
                api_token=auth.api_token if auth.enabled else "",
                lifecycle_config=cfg.lifecycle,
                favorite_cwds=cfg.harness_favorite_cwds,
                advisory_service=InsightsService(
                    cfg.duckdb_path,
                    config_path=config_path,
                    central_consent=central_consent,
                    isolated_snapshots=True,
                ),
                content_consent_propagator=(
                    (
                        lambda enabled, epoch: host_bridge.propagate_content_consent(
                            enabled=enabled, epoch=epoch
                        )
                    )
                    if host_bridge is not None
                    else None
                ),
                archive_resolver=worker_archive_resolver,
            )
        content_backend_cfg = SummarizerBackendConfig.from_runtime(
            api_model=cfg.summarizer_api_model,
            backend_policy=cfg.summarizer_backend_policy,
            harness_model=cfg.summarizer_harness_model,
            local_model=cfg.summarizer_local_model,
            local_ollama_url=cfg.summarizer_local_ollama_url or None,
            gpu_relay_url=cfg.summarizer_gpu_relay_url or None,
            gpu_ollama_url=cfg.summarizer_gpu_ollama_url or None,
            wake_timeout_s=cfg.summarizer_wake_timeout_s,
        )
        if central_consent is None:
            consent_reader = lambda: load_config(config_path).advisory_content
        else:

            def consent_reader() -> AdvisoryContentConfig:
                state = central_consent.state()
                return replace(
                    cfg.advisory_content,
                    enabled=state.enabled,
                    backend_policy=state.backend,
                    external_consent=state.external_disclosure_accepted,
                )

        content_advisory_worker = _create_content_analysis_worker(
            cfg=cfg,
            metrics_collector=metrics_collector,
            backend_config=content_backend_cfg,
            consent_reader=consent_reader,
            host_bridge=host_bridge,
        )
        content_advisory_worker.start(
            shutdown_event=stop,
            poll_interval_seconds=cfg.advisory_poll_interval_seconds,
        )
        log.info(
            "content advisory worker ready (policy=%s)",
            cfg.advisory_content.backend_policy,
        )
    except Exception:  # noqa: BLE001
        log.exception("content advisory worker failed to start; continuing without it")
        content_advisory_worker = None

    if not memory_store_available(cfg.duckdb_path):
        # Summaries, recaps, embeddings and briefs live in the PostgreSQL
        # control store with their job ledger (#480). A DuckDB-only hub keeps
        # recording sessions; it just does not derive memory from them, and
        # /readyz says so under `memory`.
        log.warning(
            "derived memory requires control_store.backend = 'postgres'; "
            "summarizer, live recap, embedding and brief workers are not started"
        )
        no_summarizer = no_embeddings = no_briefs = True

    context_worker = None
    if cfg.context_containers_enabled and cfg.analytics.backend != "ducklake":
        from drover.server.context_writer import ContextContainerWorker

        context_worker = ContextContainerWorker(cfg.duckdb_path)
        context_worker.start()
    elif cfg.context_containers_enabled:
        # DuckLake's long-lived exporter owns the mutation fence.  Its
        # lifecycle performs the same opted-in pass with that fence instead of
        # starting a competing context worker.
        log.info("DuckLake exporter owns opted-in context container refreshes")

    summarizer: SummarizerWorker | None = None
    live_recap: LiveRecapWorker | None = None
    if not no_summarizer:
        try:
            backend_cfg = SummarizerBackendConfig.from_runtime(
                api_model=cfg.summarizer_api_model,
                backend_policy=cfg.summarizer_backend_policy,
                harness_model=cfg.summarizer_harness_model,
                local_model=cfg.summarizer_local_model,
                local_ollama_url=cfg.summarizer_local_ollama_url or None,
                gpu_relay_url=cfg.summarizer_gpu_relay_url or None,
                gpu_ollama_url=cfg.summarizer_gpu_ollama_url or None,
                wake_timeout_s=cfg.summarizer_wake_timeout_s,
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "summarizer backend configuration failed; continuing without it"
            )
        else:
            if not _summarizer_backend_available(backend_cfg):
                log.warning(
                    "summarizer not started: no Anthropic creds "
                    "(ANTHROPIC_API_KEY/ANTHROPIC_OAUTH_TOKEN/Claude credentials) "
                    "and no claude-code CLI on PATH — jobs will remain queued"
                )
            else:
                try:
                    summarizer = SummarizerWorker(
                        duckdb_path=cfg.duckdb_path,
                        backend_config=backend_cfg,
                        job_kind="incremental",
                        batch_size=cfg.summarizer_batch_size,
                    )
                    summarizer.start()
                    log.info(
                        "summarizer ready (policy=%s, api=%s, claude_code=%s)",
                        backend_cfg.backend_policy,
                        "yes" if backend_cfg.has_anthropic_creds else "no",
                        "yes" if backend_cfg.has_harness_backend else "no",
                    )
                except Exception:  # noqa: BLE001
                    log.exception("summarizer failed to start; continuing without it")
                    summarizer = None
                try:
                    live_recap = LiveRecapWorker(
                        duckdb_path=cfg.duckdb_path,
                        backend_config=backend_cfg,
                    )
                    live_recap.start()
                    log.info("live recap worker ready")
                except Exception:  # noqa: BLE001
                    log.exception(
                        "live recap worker failed to start; continuing without it"
                    )
                    live_recap = None

    embeddings: EmbedWorker | None = None
    if not no_embeddings:
        try:
            backend_cfg = SummarizerBackendConfig.from_runtime(
                api_model=cfg.summarizer_api_model,
                backend_policy=cfg.summarizer_backend_policy,
                harness_model=cfg.summarizer_harness_model,
                local_model=cfg.summarizer_local_model,
                local_ollama_url=cfg.summarizer_local_ollama_url or None,
                gpu_relay_url=cfg.summarizer_gpu_relay_url or None,
                gpu_ollama_url=cfg.summarizer_gpu_ollama_url or None,
                wake_timeout_s=cfg.summarizer_wake_timeout_s,
            )
            embeddings_cfg = EmbeddingBackendConfig.from_runtime(
                api_base_url=cfg.embeddings_api_base_url or None,
                api_key=cfg.embeddings_api_key or None,
                api_model=cfg.embeddings_api_model or None,
                mac_ollama_url=cfg.embeddings_mac_ollama_url or None,
                gpu_rig=backend_cfg.gpu_rig,
                local_model=cfg.embeddings_local_model or None,
            )
            embeddings = EmbedWorker(
                duckdb_path=cfg.duckdb_path,
                backend_config=backend_cfg,
                embedding_config=embeddings_cfg,
                embed_model=_configured_embedding_model(cfg),
            )
            embeddings.start()
            if (
                not embeddings_cfg.has_api_embedder
                and not embeddings_cfg.mac_ollama_url
                and backend_cfg.gpu_rig is None
            ):
                log.warning(
                    "embed worker started but no API, Mac-local Ollama, or GPU rig configured — embed jobs will stay pending"
                )
            else:
                log.info(
                    "embed worker ready (api=%s, mac_local=%s, gpu=%s)",
                    "yes" if embeddings_cfg.has_api_embedder else "no",
                    "yes" if embeddings_cfg.mac_ollama_url else "no",
                    "yes" if backend_cfg.gpu_rig else "no",
                )
        except Exception:  # noqa: BLE001
            log.exception("embed worker failed to start; continuing without it")
            embeddings = None

    briefs: BriefWorker | None = None
    if not no_briefs:
        try:
            backend_cfg = SummarizerBackendConfig.from_runtime(
                api_model=cfg.summarizer_api_model,
                backend_policy=cfg.summarizer_backend_policy,
                harness_model=cfg.summarizer_harness_model,
                local_model=cfg.summarizer_local_model,
                local_ollama_url=cfg.summarizer_local_ollama_url or None,
                gpu_relay_url=cfg.summarizer_gpu_relay_url or None,
                gpu_ollama_url=cfg.summarizer_gpu_ollama_url or None,
                wake_timeout_s=cfg.summarizer_wake_timeout_s,
            )
            if not _summarizer_backend_available(backend_cfg):
                log.warning(
                    "brief worker not started: no Anthropic creds "
                    "and no claude-code CLI on PATH"
                )
            else:
                briefs = BriefWorker(
                    duckdb_path=cfg.duckdb_path,
                    backend_config=backend_cfg,
                )
                briefs.start()
        except Exception:  # noqa: BLE001
            log.exception("brief worker failed to start; continuing without it")
            briefs = None

    def _on_signal(signum, _frame):
        log.info("received signal %d; shutting down", signum)
        stop.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    try:
        stop.wait()
    finally:
        startup_footprint_sampler.stop()
        footprint_watchdog.stop()
        if content_advisory_worker is not None:
            content_advisory_worker.join(timeout=10.0)
        if advisory_worker is not None:
            advisory_worker.join(timeout=10.0)
        if context_worker is not None:
            context_worker.stop()
        if briefs is not None:
            briefs.stop()
        if embeddings is not None:
            embeddings.stop()
        if summarizer is not None:
            summarizer.stop()
        if live_recap is not None:
            live_recap.stop()
        if usage_rollup is not None:
            usage_rollup.stop()
        if native_usage_rollup is not None:
            native_usage_rollup.stop()
        if outbox_exporter is not None:
            outbox_exporter.stop()
        if metrics_server is not None:
            metrics_server.shutdown()
            metrics_server.server_close()
        if receiver is not None:
            receiver.stop()
        watcher.stop()
        close_analytical_connections()
        # Last, so nothing is still reading through it. A pin outlives every
        # worker by design, and a restart would otherwise race the database
        # lock against its own predecessor.
        close_control_plane_connections()


@main.command()
@click.option(
    "--apply",
    "apply_sweep",
    is_flag=True,
    help="Reclaim the processed spool now. Never touches anything else.",
)
@click.pass_context
def reclaim(ctx: click.Context, apply_sweep: bool) -> None:
    """Report reclaimable disk, and optionally sweep the processed spool.

    Two kinds of space live under the Drover home and they are not the same
    kind of thing. The processed spool is Drover's own audit copies, governed
    by `processed_retention_days`, and Drover sweeps it. Everything else here
    belongs to whoever made it -- build output, test scratch, hand-made
    backups -- and is only reported, because deleting an operator's files
    because they are large is not a decision this command gets to make.
    """

    cfg = _resolve_config(ctx.obj["config_path"])
    home = cfg.incoming_dir.parent

    reclaimable_files = 0
    reclaimable_bytes = 0
    if cfg.processed_retention_days > 0:
        cutoff = time.time() - cfg.processed_retention_days * 86400
        for path in Path(cfg.incoming_dir).glob("*/.processed/*"):
            try:
                stat = path.stat()
            except OSError:
                continue
            if path.is_file() and stat.st_mtime < cutoff:
                reclaimable_files += 1
                reclaimable_bytes += stat.st_size

    click.echo("Drover-owned (governed by processed_retention_days):")
    click.echo(
        f"  processed spool   {reclaimable_bytes / 1_073_741_824:8.2f} GB "
        f"in {reclaimable_files} file(s) older than {cfg.processed_retention_days}d"
    )

    if apply_sweep:
        result = sweep_processed(
            cfg.incoming_dir, retention_days=cfg.processed_retention_days
        )
        click.echo(
            f"  reclaimed         {result.bytes / 1_073_741_824:8.2f} GB "
            f"in {result.files} file(s)"
        )

    click.echo("\nOwned by you (reported only, never deleted):")
    for name in ("worktrees", "DerivedData", "backups"):
        target = home / name
        if target.exists():
            click.echo(f"  {name:17} {_dir_size(target) / 1_073_741_824:8.2f} GB")
    for target in sorted(home.glob("pytest-*")) + sorted(home.glob("parquet-backup-*")):
        click.echo(f"  {target.name:17} {_dir_size(target) / 1_073_741_824:8.2f} GB")


def _dir_size(path: Path) -> int:
    total = 0
    for child in path.rglob("*"):
        try:
            if child.is_file():
                total += child.stat().st_size
        except OSError:
            continue
    return total


@main.command()
@click.pass_context
def doctor(ctx: click.Context) -> None:
    """Report DuckLake exporter recovery or audit legacy lakehouse counts."""
    cfg = _resolve_config(ctx.obj["config_path"])
    from drover.collect.health import format_collector_health, read_collector_health

    click.echo(
        format_collector_health(
            read_collector_health(getattr(cfg, "incoming_dir", None))
        )
    )
    if cfg.analytics.backend == "ducklake":
        from drover.server.doctor import format_exporter_health
        from drover.server.lake.freshness import freshness_status, read_freshness

        try:
            health = _local_api_request(cfg, "GET", "/readyz", allow_unready=True).get(
                "exporter"
            )
            if not health or "running" not in health:
                raise ValueError("exporter status unavailable")
        except Exception:
            try:
                snapshot = read_freshness(cfg.duckdb_path)
            except Exception:
                snapshot = {"freshness_error": "lake_freshness_unavailable"}
            health = freshness_status(
                snapshot, running=False, last_error="hub_status_unavailable"
            )
        click.echo(format_exporter_health(health))
        return
    _bootstrap_if_missing(cfg)
    with _diagnostic_db_path(cfg.duckdb_path) as db_path:
        report = audit_lakehouse(
            parquet_dir=cfg.parquet_dir,
            duckdb_path=db_path,
            incoming_dir=cfg.incoming_dir,
            spans_enabled=cfg.spans_enabled,
        )
    click.echo("drover-server doctor")
    click.echo("===================")
    click.echo(f"  agent_events     : {report['agent_events_total']:>10d}")
    if report["spans_total"] is None:
        click.echo(f"  spans            : {'disabled':>10s}")
    else:
        click.echo(f"  spans            : {report['spans_total']:>10d}")
    click.echo(f"  sessions         : {report['sessions_total']:>10d}")
    click.echo(f"  tasks            : {report['tasks_total']:>10d}")
    click.echo(f"  session_summaries: {report['summaries_total']:>10d}")
    if report["agent_events_by_partition"]:
        click.echo("\nper-(date, agent_id):")
        for (date, agent), n in sorted(report["agent_events_by_partition"].items()):
            click.echo(f"  {date}  {agent or '?':25s} {n:>10d}")
    if report["processed_files"]:
        click.echo("\nprocessed manifests:")
        for host, n in sorted(report["processed_files"].items()):
            click.echo(f"  {host:25s} {n:>10d}")
    if report["warnings"]:
        click.echo("\nwarnings:")
        for w in report["warnings"]:
            click.echo(f"  ⚠ {w}")
    else:
        click.echo("\nno warnings")


@main.command()
@click.option(
    "--dedup-column",
    default="",
    show_default=False,
    help="Override table dedup policy (use '' for the safe per-table default)",
)
@click.pass_context
def compact(ctx: click.Context, dedup_column: str) -> None:
    """Combine small parquet files within each leaf partition."""
    cfg = _resolve_config(ctx.obj["config_path"])
    try:
        summary = compact_table(cfg.parquet_dir, dedup_column=dedup_column or None)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)
    click.echo(
        f"compacted {summary['partitions']} partitions: "
        f"{summary['files_before']} → {summary['files_after']} files, "
        f"{summary['rows']} rows"
    )


def _date_strings_between(start: datetime, end: datetime) -> list[str]:
    """Return UTC date partitions touched by [start, end]."""
    dates: list[str] = []
    day = start.date()
    last = end.date()
    while day <= last:
        dates.append(day.isoformat())
        day += timedelta(days=1)
    return dates


def _recent_span_rows(
    *,
    duckdb_path: Path,
    parquet_dir: Path,
    since: datetime,
    limit: int,
    service: Optional[str],
    agent: Optional[str],
    trace_id: Optional[str],
    name_contains: Optional[str],
) -> list[dict[str, Any]]:
    """Read recent spans using bounded date-partition macros, never broad spans scans."""
    if limit < 1:
        raise click.UsageError("--limit must be >= 1")

    now = datetime.now(timezone.utc)
    partitions = [
        date
        for date in _date_strings_between(since.astimezone(timezone.utc), now)
        if any((parquet_dir / "spans" / f"date={date}").glob("*.parquet"))
    ]
    if not partitions:
        return []
    union_sql = "\nUNION ALL\n".join(
        "SELECT * FROM spans_for_date(?)" for _ in partitions
    )
    where = ["start_time >= ?"]
    params: list[Any] = [*partitions, since]
    if service:
        where.append("service_name = ?")
        params.append(service)
    if agent:
        where.append("agent_id = ?")
        params.append(canonicalize(agent))
    if trace_id:
        where.append("trace_id = ?")
        params.append(trace_id)
    if name_contains:
        where.append("name ILIKE ?")
        params.append(f"%{name_contains}%")
    params.append(limit)

    sql = f"""
WITH recent_spans AS (
{union_sql}
)
SELECT
  trace_id,
  span_id,
  parent_span_id,
  name,
  service_name,
  start_time,
  end_time,
  duration_ms,
  session_id,
  task_id,
  agent_id,
  cost_usd
FROM recent_spans
WHERE {' AND '.join(where)}
ORDER BY start_time DESC NULLS LAST
LIMIT ?
"""
    con = open_duckdb_connection(duckdb_path, read_only=True, role="diagnostic")
    try:
        cur = con.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        con.close()


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _format_span_row(row: dict[str, Any]) -> str:
    start = row.get("start_time")
    if isinstance(start, datetime):
        start_s = start.isoformat(timespec="seconds")
    else:
        start_s = str(start or "?")
    duration = row.get("duration_ms")
    duration_s = "?ms" if duration is None else f"{float(duration):.1f}ms"
    service = row.get("service_name") or "?"
    agent = row.get("agent_id") or "?"
    name = row.get("name") or "?"
    trace = row.get("trace_id") or "?"
    span = row.get("span_id") or "?"
    session = row.get("session_id") or "-"
    task = row.get("task_id") or "-"
    return (
        f"{start_s} {duration_s:>10s} {service} {agent} {name} "
        f"trace={trace} span={span} session={session} task={task}"
    )


def _yaml_dump(value: Any, indent: int = 0) -> str:
    """Render a small object as YAML (good enough for CLI bundle export artifacts)."""
    spacer = "  " * indent
    if isinstance(value, dict):
        if not value:
            return "{}"
        lines: list[str] = []
        for key, item in value.items():
            child = _yaml_dump(item, indent + 1)
            if "\n" in child:
                lines.append(f"{spacer}{key}:")
                lines.extend(child.splitlines())
            else:
                lines.append(f"{spacer}{key}: {child}")
        return "\n".join(lines)
    if isinstance(value, list):
        if not value:
            return "[]"
        lines = []
        for item in value:
            child = _yaml_dump(item, indent + 1)
            if "\n" in child:
                lines.append(f"{spacer}-")
                lines.extend(child.splitlines())
            else:
                lines.append(f"{spacer}- {child}")
        return "\n".join(lines)
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, tuple):
        return _yaml_dump(list(value), indent)
    if isinstance(value, datetime):
        return json.dumps(value.isoformat())
    return json.dumps(str(value))


def _build_task_bundle(
    *,
    duckdb_path: Path,
    repo_owner: Optional[str],
    repo_name: Optional[str],
    branch: Optional[str],
    task_id: Optional[str],
    max_summaries: int,
) -> dict[str, Any]:
    """Build a project/task handoff bundle from existing MCP-backed readers."""
    tid = task_id or compute_task_id(None, repo_owner, repo_name, branch)
    payload = mcp_tools.drover_handoff(
        duckdb_path=duckdb_path,
        repo_owner=repo_owner,
        repo_name=repo_name,
        branch=branch,
        task_id=tid,
        max_summaries=max_summaries,
    )
    try:
        files_payload = mcp_tools.drover_files_touched(
            duckdb_path=duckdb_path, task_id=tid
        )
    except Exception:
        files_payload = {"task_id": tid, "files": []}
    project_payload = None
    if repo_owner and repo_name:
        project_payload = mcp_tools.drover_project_brief(
            duckdb_path=duckdb_path,
            repo_owner=repo_owner,
            repo_name=repo_name,
        )
    return {
        "kind": "project",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scope": {
            "task_id": tid,
            "repo_owner": repo_owner,
            "repo_name": repo_name,
            "branch": branch,
        },
        "project_brief": project_payload,
        "summaries": payload.get("summaries", []),
        "active_sessions": payload.get("active_sessions", []),
        "files_touched": files_payload.get("files", []),
        "source": {
            "repo_owner": repo_owner,
            "repo_name": repo_name,
            "branch": branch,
        },
    }


def _build_session_bundle(
    *,
    duckdb_path: Path,
    session_id: str,
    with_events: bool,
    session_events: int,
    max_summaries: int,
) -> dict[str, Any]:
    """Build a session-centric handoff bundle; include task context when available."""
    summary = mcp_tools.drover_session_summary(
        duckdb_path=duckdb_path, session_id=session_id
    )
    if summary is None or summary.get("status") in {
        "unknown",
        "unmapped",
        "unavailable",
        "insufficient_input",
    }:
        raise click.ClickException(
            f"no session_summary exists for session_id={session_id!r}; "
            "run a summarize pass before export"
        )

    task_id = summary.get("task_id")
    task_scope = None
    if task_id:
        task_scope = _build_task_bundle(
            duckdb_path=duckdb_path,
            repo_owner=summary.get("repo_owner"),
            repo_name=summary.get("repo_name"),
            branch=summary.get("branch"),
            task_id=task_id,
            max_summaries=max_summaries,
        )

    events = []
    if with_events:
        events_payload = mcp_tools.drover_session_replay(
            duckdb_path=duckdb_path, session_id=session_id, last_n_turns=session_events
        )
        events = events_payload.get("events", [])

    return {
        "kind": "session",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "session_id": session_id,
        "summary": summary,
        "events": events,
        "task_context": task_scope,
    }


def _format_bundle_markdown(bundle: dict[str, Any]) -> str:
    """Render a compact markdown handoff artifact for agent review."""
    kind = bundle.get("kind")
    lines = ["# Drover context bundle", ""]
    lines.append(f"Kind: `{kind}`")
    lines.append(f"Generated: `{bundle.get('generated_at')}`")
    lines.append("")
    scope = bundle.get("scope", {})
    if kind == "project":
        lines.append("## Scope")
        task_id = scope.get("task_id")
        project = "unknown"
        if scope.get("repo_owner") and scope.get("repo_name"):
            project = f"{scope['repo_owner']}/{scope['repo_name']}"
        branch = scope.get("branch")
        lines.append(f"- Project: `{project}`")
        if branch:
            lines.append(f"- Branch: `{branch}`")
        if task_id:
            lines.append(f"- Task: `{task_id}`")
        lines.append("")
        brief = bundle.get("project_brief")
        if brief:
            lines.append("## Project brief")
            lines.append(brief.get("brief_md") or "(no brief text)")
            lines.append("")
            if brief.get("next_steps_md"):
                lines.append("### Next steps")
                lines.append(brief["next_steps_md"])
                lines.append("")
        files = bundle.get("files_touched") or []
        if files:
            lines.append("## Files touched")
            for path in files:
                lines.append(f"- `{path}`")
            lines.append("")
        lines.append("## Recent summaries")
        for summary in bundle.get("summaries", []):
            lines.append(
                f"### {summary.get('agent_id', 'agent')} · "
                f"`{summary.get('session_id', '-')}`"
            )
            lines.append(f"- Ended: `{summary.get('ended_at')}`")
            if summary.get("files_touched"):
                lines.append(
                    "- Files: "
                    + ", ".join(f"`{path}`" for path in summary["files_touched"])
                )
            if summary.get("summary_md"):
                lines.append("")
                lines.append(summary["summary_md"])
            if summary.get("next_steps_md"):
                lines.append("")
                lines.append(f"**Next steps:** {summary['next_steps_md']}")
            if summary.get("open_questions"):
                lines.append("")
                lines.append("**Open questions:**")
                for question in summary["open_questions"]:
                    lines.append(f"- {question}")
            lines.append("")
        active = bundle.get("active_sessions", [])
        if active:
            lines.append("## Active sessions")
            for session in active:
                lines.append(
                    f"- `{session.get('session_id', '-')}` (agent {session.get('agent_id', '?')})"
                )
        return "\n".join(lines) + "\n"

    lines.append("## Session")
    summary = bundle.get("summary", {})
    lines.append(f"- Session: `{bundle.get('session_id')}`")
    lines.append(f"- Task: `{summary.get('task_id') or 'unknown'}`")
    lines.append(f"- Agent: `{summary.get('agent_id', 'unknown')}`")
    lines.append(f"- Ended: `{summary.get('ended_at')}`")
    lines.append("")
    if summary.get("summary_md"):
        lines.append("## Session summary")
        lines.append(summary["summary_md"])
        lines.append("")
    if summary.get("next_steps_md"):
        lines.append("## Session next steps")
        lines.append(summary["next_steps_md"])
        lines.append("")
    if summary.get("open_questions"):
        lines.append("## Open questions")
        for question in summary["open_questions"]:
            lines.append(f"- {question}")
        lines.append("")

    events = bundle.get("events", [])
    if events:
        lines.append("## Replay (most recent first)")
        for event in events:
            role = event.get("role", "unknown")
            ts = event.get("timestamp")
            rows = str(event.get("content", "")).splitlines()
            if rows:
                lines.append(f"- {ts} · {role}: {rows[0]}")
                if len(rows) > 1:
                    for row in rows[1:]:
                        lines.append(f"  {row}")
            else:
                lines.append(f"- {ts} · {role}: [empty]")
        lines.append("")
    return "\n".join(lines) + "\n"


def _trace_tail_impl(
    ctx: click.Context,
    since_minutes: float,
    limit: int,
    service: Optional[str],
    agent: Optional[str],
    trace_id: Optional[str],
    name_contains: Optional[str],
    interval: float,
    count: Optional[int],
    as_json: bool,
) -> None:
    if since_minutes <= 0:
        raise click.UsageError("--since-minutes must be > 0")
    if since_minutes > 7 * 24 * 60:
        raise click.UsageError("--since-minutes is capped at 10080 (7 days)")
    if interval < 0:
        raise click.UsageError("--interval must be >= 0")

    cfg = _resolve_config(ctx.obj["config_path"])
    _require_spans(cfg)
    bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)

    remaining = 1 if interval == 0 else count
    seen: set[tuple[Any, Any]] = set()
    while True:
        since = datetime.now(timezone.utc) - timedelta(minutes=since_minutes)
        rows = _recent_span_rows(
            duckdb_path=cfg.duckdb_path,
            parquet_dir=cfg.parquet_dir,
            since=since,
            limit=limit,
            service=service,
            agent=agent,
            trace_id=trace_id,
            name_contains=name_contains,
        )
        for row in reversed(rows):
            key = (row.get("trace_id"), row.get("span_id"))
            if interval and key in seen:
                continue
            seen.add(key)
            if as_json:
                click.echo(json.dumps(row, default=_json_default, sort_keys=True))
            else:
                click.echo(_format_span_row(row))

        if remaining is not None:
            remaining -= 1
            if remaining <= 0:
                break
        if interval == 0:
            break
        time.sleep(interval)


def _trace_tail_options(func):
    func = click.option("--json", "as_json", is_flag=True, help="Emit JSON Lines")(func)
    func = click.option(
        "--count",
        type=int,
        default=None,
        help="Polling iterations when --interval is set (default: forever)",
    )(func)
    func = click.option(
        "--interval",
        type=float,
        default=0.0,
        show_default=True,
        help="Poll every N seconds; 0 runs once",
    )(func)
    func = click.option(
        "--name-contains", default=None, help="Substring filter on span name"
    )(func)
    func = click.option("--trace-id", default=None, help="Exact trace_id filter")(func)
    func = click.option("--agent", default=None, help="Exact agent_id filter")(func)
    func = click.option("--service", default=None, help="Exact service_name filter")(
        func
    )
    func = click.option(
        "--limit",
        type=int,
        default=20,
        show_default=True,
        help="Maximum spans to show per query",
    )(func)
    func = click.option(
        "--since-minutes",
        type=float,
        default=60.0,
        show_default=True,
        help="Recent lookback window in minutes (capped at 7 days)",
    )(func)
    return click.pass_context(func)


@main.command(name="trace-tail")
@_trace_tail_options
def trace_tail_cmd(*args, **kwargs) -> None:
    """Show or poll recent spans from bounded date partitions."""
    _trace_tail_impl(*args, **kwargs)


@main.command(name="recent-traces")
@_trace_tail_options
def recent_traces_cmd(*args, **kwargs) -> None:
    """Alias for trace-tail."""
    _trace_tail_impl(*args, **kwargs)


@main.command(name="audit-sessions")
@click.option(
    "--db",
    "duckdb_path",
    type=click.Path(path_type=Path),
    default=None,
    help="DuckDB database path (default: configured paths.duckdb_path)",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def audit_sessions_cmd(
    ctx: click.Context, duckdb_path: Optional[Path], as_json: bool
) -> None:
    """Read-only session consistency audit.

    Exits non-zero when drift is found or when sessions is a legacy base table.
    No repair or backfill is attempted.
    """
    cfg = _resolve_config(
        ctx.obj["config_path"], allow_missing_default=duckdb_path is not None
    )
    with _diagnostic_db_path(duckdb_path or cfg.duckdb_path) as db_path:
        report = audit_session_consistency_db(db_path)
    if as_json:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
    else:
        click.echo(format_session_audit(report))
    if report.get("status") != "ok":
        sys.exit(2)


@main.command(name="runtime-audit")
@click.option(
    "--db",
    "duckdb_path",
    type=click.Path(path_type=Path),
    default=None,
    help="DuckDB database path (default: configured paths.duckdb_path)",
)
@click.option(
    "--incoming-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Incoming directory to scan (default: configured paths.incoming_dir)",
)
@click.option(
    "--hours",
    default=24,
    show_default=True,
    help="Lookback window for repo attribution percentage",
)
@click.option(
    "--deep",
    is_flag=True,
    help="Include expensive attribution and full session drift diagnostics.",
)
@click.pass_context
def runtime_audit_cmd(
    ctx: click.Context,
    duckdb_path: Optional[Path],
    incoming_dir: Optional[Path],
    hours: int,
    deep: bool,
) -> None:
    """Read-only operational audit of Drover runtime state."""
    cfg = _resolve_config(
        ctx.obj["config_path"], allow_missing_default=duckdb_path is not None
    )
    source_db = duckdb_path or cfg.duckdb_path
    with _diagnostic_db_path(source_db) as db_path:
        diagnostic_db = db_path if Path(db_path) != Path(source_db) else None
        report = runtime_audit(
            duckdb_path=db_path,
            incoming_dir=incoming_dir or cfg.incoming_dir,
            hours=hours,
            source_duckdb_path=source_db,
            diagnostic_db_path=diagnostic_db,
            deep=deep,
            spans_enabled=cfg.spans_enabled,
            memory_store_path=cfg.duckdb_path,
            embedding_model=_configured_embedding_model(cfg),
        )
    click.echo(format_runtime_audit(report))


@main.command(name="quality")
@click.option(
    "--db",
    "duckdb_path",
    type=click.Path(path_type=Path),
    default=None,
    help="DuckDB database path (default: configured paths.duckdb_path)",
)
@click.option(
    "--incoming-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Incoming directory to scan (default: configured paths.incoming_dir)",
)
@click.option(
    "--hours",
    default=24,
    show_default=True,
    help="Lookback window for quality percentages and freshness checks",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.option(
    "--prometheus",
    "as_prometheus",
    is_flag=True,
    help="Emit Prometheus text exposition",
)
@click.option(
    "--required-agent",
    "required_agent_ids",
    multiple=True,
    help=(
        "Agent ID expected to be actively producing events; may be repeated. "
        "Also accepts DROVER_QUALITY_REQUIRED_AGENTS as comma-separated defaults."
    ),
)
@click.option(
    "--deep",
    is_flag=True,
    help="Include expensive attribution and full session drift diagnostics.",
)
@click.pass_context
def quality_cmd(
    ctx: click.Context,
    duckdb_path: Optional[Path],
    incoming_dir: Optional[Path],
    hours: int,
    as_json: bool,
    as_prometheus: bool,
    required_agent_ids: tuple[str, ...],
    deep: bool,
) -> None:
    """Read-only Drover data-quality snapshot."""
    if as_json and as_prometheus:
        raise click.UsageError("choose only one output mode: --json or --prometheus")
    cfg = _resolve_config(
        ctx.obj["config_path"], allow_missing_default=duckdb_path is not None
    )
    lake_health = None
    if cfg.analytics.backend == "ducklake":
        from drover.server.lake.maintenance import lake_health_for_config

        lake_health = lake_health_for_config(cfg.analytics)
    with _diagnostic_db_path(duckdb_path or cfg.duckdb_path) as db_path:
        snapshot = quality_snapshot(
            duckdb_path=db_path,
            incoming_dir=incoming_dir or cfg.incoming_dir,
            hours=hours,
            required_agent_ids=required_agent_ids,
            deep=deep,
            spans_enabled=cfg.spans_enabled,
            memory_store_path=cfg.duckdb_path,
            embedding_model=_configured_embedding_model(cfg),
            lake_health=lake_health,
        )
    if as_prometheus:
        click.echo(format_prometheus(snapshot), nl=False)
    else:
        click.echo(json.dumps(snapshot, indent=2, sort_keys=True))


@main.command(name="observatory")
@click.option(
    "--db",
    "duckdb_path",
    type=click.Path(path_type=Path),
    default=None,
    help="DuckDB database path (default: configured paths.duckdb_path)",
)
@click.option(
    "--incoming-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Incoming directory to scan for the paired quality snapshot",
)
@click.option(
    "--max-artifacts",
    default=10,
    show_default=True,
    help="Maximum saved summaries and briefs to include",
)
@click.option(
    "--max-projects",
    default=10,
    show_default=True,
    help="Maximum project readiness rows to include",
)
@click.pass_context
def observatory_cmd(
    ctx: click.Context,
    duckdb_path: Optional[Path],
    incoming_dir: Optional[Path],
    max_artifacts: int,
    max_projects: int,
) -> None:
    """Read-only Pipeline Observatory artifact and project drilldown."""
    cfg = _resolve_config(ctx.obj["config_path"])
    with _diagnostic_db_path(duckdb_path or cfg.duckdb_path) as db_path:
        quality = quality_snapshot(
            duckdb_path=db_path,
            incoming_dir=incoming_dir or cfg.incoming_dir,
            deep=False,
            spans_enabled=cfg.spans_enabled,
            memory_store_path=cfg.duckdb_path,
            embedding_model=_configured_embedding_model(cfg),
        )
        payload = pipeline_observatory_snapshot(
            duckdb_path=db_path,
            runtime_audit=quality.get("runtime_audit", {}),
            max_artifacts=max_artifacts,
            max_projects=max_projects,
            memory_store_path=cfg.duckdb_path,
        )
    click.echo(json.dumps(payload, indent=2, sort_keys=True))


@main.command()
@click.option(
    "--project",
    "project_key",
    default=None,
    help="Single project key '<owner>/<name>' (default: all attributed projects with recent activity)",
)
@click.option(
    "--hours",
    default=168,
    show_default=True,
    help="Lookback window in hours when --project is not given",
)
@click.pass_context
def brief(ctx: click.Context, project_key: Optional[str], hours: int) -> None:
    """Enqueue project_briefs for attributed projects."""
    cfg = _resolve_config(ctx.obj["config_path"])
    bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)
    if project_key:
        outcome = enqueue_brief(cfg.duckdb_path, project_key)
        click.echo(f"{project_key}: {outcome}")
        return
    results = enqueue_briefs_for_active_projects(cfg.duckdb_path, hours=hours)
    if not results:
        click.echo(f"no attributed projects with activity in last {hours}h")
        return
    for pk, outcome in results:
        click.echo(f"{pk}: {outcome}")


@main.command("summarizer-doctor")
@click.pass_context
def summarizer_doctor(ctx: click.Context) -> None:
    """Print summarizer backend/auth diagnostics without making an LLM call."""
    cfg = _resolve_config(ctx.obj["config_path"])
    report = summarize_backend_auth(
        backend_policy=cfg.summarizer_backend_policy,
        api_model=cfg.summarizer_api_model,
        harness_model=cfg.summarizer_harness_model,
        local_model=cfg.summarizer_local_model,
        local_ollama_url=cfg.summarizer_local_ollama_url or None,
        gpu_relay_url=cfg.summarizer_gpu_relay_url or None,
        gpu_ollama_url=cfg.summarizer_gpu_ollama_url or None,
    )
    creds = report["auth_sources"]["claude_credentials"]
    click.echo("drover-server summarizer-doctor")
    click.echo("==============================")
    click.echo(f"  API model       : {report['api_model']}")
    click.echo(f"  Harness model   : {report['harness_model']}")
    click.echo(f"  Policy          : {report['backend_policy']}")
    click.echo(f"  Anthropic ready : {'yes' if report['anthropic_ready'] else 'no'}")
    click.echo(
        f"  claude-code CLI : {'yes' if report['harness_cli_present'] else 'no'}"
    )
    click.echo(f"  Harness ready   : {'yes' if report['harness_ready'] else 'no'}")
    click.echo(f"  Effective auth  : {report['effective_auth'] or 'none'}")
    click.echo("\nauth sources:")
    click.echo(
        "  ANTHROPIC_API_KEY   : "
        f"{'present' if report['auth_sources']['ANTHROPIC_API_KEY']['present'] else 'missing'}"
    )
    click.echo(
        "  ANTHROPIC_OAUTH_TOKEN: "
        f"{'present' if report['auth_sources']['ANTHROPIC_OAUTH_TOKEN']['present'] else 'missing'}"
    )
    click.echo(
        "  Claude credentials : "
        f"path={creds['path']} exists={creds['exists']} readable={creds['readable']} "
        f"token_present={creds['token_present']} expired={creds['expired']}"
    )
    if report["warnings"]:
        click.echo("\nwarnings:")
        for warning in report["warnings"]:
            click.echo(f"  ⚠ {warning}")


@main.command("retry-summarize-jobs")
@click.option(
    "--apply",
    "apply_changes",
    is_flag=True,
    help="Actually requeue matching ledger jobs (default is dry-run)",
)
@click.option(
    "--include-validation",
    is_flag=True,
    help="Also retry quarantined JSON/schema validation failures",
)
@click.option(
    "--limit", type=int, default=None, help="Maximum number of failed jobs to match"
)
@click.pass_context
def retry_summarize_jobs(
    ctx: click.Context,
    apply_changes: bool,
    include_validation: bool,
    limit: Optional[int],
) -> None:
    """Requeue dead-lettered summarize jobs caused by auth/rate-limit/runtime failures."""
    cfg = _resolve_config(ctx.obj["config_path"])
    _require_memory_store(cfg)
    result = retry_errored_jobs(
        cfg.duckdb_path,
        apply=apply_changes,
        include_validation=include_validation,
        limit=limit,
    )
    mode = "apply" if apply_changes else "dry-run"
    click.echo(f"retry-summarize-jobs ({mode})")
    click.echo(f"matched: {result['count']}")
    if result["matched"]:
        click.echo("jobs:")
        for session_id in result["matched"]:
            marker = "updated" if session_id in result["updated"] else "would-reset"
            click.echo(f"  {session_id}  {marker}")
    elif not include_validation:
        click.echo(
            "no retryable auth/rate-limit/runtime errors found (validation errors skipped)"
        )


@main.command()
@click.pass_context
def rollup(ctx: click.Context) -> None:
    """Refresh tasks.session_count, total_cost_usd, and back-filled repo fields."""
    cfg = _resolve_config(ctx.obj["config_path"])
    bootstrap(parquet_dir=cfg.parquet_dir, duckdb_path=cfg.duckdb_path)
    con = open_duckdb_connection(cfg.duckdb_path)
    try:
        n = rollup_tasks(con, include_span_cost=cfg.spans_enabled)
    finally:
        con.close()
    click.echo(f"rolled up {n} task rows")


if __name__ == "__main__":  # pragma: no cover
    main()
