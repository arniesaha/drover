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

## Stock owner wake pilot (#1122, inactive)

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

`drover.server.harness.openclaw_wake.notify_owner` is an unregistered
one-shot adapter. A future owner-approved caller must run beside the
trusted gateway on loopback port 18789 or use an approved private local
forward. Studio's remote HTTP address is deliberately unsupported.
Inject the dedicated credential from existing secret storage in memory.
After commit, select only new inbox events bound to that owner and pass
the report's 64-character event ID. Repeated reports can return the same
ID, so a successful report call alone cannot establish newness.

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

Leave the sender disconnected for this topology. The listener at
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

### Smallest isolated alternative for operator review

Use one forced command on the existing NAS SSH server, subject to the
following gates. This is a proposed design only. No SSH sender, command,
grant endpoint or configuration switch exists in this change.

1. Verify an existing private SSH route with a pinned NAS host key.
   Require a dedicated Studio hub identity inaccessible to harness
   sessions. Use a fixed destination, batch mode, strict host checking,
   one explicit identity, no agent, connection sharing, forwarding,
   interactive prompts or fallback. No backup or operator key reuse.
2. On NAS, require a separate unprivileged account with only that public
   key, restricted to the Studio source and one administrator-owned fixed
   command. Disable password and interactive authentication, PTY, user
   startup files, environment injection and all forwarding. Reject any
   original command. Read exactly one 64-character lowercase hex event
   ID from bounded stdin followed by EOF. Use a fixed executable and
   trusted imports outside writable checkouts. Never evaluate input.
   Only this isolated command may resolve the existing hook credential
   for the fixed loopback adapter. Verify the receiver's static owner
   mapping first. If these identities cannot be isolated, stop.
3. An ID alone proves no owner, age or novelty. For sequenced Drover
   worker completions only, record a unique one-use notification grant
   **in the actual new inbox insert transaction** for the approved run,
   owner, scope and source host. An identical replay, historical row,
   unbound completion or old handoff recovery must create no grant.
   Use the original source receipt time as well as insertion time for
   freshness. Include single and batch commits. Discard all staged IDs
   on rollback. Invoke SSH only after successful outer commit, once,
   with bounded execution and no automatic replay.
4. Before posting, the isolated command must redeem that ID over an
   authenticated private return path to Studio. Verify the managed
   tunnel's destination and server identity and require a separate
   redeem-only credential, never the harness bearer. The hub must
   atomically consume an unexpired, unused grant under the current run
   lock, rechecking exact binding, source, pending state and absence of
   supersession. Deny missing, stale, replayed or wrong-owner IDs.
   No listing or arbitrary run access. The existing owner consume/ACK
   endpoints change workflow state and cannot serve this purpose.
5. Commit redemption before returning permission. It authorizes one
   immediate attempt at that instant. Owner changes after redemption
   cannot retract an in-flight wake. No restart scan or retry after
   ambiguous delivery. A crash after insert can lose the hint, and a
   crash after redemption burns the attempt even if no POST occurred.
   Persist redemption across restarts, expire unused grants and fail
   closed on uncertainty. Neither SSH nor HTTP outcomes may alter
   workflow, lease, delivery attempts, ACK or producer success.

**Rollback plan.** Disable new grants and redemption first, invalidate
unused grants, then remove only the dedicated SSH authorization and
redeem permission. Account for in-flight requests before retiring the
mapping with the gateway owner. Leave backup SSH, the managed tunnel,
harness credentials and existing polling unchanged. Before any cutover
exercise rollback, replay after restart, concurrent redemption, wrong
owner, expired source, transport failure and the real receipt trial above.
