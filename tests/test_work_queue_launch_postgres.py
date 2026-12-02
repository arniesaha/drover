"""Postgres-backed contract for the real automatic queue launch path.

The fixture is a sanitized, structural export of the control rows involved in
launching work.  The sole fake is a small harnessd HTTP process; the store,
reconciler, service, bridge, collector session sync, and continuity projection
all use their production implementations.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from drover.schema import bootstrap
from drover.server.harness.continuity import FactoryObserverContinuity
from drover.server.harness.factory_observer import FactoryObserverRequestError
from drover.server.harness.registry import HarnessRegistry
from drover.server.harness.work_coordinator import (
    parse_unverified_work_coordinator_continuity,
    sign_work_coordinator_continuity,
    work_coordinator_turn_id,
)
from drover.server.metrics import MetricsCollector
from drover.server.work_queue.config import (
    GitHubAcceptanceProfile,
    GoalScope,
    WorkQueueConfig,
)
from drover.server.work_queue.provider import ItemRef
from drover.server.work_queue.reconciler import QueueExecutionWorker
from drover.server.work_queue.runtime import HarnessBridge
from drover.server.work_queue.service import (
    WorkActor,
    WorkDenied,
    WorkService,
    identity,
    verification_identity,
)
from drover.server.work_queue.store import WorkStore

SNAPSHOT = Path(
    os.environ.get(
        "DROVER_LAUNCH_SNAPSHOT",
        Path(__file__).parent / "fixtures" / "work_queue_launch_snapshot.json",
    )
)
REF = ItemRef(
    "sanitized-launch-workspace",
    "github",
    "arniesaha/drover",
    866,
    "https://github.com/arniesaha/drover/issues/866",
)


class QueuedIssueProvider:
    actor_principal = "github:sanitized-launch-fixture"
    capabilities = frozenset({"issues_read", "issues_write"})

    def __init__(self):
        self.item = {
            "number": 866,
            "state": "open",
            "body": "Launch a trivial worker turn.",
            "created_at": "2026-10-27T00:00:00Z",
            "labels": [
                {"name": "status:queued"},
                {"name": "agent:nix"},
                {"name": "goal:launch"},
            ],
        }

    def authenticate(self):
        pass

    def list_items(self):
        return [self.item]

    def list_attention(self):
        return []

    def get_item(self, ref):
        return self.item

    def set_labels(self, ref, labels):
        self.item["labels"] = [{"name": label} for label in labels]


class StubHarnessd:
    """A process boundary fake with only create and inspect endpoints."""

    def __init__(self):
        self.sessions = {}
        self.requests = []

        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - HTTP handler API
                if self.path != "/sessions":
                    self.send_error(404)
                    return
                payload = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"])).decode()
                )
                try:
                    parse_unverified_work_coordinator_continuity(payload)
                except FactoryObserverRequestError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                session_id = "stub-session-" + str(len(stub.sessions) + 1)
                row = {
                    "session_id": session_id,
                    "client_session_id": payload["client_session_id"],
                    "harness": payload["harness"],
                    "mode": payload["mode"],
                    "status": "running",
                    "awaiting": "input",
                    "turn_active": False,
                    "cwd": payload["cwd"],
                }
                stub.sessions[session_id] = row
                stub.requests.append(payload)
                self._json(201, row)

            def do_GET(self):  # noqa: N802 - HTTP handler API
                if self.path == "/providers/usage":
                    self._json(
                        200,
                        {
                            "accounts": [
                                {
                                    "snapshot_id": "stub-usage",
                                    "dedup_key": "stub-usage",
                                    "provider": "openai",
                                    "account_label": "sanitized fixture",
                                    "status": "ok",
                                    "observed_at": datetime.now(
                                        timezone.utc
                                    ).isoformat(),
                                    "source": "codex-app-server",
                                    "harnesses": ["codex"],
                                    "windows": [
                                        {
                                            "kind": "primary",
                                            "used_percent": 1,
                                            "window_minutes": 300,
                                        }
                                    ],
                                }
                            ]
                        },
                    )
                    return
                if not self.path.startswith("/sessions"):
                    self.send_error(404)
                    return
                if self.path.startswith("/sessions/"):
                    session_id = self.path.removeprefix("/sessions/")
                    row = stub.sessions.get(session_id)
                    if row is None:
                        self.send_error(404)
                        return
                    self._json(200, row)
                    return
                self._json(200, {"sessions": list(stub.sessions.values())})

            def _json(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A003 - silence fixture HTTP
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%s" % self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def launch_path(pg_control_path):
    snapshot = json.loads(SNAPSHOT.read_text())
    harnessd = StubHarnessd()
    bootstrap(
        parquet_dir=pg_control_path.parent / "parquet", duckdb_path=pg_control_path
    )
    registry = HarnessRegistry(pg_control_path)
    host_id = snapshot["hosts"][0]["host_id"]
    for host in snapshot["hosts"]:
        registry.register_host(
            **host,
            local_url=harnessd.url,
            status="online",
        )
    config = WorkQueueConfig(
        enabled=True,
        shadow_mode=False,
        workspace_id=snapshot["workspace_id"],
        execution={"global_max_workers": 2, "orphan_intent_minutes": 10},
        goals=[
            {
                "goal_id": "launch",
                "repo": "arniesaha/drover",
                "goal_label": "goal:launch",
                "execution_enabled": True,
                "execution_cwds": {host_id: "/repo/drover"},
                "brief_ref": "docs/brief.md",
                "integration_serialization_key": "main-write",
                "integration_serialization_label": "delivery:integration",
                "continuity_owner_id": "drover:owner/launch",
                "continuity_owner_harness": "codex",
                "credential": {
                    "token_env": "SANITIZED_TOKEN",
                    "capabilities": ["issues_read", "issues_write"],
                },
            }
        ],
    )
    collector = MetricsCollector(
        duckdb_path=pg_control_path,
        incoming_dir=pg_control_path.parent / "incoming",
        summarizer_report={},
        api_token="test-hub-token",
        work_coordinator_continuity_secret="test-continuity-secret",
    )
    bridge = HarnessBridge(collector, config)
    provider = QueuedIssueProvider()
    service = WorkService(
        config,
        WorkStore(pg_control_path, config.workspace_id),
        {"launch": provider},
        bridge,
    )
    collector.work_control = service
    try:
        yield service, bridge, registry, provider, harnessd
    finally:
        harnessd.close()


def test_native_owner_standard_queued_issue_does_not_claim_integration_reservation(
    launch_path,
):
    service, _bridge, registry, _provider, harnessd = launch_path
    worker = QueueExecutionWorker(service)
    worker.reconciler.providers["launch"] = service.providers["launch"]

    worker.process_once()

    link = service.store.links()[0]
    assert link["session_id"] == "stub-session-1"
    assert harnessd.requests[0]["client_session_id"] == link["run_key"]
    binding = harnessd.requests[0]["work_coordinator_continuity"]
    assert binding["authority_scope"] == "implementation"
    assert binding.get("delivery_role", "standard") == "standard"
    assert "repository" not in binding
    assert "serialization_key" not in binding
    session = registry.get_session(link["session_id"])
    assert session and session.handoff_mode == "work_coordinator"

    # This is the trivial worker turn crossing the normal harness event ingest
    # boundary.  Its declared state must become a durable owner continuation.
    registry.append_event(
        session_id=link["session_id"],
        event_id="trivial-turn",
        event_type="assistant_output",
        payload={"text": "Trivial turn complete.\nDrover-State: done sha=" + "a" * 40},
        seq=1,
    )
    run = FactoryObserverContinuity(service.store.path).status(
        "work-" + link["run_key"]
    )
    assert [event["report"]["kind"] for event in run["events"]] == [
        "worker_started",
        "worker_done",
    ]


def test_ambiguous_create_recovers_only_the_precommitted_signed_binding(
    launch_path, monkeypatch
):
    """A lost create reply cannot make local authority depend on current input."""
    service, bridge, registry, _provider, harnessd = launch_path
    request_key = "ambiguous-signed-create"
    run_key = identity(service.config.workspace_id, "launch", 866, request_key, "work")
    observed = []
    original_create = bridge.collector.proxy_create_harness_session

    def lost_reply(host, payload):
        observed.append(payload)
        return 503, '{"error":"reply lost"}'

    monkeypatch.setattr(bridge.collector, "proxy_create_harness_session", lost_reply)
    with pytest.raises(WorkDenied, match="launch uncertain"):
        service.launch(
            "launch",
            866,
            request_key,
            5,
            actor=WorkActor("control:queue-execution", "nix"),
        )

    link = service.store.links(run_key=run_key)[0]
    assert link["session_id"] is None
    assert (
        json.loads(link["work_coordinator_binding_json"])
        == observed[0]["work_coordinator_continuity"]
    )

    # The daemon accepted the original request even though its reply was lost.
    # Recovery reads the persisted signature; it neither posts a second turn
    # nor rebuilds the authority from provider/configuration state.
    harnessd.sessions["ambiguous-session"] = {
        "session_id": "ambiguous-session",
        "client_session_id": run_key,
        "harness": "codex",
        "mode": "structured",
        "status": "running",
        "cwd": "/repo/drover",
    }
    monkeypatch.setattr(
        bridge.collector, "proxy_create_harness_session", original_create
    )
    session = bridge.resolve(run_key)

    assert session and session.session_id == "ambiguous-session"
    assert not harnessd.requests
    status = FactoryObserverContinuity(service.store.path).status("work-" + run_key)
    assert status["session_id"] == "ambiguous-session"
    assert status["events"][0]["report"]["kind"] == "worker_started"


def test_serialized_sessionless_same_key_retry_recreates_without_failure_count(
    launch_path, monkeypatch
):
    """A signed integration intent retries immediately when no run was reserved."""
    service, bridge, _registry, provider, harnessd = launch_path
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    request_key = "serialized-sessionless-retry"
    run_key = identity(service.config.workspace_id, "launch", 866, request_key, "work")
    original_create = bridge.collector.proxy_create_harness_session

    def lost_reply(host, payload):
        return 503, '{"error":"reply lost"}'

    monkeypatch.setattr(bridge.collector, "proxy_create_harness_session", lost_reply)
    with pytest.raises(WorkDenied, match="launch uncertain"):
        service.launch(
            "launch",
            866,
            request_key,
            5,
            actor=WorkActor("control:queue-execution", "nix"),
        )

    link = service.store.links(run_key=run_key)[0]
    assert link["session_id"] is None
    assert link["failure_count"] == 0
    binding = json.loads(link["work_coordinator_binding_json"])
    assert binding["delivery_role"] == "integration_serialized"
    assert bridge.resolve(run_key) is None
    with pytest.raises(KeyError):
        FactoryObserverContinuity(service.store.path).status("work-" + run_key)

    monkeypatch.setattr(
        bridge.collector, "proxy_create_harness_session", original_create
    )
    retried = service.launch(
        "launch",
        866,
        request_key,
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )

    recovered = service.store.links(run_key=run_key)[0]
    assert retried["run_key"] == run_key
    assert recovered["session_id"] == "stub-session-1"
    assert recovered["failure_count"] == 0
    assert len(harnessd.requests) == 1


def test_terminal_error_releases_only_its_serialized_fence_before_relaunch(
    launch_path,
):
    """A failed coordinator run frees its exact key without treating a POST as uncertain."""
    service, bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]

    failed = service.launch(
        "launch",
        866,
        "terminal-error",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    replacement_key = identity(
        service.config.workspace_id, "launch", 866, "after-terminal-error", "work"
    )
    replacement = bridge.prepare_work_coordinator_binding(
        replacement_key,
        "work",
        REF,
        "launch",
        authority={
            "labels": provider.item["operator_authority_labels"],
            "local_candidate_number": 866,
        },
        dispatch_target=("launch-host", "codex"),
    )

    with pytest.raises(WorkDenied, match="integration reservation is held"):
        bridge.reserve_work_coordinator_launch(replacement)

    registry.update_session_status(failed["session_id"], "errored")
    service.update(
        "launch",
        866,
        failed["run_key"],
        "failed",
        actor=WorkActor("control:queue-execution", "nix"),
    )

    failed_link = service.store.links(run_key=failed["run_key"])[0]
    assert failed_link["failure_count"] == 1
    assert len(harnessd.requests) == 1

    fresh = service.launch(
        "launch",
        866,
        "fresh-after-terminal-error",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    assert fresh["failure_count"] == 0
    assert fresh["session_id"] == "stub-session-2"


def test_terminal_error_releases_serialized_fence_after_start_observation_receipt(
    launch_path,
):
    """A completed start observation is not a terminal owner effect."""
    service, bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]

    failed = service.launch(
        "launch",
        866,
        "terminal-error-after-start-observed",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    continuity = FactoryObserverContinuity(service.store.path)
    run_id = "work-" + failed["run_key"]
    lease = continuity.lease(run_id, owner_id="drover:owner/launch")
    fence = {"owner_id": "drover:owner/launch", "owner_epoch": lease["owner_epoch"]}
    start = continuity.consume(run_id, **fence)
    assert start["type"] == "observe_worker_start"
    continuity.action_intent(
        run_id,
        **fence,
        wake_id=start["event_id"],
        action_fingerprint=start["action_id"],
        artifact="fixture:start-observed",
    )
    continuity.acknowledge(
        run_id,
        **fence,
        event_id=start["event_id"],
        checkpoint="start observed",
    )

    registry.update_session_status(failed["session_id"], "errored")
    service.update(
        "launch",
        866,
        failed["run_key"],
        "failed",
        actor=WorkActor("control:queue-execution", "nix"),
    )

    fresh = service.launch(
        "launch",
        866,
        "fresh-after-start-observed-error",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    assert fresh["session_id"] == "stub-session-2"
    assert len(harnessd.requests) == 2


def test_terminal_error_keeps_serialized_fence_after_non_observational_receipt(
    launch_path,
):
    """A non-start owner receipt can represent an external action and stays fenced."""
    service, _bridge, registry, provider, _harnessd = launch_path
    _install_github_recovery_profile(service, service.harness, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]

    failed = service.launch(
        "launch",
        866,
        "terminal-error-after-owner-action",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    continuity = FactoryObserverContinuity(service.store.path)
    run_id = "work-" + failed["run_key"]
    lease = continuity.lease(run_id, owner_id="drover:owner/launch")
    fence = {"owner_id": "drover:owner/launch", "owner_epoch": lease["owner_epoch"]}
    start = continuity.consume(run_id, **fence)
    continuity.action_intent(
        run_id,
        **fence,
        wake_id=start["event_id"],
        action_fingerprint=start["action_id"],
        artifact="fixture:start-observed",
    )
    continuity.acknowledge(
        run_id,
        **fence,
        event_id=start["event_id"],
        checkpoint="start observed",
    )
    waiting = continuity.report(
        run_id,
        source="fixture",
        source_event_id="input-request",
        subject=failed["session_id"],
        sequence=1,
        kind="worker_awaiting_input",
        summary="fixture requires an owner action",
    )
    action = continuity.consume(run_id, **fence)
    assert action["type"] == "request_input"
    continuity.action_intent(
        run_id,
        **fence,
        wake_id=waiting,
        action_fingerprint=action["action_id"],
        artifact="fixture:input-requested",
    )
    continuity.acknowledge(
        run_id,
        **fence,
        event_id=waiting,
        checkpoint="input requested",
    )

    registry.update_session_status(failed["session_id"], "errored")
    with pytest.raises(
        WorkDenied, match="terminal failure reservation requires inspection"
    ):
        service.update(
            "launch",
            866,
            failed["run_key"],
            "failed",
            actor=WorkActor("control:queue-execution", "nix"),
        )


def test_automatic_retry_releases_prior_terminal_error_before_same_key_launch(
    launch_path,
):
    from drover.server.work_queue.reconciler import QueueExecutionCoordinator

    service, _bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, service.harness, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    previous = service.launch(
        "launch",
        866,
        "previous-terminal-error",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    registry.update_session_status(previous["session_id"], "errored")
    provider.item["labels"] = [
        {"name": "status:queued"},
        {"name": "agent:nix"},
        {"name": "goal:launch"},
    ]

    replacement = QueueExecutionCoordinator(service).launch_candidate("launch", 866)

    assert replacement["launched"] is True
    assert replacement["link"]["session_id"] == "stub-session-2"
    assert replacement["link"]["failure_count"] == 0
    assert len(harnessd.requests) == 2


def _install_github_recovery_profile(service, bridge, provider):
    profile = {
        "pull_number": 9,
        "criteria": "The isolated recovery journey succeeds.",
        "instructions": "Run the reviewed recovery journey in isolation.",
        "behavioral_check": "recovery-journey",
        "app_id": 42,
        "review_mode": "independent_check",
        "amendment_record": "Initial reviewed recovery profile.",
    }
    revision = GitHubAcceptanceProfile.model_validate(profile).revision
    config = service.config.goals[0].model_dump()
    config["github_acceptance_profiles"] = {"866": profile}
    config["github_event_delivery_profiles"] = {"866": revision}
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    scope = GoalScope.model_validate(config)
    service.config = service.config.model_copy(update={"goals": [scope]})
    bridge.config = service.config
    provider.scope = scope
    provider.acceptance_source = lambda _ref: {
        "profile": scope.github_acceptance_profiles["866"].revision,
        "head": "a" * 40,
        "branch": "main",
        "pull": 9,
        "repo": scope.repo,
    }
    return scope


def _ingest_harness_events(service, registry, events):
    """Exercise the committed central event route without starting pollers."""
    from drover.server.web.app import _MetricsHandler

    responses = []
    handler = SimpleNamespace(
        headers={},
        auth=SimpleNamespace(enabled=False),
        collector=service.harness.collector,
        _read_json=lambda: {"events": events},
        _harness_registry=lambda: registry,
        _send=lambda status, _content_type, body: responses.append(
            (status, json.loads(body))
        ),
    )
    _MetricsHandler._ingest_harness_events(handler)
    return responses


def _terminal_events(session_id, turn_id, *, prefix):
    return [
        {
            "event_id": prefix + "-input",
            "session_id": session_id,
            "seq": 1,
            "type": "user_input",
            "turn_id": turn_id,
            "payload": {"turn_id": turn_id},
        },
        {
            "event_id": prefix + "-done",
            "session_id": session_id,
            "seq": 2,
            "type": "assistant_output",
            "text": "Drover-State: done sha=" + "a" * 40,
            "payload": {},
        },
        {
            "event_id": prefix + "-exit",
            "session_id": session_id,
            "seq": 3,
            "type": "status",
            "turn_id": turn_id,
            "payload": {"exited": 0, "awaiting": "input"},
        },
    ]


def test_committed_terminal_events_continue_exact_github_pair_without_poller(
    launch_path, monkeypatch
):
    """The signed event route advances work then verifier after ingest commit."""
    service, bridge, registry, provider, harnessd = launch_path
    scope = _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    monkeypatch.setattr(
        provider,
        "exact_head_check_state",
        lambda _head, _branch: "green",
        raising=False,
    )
    source = provider.acceptance_source(None)
    monkeypatch.setattr(
        provider,
        "acceptance_facts",
        lambda _ref, evidence: {
            **source,
            "evidence": evidence,
            "required_checks": [{"name": "required", "app": 42}],
        },
        raising=False,
    )
    closed = []
    monkeypatch.setattr(
        provider, "close", lambda ref: closed.append(ref), raising=False
    )

    work = service.launch(
        "launch",
        866,
        "completion-triggered-work",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    work_session = registry.get_session(work["session_id"])
    assert work_session is not None
    host = WorkActor("credential:host", "worker", host_id=work_session.host_id)
    assert service.update("launch", 866, work["run_key"], "complete", actor=host) == {
        "outcome": "deferred"
    }

    work_events = _terminal_events(
        work_session.session_id,
        work_coordinator_turn_id("work-" + work["run_key"]),
        prefix="completion-triggered-work",
    )
    assert _ingest_harness_events(service, registry, work_events) == [
        (200, {"ingested": 3})
    ]
    links = service.store.links(goal_id="launch", number=866)
    assert [row["run_role"] for row in links] == ["work", "verify"]
    verify = links[-1]
    assert len(harnessd.requests) == 2

    # Replaying the committed terminal batch is a retry prompt only; the
    # existing continuation fences prevent another verifier launch.
    assert _ingest_harness_events(service, registry, work_events) == [
        (200, {"ingested": 0})
    ]
    assert len(harnessd.requests) == 2

    verify_session = registry.get_session(verify["session_id"])
    assert verify_session is not None
    verify_host = WorkActor("credential:host", "worker", host_id=verify_session.host_id)
    assert service.update(
        "launch",
        866,
        verify["run_key"],
        "verified",
        actor=verify_host,
        evidence_key="check-run:7",
    ) == {"outcome": "deferred"}
    assert _ingest_harness_events(
        service,
        registry,
        _terminal_events(
            verify_session.session_id,
            work_coordinator_turn_id("work-" + verify["run_key"]),
            prefix="completion-triggered-verify",
        ),
    ) == [(200, {"ingested": 3})]
    assert len(closed) == 1
    verified = service.store.events(identity(verify["run_key"], "verified", None))
    assert [event["event_kind"] for event in verified] == ["intent", "outcome"]
    run = FactoryObserverContinuity(service.store.path).status(
        "work-" + work["run_key"]
    )
    assert "github_acceptance_verified" in [
        event["report"]["kind"] for event in run["events"]
    ]
    assert scope.github_provider_ingestion_profiles == {}


def test_queue_inspection_needs_ingestion_opt_in_but_signed_ci_continues_pair(
    launch_path, monkeypatch
):
    """Ordinary queue inspection cannot impersonate a signed CI continuation."""
    service, bridge, _registry, provider, harnessd = launch_path
    scope = _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    monkeypatch.setattr(
        provider,
        "exact_head_check_state",
        lambda _head, _branch: "green",
        raising=False,
    )
    source = provider.acceptance_source(None)
    monkeypatch.setattr(
        provider,
        "acceptance_facts",
        lambda _ref, evidence: {
            **source,
            "evidence": evidence,
            "required_checks": [{"name": "required", "app": 42}],
        },
        raising=False,
    )
    closed = []
    monkeypatch.setattr(
        provider, "close", lambda ref: closed.append(ref), raising=False
    )

    work = service.launch(
        "launch",
        866,
        "queue-must-not-advance-github",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    work_session = bridge.registry.get_session(work["session_id"])
    assert work_session is not None
    host = WorkActor("credential:host", "worker", host_id=work_session.host_id)
    assert service.update("launch", 866, work["run_key"], "complete", actor=host) == {
        "outcome": "deferred"
    }
    monkeypatch.setattr(bridge, "terminal_work_done", lambda _run_key: True)

    worker = QueueExecutionWorker(service)
    worker.reconciler = SimpleNamespace(
        poll=lambda: {
            "actions": [
                {"kind": "inspect_execution", "goal_id": "launch", "number": 866}
            ]
        }
    )
    worker.process_once()
    assert [row["run_role"] for row in service.store.links()] == ["work"]

    assert (
        service.advance_github_ci(
            scope.repo,
            9,
            source["head"],
            goal_id="launch",
            item_number=866,
        )
        == "pending"
    )
    links = service.store.links(goal_id="launch", number=866)
    assert [row["run_role"] for row in links] == ["work", "verify"]
    verify = links[-1]
    assert service.update(
        "launch",
        866,
        verify["run_key"],
        "verified",
        actor=host,
        evidence_key="check-run:7",
    ) == {"outcome": "deferred"}

    worker.reconciler = SimpleNamespace(
        poll=lambda: {
            "actions": [
                {"kind": "verify_candidate", "goal_id": "launch", "number": 866}
            ]
        }
    )
    worker.process_once()
    assert closed == []

    assert (
        service.advance_github_ci(
            scope.repo,
            9,
            source["head"],
            goal_id="launch",
            item_number=866,
        )
        == "settled"
    )
    assert closed == [REF]
    assert len(harnessd.requests) == 2
    assert scope.github_provider_ingestion_profiles == {}


def test_queue_inspection_uses_the_exact_github_ingestion_opt_in(
    launch_path, monkeypatch
):
    """The ordinary reconciler remains the bounded API-polling fallback."""
    service, bridge, _registry, provider, harnessd = launch_path
    scope = _install_github_recovery_profile(service, bridge, provider)
    scope = scope.model_copy(
        update={
            "github_provider_ingestion_profiles": {
                "866": scope.github_acceptance_profiles["866"].revision
            }
        }
    )
    service.config = service.config.model_copy(update={"goals": [scope]})
    bridge.config = service.config
    provider.scope = scope
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    monkeypatch.setattr(
        provider,
        "exact_head_check_state",
        lambda _head, _branch: "green",
        raising=False,
    )
    work = service.launch(
        "launch",
        866,
        "queue-exact-ingestion-opt-in",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    work_session = bridge.registry.get_session(work["session_id"])
    assert work_session is not None
    assert service.update(
        "launch",
        866,
        work["run_key"],
        "complete",
        actor=WorkActor("credential:host", "worker", host_id=work_session.host_id),
    ) == {"outcome": "deferred"}
    monkeypatch.setattr(bridge, "terminal_work_done", lambda _run_key: True)

    worker = QueueExecutionWorker(service)
    worker.reconciler = SimpleNamespace(
        poll=lambda: {
            "actions": [
                {"kind": "inspect_execution", "goal_id": "launch", "number": 866}
            ]
        }
    )
    worker.process_once()

    assert [row["run_role"] for row in service.store.links()] == ["work", "verify"]
    assert len(harnessd.requests) == 2


def test_terminal_event_bridge_refuses_unbound_or_stale_sessions(
    launch_path, monkeypatch
):
    """Neither an unrelated session nor a stale provider source gets a wake."""
    service, bridge, registry, provider, harnessd = launch_path
    scope = _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    monkeypatch.setattr(
        provider,
        "exact_head_check_state",
        lambda _head, _branch: "failed",
        raising=False,
    )
    work = service.launch(
        "launch",
        866,
        "completion-triggered-stale",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    session = registry.get_session(work["session_id"])
    assert session is not None
    host = WorkActor("credential:host", "worker", host_id=session.host_id)
    assert service.update("launch", 866, work["run_key"], "complete", actor=host) == {
        "outcome": "deferred"
    }

    assert _ingest_harness_events(
        service,
        registry,
        _terminal_events(
            session.session_id,
            work_coordinator_turn_id("work-" + work["run_key"]),
            prefix="completion-triggered-stale",
        ),
    ) == [(200, {"ingested": 3})]
    assert [row["run_role"] for row in service.store.links()] == ["work"]

    unrelated = registry.create_session(
        session_id="completion-triggered-unbound",
        host_id=session.host_id,
        harness="codex",
        command="codex",
        status="running",
        cwd="/repo/drover",
        mode="structured",
    )
    assert _ingest_harness_events(
        service,
        registry,
        _terminal_events(unrelated.session_id, "unbound-turn", prefix="unbound"),
    ) == [(200, {"ingested": 3})]
    assert len(harnessd.requests) == 1
    assert scope.github_provider_ingestion_profiles == {}


def test_terminal_event_bridge_replays_after_a_provider_failure(
    launch_path, monkeypatch
):
    """A committed replay retries a failed provider read without a poller."""
    service, bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    monkeypatch.setattr(
        provider,
        "exact_head_check_state",
        lambda _head, _branch: "green",
        raising=False,
    )
    source = provider.acceptance_source(None)
    failed = [True]

    def read_source(_ref):
        if failed[0]:
            raise RuntimeError("synthetic provider interruption")
        return source

    monkeypatch.setattr(provider, "acceptance_source", read_source)
    work = service.launch(
        "launch",
        866,
        "completion-triggered-retry",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    session = registry.get_session(work["session_id"])
    assert session is not None
    assert service.update(
        "launch",
        866,
        work["run_key"],
        "complete",
        actor=WorkActor("credential:host", "worker", host_id=session.host_id),
    ) == {"outcome": "deferred"}
    events = _terminal_events(
        session.session_id,
        work_coordinator_turn_id("work-" + work["run_key"]),
        prefix="completion-triggered-retry",
    )

    assert _ingest_harness_events(service, registry, events) == [(200, {"ingested": 3})]
    assert len(harnessd.requests) == 1
    failed[0] = False
    assert _ingest_harness_events(service, registry, events) == [(200, {"ingested": 0})]
    assert [row["run_role"] for row in service.store.links()] == ["work", "verify"]


def test_github_deferred_completion_accepts_bound_terminal_report_before_owner_ack(
    launch_path, monkeypatch
):
    """A successful bound turn must not wait for its downstream owner wake."""
    service, bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    monkeypatch.setattr(
        provider,
        "exact_head_check_state",
        lambda _head, _branch: "green",
        raising=False,
    )

    work = service.launch(
        "launch",
        866,
        "deferred-completion-before-owner-ack",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    session = registry.get_session(work["session_id"])
    assert session is not None
    turn_id = work_coordinator_turn_id("work-" + work["run_key"])
    assert (
        registry.ingest_structured_events(
            [
                {
                    "event_id": "deferred-input",
                    "session_id": session.session_id,
                    "event_type": "user_input",
                    "payload": {"turn_id": turn_id},
                    "seq": 1,
                },
                {
                    "event_id": "deferred-done",
                    "session_id": session.session_id,
                    "event_type": "assistant_output",
                    "payload": {"text": "Drover-State: done sha=" + "a" * 40},
                    "seq": 2,
                },
                {
                    "event_id": "deferred-exit",
                    "session_id": session.session_id,
                    "event_type": "status",
                    "payload": {"turn_id": turn_id, "payload": {"exited": 0}},
                    "seq": 3,
                },
            ]
        )
        == 3
    )
    registry.update_session_activity(session.session_id, awaiting="input")

    assert service.update(
        "launch",
        866,
        work["run_key"],
        "complete",
        actor=WorkActor("credential:host", "worker", host_id=session.host_id),
    ) == {"outcome": "deferred"}
    continuity = FactoryObserverContinuity(service.store.path).status(
        "work-" + work["run_key"]
    )
    assert continuity["worker_state"] != "done"
    assert (
        registry.current_declared_state_for_turn(session.session_id, turn_id) == "done"
    )

    verification = service.advance_deferred_completion(
        "launch", 866, signed_github_continuation=True
    )

    assert verification is not None
    assert verification["run_role"] == "verify"
    assert len(harnessd.requests) == 2
    assert harnessd.requests[-1]["parent_session_id"] == session.session_id


def test_github_deferred_completion_accepts_current_resumed_bound_turn(
    launch_path, monkeypatch
):
    """A signed work session may complete on its current resumed turn."""
    service, _bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, _bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    monkeypatch.setattr(
        provider,
        "exact_head_check_state",
        lambda _head, _branch: "green",
        raising=False,
    )
    work = service.launch(
        "launch",
        866,
        "resumed-bound-terminal-work",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    session = registry.get_session(work["session_id"])
    assert session is not None
    initial_turn = work_coordinator_turn_id("work-" + work["run_key"])
    resumed_turn = "resumed-bound-turn"
    assert (
        registry.ingest_structured_events(
            [
                {
                    "event_id": "resumed-initial-input",
                    "session_id": session.session_id,
                    "event_type": "user_input",
                    "payload": {"turn_id": initial_turn},
                    "seq": 1,
                },
                {
                    "event_id": "resumed-current-input",
                    "session_id": session.session_id,
                    "event_type": "user_input",
                    "payload": {"turn_id": resumed_turn},
                    "seq": 2,
                },
                {
                    "event_id": "resumed-current-done",
                    "session_id": session.session_id,
                    "event_type": "assistant_output",
                    "payload": {"text": "Drover-State: done sha=" + "a" * 40},
                    "seq": 3,
                },
                {
                    "event_id": "resumed-current-exit",
                    "session_id": session.session_id,
                    "event_type": "status",
                    "payload": {
                        "turn_id": resumed_turn,
                        "payload": {"exited": 0},
                    },
                    "seq": 4,
                },
            ]
        )
        == 4
    )
    registry.update_session_activity(session.session_id, awaiting="input")

    assert not registry.has_successfully_completed_turn(
        session.session_id, initial_turn
    )
    with monkeypatch.context() as mismatch:
        mismatch.setattr(
            FactoryObserverContinuity,
            "status",
            lambda *_: {"session_id": "other-bound-session"},
        )
        with pytest.raises(WorkDenied, match="bound work continuity is unavailable"):
            _bridge.terminal_work_done(work["run_key"])
    assert _bridge.terminal_work_done(work["run_key"]) is True
    assert service.update(
        "launch",
        866,
        work["run_key"],
        "complete",
        actor=WorkActor("credential:host", "worker", host_id=session.host_id),
    ) == {"outcome": "deferred"}

    original_event = service.store.event

    def interrupted_outcome(*args, **kwargs):
        if args[3:5] == ("outcome", "complete"):
            raise RuntimeError("interrupted after verifier launch")
        return original_event(*args, **kwargs)

    # A process interruption after the verifier's durable create but before
    # the parent outcome must replay the same verification link, not lose the
    # resumed completion or create a second verifier.
    monkeypatch.setattr(service.store, "event", interrupted_outcome)
    with pytest.raises(RuntimeError, match="interrupted after verifier launch"):
        service.advance_deferred_completion(
            "launch", 866, signed_github_continuation=True
        )
    assert len(harnessd.requests) == 2
    monkeypatch.setattr(service.store, "event", original_event)

    verification = service.advance_deferred_completion(
        "launch", 866, signed_github_continuation=True
    )

    assert verification is not None
    assert verification["run_role"] == "verify"
    assert len(harnessd.requests) == 2
    assert harnessd.requests[-1]["parent_session_id"] == session.session_id
    # A duplicate reconciliation observes the retained outcome; it neither
    # creates another verifier nor needs a native-owner acknowledgement.
    assert (
        service.advance_deferred_completion(
            "launch", 866, signed_github_continuation=True
        )
        is None
    )
    assert len(harnessd.requests) == 2


@pytest.mark.parametrize(
    "tail",
    [
        [
            ("assistant_output", {"text": "Drover-State: blocked reason=owner"}),
            ("status", {"turn_id": "resumed-turn", "payload": {"exited": 0}}),
        ],
        [
            ("status", {"turn_id": "resumed-turn", "payload": {"exited": 1}}),
        ],
        [
            ("user_input", {"turn_id": "later-active-turn"}),
        ],
    ],
)
def test_github_deferred_completion_refuses_unsafe_resumed_bound_turn(
    launch_path, monkeypatch, tail
):
    """A resumed session cannot borrow its prior done across unsafe state."""
    service, bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    monkeypatch.setattr(
        provider,
        "exact_head_check_state",
        lambda _head, _branch: "green",
        raising=False,
    )
    work = service.launch(
        "launch",
        866,
        "unsafe-resumed-bound-" + str(len(tail)),
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    session = registry.get_session(work["session_id"])
    assert session is not None
    initial_turn = work_coordinator_turn_id("work-" + work["run_key"])
    events = [
        ("user_input", {"turn_id": initial_turn}),
        ("user_input", {"turn_id": "resumed-turn"}),
        ("assistant_output", {"text": "Drover-State: done sha=" + "a" * 40}),
        ("status", {"turn_id": "resumed-turn", "payload": {"exited": 0}}),
        *tail,
    ]
    assert registry.ingest_structured_events(
        [
            {
                "event_id": f"unsafe-resumed-{index}",
                "session_id": session.session_id,
                "event_type": event_type,
                "payload": payload,
                "seq": index,
            }
            for index, (event_type, payload) in enumerate(events, start=1)
        ]
    ) == len(events)
    registry.update_session_activity(session.session_id, awaiting="input")
    assert service.update(
        "launch",
        866,
        work["run_key"],
        "complete",
        actor=WorkActor("credential:host", "worker", host_id=session.host_id),
    ) == {"outcome": "deferred"}

    assert bridge.terminal_work_done(work["run_key"]) is False
    assert (
        service.advance_deferred_completion(
            "launch", 866, signed_github_continuation=True
        )
        is None
    )
    assert len(harnessd.requests) == 1


@pytest.mark.parametrize(
    "state_line",
    [
        "Drover-State: blocked reason=waiting-for-owner",
        "Drover-State: needs-approval gate=human reason=owner-review",
    ],
)
def test_github_deferred_completion_refuses_newer_pending_worker_state(
    launch_path, monkeypatch, state_line
):
    """A later pending declaration must override the earlier exact done report."""
    service, bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    monkeypatch.setattr(
        provider,
        "exact_head_check_state",
        lambda _head, _branch: "green",
        raising=False,
    )

    work = service.launch(
        "launch",
        866,
        "deferred-completion-pending-state-" + state_line.split()[1],
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    session = registry.get_session(work["session_id"])
    assert session is not None
    turn_id = work_coordinator_turn_id("work-" + work["run_key"])
    assert (
        registry.ingest_structured_events(
            [
                {
                    "event_id": "pending-input-" + state_line.split()[1],
                    "session_id": session.session_id,
                    "event_type": "user_input",
                    "payload": {"turn_id": turn_id},
                    "seq": 1,
                },
                {
                    "event_id": "pending-done-" + state_line.split()[1],
                    "session_id": session.session_id,
                    "event_type": "assistant_output",
                    "payload": {"text": "Drover-State: done sha=" + "a" * 40},
                    "seq": 2,
                },
                {
                    "event_id": "pending-block-" + state_line.split()[1],
                    "session_id": session.session_id,
                    "event_type": "assistant_output",
                    "payload": {"text": state_line},
                    "seq": 3,
                },
                {
                    "event_id": "pending-exit-" + state_line.split()[1],
                    "session_id": session.session_id,
                    "event_type": "status",
                    "payload": {"turn_id": turn_id, "payload": {"exited": 0}},
                    "seq": 4,
                },
            ]
        )
        == 4
    )
    registry.update_session_activity(session.session_id, awaiting="input")

    assert service.update(
        "launch",
        866,
        work["run_key"],
        "complete",
        actor=WorkActor("credential:host", "worker", host_id=session.host_id),
    ) == {"outcome": "deferred"}
    continuity = FactoryObserverContinuity(service.store.path).status(
        "work-" + work["run_key"]
    )
    # The owner has not consumed either declaration, so its run projection is
    # deliberately not the terminal state source for this decision.
    assert continuity["worker_state"] != "done"
    assert registry.current_declared_state_for_turn(session.session_id, turn_id) == (
        state_line.split()[1].replace("-", "_")
    )

    assert bridge.terminal_work_done(work["run_key"]) is False
    assert (
        service.advance_deferred_completion(
            "launch", 866, signed_github_continuation=True
        )
        is None
    )
    assert len(harnessd.requests) == 1


def test_terminal_work_done_refuses_stale_done_after_newer_input(launch_path):
    """A current state row cannot lend an earlier done to the next turn."""
    service, bridge, registry, _provider, _harnessd = launch_path
    work = service.launch(
        "launch",
        866,
        "terminal-work-done-stale-input",
        5,
        actor=WorkActor("control:queue-execution", "nix"),
    )
    session = registry.get_session(work["session_id"])
    assert session is not None
    turn_id = work_coordinator_turn_id("work-" + work["run_key"])
    assert (
        registry.ingest_structured_events(
            [
                {
                    "event_id": "stale-input-exact",
                    "session_id": session.session_id,
                    "event_type": "user_input",
                    "payload": {"turn_id": turn_id},
                    "seq": 1,
                },
                {
                    "event_id": "stale-done",
                    "session_id": session.session_id,
                    "event_type": "assistant_output",
                    "payload": {"text": "Drover-State: done sha=" + "a" * 40},
                    "seq": 2,
                },
                {
                    "event_id": "stale-exit",
                    "session_id": session.session_id,
                    "event_type": "status",
                    "payload": {"turn_id": turn_id, "payload": {"exited": 0}},
                    "seq": 3,
                },
                {
                    "event_id": "stale-newer-input",
                    "session_id": session.session_id,
                    "event_type": "user_input",
                    "payload": {"turn_id": "newer-turn"},
                    "seq": 4,
                },
            ]
        )
        == 4
    )
    registry.update_session_activity(session.session_id, awaiting="input")

    assert registry.current_declared_state_for_turn(session.session_id, turn_id) is None
    assert bridge.terminal_work_done(work["run_key"]) is False


def _retain_sessionless_recovery_work_intent(
    service, bridge, provider, monkeypatch, request_key
):
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    run_key = identity(service.config.workspace_id, "launch", 866, request_key, "work")
    original_create = bridge.collector.proxy_create_harness_session

    def lost_reply(host, payload):
        return 503, '{"error":"reply lost"}'

    monkeypatch.setattr(bridge.collector, "proxy_create_harness_session", lost_reply)
    with pytest.raises(WorkDenied, match="launch uncertain"):
        service.launch(
            "launch",
            866,
            request_key,
            5,
            actor=WorkActor("control:operator", "nix"),
        )
    monkeypatch.setattr(
        bridge.collector, "proxy_create_harness_session", original_create
    )
    return run_key


def _retain_sessionless_recovery_peer(
    service, bridge, provider, request_key, *, run_role="work", dispatch_target=True
):
    run_key = identity(
        service.config.workspace_id, "launch", 866, request_key, run_role
    )
    service.store.intent(
        "control:queue-execution",
        REF,
        "launch",
        run_key,
        run_role,
        0,
        "goal:launch",
    )
    binding = bridge.prepare_work_coordinator_binding(
        run_key,
        run_role,
        REF,
        "launch",
        authority={
            "labels": provider.item["operator_authority_labels"],
            "local_candidate_number": 866,
        },
        dispatch_target=(
            next(iter(bridge.eligible("launch")))
            if dispatch_target is True
            else (dispatch_target if isinstance(dispatch_target, tuple) else None)
        ),
    )
    service.store.bind_work_coordinator_launch(run_key, binding)
    return run_key


def _recover_args(run_key):
    return {"goal_id": "launch", "number": 866, "run_key": run_key, "estimated_cost": 5}


def _recovery_actor():
    return WorkActor("control:queue-execution", "nix")


def _register_unusable_recovery_host(registry):
    registry.register_host(
        host_id="offline-recovery-host",
        display_name="Offline recovery host",
        kind="linux",
        connection_kind="relay",
        capabilities={"harnesses": []},
        status="offline",
    )


def test_exact_github_recovery_retries_signed_sessionless_intent_once(
    launch_path, monkeypatch
):
    """Recovery keeps the original row/key and never repeats a found session."""
    service, bridge, _registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    original_create = bridge.collector.proxy_create_harness_session
    request_key = "operator-key-retained-only-in-run-key"
    run_key = identity(service.config.workspace_id, "launch", 866, request_key, "work")

    def lost_reply(host, payload):
        return 503, '{"error":"reply lost"}'

    monkeypatch.setattr(bridge.collector, "proxy_create_harness_session", lost_reply)
    with pytest.raises(WorkDenied, match="launch uncertain"):
        service.launch(
            "launch",
            866,
            request_key,
            5,
            actor=WorkActor("control:operator", "nix"),
        )
    retained = service.store.links(run_key=run_key)[0]
    assert retained["session_id"] is None
    assert retained["actor_principal"] == "control:operator"
    assert (
        json.loads(retained["work_coordinator_binding_json"])[
            "github_event_delivery_profile_revision"
        ]
        == service.config.goals[0].github_acceptance_profiles["866"].revision
    )
    assert (
        json.loads(retained["work_coordinator_binding_json"])["dispatch_host_id"]
        == "launch-host"
    )
    assert bridge.resolve(run_key) is None
    automatic_key = identity(
        service.config.workspace_id,
        "launch",
        866,
        "automatic-intent-retained-as-auditable-history",
        "work",
    )
    service.store.intent(
        "control:queue-execution",
        REF,
        "launch",
        automatic_key,
        "work",
        0,
        "goal:launch",
    )
    automatic_binding = bridge.prepare_work_coordinator_binding(
        automatic_key,
        "work",
        REF,
        "launch",
        authority={
            "labels": provider.item["operator_authority_labels"],
            "local_candidate_number": 866,
        },
        dispatch_target=next(iter(bridge.eligible("launch"))),
    )
    service.store.bind_work_coordinator_launch(automatic_key, automatic_binding)
    assert bridge.resolve(automatic_key) is None

    monkeypatch.setattr(
        bridge.collector, "proxy_create_harness_session", original_create
    )
    recovered = service.call(
        "recover",
        {"goal_id": "launch", "number": 866, "run_key": run_key, "estimated_cost": 5},
        WorkActor("control:queue-execution", "nix"),
    )

    assert recovered["run_key"] == run_key
    assert recovered["session_id"] == "stub-session-1"
    assert recovered["actor_principal"] == "control:operator"
    assert recovered["failure_count"] == 0
    assert len(harnessd.requests) == 1
    automatic = service.store.links(run_key=automatic_key)[0]
    assert automatic["session_id"] is None
    assert automatic["actor_principal"] == "control:queue-execution"
    assert json.loads(automatic["work_coordinator_binding_json"]) == automatic_binding
    assert (
        service.call(
            "recover",
            {
                "goal_id": "launch",
                "number": 866,
                "run_key": run_key,
                "estimated_cost": 5,
            },
            WorkActor("control:queue-execution", "nix"),
        )["id"]
        == recovered["id"]
    )
    assert len(harnessd.requests) == 1


def test_github_recovery_rejects_unknown_or_no_longer_current_intents(
    launch_path, monkeypatch
):
    service, bridge, _registry, provider, _harnessd = launch_path
    scope = _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    request_key = "recovery-rejections"
    run_key = identity(service.config.workspace_id, "launch", 866, request_key, "work")

    def lost_reply(host, payload):
        return 503, '{"error":"reply lost"}'

    monkeypatch.setattr(bridge.collector, "proxy_create_harness_session", lost_reply)
    with pytest.raises(WorkDenied, match="launch uncertain"):
        service.launch(
            "launch",
            866,
            request_key,
            5,
            actor=WorkActor("control:operator", "nix"),
        )
    args = {"goal_id": "launch", "number": 866, "run_key": run_key, "estimated_cost": 5}
    with pytest.raises(PermissionError, match="exact persisted intent"):
        service.call(
            "recover",
            {**args, "run_key": "not-the-retained-key"},
            WorkActor("control:queue-execution", "nix"),
        )
    with pytest.raises(PermissionError, match="exact persisted intent"):
        service.call(
            "recover",
            {**args, "number": 867},
            WorkActor("control:queue-execution", "nix"),
        )
    with pytest.raises(PermissionError, match="coordinator required"):
        service.call("recover", args, WorkActor("credential:worker", "worker"))

    provider.acceptance_source = lambda _ref: {
        "profile": "0" * 64,
        "head": "a" * 40,
        "branch": "main",
        "pull": 9,
        "repo": scope.repo,
    }
    with pytest.raises(WorkDenied, match="source changed"):
        service.call("recover", args, WorkActor("control:queue-execution", "nix"))
    provider.acceptance_source = lambda _ref: {
        "profile": scope.github_acceptance_profiles["866"].revision,
        "head": "a" * 40,
        "branch": "main",
        "pull": 9,
        "repo": scope.repo,
    }
    original_binding = service.store.links(run_key=run_key)[0][
        "work_coordinator_binding_json"
    ]
    with service.store.connection() as con:
        con.execute(
            "UPDATE execution_links SET work_coordinator_binding_json = ? WHERE run_key = ?",
            ["{}", run_key],
        )
    with pytest.raises(WorkDenied, match="binding is invalid"):
        service.call("recover", args, WorkActor("control:queue-execution", "nix"))
    with service.store.connection() as con:
        con.execute(
            "UPDATE execution_links SET work_coordinator_binding_json = ? WHERE run_key = ?",
            [original_binding, run_key],
        )

    service.config = service.config.model_copy(
        update={
            "goals": [scope.model_copy(update={"github_event_delivery_profiles": {}})]
        }
    )
    with pytest.raises(PermissionError, match="recovery is not installed"):
        service.call("recover", args, WorkActor("control:queue-execution", "nix"))
    assert service.store.links(run_key=run_key)[0]["session_id"] is None
    assert bridge.resolve(run_key) is None


def test_github_recovery_ignores_unrelated_offline_host(launch_path, monkeypatch):
    service, bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    target_key = _retain_sessionless_recovery_work_intent(
        service, bridge, provider, monkeypatch, "offline-target"
    )
    peer_key = _retain_sessionless_recovery_peer(
        service, bridge, provider, "offline-peer"
    )
    _register_unusable_recovery_host(registry)

    recovered = service.call("recover", _recover_args(target_key), _recovery_actor())

    target = service.store.links(run_key=target_key)[0]
    peer = service.store.links(run_key=peer_key)[0]
    assert recovered["id"] == target["id"]
    assert target["session_id"] == "stub-session-1"
    assert target["failure_count"] == 0
    assert peer["session_id"] is None
    assert peer["failure_count"] == 0
    assert len(harnessd.requests) == 1


@pytest.mark.parametrize("unrelated_offline", [False, True])
def test_github_recovery_refuses_legacy_sessionless_peer(
    launch_path, monkeypatch, unrelated_offline
):
    """A target-bound retry cannot declare an unsigned peer absent."""
    service, bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    target_key = _retain_sessionless_recovery_work_intent(
        service, bridge, provider, monkeypatch, "target-with-legacy-peer"
    )
    peer_key = _retain_sessionless_recovery_peer(
        service, bridge, provider, "legacy-peer", dispatch_target=False
    )
    if unrelated_offline:
        _register_unusable_recovery_host(registry)

    with pytest.raises(WorkDenied, match="persisted launch target is not bound"):
        service.call("recover", _recover_args(target_key), _recovery_actor())

    assert service.store.links(run_key=target_key)[0]["session_id"] is None
    assert service.store.links(run_key=peer_key)[0]["session_id"] is None
    assert harnessd.requests == []


def test_github_recovery_refuses_peer_with_offline_signed_target(
    launch_path, monkeypatch
):
    service, bridge, registry, provider, harnessd = launch_path
    scope = _install_github_recovery_profile(service, bridge, provider)
    target_key = _retain_sessionless_recovery_work_intent(
        service, bridge, provider, monkeypatch, "target-with-offline-peer"
    )
    _register_unusable_recovery_host(registry)
    scope = scope.model_copy(
        update={
            "execution_cwds": {
                **scope.execution_cwds,
                "offline-recovery-host": "/repo/offline",
            }
        }
    )
    service.config = service.config.model_copy(update={"goals": [scope]})
    bridge.config = service.config
    peer_key = _retain_sessionless_recovery_peer(
        service,
        bridge,
        provider,
        "offline-signed-peer",
        dispatch_target=("offline-recovery-host", "codex"),
    )

    with pytest.raises(WorkDenied, match="harness inspection unavailable"):
        service.call("recover", _recover_args(target_key), _recovery_actor())

    assert service.store.links(run_key=target_key)[0]["session_id"] is None
    assert service.store.links(run_key=peer_key)[0]["session_id"] is None
    assert harnessd.requests == []


def test_same_key_event_launch_refuses_unbound_target_even_when_session_exists(
    launch_path, monkeypatch
):
    service, bridge, _registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    request_key = "event-launch-legacy-target"
    target_key = _retain_sessionless_recovery_work_intent(
        service, bridge, provider, monkeypatch, request_key
    )
    binding = json.loads(
        service.store.links(run_key=target_key)[0]["work_coordinator_binding_json"]
    )
    binding.pop("binding_signature")
    binding.pop("dispatch_host_id")
    binding.pop("dispatch_harness")
    binding["binding_signature"] = sign_work_coordinator_continuity(
        binding, bridge.collector.work_coordinator_continuity_secret
    )
    with service.store.connection() as con:
        con.execute(
            "UPDATE execution_links SET work_coordinator_binding_json = ? WHERE run_key = ?",
            [json.dumps(binding, sort_keys=True, separators=(",", ":")), target_key],
        )
    # The historical daemon may have created a session, but without the target
    # proof this event-delivery retry must not discover or associate it.
    harnessd.sessions["legacy-target-session"] = {
        "session_id": "legacy-target-session",
        "client_session_id": target_key,
        "harness": "codex",
        "mode": "structured",
        "status": "running",
        "cwd": "/repo/drover",
    }

    with pytest.raises(WorkDenied, match="persisted launch target is not bound"):
        service.launch(
            "launch",
            866,
            request_key,
            5,
            actor=WorkActor("control:operator", "nix"),
        )

    assert service.store.links(run_key=target_key)[0]["session_id"] is None
    assert harnessd.requests == []


def test_same_key_event_launch_refuses_no_longer_eligible_target(
    launch_path, monkeypatch
):
    service, bridge, _registry, provider, harnessd = launch_path
    scope = _install_github_recovery_profile(service, bridge, provider)
    request_key = "event-launch-target-no-longer-eligible"
    target_key = _retain_sessionless_recovery_work_intent(
        service, bridge, provider, monkeypatch, request_key
    )
    unavailable = scope.model_copy(update={"execution_cwds": {}})
    service.config = service.config.model_copy(update={"goals": [unavailable]})
    bridge.config = service.config

    with pytest.raises(WorkDenied, match="persisted launch target is unavailable"):
        service.launch(
            "launch",
            866,
            request_key,
            5,
            actor=WorkActor("control:operator", "nix"),
        )

    assert service.store.links(run_key=target_key)[0]["session_id"] is None
    assert harnessd.requests == []


def test_same_key_non_event_legacy_intent_keeps_existing_compatibility(launch_path):
    """Only the installed event-delivery profile gets target-bound retries."""
    service, bridge, _registry, provider, harnessd = launch_path
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    request_key = "ordinary-legacy-sessionless-intent"
    run_key = identity(service.config.workspace_id, "launch", 866, request_key, "work")
    service.store.intent(
        "control:operator", REF, "launch", run_key, "work", 0, "goal:launch"
    )
    binding = bridge.prepare_work_coordinator_binding(
        run_key,
        "work",
        REF,
        "launch",
        authority={
            "labels": provider.item["operator_authority_labels"],
            "local_candidate_number": 866,
        },
    )
    service.store.bind_work_coordinator_launch(run_key, binding)

    launched = service.launch(
        "launch",
        866,
        request_key,
        5,
        actor=WorkActor("control:operator", "nix"),
    )

    assert launched["session_id"] == "stub-session-1"
    assert len(harnessd.requests) == 1


def test_same_key_nonserialized_event_work_retry_keeps_signed_target(
    launch_path, monkeypatch
):
    """An event-profile work retry without serialization keeps its old route."""
    service, bridge, registry, provider, harnessd = launch_path
    scope = _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = []
    launch_host = next(
        host for host in registry.list_hosts() if host.host_id == "launch-host"
    )
    registry.register_host(
        host_id="other-host",
        display_name="Other eligible host",
        kind=launch_host.kind,
        local_url=harnessd.url,
        connection_kind=launch_host.connection_kind,
        capabilities=launch_host.capabilities,
        status="online",
    )
    scope = scope.model_copy(
        update={
            "execution_cwds": {
                **scope.execution_cwds,
                "other-host": "/repo/other",
            }
        }
    )
    service.config = service.config.model_copy(update={"goals": [scope]})
    bridge.config = service.config
    request_key = "nonserialized-work-retry"
    run_key = identity(service.config.workspace_id, "launch", 866, request_key, "work")
    service.store.intent(
        "control:operator", REF, "launch", run_key, "work", 0, "goal:launch"
    )
    binding = bridge.prepare_work_coordinator_binding(
        run_key,
        "work",
        REF,
        "launch",
        authority={"labels": [], "local_candidate_number": 866},
        dispatch_target=("launch-host", "codex"),
    )
    assert "delivery_role" not in binding
    service.store.bind_work_coordinator_launch(run_key, binding)
    with service.store.connection() as con:
        con.execute(
            "UPDATE execution_links SET created_at = now() - interval '11 minutes', updated_at = now() - interval '11 minutes' WHERE run_key = ?",
            [run_key],
        )
    calls = []

    def false_preflight(candidate):
        calls.append(candidate)
        return False

    monkeypatch.setattr(bridge, "reserve_work_coordinator_launch", false_preflight)
    monkeypatch.setattr(
        "drover.server.work_queue.service.route",
        lambda _accounts, _policy, _estimate, eligible: (
            ("other-host", "codex")
            if ("other-host", "codex") in eligible
            else next(iter(eligible))
        ),
    )

    retried = service.launch(
        "launch",
        866,
        request_key,
        5,
        actor=WorkActor("control:operator", "nix"),
    )

    assert retried["session_id"] == "stub-session-1"
    assert retried["failure_count"] == 1
    assert len(calls) == 1
    assert harnessd.requests[0]["cwd"] == "/repo/drover"
    assert (
        harnessd.requests[0]["work_coordinator_continuity"]
        == json.loads(
            service.store.links(run_key=run_key)[0]["work_coordinator_binding_json"]
        )
        == binding
    )


def test_same_key_event_verify_retry_keeps_signed_target_after_false_preflight(
    launch_path, monkeypatch
):
    """A stale verifier retry cannot reroute after a non-reserving preflight."""
    service, bridge, registry, provider, harnessd = launch_path
    scope = _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    provider.item["labels"] = [
        {"name": "status:review"},
        {"name": "agent:nix"},
        {"name": "goal:launch"},
    ]
    launch_host = next(
        host for host in registry.list_hosts() if host.host_id == "launch-host"
    )
    registry.register_host(
        host_id="other-host",
        display_name="Other eligible host",
        kind=launch_host.kind,
        local_url=harnessd.url,
        connection_kind=launch_host.connection_kind,
        capabilities=launch_host.capabilities,
        status="online",
    )
    scope = scope.model_copy(
        update={
            "execution_cwds": {
                **scope.execution_cwds,
                "other-host": "/repo/other",
            }
        }
    )
    service.config = service.config.model_copy(update={"goals": [scope]})
    bridge.config = service.config
    parent_key = identity(
        service.config.workspace_id, "launch", 866, "verify-retry-parent", "work"
    )
    service.store.intent(
        "control:operator", REF, "launch", parent_key, "work", 0, "goal:launch"
    )
    service.store.associate(parent_key, "terminal-parent-session")
    request_key, verify_key = verification_identity(
        service.config.workspace_id,
        "launch",
        866,
        parent_key,
        provider.acceptance_source(REF),
    )
    service.store.intent(
        "control:operator", REF, "launch", verify_key, "verify", 0, "goal:launch"
    )
    binding = bridge.prepare_work_coordinator_binding(
        verify_key,
        "verify",
        REF,
        "launch",
        authority={
            "labels": provider.item["operator_authority_labels"],
            "local_candidate_number": 866,
        },
        dispatch_target=("launch-host", "codex"),
    )
    service.store.bind_work_coordinator_launch(verify_key, binding)
    with service.store.connection() as con:
        con.execute(
            "UPDATE execution_links SET created_at = now() - interval '11 minutes', updated_at = now() - interval '11 minutes' WHERE run_key = ?",
            [verify_key],
        )
    calls = []

    def false_preflight(candidate):
        calls.append(candidate)
        return False

    monkeypatch.setattr(bridge, "reserve_work_coordinator_launch", false_preflight)
    monkeypatch.setattr(
        "drover.server.work_queue.service.route",
        lambda _accounts, _policy, _estimate, eligible: (
            (
                "other-host",
                "codex",
            )
            if ("other-host", "codex") in eligible
            else next(iter(eligible))
        ),
    )

    retried = service.launch(
        "launch",
        866,
        request_key,
        5,
        actor=WorkActor("control:operator", "nix"),
        run_role="verify",
        parent_session_id="terminal-parent-session",
        verified_terminal_parent=True,
    )

    assert retried["session_id"] == "stub-session-1"
    assert len(calls) == 1
    assert harnessd.requests[0]["harness"] == "codex"
    assert harnessd.requests[0]["cwd"] == "/repo/drover"
    assert (
        harnessd.requests[0]["work_coordinator_continuity"]
        == json.loads(
            service.store.links(run_key=verify_key)[0]["work_coordinator_binding_json"]
        )
        == binding
    )


def test_github_recovery_refuses_offline_signed_target(launch_path, monkeypatch):
    service, bridge, registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    target_key = _retain_sessionless_recovery_work_intent(
        service, bridge, provider, monkeypatch, "offline-signed-target"
    )
    target = next(
        host for host in registry.list_hosts() if host.host_id == "launch-host"
    )
    registry.register_host(
        host_id=target.host_id,
        display_name=target.display_name,
        kind=target.kind,
        local_url=target.local_url,
        tailscale_url=target.tailscale_url,
        connection_kind=target.connection_kind,
        capabilities=target.capabilities,
        status="offline",
    )

    with pytest.raises(WorkDenied, match="harness inspection unavailable"):
        service.call("recover", _recover_args(target_key), _recovery_actor())

    assert service.store.links(run_key=target_key)[0]["session_id"] is None
    assert harnessd.requests == []


def test_github_recovery_associates_lost_reply_from_its_signed_target(
    launch_path, monkeypatch
):
    service, bridge, _registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    target_key = _retain_sessionless_recovery_work_intent(
        service, bridge, provider, monkeypatch, "signed-target-lost-reply"
    )
    binding = json.loads(
        service.store.links(run_key=target_key)[0]["work_coordinator_binding_json"]
    )
    harnessd.sessions["original-target-session"] = {
        "session_id": "original-target-session",
        "client_session_id": target_key,
        "harness": binding["dispatch_harness"],
        "mode": "structured",
        "status": "running",
        "cwd": "/repo/drover",
    }

    recovered = service.call("recover", _recover_args(target_key), _recovery_actor())

    assert recovered["session_id"] == "original-target-session"
    assert harnessd.requests == []


@pytest.mark.parametrize("change", ["missing", "unknown"])
def test_github_recovery_refuses_unbound_or_changed_signed_target(
    launch_path, monkeypatch, change
):
    service, bridge, _registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    target_key = _retain_sessionless_recovery_work_intent(
        service, bridge, provider, monkeypatch, "target-" + change
    )
    binding = json.loads(
        service.store.links(run_key=target_key)[0]["work_coordinator_binding_json"]
    )
    binding.pop("binding_signature")
    if change == "missing":
        binding.pop("dispatch_host_id")
        binding.pop("dispatch_harness")
        reason = "persisted launch target is not bound"
    else:
        binding["dispatch_host_id"] = "different-host"
        reason = "persisted launch target is unavailable"
    binding["binding_signature"] = sign_work_coordinator_continuity(
        binding, bridge.collector.work_coordinator_continuity_secret
    )
    with service.store.connection() as con:
        con.execute(
            "UPDATE execution_links SET work_coordinator_binding_json = ? WHERE run_key = ?",
            [json.dumps(binding, sort_keys=True, separators=(",", ":")), target_key],
        )

    with pytest.raises(WorkDenied, match=reason):
        service.call("recover", _recover_args(target_key), _recovery_actor())

    assert service.store.links(run_key=target_key)[0]["session_id"] is None
    assert harnessd.requests == []


def test_github_recovery_refuses_found_peer(launch_path, monkeypatch):
    service, bridge, _registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    target_key = _retain_sessionless_recovery_work_intent(
        service, bridge, provider, monkeypatch, "found-peer-target"
    )
    peer_key = _retain_sessionless_recovery_peer(
        service, bridge, provider, "found-peer", run_role="verify"
    )
    harnessd.sessions["peer-session"] = {
        "session_id": "peer-session",
        "client_session_id": peer_key,
        "harness": "codex",
        "mode": "structured",
        "status": "running",
        "cwd": "/repo/drover",
    }

    with pytest.raises(WorkDenied, match="existing execution requires inspection"):
        service.call("recover", _recover_args(target_key), _recovery_actor())
    assert service.store.links(run_key=target_key)[0]["session_id"] is None
    assert service.store.links(run_key=peer_key)[0]["session_id"] is None
    assert harnessd.requests == []


def test_github_recovery_refuses_unresolvable_persisted_session(
    launch_path, monkeypatch
):
    service, bridge, _registry, provider, harnessd = launch_path
    _install_github_recovery_profile(service, bridge, provider)
    unresolvable_key = _retain_sessionless_recovery_work_intent(
        service, bridge, provider, monkeypatch, "persisted-missing-session"
    )
    service.store.associate(unresolvable_key, "missing-retained-session")
    with pytest.raises(WorkDenied, match="persisted launch session is unavailable"):
        service.call("recover", _recover_args(unresolvable_key), _recovery_actor())
    assert (
        service.store.links(run_key=unresolvable_key)[0]["session_id"]
        == "missing-retained-session"
    )
    assert harnessd.requests == []


def test_github_verify_recovery_requires_terminal_parent_and_current_checks(
    launch_path, monkeypatch
):
    service, bridge, _registry, provider, harnessd = launch_path
    scope = _install_github_recovery_profile(service, bridge, provider)
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    provider.item["labels"] = [
        {"name": "status:review"},
        {"name": "agent:nix"},
        {"name": "goal:launch"},
    ]
    source = provider.acceptance_source(REF)
    parent_key = identity(
        service.config.workspace_id, "launch", 866, "terminal-parent", "work"
    )
    service.store.intent(
        "control:operator", REF, "launch", parent_key, "work", 0, "goal:launch"
    )
    service.store.associate(parent_key, "terminal-parent-session")
    _request_key, verify_key = verification_identity(
        service.config.workspace_id, "launch", 866, parent_key, source
    )
    service.store.intent(
        "control:operator", REF, "launch", verify_key, "verify", 0, "goal:launch"
    )
    binding = bridge.prepare_work_coordinator_binding(
        verify_key,
        "verify",
        REF,
        "launch",
        authority={
            "labels": provider.item["operator_authority_labels"],
            "local_candidate_number": 866,
        },
        dispatch_target=next(iter(bridge.eligible("launch"))),
    )
    service.store.bind_work_coordinator_launch(verify_key, binding)
    monkeypatch.setattr(bridge, "terminal_work_done", lambda key: False)
    monkeypatch.setattr(
        provider, "exact_head_check_state", lambda head, branch: "green", raising=False
    )

    with pytest.raises(WorkDenied, match="parent is not terminal"):
        service.call("recover", _recover_args(verify_key), _recovery_actor())
    assert harnessd.requests == []

    monkeypatch.setattr(bridge, "terminal_work_done", lambda key: key == parent_key)
    monkeypatch.setattr(
        provider, "exact_head_check_state", lambda head, branch: "pending"
    )
    with pytest.raises(WorkDenied, match="required checks are not green"):
        service.call("recover", _recover_args(verify_key), _recovery_actor())
    monkeypatch.setattr(
        provider, "exact_head_check_state", lambda head, branch: "failed"
    )
    with pytest.raises(WorkDenied, match="required checks are not green"):
        service.call("recover", _recover_args(verify_key), _recovery_actor())
    assert harnessd.requests == []

    provider.acceptance_source = lambda _ref: {
        **source,
        "profile": "0" * 64,
        "repo": scope.repo,
    }
    monkeypatch.setattr(
        provider, "exact_head_check_state", lambda head, branch: "green"
    )
    with pytest.raises(WorkDenied, match="source changed"):
        service.call("recover", _recover_args(verify_key), _recovery_actor())
    provider.acceptance_source = lambda _ref: source

    recovered = service.call("recover", _recover_args(verify_key), _recovery_actor())
    assert recovered["run_key"] == verify_key
    assert recovered["session_id"] == "stub-session-1"
    assert len(harnessd.requests) == 1


def test_serialized_launch_defers_before_daemon_create_until_terminal_ack(
    launch_path,
):
    """A held integration key must not create an unbound daemon session."""
    service, _bridge, _registry, provider, harnessd = launch_path
    items = {}
    for number in (866, 867):
        items[number] = {
            "number": number,
            "state": "open",
            "body": "Launch a trivial worker turn.",
            "created_at": "2026-10-27T00:00:00Z",
            "labels": [
                {"name": "status:queued"},
                {"name": "agent:nix"},
                {"name": "goal:launch"},
                {"name": "delivery:integration"},
            ],
            "operator_authority_labels": ["delivery:integration"],
        }

    def get_item(ref):
        return items[ref.number]

    def set_labels(ref, labels):
        items[ref.number]["labels"] = [{"name": label} for label in labels]

    provider.get_item = get_item
    provider.set_labels = set_labels
    provider.list_items = lambda: list(items.values())
    worker = QueueExecutionWorker(service)
    worker.reconciler.providers["launch"] = provider
    worker.process_once()
    first = service.store.links(goal_id="launch", number=866)[0]
    first_run = "work-" + first["run_key"]

    # The ordinary queue worker sees both queued items. It starts the first
    # and defers the second before the daemon POST while the key is held.
    second_intent = service.store.links(goal_id="launch", number=867)[0]
    assert second_intent["session_id"] is None
    assert len(harnessd.requests) == 1
    assert worker.report()["execution"]["recent_launch_failures"] == [
        {"goal_id": "launch", "item_number": 867, "category": "work_denied"}
    ]

    continuity = FactoryObserverContinuity(service.store.path)
    lease = continuity.lease(first_run, owner_id="drover:owner/launch")
    fence = {"owner_id": "drover:owner/launch", "owner_epoch": lease["owner_epoch"]}
    start = continuity.consume(first_run, **fence)
    continuity.action_intent(
        first_run,
        **fence,
        wake_id=start["event_id"],
        action_fingerprint=start["action_id"],
        artifact="fixture:start-observed",
    )
    continuity.acknowledge(
        first_run,
        **fence,
        event_id=start["event_id"],
        checkpoint="start observed",
    )
    done = continuity.report(
        first_run,
        source="fixture",
        source_event_id="integration-terminal",
        subject=first["session_id"],
        sequence=1,
        kind="worker_done",
        summary="serialized fixture worker completed",
    )
    terminal = continuity.consume(first_run, **fence)
    continuity.action_intent(
        first_run,
        **fence,
        wake_id=done,
        action_fingerprint=terminal["action_id"],
        artifact="fixture:terminal-effect",
    )
    continuity.acknowledge(
        first_run,
        **fence,
        event_id=done,
        checkpoint="terminal effect verified",
    )

    # The same ordinary queue worker now sees the released key, reserves
    # generation two for the persisted signed intent, and posts one create.
    worker.process_once()
    second = service.store.links(goal_id="launch", number=867)[0]
    assert second["session_id"] == "stub-session-2"
    assert len(harnessd.requests) == 2
    successor = continuity.status("work-" + second["run_key"])[
        "integration_serialization"
    ]
    assert successor == {
        "repository": "arniesaha/drover",
        "key": "main-write",
        "generation": 2,
        "owner_epoch": 0,
        "state": "reserved",
        "held_by_run": True,
    }


def test_native_owner_explicit_integration_label_claims_configured_reservation(
    launch_path,
):
    service, _bridge, _registry, provider, harnessd = launch_path
    provider.item["operator_authority_labels"] = ["delivery:integration"]
    worker = QueueExecutionWorker(service)
    worker.reconciler.providers["launch"] = service.providers["launch"]

    worker.process_once()

    binding = harnessd.requests[0]["work_coordinator_continuity"]
    assert binding["delivery_role"] == "integration_serialized"
    assert binding["repository"] == "arniesaha/drover"
    assert binding["serialization_key"] == "main-write"


def test_failed_intent_refreshes_age_before_relaunch(launch_path):
    service, _bridge, _registry, _provider, harnessd = launch_path
    request_key = "failed-intent"
    run_key = identity(service.config.workspace_id, "launch", 866, request_key, "work")
    row = service.store.intent(
        "control:test",
        REF,
        "launch",
        run_key,
        "work",
        0,
        "goal:launch",
    )
    with service.store.connection() as con:
        con.execute(
            "UPDATE execution_links SET created_at = now() - interval '11 minutes', "
            "updated_at = now() - interval '11 minutes' WHERE id = ?",
            [row["id"]],
        )
    service.store.failure(run_key, 1)
    refreshed = service.store.links(run_key=run_key)[0]
    assert refreshed["updated_at"] > refreshed["created_at"] + timedelta(minutes=10)
    with pytest.raises(WorkDenied, match="launch intent uncertain"):
        service.launch(
            "launch",
            866,
            request_key,
            5,
            actor=WorkActor("control:queue-execution", "nix"),
        )
    with service.store.connection() as con:
        con.execute(
            "UPDATE execution_links SET updated_at = now() - interval '11 minutes' WHERE id = ?",
            [row["id"]],
        )
    relaunch = service.launch(
        "launch", 866, request_key, 5, actor=WorkActor("control:queue-execution", "nix")
    )
    assert relaunch["session_id"] == "stub-session-1"
    assert relaunch["failure_count"] == 2
    assert len(harnessd.requests) == 1


def test_sessionless_orphan_stays_denied_until_its_refreshed_window_expires(
    launch_path,
):
    service, _bridge, _registry, _provider, _harnessd = launch_path
    row = service.store.intent(
        "control:test",
        REF,
        "launch",
        "fresh-orphan",
        "work",
        0,
        "goal:launch",
    )
    with service.store.connection() as con:
        con.execute(
            "UPDATE execution_links SET created_at = now() - interval '11 minutes', "
            "updated_at = now() - interval '1 minute' WHERE id = ?",
            [row["id"]],
        )
    with pytest.raises(Exception, match="existing execution requires inspection"):
        service.launch(
            "launch",
            866,
            "new-request",
            5,
            actor=WorkActor("control:queue-execution", "nix"),
        )


def test_resolve_skips_detached_relay_and_finds_the_reachable_host(launch_path):
    service, bridge, registry, _provider, harnessd = launch_path
    registry.register_host(
        host_id="detached-relay",
        display_name="Detached relay",
        kind="linux",
        connection_kind="relay",
        capabilities={"harnesses": []},
        status="online",
    )
    harnessd.sessions["remote-session"] = {
        "session_id": "remote-session",
        "client_session_id": "remote-key",
        "harness": "codex",
        "status": "running",
    }
    service.store.intent(
        "control:test",
        REF,
        "launch",
        "remote-key",
        "work",
        0,
        "goal:launch",
    )

    session = bridge.resolve("remote-key")

    assert session and session.session_id == "remote-session"


def test_stale_intent_with_detached_relay_stays_denied_without_relaunch(launch_path):
    service, _bridge, registry, _provider, harnessd = launch_path
    registry.register_host(
        host_id="detached-relay",
        display_name="Detached relay",
        kind="linux",
        connection_kind="relay",
        capabilities={"harnesses": []},
        status="online",
    )
    request_key = "uninspectable-intent"
    run_key = identity(service.config.workspace_id, "launch", 866, request_key, "work")
    row = service.store.intent(
        "control:test",
        REF,
        "launch",
        run_key,
        "work",
        0,
        "goal:launch",
    )
    with service.store.connection() as con:
        con.execute(
            "UPDATE execution_links SET created_at = now() - interval '11 minutes', "
            "updated_at = now() - interval '11 minutes' WHERE id = ?",
            [row["id"]],
        )

    with pytest.raises(WorkDenied, match="harness inspection unavailable"):
        service.launch(
            "launch",
            866,
            request_key,
            5,
            actor=WorkActor("control:queue-execution", "nix"),
        )

    assert service.store.links(run_key=run_key)[0]["failure_count"] == 0
    assert harnessd.requests == []
