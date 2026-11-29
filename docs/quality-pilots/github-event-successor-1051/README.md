# #1051 GitHub event-path adoption packet

This packet prepares a distinct, source-pinned adoption task for PR #1050 at
`b31a59b135d74ea7da61c4a40a30c0610e10c2a7`, the actual GitHub PR head.
The installed merged runtime is the distinct merge commit
`7940b8077c8f4a294dcda5073286d93159c34917`; equal tree identity does not make
it an acceptance head. This packet is not an installation record, a GitHub
delivery, a native-owner acknowledgement, or an accepted outcome. P1 remains
accepted historical evidence for #1031 only; its profile,
producer check, bindings, and closed issue are not reusable proof for #1051.
The original P2/P3 ledger remains separately not accepted.

## Reviewed contract

The proposed profile is [profile-candidate.json](profile-candidate.json):
`independent_check`, PR #1050, App `15368`, behavioral check
`github-event-successor-1051-outcome`, and revision
`c49ec466ff847983395ff32501bdf36f81b73c941cd2f58bf6eb61904b2bb438`.
The exact issue marker is in [pilot-issue-body.md](pilot-issue-body.md).

The protected-main workflow [github-event-successor-1051.yml](../../../.github/workflows/github-event-successor-1051.yml)
has two separate jobs:

- `proof` fetches the immutable candidate without a GitHub credential, uses an
  isolated PostgreSQL service, and runs the current PR1050 signed-target regressions:
  `test_exact_github_recovery_retries_signed_sessionless_intent_once`,
  `test_github_recovery_ignores_unrelated_offline_host`, both parameterizations
  of `test_github_recovery_refuses_legacy_sessionless_peer`, and
  `test_same_key_event_launch_refuses_unbound_target_even_when_session_exists`.
  It also requires the owner-held wrong-source proof rejection.
- `publish` fetches protected-main producer code only. It receives the
  short-lived Actions token with `checks: write`, does not fetch or execute the
  candidate checkout, and either publishes the exact output or reconciles an
  identical prior check.

`run-proof.py` writes source, lock hash, interpreter, JUnit counts, command
identities and arguments, and log hashes. It fails for a skipped, failed, or
errored selected test. Before it can use its token, `publish-check.py` rejects
a changed source or count, a missing command identity, a command whose reviewed
arguments do not match, missing log/lock metadata, or an invalid-result
observation. These are source-level proof boundaries. They do not establish a
live GitHub API-polling observation, a configured profile, a close, a native
effect, or an ACK.

The App `15368` check identity does **not** establish workflow identity. A
repository writer with `checks: write` through that shared App could create a
matching check; protected-main producer placement is a reviewed convention,
not an enforcement mechanism in GitHub or this profile. Publisher reruns are
also deliberately fail-closed: they compare the complete retained output,
including interpreter and log hashes, and inspect only the first 100 matching
head check runs. A changed rerun, an older matching check outside that page, or
an ambiguous match requires owner inspection rather than a new publication.
The hosted proof's `postgres:17` service tag is floating rather than
digest-pinned; this packet makes no measurement or reproducibility claim about
future image contents.

This packet is 1,481 added lines because it keeps a source-pinned profile,
credential-free candidate runner, protected-main publisher, complete private
configuration validator, committed brief, workflow, and packet-local tests
independent from the accepted P1 and historical #1043 artifacts. Those older
artifacts hard-code different issue, source, profile, and task contracts.
Removing their duplicated-looking values would either couple this task to old
proof or introduce a generic packet framework, neither of which is in scope.

## Fresh-session local verification

Use the root `AGENTS.md` disposable socket-only PostgreSQL recipe. This is the
literal focused command portion to substitute after its interpreter, `uv`,
fixture, `DROVER_TEST_POSTGRES_DSN`, and trap setup; it preserves fixture logs
under the newly-created `$scratch_root` and the trap stops only that cluster.

```sh
sh scripts/quality/preflight.sh --out "$scratch_root" \
  --python "$UV_PROJECT_ENVIRONMENT/bin/python" \
  --expect-worktree "$repo_root" --expect-base "$(git rev-parse HEAD)" \
  --require-clean --profile focused-tests-pg \
  --pg-dsn-env DROVER_TEST_POSTGRES_DSN --pg-expect-role "$(id -un)" \
  --pg-expect-data-prefix "$scratch_root/pg" --pg-forbid-endpoint 5432 \
  --then '{python}' -m pytest -p no:cacheprovider -q \
  tests/test_work_queue_launch_postgres.py::test_exact_github_recovery_retries_signed_sessionless_intent_once \
  tests/test_work_queue_launch_postgres.py::test_github_recovery_ignores_unrelated_offline_host \
  tests/test_work_queue_launch_postgres.py::test_github_recovery_refuses_legacy_sessionless_peer \
  tests/test_work_queue_launch_postgres.py::test_same_key_event_launch_refuses_unbound_target_even_when_session_exists \
  tests/test_github_event_successor_1051_packet.py \
  --basetemp="$scratch_root/pytest"
"$uv_bin" run --locked --extra dev --extra postgres python -m black --check \
  tests/test_github_event_successor_1051_packet.py \
  docs/quality-pilots/github-event-successor-1051/run-proof.py \
  docs/quality-pilots/github-event-successor-1051/publish-check.py \
  docs/quality-pilots/github-event-successor-1051/prepare-private-config.py \
  docs/quality-pilots/github-event-successor-1051/validate-private-config.py \
  docs/quality-pilots/github-event-successor-1051/config_contract.py
git diff --check
```

The protected-main producer owns this packet, while the hosted proof separately fetches the immutable candidate at the pinned PR head. This deliberate two-checkout shape avoids a source-head circularity: the candidate need not contain the later packet, and the publisher never executes candidate code.
The distinct merged source is runtime provenance only and cannot satisfy an
acceptance-source, behavioral-check, or required-check head comparison.
The local receipt validates this packet and its source regressions; neither is
live acceptance.

### Bound-work source provenance

A bound work session receives an isolated worktree from the protected-main
packet checkout so that it can consume the committed owner-held brief. That
worktree is intentionally distinct from PR1050 head `b31a59b1…`: the packet
did not exist at that earlier source. Before it tests, the bound work brief
uses [prepare-live-source-checkout.py](prepare-live-source-checkout.py) to make
a second, detached, clean checkout at that exact head under `~/scratch`. If a
shallow assigned checkout lacks the reviewed object, the helper fetches only
that fixed SHA from its existing `origin` before verifying it. The helper
rejects a missing packet brief, a changed brief digest, an existing or
overlapping destination, an unavailable pinned commit, or any source other
than the exact head; it never accepts a caller-selected revision. The work and
verifier still require current provider source/check facts at their deferred
decision boundaries; the local checkout does not substitute for them.

This changes the owner-held brief digest and packet manifest, not the reviewed
GitHub acceptance profile or its revision. A future private installation must
validate the new brief digest before a fresh launch. The existing blocked
#1051 session remains immutable history and must not be resumed, rebound, or
used as proof.

## Owner-held private configuration preparation

The installed provider transport is authenticated **GitHub API POLLING**, never
a pushed webhook. Its cadence and retry are at least 60 seconds. The existing
signed-receiver delivery-table loop (0.25 seconds with five-second retained
continuation retries) remains a different transport. The bootstrap model cron
is repair only and cannot drive this stage.

After protected review/CI and before any private installation, use only an
owner-held copy of the current configuration. These scripts read configuration,
write a JSON projection beneath owner scratch, and never contact GitHub, a
service, a store, or a harness:

```sh
repo_root=$(git rev-parse --show-toplevel)
scratch_root=$(mktemp -d "$HOME/scratch/github-event-successor-1051.XXXXXX")
config_before=${DROVER_OWNER_CONFIG:?set the owner-held configuration path}
execution_host=${DROVER_OWNER_EXECUTION_HOST:?set the existing native harness host id}
execution_dir=${DROVER_OWNER_EXECUTION_DIR:?set an existing isolated execution directory}
brief_ref="docs/quality-pilots/github-event-successor-1051/owner-held-live-brief.md"
python_bin=${DROVER_TEST_PYTHON:-$(command -v python3)}
uv_bin=${DROVER_TEST_UV:-$(command -v uv)}
export UV_PROJECT_ENVIRONMENT="$scratch_root/venv" UV_CACHE_DIR="$scratch_root/uv-cache"
"$uv_bin" sync --locked --extra dev --extra postgres --python "$python_bin"
"$UV_PROJECT_ENVIRONMENT/bin/python" -I \
  "$repo_root/docs/quality-pilots/github-event-successor-1051/prepare-private-config.py" \
  --baseline-config "$config_before" \
  --native-template-goal native-owner-canary-848 \
  --execution-host "$execution_host" --execution-cwd "$execution_dir" \
  --brief-ref "$brief_ref" \
  --profile "$repo_root/docs/quality-pilots/github-event-successor-1051/profile-candidate.json" \
  --output "$scratch_root/work-queue-projection.json"
"$UV_PROJECT_ENVIRONMENT/bin/python" -I \
  "$repo_root/docs/quality-pilots/github-event-successor-1051/validate-private-config.py" \
  --baseline-config "$config_before" \
  --native-template-goal native-owner-canary-848 \
  --execution-host "$execution_host" --execution-cwd "$execution_dir" \
  --brief-ref "$brief_ref" \
  --projection "$scratch_root/work-queue-projection.json"
```

`$execution_dir` must already exist, be a Git checkout whose `HEAD` contains
the exact committed `$brief_ref` bytes, and must not equal, contain, or be
contained by any CWD from the native canary template. The script creates
neither that directory nor any live configuration. The projection derives the
supported native harness/model from the named native-template goal, but never
copies its `brief_ref`: the supplied reference must be the reviewed relative
path to the checksummed [#1051 owner-held brief](owner-held-live-brief.md).
The old `authorized:goal:native-owner-canary-848` reference, an absolute owner
checkout path, a missing file, an uncommitted file, and changed bytes are
rejected. It copies the existing
`DROVER_WORK_QUEUE_GITHUB_TOKEN` *reference* and never prints a credential
value. It preserves and revalidates the template's policy path, execution
enablement, budget, estimated cost, worker limit, harness and model. It
preserves `execution.global_max_workers == 2`, uses
`drover:owner/github-event-successor-1051`, and a goal-local integration fence.
Its only #1051 mappings are `github_acceptance_profiles`,
`github_event_delivery_profiles`, and `github_provider_ingestion_profiles`, all
at the revision above. It turns polling on with batch two and cadence/retry 60
seconds. It validates that the entire P1 goal's canonical digest did not change.
It also removes only the newly prepared #1051 goal and the ingestion block from
the candidate before comparing the entire remaining work queue to the baseline;
principal roles, every unrelated goal, capability, hook, and authority change
therefore fail validation. The candidate ingestion block must be exactly
enabled with batch two, 60-second interval/retry, 300-second maximum backoff,
and 300-second settled delay.

There is no WorkQueue API that writes server configuration. The owner must
apply the validated projection with the normal private configuration installer,
then run the same validator with `--candidate-config` against the staged final
TOML before activation, supplying the same template, host, and directory
arguments. The final installer must change only `work_queue`; the validator
compares every other normalized configuration value to the baseline. It also
compares the complete #1051 `GoalScope` model, including defaults and the
credential capability list. With `--require-binding`, the sole permitted
target difference is one validated #1051 session-binding map; all other goal
fields remain exact. The script rejects a copied or modified P1 goal and the
same whole-baseline and exact-ingestion checks apply to both projection and
TOML.

Immediately before the owner sends `POST /work/launch`, recheck the same
execution checkout. This is an owner-held pre-launch check, not a runtime
resolver or proof that harnessd created the assigned worktree:

```sh
"$UV_PROJECT_ENVIRONMENT/bin/python" -I \
  "$repo_root/docs/quality-pilots/github-event-successor-1051/verify-live-brief.py" \
  --execution-cwd "$execution_dir" --brief-ref "$brief_ref"
```

`brief_ref` remains relative so the work agent can read it from its assigned
worktree. The owner must use a harness source/worktree mechanism that preserves
the selected committed `HEAD`; a file copied only into the base CWD after that
commit is not sufficient. The work and verifier prompts must explicitly read
this relative path from their assigned CWD before using their own MCP updates.

The existing P1 A/B sessions cannot become #1051 bindings: the durable
session-owner rule permits reuse only for the same goal, issue, role, profile
revision, and source head. P1 is accepted on different #1031/PR1029 facts, so
this packet deliberately has no `github_existing_session_bindings`. Fresh,
distinct #1051 work and verifier turns are pending until after this profile's
publisher output exists. Do not invent IDs in configuration.

## Owner live driver after installation

All commands below are owner actions after review, protected merge,
merged-source checks, compatible private install with rollback/health proof,
and the separate proof/publisher outcome. They are not commands executed by
this packet.

1. Read, before launch, the merged PR #1050 record (actual PR head
   `b31a59b1…`, distinct merged runtime `7940b807…`), the installed profile
   revision and issue acceptance marker, and the protected-main required-check
   rules and exact current check IDs/conclusions. Read the issue labels and
   stop unless the exact `goal:github-event-successor-1051` and `status:queued`
   labels are present. Then read the published behavioral check ID/App/external
   ID/output digest and poller health. Any unavailable, stale, wrong-source,
   failed, skipped or missing fact stops the task. A poller observation is not
   a verdict.
2. Before launch, use the Python executable of the selected, already running
   harnessd process to prove it understands the signed delivery field:
   `python3 -I docs/quality-pilots/github-event-successor-1051/verify-harness-continuity.py --harness-python /absolute/path/to/harnessd-python`.
   This is a local parser capability probe: it creates no session and has no
   access to the continuity secret. Stop if it fails. In particular, a harness
   that rejects `github_event_delivery_profile_revision` must be upgraded by
   the owner before any launch; do not remove that field from the hub's signed
   binding.
3. With #1051 at `status:queued`, create the distinct work using the supported
   coordinator request: `POST /work/launch` with
   `{"goal_id":"github-event-successor-1051","number":1051,"request_key":"owner-recorded-unique-key","estimated_cost":1}`.
   On a successful launch, preserve the returned work run key and its signed
   turn/session provenance. If the launch is uncertain, read the retained run
   key from `GET /work/get` before making any recovery decision.
   While that bound work agent's structured turn is still running, the agent
   itself must use its stdio MCP tool
   `drover_work_update(action="complete")`. It carries the signed run key and
   returns a deferred intent; it does not launch the verifier itself. The owner
   observes the result and stops if a coordinator sends the completion update
   or if the work turn has already ended. `advance_deferred_completion` later
   requires the terminal work turn and current exact-head required CI before
   scheduling the distinct verifier.
4. Let installed API polling observe the exact configured item; do not POST a
   copied webhook payload and do not use a cron tick as a stage driver. Record
   the authenticated detailed `GET /readyz?detail=1` field
   `github_provider_ingestion`, source/profile/head, required-check rollup,
   and resulting verifier run key. That field is present only while the
   collector has the API-polling worker; it reports
   `source: github_api_polling`, its cursor and observed/advanced/pending/
   unavailable/rejected counters. An unavailable projection uses the bounded
   `github_provider_ingestion_unavailable` marker rather than the worker's raw
   exception text. This proves only that the installed collector returned a
   worker-health snapshot; it is not a poll observation, task acceptance,
   close, native effect, or ACK. Confirm the verifier is distinct and terminal.
5. While the distinct bound verifier's structured turn is still running, that
   verifier itself must use its stdio MCP tool
   `drover_work_update(action="verified", evidence_key="check-run:<published-id>")`.
   The bound MCP proxy also carries its fixed legacy compatibility booleans;
   this GitHub pilot does not use them as acceptance proof. The request returns
   a deferred intent. The owner observes only and stops if a coordinator
   submits verification or the verifier turn has already ended.
   `advance_deferred_verification` subsequently requires both terminal turns,
   current source and evidence before it can retain the verified outcome, one
   close, native wake, owner epoch, action receipt/fingerprint and ACK
   correlations.
6. Use the isolated exercises below before a live replay or fault exercise.
   They retain proof of the code contract but do not authorize or simulate a
   live provider delivery. A live replay must record the same provider
   delivery, source, check, run-key, wake, action-intent, receipt, and ACK
   correlations without a second work/verifier pair, close, wake, effect, or
   ACK.
7. A genuine cap-two live exercise needs a separately authorized second exact
   task and its own reviewed goal, mapping, profile, signed work/verifier
   bindings, and owner fence. It cannot borrow P1, #1043, or an unreviewed
   mapping. The owner must run both tasks concurrently, hold one at a real
   blocked boundary, and retain both fences while the other advances.

### Isolated acceptance-contract exercises

After the same disposable PostgreSQL setup used above, run this exact command.
It is a source-level fixture exercise only; it creates no GitHub delivery,
live profile, work session, close, or owner effect. The JUnit receipt remains
at `$scratch_root/event-contract.xml` and the fixture logs remain under
`$scratch_root` after the trap stops the owned PostgreSQL cluster.

```sh
sh scripts/quality/preflight.sh --out "$scratch_root" \
  --python "$UV_PROJECT_ENVIRONMENT/bin/python" \
  --expect-worktree "$repo_root" --expect-base "$(git rev-parse HEAD)" \
  --require-clean --profile focused-tests-pg \
  --pg-dsn-env DROVER_TEST_POSTGRES_DSN --pg-expect-role "$(id -un)" \
  --pg-expect-data-prefix "$scratch_root/pg" --pg-forbid-endpoint 5432 \
  --then '{python}' -m pytest -p no:cacheprovider -q \
  tests/test_work_queue_github_acceptance.py::test_signed_exact_head_ci_continues_opted_github_deferred_pair \
  tests/test_work_queue_github_acceptance.py::test_host_deferred_close_recovery_redelivery_rebuilds_plain_evidence_outcome \
  tests/test_work_queue_github_acceptance.py::test_opted_provider_poll_rescans_pending_ci_and_restarts_without_duplicate_pair \
  tests/test_work_queue_github_acceptance.py::test_mismatched_behavioral_evidence_cannot_close \
  tests/test_work_queue_github_acceptance.py::test_required_ci_negative_controls \
  tests/test_work_queue_github_acceptance.py::test_stale_verdict_and_unfinished_verifier \
  tests/test_work_queue_github_acceptance.py::test_wrong_repository_source_cannot_close \
  tests/test_native_continuity_owner.py::test_github_owner_receipt_recovers_after_effect_before_ack \
  tests/test_native_continuity_owner.py::test_concurrent_owner_kicks_do_not_spend_final_wake_before_claim \
  tests/test_work_queue_execution.py::test_opt_in_execution_uses_launch_and_respects_budget_caps_and_kill_switch \
  --junitxml="$scratch_root/event-contract.xml" \
  --basetemp="$scratch_root/event-contract-pytest"
```

The signed-delivery and poller tests retain one exact work/verifier pair across
duplicate or out-of-order delivery, a pending-to-green reread, and restart; the
host-deferred test retains one close, one intent/outcome pair with current
head/required-check/evidence facts, and one native wake after its injected
post-close interruption. The native-owner test injects a crash after the
effect and before ACK, then retains exactly one completed action intent and one
effect while the restarted runner ACKs it. Its wrong wake, fingerprint, owner,
and epoch observations remain delivered rather than being acknowledged. The
provider tests retain no close for stale or wrong source, mismatched evidence,
missing/skipped/pending/failed/wrong-App/wrong-head required checks, unfinished
or resumed work, and wrong repository facts.

`test_opt_in_execution_uses_launch_and_respects_budget_caps_and_kill_switch`
tests the queue coordinator's global worker cap, and
`test_concurrent_owner_kicks_do_not_spend_final_wake_before_claim` tests two
isolated continuity runs sharing one owner slot. They are not a genuine cap-two
GitHub native-owner overlap: no existing isolated fixture configures two
independent GitHub-event goals with a shared native-owner capacity and records
one blocked task progressing alongside another. The minimal missing capability
is an owner-controlled two-goal isolated configuration fixture with a shared
native-owner capacity/fence ledger and an integration test that retains both
task correlations. It is not added here because it would extend the owner-runner
capacity model. Until that capability and a separately authorized live exercise
exist, cap-two acceptance remains unproven.

The service supports `POST /work/bind_existing` only after a separately
installed exact binding and takes *only* `{"goal_id", "number"}`. It is not a
way to attach P1 A/B sessions or supply session/turn IDs from request text.
If future #1051 retained sessions are used, first install their exact fresh
turn IDs and profile/source revision through the owner configuration path, run
`validate-private-config.py --require-binding`, then call that API. No binding,
launch, verification, close, or configuration mutation has occurred here.

### Sessionless launch-intent recovery

If `POST /work/launch` returns `harness launch uncertain`, do not retry
`/work/launch`, relabel the issue, or use `link` as a discovery operation. Read the
retained run key from `GET /work/get?goal_id=github-event-successor-1051&number=1051`.
The persisted link is the durable intent. The coordinator's internal recovery
path performs a read-only harness lookup for that exact `client_session_id`
before it can associate any session; the lookup itself never issues a create.
For this integration-serialized binding, recovery can re-create from the
retained link without the original caller key only when its signed binding
records the original daemon host and harness. It is not orphan-window gated or
failure-counted. The two historical #1043 sessionless links predate that field,
so neither `POST /work/recover` nor a historical same-key `POST /work/launch`
may inspect, associate, or create for them, even if a daemon later reports the
same client key. Current routing, a default host, or a narrowed profile cannot
prove the original target. A legacy sessionless peer also blocks recovery of an
otherwise target-bound link. Do not attempt recovery until the owner has
installed a harness runtime that passes the compatibility probe and the exact
retained binding contains this target. Then, using the retained work `run_key`
from `GET /work/get`, the coordinator may send one `POST /work/recover` with
`{"goal_id":"github-event-successor-1051","number":1051,"run_key":"<retained-run-key>","estimated_cost":1}`.
Use the coordinator-authorized `drover_work_recover` work-control operation
(or its existing `work_queue.client.control_call` transport), not the generic
private `_local_api_request` helper. The work-control client accepts only
loopback HTTP, retains a bounded response body, and waits 30 seconds; the
generic helper has a five-second deadline and can disconnect while strict host
inspection is still running. This is a response-capture boundary, not proof
that the recovery was denied or succeeded.

Send that recovery request once. If its bounded response is unavailable, do
not send another POST or substitute a request key. Record the exact time and
run key, then use only `GET /work/get` and each registered daemon's read-only
`/sessions?client_session_id=<retained-run-key>` inspection to determine
whether the retained link was associated. A null session is not a denial
record; retain any correlated server response before deciding on a later,
separately authorized recovery action.

For newly created intents, the signed binding records the exact routed host and
harness before the daemon POST. Both `recover` and a same-key `launch` for this
installed event-delivery profile read that retained target before any daemon
lookup, association, or create. They reject an unavailable or no-longer-eligible
target without a POST; an unrelated offline fleet host cannot have received
this client key. A found session is associated only for a properly target-bound
intent. Other sessionless links for the same item are preserved as audit
history and are read-inspected only at each link's own signed target; a found,
unavailable, or legacy peer stops recovery. A legacy sessionless link without a
signed target is deliberately not recoverable by either route, including when
an exact-key session later appears. This is a provenance limit, not a reason to
wake unrelated hosts or fabricate a target. A repeated recovery that finds a
properly bound session returns the existing link and cannot create a second
session. This later operator action is outside this packet and must not be
performed while the current cause is unresolved.

`status:review` is verifier-only and is reached only after the work agent's
in-turn deferred completion and current CI continuation. It is never the label
for the initial work launch.
