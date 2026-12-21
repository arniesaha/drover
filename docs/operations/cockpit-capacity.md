# Cockpit overview provider history cost (#542)

Two authenticated local GETs of `/cockpit/overview?days=7` on the installed
0.6.59 service took 4.147 and 4.007 seconds. Both sections reported OK.
Session-list GETs bracketing the first request took 0.0273 and 0.0224 seconds.
These are elapsed samples from December 20, 2026. They do not measure CPU
time or establish a latency percentile.

The overview calls `latest_accounts()` before it reads activity. A separate
read-only replay of the provider Parquet view found 292,991 window rows,
93,792 snapshots and 29 accounts. Executing the ordered history query took
0.0662 s, fetching rows into Python dictionaries took 1.2230 s and constructing
snapshot objects took 0.9120 s. Only one snapshot per account was needed.
On a single in-memory copy of that history, the new query returned 53 rows
and all 29 selected snapshots matched, including ordered windows.

DuckDB still examines history. It selects the latest successful snapshot per
provider, account label and host, falling back to the latest failure. Ties use
ascending snapshot ID. The semi join keeps every window of the selected
snapshot. No time cutoff can safely replace that search because an account's
last success can predate the activity window. Connector state, retirement,
expiry and freshness still apply on each read.

## Reproduce the isolated comparison

Run from the changed checkout with the base commit available locally. Use
a new local scratch directory. The same locked interpreter runs both versions.

```sh
work=$(mktemp -d "$HOME/scratch/cockpit-capacity.XXXXXX")
git archive 210c4717b0cdb6787178ee1bb64a1dc8505c5249 src/drover | tar -x -C "$work"
PYTHONPATH="$work/src" uv run --locked --extra dev --extra postgres python \
  scripts/benchmark_cockpit_capacity.py "$work/fixture"
PYTHONPATH="$PWD/src" uv run --locked --extra dev --extra postgres python \
  scripts/benchmark_cockpit_capacity.py "$work/fixture"
```

The fixture contains 29 synthetic accounts with 3,200 observations each,
three windows per observation and 100 Parquet files (278,400 rows). The
provider clock is fixed. Each sample uses a fresh service, seven local
harness sessions, seven days of activity and JSON serialization. Setup is
outside the timer. The fixture uses the local DuckDB activity reader and
excludes HTTP transport and the production DuckLake catalog.

| Seconds in run order, five calls per revision | Base | Changed |
| --- | --- | --- |
| Overview | 2.3936, 2.4726, 2.3315, 2.2392, 2.3277 | 0.4869, 0.4574, 0.4682, 0.4701, 0.4745 |
| Provider portion | 2.0238, 2.0882, 1.9679, 1.8790, 1.9762 | 0.1206, 0.0932, 0.0907, 0.0982, 0.1072 |

All ten provider payload digests matched. The overview median fell from
2.3315 s to 0.4701 s. All five changed samples met the 1.2 s goal here.
The installed service was unchanged. A separate admitted read-only replay
of the seven-day DuckLake activity path alone took 2.3346 s, including a
2.0981 s child. Snapshot and receipt checks remain in place. Live latency
after rollout remains unmeasured.
