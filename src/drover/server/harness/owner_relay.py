"""One-shot owner wake. No persisted work queue, shell or caller-selected route."""

import hmac
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from http.client import HTTPConnection
from pathlib import Path

from drover.server.control_outbox import is_postgres_connection
from drover.server.db import control_plane_connection, control_plane_path
from drover.server.harness.openclaw_wake import notify_owner

ROOT = Path("/etc/drover/owner-wake")
ROUTE = "/_internal/owner-wake/redeem"
ID = re.compile(rb"[0-9a-f]{64}")
SSH = (
    "/usr/bin/ssh",
    "-F",
    "/dev/null",
    "-T",
    "-a",
    "-x",
    "-S",
    "none",
    "-oBatchMode=yes",
    "-oIdentityAgent=none",
    "-oIdentitiesOnly=yes",
    "-oPreferredAuthentications=publickey",
    "-oClearAllForwardings=yes",
    "-oStrictHostKeyChecking=yes",
    "-oUpdateHostKeys=no",
    "-oVerifyHostKeyDNS=no",
    "-oConnectTimeout=3",
    "-oGlobalKnownHostsFile=/dev/null",
    "-oUserKnownHostsFile=/etc/drover/owner-wake/known_hosts",
    "-oIdentityFile=/etc/drover/owner-wake/identity",
    "-oCertificateFile=none",
    "drover-wake@drover-nas.local",
)


def _read(name: str) -> bytes:
    # Parent directory and all public configuration are administrator managed.
    path = ROOT / name
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as f:
        info = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in (0, os.geteuid())
            or info.st_mode & 0o077
        ):
            raise ValueError("unsafe wake file")
        data = f.read(4097)
    if not data or len(data) > 4096:
        raise ValueError("invalid wake file")
    return data.removesuffix(b"\n")


@dataclass(frozen=True)
class Binding:
    owner: str
    run: str
    host: str
    session: str


Candidates = dict[Binding, tuple[int, str]]


def _binding(path: Path) -> Binding | None:
    if os.getenv("DROVER_OWNER_WAKE") != "1":
        return None
    cfg = json.loads(_read("binding.json"))
    if cfg.pop("store") != str(path):
        return None
    binding = Binding(**cfg)
    if not all(
        isinstance(v, str) and 0 < len(v) <= 191 and v == v.strip()
        for v in cfg.values()
    ):
        return None
    if not re.fullmatch(r"agent:main:telegram:default:direct:[0-9]+", binding.owner):
        return None
    return binding


def _redeem_key() -> bytes:
    key = _read("redeem.key")
    if len(key) < 32:
        raise ValueError("invalid redemption key")
    return key


def _mac(label: bytes, body: bytes) -> bytes:
    return (
        hmac.digest(_redeem_key(), b"drover-wake-v1/" + label + b"/" + body, "sha256")
        .hex()
        .encode()
    )


def _eligible(path: Path, binding: Binding, event: str) -> bool:
    # Same run lock as owner handoff and consumption. Recheck after SSH setup.
    with control_plane_connection(path, timeout=2) as con:
        con.execute("BEGIN")
        try:
            lock = " FOR UPDATE" if is_postgres_connection(con) else ""
            if lock:
                con.execute("SET LOCAL lock_timeout = '2s'")
            run = con.execute(
                """SELECT authorized_owner_id, session_id, authority_scope
                   FROM factory_observer_runs WHERE run_id = ?""" + lock,
                [binding.run],
            ).fetchone()
            row = con.execute(
                """SELECT i.received_at FROM factory_observer_inbox i
                   JOIN factory_observer_completion_receipts c ON c.continuity_event_id=i.event_id
                   JOIN harness_sessions s ON s.session_id=c.session_id
                   JOIN harness_events e ON e.event_id=c.harness_event_id
                     AND e.session_id=c.session_id AND e.seq=c.sequence AND e.event_type='status'
                   WHERE i.event_id=? AND i.run_id=? AND i.subject=? AND s.host_id=?
                     AND s.handoff_mode='factory_observer' AND s.session_id=i.subject
                     AND c.run_id=i.run_id AND c.state='projected' AND c.sequence=i.sequence
                     AND i.source='drover' AND i.state='pending' AND i.attempts=0
                     AND NOT EXISTS (SELECT 1 FROM factory_observer_inbox newer
                       WHERE newer.run_id=i.run_id AND newer.subject=i.subject
                       AND newer.source=i.source AND newer.event_id<>i.event_id
                       AND newer.sequence>=i.sequence)""",
                [event, binding.run, binding.session, binding.host],
            ).fetchone()
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    return bool(
        run == (binding.owner, binding.session, "implementation")
        and row
        and 0 <= time.time() - row[0].timestamp() <= 60
    )


# Only the insertion winner can publish. Pop before authorizing, never restore.
# A process restart destroys outstanding permissions, including unused ones.
_lock = threading.Lock()
_active: dict[str, tuple[Binding, float]] = {}
_slots = threading.BoundedSemaphore(2)


def _send(path: Path, binding: Binding, event: str, deadline: float) -> None:
    try:
        if not _eligible(path, binding, event) or time.monotonic() >= deadline:
            return
        _redeem_key()
        with _lock:
            _active[event] = (binding, deadline)
        subprocess.run(
            SSH,
            input=event.encode("ascii"),
            env={},
            timeout=12,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    except Exception:
        # No retries, remote diagnostics, or impact on producer success.
        pass
    finally:
        with _lock:
            _active.pop(event, None)
        _slots.release()


def after_commit(path: Path, inserted: Candidates) -> None:
    """At most one hint per commit. The most recent sequence wins."""
    try:
        binding = _binding(path)
        if binding is None or binding not in inserted:
            return
        _, event = inserted[binding]
        if not ID.fullmatch(event.encode()) or not _slots.acquire(blocking=False):
            return
        try:
            deadline = time.monotonic() + 12
            threading.Thread(
                target=_send, args=(path, binding, event, deadline), daemon=True
            ).start()
        except Exception:
            _slots.release()
            raise
    except Exception:
        return


def redeem(store: Path, body: bytes, proof: bytes) -> str | None:
    """Authenticate the NAS challenge and return a single challenge-bound permit."""
    try:
        if (
            len(body) != 128
            or not ID.fullmatch(body[:64])
            or not ID.fullmatch(body[64:])
        ):
            return None
        path = control_plane_path(store)
        binding = _binding(path)
        if not binding or not hmac.compare_digest(proof, _mac(b"request", body)):
            return None
        event = body[:64].decode()
        with _lock:
            grant = _active.pop(event, None)
        if (
            grant
            and grant[0] == binding
            and _eligible(path, binding, event)
            and time.monotonic() < grant[1]
        ):
            return _mac(b"permit", body).decode()
    except Exception:
        pass
    return None


def _permit(event: bytes) -> bool:
    body = event + secrets.token_hex(32).encode()
    # NAS end of the existing managed SSH tunnel to Studio hub port 7080.
    conn = HTTPConnection("127.0.0.1", 17880, timeout=3)
    conn.set_debuglevel(0)
    try:
        conn.request(
            "POST", ROUTE, body, {"X-Drover-Wake": _mac(b"request", body).decode()}
        )
        with conn.getresponse() as response:
            return response.status == 200 and hmac.compare_digest(
                response.read(65), _mac(b"permit", body)
            )
    finally:
        conn.close()


def forced_command(stream) -> int:
    try:
        if (
            "SSH_ORIGINAL_COMMAND" in os.environ
            or "SSH_TTY" in os.environ
            or _read("enabled") != b"1"
        ):
            return 1
        event = stream.read(65)
        if not ID.fullmatch(event) or not _permit(event):
            return 1
        result = notify_owner(
            event.decode(), hook_token=_read("hook.token").decode("ascii")
        )
        return 0 if result in ("queued", "coalesced") else 1
    except Exception:
        return 1


if __name__ == "__main__":
    signal.alarm(12)
    sys.exit(forced_command(sys.stdin.buffer))
