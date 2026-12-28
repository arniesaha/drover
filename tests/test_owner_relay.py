"""Local database, simulated SSH and loopback HTTP. No keys or listeners."""

import io
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.message import Message
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from drover.schema import bootstrap_control_plane_store
from drover.server.harness import owner_relay as relay
from drover.server.harness.continuity import FactoryObserverContinuity
from drover.server.harness.registry import HarnessRegistry
from drover.server.web.app import _MetricsHandler

OWNER = "agent:main:telegram:default:direct:123"
RUN = "run_pilot"


@pytest.fixture
def pilot(tmp_path, monkeypatch, request):
    if getattr(request, "param", None) == "postgres":
        path = request.getfixturevalue("pg_control_path")
    else:
        path = tmp_path / "fixture.duckdb"
        bootstrap_control_plane_store(path)
    registry = HarnessRegistry(path)
    registry.create_session(
        session_id="worker",
        host_id="studio",
        harness="codex",
        command="codex",
        status="running",
        handoff_mode="factory_observer",
        source_session_id=f"factory/{RUN}@4",
    )
    store = FactoryObserverContinuity(path)
    store.initialize(
        session_id="worker",
        objective="Fixture",
        checkpoint="Pending",
        authorized_owner_id=OWNER,
    )
    config = dict(
        owner=OWNER,
        run=RUN,
        session="worker",
        host="studio",
        store=str(registry.control_plane_path),
    )
    files = {"enabled": b"1", "redeem.key": bytes(32), "hook.token": b"TEST-ONLY"}

    def read(name):
        return json.dumps(config).encode() if name == "binding.json" else files[name]

    monkeypatch.setattr(relay, "_read", read)
    monkeypatch.setenv("DROVER_OWNER_WAKE", "1")
    for name in ("SSH_TTY", "SSH_ORIGINAL_COMMAND"):
        monkeypatch.delenv(name, raising=False)
    ssh, hook = Mock(), Mock(return_value="queued")
    monkeypatch.setattr(
        relay, "subprocess", SimpleNamespace(run=ssh, DEVNULL=subprocess.DEVNULL)
    )
    monkeypatch.setattr(relay, "notify_owner", hook)
    monkeypatch.setattr(
        relay,
        "threading",
        SimpleNamespace(
            Thread=lambda target, args, daemon: SimpleNamespace(
                start=lambda: target(*args)
            )
        ),
    )
    http = MagicMock()
    monkeypatch.setattr(relay, "HTTPConnection", http)
    record = dict(
        event_id="source-1",
        session_id="worker",
        event_type="status",
        payload={"turn_complete": True},
        seq=1,
        created_at=datetime.now(timezone.utc),
    )
    return SimpleNamespace(
        path=path,
        registry=registry,
        store=store,
        config=config,
        files=files,
        ssh=ssh,
        hook=hook,
        http=http,
        record=record,
    )


def request(p, body, proof, peer="127.0.0.1"):
    headers = Message()
    headers["Content-Length"] = str(len(body))
    headers["X-Drover-Wake"] = proof
    handler = SimpleNamespace(
        auth=SimpleNamespace(enabled=True),
        path=relay.ROUTE,
        client_address=(peer, 1),
        headers=headers,
        connection=Mock(),
        collector=SimpleNamespace(duckdb_path=p.path),
        rfile=io.BytesIO(body),
        _send=Mock(),
    )
    _MetricsHandler._do_POST(handler)
    status, _, text = handler._send.call_args.args
    return status, text.encode()


@pytest.mark.parametrize(
    "method", ["append_event", "append_events_if_new", "ingest_structured_events"]
)
def test_committed_round_trip_and_replay(pilot, method):
    p = pilot
    observed = []

    def post(method, path, body, headers):
        proof = headers["X-Drover-Wake"]
        observed.append((method, path))
        observed.append(request(p, body, proof, "192.0.2.2"))
        observed.append(request(p, body, "invalid"))
        status, token = request(p, body, proof)
        observed.append(request(p, body, proof))
        response = p.http.return_value.getresponse.return_value.__enter__.return_value
        response.status = status
        response.read.return_value = token

    p.http.return_value.request.side_effect = post

    def ssh(argv, *, input, **kwargs):
        observed.append(relay.forced_command(io.BytesIO(input)))
        observed.append(relay.forced_command(io.BytesIO(input)))

    p.ssh.side_effect = ssh
    for _ in range(2):
        if method == "append_event":
            p.registry.append_event(**p.record)
        else:
            getattr(p.registry, method)([p.record])
    p.ssh.assert_called_once()
    assert p.http.call_args_list == [call("127.0.0.1", 17880, timeout=3)] * 2
    args = p.ssh.call_args
    assert args.args == (relay.SSH,)
    assert args.kwargs["env"] == {} and args.kwargs["timeout"] == 12
    event = args.kwargs["input"].decode()
    assert observed == [
        ("POST", relay.ROUTE),
        (404, b""),
        (404, b""),
        (404, b""),
        0,
        ("POST", relay.ROUTE),
        (404, b""),
        (404, b""),
        (404, b""),
        1,
    ]
    p.hook.assert_called_once_with(event, hook_token="TEST-ONLY")
    assert p.store.status(RUN)["inbox_counts"] == {"pending": 1}
    assert not relay._active


@pytest.mark.parametrize(
    "case", ["off", "owner", "host", "run", "session", "stale", "future", "no-key"]
)
def test_denied_before_ssh(pilot, case, monkeypatch):
    p = pilot
    if case == "off":
        monkeypatch.delenv("DROVER_OWNER_WAKE")
    elif case == "no-key":
        del p.files["redeem.key"]
    elif case in ("stale", "future"):
        p.record["created_at"] += timedelta(seconds=120 if case == "future" else -120)
    else:
        p.config[case] += "9"
    p.registry.append_event(**p.record)
    p.ssh.assert_not_called()
    assert p.store.status(RUN)["inbox_counts"] == {"pending": 1}


def test_rollback_cannot_send(pilot, monkeypatch):
    p = pilot
    connect = p.registry._connect

    @contextmanager
    def fail():
        with connect() as con:
            proxy = Mock(wraps=con)

            def execute(sql, *args):
                if sql == "COMMIT":
                    raise RuntimeError("rollback")
                return con.execute(sql, *args)

            proxy.execute.side_effect = execute
            yield proxy

    with monkeypatch.context() as patch:
        patch.setattr(p.registry, "_connect", fail)
        with pytest.raises(RuntimeError, match="rollback"):
            p.registry.append_event(**p.record)
    assert p.store.status(RUN)["inbox_counts"] == {}
    p.ssh.assert_not_called()


@pytest.mark.parametrize("pilot", ["postgres", "duckdb"], indirect=True)
def test_concurrent_redeem_single_winner_and_supersession(pilot):
    p = pilot
    results = []

    def ssh(*args, input, **kwargs):
        body = input + b"b" * 64
        proof = relay._mac(b"request", body)
        with ThreadPoolExecutor(2) as pool:
            results.extend(
                pool.map(lambda _: relay.redeem(p.path, body, proof), range(2))
            )

    p.ssh.side_effect = ssh
    second = dict(p.record, seq=2, event_id="second")
    p.registry.ingest_structured_events([p.record, second])
    p.ssh.assert_called_once()
    assert len(results) == 2 and sum(map(bool, results)) == 1


def test_ssh_timeout_restart_and_missing_event(pilot):
    p = pilot
    p.ssh.side_effect = subprocess.TimeoutExpired("ssh", 12)
    p.registry.append_event(**p.record)
    event = p.ssh.call_args.kwargs["input"]
    for key in (event, b"b" * 64):
        body = key + b"c" * 64
        assert relay.redeem(p.path, body, relay._mac(b"request", body)) is None
    p.registry.ingest_structured_events([p.record])
    p.ssh.assert_called_once()
    assert p.store.status(RUN)["inbox_counts"] == {"pending": 1}


@pytest.mark.parametrize(
    "bad", [b"", b"a" * 63, b"A" * 64, b"f" * 64 + b"\n", b"a" * 63 + b";"]
)
def test_invalid_stdin(pilot, bad):
    assert relay.forced_command(io.BytesIO(bad)) == 1
    pilot.http.assert_not_called()
    pilot.hook.assert_not_called()


def test_forced_command_denials(pilot, monkeypatch):
    p = pilot
    for name in ("SSH_ORIGINAL_COMMAND", "SSH_TTY"):
        with monkeypatch.context() as patch:
            patch.setenv(name, "unexpected")
            assert relay.forced_command(io.BytesIO(b"a" * 64)) == 1
    p.http.assert_not_called()
    response = p.http.return_value.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = b"invalid"
    assert relay.forced_command(io.BytesIO(b"a" * 64)) == 1
    p.http.reset_mock()
    p.http.return_value.request.side_effect = TimeoutError()
    assert relay.forced_command(io.BytesIO(b"a" * 64)) == 1
    p.http.assert_called_once_with("127.0.0.1", 17880, timeout=3)
    p.hook.assert_not_called()


@pytest.mark.parametrize("cause", ["binding", "restart", "consumed"])
def test_recheck_after_ssh_starts(pilot, cause):
    p = pilot
    decisions = []

    def ssh(*args, input, **kwargs):
        if cause == "binding":
            p.config["owner"] += "9"
        elif cause == "restart":
            relay._active.clear()
        else:
            lease = p.store.lease(RUN, owner_id=OWNER)
            p.store.consume(RUN, owner_id=OWNER, owner_epoch=lease["owner_epoch"])
        body = input + b"a" * 64
        decisions.append(relay.redeem(p.path, body, relay._mac(b"request", body)))

    p.ssh.side_effect = ssh
    p.registry.append_event(**p.record)
    assert decisions == [None]


def test_hook_failure_burns_grant(pilot, monkeypatch):
    p = pilot
    outcomes = []

    def permit(event):
        body = event + b"a" * 64
        return bool(relay.redeem(p.path, body, relay._mac(b"request", body)))

    monkeypatch.setattr(relay, "_permit", permit)

    def ssh(*args, input, **kwargs):
        outcomes.extend(relay.forced_command(io.BytesIO(input)) for _ in range(2))

    p.hook.return_value = "unknown"
    p.ssh.side_effect = ssh
    p.registry.append_event(**p.record)
    assert outcomes == [1, 1]
    p.hook.assert_called_once()
    assert p.store.status(RUN)["inbox_counts"] == {"pending": 1}


@pytest.mark.skipif(
    not relay.Path("/usr/bin/ssh").exists(), reason="OpenSSH unavailable"
)
def test_effective_client_policy_offline():
    # -G prints evaluated configuration without connecting or provisioning keys.
    command = [relay.SSH[0], "-G", *relay.SSH[1:]]
    lines = subprocess.run(
        command, capture_output=True, env={}, timeout=3, check=True, text=True
    ).stdout.splitlines()
    options = dict(line.split(" ", 1) for line in lines if " " in line)
    assert [line for line in lines if line.startswith("identityfile ")] == [
        "identityfile /etc/drover/owner-wake/identity"
    ]
    assert options["userknownhostsfile"] == "/etc/drover/owner-wake/known_hosts"
    assert options["identityagent"] == "none"
    assert options["preferredauthentications"] == "publickey"
    for key in (
        "batchmode",
        "identitiesonly",
        "clearallforwardings",
        "stricthostkeychecking",
    ):
        assert options[key] in ("yes", "true")
    for key in ("forwardagent", "requesttty", "controlmaster", "updatehostkeys"):
        assert options[key] in ("no", "false")


def test_forced_command_requires_opt_in(pilot):
    pilot.files["enabled"] = b"0"
    assert relay.forced_command(io.BytesIO(b"a" * 64)) == 1
    pilot.http.assert_not_called()
    pilot.hook.assert_not_called()


def test_expired_permit_fails_closed(pilot, monkeypatch):
    p = pilot
    decisions = []

    def ssh(*args, input, **kwargs):
        body = input + b"c" * 64
        with monkeypatch.context() as patch:
            patch.setattr(
                relay,
                "time",
                SimpleNamespace(time=relay.time.time, monotonic=lambda: float("inf")),
            )
            decisions.append(relay.redeem(p.path, body, relay._mac(b"request", body)))

    p.ssh.side_effect = ssh
    p.registry.append_event(**p.record)
    assert decisions == [None]


def test_private_files_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(relay, "ROOT", tmp_path)
    flag = tmp_path / "enabled"
    flag.write_bytes(b"1\n")
    flag.chmod(0o600)
    assert relay._read("enabled") == b"1"
    flag.chmod(0o644)
    with pytest.raises(ValueError):
        relay._read("enabled")
    (tmp_path / "link").symlink_to(flag)
    with pytest.raises(OSError):
        relay._read("link")


def test_new_source_with_already_recorded_inbox_id_is_not_a_new_wake(pilot):
    p = pilot
    p.store.report(
        RUN,
        source="drover",
        source_event_id=p.record["event_id"],
        subject="worker",
        sequence=1,
        kind="worker_brief_completed",
        summary="Drover harness session reported a completed turn.",
    )
    p.registry.append_event(**p.record)
    assert p.store.status(RUN)["inbox_counts"] == {"pending": 1}
    p.ssh.assert_not_called()


def test_missing_source_at_redemption(pilot):
    p = pilot
    results = []

    def ssh(*args, input, **kwargs):
        with p.registry._connect() as con:
            con.execute("DELETE FROM harness_events WHERE event_id = ?", ["source-1"])
        body = input + b"c" * 64
        results.append(relay.redeem(p.path, body, relay._mac(b"request", body)))

    p.ssh.side_effect = ssh
    p.registry.ingest_structured_events([p.record])
    assert results == [None]
    p.hook.assert_not_called()
