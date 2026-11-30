"""Versioned owner-tool contract over the existing Drover continuity endpoint.

An OpenClaw plugin may expose this contract through normal tool registration.
This module does not register a runtime plugin, message a session, execute an
action, retry a transport call, or acknowledge a delivery implicitly.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

ENDPOINT = "/harness/factory-observer/continuity"
TOOL_NAME = "drover_continuity_owner"
Scope = Literal["implementation", "integration", "deployment"]
Id = Annotated[str, Field(min_length=1, max_length=191, pattern=r"\S")]
Checkpoint = Annotated[str, Field(min_length=1, max_length=4000, pattern=r"\S")]
EventId = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Epoch = Annotated[int, Field(ge=1)]
Kind = Literal["worker_awaiting_input", "worker_brief_completed", "ci_red", "ci_green"]
# The owner only reports the kinds above, but its inbox also carries the
# hub-projected worker facts (launch and explicit Drover-State declarations).
# A reply schema that rejects them fails the whole poll, so the owner never wakes.
InboxKind = Literal[
    "worker_started",
    "worker_awaiting_input",
    "worker_brief_completed",
    "worker_done",
    "worker_blocked",
    "worker_needs_approval",
    "ci_red",
    "ci_green",
]


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Poll(WireModel):
    operation: Literal["poll"]
    run_id: Id | None = None
    limit: Annotated[int, Field(ge=1, le=50)] = 20
    # OpenClaw supplies these optional liveness hints on owner polls.
    last_error: Annotated[str, Field(max_length=1000)] | None = None
    session_activity_at: datetime | None = None


class Initialize(WireModel):
    operation: Literal["initialize"]


class Lease(WireModel):
    operation: Literal["lease"]
    run_id: Id | None = None
    owner_epoch: Epoch | None = None
    # Zero is the bounded shutdown-path release sent by the plugin.
    lease_seconds: Annotated[int, Field(ge=0, le=300)] = 60


class Report(WireModel):
    operation: Literal["report"]
    run_id: Id | None = None
    source_event_id: Id
    subject: Id
    sequence: Annotated[int, Field(ge=0, le=2**63 - 1)]
    kind: Kind
    summary: Annotated[str, Field(min_length=1, max_length=2000, pattern=r"\S")]


class Consume(WireModel):
    operation: Literal["consume"]
    run_id: Id | None = None
    owner_epoch: Epoch


class Acknowledge(WireModel):
    operation: Literal["acknowledge"]
    run_id: Id | None = None
    owner_epoch: Epoch
    event_id: EventId
    checkpoint: Checkpoint


class ActionIntent(WireModel):
    operation: Literal["action_intent"]
    run_id: Id | None = None
    owner_epoch: Epoch
    wake_id: EventId
    action_fingerprint: Id
    artifact: Checkpoint | None = None


class OwnerToolCall(WireModel):
    version: Literal[1]
    request: Annotated[
        Poll | Initialize | Lease | Report | Consume | Acknowledge | ActionIntent,
        Field(discriminator="operation"),
    ]


class DeliveryEscalation(WireModel):
    """Sanitized durable health signal for an unacknowledged observation."""

    state: Literal["delivery_stalled", "delivery_blocked", "superseded_by_terminal"]
    wake_id: EventId
    attempts: Annotated[int, Field(ge=3)] | None = None
    reason: Literal["authentication_required"] | None = None
    successor_wake_id: EventId | None = None

    @model_validator(mode="after")
    def check_shape(self):
        if self.state == "delivery_stalled" and self.attempts is None:
            raise ValueError("stalled delivery needs attempts")
        if self.state == "delivery_blocked" and self.reason is None:
            raise ValueError("blocked delivery needs a typed reason")
        if self.state != "delivery_blocked" and self.reason is not None:
            raise ValueError("only blocked delivery carries a failure reason")
        if self.state == "superseded_by_terminal" and self.successor_wake_id is None:
            raise ValueError("superseded delivery needs terminal successor")
        return self


class OwnerAction(WireModel):
    action_id: str
    event_id: EventId
    type: Literal[
        "observe_worker_start",
        "request_input",
        "review_worker_result",
        "resolve_worker_block",
        "request_approved_gate",
        "correct_ci",
        "review_ci",
        "review_late_report",
        "request_explicit_approval",
    ]
    authority_scope: Scope
    authorized: bool
    action_intent: ActionIntentReceipt | None = None
    escalation: DeliveryEscalation | None = None

    @model_validator(mode="after")
    def check_authority(self):
        if self.action_id != "observer-action-" + self.event_id:
            raise ValueError("action identity must match its durable event")
        blocked = self.authority_scope == "deployment"
        if (
            self.authorized == blocked
            or (self.type == "request_explicit_approval") != blocked
        ):
            raise ValueError("deployment requires explicit external approval")
        return self

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if value.get("action_intent") is None:
            value.pop("action_intent")
        if value.get("escalation") is None:
            value.pop("escalation")
        return value


class ActionIntentReceipt(WireModel):
    wake_id: EventId
    action_fingerprint: Id
    state: Literal["intent", "complete"]
    artifact: Checkpoint | None


class OwnerLease(WireModel):
    id: Id | None
    epoch: Annotated[int, Field(ge=0)]
    lease_until: datetime | None
    live: bool


class OwnerTelemetry(WireModel):
    """Read-only owner liveness recorded by the bounded poll endpoint."""

    owner_id: Id
    session_activity_at: datetime | None
    last_error: Annotated[str, Field(min_length=1, max_length=1000)] | None


class OwnerHandoff(WireModel):
    authorized_owner_id: Id | None
    state: Literal[
        "awaiting_completion",
        "authorization_required",
        "owner_lease_required",
        "acknowledgement_required",
        "acknowledged",
        "delivery_exhausted",
        "failed",
    ]


class CompletionReceiptError(WireModel):
    harness_event_id: Id
    state: Literal["pending_authorization", "rejected"]
    reason: Id


class CompletionReceipts(WireModel):
    counts: dict[
        Literal["projected", "pending_authorization", "rejected"],
        Annotated[int, Field(ge=0)],
    ]
    errors: Annotated[list[CompletionReceiptError], Field(max_length=50)]


class InboxReport(WireModel):
    source: Id
    source_event_id: Id
    subject: Id
    sequence: Annotated[int, Field(ge=0, le=2**63 - 1)]
    kind: InboxKind
    summary: Annotated[str, Field(min_length=1, max_length=2000)]


class DeliveryDiagnostic(WireModel):
    """One bounded, non-sensitive post-consume failure category."""

    first_failure: Literal[
        "owner_session_unavailable",
        "owner_claim_unavailable",
        "owner_turn_submit_failed",
        "github_receipt_not_settled",
    ]
    recorded_at: datetime


class InboxEntry(WireModel):
    event_id: EventId
    state: Literal["pending", "delivered", "exhausted"]
    # Native start observations can retry after transient owner outages;
    # their persisted identity and backoff remain bounded by the hub contract.
    attempts: Annotated[int, Field(ge=0)]
    next_delivery_at: datetime | None
    report: InboxReport
    superseded_by_terminal: EventId | None = None
    delivery_diagnostic: DeliveryDiagnostic | None = None


class AcknowledgedAction(WireModel):
    """Minimal immutable action identity retained after its ACK."""

    type: Literal[
        "observe_worker_start",
        "request_input",
        "review_worker_result",
        "resolve_worker_block",
        "request_approved_gate",
        "correct_ci",
        "review_ci",
        "review_late_report",
        "request_explicit_approval",
        "acknowledge_github_acceptance",
    ]
    action_id: Id


class AcknowledgedActionIntent(ActionIntentReceipt):
    owner_epoch: Annotated[int, Field(ge=0)]
    effect_recorded: bool

    @model_validator(mode="after")
    def check_effect_state(self):
        if self.effect_recorded != (self.state == "complete"):
            raise ValueError("effect marker must match action-intent state")
        return self


class AcknowledgedOwnerClaim(WireModel):
    wake_id: EventId
    client_turn_id: Id
    state: Literal["claimed", "sent", "completed"]
    # A pre-migration claim has no epoch column. Its absence must remain
    # explicit instead of being treated as a current owner fence.
    owner_epoch: Annotated[int, Field(ge=0)] | None
    created_at: datetime
    updated_at: datetime


class AcknowledgedInboxEntry(WireModel):
    """Read-only exact wake/receipt correlation after acknowledgement."""

    event_id: EventId
    attempts: Annotated[int, Field(ge=0)]
    acknowledged_at: datetime | None
    report: InboxReport
    action: AcknowledgedAction | None
    action_intent: AcknowledgedActionIntent | None
    owner_claim: AcknowledgedOwnerClaim | None

    @model_validator(mode="after")
    def check_correlation(self):
        if (
            self.action is not None
            and self.action.action_id != "observer-action-" + self.event_id
        ):
            raise ValueError("acknowledged action must match its durable event")
        if self.action_intent is not None:
            if self.action is None:
                raise ValueError("action intent requires an acknowledged action")
            if (
                self.action_intent.wake_id != self.event_id
                or self.action_intent.action_fingerprint != self.action.action_id
            ):
                raise ValueError("action intent must match its acknowledged wake")
        if self.owner_claim is not None and self.owner_claim.wake_id != self.event_id:
            raise ValueError("owner claim must match its acknowledged wake")
        return self


class IntegrationSerialization(WireModel):
    """Read-only reservation state for a serialized integration delivery."""

    repository: Id
    key: Id
    generation: Annotated[int, Field(ge=1)]
    owner_epoch: Annotated[int, Field(ge=0)]
    state: Literal["reserved", "released"]
    held_by_run: bool


class ContinuityProjection(WireModel):
    version: Literal[1]
    run_id: Id
    session_id: Id
    expected_revision: Annotated[int, Field(ge=0)]
    authority: Literal["taskflow"]
    objective: Checkpoint
    checkpoint: Checkpoint
    authority_scope: Scope
    scope_limit: Literal["commit_only", "publish_review", "explicit_approval_required"]
    delivery_role: Literal["standard", "integration_serialized"]
    # Older hubs do not project this field.  Keep that reply compatible while
    # accepting the optional candidate-bound attestation from newer hubs.
    expected_effect_artifact: Checkpoint | None = None
    # New signed runs carry an explicit bool. A pre-migration run has no
    # immutable provenance selection, which remains an explicit wire unknown.
    committed_provenance: bool | None = None
    # A signed M2 run may intentionally hand off only after receipt completion.
    # Legacy rows remain null; ordinary new runs carry false.
    m2_ack_pending: bool | None = None
    integration_serialization: IntegrationSerialization | None
    owner_handoff: OwnerHandoff
    owner: OwnerLease
    # Older hubs omit telemetry entirely; newer hubs return only the exact
    # handoff owner record, never a different agent's activity.
    owner_telemetry: OwnerTelemetry | None = None
    worker_state: Literal[
        "unknown",
        "started",
        "awaiting_input",
        "brief_completed",
        "done",
        "blocked",
        "needs_approval",
    ]
    terminal_release: Literal[False]
    next_action: OwnerAction | None
    recovery: Literal[
        "claim_owner",
        "reclaim_expired_owner",
        "approval_required",
        "manual_attention",
        "continue_owner",
    ]
    owner_wake: bool
    inbox_counts: dict[
        Literal["pending", "delivered", "acknowledged", "exhausted"],
        Annotated[int, Field(ge=0)],
    ]
    completion_receipts: CompletionReceipts
    events: Annotated[list[InboxEntry], Field(max_length=50)]
    acknowledged_events: Annotated[list[AcknowledgedInboxEntry], Field(max_length=50)]
    has_more: bool

    @model_validator(mode="after")
    def check_scope(self):
        limits = {
            "implementation": "commit_only",
            "integration": "publish_review",
            "deployment": "explicit_approval_required",
        }
        if self.scope_limit != limits[self.authority_scope]:
            raise ValueError("projection scope limit is inconsistent")
        if (
            self.next_action
            and self.next_action.authority_scope != self.authority_scope
        ):
            raise ValueError("action cannot broaden run authority")
        if self.authority_scope == "deployment" and self.owner_wake:
            raise ValueError("approval-blocked deployment cannot wake an executor")
        return self


class OwnerToolReply(WireModel):
    version: Literal[1] = 1
    continuity: ContinuityProjection
    event_id: EventId | None = None
    delivery: OwnerAction | None = None
    action_intent: ActionIntentReceipt | None = None


class ContinuityEndpoint(Protocol):
    """Injected, normally authenticated HTTP/tool transport, not messaging RPC."""

    def get(self, path: str, *, query: dict) -> dict: ...
    def post(self, path: str, *, body: dict) -> dict: ...


def owner_tool_definition() -> dict:
    """Reviewable input schema for normal OpenClaw plugin-tool registration.

    The runtime still needs an execute handler/transport and existing tool
    authorization. Returning this descriptor does not register or enable it.
    """
    return {
        "name": TOOL_NAME,
        "description": "Initialize/report/lease/consume/ack Drover owner continuity. Actions are advisory; no Factory controls, merge or deployment. Ack only after idempotent owner reconciliation.",
        "parameters": OwnerToolCall.model_json_schema(),
    }


class OpenClawOwnerAdapter:
    """Explicit tool calls for one trusted owner/run/scope, with no local ledger.

    A runtime binds these values from trusted owner context, not model input.
    Initialize the correlated observer run through the existing endpoint first.
    HTTP failures propagate; an unknown consume outcome requires polling and
    reconciliation by action_id, never an automatic ack or blind action retry.
    """

    def __init__(
        self,
        endpoint: ContinuityEndpoint,
        *,
        run_id: str,
        owner_id: str,
        authority_scope: Scope,
        session_id: str | None = None,
        objective: str | None = None,
        checkpoint: str | None = None,
        handoff_token: str | None = None,
    ):
        # Reuse strict field validation without accepting credentials or URLs.
        context = _OwnerContext(
            run_id=run_id, owner_id=owner_id, authority_scope=authority_scope
        )
        self.endpoint = endpoint
        self.context = context
        self.session_id = session_id
        self.objective = objective
        self.checkpoint = checkpoint
        self.handoff_token = handoff_token

    def invoke(self, payload: dict) -> OwnerToolReply:
        call = OwnerToolCall.model_validate(payload)
        request = call.request
        context = self.context
        if getattr(request, "run_id", None) not in (None, context.run_id):
            raise ValueError("request run_id differs from the trusted owner run")
        if isinstance(request, Poll):
            raw = self.endpoint.get(
                ENDPOINT, query={"run_id": context.run_id, "limit": request.limit}
            )
        else:
            # Run scope is immutable. A first handoff may be unbound, but its
            # preflight still must match the trusted run and scope before POST.
            self._reply(
                self.endpoint.get(
                    ENDPOINT, query={"run_id": context.run_id, "limit": 1}
                ),
                allow_unbound_owner=isinstance(request, Initialize),
            )
            if isinstance(request, Initialize):
                if not all((self.session_id, self.objective, self.checkpoint)):
                    raise ValueError("trusted initialization binding is required")
                body = {
                    "operation": "initialize",
                    "session_id": self.session_id,
                    "objective": self.objective,
                    "checkpoint": self.checkpoint,
                    "authority_scope": context.authority_scope,
                }
                if self.handoff_token is not None:
                    body["handoff_token"] = self.handoff_token
            else:
                body = request.model_dump(exclude_none=True)
                body["run_id"] = context.run_id
            if isinstance(request, Report):
                body["source"] = "openclaw"
            elif not isinstance(request, Initialize):
                body["owner_id"] = context.owner_id
            raw = self.endpoint.post(ENDPOINT, body=body)
        reply = self._reply(raw)
        projection = reply.continuity
        if isinstance(request, Consume):
            if "delivery" not in raw or (
                reply.delivery is not None and reply.delivery != projection.next_action
            ):
                raise ValueError(
                    "consume reply is missing or mismatches durable action"
                )
        elif "delivery" in raw:
            raise ValueError("only consume may deliver an owner action")
        if isinstance(request, (Lease, Consume, Acknowledge, ActionIntent)):
            if projection.owner.id != context.owner_id or not projection.owner.live:
                raise ValueError("reply no longer carries the trusted live owner")
            if (
                isinstance(request, (Consume, Acknowledge))
                and projection.owner.epoch != request.owner_epoch
            ):
                raise ValueError("reply no longer carries the requested owner epoch")
        if isinstance(request, Report):
            if reply.event_id is None:
                raise ValueError("report reply must carry the durable event identity")
        elif "event_id" in raw:
            raise ValueError("only report may return an event identity")
        if isinstance(request, ActionIntent):
            if reply.action_intent is None:
                raise ValueError("action intent reply must carry its durable receipt")
        elif "action_intent" in raw:
            raise ValueError("only action intent may return a receipt")
        return reply

    def _reply(self, raw: dict, *, allow_unbound_owner: bool = False) -> OwnerToolReply:
        # Strict JSON validation permits wire ISO timestamps without coercing
        # epoch strings/bools, unknown action names, or authority expansions.
        if "version" in raw:
            raise ValueError("endpoint must return the existing boundary envelope")
        reply = OwnerToolReply.model_validate_json(json.dumps({"version": 1, **raw}))
        projection = reply.continuity
        if (
            projection.run_id != self.context.run_id
            or projection.authority_scope != self.context.authority_scope
        ):
            raise ValueError("reply does not match the trusted owner run/scope")
        if projection.owner_handoff.authorized_owner_id not in (
            {None, self.context.owner_id}
            if allow_unbound_owner
            else {self.context.owner_id}
        ):
            raise ValueError("reply does not match the trusted owner identity")
        return reply


class _OwnerContext(WireModel):
    run_id: Id
    owner_id: Id
    authority_scope: Scope
