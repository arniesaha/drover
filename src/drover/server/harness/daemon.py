"""HTTP host daemon for the Drover command plane."""

from __future__ import annotations

import ast
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import queue
import re
import shlex
import socket
import stat
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Callable, Mapping
from urllib.error import URLError
from urllib.parse import parse_qs, unquote, urlparse, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from drover.config import (
    ACTIVATION_IN_PLACE,
    ACTIVATION_SYMLINK,
    config_home,
    default_token_file,
    resolve_api_token_env,
)
from drover.native_history_identity import native_source_fingerprint
from drover.server.db import close_control_plane_connections
from drover.server.harness.adapters import (
    HarnessAdapter,
    HarnessAdapterRegistry,
    HarnessCapabilities,
    LaunchRequest,
    UnsupportedHarnessOperation,
)
from drover.server.harness.auth import (
    AuthFlowInputError,
    AuthFlowLaunchError,
    AuthFlowManager,
    TerminalSignInRequired,
    default_auth_adapters,
    default_login_shell,
    executable_path_prefix,
    resolve_executable,
)
from drover.server.harness.capabilities import capability_matrix, validate_capabilities
from drover.server.harness.content_consent import DurableContentConsent
from drover.server.harness.events import normalize_harness_event
from drover.server.harness.factory_observer import (
    FactoryObserverRequestError,
    factory_observer_command,
    parse_factory_observer_launch,
)
from drover.server.harness.model_catalog import (
    CatalogSelectionError,
    ModelCatalogService,
    default_model_catalog_service,
)
from drover.server.harness.models import HarnessEvent
from drover.server.harness.pty import PtySessionManager
from drover.server.harness.registry import ARCHIVED_SESSION_STATUSES, HarnessRegistry
from drover.server.harness.relay_client import RelayClient
from drover.server.harness.structured.adapters import BUILTIN_ADAPTERS
from drover.server.harness.structured.manager import StructuredSessionManager
from drover.server.harness.structured.pusher import EventPusher, reconcile_unsent_events
from drover.server.harness.updater import (
    REGISTRATION_DEADLINE_SECONDS,
    HostUpdater,
    default_restarter,
    default_sibling_restarter,
    resolve_activation,
    verify_after_restart,
    warn_if_in_place_venv_is_unusable,
)
from drover.server.harness.websocket import (
    WebSocketClosed,
    accept_key,
    recv_json,
    send_close,
    send_json,
)
from drover.server.harness.work_coordinator import (
    parse_unverified_work_coordinator_continuity,
    work_coordinator_turn_id,
)
from drover.server.harness.worktree import (
    SessionWorktree,
    WorktreeIsolationUnavailable,
    claim_worktrees_directory,
    cleanup_session_worktree,
    create_session_worktree,
    reclaim_stale_session_worktrees,
)
from drover.server.providers.inventory import DetectedProvider, detect_provider_accounts
from drover.server.runtime import RuntimeLayout
from drover.server.web.listener import address_is_local

if TYPE_CHECKING:
    from drover.config import AdvisoryContentConfig, DroverConfig
    from drover.server.providers.codex import CodexUsageProbe
    from drover.server.providers.types import (
        ProviderAccountSnapshot,
        ProviderUsageWindow,
    )

log = logging.getLogger("drover.harnessd")


# Registry writes are best-effort by design -- an exception on a driver's
# pump thread would kill it and freeze the session. But "best effort" must
# not mean "silently lost forever": every permanently failed write bumps
# this counter, which the metrics endpoint exports.
_dropped_events_total = 0
_dropped_events_lock = threading.Lock()


# A different loss, on the other side of the wire: events this host recorded
# fine but could never hand to the hub. #99 lost ten of them mid-stream with
# _dropped_events_total sitting at 0, because nothing counted the push path at
# all -- the hub's write path never saw those events, so its counter could not.
_undelivered_events_total = 0
_undelivered_events_lock = threading.Lock()

# Events whose missing central session crossed the bounded orphan window are
# deliberately acknowledged and removed from the local reconciliation ledger.
_orphaned_events_total = 0
_orphaned_events_lock = threading.Lock()


_ATTACHMENT_EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_ADVISORY_BUNDLE_REQUEST_BYTES = 128 * 1024
# An OAuth code paste, with room to spare. Bounded so a stray body cannot be
# typed wholesale into a live terminal.
_MAX_AUTH_INPUT_CHARS = 4096

# Path completion answers one request per keystroke, so both limits exist to
# bound the wire, not to enforce policy: a suggestion list longer than this is
# unusable on a phone anyway, and /Users on a shared box or a node_modules
# tree would otherwise ship thousands of names for a single character typed.
FS_COMPLETE_MAX_ENTRIES = 50
FS_EXISTS_MAX_PATHS = 64

# Terminal audit records must never turn a slow registry into an unbounded
# heap. These mirror the central proxy's limits without importing web.app
# (which imports this module for metrics and would create a cycle).
TERMINAL_MIRROR_QUEUE_MAX = 2048
TERMINAL_MIRROR_BATCH_MAX = 128

# The hub pulls provider usage every five minutes.  Harnessd refreshes on the
# same cadence, but never lets one local CLI or HTTP request occupy its
# scheduler indefinitely.  This is deliberately independent of the relay's
# request timeout: probes are not on the request path.
PROVIDER_USAGE_REFRESH_INTERVAL_SECONDS = 300.0
PROVIDER_USAGE_PROBE_TIMEOUT_SECONDS = 60.0

# The hub pulls lifecycle reports every five minutes, with a small jitter.
# Keep Git inspection off the relay-facing request path and give a slow NAS
# scan enough time to complete without allowing it to overlap the next pass.
LIFECYCLE_WORKTREE_INVENTORY_REFRESH_INTERVAL_SECONDS = 300.0
LIFECYCLE_WORKTREE_INVENTORY_RUN_TIMEOUT_SECONDS = 60.0


def save_turn_attachments(
    attachments_dir: Path, session_id: str, images: list
) -> list[dict[str, str]]:
    """Decode and persist per-turn images under
    ``<attachments_dir>/<session_id>/``; raises ValueError on any bad entry.
    Entries are validated before anything is written for them, so a rejected
    request leaves no file behind for the entry that failed."""
    saved: list[dict[str, str]] = []
    target = attachments_dir / session_id
    for index, image in enumerate(images):
        if not isinstance(image, dict):
            raise ValueError(f"images[{index}] must be an object")
        media_type = str(image.get("media_type") or "")
        extension = _ATTACHMENT_EXTENSIONS.get(media_type)
        if extension is None:
            raise ValueError(f"unsupported media_type: {media_type!r}")
        encoded = str(image.get("data_base64") or "")
        try:
            data = base64.b64decode(encoded, validate=True)
        except binascii.Error as exc:
            raise ValueError(f"invalid base64 in images[{index}]") from exc
        if not data:
            raise ValueError(f"images[{index}] is empty")
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError(
                f"images[{index}] exceeds {MAX_ATTACHMENT_BYTES} bytes decoded"
            )
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"{uuid4().hex[:12]}-{index + 1}.{extension}"
        path.write_bytes(data)
        saved.append({"path": str(path), "media_type": media_type, "data_b64": encoded})
    return saved


def _accepts_media_type(accepted: frozenset[str], media_type: str) -> bool:
    family = media_type.split("/", 1)[0]
    return media_type in accepted or f"{family}/*" in accepted


def _unsupported_request(
    adapter: HarnessAdapter,
    *,
    native_resume: bool = False,
    preferences: bool = False,
    images: Any = None,
) -> str | None:
    """Why a structured request needs an operation its adapter does not declare.

    Checked before anything is written or started, so an undeclared operation
    fails the same way for every adapter instead of reaching provider code.
    """
    capabilities = adapter.capabilities
    if native_resume and not capabilities.native_resume:
        return f"{adapter.id} does not support native_resume"
    if preferences and not capabilities.model_catalog:
        return f"{adapter.id} does not support model_catalog"
    if images:
        if not capabilities.attachments:
            return f"{adapter.id} does not support attachments"
        for image in images if isinstance(images, list) else []:
            media_type = (
                str(image.get("media_type") or "") if isinstance(image, dict) else ""
            )
            if not _accepts_media_type(capabilities.attachments, media_type):
                return f"{adapter.id} does not accept attachment type {media_type!r}"
    return None


def append_attachment_lines(text: str, saved: list[dict[str, str]]) -> str:
    for item in saved:
        line = f"[Attached image: {item['path']}]"
        text = f"{text}\n\n{line}" if text else line
    return text


def record_dropped_events(count: int = 1) -> None:
    global _dropped_events_total
    with _dropped_events_lock:
        _dropped_events_total += count


def dropped_event_count() -> int:
    with _dropped_events_lock:
        return _dropped_events_total


def reset_dropped_event_count() -> None:
    global _dropped_events_total
    with _dropped_events_lock:
        _dropped_events_total = 0


def record_undelivered_events(count: int = 1) -> None:
    global _undelivered_events_total
    with _undelivered_events_lock:
        _undelivered_events_total += count


def undelivered_event_count() -> int:
    with _undelivered_events_lock:
        return _undelivered_events_total


def reset_undelivered_event_count() -> None:
    global _undelivered_events_total
    with _undelivered_events_lock:
        _undelivered_events_total = 0


def record_orphaned_events(count: int = 1) -> None:
    global _orphaned_events_total
    with _orphaned_events_lock:
        _orphaned_events_total += count


def orphaned_event_count() -> int:
    with _orphaned_events_lock:
        return _orphaned_events_total


def reset_orphaned_event_count() -> None:
    global _orphaned_events_total
    with _orphaned_events_lock:
        _orphaned_events_total = 0


@dataclass(frozen=True)
class HarnessPreset:
    name: str
    command: tuple[str, ...]
    enabled: bool
    description: str
    # Startup gate: some CLIs open on an interactive prompt before reaching
    # their REPL (claude-code's trust-folder prompt). When any marker appears
    # in PTY output while a handoff seed is pending, the daemon types
    # `startup_gate_answer` and waits for the REPL to settle before delivering
    # the seed — otherwise the seed answers the gate and is discarded. The
    # markers are plural because claude-code has reworded the gate across
    # versions; every wording seen in the wild must stay matched. Empty means
    # the harness has no gate (shell, codex, agy).
    startup_gate_markers: tuple[str, ...] = ()
    startup_gate_answer: str = "1\n"
    # Absolute path to the resolved CLI. `command` wraps it in a login shell so
    # the harness inherits the user's environment, which hides the path from
    # anything that needs to spawn the binary directly (the Codex usage probe).
    # harnessd's own PATH comes from launchd and omits Homebrew/nvm prefixes, so
    # a bare binary name is not resolvable in this process.
    executable: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "command": list(self.command),
            "enabled": self.enabled,
            "description": self.description,
        }


SHELL_DISPLAY_NAME = "Shell"

DEFAULT_PRESETS = {
    "shell": HarnessPreset(
        name="shell",
        command=("/bin/sh",),
        enabled=True,
        description="Interactive POSIX shell",
    ),
    "claude-code": HarnessPreset(
        name="claude-code",
        command=("claude",),
        enabled=False,
        description="Claude Code CLI",
        startup_gate_markers=(
            # Wordings by claude-code version, oldest first. The answer "1"
            # confirms the trust option in every known variant (verified live
            # 2026-07-22 on v2.1.217: bare "1" confirms immediately).
            "Do you trust the files in this folder?",
            "Is this a project you created or one you trust?",
        ),
        startup_gate_answer="1\n",
    ),
    "codex": HarnessPreset(
        name="codex",
        command=("codex",),
        enabled=False,
        description="Codex CLI",
    ),
    "agy": HarnessPreset(
        name="agy",
        command=("agy",),
        enabled=False,
        description="Antigravity CLI (agy)",
    ),
    "cursor": HarnessPreset(
        name="cursor",
        command=("cursor-agent",),
        enabled=False,
        description="Cursor Agent CLI",
    ),
    # OpenClaw and Hermes are observe-only: collect Sources, parsers,
    # attribution, metrics and recall ingest their history, but neither has a
    # drive adapter, so neither is a preset, a launch target or a resume
    # target. `test_every_offered_preset_can_actually_be_driven` and
    # `test_observe_only_sources_are_never_drive_targets` keep it that way.
    "deepseek-harness": HarnessPreset(
        name="deepseek-harness",
        command=("dsh",),
        enabled=False,
        description="DeepSeek Harness (local Web RPC)",
    ),
}


def resolve_harness_presets(
    presets: dict[str, HarnessPreset] | None = None,
    *,
    shell: str | None = None,
) -> dict[str, HarnessPreset]:
    """Enable CLI presets that are available in the user's login shell."""
    resolved: dict[str, HarnessPreset] = {}
    login_shell = shell or default_login_shell()
    for name, preset in (presets or DEFAULT_PRESETS).items():
        if name == "shell":
            resolved[name] = preset
            continue
        executable = resolve_executable(preset.command[0], login_shell=login_shell)
        if executable is None:
            resolved[name] = replace(
                preset,
                enabled=False,
                description=f"{preset.description}; executable not found on this host",
                executable=None,
            )
            continue
        path_prefix = executable_path_prefix(executable)
        shell_command = "exec " + " ".join(
            shlex.quote(part) for part in (executable, *preset.command[1:])
        )
        if path_prefix:
            shell_command = (
                f"export PATH={shlex.quote(path_prefix)}{os.pathsep}$PATH; "
                + shell_command
            )
        resolved[name] = replace(
            preset,
            command=(login_shell, "-lc", shell_command),
            enabled=True,
            description=f"{preset.description}; available at {executable}",
            executable=executable,
        )
    return resolved


def apply_structured_preferences(
    command: list[str],
    *,
    harness: str,
    model: str | None,
    thinking_effort: str | None,
) -> list[str]:
    """Add startup preferences for a persistent structured CLI process."""
    return BUILTIN_ADAPTERS.resolve(harness).apply_preferences(
        command, model, thinking_effort
    )


def _native_session_id(native_resume: Any) -> str | None:
    if not isinstance(native_resume, dict):
        return None
    return _optional_text(native_resume.get("session_id"))


def _native_resume_label(native_resume: Any) -> str | None:
    if not isinstance(native_resume, dict):
        return None
    if label := _optional_text(native_resume.get("label")):
        return label
    if session_id := _optional_text(native_resume.get("session_id")):
        return session_id
    if native_resume.get("latest"):
        return "latest"
    return _optional_text(native_resume.get("mode"))


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_identifier(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text.strip() else None


def _optional_client_turn_id(value: Any) -> str | None:
    turn_id = _optional_identifier(value)
    if turn_id is None:
        return None
    try:
        return str(UUID(turn_id))
    except ValueError as exc:
        raise ValueError("client_turn_id must be a UUID") from exc


def discover_native_resume_sessions(
    *,
    home: Path | None = None,
    harness: str | None = None,
    cwd: str | None = None,
    limit: int = 20,
    adapters: HarnessAdapterRegistry | None = None,
) -> list[dict[str, Any]]:
    """Return safe, metadata-only native resume candidates from local CLIs.

    Only adapters that declare ``native_resume`` are asked, through their
    ``native_sessions`` extension; nothing here knows a harness ID. Adapters
    without discovery (agy, DeepSeek today) contribute no candidates, which
    leaves their resume operation itself unaffected.
    """
    root = home or Path.home()
    registry = adapters if adapters is not None else BUILTIN_ADAPTERS
    requested = [harness] if harness else list(registry.ids())
    candidates: list[dict[str, Any]] = []
    for harness_id in requested:
        try:
            adapter = registry.resolve(harness_id, operation="native_resume")
        except (KeyError, UnsupportedHarnessOperation):
            continue
        for item in adapter.native_sessions(home=root, cwd=cwd):
            native = item.get("native_resume") if isinstance(item, dict) else None
            if not (
                isinstance(item.get("session_id"), str)
                and isinstance(native, dict)
                and isinstance(native.get("session_id"), str)
            ):
                continue
            candidates.append({**item, "harness": harness_id})
    if cwd:
        wanted = str(Path(cwd).expanduser())
        exact = [item for item in candidates if item.get("cwd") == wanted]
        candidates = exact or [
            item for item in candidates if _cwd_matches(item.get("cwd"), wanted)
        ]
    candidates.sort(key=lambda item: item.get("updated_at_ts") or 0, reverse=True)
    safe = []
    for item in candidates[: max(1, min(limit, 100))]:
        item = dict(item)
        item.pop("updated_at_ts", None)
        item.pop("_path", None)
        safe.append(item)
    return safe


def native_transcript_for_session(
    *,
    harness: str | None,
    cwd: str | None,
    native_session_id: str | None = None,
    home: Path | None = None,
    limit: int = 80,
    adapters: HarnessAdapterRegistry | None = None,
) -> dict[str, Any]:
    """Return provider-native transcript messages for a Harness session.

    The adapter's ``native_transcript`` extension reads its own history;
    an unregistered harness, or one without the extension, is unsupported.
    """
    registry = adapters if adapters is not None else BUILTIN_ADAPTERS
    try:
        adapter = registry.resolve(harness or "")
    except KeyError:
        adapter = None
    transcript = (
        adapter.native_transcript(
            home=home or Path.home(),
            cwd=cwd,
            native_session_id=native_session_id,
            limit=limit,
        )
        if adapter is not None
        else None
    )
    if transcript is not None:
        return transcript
    return {
        "source": None,
        "messages": [],
        "reason": f"native transcript is not supported for harness: {harness}",
    }


def claude_native_transcript(
    home: Path, *, cwd: str | None, native_session_id: str | None, limit: int
) -> dict[str, Any]:
    """ClaudeCodeAdapter.native_transcript: Claude's JSONL project history."""
    path = _claude_transcript_path(home, cwd=cwd, native_session_id=native_session_id)
    if path is None:
        return {
            "source": "claude jsonl",
            "messages": [],
            "reason": "no Claude JSONL transcript found for this workspace",
        }
    return _read_claude_transcript(path, limit=limit)


def codex_native_transcript(
    home: Path, *, cwd: str | None, native_session_id: str | None, limit: int
) -> dict[str, Any]:
    """CodexAdapter.native_transcript: Codex's JSONL session history."""
    path = _codex_transcript_path(home, cwd=cwd, native_session_id=native_session_id)
    if path is None:
        return {
            "source": "codex jsonl",
            "messages": [],
            "reason": "no Codex JSONL transcript found for this workspace",
        }
    return _read_codex_transcript(path, limit=limit)


def claude_native_sessions(home: Path) -> list[dict[str, Any]]:
    """ClaudeCodeAdapter.native_sessions: Claude's JSONL project history."""
    return _discover_claude_sessions(home)


def codex_native_sessions(home: Path) -> list[dict[str, Any]]:
    """CodexAdapter.native_sessions: Codex's JSONL session history."""
    return _discover_codex_sessions(home)


def _candidate_path(
    candidates: list[dict[str, Any]],
    *,
    cwd: str | None,
    native_session_id: str | None,
) -> Path | None:
    if native_session_id:
        exact_session = [
            item for item in candidates if item.get("session_id") == native_session_id
        ]
        candidates = exact_session or candidates
    if cwd:
        wanted = str(Path(cwd).expanduser())
        exact = [item for item in candidates if item.get("cwd") == wanted]
        candidates = exact or [
            item for item in candidates if _cwd_matches(item.get("cwd"), wanted)
        ]
    candidates.sort(key=lambda item: item.get("updated_at_ts") or 0, reverse=True)
    for item in candidates:
        path = item.get("_path")
        if path:
            return Path(str(path))
    return None


def _codex_transcript_path(
    home: Path,
    *,
    cwd: str | None,
    native_session_id: str | None,
) -> Path | None:
    return _candidate_path(
        _discover_codex_sessions(home),
        cwd=cwd,
        native_session_id=native_session_id,
    )


def _discover_claude_sessions(home: Path) -> list[dict[str, Any]]:
    return [source.candidate for source in _iter_claude_session_sources(home)]


def _discover_codex_sessions(home: Path) -> list[dict[str, Any]]:
    return [source.candidate for source in _iter_codex_session_sources(home)]


@dataclass(frozen=True, slots=True)
class _NativeSessionSource:
    harness: str
    session_id: str
    size_bytes: int
    updated_at_ns: int
    candidate: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _NativeHistorySource:
    harness: str
    session_id: str
    size_bytes: int
    updated_at_ns: int
    source_fingerprint: str


def discover_native_history_metadata(
    home: Path, *, max_records: int = 100_000
) -> list[dict[str, Any]]:
    """Return bounded, path-free source metadata for a local inventory run."""
    if (
        isinstance(max_records, bool)
        or not isinstance(max_records, int)
        or not 0 <= max_records <= 100_000
    ):
        raise ValueError("native history invalid max_records")
    records: list[dict[str, Any]] = []
    try:
        for source in _iter_native_history_sources(home):
            if len(records) >= max_records:
                raise ValueError("native history exceeded max_records")
            records.append(
                {
                    "harness": source.harness,
                    "session_id": source.session_id,
                    "size_bytes": source.size_bytes,
                    "updated_at": _utc_timestamp(source.updated_at_ns),
                    "source_fingerprint": source.source_fingerprint,
                }
            )
    except OSError:
        raise ValueError("native history discovery failed") from None
    return records


def _iter_native_history_sources(home: Path):
    for path in (home / ".claude/projects").glob("*/*.jsonl"):
        source = _native_history_source(
            path,
            harness="claude-code",
            session_id=_optional_text(path.stem),
        )
        if source is not None:
            yield source
    for path in (home / ".codex/sessions").glob("**/*.jsonl"):
        source = _native_history_source(
            path,
            harness="codex",
            session_id=_codex_session_id(path),
        )
        if source is not None:
            yield source


def _native_history_source(
    path: Path,
    *,
    harness: str,
    session_id: str | None,
) -> _NativeHistorySource | None:
    if not session_id:
        return None
    with path.open("rb") as stream:
        initial_metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(initial_metadata.st_mode):
            return None
        source_metadata = os.fstat(stream.fileno())
    path_metadata = path.stat()
    if not _same_source_snapshot(
        initial_metadata, source_metadata
    ) or not _same_source_snapshot(source_metadata, path_metadata):
        raise OSError("native source changed during discovery")
    return _NativeHistorySource(
        harness=harness,
        session_id=session_id,
        size_bytes=source_metadata.st_size,
        updated_at_ns=source_metadata.st_mtime_ns,
        source_fingerprint=native_source_fingerprint(source_metadata),
    )


def _iter_native_session_sources(home: Path, *, fail_on_error: bool = False):
    yield from _iter_claude_session_sources(home, fail_on_error=fail_on_error)
    yield from _iter_codex_session_sources(home, fail_on_error=fail_on_error)


def _iter_claude_session_sources(home: Path, *, fail_on_error: bool = False):
    for path in (home / ".claude/projects").glob("*/*.jsonl"):
        source = _native_session_source(
            path,
            harness="claude-code",
            session_id=lambda metadata: _optional_text(metadata.get("sessionId"))
            or path.stem,
            source="claude jsonl",
            fail_on_error=fail_on_error,
        )
        if source is not None:
            yield source


def _iter_codex_session_sources(home: Path, *, fail_on_error: bool = False):
    for path in (home / ".codex/sessions").glob("**/*.jsonl"):
        source = _native_session_source(
            path,
            harness="codex",
            session_id=lambda metadata: _codex_session_id(path)
            or _optional_text(metadata.get("session_id")),
            source="codex jsonl",
            fail_on_error=fail_on_error,
        )
        if source is not None:
            yield source


def _native_session_source(
    path: Path,
    *,
    harness: str,
    session_id: Callable[[dict[str, Any]], str | None],
    source: str,
    fail_on_error: bool,
) -> _NativeSessionSource | None:
    if fail_on_error:
        with path.open(errors="replace") as stream:
            initial_metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(initial_metadata.st_mode):
                return None
            metadata = _jsonl_metadata(
                path,
                fail_on_error=True,
                stream=stream,
            )
            source_metadata = os.fstat(stream.fileno())
        path_metadata = path.stat()
        if not _same_source_snapshot(
            initial_metadata, source_metadata
        ) or not _same_source_snapshot(source_metadata, path_metadata):
            raise OSError("native source changed during discovery")
    elif not path.is_file():
        return None
    else:
        metadata = _jsonl_metadata(path)
    native_session_id = session_id(metadata)
    if not native_session_id:
        return None
    if not fail_on_error:
        source_metadata = path.stat()
    return _NativeSessionSource(
        harness=harness,
        session_id=native_session_id,
        size_bytes=source_metadata.st_size,
        updated_at_ns=source_metadata.st_mtime_ns,
        candidate=_candidate(
            harness=harness,
            session_id=native_session_id,
            cwd=_optional_text(metadata.get("cwd")),
            path=path,
            updated_at_ts=source_metadata.st_mtime,
            source=source,
        ),
    )


def _same_source_snapshot(left: os.stat_result, right: os.stat_result) -> bool:
    return (
        left.st_dev,
        left.st_ino,
        left.st_size,
        left.st_mtime_ns,
        left.st_ctime_ns,
    ) == (
        right.st_dev,
        right.st_ino,
        right.st_size,
        right.st_mtime_ns,
        right.st_ctime_ns,
    )


def _utc_timestamp(timestamp_ns: int) -> str:
    seconds, nanoseconds = divmod(timestamp_ns, 1_000_000_000)
    return (
        datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        + f".{nanoseconds:09d}Z"
    )


def _candidate(
    *,
    harness: str,
    session_id: str,
    cwd: str | None,
    path: Path,
    updated_at_ts: float,
    source: str,
) -> dict[str, Any]:
    label_root = Path(cwd).name if cwd else path.parent.parent.name
    short_id = session_id[:8]
    return {
        "harness": harness,
        "session_id": session_id,
        "label": f"{label_root or harness} · {short_id}",
        "cwd": cwd,
        "updated_at": datetime.fromtimestamp(updated_at_ts, timezone.utc).isoformat(),
        "updated_at_ts": updated_at_ts,
        "_path": str(path),
        "source": source,
        "path_hint": _path_hint(path),
        "native_resume": {
            "session_id": session_id,
            "label": f"{label_root or harness} · {short_id}",
        },
    }


def _claude_transcript_path(
    home: Path,
    *,
    cwd: str | None,
    native_session_id: str | None,
) -> Path | None:
    root = home / ".claude/projects"
    if native_session_id:
        matches = sorted(root.glob(f"*/{native_session_id}.jsonl"))
        if matches:
            return matches[-1]
    candidates = _discover_claude_sessions(home)
    if cwd:
        wanted = str(Path(cwd).expanduser())
        exact = [item for item in candidates if item.get("cwd") == wanted]
        candidates = exact or [
            item for item in candidates if _cwd_matches(item.get("cwd"), wanted)
        ]
    candidates.sort(key=lambda item: item.get("updated_at_ts") or 0, reverse=True)
    for item in candidates:
        path = item.get("_path")
        if path:
            return Path(str(path))
    return None


def _read_claude_transcript(path: Path, *, limit: int = 80) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    try:
        with path.open(errors="replace") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                messages.extend(_claude_transcript_messages(item))
    except OSError as exc:
        return {
            "source": "claude jsonl",
            "session_id": path.stem,
            "path_hint": _path_hint(path),
            "messages": [],
            "reason": str(exc),
        }
    safe_limit = max(1, min(int(limit or 80), 200))
    updated_at_ts = path.stat().st_mtime if path.exists() else None
    return {
        "source": "claude jsonl",
        "session_id": path.stem,
        "path_hint": _path_hint(path),
        "updated_at": (
            datetime.fromtimestamp(updated_at_ts, timezone.utc).isoformat()
            if updated_at_ts
            else None
        ),
        "messages": messages[-safe_limit:],
    }


def _read_codex_transcript(path: Path, *, limit: int = 80) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    session_id = _codex_session_id(path) or path.stem
    try:
        with path.open(errors="replace") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                messages.extend(_codex_transcript_messages(item, session_id=session_id))
    except OSError as exc:
        return {
            "source": "codex jsonl",
            "session_id": session_id,
            "path_hint": _path_hint(path),
            "messages": [],
            "reason": str(exc),
        }
    safe_limit = max(1, min(int(limit or 80), 200))
    updated_at_ts = path.stat().st_mtime if path.exists() else None
    return {
        "source": "codex jsonl",
        "session_id": session_id,
        "path_hint": _path_hint(path),
        "updated_at": (
            datetime.fromtimestamp(updated_at_ts, timezone.utc).isoformat()
            if updated_at_ts
            else None
        ),
        "messages": messages[-safe_limit:],
    }


def _claude_transcript_messages(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    item_type = str(item.get("type") or "")
    if item_type not in {"user", "assistant"}:
        return []
    message = item.get("message")
    if not isinstance(message, dict):
        return []
    role = str(message.get("role") or item_type)
    content = message.get("content")
    timestamp = _optional_text(item.get("timestamp"))
    uuid = _optional_text(item.get("uuid"))
    session_id = _optional_text(item.get("sessionId"))
    records: list[dict[str, Any]] = []
    if isinstance(content, str):
        if text := _clip_transcript_text(content):
            records.append(
                _native_transcript_message(
                    role="user" if role == "user" else "assistant",
                    text=text,
                    timestamp=timestamp,
                    uuid=uuid,
                    session_id=session_id,
                )
            )
        return records
    if not isinstance(content, list):
        return records
    text_parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = str(part.get("type") or "")
        if part_type == "text":
            if text := _clip_transcript_text(part.get("text")):
                text_parts.append(text)
            continue
        if part_type == "tool_use":
            if text_parts:
                records.append(
                    _native_transcript_message(
                        role="assistant",
                        text="\n\n".join(text_parts),
                        timestamp=timestamp,
                        uuid=uuid,
                        session_id=session_id,
                    )
                )
                text_parts = []
            records.append(
                _native_transcript_message(
                    role="tool_use",
                    text=_format_claude_tool_use(part),
                    timestamp=timestamp,
                    uuid=uuid,
                    session_id=session_id,
                    title=f"Tool: {_optional_text(part.get('name')) or 'action'}",
                )
            )
            continue
        if part_type == "tool_result":
            records.append(
                _native_transcript_message(
                    role="tool_result",
                    text=_format_claude_tool_result(part),
                    timestamp=timestamp,
                    uuid=uuid,
                    session_id=session_id,
                    title="Tool result",
                )
            )
            continue
    if text_parts:
        records.append(
            _native_transcript_message(
                role="user" if role == "user" else "assistant",
                text="\n\n".join(text_parts),
                timestamp=timestamp,
                uuid=uuid,
                session_id=session_id,
            )
        )
    return [record for record in records if record.get("text")]


def _codex_transcript_messages(
    item: Mapping[str, Any], *, session_id: str | None
) -> list[dict[str, Any]]:
    payload = _coerce_mapping(item.get("payload"))
    if item.get("type") != "response_item" or not payload:
        return []
    timestamp = _optional_text(item.get("timestamp"))
    payload_type = _optional_text(payload.get("type"))
    if payload_type == "message":
        role = _optional_text(payload.get("role")) or "message"
        if role in {"developer", "system"}:
            return []
        text = _content_text(payload.get("content"))
        if not text:
            return []
        return [
            _native_transcript_message(
                role="assistant" if role == "assistant" else "user",
                text=text,
                timestamp=timestamp,
                uuid=_optional_text(payload.get("id")),
                session_id=session_id,
            )
        ]
    if payload_type == "function_call":
        name = _optional_text(payload.get("name")) or "tool"
        return [
            _native_transcript_message(
                role="tool_use",
                text=_format_codex_function_call(payload),
                timestamp=timestamp,
                uuid=_optional_text(payload.get("call_id"))
                or _optional_text(payload.get("id")),
                session_id=session_id,
                title=f"Tool: {name}",
            )
        ]
    if payload_type == "function_call_output":
        return [
            _native_transcript_message(
                role="tool_result",
                text=_clip_transcript_text(payload.get("output")),
                timestamp=timestamp,
                uuid=_optional_text(payload.get("call_id"))
                or _optional_text(payload.get("id")),
                session_id=session_id,
                title="Tool result",
            )
        ]
    return []


def _native_transcript_message(
    *,
    role: str,
    text: str,
    timestamp: str | None,
    uuid: str | None,
    session_id: str | None,
    title: str | None = None,
) -> dict[str, Any]:
    return {
        "role": role,
        "title": title,
        "text": text,
        "created_at": timestamp,
        "uuid": uuid,
        "native_session_id": session_id,
    }


def _format_claude_tool_use(part: Mapping[str, Any]) -> str:
    name = _optional_text(part.get("name")) or "tool"
    tool_input = part.get("input")
    if isinstance(tool_input, dict):
        description = _optional_text(tool_input.get("description"))
        command = _optional_text(tool_input.get("command"))
        if command:
            body = f"```sh\n{command}\n```"
            return f"{description}\n\n{body}" if description else body
        return (
            _clip_transcript_text(json.dumps(tool_input, indent=2, sort_keys=True))
            or name
        )
    return _clip_transcript_text(tool_input) or name


def _format_codex_function_call(payload: Mapping[str, Any]) -> str:
    name = _optional_text(payload.get("name")) or "tool"
    arguments = payload.get("arguments")
    text = _clip_transcript_text(arguments)
    if not text:
        return name
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        command = _optional_text(parsed.get("cmd") or parsed.get("command"))
        if command:
            return f"```sh\n{command}\n```"
        return "```json\n" + json.dumps(parsed, indent=2, sort_keys=True) + "\n```"
    return text


def _format_claude_tool_result(part: Mapping[str, Any]) -> str:
    content = part.get("content")
    if isinstance(content, list):
        texts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                texts.append(str(item.get("text") or ""))
            else:
                texts.append(str(item))
        content = "\n".join(texts)
    prefix = "Error\n\n" if part.get("is_error") else ""
    return prefix + (_clip_transcript_text(content) or "")


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return _clip_transcript_text(content)
    if not isinstance(content, list):
        return ""
    texts: list[str] = []
    for part in content:
        if isinstance(part, str):
            texts.append(part)
            continue
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        if text is None:
            text = part.get("input_text") or part.get("output_text")
        if text is not None:
            texts.append(str(text))
    return _clip_transcript_text("\n\n".join(texts))


def _coerce_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        try:
            parsed = ast.literal_eval(value)
        except (SyntaxError, ValueError):
            return {}
    return parsed if isinstance(parsed, dict) else {}


def _clip_transcript_text(value: Any, *, max_chars: int = 12000) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "\n\n...[truncated]"


def _jsonl_metadata(
    path: Path,
    *,
    max_lines: int = 250,
    fail_on_error: bool = False,
    stream: Any | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    try:
        if stream is None:
            with path.open(errors="replace") as opened:
                return _jsonl_metadata(
                    path,
                    max_lines=max_lines,
                    fail_on_error=fail_on_error,
                    stream=opened,
                )
        for index, line in enumerate(stream):
            if index >= max_lines:
                break
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            _collect_metadata(item, metadata)
            if metadata.get("sessionId") and metadata.get("cwd"):
                break
    except OSError:
        if fail_on_error:
            raise
        return metadata
    return metadata


def _collect_metadata(item: Any, metadata: dict[str, Any]) -> None:
    if isinstance(item, dict):
        for key in ("sessionId", "session_id", "cwd", "timestamp", "lastUpdated"):
            if key in item and item[key] and key not in metadata:
                metadata[key] = item[key]
        for value in item.values():
            if isinstance(value, dict | list):
                _collect_metadata(value, metadata)
    elif isinstance(item, list):
        for value in item[:20]:
            _collect_metadata(value, metadata)


def _codex_session_id(path: Path) -> str | None:
    matches = re.findall(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        path.stem,
    )
    return matches[-1] if matches else None


def _timestamp_to_epoch(value: Any) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _cwd_matches(candidate: Any, wanted: str) -> bool:
    if not candidate:
        return False
    candidate_path = Path(str(candidate)).expanduser()
    wanted_path = Path(wanted).expanduser()
    try:
        candidate_path.relative_to(wanted_path)
        return True
    except ValueError:
        pass
    try:
        wanted_path.relative_to(candidate_path)
        return True
    except ValueError:
        pass
    candidate_text = str(candidate_path)
    wanted_text = str(wanted_path)
    return candidate_text.endswith(wanted_text) or wanted_text.endswith(candidate_text)


def _path_hint(path: Path) -> str:
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


# Handoff-seed delivery timing. The seed is typed into the harness once its
# startup output settles, instead of after a blind fixed delay at spawn (which
# raced the CLI's cold start and was frequently swallowed). "Settled" = the
# PTY has been quiet for _SEED_SETTLE_S after producing at least some output;
# if the CLI stays silent, deliver anyway _SEED_COLD_QUIET_S after attach so a
# genuinely quiet-but-ready REPL still gets seeded.
_SEED_SETTLE_S = 0.4
_SEED_COLD_QUIET_S = 1.5
_RECOVERY_UNAVAILABLE = (
    "Session cannot be resumed after the harness restart. "
    "Continue it in a new session."
)


# claude-code's ink renderer emits UI text word-by-word with cursor-position
# escapes between words, so a gate sentence never appears contiguously in the
# raw PTY stream. Strip escape sequences AND whitespace from both sides before
# substring-matching gate markers.
_TERMINAL_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;?]*[A-Za-z]"  # CSI sequences (colors, cursor moves)
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC sequences (titles)
    r"|\x1b[=>()][0-9A-Za-z]?"  # charset / keypad-mode selects
    r"|[\x00-\x08\x0b-\x1f\x7f]"  # other control bytes (keep \n via \s below)
)


def _normalize_gate_text(text: str) -> str:
    return re.sub(r"\s+", "", _TERMINAL_ESCAPE_RE.sub("", text))


@dataclass
class PendingSeed:
    """A queued handoff seed plus the startup-gate handling its harness needs
    (from the preset at session create). `gate_answered` flips once the gate
    has been typed at, so a redrawn marker is never answered twice."""

    text: str
    gate_markers: tuple[str, ...] = ()
    gate_answer: str = "1\n"
    gate_answered: bool = False


@dataclass
class HarnessDaemonState:
    host_id: str
    display_name: str
    kind: str
    registry: HarnessRegistry
    pty: PtySessionManager
    presets: dict[str, HarnessPreset]
    adapters: HarnessAdapterRegistry = field(default_factory=lambda: BUILTIN_ADAPTERS)
    auth: AuthFlowManager | None = None
    structured: StructuredSessionManager = field(
        default_factory=StructuredSessionManager
    )
    local_url: str | None = None
    tailscale_url: str | None = None
    central_url: str | None = None
    host_token: str | None = None
    api_token: str = ""
    # True when this daemon dials the hub instead of waiting to be dialled;
    # visible here so the registration payload can advertise which it is.
    relay: bool = False
    # Set after construction rather than passed in: HostUpdater takes the
    # state itself, to ask whether this host is idle enough to activate.
    # None whenever [update] is disabled, which is what makes the config
    # kill switch reach the host and not just the hub.
    updater: Any = None
    # Whether we have ever reached the hub since this process started. The
    # rollback watchdog reads it to decide whether a freshly activated
    # version can talk to the hub at all, so it must never be reset.
    registered_at_least_once: bool = False
    terminated_session_ids: set[str] = field(default_factory=set)
    worktrees_dir: Path = field(
        default_factory=lambda: Path.home() / ".drover" / "worktrees"
    )
    # Per-turn image attachments land here (never inside the session cwd or
    # its worktree, so user repos stay clean).
    attachments_dir: Path = field(
        default_factory=lambda: Path.home() / ".drover" / "attachments"
    )
    # Live sessions running in a per-session worktree, for cleanup at
    # finalize/terminate time. Lost on daemon restart, in which case the
    # worktree simply stays on disk (git worktree list still shows it).
    session_worktrees: dict[str, SessionWorktree] = field(default_factory=dict)
    # Handoff seeds ("initial_input") waiting to be typed into a PTY session
    # once its harness CLI has actually started. Keyed by session_id; consumed
    # (pop) by the terminal loop when the CLI's startup output settles. See
    # _create_session / _maybe_deliver_pending_seed for why this is deferred
    # rather than written with a fixed delay at spawn time.
    pending_initial_input: dict[str, PendingSeed] = field(default_factory=dict)
    recovery_locks: dict[str, threading.Lock] = field(default_factory=dict)
    recovery_locks_guard: threading.Lock = field(default_factory=threading.Lock)
    # run_harnessd() replaces this with EventPusher.push when a central URL
    # and token are configured; otherwise structured sessions still work
    # locally and events simply aren't pushed anywhere.
    push_event: Callable[[str, dict[str, Any]], None] = lambda session_id, event: None
    pusher: EventPusher | None = None
    # Startup reconciliation reads from the durable DuckDB ledger. Keep the
    # pass pending until it reaches the end successfully so a transient hub
    # outage is retried after the next successful heartbeat.
    event_reconciliation_pending: bool = True
    event_reconciliation_lock: threading.Lock = field(default_factory=threading.Lock)
    event_reconciliation_schedule_lock: threading.Lock = field(
        default_factory=threading.Lock
    )
    event_reconciliation_thread: threading.Thread | None = None
    provider_usage_probe: CodexUsageProbe | None = None
    claude_usage_probe: Any | None = None
    agy_usage_probe: Any | None = None
    advisory_content: "AdvisoryContentConfig | None" = None
    content_consent: DurableContentConsent | None = None
    model_catalog_service: ModelCatalogService | None = None
    model_catalog_service_lock: threading.Lock = field(default_factory=threading.Lock)
    # Constructed with the state so it can detect the enabled local providers,
    # but started only by run_harnessd after the listener has bound.
    provider_usage_cache: Any | None = field(default=None, init=False)
    # Git inspection can be slow on a NAS, so the lifecycle endpoint only
    # serves this asynchronously refreshed cache.
    lifecycle_worktree_inventory_cache: Any | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.auth is None:
            self.auth = AuthFlowManager(default_auth_adapters(adapters=self.adapters))
        if isinstance(self.structured, StructuredSessionManager):
            self.structured.adapters = self.adapters
        self.provider_usage_cache = ProviderUsageRefreshCache(self)
        self.lifecycle_worktree_inventory_cache = LifecycleWorktreeInventoryCache(self)

    def recovery_lock_for(self, session_id: str) -> threading.Lock:
        with self.recovery_locks_guard:
            return self.recovery_locks.setdefault(session_id, threading.Lock())

    def drive_adapter(self, name: str) -> HarnessAdapter | None:
        """The registered adapter for a preset, or None (shell, or unregistered)."""
        try:
            return self.adapters.resolve(name)
        except KeyError:
            return None

    def harness_contract(self, name: str) -> HarnessCapabilities:
        """What this host publishes, and therefore executes, for one preset.

        Launch gates read this, not the preset table, so a request can never
        reach a mode or operation the envelope did not advertise.
        """
        if name == "shell":
            # The daemon owns the generic terminal, outside the provider
            # adapter registry. It makes no structured-operation claims.
            return HarnessCapabilities(frozenset({"pty"}))
        adapter = self.drive_adapter(name)
        if adapter is None:
            return HarnessCapabilities(frozenset())
        return adapter.capabilities

    def capabilities(self) -> dict[str, Any]:
        harnesses = []
        for preset in self.presets.values():
            adapter = self.drive_adapter(preset.name)
            row = preset.as_json()
            # Commands may contain environment assignments, auth or prompt
            # arguments. Keep the legacy field, never publish the invocation.
            row["command"] = []
            row["display_name"] = (
                adapter.display_name
                if adapter is not None
                else SHELL_DISPLAY_NAME if preset.name == "shell" else preset.name
            )
            row["capabilities"] = capability_matrix(
                preset.name,
                self.harness_contract(preset.name),
                turn_preferences=bool(
                    adapter is not None and adapter.turn_preferences_mutable
                ),
            )
            harnesses.append(row)
        return validate_capabilities(
            {
                "host_id": self.host_id,
                "display_name": self.display_name,
                "kind": self.kind,
                "harnesses": harnesses,
                "lifecycle": {"worktree_inventory": 1},
            },
            self.host_id,
        )


def _bound_work_control_url(central_url: str | None) -> str | None:
    """Return a loopback control URL only for this daemon's local hub.

    A paired harness may register to a hub through this machine's Tailscale or
    LAN address.  A bound stdio worker must still call the control API through
    loopback: giving it the advertised address would turn a host-local bearer
    into a remotely routable capability.  We therefore translate only a
    literal IP that the current machine can bind, preserving its explicit
    port.  Names and non-local addresses stay unavailable rather than being
    guessed or routed remotely.
    """
    if not isinstance(central_url, str) or not central_url:
        return None
    try:
        parsed = urlsplit(central_url)
        port = parsed.port
        address = ipaddress.ip_address(parsed.hostname or "")
    except ValueError:
        return None
    if (
        parsed.scheme != "http"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or port is None
        or not 1 <= port <= 65535
    ):
        return None
    if address.is_loopback:
        return f"http://127.0.0.1:{port}"
    if not address_is_local(str(address)):
        return None
    return f"http://127.0.0.1:{port}"


def _bound_work_child_environment(
    state: "HarnessDaemonState",
    work_continuity: Any,
    *,
    require_control_route: bool = False,
) -> dict[str, str] | None:
    """Build the launch-only MCP environment for one signed worker binding.

    The caller has already authenticated the hub request and parsed the
    binding. A paired bearer is sufficient for initial launch metadata, but a
    restart requires the exact loopback control route as well.
    """
    if not state.host_token:
        return None
    environment = {
        "DROVER_MCP_TOKEN": state.host_token,
    }
    control_url = _bound_work_control_url(state.central_url)
    if (
        control_url is None
        or work_continuity.goal_id is None
        or work_continuity.item_number is None
    ):
        return None if require_control_route else environment
    environment.update(
        {
            "DROVER_WORK_CONTROL_URL": control_url,
            "DROVER_WORK_RUN_KEY": work_continuity.run_id.removeprefix("work-"),
            "DROVER_WORK_GOAL_ID": work_continuity.goal_id,
            "DROVER_WORK_ITEM_NUMBER": str(work_continuity.item_number),
        }
    )
    return environment


@dataclass
class _InFlightProviderProbe:
    """One provider read that may outlive the scheduler's wait budget."""

    detected: DetectedProvider
    thread: threading.Thread | None = None


class ProviderUsageRefreshCache:
    """Refresh local provider facts without putting probes on an HTTP thread.

    A probe is waited on serially, so normal refreshes do not compete for the
    local CLIs or credentials.  A misbehaving third-party probe cannot always
    be cancelled safely in Python, however, so a timed-out daemon worker is
    abandoned and the scheduler moves to the next provider.  The published
    value remains the previous successful observation in that case.
    """

    def __init__(
        self,
        state: HarnessDaemonState,
        *,
        interval_seconds: float = PROVIDER_USAGE_REFRESH_INTERVAL_SECONDS,
        probe_timeout_seconds: float = PROVIDER_USAGE_PROBE_TIMEOUT_SECONDS,
    ) -> None:
        self.state = state
        self.interval_seconds = interval_seconds
        self.probe_timeout_seconds = probe_timeout_seconds
        self._snapshots: dict[tuple[str, tuple[str, ...]], ProviderAccountSnapshot] = {}
        self._in_flight: dict[tuple[str, tuple[str, ...]], _InFlightProviderProbe] = {}
        self._cursor_authenticated = False
        self._cursor_account_label: str | None = None
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="drover-provider-usage-refresh",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def request_refresh(self) -> None:
        """Schedule, rather than perform, a caller-requested refresh."""
        self._wake.set()

    def refresh_once(self) -> None:
        """Refresh each currently detected provider, one at a time."""
        if not self._refresh_lock.acquire(blocking=False):
            return
        try:
            for detected in self._detected_provider_accounts(refresh_cursor_auth=True):
                self._refresh_provider(detected)
        finally:
            self._refresh_lock.release()

    def accounts(self) -> list[dict[str, Any]]:
        """Return immediately from cached observations or existing placeholder."""
        accounts: list[dict[str, Any]] = []
        for detected in self._detected_provider_accounts(refresh_cursor_auth=False):
            if detected.provider == "anthropic":
                detected = _with_claude_plan_label(detected, self.state.auth)
            with self._lock:
                snapshot = self._snapshots.get(_provider_cache_key(detected))
            if snapshot is None:
                # This is the existing inventory-shaped answer.  In
                # particular, do not introduce a new `pending` status for a
                # client that has not seen its first observation yet.
                accounts.append(
                    _unavailable_provider_json(detected, datetime.now(timezone.utc))
                )
            else:
                accounts.append(_provider_snapshot_json(snapshot, detected))
        return accounts

    def _detected_provider_accounts(
        self, *, refresh_cursor_auth: bool
    ) -> list[DetectedProvider]:
        """Return inventory records that have the account state needed here.

        Cursor's status command proves authentication and may provide its
        reviewed email identity, but does not report a subscription quota.
        Probe it only from the refresh worker: the HTTP projection remains
        cache-only, and an unauthenticated CLI is never presented as a
        provider account.
        """
        detected = detect_provider_accounts(self.state.capabilities())
        if not any(account.provider == "cursor" for account in detected):
            return detected
        if refresh_cursor_auth:
            try:
                status = self.state.auth.status("cursor")
                authenticated = status.get("state") == "authenticated"
                label = status.get("label") if authenticated else None
                cursor_account_label = label if isinstance(label, str) else None
            except KeyError:
                # A configured preset may outlive an adapter that is no longer
                # available on PATH. It cannot substantiate an account.
                authenticated = False
                cursor_account_label = None
            with self._lock:
                self._cursor_authenticated = authenticated
                self._cursor_account_label = cursor_account_label
        with self._lock:
            cursor_authenticated = self._cursor_authenticated
            cursor_account_label = self._cursor_account_label
        accounts: list[DetectedProvider] = []
        for account in detected:
            if account.provider != "cursor":
                accounts.append(account)
                continue
            if not cursor_authenticated:
                continue
            accounts.append(
                replace(
                    account,
                    account_label=(
                        cursor_account_label or "Cursor account (identity unavailable)"
                    ),
                )
            )
        return accounts

    def _refresh_provider(self, detected: DetectedProvider) -> None:
        key = _provider_cache_key(detected)
        with self._lock:
            in_flight = self._in_flight.get(key)
            if in_flight is not None and in_flight.thread is not None:
                if in_flight.thread.is_alive():
                    self._store_snapshot_locked(
                        key, _provider_probe_error_snapshot(detected, "timeout")
                    )
                    return
                self._in_flight.pop(key, None)

            in_flight = _InFlightProviderProbe(detected)
            worker = threading.Thread(
                target=self._read_and_publish,
                args=(key, in_flight),
                name=f"drover-provider-probe-{detected.provider}",
                daemon=True,
            )
            in_flight.thread = worker
            self._in_flight[key] = in_flight

        worker.start()
        worker.join(self.probe_timeout_seconds)
        if worker.is_alive():
            log.warning(
                "provider usage probe timed out for %s after %.1fs",
                detected.provider,
                self.probe_timeout_seconds,
            )
            with self._lock:
                self._store_snapshot_locked(
                    key, _provider_probe_error_snapshot(detected, "timeout")
                )

    def _read_and_publish(
        self,
        key: tuple[str, tuple[str, ...]],
        in_flight: _InFlightProviderProbe,
    ) -> None:
        try:
            snapshot = _read_provider_usage_snapshot(self.state, in_flight.detected)
        except Exception as exc:  # noqa: BLE001 - isolate one connector
            log.warning(
                "provider usage probe failed for %s: %s",
                in_flight.detected.provider,
                exc,
            )
            snapshot = _provider_probe_error_snapshot(
                in_flight.detected, "probe_failed"
            )
        with self._lock:
            self._store_snapshot_locked(key, snapshot)
            if self._in_flight.get(key) is in_flight:
                self._in_flight.pop(key, None)

    def _store_snapshot_locked(
        self,
        key: tuple[str, tuple[str, ...]],
        snapshot: ProviderAccountSnapshot,
    ) -> None:
        previous = self._snapshots.get(key)
        if _provider_probe_failed(snapshot) and previous is not None:
            # Match the hub's last-good projection: preserve useful quota
            # facts, carry their original observed_at, and surface the newest
            # connector failure on that card.
            self._snapshots[key] = replace(
                previous,
                status="stale",
                error_category=snapshot.error_category,
            )
        else:
            self._snapshots[key] = snapshot

    def _run(self) -> None:
        while not self._stop.is_set():
            self.refresh_once()
            self._wake.wait(self.interval_seconds)
            self._wake.clear()


@dataclass
class _InFlightWorktreeInventory:
    """One Git inventory run that may outlive the scheduler's wait budget."""

    thread: threading.Thread | None = None


class LifecycleWorktreeInventoryCache:
    """Refresh Git worktree facts without holding a relay request open."""

    def __init__(
        self,
        state: HarnessDaemonState,
        *,
        interval_seconds: float = LIFECYCLE_WORKTREE_INVENTORY_REFRESH_INTERVAL_SECONDS,
        run_timeout_seconds: float = LIFECYCLE_WORKTREE_INVENTORY_RUN_TIMEOUT_SECONDS,
    ) -> None:
        self.state = state
        self.interval_seconds = interval_seconds
        self.run_timeout_seconds = run_timeout_seconds
        self._snapshot: dict[str, Any] | None = None
        self._observed_at: str | None = None
        self._last_error: dict[str, str] | None = None
        self._in_flight: _InFlightWorktreeInventory | None = None
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="drover-lifecycle-worktree-inventory",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def refresh_once(self) -> None:
        """Start one bounded inventory, leaving any late worker un-reentered."""
        if not self._refresh_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                in_flight = self._in_flight
                if in_flight is not None and in_flight.thread is not None:
                    if in_flight.thread.is_alive():
                        return
                    self._in_flight = None
                in_flight = _InFlightWorktreeInventory()
                worker = threading.Thread(
                    target=self._read_and_publish,
                    args=(in_flight,),
                    name="drover-lifecycle-worktree-scan",
                    daemon=True,
                )
                in_flight.thread = worker
                self._in_flight = in_flight

            worker.start()
            worker.join(self.run_timeout_seconds)
            if worker.is_alive():
                log.warning(
                    "lifecycle worktree inventory timed out after %.1fs",
                    self.run_timeout_seconds,
                )
                with self._lock:
                    if self._in_flight is in_flight:
                        self._store_error_locked("inventory_timeout")
        finally:
            self._refresh_lock.release()

    def response(self) -> tuple[int, dict[str, Any]]:
        """Return the latest complete observation without waiting for Git."""
        with self._lock:
            if self._snapshot is None or self._observed_at is None:
                errors = [self._last_error] if self._last_error is not None else []
                return HTTPStatus.SERVICE_UNAVAILABLE, {"errors": errors}
            errors = list(self._snapshot.get("errors", []))
            if self._last_error is not None:
                errors.append(self._last_error)
            return HTTPStatus.OK, {
                "worktrees": list(self._snapshot["worktrees"]),
                "errors": errors,
                "observed_at": self._observed_at,
            }

    def _read_and_publish(self, in_flight: _InFlightWorktreeInventory) -> None:
        try:
            from drover.server.harness.lifecycle_inventory import worktree_inventory

            snapshot = worktree_inventory(
                self.state.registry.list_sessions(host_id=self.state.host_id),
                dict(self.state.session_worktrees),
            )
        except Exception:  # noqa: BLE001 - inventory must not take down harnessd
            log.warning("lifecycle worktree inventory failed", exc_info=True)
            with self._lock:
                self._store_error_locked("inventory_failed")
                if self._in_flight is in_flight:
                    self._in_flight = None
            return
        with self._lock:
            self._snapshot = snapshot
            self._observed_at = datetime.now(timezone.utc).isoformat()
            self._last_error = None
            if self._in_flight is in_flight:
                self._in_flight = None

    def _store_error_locked(self, reason: str) -> None:
        self._last_error = {"reason": reason}

    def _run(self) -> None:
        while not self._stop.is_set():
            self.refresh_once()
            self._wake.wait(self.interval_seconds)
            self._wake.clear()


class HarnessHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, server_address, RequestHandlerClass, state: HarnessDaemonState):
        super().__init__(server_address, RequestHandlerClass)
        self.state = state


class HarnessRequestHandler(BaseHTTPRequestHandler):
    server: HarnessHTTPServer

    def _model_catalog_service(self) -> ModelCatalogService:
        state = self.server.state
        with state.model_catalog_service_lock:
            if state.model_catalog_service is None:
                state.model_catalog_service = default_model_catalog_service(
                    state.host_id, state.presets, adapters=state.adapters
                )
            return state.model_catalog_service

    def _invalidate_model_catalog(self, harness: str) -> None:
        service = self.server.state.model_catalog_service
        if service is not None:
            service.invalidate(harness)

    def _authorized(self) -> bool:
        token = self.server.state.api_token
        if not token:
            return True  # auth off (warned at startup)
        authorization = self.headers.get("Authorization", "") or ""
        return authorization.startswith("Bearer ") and hmac.compare_digest(
            authorization.removeprefix("Bearer ").strip(), token
        )

    def _gate(self) -> bool:
        if self._authorized():
            return True
        self._write_json(
            {"error": "authentication required"}, status=HTTPStatus.UNAUTHORIZED
        )
        return False

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/healthz" and not self._gate():
            return
        if parsed.path.startswith("/sessions/") and parsed.path.endswith("/terminal"):
            self._attach_terminal(parsed.path)
            return
        if parsed.path == "/healthz":
            self._reconcile_exited_sessions()
            self._write_json(
                {
                    "ok": True,
                    "host_id": self.server.state.host_id,
                    "active_sessions": len(self.server.state.pty.list_sessions()),
                }
            )
            return
        if parsed.path == "/lifecycle/worktrees":
            cache = self.server.state.lifecycle_worktree_inventory_cache
            if cache is None:
                self._write_json(
                    {"errors": [{"reason": "inventory_unavailable"}]},
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                )
            else:
                status, payload = cache.response()
                self._write_json(payload, status=status)
            return
        if parsed.path == "/capabilities":
            self._write_json(self.server.state.capabilities())
            return
        if parsed.path == "/model-catalog":
            self._model_catalog(parsed.query)
            return
        if parsed.path == "/providers/usage":
            self._provider_usage(parsed.query)
            return
        if parsed.path == "/fs/list":
            self._fs_list(parsed.query)
            return
        if parsed.path == "/fs/complete":
            self._fs_complete(parsed.query)
            return
        if parsed.path == "/native-sessions":
            self._list_native_sessions(parsed.query)
            return
        auth_route = _parse_auth_route(parsed.path)
        if auth_route and auth_route[2] == "status":
            self._auth_status(auth_route[0])
            return
        if auth_route and auth_route[2] == "flow":
            self._auth_flow(auth_route[0], auth_route[1] or "")
            return
        if parsed.path.startswith("/sessions/") and parsed.path.endswith(
            "/native-transcript"
        ):
            session_id = (
                parsed.path.removeprefix("/sessions/")
                .removesuffix("/native-transcript")
                .strip("/")
            )
            self._get_native_transcript(session_id, parsed.query)
            return
        if parsed.path == "/sessions":
            self._list_sessions(parsed.query)
            return
        if parsed.path.startswith("/sessions/"):
            session_id = parsed.path.removeprefix("/sessions/").strip("/")
            self._get_session(session_id)
            return
        self._write_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/healthz" and not self._gate():
            return
        auth_route = _parse_auth_route(parsed.path)
        if auth_route and auth_route[2] == "start":
            self._auth_start(auth_route[0])
            return
        if auth_route and auth_route[2] == "cancel":
            self._auth_cancel(auth_route[0], auth_route[1] or "")
            return
        if auth_route and auth_route[2] == "input":
            self._auth_input(auth_route[0], auth_route[1] or "")
            return
        if parsed.path == "/drain":
            self._drain_for_handoff()
            return
        if parsed.path == "/fs/create":
            self._fs_create()
            return
        if parsed.path == "/fs/exists":
            self._fs_exists()
            return
        if parsed.path == "/advisory/content-bundle":
            self._advisory_content_bundle()
            return
        if parsed.path == "/advisory/content-version":
            self._advisory_content_version()
            return
        if parsed.path == "/advisory/content-consent":
            self._advisory_content_consent()
            return
        if parsed.path == "/sessions":
            self._create_session()
            return
        if parsed.path.startswith("/sessions/") and parsed.path.endswith("/recover"):
            session_id = (
                parsed.path.removeprefix("/sessions/")
                .removesuffix("/recover")
                .strip("/")
            )
            self._recover_structured_session(session_id)
            return
        if parsed.path.startswith("/sessions/") and parsed.path.endswith("/terminate"):
            session_id = (
                parsed.path.removeprefix("/sessions/")
                .removesuffix("/terminate")
                .strip("/")
            )
            self._terminate_session(session_id)
            return
        if parsed.path.startswith("/sessions/") and parsed.path.endswith("/turns"):
            session_id = (
                parsed.path.removeprefix("/sessions/").removesuffix("/turns").strip("/")
            )
            self._create_turn(session_id)
            return
        if parsed.path.startswith("/sessions/") and parsed.path.endswith("/permission"):
            session_id = (
                parsed.path.removeprefix("/sessions/")
                .removesuffix("/permission")
                .strip("/")
            )
            self._answer_permission(session_id)
            return
        if parsed.path.startswith("/sessions/") and parsed.path.endswith("/interrupt"):
            session_id = (
                parsed.path.removeprefix("/sessions/")
                .removesuffix("/interrupt")
                .strip("/")
            )
            self._interrupt_session(session_id)
            return
        if parsed.path.startswith("/sessions/") and parsed.path.endswith(
            "/expected-effect"
        ):
            session_id = (
                parsed.path.removeprefix("/sessions/")
                .removesuffix("/expected-effect")
                .strip("/")
            )
            self._verify_expected_effect(session_id)
            return
        self._write_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

    def _verify_expected_effect(self, session_id: str) -> None:
        """Attest a signed local-file reference inside its structured session cwd."""
        session = self._safe_get_session(session_id)
        if (
            session is None
            or session.mode != "structured"
            or session.handoff_mode != "work_coordinator"
        ):
            self._write_json(
                {"error": "unknown work-coordinator session"},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        body = self._read_json() or {}
        artifact = body.get("artifact")
        if not isinstance(artifact, str):
            self._write_json(
                {"error": "expected effect artifact is required"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        verification = _expected_effect_verification(session.cwd, artifact)
        self._write_json(
            {
                # Preserve the owner-facing boolean contract. Recovery reads
                # the additional verification field and never treats this
                # false value as evidence of absence by itself.
                "materialized": verification == "materialized",
                "verification": verification,
            }
        )

    def _fs_list(self, query: str) -> None:
        from drover.server.harness.folders import FolderError, list_folders

        if not self.server.state.api_token or not self._authorized():
            self._write_json({"error": "authentication required"}, status=401)
            return
        params = parse_qs(query)
        if (params.get("host_id") or [""])[-1] != self.server.state.host_id:
            self._write_json({"error": "host mismatch"}, status=403)
            return
        try:
            result = list_folders(
                (params.get("path") or [""])[-1],
                (params.get("filter") or [""])[-1],
                (params.get("cursor") or [""])[-1],
                int((params.get("limit") or ["100"])[-1]),
            )
        except ValueError:
            self._write_json({"error": "invalid_limit"}, status=400)
            return
        except FolderError as exc:
            self._write_json({"error": exc.code}, status=exc.status)
            return
        self._write_json(result)

    def _fs_create(self) -> None:
        from drover.server.harness.folders import FolderError, create_folder

        if not self.server.state.api_token or not self._authorized():
            self._write_json({"error": "authentication required"}, status=401)
            return
        body = self._read_json() or {}
        if body.get("host_id") != self.server.state.host_id:
            self._write_json({"error": "host mismatch"}, status=403)
            return
        try:
            result = create_folder(body.get("path"), body.get("name"))
        except FolderError as exc:
            self._write_json({"error": exc.code}, status=exc.status)
            return
        self._write_json(result, status=201)

    def _fs_complete(self, query: str) -> None:
        """Complete a working directory against this host's real filesystem.

        Deliberately unrestricted: a harness session on this host already runs
        with the host user's full read access, so completing anywhere they can
        read exposes no capability the caller does not already have. Confining
        it to ``$HOME`` would only make the field lie about what is reachable.
        """
        values = parse_qs(query).get("path") or [""]
        self._write_json(_complete_directories(values[-1]))

    def _fs_exists(self) -> None:
        body = self._read_json() or {}
        self._write_json({"exists": _directories_exist(body.get("paths"))})

    def _auth_status(self, harness: str) -> None:
        try:
            status = self.server.state.auth.status(harness)
        except KeyError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            return
        status["host_id"] = self.server.state.host_id
        if status.get("state") == "unavailable":
            status.setdefault(
                "error", status.get("detail") or f"auth is not supported for {harness}"
            )
            self._write_json(status, status=HTTPStatus.NOT_FOUND)
            return
        self._write_json(status)

    def _auth_start(self, harness: str) -> None:
        if self._read_json() is None:
            self._write_json({"error": "invalid JSON"}, status=HTTPStatus.BAD_REQUEST)
            return
        try:
            snapshot = self.server.state.auth.start(harness)
        except KeyError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            return
        except TerminalSignInRequired as exc:
            # Not a failure to report as one: the client is expected to open
            # a PTY session instead, so say which mode applies.
            self._write_json(
                {"error": str(exc), "harness": harness, "sign_in": "terminal"},
                status=HTTPStatus.CONFLICT,
            )
            return
        except AuthFlowLaunchError as exc:
            self._write_json(
                {"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR
            )
            return
        except RuntimeError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return
        snapshot["host_id"] = self.server.state.host_id
        self._invalidate_model_catalog(harness)
        self._write_json(snapshot)

    def _auth_flow(self, harness: str, flow_id: str) -> None:
        try:
            snapshot = self.server.state.auth.snapshot(harness, flow_id)
        except KeyError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            return
        snapshot["host_id"] = self.server.state.host_id
        if snapshot.get("state") == "authenticated":
            self._invalidate_model_catalog(harness)
        self._write_json(snapshot)

    def _auth_cancel(self, harness: str, flow_id: str) -> None:
        if self._read_json() is None:
            self._write_json({"error": "invalid JSON"}, status=HTTPStatus.BAD_REQUEST)
            return
        try:
            snapshot = self.server.state.auth.cancel(harness, flow_id)
        except KeyError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            return
        snapshot["host_id"] = self.server.state.host_id
        self._invalidate_model_catalog(harness)
        self._write_json(snapshot)

    def _auth_input(self, harness: str, flow_id: str) -> None:
        body = self._read_json()
        if body is None:
            self._write_json({"error": "invalid JSON"}, status=HTTPStatus.BAD_REQUEST)
            return
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            self._write_json(
                {"error": "text must be a non-empty string"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        if len(text) > _MAX_AUTH_INPUT_CHARS:
            self._write_json(
                {"error": "text is too long"}, status=HTTPStatus.BAD_REQUEST
            )
            return
        try:
            snapshot = self.server.state.auth.send_input(harness, flow_id, text)
        except KeyError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            return
        except AuthFlowInputError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            return
        snapshot["host_id"] = self.server.state.host_id
        self._invalidate_model_catalog(harness)
        self._write_json(snapshot)

    def _model_catalog(self, query: str) -> None:
        params = parse_qs(query, keep_blank_values=True)
        if set(params) - {"harness", "refresh"}:
            self._write_json(
                {"error": "invalid model catalog query"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        harness_values = params.get("harness", [])
        refresh_values = params.get("refresh", [])
        if (
            len(harness_values) != 1
            or not harness_values[0].strip()
            or len(refresh_values) > 1
            or (refresh_values and refresh_values[0] not in {"0", "1"})
        ):
            self._write_json(
                {"error": "invalid model catalog query"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        harness = harness_values[0]
        preset = self.server.state.presets.get(harness)
        if preset is None or not preset.enabled:
            self._write_json(
                {"error": f"unknown or disabled harness preset: {harness}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return

        envelope = self._model_catalog_service().read(
            harness, force=refresh_values == ["1"]
        )
        self._write_json(envelope.to_wire())

    def _provider_usage(self, _query: str) -> None:
        # This route had no refresh/force contract: query strings were ignored.
        # Keep that wire behavior while ensuring they cannot cause a probe on
        # the request thread.
        cache = self.server.state.provider_usage_cache
        accounts = cache.accounts() if cache is not None else []
        observed_at = max(
            (account["observed_at"] for account in accounts),
            default=datetime.now(timezone.utc).isoformat(),
        )
        self._write_json({"accounts": accounts, "observed_at": observed_at})

    def _advisory_content_bundle(self) -> None:
        if not self.server.state.api_token or not self._authorized():
            self._write_json(
                {"error": "authentication required"},
                status=HTTPStatus.UNAUTHORIZED,
            )
            return
        config = self.server.state.advisory_content
        live_consent = self.server.state.content_consent
        enabled = (
            live_consent.snapshot()["enabled"]
            if live_consent is not None
            else bool(config is not None and config.enabled)
        )
        if config is None or not enabled:
            self._write_json(
                {"error": "content analysis is disabled"},
                status=HTTPStatus.FORBIDDEN,
            )
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            content_length = -1
        if content_length < 0:
            self._write_json(
                {"error": "invalid Content-Length"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        if content_length > MAX_ADVISORY_BUNDLE_REQUEST_BYTES:
            self._write_json(
                {"error": "content bundle request exceeds byte limit"},
                status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
            return
        body = self._read_json()
        if body is None or set(body) != {"target_ids"}:
            self._write_json(
                {"error": "request must contain only target_ids"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        target_ids = body.get("target_ids")
        if not _valid_content_target_ids(target_ids):
            self._write_json(
                {"error": "target_ids must be a non-empty list of unique IDs"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        from drover.server.advisory.content_targets import (
            ContentTarget,
            ContentTargetError,
            build_content_bundle,
        )

        configured: dict[str, ContentTarget] = {}
        for configured_path in config.targets:
            target = ContentTarget(Path(configured_path))
            if target.target_id in configured:
                self._write_json(
                    {"error": "configured advisory target IDs must be unique"},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return
            configured[target.target_id] = target
        if any(target_id not in configured for target_id in target_ids):
            self._write_json(
                {"error": "unknown advisory content target ID"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        bundle = None
        payload = None
        selected = [configured[target_id] for target_id in target_ids]
        try:
            bundle = build_content_bundle(
                selected,
                allowed_roots=config.allowed_roots,
                host_id=self.server.state.host_id,
                max_file_bytes=config.max_file_bytes,
                max_bundle_bytes=config.max_bundle_bytes,
            )
            payload = {
                "bundle_hash": bundle.bundle_hash,
                "created_at": bundle.created_at.isoformat(),
                "targets": [
                    {
                        "target_id": target.target_id,
                        "content_hash": target.content_hash,
                        "redacted_content": target.redacted_content,
                    }
                    for target in bundle.targets
                ],
            }
            self._write_json(payload, headers={"Cache-Control": "no-store"})
        except ContentTargetError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        finally:
            # Content is intentionally scoped to this request. Explicitly sever
            # the largest references as soon as serialization has completed.
            selected.clear()
            bundle = None
            payload = None

    def _advisory_content_version(self) -> None:
        """Return only redacted target hashes behind the live consent epoch."""

        if not self.server.state.api_token or not self._authorized():
            self._write_json(
                {"error": "authentication required"},
                status=HTTPStatus.UNAUTHORIZED,
            )
            return
        config = self.server.state.advisory_content
        live_consent = self.server.state.content_consent
        snapshot = live_consent.snapshot() if live_consent is not None else None
        if (
            config is None
            or snapshot is None
            or not snapshot["enabled"]
            or int(snapshot["epoch"]) <= 0
        ):
            self._write_json(
                {"error": "content analysis is disabled"},
                status=HTTPStatus.FORBIDDEN,
            )
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            content_length = -1
        if content_length < 0:
            self._write_json(
                {"error": "invalid Content-Length"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        if content_length > MAX_ADVISORY_BUNDLE_REQUEST_BYTES:
            self._write_json(
                {"error": "content version request exceeds byte limit"},
                status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
            return
        body = self._read_json()
        if body is None or set(body) != {"target_ids"}:
            self._write_json(
                {"error": "request must contain only target_ids"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        target_ids = body.get("target_ids")
        if not _valid_content_target_ids(target_ids):
            self._write_json(
                {"error": "target_ids must be a non-empty list of unique IDs"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        from drover.server.advisory.content_targets import (
            ContentTarget,
            ContentTargetError,
            build_content_version,
        )

        configured: dict[str, ContentTarget] = {}
        for configured_path in config.targets:
            target = ContentTarget(Path(configured_path))
            if target.target_id in configured:
                self._write_json(
                    {"error": "configured advisory target IDs must be unique"},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return
            configured[target.target_id] = target
        if any(target_id not in configured for target_id in target_ids):
            self._write_json(
                {"error": "unknown advisory content target ID"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        selected = [configured[target_id] for target_id in target_ids]
        version = None
        payload = None
        try:
            version = build_content_version(
                selected,
                allowed_roots=config.allowed_roots,
                host_id=self.server.state.host_id,
                max_file_bytes=config.max_file_bytes,
                max_bundle_bytes=config.max_bundle_bytes,
            )
            payload = {
                "bundle_hash": version.bundle_hash,
                "targets": [
                    {
                        "target_id": target.target_id,
                        "content_hash": target.content_hash,
                    }
                    for target in version.targets
                ],
            }
            self._write_json(payload, headers={"Cache-Control": "no-store"})
        except ContentTargetError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        finally:
            selected.clear()
            version = None
            payload = None

    def _advisory_content_consent(self) -> None:
        # Unlike the daemon's ordinary endpoints, auth-off mode is never
        # accepted for consent mutation: an empty token is fail-closed.
        if not self.server.state.api_token or not self._authorized():
            self._write_json(
                {"error": "authentication required"},
                status=HTTPStatus.UNAUTHORIZED,
            )
            return
        body = self._read_json()
        if body is None or set(body) != {"enabled", "epoch"}:
            self._write_json(
                {"error": "request must contain only enabled and epoch"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        consent = self.server.state.content_consent
        if consent is None:
            self._write_json(
                {"error": "content consent storage is unavailable"},
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        try:
            applied = consent.apply(enabled=body["enabled"], epoch=body["epoch"])
        except ValueError as exc:
            error = str(exc)
            response: dict[str, Any] = {"error": error}
            if error == "stale consent epoch":
                current = consent.snapshot()
                # Older daemons only returned ``error``.  Keep it for them,
                # while giving newer central controllers the durable epoch
                # needed to issue one strictly newer reconciliation write.
                response.update(
                    code="stale_consent_epoch",
                    current_epoch=current["epoch"],
                    current_enabled=current["enabled"],
                )
            self._write_json(response, status=HTTPStatus.CONFLICT)
            return
        self._write_json(applied)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/healthz" and not self._gate():
            return
        if parsed.path.startswith("/sessions/"):
            session_id = parsed.path.removeprefix("/sessions/").strip("/")
            self._terminate_session(session_id)
            return
        self._write_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._write_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        return

    def _drain_for_handoff(self) -> None:
        """Fence launches/turns before the operator stops Python for export."""
        if not self.server.state.host_token:
            self._write_json({"error": "authentication required"}, status=401)
            return
        body = self._read_json() or {}
        if body.get("cancel") is True:
            self.server.state.structured.end_drain()
            self._write_json({"draining": False})
            return
        timeout = body.get("timeout", 300)
        if type(timeout) not in (int, float) or not 0 <= timeout <= 300:
            self._write_json({"error": "invalid drain timeout"}, status=400)
            return
        self.server.state.structured.begin_drain(600)
        # Closing terminals is explicit in the drain operation. Codex turns
        # finish naturally, while the drain gate refuses new work.
        self.server.state.pty.close_all()
        deadline = time.monotonic() + timeout
        while True:
            busy = [
                sid
                for sid in self.server.state.structured.session_ids()
                if self.server.state.structured.is_busy(sid)
            ]
            if not busy:
                self._write_json({"draining": True, "quiescent": True})
                return
            if time.monotonic() >= deadline:
                self._write_json(
                    {"draining": True, "quiescent": False, "busy": busy}, status=409
                )
                return
            time.sleep(0.1)

    def _create_session(self) -> None:
        manager = getattr(
            getattr(getattr(self, "server", None), "state", None), "structured", None
        )
        if callable(getattr(manager, "is_draining", None)) and manager.is_draining():
            self._write_json({"error": "harness is draining"}, status=503)
            return
        body = self._read_json()
        if body is None:
            self._write_json(
                {"error": "request body must be valid JSON"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            # Keep ordinary launch validation independent of server state. Some
            # staging/security paths deliberately exercise this method with a
            # minimal handler before a server is attached.
            factory_observer = (
                parse_factory_observer_launch(body, host_id=self.server.state.host_id)
                if "factory_observer" in body
                else None
            )
            work_continuity, body = parse_unverified_work_coordinator_continuity(body)
        except FactoryObserverRequestError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return
        if factory_observer is not None:
            factory_launch, body = factory_observer
        else:
            factory_launch = None
        if work_continuity is not None and factory_launch is not None:
            self._write_json(
                {"error": "work continuity cannot use factory observer"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        if work_continuity is not None:
            body["_work_coordinator_continuity"] = work_continuity
        from drover.server.staging_credentials import is_staging

        if is_staging() and (
            body.get("mode") != "structured"
            or body.get("harness") not in {"claude-code", "codex"}
            or body.get("command") is not None
        ):
            self._write_json(
                {"error": "staging requires a supported structured runtime command"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        # Idempotency gate, before anything is spawned (drover#268). A caller
        # whose create timed out cannot otherwise tell whether it was served,
        # and retrying blind puts a second live agent on the same working
        # tree. The registry dedupes too, but only after a process exists --
        # this has to come first or the retry costs a process either way.
        client_session_id = _optional_text(body.get("client_session_id"))
        if client_session_id:
            existing = self.server.state.registry.session_by_client_id(
                client_session_id
            )
            if existing is not None:
                response = {
                    "session_id": existing.session_id,
                    "host_id": existing.host_id,
                    "harness": existing.harness,
                    "status": existing.status,
                    "client_session_id": client_session_id,
                    "deduplicated": True,
                }
                if factory_launch is not None:
                    response["factory_observer"] = factory_launch.wire_projection(
                        status=existing.status,
                        worktree=(
                            {
                                "path": existing.cwd,
                                "branch": f"drover/{existing.session_id}",
                            }
                            if existing.cwd
                            else None
                        ),
                    )
                self._write_json(response, status=HTTPStatus.OK)
                return

        mode = str(body.get("mode") or "pty")
        if mode == "structured":
            self._create_structured_session(body)
            return
        harness = str(body.get("harness") or "shell")
        preset = self.server.state.presets.get(harness)
        if preset is None:
            self._write_json(
                {"error": f"unknown harness preset: {harness}"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        if not preset.enabled:
            self._write_json(
                {"error": f"harness preset is not enabled yet: {harness}"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        # A terminal is a launch mode like any other: an enabled preset is not
        # terminal-launchable unless this host advertises `pty` for it.
        contract = self.server.state.harness_contract(harness)
        if "pty" not in contract.launch_modes:
            self._write_json(
                {"error": f"{harness} does not support pty launch"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        native_resume = body.get("native_resume")
        native_session_id = _native_session_id(native_resume)
        if native_resume and not contract.native_resume:
            self._write_json(
                {"error": f"{harness} does not support native_resume"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        if native_resume and native_session_id is None:
            self._write_json(
                {"error": "native_resume requires a session_id"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        cwd = body.get("cwd")
        if cwd is not None and not Path(str(cwd)).expanduser().is_dir():
            self._write_json(
                {"error": f"cwd does not exist: {cwd}"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        command = body.get("command")
        if not command:
            adapter = self.server.state.drive_adapter(harness)
            # Without an adapter this is the daemon's own terminal (shell),
            # which the contract above already limited to a plain command.
            command = (
                list(preset.command)
                if adapter is None
                else adapter.build_command(
                    LaunchRequest(
                        cwd=str(cwd) if cwd is not None else None,
                        command=preset.command,
                        native_session_id=native_session_id,
                    )
                )
            )
        session_id = f"harness-{uuid4()}"
        registry_created = False
        try:
            session = self.server.state.registry.create_session(
                host_id=self.server.state.host_id,
                harness=harness,
                command=_command_label(command),
                session_id=session_id,
                repo_owner=body.get("repo_owner"),
                repo_name=body.get("repo_name"),
                branch=body.get("branch"),
                cwd=str(cwd) if cwd is not None else None,
                status="starting",
                started_at=datetime.now(timezone.utc),
                native_session_id=native_session_id,
                native_resume_label=_native_resume_label(native_resume),
                source_session_id=_optional_text(body.get("source_session_id")),
                handoff_mode=_optional_text(body.get("handoff_mode")),
                client_session_id=client_session_id,
                parent_session_id=_optional_text(body.get("parent_session_id")),
            )
            session_id = session.session_id
            registry_created = True
        except Exception:
            registry_created = False
        try:
            pty_session = self.server.state.pty.start(
                session_id=session_id,
                command=command,
                cwd=cwd,
                rows=int(body.get("rows") or 24),
                cols=int(body.get("cols") or 80),
            )
        except Exception as exc:
            if registry_created:
                self._safe_update_session_status(
                    session_id,
                    "errored",
                    last_error=str(exc),
                    ended_at=datetime.now(timezone.utc),
                )
            self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        self._safe_update_session_status(
            session_id,
            "running",
        )
        self._safe_append_event(
            session_id=session_id,
            event_type="session.started",
            payload={"pid": pty_session.pid, "command": list(pty_session.command)},
        )
        initial_input = body.get("initial_input")
        if initial_input:
            # Don't type the handoff seed here: the harness CLI has only just
            # been spawned and isn't reading its stdin yet, so a fixed-delay
            # write races its cold start and is usually lost. Queue it instead;
            # the terminal loop types it once the CLI's startup output settles
            # (answering the preset's startup gate first, if one appears).
            self.server.state.pending_initial_input[session_id] = PendingSeed(
                text=str(initial_input),
                gate_markers=preset.startup_gate_markers,
                gate_answer=preset.startup_gate_answer,
            )
        self._write_json(
            {
                "session_id": session_id,
                "host_id": self.server.state.host_id,
                "harness": harness,
                "status": "running",
                "pid": pty_session.pid,
                "registry_synced": registry_created,
            },
            status=HTTPStatus.CREATED,
        )

    def _maybe_deliver_pending_seed(
        self,
        session_id: str,
        *,
        attach_ts: float,
        last_output_ts: float | None,
        recent_output: str = "",
    ) -> None:
        """Type a queued handoff seed into the PTY once the harness CLI looks
        ready — i.e. its startup output has been quiet for _SEED_SETTLE_S, or
        (if it produced nothing) _SEED_COLD_QUIET_S have passed since attach.

        If the settled output is the harness's startup gate (claude-code's
        trust-folder prompt on an untrusted cwd), typing the seed now would
        answer the gate with garbage and discard the context — so the gate is
        answered instead, and delivery waits for the next settle once the REPL
        behind it has drawn.

        Called each terminal-loop iteration. The seed is claimed with an atomic
        ``pop`` so that exactly one delivery happens even if several clients
        attach to the same session.
        """
        pending = self.server.state.pending_initial_input.get(session_id)
        if pending is None:
            return
        now = monotonic()
        if last_output_ts is not None:
            ready = (now - last_output_ts) >= _SEED_SETTLE_S
        else:
            ready = (now - attach_ts) >= _SEED_COLD_QUIET_S
        if not ready:
            return
        watched = _normalize_gate_text(recent_output) if pending.gate_markers else ""
        if (
            pending.gate_markers
            and not pending.gate_answered
            and any(
                _normalize_gate_text(marker) in watched
                for marker in pending.gate_markers
            )
        ):
            pending.gate_answered = True
            try:
                self.server.state.pty.write(session_id, pending.gate_answer)
            except Exception:
                pass
            return
        seed = self.server.state.pending_initial_input.pop(session_id, None)
        if seed is None:
            return
        try:
            # Type as a keyboard would: Enter is CR, not LF. Raw-mode ink
            # inputs (claude-code) never submit on "\n" — the seed would sit
            # unsent in the input box — while canonical-mode shells map CR
            # back to NL via icrnl, so "\r" submits everywhere.
            self.server.state.pty.write(session_id, seed.text.replace("\n", "\r"))
        except Exception:
            return
        self._safe_append_event(
            session_id=session_id,
            event_type="terminal.initial_input",
            payload={
                "byte_count": len(seed.text.encode("utf-8")),
                "text": _redact_terminal_text(seed.text),
            },
            normalized_type="handoff_marker",
            normalized_source="inferred_terminal",
            content_preview=_redact_terminal_text(seed.text),
        )

    def _live_handoff_session(self, source_session_id: str | None, harness: str):
        """A live session this host already made for that source, if any.

        Only for handoffs: an ordinary launch carries no source, and two
        launches into the same directory are a thing a user can legitimately
        want. A handoff is different -- it names the session it continues, and
        continuing one session twice into two agents is never the intent.

        Bounded to sessions the daemon still considers live. A finished
        handoff should not stop the user starting another one later from the
        same source.
        """

        if not source_session_id:
            return None
        try:
            sessions = self.server.state.registry.list_sessions(
                host_id=self.server.state.host_id
            )
        except Exception:  # noqa: BLE001 - dedupe is best effort, never fatal
            return None
        for session in sessions:
            if (
                session.source_session_id == source_session_id
                and session.harness == harness
                and session.status in {"starting", "running"}
                and self.server.state.structured.has(session.session_id)
            ):
                return session
        return None

    def _create_structured_session(self, body: dict[str, Any]) -> None:
        # Already gated in `_create_session`; re-read so this stays correct if
        # it is ever called directly.
        client_session_id = _optional_text(body.get("client_session_id"))
        factory_launch = body.get("_factory_observer_launch")
        work_continuity = body.get("_work_coordinator_continuity")
        harness = str(body.get("harness") or "")
        owner_bearer = body.get("continuity_owner_bearer")
        if owner_bearer is not None and (
            body.get("handoff_mode") != "drover_native_continuity_owner"
            or not isinstance(owner_bearer, str)
            or not owner_bearer
        ):
            self._write_json(
                {"error": "invalid native continuity owner credential"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            adapter = self.server.state.adapters.resolve(
                harness, operation="structured"
            )
        except (KeyError, UnsupportedHarnessOperation):
            self._write_json(
                {"error": f"harness has no structured driver: {harness}"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        # Every optional operation the request asks for is checked against the
        # adapter's declaration here, before a worktree, registry row or
        # provider process exists.
        native_resume = body.get("native_resume")
        native_session_id = _native_session_id(native_resume)
        refusal = _unsupported_request(
            adapter,
            native_resume=bool(native_resume),
            preferences=(
                body.get("model") is not None or body.get("thinking_effort") is not None
            ),
            images=body.get("images"),
        )
        if refusal is None and native_resume and native_session_id is None:
            refusal = "native_resume requires a session_id"
        if refusal is not None:
            self._write_json({"error": refusal}, status=HTTPStatus.BAD_REQUEST)
            return
        cwd = body.get("cwd")
        worktrees_dir = self.server.state.worktrees_dir
        from drover.server.staging_credentials import is_staging, staging_session_paths

        if is_staging():
            # Check the original request before command preparation, Git, or
            # registry writes. A worktree must never launder a personal cwd
            # into a directory that appears staging-owned after the fact.
            try:
                cwd, worktrees_dir = staging_session_paths(cwd)
            except ValueError as exc:
                self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
        if cwd is not None and not Path(str(cwd)).expanduser().is_dir():
            self._write_json(
                {"error": f"cwd does not exist: {cwd}"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        permission_mode = str(body.get("permission_mode") or "auto")
        if permission_mode == "ask":
            self._write_json(
                {
                    "error": "permission_mode 'ask' is not supported yet "
                    "(approval surfacing is a follow-up); use 'auto'"
                },
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        if permission_mode != "auto":
            self._write_json(
                {"error": f"unknown permission_mode: {permission_mode}"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        model = _optional_identifier(body.get("model"))
        thinking_effort = _optional_identifier(body.get("thinking_effort"))
        if model is not None or thinking_effort is not None:
            try:
                self._model_catalog_service().validate(harness, model, thinking_effort)
            except CatalogSelectionError as exc:
                self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
        command = body.get("command")
        if command is None:
            try:
                command = adapter.default_command()
            except (ValueError, OSError) as exc:
                # A staging host builds its command from an explicit key file
                # and refuses to launch without it. That has to reach the
                # caller as a reason: letting it escape kills the connection
                # mid-response, so the hub reports a bare 502 and the only
                # explanation is a traceback in the daemon's log.
                #
                # Both families, because `read_api_key` reaches the file
                # through os.open: a key that is not in place yet raises
                # FileNotFoundError and one the user cannot read raises
                # PermissionError. Only the wrong-mode check is a ValueError,
                # and "not there yet" is the likeliest of the three.
                self._write_json(
                    {"error": f"harness command unavailable: {exc}"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
        if command is not None:
            command = adapter.apply_preferences(list(command), model, thinking_effort)
        if factory_launch is not None:
            command = factory_observer_command(harness, list(command))
        label_source = command
        # A handoff already carries its own idempotency key: the session it
        # came from. The hub stops waiting for a create after
        # CREATE_SESSION_TIMEOUT_S and cannot tell a slow success from a
        # failure, so the honest advice to a user is to check rather than
        # retry -- but a retry still has to be survivable. One handoff means
        # one session, so a repeat for a source that already has a live
        # session here adopts it instead of starting a second agent in the
        # same repository.
        existing = self._live_handoff_session(
            _optional_text(body.get("source_session_id")), harness
        )
        if existing is not None:
            self._write_json(
                {
                    "session_id": existing.session_id,
                    "host_id": self.server.state.host_id,
                    "harness": harness,
                    "status": existing.status,
                    "mode": "structured",
                    "model": existing.model,
                    "thinking_effort": existing.thinking_effort,
                    # Named so the caller can tell "made you one" from "you
                    # already had one", rather than inferring it from ids.
                    "deduplicated": True,
                },
                status=HTTPStatus.OK,
            )
            return
        session_id = f"harness-{uuid4()}"

        session_cwd = str(cwd) if cwd is not None else None
        session_worktree: SessionWorktree | None = None
        if adapter.capabilities.worktree:
            policy = adapter.worktree_policy()
            if policy != "isolate_if_git":
                self._write_json(
                    {"error": f"unsupported worktree policy for {harness}: {policy}"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
        if (
            adapter.capabilities.worktree or factory_launch is not None
        ) and session_cwd is not None:
            # Factory always requires isolation, including approval-capable
            # adapters. Full-auto harnesses also isolate Git repositories; the
            # worktree is the only thing standing between the session and the
            # user's checkout. A directory that cannot host one (no repo, no
            # commits) returns None; only non-Factory launches may run in place.
            # A failure raises and must never be downgraded into that fallback.
            try:
                session_worktree = create_session_worktree(
                    session_cwd, session_id, worktrees_dir
                )
            except WorktreeIsolationUnavailable as exc:
                log.warning(
                    "refusing %s session: worktree isolation unavailable in %s: %s",
                    harness,
                    session_cwd,
                    exc,
                )
                self._write_json(
                    {
                        "error": (
                            f"worktree isolation unavailable for {harness}: {exc}. "
                            "Refusing to run the session in the requested "
                            "directory. Retry, or reduce accumulated worktrees."
                        )
                    },
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return
            if session_worktree is not None:
                session_cwd = session_worktree.path
        if factory_launch is not None and session_worktree is None:
            self._write_json(
                {"error": "factory observer launch requires an isolated Git worktree"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        registry_created = False
        try:
            session = self.server.state.registry.create_session(
                host_id=self.server.state.host_id,
                harness=harness,
                command=_command_label(label_source) if label_source else harness,
                session_id=session_id,
                repo_owner=body.get("repo_owner"),
                repo_name=body.get("repo_name"),
                branch=body.get("branch"),
                cwd=session_cwd,
                status="starting",
                started_at=datetime.now(timezone.utc),
                source_session_id=(
                    work_continuity.source_session_id
                    if work_continuity is not None
                    else _optional_text(body.get("source_session_id"))
                ),
                handoff_mode=(
                    "work_coordinator"
                    if work_continuity is not None
                    else _optional_text(body.get("handoff_mode"))
                ),
                native_session_id=native_session_id,
                native_resume_label=_native_resume_label(native_resume),
                mode="structured",
                permission_mode=permission_mode,
                model=model,
                thinking_effort=thinking_effort,
                client_session_id=client_session_id,
                parent_session_id=_optional_text(body.get("parent_session_id")),
            )
            session_id = session.session_id
            registry_created = True
            # The host records only the signed session binding. The hub is the
            # sole authority that initializes and writes the continuity ledger.
        except Exception as exc:
            # A coordinator launch cannot continue without its signed durable
            # binding. Never turn a failed binding/session write into an
            # untracked running worker.
            if work_continuity is not None:
                self._write_json(
                    {"error": f"work continuity initialization failed: {exc}"},
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return
            registry_created = False
        if session_worktree is not None:
            self.server.state.session_worktrees[session_id] = session_worktree

        # Write the "running" status and session.started event BEFORE the
        # driver starts: once structured.start() returns, the driver's pump
        # thread may already be emitting messages, and each registry write
        # opens its own DuckDB connection -- concurrent writers to the same
        # session row raise TransactionException. At this point no pump
        # thread exists yet, so these writes cannot race the manager's
        # emit() path. If start() raises, the except handler below still
        # overwrites the status with "errored".
        self._safe_update_session_status(session_id, "running")
        started_payload: dict[str, Any] = {
            "command": command or [],
            "mode": "structured",
        }
        if model is not None:
            started_payload["model"] = model
        if thinking_effort is not None:
            started_payload["thinking_effort"] = thinking_effort
        if session_worktree is not None:
            started_payload["worktree"] = {
                "path": session_worktree.path,
                "branch": session_worktree.branch,
                "repo_root": session_worktree.repo_root,
            }
        child_environment: dict[str, str] = {}
        bound_work_mcp_state: str | None = None
        if owner_bearer is not None:
            # Native owner tools use the normal MCP client, which reads
            # DROVER_MCP_TOKEN.  Keep the explicit owner name for the prompt,
            # and give that client the same launch-only, route-limited bearer.
            # It is never persisted and cannot authorize work-item routes.
            child_environment["DROVER_CONTINUITY_OWNER_BEARER"] = owner_bearer
            child_environment["DROVER_MCP_TOKEN"] = owner_bearer
        elif work_continuity is not None:
            # A coordinator worker may use the already-paired host identity
            # through a bound stdio MCP bridge. This
            # is launch-only: the bearer is not persisted in the registry,
            # continuity ledger, prompt, or hub request payload. Ordinary
            # sessions never receive it here.
            work_environment = _bound_work_child_environment(
                self.server.state, work_continuity
            )
            if work_environment is not None:
                child_environment.update(work_environment)
                bound_work_mcp_state = (
                    "configured"
                    if "DROVER_WORK_CONTROL_URL" in work_environment
                    else "unavailable"
                )
            else:
                bound_work_mcp_state = "unavailable"
        if bound_work_mcp_state is not None:
            # The launch record is deliberately secretless: it distinguishes
            # an absent per-worker MCP registration from a later Codex/MCP
            # child failure without persisting the bearer, route, or binding.
            started_payload["bound_work_mcp"] = bound_work_mcp_state
        self._safe_append_event(
            session_id=session_id,
            event_type="session.started",
            payload=started_payload,
            seq=0,
        )
        try:
            self.server.state.structured.start(
                session_id,
                harness=harness,
                cwd=session_cwd,
                command=command,
                registry=self.server.state.registry,
                on_message=self.server.state.push_event,
                finalize=self._finalize_structured_session,
                native_session_id=native_session_id,
                environment=child_environment or None,
            )
        except Exception as exc:
            if registry_created:
                self._safe_update_session_status(
                    session_id,
                    "errored",
                    last_error=str(exc),
                    ended_at=datetime.now(timezone.utc),
                )
            self._cleanup_session_worktree(session_id)
            self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        prompt = body.get("prompt")
        prompt_text = prompt.strip() if isinstance(prompt, str) else ""
        if work_continuity is not None and session_cwd is not None:
            # The daemon may replace the requested checkout with a fresh
            # isolated worktree.  Tell the coordinator worker the resolved
            # path that is already bound to its signed session, rather than
            # making it infer an assignment from a local-candidate map.  This
            # is path metadata only; no credential or expected-effect value is
            # exposed in the prompt.
            prompt_text = (
                f"{prompt_text}\n\n"
                f"Assigned isolated worktree: {session_cwd}\n"
                "Perform local work only in that assigned worktree."
            ).strip()
        images = body.get("images") or []
        if prompt_text or images:
            try:
                saved = save_turn_attachments(
                    self.server.state.attachments_dir, session_id, images
                )
                text = append_attachment_lines(prompt_text, saved)
                if work_continuity is None:
                    self.server.state.structured.send_turn(
                        session_id,
                        text,
                        images=saved or None,
                        model=model,
                        thinking_effort=thinking_effort,
                    )
                else:
                    self.server.state.structured.submit_turn(
                        session_id,
                        prepare=lambda: (text, saved or None),
                        model=model,
                        thinking_effort=thinking_effort,
                        client_turn_id=work_coordinator_turn_id(work_continuity.run_id),
                    )
            except ValueError as exc:
                self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            except OSError as exc:
                self._mark_structured_turn_launch_error(session_id, exc)
                self._write_json(
                    {"error": f"structured harness launch failed: {exc}"},
                    status=HTTPStatus.BAD_GATEWAY,
                )
                return
            except Exception as exc:
                # Best-effort initial turn; caller can retry via /turns.
                # Log it so a failed first turn isn't completely traceless
                # (no prompt text -- it may contain sensitive content).
                log.debug(
                    "initial structured turn failed for session %s: %s",
                    session_id,
                    exc,
                )

        response: dict[str, Any] = {
            "session_id": session_id,
            "host_id": self.server.state.host_id,
            "harness": harness,
            "status": "running",
            "mode": "structured",
            "model": model,
            "thinking_effort": thinking_effort,
            "registry_synced": registry_created,
            "cwd": session_cwd,
            "client_session_id": client_session_id,
            "parent_session_id": _optional_text(body.get("parent_session_id")),
        }
        if factory_launch is not None:
            response["factory_observer"] = factory_launch.wire_projection(
                status="running",
                worktree=(
                    {"path": session_worktree.path, "branch": session_worktree.branch}
                    if session_worktree is not None
                    else None
                ),
            )
        self._write_json(response, status=HTTPStatus.CREATED)

    def _mark_structured_turn_launch_error(self, session_id: str, exc: OSError) -> None:
        message = f"structured harness launch failed: {exc}"
        if self.server.state.structured.has(session_id):
            self.server.state.structured.close(session_id)
        self._safe_update_session_status(
            session_id,
            "errored",
            last_error=message,
            ended_at=datetime.now(timezone.utc),
        )
        self._safe_append_event(
            session_id=session_id,
            event_type="session.error",
            payload={"error": message, "error_type": type(exc).__name__},
            normalized_type="error",
            normalized_source="structured",
            content_preview=message,
        )
        self._cleanup_session_worktree(session_id)

    def _create_turn(self, session_id: str) -> None:
        if not self.server.state.structured.has(session_id):
            self._write_json(
                {"error": f"unknown structured session: {session_id}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        body = self._read_json() or {}
        text = str(body.get("text") or "").strip()
        images = body.get("images") or []
        if not text and not images:
            self._write_json(
                {"error": "text or images required"}, status=HTTPStatus.BAD_REQUEST
            )
            return
        model = _optional_identifier(body.get("model"))
        thinking_effort = _optional_identifier(body.get("thinking_effort"))
        try:
            client_turn_id = _optional_client_turn_id(body.get("client_turn_id"))
        except ValueError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return
        harness = self.server.state.structured.harness_for(session_id)
        # Claude owns one persistent process, so later turn preferences cannot
        # affect the running model. Silently ignore overrides from older/direct
        # clients and preserve the startup preferences stored in the registry.
        adapter = self.server.state.adapters.resolve(harness or "")
        if not adapter.turn_preferences_mutable:
            model = None
            thinking_effort = None
        refusal = _unsupported_request(
            adapter,
            preferences=model is not None or thinking_effort is not None,
            images=images,
        )
        if refusal is not None:
            self._write_json({"error": refusal}, status=HTTPStatus.BAD_REQUEST)
            return
        if model is not None or thinking_effort is not None:
            try:
                self._model_catalog_service().validate(
                    harness or "", model, thinking_effort
                )
            except CatalogSelectionError as exc:
                self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

        def prepare() -> tuple[str, list[dict[str, str]] | None]:
            saved = save_turn_attachments(
                self.server.state.attachments_dir, session_id, images
            )
            return append_attachment_lines(text, saved), saved or None

        try:
            turn_id, replayed = self.server.state.structured.submit_turn(
                session_id,
                prepare=prepare,
                model=model,
                thinking_effort=thinking_effort,
                client_turn_id=client_turn_id,
            )
            if not replayed:
                self.server.state.registry.update_session_preferences(
                    session_id,
                    model=model,
                    thinking_effort=thinking_effort,
                )
        except ValueError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return
        except KeyError:
            # Session was closed by a concurrent /terminate between the has()
            # check above and this call -- treat it as "no longer there".
            self._write_json(
                {"error": f"unknown structured session: {session_id}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        except (PermissionError, RuntimeError) as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            return
        except OSError as exc:
            self._mark_structured_turn_launch_error(session_id, exc)
            self._write_json(
                {"error": f"structured harness launch failed: {exc}"},
                status=HTTPStatus.BAD_GATEWAY,
            )
            return
        self._write_json({"turn_id": turn_id}, status=HTTPStatus.ACCEPTED)

    def _recover_structured_session(self, session_id: str) -> None:
        is_draining = getattr(self.server.state.structured, "is_draining", None)
        if callable(is_draining) and is_draining():
            self._write_json({"error": "harness is draining"}, status=503)
            return
        body = self._read_json()
        if body is None:
            body = {}
        try:
            work_continuity, _ = parse_unverified_work_coordinator_continuity(body)
        except FactoryObserverRequestError as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return
        native_session_id = _optional_text(body.get("native_session_id"))
        owner_bearer = body.get("continuity_owner_bearer")
        if owner_bearer is not None and (
            not isinstance(owner_bearer, str) or not owner_bearer
        ):
            self._write_json(
                {"error": "invalid native continuity owner credential"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        with self.server.state.recovery_lock_for(session_id):
            if self.server.state.structured.is_alive(session_id):
                session = self.server.state.registry.get_session(session_id)
                self._write_json(
                    {
                        "session_id": session_id,
                        "status": "running",
                        "recovered": False,
                        "native_session_id": (
                            session.native_session_id if session else native_session_id
                        ),
                    }
                )
                return
            if self.server.state.structured.has(session_id):
                self.server.state.structured.close(session_id)

            session = self.server.state.registry.get_session(session_id)
            try:
                adapter = (
                    self.server.state.adapters.resolve(
                        session.harness, operation="native_resume"
                    )
                    if session is not None
                    else None
                )
            except (KeyError, UnsupportedHarnessOperation):
                adapter = None
            is_native_owner = (
                session is not None
                and session.handoff_mode == "drover_native_continuity_owner"
            )
            is_work_coordinator = (
                session is not None and session.handoff_mode == "work_coordinator"
            )
            if owner_bearer is not None and not is_native_owner:
                self._write_json(
                    {
                        "error": "native continuity owner credential is not valid for this session"
                    },
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            if is_native_owner and owner_bearer is None:
                # A recovered owner without the launch-only bearer can only
                # consume delivery attempts and fail closed later. Refuse
                # before restarting it; the hub must rotate a scoped bearer
                # during the same authenticated recovery request.
                self._write_json(
                    {"error": "native continuity owner recovery requires credential"},
                    status=HTTPStatus.CONFLICT,
                )
                return
            if work_continuity is not None and not is_work_coordinator:
                self._write_json(
                    {"error": "work continuity binding is not valid for this session"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            if is_work_coordinator:
                if (
                    work_continuity is None
                    or not session.client_session_id
                    or work_continuity.run_id != "work-" + session.client_session_id
                    or work_continuity.source_session_id != session.source_session_id
                    or (
                        work_continuity.dispatch_host_id is not None
                        and work_continuity.dispatch_host_id
                        != self.server.state.host_id
                    )
                    or (
                        work_continuity.dispatch_harness is not None
                        and work_continuity.dispatch_harness != session.harness
                    )
                ):
                    self._write_json(
                        {"error": _RECOVERY_UNAVAILABLE}, status=HTTPStatus.CONFLICT
                    )
                    return
                work_environment = _bound_work_child_environment(
                    self.server.state, work_continuity, require_control_route=True
                )
                if work_environment is None:
                    self._write_json(
                        {"error": _RECOVERY_UNAVAILABLE}, status=HTTPStatus.CONFLICT
                    )
                    return
            else:
                work_environment = None
            if (
                session is None
                or session.mode != "structured"
                or session.status != "errored"
                or session.last_error != _ORPHANED_STRUCTURED_ERROR
                or adapter is None
                or not adapter.recover_after_restart
                or not native_session_id
                or (
                    session.native_session_id
                    and session.native_session_id != native_session_id
                )
                or not session.cwd
                or not Path(session.cwd).is_dir()
            ):
                self._write_json(
                    {"error": _RECOVERY_UNAVAILABLE},
                    status=HTTPStatus.CONFLICT,
                )
                return

            try:
                default_command = adapter.default_command()
            except (ValueError, OSError):
                # Same explicit-credential refusal as the create path. There
                # is nothing to recover onto until the operator fixes the key.
                self._write_json(
                    {"error": _RECOVERY_UNAVAILABLE},
                    status=HTTPStatus.CONFLICT,
                )
                return
            command = adapter.apply_preferences(
                default_command, session.model, session.thinking_effort
            )
            if session.handoff_mode == "factory_observer":
                command = factory_observer_command(session.harness, command)
            child_environment: dict[str, str] = {}
            if owner_bearer is not None:
                # Keep the fresh route-limited bearer launch-only, matching
                # initial native-owner creation. It is not written to the
                # registry, event ledger, or resumed turn payload.
                child_environment["DROVER_CONTINUITY_OWNER_BEARER"] = owner_bearer
                child_environment["DROVER_MCP_TOKEN"] = owner_bearer
            elif work_environment is not None:
                child_environment.update(work_environment)
            try:
                self.server.state.structured.start(
                    session_id,
                    harness=session.harness,
                    cwd=session.cwd,
                    command=command,
                    registry=self.server.state.registry,
                    on_message=self.server.state.push_event,
                    finalize=self._finalize_structured_session,
                    native_session_id=native_session_id,
                    environment=child_environment or None,
                    # A recovered bound Codex worker needs a fresh native
                    # child so its one-session stdio MCP catalog is built
                    # from the revalidated launch environment. The harness
                    # session and signed binding stay fixed; the prior native
                    # thread remains the auditable fork parent. Ordinary,
                    # non-Codex, and native-owner recovery still resume.
                    fork_native_session=(
                        is_work_coordinator and session.harness == "codex"
                    ),
                )
                if not self.server.state.structured.is_alive(session_id):
                    raise RuntimeError("recovered driver exited during startup")
                self.server.state.registry.mark_session_recovered(
                    session_id, native_session_id
                )
                self.server.state.structured.record_recovered(
                    session_id, native_session_id
                )
            except Exception:
                self.server.state.structured.close(session_id)
                self._safe_update_session_status(
                    session_id,
                    "errored",
                    last_error=_ORPHANED_STRUCTURED_ERROR,
                    ended_at=datetime.now(timezone.utc),
                )
                self._write_json(
                    {"error": _RECOVERY_UNAVAILABLE},
                    status=HTTPStatus.CONFLICT,
                )
                return

            self._write_json(
                {
                    "session_id": session_id,
                    "status": "running",
                    "recovered": True,
                    "native_session_id": native_session_id,
                }
            )

    def _answer_permission(self, session_id: str) -> None:
        if not self.server.state.structured.has(session_id):
            self._write_json(
                {"error": f"unknown structured session: {session_id}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        body = self._read_json() or {}
        request_id = str(body.get("request_id") or "").strip()
        decision = str(body.get("decision") or "").strip()
        if not request_id or decision not in {"allow", "deny"}:
            self._write_json(
                {"error": "request_id and decision (allow/deny) are required"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        note = _optional_text(body.get("note"))
        if (
            refusal := self._unsupported_operation(session_id, "approvals")
        ) is not None:
            self._write_json({"error": refusal}, status=HTTPStatus.CONFLICT)
            return
        try:
            self.server.state.structured.answer_permission(
                session_id, request_id, decision, note
            )
        except KeyError:
            self._write_json(
                {"error": f"unknown structured session: {session_id}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        except (RuntimeError, UnsupportedHarnessOperation) as exc:
            self._write_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return
        self._write_json({"ok": True})

    def _interrupt_session(self, session_id: str) -> None:
        if not self.server.state.structured.has(session_id):
            self._write_json(
                {"error": f"unknown structured session: {session_id}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        if (
            refusal := self._unsupported_operation(session_id, "interrupt")
        ) is not None:
            self._write_json({"error": refusal}, status=HTTPStatus.BAD_REQUEST)
            return
        try:
            self.server.state.structured.interrupt(session_id)
        except KeyError:
            self._write_json(
                {"error": f"unknown structured session: {session_id}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        self._write_json({"ok": True})

    def _unsupported_operation(self, session_id: str, operation: str) -> str | None:
        """Refuse an undeclared session operation before it reaches the driver."""
        harness = self.server.state.structured.harness_for(session_id)
        if harness is None:
            return None  # closed meanwhile; the manager reports it as unknown
        try:
            self.server.state.adapters.resolve(harness, operation=operation)
        except KeyError:
            return f"harness has no structured driver: {harness}"
        except UnsupportedHarnessOperation as exc:
            return str(exc)
        return None

    def _finalize_structured_session(self, session_id: str, returncode: int) -> None:
        if session_id in self.server.state.terminated_session_ids:
            return  # /terminate already finalized this session; avoid a race
        status = "completed" if returncode == 0 else "errored"
        self._safe_update_session_status(
            session_id,
            status,
            last_error=None if returncode == 0 else f"exited with code {returncode}",
            ended_at=datetime.now(timezone.utc),
        )
        self._safe_append_event(
            session_id=session_id,
            event_type="session.exited",
            payload={"exited": returncode},
            normalized_source="structured",
        )
        self._cleanup_session_worktree(session_id)

    def _cleanup_session_worktree(self, session_id: str) -> None:
        """Reclaim an untouched session worktree; keep one holding work."""
        wt = self.server.state.session_worktrees.pop(session_id, None)
        if wt is None:
            return
        outcome = cleanup_session_worktree(wt)
        log.info(
            "session %s worktree %s (%s): %s",
            session_id,
            wt.path,
            wt.branch,
            outcome,
        )

    def _safe_get_session(self, session_id: str) -> Any:
        try:
            return self.server.state.registry.get_session(session_id)
        except Exception:
            return None

    def _augment_pty_session_json(
        self,
        session: Any,
        registry_rows: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = _pty_session_json(session)
        registry_session = (
            None if registry_rows is None else registry_rows.get(session.session_id)
        )
        if registry_session is None:
            registry_session = self._safe_get_session(session.session_id)
        if registry_session is not None:
            data["mode"] = registry_session.mode or "pty"
            data["awaiting"] = registry_session.effective_awaiting
            data["attention_id"] = registry_session.attention_id
            data["last_activity"] = (
                registry_session.last_activity.isoformat()
                if registry_session.last_activity
                else None
            )
            data["model"] = registry_session.model
            data["thinking_effort"] = registry_session.thinking_effort
        else:
            data.setdefault("mode", "pty")
            data.setdefault("awaiting", None)
            data.setdefault("last_activity", None)
            data.setdefault("model", None)
            data.setdefault("thinking_effort", None)
        return data

    def _structured_session_json(self, session_id: str) -> dict[str, Any] | None:
        registry_session = self._safe_get_session(session_id)
        if registry_session is None:
            return None
        payload = _structured_session_row_json(registry_session)
        # ``awaiting`` is a durable projection and may lag the structured
        # driver.  The live busy bit fences another hub turn until the host has
        # actually released the current one.
        # A registry row without a live manager entry is not evidence that a
        # structured turn is idle (for example, after a daemon restart).  Keep
        # that distinction explicit so hub claim settlement can fail closed.
        # ``turn_in_flight`` reports a live turn, not ``is_busy``'s restart
        # quiescence: an idle persistent adapter is busy for restart purposes
        # but has no turn the hub's claim settlement should wait on.
        structured = self.server.state.structured
        payload["turn_active"] = (
            structured.turn_in_flight(session_id)
            if structured.has(session_id)
            else None
        )
        return payload

    def _list_sessions(self, query: str = "") -> None:
        """Every live session, then one bounded page of finished ones.

        Unbounded, this returned every session the host had ever run (114 on
        the mac-mini, 111 of them finished, ~41KB per call and growing). The
        cap only ever applies to finished structured rows, which are the only
        archived rows this listing renders: a live session, and so anything
        the user is being asked about, is on every page. Older history is
        reached with ``?archived_cursor=`` from ``next_archived_cursor``.
        """
        params = parse_qs(query)
        if "client_session_id" in params:
            key = params["client_session_id"][0]
            row = self.server.state.registry.session_by_client_id(key)
            self._write_json(
                {"sessions": [_structured_session_row_json(row)] if row else []}
            )
            return
        archived_limit = _session_list_archived_limit(params)
        try:
            archived_after = _decode_archived_cursor(params)
        except ValueError:
            self._write_json(
                {"error": "invalid archived_cursor"}, status=HTTPStatus.BAD_REQUEST
            )
            return
        self._reconcile_exited_sessions()
        pty_sessions = self.server.state.pty.list_sessions()
        pty_ids = {session.session_id for session in pty_sessions}
        # One registry window for the whole listing. list_sessions() already
        # returns the complete rows, and re-fetching each id with get_session()
        # opened another window per session -- harnessd deliberately does not
        # pin the control-plane connection (see server/db.py), so every window
        # is a full DuckDB instance create/teardown costing 300-500ms on the
        # live hub. A 114-session host spent ~45s in GET /sessions doing 115 of
        # them; this does 1.
        registry_rows: dict[str, Any] = {}
        next_cursor: str | None = None
        try:
            # One row past the page tells us whether another page exists.
            rows = self.server.state.registry.list_sessions(
                host_id=self.server.state.host_id,
                archived_limit=archived_limit + 1,
                archived_mode="structured",
                archived_after=archived_after,
            )
            archived_rows = [row for row in rows if _is_archived_status(row.status)]
            if len(archived_rows) > archived_limit:
                overflow = archived_rows[archived_limit]
                rows = [row for row in rows if row is not overflow]
                if archived_limit > 0:
                    next_cursor = _encode_archived_cursor(
                        archived_rows[archived_limit - 1]
                    )
            registry_rows = {row.session_id: row for row in rows}
        except Exception:
            registry_rows = {}
        sessions = [
            self._augment_pty_session_json(session, registry_rows)
            for session in pty_sessions
        ]
        # Union the live in-memory manager with the registry's own view of
        # structured sessions for this host: a session reconciled (or
        # otherwise finalized) after a restart has no manager entry anymore,
        # but its registry row -- now e.g. "errored" -- should still show up
        # here rather than silently disappearing from the listing.
        # Registry order (newest first) for rows it returned, then any
        # manager-only ids, so the archived tail stays in cursor order.
        structured_ids = [
            session_id
            for session_id, row in registry_rows.items()
            if row.mode == "structured"
        ]
        structured_ids += sorted(
            set(self.server.state.structured.session_ids()) - set(structured_ids)
        )
        for session_id in structured_ids:
            if session_id in pty_ids:
                continue
            row = registry_rows.get(session_id)
            if row is not None:
                sessions.append(_structured_session_row_json(row))
                continue
            # Manager-only ids: a live structured session whose row the
            # host-scoped listing did not return (or an empty map because the
            # listing failed). Bounded by the live session count, not by the
            # archive, so a per-id lookup here stays cheap.
            structured_json = self._structured_session_json(session_id)
            if structured_json is not None:
                sessions.append(structured_json)
        # Whoever is waiting on the user first, then everything else live,
        # then history. The sort is stable, so each group keeps its order.
        sessions.sort(key=_session_listing_rank)
        self._write_json(
            {
                "host_id": self.server.state.host_id,
                "sessions": sessions,
                "archived_limit": archived_limit,
                "next_archived_cursor": next_cursor,
            }
        )

    def _list_native_sessions(self, query: str) -> None:
        params = parse_qs(query)
        limit = int((params.get("limit") or ["20"])[0] or 20)
        harness = _optional_text((params.get("harness") or [None])[0])
        cwd = _optional_text((params.get("cwd") or [None])[0])
        sessions = discover_native_resume_sessions(
            harness=harness,
            cwd=cwd,
            limit=limit,
            adapters=self.server.state.adapters,
        )
        self._write_json(
            {
                "host_id": self.server.state.host_id,
                "sessions": sessions,
            }
        )

    def _get_native_transcript(self, session_id: str, query: str) -> None:
        if not session_id:
            self._write_json(
                {"error": "missing session id"}, status=HTTPStatus.NOT_FOUND
            )
            return
        self._reconcile_exited_sessions()
        session = self.server.state.pty.get(session_id)
        if session is None:
            self._write_json(
                {"error": f"unknown terminal session: {session_id}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        params = parse_qs(query)
        limit = int((params.get("limit") or ["80"])[0] or 80)
        native_session_id = _optional_text(
            (params.get("native_session_id") or [None])[0]
        )
        # The registry row names the harness the session was launched as.
        # Only a terminal predating that row falls back to command sniffing,
        # a read-only legacy path that never selects a launch or resume.
        registry_session = self._safe_get_session(session_id)
        harness = (
            registry_session.harness
            if registry_session is not None and registry_session.harness
            else _harness_name_for_command(session.command)
        )
        payload = native_transcript_for_session(
            harness=harness,
            cwd=str(session.cwd) if session.cwd else None,
            native_session_id=native_session_id,
            limit=limit,
            adapters=self.server.state.adapters,
        )
        provider_session_id = payload.get("session_id")
        payload.update(
            {
                "host_id": self.server.state.host_id,
                "session_id": session_id,
                "native_session_id": provider_session_id,
                "harness": harness,
                "cwd": str(session.cwd) if session.cwd else None,
            }
        )
        self._write_json(payload)

    def _get_session(self, session_id: str) -> None:
        if not session_id:
            self._write_json(
                {"error": "missing session id"}, status=HTTPStatus.NOT_FOUND
            )
            return
        self._reconcile_exited_sessions()
        session = self.server.state.pty.get(session_id)
        if session is not None:
            self._write_json(self._augment_pty_session_json(session))
            return
        structured_json = self._structured_session_json(session_id)
        if structured_json is not None:
            self._write_json(structured_json)
            return
        self._write_json(
            {"error": f"unknown terminal session: {session_id}"},
            status=HTTPStatus.NOT_FOUND,
        )

    def _terminate_session(self, session_id: str) -> None:
        if not session_id:
            self._write_json(
                {"error": "missing session id"}, status=HTTPStatus.NOT_FOUND
            )
            return
        self._reconcile_exited_sessions()
        pty_session = self.server.state.pty.get(session_id)
        if pty_session is None:
            with self.server.state.recovery_lock_for(session_id):
                try:
                    registry_session = self.server.state.registry.get_session(
                        session_id
                    )
                except Exception:
                    registry_session = None
                if self.server.state.structured.has(session_id) or (
                    registry_session is not None
                    and registry_session.mode == "structured"
                    and registry_session.status not in {"completed", "terminated"}
                ):
                    self._terminate_structured_session(session_id)
                    return
            self._write_json(
                {"error": f"unknown terminal session: {session_id}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        terminated = self.server.state.pty.terminate(session_id)
        if terminated:
            self.server.state.terminated_session_ids.add(session_id)
            self._finalize_session(session_id, "terminated", "session.terminated")
        self._write_json(
            {
                "session_id": session_id,
                "host_id": self.server.state.host_id,
                "status": "terminated",
                "terminated": terminated,
            }
        )

    def _terminate_structured_session(self, session_id: str) -> None:
        # Mark terminated BEFORE closing the driver: closing may (via the
        # driver's own pump thread) synchronously emit a "process exited"
        # status message, which would otherwise race
        # _finalize_structured_session into re-finalizing a session this
        # method is already finalizing.
        self.server.state.terminated_session_ids.add(session_id)
        self._safe_update_session_status(
            session_id,
            "terminated",
            last_error=None,
            ended_at=datetime.now(timezone.utc),
        )
        try:
            self.server.state.structured.end(session_id)
        except KeyError:
            pass  # The process already exited or was lost on daemon restart.
        self.server.state.structured.close(session_id)
        self._safe_append_event(
            session_id=session_id,
            event_type="session.terminated",
            normalized_source="structured",
        )
        self._cleanup_session_worktree(session_id)
        self._write_json(
            {
                "session_id": session_id,
                "host_id": self.server.state.host_id,
                "status": "terminated",
                "terminated": True,
            }
        )

    def _attach_terminal(self, path: str) -> None:
        session_id = (
            path.removeprefix("/sessions/").removesuffix("/terminal").strip("/")
        )
        if not session_id:
            self._write_json(
                {"error": "missing session id"}, status=HTTPStatus.NOT_FOUND
            )
            return
        if self.server.state.pty.get(session_id) is None:
            self._write_json(
                {"error": f"unknown terminal session: {session_id}"},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        if self.headers.get("Upgrade", "").lower() != "websocket":
            self._write_json(
                {"error": "terminal attach requires websocket upgrade"},
                status=HTTPStatus.UPGRADE_REQUIRED,
            )
            return
        websocket_key = self.headers.get("Sec-WebSocket-Key")
        if not websocket_key:
            self._write_json(
                {"error": "missing Sec-WebSocket-Key"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        # HTTP/1.1 status line required by strict WebSocket clients
        # (URLSessionWebSocketTask rejects "HTTP/1.0 101"). Scoped to this
        # hijacked upgrade response only.
        self.protocol_version = "HTTP/1.1"
        self.send_response(HTTPStatus.SWITCHING_PROTOCOLS)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_key(websocket_key))
        self.end_headers()
        self.close_connection = True
        self._terminal_loop(session_id)

    def _terminal_loop(self, session_id: str) -> None:
        sock = self.connection
        previous_timeout = sock.gettimeout()
        sock.settimeout(0.05)
        self._safe_append_event(
            session_id=session_id,
            event_type="terminal.attached",
        )
        # Resolved once: the hot loop must not pay a registry read (a
        # connect-lock window) per keystroke just to re-learn a harness
        # name that never changes for the session's lifetime. Same
        # swallow stance as _safe_append_event: a failing registry only
        # costs normalization hints, never the terminal.
        try:
            session = self.server.state.registry.get_session(session_id)
        except Exception:
            session = None
        session_harness = session.harness if session else None
        mirror = _TerminalMirror(self.server.state.registry)
        try:
            send_json(sock, {"type": "attached", "session_id": session_id})
            # Replay buffered scrollback so a reattach isn't a blank screen
            # until the process emits its next byte. Not appended to the
            # transcript/events — it already went through both when first
            # read; this is purely a client-side repaint.
            scrollback = self.server.state.pty.scrollback(session_id)
            if scrollback:
                send_json(
                    sock,
                    {
                        "type": "output",
                        "data": scrollback.decode("utf-8", errors="replace"),
                    },
                )
            last_exit_check = monotonic()
            attach_ts = monotonic()
            last_output_ts: float | None = None
            # Rolling tail of startup output, kept only while a handoff seed
            # is pending so _maybe_deliver_pending_seed can spot a startup
            # gate (e.g. claude-code's trust prompt). Bounded: the gate text
            # always fits well inside the last 4 KiB of a startup screen.
            seed_watch = ""
            while True:
                output = self.server.state.pty.read(
                    session_id,
                    max_bytes=8192,
                    timeout_s=0.02,
                )
                if output:
                    last_output_ts = monotonic()
                    text = output.decode("utf-8", errors="replace")
                    if session_id in self.server.state.pending_initial_input:
                        seed_watch = (seed_watch + text)[-4096:]
                    content = _redact_terminal_text(text)
                    # Echo first — wire delivery never waits on registry
                    # bookkeeping (the whole point of _TerminalMirror).
                    send_json(sock, {"type": "output", "data": text})
                    event = _build_mirror_event(
                        mirror,
                        session_id=session_id,
                        event_type="terminal.output",
                        harness=session_harness,
                        payload={
                            "byte_count": len(output),
                            "text": content,
                        },
                        normalized_source="inferred_terminal",
                        content_preview=content,
                    )
                    send_json(sock, {"type": "event", "event": _event_json(event)})

                # Type any queued handoff seed once the CLI's output settles
                # (answering a startup gate first if one is on screen).
                self._maybe_deliver_pending_seed(
                    session_id,
                    attach_ts=attach_ts,
                    last_output_ts=last_output_ts,
                    recent_output=seed_watch,
                )

                try:
                    message = recv_json(sock)
                except socket.timeout:
                    message = None
                if message is not None:
                    if not self._handle_terminal_message(
                        session_id, message, sock, mirror, session_harness
                    ):
                        return

                if monotonic() - last_exit_check >= 0.2:
                    last_exit_check = monotonic()
                    if not self.server.state.pty.is_alive(session_id):
                        if session_id not in self.server.state.terminated_session_ids:
                            self._finalize_session(
                                session_id, "completed", "session.exited"
                            )
                        send_json(sock, {"type": "exit"})
                        return
        except (BrokenPipeError, ConnectionResetError, KeyError, WebSocketClosed):
            if (
                session_id not in self.server.state.terminated_session_ids
                and not self.server.state.pty.is_alive(session_id)
            ):
                self._finalize_session(session_id, "completed", "session.exited")
            return
        finally:
            sock.settimeout(previous_timeout)
            # Flush queued mirror writes before the detach marker so the
            # recorded stream is complete when the detach event lands.
            mirror.stop()
            self._safe_append_event(
                session_id=session_id,
                event_type="terminal.detached",
            )

    def _handle_terminal_message(
        self,
        session_id: str,
        message: dict[str, Any],
        sock: socket.socket,
        mirror: _TerminalMirror,
        harness: str | None,
    ) -> bool:
        message_type = message.get("type")
        if message_type == "input":
            data = str(message.get("data") or "")
            self.server.state.pty.write(session_id, data)
            event = _build_mirror_event(
                mirror,
                session_id=session_id,
                event_type="terminal.input",
                harness=harness,
                payload={
                    "byte_count": len(data.encode("utf-8")),
                    "text": _redact_terminal_text(data),
                },
                normalized_source="inferred_terminal",
                content_preview=_redact_terminal_text(data),
            )
            send_json(sock, {"type": "event", "event": _event_json(event)})
            return True
        if message_type == "interrupt":
            self.server.state.pty.write(session_id, b"\x03")
            event = _build_mirror_event(
                mirror,
                session_id=session_id,
                event_type="terminal.interrupt",
                harness=harness,
                normalized_type="status",
                normalized_source="nexus_control",
                content_preview="Ctrl-C sent",
            )
            send_json(sock, {"type": "event", "event": _event_json(event)})
            return True
        if message_type == "resize":
            rows = int(message.get("rows") or 24)
            cols = int(message.get("cols") or 80)
            self.server.state.pty.resize(session_id, rows=rows, cols=cols)
            _build_mirror_event(
                mirror,
                session_id=session_id,
                event_type="terminal.resized",
                harness=harness,
                payload={"rows": rows, "cols": cols},
            )
            return True
        if message_type == "ping":
            send_json(sock, {"type": "pong"})
            return True
        if message_type in {"close", "detach"}:
            # Flush before acking: a client that has observed the close
            # frame may immediately read the registry and must find the
            # stream durably recorded. (stop() is idempotent; the loop's
            # finally calls it again on every exit path.)
            mirror.stop()
            send_close(sock)
            return False
        send_json(
            sock, {"type": "error", "error": f"unknown message type: {message_type}"}
        )
        return True

    def _read_json(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            data = self.rfile.read(length) if length else b"{}"
            loaded = json.loads(data.decode("utf-8"))
            return loaded if isinstance(loaded, dict) else None
        except Exception:
            return None

    def _write_json(
        self,
        payload: dict[str, Any],
        *,
        status: HTTPStatus = HTTPStatus.OK,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        data = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json")
        self._write_cors_headers()
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _write_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _safe_append_event(
        self,
        *,
        session_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        normalized_type: str | None = None,
        normalized_source: str | None = None,
        content_preview: str | None = None,
        seq: int | None = None,
    ):
        try:
            session = self.server.state.registry.get_session(session_id)
            event = self.server.state.registry.append_event(
                session_id=session_id,
                event_type=event_type,
                payload=payload,
                harness=session.harness if session else None,
                normalized_type=normalized_type,
                normalized_source=normalized_source,
                content_preview=content_preview,
                seq=seq,
            )
            return event
        except Exception:
            return None

    def _safe_update_session_status(
        self,
        session_id: str,
        status: str,
        *,
        last_error: str | None = None,
        ended_at: datetime | None = None,
    ) -> None:
        try:
            self.server.state.registry.update_session_status(
                session_id,
                status,
                last_error=last_error,
                ended_at=ended_at,
            )
        except Exception:
            return

    def _finalize_session(
        self,
        session_id: str,
        status: str,
        event_type: str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> None:
        # An undelivered handoff seed (session ended before any terminal
        # attached) has nowhere to go now — drop it so it can't leak.
        self.server.state.pending_initial_input.pop(session_id, None)
        self._safe_update_session_status(
            session_id,
            status,
            ended_at=datetime.now(timezone.utc),
        )
        self._safe_append_event(
            session_id=session_id,
            event_type=event_type,
            payload=payload,
        )

    def _reconcile_exited_sessions(self) -> None:
        for session in self.server.state.pty.reap_exited():
            self._finalize_session(
                session.session_id,
                "completed",
                "session.exited",
                payload={"pid": session.pid},
            )


_ORPHANED_STRUCTURED_ERROR = "daemon restarted; structured session lost"
_ORPHANED_PTY_ERROR = "daemon restarted; PTY session lost"
_ORPHANED_STATUSES = ("created", "starting", "running")


def reconcile_structured_sessions(state: HarnessDaemonState) -> None:
    """Finalize sessions orphaned by a killed daemon process.

    A daemon restart (crash, deploy, `systemctl restart`, ...) kills every
    driver subprocess and PTY child without any chance to finalize their
    registry rows: the in-memory StructuredSessionManager and
    PtySessionManager that owned them are gone too, so no /turns,
    /permission, or terminal attach can ever reach them again. Any row for
    this host still "created"/"starting"/"running" from before this process
    started is therefore stale:

    - mode="structured" rows are marked errored so they stop looking like a
      live session (see _list_sessions, which now surfaces registry-only
      structured rows precisely so a reconciled row like this stays visible
      instead of silently vanishing).
    - PTY rows (mode="pty" or unset) are finalized as completed -- the fresh
      PtySessionManager is always empty at boot, so none of them can have a
      live PTY behind them.
    """
    try:
        sessions = state.registry.list_sessions(host_id=state.host_id)
    except Exception:
        return
    for session in sessions:
        if session.status not in _ORPHANED_STATUSES:
            continue
        if session.mode == "structured":
            status, last_error = "errored", _ORPHANED_STRUCTURED_ERROR
        else:
            status, last_error = "completed", _ORPHANED_PTY_ERROR
        try:
            state.registry.update_session_status(
                session.session_id,
                status,
                last_error=last_error,
                ended_at=datetime.now(timezone.utc),
            )
        except Exception:
            continue


def _with_claude_plan_label(
    detected: DetectedProvider, auth: AuthFlowManager
) -> DetectedProvider:
    try:
        status = auth.status("claude-code")
    except (KeyError, RuntimeError):
        return detected
    plan_label = (
        status.get("detail") if status.get("state") == "authenticated" else None
    )
    return replace(
        detected,
        plan_label=plan_label if isinstance(plan_label, str) and plan_label else None,
    )


def _provider_cache_key(detected: DetectedProvider) -> tuple[str, tuple[str, ...]]:
    """Stable local identity before a probe learns an account email."""
    return detected.provider, detected.harnesses


def _read_provider_usage_snapshot(
    state: HarnessDaemonState, detected: DetectedProvider
) -> ProviderAccountSnapshot:
    if detected.provider == "openai":
        from drover.server.providers.codex import CodexUsageProbe

        preset = state.presets.get("codex")
        executable = preset.executable if preset is not None else None
        command = (executable, "app-server", "--stdio") if executable else None
        probe = state.provider_usage_probe
        if probe is None or getattr(probe, "command", command) != command:
            probe = CodexUsageProbe(command=command)
            state.provider_usage_probe = probe
        return probe.read(host_id=state.host_id)
    if detected.provider == "anthropic":
        probe = state.claude_usage_probe
        if probe is None:
            from drover.server.providers.claude import ClaudeUsageProbe

            probe = ClaudeUsageProbe()
            state.claude_usage_probe = probe
        return probe.read(host_id=state.host_id)
    if detected.provider == "google":
        from drover.server.providers.agy import AgyUsageProbe

        probe = state.agy_usage_probe
        if probe is None:
            probe = AgyUsageProbe()
            state.agy_usage_probe = probe
        return probe.read(host_id=state.host_id)
    if detected.provider == "cursor":
        return _provider_usage_unavailable_snapshot(detected, "quota_unsupported")
    return _provider_probe_error_snapshot(detected, "probe_failed")


def _provider_probe_error_snapshot(
    detected: DetectedProvider, error_category: str
) -> ProviderAccountSnapshot:
    from drover.server.providers.types import ProviderAccountSnapshot

    observed_at = datetime.now(timezone.utc)
    fingerprint = json.dumps(
        {
            "provider": detected.provider,
            "host_id": detected.host_id,
            "source": "harness-inventory",
            "error_category": error_category,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return ProviderAccountSnapshot(
        snapshot_id=str(uuid4()),
        dedup_key=hashlib.sha256(fingerprint.encode("utf-8")).hexdigest(),
        provider=detected.provider,
        account_label=detected.account_label,
        plan_label=detected.plan_label,
        host_id=detected.host_id,
        status="error",
        observed_at=observed_at,
        windows=(),
        source="harness-inventory",
        error_category=error_category,
    )


def _provider_usage_unavailable_snapshot(
    detected: DetectedProvider, error_category: str
) -> ProviderAccountSnapshot:
    """Represent a connected account whose provider does not report quota."""
    from drover.server.providers.types import ProviderAccountSnapshot

    observed_at = datetime.now(timezone.utc)
    source = (
        "cursor-cli-status" if detected.provider == "cursor" else "harness-inventory"
    )
    fingerprint = json.dumps(
        {
            "provider": detected.provider,
            "account_label": detected.account_label,
            "host_id": detected.host_id,
            "source": source,
            "status": "usage_unavailable",
            "error_category": error_category,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return ProviderAccountSnapshot(
        snapshot_id=str(uuid4()),
        dedup_key=hashlib.sha256(fingerprint.encode("utf-8")).hexdigest(),
        provider=detected.provider,
        account_label=detected.account_label,
        plan_label=detected.plan_label,
        host_id=detected.host_id,
        status="usage_unavailable",
        observed_at=observed_at,
        windows=(),
        source=source,
        error_category=error_category,
    )


def _provider_probe_failed(snapshot: ProviderAccountSnapshot) -> bool:
    """Whether a probe result should overlay, rather than replace, good data."""
    if snapshot.status == "error":
        return True
    # Claude's expired OAuth credential is a failed attempt even though its
    # established wire status is usage_unavailable. A host with no Claude
    # credential is instead explicitly not configured, so it must replace
    # old data rather than make that host look silently stale. A genuine
    # provider answer with no published quota windows is likewise not a
    # failure and should replace an obsolete cached quota.
    return snapshot.status == "usage_unavailable" and snapshot.error_category not in {
        None,
        "no_usage_reported",
        "quota_unsupported",
    }


def _detected_provider_json(detected: DetectedProvider) -> dict[str, Any]:
    return {
        "provider": detected.provider,
        "account_label": detected.account_label,
        "host_id": detected.host_id,
        "harnesses": list(detected.harnesses),
        "plan_label": detected.plan_label,
        "usage_status": detected.usage_status,
    }


def _unavailable_provider_json(
    detected: DetectedProvider, observed_at: datetime
) -> dict[str, Any]:
    payload = _detected_provider_json(detected)
    fingerprint = json.dumps(
        {
            "provider": detected.provider,
            "account_label": detected.account_label,
            "host_id": detected.host_id,
            "plan_label": detected.plan_label,
            "status": "usage_unavailable",
            "source": "harness-inventory",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return {
        **payload,
        "snapshot_id": str(uuid4()),
        "dedup_key": hashlib.sha256(fingerprint.encode("utf-8")).hexdigest(),
        "status": "usage_unavailable",
        "observed_at": observed_at.isoformat(),
        "source": "harness-inventory",
        "error_category": None,
        "windows": [],
    }


def _provider_snapshot_json(
    snapshot: ProviderAccountSnapshot, detected: DetectedProvider
) -> dict[str, Any]:
    # Every failure path in ClaudeUsageProbe.read() (token_expired, timeout,
    # unavailable, protocol_error, ...) hardcodes plan_label=None on the
    # snapshot -- including failures that happen before credentials are even
    # read, so there is nowhere upstream to plug this in once. Falling back
    # to detected.plan_label here keeps the plan (e.g. "max") on a degraded
    # Anthropic card instead of losing it on every failed refresh. This is a
    # no-op for the openai/Codex branch: inventory.py always sets
    # plan_label=None on DetectedProvider and _with_claude_plan_label only
    # enriches the anthropic branch, so detected.plan_label is None there too.
    plan_label = (
        snapshot.plan_label if snapshot.plan_label is not None else detected.plan_label
    )
    return {
        **_detected_provider_json(detected),
        "account_label": snapshot.account_label,
        "account_identity": snapshot.account_identity,
        "plan_label": plan_label,
        "status": snapshot.status,
        "snapshot_id": snapshot.snapshot_id,
        "dedup_key": snapshot.dedup_key,
        "observed_at": snapshot.observed_at.isoformat(),
        "source": snapshot.source,
        "error_category": snapshot.error_category,
        "windows": [_provider_window_json(window) for window in snapshot.windows],
    }


def _provider_window_json(window: ProviderUsageWindow) -> dict[str, Any]:
    return {
        "kind": window.kind,
        "used_percent": window.used_percent,
        "limit_value": window.limit_value,
        "remaining_value": window.remaining_value,
        "unit": window.unit,
        "window_minutes": window.window_minutes,
        "starts_at": window.starts_at.isoformat() if window.starts_at else None,
        "resets_at": window.resets_at.isoformat() if window.resets_at else None,
    }


def _split_completion_path(typed: str) -> tuple[str, str]:
    """Split typed text into the directory to list and the prefix to match.

    ``/Users/arn`` -> ``("/Users", "arn")``; a trailing slash means the whole
    string is the parent and there is no partial yet (``/Users/`` ->
    ``("/Users", "")``). A leading ``~`` expands to the host user's home first,
    so ``~/Dev`` completes against their real home rather than a literal
    directory called ``~``.
    """
    if typed.startswith("~"):
        typed = os.path.expanduser(typed)
    if not typed:
        typed = "/"
    head, separator, partial = typed.rpartition("/")
    if not separator:
        # No separator at all: complete against the daemon's own cwd.
        return ".", partial
    return head or "/", partial


def _complete_directories(typed: str) -> dict[str, Any]:
    """List matching child directories of the typed path's parent.

    Filesystem-only by construction: one ``os.scandir`` and nothing else. This
    answers a request per keystroke, so it must never reach the registry,
    DuckDB, or the control-plane lock -- the ``_list_sessions`` N+1 that opened
    115 DuckDB instances per call took ``GET /sessions`` to 42-55s and starved
    session creation, and a per-keystroke equivalent would be far worse.

    A parent that is missing, is a file, or cannot be read is a *normal* state
    while someone types, not a failure: the payload keeps its shape with an
    empty list and an ``error`` hint the client may ignore.
    """
    parent, partial = _split_completion_path(typed)
    needle = partial.lower()
    names: list[str] = []
    error: str | None = None
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                name = entry.name
                if name.startswith(".") and not partial.startswith("."):
                    continue
                if not name.lower().startswith(needle):
                    continue
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                names.append(name)
    except PermissionError:
        error = "permission_denied"
    except (FileNotFoundError, NotADirectoryError):
        error = "not_found"
    except OSError:
        error = "not_found"

    names.sort(key=lambda value: (value.lower(), value))
    truncated = len(names) > FS_COMPLETE_MAX_ENTRIES
    if truncated:
        names = names[:FS_COMPLETE_MAX_ENTRIES]
    payload: dict[str, Any] = {
        "parent": parent,
        "entries": [
            {"name": name, "path": os.path.join(parent, name)} for name in names
        ],
        "truncated": truncated,
    }
    if error is not None:
        payload["error"] = error
    return payload


def _directories_exist(paths: Any) -> dict[str, bool]:
    """Answer "is this a directory?" for a bounded batch, never raising.

    Keys are the caller's original strings, byte for byte, however the path had
    to be normalized to answer. The client matches by exact string, so a key it
    did not ask for reads as "not answered" -- which fails safe (the path stays
    visible) but silently switches stale-path filtering off with no error
    anywhere.
    """
    if not isinstance(paths, list):
        return {}
    result: dict[str, bool] = {}
    for candidate in paths[:FS_EXISTS_MAX_PATHS]:
        if not isinstance(candidate, str):
            continue
        try:
            expanded = (
                os.path.expanduser(candidate)
                if candidate.startswith("~")
                else candidate
            )
            result[candidate] = os.path.isdir(expanded)
        except Exception:  # noqa: BLE001 - a bad path is False, never a 500
            result[candidate] = False
    return result


def _expected_effect_verification(cwd: str | None, artifact: Any) -> str:
    """Classify a candidate effect without collapsing unsafe reads to absence.

    ``absent`` is returned only for a valid, in-root reference beneath an
    accessible structured worktree. Invalid references, inaccessible paths,
    directories, and non-file targets are ``unknown``. Existing owner
    settlement keeps using the boolean wrapper below and therefore remains
    fail-closed for every non-materialized state.
    """
    if not isinstance(cwd, str) or not cwd or not isinstance(artifact, str):
        return "unknown"
    prefix = "local-file:"
    if not artifact.startswith(prefix):
        return "unknown"
    reference = artifact.removeprefix(prefix)
    if not reference or "\\" in reference:
        return "unknown"
    path = Path(reference)
    if path.is_absolute() or len(path.parts) < 2:
        return "unknown"
    if any(part in {"", ".", ".."} for part in path.parts):
        return "unknown"
    if path.parts[0] != ".drover-native-canary":
        return "unknown"
    try:
        root = Path(cwd).resolve(strict=True)
        if not root.is_dir():
            return "unknown"
    except (OSError, ValueError, RuntimeError):
        return "unknown"
    # Do not resolve the target first: a dangling symlink resolves to a
    # missing path and would otherwise look like a safe absence. Every
    # supplied component must be a directly readable non-symlink directory,
    # until the final regular file (or genuinely missing child).
    target = root
    for index, part in enumerate(path.parts):
        target = target / part
        try:
            target.lstat()
        except FileNotFoundError:
            return "absent"
        except OSError:
            return "unknown"
        if target.is_symlink():
            return "unknown"
        if index < len(path.parts) - 1:
            if not target.is_dir():
                return "unknown"
            continue
        try:
            return "materialized" if target.is_file() else "unknown"
        except OSError:
            return "unknown"
    return "unknown"


def _materialized_expected_effect(cwd: str | None, artifact: Any) -> bool:
    """Compatibility wrapper for owner settlement's fail-closed check."""
    return _expected_effect_verification(cwd, artifact) == "materialized"


def _parse_auth_route(path: str) -> tuple[str, str | None, str] | None:
    parts = [unquote(part) for part in path.strip("/").split("/") if part]
    if len(parts) == 3 and parts[0] == "auth" and parts[2] in {"status", "start"}:
        return parts[1], None, parts[2]
    if len(parts) == 4 and parts[0] == "auth" and parts[2] == "flows":
        return parts[1], parts[3], "flow"
    if (
        len(parts) == 5
        and parts[0] == "auth"
        and parts[2] == "flows"
        and parts[4] in {"cancel", "input"}
    ):
        return parts[1], parts[3], parts[4]
    return None


def _valid_content_target_ids(value: Any) -> bool:
    if not isinstance(value, list) or not value or len(value) > 256:
        return False
    if any(
        not isinstance(item, str)
        or not item
        or len(item) > 256
        or item.strip() != item
        or item in {".", ".."}
        or "/" in item
        or "\\" in item
        for item in value
    ):
        return False
    return len(set(value)) == len(value)


def create_harness_server(
    *,
    listen_host: str,
    listen_port: int,
    state: HarnessDaemonState,
) -> HarnessHTTPServer:
    # Run before serving a single request: reconciliation must complete
    # before any client can observe a stale "running" row that no driver
    # backs. Called here (not only from run_harnessd) so tests that build
    # the server directly against a pre-seeded registry -- simulating a
    # restart -- get the same reconciliation a real daemon boot would.
    reconcile_structured_sessions(state)
    return HarnessHTTPServer((listen_host, listen_port), HarnessRequestHandler, state)


def _updater_status(state: HarnessDaemonState) -> dict[str, Any] | None:
    """This host's update state, or None when [update] is switched off.

    `updater` is a declared field, not an optional attribute: it is None
    whenever the config kill switch is off, and that is the only case this
    guards. A missing attribute should raise, not silently disable reporting.
    """
    updater = state.updater
    return updater.status() if updater is not None else None


def register_daemon_host(state: HarnessDaemonState) -> None:
    try:
        from drover import __version__ as drover_version

        state.registry.register_host(
            host_id=state.host_id,
            display_name=state.display_name,
            kind=state.kind,
            local_url=state.local_url,
            tailscale_url=state.tailscale_url,
            capabilities=state.capabilities(),
            agent_version=drover_version,
            update=_updater_status(state),
        )
    except Exception:
        return


def register_daemon_host_remote(state: HarnessDaemonState) -> dict[str, Any] | None:
    """Register, and return the hub's response body, or None on failure.

    The body is the hub-to-host control channel: it already carries
    content_consent, and now target_version too.
    """
    if not state.central_url:
        return None
    from drover import __version__ as drover_version

    payload = {
        "host_id": state.host_id,
        "display_name": state.display_name,
        "kind": state.kind,
        "local_url": state.local_url,
        "tailscale_url": state.tailscale_url,
        "status": "online",
        "connection_kind": "relay" if state.relay else "direct",
        "capabilities": state.capabilities(),
        # So the hub can see version skew across the fleet without asking.
        "agent_version": drover_version,
        "update": _updater_status(state),
    }
    return _post_central_json(state, "/harness/hosts", payload)


def _heartbeat_once(state: HarnessDaemonState) -> dict[str, Any] | None:
    """One beat: register, then act on whatever the hub said back.

    Split out of the loop so the wiring is testable without a thread and a
    fifteen-second sleep. That the loop discarded this body is precisely how
    fleet auto-update shipped inert.
    """
    body = register_daemon_host_remote(state)
    if body is None:
        return None
    # An empty body is a successful registration with nothing to say, so this
    # tests `is None` rather than truthiness; the watchdog reads this flag to
    # decide whether a freshly activated version can talk to the hub at all.
    state.registered_at_least_once = True
    _schedule_event_reconciliation(state)
    updater = state.updater
    if updater is not None:
        updater.observe(body)
        updater.maybe_activate()
    return body


def _reconcile_persisted_events(state: HarnessDaemonState) -> bool:
    """Complete one durable-ledger replay pass, retrying after hub recovery."""
    pusher = getattr(state, "pusher", None)
    if pusher is None:
        return True
    if not state.event_reconciliation_pending:
        return True
    with state.event_reconciliation_lock:
        if not state.event_reconciliation_pending:
            return True
        result = reconcile_unsent_events(
            state.registry,
            pusher,
            host_id=state.host_id,
        )
        if result is None:
            reason = (
                getattr(pusher, "reconciliation_deferred_reason", None)
                or "incomplete pass"
            )
            # A successful heartbeat already establishes hub reachability.
            # Pending ownership is per-session work, not a hub-health failure.
            logger = log.debug if reason == "session ownership pending" else log.warning
            logger("structured event reconciliation deferred: %s", reason)
            return False
        state.event_reconciliation_pending = False
        log.info("structured event reconciliation completed: offered=%d", result)
        return True


def _schedule_event_reconciliation(
    state: HarnessDaemonState,
) -> threading.Thread | None:
    """Wake one background replay worker without delaying heartbeat liveness."""
    pusher = getattr(state, "pusher", None)
    if pusher is None or not state.event_reconciliation_pending:
        return None
    with state.event_reconciliation_schedule_lock:
        if not state.event_reconciliation_pending:
            return None
        existing = getattr(state, "event_reconciliation_thread", None)
        if existing is not None and existing.is_alive():
            return existing
        thread = threading.Thread(
            target=_reconcile_persisted_events,
            args=(state,),
            name="drover-event-reconciliation",
            daemon=True,
        )
        state.event_reconciliation_thread = thread
        thread.start()
        return thread


def _rollback_watchdog(
    state: HarnessDaemonState,
    layout: RuntimeLayout,
    *,
    deadline_seconds: float = REGISTRATION_DEADLINE_SECONDS,
    sleep=time.sleep,
    restarter=default_restarter,
    activation: str = ACTIVATION_SYMLINK,
    in_place_venv: str = "",
    restart_units: Sequence[str] = (),
    sibling_restarter=default_sibling_restarter,
) -> None:
    """Undo a flip whose new version cannot reach the hub.

    Only ever does anything when a rollback marker is on disk, so on an
    ordinary start this reads the marker, finds none, and returns.
    """
    deadline = monotonic() + deadline_seconds
    while monotonic() < deadline and not state.registered_at_least_once:
        sleep(2)
    if verify_after_restart(
        layout,
        registered=state.registered_at_least_once,
        activation=activation,
        in_place_venv=in_place_venv,
    ):
        return
    # The symlink now points back at the previous version, but this process is
    # still the new one. The service manager owns the restart; asking it to
    # bounce us is what actually puts the old version back in memory.
    #
    # In in_place mode the rollback rewrote the shared venv too, so the same
    # reasoning as activation applies: a sibling restarted onto the version we
    # are undoing is still running it, and its lazy imports now come from the
    # rolled-back files. Siblings first, because our own restart ends this
    # process.
    if activation == ACTIVATION_IN_PLACE and restart_units:
        try:
            sibling_restarter(restart_units)
        except Exception:
            log.exception("could not restart services sharing the venv")
    restarter()


def _start_rollback_watchdog(
    state: HarnessDaemonState,
    layout: RuntimeLayout,
    *,
    activation: str = ACTIVATION_SYMLINK,
    in_place_venv: str = "",
    restart_units: Sequence[str] = (),
    deadline_seconds: float = REGISTRATION_DEADLINE_SECONDS,
) -> threading.Thread:
    thread = threading.Thread(
        target=_rollback_watchdog,
        args=(state, layout),
        kwargs={
            "activation": activation,
            "in_place_venv": in_place_venv,
            "restart_units": tuple(restart_units),
            "deadline_seconds": deadline_seconds,
        },
        name="drover-harnessd-watchdog",
        daemon=True,
    )
    thread.start()
    return thread


def start_remote_heartbeat(state: HarnessDaemonState) -> threading.Thread | None:
    if not state.central_url:
        return None

    def loop() -> None:
        while True:
            _heartbeat_once(state)
            time.sleep(15)

    thread = threading.Thread(
        target=loop, name="drover-harnessd-heartbeat", daemon=True
    )
    thread.start()
    return thread


def _post_central_json(
    state: HarnessDaemonState,
    path: str,
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    """POST to the hub and return its parsed body, or None on any failure.

    The body is the hub-to-host control channel. It already carried
    content_consent; target_version rides the same path rather than opening a
    second one.

    Note that an empty body is ``{}`` and means success. Callers must test
    ``is None`` rather than truthiness, or a hub with nothing to say will read
    as an unreachable hub.
    """
    if not state.central_url:
        return None
    base = state.central_url.rstrip("/")
    request = Request(
        f"{base}{path}",
        data=json.dumps(payload, sort_keys=True).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    if state.host_token:
        request.add_header("Authorization", f"Bearer {state.host_token}")
    try:
        with urlopen(request, timeout=5) as response:
            if not 200 <= response.status < 300:
                return None
            body = response.read(64 * 1024 + 1)
            if len(body) > 64 * 1024:
                return None
            try:
                parsed = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
            if not isinstance(parsed, dict):
                return None
            remote_consent = parsed.get("content_consent")
            if remote_consent is not None:
                if (
                    not isinstance(remote_consent, dict)
                    or set(remote_consent) != {"enabled", "epoch"}
                    or state.content_consent is None
                ):
                    return None
                state.content_consent.apply(
                    enabled=remote_consent["enabled"], epoch=remote_consent["epoch"]
                )
            return parsed
    except (OSError, URLError, ValueError):
        return None


def resolve_daemon_token(host_token: str | None) -> str:
    """--host-token flag > DROVER_API_TOKEN env > ~/.drover/api_token file > ''."""
    if host_token:
        return host_token
    env = resolve_api_token_env()
    if env:
        return env
    token_file = default_token_file()
    if token_file.exists():
        return token_file.read_text(encoding="utf-8").strip()
    return ""


def wire_event_pusher(state: HarnessDaemonState) -> EventPusher | None:
    """Point state.push_event at a started EventPusher when configured.

    Requires both a central URL and an API token; otherwise the no-op
    default stays and structured sessions still work locally (events just
    aren't pushed anywhere).
    """
    if not (state.central_url and state.api_token):
        return None
    pusher = EventPusher(state.central_url, state.api_token, registry=state.registry)
    pusher.start()
    state.push_event = pusher.push
    state.pusher = pusher
    _schedule_event_reconciliation(state)
    return pusher


def run_harnessd(
    *,
    host_id: str,
    display_name: str,
    kind: str,
    duckdb_path: Path,
    listen_host: str,
    listen_port: int,
    local_url: str | None = None,
    tailscale_url: str | None = None,
    central_url: str | None = None,
    host_token: str | None = None,
    relay: bool = False,
    advisory_content: "AdvisoryContentConfig | None" = None,
    content_consent_path: Path | None = None,
    cfg: "DroverConfig | None" = None,
) -> None:
    consent_path = content_consent_path or (
        Path(duckdb_path).parent / ".harness-content-consent.json"
    )
    content_consent = DurableContentConsent(
        consent_path,
        initial_enabled=bool(
            not central_url
            and advisory_content is not None
            and advisory_content.enabled
        ),
    )
    state = HarnessDaemonState(
        host_id=host_id,
        display_name=display_name,
        kind=kind,
        registry=HarnessRegistry(duckdb_path, write_outbox=False),
        pty=PtySessionManager(),
        presets=resolve_harness_presets(),
        local_url=local_url,
        tailscale_url=tailscale_url,
        central_url=central_url,
        host_token=host_token,
        relay=relay,
        advisory_content=advisory_content,
        content_consent=content_consent,
    )
    if cfg is not None and cfg.worktrees_dir is not None:
        # Off the data volume when configured: see DroverConfig.worktrees_dir.
        state.worktrees_dir = cfg.worktrees_dir
    state.api_token = resolve_daemon_token(host_token)
    state.host_token = state.api_token
    if not state.api_token:
        log.warning(
            "harnessd running WITHOUT auth: set DROVER_API_TOKEN or --host-token"
        )
    if cfg is not None and cfg.update_enabled:
        # Constructed here rather than passed into the state, because it takes
        # the state itself to ask whether this host is idle.
        layout = RuntimeLayout(config_home(), root=cfg.update_runtime_root)
        state.updater = HostUpdater(state, layout, cfg)
        # Resolved once, here, so the watchdog and the updater cannot disagree
        # about how this host activates.
        activation, in_place_venv = resolve_activation(cfg)
        warn_if_in_place_venv_is_unusable(activation, in_place_venv)
        _start_rollback_watchdog(
            state,
            layout,
            activation=activation,
            in_place_venv=in_place_venv,
            restart_units=cfg.update_restart_units,
            deadline_seconds=cfg.update_registration_deadline_seconds,
        )
    worktrees_dir = getattr(state, "worktrees_dir", None)
    owner_lock_fd = (
        claim_worktrees_directory(worktrees_dir) if worktrees_dir is not None else None
    )
    try:
        server = create_harness_server(
            listen_host=listen_host,
            listen_port=listen_port,
            state=state,
        )
        # This deliberately goes to stdout, rather than the logger, so a
        # supervisor can discover an ephemeral port without scraping its log
        # format.  It is emitted only after bind() succeeded.
        # `server_port` is supplied by the production HTTPServer.  Keep the
        # startup lifecycle test doubles deliberately small: they exercise
        # ordering, not socket binding.
        bound_port = getattr(server, "server_port", listen_port)
        print(f"LISTENING {listen_host}:{bound_port}", flush=True)
        # Capture only paths from the previous daemon run. The sweep itself runs
        # concurrently with serving, so scanning the directory later could pick
        # up and remove a new session's still-clean worktree.
        try:
            stale_worktree_paths = (
                tuple(worktrees_dir.iterdir())
                if worktrees_dir is not None and worktrees_dir.is_dir()
                else ()
            )
        except OSError:
            log.exception("could not list stale session worktrees")
            stale_worktree_paths = ()
        # Bind before any historical replay starts. A large durable ledger must
        # never hold the daemon socket closed or trip the updater's liveness
        # watchdog during an otherwise healthy restart.
        # Reject direct-mode registration before any background producer can
        # race DuckDB teardown while this short-lived process exits.
        register_daemon_host(state)
        initial_heartbeat = _heartbeat_once(state)
        if (
            not relay
            and isinstance(initial_heartbeat, dict)
            and initial_heartbeat.get("relay_required") is True
        ):
            log.error(
                "refusing to start direct harnessd for bound host %s; restart with --relay",
                state.host_id,
            )
            state.pty.close_all()
            state.auth.close_all()
            server.server_close()
            return
        pusher = wire_event_pusher(state)
        # The first pass is asynchronous: a slow Codex app-server startup
        # must not hold either daemon startup or a future relay request open.
        provider_usage_cache = getattr(state, "provider_usage_cache", None)
        if provider_usage_cache is not None:
            provider_usage_cache.start()
        lifecycle_worktree_inventory_cache = getattr(
            state, "lifecycle_worktree_inventory_cache", None
        )
        if lifecycle_worktree_inventory_cache is not None:
            lifecycle_worktree_inventory_cache.start()
        start_remote_heartbeat(state)
        # After create_harness_server, and on its *bound* port: announcing a live
        # relay before the socket is bound gives the hub a window in which every
        # proxied call 502s, and listen_port is 0 whenever the port is ephemeral.
        # Binding is enough - connections queue in the backlog until serve_forever.
        relay_client: RelayClient | None = None
        if relay:
            if state.central_url and state.api_token:
                relay_client = RelayClient(
                    state.central_url,
                    state.host_id,
                    state.api_token,
                    bound_port,
                )
                relay_client.start()
            else:
                # Serving locally is still useful; the hub just cannot reach us.
                log.error(
                    "--relay ignored: it needs both --central-url and an API token"
                )

        # A cold Git worktree scan can take longer than the liveness watchdog.
        # Start it only after the socket is bound, and never make serving wait for
        # it. The sweep retains worktrees with uncommitted or committed work.
        # A duplicate fd keeps ownership held if shutdown starts mid-sweep.
        sweep_lock_fd = os.dup(owner_lock_fd) if owner_lock_fd is not None else None

        def reclaim_stale_worktrees() -> None:
            try:
                if worktrees_dir is None:
                    return
                try:
                    reclaimed = reclaim_stale_session_worktrees(
                        worktrees_dir, candidates=stale_worktree_paths
                    )
                    if any(reclaimed.values()):
                        log.info("reclaimed stale session worktrees: %s", reclaimed)
                except Exception:  # noqa: BLE001 - cleanup must never block startup
                    log.exception("stale session worktree sweep failed")
            finally:
                if sweep_lock_fd is not None:
                    os.close(sweep_lock_fd)

        try:
            threading.Thread(
                target=reclaim_stale_worktrees,
                name="drover-stale-worktree-sweep",
                daemon=True,
            ).start()
        except Exception:
            if sweep_lock_fd is not None:
                os.close(sweep_lock_fd)
            raise
        try:
            server.serve_forever()
        finally:
            state.pty.close_all()
            state.auth.close_all()
            provider_usage_cache = getattr(state, "provider_usage_cache", None)
            if provider_usage_cache is not None:
                provider_usage_cache.stop()
            lifecycle_worktree_inventory_cache = getattr(
                state, "lifecycle_worktree_inventory_cache", None
            )
            if lifecycle_worktree_inventory_cache is not None:
                lifecycle_worktree_inventory_cache.stop()
            if relay_client is not None:
                relay_client.stop()
            if pusher is not None:
                pusher.stop()
            server.server_close()
    finally:
        if owner_lock_fd is not None:
            os.close(owner_lock_fd)
        # A pinned host-local spool owns DuckDB's write lock. Release it only
        # after every daemon worker and server socket have stopped.
        close_control_plane_connections()


def _command_label(command: Any) -> str:
    if isinstance(command, str):
        return command
    if isinstance(command, list | tuple):
        return " ".join(str(part) for part in command)
    return str(command)


def _pty_session_json(session) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "command": list(session.command),
        "cwd": str(session.cwd) if session.cwd else None,
        "pid": session.pid,
        "status": "running",
    }


#: Finished sessions in one ``GET /sessions`` page when the caller names no
#: number, and the most it may ask for. The same numbers as the hub's fleet
#: render (``archived_session_limit`` / ``MAX_ARCHIVED_SESSION_LIMIT`` in
#: server/metrics.py), so a host and the hub agree on what "recent" means.
SESSION_LIST_DEFAULT_ARCHIVED = 20
SESSION_LIST_MAX_ARCHIVED = 100


def _session_list_archived_limit(params: Mapping[str, list[str]]) -> int:
    """Read ``?archived=N``, clamped; anything unreadable is the default.

    Clamped rather than rejected for the reason the hub's
    ``_archived_limit_kwargs`` gives: a stray query string on a polled
    listing should cost history, not the whole response.
    """
    raw = params.get("archived")
    if not raw:
        return SESSION_LIST_DEFAULT_ARCHIVED
    try:
        value = int(raw[0])
    except (TypeError, ValueError):
        return SESSION_LIST_DEFAULT_ARCHIVED
    return max(0, min(value, SESSION_LIST_MAX_ARCHIVED))


def _encode_archived_cursor(row: Any) -> str:
    """Opaque cursor for the page after ``row``: its sort key, verbatim.

    ``updated_at`` is serialized exactly as the column returned it (naive on
    DuckDB, aware on PostgreSQL) so it compares in the column's own frame when
    it comes back; normalizing it would shift the cursor by a UTC offset.
    """
    updated_at = row.updated_at
    stamp = updated_at.isoformat() if isinstance(updated_at, datetime) else ""
    raw = json.dumps([stamp, row.session_id], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_archived_cursor(
    params: Mapping[str, list[str]],
) -> tuple[datetime, str] | None:
    """Parse ``?archived_cursor=``; raise ``ValueError`` if it is not ours."""
    raw = params.get("archived_cursor")
    if not raw or not raw[0]:
        return None
    token = raw[0]
    try:
        decoded = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        stamp, session_id = json.loads(decoded.decode("utf-8"))
        if not isinstance(stamp, str) or not isinstance(session_id, str):
            raise ValueError("cursor fields must be strings")
        return datetime.fromisoformat(stamp), session_id
    except (binascii.Error, UnicodeDecodeError, TypeError) as exc:
        raise ValueError("malformed archived cursor") from exc


def _is_archived_status(status: Any) -> bool:
    return status in ARCHIVED_SESSION_STATUSES


def _session_listing_rank(session: Mapping[str, Any]) -> int:
    if _is_archived_status(session.get("status")):
        return 2
    return 0 if session.get("awaiting") else 1


def _structured_session_row_json(registry_session: Any) -> dict[str, Any]:
    """The single definition of a structured session's listing shape.

    Both the per-id lookup and the batched listing format rows through here so
    the two paths cannot drift.
    """
    return {
        "session_id": registry_session.session_id,
        "client_session_id": registry_session.client_session_id,
        "parent_session_id": registry_session.parent_session_id,
        "harness": registry_session.harness,
        "command": registry_session.command,
        "cwd": registry_session.cwd,
        "pid": None,
        "status": registry_session.status,
        "mode": registry_session.mode or "structured",
        "awaiting": registry_session.effective_awaiting,
        "attention_id": registry_session.attention_id,
        "model": registry_session.model,
        "thinking_effort": registry_session.thinking_effort,
        "last_activity": (
            registry_session.last_activity.isoformat()
            if registry_session.last_activity
            else None
        ),
    }


def _harness_name_for_command(command: tuple[str, ...]) -> str:
    # Legacy, read-only: labels a terminal with no registry row for the
    # transcript viewer. Never used to choose a launch mode or resume.
    command_text = " ".join(str(part) for part in command)
    if "claude" in command_text:
        return "claude-code"
    if "codex" in command_text:
        return "codex"
    if "agy" in command_text or "antigravity" in command_text:
        return "agy"
    return "shell"


def _event_json(event: Any) -> dict[str, Any]:
    item = dict(event.__dict__)
    payload_status = item.pop("payload_status", None)
    if getattr(payload_status, "state", None) == "unavailable":
        item["payload_unavailable"] = {
            "reason": getattr(payload_status, "reason", None)
        }
    created_at = item.get("created_at")
    if hasattr(created_at, "isoformat"):
        item["created_at"] = created_at.isoformat()
    return item


class _TerminalMirror:
    """Off-loop writer for the terminal loop's audit bookkeeping.

    Recording used to happen inline in the echo path: every keystroke paid
    an input-event append, then its echo paid a transcript append plus an
    output-event append — each a fresh DuckDB connect window under the
    registry's process-wide lock (~300-500ms per key on a busy host,
    measured; see ``append_events_if_new``'s docstring for the lock
    economics). The loop now sends wire frames immediately and queues
    records here; one worker thread per attachment drains the queue and
    pays a single connect window per batch. Recording stays durable and
    idempotent (caller-generated event_ids), just not on the echo's clock.
    """

    def __init__(self, registry: HarnessRegistry) -> None:
        self._registry = registry
        self._queue: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue(
            maxsize=TERMINAL_MIRROR_QUEUE_MAX
        )
        self._closing = threading.Event()
        self._drop_lock = threading.Lock()
        self._gap_counts: dict[str, int] = {}
        self._overflow_dropped = 0
        self._thread = threading.Thread(
            target=self._run, name="terminal-mirror", daemon=True
        )
        self._thread.start()

    def record_event(self, record: dict[str, Any]) -> None:
        if self._closing.is_set():
            self._note_overflow(record)
            return
        try:
            self._queue.put_nowait(("event", record))
        except queue.Full:
            self._note_overflow(record)

    def stop(self, timeout_s: float = 5.0) -> None:
        """Flush queued records and stop the worker (bounded wait)."""
        self._closing.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            # The worker wakes on its bounded get and observes `_closing`
            # after draining. Blocking here would move registry backpressure
            # onto terminal teardown.
            pass
        self._thread.join(timeout=timeout_s)

    def _run(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._closing.is_set() and self._queue.empty():
                    self._flush_gap_markers()
                    return
                continue
            batch = [] if item is None else [item]
            while len(batch) < TERMINAL_MIRROR_BATCH_MAX:
                try:
                    extra = self._queue.get_nowait()
                except queue.Empty:
                    break
                if extra is not None:
                    batch.append(extra)
            self._flush(batch)
            self._flush_gap_markers()
            if self._closing.is_set() and self._queue.empty():
                self._flush_gap_markers()
                return

    def _note_overflow(self, record: dict[str, Any]) -> None:
        record_dropped_events()
        with self._drop_lock:
            self._overflow_dropped += 1
            session_id = str(record.get("session_id") or "").strip()
            if session_id:
                self._gap_counts[session_id] = self._gap_counts.get(session_id, 0) + 1
            dropped = self._overflow_dropped
        if dropped == 1 or dropped % 1000 == 0:
            log.warning(
                "terminal mirror dropped %d event(s): registry writer behind",
                dropped,
            )

    def _flush_gap_markers(self) -> None:
        with self._drop_lock:
            pending, self._gap_counts = self._gap_counts, {}
        for session_id, count in pending.items():
            try:
                self._registry.append_event(
                    session_id=session_id,
                    event_type="transcript.gap",
                    payload={"dropped": count},
                    normalized_type="status",
                )
            except Exception:
                with self._drop_lock:
                    self._gap_counts[session_id] = (
                        self._gap_counts.get(session_id, 0) + count
                    )

    def _flush(self, batch: list[tuple[str, dict[str, Any]]]) -> None:
        events = [record for kind, record in batch if kind == "event"]
        if not events:
            return
        # Same never-raise stance as _safe_append_event: a locked or failing
        # registry must never take the terminal down with it. But a bare
        # swallow lost the events forever and invisibly, so retry first --
        # DuckDB write-write conflicts under concurrent writers are
        # transient -- and count whatever still cannot be written.
        for attempt in range(3):
            try:
                self._registry.append_events_if_new(events)
                return
            except Exception:
                if attempt < 2:
                    time.sleep(0.05 * (attempt + 1))
        record_dropped_events(len(events))
        # Leave a marker so the transcript shows a hole instead of quietly
        # reading as complete. Best-effort by definition: if the registry is
        # down hard, this fails too and only the counter records the loss.
        try:
            self._registry.append_event(
                session_id=events[0].get("session_id", ""),
                event_type="transcript.gap",
                payload={"dropped": len(events)},
                normalized_type="status",
            )
        except Exception:
            pass


def _build_mirror_event(
    mirror: _TerminalMirror,
    *,
    session_id: str,
    event_type: str,
    harness: str | None,
    payload: dict[str, Any] | None = None,
    normalized_type: str | None = None,
    normalized_source: str | None = None,
    content_preview: str | None = None,
) -> HarnessEvent:
    """Build a terminal event locally and queue its durable write.

    The returned event feeds the wire mirror frame without a DB read-back;
    ``append_events_if_new`` re-runs the same ``normalize_harness_event``
    on the queued record, so the stored row matches the wire frame.
    """
    normalized = normalize_harness_event(
        event_type=event_type,
        payload=payload,
        harness=harness,
        normalized_type=normalized_type,
        normalized_source=normalized_source,
        content_preview=content_preview,
    )
    event = HarnessEvent(
        event_id=f"harness-event-{uuid4()}",
        session_id=session_id,
        event_type=event_type,
        normalized_type=normalized["normalized_type"],
        normalized_source=normalized["normalized_source"],
        content_preview=normalized["content_preview"],
        payload=payload or {},
        created_at=datetime.now(timezone.utc),
    )
    mirror.record_event(
        {
            "event_id": event.event_id,
            "session_id": session_id,
            "event_type": event_type,
            "payload": payload,
            "harness": harness,
            "normalized_type": normalized_type,
            "normalized_source": normalized_source,
            "content_preview": content_preview,
            "created_at": event.created_at,
        }
    )
    return event


def _redact_terminal_text(text: str) -> str:
    # Minimal first-pass redaction. Richer secret scanning belongs in a later slice.
    redacted = text
    for marker in ("TOKEN=", "API_KEY=", "SECRET=", "PASSWORD="):
        index = redacted.find(marker)
        if index == -1:
            continue
        start = index + len(marker)
        end = start
        while end < len(redacted) and not redacted[end].isspace():
            end += 1
        redacted = f"{redacted[:start]}[REDACTED]{redacted[end:]}"
    return redacted
