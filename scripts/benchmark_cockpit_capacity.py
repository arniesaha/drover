"""Measure the provider history cost in a local seven-day cockpit overview.

Pass a new scratch directory on the first run. Reuse it for the other revision
within seven days. Only synthetic provider history and local activity are used.
See docs/operations/cockpit-capacity.md for the measurement scope.
"""

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

import duckdb

from drover.schema import bootstrap
from drover.server.cockpit.analytics import AnalyticsFilters
from drover.server.cockpit.service import CockpitService
from drover.server.db import control_plane_connection
from drover.server.providers.service import ProviderUsageService


def seed(db, parquet):
    bootstrap(duckdb_path=db, parquet_dir=parquet)
    with control_plane_connection(db) as con:
        con.execute("""
            INSERT INTO harness_sessions
                (session_id, host_id, harness, command, status, started_at)
            SELECT 'session-' || i, 'studio', 'codex', 'codex', 'running', now()
            FROM range(7) t(i)
        """)
    with duckdb.connect() as con:
        # 29 accounts, 3,200 observations each, 3 windows per observation.
        con.execute("""
            CREATE VIEW history AS
            SELECT 's-' || a || '-' || i AS snapshot_id,
                   'key-' || a || '-' || i AS dedup_key, 'openai' AS provider,
                   'account-' || a AS account_label, NULL::VARCHAR AS account_identity,
                   'plan' AS plan_label, 'studio' AS host_id, 'ok' AS status,
                   TIMESTAMPTZ '2026-12-20 00:00:00+00' -
                       INTERVAL '5 minutes' * (3199-i) AS observed_at,
                   'codex-app-server' AS source, NULL::VARCHAR AS error_category,
                   ['codex'] AS harnesses, w AS window_kind,
                   (i%100)::DOUBLE AS used_percent,
                   NULL::DOUBLE AS limit_value, NULL::DOUBLE AS remaining_value,
                   NULL::VARCHAR AS unit, 300::BIGINT AS window_minutes,
                   NULL::TIMESTAMPTZ AS starts_at, NULL::TIMESTAMPTZ AS resets_at,
                   i // 32 AS shard
            FROM range(29) accounts(a), range(3200) samples(i),
                 (VALUES ('primary'), ('secondary'), ('extra')) windows(w)
        """)
        for shard in range(100):
            file = parquet / "provider_usage_snapshots" / f"s-{shard}.parquet"
            con.execute(
                f"COPY (SELECT * EXCLUDE(shard) FROM history WHERE shard={shard}) "
                "TO ? (FORMAT PARQUET)",
                [str(file)],
            )


class TimedProvider(ProviderUsageService):
    def latest_accounts(self):
        start = perf_counter()
        accounts = super().latest_accounts()
        self.elapsed = perf_counter() - start
        return accounts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    root = parser.parse_args().fixture.resolve()
    db, parquet = root / "fixture.duckdb", root / "parquet"
    if not root.exists():
        root.mkdir()
        seed(db, parquet)
    elif not db.is_file():
        parser.error("pass a new directory or an existing benchmark fixture")
    for _ in range(5):
        provider = TimedProvider(
            db, parquet, clock=lambda: datetime(2026, 12, 20, tzinfo=timezone.utc)
        )
        service = CockpitService(duckdb_path=db, provider_usage=provider)
        start = perf_counter()
        payload = service.overview(AnalyticsFilters(days=7))
        json.dumps(payload, sort_keys=True, default=str)
        elapsed = perf_counter() - start
        assert payload["activity"]["status"] == "ok"
        assert payload["activity"]["data"]["totals"]["session_count"] == 7
        assert payload["insight_counts"] is not None
        capacity = payload["provider_capacity"]
        assert capacity["status"] == "ok" and len(capacity["data"]) == 29
        assert all(len(a["windows"]) == 3 for a in capacity["data"])
        digest = hashlib.sha256(
            json.dumps(capacity, sort_keys=True, default=str).encode()
        ).hexdigest()
        print(
            f"overview={elapsed:.4f} provider={provider.elapsed:.4f} capacity_sha256={digest}",
            flush=True,
        )


if __name__ == "__main__":
    main()
