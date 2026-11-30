# #1065 GitHub event-path acceptance brief

This is a fresh, isolated acceptance attempt for [#1065](https://github.com/arniesaha/drover/issues/1065), under parent #1024. It must not revive #1043, #1051, P1, or any prior run, link, wake, receipt, or outcome.

## Immutable evidence contract

- Behavioral source: PR1050 **head** `b31a59b135d74ea7da61c4a40a30c0610e10c2a7`. The later packet checkout is only launch provenance and is never a substitute for this source.
- Profile revision: `c49ec466ff847983395ff32501bdf36f81b73c941cd2f58bf6eb61904b2bb438`.
- Evidence: App `15368`, check `github-event-successor-1051-outcome`, check run `141323183374`, at that exact PR head. The provider must re-read current head, profile, required checks, and evidence at each decision boundary.
- Transport: authenticated GitHub API polling at its installed 60-second cadence. It is not a webhook; the bootstrap cron is repair only.

## Work agent

Use the assigned packet checkout only to read this committed brief. Before any implementation claim, use `prepare-live-source-checkout.py` to materialize the pinned behavioral source under `~/scratch`, then run the retained proof from that source. Do not commit, push, post GitHub data, launch a new task, or change the profile.

While this agent's own bound work turn is running, it must call its own MCP `drover_work_update` with `action="complete"`. The deferred result is not verification, close, or acknowledgement. The coordinator must not submit this update.

## Distinct verifier

A different bound verifier session and turn must independently inspect the retained check evidence and current provider facts. While its own turn is running it must call its own MCP `drover_work_update` with `action="verified"` and `evidence_key="check-run:141323183374"`. It must not reuse the work session, report caller booleans, or let the coordinator substitute its update.

A provider close is not a native-owner receipt or ACK. The authorized native owner must revalidate its fenced wake and durable effect before the ACK. Stop on stale source, changed profile/criteria, unavailable or failed checks, wrong App/check, missing evidence, active/queued work, or a failed authorization fence.
