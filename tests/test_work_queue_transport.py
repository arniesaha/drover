"""HTTP credential boundaries and authenticated MCP delegation to control."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests
from test_work_queue_execution import ACTOR, launch, service, update

from drover.server.mcp.server import build_mcp_server
from drover.server.harness.registry import HarnessRegistry
from drover.server.harness.work_coordinator import sign_work_coordinator_continuity
from drover.schema import bootstrap
from drover.server.web.app import start_metrics_server
from drover.server.web.auth import AuthSettings
from drover.server.web.credentials import CredentialStore
from drover.server.work_queue.client import control_call
from drover.server.work_queue.runtime import HarnessBridge


@pytest.fixture
def transport(service, tmp_path):
    credentials = CredentialStore(tmp_path / "credentials.json")
    device, device_token = credentials.issue(scope="device", label="synthetic device")
    host, host_token = credentials.issue(
        scope="host", label="synthetic host", host_id="host"
    )
    _, restricted = credentials.issue(scope="preflight", label="synthetic restricted")
    cfg = service.config.model_copy(
        update={"principal_roles": {"credential:" + device.id: "nix"}}
    )
    service.config = cfg
    auth = AuthSettings(
        enabled=True, api_token="synthetic-legacy", credentials=credentials
    )
    server = start_metrics_server(
        host="127.0.0.1",
        port=0,
        collector=SimpleNamespace(work_control=service),
        auth=auth,
    )
    url = f"http://127.0.0.1:{server.server_port}"
    yield service, auth, url, device_token, host_token, restricted
    server.shutdown()
    server.server_close()


def test_restart_recovery_reads_only_the_persisted_signed_worker_binding(tmp_path):
    """A restart cannot rebuild coordinator authority from present config."""
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=duckdb_path)
    registry = HarnessRegistry(duckdb_path)
    registry.register_host(
        host_id="studio",
        display_name="Studio",
        kind="macos",
        local_url="http://127.0.0.1:7081",
    )
    run_key = "a" * 32
    registry.create_session(
        session_id="harness-bound-recovery",
        host_id="studio",
        harness="codex",
        command="codex",
        mode="structured",
        status="errored",
        client_session_id=run_key,
        source_session_id=f"work/work-{run_key}@0",
        handoff_mode="work_coordinator",
    )
    unsigned = {
        "run_id": "work-" + run_key,
        "owner_id": "drover:owner/github-event-1068-native-acceptance",
        "authority_scope": "implementation",
        "objective": "bound task",
        "goal_id": "github-event-1068-native-acceptance",
        "item_number": 1068,
        "dispatch_host_id": "studio",
        "dispatch_harness": "codex",
    }
    binding = {
        **unsigned,
        "binding_signature": sign_work_coordinator_continuity(unsigned, "hub-secret"),
    }
    store = SimpleNamespace(
        links=lambda **kwargs: [
            {
                "work_coordinator_binding_json": json.dumps(binding),
                "run_key": kwargs["run_key"],
                "goal_id": "github-event-1068-native-acceptance",
                "item_number": 1068,
            }
        ]
    )
    collector = SimpleNamespace(
        duckdb_path=duckdb_path,
        work_coordinator_continuity_secret="hub-secret",
        work_control=SimpleNamespace(store=store),
    )
    bridge = HarnessBridge(collector, SimpleNamespace(goals=[]))

    assert bridge.recovery_payload_for_session("harness-bound-recovery") == {
        "work_coordinator_continuity": binding
    }

    binding["binding_signature"] = "forged"
    assert bridge.recovery_payload_for_session("harness-bound-recovery") is None


def test_http_reads_auth_launch_and_identity_spoofing(transport):
    service, auth, url, device, host, restricted = transport
    args = {"goal_id": "goal", "number": 1}
    for token, expected in [(None, 401), (restricted, 401), (device, 200), (host, 200)]:
        response = requests.get(
            url + "/work/get",
            params=args,
            headers={"Authorization": "Bearer " + token} if token else {},
            timeout=5,
        )
        assert response.status_code == expected
    assert response.headers["Cache-Control"] == "no-store"
    launch_args = {**args, "request_key": "http:first", "estimated_cost": 5}
    assert (
        requests.post(
            url + "/work/launch",
            json=launch_args,
            headers={"Authorization": "Bearer " + host},
            timeout=5,
        ).status_code
        == 403
    )
    spoof = requests.post(
        url + "/work/launch",
        json={**launch_args, "actor_principal": "nix"},
        headers={"Authorization": "Bearer " + device},
        timeout=5,
    )
    assert spoof.status_code == 400
    row = control_call(
        url, {"Authorization": "Bearer " + device}, "launch", launch_args
    )
    assert row["actor_principal"].startswith("credential:")
    assert row["actor_principal"] != "nix"
    assert len(service.harness.calls) == 1
    control_call(url, {"Authorization": "Bearer " + device}, "launch", launch_args)
    assert len(service.harness.calls) == 1
    question = control_call(
        url,
        {"Authorization": "Bearer " + host},
        "question",
        {
            **args,
            "request_key": "http:question",
            "category": "revision",
            "options": ["reject"],
        },
    )
    decision = {**args, "decision_id": question["decision_id"], "action": "reject"}
    assert (
        requests.post(
            url + "/work/decide",
            json=decision,
            headers={"Authorization": "Bearer " + host},
            timeout=5,
        ).status_code
        == 403
    )
    assert control_call(url, {"Authorization": "Bearer " + device}, "decide", decision)[
        "resolved"
    ]


def test_bound_live_reads_and_shadow_write_guard(transport):
    service, _, url, device, _, _ = transport
    service.providers["goal"].data["body"] = "x" * 10000
    result = control_call(
        url,
        {"Authorization": "Bearer " + device},
        "get",
        {"goal_id": "goal", "number": 1},
    )
    assert len(result["item"]["body"].encode()) <= 4096
    assert result["truncated"]
    service.config = service.config.model_copy(update={"shadow_mode": True})
    response = requests.post(
        url + "/work/launch",
        json={
            "goal_id": "goal",
            "number": 1,
            "request_key": "shadow",
            "estimated_cost": 5,
        },
        headers={"Authorization": "Bearer " + device},
        timeout=5,
    )
    assert response.status_code == 403
    assert not service.store.links()


def test_http_delegation_is_paired_exact_and_replay_safe(transport):
    service, _, url, device, host, _ = transport
    principal = next(iter(service.config.principal_roles))
    headers = {"Authorization": "Bearer " + device}
    grant_args = {
        "goal_id": "goal",
        "number": 1,
        "request_key": "http:delegation:grant",
        "delegatee_principal": principal,
        "action": "launch",
        "stage": "work",
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
    }
    disabled = requests.post(
        url + "/work/delegate", json=grant_args, headers=headers, timeout=5
    )
    assert disabled.status_code == 403
    service.config = service.config.model_copy(
        update={
            "principal_roles": {principal: "worker"},
            "audited_delegation": service.config.audited_delegation.model_copy(
                update={"enabled": True}
            ),
        }
    )
    ordinary = requests.post(
        url + "/work/launch",
        json={
            "goal_id": "goal",
            "number": 1,
            "request_key": "http:delegation:ordinary",
            "estimated_cost": 5,
        },
        headers=headers,
        timeout=5,
    )
    assert ordinary.status_code == 403
    for token in (host, "synthetic-legacy"):
        denied = requests.post(
            url + "/work/delegate",
            json=grant_args,
            headers={"Authorization": "Bearer " + token},
            timeout=5,
        )
        assert denied.status_code == 403
    grant = requests.post(
        url + "/work/delegate", json=grant_args, headers=headers, timeout=5
    )
    assert grant.status_code == 200
    delegation_id = grant.json()["delegation_id"]
    launch_args = {
        "goal_id": "goal",
        "number": 1,
        "request_key": "http:delegation:launch",
        "estimated_cost": 5,
        "delegation_id": delegation_id,
    }
    legacy = requests.post(
        url + "/work/launch",
        json=launch_args,
        headers={"Authorization": "Bearer synthetic-legacy"},
        timeout=5,
    )
    assert legacy.status_code == 403
    delegated = requests.post(
        url + "/work/launch", json=launch_args, headers=headers, timeout=5
    )
    assert delegated.status_code == 200
    assert (
        requests.post(
            url + "/work/launch", json=launch_args, headers=headers, timeout=5
        ).json()
        == delegated.json()
    )
    replay = requests.post(
        url + "/work/launch",
        json={**launch_args, "request_key": "http:delegation:replay"},
        headers=headers,
        timeout=5,
    )
    assert replay.status_code == 403


def test_mcp_nine_tools_are_thin_control_proxies(
    transport, monkeypatch, authenticated_mcp
):
    service, auth, url, device, _, _ = transport
    # Use the verified HTTP request identity supplied by the existing MCP auth fixture.
    from drover.server.mcp import auth as mcp_auth

    monkeypatch.setattr(
        mcp_auth,
        "current_headers",
        lambda server=None: {"Authorization": "Bearer " + device},
    )
    from drover.server.mcp import server as mcp_server

    monkeypatch.setattr(mcp_server, "current_headers", mcp_auth.current_headers)
    server = build_mcp_server(
        duckdb_path=service.store.path, auth=auth, work_control_url=url
    )
    tools = asyncio.run(server.list_tools())
    assert {
        "drover_work_" + name
        for name in (
            "list",
            "get",
            "launch",
            "recover",
            "link",
            "bind_existing",
            "update",
            "question",
            "decide",
            "delegate",
            "revoke_delegation",
        )
    } <= {t.name for t in tools}

    def call(name, args):
        content = asyncio.run(server.call_tool("drover_work_" + name, args))
        return json.loads(content[0].text)

    assert call("list", {"goal_id": "goal"})["items"][0]["number"] == 1
    row = call(
        "launch",
        {
            "goal_id": "goal",
            "number": 1,
            "request_key": "mcp:first",
            "estimated_cost": 5,
        },
    )
    linked = call(
        "link",
        {
            "goal_id": "goal",
            "number": 1,
            "run_key": row["run_key"],
            "session_id": row["session_id"],
            "pr_number": 2,
        },
    )
    assert linked["pr_ref"] == "https://github.com/example/project/pull/2"
    assert call("get", {"goal_id": "goal", "number": 1})["links"][0]["id"] == row["id"]
    assert (
        call(
            "update",
            {
                "goal_id": "goal",
                "number": 1,
                "run_key": row["run_key"],
                "action": "progress",
                "evidence_key": "progress:1",
            },
        )["outcome"]
        == "progress"
    )
    question = call(
        "question",
        {
            "goal_id": "goal",
            "number": 1,
            "request_key": "mcp:question",
            "category": "revision",
            "options": ["reject"],
        },
    )
    assert call(
        "decide",
        {
            "goal_id": "goal",
            "number": 1,
            "decision_id": question["decision_id"],
            "action": "reject",
        },
    )["resolved"]


def test_host_can_report_only_its_linked_execution(transport):
    service, _, url, _, host, _ = transport
    row = launch(service)
    args = {
        "goal_id": "goal",
        "number": 1,
        "run_key": row["run_key"],
        "action": "progress",
        "evidence_key": "progress:host",
    }
    assert (
        control_call(url, {"Authorization": "Bearer " + host}, "update", args)[
            "outcome"
        ]
        == "progress"
    )
    service.harness.sessions[row["run_key"]].host_id = "other-host"
    args["evidence_key"] = "progress:other"
    assert (
        requests.post(
            url + "/work/update",
            json=args,
            headers={"Authorization": "Bearer " + host},
            timeout=5,
        ).status_code
        == 403
    )


def test_proxy_refuses_remote_and_missing_bearer():
    with pytest.raises(ValueError):
        control_call("https://example.test", {}, "get", {})
    with pytest.raises(PermissionError):
        control_call("http://127.0.0.1:1", {}, "get", {})


def test_restart_bridge_resolves_lost_daemon_response_without_post(service):
    from drover.server.work_queue.runtime import HarnessBridge

    service.harness.timeout = True
    with pytest.raises(TimeoutError):
        launch(service)
    intent = service.store.links()[0]
    remote = {
        "session_id": "remote-session",
        "client_session_id": intent["run_key"],
        "harness": "codex",
        "parent_session_id": None,
    }
    calls = []
    sessions = {}
    registry = SimpleNamespace(
        session_by_client_id=lambda key: sessions.get(key),
        list_hosts=lambda: [
            SimpleNamespace(
                host_id="host", liveness=lambda: SimpleNamespace(usable=True)
            )
        ],
    )

    def request(host, path, *, method, timeout_s):
        calls.append((method, path))
        return 200, json.dumps({"sessions": [remote]})

    def sync(host_id, payload, body):
        assert host_id == "host"
        sessions[payload["client_session_id"]] = SimpleNamespace(**json.loads(body))

    bridge = object.__new__(HarnessBridge)
    bridge.registry = registry
    bridge.collector = SimpleNamespace(
        _harness_request=request, _sync_created_harness_session=sync
    )
    assert bridge.resolve(intent["run_key"]).session_id == "remote-session"
    assert bridge.resolve(intent["run_key"]).session_id == "remote-session"
    assert calls == [("GET", "/sessions?client_session_id=" + intent["run_key"])]


def test_bridge_refreshes_known_running_session_from_live_terminal_daemon():
    """A stale hub projection must not suppress a terminal relaunch."""
    from drover.server.work_queue.runtime import HarnessBridge

    key = "known-running-key"
    sessions = {
        key: SimpleNamespace(
            session_id="hub-session",
            client_session_id=key,
            status="running",
            host_id="host",
        )
    }
    remote = {
        "session_id": "hub-session",
        "client_session_id": key,
        "harness": "codex",
        "status": "terminated",
    }
    calls = []
    registry = SimpleNamespace(
        session_by_client_id=lambda value: sessions.get(value),
        list_hosts=lambda: [
            SimpleNamespace(
                host_id="host", liveness=lambda: SimpleNamespace(usable=True)
            )
        ],
    )

    def request(host, path, *, method, timeout_s):
        calls.append((host.host_id, method, path))
        return 200, json.dumps({"sessions": [remote]})

    def sync(host_id, payload, body):
        assert host_id == "host"
        row = json.loads(body)
        sessions[payload["client_session_id"]] = SimpleNamespace(**row)

    bridge = object.__new__(HarnessBridge)
    bridge.registry = registry
    bridge.collector = SimpleNamespace(
        _harness_request=request, _sync_created_harness_session=sync
    )
    bridge._recovery_payload = lambda _key, _row: {"client_session_id": _key}

    session = bridge.resolve(key)

    assert session.status == "terminated"
    assert calls == [("host", "GET", "/sessions?client_session_id=" + key)]
