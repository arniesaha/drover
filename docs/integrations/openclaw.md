# OpenClaw session collection

`drover-collect` captures OpenClaw conversations so they can be recalled and
summarized like any other harness. Collection is observe-only: Drover never
drives, schedules or writes to OpenClaw. For the profile bootstrap note that
OpenClaw loads at session start, see [the bootstrap note](openclaw-hermes.md).
Configuration keys are listed in
[Integrations](../integrations.md#openclaw-sessions).

## Which store is read

| OpenClaw install | Store | Source id |
| --- | --- | --- |
| Older releases | JSONL files under `<state dir>/agents/<agentId>/sessions` | `openclaw` |
| Current releases | `<state dir>/agents/<agentId>/agent/openclaw-agent.sqlite` | `openclaw_sqlite` |

With `store = "auto"` (the default) both are read when present. The JSONL
source keeps its existing cursor and simply finds nothing new once OpenClaw
stops writing JSONL. Every agent directory under the state directory is
discovered; restrict it with `agents = ["main"]`.

Sessions that were shipped from JSONL and later migrated into SQLite are read
again by the SQLite source. They map to the same session id, timestamp, event
type and content, so ingest collapses them on its dedup key.

## How the SQLite store is read

The OpenClaw gateway is the single writer of these databases, so the collector
is built to stay out of its way:

- The database is opened with a `mode=ro` URI and `PRAGMA query_only = ON`.
  The collector cannot create, modify or checkpoint it.
- The connection is in autocommit mode. Every statement is small, uses the
  primary key, and is fully fetched before the next one, so no read
  transaction outlives a single statement.
- Rows are read `batch_size` at a time and a run stops after
  `max_events_per_run` events.
- A locked database is retried twice with a short backoff and then skipped
  until the next run. Events already read in that run are kept.

Only these tables are read, and only the listed columns:

| Table | Columns |
| --- | --- |
| `transcript_events` | `session_id`, `seq`, `created_at`, `event_json`, `event_zstd` |
| `session_windows` | `session_key`, `channel`, `chat_type`, `model_provider`, `model`, `primary_conversation_id`, `parent_session_key`, `spawned_by`, `display_name` |
| `session_nodes` | `label`, `display_name`, `parent_session_key`, `spawned_by`, `created_via` |
| `session_conversations` | `conversation_id`, `role` |
| `conversations` | `channel`, `kind` |
| `schema_meta` | `app_version` |
| `transcript_rewrite_watermarks` | `session_id`, `generation` |
| `session_transcript_archives` | `session_id`, `generation`, `encoding`, `archive_blob`, `archive_sha256`, `created_at` |
| `session_transcript_cold_archives` | `session_id`, `generation`, `archive_name`, `archive_sha256`, `storage`, `archive_blob`, `archive_bytes` |

Auth profiles, dispatch tokens, account ids, peer ids, delivery targets,
session entry JSON, caches and memory indexes are never selected. Transcript content itself is imported unchanged, as it is from JSONL.

The schema is discovered at run time. `transcript_events` with `session_id`,
`seq`, `created_at` and at least one payload column is required; every other
table and column is optional and used when present. A database without that
shape is skipped with a warning that names what is missing, and other agents'
databases are still collected.

## Watermark

The watermark is the primary key of `transcript_events`: the last `seq` read
per session, per agent, stored in the `openclaw_sqlite` cursor file under the
collector's `state_dir`. SQLite's `rowid` is not used because the table has no
integer primary key, so `rowid` values can be reused or renumbered.

The cursor advances only after a run's events have been staged and shipped. A
restart, a failed ship or a skipped database resumes from the stored position.
`watermark_iso` in that cursor is the newest event time seen and is shown by
`drover-collect status`; it does not decide what is read.

The cursor also records OpenClaw's rewrite generation and a hash of the last
read row. A generation change or changed/missing row triggers a replay, even
when a shortened transcript has already grown past the old sequence number.
Ingest dedupes unchanged events. An older cursor replays once to establish its
identity evidence. Stores without generation markers use the row hash, which
cannot detect changes confined to earlier rows when the checkpoint row is
unchanged. Watermarks of sessions that OpenClaw deleted are dropped.

## Archived transcripts

Registered reset/deleted generations in `session_transcript_archives` are read
from identity or zstd blobs. Cold transcripts in
`session_transcript_cold_archives` are read from SQLite blobs or the registered
`sessions/cold/<hash>.jsonl.zst` file. The collector verifies stored hashes,
file sizes and archive header identity before importing transcript records.
Cold storage indexes and identity records are not imported.

Each archive generation has its own resume position and shares the configured
event budget with live rows. Moving a previously collected session to cold
storage may replay its events; the existing ingest dedup key collapses repeats.
Unavailable, corrupt or undecodable archives retain their cursor for retry.
Archive checkpoint entries are removed after their registry entry disappears.
No archive is restored, published, rewritten or materialized by Drover.

## Collector health

Successful non-dry-run collection and event shipping update
`last_successful_collect_at`, including idle runs with no new events. The
collector ships a separate `.collector-<source>.json` heartbeat containing only
progress metadata. Failed source reads and failed shipments preserve the last
successful time. Dry runs do not claim successful delivery.

`drover doctor`, runtime audit and quality freshness checks report per-host,
per-source collector lag in seconds since the last successful collect. This is
separate from the latest event timestamp. Prometheus quality output includes
`drover_collector_lag_seconds` and
`drover_collector_last_success_timestamp_seconds`. A collector reaching its event budget
reports that it is still catching up. Lag of 10 minutes warns; one hour is
critical. Missing or invalid metadata is explicitly unknown, and older
collectors without heartbeats remain unknown until upgraded.

## Event mapping

Each transcript record goes through the same mapper as a JSONL line:

| Drover field | Source |
| --- | --- |
| `session_id` | `transcript_events.session_id` |
| `id` | record `id`; otherwise `openclaw:<agent>:<session>:<seq>` |
| `timestamp` | record `timestamp`; otherwise `created_at` |
| `agent_id` | `openclaw` (the OpenClaw agent id is `raw_data.agent_id`) |
| `event_type` | same vocabulary as the JSONL source |
| `message` | record `message.role` and `message.content` |
| `tool_calls` | `toolCall` (or `tool_use`) content blocks: name and arguments |
| `raw_data.session_key`, `channel`, `parent_session_key`, `topic` | session tables |
| `raw_data.harness_version` | `schema_meta.app_version` |
| `raw_data.openclaw_store` | `seq`, chat type, model, provider, spawn origin |

The `session` header record sets session-level fields such as `cwd` and emits
no event, as with JSONL. Tool call extraction also applies to the JSONL source.

## Troubleshooting

Warnings are logged as `[openclaw_sqlite] ...` by `drover-collect run`.

| Message | Meaning |
| --- | --- |
| `no OpenClaw agent database matches ...` | `store = "sqlite"` but nothing is under `state_dir`. Check `state_dir`. |
| `unknown OpenClaw schema, skipped` | The database has no usable `transcript_events`. The message lists what is missing. |
| `database busy after 2 retries` | The gateway held the database. Nothing is lost; the next run continues. |
| `paused at zstd-compressed events` | A compressed row needs a zstd decoder: run the collector on Python 3.14 or newer, or install `zstandard`. The session resumes at that row afterwards. |
| `skipped N transcript row(s)` | Rows that were not JSON objects or could not be mapped. They are not retried. |
| `rewritten by OpenClaw and re-read` | See [Watermark](#watermark). |

## Limits

- Only registered archives are read; unregistered legacy archive files are
  outside this SQLite source.
- Archive bytes and decoded content are capped at 64 MiB per generation, with
  an 8 MiB record limit. Larger archives are reported unavailable for retry.
- zstd payloads compressed with a custom dictionary are not supported.

## Waking an OpenClaw session from Drover events

A stock OpenClaw gateway can wake a session when a Drover turn ends. It needs
no plugin, inbound hook or extra credential on the hub:

1. A script on the gateway host opens the session WebSocket,
   `/harness/sessions/{id}/stream?after_seq=N`, where `N` is the last sequence
   before the turn was sent. It ignores events until that turn's `user_input`.
2. The script exits when it sees `turn_complete`, a turn that exited, an
   unanswered `approval_prompt` or `session.terminated`. After a dropped
   connection it reconnects from the last sequence it saw, so events are
   replayed rather than lost. It also exits after a quiet period, to report a
   stall.
3. An OpenClaw automation with an `--on-exit` schedule runs the script and
   starts the agent turn when it exits.

The same pattern works for CI and pull requests with the
[GitHub hint stream](../design/work-items-hub-owned-continuity.md#live-hints-for-connected-clients).

The wake is a notification. Read the session's state before acting on it, and
keep a slow reconciler for wakes that fail.

This was exercised on 2026-12-29 with stock OpenClaw 2026.12.22: a completed
turn and a session terminated mid-turn each woke the owner. It supersedes the
SSH relay pilot below, which stays disabled: the relay binds one run at a time,
does not retry, and needs a separate hub service account.

## Stock owner wake pilot (#1122, inactive, superseded)

On 2026-12-27, unauthenticated GETs against the private gateway returned
200 JSON for `/healthz` and 200 HTML identical to `/` for `/hooks/wake`,
`/hooks/agent` and `/hooks/drover`. To repeat, compare status, media type
and body equality in memory only. Do not send a POST or credentials.
Stock checks the enabled base path and rejects GET with 405 and
`Allow: POST` **before** authentication. The default paths reached the UI.
Disabled ingress, a different base path, unresolved credentials at startup
or an intermediary remain possible. No live 401 or bad sender token was proven.

Studio runs a node worker. The gateway installation and effective config
were unavailable for inspection. Evidence below comes from the matching
npm release (2026.12.22, `dist/build-info.json` commit
`4c846a0888237bb5d255af8c4f21b62acf30b82e`).

- `docs/gateway/config-hooks.md`, `dist/zod-schema-BLAfIjVS.mjs` and
  `dist/hooks-AWzHqIKQ.mjs` define external HTTP hooks. The packaged CLI
  references `docs/cli/hooks.md` and `docs/cli/webhooks.md` cover internal
  hooks and Gmail respectively. Neither establishes HTTP ingress readiness.
- `dist/hooks-B6KYA2Gg.mjs` implements the request handler and wake dispatcher.
  Direct `/hooks/wake` takes text and optional mode, agentId and sessionKey.
  Caller-selected keys require explicit opt-in. Without a key a wake can
  land in the agent's main session. Global scope can override targeting.
  `/hooks/agent` starts a separate run by default.
- Drover's GitHub webhook is inbound. The retired continuity plugin listed
  runs using a Drover bearer credential and requested wakes inside OpenClaw.
  The owner tool calls Drover. None sends an external stock hook. The
  continuity inbox deduplicates reports by run, source and source event ID.
  Its leases, redelivery and fenced ACK remain separate from notification.

### Proposed private receiver contract

After coordination with the upgrade owner, verify `hooks.enabled`, the
resolved dedicated `hooks.token`, default path, allowed agent and key
prefixes, non-global session scope and the existing Nix session from the
issue's owner binding. Verify the first matching `hooks.mappings` entry
has these values (replace the descriptive session placeholder privately).

```json
{
  "match": {"path": "drover"},
  "action": "wake",
  "agentId": "main",
  "sessionKey": "<exact existing owner session key>",
  "wakeMode": "now",
  "textTemplate": "Drover continuity event {{payload.eventId}}"
}
```

Keep `allowRequestSessionKey` off. The static key pins this mapping.
The shared hook credential also authorizes other hook routes. Restrict
access to trusted processes and confirm the listener before releasing it.
Stock accepts Bearer or X-OpenClaw-Token, rejects query credentials (400)
and missing or wrong credentials (401, throttled to 429 on repetition).
Never reuse gateway login, Drover API, owner handoff or GitHub credentials.

### Sender and proof gates

The disabled-by-default SSH relay calls
`drover.server.harness.openclaw_wake.notify_owner` from the isolated NAS
account. The fixed destination is the NAS gateway on 127.0.0.1 port 18789.
Studio never receives the hook credential.

Only the ID travels in JSON. The adapter uses a Bearer header, no proxy
or redirects, three-second socket timeout and one retry on connect failure
only. Reconcile unknown results before resending. A wake has no agent
idempotency cache. Identical latest pending text may coalesce, but later
replays can wake again. Neither queued nor coalesced proves receipt.
No hook response may advance workflow state.

Keep existing polling until a coordinated private trial correlates a real
committed event ID with the gateway's admission, the exact Nix session's
received event and its resulting wake. Confirm no other session ran and
no duplicate workflow effect occurred. Review failed authentication and
ambiguous delivery separately before cutover.

### Studio hub and NAS gateway placement decision (#1122)

Keep direct hub-to-gateway delivery disabled. The listener at
`127.0.0.1:18789` in `server/harness/openclaw_wake.py` would be on Studio
if called from the hub. Supplying the NAS hook credential there would
expose it to the wrong listener. The following paths are relative to
`src/drover/`.

| Existing path | Boundary |
| --- | --- |
| `server/harness/continuity.py` | `_record_report` returns the same ID for insert and identical replay. `FactoryObserverContinuity.report` returns through `_transaction`, which commits after the helper returns. |
| `server/harness/registry.py` | Single and batch harness ingestion project completions inside their own transactions. The hub can later recover pending completions at owner handoff. A host's local completion or upload success cannot establish a new committed inbox row. |
| `server/harness/daemon.py` and `server/harness/relay_client.py` | The daemon supplies its bound port to `RelayClient`. `_loopback_request` targets that daemon using the host API bearer. Its POST routes lack an owner wake operation and `_authorized` even permits unauthenticated operation when no token is configured. Never repoint this client at the gateway. |
| `collect/` and `harnessd-rs/` (repository root for Rust) | Neither consumes committed Factory observer inbox insertions. The historical NAS owner plugin is retired. |

### Private route review (2026-12-28, no activation)

The owner confirmed that NAS harnessd and the gateway share a Linux
network namespace and gateway health succeeds on loopback. The deployed
harness at `761e8919764c33473d195c92b39519efec15c796` serves plain HTTP
on all interfaces at port 7081. A 401 on capabilities establishes an
authentication check only. Do not send credentials there or add a wake
route to that listener.

**Transport.** The managed NAS-to-Studio SSH tunnel for hub HTTP/MCP
does not establish a Studio-to-NAS listener. An outbound Drover relay
could carry traffic back over the same upgraded connection if its hub
endpoint supports WebSocket upgrade and full duplex traffic. There is
no evidence here of an active, bound relay over that tunnel. The
repository also documents Studio-to-NAS SSH in `docs/backup.md`.
`scripts/backup/studio_backup.py` uses a configurable target with
general command and transfer access. That identity is unsuitable for
wake delivery. No backup configuration or login is needed for this review.

**Authority.** In both the deployed and merged Python harness,
`harness/pty.py` copies the daemon environment into children and starts
them without a separate user. A daemon environment variable would leak
the gateway token. A file readable by that same account or its ability
to invoke a helper would also expose wake authority to launched sessions.

- `harness/relay_client.py` supports verified TLS for HTTPS/WSS and also
  accepts HTTP/WS. A host ID or relay capability proves neither TLS nor
  where a local forward terminates. A loopback URL alone cannot
  authenticate the hub if the tunnel disappears and the port is reused.
- `web/app.py` attaches the host connection and `relay_manager.py` checks
  continuing authorization when supplied. As described in
  `docs/multi-host.md`, a bound host credential also covers registration,
  heartbeats and event ingress. It is not independent wake authority.
  Generic requests end at the bearer-protected daemon. The generic host
  router in `metrics.py` can also dial direct hosts.
- Even a new relay frame would leave the credential isolation problem.
  A relay-only configuration change is insufficient. Keep both sides
  disabled. Do not add the hook token to harnessd or expose the action
  through a generic proxy, shell, terminal, or session turn.

### Restricted SSH pilot (implemented, not provisioned)

Only the Studio hub may initiate a wake. The three harness registry
ingestion paths collect the highest newly inserted sequenced Drover
completion per binding in the outer transaction. Existing reports return
before collection. Host spools, handoff recovery, arbitrary owner reports
and historical inbox scans cannot initiate delivery. After commit and
release of the database connection, a matching configuration allows
one background SSH invocation. At most two may run concurrently. Capacity
exhaustion drops a hint. No queue, retries or replay on startup.

The durable inbox insert is the uniqueness barrier. The permission to
send lives only in the inserting process for up to 12 seconds. A mutex
protects removal before redemption. A failed check burns the permission.
The hub checks before SSH and again on redemption under the run lock.
It requires the exact owner, implementation scope, run, session, host,
matching source status event and projected receipt, untouched pending
inbox row, source timestamp within the last 60 seconds and no equal or
later competing Drover sequence for that subject. Keep clocks synchronized.
A change after redemption cannot recall an in-flight wake.

The NAS command accepts exactly 64 lowercase hex bytes followed by EOF.
It sends the ID and a fresh 32-byte nonce encoded as hex through the
existing private return tunnel. The loopback-only POST to
`/_internal/owner-wake/redeem` checks a dedicated HMAC-SHA256 request
proof. Only the matching nonce-bound response with a distinct permit
label authorizes the local hook. No general bearer, listing, arbitrary
target, signing service or workflow consume/ACK operation is involved.
Never log request headers, bodies, proofs or key material.

A restart destroys outstanding permissions. A crash before admission can
lose the hint. A timeout or crash after redemption can leave hook admission
unknown. Re-ingesting the original event cannot rearm the permission.
All outcomes leave workflow state and the existing polling path alone.

#### Provisioning checklist for a separate approved rollout

**Live preflight failed on Studio (2026-12-28).** The hub on port 7080
and harnessd on port 7081 both ran as UID 501. The macOS installer loads
both jobs as per-user LaunchAgents. The relay runs inside the hub, so an
SSH identity and redemption key readable by that UID would also be
accessible to harnessd and its same-user children, even at mode 0400.
The relay's file checks cannot detect this shared identity. Keep the
pilot disabled and do not provision credentials on this layout.

1. Before provisioning and again before activation, match the live
   `com.drover.server` and `com.drover.harnessd` PIDs from `launchctl list`
   to their listening ports with `lsof`. Check real and effective UIDs
   with `ps -o pid,ruid,uid`. Require a dedicated Studio hub account
   distinct from harnessd and all worker accounts. Only the hub account
   may use the Studio SSH identity and redemption key. Protect the hub
   runtime, imports, launch configuration, binding and host pins from
   worker writes. On NAS require the separate forced-command account
   below. Stop if isolation cannot be verified. Neither harnessd nor
   its children may read the pilot files, modify the trusted executable,
   invoke the dedicated identity or access the gateway credential. Stop
   if a shared UID or writable import path defeats this boundary. Use an
   administrator-controlled directory `/etc/drover/owner-wake` on each
   host. Use regular files owned by the respective service account, mode
   0400 or 0600, with no group or other access. Do not use symlinks.
2. Verify that `drover-nas.local` resolves privately to the NAS and
   independently pin its exact port 22 host key in Studio's `known_hosts`
   in that directory. Provision only the dedicated unattended SSH
   `identity` there. The fixed client ignores ambient SSH configuration,
   agent, certificates and shared connections. No backup identity or
   broad operator login. Never disable host verification.
3. On NAS install the reviewed package and dependencies in a trusted
   environment under `/opt/drover-wake`. Restrict the separate
   `drover-wake` account to one administrator-managed public key with
   `restrict` and `from` limited to the Studio source address. Require
   public-key-only authentication. Enforce this account-specific sshd
   policy with no alternate authorized key sources, accepted environment
   overrides or writable shell startup files. Verify the effective
   policy before permitting access.

   ```text
   Match User drover-wake
       AuthenticationMethods publickey
       DisableForwarding yes
       PermitTTY no
       PermitUserRC no
       PermitTunnel no
       ForceCommand /opt/drover-wake/bin/python -I -m drover.server.harness.owner_relay
   ```

   The SSH client supplies no command. The forced program rejects
   `SSH_ORIGINAL_COMMAND` and `SSH_TTY`. Bound runtime is 12 seconds.
4. Verify the existing managed SSH tunnel from NAS `127.0.0.1:17880`
   to Studio hub `127.0.0.1:7080`. The forced command connects only to
   NAS port 17880. NAS port 7080 has no listener. A successful health
   check through the tunnel proves reachability only. Confirm redemption
   reaches the authenticated hub in the **same process** as ingestion.
   Do not add a tunnel. No load balancing, LAN fallback, public
   proxy route or header rewriting. If this exact route is unavailable,
   leave disabled. Provision a separate shared `redeem.key` on both sides
   from secure storage (at least 32 random bytes encoded as hex, one line).
   It must be independent of all SSH, harness and gateway credentials.
5. Confirm the static gateway mapping above with the upgrade owner.
   Make the existing dedicated hook credential available only as NAS
   `hook.token` for the forced command. No hook credential in service
   environments. On Studio supply `binding.json` with exactly five string
   fields. Set `store` to the absolute `HarnessRegistry.control_plane_path`,
   `owner` to the approved Nix Telegram direct session key matching the
   static mapping, `run` to one approved Factory observer run ID,
   `session` to its harness session ID and `host` to its source host ID.
   Review and replace this binding explicitly for each new run.
6. After approval, set the NAS `enabled` file to the single line `1` and
   opt in only the Studio hub with `DROVER_OWNER_WAKE=1`. Verify denial
   cases first, then correlate a fresh committed event with actual Nix
   receipt and wake. Fixture HTTP responses do not satisfy this gate.

**Rollback.** Withdraw Studio `binding.json` to block new sends and
redemption, remove NAS `enabled`, and unset the Studio flag at the next
approved service change. Allow already authorized attempts to finish.
Revoke only the pilot SSH authorization and dedicated redemption access,
withdraw the NAS hook file and coordinate removal of the pilot mapping
with the gateway owner. Preserve existing polling, backup access, the
managed tunnel, harness credentials and workflow records.
