import json
from unittest.mock import patch

import pytest

from drover.server.harness import openclaw_wake

EVENT = "a" * 64
# Non-secret marker used only with a mocked HTTP connection.
MARKER = "TEST-ONLY"


@pytest.fixture
def http():
    with patch.object(openclaw_wake, "HTTPConnection", autospec=True) as factory:
        response = factory.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.headers.get_content_type.return_value = "application/json"
        yield factory, response


def send():
    return openclaw_wake.notify_owner(EVENT, hook_token=MARKER)


def test_repeat_preserves_identity_and_reports_queue_coalescing(http):
    factory, response = http
    for outcome in ("queued", "coalesced"):
        response.read.return_value = json.dumps(
            {"ok": True, "mode": "now", "eventOutcome": outcome}
        ).encode()
        assert send() == outcome
    factory.assert_called_with("127.0.0.1", 18789, timeout=3)
    first, second = factory.return_value.request.call_args_list
    assert first == second
    method, path, body, headers = first.args
    assert (method, path) == ("POST", "/hooks/drover")
    assert json.loads(body) == {"eventId": EVENT}
    assert headers == {
        "Authorization": "Bearer " + MARKER,
        "Content-Type": "application/json",
    }


@pytest.mark.parametrize("token", ["", " ", "x\r\ny"])
def test_bad_input_never_connects(http, token):
    with pytest.raises(ValueError):
        openclaw_wake.notify_owner(EVENT, hook_token=token)
    with pytest.raises(ValueError):
        openclaw_wake.notify_owner("untrusted report text", hook_token=MARKER)
    http[0].assert_not_called()


@pytest.mark.parametrize("status", [301, 400, 401, 403, 429, 503])
def test_no_replay_or_redirect(http, status):
    factory, response = http
    response.status = status
    assert send() == ("unauthorized" if status == 401 else "unknown")
    factory.return_value.request.assert_called_once()
    response.read.assert_not_called()


@pytest.mark.parametrize(
    "body", [b"<html>", b'{"ok":true,"runId":"other"}', b"x" * 4097, TimeoutError()]
)
def test_ambiguous_acceptance_never_replayed(http, body):
    factory, response = http
    response.read.side_effect = [body]
    assert send() == "unknown"
    factory.return_value.request.assert_called_once()


@pytest.mark.parametrize("last", [ConnectionRefusedError(), None])
def test_retry_only_before_write(http, last):
    factory, response = http
    connection = factory.return_value
    connection.connect.side_effect = [TimeoutError(), last]
    response.read.return_value = b'{"ok":true,"mode":"now","eventOutcome":"queued"}'
    assert send() == ("unavailable" if last else "queued")
    assert factory.call_count == connection.close.call_count == 2
    assert connection.request.call_count == (0 if last else 1)
