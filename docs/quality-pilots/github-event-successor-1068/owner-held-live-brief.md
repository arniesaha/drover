# #1068 GitHub event-path acceptance brief

This is one fresh, inert acceptance attempt for [#1068](https://github.com/arniesaha/drover/issues/1068), under parent #1024. Its only intended scope is `github-event-1068-native-acceptance`, with native owner `drover:owner/github-event-1068-native-acceptance` and the same-named integration serialization key. It must not retry, recover, reset, rebind, or reinterpret #1065, #1043, #1051, P1, or any historical run, link, wake, receipt, or outcome.

## Immutable evidence contract

- Behavioral source: PR1050 **head** `b31a59b135d74ea7da61c4a40a30c0610e10c2a7`. The assigned packet checkout is launch provenance only; it is never a substitute for this source.
- Profile revision: `c49ec466ff847983395ff32501bdf36f81b73c941cd2f58bf6eb61904b2bb438`.
- Evidence: App `15368`, check `github-event-successor-1051-outcome`, check run `141323183374`, at that exact PR head. The provider must re-read current head, profile, required checks, and evidence at every decision boundary.
- Transport: authenticated GitHub API polling at its installed 60-second cadence. It is not a webhook; the bootstrap cron is repair only.

## Work agent

Read this committed brief from the assigned packet checkout. Before any implementation claim, materialize the pinned behavioral source under `~/scratch` with the existing repository-relative helper:

```sh
python3 -I docs/quality-pilots/github-event-successor-1065/prepare-live-source-checkout.py \
  --assigned-cwd "$PWD" \
  --source-cwd "$HOME/scratch/github-event-1068-behavioral-source"
```

That helper intentionally validates its retained #1065 packet provenance before making the detached source checkout. It does not revive #1065 or make its packet checkout behavioral evidence. Run the retained proof only from the resulting PR1050 source checkout. Do not commit, push, post GitHub data, launch another task, or change the profile.

While this agent's own bound work turn is running, it must call its own MCP `drover_work_update` with `action="complete"`. Its deferred result is not verification, close, native effect, or acknowledgement. The coordinator must not submit this update.

## Distinct verifier and native owner

A different bound verifier session and turn must independently inspect the retained check evidence and current provider facts. While its own turn is running, it must call its own MCP `drover_work_update` with `action="verified"` and `evidence_key="check-run:141323183374"`. It must not reuse the work session, report caller booleans, or let the coordinator substitute its update.

A provider close and a `github_acceptance_verified` acknowledgement are not the intended work-completion outcome. The authorized native owner must revalidate its fenced `worker_done` wake, record the corresponding deterministic effect, and durably ACK that exact wake. Stop on stale source, changed profile or criteria, unavailable or failed checks, wrong App/check, missing evidence, active or queued work, a failed authorization fence, or a missing correlated worker-completion effect/ACK.
