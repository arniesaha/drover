"""Tests for the Meta Harness registry."""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import duckdb
import pytest

import drover.server.harness.registry as registry_module
from drover.schema import bootstrap
from drover.server.db import control_plane_connection, control_plane_path
from drover.server.harness.liveness import heartbeat_age_seconds
from drover.server.harness.registry import HarnessRegistry
from drover.server.harness.schema import (
    audit_duplicate_harness_events,
    bootstrap_harness_tables,
    migrate_duplicate_harness_events,
    migrate_legacy_harness_event_sequences,
)
from drover.server.metrics import _wire_datetime


def _registry(tmp_path):
    """Return the registry and the path its tables actually live at.

    Since #95 that is the control-plane store, not the lakehouse: the registry
    resolves it from the lakehouse path it is handed, and the resolution is
    idempotent, so ``HarnessRegistry`` accepts either.
    """
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    return HarnessRegistry(duckdb_path), control_plane_path(duckdb_path)


def test_bootstrap_creates_harness_tables(tmp_path):
    _, duckdb_path = _registry(tmp_path)
    with duckdb.connect(str(duckdb_path)) as con:
        tables = {
            row[0]
            for row in con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_type = 'BASE TABLE'"
            ).fetchall()
        }

    assert {
        "harness_hosts",
        "harness_sessions",
        "harness_events",
    }.issubset(tables)


def test_coordinator_failure_category_requires_the_latest_typed_turn(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="coordinator", host_id="host", harness="codex", command="test"
    )
    registry.append_event(
        session_id="coordinator",
        event_id="input-1",
        event_type="user_input",
        payload={"turn_id": "turn-1"},
    )
    registry.append_event(
        session_id="coordinator",
        event_id="tool-auth",
        event_type="tool_result",
        payload={"failure_category": "authentication_required"},
    )
    assert (
        registry.coordinator_turn_failure_category("coordinator")
        == "authentication_required"
    )

    # A later turn makes the prior infrastructure failure ineligible. This
    # prevents recovery from rearming a session that has since received work.
    registry.append_event(
        session_id="coordinator",
        event_id="input-2",
        event_type="user_input",
        payload={"turn_id": "turn-2"},
    )
    assert registry.coordinator_turn_failure_category("coordinator") is None


@pytest.mark.parametrize(
    "response, expected",
    [
        ('{"error": "authentication required"}', True),
        (
            "HTTP/1.0 401 Unauthorized\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 37\r\n"
            "Cache-Control: no-store\r\n"
            "\r\n"
            '{"error": "authentication required"}\n',
            True,
        ),
        (
            "HTTP/1.0 403 Forbidden\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 37\r\n"
            "\r\n"
            '{"error": "authentication required"}\n',
            False,
        ),
        (
            "HTTP/1.0 401 Unauthorized\r\n"
            "Content-Type: text/plain\r\n"
            "Content-Length: 37\r\n"
            "\r\n"
            '{"error": "authentication required"}\n',
            False,
        ),
        (
            "HTTP/1.0 401 Unauthorized\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 1\r\n"
            "\r\n"
            '{"error": "authentication required"}\n',
            False,
        ),
        (
            "HTTP/1.0 401 Unauthorized\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 56\r\n"
            "\r\n"
            '{"error": "authentication required", "detail": "extra"}\n',
            False,
        ),
        ("tool failed: authentication required", False),
    ],
)
def test_owner_failure_category_accepts_only_exact_http_auth_response(
    tmp_path, response, expected
):
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="owner", host_id="host", harness="codex", command="test"
    )
    registry.append_event(
        session_id="owner",
        event_id="owner-input",
        event_type="user_input",
        payload={"turn_id": "owner-turn"},
        seq=1,
    )
    registry.append_event(
        session_id="owner",
        event_id="owner-response",
        event_type="tool_result",
        content_preview=response,
        seq=2,
    )

    assert registry.owner_turn_failure_category("owner", "owner-turn") == (
        "authentication_required" if expected else None
    )

    registry.append_event(
        session_id="owner",
        event_id="later-input",
        event_type="user_input",
        payload={"turn_id": "later-turn"},
        seq=3,
    )
    assert registry.owner_turn_failure_category("owner", "owner-turn") is None


def test_quarantine_protects_previously_acknowledged_events_from_retention(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="s", host_id="h", harness="claude", command="test"
    )
    registry.append_event(
        session_id="s",
        event_id="e",
        event_type="status",
        seq=1,
        payload={"type": "status"},
        normalized_source="structured",
    )
    registry.mark_events_reconciled(["e"])
    registry.quarantine_events(
        [{"event_id": "e", "session_id": "s"}], "session_owned_by_another_host"
    )
    assert (
        registry.prune_reconciled_events(
            now=datetime.now(timezone.utc) + timedelta(days=30)
        )
        == 0
    )
    assert [e.event_id for e in registry.list_events_after("s", 0)] == ["e"]
    assert registry.list_events_for_reconciliation() == []


def test_control_registry_adds_event_sequence_and_reconciliation_cursor_indexes(
    tmp_path,
):
    _, duckdb_path = _registry(tmp_path)
    with duckdb.connect(str(duckdb_path)) as con:
        indexes = {
            row[0]
            for row in con.execute(
                "SELECT index_name FROM duckdb_indexes() "
                "WHERE table_name = 'harness_events'"
            ).fetchall()
        }

    assert {
        "harness_events_session_seq_v2",
        "harness_events_reconciliation_cursor",
    }.issubset(indexes)
    assert "harness_events_session_seq" not in indexes
    assert "harness_events_reconciliation_pending" not in indexes


def test_control_registry_repairs_unsafe_reconciliation_index_idempotently(tmp_path):
    event_id = f"evt-{uuid4().hex}"
    _, duckdb_path = _registry(tmp_path)
    with duckdb.connect(str(duckdb_path)) as con:
        for index_name in (
            "harness_events_dedup_key",
            "harness_events_session_seq_v2",
            "harness_events_reconciliation_cursor",
        ):
            con.execute(f"DROP INDEX {index_name}")
        con.execute("ALTER TABLE harness_events DROP COLUMN dedup_key")
        con.execute(
            "CREATE INDEX harness_events_session_seq ON harness_events (session_id, seq)"
        )
        # Existing registries can have the DuckDB 1.5.5-corrupting index.
        con.execute(
            "CREATE INDEX harness_events_reconciliation_pending "
            "ON harness_events (reconcile_pending, created_at, event_id)"
        )
        con.execute(
            "INSERT INTO harness_events "
            "(event_id, session_id, event_type, payload_json, created_at, seq) "
            "VALUES (?, 'session-real-like', 'assistant_output', "
            '\'{"text": "reconcile me"}\', '
            "TIMESTAMP '2026-10-23 21:00:00', 42)",
            [event_id],
        )

        # Startup repair must be repeatable, preserve dedup/session sequence,
        # and make the reconciliation state transition safe again.
        bootstrap_harness_tables(con)
        bootstrap_harness_tables(con)
        con.execute(
            "UPDATE harness_events SET reconciled_at = now(), reconcile_pending = FALSE "
            "WHERE event_id = ?",
            [event_id],
        )
        con.execute("CHECKPOINT")

        columns = {
            row[1]
            for row in con.execute("PRAGMA table_info('harness_events')").fetchall()
        }
        indexes = {
            row[0]
            for row in con.execute(
                "SELECT index_name FROM duckdb_indexes() "
                "WHERE table_name = 'harness_events'"
            ).fetchall()
        }
        reconciliation_state = con.execute(
            "SELECT reconcile_pending, reconciled_at IS NOT NULL FROM harness_events "
            "WHERE event_id = ?",
            [event_id],
        ).fetchone()
    assert "dedup_key" in columns
    assert {
        "harness_events_dedup_key",
        "harness_events_session_seq_v2",
        "harness_events_reconciliation_cursor",
    }.issubset(indexes)
    assert "harness_events_session_seq" not in indexes
    assert "harness_events_reconciliation_pending" not in indexes
    assert reconciliation_state == (False, True)


def test_control_registry_rebuilds_event_indexes_for_legacy_dedup_column(tmp_path):
    _, duckdb_path = _registry(tmp_path)
    with duckdb.connect(str(duckdb_path)) as con:
        for index_name in (
            "harness_events_dedup_key",
            "harness_events_session_seq_v2",
            "harness_events_reconciliation_cursor",
        ):
            con.execute(f"DROP INDEX {index_name}")
        con.execute("ALTER TABLE harness_events DROP COLUMN dedup_key")
        con.execute(
            "CREATE INDEX harness_events_session_seq ON harness_events (session_id, seq)"
        )
        con.execute(
            "CREATE INDEX harness_events_reconciliation_pending "
            "ON harness_events (reconcile_pending, created_at, event_id)"
        )

        bootstrap_harness_tables(con)

        columns = {
            row[1]
            for row in con.execute("PRAGMA table_info('harness_events')").fetchall()
        }
        indexes = {
            row[0]
            for row in con.execute(
                "SELECT index_name FROM duckdb_indexes() "
                "WHERE table_name = 'harness_events'"
            ).fetchall()
        }
    assert "dedup_key" in columns
    assert {
        "harness_events_dedup_key",
        "harness_events_session_seq_v2",
        "harness_events_reconciliation_cursor",
    }.issubset(indexes)
    assert "harness_events_session_seq" not in indexes
    assert "harness_events_reconciliation_pending" not in indexes


def test_bootstrap_replaces_legacy_session_sequence_index_before_retention_delete(
    tmp_path,
):
    """A persisted legacy ART index must not survive the one-time repair."""
    registry, duckdb_path = _registry(tmp_path)
    for session_id in ("retention-a", "retention-b"):
        registry.create_session(
            host_id="host", harness="codex", command="test", session_id=session_id
        )

    with duckdb.connect(str(duckdb_path)) as con:
        con.execute("DROP INDEX harness_events_session_seq_v2")
        con.execute(
            "CREATE INDEX harness_events_session_seq ON harness_events (session_id, seq)"
        )
        con.execute("""
            INSERT INTO harness_events (
              event_id, session_id, event_type, payload_json, created_at, seq,
              reconciled_at, reconcile_pending
            ) VALUES
              ('retention-a-1', 'retention-a', 'status', '{}',
               TIMESTAMP '2026-01-01 00:00:00', 1,
               TIMESTAMP '2026-01-01 00:00:00', FALSE),
              ('retention-a-2', 'retention-a', 'status', '{}',
               TIMESTAMP '2026-01-01 00:01:00', 2,
               TIMESTAMP '2026-01-01 00:01:00', FALSE),
              ('retention-b-1', 'retention-b', 'status', '{}',
               TIMESTAMP '2026-01-01 00:02:00', 1,
               TIMESTAMP '2026-01-01 00:02:00', FALSE),
              ('retention-b-2', 'retention-b', 'status', '{}',
               TIMESTAMP '2026-01-01 00:03:00', 2,
               TIMESTAMP '2026-01-01 00:03:00', FALSE)
            """)

        # Existing registries repair once; the second bootstrap is a no-op.
        bootstrap_harness_tables(con)
        bootstrap_harness_tables(con)
        indexes = {
            row[0]
            for row in con.execute(
                "SELECT index_name FROM duckdb_indexes() "
                "WHERE table_name = 'harness_events'"
            ).fetchall()
        }

    assert "harness_events_session_seq" not in indexes
    assert {
        "harness_events_session_seq_v2",
        "harness_events_dedup_key",
        "harness_events_reconciliation_cursor",
    }.issubset(indexes)
    assert (
        registry.prune_reconciled_events(now=datetime(2026, 2, 1, tzinfo=timezone.utc))
        == 4
    )
    with duckdb.connect(str(duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM harness_events").fetchone() == (0,)
        con.execute("CHECKPOINT")


def test_reconciliation_pending_predicate_excludes_acknowledged_events(tmp_path):
    registry, duckdb_path = _registry(tmp_path)
    registry.create_session(
        host_id="host", harness="codex", command="test", session_id="session"
    )
    registry.append_event(
        session_id="session",
        event_id="pending",
        event_type="status",
        payload={"turn_complete": True},
        normalized_source="structured",
        seq=1,
    )
    registry.append_event(
        session_id="session",
        event_id="acknowledged",
        event_type="status",
        payload={"turn_complete": True},
        normalized_source="structured",
        seq=2,
    )
    with duckdb.connect(str(duckdb_path)) as con:
        con.execute(
            "UPDATE harness_events SET reconciled_at = now(), reconcile_pending = FALSE "
            "WHERE event_id = 'acknowledged'"
        )

    assert [event.event_id for event in registry.list_events_for_reconciliation()] == [
        "pending"
    ]


def test_reconciled_event_retention_keeps_recent_500_per_session(tmp_path):
    registry, duckdb_path = _registry(tmp_path)
    registry.create_session(
        host_id="host", harness="codex", command="test", session_id="session"
    )
    with duckdb.connect(str(duckdb_path)) as con:
        con.execute("""
            INSERT INTO harness_events (
              event_id, session_id, event_type, payload_json, created_at, seq, reconciled_at,
              reconcile_pending
            )
            SELECT 'event-' || i::VARCHAR, 'session', 'status', '{}',
                   now() - (i || ' minutes')::INTERVAL, i,
                   now() - (i || ' minutes')::INTERVAL, FALSE
              FROM range(502) AS events(i)
            """)

    assert registry.prune_reconciled_events() == 2
    with duckdb.connect(str(duckdb_path)) as con:
        assert (
            con.execute(
                "SELECT count(*) FROM harness_events WHERE session_id = 'session'"
            ).fetchone()[0]
            == 500
        )


def test_reconciled_retention_removes_legacy_host_outbox_copies(tmp_path):
    registry, duckdb_path = _registry(tmp_path)
    registry.create_session(
        host_id="host", harness="codex", command="test", session_id="session"
    )
    with duckdb.connect(str(duckdb_path)) as con:
        con.execute("""
            INSERT INTO harness_events (
              event_id, session_id, event_type, payload_json, created_at, reconciled_at,
              reconcile_pending
            ) VALUES ('expired', 'session', 'status', '{}', now() - INTERVAL 8 DAYS,
                      now() - INTERVAL 8 DAYS, FALSE)
            """)
        con.execute(
            "INSERT INTO harness_event_payloads (event_id, payload_json) VALUES ('expired', '{}')"
        )
        con.execute("INSERT INTO control_outbox_events (event_id) VALUES ('expired')")

    assert registry.prune_reconciled_events() == 1
    with duckdb.connect(str(duckdb_path)) as con:
        assert (
            con.execute("SELECT count(*) FROM harness_event_payloads").fetchone()[0]
            == 0
        )
        assert (
            con.execute("SELECT count(*) FROM control_outbox_events").fetchone()[0] == 0
        )


def test_host_registry_does_not_write_unconsumed_outbox_rows(tmp_path):
    lake_path = tmp_path / "host.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=lake_path)
    registry = HarnessRegistry(lake_path, write_outbox=False)
    registry.create_session(
        host_id="host", harness="codex", command="test", session_id="session"
    )
    registry.append_event(
        session_id="session",
        event_id="event",
        event_type="status",
        payload={"turn_complete": True},
        normalized_source="structured",
        seq=1,
    )

    with duckdb.connect(str(control_plane_path(lake_path))) as con:
        assert (
            con.execute("SELECT count(*) FROM harness_event_payloads").fetchone()[0]
            == 0
        )
        assert (
            con.execute("SELECT count(*) FROM control_outbox_events").fetchone()[0] == 0
        )


def test_unknown_session_retry_keeps_first_seen_timestamp(tmp_path):
    registry, duckdb_path = _registry(tmp_path)

    assert not registry.unknown_session_retry_expired(
        "nas", "missing", 100.0, max_entries=4096
    )
    assert registry.unknown_session_retry_expired(
        "nas", "missing", 100.0 + 24 * 60 * 60, max_entries=4096
    )

    with control_plane_connection(duckdb_path) as con:
        row = con.execute(
            "SELECT first_seen_at FROM harness_unknown_session_retries "
            "WHERE host_id = ? AND session_id = ?",
            ["nas", "missing"],
        ).fetchone()
    assert row == (100.0,)


def test_unknown_session_retry_handles_concurrent_first_observation(
    tmp_path, monkeypatch
):
    """A competing insert after our read must keep the other request's start."""
    from contextlib import contextmanager

    registry, _ = _registry(tmp_path)
    original_connect = registry._connect
    injected = False
    connection = None

    class Result:
        def __init__(self, cursor, *, inject=False):
            self._cursor = cursor
            self._inject = inject

        def fetchone(self):
            nonlocal injected

            row = self._cursor.fetchone()
            if self._inject and row is None and not injected:
                injected = True
                assert connection is not None
                connection.execute(
                    "INSERT INTO harness_unknown_session_retries "
                    "(host_id, session_id, first_seen_at) VALUES (?, ?, ?)",
                    ["nas", "missing", 100.0],
                )
            return row

    class Connection:
        def __init__(self, con):
            self._con = con

        def execute(self, sql, parameters=None):
            cursor = self._con.execute(sql, parameters)
            return Result(
                cursor,
                inject=(
                    "SELECT first_seen_at FROM harness_unknown_session_retries" in sql
                    and not injected
                ),
            )

    @contextmanager
    def racy_connect():
        nonlocal connection

        with original_connect() as con:
            connection = Connection(con)
            yield connection

    monkeypatch.setattr(registry, "_connect", racy_connect)

    assert registry.unknown_session_retry_expired(
        "nas", "missing", 100.0 + 24 * 60 * 60, max_entries=4096
    )


def test_bootstrap_adds_recap_reconcile_marker_to_existing_sessions(tmp_path):
    """Removing the additive marker migration breaks existing Drover databases."""
    duckdb_path = tmp_path / "pre-marker.duckdb"
    with duckdb.connect(str(duckdb_path)) as con:
        # Build the pre-marker store directly. Bootstrapping today's schema
        # first creates lifecycle foreign keys, so DuckDB correctly refuses
        # to reshape their parent table into this historical fixture.
        con.execute("""CREATE TABLE harness_sessions (
            session_id VARCHAR PRIMARY KEY,
            host_id VARCHAR NOT NULL,
            harness VARCHAR NOT NULL,
            repo_owner VARCHAR,
            repo_name VARCHAR,
            branch VARCHAR,
            cwd VARCHAR,
            command VARCHAR NOT NULL,
            status VARCHAR NOT NULL,
            started_at TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT now(),
            ended_at TIMESTAMP,
            last_error VARCHAR,
            summary_session_id VARCHAR
        )""")
        con.execute("""INSERT INTO harness_sessions
                 (session_id, host_id, harness, command, status)
               VALUES ('existing-session', 'nas', 'codex', 'codex', 'running')""")

        bootstrap_harness_tables(con)

        columns = {
            row[1]
            for row in con.execute("PRAGMA table_info('harness_sessions')").fetchall()
        }
        assert "recap_reconcile_needed" in columns
        assert "client_session_id" in columns
        assert con.execute(
            "SELECT recap_reconcile_needed FROM harness_sessions "
            "WHERE session_id = 'existing-session'"
        ).fetchone() == (False,)


def _model_catalog(
    host_id: str,
    harness: str,
    scope_id: str,
    *,
    discovered_at: str = "2026-08-14T12:00:00+00:00",
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "host_id": host_id,
        "harness": harness,
        "account_scope_id": scope_id,
        "harness_version": "1.2.3",
        "discovered_at": discovered_at,
        "stale": False,
        "stale_reason": None,
        "models": [
            {
                "id": f"{harness}-default",
                "display_name": f"{harness} default",
                "description": None,
                "is_default": True,
                "reasoning": None,
            }
        ],
    }


def test_bootstrap_adds_model_catalog_column_without_losing_hosts(tmp_path):
    duckdb_path = tmp_path / "pre-model-catalog.duckdb"
    with duckdb.connect(str(duckdb_path)) as con:
        bootstrap_harness_tables(con)
        con.execute("ALTER TABLE harness_hosts DROP COLUMN model_catalogs_json")
        con.execute("""INSERT INTO harness_hosts
                 (host_id, display_name, kind, status, capabilities_json)
               VALUES ('existing-host', 'Existing', 'macos', 'online', '{}')""")

        bootstrap_harness_tables(con)

        assert con.execute(
            "SELECT host_id, model_catalogs_json FROM harness_hosts"
        ).fetchall() == [("existing-host", "{}")]


def test_model_catalog_cache_is_scoped_and_keeps_latest_per_harness(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.register_host(host_id="mac-mini", display_name="Mac", kind="macos")
    codex_a = _model_catalog("mac-mini", "codex", "scope-a")
    codex_b = _model_catalog(
        "mac-mini",
        "codex",
        "scope-b",
        discovered_at="2026-08-14T12:01:00+00:00",
    )
    codex_c = _model_catalog(
        "mac-mini",
        "codex",
        "scope-c",
        discovered_at="2026-08-14T12:02:00+00:00",
    )
    claude = _model_catalog("mac-mini", "claude-code", "scope-claude")

    registry.save_model_catalog("mac-mini", "codex", "scope-a", codex_a)
    registry.save_model_catalog("mac-mini", "codex", "scope-b", codex_b)
    registry.save_model_catalog("mac-mini", "claude-code", "scope-claude", claude)
    registry.save_model_catalog("mac-mini", "codex", "scope-c", codex_c)

    codex_latest = registry.latest_model_catalog("mac-mini", "codex")
    assert codex_latest == codex_c
    assert registry.latest_model_catalog("mac-mini", "claude-code") == claude
    assert codex_latest is not codex_c
    assert codex_latest is not None
    codex_latest["host_id"] = "mutated"
    assert registry.latest_model_catalog("mac-mini", "codex") == codex_c
    with registry._connect() as con:
        stored = json.loads(
            con.execute(
                "SELECT model_catalogs_json FROM harness_hosts WHERE host_id = ?",
                ["mac-mini"],
            ).fetchone()[0]
        )
    assert list(stored["codex"]["scopes"]) == ["scope-b", "scope-c"]
    assert stored["codex"]["latest_scope_id"] == "scope-c"


def test_model_catalog_cache_rejects_invalid_or_unbounded_writes(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.register_host(host_id="mac-mini", display_name="Mac", kind="macos")
    valid = _model_catalog("mac-mini", "codex", "scope-a")

    with pytest.raises(ValueError, match="unknown harness host"):
        registry.save_model_catalog("missing", "codex", "scope-a", valid)
    with pytest.raises(ValueError, match="account scope"):
        registry.save_model_catalog("mac-mini", "codex", "scope-b", valid)
    with pytest.raises(ValueError, match="non-stale"):
        registry.save_model_catalog(
            "mac-mini",
            "codex",
            "scope-a",
            {**valid, "stale": True, "stale_reason": "offline"},
        )

    oversized = _model_catalog("mac-mini", "codex", "scope-large")
    oversized["models"] = [
        {
            "id": f"model-{index}",
            "display_name": f"Model {index}",
            "description": "x" * 2_048,
            "is_default": index == 0,
            "reasoning": None,
        }
        for index in range(256)
    ]
    with pytest.raises(ValueError, match="public 256 KiB wire limit"):
        registry.save_model_catalog("mac-mini", "codex", "scope-large", oversized)
    assert registry.latest_model_catalog("missing", "codex") is None
    assert registry.latest_model_catalog("mac-mini", "codex") is None


def test_latest_model_catalog_treats_malformed_storage_as_a_cache_miss(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.register_host(host_id="mac-mini", display_name="Mac", kind="macos")
    with registry._connect() as con:
        con.execute(
            "UPDATE harness_hosts SET model_catalogs_json = ? WHERE host_id = ?",
            ["not-json", "mac-mini"],
        )

    assert registry.latest_model_catalog("mac-mini", "codex") is None


def test_register_host_upserts_capabilities_and_heartbeat(tmp_path):
    registry, _ = _registry(tmp_path)

    first = registry.register_host(
        host_id="nas",
        display_name="NAS",
        kind="linux",
        local_url="http://192.168.1.70:7081",
        capabilities={"harnesses": ["shell"]},
    )
    second = registry.register_host(
        host_id="nas",
        display_name="NAS",
        kind="linux",
        local_url="http://192.168.1.70:7081",
        tailscale_url="http://100.64.0.10:7081",
        capabilities={"harnesses": ["shell", "codex"]},
    )

    hosts = registry.list_hosts()
    assert len(hosts) == 1
    assert first.host_id == second.host_id == "nas"
    assert second.status == "online"
    assert second.tailscale_url == "http://100.64.0.10:7081"
    assert second.capabilities == {"harnesses": ["shell", "codex"]}
    assert second.last_seen_at is not None


@pytest.mark.skipif(
    not hasattr(time, "tzset"), reason="requires process timezone control"
)
def test_register_host_keeps_duckdb_heartbeats_in_non_utc_local_time(
    tmp_path, monkeypatch
):
    """A DuckDB TIMESTAMP stays comparable to the process-local liveness clock."""
    previous_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        registry, _ = _registry(tmp_path)
        registry.register_host(host_id="local", display_name="Local", kind="mac")
        with registry._connect() as con:
            stored = con.execute(
                "SELECT last_seen_at FROM harness_hosts WHERE host_id = ?", ["local"]
            ).fetchone()[0]

        assert stored.tzinfo is None
        assert heartbeat_age_seconds(stored, now=datetime.now()) < 2
    finally:
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        time.tzset()


@pytest.mark.skipif(
    not hasattr(time, "tzset"), reason="requires process timezone control"
)
def test_register_host_binds_aware_utc_timestamps_for_postgres(tmp_path, monkeypatch):
    """A UTC PostgreSQL session must not reinterpret local wall time as UTC."""
    previous_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        registry = HarnessRegistry(tmp_path / "central.duckdb")
        executed: list[tuple[str, list[object]]] = []

        class _PostgresConnection:
            dialect = "postgres"

            def execute(self, sql, params):
                executed.append((sql, list(params)))
                return self

        connection = _PostgresConnection()

        @contextmanager
        def _postgres_connection():
            yield connection

        monkeypatch.setattr(registry, "_connect", _postgres_connection)
        monkeypatch.setattr(
            registry,
            "get_host",
            lambda _host_id: SimpleNamespace(retired_at=None),
        )

        registry.register_host(host_id="pg", display_name="Postgres", kind="linux")
        timestamps = executed[0][1][10:13]

        assert all(
            isinstance(stamp, datetime)
            and stamp.tzinfo is not None
            and stamp.utcoffset() == timedelta(0)
            for stamp in timestamps
        )
    finally:
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        time.tzset()


def test_register_host_persists_connection_kind(tmp_path):
    registry, _ = _registry(tmp_path)
    host = registry.register_host(
        host_id="work-laptop",
        display_name="Work Laptop",
        kind="mac",
        connection_kind="relay",
    )
    assert host.connection_kind == "relay"
    fetched = registry.get_host("work-laptop")
    assert fetched is not None and fetched.connection_kind == "relay"


def test_register_host_defaults_connection_kind_direct(tmp_path):
    registry, _ = _registry(tmp_path)
    host = registry.register_host(host_id="mini", display_name="Mac Mini", kind="mac")
    assert host.connection_kind == "direct"


def test_create_and_update_session_lifecycle(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.register_host(
        host_id="mac-mini",
        display_name="Mac Mini",
        kind="macos",
        capabilities={"harnesses": ["shell", "claude-code"]},
    )

    session = registry.create_session(
        session_id="harness-session-1",
        host_id="mac-mini",
        harness="shell",
        command="/bin/zsh",
        repo_owner="arniesaha",
        repo_name="nexus",
        branch="main",
        cwd="/Users/arnabmac/jenny/nexus",
        status="running",
        started_at=datetime(2026, 6, 21, 22, tzinfo=timezone.utc),
    )
    updated = registry.update_session_status(
        session.session_id,
        "ended",
        ended_at=datetime(2026, 6, 21, 23, tzinfo=timezone.utc),
        summary_session_id="summary-1",
    )

    assert updated.status == "ended"
    assert updated.summary_session_id == "summary-1"
    assert registry.get_session("harness-session-1") == updated
    assert registry.list_sessions(host_id="mac-mini", status="ended") == [updated]
    assert registry.list_sessions(status="running") == []


def test_latest_session_previews_falls_back_to_payload_text(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="harness-session-preview",
        host_id="mac-mini",
        harness="codex",
        command="codex",
    )
    registry.append_event(
        session_id="harness-session-preview",
        event_type="user_input",
        payload={"text": "Rework session cards for iPhone 17 Pro"},
        content_preview="",
    )

    previews = registry.latest_session_previews(["harness-session-preview"])

    assert previews == {
        "harness-session-preview": "Rework session cards for iPhone 17 Pro"
    }


def test_latest_session_previews_redacts_payload_fallback(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="harness-session-secret",
        host_id="mac-mini",
        harness="codex",
        command="codex",
    )
    registry.append_event(
        session_id="harness-session-secret",
        event_type="user_input",
        payload={
            "text": "curl -H 'Authorization: Bearer sk-secret' "
            "https://example.test?api_key=sk-query"
        },
        content_preview="",
    )

    preview = registry.latest_session_previews(["harness-session-secret"])[
        "harness-session-secret"
    ]

    assert "sk-secret" not in preview
    assert "sk-query" not in preview
    assert "<redacted>" in preview


def test_latest_session_previews_skips_traceback_payload_fallback(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="harness-session-traceback",
        host_id="mac-mini",
        harness="codex",
        command="codex",
    )
    registry.append_event(
        session_id="harness-session-traceback",
        event_type="user_input",
        content_preview="Summarize readable session cards",
        seq=1,
    )
    registry.append_event(
        session_id="harness-session-traceback",
        event_type="assistant_output",
        payload={"text": "Traceback (most recent call last):\napi_key=sk-secret"},
        content_preview="",
        seq=2,
    )

    previews = registry.latest_session_previews(["harness-session-traceback"])

    assert previews == {"harness-session-traceback": "Summarize readable session cards"}


def test_latest_session_previews_prefer_task_prompt_over_newer_assistant_text(
    tmp_path,
):
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="harness-session-task-title",
        host_id="mac-mini",
        harness="codex",
        command="codex",
    )
    registry.append_event(
        session_id="harness-session-task-title",
        event_type="user_input",
        content_preview="Fix the session screen sorting and titles",
        seq=1,
    )
    registry.append_event(
        session_id="harness-session-task-title",
        event_type="assistant_output",
        content_preview="I am checking the registry query now.",
        seq=2,
    )

    previews = registry.latest_session_previews(["harness-session-task-title"])

    assert previews == {
        "harness-session-task-title": "Fix the session screen sorting and titles"
    }


def test_append_events_in_order(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.register_host(
        host_id="gpu-pc",
        display_name="GPU PC",
        kind="linux",
        capabilities={"harnesses": ["shell", "agy"]},
    )
    registry.create_session(
        session_id="harness-session-2",
        host_id="gpu-pc",
        harness="shell",
        command="/bin/bash",
    )

    event = registry.append_event(
        session_id="harness-session-2",
        event_type="session.started",
        payload={"pid": 1234},
    )
    for seq, text in enumerate(["first", "second", "third"], start=1):
        registry.append_event(
            session_id="harness-session-2",
            event_type="terminal.output",
            payload={"text": text},
            seq=seq,
        )

    assert registry.list_events("harness-session-2")[0].payload == {"pid": 1234}
    assert event.event_type == "session.started"
    assert event.normalized_type == "status"
    assert event.normalized_source == "structured"
    assert event.content_preview == "session started"
    outputs = [
        e.payload["text"]
        for e in registry.list_events("harness-session-2")
        if e.event_type == "terminal.output"
    ]
    assert outputs == ["first", "second", "third"]


def test_structured_session_fields_roundtrip(tmp_path):
    registry, _ = _registry(tmp_path)
    session = registry.create_session(
        host_id="h1", harness="claude-code", command="claude -p", mode="structured"
    )
    assert session.mode == "structured"
    assert session.awaiting is None
    registry.update_session_activity(session.session_id, awaiting="approval")
    updated = registry.get_session(session.session_id)
    assert updated.awaiting == "approval"
    assert updated.last_activity is not None
    registry.update_session_activity(session.session_id, awaiting=None)
    assert registry.get_session(session.session_id).awaiting is None


def test_update_session_native_id_persists_provider_identity(tmp_path):
    registry, _ = _registry(tmp_path)
    session = registry.create_session(
        host_id="h1", harness="codex", command="codex", mode="structured"
    )

    registry.update_session_native_id(session.session_id, "provider-thread-1")

    updated = registry.get_session(session.session_id)
    assert updated is not None
    assert updated.native_session_id == "provider-thread-1"


def test_default_mode_is_pty(tmp_path):
    registry, _ = _registry(tmp_path)
    session = registry.create_session(host_id="h1", harness="shell", command="/bin/sh")
    assert session.mode == "pty"
    assert session.last_activity is None


def test_create_session_defaults_started_at(tmp_path):
    registry, _ = _registry(tmp_path)
    session = registry.create_session(host_id="h1", harness="codex", command="codex")
    assert session.started_at is not None


def test_event_seq_ordering(tmp_path):
    registry, _ = _registry(tmp_path)
    session = registry.create_session(host_id="h1", harness="claude-code", command="c")
    sid = session.session_id
    assert registry.max_event_seq(sid) == 0
    for seq in (1, 2, 3):
        registry.append_event(
            session_id=sid,
            event_type="assistant_output",
            payload={"seq": seq},
            seq=seq,
        )
    assert registry.max_event_seq(sid) == 3
    tail = registry.list_events_after(sid, 1)
    assert [event.seq for event in tail] == [2, 3]
    # events without seq (PTY mirror path) are excluded from seq listings
    registry.append_event(session_id=sid, event_type="terminal.output", payload={})
    assert [e.seq for e in registry.list_events_after(sid, 0)] == [1, 2, 3]


def _seed_event_page(registry: HarnessRegistry, session_id: str, count: int) -> None:
    registry.create_session(
        session_id=session_id,
        host_id="h1",
        harness="claude-code",
        command="claude",
    )
    for seq in range(1, count + 1):
        registry.append_event(
            session_id=session_id,
            event_type="assistant_output",
            payload={"text": f"message {seq}"},
            seq=seq,
        )


def test_event_page_reads_forward_with_fixed_snapshot_bound(tmp_path):
    registry, _ = _registry(tmp_path)
    _seed_event_page(registry, "paged-forward", 7)

    first = registry.list_event_page(
        "paged-forward", after_seq=0, through_seq=5, limit=2
    )
    second = registry.list_event_page(
        "paged-forward", after_seq=2, through_seq=5, limit=2
    )
    final = registry.list_event_page(
        "paged-forward", after_seq=4, through_seq=5, limit=2
    )

    assert [event.seq for event in first.events] == [1, 2]
    assert (first.page_min_seq, first.page_max_seq, first.max_seq) == (1, 2, 5)
    assert first.has_older is False
    assert first.has_newer is True
    assert [event.seq for event in second.events] == [3, 4]
    assert second.has_older is True
    assert second.has_newer is True
    assert [event.seq for event in final.events] == [5]
    assert final.has_newer is False


def test_event_page_reads_newest_tail_and_older_pages(tmp_path):
    registry, _ = _registry(tmp_path)
    _seed_event_page(registry, "paged-backward", 7)

    tail = registry.list_event_page("paged-backward", limit=3)
    older = registry.list_event_page("paged-backward", before_seq=5, limit=2)
    beginning = registry.list_event_page("paged-backward", before_seq=1, limit=2)

    assert [event.seq for event in tail.events] == [5, 6, 7]
    assert (tail.page_min_seq, tail.page_max_seq, tail.max_seq) == (5, 7, 7)
    assert tail.has_older is True
    assert tail.has_newer is False
    assert [event.seq for event in older.events] == [3, 4]
    assert older.has_older is True
    assert older.has_newer is True
    assert beginning.events == []
    assert beginning.page_min_seq is None
    assert beginning.page_max_seq is None
    assert beginning.max_seq == 7
    assert beginning.has_older is False
    assert beginning.has_newer is True


def test_event_page_empty_session_has_empty_metadata(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="paged-empty", host_id="h1", harness="codex", command="codex"
    )

    page = registry.list_event_page("paged-empty", limit=200)

    assert page.events == []
    assert page.page_min_seq is None
    assert page.page_max_seq is None
    assert page.max_seq == 0
    assert page.has_older is False
    assert page.has_newer is False


def test_event_page_ignores_concurrent_append_after_fixed_bound(tmp_path):
    registry, _ = _registry(tmp_path)
    _seed_event_page(registry, "paged-race", 7)
    first = registry.list_event_page("paged-race", after_seq=0, through_seq=7, limit=4)
    registry.append_event(
        session_id="paged-race",
        event_type="assistant_output",
        payload={"text": "message 8"},
        seq=8,
    )

    second = registry.list_event_page(
        "paged-race", after_seq=4, through_seq=first.max_seq, limit=4
    )

    assert [event.seq for event in second.events] == [5, 6, 7]
    assert second.max_seq == 7
    assert second.has_newer is False


def test_append_event_stores_queryable_normalized_terminal_metadata(tmp_path):
    registry, duckdb_path = _registry(tmp_path)
    registry.register_host(
        host_id="nas",
        display_name="NAS",
        kind="linux",
        capabilities={"harnesses": ["shell"]},
    )
    registry.create_session(
        session_id="harness-session-normalized",
        host_id="nas",
        harness="shell",
        command="/bin/sh",
    )

    event = registry.append_event(
        session_id="harness-session-normalized",
        event_type="terminal.input",
        harness="shell",
        payload={"text": "ls -la\n", "byte_count": 7},
    )

    assert event.normalized_type == "command"
    assert event.normalized_source == "inferred_terminal"
    assert event.content_preview == "ls -la"
    with duckdb.connect(str(duckdb_path)) as con:
        rows = con.execute(
            """
            SELECT event_type, normalized_type, normalized_source, content_preview
            FROM harness_events
            WHERE session_id = ?
            """,
            ["harness-session-normalized"],
        ).fetchall()
    assert rows == [("terminal.input", "command", "inferred_terminal", "ls -la")]


def test_concurrent_writes_across_registry_instances_are_serialized(tmp_path):
    """Regression test: DuckDB raises "Unique file handle conflict" when two
    threads call duckdb.connect() on the same file at nearly the same
    instant. HarnessRegistry._connect() must serialize the whole
    connect->use->close window per resolved db path -- across INSTANCES too,
    since central builds a fresh HarnessRegistry per request. Before the
    fix, this test failed intermittently with BinderException.
    """
    import threading

    _, duckdb_path = _registry(tmp_path)
    # Two separate instances pointing at the same file, exercised from many
    # threads: per-instance locking would not be enough here.
    registries = [HarnessRegistry(duckdb_path), HarnessRegistry(duckdb_path)]
    for index, registry in enumerate(registries):
        registry.create_session(
            session_id=f"harness-conc-{index}",
            host_id="nas",
            harness="shell",
            command="/bin/sh",
        )

    barrier = threading.Barrier(4)
    errors: list[Exception] = []

    def hammer(registry: HarnessRegistry, session_id: str) -> None:
        try:
            barrier.wait(timeout=5)
            for seq in range(1, 26):
                registry.append_event(
                    session_id=session_id,
                    event_type="assistant_output",
                    payload={"text": f"{session_id}-{seq}"},
                    seq=seq,
                )
                registry.update_session_activity(session_id, awaiting=None)
        except Exception as exc:  # noqa: BLE001 - surfaced via errors list
            errors.append(exc)

    threads = [
        threading.Thread(
            target=hammer, args=(registries[i % 2], f"harness-conc-{i % 2}")
        )
        for i in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    for index in range(2):
        events = registries[index].list_events_after(f"harness-conc-{index}", 0)
        # Two threads per session each wrote seqs 1..25; the second thread's
        # duplicate-seq rows still land (no unique constraint) -- the point
        # here is purely that no connect ever raised.
        assert len(events) == 50


def _session_for_events(tmp_path):
    registry, duckdb_path = _registry(tmp_path)
    registry.register_host(host_id="laptop", display_name="Laptop", kind="mac")
    registry.create_session(
        session_id="s1",
        host_id="laptop",
        harness="shell",
        command="/bin/sh",
        status="running",
    )
    return registry, duckdb_path


def _record(event_id, **overrides):
    record = {
        "event_id": event_id,
        "session_id": "s1",
        "event_type": "terminal.output",
        "payload": {"data": event_id},
        "normalized_type": None,
        "normalized_source": None,
        "content_preview": None,
        "created_at": None,
    }
    record.update(overrides)
    return record


def _structured_registry(path, *, harness="codex"):
    """A structured session on the PostgreSQL control store.

    Live recaps are derived memory (#480): their ``recap_session`` jobs live in
    the PostgreSQL job ledger, so enqueue behaviour is only observable there.
    """
    registry = HarnessRegistry(path)
    registry.create_session(
        session_id="s1",
        host_id="laptop",
        harness=harness,
        command=harness,
        mode="structured",
    )
    return registry, path


def _recap_job(path, session_id):
    """The live recap job's source sequence, as a 1-tuple, or None."""
    with control_plane_connection(path) as con:
        row = con.execute(
            """SELECT source_version FROM pipeline_jobs
                WHERE job_kind = 'recap_session' AND subject_key = ?
                  AND status IN ('pending', 'running', 'retry_wait')""",
            [session_id],
        ).fetchone()
    return (int(row[0]),) if row is not None else None


def test_structured_turn_complete_enqueues_live_recap(pg_control_path):
    """A missing structured-completion enqueue would leave live recaps stale."""
    registry, path = _structured_registry(pg_control_path)

    registry.append_event(
        session_id="s1",
        event_type="status",
        payload={"turn_complete": True},
        seq=12,
    )

    assert _recap_job(path, "s1") == (12,)


def test_out_of_order_completion_does_not_move_the_recap_backwards(pg_control_path):
    """A late older completion must not retarget the waiting job to its seq."""
    registry, path = _structured_registry(pg_control_path)
    for seq in (12, 9):
        registry.append_event(
            session_id="s1",
            event_type="status",
            payload={"turn_complete": True},
            seq=seq,
        )

    assert _recap_job(path, "s1") == (12,)


def test_structured_completion_insert_rolls_back_when_enqueue_fails(
    pg_control_path, monkeypatch
):
    """A queue failure must not persist an unqueued completion event."""
    registry, path = _structured_registry(pg_control_path)

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(registry_module, "enqueue_live_recap", unavailable)

    with pytest.raises(RuntimeError, match="queue unavailable"):
        registry.append_event(
            session_id="s1",
            event_type="status",
            payload={"turn_complete": True},
            seq=12,
        )

    assert registry.list_events("s1") == []
    assert _recap_job(path, "s1") is None


def test_terminal_and_noncompletion_events_do_not_enqueue_live_recap(pg_control_path):
    """Terminal activity and partial structured output are not recap boundaries."""
    registry, path = _structured_registry(pg_control_path)
    registry.create_session(
        session_id="term",
        host_id="laptop",
        harness="shell",
        command="/bin/sh",
        status="running",
    )
    registry.append_event(
        session_id="term",
        event_type="status",
        payload={"turn_complete": True},
        seq=12,
    )
    registry.append_event(
        session_id="s1",
        event_type="assistant_output",
        payload={"text": "Still working."},
        seq=12,
    )

    assert _recap_job(path, "term") is None
    assert _recap_job(path, "s1") is None


def test_duckdb_control_plane_completion_appends_without_a_recap(tmp_path):
    """Without PostgreSQL live recaps are unavailable; the event still lands."""
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="s1",
        host_id="laptop",
        harness="codex",
        command="codex",
        mode="structured",
    )

    registry.append_event(
        session_id="s1",
        event_type="status",
        payload={"turn_complete": True},
        seq=12,
    )

    assert [event.seq for event in registry.list_events("s1")] == [12]
    assert registry.latest_live_recaps(["s1"]) == {}
    assert registry.reconcile_orphan_completions() == 0


def test_batch_mirror_preserves_sequence_and_enqueues_live_recap(pg_control_path):
    """The mirrored wire envelope must enqueue at the preserved host sequence."""
    registry, path = _structured_registry(pg_control_path)

    inserted = registry.append_events_if_new(
        [
            {
                "event_id": "e12",
                "session_id": "s1",
                "event_type": "status",
                "payload": {
                    "event_id": "e12",
                    "session_id": "s1",
                    "seq": 12,
                    "type": "status",
                    "payload": {"turn_complete": True},
                },
                "seq": 12,
            }
        ]
    )

    assert inserted == 1
    assert registry.get_event("e12").seq == 12
    assert _recap_job(path, "s1") == (12,)


def test_orphan_completion_is_enqueued_when_its_session_arrives(pg_control_path):
    """A completion stored before its session row is recovered on creation."""
    registry = HarnessRegistry(pg_control_path)
    registry.append_event(
        event_id="e12",
        session_id="s1",
        event_type="status",
        payload={"type": "status", "payload": {"turn_complete": True}},
        seq=12,
    )
    assert _recap_job(pg_control_path, "s1") is None

    registry.create_session(
        session_id="s1",
        host_id="laptop",
        harness="codex",
        command="codex",
        mode="structured",
    )

    assert _recap_job(pg_control_path, "s1") == (12,)


def test_session_materialization_survives_when_orphan_recap_enqueue_fails(
    pg_control_path, monkeypatch
):
    """A derived recap queue failure must not roll back the core session row."""
    registry = HarnessRegistry(pg_control_path)
    registry.append_event(
        event_id="e12",
        session_id="s1",
        event_type="status",
        payload={"type": "status", "payload": {"turn_complete": True}},
        seq=12,
    )

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(registry_module, "enqueue_live_recap", unavailable)

    with pytest.raises(RuntimeError, match="queue unavailable"):
        registry.create_session(
            session_id="s1",
            host_id="laptop",
            harness="codex",
            command="codex",
            mode="structured",
        )

    assert registry.get_session("s1") is not None
    assert registry.get_event("e12") is not None
    assert _recap_job(pg_control_path, "s1") is None

    # The session kept its reconcile marker; the worker's poll recovers it.
    monkeypatch.undo()
    assert registry.reconcile_orphan_completions() == 1
    assert _recap_job(pg_control_path, "s1") == (12,)


def test_append_events_if_new_writes_a_batch_in_one_window(tmp_path):
    """The terminal mirror's write path: many events, one connection."""
    registry, _ = _session_for_events(tmp_path)
    records = [_record(f"evt-{index}") for index in range(20)]

    connects = {"count": 0}
    real_connect = HarnessRegistry._connect

    def counting_connect(self):
        connects["count"] += 1
        return real_connect(self)

    HarnessRegistry._connect = counting_connect
    try:
        written = registry.append_events_if_new(records)
    finally:
        HarnessRegistry._connect = real_connect

    assert written == 20
    assert connects["count"] == 1, "batched write still opened one connection each"
    assert len(registry.list_events("s1")) == 20


def test_append_events_if_new_skips_ids_already_stored(tmp_path):
    """Idempotency by event_id is what makes replaying a stream safe."""
    registry, _ = _session_for_events(tmp_path)
    assert registry.append_events_if_new([_record("evt-a"), _record("evt-b")]) == 2
    # Same batch again, plus one genuinely new event.
    written = registry.append_events_if_new(
        [_record("evt-a"), _record("evt-b"), _record("evt-c")]
    )
    assert written == 1
    assert {event.event_id for event in registry.list_events("s1")} == {
        "evt-a",
        "evt-b",
        "evt-c",
    }


def test_append_events_if_new_dedupes_within_one_batch(tmp_path):
    """A burst can carry the same event twice; the insert must not."""
    registry, _ = _session_for_events(tmp_path)
    written = registry.append_events_if_new(
        [_record("evt-dup"), _record("evt-dup"), _record("evt-other")]
    )
    assert written == 2
    assert len(registry.list_events("s1")) == 2


def test_append_events_if_new_ignores_records_without_an_id(tmp_path):
    registry, _ = _session_for_events(tmp_path)
    assert registry.append_events_if_new([]) == 0
    assert registry.append_events_if_new([_record(""), _record("  ")]) == 0
    assert registry.list_events("s1") == []


def test_create_session_persists_permission_mode(tmp_path):
    registry, _ = _registry(tmp_path)
    session = registry.create_session(
        host_id="h1",
        harness="claude-code",
        command="claude",
        mode="structured",
        permission_mode="auto",
    )
    fetched = registry.get_session(session.session_id)
    assert fetched is not None
    assert fetched.permission_mode == "auto"


def test_create_session_permission_mode_defaults_to_none(tmp_path):
    registry, _ = _registry(tmp_path)
    session = registry.create_session(host_id="h1", harness="shell", command="sh")
    fetched = registry.get_session(session.session_id)
    assert fetched.permission_mode is None


def test_transcript_text_rebuilds_structured_session_from_events(tmp_path):
    """Structured sessions never write transcript chunks.

    Reading chunks alone handed every structured handoff an empty transcript,
    so the continuation started with no conversation context at all.
    """
    registry, _ = _registry(tmp_path)
    session = registry.create_session(
        host_id="h1", harness="claude-code", command="claude", mode="structured"
    )
    for seq, (event_type, text) in enumerate(
        [
            ("user_input", "add retries"),
            ("assistant_output", "on it"),
            ("tool_action", "Edit(main.py)"),
            ("tool_result", "1 file changed"),
        ],
        start=1,
    ):
        registry.append_event(
            session_id=session.session_id,
            event_type=event_type,
            payload={"text": text},
            seq=seq,
        )

    transcript = registry.transcript_text(session.session_id)
    assert transcript.splitlines() == [
        "[user] add retries",
        "[assistant] on it",
        "[tool] Edit(main.py)",
        "[tool-result] 1 file changed",
    ]


def test_transcript_text_is_empty_when_session_has_no_content(tmp_path):
    registry, _ = _registry(tmp_path)
    session = registry.create_session(host_id="h1", harness="shell", command="sh")
    registry.append_event(
        session_id=session.session_id, event_type="session.started", payload={}
    )

    assert registry.transcript_text(session.session_id) == ""


def test_bootstrap_drops_legacy_transcript_chunk_table(tmp_path):
    """The chunk table duplicated terminal.output events; bootstrap removes it."""
    from drover.server.harness.schema import bootstrap_harness_tables

    _, duckdb_path = _registry(tmp_path)
    with duckdb.connect(str(duckdb_path)) as con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS harness_transcript_chunks ("
            "chunk_id VARCHAR PRIMARY KEY, session_id VARCHAR)"
        )

    with duckdb.connect(str(duckdb_path)) as con:
        bootstrap_harness_tables(con)
        tables = {
            row[0]
            for row in con.execute(
                "SELECT table_name FROM information_schema.tables"
            ).fetchall()
        }

    assert "harness_transcript_chunks" not in tables
    assert {"harness_hosts", "harness_sessions", "harness_events"}.issubset(tables)


def test_bootstrap_sequences_all_null_legacy_events_deterministically(tmp_path):
    _, duckdb_path = _registry(tmp_path)
    with duckdb.connect(str(duckdb_path)) as con:
        con.execute("UPDATE harness_events SET seq=NULL")
        con.executemany(
            "INSERT INTO harness_events(event_id,session_id,event_type,payload_json,created_at,seq) VALUES (?,?,?,?,?,NULL)",
            [
                (
                    "event-b",
                    "legacy",
                    "assistant_output",
                    '{"text":"unchanged-b"}',
                    "2026-06-01 10:00:00",
                ),
                (
                    "event-a",
                    "legacy",
                    "user_input",
                    '{"text":"unchanged-a"}',
                    "2026-06-01 10:00:00",
                ),
            ],
        )
        report = migrate_legacy_harness_event_sequences(con)
        rows = con.execute(
            "SELECT event_id,seq,payload_json FROM harness_events "
            "WHERE session_id='legacy' ORDER BY seq"
        ).fetchall()

    assert rows == [
        ("event-a", 1, '{"text":"unchanged-a"}'),
        ("event-b", 2, '{"text":"unchanged-b"}'),
    ]
    assert report.migrated_sessions == 1
    assert report.migrated_events == 2


def test_migration_refuses_mixed_sequence_session_without_mutation(tmp_path):
    _, duckdb_path = _registry(tmp_path)
    with duckdb.connect(str(duckdb_path)) as con:
        con.executemany(
            "INSERT INTO harness_events(event_id,session_id,event_type,payload_json,created_at,seq) VALUES (?,?,?,?,?,?)",
            [
                ("event-1", "mixed", "user_input", "{}", "2026-06-01", 1),
                ("event-2", "mixed", "assistant_output", "{}", "2026-06-02", None),
            ],
        )
        report = migrate_legacy_harness_event_sequences(con)
        rows = con.execute(
            "SELECT event_id,seq FROM harness_events "
            "WHERE session_id='mixed' ORDER BY event_id"
        ).fetchall()

    assert report.mixed_sessions == ("mixed",)
    assert report.migrated_sessions == 0
    assert report.migrated_events == 0
    assert rows == [("event-1", 1), ("event-2", None)]


def test_migration_is_idempotent(tmp_path):
    _, duckdb_path = _registry(tmp_path)
    with duckdb.connect(str(duckdb_path)) as con:
        con.execute(
            "INSERT INTO harness_events(event_id,session_id,event_type,payload_json,created_at,seq) "
            "VALUES ('event-1','legacy','user_input','{}','2026-06-01',NULL)"
        )
        first = migrate_legacy_harness_event_sequences(con)
        second = migrate_legacy_harness_event_sequences(con)
        rows = con.execute(
            "SELECT event_id,seq FROM harness_events WHERE session_id='legacy'"
        ).fetchall()

    assert first.migrated_sessions == 1
    assert first.migrated_events == 1
    assert second.migrated_sessions == 0
    assert second.migrated_events == 0
    assert second.mixed_sessions == ()
    assert rows == [("event-1", 1)]


def _session(reg, host_id, *, status, minutes_ago):
    """Create a session and force its status and recency."""
    s = reg.create_session(host_id=host_id, harness="claude-code", command="x")
    when = datetime(2026, 8, 11, 12, 0, tzinfo=timezone.utc) - timedelta(
        minutes=minutes_ago
    )
    # `control_plane_path`, not `duckdb_path`: the registry's tables live in
    # the control-plane store since #95.
    with duckdb.connect(str(reg.control_plane_path)) as con:
        con.execute(
            "UPDATE harness_sessions SET status = ?, updated_at = ? WHERE session_id = ?",
            [status, when, s.session_id],
        )
    return s.session_id


def test_list_sessions_caps_archived_but_never_hides_a_live_one(tmp_path):
    """The fleet payload grew without bound: 115 of 120 sessions were terminated.

    Capping archived sessions keeps the poll payload small, but a live session
    must never be dropped to make room -- being unable to see a running
    session is a far worse failure than a long list.
    """
    reg, _ = _registry(tmp_path)
    reg.register_host(host_id="h1", display_name="H1", kind="macos")

    archived = [
        _session(reg, "h1", status="terminated", minutes_ago=i) for i in range(10)
    ]
    live = [
        _session(reg, "h1", status="running", minutes_ago=500),
        _session(reg, "h1", status="created", minutes_ago=600),
    ]

    got = reg.list_sessions(archived_limit=3)
    ids = [s.session_id for s in got]

    # Every live session survives, however stale it looks.
    for sid in live:
        assert sid in ids, "a live session was dropped by the archived cap"

    kept_archived = [sid for sid in ids if sid in archived]
    assert len(kept_archived) == 3
    # The three most recently updated archived sessions, not an arbitrary three.
    assert kept_archived == archived[:3]


def test_list_sessions_without_a_limit_returns_everything(tmp_path):
    reg, _ = _registry(tmp_path)
    reg.register_host(host_id="h1", display_name="H1", kind="macos")
    for i in range(5):
        _session(reg, "h1", status="terminated", minutes_ago=i)

    assert len(reg.list_sessions()) == 5
    assert len(reg.list_sessions(archived_limit=None)) == 5


def test_list_sessions_treats_an_unknown_status_as_live(tmp_path):
    """An unrecognised status must not be capped away.

    Statuses are written in several places; if a new one appears, hiding it
    silently would make a real session invisible. Unknown means live here.
    """
    reg, _ = _registry(tmp_path)
    reg.register_host(host_id="h1", display_name="H1", kind="macos")
    for i in range(4):
        _session(reg, "h1", status="terminated", minutes_ago=i)
    odd = _session(reg, "h1", status="quiesced", minutes_ago=999)

    ids = [s.session_id for s in reg.list_sessions(archived_limit=1)]
    assert odd in ids


def test_list_sessions_archived_mode_and_cursor_only_narrow_history(tmp_path):
    """drover#224: harnessd pages finished structured rows behind a cursor.

    Neither the mode filter nor the cursor may touch a live row, whatever its
    mode or age -- each page of history still carries every live session.
    """
    reg, _ = _registry(tmp_path)
    reg.register_host(host_id="h1", display_name="H1", kind="macos")
    structured = []
    for i in range(6):
        sid = _session(reg, "h1", status="terminated", minutes_ago=i)
        with duckdb.connect(str(reg.control_plane_path)) as con:
            con.execute(
                "UPDATE harness_sessions SET mode = 'structured' WHERE session_id = ?",
                [sid],
            )
        structured.append(sid)
    pty_done = _session(reg, "h1", status="completed", minutes_ago=0)
    live_pty = _session(reg, "h1", status="running", minutes_ago=900)

    def page(after=None):
        rows = reg.list_sessions(
            archived_limit=2, archived_mode="structured", archived_after=after
        )
        return rows, [s.session_id for s in rows]

    rows, ids = page()
    assert pty_done not in ids
    assert live_pty in ids
    assert [sid for sid in ids if sid in structured] == structured[:2]

    last = next(s for s in rows if s.session_id == structured[1])
    rows, ids = page((last.updated_at, last.session_id))
    assert live_pty in ids
    assert [sid for sid in ids if sid in structured] == structured[2:4]


def test_list_sessions_cursor_breaks_updated_at_ties_by_session_id(tmp_path):
    reg, _ = _registry(tmp_path)
    reg.register_host(host_id="h1", display_name="H1", kind="macos")
    tied = sorted(
        _session(reg, "h1", status="terminated", minutes_ago=5) for _ in range(3)
    )

    first = reg.list_sessions(archived_limit=1)
    assert [s.session_id for s in first] == tied[:1]
    rest = reg.list_sessions(
        archived_limit=5,
        archived_after=(first[0].updated_at, first[0].session_id),
    )
    assert [s.session_id for s in rest] == tied[1:]


# -- a mirrored event arriving twice ---------------------------------------
#
# The host daemon retains undelivered event batches and re-offers them (#101),
# so an event whose delivery succeeded but whose acknowledgement was lost
# arrives again carrying the same event_id. The hub's mirror path guards with
# `if registry.get_event(event_id) is not None: continue`, which is a
# check-then-act: two deliveries in flight together both find nothing and both
# insert. That produced 195 `Duplicate key "event_id: ..."` tracebacks in one
# server log, each one an event the hub already had.


def test_appending_a_mirrored_event_twice_is_a_no_op(tmp_path):
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="harness-session-mirror",
        host_id="mac-mini",
        harness="agy",
        command="agy",
    )
    first = registry.append_event(
        session_id="harness-session-mirror",
        event_type="assistant_output",
        payload={"text": "hello"},
        event_id="harness-event-fixed",
        seq=1,
    )

    second = registry.append_event(
        session_id="harness-session-mirror",
        event_type="assistant_output",
        payload={"text": "hello"},
        event_id="harness-event-fixed",
        seq=1,
    )

    assert second is not None
    assert second.event_id == first.event_id
    events = registry.list_events("harness-session-mirror")
    assert len(events) == 1, f"one event, redelivered; got {len(events)}"


def test_a_redelivered_event_does_not_overwrite_what_was_stored(tmp_path):
    """Re-delivery is a no-op, not a last-writer-wins update.

    The retained copy on the host is the same event, but nothing guarantees a
    replay carries identical derived fields, and the hub's copy is the one the
    app has already read.
    """

    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="harness-session-mirror-2",
        host_id="mac-mini",
        harness="agy",
        command="agy",
    )
    registry.append_event(
        session_id="harness-session-mirror-2",
        event_type="assistant_output",
        payload={"text": "original"},
        event_id="harness-event-stable",
        seq=1,
    )

    registry.append_event(
        session_id="harness-session-mirror-2",
        event_type="assistant_output",
        payload={"text": "replayed"},
        event_id="harness-event-stable",
        seq=1,
    )

    stored = registry.get_event("harness-event-stable")
    assert stored.payload["text"] == "original"


def test_ingest_structured_events_mixed_aware_and_naive_timestamps(tmp_path):
    registry, db_path = _registry(tmp_path)
    registry.register_host(host_id="mac-mini", display_name="Mac mini", kind="macos")
    session = registry.create_session(
        session_id="session-tz-mix",
        host_id="mac-mini",
        harness="claude-code",
        command="claude",
        mode="structured",
    )

    t0_naive = datetime(2026, 8, 16, 10, 0, 0)
    # Aware +02:00 at 12:30 is 10:30 UTC
    t1_aware_non_utc = datetime(
        2026, 8, 16, 12, 30, 0, tzinfo=timezone(timedelta(hours=2))
    )
    # Aware UTC at 11:00 UTC
    t2_aware_utc = datetime(2026, 8, 16, 11, 0, 0, tzinfo=timezone.utc)

    # Ingest a batch containing mixed naive and aware timestamps in the SAME call
    count = registry.ingest_structured_events(
        [
            {
                "event_id": "ev-1",
                "session_id": session.session_id,
                "event_type": "user_input",
                "payload": {"text": "hello"},
                "seq": 1,
                "created_at": t0_naive,
            },
            {
                "event_id": "ev-2",
                "session_id": session.session_id,
                "event_type": "assistant_output",
                "payload": {"text": "mid response"},
                "seq": 2,
                "created_at": t1_aware_non_utc,
            },
            {
                "event_id": "ev-3",
                "session_id": session.session_id,
                "event_type": "status",
                "payload": {"turn_complete": True},
                "seq": 3,
                "created_at": t2_aware_utc,
            },
        ]
    )
    assert count == 3

    # Absolute reference, not a round-trip. Reading back with the same helper
    # that wrote would still pass if both were wrong by the same offset, so
    # assert the raw wall-clock the DuckDB TIMESTAMP column actually holds.
    # Aware datetimes are stored as *process-local* wall time with the offset
    # dropped; naive inbound values mean UTC and are converted the same way.
    def _expected_column_value(instant: datetime) -> datetime:
        return instant.astimezone().replace(tzinfo=None)

    expected_utc = {
        "ev-1": t0_naive.replace(tzinfo=timezone.utc),  # naive inbound == UTC
        "ev-2": datetime(2026, 8, 16, 10, 30, 0, tzinfo=timezone.utc),
        "ev-3": t2_aware_utc,
    }
    with duckdb.connect(str(db_path)) as con:
        stored = dict(
            con.execute(
                "SELECT event_id, created_at FROM harness_events "
                "WHERE session_id = ? ORDER BY seq",
                [session.session_id],
            ).fetchall()
        )
    assert stored == {
        event_id: _expected_column_value(instant)
        for event_id, instant in expected_utc.items()
    }

    # Check that session projection updated properly
    s = registry.get_session(session.session_id)
    assert s is not None
    # last_activity should resolve to the correct UTC instant of t2 (11:00:00 UTC)
    assert registry_module._db_timestamp_to_utc(s.last_activity) == t2_aware_utc
    # ...and the client-facing contract (metrics._wire_datetime) must agree.
    assert _wire_datetime(s.last_activity) == t2_aware_utc.isoformat()

    # Replay all events - must be idempotent and not fail
    replay_count = registry.ingest_structured_events(
        [
            {
                "event_id": "ev-1",
                "session_id": session.session_id,
                "event_type": "user_input",
                "payload": {"text": "hello"},
                "seq": 1,
                "created_at": t0_naive,
            },
            {
                "event_id": "ev-2",
                "session_id": session.session_id,
                "event_type": "assistant_output",
                "payload": {"text": "mid response"},
                "seq": 2,
                "created_at": t1_aware_non_utc,
            },
            {
                "event_id": "ev-3",
                "session_id": session.session_id,
                "event_type": "status",
                "payload": {"turn_complete": True},
                "seq": 3,
                "created_at": t2_aware_utc,
            },
        ]
    )
    assert replay_count == 0

    # Also test an interior gap rebuild scenario: an event arriving with seq <= existing max
    # triggers rebuild querying DuckDB (which yields naive timestamps) mixed with incoming event
    count3 = registry.ingest_structured_events(
        [
            {
                "event_id": "ev-rebuild",
                "session_id": session.session_id,
                "event_type": "status",
                "payload": {"awaiting": "input"},
                "seq": 2,
                "created_at": datetime(2026, 8, 16, 10, 45, 0, tzinfo=timezone.utc),
            }
        ]
    )
    assert count3 == 1
    s_rebuild = registry.get_session(session.session_id)
    assert s_rebuild is not None
    assert registry_module._db_timestamp_to_utc(s_rebuild.last_activity) == t2_aware_utc


def test_a_repeat_create_with_the_same_client_key_is_a_lookup(tmp_path):
    """A create the caller could not confirm must not make a second session.

    A timed-out POST may well have been served. Without a key the caller
    cannot ask, so it either retries -- putting two live agents on one working
    tree -- or abandons one that is still running and still spending quota.
    Both are wrong, which is drover#268.
    """
    registry, _ = _registry(tmp_path)

    first = registry.create_session(
        host_id="h1",
        harness="claude-code",
        command="claude",
        cwd="/tmp/x",
        client_session_id="loop-goal-a-iter-1",
    )
    second = registry.create_session(
        host_id="h1",
        harness="claude-code",
        command="claude",
        cwd="/tmp/x",
        client_session_id="loop-goal-a-iter-1",
    )

    assert second.session_id == first.session_id
    assert len(registry.list_sessions()) == 1


def test_sessions_without_a_client_key_are_unaffected(tmp_path):
    """NULL keys stay distinct, and here that is the point.

    drover#256 was the same SQL semantics being wrong: a fence meant to cover
    every row could not, because the column was nullable. Here only keyed rows
    are meant to be fenced, so keyless sessions coexisting is the behaviour
    being relied on rather than a hole.
    """
    registry, _ = _registry(tmp_path)

    registry.create_session(host_id="h1", harness="shell", command="zsh")
    registry.create_session(host_id="h1", harness="shell", command="zsh")

    assert len(registry.list_sessions()) == 2


def test_a_session_can_be_found_by_its_client_key(tmp_path):
    registry, _ = _registry(tmp_path)
    created = registry.create_session(
        host_id="h1",
        harness="codex",
        command="codex",
        client_session_id="k1",
    )

    found = registry.session_by_client_id("k1")

    assert found is not None and found.session_id == created.session_id
    assert registry.session_by_client_id("nope") is None


def test_the_database_rejects_a_duplicate_key_the_lookup_missed(tmp_path):
    """The index fences, not just the read-before-write.

    `create_session` looks the key up first, which two concurrent callers can
    both miss. That is exactly the check-then-act drover#256 was about, so the
    constraint has to be real underneath it.
    """
    registry, store = _registry(tmp_path)
    registry.create_session(
        host_id="h1",
        harness="codex",
        command="codex",
        client_session_id="k1",
    )

    con = duckdb.connect(str(store))
    try:
        with pytest.raises(duckdb.ConstraintException):
            con.execute(
                "INSERT INTO harness_sessions (session_id, host_id, harness, command, "
                "status, client_session_id) VALUES ('racing', 'h1', 'codex', 'codex', "
                "'created', 'k1')"
            )
    finally:
        con.close()


def _event(con, event_id, seq, event_type, body, *, ts="2026-08-01 10:00:00"):
    payload = dict(body)
    payload["event_id"] = event_id
    con.execute(
        "INSERT INTO harness_events (event_id, session_id, event_type, "
        "payload_json, created_at, seq) VALUES (?, 's1', ?, ?, ?, ?)",
        [event_id, event_type, json.dumps(payload), ts, seq],
    )


def _events_store(tmp_path):
    con = duckdb.connect(str(tmp_path / "events.duckdb"))
    bootstrap_harness_tables(con)
    con.execute(
        "INSERT INTO harness_sessions (session_id, host_id, harness, command, "
        "status) VALUES ('s1','h','claude-code','c','running')"
    )
    return con


def test_dedupe_collapses_a_replayed_event(tmp_path):
    """Two rows for one event, differing only by the id each insert carried.

    That is what a replay produced while the host and hub disagreed on an
    event's identifier (drover#270).
    """
    con = _events_store(tmp_path)
    try:
        _event(con, "a1", 1, "user_input", {"text": "hi"})
        _event(con, "a2", 1, "user_input", {"text": "hi"})

        audit = audit_duplicate_harness_events(con)
        assert (audit.collapsible_groups, audit.removable_rows) == (1, 1)

        result = migrate_duplicate_harness_events(con)

        assert (result.collapsed_groups, result.removed_rows) == (1, 1)
        assert con.execute("SELECT count(*) FROM harness_events").fetchone()[0] == 1
    finally:
        con.close()


def test_dedupe_keeps_the_copy_wire_payload_would_produce(tmp_path):
    """A replay is slimmer than the original push, and that is the one to keep.

    `HarnessEvent.wire_payload` strips `aggregated_output` on the way out, so
    the two rows differ by that field as well as by their ids. It is dead
    weight the adapter stopped writing -- 992KB across 236 tool results on one
    live session -- so the slim copy is both canonical and cheaper.
    """
    con = _events_store(tmp_path)
    try:
        _event(
            con,
            "b1",
            2,
            "tool_result",
            {"payload": {"aggregated_output": "lots and lots", "command": "ls"}},
        )
        _event(con, "b2", 2, "tool_result", {"payload": {"command": "ls"}})

        migrate_duplicate_harness_events(con)

        rows = con.execute(
            "SELECT event_id, payload_json FROM harness_events"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "b2"
        assert "aggregated_output" not in rows[0][1]
    finally:
        con.close()


def test_dedupe_leaves_two_different_events_that_share_a_seq(tmp_path):
    """Not every pair on one sequence number is a duplicate.

    On the live hub 30 groups hold genuinely different events at `seq = 1` --
    `session.started` beside `terminal.output`, or `session.reconciled` 45
    minutes later. A dedupe that removed one of those would delete history.
    """
    con = _events_store(tmp_path)
    try:
        _event(con, "c1", 3, "session.started", {"x": 1}, ts="2026-08-01 10:00:00")
        _event(con, "c2", 3, "terminal.output", {"x": 2}, ts="2026-08-01 10:05:00")

        audit = audit_duplicate_harness_events(con)
        result = migrate_duplicate_harness_events(con)

        assert audit.collapsible_groups == 0
        assert audit.divergent_groups == 1
        assert result.removed_rows == 0
        assert con.execute("SELECT count(*) FROM harness_events").fetchone()[0] == 2
    finally:
        con.close()


def test_dedupe_is_idempotent_and_reads_nothing_when_clean(tmp_path):
    con = _events_store(tmp_path)
    try:
        _event(con, "a1", 1, "user_input", {"text": "hi"})
        _event(con, "a2", 1, "user_input", {"text": "hi"})

        first = migrate_duplicate_harness_events(con)
        second = migrate_duplicate_harness_events(con)

        assert first.removed_rows == 1
        assert second.removed_rows == 0
        assert audit_duplicate_harness_events(con).duplicate_groups == 0
    finally:
        con.close()


def test_a_replay_under_a_fresh_id_is_not_stored_twice(tmp_path):
    """The fence has to be the event, not the identifier an insert minted.

    `reconcile_unsent_events` re-offers durable events after a harnessd
    restart, and reads them through `HarnessEvent.wire_payload`, which stamps
    the row's own id. While the fence was `ON CONFLICT (event_id)`, central saw
    an id it had never held and inserted a second copy -- so a restart put back
    every row a dedupe had just removed, 40,678 of them on the live hub
    (drover#280).
    """
    registry, store = _registry(tmp_path)
    registry.create_session(
        host_id="h1",
        harness="claude-code",
        command="c",
        session_id="s1",
        mode="structured",
    )
    when = datetime(2026, 8, 17, 14, 0, 46, 728390, tzinfo=timezone.utc)

    registry.append_event(
        session_id="s1",
        event_type="assistant_output",
        seq=6,
        payload={"event_id": "harness-event-original", "text": "hi"},
        event_id="harness-event-original",
        created_at=when,
        normalized_source="structured",
    )
    # The replay: same event, the id the host happens to hold for it.
    registry.append_event(
        session_id="s1",
        event_type="assistant_output",
        seq=6,
        payload={"event_id": "harness-event-replay", "text": "hi"},
        event_id="harness-event-replay",
        created_at=when,
        normalized_source="structured",
    )

    events = registry.list_events("s1")
    assert len(events) == 1, [e.event_id for e in events]


def test_two_different_events_on_one_seq_are_still_distinct(tmp_path):
    """The identity must not over-collapse.

    Thirty sessions on the live hub hold genuinely different events at
    `seq = 1` -- `session.started` beside `terminal.output` (drover#277). A
    fence keyed on the sequence number alone would delete one of them.
    """
    registry, store = _registry(tmp_path)
    registry.create_session(
        host_id="h1",
        harness="claude-code",
        command="c",
        session_id="s1",
        mode="structured",
    )

    registry.append_event(
        session_id="s1",
        event_type="session.started",
        seq=1,
        payload={"a": 1},
        created_at=datetime(2026, 7, 11, 18, 52, 24, tzinfo=timezone.utc),
    )
    registry.append_event(
        session_id="s1",
        event_type="terminal.output",
        seq=1,
        payload={"a": 2},
        created_at=datetime(2026, 7, 11, 18, 52, 25, tzinfo=timezone.utc),
    )

    assert len(registry.list_events("s1")) == 2


def test_the_migration_stamps_every_survivor_so_a_replay_cannot_return(tmp_path):
    """Collapsing without backfilling achieves nothing.

    On the live hub the cleanup removed 52,503 rows and the next harnessd
    restart put 37,708 back, because an unstamped row cannot collide with the
    replay that follows it (drover#280).
    """
    registry, store = _registry(tmp_path)
    registry.create_session(
        host_id="h1",
        harness="claude-code",
        command="c",
        session_id="s1",
        mode="structured",
    )
    when = datetime(2026, 8, 17, 14, 0, 46, tzinfo=timezone.utc)

    con = duckdb.connect(str(store))
    try:
        # Two rows as the pre-fix code left them: same event, no dedup_key.
        for event_id in ("old-original", "old-replay"):
            con.execute(
                "INSERT INTO harness_events (event_id, session_id, event_type, "
                "payload_json, created_at, seq) VALUES (?, 's1', 'assistant_output', ?, ?, 6)",
                [event_id, json.dumps({"event_id": event_id, "text": "hi"}), when],
            )
        assert con.execute("SELECT count(*) FROM harness_events").fetchone()[0] == 2

        migrate_duplicate_harness_events(con)

        rows = con.execute("SELECT event_id, dedup_key FROM harness_events").fetchall()
        assert len(rows) == 1
        assert rows[0][1], "the survivor must carry an identity"
    finally:
        con.close()

    # Now the replay the restart would send. It must not be stored.
    registry.append_event(
        session_id="s1",
        event_type="assistant_output",
        seq=6,
        payload={"event_id": "harness-event-fresh", "text": "hi"},
        event_id="harness-event-fresh",
        created_at=when,
        normalized_source="structured",
    )

    assert len(registry.list_events("s1")) == 1


def _spy_on_rows(monkeypatch):
    """Record every SQL statement `latest_session_previews` runs."""
    seen: list[str] = []
    real = registry_module._rows

    def spy(con, query, params):
        seen.append(query)
        return real(con, query, params)

    monkeypatch.setattr(registry_module, "_rows", spy)
    return seen


def test_latest_session_previews_does_not_scan_payload_json(tmp_path, monkeypatch):
    """The candidate window must not carry `payload_json`.

    `harness_events` has no index on `session_id`, so this is a full scan of
    the table, and `payload_json` is the largest column in the store (171 MB
    of 240 MB). Reading it every render is what held the control-plane lock
    while 72 threads queued behind it on 2026-09-19; the stacks are in
    drover#331.
    """
    registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="harness-session-scan",
        host_id="mac-mini",
        harness="codex",
        command="codex",
    )
    registry.append_event(
        session_id="harness-session-scan",
        event_type="user_input",
        payload={"text": "hello"},
        content_preview="hello",
    )
    seen = _spy_on_rows(monkeypatch)

    registry.latest_session_previews(["harness-session-scan"])

    windows = [q for q in seen if "row_number()" in q]
    assert windows, "the candidate window query did not run"
    for query in windows:
        assert "payload_json" not in query, query


def test_latest_session_previews_reads_payload_only_when_preview_is_blank(
    tmp_path, monkeypatch
):
    registry, _ = _registry(tmp_path)
    for session_id, preview in (
        ("harness-session-has-preview", "ready to go"),
        ("harness-session-blank", ""),
    ):
        registry.create_session(
            session_id=session_id,
            host_id="mac-mini",
            harness="codex",
            command="codex",
        )
        registry.append_event(
            session_id=session_id,
            event_type="user_input",
            payload={"text": "payload text for the blank one"},
            content_preview=preview,
        )

    seen = _spy_on_rows(monkeypatch)
    previews = registry.latest_session_previews(["harness-session-has-preview"])
    assert previews == {"harness-session-has-preview": "ready to go"}
    assert not [q for q in seen if "payload_json" in q], "read payloads it did not need"

    seen.clear()
    previews = registry.latest_session_previews(["harness-session-blank"])
    assert previews == {"harness-session-blank": "payload text for the blank one"}
    assert [q for q in seen if "payload_json" in q], "never fetched the fallback"


@pytest.mark.parametrize("store", ["duckdb", "postgres"])
def test_out_of_band_gap_write_and_all_sequence_read_paths(store, request, tmp_path):
    if store == "postgres":
        registry = HarnessRegistry(request.getfixturevalue("pg_control_path"))
    else:
        registry, _ = _registry(tmp_path)
    registry.create_session(
        session_id="gap-session", host_id="host", harness="codex", command="codex"
    )
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    first = registry.append_event(
        session_id="gap-session", event_type="user_input", seq=1, created_at=start
    )
    gap = registry.append_event(
        session_id="gap-session",
        event_type="transcript.gap",
        payload={"dropped": 3},
        normalized_type="status",
        created_at=start + timedelta(seconds=1),
    )
    # Historical rows use this same NULL sequence representation. The marker
    # has an explicit ordering rule and never reserves the host's next seq.
    assert gap.seq is None
    second = registry.append_event(
        session_id="gap-session",
        event_type="assistant_output",
        seq=2,
        created_at=start + timedelta(seconds=2),
    )
    assert registry.max_event_seq("gap-session") == 2

    paths = [
        registry.list_events_after("gap-session", 0),
        registry.list_event_page("gap-session").events,
        registry.list_event_page("gap-session", after_seq=0, through_seq=2).events,
        registry.list_event_page("gap-session", before_seq=3).events,
    ]
    for events in paths:
        assert [event.event_id for event in events] == [
            first.event_id,
            gap.event_id,
            second.event_id,
        ]
        assert [event.seq for event in events] == [1, 1, 2]
        wire = events[1].wire_payload()
        assert wire["type"] == "transcript.gap"
        assert wire["out_of_band"] is True
        assert wire["dropped"] == 3

    # Page limits count host events so a gap cannot fall off a cursor boundary.
    page = registry.list_event_page("gap-session", after_seq=0, limit=1)
    assert [event.event_id for event in page.events] == [first.event_id, gap.event_id]
    assert page.has_newer and page.page_max_seq == 1
    assert gap.event_id in [
        event.event_id for event in registry.list_events_after("gap-session", 1)
    ]
    newer = registry.list_event_page("gap-session", after_seq=1, limit=1)
    assert [event.event_id for event in newer.events] == [gap.event_id, second.event_id]
    older = registry.list_event_page("gap-session", before_seq=2, limit=1)
    assert [event.event_id for event in older.events] == [first.event_id, gap.event_id]


@pytest.mark.parametrize("store", ["duckdb", "postgres"])
def test_gap_only_and_leading_legacy_gap_are_readable(store, request, tmp_path):
    registry = (
        HarnessRegistry(request.getfixturevalue("pg_control_path"))
        if store == "postgres"
        else _registry(tmp_path)[0]
    )
    registry.create_session(
        session_id="gap-only", host_id="host", harness="codex", command="codex"
    )
    gap = registry.append_event(
        session_id="gap-only", event_type="transcript.gap", payload={"dropped": 1}
    )
    for events in [
        registry.list_events_after("gap-only", 0),
        registry.list_event_page("gap-only").events,
        registry.list_event_page("gap-only", after_seq=0).events,
    ]:
        assert [event.event_id for event in events] == [gap.event_id]
        assert events[0].seq == 0
        assert events[0].wire_payload()["type"] == "transcript.gap"
    registry.append_event(session_id="gap-only", event_type="user_input", seq=1)
    assert registry.list_event_page("gap-only").events[0].event_id == gap.event_id
    assert (
        registry.list_event_page("gap-only", before_seq=1).events[0].event_id
        == gap.event_id
    )


def test_marked_deltas_do_not_displace_completed_text_in_server_consumers(tmp_path):
    from drover.server.harness.recap_worker import LiveRecapWorker

    registry, path = _registry(tmp_path)
    sid = "stream-compat"
    registry.create_session(
        session_id=sid,
        host_id="test",
        harness="claude-code",
        command="claude",
        mode="structured",
    )
    registry.append_event(
        session_id=sid,
        event_type="assistant_output",
        seq=1,
        payload={"text": "Complete reply."},
    )
    # More than either consumer's candidate limit. Explicit legacy metadata
    # cannot make a marked delta a completed-message preview.
    for seq in range(2, 42):
        registry.append_event(
            session_id=sid,
            event_type="assistant_output",
            seq=seq,
            normalized_type="assistant_output",
            payload={
                "text": "Partial fragment",
                "payload": {"text_stream_delta": True},
            },
        )
    assert registry.latest_session_previews([sid]) == {sid: "Complete reply."}
    with control_plane_connection(path) as con:
        assert registry._attention_preview(con, sid) == "Complete reply."
        assert con.execute(
            "SELECT content_preview FROM harness_session_previews WHERE session_id=?",
            [sid],
        ).fetchone() == ("Complete reply.",)
    assert registry.transcript_text(sid, limit=1) == "[assistant] Complete reply."
    events = LiveRecapWorker(duckdb_path=path)._load_events(sid)
    assert [event["content_preview"] for event in events] == ["Complete reply."]
