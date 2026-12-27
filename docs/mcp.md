# MCP authentication and read contract

## Authentication and capabilities

Every MCP protocol request requires `Authorization: Bearer <credential>`,
including initialization, tool discovery, reads and mutations. Anonymous calls
and revoked credentials are refused. There is no anonymous local escape hatch.
The runtime loads the same credential store, legacy-token setting and token
resolution as HTTP. Disabling `[auth] enabled` disables MCP startup.

| Credential | MCP capabilities |
| --- | --- |
| Active host/device | General reads, profile reads at general tier, proposals and session close |
| Active profile | Only `drover_profile`, at the registered profile-agent tier |
| Preflight or unknown scope | No tool access |
| Legacy operator token, when enabled | Reads including private profile, proposals and session close |

`drover_active_handoff` also requires mutation authority because a cache miss
can generate model work. Profile credentials stay read-only at every tier.
Caller-supplied identities or tiers cannot raise access. Each invocation
rechecks the HTTP scope policy and revocation before execution, and profile
reads use the shared actor resolver. HTTP session cookies are not MCP credentials.

The server refuses non-loopback binds with a protected-transport error. There
is currently no protected remote transport configuration, so private-network
reachability alone does not permit a remote bind. Use a loopback endpoint or an
operator-managed protected tunnel to it. TLS and internet ingress are outside
this release step. Existing clients need the credential configuration in
[client integrations](integrations/README.md) before upgrading.

The bundled Python clients, `drover-server mcp tools` / `drover-server mcp call`, and
`drover-hook` lifecycle commands read `DROVER_MCP_TOKEN` from the client
environment. Lifecycle hooks need a host/device credential for handoff reads
and session-close mutations; a profile-only credential cannot authorize them.
Python callers may instead pass `token=` to `call_tool` or `list_tools` (including
the hook client's `call_tool`). The credential accompanies initialization,
the initialized notification and every subsequent request. The server CLI client
refuses redirects.

## Read contract

Every registered read tool uses `src/drover/server/mcp/contract.py`. Limits must
be positive integers; oversized limits clamp before execution and set top-level
`truncated: true`. Audit reads reject more than 25 harness IDs. The response
bounds also cover nested collections, text, keys and metadata, using escaped JSON
bytes. No response contains partial JSON. Each text field has a 4,096 UTF-8 byte
cap; the entire serialized response has a 65,536 byte cap.

| Tool | Maximum items per collection |
| --- | ---: |
| drover_memory_acceptance | 25 |
| drover_handoff | 20 |
| drover_session_replay | 100 |
| drover_session_summary | 100 |
| drover_active_sessions | 100 |
| drover_search | 100 |
| drover_recall_bundle | 20 |
| drover_files_touched | 100 |
| drover_project_brief | 100 |
| drover_recent_sessions | 20 |
| drover_recent_contexts | 100 |
| drover_context_brief | 100 |
| drover_open_loops | 100 |
| drover_resume_context | 20 |
| drover_recall | 20 |
| drover_task_status | 100 |
| drover_project_activity | 200 |
| drover_active_handoff | 100 |
| drover_fleet_status | 100 |
| drover_data_quality | 100 |
| drover_pipeline_observatory | 20 |
| drover_provider_quota | 50 |

Existing narrower bundle/activity limits still apply. Project Activity's detailed
truncation flags move to `truncation_details`; `truncated` is now a boolean.
Files touched samples at most 101 input events and reports truncation if the
sample or resulting file list exceeds its limit. Fleet `count` is the pre-cap
live-session count; the returned list can be smaller with `truncated: true`.

Each MCP read has a 5-second caller deadline and returns `status: timeout` if
exceeded. Four read calls can execute at once per server; further calls return
`status: busy`. Timed-out execution retains its admission slot until it finishes.
These are response-level deadlines, not cancellation of SQL or LLM work.
Analytical reads run through bounded disposable query children and fail closed
when their serving verification fails.

`drover_active_sessions` and `drover_fleet_status` use the authoritative harness
registry, including live/awaiting sessions regardless of analytical ingestion or
summary completion, excluding retired hosts and terminal sessions. Responses
identify `state_source`, `control_store` (Postgres on the hub), and `authoritative`.

`drover_recall` rejects a wrong vector dimension. Callers can supply
`query_embedding_model`; a mismatch with the configured hub model is an error.
Omitting it asserts that the vector uses the configured model.
`drover_session_close` is a mutation and is outside the read contract.

### Project brief freshness

`drover_project_brief` distinguishes what the synthesis covered from what
the hub can observe now.

- New briefs store the newest `ended_at` among the final summaries in the
  prompt as `last_activity_at`. This is the last substantive turn summarized.
  A task timestamp can predate that turn or include work outside the prompt.
  Previously stored markers are returned unchanged.
- `latest_session_activity_at` takes the newest observed session end,
  non-collector harness `last_activity`, and repository activity from the
  selected backend (identity-filtered daily events on DuckLake, daily events
  and task activity on legacy DuckDB). Registry metadata edits do not count.
- `latest_summary_generated_at` measures summary generation separately.
  A summary regenerated after the brief can invalidate it even when the
  session ended earlier. Regeneration does not move session activity.
- `freshness_status` is `stale` when observed activity exceeds the stored
  marker or brief generation time, or a summary was generated after the
  brief. A known stale signal wins even when another marker is missing.
  Otherwise missing evidence or a marker ahead of the latest summarized
  end gives `unknown` (`stale: null`). Both carry a `freshness_warning`.
  `fresh` only describes agreement with the observed timestamps. The
  default prompt uses eight final summaries and the read checks up to 50
  recent summaries. This does not establish source or summary completeness.

The brief uses session reports without verified owner receipts.
`next_steps_warning` qualifies suggestions even on a fresh brief. The prompt
asks the model to drop suggestions superseded by newer completion reports.
Check current owner evidence before acting on a proposed review or deployment.
A summary cannot establish acceptance, merge or deployment. Recall bundles
include the cautions before the synthesized text.

## Provider quota

`drover_provider_quota` shows provider quota for every account across hosts. It
is a read tool (v0.5.7, #528).

With `fresh=true`, the hub uses the same authenticated direct or relay
transport as scheduled probes and keeps its configured freshness threshold.
Optional refresh failures preserve saved quota and connector freshness.
`refresh_errors` lists each failed host's `host_id` and sanitized
`error_category`, including `timeout` when the response deadline expires.
A probe still running at that deadline can save a successful result later;
a later failure also leaves saved state intact. Without a configured hub
transport, refresh reports `transport_unavailable` instead of dialing a host.
Scheduled probes continue recording connector failures normally.

| Argument | Type | Default | Description |
| --- | --- | --- | --- |
| `provider` | string | all providers | Filter by provider: `google`, `openai`, or `anthropic`. |
| `fresh` | boolean | `false` | If `true`, probe the online hosts again before the read. |

The function also takes `timeout_s` (default `3.0` seconds). It limits how long
a `fresh` probe waits for hosts. The MCP tool does not expose `timeout_s`.

The response has these fields:

- `accounts`: one record for each account, with `provider`, `account_label`,
  `plan`, `hosts`, `status`, `windows`, and `updated_at`.
- `routing_hint`: a short text that ranks pools by headroom.
- `updated_at`: the newest account time.

The tool masks email account labels. For example, `alice@example.com` becomes
`a***@example.com`.

Agy Claude/GPT ("3p") buckets with a sliding reset are omitted (#527). When agy
returns a 429 error, Drover records the window as `observed_exhausted`.

`fresh=true` uses the hub's configured direct or relay transport. Failures are
reported in `refresh_errors`, while saved quota data remains available.

## Single hub recall endpoint and freshness

The hub is the single supported recall endpoint. Register the hub's `/mcp` URL
in every agent, including agents on collector hosts. Per-host analytical MCP
instances are **unsupported**: there is no recall federation or fallback to a
host's analytical database. Hosts collect events and run harnesses; the hub
serves recall from its ingested events and PostgreSQL memory. Pond is removed;
recall bundles identify `sources: ["hub"]`.

Every MCP read envelope and each returned recall/search/summary/handoff record
includes:

- `store: "hub"`, the logical store identity.
- `host`, the answering hub's hostname on the envelope; on individual records,
  the recorded producer host/agent identity when available, otherwise the hub.
- `data_watermark: {"timestamp": "<UTC ISO-8601>", "basis": "..."}`.
  Summary and project-brief records use their generation time
  (`summary_generated_at`), and active handoffs use their saved brief time
  (`brief_generated_at`); event records use the ingested event's timestamp
  (`event_time`). Context/control records can use their saved update time.
  Bundle projections carry their source time. The envelope uses the latest
  watermark among returned data items, so unrelated fresh activity cannot hide
  a stale scoped result.

A missing watermark is explicit: `{"timestamp": null, "basis": "unknown"}`.
Retrieval timestamps and healthy host heartbeats do not imply fresh recall data.
No-data optional MCP reads return an `unavailable` envelope with identity and an
unknown watermark. `timeout` and `busy` envelopes also carry identity and an
unknown watermark. Implementation/validation failures return a bounded
`status: error` envelope with `error_type`, `error`, identity, and an unknown
watermark. Identity and watermark metadata count toward the byte budget.

## Portable profile

`drover_profile(scope="first_turn")` returns a tier-filtered portable profile
within a 1,500-token ceiling, using the verified credential's profile tier.
`drover_profile_propose(layer, kind, tier, body, ...)` creates a pending proposal.
See [portable profile](portable-profile.md) for credential-authenticated HTTP,
trusted reads, pending proposals, operator review, reversal and markdown import.
Issued profile credentials are read-only.


Client startup examples and the single-call profile contract are in
[docs/integrations](integrations/README.md). Profile bundles report
`oldest_item_age_seconds` alongside their rendered-source watermark. Empty
profiles retain an unknown watermark even when unrelated hub data is fresh.
Clients own startup loading; trusted profile reads can use either authenticated transport.
