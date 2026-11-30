# #1065 fresh GitHub event-path packet

This packet prepares one inert goal, `github-event-successor-1051-r2`, for issue
#1065. It reuses the immutable PR1050 behavioral profile and protected-main
check; it neither republishes evidence nor changes P1, #1043, #1051, roles,
caps, or existing bindings. The packet checkout is launch provenance. Its
committed brief directs agents to a separate checkout at the behavioral PR
head.

## What the owner may stage

The only permitted configuration delta is one complete `GoalScope` named
`github-event-successor-1051-r2`, with owner
`drover:owner/github-event-successor-1051-r2`, its fresh integration
serialization key, and all three maps containing only `1065` at profile
revision `c49ec466ff847983395ff32501bdf36f81b73c941cd2f58bf6eb61904b2bb438`.
The validator compares the full remaining work queue and the full non-work
queue config to the baseline, preserves `global_max_workers=2`, and requires
the existing bounded API-poll settings (60-second interval, batch 2).

The profile is unchanged: behavioral source PR1050 head
`b31a59b135d74ea7da61c4a40a30c0610e10c2a7`, App 15368 check
`github-event-successor-1051-outcome` / `141323183374`. Merge/runtime commits
are provenance only and cannot replace the PR head. No close is an ACK.

## Owner-held staging recipe

Run from a clean checkout containing this packet, using an already backed-up
private configuration. `EXECUTION_CWD` must be a new isolated checkout whose
HEAD contains this packet and its committed brief; it must not overlap a native
canary directory. `HOST` and `TEMPLATE` must be values present in the current
private baseline. The scripts never print credential values.

```sh
packet=docs/quality-pilots/github-event-successor-1065
baseline=/private/backup/drover.toml
candidate=$HOME/scratch/github-event-1065/candidate.toml
projection=$HOME/scratch/github-event-1065/projection.json
execution_cwd=$HOME/scratch/github-event-1065/packet-checkout
host=Arnabs-Mac-Studio
template=native-owner-canary-848
mkdir -p "$(dirname "$projection")"
python3 -I "$packet/verify-live-brief.py" --execution-cwd "$execution_cwd" \
  --brief-ref docs/quality-pilots/github-event-successor-1051-r2/owner-held-live-brief.md
python3 -I "$packet/prepare-private-config.py" --baseline-config "$baseline" \
  --native-template-goal "$template" --execution-host "$host" \
  --execution-cwd "$execution_cwd" \
  --brief-ref docs/quality-pilots/github-event-successor-1051-r2/owner-held-live-brief.md \
  --profile "$packet/profile-candidate.json" --output "$projection"
python3 -I "$packet/validate-private-config.py" --baseline-config "$baseline" \
  --native-template-goal "$template" --execution-host "$host" \
  --execution-cwd "$execution_cwd" \
  --brief-ref docs/quality-pilots/github-event-successor-1051-r2/owner-held-live-brief.md \
  --projection "$projection"
```

The ordinary private configuration manager, not this packet, may then produce
`$candidate` from the approved projection. Before any reload, run the same
validator with `--candidate-config "$candidate"`; retain the baseline,
projection, candidate digest, and rollback path. Do not activate from this
recipe. The owner must verify the configured native harness/interpreter before launch.
Use the actual interpreter from the selected, already-running Python harnessd:

```sh
python3 -I "$packet/verify-harness-continuity.py" \
  --harness-python /absolute/path/to/the-running-harnessd-python
```

This parser-capability probe creates no session and reads no continuity secret.
It must pass before launch; the packet copies only validated template fields and
never guesses a harness or interpreter.

## After reviewed installation only

Use a fresh request key and the supported work-control transport to launch
`goal_id=github-event-successor-1051-r2`, `number=1065`, status `queued`.
Read its run key with `/work/get`. The assigned work agent must materialize the
separate PR1050 source with `prepare-live-source-checkout.py` and send its own
in-turn `complete` MCP update. A distinct verifier must send its own in-turn
`verified` update using `check-run:141323183374`. API polling at 60 seconds is
the only primary continuation driver; it is **GitHub API polling**, not a
webhook, and the five-minute model cron is repair only. Observe detailed
readiness, `/work/get`, and the native continuity run/receipt/ACK correlation.

Preparation, a verified close, a receipt, and an ACK are distinct. This packet
has not launched work, installed config, observed an event, or accepted #1065.
