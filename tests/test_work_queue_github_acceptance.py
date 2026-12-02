"""Pilot acceptance crosses WorkService and the GitHub HTTP client seam."""

import copy
import hashlib
import hmac
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_hub_work_items import _register
from test_work_queue_execution import (  # noqa: F401
    ACTOR,
    complete,
    launch,
    service,
    update,
)
from test_work_queue_github import Response

from drover.server.harness.registry import HarnessRegistry
from drover.server.work_queue import runtime
from drover.server.work_queue.config import (
    GitHubAcceptanceProfile,
    GitHubExistingSessionBinding,
    GoalScope,
)
from drover.server.work_queue.github import GitHubProvider, ProviderUnavailable
from drover.server.work_queue.github_events import (
    GitHubProviderIngestionWorker,
    GitHubWebhookWorker,
)
from drover.server.work_queue.runtime import HarnessBridge
from drover.server.work_queue.service import WorkActor, identity

SHA = "a" * 40
CRITERIA = "The selected journey succeeds and its negative control fails."
BODY = f"<!-- drover:acceptance -->\n{CRITERIA}\n<!-- /drover:acceptance -->"
PROFILE = dict(
    pull_number=9,
    criteria=CRITERIA,
    instructions="Run the selected journey and its negative control in isolation.",
    behavioral_check="owner-journey",
    app_id=42,
    owner_id=81,
    amendment_record="Initial independently reviewed pilot contract",
)


class GitHub:
    def __init__(self):
        self.body = BODY
        self.head = SHA
        self.closed = 0
        self.state = "open"
        self.reads = []
        self.evidence = None
        self.overrides = {}
        self.close_timeout = False

    def request(self, method, url, **kwargs):
        path = url.removeprefix("https://api.github.com")
        self.reads.append((method, path))
        if method == "PATCH":
            self.closed += 1
            if self.close_timeout:
                raise TimeoutError("uncertain close")
            self.state = "closed"
            return Response({})
        if method == "PUT":
            return Response({})
        routes = {
            "/user": {"id": 50},
            "/repos/example/project/issues/1": {
                "number": 1,
                "state": self.state,
                "body": self.body,
                "labels": [{"name": "goal:test"}, {"name": "status:review"}],
            },
            "/repos/example/project/issues/1/events": [],
            "/repos/example/project/pulls/9": {
                "head": {"sha": self.head},
                "base": {"ref": "main", "repo": {"full_name": "example/project"}},
            },
            "/repos/example/project/branches/main/protection/required_status_checks": {
                "checks": [{"context": "required", "app_id": 42}],
            },
            f"/repos/example/project/commits/{SHA}/check-runs": {
                "check_runs": [
                    {
                        "id": 3,
                        "name": "required",
                        "head_sha": SHA,
                        "app": {"id": 42},
                        "status": "completed",
                        "conclusion": "success",
                    }
                ],
            },
        }
        if path in self.overrides:
            data = copy.deepcopy(self.overrides[path])
            if isinstance(data, dict) and "check_runs" in data and self.evidence:
                data["check_runs"].append(copy.deepcopy(self.evidence))
            return Response(data)
        if path.endswith("/check-runs/7") and self.evidence:
            return Response(self.evidence)
        if path.endswith("/reviews/8") and self.evidence:
            return Response(
                {
                    "id": 8,
                    "state": "APPROVED",
                    "commit_id": SHA,
                    "user": {"id": 81, "type": "User"},
                    "body": "drover-acceptance:" + self.evidence["external_id"],
                }
            )
        data = copy.deepcopy(routes.get(path))
        if isinstance(data, dict) and "check_runs" in data and self.evidence:
            data["check_runs"].append(copy.deepcopy(self.evidence))
        return Response(data, 200 if path in routes else 404)


def pilot(service, profile=PROFILE):
    work = launch(service)
    service.harness.sessions[work["run_key"]].status = "completed"
    config = service.config.goals[0].model_dump()
    config["github_acceptance_profiles"] = {"1": profile}
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    scope = GoalScope.model_validate(config)
    service.config = service.config.model_copy(update={"goals": [scope]})
    client = GitHub()
    service.providers["goal"] = GitHubProvider(
        service.config.workspace_id, scope, session=client
    )
    return client, complete(service, work)


def test_forged_flags_and_evidence_label_cannot_close_pilot(service, monkeypatch):
    monkeypatch.setenv("TEST_TOKEN", "synthetic")
    client, verify = pilot(service)
    service.harness.sessions[verify["run_key"]].status = "completed"
    with pytest.raises(ValueError, match="evidence"):
        update(
            service,
            verify,
            "verified",
            behavioral_passed=True,
            checks_rerun=True,
            evidence_key="check:passed",
        )
    assert client.closed == 0


def ready(service, monkeypatch, profile=PROFILE):
    monkeypatch.setenv("TEST_TOKEN", "synthetic")
    client, verify = pilot(service, profile)
    service.harness.sessions[verify["run_key"]].status = "completed"
    profile = service.config.goals[0].github_acceptance_profiles["1"]
    client.evidence = dict(
        id=7,
        head_sha=SHA,
        name="owner-journey",
        app={"id": 42},
        external_id=profile.revision,
        status="completed",
        conclusion="success",
        output={
            "summary": "Journey and negative-control observations recorded.",
            "text": "The reviewed journey succeeded; the negative control failed.",
        },
    )
    return client, verify


def verdict(service, verify):
    # Forged flags do not override provider facts, and provider evidence does
    # not require callers to assert success booleans.
    return update(service, verify, "verified", evidence_key="check-run:7:review:8")


def independent_profile():
    profile = dict(PROFILE, review_mode="independent_check")
    profile.pop("owner_id")
    return profile


def independent_verdict(service, verify):
    return update(service, verify, "verified", evidence_key="check-run:7")


@pytest.mark.parametrize(
    ("mapped_hub", "duplicate_current", "expect_verifier"),
    [(False, False, True), (True, False, True), (False, True, False)],
)
def test_empty_workflow_pr_list_continues_unique_configured_delivery(
    service, monkeypatch, mapped_hub, duplicate_current, expect_verifier
):
    """A signed CI delivery can use one exact installed profile without a hub item."""
    monkeypatch.setenv("TEST_TOKEN", "synthetic")
    monkeypatch.setenv("TEST_GITHUB_WEBHOOK_SECRET", "not-a-real-secret")
    profile = independent_profile()
    config = service.config.goals[0].model_dump()
    config.update(
        github_acceptance_profiles={"1": profile},
        github_event_delivery_profiles={"1": profile_revision(profile)},
        execution_enabled=True,
        execution_cwds={"host": "/configured/checkout"},
        brief_ref="docs/quality-pilots/github-event.md",
        continuity_owner_id="drover:owner/goal",
        continuity_owner_harness="codex",
    )
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    scope = GoalScope.model_validate(config)
    webhook = service.config.github_webhook.model_copy(
        update={"secret_env": "TEST_GITHUB_WEBHOOK_SECRET"}
    )
    service.config = service.config.model_copy(
        update={"goals": [scope], "github_webhook": webhook}
    )
    service.github_webhooks.config = webhook
    client = GitHub()
    client.overrides["/repos/example/project/issues/1"] = {
        "number": 1,
        "state": "open",
        "body": BODY,
        "labels": [{"name": "goal:test"}, {"name": "status:queued"}],
    }
    service.providers["goal"] = GitHubProvider(
        service.config.workspace_id, scope, session=client
    )
    service.harness.github_event_delivery = lambda run_key, revision: (
        revision == profile_revision(profile)
    )
    service.harness.terminal_work_done = lambda run_key: (
        service.harness.sessions[run_key].status == "completed"
    )
    if not mapped_hub:
        # A deployed repository can retain closed historical profiles beside
        # one current source. Only provider-backed source resolution may
        # distinguish these; repository-wide static profile counting cannot.
        closed_profile = dict(profile, pull_number=10)
        unrelated_profile = dict(profile, pull_number=11)
        closed = copy.deepcopy(config)
        closed.update(
            goal_id="closed-history",
            goal_label="goal:history",
            continuity_owner_id="drover:owner/closed-history",
            github_acceptance_profiles={"2": closed_profile},
            github_event_delivery_profiles={"2": profile_revision(closed_profile)},
        )
        unrelated = copy.deepcopy(config)
        unrelated.update(
            goal_id="unrelated-source",
            goal_label="goal:other",
            continuity_owner_id="drover:owner/unrelated-source",
            github_acceptance_profiles={"3": unrelated_profile},
            github_event_delivery_profiles={"3": profile_revision(unrelated_profile)},
        )
        closed_scope = GoalScope.model_validate(closed)
        unrelated_scope = GoalScope.model_validate(unrelated)
        scopes = [scope, closed_scope, unrelated_scope]
        if duplicate_current:
            duplicate_profile = dict(profile, pull_number=12)
            duplicate = copy.deepcopy(config)
            duplicate.update(
                goal_id="duplicate-current",
                goal_label="goal:duplicate",
                continuity_owner_id="drover:owner/duplicate-current",
                github_acceptance_profiles={"4": duplicate_profile},
                github_event_delivery_profiles={
                    "4": profile_revision(duplicate_profile)
                },
            )
            duplicate_scope = GoalScope.model_validate(duplicate)
            scopes.append(duplicate_scope)
        service.config = service.config.model_copy(update={"goals": scopes})
        service.providers["closed-history"] = GitHubProvider(
            service.config.workspace_id, closed_scope, session=client
        )
        service.providers["unrelated-source"] = GitHubProvider(
            service.config.workspace_id, unrelated_scope, session=client
        )
        if duplicate_current:
            service.providers["duplicate-current"] = GitHubProvider(
                service.config.workspace_id, duplicate_scope, session=client
            )
        client.overrides["/repos/example/project/issues/2"] = {
            "number": 2,
            "state": "closed",
            "body": BODY,
            "labels": [{"name": "goal:history"}, {"name": "status:review"}],
        }
        client.overrides["/repos/example/project/issues/2/events"] = []
        client.overrides["/repos/example/project/pulls/10"] = {
            "head": {"sha": SHA},
            "base": {"ref": "main", "repo": {"full_name": "example/project"}},
        }
        client.overrides["/repos/example/project/issues/3"] = {
            "number": 3,
            "state": "open",
            "body": BODY,
            "labels": [{"name": "goal:other"}, {"name": "status:review"}],
        }
        client.overrides["/repos/example/project/issues/3/events"] = []
        client.overrides["/repos/example/project/pulls/11"] = {
            "head": {"sha": "c" * 40},
            "base": {"ref": "main", "repo": {"full_name": "example/project"}},
        }
        if duplicate_current:
            client.overrides["/repos/example/project/issues/4"] = {
                "number": 4,
                "state": "open",
                "body": BODY,
                "labels": [
                    {"name": "goal:duplicate"},
                    {"name": "status:review"},
                ],
            }
            client.overrides["/repos/example/project/issues/4/events"] = []
            client.overrides["/repos/example/project/pulls/12"] = {
                "head": {"sha": SHA},
                "base": {"ref": "main", "repo": {"full_name": "example/project"}},
            }
    work = launch(service, "empty-workflow-pr-list")
    host = WorkActor("credential:host", "worker", host_id="host")
    assert service.call(
        "update",
        {
            "goal_id": "goal",
            "number": 1,
            "run_key": work["run_key"],
            "action": "complete",
        },
        host,
    ) == {"outcome": "deferred"}
    service.harness.sessions[work["run_key"]].status = "completed"
    client.overrides["/repos/example/project/issues/1"]["labels"][-1][
        "name"
    ] = "status:review"
    if mapped_hub:
        _register(service, session_id="empty-workflow-pr-list", branch="feature")
        item = service.store.hub_items()[0]
        service.store.patch_hub_item(
            item["id"], pr="https://github.com/example/project/pull/9"
        )
        service.store.append_github_fact(
            item["id"],
            kind="pr_synchronized",
            detail=json.dumps({"head_sha": SHA}),
            head_sha=SHA,
        )
    worker = GitHubWebhookWorker(
        service.store,
        webhook,
        service.github_webhooks,
        service=service,
        retry_delay_seconds=0,
    )
    payload = {
        "repository": {"full_name": "example/project"},
        "workflow_run": {
            "status": "completed",
            "conclusion": "success",
            "head_sha": SHA,
            "head_branch": "feature",
            "pull_requests": [],
        },
    }

    stale_payload = copy.deepcopy(payload)
    stale_payload["workflow_run"]["head_sha"] = "b" * 40
    stale_body = json.dumps(stale_payload).encode()
    assert (
        service.github_webhooks.accept(
            {
                "X-GitHub-Delivery": "empty-workflow-pr-list-stale",
                "X-GitHub-Event": "workflow_run",
                "X-Hub-Signature-256": "sha256="
                + hmac.new(
                    b"not-a-real-secret", stale_body, hashlib.sha256
                ).hexdigest(),
            },
            stale_body,
        )[0]
        == 202
    )
    assert worker.process_once() == 1
    assert [row["run_role"] for row in service.store.links()] == ["work"]

    body = json.dumps(payload).encode()
    assert (
        service.github_webhooks.accept(
            {
                "X-GitHub-Delivery": "empty-workflow-pr-list",
                "X-GitHub-Event": "workflow_run",
                "X-Hub-Signature-256": "sha256="
                + hmac.new(b"not-a-real-secret", body, hashlib.sha256).hexdigest(),
            },
            body,
        )[0]
        == 202
    )

    assert worker.process_once() == 1
    expected_roles = ["work", "verify"] if expect_verifier else ["work"]
    assert [row["run_role"] for row in service.store.links()] == expected_roles


def test_empty_workflow_pr_list_resolves_one_current_configured_source():
    """Only one provider-resolved source can continue an unlinked CI receipt."""
    profile = SimpleNamespace(revision="r" * 64, pull_number=9)

    def scope(goal_id, repo="example/project"):
        return SimpleNamespace(
            goal_id=goal_id,
            repo=repo,
            candidate_source="github",
            continuity_owner_id="drover:owner/" + goal_id,
            github_acceptance_profiles={"1": profile},
            github_event_delivery_profiles={"1": profile.revision},
        )

    class CandidateProvider:
        unavailable = False

        def acceptance_source(self, ref, *, allow_closed=False):
            if self.unavailable:
                raise ProviderUnavailable("github_read_failed")
            return {
                "repo": "example/project",
                "pull": 9,
                "profile": profile.revision,
                "head": SHA,
            }

    candidate = CandidateProvider()

    def item(goal_id, number):
        return candidate, None, SimpleNamespace(number=number), {"state": "open"}

    calls = []
    service = SimpleNamespace(
        config=SimpleNamespace(goals=[scope("one"), scope("two")]),
        item=item,
        advance_github_ci=lambda *args, **kwargs: calls.append((args, kwargs))
        or "pending",
    )
    store = SimpleNamespace(
        find_github_item=lambda **_kwargs: None,
        append_github_fact=lambda *_args, **_kwargs: None,
        record_github_ci_rollup=lambda *_args, **_kwargs: True,
    )
    counts = []
    worker = GitHubWebhookWorker(
        store,
        SimpleNamespace(),
        SimpleNamespace(count=lambda key: counts.append(key)),
        service=service,
    )
    payload = {
        "repository": {"full_name": "example/project"},
        "workflow_run": {
            "status": "completed",
            "conclusion": "success",
            "head_sha": SHA,
            "head_branch": "not-authority",
            "pull_requests": [],
        },
    }

    # Two provider-backed exact sources remain ambiguous; no target advances.
    assert worker._ci("workflow_run", payload) is None
    assert calls == []

    service.config.goals = [scope("one")]
    wrong_repo = copy.deepcopy(payload)
    wrong_repo["repository"]["full_name"] = "other/project"
    assert worker._ci("workflow_run", wrong_repo) is None
    assert calls == []

    # A supplied PR is authority: matching SHA cannot substitute another PR.
    mismatched_pr = copy.deepcopy(payload)
    mismatched_pr["workflow_run"]["pull_requests"] = [{"number": 10}]
    assert worker._ci("workflow_run", mismatched_pr) is None
    assert calls == []

    # A malformed canonical URL from a unique hub row cannot unlock the broad
    # configured-source search after the local CI rollup is retained.
    store.find_github_item = lambda **_kwargs: {
        "id": "hub-1",
        "repo": "example/project",
        "pr": "https://github.com/example/project/pull/9?forged",
        "head_sha": SHA,
        "branch": "not-authority",
    }
    assert worker._ci("workflow_run", payload) is False
    assert calls == []

    unsupported = {
        "repository": payload["repository"],
        "check_suite": payload["workflow_run"],
    }
    assert worker._ci("check_suite", unsupported) is False
    assert calls == []

    # Provider reads retain the signed webhook for retry instead of becoming a
    # healthy no-op while no candidate source can be revalidated.
    store.find_github_item = lambda **_kwargs: None
    candidate.unavailable = True
    assert worker._ci("workflow_run", payload) is True
    assert counts[-1:] == ["provider_unavailable"]
    assert calls == []


def test_signed_exact_head_ci_continues_opted_github_deferred_pair(
    service, monkeypatch
):
    """A signed CI rollup advances only the installed GitHub delivery path."""
    monkeypatch.setenv("TEST_TOKEN", "synthetic")
    monkeypatch.setenv("TEST_GITHUB_WEBHOOK_SECRET", "not-a-real-secret")
    profile = independent_profile()
    config = service.config.goals[0].model_dump()
    config["github_acceptance_profiles"] = {"1": profile}
    config["github_event_delivery_profiles"] = {"1": profile_revision(profile)}
    config.update(
        execution_enabled=True,
        execution_cwds={"host": "/configured/checkout"},
        brief_ref="docs/quality-pilots/github-event.md",
        continuity_owner_id="drover:owner/goal",
        continuity_owner_harness="codex",
    )
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    scope = GoalScope.model_validate(config)
    webhook = service.config.github_webhook.model_copy(
        update={"secret_env": "TEST_GITHUB_WEBHOOK_SECRET"}
    )
    service.config = service.config.model_copy(
        update={"goals": [scope], "github_webhook": webhook}
    )
    service.github_webhooks.config = webhook
    client = GitHub()
    client.overrides["/repos/example/project/issues/1"] = {
        "number": 1,
        "state": "open",
        "body": BODY,
        "labels": [{"name": "goal:test"}, {"name": "status:queued"}],
    }
    service.providers["goal"] = GitHubProvider(
        service.config.workspace_id, scope, session=client
    )
    service.harness.github_event_delivery = lambda run_key, revision: (
        revision == profile_revision(profile)
    )
    service.harness.terminal_work_done = lambda run_key: (
        service.harness.sessions[run_key].status == "completed"
    )
    work = launch(service, "github-event-work")
    host = WorkActor("credential:host", "worker", host_id="host")
    assert service.call(
        "update",
        {
            "goal_id": "goal",
            "number": 1,
            "run_key": work["run_key"],
            "action": "complete",
        },
        host,
    ) == {"outcome": "deferred"}
    assert service._github_event_continuation_pending(scope, 1)
    client.overrides["/repos/example/project/issues/1"]["labels"][-1][
        "name"
    ] = "status:review"

    _register(service, session_id="github-event-work-item")
    item = service.store.hub_items()[0]
    service.store.patch_hub_item(
        item["id"], pr="https://github.com/example/project/pull/9"
    )
    worker = GitHubWebhookWorker(
        service.store,
        webhook,
        service.github_webhooks,
        service=service,
        retry_delay_seconds=0,
    )

    def deliver(delivery, event, payload):
        body = json.dumps(payload).encode()
        headers = {
            "X-GitHub-Delivery": delivery,
            "X-GitHub-Event": event,
            "X-Hub-Signature-256": "sha256="
            + hmac.new(b"not-a-real-secret", body, hashlib.sha256).hexdigest(),
        }
        assert service.github_webhooks.accept(headers, body)[0] == 202

    deliver(
        "github-event-sync",
        "pull_request",
        {
            "action": "synchronize",
            "number": 9,
            "repository": {"full_name": "example/project"},
            "pull_request": {"head": {"ref": "feature", "sha": SHA}},
        },
    )
    deliver(
        "github-event-stale-ci",
        "check_suite",
        {
            "repository": {"full_name": "example/project"},
            "check_suite": {
                "status": "completed",
                "conclusion": "success",
                "head_sha": "b" * 40,
                "head_branch": "feature",
                "pull_requests": [{"number": 9}],
            },
        },
    )
    assert worker.process_once() == 2
    assert [row["run_role"] for row in service.store.links()] == ["work"]

    deliver(
        "github-event-current-ci",
        "check_suite",
        {
            "repository": {"full_name": "example/project"},
            "check_suite": {
                "status": "completed",
                "conclusion": "success",
                "head_sha": SHA,
                "head_branch": "feature",
                "pull_requests": [{"number": 9}],
            },
        },
    )
    # The green CI event arrives before the work turn settles. It remains a
    # durable leased readiness record instead of being marked processed.
    assert worker.process_once() == 1
    assert [row["run_role"] for row in service.store.links()] == ["work"]
    with service.store.connection() as con:
        assert con.execute(
            "SELECT state, last_error FROM github_webhook_deliveries "
            "WHERE delivery_id = 'github-event-current-ci'"
        ).fetchone() == ("leased", "continuation_pending")

    # A fresh worker simulates restart recovery. The exact retained event now
    # sees the terminal work turn and creates only one verifier.
    service.harness.sessions[work["run_key"]].status = "completed"
    restarted = GitHubWebhookWorker(
        service.store,
        webhook,
        service.github_webhooks,
        service=service,
        retry_delay_seconds=0,
    )
    assert restarted.process_once() == 1
    links = service.store.links(goal_id="goal", number=1)
    assert [row["run_role"] for row in links] == ["work", "verify"]
    verify = links[-1]
    client.evidence = {
        "id": 7,
        "head_sha": SHA,
        "name": "owner-journey",
        "app": {"id": 42},
        "external_id": profile_revision(profile),
        "status": "completed",
        "conclusion": "success",
        "output": {"summary": "journey passed", "text": "negative control failed"},
    }
    assert service.call(
        "update",
        {
            "goal_id": "goal",
            "number": 1,
            "run_key": verify["run_key"],
            "action": "verified",
            "evidence_key": "check-run:7",
        },
        host,
    ) == {"outcome": "deferred"}
    service.harness.sessions[verify["run_key"]].status = "completed"
    # A verifier cannot accept after its parent resumes, even though its own
    # turn, source, checks, and evidence are still current.
    service.harness.sessions[work["run_key"]].status = "running"
    final_payload = {
        "repository": {"full_name": "example/project"},
        "workflow_run": {
            "status": "completed",
            "conclusion": "success",
            "head_sha": SHA,
            "head_branch": "feature",
            "pull_requests": [{"number": 9}],
        },
    }
    deliver("github-event-verify-ci", "workflow_run", final_payload)
    # The retained old CI delivery and this terminal-before-CI delivery may
    # arrive together. Neither may close while the parent has resumed.
    assert worker.process_once() == 2
    assert client.closed == 0

    service.harness.sessions[work["run_key"]].status = "completed"
    # The same two retained deliveries now observe a terminal pair and close
    # once. Their duplicate/out-of-order replay cannot add an effect.
    assert worker.process_once() == 2
    assert client.closed == 1
    # The coordinator close creates a distinct, durable owner wake from the
    # exact provider facts; it is not itself an owner acknowledgement.
    assert len(service.harness.github_native_owner_wakes) == 1
    parent, fact_digest, subject, summary = service.harness.github_native_owner_wakes[0]
    assert parent == work["run_key"]
    assert len(fact_digest) == 64
    assert subject == "https://github.com/example/project/issues/1"
    assert fact_digest in summary
    client.overrides["/repos/example/project/issues/1"]["state"] = "closed"
    effect = service.github_native_owner_effect(
        "goal",
        "work-" + work["run_key"],
        wake_id="native-wake",
        action_fingerprint="native-action",
        owner_id="drover:owner/goal",
        owner_epoch=1,
    )
    assert effect and effect.startswith("github-native-owner:")
    # A native receipt re-reads the exact source at its own boundary; the
    # retained coordinator outcome alone cannot certify a moved head/check.
    client.head = "b" * 40
    assert (
        service.github_native_owner_effect(
            "goal",
            "work-" + work["run_key"],
            wake_id="native-wake",
            action_fingerprint="native-action",
            owner_id="drover:owner/goal",
            owner_epoch=1,
        )
        is None
    )
    client.head = SHA
    client.overrides[f"/repos/example/project/commits/{SHA}/check-runs"] = {
        "check_runs": []
    }
    assert (
        service.github_native_owner_effect(
            "goal",
            "work-" + work["run_key"],
            wake_id="native-wake",
            action_fingerprint="native-action",
            owner_id="drover:owner/goal",
            owner_epoch=1,
        )
        is None
    )
    client.overrides.pop(f"/repos/example/project/commits/{SHA}/check-runs")
    service.harness.sessions[work["run_key"]].status = "running"
    assert (
        service.github_native_owner_effect(
            "goal",
            "work-" + work["run_key"],
            wake_id="native-wake",
            action_fingerprint="native-action",
            owner_id="drover:owner/goal",
            owner_epoch=1,
        )
        is None
    )
    service.harness.sessions[work["run_key"]].status = "completed"
    revoked = scope.model_copy(update={"github_event_delivery_profiles": {}})
    service.config = service.config.model_copy(update={"goals": [revoked]})
    assert (
        service.github_native_owner_effect(
            "goal",
            "work-" + work["run_key"],
            wake_id="native-wake",
            action_fingerprint="native-action",
            owner_id="drover:owner/goal",
            owner_epoch=1,
        )
        is None
    )
    service.config = service.config.model_copy(update={"goals": [scope]})
    assert service.call(
        "update",
        {
            "goal_id": "goal",
            "number": 1,
            "run_key": verify["run_key"],
            "action": "verified",
            "evidence_key": "check-run:7",
        },
        ACTOR,
    ) == {"outcome": "verified"}
    assert client.closed == 1
    assert len(service.harness.github_native_owner_wakes) == 1


def existing_binding(profile, **changes):
    binding = {
        "profile_revision": GitHubAcceptanceProfile.model_validate(profile).revision,
        "source_head": SHA,
        "work_session_id": "existing-work-session",
        "work_turn_id": "existing-work-turn",
        "verifier_session_id": "existing-verify-session",
        "verifier_turn_id": "existing-verify-turn",
    }
    binding.update(changes)
    return binding


def existing_pilot(service, monkeypatch, binding):
    monkeypatch.setenv("TEST_TOKEN", "synthetic")
    profile = independent_profile()
    config = service.config.goals[0].model_dump()
    config["github_acceptance_profiles"] = {"1": profile}
    config["github_existing_session_bindings"] = {"1": binding}
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    scope = GoalScope.model_validate(config)
    service.config = service.config.model_copy(update={"goals": [scope]})
    client = GitHub()
    service.providers["goal"] = GitHubProvider(
        service.config.workspace_id, scope, session=client
    )
    for session_id, turn_id in (
        (binding["work_session_id"], binding["work_turn_id"]),
        (binding["verifier_session_id"], binding["verifier_turn_id"]),
    ):
        service.harness.existing_sessions[(session_id, turn_id)] = SimpleNamespace(
            session_id=session_id,
            parent_session_id=None,
            status="completed",
            repo="example/project",
            turn_completed=True,
            host_id="host",
        )
    return client


def resumable_existing_pilot(service, monkeypatch, pg_control_path):
    """Install real retained-turn reads below the WorkService boundary."""
    profile = independent_profile()
    binding = existing_binding(
        profile,
        work_session_id="resumable-work",
        work_turn_id="retained-work-turn",
        verifier_session_id="resumable-verify",
        verifier_turn_id="retained-verify-turn",
    )
    client = existing_pilot(service, monkeypatch, binding)
    registry = HarnessRegistry(pg_control_path)
    registry.register_host(host_id="fixture", display_name="Fixture", kind="macos")
    live = {}

    def recorded_turn(session_id, harness, turn_id, seq):
        registry.append_event(
            session_id=session_id,
            event_type="user_input",
            seq=seq,
            payload={"turn_id": turn_id},
        )
        if harness == "codex":
            terminal = {
                "turn_id": turn_id,
                "payload": {"exited": 0},
            }
        else:
            terminal = {
                "type": "status",
                "role": "system",
                "turn_id": None,
                "payload": {
                    "turn_complete": True,
                    "awaiting": "input",
                    "result": {
                        "type": "result",
                        "is_error": False,
                        "subtype": "success",
                        "terminal_reason": "completed",
                        "queued_turn_count": 0,
                    },
                },
            }
        registry.append_event(
            session_id=session_id, event_type="status", seq=seq + 1, payload=terminal
        )
        registry.update_session_activity(session_id, awaiting="input")

    def settled(session_id, harness, turn_id):
        registry.create_session(
            session_id=session_id,
            host_id="fixture",
            harness=harness,
            command=harness,
            status="running",
            mode="structured",
            repo_owner="example",
            repo_name="project",
        )
        recorded_turn(session_id, harness, turn_id, 10)
        live[session_id] = {
            "session_id": session_id,
            "harness": harness,
            "status": "running",
            "mode": "structured",
            "awaiting": "input",
            "turn_active": False,
        }

    settled("resumable-work", "codex", "retained-work-turn")
    settled("resumable-verify", "claude-code", "retained-verify-turn")
    bridge = object.__new__(HarnessBridge)
    bridge.registry = registry
    bridge.collector = SimpleNamespace(
        _harness_request=lambda host, path, **kwargs: (
            200,
            json.dumps(live[path.rsplit("/", 1)[-1]]),
        )
    )
    service.harness = bridge
    return client, binding, registry, live, settled, recorded_turn


def pilot_evidence(client, profile):
    client.evidence = dict(
        id=7,
        head_sha=SHA,
        name="owner-journey",
        app={"id": 42},
        external_id=profile_revision(profile),
        status="completed",
        conclusion="success",
        output={"summary": "journey passed", "text": "negative control failed"},
    )


def install_existing_binding(service, binding):
    config = service.config.goals[0].model_dump()
    config["github_existing_session_bindings"] = {"1": binding}
    scope = GoalScope.model_validate(config)
    service.config = service.config.model_copy(update={"goals": [scope]})


def test_provider_evidence_and_owner_review_close_once_despite_routine_notes(
    service, monkeypatch
):
    client, verify = ready(service, monkeypatch)
    client.body += "\nRoutine progress note and status marker."
    assert verdict(service, verify) == {"outcome": "verified"}
    assert verdict(service, verify) == {"outcome": "verified"}
    assert client.closed == 1
    assert sum(path.endswith("/check-runs/7") for _, path in client.reads) == 2
    event = service.store.events(identity(verify["run_key"], "verified", None))[-1]
    proof = json.loads(event["provider_operation_id"])
    assert proof["head"] == SHA
    assert proof["required_checks"] == [["required", 3, "success", 42]]
    assert proof["evidence"] == "check-run:7:review:8"
    assert proof["behavioral_result"]["bytes"] > 0
    assert len(proof["behavioral_result"]["sha256"]) == 64


def test_explicit_independent_check_profile_does_not_require_human_review(
    service, monkeypatch
):
    client, verify = ready(service, monkeypatch, independent_profile())
    assert independent_verdict(service, verify) == {"outcome": "verified"}
    assert client.closed == 1
    assert not any("/reviews/" in path for _, path in client.reads)


def test_existing_completed_sessions_bind_once_without_relaunch(service, monkeypatch):
    profile = independent_profile()
    client = existing_pilot(service, monkeypatch, existing_binding(profile))

    bound = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)

    assert [row["run_role"] for row in bound["links"]] == ["work", "verify"]
    assert [row["session_id"] for row in bound["links"]] == [
        "existing-work-session",
        "existing-verify-session",
    ]
    assert service.harness.calls == []
    repeated = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    assert [(row["id"], row["run_key"]) for row in repeated["links"]] == [
        (row["id"], row["run_key"]) for row in bound["links"]
    ]
    binding_events = [
        event
        for link in bound["links"]
        for event in service.store.events(
            identity(link["run_key"], "bind-existing-session")
        )
    ]
    assert [
        (event["event_kind"], event["action_category"], event["outcome"])
        for event in binding_events
    ] == [
        ("policy", "bind_existing_session", "bound"),
        ("policy", "bind_existing_session", "bound"),
    ]
    assert {event["execution_link_id"] for event in binding_events} == {
        link["id"] for link in bound["links"]
    }

    client.evidence = dict(
        id=7,
        head_sha=SHA,
        name="owner-journey",
        app={"id": 42},
        external_id=profile_revision(profile),
        status="completed",
        conclusion="success",
        output={"summary": "journey passed", "text": "negative control failed"},
    )
    verify = bound["links"][1]
    assert independent_verdict(service, verify) == {"outcome": "verified"}
    assert independent_verdict(service, verify) == {"outcome": "verified"}
    assert client.closed == 1


def test_verified_accepts_current_strict_resumable_existing_pair(
    service, monkeypatch, pg_control_path
):
    """A proven parked turn is distinct from a completed session lifetime."""
    client, binding, _, _, _, _ = resumable_existing_pilot(
        service, monkeypatch, pg_control_path
    )
    bound = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    pilot_evidence(client, independent_profile())

    verify = bound["links"][1]
    assert independent_verdict(service, verify) == {"outcome": "verified"}
    assert independent_verdict(service, verify) == {"outcome": "verified"}
    assert client.closed == 1
    assert binding["verifier_session_id"] == verify["session_id"]


@pytest.mark.parametrize("change", ["busy", "unavailable", "failed", "newer_input"])
def test_verified_rejects_unsafe_resumable_verifier_at_service_boundary(
    service, monkeypatch, pg_control_path, change
):
    client, _, registry, live, _, _ = resumable_existing_pilot(
        service, monkeypatch, pg_control_path
    )
    verify = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)[
        "links"
    ][1]
    pilot_evidence(client, independent_profile())
    if change == "busy":
        live["resumable-verify"]["turn_active"] = True
    elif change == "unavailable":
        service.harness.collector = SimpleNamespace(
            _harness_request=lambda host, path, **kwargs: (503, "{}")
        )
    elif change == "failed":
        registry.append_event(
            session_id="resumable-verify",
            event_type="error",
            seq=12,
            payload={"returncode": 1},
        )
    else:
        registry.append_event(
            session_id="resumable-verify",
            event_type="user_input",
            seq=12,
            payload={"turn_id": "newer-turn"},
        )

    with pytest.raises(ValueError, match="existing verification session"):
        independent_verdict(service, verify)

    assert client.closed == 0


def test_running_unbound_verifier_cannot_use_existing_session_exception(
    service, monkeypatch
):
    client, verify = ready(service, monkeypatch, independent_profile())
    service.harness.sessions[verify["run_key"]].status = "running"

    with pytest.raises(ValueError, match="verification session must complete"):
        independent_verdict(service, verify)

    assert client.closed == 0


def test_existing_pair_replacement_keeps_old_links_and_rejects_them_at_verdict(
    service, monkeypatch, pg_control_path
):
    client, old_binding, _, _, settled, _ = resumable_existing_pilot(
        service, monkeypatch, pg_control_path
    )
    old = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    profile = independent_profile()
    replacement = existing_binding(
        profile,
        work_session_id="replacement-work",
        work_turn_id="replacement-work-turn",
        verifier_session_id="replacement-verify",
        verifier_turn_id="replacement-verify-turn",
    )
    settled("replacement-work", "codex", "replacement-work-turn")
    settled("replacement-verify", "claude-code", "replacement-verify-turn")
    install_existing_binding(service, replacement)

    current = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    assert {row["id"] for row in old["links"]}.isdisjoint(
        {row["id"] for row in current["links"]}
    )
    assert all(len(service.store.link_events(row["id"])) == 1 for row in old["links"])
    pilot_evidence(client, profile)

    with pytest.raises(ValueError, match="binding superseded"):
        independent_verdict(service, old["links"][1])
    assert independent_verdict(service, current["links"][1]) == {"outcome": "verified"}
    assert client.closed == 1
    assert old_binding["source_head"] == replacement["source_head"] == SHA


def test_existing_pair_with_uncertain_close_cannot_be_replaced(
    service, monkeypatch, pg_control_path
):
    client, _, _, _, settled, _ = resumable_existing_pilot(
        service, monkeypatch, pg_control_path
    )
    old = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    pilot_evidence(client, independent_profile())
    client.close_timeout = True
    with pytest.raises(TimeoutError):
        independent_verdict(service, old["links"][1])

    profile = independent_profile()
    replacement = existing_binding(
        profile,
        work_session_id="replacement-work",
        work_turn_id="replacement-work-turn",
        verifier_session_id="replacement-verify",
        verifier_turn_id="replacement-verify-turn",
    )
    settled("replacement-work", "codex", "replacement-work-turn")
    settled("replacement-verify", "claude-code", "replacement-verify-turn")
    install_existing_binding(service, replacement)

    with pytest.raises(RuntimeError, match="existing execution requires inspection"):
        service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    assert client.closed == 1


def test_existing_turn_rebind_reuses_session_without_unique_association_conflict(
    service, monkeypatch, pg_control_path
):
    """Later successful turns share the retained session without rewriting history."""
    client, old_binding, _, _, _, recorded_turn = resumable_existing_pilot(
        service, monkeypatch, pg_control_path
    )
    old = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    recorded_turn("resumable-work", "codex", "later-work-turn", 12)
    recorded_turn("resumable-verify", "claude-code", "later-verify-turn", 12)
    profile = independent_profile()
    replacement = existing_binding(
        profile,
        work_session_id=old_binding["work_session_id"],
        work_turn_id="later-work-turn",
        verifier_session_id=old_binding["verifier_session_id"],
        verifier_turn_id="later-verify-turn",
    )
    install_existing_binding(service, replacement)

    current = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    repeated = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    assert [(row["id"], row["run_key"]) for row in repeated["links"]] == [
        (row["id"], row["run_key"]) for row in current["links"]
    ]
    assert [row["session_id"] for row in current["links"]] == [None, None]
    assert {row["id"] for row in old["links"]}.isdisjoint(
        {row["id"] for row in current["links"]}
    )
    assert all(len(service.store.link_events(row["id"])) == 1 for row in old["links"])
    pilot_evidence(client, profile)

    with pytest.raises(ValueError, match="binding superseded"):
        independent_verdict(service, old["links"][1])
    assert independent_verdict(service, current["links"][1]) == {"outcome": "verified"}
    assert independent_verdict(service, current["links"][1]) == {"outcome": "verified"}
    assert client.closed == 1


def test_existing_turn_rebind_recovers_bind_only_partial_work_link(
    service, monkeypatch, pg_control_path
):
    """Retry the exact persisted state left before a former association collision."""
    _, old_binding, _, _, _, recorded_turn = resumable_existing_pilot(
        service, monkeypatch, pg_control_path
    )
    old = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    recorded_turn("resumable-work", "codex", "later-work-turn", 12)
    recorded_turn("resumable-verify", "claude-code", "later-verify-turn", 12)
    replacement = existing_binding(
        independent_profile(),
        work_session_id=old_binding["work_session_id"],
        work_turn_id="later-work-turn",
        verifier_session_id=old_binding["verifier_session_id"],
        verifier_turn_id="later-verify-turn",
    )
    install_existing_binding(service, replacement)
    _, _, ref, _ = service.item("goal", 1)
    scope = service.config.goals[0]
    request = identity(
        "existing-session",
        replacement["profile_revision"],
        replacement["source_head"],
        replacement["work_session_id"],
        replacement["work_turn_id"],
    )
    work_key = identity(service.config.workspace_id, "goal", 1, request, "work")
    partial = service.store.intent(
        ACTOR.principal,
        ref,
        "goal",
        work_key,
        "work",
        0,
        scope.goal_label,
    )
    service.store.bind_existing_session(
        ACTOR.principal,
        ref,
        identity(work_key, "bind-existing-session"),
        partial["id"],
        service._existing_binding_payload(
            GitHubExistingSessionBinding.model_validate(replacement), role="work"
        ),
    )
    assert partial["session_id"] is None
    assert len(service.store.link_events(partial["id"])) == 1

    recovered = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    repeated = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)
    assert recovered["links"][0]["id"] == partial["id"]
    assert recovered["links"][0]["session_id"] is None
    assert recovered["links"][1]["session_id"] is None
    assert [(row["id"], row["run_key"]) for row in repeated["links"]] == [
        (row["id"], row["run_key"]) for row in recovered["links"]
    ]
    assert all(len(service.store.link_events(row["id"])) == 1 for row in old["links"])


def profile_revision(profile):
    return GitHubAcceptanceProfile.model_validate(profile).revision


@pytest.mark.parametrize(
    "change,error",
    [
        ({"source_head": "b" * 40}, "source changed"),
    ],
)
def test_existing_session_binding_rejects_wrong_reviewed_contract(
    service, monkeypatch, change, error
):
    profile = independent_profile()
    client = existing_pilot(service, monkeypatch, existing_binding(profile, **change))

    with pytest.raises((ValueError, RuntimeError), match=error):
        service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)

    assert service.store.links() == []
    assert client.closed == 0


@pytest.mark.parametrize(
    "change,error",
    [
        ({"profile_revision": "0" * 64}, "profile revision"),
        ({"verifier_session_id": "existing-work-session"}, "separate"),
    ],
)
def test_existing_session_binding_rejects_invalid_installed_contract(
    service, monkeypatch, change, error
):
    from pydantic import ValidationError

    profile = independent_profile()
    with pytest.raises(ValidationError, match=error):
        existing_pilot(service, monkeypatch, existing_binding(profile, **change))


@pytest.mark.parametrize("change", ["wrong_repo", "active", "queued", "missing_turn"])
def test_existing_session_binding_requires_terminal_persisted_sessions(
    service, monkeypatch, change
):
    profile = independent_profile()
    binding = existing_binding(profile)
    client = existing_pilot(service, monkeypatch, binding)
    session = service.harness.existing_sessions[
        (binding["work_session_id"], binding["work_turn_id"])
    ]
    if change == "wrong_repo":
        session.repo = "other/project"
    elif change == "active":
        session.status = "running"
    elif change == "queued":
        session.status = "created"
    else:
        session.turn_completed = False

    with pytest.raises(ValueError, match="existing work session"):
        service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)

    assert service.store.links() == []
    assert client.closed == 0


def test_existing_session_binding_rechecks_terminal_provenance_at_verdict(
    service, monkeypatch
):
    profile = independent_profile()
    binding = existing_binding(profile)
    client = existing_pilot(service, monkeypatch, binding)
    verify = service.call("bind_existing", {"goal_id": "goal", "number": 1}, ACTOR)[
        "links"
    ][1]
    client.evidence = dict(
        id=7,
        head_sha=SHA,
        name="owner-journey",
        app={"id": 42},
        external_id=profile_revision(profile),
        status="completed",
        conclusion="success",
        output={"summary": "journey passed", "text": "negative control failed"},
    )
    service.harness.existing_sessions[
        (binding["verifier_session_id"], binding["verifier_turn_id"])
    ].turn_completed = False

    with pytest.raises(ValueError, match="existing verification session"):
        independent_verdict(service, verify)

    assert client.closed == 0


def test_existing_session_reader_requires_exact_persisted_terminal_turn(
    pg_control_path,
):
    registry = HarnessRegistry(pg_control_path)
    registry.register_host(host_id="fixture", display_name="Fixture", kind="macos")
    bridge = object.__new__(HarnessBridge)
    bridge.registry = registry

    def session(name):
        registry.create_session(
            session_id=name,
            host_id="fixture",
            harness="codex",
            command="codex",
            status="completed",
            repo_owner="example",
            repo_name="project",
        )

    def input_turn(name, turn):
        registry.append_event(
            session_id=name, event_type="user_input", payload={"turn_id": turn}
        )

    def terminal_turn(name, turn, exited):
        registry.append_event(
            session_id=name,
            event_type="status",
            payload={"turn_id": turn, "payload": {"exited": exited}},
        )

    session("existing-registry-session")
    input_turn("existing-registry-session", "retained-turn")
    terminal_turn("existing-registry-session", "retained-turn", 0)
    assert (
        bridge.existing_session(
            "existing-registry-session", "retained-turn", "example/project"
        ).session_id
        == "existing-registry-session"
    )
    assert (
        bridge.existing_session(
            "existing-registry-session", "wrong-turn", "example/project"
        )
        is None
    )

    # A newer queued or active input invalidates the older terminal result,
    # even while a stale session row still says completed.
    input_turn("existing-registry-session", "newer-queued-or-active-turn")
    assert (
        bridge.existing_session(
            "existing-registry-session", "retained-turn", "example/project"
        )
        is None
    )

    session("existing-failed-session")
    input_turn("existing-failed-session", "retained-turn")
    terminal_turn("existing-failed-session", "retained-turn", 1)
    assert (
        bridge.existing_session(
            "existing-failed-session", "retained-turn", "example/project"
        )
        is None
    )

    session("existing-missing-status-session")
    input_turn("existing-missing-status-session", "retained-turn")
    assert (
        bridge.existing_session(
            "existing-missing-status-session", "retained-turn", "example/project"
        )
        is None
    )

    session("existing-missing-input-session")
    terminal_turn("existing-missing-input-session", "retained-turn", 0)
    assert (
        bridge.existing_session(
            "existing-missing-input-session", "retained-turn", "example/project"
        )
        is None
    )

    session("existing-completed-only-session")
    assert (
        bridge.existing_session(
            "existing-completed-only-session", "retained-turn", "example/project"
        )
        is None
    )
    assert (
        bridge.existing_session(
            "existing-registry-session", "retained-turn", "other/project"
        )
        is None
    )


def test_existing_session_reader_accepts_only_an_idle_structured_turn(
    pg_control_path,
):
    """A resumable Claude session is not a completed lifetime session.

    Claude's structured result has no outer turn id.  The exact preceding
    durable input and the host's ``turn_active: false`` reading are therefore
    both required before this narrow existing-session reader can reuse it.
    """
    registry = HarnessRegistry(pg_control_path)
    registry.register_host(host_id="fixture", display_name="Fixture", kind="macos")
    registry.create_session(
        session_id="resumable-claude",
        host_id="fixture",
        harness="claude-code",
        command="claude",
        status="running",
        mode="structured",
        repo_owner="example",
        repo_name="project",
    )
    registry.append_event(
        session_id="resumable-claude",
        event_type="user_input",
        seq=2619,
        payload={"turn_id": "retained-turn"},
    )
    registry.append_event(
        session_id="resumable-claude",
        event_type="status",
        seq=2754,
        payload={
            "type": "status",
            "role": "system",
            "turn_id": None,
            "payload": {
                "turn_complete": True,
                "awaiting": "input",
                "result": {
                    "type": "result",
                    "is_error": False,
                    "subtype": "success",
                    "terminal_reason": "completed",
                    "queued_turn_count": 0,
                },
            },
        },
    )
    registry.update_session_activity("resumable-claude", awaiting="input")

    bridge = object.__new__(HarnessBridge)
    bridge.registry = registry
    bridge.collector = SimpleNamespace(
        _harness_request=lambda host, path, **kwargs: (
            200,
            json.dumps(
                {
                    "session_id": "resumable-claude",
                    "harness": "claude-code",
                    "status": "running",
                    "mode": "structured",
                    "awaiting": "input",
                    "turn_active": False,
                }
            ),
        )
    )

    accepted = bridge.existing_session(
        "resumable-claude", "retained-turn", "example/project"
    )
    assert accepted is not None
    assert accepted.status == "running"


def test_existing_session_reader_accepts_idle_resumable_codex_exit(pg_control_path):
    registry = HarnessRegistry(pg_control_path)
    registry.register_host(host_id="fixture", display_name="Fixture", kind="macos")
    registry.create_session(
        session_id="resumable-codex",
        host_id="fixture",
        harness="codex",
        command="codex",
        status="running",
        mode="structured",
        repo_owner="example",
        repo_name="project",
    )
    registry.append_event(
        session_id="resumable-codex",
        event_type="user_input",
        seq=797,
        payload={"turn_id": "correlated-turn"},
    )
    registry.append_event(
        session_id="resumable-codex",
        event_type="status",
        seq=798,
        payload={
            "type": "status",
            "role": "system",
            "turn_id": "correlated-turn",
            "payload": {"exited": 0},
        },
    )
    registry.update_session_activity("resumable-codex", awaiting="input")
    bridge = object.__new__(HarnessBridge)
    bridge.registry = registry
    bridge.collector = SimpleNamespace(
        _harness_request=lambda host, path, **kwargs: (
            200,
            json.dumps(
                {
                    "session_id": "resumable-codex",
                    "harness": "codex",
                    "status": "running",
                    "mode": "structured",
                    "awaiting": "input",
                    "turn_active": False,
                }
            ),
        )
    )

    assert (
        bridge.existing_session("resumable-codex", "correlated-turn", "example/project")
        is not None
    )


@pytest.mark.parametrize(
    "change",
    [
        "busy",
        "unknown_live_state",
        "error_result",
        "wrong_terminal_reason",
        "queued_turn",
        "missing_result",
        "newer_input",
        "post_turn_error",
    ],
)
def test_existing_session_reader_rejects_unsafe_resumable_turns(
    pg_control_path, change
):
    registry = HarnessRegistry(pg_control_path)
    registry.register_host(host_id="fixture", display_name="Fixture", kind="macos")
    registry.create_session(
        session_id="resumable-unsafe",
        host_id="fixture",
        harness="claude-code",
        command="claude",
        status="running",
        mode="structured",
        repo_owner="example",
        repo_name="project",
    )
    registry.append_event(
        session_id="resumable-unsafe",
        event_type="user_input",
        seq=10,
        payload={"turn_id": "retained-turn"},
    )
    result = {
        "type": "result",
        "is_error": False,
        "subtype": "success",
        "terminal_reason": "completed",
        "queued_turn_count": 0,
    }
    if change == "error_result":
        result["is_error"] = True
    elif change == "wrong_terminal_reason":
        result["terminal_reason"] = "interrupted"
    elif change == "queued_turn":
        result["queued_turn_count"] = 1
    terminal = {
        "type": "status",
        "role": "system",
        "turn_id": None,
        "payload": {"turn_complete": True, "awaiting": "input", "result": result},
    }
    if change == "missing_result":
        terminal["payload"] = {"turn_complete": True, "awaiting": "input"}
    registry.append_event(
        session_id="resumable-unsafe", event_type="status", seq=11, payload=terminal
    )
    if change == "newer_input":
        registry.append_event(
            session_id="resumable-unsafe",
            event_type="user_input",
            seq=12,
            payload={"turn_id": "newer-turn"},
        )
    elif change == "post_turn_error":
        registry.append_event(
            session_id="resumable-unsafe",
            event_type="error",
            seq=12,
            payload={"returncode": 1},
        )
    registry.update_session_activity("resumable-unsafe", awaiting="input")
    live_turn = None if change == "unknown_live_state" else change == "busy"
    bridge = object.__new__(HarnessBridge)
    bridge.registry = registry
    bridge.collector = SimpleNamespace(
        _harness_request=lambda host, path, **kwargs: (
            200,
            json.dumps(
                {
                    "session_id": "resumable-unsafe",
                    "harness": "claude-code",
                    "status": "running",
                    "mode": "structured",
                    "awaiting": "input",
                    "turn_active": live_turn,
                }
            ),
        )
    )

    assert (
        bridge.existing_session("resumable-unsafe", "retained-turn", "example/project")
        is None
    )


def test_independent_check_mode_still_requires_configured_producer(
    service, monkeypatch
):
    client, verify = ready(service, monkeypatch, independent_profile())
    client.evidence["app"] = {"id": 99}
    with pytest.raises(ValueError, match="behavioral evidence"):
        independent_verdict(service, verify)
    assert client.closed == 0


def test_human_review_mode_rejects_check_only_evidence(service, monkeypatch):
    client, verify = ready(service, monkeypatch)
    with pytest.raises(ValueError, match="resolvable provider evidence"):
        independent_verdict(service, verify)
    assert client.closed == 0


def test_unsupported_review_mode_cannot_be_installed(service):
    from pydantic import ValidationError

    config = service.config.goals[0].model_dump()
    profile = dict(PROFILE, review_mode="automatic")
    config["github_acceptance_profiles"] = {"1": profile}
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    with pytest.raises(ValidationError):
        GoalScope.model_validate(config)


def test_human_review_mode_requires_a_configured_human(service):
    from pydantic import ValidationError

    config = service.config.goals[0].model_dump()
    profile = dict(PROFILE)
    profile.pop("owner_id")
    config["github_acceptance_profiles"] = {"1": profile}
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    with pytest.raises(ValidationError, match="requires an owner"):
        GoalScope.model_validate(config)


def test_independent_mode_cannot_select_a_human_reviewer(service):
    from pydantic import ValidationError

    config = service.config.goals[0].model_dump()
    config["github_acceptance_profiles"] = {
        "1": dict(PROFILE, review_mode="independent_check")
    }
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    with pytest.raises(ValidationError, match="cannot select a human"):
        GoalScope.model_validate(config)


def test_p1_profile_uses_the_independent_check_revision_contract():
    profile_path = (
        Path(__file__).parents[1]
        / "docs/quality-pilots/p1-runner/profile-candidate.json"
    )
    raw = json.loads(profile_path.read_text())
    profile = GitHubAcceptanceProfile.model_validate(raw)
    assert profile.review_mode == "independent_check"
    assert profile.owner_id is None
    assert (
        profile.revision
        == hashlib.sha256(
            json.dumps(dict(raw, owner_id=None), sort_keys=True).encode()
        ).hexdigest()
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", "b" * 40),
        ("id", 99),
        ("app", {"id": 99}),
        ("name", "different-journey"),
        ("external_id", "old-profile"),
        ("status", "in_progress"),
        ("conclusion", "skipped"),
        ("conclusion", "failure"),
    ],
)
def test_mismatched_behavioral_evidence_cannot_close(
    service, monkeypatch, field, value
):
    client, verify = ready(service, monkeypatch)
    client.evidence[field] = value
    with pytest.raises(ValueError, match="behavioral evidence"):
        verdict(service, verify)
    assert client.closed == 0


def test_nonexistent_evidence_cannot_close(service, monkeypatch):
    client, verify = ready(service, monkeypatch)
    client.evidence = None
    with pytest.raises(RuntimeError, match="github_http_404"):
        verdict(service, verify)
    assert client.closed == 0


@pytest.mark.parametrize(
    "output",
    [None, {}, {"summary": ""}, {"summary": "recorded", "text": "x" * 65537}],
)
def test_missing_or_unbounded_behavioral_result_cannot_close(
    service, monkeypatch, output
):
    client, verify = ready(service, monkeypatch)
    if output is None:
        client.evidence.pop("output")
    else:
        client.evidence["output"] = output
    with pytest.raises(ValueError, match="behavioral result"):
        verdict(service, verify)
    assert client.closed == 0


@pytest.mark.parametrize(
    "change", ["missing", "skipped", "pending", "failed", "wrong_app", "wrong_head"]
)
def test_required_ci_negative_controls(service, monkeypatch, change):
    client, verify = ready(service, monkeypatch)
    run = dict(
        id=3,
        name="required",
        head_sha=SHA,
        app={"id": 42},
        status="completed",
        conclusion="success",
    )
    if change == "skipped":
        run["conclusion"] = "skipped"
    elif change == "pending":
        run["status"] = "in_progress"
    elif change == "failed":
        run["conclusion"] = "failure"
    elif change == "wrong_app":
        run["app"] = {"id": 99}
    elif change == "wrong_head":
        run["head_sha"] = "b" * 40
    client.overrides[f"/repos/example/project/commits/{SHA}/check-runs"] = {
        "check_runs": [] if change == "missing" else [run]
    }
    with pytest.raises(ValueError, match="required checks"):
        verdict(service, verify)
    assert client.closed == 0


@pytest.mark.parametrize(
    "change", ["head", "criteria", "profile", "unfinished", "work_resumed"]
)
def test_stale_verdict_and_unfinished_verifier(service, monkeypatch, change):
    client, verify = ready(service, monkeypatch)
    if change == "head":
        client.head = "b" * 40
    elif change == "criteria":
        client.body = client.body.replace(CRITERIA, "Only print success.")
    elif change == "profile":
        scope = service.config.goals[0]
        config = scope.model_dump()
        config["github_acceptance_profiles"]["1"][
            "instructions"
        ] = "Weakened instructions"
        updated = GoalScope.model_validate(config)
        service.config = service.config.model_copy(update={"goals": [updated]})
        service.providers["goal"].scope = updated
    elif change == "work_resumed":
        work = service.store.links(goal_id="goal", number=1)[0]
        service.harness.sessions[work["run_key"]].status = "running"
    else:
        service.harness.sessions[verify["run_key"]].status = "running"
    with pytest.raises(ValueError, match="criteria|session must complete"):
        verdict(service, verify)
    assert client.closed == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("state", "DISMISSED"),
        ("commit_id", "b" * 40),
        ("user", {"id": 99, "type": "User"}),
        ("body", "approved"),
    ],
)
def test_owner_review_is_independent_and_revision_bound(
    service, monkeypatch, field, value
):
    client, verify = ready(service, monkeypatch)
    review = dict(
        id=8,
        state="APPROVED",
        commit_id=SHA,
        user={"id": 81, "type": "User"},
        body="drover-acceptance:" + client.evidence["external_id"],
    )
    review[field] = value
    client.overrides["/repos/example/project/pulls/9/reviews/8"] = review
    with pytest.raises(ValueError, match="independent owner"):
        verdict(service, verify)
    assert client.closed == 0


def test_final_boundary_rechecks_head_movement(service, monkeypatch):
    client, verify = ready(service, monkeypatch)
    original = client.request

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if url.endswith("/check-runs"):
            client.head = "b" * 40
        return response

    client.request = request
    with pytest.raises(ValueError, match="source changed"):
        verdict(service, verify)
    assert client.closed == 0


def test_uncertain_close_never_causes_second_effect(service, monkeypatch):
    client, verify = ready(service, monkeypatch)
    client.close_timeout = True
    with pytest.raises(TimeoutError):
        verdict(service, verify)
    assert verdict(service, verify) == {"outcome": "deferred"}
    assert client.closed == 1


def test_observed_close_recovery_requires_current_facts_and_terminal_pair(
    service, monkeypatch
):
    """Post-effect recovery rereads current provider facts before its ACK."""
    client, verify = ready(service, monkeypatch)
    profile = service.config.goals[0].github_acceptance_profiles["1"]
    config = service.config.goals[0].model_dump()
    config.update(
        github_event_delivery_profiles={"1": profile.revision},
        continuity_owner_id="drover:owner/goal",
        continuity_owner_harness="codex",
        execution_enabled=True,
        execution_cwds={"host": "/configured/checkout"},
        brief_ref="docs/quality-pilots/github-event.md",
    )
    scope = GoalScope.model_validate(config)
    service.config = service.config.model_copy(update={"goals": [scope]})
    service.harness.github_event_delivery = lambda run_key, revision: (
        revision == profile.revision
    )
    service.harness.terminal_work_done = lambda run_key: (
        service.harness.sessions[run_key].status == "completed"
    )
    original_event = service.store.event

    def fail_outcome(*args, **kwargs):
        if len(args) >= 5 and args[3:5] == ("outcome", "verified"):
            raise RuntimeError("simulated post-close outcome write failure")
        return original_event(*args, **kwargs)

    service.store.event = fail_outcome
    with pytest.raises(RuntimeError, match="post-close"):
        verdict(service, verify)
    service.store.event = original_event
    assert client.closed == 1
    key = identity(verify["run_key"], "verified", None)
    assert [event["event_kind"] for event in service.store.events(key)] == ["intent"]

    # Recreate the coordinator over the durable store. Head movement, a failed
    # required check, a resumed parent, and a revoked installed profile each
    # leave the intent inspection-required and never PATCH a second time.
    from drover.server.work_queue.service import WorkService

    recovered = WorkService(
        service.config, service.store, service.providers, service.harness
    )
    client.head = "b" * 40
    assert verdict(recovered, verify) == {"outcome": "deferred"}
    client.head = SHA
    client.overrides[f"/repos/example/project/commits/{SHA}/check-runs"] = {
        "check_runs": [
            {
                "id": 3,
                "name": "required",
                "head_sha": SHA,
                "app": {"id": 42},
                "status": "completed",
                "conclusion": "failure",
            }
        ]
    }
    assert verdict(recovered, verify) == {"outcome": "deferred"}
    client.overrides.pop(f"/repos/example/project/commits/{SHA}/check-runs")
    parent = next(
        row
        for row in service.store.links(goal_id="goal", number=1)
        if row["run_role"] == "work"
    )
    service.harness.sessions[parent["run_key"]].status = "running"
    assert verdict(recovered, verify) == {"outcome": "deferred"}
    service.harness.sessions[parent["run_key"]].status = "completed"
    revoked = scope.model_copy(update={"github_acceptance_profiles": {}})
    recovered.config = recovered.config.model_copy(update={"goals": [revoked]})
    assert verdict(recovered, verify) == {"outcome": "deferred"}
    recovered.config = service.config

    assert verdict(recovered, verify) == {"outcome": "verified"}
    assert client.closed == 1
    events = service.store.events(key)
    assert [event["event_kind"] for event in events] == ["intent", "outcome"]
    outcome = json.loads(events[-1]["provider_operation_id"])
    assert outcome["head"] == SHA
    assert outcome["evidence"] == "check-run:7:review:8"
    assert outcome["required_checks"]


def test_host_deferred_close_recovery_redelivery_rebuilds_plain_evidence_outcome(
    service, monkeypatch
):
    """A signed CI redelivery recovers a host-deferred close without another PATCH."""
    monkeypatch.setenv("TEST_TOKEN", "synthetic")
    monkeypatch.setenv("TEST_GITHUB_WEBHOOK_SECRET", "not-a-real-secret")
    client, verify = ready(service, monkeypatch, independent_profile())
    profile = service.config.goals[0].github_acceptance_profiles["1"]
    config = service.config.goals[0].model_dump()
    config.update(
        github_event_delivery_profiles={"1": profile.revision},
        continuity_owner_id="drover:owner/goal",
        continuity_owner_harness="codex",
        execution_enabled=True,
        execution_cwds={"host": "/configured/checkout"},
        brief_ref="docs/quality-pilots/github-event.md",
    )
    scope = GoalScope.model_validate(config)
    webhook = service.config.github_webhook.model_copy(
        update={"secret_env": "TEST_GITHUB_WEBHOOK_SECRET"}
    )
    service.config = service.config.model_copy(
        update={"goals": [scope], "github_webhook": webhook}
    )
    service.github_webhooks.config = webhook
    service.harness.github_event_delivery = lambda run_key, revision: (
        revision == profile.revision
    )
    service.harness.terminal_work_done = lambda run_key: (
        service.harness.sessions[run_key].status == "completed"
    )
    service.harness.sessions[verify["run_key"]].status = "running"
    host = WorkActor("credential:host", "worker", host_id="host")
    assert service.call(
        "update",
        {
            "goal_id": "goal",
            "number": 1,
            "run_key": verify["run_key"],
            "action": "verified",
            "evidence_key": "check-run:7",
        },
        host,
    ) == {"outcome": "deferred"}
    service.harness.sessions[verify["run_key"]].status = "completed"
    original_event = service.store.event

    def fail_outcome(*args, **kwargs):
        if len(args) >= 5 and args[3:5] == ("outcome", "verified"):
            raise RuntimeError("simulated host-deferred outcome write failure")
        return original_event(*args, **kwargs)

    service.store.event = fail_outcome
    with pytest.raises(RuntimeError, match="host-deferred"):
        service.advance_deferred_verification(
            "goal", 1, signed_github_continuation=True
        )
    service.store.event = original_event
    assert client.closed == 1
    key = identity(verify["run_key"], "verified", None)
    assert [event["event_kind"] for event in service.store.events(key)] == ["intent"]
    assert service.store.events(key)[0]["provider_operation_id"] == "check-run:7"

    _register(service, session_id="host-deferred-recovery-item")
    item = service.store.hub_items()[0]
    service.store.patch_hub_item(
        item["id"], pr="https://github.com/example/project/pull/9"
    )
    service.store.append_github_fact(
        item["id"],
        kind="pr_synchronize",
        detail='{"head_sha":"' + SHA + '"}',
        head_sha=SHA,
    )
    from drover.server.work_queue.service import WorkService

    restarted = WorkService(
        service.config, service.store, service.providers, service.harness
    )
    worker = GitHubWebhookWorker(
        restarted.store,
        webhook,
        restarted.github_webhooks,
        service=restarted,
        retry_delay_seconds=0,
    )
    payload = {
        "repository": {"full_name": "example/project"},
        "workflow_run": {
            "status": "completed",
            "conclusion": "success",
            "head_sha": SHA,
            "head_branch": "feature",
            "pull_requests": [{"number": 9}],
        },
    }
    body = json.dumps(payload).encode()
    headers = {
        "X-GitHub-Delivery": "host-deferred-close-recovery",
        "X-GitHub-Event": "workflow_run",
        "X-Hub-Signature-256": "sha256="
        + hmac.new(b"not-a-real-secret", body, hashlib.sha256).hexdigest(),
    }
    assert restarted.github_webhooks.accept(headers, body)[0] == 202
    assert worker.process_once() == 1
    assert client.closed == 1
    events = restarted.store.events(key)
    assert [event["event_kind"] for event in events] == ["intent", "outcome"]
    facts = json.loads(events[-1]["provider_operation_id"])
    assert facts["head"] == SHA
    assert facts["required_checks"]
    assert facts["evidence"] == "check-run:7"
    assert len(restarted.harness.github_native_owner_wakes) == 1
    assert worker.process_once() == 0
    assert client.closed == 1
    assert len(restarted.harness.github_native_owner_wakes) == 1


def test_opted_provider_poll_rescans_pending_ci_and_restarts_without_duplicate_pair(
    service, monkeypatch
):
    """Authenticated source polling feeds the existing CI continuation only."""
    monkeypatch.setenv("TEST_TOKEN", "synthetic")
    profile = independent_profile()
    config = service.config.goals[0].model_dump()
    config["github_acceptance_profiles"] = {"1": profile}
    config["github_event_delivery_profiles"] = {"1": profile_revision(profile)}
    config["github_provider_ingestion_profiles"] = {"1": profile_revision(profile)}
    config.update(
        execution_enabled=True,
        execution_cwds={"host": "/configured/checkout"},
        brief_ref="docs/quality-pilots/github-event.md",
        continuity_owner_id="drover:owner/goal",
        continuity_owner_harness="codex",
    )
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    scope = GoalScope.model_validate(config)
    ingestion = service.config.github_provider_ingestion.model_copy(
        update={"enabled": True, "interval_seconds": 60, "retry_seconds": 60}
    )
    service.config = service.config.model_copy(
        update={"goals": [scope], "github_provider_ingestion": ingestion}
    )
    client = GitHub()
    client.overrides["/repos/example/project/issues/1"] = {
        "number": 1,
        "state": "open",
        "body": BODY,
        "labels": [{"name": "goal:test"}, {"name": "status:queued"}],
    }
    service.providers["goal"] = GitHubProvider(
        service.config.workspace_id, scope, session=client
    )
    service.harness.github_event_delivery = lambda run_key, revision: (
        revision == profile_revision(profile)
    )
    service.harness.terminal_work_done = lambda run_key: (
        service.harness.sessions[run_key].status == "completed"
    )
    work = launch(service, "provider-poll-work")
    host = WorkActor("credential:host", "worker", host_id="host")
    assert service.call(
        "update",
        {
            "goal_id": "goal",
            "number": 1,
            "run_key": work["run_key"],
            "action": "complete",
        },
        host,
    ) == {"outcome": "deferred"}
    client.overrides["/repos/example/project/issues/1"]["labels"][-1][
        "name"
    ] = "status:review"

    # A current source read with a pending required check is not a green
    # constituent fallback and cannot create a verifier.
    client.overrides[f"/repos/example/project/commits/{SHA}/check-runs"] = {
        "check_runs": [
            {
                "id": 3,
                "name": "required",
                "head_sha": SHA,
                "app": {"id": 42},
                "status": "in_progress",
                "conclusion": None,
            }
        ]
    }
    pending = GitHubProviderIngestionWorker(service, ingestion)
    assert pending.process_once() == 1
    assert [row["run_role"] for row in service.store.links()] == ["work"]

    # A later current API observation, not a model tick or synthetic webhook,
    # sees green CI.  The still-running work retains the continuation across a
    # worker restart instead of losing it as a completed delivery.
    client.overrides.pop(f"/repos/example/project/commits/{SHA}/check-runs")
    # The fake transport has no ETag support. Clear its provider cache to model
    # the changed conditional response that GitHub supplies in production.
    service.providers["goal"]._cache.clear()
    fresh = GitHubProviderIngestionWorker(service, ingestion)
    assert fresh.process_once() == 1
    assert [row["run_role"] for row in service.store.links()] == ["work"]
    assert fresh.health()["pending"] == 1
    service.harness.sessions[work["run_key"]].status = "completed"
    restarted = GitHubProviderIngestionWorker(service, ingestion)
    assert restarted.process_once() == 1
    roles = [row["run_role"] for row in service.store.links()]
    assert roles == ["work", "verify"]
    # Replay/out-of-order observations are idempotent and do not launch a
    # second verifier. The service still owns current source and check reads.
    replayed = GitHubProviderIngestionWorker(service, ingestion)
    assert replayed.process_once() == 1
    assert [row["run_role"] for row in service.store.links()] == ["work", "verify"]

    # A moved source is observed but cannot reuse the old source-bound pair.
    client.head = "b" * 40
    service.providers["goal"]._cache.clear()
    moved = GitHubProviderIngestionWorker(service, ingestion)
    assert moved.process_once() == 1
    assert [row["run_role"] for row in service.store.links()] == ["work", "verify"]
    assert client.closed == 0


def test_provider_polling_requires_the_exact_existing_delivery_mapping(service):
    profile = independent_profile()
    config = service.config.goals[0].model_dump()
    config["github_acceptance_profiles"] = {"1": profile}
    config["github_provider_ingestion_profiles"] = {"1": profile_revision(profile)}
    config.update(
        execution_enabled=True,
        execution_cwds={"host": "/configured/checkout"},
        brief_ref="docs/quality-pilots/github-event.md",
        continuity_owner_id="drover:owner/goal",
        continuity_owner_harness="codex",
    )
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    with pytest.raises(ValueError, match="installed exact delivery profile"):
        GoalScope.model_validate(config)


def test_runtime_starts_opted_provider_poller_without_a_webhook_secret(service):
    """API polling is a separate opt-in lifecycle from signed ingress."""
    ingestion = service.config.github_provider_ingestion.model_copy(
        update={"enabled": True}
    )
    service.config = service.config.model_copy(
        update={"github_provider_ingestion": ingestion}
    )
    collector = SimpleNamespace(work_control=service)
    shutdown = threading.Event()
    shutdown.set()
    worker = runtime.start_github_webhook_worker(collector, service.config, shutdown)
    assert isinstance(worker, GitHubProviderIngestionWorker)
    assert collector.github_provider_ingestion_worker is worker
    assert not hasattr(collector, "github_webhook_worker")
    worker.stop()
    assert worker.process_once() == 0


@pytest.mark.parametrize(
    "failure", [RuntimeError("store interrupted"), TimeoutError("provider timeout")]
)
def test_provider_poller_isolates_target_failures_and_keeps_its_thread_alive(
    failure,
):
    """A failed exact target backs off without starving another configured item."""
    now = [0]
    failed = [True]
    first_attempt = threading.Event()
    profile = SimpleNamespace(revision="r" * 64, pull_number=9)
    scopes = [
        SimpleNamespace(
            goal_id="a-failed",
            repo="example/project",
            github_provider_ingestion_profiles={"1": profile.revision},
            github_acceptance_profiles={"1": profile},
            github_event_delivery_profiles={"1": profile.revision},
        ),
        SimpleNamespace(
            goal_id="b-ready",
            repo="example/project",
            github_provider_ingestion_profiles={"1": profile.revision},
            github_acceptance_profiles={"1": profile},
            github_event_delivery_profiles={"1": profile.revision},
        ),
    ]
    config = SimpleNamespace(
        enabled=True,
        interval_seconds=60,
        batch_size=2,
        retry_seconds=60,
        max_backoff_seconds=300,
        settled_seconds=300,
    )
    provider = SimpleNamespace(
        acceptance_source=lambda _ref, **_kw: {
            "repo": "example/project",
            "pull": 9,
            "profile": profile.revision,
            "head": SHA,
        }
    )
    advanced = []

    class PollService:
        def __init__(self):
            self.config = SimpleNamespace(
                goals=scopes, github_provider_ingestion=config
            )

        def item(self, goal_id, _number):
            if goal_id == "a-failed" and failed[0]:
                first_attempt.set()
                raise failure
            return provider, None, SimpleNamespace(), {"state": "open"}

        def advance_github_ci(self, _repo, _pull, _head, **kwargs):
            advanced.append(kwargs["goal_id"])
            return "settled"

    service = PollService()
    worker = GitHubProviderIngestionWorker(service, config, clock=lambda: now[0])
    assert worker.process_once() == 2
    assert advanced == ["b-ready"]
    assert worker.health()["unavailable"] == 1
    assert str(failure) in worker.health()["last_error"]

    # A normal thread iteration remains alive after the same recoverable
    # exception. Advancing the bounded backoff then resumes the retained item.
    first_attempt.clear()
    threaded = GitHubProviderIngestionWorker(service, config, clock=lambda: now[0])
    threaded.start()
    assert first_attempt.wait(timeout=2)
    assert threaded._thread is not None and threaded._thread.is_alive()
    threaded.stop()
    failed[0] = False
    now[0] = 60
    assert worker.process_once() == 1
    assert advanced[-1] == "a-failed"


def test_wrong_repository_source_cannot_close(service, monkeypatch):
    client, verify = ready(service, monkeypatch)
    client.overrides["/repos/example/project/pulls/9"] = {
        "head": {"sha": SHA},
        "base": {"ref": "main", "repo": {"full_name": "other/project"}},
    }
    with pytest.raises(ValueError, match="source mismatch"):
        verdict(service, verify)
    assert client.closed == 0


def test_replaced_required_run_at_final_boundary_cannot_close(service, monkeypatch):
    client, verify = ready(service, monkeypatch)
    original = client.request
    reads = []

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if url.endswith("/check-runs"):
            reads.append(url)
            if len(reads) == 2:
                response.data["check_runs"][0]["id"] = 4
        return response

    client.request = request
    with pytest.raises(ValueError, match="evidence changed"):
        verdict(service, verify)
    assert client.closed == 0


def test_changed_behavioral_result_at_final_boundary_cannot_close(service, monkeypatch):
    client, verify = ready(service, monkeypatch)
    original = client.request
    reads = []

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if url.endswith("/check-runs/7"):
            reads.append(url)
            if len(reads) == 2:
                response.data["output"]["summary"] = "changed observation"
        return response

    client.request = request
    with pytest.raises(ValueError, match="evidence changed"):
        verdict(service, verify)
    assert client.closed == 0


def test_profiles_are_github_only_and_require_provider_permissions(service):
    from pydantic import ValidationError

    config = service.config.goals[0].model_dump()
    config["github_acceptance_profiles"] = {"1": PROFILE}
    with pytest.raises(ValidationError, match="require provider reads"):
        GoalScope.model_validate(config)
    config["credential"]["capabilities"] += ["pulls_read", "checks_read"]
    config["candidate_source"] = "local_file"
    with pytest.raises(ValidationError, match="GitHub acceptance profiles"):
        GoalScope.model_validate(config)


def test_older_success_cannot_replace_latest_behavioral_failure(service, monkeypatch):
    client, verify = ready(service, monkeypatch)
    original = client.request

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if url.endswith("/check-runs"):
            latest = response.data["check_runs"][-1]
            latest.update(id=9, conclusion="failure")
        return response

    client.request = request
    with pytest.raises(ValueError, match="stale behavioral evidence"):
        verdict(service, verify)
    assert client.closed == 0
