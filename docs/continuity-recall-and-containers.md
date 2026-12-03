# Continuity recall and context containers

## One recall endpoint

The hub is the authoritative recall endpoint for search, semantic recall,
recall bundles, and handoff. Connect agents to the hub MCP endpoint. A host-local
analytical instance must proxy to the hub or identify its results as
non-authoritative. Drover's local instances use the latter behavior; they do not
federate results or imply that local history covers the fleet. The removed Pond
integration is not a recall source.

Every MCP read envelope and returned data record includes additive provenance:

| Field | Meaning |
| --- | --- |
| `store` | `hub` for a registered central PostgreSQL store, otherwise `local` |
| `store_authoritative` | Whether this logical store is the authoritative hub |
| `host` | Answering process host on the envelope; known producer host on records, otherwise answering host |
| `data_watermark.timestamp` | An observed data timestamp, normalized to UTC; null when unavailable |
| `data_watermark.basis` | The timestamp field or store observation used |

`authoritative` on fleet responses retains its existing control-plane meaning.
`store_authoritative` describes recall scope separately. A harness name is not a
host identity. Older response fields, including recall bundle `sources`, remain
for compatibility; consult the provenance fields for authority.

Non-empty envelopes summarize returned data. Summary and brief generation times
have priority over session end time. Context generation times come from source
generation, with activity timestamps available as a fallback. Re-projecting or
stamping results again preserves their observed watermark. Retrieval time and
certification time never replace source data time.

An empty result can still report the latest observed derived-store generation,
context-store update, or persisted event ingestion watermark. These store-wide
bases are explicitly named and do not claim that the query matched that data.
No history scan is performed just to decorate an empty result. Null with
`basis: unknown` means no timestamp was available within the read contract,
including busy, timeout, and error envelopes. Selected DuckLake failures never
fall back to a legacy catalog. Row, text, response-byte, and five-second admission
limits remain in `server/mcp/contract.py`.

## Repository-scoped recall

With selected DuckLake, repository recall accepts a final summary when that
specific session has repository evidence in the canonical daily activity
rollup, or when its final summary carries the exact `owner/name` project key.
A shared task identifier by itself is not repository attribution: other
unkeyed summaries on that task stay out of repository-scoped recent-session,
handoff, and brief-freshness results. This keeps an explicitly keyed sibling
visible while preventing task-level metadata from importing unrelated work into
a project result.

DuckLake project-brief freshness uses the same bounded daily repository rollup
and native-alias rule as recent sessions. It does not scan the full event
history just to decide whether a stored brief is stale. A missing or unavailable
rollup remains unavailable under the existing five-second read contract; it is
not evidence that a brief is current.

## Container producer

The hub worker reads canonical final session summaries and project briefs from
PostgreSQL. It creates one stable container per session and one per project
brief. Keys contain a SHA-256 digest of source identity, so reruns upsert the same
rows. Reruns preserve creation and source-generation timestamps; older sources
cannot overwrite a newer container. A source deletion does not delete an existing
container, and independently curated containers are retained.

Each container carries a label, type, confidence, evidence link, session/task
links, next action, open questions, summary, and last activity. Evidence uses
`drover://session/<id>` or `drover://project/<key>` references plus the source
generation timestamp and classification basis. `source_harness` comes from the
central session registry when known, including native session aliases.

Classification is deliberately conservative:

| Evidence | Type | Confidence |
| --- | --- | --- |
| Explicit valid `owner/name` project key | `code_project` | 0.95 |
| Other session evidence | `general_activity` | 0.5 |

These confidence values describe a rule, not a model probability. The writer does
not infer personal, operational, research, or conversation types from prose. The
existing vocabulary and curated classifications remain supported by the readers.

Only allowlisted derived fields are copied. Raw prompts, transcripts, tool
payloads, environment values, and arbitrary source metadata are excluded.
Credential-shaped values are redacted before truncation or persistence. Text over
16,384 characters is replaced by an explicit omission notice before credential
regexes run; copied text is capped at 4,096 characters and labels at 160.
Credential-shaped identities are rejected rather than turned into broken links.

An existing `redaction_policy` is never weakened. `metadata-only` suppresses
copied narrative, next actions, and questions; unknown explicit policies prevent
writer updates. Resume returns no linked summaries for those restrictive
policies. The default `session-summary-redacted` policy permits redacted linked
summaries. Older published rows with an absent policy use that default when
resuming. DuckLake byte limits are checked before redaction.

Compatibility mode uses the existing `context_containers` table. DuckLake mode
publishes and certifies an authoritative source revision through the coverage
APIs, under the projection fence. It does not import the compatibility table or
bypass verification. Version 1 remains a bounded compatibility payload. Version
2 stores append-only context-source rows plus a small complete manifest: row
count, an ordered digest of normalized rows, and the source snapshot observation.
The manifest describes a complete source *as of that PostgreSQL snapshot*; it
does not claim that later mutable source state is included.

The DuckLake writer owns one PostgreSQL repeatable-read transaction before it
reads summaries, briefs, session identities, or prior policy rows. It keyset
reads and writes at most 500 rows and 1 MiB per page, preserves retained
contexts, restrictive or unknown policies, creation times, and source-generation
timestamps, then certifies the complete ordered manifest. A source observation
and certification time are publication facts; neither replaces a row's source
generation timestamp. Watermark labels are publisher labels and need not be a
content hash: the manifest digest is the content proof.

Responses remain bounded to 1,000 rows and 1 MiB, while source pages remain
bounded to 500 rows and 1 MiB. A per-source byte oversize fails closed instead
of raising a cap or truncating evidence. Current rows and a retained v2 source
are validated against the recorded manifest before reuse. Duplicate fresh input
is rejected; retained rows are copied only after fresh rows are accepted. A
snapshot, source, or receipt mismatch is unavailable, with no older healthy
fallback. A failed certificate leaves coverage explicitly unavailable.

The four context tools use these rows directly: `drover_recent_contexts` lists
containers, `drover_context_brief` selects one by ID or label, `drover_open_loops`
filters known actions/questions, and `drover_resume_context` retrieves the
container and permitted linked summaries.

## Configuration and backfill

The worker is off by default:

```toml
[context_containers]
enabled = false
```

Enabling it requires the central PostgreSQL control store. In compatibility
mode, the all or analytics role runs a pass every 60 seconds; the API-only role
does not start derived workers. In DuckLake mode, the long-lived outbox exporter
owns the mutation fence and publishes the opted-in context source with that
same fence at startup and on the existing 60-second cadence. After an
acknowledged export it re-certifies the already verified source against the new
lake binding; it does not append a full source revision for every export. A
separate context worker does not contend for a second DuckLake fence. The flag
is independent of model-worker flags because this producer does not call a
model. This change does not enable the flag on any host.

Backfill uses the same writer and is dry-run by default, even with the worker
flag disabled:

```sh
drover-server --config <config.toml> context backfill-containers
drover-server --config <config.toml> context backfill-containers --dry-run
```

The JSON report includes source, created, updated, unchanged, and applied counts.
Dry-run writes no containers, source revisions, or certificates, and does not
create a missing analytical database. Applying requires explicit `--apply`:

```sh
drover-server --config <config.toml> context backfill-containers --apply
```

The compatibility table must already be initialized before apply. For DuckLake,
the selected catalog and serving proof must be valid, and coverage tables must
have been explicitly provisioned through
`drover.server.lake.coverage.provision_coverage`. The writer and CLI do not create
proof tables or silently repair an invalid selection. A separate CLI process
cannot open a compatibility catalog held by the running server; use an offline
maintenance window for compatibility-mode apply.

`--max-containers` affects only the compatibility-mode backfill bound. DuckLake
complete-source publication is not capped at one response; its page and response
bounds above still apply. Provisioning remains an explicit, additive operator
operation through `drover.server.lake.coverage.provision_coverage(path)`; neither
the writer nor a new convenience CLI auto-provisions tables or indexes.

Before any live provision, an operator must use the effective service
configuration and complete a coherent verified backup, strict restore, and
candidate/old compatibility rehearsal. The worker remains opt-in and disabled by
default; when enabled its existing pass is 60 seconds. DuckLake selection, proof,
and principal checks remain required. A source commit neither enables production,
certifies live coverage, nor installs a runtime. Live recall acceptance and
snapshot freshness remain separate operational checks.
