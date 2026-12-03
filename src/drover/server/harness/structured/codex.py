"""Codex structured driver (per-turn respawn).

Wire shapes are grounded in ``tests/fixtures/structured/FINDINGS.md`` (Task
0's live probe of ``codex-cli`` 0.142.4). Two load-bearing findings that
diverge from the original brief (see FINDINGS.md sec 2 and
``.superpowers/sdd/task-4-brief.md``'s header note, which the findings
supersede):

1. There is no ``codex proto`` subcommand in this build and no persistent
   bidirectional process the way Claude Code's ``stream-json`` mode works.
   Every turn is a fresh, short-lived ``codex exec --json`` (or
   ``codex exec resume <thread_id> --json`` for follow-ups) subprocess that
   streams NDJSON on stdout and exits once the turn completes. This mirrors
   the plan's Gemini driver shape, so ``CodexDriver`` does NOT subclass
   ``ProcessDriver`` -- it owns per-turn subprocesses directly.
2. ``codex exec`` (headless/non-interactive mode) has no wire-level
   approval channel at all: its default read-only sandbox silently denies
   disallowed operations and surfaces the failure to the model as a normal
   ``command_execution`` result, rather than emitting an
   ``exec_approval_request``-shaped event. Sandbox escalation flags (e.g.
   ``-s workspace-write``, ``-s danger-full-access``) are how a caller
   gets write access instead. This driver passes
   ``--sandbox danger-full-access`` on the first turn and the equivalent
   ``-c sandbox_mode=danger-full-access`` on resume turns (the ``resume``
   subcommand does not accept ``--sandbox``): the default resolved sandbox
   (workspace-write for trusted projects) keeps ``.git`` read-only and
   network off, which silently breaks every commit/push a session
   attempts, and with ``approval_policy: never`` there is no prompt to
   escalate through. Filesystem isolation is provided one level up by the
   daemon, which runs codex sessions in per-session git worktrees (see
   ``drover.server.harness.worktree``). ``answer_permission`` still always
   raises.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from drover.server.harness.structured.driver import EmitFn, StructuredMessage
from drover.server.harness.structured.git_changes import capture_head, changed_paths

_STDERR_TAIL_LINES = 20
_BOUND_WORK_MCP_ENV_KEYS = (
    "DROVER_WORK_CONTROL_URL",
    "DROVER_WORK_RUN_KEY",
    "DROVER_WORK_GOAL_ID",
    "DROVER_WORK_ITEM_NUMBER",
    "DROVER_MCP_TOKEN",
)


def _bound_work_mcp_profile(
    env: dict[str, str], overrides: list[str]
) -> tuple[str, Path, str] | None:
    """Persist one exact stdio-MCP profile for a signed work run.

    ``codex exec resume`` preserves a native thread's history, but Codex only
    starts a stdio MCP server from a named profile on that path.  The profile
    contains command shape and environment *names*, never the loopback route,
    bearer, or signed binding values.  Keying it by the opaque run key keeps
    concurrent signed runs from sharing mutable configuration.
    """
    if not overrides:
        return None
    run_key = env.get("DROVER_WORK_RUN_KEY")
    if not isinstance(run_key, str) or not run_key:
        return None
    home_text = env.get("CODEX_HOME")
    home = Path(home_text) if home_text else Path.home() / ".codex"
    if not home.is_absolute() or not home.is_dir():
        raise RuntimeError("bound work MCP profile directory is unavailable")

    name = "drover-work-" + hashlib.sha256(run_key.encode()).hexdigest()[:24]
    path = home / f"{name}.config.toml"
    contents = (
        "[mcp_servers.drover]\n"
        f"command = {json.dumps(sys.executable)}\n"
        "args = " + json.dumps(["-m", "drover.server.work_queue.worker_mcp"]) + "\n"
        "env_vars = "
        + json.dumps(
            [
                "DROVER_WORK_CONTROL_URL",
                "DROVER_MCP_TOKEN",
                "DROVER_WORK_RUN_KEY",
                "DROVER_WORK_GOAL_ID",
                "DROVER_WORK_ITEM_NUMBER",
                "PYTHONPATH",
            ]
        )
        + "\n"
    )
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        try:
            if path.is_symlink() or path.read_text() != contents:
                raise RuntimeError("bound work MCP profile does not match run")
        except OSError as exc:
            raise RuntimeError("bound work MCP profile is unavailable") from exc
    except OSError as exc:
        raise RuntimeError("bound work MCP profile is unavailable") from exc
    else:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
    return name, path, contents


def default_command(binary: str | None = None) -> list[str]:
    from drover.server.staging_credentials import codex_command

    return codex_command([binary or shutil.which("codex") or "codex"])


def _catalog_number(value: Any) -> float | None:
    """Return a finite catalog number, rejecting booleans and malformed values."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def resolve_effective_context_window(
    model: str | None, *, codex_home: Path | None = None
) -> int | None:
    """Resolve Codex's runtime context limit from its local model catalog."""
    if not model:
        return None
    home = codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        catalog = json.loads((home / "models_cache.json").read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list):
        return None
    for entry in models:
        if not isinstance(entry, dict) or entry.get("slug") != model:
            continue
        context_window = _catalog_number(entry.get("context_window"))
        effective_percent = _catalog_number(
            entry.get("effective_context_window_percent")
        )
        if (
            context_window is None
            or context_window <= 0
            or effective_percent is None
            or not 0 < effective_percent <= 100
        ):
            return None
        return round(context_window * effective_percent / 100)
    return None


def resolve_last_context_input_tokens(
    thread_id: str | None, *, codex_home: Path | None = None
) -> int | None:
    """Read the latest request's prompt usage from Codex's native transcript."""
    if not thread_id:
        return None
    home = codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        transcripts = list((home / "sessions").glob(f"**/*{thread_id}*.jsonl"))
    except OSError:
        return None
    if not transcripts:
        return None
    try:
        transcript = max(transcripts, key=lambda path: path.stat().st_mtime)
        latest: int | None = None
        with transcript.open(errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = event.get("payload") if isinstance(event, dict) else None
                if not isinstance(payload, dict):
                    continue
                event_type = payload.get("type")
                if event_type == "task_started":
                    latest = None
                    continue
                if event_type != "token_count":
                    continue
                info = payload.get("info")
                usage = info.get("last_token_usage") if isinstance(info, dict) else None
                value = usage.get("input_tokens") if isinstance(usage, dict) else None
                number = _catalog_number(value)
                if number is not None and number >= 0:
                    latest = round(number)
        return latest
    except OSError:
        return None


def _bound_work_mcp_overrides(env: dict[str, str]) -> list[str]:
    """Return ephemeral stdio-MCP config for one signed coordinator worker.

    The bridge talks to the existing authenticated hub control route.  It does
    not create an HTTP MCP listener or edit the shared CODEX_HOME.
    """
    if not all(
        isinstance(env.get(key), str) and env[key] for key in _BOUND_WORK_MCP_ENV_KEYS
    ):
        return []
    try:
        parsed = urlparse(env["DROVER_WORK_CONTROL_URL"])
    except ValueError:
        return []
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        return []
    try:
        if parsed.port is None or not 1 <= parsed.port <= 65535:
            return []
        if int(env["DROVER_WORK_ITEM_NUMBER"]) <= 0:
            return []
    except ValueError:
        return []
    return [
        f"mcp_servers.drover.command={json.dumps(sys.executable)}",
        "mcp_servers.drover.args="
        + json.dumps(["-m", "drover.server.work_queue.worker_mcp"]),
        "mcp_servers.drover.env_vars="
        + json.dumps(
            [
                "DROVER_WORK_CONTROL_URL",
                "DROVER_MCP_TOKEN",
                "DROVER_WORK_RUN_KEY",
                "DROVER_WORK_GOAL_ID",
                "DROVER_WORK_ITEM_NUMBER",
                "PYTHONPATH",
            ]
        ),
    ]


def _bound_work_mcp_receipt(
    command: list[str], env: dict[str, str], overrides: list[str]
) -> dict[str, object] | None:
    """Describe a configured child bridge without exposing its route or bearer.

    Codex reports a native thread only after its child process begins.  That
    event is the narrowest durable point where Drover can correlate the
    launch-bound MCP configuration with a particular child without retaining
    raw argv, environment values, or stderr.
    """
    if not overrides or not command:
        return None
    executable = command[0]
    resolved = shutil.which(executable, path=env.get("PATH"))
    if resolved is None and os.path.isabs(executable):
        resolved = executable
    try:
        identity = str(Path(resolved or executable).resolve())
    except OSError:
        identity = Path(resolved or executable).name
    return {
        "state": "launch_configured",
        "server": "drover",
        "override_count": len(overrides),
        "bound_key_names": list(_BOUND_WORK_MCP_ENV_KEYS),
        # Codex's NDJSON protocol has no MCP-startup handshake.  A later
        # mcp_tool_call may provide one of the allowlisted categories below.
        "startup_status": "unreported",
        "executable": identity,
    }


class CodexDriver:
    """Owns one `codex exec` subprocess per turn; no persistent process."""

    def __init__(
        self,
        command: list[str],
        cwd: str | None,
        emit: EmitFn,
        *,
        native_session_id: str | None = None,
        env: dict[str, str] | None = None,
        context_window_resolver: Callable[[str | None], int | None] | None = None,
        context_input_resolver: Callable[[str | None], int | None] | None = None,
    ) -> None:
        self.command = command
        self.cwd = cwd
        self.emit = emit
        self._thread_id = native_session_id
        self.env = {**os.environ, **(env or {})}
        self._context_window_resolver = (
            context_window_resolver or resolve_effective_context_window
        )
        self._context_input_resolver = (
            context_input_resolver or resolve_last_context_input_tokens
        )
        # _turn_lock guards _turn_active/_turn_process/_turn_thread. A turn
        # is "in flight" from send_turn setting _turn_active (under the
        # lock) until the worker's finally clears it -- never inferred from
        # Thread.is_alive(), which is False for a created-but-not-started
        # Thread and would let two interleaved send_turn calls both pass.
        # The Popen is also created inside send_turn under the lock, BEFORE
        # the worker starts, so interrupt()/close() always see the live
        # process handle whenever a turn is in flight (no startup window).
        self._turn_lock = threading.Lock()
        self._turn_active = False
        self._turn_process: subprocess.Popen[str] | None = None
        self._turn_thread: threading.Thread | None = None
        self._turn_model: str | None = None
        self._stderr_tail: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)
        self._closed = False
        self._git_base: str | None = None
        self._git_turn_id: str | None = None
        self._bound_work_mcp_overrides = _bound_work_mcp_overrides(self.env)
        self._bound_work_mcp_profile = _bound_work_mcp_profile(
            self.env, self._bound_work_mcp_overrides
        )
        self._bound_work_mcp_receipt = _bound_work_mcp_receipt(
            self.command, self.env, self._bound_work_mcp_overrides
        )

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        self.emit(
            StructuredMessage(
                type="status",
                role="system",
                text="ready",
                payload={"awaiting": "input"},
            )
        )

    def is_alive(self) -> bool:
        return not self._closed

    def has_turn_in_flight(self) -> bool:
        """Whether any part of a turn is still running (drover#236).

        `is_alive` only means nobody has closed the session: between turns a
        per-turn driver owns no process at all. The worker thread is checked
        as well as the flag because it clears the flag before emitting the
        turn's final error/exit events, and those must land before a restart.
        """
        with self._turn_lock:
            worker = self._turn_thread
            return self._turn_active or (worker is not None and worker.is_alive())

    def interrupt(self) -> None:
        with self._turn_lock:
            process = self._turn_process
        if process is not None and process.poll() is None:
            process.terminate()

    def close(self) -> None:
        self._closed = True
        with self._turn_lock:
            process = self._turn_process
            worker = self._turn_thread
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        if worker is not None:
            worker.join(timeout=5)
        # If the join timed out (worker wedged mid-turn), re-check for a
        # still-live subprocess so nothing leaks past close().
        with self._turn_lock:
            process = self._turn_process
        if process is not None and process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        self._remove_bound_work_mcp_profile()

    def _remove_bound_work_mcp_profile(self) -> None:
        profile = self._bound_work_mcp_profile
        if profile is None:
            return
        _, path, contents = profile
        try:
            if not path.is_symlink() and path.read_text() == contents:
                path.unlink()
        except OSError:
            # A stale profile has no route, bearer, or signed binding values.
            # Never delete an unrecognised replacement during teardown.
            return

    # -- turns -----------------------------------------------------------------

    def send_turn(
        self,
        text: str,
        turn_id: str,
        images: list | None = None,
        model: str | None = None,
        thinking_effort: str | None = None,
    ) -> None:
        del images  # [Attached image: <path>] lines in the text are the channel here
        with self._turn_lock:
            if self._turn_active:
                raise RuntimeError("turn already in flight")
            if self._closed:
                raise RuntimeError("driver is closed")
            self._stderr_tail.clear()
            self._turn_model = model
            self._git_base = capture_head(self.cwd)
            self._git_turn_id = turn_id
            try:
                process = subprocess.Popen(
                    self._argv_for(text, model=model, thinking_effort=thinking_effort),
                    cwd=self.cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=self.env,
                )
            except Exception:
                self._turn_model = None
                raise
            worker = threading.Thread(
                target=self._run_turn,
                args=(process, turn_id, self._turn_model),
                daemon=True,
            )
            self._turn_active = True
            self._turn_process = process
            self._turn_thread = worker
            worker.start()

    def _argv_for(
        self,
        text: str,
        *,
        model: str | None = None,
        thinking_effort: str | None = None,
    ) -> list[str]:
        command = list(self.command)
        if self._bound_work_mcp_profile is not None:
            command.extend(["-p", self._bound_work_mcp_profile[0]])
        else:
            for override in self._bound_work_mcp_overrides:
                command.extend(["-c", override])
        if model:
            command.extend(["--model", model])
        if thinking_effort:
            command.extend(["-c", f'model_reasoning_effort="{thinking_effort}"'])
        # The trailing ``--`` ends option parsing so the prompt stays
        # positional however it begins. Without it a prompt written as an
        # ordinary markdown bullet list aborts the turn at arg-parse with
        # "unexpected argument '- ' found" -- the same clap failure family as
        # the ``--sandbox`` note below, except the prompt is user content and
        # cannot be sanitised away.
        if self._thread_id is None:
            return command + [
                "exec",
                "--json",
                "--skip-git-repo-check",
                "--sandbox",
                "danger-full-access",
                "--",
                text,
            ]
        # ``codex exec resume`` does NOT accept ``--sandbox`` (that flag lives
        # only on the parent ``codex exec``); passing it aborts the follow-up
        # turn at arg-parse with "unexpected argument '--sandbox' found". The
        # config override is the supported equivalent on the resume path.
        return command + [
            "exec",
            "resume",
            self._thread_id,
            "--json",
            "--skip-git-repo-check",
            "-c",
            "sandbox_mode=danger-full-access",
            "--",
            text,
        ]

    def _run_turn(
        self, process: subprocess.Popen[str], turn_id: str, model: str | None
    ) -> None:
        try:
            returncode = self._pump_turn(process, model=model)
            # Failed/interrupted turns may never send turn.completed, but
            # their shell edits still belong in the durable memory stream.
            for message in self._file_evidence():
                self.emit(message)
        finally:
            with self._turn_lock:
                self._turn_process = None
                self._turn_active = False
                self._turn_model = None
        if returncode != 0:
            tail = "\n".join(self._stderr_tail)
            self.emit(
                StructuredMessage(
                    type="error",
                    role="system",
                    text=tail or f"codex exec exited with code {returncode}",
                    payload={"returncode": returncode},
                    turn_id=turn_id,
                )
            )
        self.emit(
            StructuredMessage(
                type="status",
                role="system",
                text="turn exited",
                payload={"exited": returncode},
                turn_id=turn_id,
            )
        )

    def _file_evidence(self) -> list[StructuredMessage]:
        base = self._git_base
        self._git_base = None
        if not base or not self.cwd:
            return []
        paths = changed_paths(self.cwd, base)
        if not paths:
            return []
        return [
            StructuredMessage(
                type="tool_result",
                role="tool",
                text="Git file changes recorded at turn boundary",
                payload={
                    "source": "git_diff",
                    "base_sha": base,
                    "changes": [{"path": path} for path in paths],
                },
                turn_id=self._git_turn_id,
            )
        ]

    def _pump_turn(self, process: subprocess.Popen[str], *, model: str | None) -> int:
        stderr_thread = threading.Thread(
            target=self._pump_stderr, args=(process,), daemon=True
        )
        stderr_thread.start()
        assert process.stdout is not None
        for line in process.stdout:
            line = line.rstrip("\n")
            if not line.strip():
                continue  # blank lines are keepalive/noise, not output
            for message in self.parse_line(line, model=model):
                self.emit(message)
        returncode = process.wait()
        # Drain stderr fully before reading self._stderr_tail, so the error
        # message's stderr tail is complete rather than racy (same
        # discipline Task 2's ProcessDriver applies to its stdout pump).
        stderr_thread.join(timeout=2)
        return returncode

    def _pump_stderr(self, process: subprocess.Popen[str]) -> None:
        assert process.stderr is not None
        for line in process.stderr:
            self._stderr_tail.append(line.rstrip("\n"))

    # -- parsing ---------------------------------------------------------------

    def parse_line(
        self, line: str, *, model: str | None = None
    ) -> list[StructuredMessage]:
        try:
            obj: dict[str, Any] = json.loads(line)
        except json.JSONDecodeError:
            return [
                StructuredMessage(
                    type="raw",
                    role="system",
                    text=line,
                    payload={"stream": "stdout"},
                )
            ]
        kind = obj.get("type")
        if kind == "thread.started":
            self._thread_id = obj.get("thread_id")
            payload: dict[str, Any] = {"native_session_id": obj.get("thread_id"), **obj}
            if self._bound_work_mcp_receipt is not None:
                payload["bound_work_mcp"] = self._bound_work_mcp_receipt
            return [
                StructuredMessage(
                    type="status",
                    role="system",
                    text="thread started",
                    payload=payload,
                )
            ]
        if kind == "turn.started":
            return [
                StructuredMessage(type="status", role="system", text=kind, payload=obj)
            ]
        if kind == "item.started":
            return self._on_item_started(obj)
        if kind == "item.completed":
            return self._on_item_completed(obj)
        if kind == "turn.completed":
            payload: dict[str, Any] = {
                "turn_complete": True,
                "awaiting": "input",
                "usage": obj.get("usage"),
            }
            try:
                context_input_tokens = self._context_input_resolver(self._thread_id)
            except Exception:
                context_input_tokens = None
            if context_input_tokens is not None:
                payload["context_input_tokens"] = context_input_tokens
            if model:
                payload["model"] = model
                try:
                    context_window = self._context_window_resolver(model)
                except Exception:
                    context_window = None
                if context_window is not None:
                    payload["model_context_window"] = context_window
            # Record before the completion marker can trigger summarization.
            return self._file_evidence() + [
                StructuredMessage(
                    type="status",
                    role="system",
                    text="turn complete",
                    payload=payload,
                )
            ]
        if kind == "commands_changed":
            # Codex emits this after a completed turn when its command list is
            # refreshed.  It is durable protocol metadata, not a new terminal
            # or attention state.
            return [
                StructuredMessage(
                    type="metadata", role="system", text=kind, payload=obj
                )
            ]
        if isinstance(kind, str) and ("error" in kind or "failed" in kind):
            return [
                StructuredMessage(type="error", role="system", text=kind, payload=obj)
            ]
        # Any other valid-JSON event kind not enumerated above (protocol
        # drift) degrades to a typed status message, never to "raw" --
        # "raw" is reserved for lines that failed to parse as JSON at all.
        return [
            StructuredMessage(type="status", role="system", text=str(kind), payload=obj)
        ]

    def _on_item_started(self, obj: dict[str, Any]) -> list[StructuredMessage]:
        item = obj.get("item") or {}
        if item.get("type") == "command_execution":
            return [
                StructuredMessage(
                    type="tool_action",
                    role="assistant",
                    text=str(item.get("command") or ""),
                    payload={
                        "tool": "shell",
                        "tool_use_id": item.get("id"),
                        "input": {"command": item.get("command")},
                        **item,
                    },
                )
            ]
        return []  # e.g. agent_message item.started, if it ever occurs

    @staticmethod
    def _tool_result_failure_category(output: object) -> str | None:
        """Classify only a structured daemon authentication response.

        Tool output stays in the transcript.  This metadata is deliberately
        narrower than text matching: it accepts exactly the daemon's JSON
        authorization response and nothing an assistant merely says.
        """
        if not isinstance(output, str):
            return None
        try:
            payload = json.loads(output)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if payload == {"error": "authentication required"}:
            return "authentication_required"
        return None

    @staticmethod
    def _mcp_error_category(error: object) -> str:
        """Return an allowlisted category without retaining child error text."""
        if not isinstance(error, str) or not error:
            return "none"
        normalized = error.lower()
        if "unknown mcp server" in normalized:
            return "server_absent"
        if "authentication" in normalized or "unauthorized" in normalized:
            return "authentication_failed"
        if "timed out" in normalized or "timeout" in normalized:
            return "startup_timeout"
        if "mcp" in normalized and (
            "start" in normalized or "initial" in normalized or "connect" in normalized
        ):
            return "startup_failed"
        return "unclassified"

    def _on_item_completed(self, obj: dict[str, Any]) -> list[StructuredMessage]:
        item = obj.get("item") or {}
        item_type = item.get("type")
        if item_type == "mcp_tool_call":
            server = item.get("server")
            status = item.get("status")
            return [
                StructuredMessage(
                    type="status",
                    role="system",
                    text="mcp tool call",
                    payload={
                        "mcp_server": "drover" if server == "drover" else "other",
                        "mcp_status": (
                            status if status in {"completed", "failed"} else "unknown"
                        ),
                        "mcp_error_category": self._mcp_error_category(
                            item.get("error")
                        ),
                    },
                )
            ]
        if item_type == "agent_message":
            return [
                StructuredMessage(
                    type="assistant_output",
                    role="assistant",
                    text=item.get("text") or "",
                )
            ]
        if item_type == "reasoning":
            # Defensive: codex 0.144.4 never emits this in exec --json (even
            # with show_raw_agent_reasoning=true, verified live 2026-08-04),
            # but the protocol documents it and newer builds may.
            return [
                StructuredMessage(
                    type="assistant_output",
                    role="assistant",
                    text=item.get("text") or "",
                    payload={"thinking": True},
                )
            ]
        if item_type == "command_execution":
            output = item.get("aggregated_output") or ""
            return [
                StructuredMessage(
                    type="tool_result",
                    role="tool",
                    text=output,
                    payload={
                        "tool": "shell",
                        "tool_use_id": item.get("id"),
                        "exit_code": item.get("exit_code"),
                        "status": item.get("status"),
                        **(
                            {"failure_category": category}
                            if (category := self._tool_result_failure_category(output))
                            is not None
                            else {}
                        ),
                        # Everything else codex reported, minus the output
                        # itself: `text` above already carries it, and shell
                        # output is the largest thing a session produces. Sent
                        # twice it accounted for 1,306KB of a 2,889KB
                        # transcript page on a live session — for a field
                        # nothing reads.
                        **{k: v for k, v in item.items() if k != "aggregated_output"},
                    },
                )
            ]
        return [
            StructuredMessage(
                type="status", role="system", text=str(item_type), payload=obj
            )
        ]

    # -- approvals ---------------------------------------------------------------

    def answer_permission(
        self, request_id: str, decision: str, note: str | None = None
    ) -> None:
        del request_id, decision, note
        raise RuntimeError("codex exec has no approval channel; use sandbox flags")
