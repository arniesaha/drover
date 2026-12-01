"""Contract tests for the opt-in PostgreSQL central control store."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from click.testing import CliRunner

from drover.config import load_config
from drover.server.__main__ import main


@pytest.fixture
def postgres_control_store(tmp_path: Path, monkeypatch, postgres_dsn):
    """One disposable PostgreSQL schema, registered for one central path."""
    dsn = postgres_dsn
    monkeypatch.setenv("DROVER_TEST_POSTGRES_DSN", dsn)
    if not dsn:
        pytest.skip("DROVER_TEST_POSTGRES_DSN is required for PostgreSQL integration")

    from drover.config import ControlStoreConfig
    from drover.schema import bootstrap_control_plane_store
    from drover.server.control_store import close_control_store, configure_control_store

    schema = f"drover_test_{uuid4().hex}"
    monkeypatch.setenv("DROVER_TEST_POSTGRES_DSN", dsn)
    control_path = tmp_path / "central.duckdb"
    config = ControlStoreConfig(
        backend="postgres",
        dsn_env="DROVER_TEST_POSTGRES_DSN",
        pool_min_size=1,
        pool_max_size=2,
        acquire_timeout_seconds=0.15,
        statement_timeout_seconds=1.0,
        schema=schema,
    )
    configure_control_store(control_path, config)
    bootstrap_control_plane_store(control_path)
    try:
        yield control_path, config
    finally:
        close_control_store(control_path)
        import psycopg

        with psycopg.connect(dsn, autocommit=True) as con:
            con.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_postgres_control_store_requires_a_secret_environment_name(tmp_path: Path):
    """A config file contains an env *name*, never a PostgreSQL DSN."""
    config_path = tmp_path / "postgres.toml"
    config_path.write_text(
        "[control_store]\n" "backend = 'postgres'\n" "dsn_env = ''\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="control_store.dsn_env"):
        load_config(config_path)


def test_postgres_control_store_rejects_an_invalid_pool_range(tmp_path: Path):
    config_path = tmp_path / "postgres.toml"
    config_path.write_text(
        "[control_store]\n"
        "backend = 'postgres'\n"
        "dsn_env = 'DROVER_TEST_POSTGRES_DSN'\n"
        "pool_min_size = 4\n"
        "pool_max_size = 2\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="pool_min_size"):
        load_config(config_path)


def test_cli_default_config_initializes_a_disposable_postgres_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, postgres_dsn
):
    """Fresh CLI config generation reaches ready PostgreSQL without DuckDB fallback."""
    dsn = postgres_dsn
    monkeypatch.setenv("DROVER_TEST_POSTGRES_DSN", dsn)
    if not dsn:
        pytest.skip("DROVER_TEST_POSTGRES_DSN is required for PostgreSQL integration")

    from drover.server.control_store import close_control_store

    schema = f"drover_default_{uuid4().hex}"
    config_path = tmp_path / "config.toml"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    runner = CliRunner()
    generated = runner.invoke(main, ["--config", str(config_path), "init"])
    assert generated.exit_code == 0, generated.output
    assert 'backend = "postgres"' in config_path.read_text(encoding="utf-8")

    generated_config = config_path.read_text(encoding="utf-8")
    assert str(tmp_path / "home") in generated_config
    generated_config = generated_config.replace(
        'schema = "drover_control"', f'schema = "{schema}"'
    )
    config_path.write_text(generated_config, encoding="utf-8")
    monkeypatch.setenv("DROVER_CONTROL_DSN", dsn)

    try:
        initialized = runner.invoke(
            main, ["--config", str(config_path), "control-store", "init"]
        )
        assert initialized.exit_code == 0, initialized.output
        assert json.loads(initialized.output)["ready"] is True

        status = runner.invoke(
            main, ["--config", str(config_path), "control-store", "status"]
        )
        assert status.exit_code == 0, status.output
        assert json.loads(status.output)["ready"] is True
    finally:
        close_control_store(load_config(config_path).duckdb_path)
        import psycopg

        with psycopg.connect(dsn, autocommit=True) as con:
            con.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_qmark_binder_preserves_question_marks_in_sql_literals_and_comments():
    """The adapter changes parameters, not arbitrary SQL syntax."""
    from drover.server.control_store import bind_qmark_parameters

    sql = "SELECT '?', value FROM events -- ?\nWHERE event_id = ? /* ? */"

    assert bind_qmark_parameters(sql) == (
        "SELECT '?', value FROM events -- ?\nWHERE event_id = %s /* ? */"
    )


def test_qmark_binder_keeps_dollar_literals_and_escapes_percent_for_psycopg():
    from drover.server.control_store import bind_qmark_parameters

    sql = (
        "SELECT $$?%$$, payload ?? 'flag' FROM events WHERE label LIKE '%hot%' AND id=?"
    )

    assert bind_qmark_parameters(sql) == (
        "SELECT $$?%%$$, payload ? 'flag' FROM events "
        "WHERE label LIKE '%%hot%%' AND id=%s"
    )


def test_control_store_registration_is_scoped_to_one_central_path(tmp_path: Path):
    """Configuring a hub must never redirect another host-local path."""
    from drover.config import ControlStoreConfig
    from drover.server.control_store import (
        close_control_store,
        configure_control_store,
        is_postgres_control_store,
    )

    hub = tmp_path / "hub.duckdb"
    spoke = tmp_path / "spoke.duckdb"
    config = ControlStoreConfig(
        backend="postgres",
        dsn_env="DROVER_TEST_POSTGRES_DSN",
        pool_min_size=1,
        pool_max_size=2,
        acquire_timeout_seconds=0.2,
        statement_timeout_seconds=1.0,
    )
    try:
        configure_control_store(hub, config)
        assert is_postgres_control_store(hub) is True
        assert is_postgres_control_store(spoke) is False
    finally:
        close_control_store(hub)


def test_postgres_control_store_rolls_back_a_control_plane_transaction(
    postgres_control_store,
):
    control_path, _ = postgres_control_store
    from drover.server.db import control_plane_connection

    with control_plane_connection(control_path) as con:
        con.execute("BEGIN")
        con.execute(
            "INSERT INTO harness_hosts "
            "(host_id, display_name, kind, status, capabilities_json) "
            "VALUES (?, ?, ?, ?, ?)",
            ["rollback-host", "Rollback", "test", "online", "{}"],
        )
        con.execute("ROLLBACK")

    with control_plane_connection(control_path) as con:
        assert (
            con.execute(
                "SELECT host_id FROM harness_hosts WHERE host_id = ?", ["rollback-host"]
            ).fetchone()
            is None
        )


def test_advisory_reader_uses_postgres_control_configuration(
    postgres_control_store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A child with a cloned analytical store reads current PostgreSQL facts."""
    import shutil

    import duckdb

    from drover.server.advisory.snapshot_codec import decode_snapshot
    from drover.server.advisory.snapshot_reader import run
    from drover.server.control_store import close_control_store
    from drover.server.db import control_plane_connection

    control_path, config = postgres_control_store
    now = datetime.now(timezone.utc)
    capabilities = {
        "advisory": {
            "hooks": [
                {
                    "hook_id": "pre-tool",
                    "harness_id": "codex",
                    "canonical_config_path": "/tmp/hooks.json",
                    "canonical_executable_path": "/tmp/hook",
                    "target_hash": "sha256:abc",
                    "enabled": True,
                    "executable_exists": True,
                    "executable_is_file": True,
                    "executable_is_executable": True,
                    "allowlisted": True,
                }
            ]
        }
    }
    with control_plane_connection(control_path) as con:
        con.execute(
            """
            INSERT INTO harness_hosts (
                host_id, display_name, kind, status, capabilities_json,
                last_seen_at, updated_at
            ) VALUES ('postgres-host', 'PostgreSQL Host', 'local', 'online', ?, ?, ?)
            """,
            [json.dumps(capabilities), now, now],
        )

    source = tmp_path / "analytical.duckdb"
    with duckdb.connect(str(source)):
        pass
    snapshot_path = tmp_path / "snapshot.duckdb"

    # CI PostgreSQL runs on Linux, where APFS clonefile is unavailable. This
    # substitutes only the clone operation and exercises the actual reader.
    def clone(src: Path, dst: Path) -> bool:
        shutil.copy2(src, dst)
        return True

    monkeypatch.setattr("drover.server.db._clone_file", clone)
    try:
        response = run(
            {
                "source": str(source),
                "snapshot": str(snapshot_path),
                "analyzer_id": "deterministic.hook_validity",
                "target_id": "fleet",
                "source_version": "facts:v1",
                "control_store": asdict(config),
            }
        )
        snapshot = decode_snapshot(response["snapshot"])
        assert [(hook.host_id, hook.hook_id) for hook in snapshot.hooks] == [
            ("postgres-host", "pre-tool")
        ]
    finally:
        close_control_store(source)


def test_postgres_control_store_uses_independent_pooled_transactions(
    postgres_control_store,
):
    """One pooled session neither sees nor rolls back another's transaction."""
    control_path, _ = postgres_control_store
    from drover.server.db import control_plane_connection

    with control_plane_connection(control_path) as first:
        with control_plane_connection(control_path) as second:
            first.execute("BEGIN")
            first.execute(
                "INSERT INTO harness_hosts "
                "(host_id, display_name, kind, status, capabilities_json) "
                "VALUES (?, ?, ?, ?, ?)",
                ["first-tx", "First", "test", "online", "{}"],
            )
            assert (
                second.execute(
                    "SELECT host_id FROM harness_hosts WHERE host_id = ?", ["first-tx"]
                ).fetchone()
                is None
            )
            second.execute("BEGIN")
            second.execute(
                "INSERT INTO harness_hosts "
                "(host_id, display_name, kind, status, capabilities_json) "
                "VALUES (?, ?, ?, ?, ?)",
                ["second-tx", "Second", "test", "online", "{}"],
            )
            second.execute("COMMIT")
            first.execute("ROLLBACK")

    with control_plane_connection(control_path) as con:
        assert con.execute(
            "SELECT host_id FROM harness_hosts ORDER BY host_id"
        ).fetchall() == [("second-tx",)]


def test_postgres_readiness_and_sequence_health_probe_the_registered_store(
    postgres_control_store,
):
    """PostgreSQL has no local registry file, but it still must report serving state."""
    control_path, _ = postgres_control_store
    from drover.server.db import control_plane_connection
    from drover.server.metrics import sequence_health_report
    from drover.server.readiness import (
        STATE_OK,
        STORE_CONTROL_PLANE,
        ReadinessProbe,
    )

    with control_plane_connection(control_path) as con:
        con.execute(
            "INSERT INTO harness_events "
            "(event_id, session_id, event_type, payload_json, seq) "
            "VALUES (?, ?, ?, ?, ?)",
            ["pg-null-seq", "pg-sequence-session", "user_input", "{}", None],
        )

    report = ReadinessProbe(control_path, cache_seconds=0.0).check()
    states = {store.store: store.state for store in report.stores}

    assert report.ok == report.memory["vector"]["ready"]
    assert states[STORE_CONTROL_PLANE] == STATE_OK
    assert sequence_health_report(control_path) == {
        "null_event_count": 1,
        "all_null_sessions": 1,
        "mixed_sessions": 0,
    }


def test_postgres_bootstrap_creates_the_registered_schema(postgres_control_store):
    _, config = postgres_control_store
    dsn = os.environ[config.dsn_env]
    import psycopg

    with psycopg.connect(dsn) as con:
        row = con.execute(
            "SELECT to_regclass(%s)", [f"{config.schema}.harness_hosts"]
        ).fetchone()

    assert row == (f"{config.schema}.harness_hosts",)


def test_postgres_bootstrap_serializes_concurrent_starters(
    tmp_path: Path, postgres_dsn, monkeypatch
):
    """Two API/worker starters apply one ordered schema history."""
    dsn = postgres_dsn
    monkeypatch.setenv("DROVER_TEST_POSTGRES_DSN", dsn)
    if not dsn:
        pytest.skip("DROVER_TEST_POSTGRES_DSN is required for PostgreSQL integration")

    from drover.config import ControlStoreConfig
    from drover.server.postgres_control_store import PostgresControlStore

    schema = f"drover_test_{uuid4().hex}"
    config = ControlStoreConfig(
        backend="postgres",
        dsn_env="DROVER_TEST_POSTGRES_DSN",
        pool_min_size=1,
        pool_max_size=1,
        acquire_timeout_seconds=1.0,
        statement_timeout_seconds=1.0,
        schema=schema,
    )
    starters = [PostgresControlStore(config), PostgresControlStore(config)]
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def bootstrap(store: PostgresControlStore) -> None:
        try:
            barrier.wait(timeout=2)
            store.bootstrap()
        except Exception as exc:  # pragma: no cover - asserted by parent thread
            errors.append(exc)

    threads = [threading.Thread(target=bootstrap, args=(store,)) for store in starters]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
        import psycopg

        with psycopg.connect(dsn) as con:
            rows = con.execute(
                f'SELECT version FROM "{schema}".control_schema_migrations'
            ).fetchall()
        from drover.server.postgres_schema import _MIGRATIONS, VECTOR_MIGRATION

        # Every ordered migration always; session_embeddings only where
        # pgvector is installed.
        required = {version for version, _ in _MIGRATIONS}
        versions = {row[0] for row in rows}
        assert required <= versions <= required | {VECTOR_MIGRATION}
        assert len(rows) == len(versions)
    finally:
        for store in starters:
            store.close()
        import psycopg

        with psycopg.connect(dsn, autocommit=True) as con:
            con.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_postgres_migration_ddl_lock_is_bounded_and_recovers(postgres_dsn, monkeypatch):
    """A conflicting DDL lock rolls back without recording a partial version."""
    dsn = postgres_dsn
    monkeypatch.setenv("DROVER_TEST_POSTGRES_DSN", dsn)
    if not dsn:
        pytest.skip("DROVER_TEST_POSTGRES_DSN is required for PostgreSQL integration")

    import psycopg
    from psycopg import sql
    from psycopg.errors import LockNotAvailable

    from drover.config import ControlStoreConfig
    from drover.server import postgres_schema
    from drover.server.postgres_control_store import PostgresControlStore

    schema = f"drover_test_{uuid4().hex}"
    config = ControlStoreConfig(
        backend="postgres",
        dsn_env="DROVER_TEST_POSTGRES_DSN",
        pool_min_size=1,
        pool_max_size=1,
        acquire_timeout_seconds=1.0,
        statement_timeout_seconds=0.05,
        schema=schema,
    )
    store = PostgresControlStore(config)
    original = postgres_schema._MIGRATIONS
    try:
        store.bootstrap()
        # A small synthetic migration uses the same CREATE INDEX lock class as
        # migration 9 without mutating production or requiring a long fixture.
        monkeypatch.setattr(
            postgres_schema,
            "_MIGRATIONS",
            ((99, ("CREATE INDEX bounded_lock_probe ON harness_sessions (host_id)",)),),
        )
        with psycopg.connect(dsn, autocommit=False) as blocker:
            blocker.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(schema))
            )
            blocker.execute("LOCK TABLE harness_sessions IN ACCESS EXCLUSIVE MODE")
            started = time.monotonic()
            with pytest.raises(LockNotAvailable, match="lock timeout"):
                store.bootstrap()
            assert time.monotonic() - started < 0.5
            assert store._pool is not None
            with store.connection() as connection:
                assert connection.execute("SHOW lock_timeout").fetchone() == ("0",)
                assert connection.execute("SHOW statement_timeout").fetchone() == (
                    "50ms",
                )
            with psycopg.connect(dsn) as check:
                check.execute(
                    sql.SQL("SET search_path TO {}").format(sql.Identifier(schema))
                )
                assert (
                    check.execute(
                        "SELECT 1 FROM control_schema_migrations WHERE version = 99"
                    ).fetchone()
                    is None
                )
            blocker.rollback()
        store.bootstrap()
        with store.connection() as connection:
            assert connection.execute("SHOW lock_timeout").fetchone() == ("0",)
        with psycopg.connect(dsn) as check:
            check.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(schema))
            )
            assert check.execute(
                "SELECT 1 FROM control_schema_migrations WHERE version = 99"
            ).fetchone() == (1,)
    finally:
        monkeypatch.setattr(postgres_schema, "_MIGRATIONS", original)
        store.close()
        with psycopg.connect(dsn, autocommit=True) as cleanup:
            cleanup.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                    sql.Identifier(schema)
                )
            )


def test_postgres_registry_round_trip_preserves_duplicate_event_replay(
    postgres_control_store,
):
    control_path, _ = postgres_control_store
    from drover.server.harness.registry import HarnessRegistry

    registry = HarnessRegistry(control_path)
    registry.register_host(host_id="pg-host", display_name="PG", kind="test")
    session = registry.create_session(
        host_id="pg-host", harness="codex", command="codex", session_id="pg-session"
    )

    first = registry.append_event(
        session_id=session.session_id,
        event_id="pg-event-1",
        event_type="user_input",
        payload={"payload": {"text": "hello"}},
        seq=1,
    )
    replay = registry.append_event(
        session_id=session.session_id,
        event_id="pg-event-1",
        event_type="user_input",
        payload={"payload": {"text": "hello"}},
        seq=1,
    )

    assert replay.event_id == first.event_id == "pg-event-1"
    assert [event.event_id for event in registry.list_events(session.session_id)] == [
        "pg-event-1"
    ]


def test_postgres_central_content_consent_is_fail_closed_and_monotonic(
    postgres_control_store, tmp_path: Path
):
    control_path, _ = postgres_control_store
    from drover.config import AdvisoryContentConfig
    from drover.server.control_consent import CentralContentConsent

    config_path = tmp_path / "config.toml"
    reader = CentralContentConsent(control_path, legacy_config_path=config_path)
    config = AdvisoryContentConfig(
        enabled=False,
        backend_policy="local",
        external_consent=False,
        targets=(),
        allowed_roots=(),
        max_file_bytes=1,
        max_bundle_bytes=1,
        excerpt_max_chars=1,
    )

    assert reader.initialize(config).heartbeat() == {"enabled": False, "epoch": 0}
    enabled = reader.update(
        enabled=True,
        backend="local",
        external_disclosure_accepted=False,
    )
    revoked = reader.update(
        enabled=False,
        backend="local",
        external_disclosure_accepted=False,
    )

    assert enabled.heartbeat() == {"enabled": True, "epoch": 1}
    assert revoked.heartbeat() == {"enabled": False, "epoch": 2}
    assert reader.advance_past_host_epoch(2).heartbeat() == {
        "enabled": False,
        "epoch": 3,
    }
    assert reader.state().heartbeat() == {"enabled": False, "epoch": 3}


def test_postgres_client_session_id_concurrency_returns_the_insert_winner(
    postgres_control_store,
):
    """A unique client id is an idempotency key across two API sessions."""
    control_path, _ = postgres_control_store
    from drover.server.harness.registry import HarnessRegistry

    HarnessRegistry(control_path).register_host(
        host_id="pg-concurrent-host", display_name="Concurrent", kind="test"
    )
    barrier = threading.Barrier(2)
    sessions: list[object] = []
    errors: list[Exception] = []

    def create_session(index: int) -> None:
        try:
            barrier.wait(timeout=2)
            sessions.append(
                HarnessRegistry(control_path).create_session(
                    host_id="pg-concurrent-host",
                    harness="codex",
                    command="codex",
                    session_id=f"pg-concurrent-{index}",
                    client_session_id="pg-client-session",
                )
            )
        except Exception as exc:  # pragma: no cover - asserted by parent thread
            errors.append(exc)

    threads = [
        threading.Thread(target=create_session, args=(index,)) for index in (1, 2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(sessions) == 2
    assert sessions[0].session_id == sessions[1].session_id


def test_postgres_recap_completion_upserts_only_a_live_claim(postgres_control_store):
    """The recap ledger job's lease fences the live-phase write (#480).

    Concurrency and supersession are covered in ``test_live_recap_worker``.
    """
    control_path, _ = postgres_control_store
    from drover.server.db import control_plane_connection
    from drover.server.harness.recap_jobs import enqueue_live_recap
    from drover.server.harness.recap_worker import LiveRecapWorker
    from drover.server.ledger import RECAP_SESSION, JobLedger, transaction

    with control_plane_connection(control_path) as con:
        with transaction(con):
            assert enqueue_live_recap(
                con, "pg-recap-complete", 9, store_path=control_path
            )

    ledger = JobLedger(control_path)
    [job] = ledger.claim(RECAP_SESSION, worker_id="test")
    worker = LiveRecapWorker(duckdb_path=control_path)
    assert worker._complete(ledger, job, "PostgreSQL recap.", "test-model", 9) is True
    assert worker._complete(ledger, job, "Stale recap.", "test-model", 9) is False

    with control_plane_connection(control_path) as con:
        assert con.execute(
            "SELECT recap_text, recap_source_seq, recap_model FROM session_memory "
            "WHERE session_id = ?",
            ["pg-recap-complete"],
        ).fetchone() == ("PostgreSQL recap.", 9, "test-model")
        assert con.execute(
            "SELECT status, claims FROM pipeline_jobs WHERE job_id = ?",
            [job.job_id],
        ).fetchone() == ("succeeded", 1)


def test_postgres_advisory_observe_serializes_one_finding(postgres_control_store):
    """Concurrent observations preserve one finding lifecycle and every occurrence."""
    control_path, _ = postgres_control_store
    from drover.server.advisory.repository import AdvisoryRepository
    from drover.server.advisory.types import (
        AnalyzerClass,
        Confidence,
        FindingCandidate,
        FindingEvidence,
        Severity,
    )
    from drover.server.db import control_plane_connection

    candidate = FindingCandidate(
        analyzer_id="postgres",
        rule_id="concurrent.observe",
        target_type="test",
        target_id="shared-target",
        analyzer_class=AnalyzerClass.DETERMINISTIC,
        severity=Severity.HIGH,
        confidence=Confidence.CONFIRMED,
        title="Concurrent advisory observation",
        impact="The state transition must remain atomic.",
        remediation=("Keep the control-store lock.",),
        evidence=(
            FindingEvidence(
                source_ref="postgres-test",
                observed_at=datetime(2026, 9, 20, tzinfo=timezone.utc),
                fields={"concurrent": True},
                excerpt="concurrent observation",
            ),
        ),
        content_hash="postgres-concurrent-v1",
    )
    repository = AdvisoryRepository(control_path)
    barrier = threading.Barrier(2)
    finding_ids: list[str] = []
    errors: list[Exception] = []

    def observe() -> None:
        try:
            barrier.wait(timeout=2)
            finding_ids.append(
                repository.observe(candidate, run_id="pg-concurrent").finding_id
            )
        except Exception as exc:  # pragma: no cover - asserted by parent thread
            errors.append(exc)

    threads = [threading.Thread(target=observe) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(set(finding_ids)) == 1
    with control_plane_connection(control_path) as con:
        assert con.execute("SELECT count(*) FROM advisory_findings").fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM advisory_occurrences").fetchone() == (
            2,
        )


def test_postgres_snapshot_bridges_only_analytical_control_facts(
    postgres_control_store,
):
    """Analytics sees a consistent temp snapshot without event payload history."""
    control_path, _ = postgres_control_store
    from drover.server.db import (
        attached_control_plane_snapshot,
        control_plane_connection,
    )
    from drover.server.harness.registry import HarnessRegistry

    registry = HarnessRegistry(control_path)
    registry.register_host(
        host_id="pg-snapshot-host", display_name="Snapshot", kind="test"
    )
    registry.create_session(
        host_id="pg-snapshot-host",
        harness="codex",
        command="codex",
        session_id="pg-snapshot-session",
    )
    with control_plane_connection(control_path) as con:
        con.execute(
            "INSERT INTO session_usage "
            "(session_id, harness, turn_count, exact, source, source_seq, source_event_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ["pg-snapshot-session", "codex", 1, True, "harness_events", 1, 1],
        )

    import duckdb

    with duckdb.connect(":memory:") as analytical:
        with attached_control_plane_snapshot(analytical, control_path):
            assert analytical.execute(
                "SELECT host_id FROM harness_hosts"
            ).fetchall() == [("pg-snapshot-host",)]
            assert analytical.execute(
                "SELECT session_id FROM harness_sessions"
            ).fetchall() == [("pg-snapshot-session",)]
            assert analytical.execute(
                "SELECT session_id FROM session_usage"
            ).fetchall() == [("pg-snapshot-session",)]
            with pytest.raises(duckdb.CatalogException):
                analytical.execute("SELECT * FROM harness_events")


def test_postgres_credentials_record_apns_rejection(postgres_control_store):
    control_path, _ = postgres_control_store
    from drover.server.web.credentials import PostgresCredentialStore

    store = PostgresCredentialStore(control_path)
    credential, _ = store.issue(scope="device", label="PostgreSQL phone")
    store.set_apns_registration(credential.id, token="dead", environment="production")

    assert not store.mark_apns_registration_failed(
        credential.id, expected_token="other", reason="BadDeviceToken"
    )
    assert store.mark_apns_registration_failed(
        credential.id, expected_token="dead", reason="BadDeviceToken"
    )
    stored = store.get(credential.id)
    assert (stored.apns_token, stored.apns_environment) == (None, None)
    assert stored.apns_failure_reason == "BadDeviceToken"
    assert stored.apns_failed_at is not None
    assert stored.apns_registration_rejected("dead", "production")

    store.set_apns_registration(credential.id, token="fresh", environment="production")
    assert store.get(credential.id).apns_failed_fingerprint is None


def test_postgres_apns_registration_transfers_matching_token_to_new_device(
    postgres_control_store,
):
    control_path, _ = postgres_control_store
    from drover.server.web.credentials import PostgresCredentialStore

    store = PostgresCredentialStore(control_path)
    old, _ = store.issue(scope="device", label="Old iPhone pairing")
    current, _ = store.issue(scope="device", label="Current iPhone pairing")

    assert store.set_apns_registration(
        old.id, token="shared-device-token", environment="production"
    )
    assert store.set_apns_registration(
        current.id, token="shared-device-token", environment="production"
    )

    assert (store.get(old.id).apns_token, store.get(old.id).apns_environment) == (
        None,
        None,
    )
    assert (
        store.get(current.id).apns_token,
        store.get(current.id).apns_environment,
    ) == (
        "shared-device-token",
        "production",
    )


def test_postgres_credentials_observe_cross_process_revocation(postgres_control_store):
    """A cached API process cannot continue honoring a revoked credential."""
    control_path, _ = postgres_control_store
    from drover.server.web.credentials import PostgresCredentialStore

    issuer = PostgresCredentialStore(control_path)
    verifier = PostgresCredentialStore(control_path)
    credential, token = issuer.issue(scope="device", label="PostgreSQL phone")

    assert verifier.find_active(token).id == credential.id
    assert verifier.find_for_revocation(token).id == credential.id
    issuer.set_apns_registration(credential.id, token="apns", environment="sandbox")
    assert issuer.revoke(credential.id) is True
    assert verifier.find_active(token) is None
    revoked = verifier.find_for_revocation(token)
    assert revoked.id == credential.id
    assert not revoked.is_active
    assert (revoked.apns_token, revoked.apns_environment) == (None, None)
    assert verifier.revoke(credential.id) is False
    assert verifier.find_for_revocation("unknown") is None
    assert issuer.server_id == verifier.server_id


def test_postgres_recovery_executor_cannot_fence_or_revoke_successor(
    postgres_control_store,
):
    """A reclaimed executor can fence once without invalidating its successor."""
    control_path, _ = postgres_control_store
    from drover.schema import bootstrap_control_plane_store
    from drover.server.db import control_plane_connection
    from drover.server.harness.continuity import (
        ContinuityConflict,
        FactoryObserverContinuity,
    )
    from drover.server.harness.registry import HarnessRegistry
    from drover.server.web.credentials import PostgresCredentialStore

    now = datetime(2026, 11, 4, tzinfo=timezone.utc)
    owner_id = "drover:owner/pg-recovery"
    run_id = "run-pg-recovery"
    wake_id = "wake-pg-recovery"
    credentials = PostgresCredentialStore(control_path)
    continuity = FactoryObserverContinuity(control_path, clock=lambda: now)
    HarnessRegistry(control_path).create_session(
        session_id="pg-observer",
        host_id="studio",
        harness="codex",
        command="codex",
        status="running",
        handoff_mode="factory_observer",
        source_session_id="factory/run-pg-recovery@1",
    )
    continuity.initialize(
        session_id="pg-observer",
        objective="PostgreSQL native owner recovery",
        checkpoint="started",
        authorized_owner_id=owner_id,
    )
    predecessor, predecessor_token = credentials.issue(
        scope="owner", label="predecessor", owner_id=owner_id
    )
    lease = continuity.lease(run_id, owner_id=owner_id, lease_seconds=60)
    continuity.report(
        run_id,
        source="hub",
        source_event_id="pg-recovery-report",
        subject="worker",
        sequence=1,
        kind="worker_blocked",
        summary="blocked",
    )
    action = continuity.consume(
        run_id, owner_id=owner_id, owner_epoch=lease["owner_epoch"]
    )

    with control_plane_connection(control_path) as con:
        con.execute(
            """INSERT INTO continuity_owner_recoveries
            (wake_id, goal_id, owner_id, run_id, old_session_id,
             old_client_turn_id, old_claim_until, old_generation,
             old_client_session_id, old_credential_id, old_owner_epoch,
             executor_id, executor_until, state, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'fencing', ?)""",
            [
                wake_id,
                "goal-pg-recovery",
                owner_id,
                run_id,
                "old-session",
                "old-turn",
                now,
                1,
                "old-client-session",
                predecessor.id,
                lease["owner_epoch"],
                "executor-a",
                now,
                now,
            ],
        )
        reclaimed = con.execute(
            """UPDATE continuity_owner_recoveries
            SET executor_id = ?, executor_until = ?
            WHERE wake_id = ? AND state = 'fencing' AND executor_until <= ?
            RETURNING wake_id""",
            ["executor-b", now + timedelta(seconds=30), wake_id, now],
        ).fetchone()
    assert reclaimed == (wake_id,)

    successor, successor_token = credentials.issue(
        scope="owner", label="successor", owner_id=owner_id
    )
    assert credentials.find_active(predecessor_token) is None
    assert credentials.find_active(successor_token).id == successor.id
    # Replaying A's identity-specific side effect is harmless: it cannot turn
    # into a legacy owner-wide revocation after B has issued the successor.
    assert credentials.revoke_owner_credential(owner_id, predecessor.id)
    assert credentials.find_active(successor_token).id == successor.id

    assert (
        continuity.fence_owner(
            run_id,
            owner_id=owner_id,
            expected_epoch=lease["owner_epoch"],
            recovery_wake_id=wake_id,
            recovery_executor_id="executor-a",
        )
        is None
    )
    assert continuity.status(run_id)["owner"]["epoch"] == lease["owner_epoch"]
    assert (
        continuity.fence_owner(
            run_id,
            owner_id=owner_id,
            expected_epoch=lease["owner_epoch"],
            recovery_wake_id=wake_id,
            recovery_executor_id="executor-b",
        )
        == lease["owner_epoch"] + 1
    )
    with pytest.raises(ContinuityConflict):
        continuity.acknowledge(
            run_id,
            owner_id=owner_id,
            owner_epoch=lease["owner_epoch"],
            event_id=action["event_id"],
            checkpoint="stale executor acknowledgement",
        )

    # The additive recovery columns and the populated journal survive a
    # bootstrap rerun on the same disposable PostgreSQL schema.
    bootstrap_control_plane_store(control_path)
    with control_plane_connection(control_path) as con:
        columns = {
            row[0]
            for row in con.execute("""SELECT column_name FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'continuity_owner_recoveries'""").fetchall()
        }
        assert {"old_credential_id", "fenced_at"} <= columns
        assert con.execute(
            "SELECT executor_id, fenced_at IS NOT NULL FROM continuity_owner_recoveries"
        ).fetchone() == ("executor-b", True)


def test_load_auth_uses_postgres_credentials_for_the_registered_control_path(
    postgres_control_store, tmp_path: Path
):
    control_path, config = postgres_control_store
    from drover.config import default_config
    from drover.server.web.auth import load_auth
    from drover.server.web.credentials import PostgresCredentialStore

    cfg = replace(default_config(), duckdb_path=control_path, control_store=config)
    auth = load_auth(cfg, token_home=tmp_path)

    assert isinstance(auth.credentials, PostgresCredentialStore)
    assert not (tmp_path / "credentials.json").exists()


def test_server_config_registers_only_its_explicit_control_path(
    postgres_control_store, monkeypatch, tmp_path: Path
):
    control_path, config = postgres_control_store
    from drover.config import default_config
    from drover.server import __main__ as server_main
    from drover.server.control_store import (
        close_control_store,
        is_postgres_control_store,
    )

    configured_path = control_path.with_name("server-control.duckdb")
    cfg = replace(default_config(), duckdb_path=configured_path, control_store=config)
    monkeypatch.setattr(server_main, "load_config", lambda _: cfg)
    config_path = tmp_path / "postgres-control.toml"
    config_path.write_text("[control_store]\nbackend = 'postgres'\n", encoding="utf-8")

    try:
        assert server_main._resolve_config(str(config_path)) is cfg
        assert is_postgres_control_store(configured_path) is True
        assert is_postgres_control_store(control_path) is True
    finally:
        close_control_store(configured_path)


def test_postgres_pool_and_statement_deadlines_are_bounded(postgres_dsn, monkeypatch):
    """A busy pool and a slow statement fail inside the configured deadlines."""
    dsn = postgres_dsn
    monkeypatch.setenv("DROVER_TEST_POSTGRES_DSN", dsn)
    if not dsn:
        pytest.skip("DROVER_TEST_POSTGRES_DSN is required for PostgreSQL integration")

    from psycopg.errors import QueryCanceled

    from drover.config import ControlStoreConfig
    from drover.server.postgres_control_store import (
        ControlStoreBusy,
        PostgresControlStore,
    )

    config = ControlStoreConfig(
        backend="postgres",
        dsn_env="DROVER_TEST_POSTGRES_DSN",
        pool_min_size=1,
        pool_max_size=1,
        acquire_timeout_seconds=0.05,
        statement_timeout_seconds=0.05,
        schema=f"drover_test_{uuid4().hex}",
    )
    store = PostgresControlStore(config)
    try:
        with store.connection():
            with pytest.raises(ControlStoreBusy, match="pool was busy"):
                with store.connection():
                    pass
        with store.connection() as con:
            with pytest.raises(QueryCanceled, match="statement timeout"):
                con.execute("SELECT pg_sleep(?)", [0.2])
    finally:
        store.close()


def test_postgres_usage_rollup_preserves_source_usage_projection(
    postgres_control_store,
):
    """Event payload text rolls up without invoking DuckDB JSON SQL helpers."""
    control_path, _ = postgres_control_store
    from drover.server.db import control_plane_connection
    from drover.server.harness.registry import HarnessRegistry
    from drover.server.harness.usage_rollup import rollup_pending_sessions

    registry = HarnessRegistry(control_path)
    registry.register_host(host_id="pg-usage-host", display_name="Usage", kind="test")
    registry.create_session(
        host_id="pg-usage-host",
        harness="claude-code",
        command="claude",
        session_id="pg-usage-session",
    )
    registry.append_event(
        session_id="pg-usage-session",
        event_id="pg-usage-event",
        event_type="assistant_output",
        seq=1,
        payload={
            "native_event_id": "pg-message-1",
            "usage": {"input_tokens": 12, "output_tokens": 3},
        },
    )

    with control_plane_connection(control_path) as con:
        report = rollup_pending_sessions(con)
        row = con.execute(
            "SELECT input_tokens, output_tokens, exact, source, source_seq, "
            "source_event_count FROM session_usage WHERE session_id = ?",
            ["pg-usage-session"],
        ).fetchone()

    assert (report.candidates, report.rolled, report.malformed_events) == (1, 1, 0)
    assert row == (12, 3, True, "harness_events", 1, 1)


def test_postgres_native_usage_rollup_keeps_known_utc_watermarks_comparable(
    postgres_control_store, tmp_path: Path
):
    """A PostgreSQL TIMESTAMPTZ watermark does not break the second rollup pass."""
    _, config = postgres_control_store
    from drover.schema import bootstrap
    from drover.server.control_store import close_control_store, configure_control_store
    from drover.server.db import control_plane_connection
    from drover.server.ingest import ingest_file
    from drover.server.native_usage_rollup import rollup_pending_native_usage

    analytics_path = tmp_path / "native-analytics.duckdb"
    parquet_dir = tmp_path / "native-parquet"
    source = tmp_path / "native.jsonl"
    source.write_text(
        '{"id":"pg-native-1","session_id":"pg-native-session",'
        '"timestamp":"2026-09-20T12:00:00Z","agent_id":"claude-code",'
        '"event_type":"assistant_message","message":{"role":"assistant","content":"x"},'
        '"token_usage":{"input_tokens":9},"raw_data":{}}\n',
        encoding="utf-8",
    )
    configure_control_store(analytics_path, config)
    try:
        bootstrap(parquet_dir=parquet_dir, duckdb_path=analytics_path)
        assert (
            ingest_file(
                source, parquet_dir=parquet_dir, duckdb_path=analytics_path
            ).inserted
            == 1
        )
        from drover.server.control_exporter import ControlOutboxExporter

        ControlOutboxExporter(
            control_path=analytics_path,
            analytical_path=analytics_path,
            parquet_dir=parquet_dir,
            batch_size=1,
        ).run_once()
        assert rollup_pending_native_usage(analytics_path).partitions == 1
        assert rollup_pending_native_usage(analytics_path).partitions == 0
        with control_plane_connection(analytics_path) as con:
            assert con.execute("SELECT current_setting('TimeZone')").fetchone() == (
                "UTC",
            )
    finally:
        close_control_store(analytics_path)


def test_postgres_advisory_occurrence_sweep_counts_empty_and_keeps_newest_failing(
    postgres_control_store,
):
    """PostgreSQL sweep uses one aggregate CTE count, not a DELETE cursor."""
    control_path, _ = postgres_control_store
    from drover.server.db import control_plane_connection
    from drover.server.watcher import sweep_advisory_occurrences

    # A plain PostgreSQL DELETE has no result set. This is the production
    # failure path: an empty sweep must return zero rather than raise.
    assert sweep_advisory_occurrences(control_path, retention_days=7).occurrences == 0

    old = datetime.now(timezone.utc) - timedelta(days=30)
    newest_failing = datetime.now(timezone.utc) - timedelta(days=20)
    with control_plane_connection(control_path) as con:
        con.executemany(
            "INSERT INTO advisory_occurrences "
            "(occurrence_id, finding_id, run_id, outcome, observed_at, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("pg-superseded", "pg-finding", "old-run", "failing", old, old),
                (
                    "pg-newest-failing",
                    "pg-finding",
                    "new-run",
                    "failing",
                    newest_failing,
                    newest_failing,
                ),
                *[
                    (f"pg-old-{i}", "pg-finding", "old-run", "failing", old, old)
                    for i in range(260)
                ],
            ],
        )

    assert sweep_advisory_occurrences(control_path, retention_days=7).occurrences == 261
    with control_plane_connection(control_path) as con:
        assert con.execute(
            "SELECT occurrence_id FROM advisory_occurrences ORDER BY occurrence_id"
        ).fetchall() == [("pg-newest-failing",)]


def test_postgres_retirement_migration_and_credentials(postgres_control_store):
    from drover.server.control_store import postgres_control_store as pg_store
    from drover.server.db import control_plane_connection
    from drover.server.harness.registry import HarnessRegistry, HostRetiredError
    from drover.server.web.credentials import PostgresCredentialStore

    path, _ = postgres_control_store
    registry = HarnessRegistry(path)
    registry.register_host(host_id="retire-me", display_name="Original", kind="mac")
    store = PostgresCredentialStore(path)
    _, token = store.issue(scope="host", label="Mac", host_id="retire-me")
    registry.retire_host("retire-me", reason="uninstalled")
    assert registry.list_hosts() == []
    assert store.find_active(token) is None
    with pytest.raises(HostRetiredError):
        registry.register_host(host_id="retire-me", display_name="Changed", kind="mac")
    pg_store(path).bootstrap()  # versioned migration is repeatable
    with control_plane_connection(path) as con:
        assert (
            con.execute(
                "SELECT data_type FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'harness_hosts' AND column_name = 'retired_at'"
            ).fetchone()[0]
            == "timestamp with time zone"
        )
    registry.unretire_host("retire-me")
    assert store.find_active(token) is None
    assert registry.get_host("retire-me").display_name == "Original"


def test_host_retirement_migration_upgrades_existing_host(postgres_control_store):
    from drover.server.control_store import postgres_control_store as pg_store
    from drover.server.db import control_plane_connection
    from drover.server.harness.registry import HarnessRegistry
    from drover.server.postgres_schema import _MIGRATIONS

    retirement_version = next(
        version
        for version, statements in _MIGRATIONS
        if any("retired_at" in statement for statement in statements)
    )
    path, _ = postgres_control_store
    registry = HarnessRegistry(path)
    registry.register_host(host_id="old-host", display_name="Existing Mac", kind="mac")
    with control_plane_connection(path) as con:
        con.execute("ALTER TABLE harness_hosts DROP COLUMN retired_at")
        con.execute("ALTER TABLE harness_hosts DROP COLUMN retired_reason")
        con.execute(
            "DELETE FROM control_schema_migrations WHERE version = ?",
            [retirement_version],
        )
    pg_store(path).bootstrap()
    host = registry.list_hosts()[0]
    assert host.display_name == "Existing Mac"
    assert host.retired_at is None and host.retired_reason is None


def test_postgres_bound_host_rotation_is_isolated(postgres_control_store):
    from drover.server.web.credentials import PostgresCredentialStore

    path, _ = postgres_control_store
    issuer = PostgresCredentialStore(path)
    verifier = PostgresCredentialStore(path)
    with pytest.raises(ValueError, match="host_id"):
        issuer.issue(scope="host", label="legacy")
    first, old = issuer.issue(scope="host", label="a", host_id="a")
    _, other = issuer.issue(scope="host", label="b", host_id="b")
    second, new = issuer.issue(scope="host", label="a", host_id="a")
    assert verifier.find_active(old) is None
    assert verifier.get(first.id).revoked_at is not None
    assert verifier.find_active(new).id == second.id
    assert verifier.find_active(other).host_id == "b"
    issuer.revoke(second.id)
    assert verifier.find_active(new) is None
    assert verifier.find_active(other) is not None


def test_postgres_concurrent_host_issuance_keeps_one_active(postgres_control_store):
    from concurrent.futures import ThreadPoolExecutor

    from drover.server.web.credentials import PostgresCredentialStore

    path, _ = postgres_control_store
    stores = [PostgresCredentialStore(path), PostgresCredentialStore(path)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        issued = list(
            executor.map(
                lambda store: store.issue(scope="host", label="a", host_id="a"), stores
            )
        )
    assert sum(stores[0].find_active(token) is not None for _, token in issued) == 1
    assert sum(item.is_active for item in stores[0].list_all()) == 1


def test_postgres_native_owner_launch_reserves_bearer_before_remote_create(
    postgres_control_store, tmp_path, monkeypatch
):
    """A second runner cannot revoke an owner bearer during remote creation."""
    import test_native_continuity_owner as native

    from drover.server.control_store import close_control_store, configure_control_store
    from drover.server.web.credentials import PostgresCredentialStore
    from drover.server.work_queue.native_owner import NativeOwnerRunner

    _, config = postgres_control_store
    path = tmp_path / "control.duckdb"
    configure_control_store(path, config)
    monkeypatch.setenv("DROVER_HOST_STALE_AFTER_SECONDS", "7200")
    monkeypatch.setenv("DROVER_HOST_OFFLINE_AFTER_SECONDS", "7200")
    try:
        runner, collector, _store, _run_id, _clock = native._runner(tmp_path)
        credentials = PostgresCredentialStore(path)
        runner.credentials = credentials
        scope = runner.config.goals[0]
        competing = NativeOwnerRunner(
            collector,
            runner.config,
            credential_store=PostgresCredentialStore(path),
            clock=runner.clock,
        )
        original_create = collector.proxy_create_harness_session

        def create_after_competing_attempt(host_id, payload):
            assert competing._session(scope) is None
            assert credentials.find_active(payload["continuity_owner_bearer"])
            return original_create(host_id, payload)

        monkeypatch.setattr(
            collector, "proxy_create_harness_session", create_after_competing_attempt
        )
        session_id = runner._session(scope)

        assert session_id is not None
        assert len(collector.launches) == 1
        link = runner._link(scope)
        active = credentials.find_active(
            collector.launches[0][1]["continuity_owner_bearer"]
        )
        assert active is not None
        assert (link["session_id"], link["credential_id"]) == (session_id, active.id)
    finally:
        close_control_store(path)


def test_postgres_native_owner_retries_a_proven_precreate_refusal(
    postgres_control_store, tmp_path, monkeypatch
):
    """A locally refused create releases only its own reserved bearer."""
    import test_native_continuity_owner as native

    from drover.server.control_store import close_control_store, configure_control_store
    from drover.server.web.credentials import PostgresCredentialStore

    _, config = postgres_control_store
    path = tmp_path / "control.duckdb"
    configure_control_store(path, config)
    monkeypatch.setenv("DROVER_HOST_STALE_AFTER_SECONDS", "7200")
    monkeypatch.setenv("DROVER_HOST_OFFLINE_AFTER_SECONDS", "7200")
    try:
        runner, collector, _store, _run_id, _clock = native._runner(tmp_path)
        credentials = PostgresCredentialStore(path)
        runner.credentials = credentials
        scope = runner.config.goals[0]
        original_create = collector.proxy_create_harness_session
        payloads = []

        def reject_then_create(host_id, payload):
            payloads.append(payload)
            if len(payloads) == 1:
                return 502, json.dumps(
                    {"error": f"relay host is not responding: {host_id}"}
                )
            return original_create(host_id, payload)

        monkeypatch.setattr(
            collector, "proxy_create_harness_session", reject_then_create
        )
        assert runner._session(scope) is None
        assert runner._link(scope)["credential_id"] is None
        assert credentials.find_active(payloads[0]["continuity_owner_bearer"]) is None

        session_id = runner._session(scope)

        assert session_id is not None
        assert len(payloads) == 2
        assert runner._link(scope)["session_id"] == session_id
    finally:
        close_control_store(path)


def test_postgres_terminal_wake_waits_for_owner_provenance(
    postgres_control_store, tmp_path, monkeypatch
):
    """A delayed routed inventory preserves a terminal wake before consume."""
    import test_native_continuity_owner as native

    from drover.server.control_store import close_control_store, configure_control_store
    from drover.server.db import control_plane_connection
    from drover.server.web.credentials import PostgresCredentialStore

    _, config = postgres_control_store
    path = tmp_path / "control.duckdb"
    configure_control_store(path, config)
    monkeypatch.setenv("DROVER_HOST_STALE_AFTER_SECONDS", "7200")
    monkeypatch.setenv("DROVER_HOST_OFFLINE_AFTER_SECONDS", "7200")
    try:
        runner, collector, store, run_id, _clock = native._runner(
            tmp_path, event_kind="worker_done"
        )
        runner.credentials = PostgresCredentialStore(path)
        scope = runner.config.goals[0]
        session_id = runner._session(scope)
        assert session_id is not None
        owner_session = runner.registry.get_session(session_id)
        assert owner_session is not None
        with control_plane_connection(path) as con:
            con.execute(
                "UPDATE harness_sessions SET cwd = ? WHERE session_id = ?",
                [f"/workspace/worktrees/{session_id}", session_id],
            )

        assert runner.process_once() == 0
        [pending] = store.status(run_id)["events"]
        assert (pending["state"], pending["attempts"]) == ("pending", 0)
        assert collector.turn_attempts == []

        native._record_routed_owner_inventory(
            runner,
            session_id,
            repo_root=scope.execution_cwds[owner_session.host_id],
        )
        assert runner.process_once() == 1
        [delivered] = store.status(run_id)["events"]
        assert (delivered["state"], delivered["attempts"]) == ("delivered", 1)
        assert [attempt[0] for attempt in collector.turn_attempts] == [session_id]
    finally:
        close_control_store(path)


def test_postgres_routed_owner_continuation_preserves_first_recovery(
    postgres_control_store, tmp_path, monkeypatch
):
    """One displaced routed successor gets one new fence without rewriting history."""
    import test_native_continuity_owner as native

    from drover.server.control_store import close_control_store, configure_control_store
    from drover.server.db import control_plane_connection
    from drover.server.web.credentials import PostgresCredentialStore

    _, config = postgres_control_store
    path = tmp_path / "control.duckdb"
    configure_control_store(path, config)
    monkeypatch.setenv("DROVER_HOST_STALE_AFTER_SECONDS", "7200")
    monkeypatch.setenv("DROVER_HOST_OFFLINE_AFTER_SECONDS", "7200")
    try:
        runner, collector, store, run_id, clock = native._runner(
            tmp_path, event_kind="worker_done"
        )
        runner.credentials = PostgresCredentialStore(path)
        scope = runner.config.goals[0]
        successor = native._dispatch_recovered_worker_successor(
            runner, collector, clock
        )
        native._record_routed_owner_worktree(
            runner,
            successor.session_id,
            repo_root=scope.execution_cwds[successor.host_id],
        )
        admitted = runner._link(scope)
        assert runner.credentials.revoke_owner_credential(
            admitted["owner_id"], admitted["credential_id"]
        )
        runner._replace_link(scope, admitted)
        runner.registry.update_session_activity(successor.session_id, awaiting="input")
        runner.registry.append_event(
            session_id=successor.session_id,
            event_type="status",
            payload={"payload": {"exited": 0, "awaiting": "input"}},
        )
        runner.registry.update_session_status(successor.session_id, "completed")
        clock.advance(11)
        runner._settle_expired_claims(scope)
        with control_plane_connection(path) as con:
            con.execute(
                """UPDATE factory_observer_inbox SET state = 'exhausted', attempts = 3
                WHERE run_id = ?""",
                [run_id],
            )

        attempts = len(collector.turn_attempts)
        assert runner.process_once() == 1
        assert len(collector.turn_attempts) == attempts + 1
        assert store.status(run_id)["inbox_counts"] == {"delivered": 1}
        with control_plane_connection(path) as con:
            assert con.execute(
                "SELECT state FROM continuity_owner_recoveries"
            ).fetchone() == ("recovered",)
            assert con.execute(
                "SELECT state FROM continuity_owner_routed_recoveries"
            ).fetchone() == ("recovered",)
        assert runner.process_once() == 0
        assert len(collector.turn_attempts) == attempts + 1
    finally:
        close_control_store(path)


def test_postgres_owner_credential_fence_serializes_generation_replacement(
    postgres_control_store, tmp_path, monkeypatch
):
    """A stale recovery cannot revoke the successor it waits behind."""
    import test_native_continuity_owner as native

    from drover.server.control_store import close_control_store, configure_control_store
    from drover.server.db import control_plane_connection
    from drover.server.web.credentials import PostgresCredentialStore

    _, config = postgres_control_store
    path = tmp_path / "control.duckdb"
    configure_control_store(path, config)
    monkeypatch.setenv("DROVER_HOST_STALE_AFTER_SECONDS", "7200")
    monkeypatch.setenv("DROVER_HOST_OFFLINE_AFTER_SECONDS", "7200")
    try:
        runner, collector, _store, _run_id, _clock = native._runner(tmp_path)
        credentials = PostgresCredentialStore(path)
        runner.credentials = credentials
        assert runner.process_once() == 1
        scope = runner.config.goals[0]
        link = runner._link(scope)
        stale_ready = threading.Event()
        release_stale = threading.Event()
        successor_attempted = threading.Event()
        successor_done = threading.Event()
        result = {}

        def apply_for(session_id, generation, credential, con, *, block=False):
            row = con.execute(
                """SELECT generation FROM continuity_owner_sessions
                WHERE goal_id = ? AND owner_id = ? AND session_id = ? FOR UPDATE""",
                [scope.goal_id, scope.continuity_owner_id, session_id],
            ).fetchone()
            if row is None or int(row[0]) != generation:
                return False
            if block:
                stale_ready.set()
                assert release_stale.wait(timeout=5)
            changed = con.execute(
                """UPDATE continuity_owner_sessions SET credential_id = ?
                WHERE goal_id = ? AND owner_id = ? AND session_id = ?
                AND generation = ? RETURNING owner_id""",
                [
                    credential.id,
                    scope.goal_id,
                    scope.continuity_owner_id,
                    session_id,
                    generation,
                ],
            ).fetchone()
            return changed is not None

        def stale():
            result["stale"] = credentials.issue_owner_if_current(
                label="stale recovery",
                owner_id=scope.continuity_owner_id,
                apply=lambda credential, con: apply_for(
                    link["session_id"], link["generation"], credential, con, block=True
                ),
            )

        def successor():
            assert stale_ready.wait(timeout=5)
            successor_attempted.set()
            with control_plane_connection(path) as con:
                con.execute(
                    """UPDATE continuity_owner_sessions SET session_id = ?,
                    generation = generation + 1, credential_id = NULL
                    WHERE goal_id = ? AND owner_id = ? AND generation = ?""",
                    [
                        "successor-owner-session",
                        scope.goal_id,
                        scope.continuity_owner_id,
                        link["generation"],
                    ],
                )
            successor_link = runner._link(scope)
            result["successor"] = credentials.issue_owner_if_current(
                label="successor recovery",
                owner_id=scope.continuity_owner_id,
                apply=lambda credential, con: apply_for(
                    successor_link["session_id"],
                    successor_link["generation"],
                    credential,
                    con,
                ),
            )
            successor_done.set()

        stale_thread = threading.Thread(target=stale)
        successor_thread = threading.Thread(target=successor)
        stale_thread.start()
        assert stale_ready.wait(timeout=5)
        successor_thread.start()
        assert successor_attempted.wait(timeout=5)
        assert not successor_done.wait(timeout=0.1)
        release_stale.set()
        stale_thread.join(timeout=5)
        successor_thread.join(timeout=5)
        assert not stale_thread.is_alive() and not successor_thread.is_alive()
        assert result["stale"] is not None and result["successor"] is not None
        assert credentials.find_active(result["stale"][1]) is None
        assert credentials.find_active(result["successor"][1]) is not None
    finally:
        close_control_store(path)


def test_native_recovery_migration_upgrades_released_store(postgres_control_store):
    from drover.server.control_store import postgres_control_store as pg_store
    from drover.server.db import control_plane_connection
    from drover.server.postgres_schema import NATIVE_OWNER_RECOVERY_MIGRATION

    path, _ = postgres_control_store
    with control_plane_connection(path) as con:
        con.execute("DROP TABLE continuity_owner_recoveries")
        con.execute("ALTER TABLE continuity_owner_sessions DROP COLUMN credential_id")
        con.execute(
            "DELETE FROM control_schema_migrations WHERE version = ?",
            [NATIVE_OWNER_RECOVERY_MIGRATION],
        )
        con.execute(
            "INSERT INTO continuity_owner_sessions "
            "(goal_id, owner_id, session_id, client_session_id, generation, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                "upgrade-goal",
                "upgrade-owner",
                "old-session",
                "old-client",
                7,
                datetime.now(timezone.utc),
            ],
        )
    pg_store(path).bootstrap()
    pg_store(path).bootstrap()
    with control_plane_connection(path) as con:
        assert con.execute(
            "SELECT session_id, generation, credential_id FROM continuity_owner_sessions "
            "WHERE goal_id = ?",
            ["upgrade-goal"],
        ).fetchone() == ("old-session", 7, None)
        assert con.execute(
            "SELECT count(*) FROM continuity_owner_recoveries"
        ).fetchone() == (0,)


@pytest.mark.parametrize("legacy_null_credential", [False, True])
def test_native_owner_full_recovery_uses_typed_nullable_credential(
    postgres_control_store, tmp_path, monkeypatch, legacy_null_credential
):
    # Run the actual native runner against PostgreSQL, not a cursor-shaped fake.
    import test_native_continuity_owner as native

    from drover.server.control_store import close_control_store, configure_control_store
    from drover.server.db import control_plane_connection

    _, config = postgres_control_store
    path = tmp_path / "control.duckdb"
    configure_control_store(path, config)
    monkeypatch.setenv("DROVER_HOST_STALE_AFTER_SECONDS", "7200")
    monkeypatch.setenv("DROVER_HOST_OFFLINE_AFTER_SECONDS", "7200")
    try:
        runner, collector, store, run_id, clock = native._runner(tmp_path)
        assert runner.process_once() == 1
        old_session = collector.turn_attempts[0][0]
        with control_plane_connection(path) as con:
            con.execute(
                "DELETE FROM harness_events WHERE session_id = ?", [old_session]
            )
            con.execute(
                "DELETE FROM harness_sessions WHERE session_id = ?", [old_session]
            )
            if legacy_null_credential:
                con.execute("UPDATE continuity_owner_sessions SET credential_id = NULL")
        clock.advance(11)
        assert runner.process_once() == 1
        assert len(collector.launches) == 2
        assert (
            collector.turn_attempts[0][1]["client_turn_id"]
            == collector.turn_attempts[1][1]["client_turn_id"]
        )
        with control_plane_connection(path) as con:
            state, fenced = con.execute(
                "SELECT state, fenced_at IS NOT NULL FROM continuity_owner_recoveries"
            ).fetchone()
        assert (state, fenced) == ("recovered", True)
        assert store.status(run_id)["owner"]["epoch"] >= 2
    finally:
        close_control_store(path)


def test_postgres_final_acknowledged_owner_turn_settles_without_successor(
    postgres_control_store, tmp_path, monkeypatch
):
    # Exercise the real PostgreSQL control store: no fake cursor or DB layer.
    import test_native_continuity_owner as native

    from drover.server.control_store import close_control_store, configure_control_store
    from drover.server.db import control_plane_connection

    _, config = postgres_control_store
    path = tmp_path / "control.duckdb"
    configure_control_store(path, config)
    monkeypatch.setenv("DROVER_HOST_STALE_AFTER_SECONDS", "7200")
    monkeypatch.setenv("DROVER_HOST_OFFLINE_AFTER_SECONDS", "7200")
    try:
        runner, collector, store, run_id, _ = native._runner(tmp_path)
        assert runner.process_once() == 1
        wake_id = native._acknowledge_current_wake(
            store, run_id, runner.config.goals[0].continuity_owner_id
        )
        owner_session = runner.registry.session_by_client_id(
            collector.launches[0][1]["client_session_id"]
        )
        runner.registry.update_session_activity(
            owner_session.session_id, awaiting="input"
        )
        runner.registry.append_event(
            session_id=owner_session.session_id,
            event_type="status",
            seq=2,
            payload={"payload": {"turn_complete": True, "awaiting": "input"}},
        )
        runner.registry.append_event(
            session_id=owner_session.session_id,
            event_type="status",
            seq=3,
            payload={"payload": {"exited": 0}},
        )

        assert store.owner_runs(runner.config.goals[0].continuity_owner_id) == []
        assert runner.process_once() == 0
        with control_plane_connection(path) as con:
            [state] = con.execute(
                "SELECT state FROM continuity_owner_turn_claims WHERE wake_id = ?",
                [wake_id],
            ).fetchone()
        assert state == "completed"
    finally:
        close_control_store(path)
