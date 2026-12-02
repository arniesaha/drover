# OpenClaw owner-tool protocol - #497 follow-through

`drover.server.harness.openclaw_owner` defines the minimal version-1 owner
interface over `/harness/factory-observer/continuity`. It exports a JSON-schema
tool descriptor (`drover_continuity_owner`), strict Pydantic request/response
types, and `OpenClawOwnerAdapter.invoke`. It has no action executor, scheduler,
messaging transport, automatic retries, implicit acknowledgments, or local
continuity ledger. TaskFlow/Factory retains lifecycle authority.

The standalone [inactive OpenClaw plugin](../plugins/openclaw-continuity-owner/README.md)
now implements normal `api.registerTool` registration, trusted host session/config
binding, and authenticated Drover HTTP. It is not installed or activated. Tests
execute the current NAS 2026.9.9 source entry resolver/registrar with fake registry
bookkeeping and real synthetic authenticated Drover HTTP;
live Gateway discovery, parent messaging, and activation remain unverified.
The linked README records SDK/version evidence, packaging and exact parent canary
steps. No credential, configuration, policy, or service change was made.
OpenClaw 2026.9.9 artifact packing additionally requires the entry's static
tool-authoring metadata; the package exposes that metadata while retaining its
V2 session-authority factory. A plain runtime-loadable entry alone is not
packable.

## Trusted binding and normal invocation

Before an owner initializes an observer run, its bound Drover host credential
(or the existing legacy operator bearer) must issue a one-time `issue_handoff`
for the intended `credential:<credential-id>`. The named owner redeems that
token through `initialize`; the server records the immutable owner identity
only after this proof. It then binds the adapter's `run_id`, `owner_principal`
(that exact derived principal), and `authority_scope` outside model input. The
inactive plugin separately binds its
trusted OpenClaw `ownerSessionKey` for tool discovery; that session key is never
sent as an HTTP owner identity.
The tool request cannot choose another run, observer session, objective,
checkpoint, token, impersonated owner, scope, URL, command, or arbitrary
endpoint path. A trusted plugin configuration may optionally provide the
observer session/objective/checkpoint and a handoff-token environment-variable
name. The owner may then explicitly invoke `initialize` to redeem that token,
or safely replay initialization to recover durable pending receipts. Poll never
does this mutation automatically.
All transport calls use the fixed existing continuity endpoint. The injected
`ContinuityEndpoint.get/post` transport must enforce ordinary Drover authentication;
the Python protocol neither implements nor bypasses authentication.
The Python adapter uses a bounded GET before every mutation to check the run's
immutable scope against the trusted binding. Its first initialization tolerates
only an unbound owner in that preflight, then requires the returned response to
bind the configured owner after its fixed trusted configuration, bearer-derived
owner, and server-validated handoff token are applied. The Node plugin posts
its equally trusted first-initialization binding directly and validates the
bound response. The HTTP endpoint also rejects a
lease, consume, or ack whose JSON owner differs from the authenticated bearer
before state mutation. A wrong scope or owner is refused before any POST,
including ack.

[OpenClaw's supported plugin API](https://docs.openclaw.ai/plugins/sdk-overview/tools-and-commands)
provides `api.registerTool(...)` for agent-visible tools. The inactive package
binds this schema and execute handler using that path. A
parent can then explicitly invoke the normally available tool, or use authorized
[normal session messaging](https://docs.openclaw.ai/concepts/session-tool) to ask
the bound owner to invoke it. Message receipt is data, not a Drover acknowledgment.
This module never sends a message. Shell messaging and direct Gateway RPC are
not part of the protocol.

Every tool call uses this envelope:

```json
{
  "version": 1,
  "request": {"operation": "consume", "owner_epoch": 1}
}
```

| operation | Request fields | Boundary operation |
| --- | --- | --- |
| `poll` | optional `limit` (1–50, default 20) | GET status for the bound run |
| `lease` | optional `owner_epoch`, `lease_seconds` (1–300, default 60) | lease/CAS renewal for the bound owner |
| `report` | `source_event_id`, `subject`, `sequence`, `kind`, `summary` | immutable report with source `openclaw` |
| `consume` | `owner_epoch` | commit and return one advisory owner action |
| `acknowledge` | `owner_epoch`, `event_id`, `checkpoint` | atomically acknowledge and checkpoint owner continuation |

Unknown fields/operations/versions and coerced epoch values (strings or booleans)
are rejected before transport. Replies validate run/scope, TaskFlow authority,
scope limits, event/action identities, bounded inbox fields, allowed action
vocabulary, and the current owner fence for owner mutations. Unsupported action
names such as `merge` fail validation. A response validation failure can follow
a committed endpoint call; the owner must poll to resolve the outcome.

`OwnerToolReply` contains `version: 1`, the typed `continuity` projection,
optional `event_id` for reports, optional `delivery` for consume, and bounded
owner-delivery and acknowledgement fields when the server supplies them. The
exported schema remains closed to unknown fields. An OpenClaw execute handler
may render its JSON as a normal tool result. The package tests SDK-shaped result
wrapping, actual NAS source entry resolution and registration with fake registry
bookkeeping, not a running Gateway. Private integration #1087 separately
exercised an authorized external owner effect and same-wake acknowledgement.
That scoped evidence does not establish unattended fleet-wide behavior or every
installation; see the [continuity reliability boundary](operations/github-acceptance-pilot.md#continuity-reliability-boundary).

## Explicit delivery, reconciliation, and ack

The owner keeps the returned lease epoch and renews with it. Worker completion
becomes a durable report and then `review_worker_result`; it does not release
the run. CI green becomes `review_ci`, never merge. CI red becomes `correct_ci`.
The owner explicitly reconciles the action in its allowed scope and explicitly
acks with the event ID and updated checkpoint. Initialization, schema generation,
polling, receipt of a message/tool reply, and tool-result rendering do not ack.

For an initialized Factory observer with an authorized handoff, Drover also
projects a real sequenced `turn_complete` harness event into that same durable
report path as source `drover`. Its bounded batch projector retains a receipt
per harness event (`projected`, `pending_authorization`, or `rejected`) in the
same transaction; status distinguishes authorization, lease, acknowledgment,
and failed/rejected states. The run/session binding already exists in
`factory_observer_runs`; no OpenClaw parent identity is added or inferred. The
focused completion canary therefore proves only completion → durable ledger →
trusted bound owner adapter → explicit acknowledgment. It intentionally does not claim that Drover can
establish OpenClaw parent ownership, deliver a parent message, or resume a
parent session.

Implementation remains commit-only; integration remains review/publish;
deployment produces an unauthorized `request_explicit_approval` action and the
endpoint refuses its ack. A label does not grant worker tools or approval.
The adapter never performs the proposed action. Terminal release remains
external and is never inferred from `worker_brief_completed` or CI green.

On delivery/transport failure, no automatic follow-up call is made. Consume may
have committed before its reply was lost. Poll reconstructs the outstanding
action; retrying consume respects the existing three-delivery budget and
5/10/20-second backoff. The owner must reconcile any prior side effect using the
stable `action_id` before acknowledging. Duplicate report/ack retries retain
the immutable event identity and cannot overwrite a later checkpoint. This is
at-least-once delivery with idempotent consumption, not exactly once.

`tests/test_openclaw_owner_protocol.py` explicitly names its in-process mock
normal-tool harness. Its injected endpoint calls the real durable continuity
boundary/store, reconstructed on every call. It proves completion → event →
authorized action → explicit ack → reconstructed adapter/store → no duplicate
delivery; both CI colors; a reply lost after committed consume retaining the
unacknowledged action; and recovery without implicit ack. It also checks trusted
scope/identity rejection and approval blocking. This is not evidence of a live
OpenClaw session, SDK plugin registration, authenticated runtime transport, or
parent-message delivery. PostgreSQL proof is in its separate test module.

## Evidence for the OpenClaw integration/core handoff

Observed in worker `harness-f5032b0f-837b-4769-8fcd-f39fb48d6281` on 2026-10-03:

- The child catalog has no callable `sessions_send`; the user confirms the parent
  has that first-class tool. Child catalog absence is not a core defect.
- The prior missing Drover registration/execute transport is implemented in the
  inactive standalone package. No messaging call or RPC/shell substitution was used.
- Corrected target evidence: NAS OpenClaw 2026.9.9,
  `157d65380817f3d3b8b2b7a58bbe91574ad03707`, at
  `~/clawd/projects/openclaw`, read through the existing
  `${OPENCLAW_NAS_SOURCE}` mount. Prior Studio 2026.3.13
  proof targeted the wrong checkout and is superseded. Current SDK requires
  manifest `contracts.tools`; repaired registration also uses the V2 live host
  invocation guard. Source locations/runtime limits are in the package README.
- Actual NAS source resolver/registrar with fake registry bookkeeping plus real
  synthetic authenticated Drover HTTP is tested. Actual parent runtime version, registration diagnostics, authorized
  discovery, tool results and normal messaging traces remain the integration gate.

The earlier issue candidate described missing adapter wiring, now supplied as
inactive product code; no core issue is asserted or filed. A real runtime failure
must capture the above diagnostics before core classification. Parent messaging
retains normal authorization/provenance; message receipt never acknowledges the
Drover event. No runtime workaround was installed.

Integration/release stays with
`agent:coder:subagent:1998228b-5eb6-4b11-87a5-339a54576178`.
This worker remains implementation/commit-only. Watchers stay report-only.
Hermes, live approval handoff, publication/review and terminal release remain
untested external integration boundaries.
