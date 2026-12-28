"""Opt-in notification for one already committed Factory observer inbox event.

Requires the static gateway mapping in docs/integrations/openclaw.md.
No owner lease, delivery attempt, action or acknowledgement is implied.
"""

import json
import re
from http.client import HTTPConnection, HTTPException
from typing import Literal

WakeResult = Literal["queued", "coalesced", "unauthorized", "unavailable", "unknown"]


def notify_owner(event_id: str, *, hook_token: str) -> WakeResult:
    """Send via a trusted gateway-local listener. Never replay a possible write."""
    if not isinstance(event_id, str) or not re.fullmatch("[0-9a-f]{64}", event_id):
        raise ValueError("expected a continuity report event ID")
    if not isinstance(hook_token, str) or not re.fullmatch("[!-~]+", hook_token):
        raise ValueError("missing or invalid hook credential")

    body = json.dumps({"eventId": event_id}).encode()
    for attempt in range(2):
        connection = HTTPConnection("127.0.0.1", 18789, timeout=3)
        connection.set_debuglevel(0)
        try:
            connection.connect()
        except OSError:
            connection.close()
            if attempt == 0:
                continue
            return "unavailable"
        break

    try:
        return _post(connection, body, hook_token)
    except (OSError, HTTPException, ValueError, RecursionError):
        # Do not propagate gateway-controlled response text or header errors.
        return "unknown"
    finally:
        connection.close()


def _post(connection: HTTPConnection, body: bytes, hook_token: str) -> WakeResult:
    # Wake has no agent replay cache. Even a timeout may follow enqueue.
    connection.request(
        "POST",
        "/hooks/drover",
        body,
        {
            "Authorization": f"Bearer {hook_token}",
            "Content-Type": "application/json",
        },
    )
    with connection.getresponse() as response:
        if response.status == 401:
            return "unauthorized"
        if (
            response.status != 200
            or response.headers.get_content_type() != "application/json"
        ):
            return "unknown"
        data = response.read(4097)
        if len(data) > 4096:
            return "unknown"
        reply = json.loads(data)
        if (
            isinstance(reply, dict)
            and reply.get("ok") is True
            and reply.get("mode") == "now"
        ):
            outcome = reply.get("eventOutcome")
            if outcome in ("queued", "coalesced"):
                return outcome
    return "unknown"
