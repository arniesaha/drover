"""Live GitHub hints: verified delivery in, WebSocket frame out."""

import hashlib
import hmac
import json
import socket
from types import SimpleNamespace

import pytest

from drover.schema import bootstrap
from drover.server.harness.websocket import client_handshake, recv_frame
from drover.server.metrics import MetricsCollector
from drover.server.web.app import start_metrics_server
from drover.server.web.auth import AuthSettings
from drover.server.web.credentials import CredentialStore
from drover.server.work_queue.github_events import GitHubSignals, GitHubWebhookReceiver

SHA = "a" * 40


class _Store:
    def __init__(self):
        self.seen = set()

    def persist_github_webhook(self, *, delivery_id, event_type, payload):
        fresh = delivery_id not in self.seen
        self.seen.add(delivery_id)
        return fresh


@pytest.fixture
def receiver(monkeypatch):
    monkeypatch.setenv("TEST_HOOK_SECRET", "s3cret")
    return GitHubWebhookReceiver(
        _Store(), SimpleNamespace(secret_env="TEST_HOOK_SECRET", max_body_bytes=131072)
    )


def _deliver(receiver, event, payload, delivery="d1", secret=b"s3cret"):
    body = json.dumps(payload).encode()
    signature = hmac.new(secret, body, hashlib.sha256).hexdigest()
    return receiver.accept(
        {
            "X-Hub-Signature-256": "sha256=" + signature,
            "X-GitHub-Delivery": delivery,
            "X-GitHub-Event": event,
        },
        body,
    )[0]


def _run(repo="o/r", **extra):
    run = {"id": 7, "head_sha": SHA, "pull_requests": [{"number": 3}], **extra}
    return {
        "action": "completed",
        "repository": {"full_name": repo},
        "workflow_run": run,
    }


def test_only_new_verified_deliveries_signal(receiver):
    assert _deliver(receiver, "workflow_run", _run(), secret=b"wrong") == 401
    assert receiver.signals.wait(0, 0) == (0, [])
    assert _deliver(receiver, "workflow_run", _run()) == 202
    assert _deliver(receiver, "workflow_run", _run()) == 202
    assert receiver.signals.wait(0, 0) == (
        1,
        [
            {
                "event": "workflow_run",
                "action": "completed",
                "repo": "o/r",
                "head_sha": SHA,
                "pull_requests": [3],
                "run_id": 7,
            }
        ],
    )


def test_pull_request_and_malformed_payloads(receiver):
    payload = {
        "action": "closed",
        "number": 9,
        "repository": {"full_name": "o/r"},
        "pull_request": {"head": {"sha": SHA}},
    }
    assert _deliver(receiver, "pull_request", payload, "a") == 202
    odd = {"action": 1, "repository": "x", "check_run": {"pull_requests": 5}}
    assert _deliver(receiver, "check_run", odd, "b") == 202
    _, signals = receiver.signals.wait(0, 0)
    assert signals[0]["pull_requests"] == [9]
    assert signals[0]["head_sha"] == SHA


def test_listener_slots_are_bounded_and_reusable():
    signals = GitHubSignals(max_listeners=1)
    assert signals.join() == 0
    assert signals.join() is None
    signals.leave()
    assert signals.join() == 0


@pytest.fixture
def hub(tmp_path, receiver):
    db = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=db)
    collector = MetricsCollector(
        duckdb_path=db, incoming_dir=tmp_path / "incoming", summarizer_report={}
    )
    collector.work_control = SimpleNamespace(github_webhooks=receiver)
    credentials = CredentialStore(tmp_path / "credentials.json")
    server = start_metrics_server(
        host="127.0.0.1",
        port=0,
        collector=collector,
        auth=AuthSettings(enabled=True, api_token="operator", credentials=credentials),
    )
    yield SimpleNamespace(port=server.server_address[1], credentials=credentials)
    server.shutdown()
    server.server_close()


def _connect(hub, query, token="operator"):
    sock = socket.create_connection(("127.0.0.1", hub.port), timeout=5)
    client_handshake(
        sock,
        host=f"127.0.0.1:{hub.port}",
        path="/integrations/github/events/stream" + query,
        headers={"Authorization": f"Bearer {token}"},
    )
    sock.settimeout(5)
    return sock


def test_stream_pushes_only_the_requested_repo(hub, receiver):
    sock = _connect(hub, "?repo=o/r")
    try:
        _deliver(receiver, "workflow_run", _run("o/other"), "a")
        _deliver(receiver, "workflow_run", _run(), "b")
        assert json.loads(recv_frame(sock).payload)["repo"] == "o/r"
    finally:
        sock.close()


def test_stream_requires_a_repo(hub):
    with pytest.raises(Exception, match="400"):
        _connect(hub, "")


def test_stream_refuses_host_and_unknown_credentials(hub):
    _, token = hub.credentials.issue(scope="host", label="h", host_id="h")
    with pytest.raises(Exception, match="403"):
        _connect(hub, "?repo=o/r", token)
    with pytest.raises(Exception, match="401"):
        _connect(hub, "?repo=o/r", "nope")
