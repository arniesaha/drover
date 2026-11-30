"""Tests for the Meta Harness host daemon."""

from __future__ import annotations

import base64
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from _timeouts import scale_timeout
from click.testing import CliRunner

import drover
from drover.config import AdvisoryContentConfig, default_config
from drover.schema import bootstrap, bootstrap_control_plane_store
from drover.server.__main__ import main
from drover.server.harness import cli as harness_cli
from drover.server.harness import daemon as harness_daemon
from drover.server.harness import model_catalog
from drover.server.harness import relay_client as harness_relay_client
from drover.server.harness.adapters import HarnessAdapterRegistry
from drover.server.harness.auth import (
    AuthFlowManager,
    HarnessAuthStatus,
    StaticAuthAdapter,
)
from drover.server.harness.cli import main as harnessd_cli
from drover.server.harness.content_consent import DurableContentConsent
from drover.server.harness.daemon import (
    DEFAULT_PRESETS,
    HarnessDaemonState,
    HarnessPreset,
    ProviderUsageRefreshCache,
    _expected_effect_verification,
    _materialized_expected_effect,
    create_harness_server,
    discover_native_history_metadata,
    discover_native_resume_sessions,
    native_transcript_for_session,
    register_daemon_host,
    register_daemon_host_remote,
    resolve_harness_presets,
    wire_event_pusher,
)
from drover.server.harness.model_catalog import (
    CatalogEnvelope,
    CatalogSelectionError,
    ModelOption,
)
from drover.server.harness.pty import PtySessionManager
from drover.server.harness.registry import HarnessRegistry
from drover.server.harness.websocket import client_handshake
from drover.server.harness.work_coordinator import work_coordinator_turn_id
from drover.server.providers.claude import ClaudeUsageProbe
from drover.server.providers.types import ProviderAccountSnapshot, ProviderUsageWindow


class _FailingRegistry:
    def register_host(self, **kwargs):
        raise RuntimeError("locked")

    def create_session(self, **kwargs):
        raise RuntimeError("locked")

    def update_session_status(self, *args, **kwargs):
        raise RuntimeError("locked")

    def append_event(self, **kwargs):
        raise RuntimeError("locked")


def test_expected_effect_attestation_is_confined_to_the_structured_worktree(tmp_path):
    worktree = tmp_path / "worktrees" / "work-a"
    effect = worktree / ".drover-native-canary" / "source-task-13.json"
    effect.parent.mkdir(parents=True)
    effect.write_text("{}", encoding="utf-8")
    artifact = "local-file:.drover-native-canary/source-task-13.json"

    assert _materialized_expected_effect(str(worktree), artifact)
    assert not _materialized_expected_effect(
        str(worktree), "local-file:.drover-native-canary/../../outside.json"
    )
    assert not _materialized_expected_effect(
        str(worktree),
        "local-file:worktrees/work-b/.drover-native-canary/source-task-13.json",
    )
    assert _expected_effect_verification(str(worktree), artifact) == "materialized"
    assert (
        _expected_effect_verification(
            str(worktree), "local-file:.drover-native-canary/missing.json"
        )
        == "absent"
    )
    empty_worktree = tmp_path / "empty-worktree"
    empty_worktree.mkdir()
    assert _expected_effect_verification(str(empty_worktree), artifact) == "absent"
    assert (
        _expected_effect_verification(
            str(worktree), "local-file:.drover-native-canary/../../outside.json"
        )
        == "unknown"
    )
    dangling = worktree / ".drover-native-canary" / "dangling.json"
    dangling.symlink_to("missing.json")
    assert (
        _expected_effect_verification(
            str(worktree), "local-file:.drover-native-canary/dangling.json"
        )
        == "unknown"
    )
    (worktree / ".drover-native-canary" / "directory").mkdir()
    assert (
        _expected_effect_verification(
            str(worktree), "local-file:.drover-native-canary/directory"
        )
        == "unknown"
    )


def test_work_coordinator_session_gets_paired_mcp_bearer_only(tmp_path, monkeypatch):
    monkeypatch.setenv("DROVER_MCP_TOKEN", "ambient-worker-token")
    server, state, base_url = _start_test_server(tmp_path)
    state.host_token = "test-paired-host-bearer"
    probe = (
        "import json, os\n"
        "from pathlib import Path\n"
        'Path(os.environ["CODEX_ENV_LOG"]).write_text(json.dumps({'
        '"mcp": os.environ.get("DROVER_MCP_TOKEN"), '
        '"owner": os.environ.get("DROVER_CONTINUITY_OWNER_BEARER")}))\n'
        'print(json.dumps({"type": "turn.completed", "usage": {}}), flush=True)\n'
    )
    coordinator_log = tmp_path / "coordinator-env.json"
    ordinary_log = tmp_path / "ordinary-env.json"
    binding = {
        "run_id": "work-" + "a" * 32,
        "owner_id": "drover:owner/goal-native",
        "authority_scope": "implementation",
        "objective": "read the bound work item",
        "binding_signature": "opaque-hub-signature",
    }
    try:
        monkeypatch.setenv("CODEX_ENV_LOG", str(coordinator_log))
        status, _ = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "command": [sys.executable, "-c", probe],
                "cwd": str(tmp_path),
                "prompt": "read work",
                "work_coordinator_continuity": binding,
            },
        )
        assert status == 201
        _wait_until(coordinator_log.exists, what="coordinator child environment")
        assert json.loads(coordinator_log.read_text()) == {
            "mcp": "test-paired-host-bearer",
            "owner": None,
        }

        monkeypatch.setenv("CODEX_ENV_LOG", str(ordinary_log))
        status, _ = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "command": [sys.executable, "-c", probe],
                "cwd": str(tmp_path),
                "prompt": "ordinary work",
            },
        )
        assert status == 201
        _wait_until(ordinary_log.exists, what="ordinary child environment")
        assert json.loads(ordinary_log.read_text()) == {
            "mcp": "ambient-worker-token",
            "owner": None,
        }

        owner_log = tmp_path / "native-owner-env.json"
        monkeypatch.setenv("CODEX_ENV_LOG", str(owner_log))
        status, _ = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "command": [sys.executable, "-c", probe],
                "cwd": str(tmp_path),
                "prompt": "read the fenced native owner wake",
                "handoff_mode": "drover_native_continuity_owner",
                "continuity_owner_bearer": "test-native-owner-bearer",
            },
        )
        assert status == 201
        _wait_until(owner_log.exists, what="native owner child environment")
        assert json.loads(owner_log.read_text()) == {
            "mcp": "test-native-owner-bearer",
            "owner": "test-native-owner-bearer",
        }

        # Missing paired-host state must not mint or substitute a bearer.
        state.host_token = None
        unpaired_log = tmp_path / "unpaired-coordinator-env.json"
        monkeypatch.setenv("CODEX_ENV_LOG", str(unpaired_log))
        status, _ = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "command": [sys.executable, "-c", probe],
                "cwd": str(tmp_path),
                "prompt": "read work without pairing",
                "work_coordinator_continuity": binding,
            },
        )
        assert status == 201
        _wait_until(unpaired_log.exists, what="unpaired coordinator child environment")
        assert json.loads(unpaired_log.read_text()) == {
            "mcp": "ambient-worker-token",
            "owner": None,
        }
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_work_coordinator_session_scopes_bound_stdio_work_control(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.structured = _FakeStructuredManager(harness="codex")
    state.host_token = "test-paired-host-bearer"
    state.central_url = base_url
    binding = {
        "run_id": "work-" + "d" * 32,
        "owner_id": "drover:owner/goal-native",
        "authority_scope": "implementation",
        "objective": "complete the bound work",
        "goal_id": "native-canary-924-848",
        "item_number": 41,
        "binding_signature": "opaque-hub-signature",
    }
    try:
        status, _ = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "cwd": str(tmp_path),
                "prompt": "complete the bound work",
                "work_coordinator_continuity": binding,
            },
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 201
    environment = state.structured.starts[0][1]["environment"]
    assert environment == {
        "DROVER_MCP_TOKEN": "test-paired-host-bearer",
        "DROVER_WORK_CONTROL_URL": base_url,
        "DROVER_WORK_RUN_KEY": "d" * 32,
        "DROVER_WORK_GOAL_ID": "native-canary-924-848",
        "DROVER_WORK_ITEM_NUMBER": "41",
    }


def test_work_coordinator_same_host_central_url_injects_loopback_mcp_route(
    monkeypatch, tmp_path
):
    """A locally assigned advertised hub address is never passed to the child."""
    server, state, base_url = _start_test_server(tmp_path)
    state.structured = _FakeStructuredManager(harness="codex")
    state.host_token = "test-paired-host-bearer"
    state.central_url = "http://100.95.157.24:7080"
    monkeypatch.setattr(
        harness_daemon,
        "address_is_local",
        lambda host: host == "100.95.157.24",
        raising=False,
    )
    binding = {
        "run_id": "work-" + "e" * 32,
        "owner_id": "drover:owner/goal-native",
        "authority_scope": "implementation",
        "objective": "complete the bound work",
        "goal_id": "native-canary-924-848",
        "item_number": 41,
        "binding_signature": "opaque-hub-signature",
    }
    try:
        status, created = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "cwd": str(tmp_path),
                "prompt": "complete the bound work",
                "work_coordinator_continuity": binding,
            },
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 201
    environment = state.structured.starts[0][1]["environment"]
    assert (
        environment["DROVER_WORK_CONTROL_URL"] == "http://127.0.0.1:7080"
    ), environment
    from drover.server.harness.structured.codex import _bound_work_mcp_overrides
    from drover.server.work_queue.worker_mcp import BoundWorkControl

    assert BoundWorkControl.from_environment(environment).control_url == (
        "http://127.0.0.1:7080"
    )
    assert _bound_work_mcp_overrides(environment)
    started = state.registry.list_events(created["session_id"])[0]
    assert started.payload["bound_work_mcp"] == "configured"
    assert not _bound_work_mcp_overrides(
        {**environment, "DROVER_WORK_CONTROL_URL": "http://100.95.157.24:7080"}
    )


def test_work_coordinator_remote_central_url_does_not_inject_mcp_route(
    monkeypatch, tmp_path
):
    server, state, base_url = _start_test_server(tmp_path)
    state.structured = _FakeStructuredManager(harness="codex")
    state.host_token = "test-paired-host-bearer"
    state.central_url = "http://100.95.157.24:7080"
    monkeypatch.setattr(
        harness_daemon, "address_is_local", lambda _host: False, raising=False
    )
    binding = {
        "run_id": "work-" + "f" * 32,
        "owner_id": "drover:owner/goal-native",
        "authority_scope": "implementation",
        "objective": "complete the bound work",
        "goal_id": "native-canary-924-848",
        "item_number": 41,
        "binding_signature": "opaque-hub-signature",
    }
    try:
        status, created = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "cwd": str(tmp_path),
                "prompt": "complete the bound work",
                "work_coordinator_continuity": binding,
            },
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 201
    environment = state.structured.starts[0][1]["environment"]
    assert environment == {"DROVER_MCP_TOKEN": "test-paired-host-bearer"}
    started = state.registry.list_events(created["session_id"])[0]
    assert started.payload["bound_work_mcp"] == "unavailable"


def test_work_coordinator_prompt_names_the_resolved_isolated_worktree(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.structured = _FakeStructuredManager(harness="codex")
    binding = {
        "run_id": "work-" + "b" * 32,
        "owner_id": "drover:owner/goal-native",
        "authority_scope": "implementation",
        "objective": "write the bound local effect",
        "binding_signature": "opaque-hub-signature",
    }
    try:
        status, _ = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "cwd": str(tmp_path),
                "prompt": "Read the bound local candidate.",
                "work_coordinator_continuity": binding,
            },
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 201
    assert len(state.structured.turns) == 1
    assert f"Assigned isolated worktree: {tmp_path}" in state.structured.turns[0][1]
    assert (
        "Perform local work only in that assigned worktree."
        in state.structured.turns[0][1]
    )


def test_work_coordinator_prompt_preserves_candidate_task_and_worktree_authority(
    tmp_path,
):
    server, state, base_url = _start_test_server(tmp_path)
    state.structured = _FakeStructuredManager(harness="codex")
    task = "Write .drover-native-canary/source-task-19.json in the assigned worktree."
    binding = {
        "run_id": "work-" + "c" * 32,
        "owner_id": "drover:owner/goal-native",
        "authority_scope": "implementation",
        "objective": "write the bound local effect",
        "binding_signature": "opaque-hub-signature",
    }
    prompt = (
        f"Local candidate task #19:\n{task}\n\n"
        "The `Assigned isolated worktree` appended by harnessd is the "
        "authoritative worktree for this task and its bound local effect."
    )
    try:
        status, _ = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "cwd": str(tmp_path),
                "prompt": prompt,
                "work_coordinator_continuity": binding,
            },
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 201
    delivered = state.structured.turns[0][1]
    assert task in delivered
    assert f"Assigned isolated worktree: {tmp_path}" in delivered
    assert "authoritative worktree for this task" in delivered
    assert state.structured.turns[0][2]["client_turn_id"] == work_coordinator_turn_id(
        binding["run_id"]
    )


def test_harnessd_attests_only_a_work_coordinator_session_effect(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    worktree = tmp_path / "worktrees" / "work-a"
    effect = worktree / ".drover-native-canary" / "source-task-13.json"
    effect.parent.mkdir(parents=True)
    effect.write_text("{}", encoding="utf-8")
    artifact = "local-file:.drover-native-canary/source-task-13.json"
    session = state.registry.create_session(
        host_id="test-host",
        harness="codex",
        command="codex",
        cwd=str(worktree),
        mode="structured",
        handoff_mode="work_coordinator",
    )
    try:
        status, payload = _json_request(
            f"{base_url}/sessions/{session.session_id}/expected-effect",
            payload={"artifact": artifact},
        )
        assert status == 200 and payload == {
            "materialized": True,
            "verification": "materialized",
        }
        status, payload = _json_request(
            f"{base_url}/sessions/{session.session_id}/expected-effect",
            payload={"artifact": "local-file:.drover-native-canary/../../outside.json"},
        )
        assert status == 200 and payload == {
            "materialized": False,
            "verification": "unknown",
        }
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_run_harnessd_closes_auth_flows_on_shutdown(monkeypatch, tmp_path):
    calls = []

    class _Closer:
        def __init__(self, name):
            self.name = name

        def close_all(self):
            calls.append(self.name)

    class _State:
        api_token = ""
        host_token = None
        pty = _Closer("pty")
        auth = _Closer("auth")
        # A declared field on HarnessDaemonState, None when [update] is off.
        updater = None

    class _Server:
        server_port = 43123

        def serve_forever(self):
            raise RuntimeError("stop")

        def server_close(self):
            calls.append("server")

    monkeypatch.setattr(harness_daemon, "HarnessDaemonState", lambda **kwargs: _State())
    monkeypatch.setattr(harness_daemon, "resolve_daemon_token", lambda token: "token")
    monkeypatch.setattr(harness_daemon, "wire_event_pusher", lambda state: None)
    monkeypatch.setattr(harness_daemon, "register_daemon_host", lambda state: None)
    monkeypatch.setattr(
        harness_daemon, "register_daemon_host_remote", lambda state: True
    )
    monkeypatch.setattr(harness_daemon, "start_remote_heartbeat", lambda state: None)
    monkeypatch.setattr(
        harness_daemon, "create_harness_server", lambda **kwargs: _Server()
    )

    with pytest.raises(RuntimeError, match="stop"):
        harness_daemon.run_harnessd(
            host_id="test-host",
            display_name="Test Host",
            kind="mac",
            duckdb_path=tmp_path / "drover.duckdb",
            listen_host="127.0.0.1",
            listen_port=0,
        )

    assert calls == ["pty", "auth", "server"]


def test_bound_host_in_direct_mode_refuses_startup_with_relay_guidance(
    monkeypatch, tmp_path, caplog
):
    calls = []

    class _Closer:
        def close_all(self):
            calls.append("closed")

    class _Cache:
        def start(self):
            pytest.fail("background cache started for a refused host")

    class _State:
        provider_usage_cache = _Cache()
        lifecycle_worktree_inventory_cache = _Cache()
        api_token = ""
        host_token = None
        pty = _Closer()
        auth = _Closer()
        updater = None
        host_id = "bound-host"

    class _Server:
        server_port = 7081

        def server_close(self):
            calls.append("server")

    monkeypatch.setattr(harness_daemon, "HarnessDaemonState", lambda **kwargs: _State())
    monkeypatch.setattr(harness_daemon, "resolve_daemon_token", lambda token: "token")
    monkeypatch.setattr(
        harness_daemon,
        "wire_event_pusher",
        lambda state: pytest.fail("pusher started for a refused host"),
    )
    monkeypatch.setattr(harness_daemon, "register_daemon_host", lambda state: None)
    monkeypatch.setattr(
        harness_daemon,
        "_heartbeat_once",
        lambda state: {"relay_required": True},
    )
    monkeypatch.setattr(
        harness_daemon, "start_remote_heartbeat", lambda state: pytest.fail("started")
    )
    monkeypatch.setattr(
        harness_daemon, "create_harness_server", lambda **kwargs: _Server()
    )

    harness_daemon.run_harnessd(
        host_id="bound-host",
        display_name="Bound Host",
        kind="mac",
        duckdb_path=tmp_path / "drover.duckdb",
        listen_host="127.0.0.1",
        listen_port=0,
    )

    assert "restart with --relay" in caplog.text
    assert calls == ["closed", "closed", "server"]


def test_harnessd_cli_passes_content_consent_config_to_server(monkeypatch, tmp_path):
    target = tmp_path / "AGENTS.md"
    config = type(
        "Config",
        (),
        {
            "duckdb_path": tmp_path / "drover.duckdb",
            "advisory_content": _content_config(target),
        },
    )()
    captured = {}
    monkeypatch.setattr(harness_cli, "resolve_config", lambda path: config)
    monkeypatch.setattr(harness_cli, "bootstrap_harnessd_schema", lambda cfg: True)
    monkeypatch.setattr(
        harness_cli, "run_harnessd", lambda **kwargs: captured.update(kwargs)
    )

    harness_cli.run_harnessd_from_options(
        config_path=None,
        host_id="test-host",
        display_name=None,
        kind="linux",
        listen="127.0.0.1:0",
        local_url=None,
        tailscale_url=None,
        central_url=None,
        host_token=None,
    )

    assert captured["advisory_content"] is config.advisory_content


class _CentralRegistrationHandler(BaseHTTPRequestHandler):
    payloads: list[dict] = []
    response_payload: dict = {"ok": True}

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        self.__class__.payloads.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": body,
            }
        )
        payload = json.dumps(self.__class__.response_payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args: object) -> None:
        return


def _json_request(url: str, *, payload: dict | None = None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, json.loads(response.read().decode("utf-8"))


def _raw_request(url: str, *, method: str = "GET", payload: dict | None = None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    return urllib.request.urlopen(request, timeout=5)


def _wait_until(predicate, timeout: float = 15, *, what: str = "condition") -> None:
    """Poll ``predicate`` until it is true, or fail saying why it never was.

    Two problems with the version this replaces, both of which drover#250 hit.

    It swallowed every exception and raised a bare "condition was not met
    before timeout", so a predicate that raised on every attempt looked
    identical to one that merely ran out of time -- and because the assertions
    after a wait fall together, the report read like a real breakage rather
    than an expired deadline. ``test_structured_e2e`` already solved this for
    itself under drover#90; this is that solution, moved here.

    It also used ``time.time()``, which can step backwards under NTP
    correction and silently extend or truncate the wait.
    """
    ceiling = scale_timeout(timeout)
    deadline = time.monotonic() + ceiling
    last_error: Exception | None = None
    last_value: object = None
    while time.monotonic() < deadline:
        try:
            last_value = predicate()
            if last_value:
                return
            last_error = None
        except Exception as exc:  # noqa: BLE001 - reported below
            last_error = exc
        time.sleep(0.1)
    detail = (
        f"last call raised {type(last_error).__name__}: {last_error}"
        if last_error is not None
        else f"last value was {last_value!r}"
    )
    raise AssertionError(f"{what} was not met within {ceiling}s; {detail}")


def _fetch_session(base_url: str, session_id: str) -> dict:
    _, session = _json_request(f"{base_url}/sessions/{session_id}")
    return session


# A fake, headless-safe "claude-code"-shaped CLI: it speaks the same
# stream-json control_request/control_response envelope ClaudeDriver parses,
# without running any real agent. Reading `sys.stdin` line by line mirrors
# ProcessDriver's long-lived bidirectional process model. Every non-
# control_response line it receives (i.e. every turn) triggers a fresh
# approval prompt, and a control_response unblocks it with a completed turn.
FAKE_STRUCTURED_CLI = [
    sys.executable,
    "-c",
    (
        "import json,sys\n"
        "for line in sys.stdin:\n"
        "    obj=json.loads(line)\n"
        "    if obj.get('type')=='control_response':\n"
        "        print(json.dumps({'type':'assistant','message':{'role':'assistant',"
        "'content':[{'type':'text','text':'approved and done'}]}}),flush=True)\n"
        "        print(json.dumps({'type':'result','subtype':'success'}),flush=True)\n"
        "    else:\n"
        "        print(json.dumps({'type':'control_request','request_id':'req-1',"
        "'request':{'subtype':'can_use_tool','tool_name':'Bash',"
        "'input':{'command':'ls'}}}),flush=True)\n"
    ),
]


def _start_test_server(
    tmp_path,
    *,
    api_token: str = "",
    advisory_content: AdvisoryContentConfig | None = None,
):
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    registry = HarnessRegistry(duckdb_path)
    state = HarnessDaemonState(
        host_id="test-host",
        display_name="Test Host",
        kind="linux",
        registry=registry,
        pty=PtySessionManager(),
        presets=DEFAULT_PRESETS,
        local_url="http://127.0.0.1:0",
        api_token=api_token,
        worktrees_dir=tmp_path / "worktrees",
        advisory_content=advisory_content,
    )
    register_daemon_host(state)
    server = create_harness_server(listen_host="127.0.0.1", listen_port=0, state=state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, state, f"http://{host}:{port}"


def _content_config(
    target,
    *,
    enabled: bool = True,
) -> AdvisoryContentConfig:
    return AdvisoryContentConfig(
        enabled=enabled,
        backend_policy="local",
        external_consent=False,
        targets=(str(target),),
        allowed_roots=(target.parent,),
        max_file_bytes=1024,
        max_bundle_bytes=2048,
        excerpt_max_chars=320,
    )


class _FakeModelCatalogService:
    def __init__(self, *, discovery_failure: bool = False):
        self.discovery_failure = discovery_failure
        self.reads = []
        self.validations = []
        self.invalidations = []

    def read(self, harness: str, force: bool = False) -> CatalogEnvelope:
        self.reads.append((harness, force))
        if self.discovery_failure:
            return CatalogEnvelope.empty_failure(
                "test-host", harness, "not_authenticated"
            )
        return CatalogEnvelope(
            host_id="test-host",
            harness=harness,
            account_scope_id="scope-test",
            harness_version="1.0",
            discovered_at=datetime(2026, 8, 14, tzinfo=timezone.utc),
            stale=False,
            stale_reason=None,
            models=(ModelOption(id="gpt-5", display_name="GPT-5"),),
        )

    def validate(
        self, harness: str, model: str | None, thinking_effort: str | None
    ) -> None:
        self.validations.append((harness, model, thinking_effort))
        if model == "gpt-missing":
            raise CatalogSelectionError(
                "gpt-missing is unavailable; refresh model choices and try again"
            )

    def invalidate(self, harness: str) -> None:
        self.invalidations.append(harness)


class _FakeStructuredManager:
    def __init__(self, harness: str = "codex"):
        self.harness = harness
        self.starts = []
        self.turns = []
        self.accepted_turns = {}
        self.closed = set()
        self.busy = False

    def has(self, session_id: str) -> bool:
        return session_id not in self.closed

    def harness_for(self, session_id: str) -> str:
        return self.harness

    def is_busy(self, session_id: str) -> bool:
        del session_id
        return self.busy

    def turn_in_flight(self, session_id: str) -> bool | None:
        return self.busy if self.has(session_id) else None

    def start(self, *args, **kwargs) -> None:
        self.starts.append((args, kwargs))

    def close(self, session_id: str) -> None:
        self.closed.add(session_id)

    def send_turn(self, session_id: str, text: str, **kwargs) -> str:
        self.turns.append((session_id, text, kwargs))
        return "turn-1"

    def submit_turn(self, session_id: str, *, prepare, **kwargs) -> tuple[str, bool]:
        client_turn_id = kwargs.get("client_turn_id")
        key = (session_id, client_turn_id)
        if client_turn_id and key in self.accepted_turns:
            return self.accepted_turns[key], True
        text, images = prepare()
        turn_id = self.send_turn(
            session_id,
            text,
            images=images,
            model=kwargs.get("model"),
            thinking_effort=kwargs.get("thinking_effort"),
            client_turn_id=client_turn_id,
        )
        if client_turn_id:
            self.accepted_turns[key] = turn_id
        return turn_id, False


def _enabled_preset(name: str, executable: str = "/resolved/harness"):
    return replace(
        DEFAULT_PRESETS[name],
        enabled=True,
        executable=executable,
    )


def test_structured_session_get_exposes_live_turn_activity(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    fake = _FakeStructuredManager(harness="codex")
    state.structured = fake
    state.registry.create_session(
        session_id="session-1",
        host_id=state.host_id,
        harness="codex",
        command="codex",
        status="running",
        cwd=str(tmp_path),
        mode="structured",
    )
    try:
        fake.busy = True
        assert _fetch_session(base_url, "session-1")["turn_active"] is True
        fake.busy = False
        assert _fetch_session(base_url, "session-1")["turn_active"] is False
        # A durable row alone cannot claim host-idle after the structured
        # manager lost it; the hub must retain its submitted claim.
        state.registry.create_session(
            session_id="unknown-manager-session",
            host_id=state.host_id,
            harness="codex",
            command="codex",
            status="running",
            cwd=str(tmp_path),
            mode="structured",
        )
        fake.closed.add("unknown-manager-session")
        assert (
            _fetch_session(base_url, "unknown-manager-session")["turn_active"] is None
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_model_catalog_route_is_host_scoped_and_forceable(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.presets = {"codex": _enabled_preset("codex", "/resolved/codex")}
    state.model_catalog_service = _FakeModelCatalogService()
    try:
        status, payload = _json_request(
            f"{base_url}/model-catalog?harness=codex&refresh=1"
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 200
    assert payload["host_id"] == state.host_id
    assert payload["harness"] == "codex"
    assert state.model_catalog_service.reads == [("codex", True)]


def test_model_catalog_service_is_created_lazily_once(monkeypatch, tmp_path):
    created = []
    fake = _FakeModelCatalogService()

    def factory(host_id, presets, *, adapters):
        created.append((host_id, presets))
        assert adapters is harness_daemon.BUILTIN_ADAPTERS
        return fake

    monkeypatch.setattr(harness_daemon, "default_model_catalog_service", factory)
    server, state, base_url = _start_test_server(tmp_path)
    state.presets = {"codex": _enabled_preset("codex", "/resolved/codex")}
    assert state.model_catalog_service is None
    try:
        _json_request(f"{base_url}/model-catalog?harness=codex")
        _json_request(f"{base_url}/model-catalog?harness=codex&refresh=1")
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert created == [(state.host_id, state.presets)]
    assert state.model_catalog_service is fake
    assert fake.reads == [("codex", False), ("codex", True)]


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?harness=",
        "?harness=codex&harness=agy",
        "?harness=codex&refresh=2",
        "?harness=codex&refresh=0&refresh=1",
        "?harness=codex&executable=/tmp/untrusted",
    ],
)
def test_model_catalog_route_rejects_malformed_query(tmp_path, query):
    server, state, base_url = _start_test_server(tmp_path)
    state.presets = {"codex": _enabled_preset("codex")}
    state.model_catalog_service = _FakeModelCatalogService()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _json_request(f"{base_url}/model-catalog{query}")
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert exc_info.value.code == 400
    assert state.model_catalog_service.reads == []


@pytest.mark.parametrize("harness", ["unknown", "agy"])
def test_model_catalog_route_rejects_unknown_or_disabled_harness(tmp_path, harness):
    server, state, base_url = _start_test_server(tmp_path)
    state.presets = {
        "codex": _enabled_preset("codex"),
        "agy": DEFAULT_PRESETS["agy"],
    }
    state.model_catalog_service = _FakeModelCatalogService()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _json_request(f"{base_url}/model-catalog?harness={harness}")
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert exc_info.value.code == 404
    assert state.model_catalog_service.reads == []


def test_model_catalog_route_requires_bearer_token(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {"codex": _enabled_preset("codex")}
    state.model_catalog_service = _FakeModelCatalogService()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _json_request(f"{base_url}/model-catalog?harness=codex")
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert exc_info.value.code == 401
    assert state.model_catalog_service.reads == []


def test_model_catalog_route_returns_safe_degraded_envelope(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.presets = {"codex": _enabled_preset("codex")}
    state.model_catalog_service = _FakeModelCatalogService(discovery_failure=True)
    try:
        status, payload = _json_request(f"{base_url}/model-catalog?harness=codex")
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 200
    assert payload["stale"] is True
    assert payload["stale_reason"] == "not_authenticated"
    assert payload["models"] == []


def test_default_model_catalog_service_uses_only_enabled_resolved_presets():
    presets = {
        "shell": DEFAULT_PRESETS["shell"],
        "codex": _enabled_preset("codex", "/resolved/codex"),
        "claude-code": _enabled_preset("claude-code", "/resolved/claude"),
        "agy": _enabled_preset("agy", "/resolved/agy"),
    }

    service = model_catalog.default_model_catalog_service("host-1", presets)

    assert set(service._adapters) == {"codex", "claude-code", "agy"}
    assert service._adapters["codex"].command == (
        "/resolved/codex",
        "app-server",
        "--stdio",
    )
    assert service._adapters["claude-code"].command == ("/resolved/claude",)
    assert service._adapters["agy"].command == ("/resolved/agy",)


def test_model_catalog_is_invalidated_after_auth_mutations_and_successful_poll(
    tmp_path,
):
    class _Auth:
        def start(self, harness):
            return {"flow_id": "flow-1", "harness": harness, "state": "starting"}

        def send_input(self, harness, flow_id, text):
            return {"flow_id": flow_id, "harness": harness, "state": "running"}

        def cancel(self, harness, flow_id):
            return {"flow_id": flow_id, "harness": harness, "state": "cancelled"}

        def snapshot(self, harness, flow_id):
            return {
                "flow_id": flow_id,
                "harness": harness,
                "state": "authenticated",
            }

    server, state, base_url = _start_test_server(tmp_path)
    state.auth = _Auth()
    state.model_catalog_service = _FakeModelCatalogService()
    try:
        _json_request(f"{base_url}/auth/codex/start", payload={})
        _json_request(
            f"{base_url}/auth/codex/flows/flow-1/input",
            payload={"text": "code"},
        )
        _json_request(f"{base_url}/auth/codex/flows/flow-1/cancel", payload={})
        _json_request(f"{base_url}/auth/codex/flows/flow-1")
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert state.model_catalog_service.invalidations == [
        "codex",
        "codex",
        "codex",
        "codex",
    ]


def test_model_preference_validation_rejects_launch_before_side_effects(
    monkeypatch, tmp_path
):
    server, state, base_url = _start_test_server(tmp_path)
    state.model_catalog_service = _FakeModelCatalogService()
    state.structured = _FakeStructuredManager()
    state.attachments_dir = tmp_path / "attachments"

    def forbidden_side_effect(*args, **kwargs):
        raise AssertionError("launch side effect ran before preference validation")

    monkeypatch.setattr(
        harness_daemon, "apply_structured_preferences", forbidden_side_effect
    )
    monkeypatch.setattr(
        harness_daemon, "create_session_worktree", forbidden_side_effect
    )
    monkeypatch.setattr(harness_daemon, "save_turn_attachments", forbidden_side_effect)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _json_request(
                f"{base_url}/sessions",
                payload={
                    "harness": "codex",
                    "mode": "structured",
                    "command": ["/nonexistent/codex"],
                    "cwd": str(tmp_path),
                    "prompt": "hello",
                    "images": [
                        {
                            "media_type": "image/png",
                            "data_base64": base64.b64encode(b"image").decode(),
                        }
                    ],
                    "model": "gpt-missing",
                },
            )
        payload = json.loads(exc_info.value.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert exc_info.value.code == 400
    assert payload == {
        "error": "gpt-missing is unavailable; refresh model choices and try again"
    }
    assert state.model_catalog_service.validations == [("codex", "gpt-missing", None)]
    assert state.registry.list_sessions(host_id=state.host_id) == []
    assert state.structured.starts == []
    assert not state.worktrees_dir.exists()
    assert not state.attachments_dir.exists()


def test_model_preference_validation_keeps_null_launch_defaults(monkeypatch, tmp_path):
    def forbidden_factory(host_id, presets):
        raise AssertionError("null preferences must not construct a catalog service")

    monkeypatch.setattr(
        harness_daemon, "default_model_catalog_service", forbidden_factory
    )
    server, state, base_url = _start_test_server(tmp_path)
    try:
        status, payload = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "command": FAKE_STRUCTURED_CLI,
                "cwd": str(tmp_path),
            },
        )
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 201
    assert payload["model"] is None
    assert payload["thinking_effort"] is None


def test_model_preference_validation_passes_codex_turn_preferences_unchanged(
    tmp_path,
):
    client_turn_id = "1a8c547f-5d4c-4e21-a361-e688407b103c"
    server, state, base_url = _start_test_server(tmp_path)
    state.model_catalog_service = _FakeModelCatalogService()
    state.structured = _FakeStructuredManager(harness="codex")
    try:
        status, payload = _json_request(
            f"{base_url}/sessions/session-1/turns",
            payload={
                "text": "continue",
                "model": "gpt-5",
                "thinking_effort": "high",
                "client_turn_id": client_turn_id,
            },
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 202
    assert payload == {"turn_id": "turn-1"}
    assert state.model_catalog_service.validations == [("codex", "gpt-5", "high")]
    assert state.structured.turns == [
        (
            "session-1",
            "continue",
            {
                "images": None,
                "model": "gpt-5",
                "thinking_effort": "high",
                "client_turn_id": client_turn_id,
            },
        )
    ]


def test_duplicate_turn_skips_attachment_and_preference_side_effects(
    monkeypatch, tmp_path
):
    client_turn_id = "1a8c547f-5d4c-4e21-a361-e688407b103c"
    server, state, base_url = _start_test_server(tmp_path)
    state.structured = _FakeStructuredManager(harness="codex")
    state.attachments_dir = tmp_path / "attachments"
    preference_updates = []
    real_update = state.registry.update_session_preferences

    def record_preference_update(*args, **kwargs):
        preference_updates.append((args, kwargs))
        return real_update(*args, **kwargs)

    monkeypatch.setattr(
        state.registry, "update_session_preferences", record_preference_update
    )
    payload = {
        "text": "see attached",
        "client_turn_id": client_turn_id,
        "images": [
            {
                "media_type": "image/png",
                "data_base64": base64.b64encode(b"image").decode(),
            }
        ],
    }
    try:
        first_status, first = _json_request(
            f"{base_url}/sessions/session-1/turns", payload=payload
        )
        second_status, second = _json_request(
            f"{base_url}/sessions/session-1/turns", payload=payload
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert (first_status, first) == (202, {"turn_id": "turn-1"})
    assert (second_status, second) == (202, {"turn_id": "turn-1"})
    assert len(state.structured.turns) == 1
    assert len(list((state.attachments_dir / "session-1").iterdir())) == 1
    assert len(preference_updates) == 1


def test_model_preference_validation_preserves_opaque_identifier_whitespace(
    tmp_path,
):
    raw_model = " model-with-space "
    raw_effort = " effort-with-space "
    server, state, base_url = _start_test_server(tmp_path)
    state.model_catalog_service = _FakeModelCatalogService()
    state.structured = _FakeStructuredManager(harness="codex")
    try:
        status, payload = _json_request(
            f"{base_url}/sessions/session-1/turns",
            payload={
                "text": "continue",
                "model": raw_model,
                "thinking_effort": raw_effort,
            },
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 202
    assert payload == {"turn_id": "turn-1"}
    assert state.model_catalog_service.validations == [("codex", raw_model, raw_effort)]
    assert state.structured.turns == [
        (
            "session-1",
            "continue",
            {
                "images": None,
                "model": raw_model,
                "thinking_effort": raw_effort,
                "client_turn_id": None,
            },
        )
    ]


def test_model_preference_validation_rejects_turn_before_attachment_or_driver(
    tmp_path,
):
    server, state, base_url = _start_test_server(tmp_path)
    state.model_catalog_service = _FakeModelCatalogService()
    state.structured = _FakeStructuredManager(harness="codex")
    state.attachments_dir = tmp_path / "attachments"
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _json_request(
                f"{base_url}/sessions/session-1/turns",
                payload={
                    "text": "continue",
                    "model": "gpt-missing",
                    "images": [
                        {
                            "media_type": "image/png",
                            "data_base64": base64.b64encode(b"image").decode(),
                        }
                    ],
                },
            )
        payload = json.loads(exc_info.value.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert exc_info.value.code == 400
    assert payload == {
        "error": "gpt-missing is unavailable; refresh model choices and try again"
    }
    assert state.structured.turns == []
    assert not state.attachments_dir.exists()


def test_initial_structured_executable_error_closes_entry_and_cleans_worktree(
    tmp_path,
):
    class _InitialTurnLaunchFailure(_FakeStructuredManager):
        def send_turn(self, session_id: str, text: str, **kwargs) -> str:
            self.turns.append((session_id, text, kwargs))
            raise FileNotFoundError(2, "No such file or directory", "codex")

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True
    )

    server, state, base_url = _start_test_server(tmp_path)
    state.structured = _InitialTurnLaunchFailure(harness="codex")
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _json_request(
                f"{base_url}/sessions",
                payload={
                    "harness": "codex",
                    "mode": "structured",
                    "command": [sys.executable, "-c", "print('unused')"],
                    "cwd": str(repo),
                    "prompt": "start",
                },
            )
        payload = json.loads(exc_info.value.read().decode("utf-8"))
        assert len(state.structured.starts) == 1
        session_id = state.structured.starts[0][0][0]
        stored = state.registry.get_session(session_id)
        events = state.registry.list_events(session_id)
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert exc_info.value.code == 502
    assert payload["error"].startswith("structured harness launch failed:")
    assert stored is not None
    assert stored.status == "errored"
    assert stored.last_error == payload["error"]
    assert not state.structured.has(session_id)
    assert session_id in state.structured.closed
    assert session_id not in state.session_worktrees
    assert not any(state.worktrees_dir.glob(f"{session_id}*"))
    assert any(event.event_type == "session.error" for event in events)


def test_missing_structured_executable_turn_returns_json_and_marks_session_errored(
    tmp_path,
):
    class _MissingExecutableStructuredManager(_FakeStructuredManager):
        def submit_turn(
            self, session_id: str, *, prepare, **kwargs
        ) -> tuple[str, bool]:
            prepare()
            raise FileNotFoundError(2, "No such file or directory", "codex")

    server, state, base_url = _start_test_server(tmp_path)
    state.structured = _MissingExecutableStructuredManager(harness="codex")
    session = state.registry.create_session(
        host_id=state.host_id,
        harness="codex",
        command="codex",
        session_id="session-1",
        status="running",
        started_at=datetime.now(timezone.utc),
        mode="structured",
    )
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _json_request(
                f"{base_url}/sessions/{session.session_id}/turns",
                payload={"text": "continue"},
            )
        payload = json.loads(exc_info.value.read().decode("utf-8"))
        stored = state.registry.get_session(session.session_id)
        events = state.registry.list_events(session.session_id)
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert exc_info.value.code == 502
    assert payload["error"].startswith("structured harness launch failed:")
    assert stored is not None
    assert stored.status == "errored"
    assert stored.last_error == payload["error"]
    assert not state.structured.has(session.session_id)
    assert session.session_id in state.structured.closed
    assert any(event.event_type == "session.error" for event in events)


def test_client_turn_id_requires_a_uuid():
    with pytest.raises(ValueError, match="client_turn_id must be a UUID"):
        harness_daemon._optional_client_turn_id("not-a-uuid")


def test_model_preference_validation_discards_claude_turn_overrides(
    monkeypatch, tmp_path
):
    created = []

    class _ForbiddenService:
        def validate(self, harness, model, thinking_effort):
            raise AssertionError("discarded Claude overrides must not be validated")

    def forbidden_factory(host_id, presets):
        created.append((host_id, presets))
        return _ForbiddenService()

    monkeypatch.setattr(
        harness_daemon, "default_model_catalog_service", forbidden_factory
    )
    server, state, base_url = _start_test_server(tmp_path)
    state.structured = _FakeStructuredManager(harness="claude-code")
    try:
        status, _ = _json_request(
            f"{base_url}/sessions/session-1/turns",
            payload={
                "text": "continue",
                "model": "gpt-missing",
                "thinking_effort": "impossible",
            },
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 202
    assert created == []
    assert state.model_catalog_service is None
    assert state.structured.turns == [
        (
            "session-1",
            "continue",
            {
                "images": None,
                "model": None,
                "thinking_effort": None,
                "client_turn_id": None,
            },
        )
    ]


def test_cli_harnessd_help_documents_core_options():
    result = CliRunner().invoke(main, ["harnessd", "--help"])

    assert result.exit_code == 0, result.output
    assert "--host-id" in result.output
    assert "--listen" in result.output
    assert "--local-url" in result.output
    assert "--tailscale-url" in result.output


def test_skinny_harnessd_entrypoint_documents_core_options():
    result = CliRunner().invoke(harnessd_cli, ["--help"])

    assert result.exit_code == 0, result.output
    assert "--host-id" in result.output
    assert "--listen" in result.output
    assert "--local-url" in result.output
    assert "--tailscale-url" in result.output
    assert "--central-url" in result.output
    assert "--host-token" in result.output
    assert "--relay" in result.output


def test_harnessd_cli_reports_the_packaged_version():
    """Runtime activation invokes this exact entry point with --version."""
    result = CliRunner().invoke(harnessd_cli, ["--version"])

    assert result.exit_code == 0, result.output
    assert drover.__version__ in result.output


def test_skinny_harnessd_store_check_needs_no_database_cli(monkeypatch, tmp_path):
    cfg = replace(default_config(), duckdb_path=tmp_path / "host-spool.duckdb")
    bootstrap_control_plane_store(cfg.duckdb_path)
    monkeypatch.setattr(harness_cli, "resolve_config", lambda _path: cfg)

    result = CliRunner().invoke(harnessd_cli, ["store", "check"])

    assert result.exit_code == 0, result.output
    assert "integrity_check: ok (DuckDB read-only relation scan)" in result.output
    assert "session_counts:\n  (none)" in result.output
    assert "quarantine_count: 0" in result.output
    assert "unpushed_event_count: 0" in result.output


def test_daemon_can_register_host_with_central_server(tmp_path):
    central = ThreadingHTTPServer(("127.0.0.1", 0), _CentralRegistrationHandler)
    _CentralRegistrationHandler.payloads = []
    _CentralRegistrationHandler.response_payload = {"ok": True}
    thread = threading.Thread(target=central.serve_forever, daemon=True)
    thread.start()
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=duckdb_path)
    state = HarnessDaemonState(
        host_id="nas",
        display_name="NAS",
        kind="linux",
        registry=HarnessRegistry(duckdb_path),
        pty=PtySessionManager(),
        presets=DEFAULT_PRESETS,
        local_url="http://192.168.1.70:7081",
        central_url=f"http://127.0.0.1:{central.server_address[1]}",
        host_token="secret",
    )

    try:
        assert register_daemon_host_remote(state) is not None
    finally:
        central.shutdown()
        central.server_close()

    assert len(_CentralRegistrationHandler.payloads) == 1
    sent = _CentralRegistrationHandler.payloads[0]
    assert sent["path"] == "/harness/hosts"
    assert sent["authorization"] == "Bearer secret"
    expected = {
        # Sent so the hub can see version skew across the fleet.
        # Compared against the symbol rather than a literal, so a
        # version bump does not break this assertion.
        "agent_version": drover.__version__,
        "capabilities": state.capabilities(),
        "connection_kind": "direct",
        "display_name": "NAS",
        "host_id": "nas",
        "kind": "linux",
        "local_url": "http://192.168.1.70:7081",
        "status": "online",
        "tailscale_url": None,
    }
    # A subset rather than exact equality: this test is about identity and
    # addressing, and every field added to the registration payload since has
    # broken it for reasons it does not care about.
    assert {key: sent["body"].get(key) for key in expected} == expected
    # No updater on this state ([update] off), so there is nothing to report.
    assert sent["body"]["update"] is None


def test_reconnecting_daemon_reconciles_revoked_consent_from_registration(tmp_path):
    """Catches a reconnecting host serving consent that was revoked offline."""

    central = ThreadingHTTPServer(("127.0.0.1", 0), _CentralRegistrationHandler)
    _CentralRegistrationHandler.payloads = []
    _CentralRegistrationHandler.response_payload = {
        "content_consent": {"enabled": False, "epoch": 5}
    }
    thread = threading.Thread(target=central.serve_forever, daemon=True)
    thread.start()
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=duckdb_path)
    consent = DurableContentConsent(tmp_path / "consent.json")
    consent.apply(enabled=True, epoch=4)
    state = HarnessDaemonState(
        host_id="laptop",
        display_name="Laptop",
        kind="mac",
        registry=HarnessRegistry(duckdb_path),
        pty=PtySessionManager(),
        presets=DEFAULT_PRESETS,
        central_url=f"http://127.0.0.1:{central.server_address[1]}",
        host_token="secret",
        content_consent=consent,
    )

    try:
        assert register_daemon_host_remote(state) is not None
    finally:
        _CentralRegistrationHandler.response_payload = {"ok": True}
        central.shutdown()
        central.server_close()

    assert consent.snapshot() == {"enabled": False, "epoch": 5}


def test_relay_daemon_registers_itself_as_relay_connected(tmp_path):
    central = ThreadingHTTPServer(("127.0.0.1", 0), _CentralRegistrationHandler)
    _CentralRegistrationHandler.payloads = []
    thread = threading.Thread(target=central.serve_forever, daemon=True)
    thread.start()
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=duckdb_path)
    state = HarnessDaemonState(
        host_id="laptop",
        display_name="Laptop",
        kind="mac",
        registry=HarnessRegistry(duckdb_path),
        pty=PtySessionManager(),
        presets=DEFAULT_PRESETS,
        central_url=f"http://127.0.0.1:{central.server_address[1]}",
        host_token="secret",
        relay=True,
    )

    try:
        assert register_daemon_host_remote(state) is not None
    finally:
        central.shutdown()
        central.server_close()

    assert _CentralRegistrationHandler.payloads[0]["body"]["connection_kind"] == "relay"


def test_wire_event_pusher_pushes_structured_events_to_central(tmp_path):
    central = ThreadingHTTPServer(("127.0.0.1", 0), _CentralRegistrationHandler)
    _CentralRegistrationHandler.payloads = []
    thread = threading.Thread(target=central.serve_forever, daemon=True)
    thread.start()
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=duckdb_path)
    state = HarnessDaemonState(
        host_id="nas",
        display_name="NAS",
        kind="linux",
        registry=HarnessRegistry(duckdb_path),
        pty=PtySessionManager(),
        presets=DEFAULT_PRESETS,
        central_url=f"http://127.0.0.1:{central.server_address[1]}",
        api_token="secret",
    )

    pusher = wire_event_pusher(state)
    try:
        assert pusher is not None
        assert state.push_event == pusher.push
        # Drive an event through the exact hook the structured manager calls.
        state.push_event(
            "harness-s1",
            {
                "event_id": "harness-event-w1",
                "session_id": "harness-s1",
                "seq": 1,
                "type": "status",
                "payload": {"turn_complete": True},
            },
        )
        pusher.stop()
    finally:
        central.shutdown()
        central.server_close()

    event_posts = [
        payload
        for payload in _CentralRegistrationHandler.payloads
        if payload["path"] == "/harness/events"
    ]
    assert len(event_posts) == 1
    assert event_posts[0]["authorization"] == "Bearer secret"
    events = event_posts[0]["body"]["events"]
    assert [event["event_id"] for event in events] == ["harness-event-w1"]


def test_wire_event_pusher_is_noop_without_central_url_or_token(tmp_path):
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=duckdb_path)
    base = dict(
        host_id="nas",
        display_name="NAS",
        kind="linux",
        registry=HarnessRegistry(duckdb_path),
        pty=PtySessionManager(),
        presets=DEFAULT_PRESETS,
    )

    no_central = HarnessDaemonState(**base, api_token="secret")
    no_token = HarnessDaemonState(**base, central_url="http://127.0.0.1:9")

    assert wire_event_pusher(no_central) is None
    assert wire_event_pusher(no_token) is None
    # The no-op default stays: calling it must not raise.
    no_central.push_event("harness-s1", {"event_id": "e1", "type": "status"})
    no_token.push_event("harness-s1", {"event_id": "e1", "type": "status"})


def test_harnessd_health_and_capabilities(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        status, health = _json_request(f"{base_url}/healthz")
        assert status == 200
        assert health["ok"] is True
        assert health["host_id"] == "test-host"

        _, capabilities = _json_request(f"{base_url}/capabilities")
        harnesses = {item["name"]: item for item in capabilities["harnesses"]}
        assert harnesses["shell"]["enabled"] is True
        assert harnesses["codex"]["enabled"] is False
        assert state.registry.get_host("test-host") is not None
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def _provider_snapshot(
    provider: str,
    observed_at: datetime,
    *,
    status: str = "ok",
    error_category: str | None = None,
    used_percent: float = 25.0,
) -> ProviderAccountSnapshot:
    return ProviderAccountSnapshot(
        snapshot_id=f"{provider}-{observed_at.timestamp()}-{status}",
        dedup_key=f"{provider}-{observed_at.timestamp()}-{status}",
        provider=provider,
        account_label=f"{provider}@example.com",
        plan_label="plus",
        host_id="test-host",
        status=status,
        observed_at=observed_at,
        windows=(
            (
                ProviderUsageWindow(
                    kind="five_hour", used_percent=used_percent, window_minutes=300
                ),
            )
            if status == "ok"
            else ()
        ),
        source="test-provider",
        error_category=error_category,
    )


def test_lifecycle_worktree_inventory_is_unavailable_before_first_observation(
    tmp_path,
):
    """The hub already maps a non-200 inventory response to unavailable."""
    server, state, base_url = _start_test_server(tmp_path)
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            _json_request(f"{base_url}/lifecycle/worktrees")
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert error.value.code == 503


def test_lifecycle_worktree_inventory_returns_cached_snapshot_while_refresh_is_slow(
    tmp_path, monkeypatch
):
    """A slow inventory must never occupy the relay-facing request thread."""
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def inventory(*_args):
        nonlocal calls
        calls += 1
        if calls > 1:
            started.set()
            release.wait(harness_relay_client.LOOPBACK_TIMEOUT_S + 1)
        return {"worktrees": [{"path": "/cached"}], "errors": []}

    import drover.server.harness.lifecycle_inventory as inventory_module

    monkeypatch.setattr(inventory_module, "worktree_inventory", inventory)
    server, state, base_url = _start_test_server(tmp_path)
    cache = harness_daemon.LifecycleWorktreeInventoryCache(
        state, run_timeout_seconds=0.05
    )
    state.lifecycle_worktree_inventory_cache = cache
    try:
        cache.refresh_once()
        refresh = threading.Thread(target=cache.refresh_once, daemon=True)
        refresh.start()
        assert started.wait(1)

        began = time.monotonic()
        status, body = _json_request(f"{base_url}/lifecycle/worktrees")
        elapsed = time.monotonic() - began
    finally:
        release.set()
        refresh.join(1)
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 200
    assert elapsed < 0.5
    assert elapsed < harness_relay_client.LOOPBACK_TIMEOUT_S
    assert body["worktrees"] == [{"path": "/cached"}]
    assert datetime.fromisoformat(body["observed_at"]).tzinfo is not None


def test_lifecycle_worktree_inventory_keeps_last_good_snapshot_on_refresh_failure(
    tmp_path, monkeypatch
):
    """A failed refresh must retain usable inventory and surface its error."""
    outcomes = iter(
        [
            {"worktrees": [{"path": "/last-good"}], "errors": []},
            RuntimeError("NAS scan failed"),
        ]
    )

    def inventory(*_args):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    import drover.server.harness.lifecycle_inventory as inventory_module

    monkeypatch.setattr(inventory_module, "worktree_inventory", inventory)
    server, state, base_url = _start_test_server(tmp_path)
    cache = harness_daemon.LifecycleWorktreeInventoryCache(
        state, run_timeout_seconds=0.05
    )
    state.lifecycle_worktree_inventory_cache = cache
    try:
        cache.refresh_once()
        cache.refresh_once()
        status, body = _json_request(f"{base_url}/lifecycle/worktrees")
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert status == 200
    assert body["worktrees"] == [{"path": "/last-good"}]
    assert body["errors"] == [{"reason": "inventory_failed"}]
    assert datetime.fromisoformat(body["observed_at"]).tzinfo is not None


def test_lifecycle_worktree_inventory_does_not_overlap_hung_refreshes(
    tmp_path, monkeypatch
):
    """A timed-out run stays the only active run until it finishes."""
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def inventory(*_args):
        nonlocal calls
        calls += 1
        if calls > 1:
            started.set()
            release.wait(1)
        return {"worktrees": [{"path": f"/scan-{calls}"}], "errors": []}

    import drover.server.harness.lifecycle_inventory as inventory_module

    monkeypatch.setattr(inventory_module, "worktree_inventory", inventory)
    server, state, _ = _start_test_server(tmp_path)
    cache = harness_daemon.LifecycleWorktreeInventoryCache(
        state, run_timeout_seconds=0.05
    )
    state.lifecycle_worktree_inventory_cache = cache
    try:
        cache.refresh_once()
        cache.refresh_once()
        assert started.wait(1)
        cache.refresh_once()
        status, body = cache.response()
    finally:
        release.set()
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert calls == 2
    assert status == 200
    assert body["worktrees"] == [{"path": "/scan-1"}]
    assert body["errors"] == [{"reason": "inventory_timeout"}]


def test_harnessd_provider_usage_returns_cached_snapshot_while_probe_is_slow(tmp_path):
    """A slow probe must never occupy the relay-facing request thread."""
    started = threading.Event()
    release = threading.Event()
    observed_at = datetime(2026, 10, 16, tzinfo=timezone.utc)

    class _Probe:
        command = None

        def __init__(self):
            self.calls = 0

        def read(self, *, host_id):
            self.calls += 1
            if self.calls > 1:
                started.set()
                release.wait(harness_relay_client.LOOPBACK_TIMEOUT_S + 1)
            return _provider_snapshot("openai", observed_at)

    server, state, base_url = _start_test_server(tmp_path)
    state.presets = {"codex": replace(DEFAULT_PRESETS["codex"], enabled=True)}
    state.provider_usage_probe = _Probe()
    cache = ProviderUsageRefreshCache(state, probe_timeout_seconds=0.05)
    state.provider_usage_cache = cache
    cache.refresh_once()
    refresh = threading.Thread(target=cache.refresh_once, daemon=True)
    refresh.start()
    assert started.wait(1)
    try:
        began = time.monotonic()
        _, body = _json_request(f"{base_url}/providers/usage")
        elapsed = time.monotonic() - began
    finally:
        release.set()
        refresh.join(1)
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert elapsed < 0.5
    assert cache.probe_timeout_seconds < harness_relay_client.LOOPBACK_TIMEOUT_S
    assert body["accounts"][0]["observed_at"] == observed_at.isoformat()
    assert body["accounts"][0]["status"] == "ok"


def test_provider_usage_background_refresh_keeps_last_good_snapshot_on_failure(
    tmp_path,
):
    first = datetime(2026, 10, 16, tzinfo=timezone.utc)
    second = datetime(2026, 10, 16, 0, 5, tzinfo=timezone.utc)

    class _Probe:
        command = None

        def __init__(self):
            self.responses = [
                _provider_snapshot("openai", first, used_percent=20),
                _provider_snapshot("openai", second, used_percent=30),
                _provider_snapshot(
                    "openai", second, status="error", error_category="timeout"
                ),
            ]

        def read(self, *, host_id):
            return self.responses.pop(0)

    server, state, _ = _start_test_server(tmp_path)
    try:
        state.presets = {"codex": replace(DEFAULT_PRESETS["codex"], enabled=True)}
        state.provider_usage_probe = _Probe()
        cache = ProviderUsageRefreshCache(state, probe_timeout_seconds=0.05)
        state.provider_usage_cache = cache

        cache.refresh_once()
        cache.refresh_once()
        refreshed = cache.accounts()[0]
        cache.refresh_once()
        failed = cache.accounts()[0]
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert refreshed["observed_at"] == second.isoformat()
    assert refreshed["windows"][0]["used_percent"] == 30
    assert failed["observed_at"] == second.isoformat()
    assert failed["windows"][0]["used_percent"] == 30
    assert (failed["status"], failed["error_category"]) == ("stale", "timeout")


def test_provider_usage_hung_probe_does_not_block_other_providers(tmp_path):
    started = threading.Event()
    release = threading.Event()
    claude_read = threading.Event()
    observed_at = datetime(2026, 10, 16, tzinfo=timezone.utc)

    class _HungCodex:
        command = None

        def read(self, *, host_id):
            started.set()
            release.wait(1)
            return _provider_snapshot("openai", observed_at)

    class _Claude:
        def read(self, *, host_id):
            claude_read.set()
            return _provider_snapshot("anthropic", observed_at)

    server, state, _ = _start_test_server(tmp_path)
    try:
        state.presets = {
            "codex": replace(DEFAULT_PRESETS["codex"], enabled=True),
            "claude-code": replace(DEFAULT_PRESETS["claude-code"], enabled=True),
        }
        state.provider_usage_probe = _HungCodex()
        state.claude_usage_probe = _Claude()
        cache = ProviderUsageRefreshCache(state, probe_timeout_seconds=0.05)
        state.provider_usage_cache = cache

        began = time.monotonic()
        cache.refresh_once()
        elapsed = time.monotonic() - began
    finally:
        release.set()
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert started.is_set()
    assert claude_read.is_set()
    assert elapsed < 0.5


def test_provider_usage_probe_slower_than_old_bound_completes_with_new_bound(tmp_path):
    """A healthy slow startup must not be mistaken for a hung provider."""
    observed_at = datetime(2026, 10, 16, tzinfo=timezone.utc)

    class _SlowButHealthyProbe:
        command = None

        def read(self, *, host_id):
            time.sleep(0.1)
            return _provider_snapshot("openai", observed_at, used_percent=40)

    server, state, _ = _start_test_server(tmp_path)
    try:
        state.presets = {"codex": replace(DEFAULT_PRESETS["codex"], enabled=True)}
        state.provider_usage_probe = _SlowButHealthyProbe()
        # 0.05s models the old bound; 0.2s models the increased bound without
        # making the suite wait for a real ten-second timeout.
        cache = ProviderUsageRefreshCache(state, probe_timeout_seconds=0.2)
        state.provider_usage_cache = cache

        cache.refresh_once()
        account = cache.accounts()[0]
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert account["status"] == "ok"
    assert account["windows"][0]["used_percent"] == 40


def test_provider_usage_does_not_reenter_hung_probe_and_publishes_late_success(
    tmp_path,
):
    observed_at = datetime(2026, 10, 16, tzinfo=timezone.utc)
    started = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    class _Probe:
        command = None

        def __init__(self):
            self.calls = 0

        def read(self, *, host_id):
            self.calls += 1
            if self.calls == 1:
                return _provider_snapshot("openai", observed_at, used_percent=20)
            started.set()
            release.wait(1)
            completed.set()
            return _provider_snapshot("openai", observed_at, used_percent=40)

    server, state, _ = _start_test_server(tmp_path)
    try:
        state.presets = {"codex": replace(DEFAULT_PRESETS["codex"], enabled=True)}
        probe = _Probe()
        state.provider_usage_probe = probe
        cache = ProviderUsageRefreshCache(state, probe_timeout_seconds=0.05)
        state.provider_usage_cache = cache

        cache.refresh_once()
        cache.refresh_once()
        stale = cache.accounts()[0]
        cache.refresh_once()
        skipped = cache.accounts()[0]
        release.set()
        assert completed.wait(1)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            late = cache.accounts()[0]
            if late["status"] == "ok" and late["windows"][0]["used_percent"] == 40:
                break
            time.sleep(0.01)
        else:
            pytest.fail("late successful probe was not published")
    finally:
        release.set()
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert probe.calls == 2
    assert (stale["status"], stale["error_category"]) == ("stale", "timeout")
    assert (skipped["status"], skipped["error_category"]) == ("stale", "timeout")
    assert late["status"] == "ok"
    assert late["windows"][0]["used_percent"] == 40


def test_harnessd_provider_usage_requires_auth_and_reports_unavailable_accounts(
    tmp_path,
):
    """The route must not inspect the runner's real provider credentials."""
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {
        "claude-code": replace(DEFAULT_PRESETS["claude-code"], enabled=True),
        "agy": replace(DEFAULT_PRESETS["agy"], enabled=True),
    }
    state.claude_usage_probe = ClaudeUsageProbe(
        credentials_path=tmp_path / "missing-credentials.json",
        keychain_reader=lambda: None,
    )

    class _UnavailableAgyProbe:
        def read(self, *, host_id):
            return ProviderAccountSnapshot(
                snapshot_id="agy-unavailable",
                dedup_key="agy-unavailable",
                provider="google",
                account_label="Antigravity",
                plan_label=None,
                host_id=host_id,
                status="usage_unavailable",
                observed_at=datetime(2026, 8, 13, tzinfo=timezone.utc),
                windows=(),
                source="agy-usage",
                error_category="not_authenticated",
            )

    state.agy_usage_probe = _UnavailableAgyProbe()
    state.provider_usage_cache.refresh_once()
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            _json_request(f"{base_url}/providers/usage")
        assert error.value.code == 401

        request = urllib.request.Request(
            f"{base_url}/providers/usage",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert response.status == 200
    assert {account["provider"] for account in body["accounts"]} == {
        "anthropic",
        "google",
    }
    assert {account["usage_status"] for account in body["accounts"]} == {
        "supported",
        "usage_unavailable",
    }
    assert {account["provider"]: account["status"] for account in body["accounts"]} == {
        "anthropic": "not_configured",
        "google": "usage_unavailable",
    }
    assert all(account["windows"] == [] for account in body["accounts"])
    assert datetime.fromisoformat(body["observed_at"]).tzinfo is not None


def test_harnessd_provider_usage_uses_configured_agy_probe(tmp_path):
    """A route-level Agy probe override keeps provider coverage hermetic."""

    class _FixtureAgyProbe:
        def read(self, *, host_id):
            return ProviderAccountSnapshot(
                snapshot_id="agy-fixture",
                dedup_key="agy-fixture",
                provider="google",
                account_label="fixture@example.com",
                plan_label=None,
                host_id=host_id,
                status="ok",
                observed_at=datetime(2026, 8, 13, tzinfo=timezone.utc),
                windows=(
                    ProviderUsageWindow(
                        kind="five_hour", used_percent=42.0, window_minutes=300
                    ),
                ),
                source="agy-usage",
            )

    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {"agy": replace(DEFAULT_PRESETS["agy"], enabled=True)}
    state.agy_usage_probe = _FixtureAgyProbe()
    state.provider_usage_cache.refresh_once()
    try:
        request = urllib.request.Request(
            f"{base_url}/providers/usage",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert response.status == 200
    assert body["accounts"][0]["account_label"] == "fixture@example.com"
    assert body["accounts"][0]["windows"][0]["used_percent"] == 42.0


def test_harnessd_provider_usage_shows_authenticated_cursor_identity_with_unreported_quota(
    tmp_path,
):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {"cursor": replace(DEFAULT_PRESETS["cursor"], enabled=True)}
    state.auth = AuthFlowManager(
        {
            "cursor": StaticAuthAdapter(
                "cursor",
                status_value=HarnessAuthStatus(
                    "cursor", "authenticated", label="person@example.com"
                ),
            )
        }
    )
    state.provider_usage_cache.refresh_once()
    try:
        request = urllib.request.Request(
            f"{base_url}/providers/usage",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert response.status == 200
    assert len(body["accounts"]) == 1
    account = body["accounts"][0]
    assert account["provider"] == "cursor"
    assert account["account_label"] == "person@example.com"
    assert account["account_identity"] == "person@example.com"
    assert account["plan_label"] is None
    assert account["harnesses"] == ["cursor"]
    assert account["usage_status"] == "usage_unavailable"
    assert account["status"] == "usage_unavailable"
    assert account["source"] == "cursor-cli-status"
    assert account["error_category"] == "quota_unsupported"
    assert account["windows"] == []


def test_harnessd_provider_usage_shows_connected_cursor_without_guessed_identity(
    tmp_path,
):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {"cursor": replace(DEFAULT_PRESETS["cursor"], enabled=True)}
    state.auth = AuthFlowManager(
        {
            "cursor": StaticAuthAdapter(
                "cursor", status_value=HarnessAuthStatus("cursor", "authenticated")
            )
        }
    )
    state.provider_usage_cache.refresh_once()
    try:
        request = urllib.request.Request(
            f"{base_url}/providers/usage",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    account = body["accounts"][0]
    assert account["account_label"] == "Cursor account (identity unavailable)"
    assert account["account_identity"] is None
    assert account["error_category"] == "quota_unsupported"


def test_harnessd_cursor_account_switch_replaces_cached_identity(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {"cursor": replace(DEFAULT_PRESETS["cursor"], enabled=True)}
    status = [HarnessAuthStatus("cursor", "authenticated", label="first@example.com")]

    class _SwitchingCursorAuth:
        def status(self):
            return status[0]

        def command(self):
            return []

    state.auth = AuthFlowManager({"cursor": _SwitchingCursorAuth()})
    state.provider_usage_cache.refresh_once()
    status[0] = HarnessAuthStatus("cursor", "authenticated", label="second@example.com")
    state.provider_usage_cache.refresh_once()
    try:
        request = urllib.request.Request(
            f"{base_url}/providers/usage",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert [account["account_label"] for account in body["accounts"]] == [
        "second@example.com"
    ]
    assert body["accounts"][0]["account_identity"] == "second@example.com"


def test_harnessd_provider_usage_omits_unauthenticated_cursor(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {"cursor": replace(DEFAULT_PRESETS["cursor"], enabled=True)}
    state.auth = AuthFlowManager(
        {
            "cursor": StaticAuthAdapter(
                "cursor",
                status_value=HarnessAuthStatus("cursor", "unauthenticated"),
            )
        }
    )
    state.provider_usage_cache.refresh_once()
    try:
        request = urllib.request.Request(
            f"{base_url}/providers/usage",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert response.status == 200
    assert body["accounts"] == []


def test_harnessd_provider_usage_reports_claude_windows(tmp_path):
    """The anthropic branch must emit a snapshot-shaped account, not the
    unavailable placeholder, when the probe has real windows to report."""
    observed_at = datetime(2026, 8, 9, 18, tzinfo=timezone.utc)

    class _StubClaudeProbe:
        def read(self, *, host_id):
            return ProviderAccountSnapshot(
                snapshot_id="snap-1",
                dedup_key="key-1",
                provider="anthropic",
                account_label="Claude Code",
                plan_label="max",
                host_id=host_id,
                status="ok",
                observed_at=observed_at,
                windows=(
                    ProviderUsageWindow(
                        kind="five_hour", used_percent=34.5, window_minutes=300
                    ),
                ),
                source="claude-oauth-usage",
            )

    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {
        "claude-code": replace(DEFAULT_PRESETS["claude-code"], enabled=True),
    }
    state.claude_usage_probe = _StubClaudeProbe()
    state.provider_usage_cache.refresh_once()
    try:
        request = urllib.request.Request(
            f"{base_url}/providers/usage",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert response.status == 200
    claude = [a for a in body["accounts"] if a["provider"] == "anthropic"][0]
    assert claude["usage_status"] == "supported"
    assert claude["status"] == "ok"
    assert claude["host_id"] == "test-host"
    assert claude["windows"][0]["kind"] == "five_hour"
    assert claude["windows"][0]["used_percent"] == 34.5


def test_harnessd_provider_usage_keeps_plan_label_on_a_failing_anthropic_card(
    tmp_path,
):
    """Before this branch, a failing Anthropic account rendered via
    _unavailable_provider_json, which reads detected.plan_label (populated
    by _with_claude_plan_label). The snapshot path (_provider_snapshot_json)
    hardcodes plan_label=None on every ClaudeUsageProbe failure, so without
    a fallback to detected.plan_label the card would lose its plan (e.g.
    "max") on every degraded read -- token_expired, timeout, unavailable,
    all of it."""

    class _FailingClaudeProbe:
        def read(self, *, host_id):
            return ProviderAccountSnapshot(
                snapshot_id="snap-fail",
                dedup_key="key-fail",
                provider="anthropic",
                account_label="Claude Code",
                plan_label=None,
                host_id=host_id,
                status="usage_unavailable",
                observed_at=datetime(2026, 8, 9, 18, tzinfo=timezone.utc),
                windows=(),
                source="claude-oauth-usage",
                error_category="token_expired",
            )

    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {
        "claude-code": replace(DEFAULT_PRESETS["claude-code"], enabled=True),
    }
    state.auth = AuthFlowManager(
        {
            "claude-code": StaticAuthAdapter(
                "claude-code",
                status_value=HarnessAuthStatus(
                    "claude-code", "authenticated", detail="max"
                ),
            )
        }
    )
    state.claude_usage_probe = _FailingClaudeProbe()
    state.provider_usage_cache.refresh_once()
    try:
        request = urllib.request.Request(
            f"{base_url}/providers/usage",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert response.status == 200
    claude = [a for a in body["accounts"] if a["provider"] == "anthropic"][0]
    assert claude["status"] == "usage_unavailable"
    assert claude["error_category"] == "token_expired"
    assert claude["plan_label"] == "max"


def test_harnessd_provider_usage_probes_codex_at_its_resolved_executable(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DROVER_CODEX_USAGE_TIMEOUT_SECONDS", "35")
    # harnessd inherits a launchd PATH that omits the CLI's install prefix, so a
    # probe spawning a bare "codex" cannot find it. The preset already resolved
    # the absolute path through the login shell; the probe must reuse it.
    codex_program = tmp_path / "codex-cli.py"
    codex_program.write_text("""\
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    if request["method"] == "initialize":
        result = {"userAgent": "fake"}
    elif request["method"] == "account/read":
        result = {"account": {"email": "person@example.com", "planType": "plus"}}
    elif request["method"] == "account/rateLimits/read":
        result = {"rateLimits": {"primary": {"usedPercent": 25}}}
    else:
        continue
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
""")
    codex = tmp_path / "codex-cli"
    codex.write_text(
        "#!/bin/sh\n" f"exec '{sys.executable}' '{codex_program}' \"$@\"\n"
    )
    codex.chmod(0o755)

    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {
        "codex": replace(
            DEFAULT_PRESETS["codex"],
            command=("/bin/zsh", "-lc", f"exec {codex}"),
            enabled=True,
            executable=str(codex),
        ),
    }
    state.provider_usage_cache.refresh_once()
    try:
        request = urllib.request.Request(
            f"{base_url}/providers/usage",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert state.provider_usage_probe.command == (str(codex), "app-server", "--stdio")
    assert state.provider_usage_probe.timeout_s == 35.0
    assert [account["provider"] for account in body["accounts"]] == ["openai"]
    account = body["accounts"][0]
    assert account["status"] == "ok"
    assert account["error_category"] is None
    assert account["plan_label"] == "plus"
    assert [window["used_percent"] for window in account["windows"]] == [25.0]


def test_harnessd_provider_usage_reports_codex_cli_not_found(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.presets = {
        "codex": replace(DEFAULT_PRESETS["codex"], enabled=True, executable=None),
    }
    state.provider_usage_cache.refresh_once()
    try:
        request = urllib.request.Request(
            f"{base_url}/providers/usage",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    account = body["accounts"][0]
    assert account["status"] == "error"
    assert account["error_category"] == "cli_not_found"


def test_harnessd_content_bundle_requires_auth_and_is_disabled_by_default(tmp_path):
    target = tmp_path / "AGENTS.md"
    target.write_text("Use the deployment skill.\n", encoding="utf-8")
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    try:
        with pytest.raises(urllib.error.HTTPError) as unauthorized:
            _json_request(
                f"{base_url}/advisory/content-bundle",
                payload={"target_ids": ["AGENTS.md"]},
            )
        assert unauthorized.value.code == 401

        request = urllib.request.Request(
            f"{base_url}/advisory/content-bundle",
            data=json.dumps({"target_ids": ["AGENTS.md"]}).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": "Bearer secret",
                "Content-Type": "application/json",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as disabled:
            urllib.request.urlopen(request, timeout=5)
        assert disabled.value.code == 403
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_content_bundle_requires_configured_token_even_when_enabled(tmp_path):
    target = tmp_path / "AGENTS.md"
    target.write_text("Use the deployment skill.\n", encoding="utf-8")
    server, state, base_url = _start_test_server(
        tmp_path,
        advisory_content=_content_config(target),
    )
    try:
        with pytest.raises(urllib.error.HTTPError) as unauthorized:
            _json_request(
                f"{base_url}/advisory/content-bundle",
                payload={"target_ids": ["AGENTS.md"]},
            )
        assert unauthorized.value.code == 401
        assert json.loads(unauthorized.value.read())["error"] == (
            "authentication required"
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_running_harnessd_applies_live_consent_and_revoke_without_restart(tmp_path):
    """Catches a daemon continuing to use its startup AdvisoryContentConfig."""

    target = tmp_path / "AGENTS.md"
    target.write_text("Use the deployment skill.\n", encoding="utf-8")
    server, state, base_url = _start_test_server(
        tmp_path,
        api_token="secret",
        advisory_content=_content_config(target),
    )
    state.content_consent = DurableContentConsent(tmp_path / "consent.json")

    def post(path: str, payload: dict):
        request = urllib.request.Request(
            f"{base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": "Bearer secret",
                "Content-Type": "application/json",
            },
        )
        return urllib.request.urlopen(request, timeout=5)

    try:
        with pytest.raises(urllib.error.HTTPError) as disabled:
            post("/advisory/content-bundle", {"target_ids": ["AGENTS.md"]})
        assert disabled.value.code == 403

        with post("/advisory/content-consent", {"enabled": True, "epoch": 7}) as res:
            assert json.loads(res.read()) == {"enabled": True, "epoch": 7}
        with post("/advisory/content-bundle", {"target_ids": ["AGENTS.md"]}) as res:
            assert json.loads(res.read())["targets"][0]["target_id"] == "AGENTS.md"

        with post("/advisory/content-consent", {"enabled": False, "epoch": 8}) as res:
            assert json.loads(res.read()) == {"enabled": False, "epoch": 8}
        with pytest.raises(urllib.error.HTTPError) as stale:
            post("/advisory/content-consent", {"enabled": True, "epoch": 7})
        assert stale.value.code == 409
        assert json.loads(stale.value.read()) == {
            "error": "stale consent epoch",
            "code": "stale_consent_epoch",
            "current_epoch": 8,
            "current_enabled": False,
        }
        with pytest.raises(urllib.error.HTTPError) as revoked:
            post("/advisory/content-bundle", {"target_ids": ["AGENTS.md"]})
        assert revoked.value.code == 403
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_content_consent_override_survives_restart_and_rejects_stale_enable(tmp_path):
    """Catches restart or delayed relay traffic resurrecting revoked consent."""

    path = tmp_path / "consent.json"
    first = DurableContentConsent(path)
    assert first.apply(enabled=True, epoch=4) == {"enabled": True, "epoch": 4}
    assert first.apply(enabled=False, epoch=5) == {"enabled": False, "epoch": 5}

    restarted = DurableContentConsent(path)
    assert restarted.snapshot() == {"enabled": False, "epoch": 5}
    with pytest.raises(ValueError, match="stale consent epoch"):
        restarted.apply(enabled=True, epoch=4)
    assert restarted.snapshot() == {"enabled": False, "epoch": 5}


def test_unknown_epoch_is_idempotent_disabled_and_cannot_enable(tmp_path):
    """Catches default epoch zero becoming an implicit enable signal."""

    consent = DurableContentConsent(tmp_path / "consent.json")
    assert consent.apply(enabled=False, epoch=0) == {"enabled": False, "epoch": 0}
    with pytest.raises(ValueError, match="epoch zero must be disabled"):
        consent.apply(enabled=True, epoch=0)


def test_standalone_config_bootstrap_cannot_override_durable_revoke(tmp_path):
    """Catches local compatibility fallback resurrecting consent on restart."""

    path = tmp_path / "consent.json"
    first = DurableContentConsent(path, initial_enabled=True)
    assert first.snapshot() == {"enabled": True, "epoch": 1}
    first.apply(enabled=False, epoch=2)

    restarted = DurableContentConsent(path, initial_enabled=True)
    assert restarted.snapshot() == {"enabled": False, "epoch": 2}


def test_content_consent_control_is_fail_closed_without_daemon_token(tmp_path):
    """Catches auth-off harnessd accepting a control-plane consent mutation."""

    target = tmp_path / "AGENTS.md"
    target.write_text("Use the deployment skill.\n", encoding="utf-8")
    server, state, base_url = _start_test_server(
        tmp_path,
        advisory_content=_content_config(target),
    )
    state.content_consent = DurableContentConsent(tmp_path / "consent.json")
    request = urllib.request.Request(
        f"{base_url}/advisory/content-consent",
        data=json.dumps({"enabled": True, "epoch": 1}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with pytest.raises(urllib.error.HTTPError) as unauthorized:
            urllib.request.urlopen(request, timeout=5)
        assert unauthorized.value.code == 401
        assert state.content_consent.snapshot() == {"enabled": False, "epoch": 0}
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_content_bundle_accepts_only_configured_target_ids_and_is_ephemeral(
    tmp_path,
):
    target = tmp_path / "AGENTS.md"
    target.write_text(
        "api_token = 'top-secret'\nUse the deployment skill.\n",
        encoding="utf-8",
    )
    server, state, base_url = _start_test_server(
        tmp_path,
        api_token="secret",
        advisory_content=_content_config(target),
    )

    def post(payload):
        request = urllib.request.Request(
            f"{base_url}/advisory/content-bundle",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": "Bearer secret",
                "Content-Type": "application/json",
            },
        )
        return urllib.request.urlopen(request, timeout=5)

    try:
        with pytest.raises(urllib.error.HTTPError) as arbitrary_path:
            post({"target_ids": [str(target)]})
        assert arbitrary_path.value.code == 400

        with post({"target_ids": ["AGENTS.md"]}) as response:
            body_bytes = response.read()
            body = json.loads(body_bytes.decode("utf-8"))
            headers = response.headers
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert headers["Cache-Control"] == "no-store"
    assert set(body) == {"bundle_hash", "created_at", "targets"}
    assert set(body["targets"][0]) == {
        "target_id",
        "content_hash",
        "redacted_content",
    }
    assert body["targets"][0]["target_id"] == "AGENTS.md"
    assert "top-secret" not in body_bytes.decode("utf-8")
    assert body["targets"][0]["redacted_content"].endswith(
        "Use the deployment skill.\n"
    )
    assert not list(tmp_path.rglob("*bundle*"))


def test_harnessd_content_version_is_authenticated_hashes_only_and_no_store(tmp_path):
    target = tmp_path / "AGENTS.md"
    target.write_text("private prompt body\n", encoding="utf-8")
    server, state, base_url = _start_test_server(
        tmp_path,
        api_token="secret",
        advisory_content=_content_config(target),
    )
    state.content_consent = DurableContentConsent(tmp_path / "consent.json")
    state.content_consent.apply(enabled=True, epoch=1)

    def post(*, authorized: bool):
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers["Authorization"] = "Bearer secret"
        request = urllib.request.Request(
            f"{base_url}/advisory/content-version",
            data=json.dumps({"target_ids": ["AGENTS.md"]}).encode("utf-8"),
            method="POST",
            headers=headers,
        )
        return urllib.request.urlopen(request, timeout=5)

    try:
        with pytest.raises(urllib.error.HTTPError) as unauthorized:
            post(authorized=False)
        assert unauthorized.value.code == 401

        with post(authorized=True) as response:
            body_bytes = response.read()
            body = json.loads(body_bytes)
            headers = response.headers
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert headers["Cache-Control"] == "no-store"
    assert set(body) == {"bundle_hash", "targets"}
    assert set(body["targets"][0]) == {"target_id", "content_hash"}
    assert body["targets"][0]["target_id"] == "AGENTS.md"
    assert b"private prompt body" not in body_bytes


def test_harnessd_content_bundle_rejects_oversized_request_before_parsing(tmp_path):
    target = tmp_path / "AGENTS.md"
    target.write_text("Use the deployment skill.\n", encoding="utf-8")
    server, state, base_url = _start_test_server(
        tmp_path,
        api_token="secret",
        advisory_content=_content_config(target),
    )
    request = urllib.request.Request(
        f"{base_url}/advisory/content-bundle",
        data=json.dumps({"target_ids": ["x" * 140_000]}).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": "Bearer secret",
            "Content-Type": "application/json",
        },
    )
    try:
        with pytest.raises(urllib.error.HTTPError) as oversized:
            urllib.request.urlopen(request, timeout=5)
        assert oversized.value.code == 413
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_auth_status_route(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager(
        {
            "claude-code": StaticAuthAdapter(
                "claude-code",
                status_value=HarnessAuthStatus("claude-code", "unauthenticated"),
            )
        }
    )
    try:
        req = urllib.request.Request(
            f"{base_url}/auth/claude-code/status",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()
        state.pty.close_all()

    assert response.status == 200
    assert body["host_id"] == "test-host"
    assert body["harness"] == "claude-code"
    assert body["state"] == "unauthenticated"


def test_harnessd_auth_start_poll_and_cancel(tmp_path):
    script = tmp_path / "login.py"
    script.write_text(
        "import time\n"
        "print('Open https://example.test/device and enter WXYZ-1234', flush=True)\n"
        "time.sleep(5)\n"
    )
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager(
        {
            "codex": StaticAuthAdapter(
                "codex",
                status_value=HarnessAuthStatus("codex", "unauthenticated"),
                start_command=[sys.executable, str(script)],
            )
        },
        timeout_s=30,
    )
    try:
        req = urllib.request.Request(
            f"{base_url}/auth/codex/start",
            data=b"{}",
            method="POST",
            headers={
                "Authorization": "Bearer secret",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            assert response.status == 200
            started = json.loads(response.read().decode("utf-8"))
        flow_id = started["flow_id"]

        poll_req = urllib.request.Request(
            f"{base_url}/auth/codex/flows/{flow_id}",
            headers={"Authorization": "Bearer secret"},
        )
        _wait_until(
            lambda: json.loads(
                urllib.request.urlopen(poll_req, timeout=5).read().decode("utf-8")
            ).get("login_url")
        )
        with urllib.request.urlopen(poll_req, timeout=5) as response:
            polled = json.loads(response.read().decode("utf-8"))

        cancel_req = urllib.request.Request(
            f"{base_url}/auth/codex/flows/{flow_id}/cancel",
            data=b"{}",
            method="POST",
            headers={
                "Authorization": "Bearer secret",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(cancel_req, timeout=5) as response:
            cancelled = json.loads(response.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()
        state.pty.close_all()

    assert started["host_id"] == "test-host"
    assert started["harness"] == "codex"
    assert polled["host_id"] == "test-host"
    assert cancelled["state"] == "cancelled"
    assert cancelled["host_id"] == "test-host"


def test_harnessd_auth_routes_require_bearer_token(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager(
        {
            "codex": StaticAuthAdapter(
                "codex",
                status_value=HarnessAuthStatus("codex", "unauthenticated"),
            )
        }
    )
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{base_url}/auth/codex/status", timeout=5)
    finally:
        server.shutdown()
        server.server_close()
        state.pty.close_all()

    assert exc_info.value.code == 401


def test_harnessd_auth_status_unknown_harness_returns_404(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager({})
    try:
        req = urllib.request.Request(
            f"{base_url}/auth/unknown/status",
            headers={"Authorization": "Bearer secret"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5)
    finally:
        server.shutdown()
        server.server_close()
        state.pty.close_all()

    assert exc_info.value.code == 404


def test_harnessd_auth_status_unavailable_returns_404(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager({"agy": StaticAuthAdapter("agy")})
    try:
        req = urllib.request.Request(
            f"{base_url}/auth/agy/status",
            headers={"Authorization": "Bearer secret"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5)
        body = json.loads(exc_info.value.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()
        state.pty.close_all()

    assert exc_info.value.code == 404
    assert body["host_id"] == "test-host"
    assert body["harness"] == "agy"
    assert body["state"] == "unavailable"


def test_harnessd_auth_status_decodes_harness_path(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager(
        {
            "provider/test": StaticAuthAdapter(
                "provider/test",
                status_value=HarnessAuthStatus("provider/test", "unauthenticated"),
            )
        }
    )
    try:
        req = urllib.request.Request(
            f"{base_url}/auth/provider%2Ftest/status",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()
        state.pty.close_all()

    assert response.status == 200
    assert body["harness"] == "provider/test"


def test_harnessd_auth_flow_unknown_id_returns_404(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager(
        {
            "codex": StaticAuthAdapter(
                "codex",
                status_value=HarnessAuthStatus("codex", "unauthenticated"),
            )
        }
    )
    try:
        req = urllib.request.Request(
            f"{base_url}/auth/codex/flows/missing",
            headers={"Authorization": "Bearer secret"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5)
    finally:
        server.shutdown()
        server.server_close()
        state.pty.close_all()

    assert exc_info.value.code == 404


def test_harnessd_auth_start_unsupported_returns_400(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager({"agy": StaticAuthAdapter("agy")})
    try:
        req = urllib.request.Request(
            f"{base_url}/auth/agy/start",
            data=b"{}",
            method="POST",
            headers={
                "Authorization": "Bearer secret",
                "Content-Type": "application/json",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5)
    finally:
        server.shutdown()
        server.server_close()
        state.pty.close_all()

    assert exc_info.value.code == 400


def test_harnessd_auth_start_launch_failure_returns_structured_500(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager(
        {"codex": StaticAuthAdapter("codex", start_command=["missing-cli"])}
    )
    try:
        req = urllib.request.Request(
            f"{base_url}/auth/codex/start",
            data=b"{}",
            method="POST",
            headers={
                "Authorization": "Bearer secret",
                "Content-Type": "application/json",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5)
        body = json.loads(exc_info.value.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()
        state.pty.close_all()

    assert exc_info.value.code == 500
    assert body == {"error": "authentication command could not start"}


def test_resolve_harness_presets_enables_available_login_shell_clis(
    monkeypatch, tmp_path
):
    class _Completed:
        def __init__(self, *, returncode: int, stdout: str):
            self.returncode = returncode
            self.stdout = stdout

    def fake_run(argv, **kwargs):
        command = argv[-1]
        if command.endswith("codex"):
            return _Completed(returncode=0, stdout="/opt/homebrew/bin/codex\n")
        return _Completed(returncode=1, stdout="")

    monkeypatch.setattr("drover.server.harness.auth.subprocess.run", fake_run)
    monkeypatch.setattr("drover.server.harness.auth.Path.home", lambda: tmp_path)
    presets = resolve_harness_presets(
        {
            "shell": DEFAULT_PRESETS["shell"],
            "codex": DEFAULT_PRESETS["codex"],
            "agy": DEFAULT_PRESETS["agy"],
        },
        shell="/bin/zsh",
    )

    assert presets["shell"].enabled is True
    assert presets["codex"].enabled is True
    assert presets["codex"].command == (
        "/bin/zsh",
        "-lc",
        "exec /opt/homebrew/bin/codex",
    )
    assert presets["agy"].enabled is False
    assert "not found" in presets["agy"].description


def test_resolve_harness_presets_records_resolved_executable(monkeypatch, tmp_path):
    class _Completed:
        def __init__(self, *, returncode: int, stdout: str):
            self.returncode = returncode
            self.stdout = stdout

    def fake_run(argv, **kwargs):
        command = argv[-1]
        if command.endswith("codex"):
            return _Completed(returncode=0, stdout="/opt/homebrew/bin/codex\n")
        return _Completed(returncode=1, stdout="")

    monkeypatch.setattr("drover.server.harness.auth.subprocess.run", fake_run)
    monkeypatch.setattr("drover.server.harness.auth.Path.home", lambda: tmp_path)

    presets = resolve_harness_presets(
        {
            "shell": DEFAULT_PRESETS["shell"],
            "codex": DEFAULT_PRESETS["codex"],
            "agy": DEFAULT_PRESETS["agy"],
        },
        shell="/bin/zsh",
    )

    # The launch command wraps the binary in a login shell, so the bare path has
    # to be carried separately for probes that spawn the CLI directly.
    assert presets["codex"].executable == "/opt/homebrew/bin/codex"
    assert presets["shell"].executable is None
    assert presets["agy"].executable is None


def test_resolve_harness_presets_clears_the_executable_when_the_cli_disappears(
    monkeypatch, tmp_path
):
    class _Completed:
        returncode = 1
        stdout = ""

    monkeypatch.setattr("drover.server.harness.auth.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        "drover.server.harness.auth.subprocess.run",
        lambda *args, **kwargs: _Completed(),
    )

    presets = resolve_harness_presets(
        {
            "codex": replace(
                DEFAULT_PRESETS["codex"], executable="/opt/homebrew/bin/codex"
            )
        },
        shell="/bin/zsh",
    )

    assert presets["codex"].enabled is False
    assert presets["codex"].executable is None


def test_resolve_harness_presets_discovers_nvm_clis_and_preserves_node_path(
    monkeypatch, tmp_path
):
    class _Completed:
        returncode = 1
        stdout = ""

    nvm_bin = tmp_path / ".nvm/versions/node/v24.13.0/bin"
    nvm_bin.mkdir(parents=True)
    codex = nvm_bin / "codex"
    codex.write_text("#!/usr/bin/env node\n")
    codex.chmod(0o755)

    monkeypatch.setattr("drover.server.harness.auth.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        "drover.server.harness.auth.subprocess.run",
        lambda *args, **kwargs: _Completed(),
    )

    presets = resolve_harness_presets(
        {"codex": DEFAULT_PRESETS["codex"]},
        shell="/bin/zsh",
    )

    assert presets["codex"].enabled is True
    assert presets["codex"].command == (
        "/bin/zsh",
        "-lc",
        f"export PATH={nvm_bin}:$PATH; exec {codex}",
    )


def test_resolve_harness_presets_enables_versioned_claude_cli(monkeypatch, tmp_path):
    class _Completed:
        returncode = 1
        stdout = ""

    versions_dir = tmp_path / ".local/share/claude/versions"
    versions_dir.mkdir(parents=True)
    older = versions_dir / "2.1.183"
    newer = versions_dir / "2.1.185"
    older.write_text("")
    newer.write_text("")
    older.chmod(0o755)
    newer.chmod(0o755)

    monkeypatch.setattr("drover.server.harness.auth.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        "drover.server.harness.auth.subprocess.run",
        lambda *args, **kwargs: _Completed(),
    )

    presets = resolve_harness_presets(
        {
            "shell": DEFAULT_PRESETS["shell"],
            "claude-code": DEFAULT_PRESETS["claude-code"],
        },
        shell="/bin/zsh",
    )

    assert presets["claude-code"].enabled is True
    assert presets["claude-code"].command == (
        "/bin/zsh",
        "-lc",
        f"exec {newer}",
    )
    assert f"available at {newer}" in presets["claude-code"].description


def test_native_resume_launches_through_the_structured_adapter(tmp_path):
    """Native resume is the adapter's `resume` operation (drover#422).

    The daemon no longer appends provider resume flags to a terminal command:
    the structured launch hands the native session ID to the adapter, which
    owns the flag (covered per adapter in test_builtin_harness_adapters).
    """
    server, state, base_url = _start_test_server(tmp_path)
    starts = []

    class _Structured:
        def start(self, session_id, **kwargs):
            starts.append(kwargs)

        def has(self, session_id):
            return False

    state.structured = _Structured()
    try:
        status, created = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "command": ["fake-claude"],
                "cwd": str(tmp_path),
                "native_resume": {"session_id": "claude-native-1", "label": "work"},
            },
        )
        assert status == 201
        assert starts[0]["native_session_id"] == "claude-native-1"
        row = state.registry.get_session(created["session_id"])
        assert (row.native_session_id, row.native_resume_label) == (
            "claude-native-1",
            "work",
        )
        for refused in ({"latest": True}, {"mode": "continue"}):
            with pytest.raises(urllib.error.HTTPError) as rejection:
                _json_request(
                    f"{base_url}/sessions",
                    payload={
                        "harness": "claude-code",
                        "mode": "structured",
                        "command": ["fake-claude"],
                        "cwd": str(tmp_path),
                        "native_resume": refused,
                    },
                )
            assert rejection.value.code == 400
            assert "session_id" in json.loads(rejection.value.read())["error"]
        assert len(starts) == 1
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_discovers_claude_native_resume_sessions(tmp_path):
    session_dir = tmp_path / ".claude/projects/-home-Arnab-dev-nexus"
    session_dir.mkdir(parents=True)
    session = session_dir / "claude-session-1.jsonl"
    session.write_text(
        "\n".join(
            [
                json.dumps({"type": "last-prompt", "sessionId": "claude-session-1"}),
                json.dumps(
                    {
                        "type": "user",
                        "cwd": "/home/Arnab/dev/nexus",
                        "timestamp": "2026-06-23T01:00:00Z",
                    }
                ),
            ]
        )
    )

    candidates = discover_native_resume_sessions(
        home=tmp_path,
        harness="claude-code",
        cwd="/home/Arnab/dev/nexus",
    )

    assert candidates == [
        {
            "cwd": "/home/Arnab/dev/nexus",
            "harness": "claude-code",
            "label": "nexus · claude-s",
            "native_resume": {
                "label": "nexus · claude-s",
                "session_id": "claude-session-1",
            },
            "path_hint": str(session),
            "session_id": "claude-session-1",
            "source": "claude jsonl",
            "updated_at": candidates[0]["updated_at"],
        }
    ]


def test_reads_claude_jsonl_native_transcript(tmp_path):
    session_dir = tmp_path / ".claude/projects/-home-Arnab-dev-nexus"
    session_dir.mkdir(parents=True)
    session = session_dir / "claude-session-1.jsonl"
    session.write_text(
        "\n".join(
            [
                json.dumps({"type": "last-prompt", "sessionId": "claude-session-1"}),
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": "claude-session-1",
                        "cwd": "/home/Arnab/dev/nexus",
                        "timestamp": "2026-06-23T01:00:00Z",
                        "uuid": "user-1",
                        "message": {
                            "role": "user",
                            "content": "Summarise this project.",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "sessionId": "claude-session-1",
                        "cwd": "/home/Arnab/dev/nexus",
                        "timestamp": "2026-06-23T01:00:01Z",
                        "uuid": "assistant-1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "text", "text": "I will inspect it."},
                                {
                                    "type": "tool_use",
                                    "name": "Bash",
                                    "input": {
                                        "description": "Inspect repo",
                                        "command": "ls -1",
                                    },
                                },
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": "claude-session-1",
                        "cwd": "/home/Arnab/dev/nexus",
                        "timestamp": "2026-06-23T01:00:02Z",
                        "uuid": "tool-result-1",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "tool-1",
                                    "content": "README.md\nsrc\n",
                                }
                            ],
                        },
                    }
                ),
            ]
        )
    )

    transcript = native_transcript_for_session(
        home=tmp_path,
        harness="claude-code",
        cwd="/home/Arnab/dev/nexus",
    )

    assert transcript["source"] == "claude jsonl"
    assert transcript["session_id"] == "claude-session-1"
    assert [item["role"] for item in transcript["messages"]] == [
        "user",
        "assistant",
        "tool_use",
        "tool_result",
    ]
    assert transcript["messages"][0]["text"] == "Summarise this project."
    assert transcript["messages"][1]["text"] == "I will inspect it."
    assert transcript["messages"][2]["title"] == "Tool: Bash"
    assert "```sh\nls -1\n```" in transcript["messages"][2]["text"]
    assert "README.md" in transcript["messages"][3]["text"]


def test_reads_codex_jsonl_native_transcript(tmp_path):
    session_dir = tmp_path / ".codex/sessions/2026/06/23"
    session_dir.mkdir(parents=True)
    session_id = "019ef2b6-7000-79c3-93c6-039d129b9513"
    session = session_dir / f"rollout-2026-06-23T01-00-00-{session_id}.jsonl"
    session.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session_meta",
                        "timestamp": "2026-06-23T01:00:00Z",
                        "payload": {
                            "id": session_id,
                            "cwd": "/Users/arnabmac/jenny/nexus",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "timestamp": "2026-06-23T01:00:01Z",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "Check status."}
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "timestamp": "2026-06-23T01:00:02Z",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": "I will inspect git."}
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "timestamp": "2026-06-23T01:00:03Z",
                        "payload": {
                            "type": "function_call",
                            "name": "exec_command",
                            "call_id": "call-1",
                            "arguments": json.dumps({"cmd": "git status --short"}),
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "timestamp": "2026-06-23T01:00:04Z",
                        "payload": {
                            "type": "function_call_output",
                            "call_id": "call-1",
                            "output": "M src/drover/server/metrics.py\n",
                        },
                    }
                ),
            ]
        )
    )

    transcript = native_transcript_for_session(
        home=tmp_path,
        harness="codex",
        cwd="/Users/arnabmac/jenny/nexus",
    )

    assert transcript["source"] == "codex jsonl"
    assert transcript["session_id"] == session_id
    assert [item["role"] for item in transcript["messages"]] == [
        "user",
        "assistant",
        "tool_use",
        "tool_result",
    ]
    assert transcript["messages"][0]["text"] == "Check status."
    assert transcript["messages"][2]["title"] == "Tool: exec_command"
    assert "```sh\ngit status --short\n```" in transcript["messages"][2]["text"]
    assert "metrics.py" in transcript["messages"][3]["text"]


def test_discovers_codex_native_resume_sessions(tmp_path):
    session_dir = tmp_path / ".codex/sessions/2026/06/23"
    session_dir.mkdir(parents=True)
    session_id = "019ef2b6-7000-79c3-93c6-039d129b9513"
    session = session_dir / f"rollout-2026-06-23T01-00-00-{session_id}.jsonl"
    session.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {}}),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "cwd": "/Users/arnabmac/jenny/nexus",
                            "type": "task_started",
                        },
                    }
                ),
            ]
        )
    )

    candidates = discover_native_resume_sessions(
        home=tmp_path,
        harness="codex",
        cwd="/Users/arnabmac/jenny/nexus",
    )

    assert len(candidates) == 1
    assert candidates[0]["harness"] == "codex"
    assert candidates[0]["session_id"] == session_id
    assert candidates[0]["native_resume"]["session_id"] == session_id
    assert candidates[0]["cwd"] == "/Users/arnabmac/jenny/nexus"
    assert candidates[0]["path_hint"] == str(session)


def test_native_history_metadata_refuses_sources_beyond_its_configured_hard_cap(
    tmp_path,
):
    session_dir = tmp_path / ".claude/projects/project"
    session_dir.mkdir(parents=True)
    for session_id in ("first", "second"):
        (session_dir / f"{session_id}.jsonl").write_text(
            json.dumps({"sessionId": session_id}), encoding="utf-8"
        )

    with pytest.raises(ValueError, match="max_records"):
        discover_native_history_metadata(tmp_path, max_records=1)


def test_harnessd_creates_shell_session(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        status, payload = _json_request(
            f"{base_url}/sessions",
            payload={"harness": "shell", "cwd": str(tmp_path)},
        )
        assert status == 201
        assert payload["status"] == "running"
        assert payload["pid"] > 0

        session = state.registry.get_session(payload["session_id"])
        assert session is not None
        assert session.host_id == "test-host"
        assert session.harness == "shell"
        assert session.status == "running"
        events = state.registry.list_events(session.session_id)
        assert events[0].event_type == "session.started"
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_lists_and_gets_live_sessions(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        _, created = _json_request(
            f"{base_url}/sessions",
            payload={"harness": "shell", "cwd": str(tmp_path)},
        )

        status, inventory = _json_request(f"{base_url}/sessions")
        assert status == 200
        assert inventory["host_id"] == "test-host"
        assert [item["session_id"] for item in inventory["sessions"]] == [
            created["session_id"]
        ]
        assert inventory["sessions"][0]["status"] == "running"

        _, session = _json_request(f"{base_url}/sessions/{created['session_id']}")
        assert session["session_id"] == created["session_id"]
        assert session["pid"] == created["pid"]
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def _expected_structured_json(row) -> dict:
    return {
        "session_id": row.session_id,
        "client_session_id": row.client_session_id,
        "parent_session_id": row.parent_session_id,
        "harness": row.harness,
        "command": row.command,
        "cwd": row.cwd,
        "pid": None,
        "status": row.status,
        "mode": row.mode or "structured",
        "awaiting": row.awaiting,
        "attention_id": row.attention_id,
        "model": row.model,
        "thinking_effort": row.thinking_effort,
        "last_activity": (row.last_activity.isoformat() if row.last_activity else None),
    }


def test_harnessd_listing_merges_pty_registry_and_manager_only_sessions(tmp_path):
    # The listing has three sources that must all survive the batched
    # registry read: live PTY sessions, structured rows the host-scoped
    # registry listing returns, and ids only the in-memory manager knows
    # about (whose rows the host listing does not return).
    server, state, base_url = _start_test_server(tmp_path)
    try:
        _, created = _json_request(
            f"{base_url}/sessions",
            payload={"harness": "shell", "cwd": str(tmp_path)},
        )
        pty_id = created["session_id"]

        for index in range(3):
            state.registry.create_session(
                host_id="test-host",
                harness="claude-code",
                command="claude",
                session_id=f"structured-{index}",
                status="terminated",
                cwd=str(tmp_path),
                mode="structured",
                model="opus",
                thinking_effort="high",
            )
        state.registry.register_host(
            host_id="other-host", display_name="Other", kind="linux"
        )
        state.registry.create_session(
            host_id="other-host",
            harness="claude-code",
            command="claude",
            session_id="manager-only",
            status="running",
            cwd=str(tmp_path),
            mode="structured",
        )
        # Model a genuine in-memory-only entry. A registry row by itself is
        # unknown, while an entry the manager owns has a live busy reading.
        state.structured.session_ids = lambda: ["manager-only"]  # type: ignore[method-assign]
        state.structured.has = lambda session_id: session_id == "manager-only"  # type: ignore[method-assign]
        state.structured.is_busy = lambda session_id: False  # type: ignore[method-assign]
        state.structured.turn_in_flight = lambda session_id: False  # type: ignore[method-assign]

        status, inventory = _json_request(f"{base_url}/sessions")
        assert status == 200
        assert inventory["host_id"] == "test-host"
        by_id = {item["session_id"]: item for item in inventory["sessions"]}
        assert set(by_id) == {
            pty_id,
            "structured-0",
            "structured-1",
            "structured-2",
            "manager-only",
        }

        pty_row = state.registry.get_session(pty_id)
        assert by_id[pty_id]["pid"] == created["pid"]
        assert by_id[pty_id]["status"] == "running"
        assert by_id[pty_id]["mode"] == (pty_row.mode or "pty")
        assert by_id[pty_id]["awaiting"] == pty_row.awaiting
        assert by_id[pty_id]["model"] == pty_row.model
        assert by_id[pty_id]["thinking_effort"] == pty_row.thinking_effort
        assert "turn_active" not in by_id[pty_id]

        for session_id in ("structured-0", "structured-1", "structured-2"):
            expected = _expected_structured_json(state.registry.get_session(session_id))
            assert by_id[session_id] == expected
            assert expected["status"] == "terminated"

        # The manager-only id still resolves through the per-id lookup and
        # has an explicit host-backed idle state. Registry-only rows above do
        # not claim a live structured-turn state.
        manager_expected = _expected_structured_json(
            state.registry.get_session("manager-only")
        ) | {"turn_active": False}
        assert by_id["manager-only"] == manager_expected
        assert by_id["manager-only"]["status"] == "running"
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_listing_registry_lookups_do_not_scale_with_session_count(tmp_path):
    # Regression: GET /sessions used to re-fetch every structured row with
    # its own registry.get_session() after list_sessions() had already
    # returned the complete rows. Each of those is a separate control-plane
    # connection window (300-500ms on the live hub), so a 114-session host
    # spent ~45s per request. The lookup count must be flat in the number of
    # sessions.
    server, state, base_url = _start_test_server(tmp_path)
    try:
        registry = state.registry
        real_get_session = registry.get_session
        real_list_sessions = registry.list_sessions
        calls = {"get_session": 0, "list_sessions": 0}

        def counting_get_session(session_id):
            calls["get_session"] += 1
            return real_get_session(session_id)

        def counting_list_sessions(**kwargs):
            calls["list_sessions"] += 1
            return real_list_sessions(**kwargs)

        registry.get_session = counting_get_session  # type: ignore[method-assign]
        registry.list_sessions = counting_list_sessions  # type: ignore[method-assign]

        def seed(start, count):
            for index in range(start, start + count):
                registry.create_session(
                    host_id="test-host",
                    harness="claude-code",
                    command="claude",
                    session_id=f"structured-{index}",
                    status="terminated",
                    mode="structured",
                )

        def measure(expected_sessions):
            calls["get_session"] = 0
            calls["list_sessions"] = 0
            # Above the default archived cap, so every seeded row is listed.
            _, inventory = _json_request(f"{base_url}/sessions?archived=100")
            assert len(inventory["sessions"]) == expected_sessions
            return dict(calls)

        seed(0, 3)
        small = measure(3)
        seed(3, 20)
        large = measure(23)

        assert small == large, f"lookups scaled with session count: {small} -> {large}"
        assert large["list_sessions"] == 1
        assert large["get_session"] == 0
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def _seed_listing_sessions(registry, *, archived: int, archived_pty: int = 0):
    """Live and needs-you sessions created first, so they are the stalest."""
    for session_id, awaiting in (("live-waiting", "approval"), ("live-idle", None)):
        registry.create_session(
            host_id="test-host",
            harness="claude-code",
            command="claude",
            session_id=session_id,
            status="running",
            mode="structured",
        )
        registry.update_session_activity(session_id, awaiting=awaiting)
    for index in range(archived_pty):
        registry.create_session(
            host_id="test-host",
            harness="claude-code",
            command="claude",
            session_id=f"pty-done-{index:03d}",
            status="completed",
        )
    for index in range(archived):
        registry.create_session(
            host_id="test-host",
            harness="claude-code",
            command="claude",
            session_id=f"done-{index:03d}",
            status="terminated",
            mode="structured",
        )


def test_harnessd_session_listing_bounds_history_but_keeps_live_sessions_first(
    tmp_path,
):
    # drover#224: GET /sessions returned all 114 sessions the mac-mini had
    # ever run. History is now one bounded page; what the user must act on
    # is never what gets cut, and it leads the list.
    server, state, base_url = _start_test_server(tmp_path)
    try:
        _seed_listing_sessions(state.registry, archived=25, archived_pty=10)

        _, page = _json_request(f"{base_url}/sessions")
        ids = [session["session_id"] for session in page["sessions"]]

        assert ids[:2] == ["live-waiting", "live-idle"]
        assert page["sessions"][0]["awaiting"] == "approval"
        archived = ids[2:]
        # Finished PTY rows are never rendered, so they must not eat the cap.
        assert len(archived) == harness_daemon.SESSION_LIST_DEFAULT_ARCHIVED
        assert archived == [f"done-{index:03d}" for index in range(24, 4, -1)]
        assert page["archived_limit"] == harness_daemon.SESSION_LIST_DEFAULT_ARCHIVED
        assert page["next_archived_cursor"]

        _, live_only = _json_request(f"{base_url}/sessions?archived=0")
        assert [s["session_id"] for s in live_only["sessions"]] == [
            "live-waiting",
            "live-idle",
        ]
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_session_listing_cursor_pages_through_history_once(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        _seed_listing_sessions(state.registry, archived=11)

        seen: list[str] = []
        url = f"{base_url}/sessions?archived=4"
        pages = 0
        while True:
            _, page = _json_request(url)
            pages += 1
            ids = [session["session_id"] for session in page["sessions"]]
            # Live sessions ride on every page; history advances.
            assert ids[:2] == ["live-waiting", "live-idle"]
            seen.extend(ids[2:])
            cursor = page["next_archived_cursor"]
            if cursor is None:
                break
            url = f"{base_url}/sessions?archived=4&archived_cursor={cursor}"

        assert pages == 3
        assert seen == [f"done-{index:03d}" for index in range(10, -1, -1)]
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_session_listing_rejects_a_forged_cursor(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _json_request(f"{base_url}/sessions?archived_cursor=not-a-cursor")
        assert excinfo.value.code == 400
        # A malformed count is clamped to the default rather than refused.
        status, page = _json_request(f"{base_url}/sessions?archived=lots")
        assert status == 200
        assert page["archived_limit"] == harness_daemon.SESSION_LIST_DEFAULT_ARCHIVED
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_session_listing_cap_matches_the_hub_fleet_render():
    from drover.server.metrics import MAX_ARCHIVED_SESSION_LIMIT, MetricsCollector

    assert harness_daemon.SESSION_LIST_MAX_ARCHIVED == MAX_ARCHIVED_SESSION_LIMIT
    assert (
        harness_daemon.SESSION_LIST_DEFAULT_ARCHIVED
        == MetricsCollector.__dataclass_fields__["archived_session_limit"].default
    )


def test_harnessd_reconciles_exited_sessions_out_of_live_inventory(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    # A terminal that exits immediately. Only a harness advertising `pty` may
    # start one, so this replaces the daemon's own shell command.
    state.presets = {
        **state.presets,
        "shell": replace(state.presets["shell"], command=("/bin/sh", "-lc", "true")),
    }
    try:
        _, created = _json_request(
            f"{base_url}/sessions",
            payload={"harness": "shell", "cwd": str(tmp_path)},
        )
        deadline = time.time() + 3
        inventory = {"sessions": [{"session_id": created["session_id"]}]}
        while time.time() < deadline and inventory["sessions"]:
            _, inventory = _json_request(f"{base_url}/sessions")
            time.sleep(0.05)

        assert inventory["sessions"] == []
        session = state.registry.get_session(created["session_id"])
        assert session is not None
        assert session.status == "completed"
        assert session.ended_at is not None
        events = [
            event.event_type for event in state.registry.list_events(session.session_id)
        ]
        assert "session.exited" in events
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_reconciles_orphaned_structured_sessions_on_startup(tmp_path):
    # Simulate a killed daemon process: a structured session row left
    # "running" in the registry with no live driver behind it anymore
    # (the in-memory StructuredSessionManager that owned it died with the
    # old process). create_harness_server must finalize it as errored
    # before serving a single request, AND the reconciled row must still
    # show up in GET /sessions (it has no manager entry, so it only
    # appears via the registry-merge path in _list_sessions).
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    registry = HarnessRegistry(duckdb_path)
    registry.register_host(host_id="test-host", display_name="Test Host", kind="linux")
    registry.create_session(
        host_id="test-host",
        harness="claude-code",
        command="claude",
        session_id="harness-orphan",
        status="running",
        mode="structured",
    )
    state = HarnessDaemonState(
        host_id="test-host",
        display_name="Test Host",
        kind="linux",
        registry=registry,
        pty=PtySessionManager(),
        presets=DEFAULT_PRESETS,
        local_url="http://127.0.0.1:0",
    )
    server = create_harness_server(listen_host="127.0.0.1", listen_port=0, state=state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        session = registry.get_session("harness-orphan")
        assert session is not None
        assert session.status == "errored"
        assert session.last_error == "daemon restarted; structured session lost"
        assert session.ended_at is not None

        host, port = server.server_address
        status, inventory = _json_request(f"http://{host}:{port}/sessions")
        assert status == 200
        by_id = {item["session_id"]: item for item in inventory["sessions"]}
        assert by_id["harness-orphan"]["status"] == "errored"
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_reconciles_orphaned_pty_sessions_on_startup(tmp_path):
    # Simulate a killed daemon process: PTY-mode rows left "running" (or
    # created/starting) in the registry with no live PTY behind them anymore
    # (the PtySessionManager that owned them died with the old process; the
    # fresh one is always empty at boot). create_harness_server must finalize
    # them as completed before serving a single request, while leaving other
    # hosts' rows alone.
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    registry = HarnessRegistry(duckdb_path)
    registry.register_host(host_id="test-host", display_name="Test Host", kind="linux")
    registry.register_host(host_id="other-host", display_name="Other", kind="linux")
    registry.create_session(
        host_id="test-host",
        harness="shell",
        command="/bin/sh",
        session_id="harness-pty-orphan",
        status="running",
        mode="pty",
    )
    registry.create_session(
        host_id="test-host",
        harness="claude-code",
        command="claude",
        session_id="harness-pty-orphan-starting",
        status="starting",
        mode="pty",
    )
    registry.create_session(
        host_id="test-host",
        harness="shell",
        command="/bin/sh",
        session_id="harness-pty-done",
        status="completed",
        mode="pty",
    )
    registry.create_session(
        host_id="other-host",
        harness="shell",
        command="/bin/sh",
        session_id="harness-pty-elsewhere",
        status="running",
        mode="pty",
    )
    state = HarnessDaemonState(
        host_id="test-host",
        display_name="Test Host",
        kind="linux",
        registry=registry,
        pty=PtySessionManager(),
        presets=DEFAULT_PRESETS,
        local_url="http://127.0.0.1:0",
    )
    server = create_harness_server(listen_host="127.0.0.1", listen_port=0, state=state)
    try:
        for session_id in ("harness-pty-orphan", "harness-pty-orphan-starting"):
            session = registry.get_session(session_id)
            assert session is not None
            assert session.status == "completed"
            assert session.last_error == "daemon restarted; PTY session lost"
            assert session.ended_at is not None

        done = registry.get_session("harness-pty-done")
        assert done is not None
        assert done.status == "completed"
        assert done.last_error is None

        elsewhere = registry.get_session("harness-pty-elsewhere")
        assert elsewhere is not None
        assert elsewhere.status == "running"
        assert elsewhere.ended_at is None
    finally:
        state.pty.close_all()
        server.server_close()


def _seed_restart_lost_structured_session(
    state,
    tmp_path,
    *,
    session_id="harness-recoverable",
    harness="codex",
    handoff_mode=None,
):
    cwd = tmp_path / session_id
    cwd.mkdir()
    state.registry.create_session(
        host_id=state.host_id,
        harness=harness,
        command=harness,
        session_id=session_id,
        status="running",
        mode="structured",
        cwd=str(cwd),
        native_session_id="provider-session-1",
        handoff_mode=handoff_mode,
    )
    state.registry.append_event(
        session_id=session_id,
        event_type="status",
        payload={"native_session_id": "provider-session-1"},
        seq=7,
    )
    state.registry.update_session_status(
        session_id,
        "errored",
        last_error="daemon restarted; structured session lost",
        ended_at=datetime.now(timezone.utc),
    )
    return session_id


def test_harnessd_recovers_restart_lost_structured_session(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path)
    try:
        status, payload = _json_request(
            f"{base_url}/sessions/{session_id}/recover",
            payload={"native_session_id": "provider-session-1"},
        )

        assert status == 200
        assert payload == {
            "native_session_id": "provider-session-1",
            "recovered": True,
            "session_id": session_id,
            "status": "running",
        }
        assert state.structured.has(session_id)
        recovered = state.registry.get_session(session_id)
        assert recovered is not None
        assert recovered.status == "running"
        assert recovered.ended_at is None
        assert recovered.last_error is None
        events = state.registry.list_events(session_id)
        assert [event.seq for event in events] == [7, 8, 9]
        assert [event.event_type for event in events][-1] == "session.recovered"
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("harness", "fork_native_session"),
    [("codex", True), ("claude-code", False)],
)
def test_harnessd_recovery_restores_the_exact_bound_work_mcp_environment(
    monkeypatch, tmp_path, harness, fork_native_session
):
    """A daemon restart may not resume a coordinator worker without its tools."""

    class RecoverableStructured(_FakeStructuredManager):
        def __init__(self):
            super().__init__(harness=harness)
            self.live = set()

        def is_alive(self, session_id):
            return session_id in self.live

        def start(self, session_id, *args, **kwargs):
            super().start(session_id, *args, **kwargs)
            self.live.add(session_id)

        def close(self, session_id):
            super().close(session_id)
            self.live.discard(session_id)

        def record_recovered(self, _session_id, _native_session_id):
            pass

    if harness == "claude-code":
        monkeypatch.setattr(
            harness_daemon.BUILTIN_ADAPTERS.resolve(harness),
            "default_command",
            lambda: list(FAKE_STRUCTURED_CLI),
        )
    server, state, base_url = _start_test_server(tmp_path)
    state.structured = RecoverableStructured()
    state.host_token = "test-paired-host-bearer"
    state.central_url = base_url
    run_key = "d" * 32
    session_id = _seed_restart_lost_structured_session(state, tmp_path, harness=harness)
    state.registry.update_session_status(
        session_id,
        "errored",
        last_error="daemon restarted; structured session lost",
        ended_at=datetime.now(timezone.utc),
    )
    # The persisted session is the durable counterpart to the signed hub
    # envelope. A mismatched envelope cannot substitute another work item.
    with state.registry._connect() as con:
        con.execute(
            """UPDATE harness_sessions SET client_session_id=?, source_session_id=?,
               handoff_mode=? WHERE session_id=?""",
            [run_key, f"work/work-{run_key}@0", "work_coordinator", session_id],
        )
    binding = {
        "run_id": "work-" + run_key,
        "owner_id": "drover:owner/goal-native",
        "authority_scope": "implementation",
        "objective": "complete the bound work",
        "goal_id": "native-canary-924-848",
        "item_number": 41,
        "dispatch_host_id": state.host_id,
        "dispatch_harness": harness,
        "binding_signature": "opaque-hub-signature",
    }
    try:
        with pytest.raises(urllib.error.HTTPError) as refused:
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={"native_session_id": "provider-session-1"},
            )
        assert refused.value.code == 409
        assert not state.structured.starts

        with pytest.raises(urllib.error.HTTPError) as mismatched:
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={
                    "native_session_id": "provider-session-1",
                    "work_coordinator_continuity": {
                        **binding,
                        "run_id": "work-" + "e" * 32,
                    },
                },
            )
        assert mismatched.value.code == 409
        assert not state.structured.starts

        state.central_url = None
        with pytest.raises(urllib.error.HTTPError) as route_missing:
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={
                    "native_session_id": "provider-session-1",
                    "work_coordinator_continuity": binding,
                },
            )
        assert route_missing.value.code == 409
        assert not state.structured.starts
        state.central_url = base_url

        status, payload = _json_request(
            f"{base_url}/sessions/{session_id}/recover",
            payload={
                "native_session_id": "provider-session-1",
                "work_coordinator_continuity": binding,
            },
        )
        assert status == 200
        assert payload["recovered"] is True
        environment = state.structured.starts[0][1]["environment"]
        assert environment == {
            "DROVER_MCP_TOKEN": "test-paired-host-bearer",
            "DROVER_WORK_CONTROL_URL": base_url,
            "DROVER_WORK_RUN_KEY": run_key,
            "DROVER_WORK_GOAL_ID": "native-canary-924-848",
            "DROVER_WORK_ITEM_NUMBER": "41",
        }
        assert (
            state.structured.starts[0][1]["fork_native_session"] is fork_native_session
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_recovery_is_idempotent_when_session_is_live(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path)
    try:
        first = _json_request(
            f"{base_url}/sessions/{session_id}/recover",
            payload={"native_session_id": "provider-session-1"},
        )[1]
        second = _json_request(
            f"{base_url}/sessions/{session_id}/recover",
            payload={"native_session_id": "provider-session-1"},
        )[1]

        assert first["recovered"] is True
        assert second["recovered"] is False
        assert state.structured.session_ids() == [session_id]
        assert (
            sum(
                event.event_type == "session.recovered"
                for event in state.registry.list_events(session_id)
            )
            == 1
        )
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_recovery_requires_and_scopes_native_owner_bearer(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(
        state,
        tmp_path,
        handoff_mode="drover_native_continuity_owner",
    )
    try:
        with pytest.raises(urllib.error.HTTPError) as missing:
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={"native_session_id": "provider-session-1"},
            )
        assert missing.value.code == 409
        assert not state.structured.has(session_id)

        status, payload = _json_request(
            f"{base_url}/sessions/{session_id}/recover",
            payload={
                "native_session_id": "provider-session-1",
                "continuity_owner_bearer": "test-recovered-owner-bearer",
            },
        )
        assert status == 200
        assert payload["recovered"] is True
        driver = state.structured._require_entry(session_id).driver
        assert (
            driver.env["DROVER_CONTINUITY_OWNER_BEARER"]
            == "test-recovered-owner-bearer"
        )
        assert driver.env["DROVER_MCP_TOKEN"] == "test-recovered-owner-bearer"
        assert driver._fork_native_session is False
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_recovery_rejects_owner_bearer_for_non_owner_session(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path)
    try:
        with pytest.raises(urllib.error.HTTPError) as refused:
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={
                    "native_session_id": "provider-session-1",
                    "continuity_owner_bearer": "test-owner-bearer",
                },
            )
        assert refused.value.code == 400
        assert not state.structured.has(session_id)
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_recovers_claude_with_native_resume_command(monkeypatch, tmp_path):
    monkeypatch.setattr(
        harness_daemon.BUILTIN_ADAPTERS.resolve("claude-code"),
        "default_command",
        lambda: list(FAKE_STRUCTURED_CLI),
    )
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(
        state, tmp_path, harness="claude-code"
    )
    try:
        status, payload = _json_request(
            f"{base_url}/sessions/{session_id}/recover",
            payload={"native_session_id": "provider-session-1"},
        )

        assert status == 200
        assert payload["recovered"] is True
        driver = state.structured._require_entry(session_id).driver
        assert driver.command[-2:] == ["--resume", "provider-session-1"]
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_recovers_agy_onto_its_conversation(monkeypatch, tmp_path):
    """drover#236: an Agy session lost to a restart resumes its conversation
    instead of telling the user to start over."""
    monkeypatch.setattr(
        harness_daemon.BUILTIN_ADAPTERS.resolve("agy"),
        "default_command",
        lambda: ["/opt/homebrew/bin/agy"],
    )
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path, harness="agy")
    try:
        status, payload = _json_request(
            f"{base_url}/sessions/{session_id}/recover",
            payload={"native_session_id": "provider-session-1"},
        )

        assert status == 200
        assert payload["recovered"] is True
        driver = state.structured._require_entry(session_id).driver
        argv = driver._argv_for("next")
        assert argv.count("--conversation") == 1
        assert argv[argv.index("--conversation") + 1] == "provider-session-1"
        assert argv[argv.index("--add-dir") + 1] == str(tmp_path / session_id)
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_refuses_turns_while_draining_for_an_update(monkeypatch, tmp_path):
    """drover#236: between the updater's final check and the restart, a turn
    is refused with a retryable 409 and leaves nothing behind."""
    monkeypatch.setattr(
        harness_daemon.BUILTIN_ADAPTERS.resolve("agy"),
        "default_command",
        lambda: ["/opt/homebrew/bin/agy"],
    )
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path, harness="agy")
    try:
        _json_request(
            f"{base_url}/sessions/{session_id}/recover",
            payload={"native_session_id": "provider-session-1"},
        )
        events_before = len(state.registry.list_events(session_id))
        state.structured.begin_drain(60)

        with pytest.raises(urllib.error.HTTPError) as raised:
            _json_request(
                f"{base_url}/sessions/{session_id}/turns",
                payload={"text": "too late"},
            )

        assert raised.value.code == 409
        error = json.loads(raised.value.read().decode("utf-8"))["error"]
        assert "restarting for an update" in error
        assert len(state.registry.list_events(session_id)) == events_before
    finally:
        state.structured.end_drain()
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_concurrent_recovery_creates_one_driver(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path)
    barrier = threading.Barrier(3)
    results: list[dict] = []

    def recover():
        barrier.wait()
        results.append(
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={"native_session_id": "provider-session-1"},
            )[1]
        )

    workers = [threading.Thread(target=recover) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join(timeout=5)

        assert sorted(item["recovered"] for item in results) == [False, True]
        assert state.structured.session_ids() == [session_id]
        assert (
            sum(
                event.event_type == "session.recovered"
                for event in state.registry.list_events(session_id)
            )
            == 1
        )
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_terminate_waits_for_recovery_and_wins(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path)
    original_start = state.structured.start
    driver_started = threading.Event()
    allow_recovery_to_finish = threading.Event()
    results: dict[str, tuple[int, dict]] = {}

    def blocking_start(*args, **kwargs):
        original_start(*args, **kwargs)
        driver_started.set()
        assert allow_recovery_to_finish.wait(timeout=5)

    state.structured.start = blocking_start

    recovery = threading.Thread(
        target=lambda: results.setdefault(
            "recovery",
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={"native_session_id": "provider-session-1"},
            ),
        )
    )
    terminate = threading.Thread(
        target=lambda: results.setdefault(
            "terminate",
            _json_request(f"{base_url}/sessions/{session_id}/terminate", payload={}),
        )
    )
    try:
        recovery.start()
        assert driver_started.wait(timeout=5)
        terminate.start()
        allow_recovery_to_finish.set()
        recovery.join(timeout=5)
        terminate.join(timeout=5)

        assert results["recovery"][0] == 200
        assert results["terminate"][0] == 200
        assert state.registry.get_session(session_id).status == "terminated"
        assert not state.structured.has(session_id)
    finally:
        allow_recovery_to_finish.set()
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("harness", "native_session_id", "cwd_exists"),
    [
        ("not-a-harness", "provider-session-1", True),
        ("codex", "", True),
        ("codex", "provider-session-1", False),
    ],
)
def test_harnessd_recovery_rejects_unsupported_or_incomplete_session(
    tmp_path, harness, native_session_id, cwd_exists
):
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path, harness=harness)
    if not cwd_exists:
        state.registry.get_session(session_id)
        (tmp_path / session_id).rmdir()
    try:
        with pytest.raises(urllib.error.HTTPError) as raised:
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={"native_session_id": native_session_id},
            )

        assert raised.value.code == 409
        error = json.loads(raised.value.read().decode("utf-8"))["error"]
        assert error == (
            "Session cannot be resumed after the harness restart. "
            "Continue it in a new session."
        )
        assert not state.structured.has(session_id)
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_recovery_rejects_terminated_session(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path)
    state.registry.update_session_status(
        session_id, "terminated", ended_at=datetime.now(timezone.utc)
    )
    try:
        with pytest.raises(urllib.error.HTTPError) as raised:
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={"native_session_id": "provider-session-1"},
            )

        assert raised.value.code == 409
        error = json.loads(raised.value.read().decode("utf-8"))["error"]
        assert "Continue it in a new session" in error
        assert not state.structured.has(session_id)
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_recovery_rejects_generic_errored_session(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path)
    state.registry.update_session_status(
        session_id,
        "errored",
        last_error="provider authentication failed",
        ended_at=datetime.now(timezone.utc),
    )
    try:
        with pytest.raises(urllib.error.HTTPError) as raised:
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={"native_session_id": "provider-session-1"},
            )

        assert raised.value.code == 409
        assert not state.structured.has(session_id)
        assert state.registry.get_session(session_id).last_error == (
            "provider authentication failed"
        )
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_can_terminate_restart_lost_structured_session(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(state, tmp_path)
    try:
        status, payload = _json_request(
            f"{base_url}/sessions/{session_id}/terminate", payload={}
        )

        assert status == 200
        assert payload["status"] == "terminated"
        assert state.registry.get_session(session_id).status == "terminated"
        assert not state.structured.has(session_id)
        with pytest.raises(urllib.error.HTTPError) as raised:
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={"native_session_id": "provider-session-1"},
            )
        assert raised.value.code == 409
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_terminates_live_session_and_updates_registry(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        _, created = _json_request(
            f"{base_url}/sessions",
            payload={"harness": "shell", "cwd": str(tmp_path)},
        )
        status, terminated = _json_request(
            f"{base_url}/sessions/{created['session_id']}/terminate",
            payload={},
        )

        assert status == 200
        assert terminated["terminated"] is True
        assert state.pty.get(created["session_id"]) is None
        session = state.registry.get_session(created["session_id"])
        assert session is not None
        assert session.status == "terminated"
        events = [
            event.event_type for event in state.registry.list_events(session.session_id)
        ]
        assert "session.terminated" in events

        _, inventory = _json_request(f"{base_url}/sessions")
        assert inventory["sessions"] == []
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_delete_terminates_live_session(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        _, created = _json_request(
            f"{base_url}/sessions",
            payload={"harness": "shell", "cwd": str(tmp_path)},
        )
        with _raw_request(
            f"{base_url}/sessions/{created['session_id']}", method="DELETE"
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))

        assert response.status == 200
        assert payload["status"] == "terminated"
        assert state.registry.get_session(created["session_id"]).status == "terminated"
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_sessions_cors_preflight_and_post_headers(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        with _raw_request(f"{base_url}/sessions", method="OPTIONS") as response:
            assert response.status == 204
            assert response.headers["Access-Control-Allow-Origin"] == "*"
            assert "POST" in response.headers["Access-Control-Allow-Methods"]
            assert "DELETE" in response.headers["Access-Control-Allow-Methods"]

        with _raw_request(
            f"{base_url}/sessions",
            method="POST",
            payload={"harness": "shell", "cwd": str(tmp_path)},
        ) as response:
            assert response.status == 201
            assert response.headers["Access-Control-Allow-Origin"] == "*"
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_creates_in_memory_session_when_registry_is_locked(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.registry = _FailingRegistry()
    try:
        status, payload = _json_request(
            f"{base_url}/sessions",
            payload={"harness": "shell", "cwd": str(tmp_path)},
        )

        assert status == 201
        assert payload["status"] == "running"
        assert payload["host_id"] == "test-host"
        assert payload["registry_synced"] is False
        assert state.pty.get(payload["session_id"]) is not None
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_rejects_disabled_harness(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        try:
            _json_request(f"{base_url}/sessions", payload={"harness": "codex"})
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            payload = json.loads(exc.read().decode("utf-8"))
            assert "not enabled" in payload["error"]
        else:
            raise AssertionError("codex launch should fail until preset is enabled")
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_enabled_preset_is_not_terminal_launchable_without_advertised_pty(tmp_path):
    """An enabled preset is not a terminal target by itself (drover#422).

    Codex's adapter advertises only `structured`, and an unregistered preset
    advertises nothing, so neither may start as a raw PTY even when its
    executable resolved on this host.
    """
    server, state, base_url = _start_test_server(tmp_path)
    shim = ("/bin/sh", "-lc", "printf CLI_OK; sleep 1")
    state.presets = {
        **state.presets,
        "codex": HarnessPreset("codex", shim, True, "Codex test shim"),
        "unregistered": HarnessPreset("unregistered", shim, True, "No adapter"),
    }
    try:
        for harness, error in (
            ("codex", "codex does not support pty launch"),
            ("unregistered", "unregistered does not support pty launch"),
        ):
            with pytest.raises(urllib.error.HTTPError) as refused:
                _json_request(
                    f"{base_url}/sessions",
                    payload={"harness": harness, "cwd": str(tmp_path)},
                )
            assert refused.value.code == 400
            assert json.loads(refused.value.read())["error"] == error
        assert state.pty.list_sessions() == []
        assert state.registry.list_sessions() == []
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_daemon_rejects_unauthenticated_when_token_set(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="host-secret")
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{base_url}/sessions", timeout=5)
        assert exc_info.value.code == 401
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_daemon_accepts_bearer(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="host-secret")
    try:
        request = urllib.request.Request(
            f"{base_url}/sessions",
            headers={"Authorization": "Bearer host-secret"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 200
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_daemon_healthz_open(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="host-secret")
    try:
        with urllib.request.urlopen(f"{base_url}/healthz", timeout=5) as response:
            assert response.status == 200
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_daemon_terminal_attach_rejects_unauthenticated(tmp_path):
    server, state, base_url = _start_test_server(tmp_path, api_token="host-secret")
    session_id = "harness-attach-auth"
    state.pty.start(session_id=session_id, command="/bin/sh", cwd=tmp_path)
    try:
        host_port = base_url.removeprefix("http://")
        host, port = host_port.split(":", 1)
        sock = socket.create_connection((host, int(port)), timeout=5)
        try:
            try:
                client_handshake(
                    sock, host=host_port, path=f"/sessions/{session_id}/terminal"
                )
            except RuntimeError as exc:
                assert "401" in str(exc)
            else:
                raise AssertionError("unauthenticated terminal attach should fail")
        finally:
            sock.close()
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def _close_structured_sessions(state) -> None:
    for session_id in list(state.structured.session_ids()):
        state.structured.close(session_id)


def test_structured_session_full_lifecycle(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "prompt": "list files",
                "command": FAKE_STRUCTURED_CLI,
                "cwd": str(tmp_path),
            },
        )
        assert status == 201
        assert body["mode"] == "structured"
        sid = body["session_id"]

        _wait_until(lambda: _fetch_session(base_url, sid)["awaiting"] == "approval")

        try:
            _json_request(f"{base_url}/sessions/{sid}/turns", payload={"text": "more"})
        except urllib.error.HTTPError as exc:
            assert exc.code == 409  # approval pending blocks new turns
        else:
            raise AssertionError("turn during pending approval should be rejected")

        status, _ = _json_request(
            f"{base_url}/sessions/{sid}/permission",
            payload={"request_id": "req-1", "decision": "allow"},
        )
        assert status == 200

        _wait_until(lambda: _fetch_session(base_url, sid)["awaiting"] == "input")

        listing = _fetch_session(base_url, sid)
        assert listing["mode"] == "structured"
        assert listing["last_activity"] is not None

        _, inventory = _json_request(f"{base_url}/sessions")
        assert sid in {item["session_id"] for item in inventory["sessions"]}
        structured_item = next(
            item for item in inventory["sessions"] if item["session_id"] == sid
        )
        assert structured_item["mode"] == "structured"

        session = state.registry.get_session(sid)
        assert session is not None
        assert session.mode == "structured"
        events = state.registry.list_events(sid)
        event_types = [event.event_type for event in events]
        assert events[0].event_type == "session.started"
        assert events[0].seq == 0
        assert all(event.seq is not None for event in events)
        assert [event.seq for event in events[1:]] == list(range(1, len(events)))
        assert "approval_prompt" in event_types
        assert "approval_response" in event_types
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_session_inventory_includes_run_preferences(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.model_catalog_service = _FakeModelCatalogService()
    try:
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "prompt": "list files",
                "command": FAKE_STRUCTURED_CLI,
                "cwd": str(tmp_path),
                "model": "claude-fable-5[1m]",
                "thinking_effort": "xhigh",
            },
        )
        assert status == 201
        sid = body["session_id"]

        _, session = _json_request(f"{base_url}/sessions/{sid}")
        assert session["model"] == "claude-fable-5[1m]"
        assert session["thinking_effort"] == "xhigh"

        _, inventory = _json_request(f"{base_url}/sessions")
        structured_item = next(
            item for item in inventory["sessions"] if item["session_id"] == sid
        )
        assert structured_item["model"] == "claude-fable-5[1m]"
        assert structured_item["thinking_effort"] == "xhigh"
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_claude_turn_cannot_change_persistent_session_preferences(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.model_catalog_service = _FakeModelCatalogService()
    try:
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "command": FAKE_STRUCTURED_CLI,
                "cwd": str(tmp_path),
                "model": "sonnet",
                "thinking_effort": "high",
            },
        )
        assert status == 201
        sid = body["session_id"]

        turn_status, _ = _json_request(
            f"{base_url}/sessions/{sid}/turns",
            payload={
                "text": "try another model",
                "model": "opus",
                "thinking_effort": "xhigh",
            },
        )
        assert turn_status == 202

        _, session = _json_request(f"{base_url}/sessions/{sid}")
        assert session["model"] == "sonnet"
        assert session["thinking_effort"] == "high"
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_turn_appends_user_input_and_seq_is_monotonic(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "prompt": "first turn",
                "command": FAKE_STRUCTURED_CLI,
                "cwd": str(tmp_path),
            },
        )
        assert status == 201
        sid = body["session_id"]

        _wait_until(lambda: _fetch_session(base_url, sid)["awaiting"] == "approval")
        _json_request(
            f"{base_url}/sessions/{sid}/permission",
            payload={"request_id": "req-1", "decision": "allow"},
        )
        _wait_until(lambda: _fetch_session(base_url, sid)["awaiting"] == "input")

        status, turn_body = _json_request(
            f"{base_url}/sessions/{sid}/turns", payload={"text": "second turn"}
        )
        assert status == 202
        assert turn_body["turn_id"]

        def _has_second_turn_user_input() -> bool:
            events = state.registry.list_events(sid)
            return any(
                event.event_type == "user_input"
                and event.payload.get("text") == "second turn"
                for event in events
            )

        _wait_until(_has_second_turn_user_input)

        events = state.registry.list_events(sid)
        user_input_events = [
            event for event in events if event.event_type == "user_input"
        ]
        # One user_input event for the initial "prompt" turn plus one for the
        # explicit /turns call made above.
        assert len(user_input_events) == 2
        assert user_input_events[-1].payload["text"] == "second turn"

        seqs = [event.seq for event in events if event.seq is not None]
        assert seqs == list(range(len(seqs)))
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


ONE_FAKE_PNG = b"\x89PNG\r\n\x1a\nfakebody"
ONE_FAKE_PNG_B64 = base64.b64encode(ONE_FAKE_PNG).decode()


def test_initial_prompt_with_image_saves_file_and_records_attachment(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.attachments_dir = tmp_path / "attachments"
    try:
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "prompt": "first turn",
                "command": FAKE_STRUCTURED_CLI,
                "cwd": str(tmp_path),
                "images": [
                    {"media_type": "image/png", "data_base64": ONE_FAKE_PNG_B64}
                ],
            },
        )
        assert status == 201
        sid = body["session_id"]
        saved = list((tmp_path / "attachments" / sid).glob("*.png"))
        assert len(saved) == 1
        assert saved[0].read_bytes() == ONE_FAKE_PNG

        def _has_initial_attachment() -> bool:
            return any(
                event.event_type == "user_input"
                and "first turn" in event.payload.get("text", "")
                and f"[Attached image: {saved[0]}]" in event.payload.get("text", "")
                and event.payload.get("payload", {}).get("attachments")
                == [{"path": str(saved[0]), "media_type": "image/png"}]
                for event in state.registry.list_events(sid)
            )

        _wait_until(_has_initial_attachment)
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_command_preferences_map_to_cli_flags():
    assert harness_daemon.apply_structured_preferences(
        ["claude", "-p"],
        harness="claude-code",
        model="sonnet",
        thinking_effort="xhigh",
    ) == ["claude", "-p", "--model", "sonnet", "--effort", "xhigh"]
    assert harness_daemon.apply_structured_preferences(
        ["codex"],
        harness="codex",
        model="gpt-5.6-sol",
        thinking_effort="high",
    ) == ["codex"]
    assert harness_daemon.apply_structured_preferences(
        ["agy"],
        harness="agy",
        model="gemini-3.6-flash-high",
        thinking_effort="high",
    ) == ["agy"]


def _structured_session_awaiting_input(tmp_path, base_url, state):
    """Create a FAKE_STRUCTURED_CLI session and walk it to awaiting=input."""
    status, body = _json_request(
        f"{base_url}/sessions",
        payload={
            "harness": "claude-code",
            "mode": "structured",
            "prompt": "first turn",
            "command": FAKE_STRUCTURED_CLI,
            "cwd": str(tmp_path),
        },
    )
    assert status == 201
    sid = body["session_id"]
    _wait_until(lambda: _fetch_session(base_url, sid)["awaiting"] == "approval")
    _json_request(
        f"{base_url}/sessions/{sid}/permission",
        payload={"request_id": "req-1", "decision": "allow"},
    )
    _wait_until(lambda: _fetch_session(base_url, sid)["awaiting"] == "input")
    return sid


def test_turn_with_image_saves_file_and_appends_path(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.attachments_dir = tmp_path / "attachments"
    try:
        sid = _structured_session_awaiting_input(tmp_path, base_url, state)
        status, body = _json_request(
            f"{base_url}/sessions/{sid}/turns",
            payload={
                "text": "look at this",
                "images": [
                    {"media_type": "image/png", "data_base64": ONE_FAKE_PNG_B64}
                ],
            },
        )
        assert status == 202
        saved = list((tmp_path / "attachments" / sid).glob("*.png"))
        assert len(saved) == 1
        assert saved[0].read_bytes() == ONE_FAKE_PNG

        def _has_augmented_user_input() -> bool:
            return any(
                event.event_type == "user_input"
                and "look at this" in event.payload.get("text", "")
                and f"[Attached image: {saved[0]}]" in event.payload.get("text", "")
                for event in state.registry.list_events(sid)
            )

        _wait_until(_has_augmented_user_input)
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_image_only_turn_is_accepted(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.attachments_dir = tmp_path / "attachments"
    try:
        sid = _structured_session_awaiting_input(tmp_path, base_url, state)
        status, _ = _json_request(
            f"{base_url}/sessions/{sid}/turns",
            payload={
                "images": [{"media_type": "image/png", "data_base64": ONE_FAKE_PNG_B64}]
            },
        )
        assert status == 202
        saved = list((tmp_path / "attachments" / sid).glob("*.png"))
        assert len(saved) == 1

        def _has_attachment_only_user_input() -> bool:
            return any(
                event.event_type == "user_input"
                and event.payload.get("text", "") == f"[Attached image: {saved[0]}]"
                for event in state.registry.list_events(sid)
            )

        _wait_until(_has_attachment_only_user_input)
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_turn_with_bad_base64_is_rejected(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.attachments_dir = tmp_path / "attachments"
    try:
        sid = _structured_session_awaiting_input(tmp_path, base_url, state)
        try:
            _json_request(
                f"{base_url}/sessions/{sid}/turns",
                payload={
                    "text": "x",
                    "images": [{"media_type": "image/png", "data_base64": "!!!"}],
                },
            )
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            payload = json.loads(exc.read().decode("utf-8"))
            assert "invalid base64" in payload["error"]
        else:
            raise AssertionError("bad base64 should be rejected")
        assert not (tmp_path / "attachments" / sid).exists()
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_turn_with_unsupported_media_type_is_rejected(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.attachments_dir = tmp_path / "attachments"
    try:
        sid = _structured_session_awaiting_input(tmp_path, base_url, state)
        try:
            _json_request(
                f"{base_url}/sessions/{sid}/turns",
                payload={
                    "text": "x",
                    "images": [
                        {"media_type": "application/pdf", "data_base64": "QUJD"}
                    ],
                },
            )
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            payload = json.loads(exc.read().decode("utf-8"))
            # Refused against the adapter's declared MIME types (drover#422),
            # before anything is written.
            assert "does not accept attachment type 'application/pdf'" in (
                payload["error"]
            )
        else:
            raise AssertionError("unsupported media type should be rejected")
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_empty_turn_still_rejected(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        sid = _structured_session_awaiting_input(tmp_path, base_url, state)
        try:
            _json_request(f"{base_url}/sessions/{sid}/turns", payload={"text": ""})
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            payload = json.loads(exc.read().decode("utf-8"))
            assert "text or images required" in payload["error"]
        else:
            raise AssertionError("empty turn should be rejected")
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_unknown_harness_rejected(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        try:
            _json_request(
                f"{base_url}/sessions",
                payload={"harness": "shell", "mode": "structured"},
            )
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            payload = json.loads(exc.read().decode("utf-8"))
            assert "shell" in payload["error"]
        else:
            raise AssertionError("unknown structured harness should be rejected")
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_launch_cannot_bypass_a_missing_adapter(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    state.adapters = HarnessAdapterRegistry()
    state.structured.adapters = state.adapters
    try:
        with pytest.raises(urllib.error.HTTPError) as refusal:
            _json_request(
                f"{base_url}/sessions",
                payload={
                    "harness": "codex",
                    "mode": "structured",
                    "command": [sys.executable, "-c", "pass"],
                    "cwd": str(tmp_path),
                },
            )
        assert refusal.value.code == 400
        assert "codex" in json.loads(refusal.value.read())["error"]
        assert state.structured.session_ids() == []
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_launch_rejects_unknown_worktree_policy(monkeypatch, tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    monkeypatch.setattr(
        state.adapters.resolve("codex"), "worktree_policy", lambda: "unknown"
    )
    try:
        with pytest.raises(urllib.error.HTTPError) as refusal:
            _json_request(
                f"{base_url}/sessions",
                payload={
                    "harness": "codex",
                    "mode": "structured",
                    "command": [sys.executable, "-c", "pass"],
                    "cwd": str(tmp_path),
                },
            )
        assert refusal.value.code == 400
        assert "worktree policy" in json.loads(refusal.value.read())["error"]
        assert state.registry.list_sessions() == []
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_permission_without_approval_channel_returns_409(tmp_path):
    # The adapter rejects approval when the driver has no wire channel. The
    # daemon must surface that as a
    # 409, and must not record a phantom approval_response event.
    server, state, base_url = _start_test_server(tmp_path)
    try:
        codex_cli = [
            sys.executable,
            "-c",
            "import sys\nfor line in sys.stdin:\n    pass\n",
        ]
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "command": codex_cli,
                "cwd": str(tmp_path),
            },
        )
        assert status == 201
        sid = body["session_id"]

        try:
            _json_request(
                f"{base_url}/sessions/{sid}/permission",
                payload={"request_id": "req-1", "decision": "allow"},
            )
        except urllib.error.HTTPError as exc:
            assert exc.code == 409
            payload = json.loads(exc.read().decode("utf-8"))
            assert "approval" in payload["error"]
        else:
            raise AssertionError("codex has no approval channel; expected 409")

        assert not any(
            event.event_type == "approval_response"
            for event in state.registry.list_events(sid)
        )
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_interrupt_unknown_session_is_404(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        try:
            _json_request(f"{base_url}/sessions/does-not-exist/interrupt", payload={})
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
        else:
            raise AssertionError("interrupting an unknown session should 404")
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_terminate_closes_driver_and_marks_terminated(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    pushed = []
    state.push_event = lambda session_id, event: pushed.append(event)
    try:
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "command": FAKE_STRUCTURED_CLI,
                "cwd": str(tmp_path),
            },
        )
        assert status == 201
        sid = body["session_id"]
        _wait_until(lambda: state.structured.has(sid))

        status, terminated = _json_request(
            f"{base_url}/sessions/{sid}/terminate", payload={}
        )
        assert status == 200
        assert terminated["terminated"] is True
        assert any(
            event.get("payload", {}).get("session_status") == "terminated"
            for event in pushed
        )
        assert not state.structured.has(sid)

        session = state.registry.get_session(sid)
        assert session is not None
        assert session.status == "terminated"

        try:
            _json_request(f"{base_url}/sessions/{sid}/turns", payload={"text": "x"})
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
        else:
            raise AssertionError("turns after terminate should 404")
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


# -- per-session worktrees for approval-less harnesses (codex/agy) --------


def _init_git_repo(root) -> None:
    root.mkdir()
    for args in (
        ("init", "-b", "main"),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test"),
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    (root / "file.txt").write_text("hello\n")
    subprocess.run(
        ["git", "-C", str(root), "add", "file.txt"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "commit", "-m", "initial"],
        check=True,
        capture_output=True,
    )


def test_structured_codex_session_runs_in_worktree(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    try:
        # CodexDriver spawns nothing until the first turn, so the command is
        # never executed here -- the session only needs to exist.
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "command": ["codex-never-invoked"],
                "cwd": str(repo),
            },
        )
        assert status == 201
        sid = body["session_id"]

        worktree_path = tmp_path / "worktrees" / sid
        assert (worktree_path / "file.txt").is_file()
        session = state.registry.get_session(sid)
        assert session is not None
        assert session.cwd == str(worktree_path)

        started = next(
            event
            for event in state.registry.list_events(sid)
            if event.event_type == "session.started"
        )
        assert started.payload["worktree"]["path"] == str(worktree_path)
        assert started.payload["worktree"]["branch"] == f"drover/{sid}"

        # Terminating an untouched session reclaims the worktree and branch.
        status, _ = _json_request(f"{base_url}/sessions/{sid}/terminate", payload={})
        assert status == 200
        assert not worktree_path.exists()
        branches = subprocess.run(
            ["git", "-C", str(repo), "branch", "--list", f"drover/{sid}"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert branches == ""
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_codex_session_non_git_cwd_runs_in_place(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()
    try:
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "codex",
                "mode": "structured",
                "command": ["codex-never-invoked"],
                "cwd": str(plain),
            },
        )
        assert status == 201
        sid = body["session_id"]
        session = state.registry.get_session(sid)
        assert session is not None
        assert session.cwd == str(plain)
        assert not (tmp_path / "worktrees" / sid).exists()
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_claude_session_stays_in_place(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    try:
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "command": FAKE_STRUCTURED_CLI,
                "cwd": str(repo),
            },
        )
        assert status == 201
        sid = body["session_id"]
        session = state.registry.get_session(sid)
        assert session is not None
        assert session.cwd == str(repo)
        assert not (tmp_path / "worktrees" / sid).exists()
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_session_rejects_ask_permission_mode(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        try:
            _json_request(
                f"{base_url}/sessions",
                payload={
                    "harness": "claude-code",
                    "mode": "structured",
                    "command": FAKE_STRUCTURED_CLI,
                    "cwd": str(tmp_path),
                    "permission_mode": "ask",
                },
            )
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            assert "not supported yet" in exc.read().decode()
        else:
            raise AssertionError("permission_mode=ask should be rejected")
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_session_stores_default_permission_mode(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "command": FAKE_STRUCTURED_CLI,
                "cwd": str(tmp_path),
            },
        )
        assert status == 201
        session = state.registry.get_session(body["session_id"])
        assert session.permission_mode == "auto"
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_session_stores_explicit_auto_permission_mode(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        status, body = _json_request(
            f"{base_url}/sessions",
            payload={
                "harness": "claude-code",
                "mode": "structured",
                "command": FAKE_STRUCTURED_CLI,
                "cwd": str(tmp_path),
                "permission_mode": "auto",
            },
        )
        assert status == 201
        session = state.registry.get_session(body["session_id"])
        assert session.permission_mode == "auto"
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_session_rejects_unknown_permission_mode(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        try:
            _json_request(
                f"{base_url}/sessions",
                payload={
                    "harness": "claude-code",
                    "mode": "structured",
                    "command": FAKE_STRUCTURED_CLI,
                    "cwd": str(tmp_path),
                    "permission_mode": "yolo",
                },
            )
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            assert "unknown permission_mode" in exc.read().decode()
        else:
            raise AssertionError("unknown permission_mode should be rejected")
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_harnessd_routes_typed_code_into_a_pty_login_flow(tmp_path):
    """The paste-your-code step needs a route, not just a running process.

    Without one, `claude auth login` sits on its prompt until the flow
    expires: the app can show the authorize URL but has nowhere to send what
    the browser hands back.
    """
    script = tmp_path / "login.py"
    script.write_text(
        "import sys\n"
        "print('visit https://example.test/authorize?code=true', flush=True)\n"
        "answer = sys.stdin.readline().strip()\n"
        "sys.exit(0 if answer == 'PASTED-CODE' else 3)\n"
    )
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager(
        {
            "claude-code": StaticAuthAdapter(
                "claude-code",
                status_value=HarnessAuthStatus("claude-code", "authenticated"),
                start_command=[sys.executable, str(script)],
                requires_pty=True,
            )
        },
        timeout_s=10,
        retention_s=60,
    )

    def call(path, payload):
        request = urllib.request.Request(
            f"{base_url}{path}",
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": "Bearer secret",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        started = call("/auth/claude-code/start", {})
        flow_id = started["flow_id"]
        deadline = time.time() + 5
        while time.time() < deadline:
            if state.auth.snapshot("claude-code", flow_id)["supports_input"]:
                break
            time.sleep(0.02)

        submitted = call(
            f"/auth/claude-code/flows/{flow_id}/input", {"text": "PASTED-CODE"}
        )
        assert submitted["flow_id"] == flow_id

        deadline = time.time() + 5
        state_name = None
        while time.time() < deadline:
            state_name = state.auth.snapshot("claude-code", flow_id)["state"]
            if state_name == "authenticated":
                break
            time.sleep(0.02)
    finally:
        state.auth.close_all()
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert state_name == "authenticated"


def test_harnessd_refuses_to_start_a_terminal_only_sign_in(tmp_path):
    """agy sign-in must be reported as terminal-only, not attempted.

    Launching it anyway is what produced the app's "bubbletea: error opening
    TTY" dead end, since the bare binary only opens a full-screen TUI.
    """
    server, state, base_url = _start_test_server(tmp_path, api_token="secret")
    state.auth = AuthFlowManager(
        {
            "agy": StaticAuthAdapter(
                "agy",
                status_value=HarnessAuthStatus("agy", "unknown"),
                start_command=["/nonexistent"],
                sign_in="terminal",
            )
        }
    )
    try:
        request = urllib.request.Request(
            f"{base_url}/auth/agy/start",
            data=b"{}",
            headers={
                "Authorization": "Bearer secret",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=5)
        payload = json.loads(refused.value.read())

        status_request = urllib.request.Request(
            f"{base_url}/auth/agy/status",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(status_request, timeout=5) as response:
            status_body = json.loads(response.read().decode("utf-8"))
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()

    assert refused.value.code == 409
    assert payload["sign_in"] == "terminal"
    assert status_body["sign_in"] == "terminal"


def test_every_offered_preset_can_actually_be_driven():
    """A preset the hub cannot drive is still offered as a session target.

    ``capabilities()`` advertises presets, and ``HarnessPreset.as_json`` carries
    no structured-capable flag -- so the app lists every preset in the New
    Session picker and the gap surfaces only at launch, as the raw internal
    string ``harness has no structured driver: <name>`` rendered as an error.
    That is what shipping the openclaw preset with no driver behind it did.

    ``shell`` is the deliberate exception: it is a terminal session driven
    through the PTY path, never the structured one.
    """
    drivable = set(harness_daemon.BUILTIN_ADAPTERS.ids()) | {"shell"}
    offered = set(DEFAULT_PRESETS)

    assert (
        offered <= drivable
    ), f"presets with no structured driver: {sorted(offered - drivable)}"


def test_observe_only_sources_are_never_drive_targets(tmp_path):
    """OpenClaw and Hermes are collected, never driven (drover#421).

    Their collect Sources and parsers keep ingesting fixtures, while the
    drive side has no adapter, preset, advertised row, launch path in either
    mode, or native-resume argument for them.
    """
    from pathlib import Path

    from drover.collect.sources import HermesSource, OpenClawSource
    from drover.parsers import parse_openclaw_sessions

    fixtures = Path(__file__).parent / "fixtures"
    events = parse_openclaw_sessions(str(fixtures / "openclaw_session_contract.jsonl"))
    assert {event.raw_data["harness"] for event in events} == {"openclaw"}
    assert OpenClawSource(root=tmp_path).id == "openclaw"
    assert HermesSource(tmp_path).id == "hermes"

    server, state, base_url = _start_test_server(tmp_path)
    try:
        for observed in ("openclaw", "hermes"):
            assert observed not in DEFAULT_PRESETS
            assert observed not in state.adapters.ids()
            assert observed not in {
                row["name"] for row in state.capabilities()["harnesses"]
            }
            for mode in ("structured", "pty"):
                with pytest.raises(urllib.error.HTTPError) as refused:
                    _json_request(
                        f"{base_url}/sessions",
                        payload={
                            "harness": observed,
                            "mode": mode,
                            "cwd": str(tmp_path),
                            "native_resume": {"session_id": "native-1"},
                        },
                    )
                assert refused.value.code == 400
        assert state.registry.list_sessions() == []
        assert state.pty.list_sessions() == []
        assert state.structured.session_ids() == []
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_a_repeated_handoff_create_returns_the_session_it_already_made(tmp_path):
    """A retry after a timeout must not leave two sessions.

    The hub gives a create 120s and then stops waiting; the daemon keeps
    working and may finish. Its reply lands on a closed socket, the hub never
    registers the session, and the app previously told the user to try again.
    If that retry created a second session, one handoff would have produced
    two agents in the same repository.

    Keyed on the source session rather than on a new idempotency token,
    because a handoff already carries one: `source_session_id` is on the row.
    """

    server, state, base_url = _start_test_server(tmp_path)
    try:
        payload = {
            "harness": "claude-code",
            "mode": "structured",
            "command": FAKE_STRUCTURED_CLI,
            "cwd": str(tmp_path),
            "source_session_id": "harness-source-1",
            "handoff_mode": "nexus_handoff",
        }

        first_status, first = _json_request(f"{base_url}/sessions", payload=payload)
        second_status, second = _json_request(f"{base_url}/sessions", payload=payload)

        assert first_status == 201
        assert (
            second["session_id"] == first["session_id"]
        ), "the retry must adopt the session the first attempt created"
        assert second.get("deduplicated") is True

        live = [
            s
            for s in state.registry.list_sessions()
            if s.source_session_id == "harness-source-1"
        ]
        assert len(live) == 1, f"one handoff, one session; got {len(live)}"
    finally:
        _close_structured_sessions(state)
        server.shutdown()
        server.server_close()


def test_a_handoff_from_a_different_source_still_creates_its_own_session(tmp_path):
    """The dedupe is keyed, not a global lock on creating sessions."""

    server, state, base_url = _start_test_server(tmp_path)
    try:
        base = {
            "harness": "claude-code",
            "mode": "structured",
            "command": FAKE_STRUCTURED_CLI,
            "cwd": str(tmp_path),
            "handoff_mode": "nexus_handoff",
        }
        _, first = _json_request(
            f"{base_url}/sessions", payload={**base, "source_session_id": "src-a"}
        )
        _, second = _json_request(
            f"{base_url}/sessions", payload={**base, "source_session_id": "src-b"}
        )

        assert first["session_id"] != second["session_id"]
    finally:
        _close_structured_sessions(state)
        server.shutdown()
        server.server_close()


def test_delegated_children_of_one_parent_are_separate_sessions(tmp_path):
    """`parent_session_id` records delegation without the handoff dedupe (#473).

    An orchestrator starting two workers must get two sessions, each linked
    to it, which `source_session_id` cannot express: a second launch with the
    same source adopts the first.
    """

    server, state, base_url = _start_test_server(tmp_path)
    try:
        base = {
            "harness": "claude-code",
            "mode": "structured",
            "command": FAKE_STRUCTURED_CLI,
            "cwd": str(tmp_path),
            "parent_session_id": "orchestrator-1",
        }
        _, first = _json_request(f"{base_url}/sessions", payload=base)
        _, second = _json_request(f"{base_url}/sessions", payload=base)

        assert first["session_id"] != second["session_id"]
        children = [
            s
            for s in state.registry.list_sessions()
            if s.parent_session_id == "orchestrator-1"
        ]
        assert len(children) == 2
    finally:
        _close_structured_sessions(state)
        server.shutdown()
        server.server_close()


def test_a_repeat_create_with_a_client_key_does_not_spawn_a_second_session(tmp_path):
    """The gate has to sit in front of the spawn, not behind it.

    A caller whose create timed out cannot tell whether it was served. Without
    a key it either retries -- putting a second live agent on one working tree
    -- or abandons one that is still running and still spending quota. The
    registry dedupes as well, but only once a process exists, so a retry would
    cost a process either way. See drover#268.
    """
    server, state, base_url = _start_test_server(tmp_path)
    try:
        body = {
            "harness": "shell",
            "command": ["/bin/sh", "-c", "sleep 30"],
            "cwd": str(tmp_path),
            "client_session_id": "loop-goal-a-iter-1",
        }
        first_status, first = _json_request(f"{base_url}/sessions", payload=body)
        second_status, second = _json_request(f"{base_url}/sessions", payload=body)

        assert first_status == 201
        assert second_status == 200
        assert second["session_id"] == first["session_id"]
        assert second["deduplicated"] is True
        assert len(state.registry.list_sessions()) == 1
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_create_retry_with_ios_client_key_returns_one_session(tmp_path):
    server, state, base_url = _start_test_server(tmp_path)
    try:
        payload = {
            "harness": "claude-code",
            "mode": "structured",
            "command": FAKE_STRUCTURED_CLI,
            "cwd": str(tmp_path),
            "client_session_id": "ios-launch-regression",
        }
        status, first = _json_request(f"{base_url}/sessions", payload=payload)
        assert status == 201
        status, retry = _json_request(f"{base_url}/sessions", payload=payload)
        assert status == 200
        assert retry["session_id"] == first["session_id"]
        assert retry["deduplicated"] is True
        assert len(state.registry.list_sessions()) == 1
        assert state.structured.has(first["session_id"])
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_creates_without_a_client_key_are_still_independent(tmp_path):
    """Only callers that opt in are fenced; everything else is untouched."""
    server, state, base_url = _start_test_server(tmp_path)
    try:
        body = {
            "harness": "shell",
            "command": ["/bin/sh", "-c", "sleep 30"],
            "cwd": str(tmp_path),
        }
        first_status, first = _json_request(f"{base_url}/sessions", payload=body)
        second_status, second = _json_request(f"{base_url}/sessions", payload=body)

        assert first_status == second_status == 201
        assert first["session_id"] != second["session_id"]
        assert len(state.registry.list_sessions()) == 2
    finally:
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def _raise_missing_staging_key() -> list[str]:
    # What `read_api_key`'s os.open actually raises for an absent key file.
    raise FileNotFoundError(2, "No such file or directory")


def _raise_unreadable_staging_key() -> list[str]:
    raise PermissionError(13, "Permission denied")


def _raise_wrong_mode_staging_key() -> list[str]:
    raise ValueError("staging API key must be a private regular file")


@pytest.mark.parametrize(
    "failure",
    [
        _raise_missing_staging_key,
        _raise_unreadable_staging_key,
        _raise_wrong_mode_staging_key,
    ],
)
def test_create_session_answers_400_when_the_staging_key_is_unusable(
    monkeypatch, tmp_path, failure
):
    """Fail closed with a reason, not a dropped connection.

    `claude_command` reads the staging API key before spawning. It reaches the
    file through os.open, so a missing key is FileNotFoundError and an
    unreadable one PermissionError -- only the wrong-mode case is ValueError.
    A key that is simply not in place yet is the likeliest of the three, and
    letting any of them escape the handler kills the connection mid-response:
    the hub reports a bare 502 and the operator gets a traceback in the
    daemon log instead of an answer.
    """
    monkeypatch.setattr(
        harness_daemon.BUILTIN_ADAPTERS.resolve("claude-code"),
        "default_command",
        failure,
    )
    server, state, base_url = _start_test_server(tmp_path)
    try:
        with pytest.raises(urllib.error.HTTPError) as refusal:
            _json_request(
                f"{base_url}/sessions",
                payload={
                    "harness": "claude-code",
                    "mode": "structured",
                    "cwd": str(tmp_path),
                },
            )
        assert refusal.value.code == 400
        assert "unavailable" in json.loads(refusal.value.read())["error"]
        assert state.structured.session_ids() == []
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "failure", [_raise_missing_staging_key, _raise_wrong_mode_staging_key]
)
def test_recover_answers_409_when_the_staging_key_is_unusable(
    monkeypatch, tmp_path, failure
):
    monkeypatch.setattr(
        harness_daemon.BUILTIN_ADAPTERS.resolve("claude-code"),
        "default_command",
        failure,
    )
    server, state, base_url = _start_test_server(tmp_path)
    session_id = _seed_restart_lost_structured_session(
        state, tmp_path, harness="claude-code"
    )
    try:
        with pytest.raises(urllib.error.HTTPError) as refusal:
            _json_request(
                f"{base_url}/sessions/{session_id}/recover",
                payload={"native_session_id": "provider-session-1"},
            )
        assert refusal.value.code == 409
    finally:
        _close_structured_sessions(state)
        state.pty.close_all()
        server.shutdown()
        server.server_close()


def test_structured_launch_refuses_when_worktree_isolation_fails(monkeypatch, tmp_path):
    """A full-auto session must not fall back to the user's own checkout.

    daemon.py guarded with `if session_worktree is not None`, so a raised or
    None result both left session_cwd as the caller's directory. On the
    reference hub that put two codex sessions with --sandbox
    danger-full-access on main in the shared checkout, silently.
    """
    from drover.server.harness.worktree import WorktreeIsolationUnavailable

    server, state, base_url = _start_test_server(tmp_path)
    state.model_catalog_service = _FakeModelCatalogService()
    state.structured = _FakeStructuredManager()
    state.attachments_dir = tmp_path / "attachments"

    def isolation_failed(*args, **kwargs):
        raise WorktreeIsolationUnavailable("git worktree add timed out")

    monkeypatch.setattr(harness_daemon, "create_session_worktree", isolation_failed)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _json_request(
                f"{base_url}/sessions",
                payload={
                    "harness": "codex",
                    "mode": "structured",
                    "cwd": str(tmp_path),
                    "prompt": "hello",
                },
            )
        assert exc_info.value.code == 503
        detail = exc_info.value.read().decode()
        assert "isolation" in detail.lower()
        # and no session may have been recorded against the unisolated cwd
        assert state.registry.list_sessions() == []
    finally:
        server.shutdown()


def test_work_run_key_lookup_is_read_only_and_includes_archived_session(tmp_path):
    server, state, base = _start_test_server(tmp_path, api_token="synthetic-token")
    try:
        row = state.registry.create_session(
            session_id="work-recovery-session",
            host_id="test-host",
            harness="codex",
            command="codex",
            mode="structured",
            status="completed",
            client_session_id="persisted-work-key",
            parent_session_id="work-parent",
        )
        request = urllib.request.Request(
            base + "/sessions?client_session_id=persisted-work-key",
            headers={"Authorization": "Bearer synthetic-token"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.loads(response.read())
        assert result["sessions"][0]["session_id"] == row.session_id
        assert result["sessions"][0]["client_session_id"] == "persisted-work-key"
        assert result["sessions"][0]["parent_session_id"] == "work-parent"
        assert result["sessions"][0]["harness"] == "codex"
        assert len(state.registry.list_sessions()) == 1
    finally:
        server.shutdown()
        server.server_close()
        state.pty.close_all()
