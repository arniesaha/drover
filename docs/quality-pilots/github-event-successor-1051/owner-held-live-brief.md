# #1051 owner-held live work, verification, and receipt brief

This is the reviewed task contract for the exact GitHub event-successor pilot:
issue #1051, PR #1050 head
`b31a59b135d74ea7da61c4a40a30c0610e10c2a7`, profile revision
`c49ec466ff847983395ff32501bdf36f81b73c941cd2f58bf6eb61904b2bb438`, and
behavioral check `github-event-successor-1051-outcome` from App `15368`. The
installed runtime merge commit is separate provenance and is not acceptance
source evidence. GitHub API polling is the configured ingestion transport; it
is not a webhook and the bootstrap cron is repair only.

## Bound work and verification turns

The assigned isolated worktree is the reviewed protected-main packet checkout.
It must contain this committed brief, but its `HEAD` is deliberately not the
behavioral source and may be newer than PR1050. Do not treat its `HEAD` as a
substitute for the required source or expect this brief to exist at PR1050.
Before inspecting or testing, create the separate read-only behavioral checkout
with the packet-local helper, using a new destination under `~/scratch`:

```sh
packet_cwd=$(git rev-parse --show-toplevel)
source_cwd="$HOME/scratch/github-event-successor-1051-${DROVER_WORK_RUN_KEY:?}/source"
mkdir -p "${source_cwd%/*}"
python3 -I "$packet_cwd/docs/quality-pilots/github-event-successor-1051/prepare-live-source-checkout.py" \
  --assigned-cwd "$packet_cwd" --source-cwd "$source_cwd"
```

The helper requires the committed packet brief and then creates a detached
checkout at `b31a59b135d74ea7da61c4a40a30c0610e10c2a7`. If a shallow assigned
checkout lacks that object, it fetches only that fixed SHA from its existing
`origin`, verifies the commit identity, and still rejects a caller-selected
revision. It does not alter either checkout's files. Failure to materialize
that exact clean checkout stops the work. Use that separate checkout for the profile's
named focused regressions and retain their exit, JUnit, and log-hash
observations. The existing `run-proof.py` remains outside the candidate and is
invoked from the packet checkout against this `source_cwd` after the approved
disposable PostgreSQL setup. Do not edit either checkout, create commits, push,
launch another task, or perform out-of-scope work. While its signed structured
turn is still running, the work agent must call its own
`drover_work_update(action="complete")` MCP tool. The coordinator must not
submit that operation for it. The deferred completion stays pending until that
exact successful work turn terminates and current provider facts and required
checks permit continuation.

The verifier must be a distinct bound session and turn. It independently reads
current provider source, required checks, and the retained behavioral check
output; its packet checkout is likewise not a replacement for the exact
provider-resolved head. While its own signed structured turn is still running, it must call
`drover_work_update(action="verified", evidence_key="check-run:<published-id>")`.
The coordinator must not submit verification. Caller pass flags, issue text,
and mutable candidate files are not evidence. A stale head, changed profile or
criteria, wrong App/check/output, missing or failed required check, or an
unfinished/busy work or verifier turn must stop without a close or ACK.

## Native receipt boundary

After a provider-verified close, the installed GitHub native bridge alone
re-reads the closed current facts and terminal bindings. It may create the
bounded deterministic digest receipt through `github_native_owner_effect`,
persist the exact fenced action intent, and ACK only the matching wake,
fingerprint, owner epoch, and integration fence. A close is not an ACK.
Recovery reconciles a complete matching receipt before ACK and never repeats
the effect. This brief grants no external write: no merge, deployment,
publication, configuration, credential, deletion, payment, public action, or
manual/synthetic acknowledgement.

Preparation is not installation or acceptance. The owner must preserve the
exact brief file and checksum through final private configuration validation;
any changed contract requires a new reviewed packet revision.
