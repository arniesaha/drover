"""Tests for the pairing HTTP surface on drover-server."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from drover.server.web.app import start_metrics_server
from drover.server.web.auth import AuthSettings
from drover.server.web.credentials import CREDENTIALS_FILENAME, CredentialStore
from drover.server.web.pairing import PairingCodes


class _Collector:
    """Minimal safe responses for the read-only preflight routes."""

    relay_manager = None

    def render_readiness(self, *, include_detail):
        return 200, "{}\n"

    def render_harness_json(self, **kwargs):
        return "{}\n"

    def register_harness_host(self, payload):
        return 201, json.dumps({"host": payload}) + "\n"


@pytest.fixture()
def server(tmp_path):
    store = CredentialStore(tmp_path / CREDENTIALS_FILENAME)
    codes = PairingCodes()
    auth = AuthSettings(enabled=True, api_token="cluster-token", credentials=store)
    httpd = start_metrics_server(
        host="127.0.0.1", port=0, collector=_Collector(), auth=auth, pairing=codes
    )
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base, store, codes
    finally:
        httpd.shutdown()


def _call(base, method, path, payload=None, token=None, headers=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(base + path, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            raw = response.read().decode("utf-8")
            return response.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8")
        return error.code, json.loads(raw) if raw.strip() else {}


def test_minting_a_code_requires_auth(server):
    base, _, _ = server
    status, _ = _call(base, "POST", "/auth/pair-codes", {"scope": "device"})
    assert status == 401


def test_mint_then_redeem_issues_a_working_token(server):
    base, store, _ = server
    status, minted = _call(
        base,
        "POST",
        "/auth/pair-codes",
        {"scope": "device", "label": "Phone"},
        token="cluster-token",
    )
    assert status == 201
    assert minted["code"][4] == "-"
    assert minted["expires_in_seconds"] > 0

    status, paired = _call(
        base, "POST", "/auth/pair", {"code": minted["code"], "device_name": "My Phone"}
    )
    assert status == 201
    assert paired["scope"] == "device"
    assert paired["server_id"] == store.server_id
    assert store.find_active(paired["token"]) is not None
    assert store.list_all()[0].label == "My Phone"


def test_redeeming_twice_is_gone(server):
    base, _, _ = server
    _, minted = _call(
        base, "POST", "/auth/pair-codes", {"scope": "device"}, token="cluster-token"
    )
    _call(base, "POST", "/auth/pair", {"code": minted["code"]})
    status, _ = _call(base, "POST", "/auth/pair", {"code": minted["code"]})
    assert status == 410


def test_unknown_code_is_gone_not_unauthorized(server):
    base, _, _ = server
    status, _ = _call(base, "POST", "/auth/pair", {"code": "XXXX-XXXX"})
    assert status == 410


def test_repeated_failures_are_throttled(server):
    base, _, _ = server
    for _ in range(5):
        _call(base, "POST", "/auth/pair", {"code": "XXXX-XXXX"})
    status, _ = _call(base, "POST", "/auth/pair", {"code": "XXXX-XXXX"})
    assert status == 429


def test_host_code_mints_a_host_credential(server):
    base, store, _ = server
    _, minted = _call(
        base,
        "POST",
        "/auth/pair-codes",
        {"scope": "host", "label": "build-mac", "host_id": "build-mac"},
        token="cluster-token",
    )
    status, paired = _call(base, "POST", "/auth/pair", {"code": minted["code"]})
    assert status == 201
    assert paired["scope"] == "host"
    assert paired["host_id"] == "build-mac"
    assert store.list_all()[0].host_id == "build-mac"


def test_paired_first_host_credential_registers_its_bound_relay_identity(server):
    base, _, _ = server
    _, minted = _call(
        base,
        "POST",
        "/auth/pair-codes",
        {"scope": "host", "label": "local", "host_id": "local"},
        token="cluster-token",
    )
    status, paired = _call(base, "POST", "/auth/pair", {"code": minted["code"]})
    assert status == 201

    status, registered = _call(
        base,
        "POST",
        "/harness/hosts",
        {
            "host_id": "local",
            "display_name": "Local Mac",
            "kind": "macos",
            "connection_kind": "relay",
            "capabilities": {},
        },
        token=paired["token"],
    )

    assert status == 201
    assert registered["host"]["host_id"] == "local"
    assert registered["host"]["connection_kind"] == "relay"

    status, refused = _call(
        base,
        "POST",
        "/harness/hosts",
        {"host_id": "other-host", "capabilities": {}},
        token=paired["token"],
    )
    assert status == 403
    assert refused["error"] == "host credential identity mismatch"


def test_a_device_code_cannot_be_upgraded_by_the_request_body(server):
    base, store, _ = server
    _, minted = _call(
        base, "POST", "/auth/pair-codes", {"scope": "device"}, token="cluster-token"
    )
    _, paired = _call(
        base, "POST", "/auth/pair", {"code": minted["code"], "scope": "host"}
    )
    assert paired["scope"] == "device"


def test_paired_token_then_works_as_credentials(server):
    base, _, _ = server
    _, minted = _call(
        base, "POST", "/auth/pair-codes", {"scope": "device"}, token="cluster-token"
    )
    _, paired = _call(base, "POST", "/auth/pair", {"code": minted["code"]})
    status, listing = _call(base, "GET", "/auth/credentials", token=paired["token"])
    assert status == 200
    assert len(listing["credentials"]) == 1
    assert "verifier" not in listing["credentials"][0]


def test_revoking_a_credential_stops_its_token(server):
    base, _, _ = server
    _, minted = _call(
        base, "POST", "/auth/pair-codes", {"scope": "device"}, token="cluster-token"
    )
    _, paired = _call(base, "POST", "/auth/pair", {"code": minted["code"]})

    status, _ = _call(
        base,
        "DELETE",
        f"/auth/credentials/{paired['credential_id']}",
        token="cluster-token",
    )
    assert status == 204

    status, _ = _call(base, "GET", "/auth/credentials", token=paired["token"])
    assert status == 401


def test_revoking_an_unknown_credential_is_not_found(server):
    base, _, _ = server
    status, _ = _call(base, "DELETE", "/auth/credentials/nope", token="cluster-token")
    assert status == 404


def test_preflight_credentials_are_issued_by_the_running_server(server):
    """The hub owns the credential store for the life of the process.

    A CLI writing credentials.json directly issues a token this server will
    never honour, and the server's next write deletes it again.
    """
    base, store, _ = server
    status, minted = _call(
        base,
        "POST",
        "/auth/credentials",
        {"scope": "preflight", "label": "testflight-ci"},
        token="cluster-token",
    )

    assert status == 201
    issued = store.find_active(minted["token"])
    assert issued is not None
    assert issued.scope == "preflight"
    assert minted["credential_id"] == issued.id


def test_issuing_a_credential_refuses_device_and_unknown_scopes(server):
    """Device credentials only come from a redeemed code."""
    base, store, _ = server
    for scope in ("device", "admin"):
        status, _ = _call(
            base,
            "POST",
            "/auth/credentials",
            {"scope": scope, "label": "nope"},
            token="cluster-token",
        )
        assert status == 400
    assert store.list_all() == []


def test_issuing_a_credential_requires_auth(server):
    base, store, _ = server
    status, _ = _call(
        base, "POST", "/auth/credentials", {"scope": "preflight", "label": "x"}
    )
    assert status == 401
    assert store.list_all() == []


def test_preflight_token_cannot_mint_pair_codes_or_read_credentials(server):
    base, store, _ = server
    _, token = store.issue(scope="preflight", label="testflight-ci")

    status, _ = _call(
        base, "POST", "/auth/pair-codes", {"scope": "device"}, token=token
    )
    assert status == 401
    status, _ = _call(base, "GET", "/auth/credentials", token=token)
    assert status == 401


def test_preflight_token_receives_only_the_three_read_only_route_responses(
    server, monkeypatch
):
    base, store, _ = server
    _, token = store.issue(scope="preflight", label="testflight-ci")
    monkeypatch.setenv("DROVER_RELEASE_ROLE", "testflight-staging")
    monkeypatch.setenv("DROVER_RELEASE_SHA", "a" * 40)

    for path in ("/release-identity", "/readyz", "/harness/hosts"):
        status, _ = _call(base, "GET", path, token=token)
        assert status == 200
    for method, path, headers in (
        # /harness carries session previews and recaps -- conversation text a
        # read-only release check has no business seeing.
        ("GET", "/harness", {}),
        ("GET", "/auth/credentials", {}),
        ("POST", "/auth/credentials", {}),
        ("POST", "/auth/pair-codes", {}),
        ("POST", "/harness/sessions/one/turns", {}),
        (
            "GET",
            "/harness/relay",
            {"Upgrade": "websocket", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
        ),
        ("GET", "/unknown", {}),
    ):
        status, _ = _call(base, method, path, {"scope": "device"}, token, headers)
        assert status == 401


def test_preflight_release_identity_returns_fixed_503_when_launch_identity_is_invalid(
    server, monkeypatch
):
    base, store, _ = server
    _, token = store.issue(scope="preflight", label="testflight-ci")
    monkeypatch.delenv("DROVER_RELEASE_ROLE", raising=False)
    monkeypatch.delenv("DROVER_RELEASE_SHA", raising=False)

    status, response = _call(base, "GET", "/release-identity", token=token)

    assert status == 503
    assert response == {"error": "staging release identity unavailable"}


def test_host_rotation_and_revoke_are_operator_only(server):
    base, store, _ = server
    _, other = store.issue(scope="host", label="b", host_id="b")
    status, first = _call(
        base,
        "POST",
        "/auth/credentials",
        {"scope": "host", "host_id": "a"},
        token="cluster-token",
    )
    assert status == 201
    status, _ = _call(
        base,
        "POST",
        "/auth/credentials",
        {"scope": "host", "host_id": "b"},
        token=first["token"],
    )
    assert status in (401, 403)
    status, _ = _call(
        base,
        "DELETE",
        "/auth/credentials/" + store.find_active(other).id,
        token=first["token"],
    )
    assert status in (401, 403)
    status, second = _call(
        base,
        "POST",
        "/auth/credentials",
        {"scope": "host", "host_id": "a"},
        token="cluster-token",
    )
    assert status == 201
    assert store.find_active(first["token"]) is None
    assert store.find_active(second["token"]).host_id == "a"
    assert store.find_active(other) is not None
    assert (
        _call(
            base,
            "DELETE",
            "/auth/credentials/" + second["credential_id"],
            token="cluster-token",
        )[0]
        == 204
    )
    assert _call(base, "GET", "/harness/hosts", token=second["token"])[0] == 401


def test_host_pair_code_requires_binding(server):
    base, _, codes = server
    assert (
        _call(
            base, "POST", "/auth/pair-codes", {"scope": "host"}, token="cluster-token"
        )[0]
        == 400
    )
    entry = codes.mint(scope="host", label="legacy")
    assert _call(base, "POST", "/auth/pair", {"code": entry.code})[0] == 410


def test_host_token_cannot_exchange_for_unbound_browser_cookie(server):
    base, store, _ = server
    _, token = store.issue(scope="host", label="a", host_id="a")
    request = urllib.request.Request(
        base + "/auth/login",
        data=("token=" + token).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(request)
    assert exc.value.code == 403
    assert exc.value.headers.get("Set-Cookie") is None
