"""Contracts for normalized provider account usage."""

import json
import logging
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from drover.config import load_config
from drover.schema import bootstrap
from drover.server.cockpit.analytics import AnalyticsFilters
from drover.server.cockpit.service import CockpitService, ProviderRefreshLoop
from drover.server.harness.models import HarnessHost
from drover.server.providers.codex import CodexUsageProbe
from drover.server.providers.inventory import detect_provider_accounts
from drover.server.providers.service import ProviderUsageService
from drover.server.providers.types import (
    ProviderAccountSnapshot,
    ProviderRefreshDeferred,
    ProviderUsageWindow,
    provider_snapshot_table,
)

GOOD_PAYLOAD = {
    "accounts": [
        {
            "snapshot_id": "snapshot-good",
            "dedup_key": "dedup-good",
            "provider": "openai",
            "account_label": "person@example.com",
            "plan_label": "plus",
            "host_id": "mac-mini",
            "usage_status": "supported",
            "status": "ok",
            "observed_at": "2026-08-08T10:00:00+00:00",
            "source": "codex-app-server",
            "error_category": None,
            "windows": [
                {
                    "kind": "primary",
                    "used_percent": 25.0,
                    "limit_value": None,
                    "remaining_value": None,
                    "unit": None,
                    "window_minutes": 300,
                    "starts_at": None,
                    "resets_at": "2026-08-08T15:00:00+00:00",
                }
            ],
        }
    ],
    "observed_at": "2026-08-08T10:00:00+00:00",
}

CODEX_ERROR_PAYLOAD = {
    "accounts": [
        {
            "snapshot_id": "snapshot-error",
            "dedup_key": "dedup-error",
            "provider": "openai",
            "account_label": "Codex",
            "plan_label": None,
            "host_id": "mac-mini",
            "usage_status": "supported",
            "status": "error",
            "observed_at": "2026-08-08T10:05:00+00:00",
            "source": "codex-app-server",
            "error_category": "timeout",
            "windows": [],
        }
    ],
    "observed_at": "2026-08-08T10:05:00+00:00",
}


def _relabelled_payload(payload, *, snapshot_id, dedup_key):
    account = {
        **payload["accounts"][0],
        "snapshot_id": snapshot_id,
        "dedup_key": dedup_key,
    }
    return {**payload, "accounts": [account]}


@pytest.fixture
def provider_service(tmp_path):
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    return ProviderUsageService(duckdb_path, parquet_dir)


@pytest.fixture
def provider_host():
    return SimpleNamespace(
        host_id="mac-mini",
        local_url="http://127.0.0.1:7081",
        tailscale_url=None,
    )


@pytest.fixture
def fake_codex_app_server(tmp_path):
    """A JSONL app-server double exercising the public RPC boundary."""
    script = Path(tmp_path) / "fake_codex_app_server.py"
    script.write_text("""\
import json
import sys
import time

mode = sys.argv[1]
for line in sys.stdin:
    request = json.loads(line)
    if mode == "timeout":
        print("Authorization: Bearer top-secret-token", file=sys.stderr, flush=True)
        time.sleep(30)
    if mode == "stderr_flood":
        print("diagnostic " * 20000, file=sys.stderr, flush=True)
    if "id" not in request:
        continue
    if mode == "stdout_flood":
        print(json.dumps({"id": request["id"], "result": {"blob": "x" * 1100000}}), flush=True)
        continue
    if mode == "stdout_multibyte_flood":
        payload = json.dumps(
            {"id": request["id"], "result": {"blob": "é" * 600000}},
            ensure_ascii=False,
        ).encode("utf-8")
        sys.stdout.buffer.write(payload + b"\\n")
        sys.stdout.buffer.flush()
        continue
    if request["method"] == "initialize":
        result = {"userAgent": "fake"}
    elif request["method"] == "account/read":
        result = {
            "account": {
                "type": "chatgpt",
                "email": "person@example.com",
                "planType": "plus",
            },
            "requiresOpenaiAuth": True,
        }
    elif request["method"] == "account/rateLimits/read":
        result = {
            ("rateLimitsByLimitId" if mode == "limit_id" else "rateLimits"): ({
                "codex": {
                    "primary": {
                        "usedPercent": 21,
                        "windowDurationMins": 10080,
                        "resetsAt": 1795592148,
                    }
                }
            } if mode == "limit_id" else {
                "primary": {
                    "usedPercent": 25,
                    "windowDurationMins": 15,
                    "resetsAt": 1730947200,
                },
                "secondary": {
                    "usedPercent": 60,
                    "windowDurationMins": 10080,
                    "resetsAt": 1731552000,
                },
            })
        }
    elif request["method"] == "model/list":
        result = {
            "data": [
                {
                    "model": "gpt-5.6-terra",
                    "displayName": "GPT-5.6 Terra",
                }
            ],
            "nextCursor": None,
        }
    else:
        continue
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
""")
    return SimpleNamespace(
        command=(sys.executable, "-u", str(script), "success"),
        timeout_command=(sys.executable, "-u", str(script), "timeout"),
        noisy_command=(sys.executable, "-u", str(script), "stderr_flood"),
        oversized_command=(sys.executable, "-u", str(script), "stdout_flood"),
        oversized_multibyte_command=(
            sys.executable,
            "-u",
            str(script),
            "stdout_multibyte_flood",
        ),
        limit_id_command=(sys.executable, "-u", str(script), "limit_id"),
    )


def test_provider_refresh_retires_a_label_the_host_stopped_reporting(
    provider_service, provider_host
):
    # A probe that fails before it can read the account falls back to the
    # "Codex" label, which becomes its own identity. Once the host starts
    # reporting the real account, the fallback must not linger as a second
    # card frozen at the failure.
    provider_service.refresh_host(provider_host, fetch=lambda host: CODEX_ERROR_PAYLOAD)
    provider_service.refresh_host(provider_host, fetch=lambda host: GOOD_PAYLOAD)

    openai = [
        account
        for account in provider_service.latest_accounts()
        if account.provider == "openai"
    ]

    assert [account.account_label for account in openai] == ["person@example.com"]


def test_provider_refresh_restores_a_retired_label_the_host_reports_again(
    provider_service, provider_host
):
    # Retirement follows the host, it is not a tombstone: an account that comes
    # back (a re-login under the earlier identity) has to project again.
    provider_service.refresh_host(provider_host, fetch=lambda host: CODEX_ERROR_PAYLOAD)
    provider_service.refresh_host(provider_host, fetch=lambda host: GOOD_PAYLOAD)

    returning = _relabelled_payload(
        {
            **GOOD_PAYLOAD,
            "accounts": [{**GOOD_PAYLOAD["accounts"][0], "account_label": "Codex"}],
        },
        snapshot_id="snapshot-returning",
        dedup_key="dedup-returning",
    )
    provider_service.refresh_host(provider_host, fetch=lambda host: returning)

    labels = {
        account.account_label
        for account in provider_service.latest_accounts()
        if account.provider == "openai"
    }

    assert labels == {"Codex"}


def test_provider_refresh_retires_only_within_the_reporting_host(provider_service):
    mac_mini = SimpleNamespace(
        host_id="mac-mini", local_url="http://127.0.0.1:7081", tailscale_url=None
    )
    nas = SimpleNamespace(
        host_id="nas", local_url="http://127.0.0.1:7082", tailscale_url=None
    )
    provider_service.refresh_host(nas, fetch=lambda host: CODEX_ERROR_PAYLOAD)
    provider_service.refresh_host(
        mac_mini,
        fetch=lambda host: _relabelled_payload(
            GOOD_PAYLOAD, snapshot_id="snapshot-mac", dedup_key="dedup-mac"
        ),
    )

    labels = {
        (account.host_id, account.account_label)
        for account in provider_service.latest_accounts()
        if account.provider == "openai"
    }

    # One host reporting a real account says nothing about another host.
    assert labels == {("mac-mini", "person@example.com"), ("nas", "Codex")}


def test_provider_window_rejects_negative_percent():
    with pytest.raises(ValueError, match="used_percent"):
        ProviderUsageWindow(kind="primary", used_percent=-1, resets_at=None)


def test_provider_window_rejects_naive_timestamps():
    with pytest.raises(ValueError, match="starts_at"):
        ProviderUsageWindow(
            kind="primary",
            used_percent=25,
            starts_at=datetime(2026, 8, 8, 10, 0),
        )


def test_provider_snapshot_rejects_naive_observation_time():
    with pytest.raises(ValueError, match="observed_at"):
        ProviderAccountSnapshot(
            snapshot_id="snapshot-1",
            dedup_key="dedup-1",
            provider="codex",
            account_label="Personal",
            plan_label=None,
            host_id="mac-mini",
            status="ok",
            observed_at=datetime(2026, 8, 8, 10, 0),
            windows=(),
            source="codex-cli",
        )


def test_provider_snapshot_rejects_missing_observation_time():
    with pytest.raises(ValueError, match="observed_at"):
        ProviderAccountSnapshot(
            snapshot_id="snapshot-1",
            dedup_key="dedup-1",
            provider="codex",
            account_label="Personal",
            plan_label=None,
            host_id="mac-mini",
            status="ok",
            observed_at=None,
            windows=(),
            source="codex-cli",
        )


def test_provider_snapshot_table_preserves_each_usage_window():
    observed_at = datetime(2026, 8, 8, 10, 0, tzinfo=timezone.utc)
    snapshot = ProviderAccountSnapshot(
        snapshot_id="snapshot-1",
        dedup_key="dedup-1",
        provider="codex",
        account_label="Personal",
        plan_label="Pro",
        host_id="mac-mini",
        status="ok",
        observed_at=observed_at,
        windows=(
            ProviderUsageWindow(kind="primary", used_percent=25.0),
            ProviderUsageWindow(
                kind="secondary",
                used_percent=60.0,
                window_minutes=10080,
            ),
        ),
        source="codex-cli",
    )

    rows = provider_snapshot_table(snapshot).to_pylist()

    assert [(row["window_kind"], row["used_percent"]) for row in rows] == [
        ("primary", 25.0),
        ("secondary", 60.0),
    ]


def test_provider_refresh_preserves_reported_account_harnesses(
    provider_service, provider_host
):
    payload = {
        **GOOD_PAYLOAD,
        "accounts": [{**GOOD_PAYLOAD["accounts"][0], "harnesses": ["reviewer"]}],
    }

    provider_service.refresh_host(provider_host, fetch=lambda _: payload)

    account = provider_service.latest_accounts()[0]
    assert account.harnesses == ("reviewer",)


def test_codex_probe_reads_plan_and_multiple_windows(fake_codex_app_server):
    snapshot = CodexUsageProbe(command=fake_codex_app_server.command).read()

    assert snapshot.provider == "openai"
    assert snapshot.plan_label == "plus"
    assert snapshot.account_label == "person@example.com"
    assert [(window.kind, window.used_percent) for window in snapshot.windows] == [
        ("primary", 25.0),
        ("secondary", 60.0),
    ]
    assert snapshot.windows[0].resets_at == datetime(
        2024, 11, 7, 2, 40, tzinfo=timezone.utc
    )


def test_codex_probe_reads_codex_limit_id_namespace(fake_codex_app_server):
    snapshot = CodexUsageProbe(command=fake_codex_app_server.limit_id_command).read()

    assert snapshot.status == "ok"
    assert [(window.kind, window.used_percent) for window in snapshot.windows] == [
        ("primary", 21.0)
    ]
    assert snapshot.windows[0].window_minutes == 10080
    assert snapshot.windows[0].resets_at == datetime(
        2026, 11, 25, 7, 35, 48, tzinfo=timezone.utc
    )


def test_codex_app_server_session_initializes_once_and_calls_multiple_methods(
    fake_codex_app_server,
):
    from drover.server.providers.codex_app_server import CodexAppServerSession

    with CodexAppServerSession(fake_codex_app_server.command, timeout_s=1) as client:
        account = client.request("account/read", {"refreshToken": False})
        models = client.request(
            "model/list", {"cursor": None, "includeHidden": False, "limit": 100}
        )

    assert account["account"]["email"] == "person@example.com"
    assert models["data"][0]["model"] == "gpt-5.6-terra"


def test_codex_app_server_transport_imports_in_a_fresh_process():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from drover.server.providers.codex_app_server import "
            "CodexAppServerSession",
        ],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_codex_app_server_session_rejects_oversized_stdout(
    fake_codex_app_server,
):
    from drover.server.providers.codex_app_server import (
        CodexAppServerError,
        CodexAppServerSession,
    )

    with pytest.raises(CodexAppServerError, match="protocol_error"):
        with CodexAppServerSession(
            fake_codex_app_server.oversized_command, timeout_s=1
        ):
            pass


def test_codex_app_server_session_applies_stdout_limit_to_encoded_bytes(
    fake_codex_app_server,
):
    from drover.server.providers.codex_app_server import (
        CodexAppServerError,
        CodexAppServerSession,
    )

    with pytest.raises(CodexAppServerError, match="protocol_error"):
        with CodexAppServerSession(
            fake_codex_app_server.oversized_multibyte_command, timeout_s=1
        ):
            pass


def test_codex_probe_separates_a_missing_cli_from_a_host_failure(tmp_path):
    # "unavailable" is also the host-level catch-all, so a CLI that is simply
    # not on the daemon's PATH needs its own category to stay actionable.
    snapshot = CodexUsageProbe(
        command=(str(tmp_path / "definitely-not-installed"), "app-server", "--stdio")
    ).read()

    assert snapshot.status == "error"
    assert snapshot.error_category == "cli_not_found"


def test_codex_probe_times_out_without_exposing_stderr(fake_codex_app_server):
    snapshot = CodexUsageProbe(
        command=fake_codex_app_server.timeout_command, timeout_s=0.05
    ).read()

    assert snapshot.status == "error"
    assert snapshot.error_category == "timeout"
    assert "top-secret-token" not in (snapshot.error_category or "")


def test_codex_probe_does_not_block_on_noisy_stderr(fake_codex_app_server):
    snapshot = CodexUsageProbe(
        command=fake_codex_app_server.noisy_command, timeout_s=1
    ).read()

    assert snapshot.status == "ok"
    assert snapshot.plan_label == "plus"


def test_codex_probe_kill_path_never_raises():
    """``_stop_process`` swallows a SIGKILL that does not take.

    Cleanup runs in ``read()``'s ``finally``, where an exception escapes the
    method rather than being caught by its own ``except`` clauses.
    ``_provider_usage`` calls the probe with no ``try`` and ``harnessd``'s
    ``do_GET`` has no wrapper, so anything escaping here means no HTTP
    response at all -- the Claude and Google cards go down with a Codex
    problem (drover#65).
    """
    from drover.server.providers.codex import _stop_process

    class _Stuck:
        stdin = None
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="codex", timeout=timeout or 0)

    _stop_process(_Stuck())


def test_codex_probe_close_failure_never_raises():
    """Closing stdin on a dead child raises BrokenPipeError; cleanup eats it."""
    from drover.server.providers.codex import _stop_process

    class _BrokenStdin:
        def close(self):
            raise BrokenPipeError(32, "Broken pipe")

    class _Dead:
        stdin = _BrokenStdin()

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    _stop_process(_Dead())


def test_codex_probe_failure_is_logged_with_its_category(caplog, tmp_path):
    """A transient failure must leave a trace naming the category.

    Without this a card flips to ``error`` and recovers with nothing recorded,
    so there is nothing to diagnose afterwards.
    """
    with caplog.at_level(logging.WARNING, logger="drover.server.providers.codex"):
        snapshot = CodexUsageProbe(
            command=(
                str(tmp_path / "definitely-not-installed"),
                "app-server",
                "--stdio",
            )
        ).read(host_id="mac-mini")

    assert snapshot.error_category == "cli_not_found"
    assert any("cli_not_found" in record.message for record in caplog.records)


def test_detected_agy_is_honest_when_quota_contract_is_unavailable():
    accounts = detect_provider_accounts({"harnesses": [{"id": "agy"}]})

    assert accounts[0].provider == "google"
    assert accounts[0].usage_status == "usage_unavailable"


def test_detected_cursor_marks_quota_as_unavailable():
    accounts = detect_provider_accounts({"harnesses": [{"id": "cursor"}]})

    assert [
        (account.provider, account.harnesses, account.usage_status)
        for account in accounts
    ] == [("cursor", ("cursor",), "usage_unavailable")]


def test_inventory_omits_disabled_harnesses_and_keeps_supported_codex():
    accounts = detect_provider_accounts(
        {
            "host_id": "mac-mini",
            "harnesses": [
                {"name": "codex", "enabled": True},
                {"name": "claude-code", "enabled": False},
            ],
        }
    )

    assert [(account.provider, account.usage_status) for account in accounts] == [
        ("openai", "supported")
    ]
    assert accounts[0].host_id == "mac-mini"


def test_claude_inventories_as_supported():
    detected = detect_provider_accounts(
        {"host_id": "mac-mini", "harnesses": ["claude-code", "agy"]}
    )
    by_provider = {d.provider: d for d in detected}

    assert by_provider["anthropic"].usage_status == "supported"
    assert by_provider["google"].usage_status == "usage_unavailable"


def test_last_good_provider_snapshot_survives_refresh_failure(
    provider_service, provider_host
):
    provider_service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)
    provider_service.refresh_host(
        provider_host,
        fetch=lambda _: (_ for _ in ()).throw(TimeoutError()),
    )

    account = provider_service.latest_accounts()[0]

    assert account.status == "stale"
    assert account.error_category == "timeout"
    assert account.windows[0].used_percent == 25.0


def test_codex_error_before_account_discovery_stales_existing_account(
    provider_service, provider_host
):
    provider_service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)
    provider_service.refresh_host(provider_host, fetch=lambda _: CODEX_ERROR_PAYLOAD)

    accounts = provider_service.latest_accounts()

    assert len(accounts) == 1
    assert accounts[0].account_label == "person@example.com"
    assert accounts[0].status == "stale"
    assert accounts[0].error_category == "timeout"
    assert accounts[0].windows[0].used_percent == 25.0


def test_empty_provider_inventory_stales_existing_host_accounts(
    provider_service, provider_host
):
    provider_service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)
    provider_service.refresh_host(
        provider_host,
        fetch=lambda _: {
            "accounts": [],
            "observed_at": "2026-08-08T10:05:00+00:00",
        },
    )

    accounts = provider_service.latest_accounts()

    assert len(accounts) == 1
    assert accounts[0].account_label == "person@example.com"
    assert accounts[0].status == "stale"
    assert accounts[0].error_category == "empty_inventory"


def test_not_configured_provider_is_excluded_from_fleet_quota_and_alerts(
    tmp_path, provider_host
):
    """A host that has Claude Code enabled but no login is not unhealthy."""
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    now = datetime(2026, 8, 8, 10, 0, tzinfo=timezone.utc)
    service = ProviderUsageService(duckdb_path, parquet_dir, clock=lambda: now)
    configured = {
        "accounts": [
            {
                "snapshot_id": "claude-good",
                "dedup_key": "claude-good",
                "provider": "anthropic",
                "account_label": "Claude Code",
                "plan_label": "max",
                "host_id": "mac-mini",
                "status": "ok",
                "observed_at": now.isoformat(),
                "source": "claude-oauth-usage",
                "error_category": None,
                "windows": [
                    {
                        "kind": "five_hour",
                        "used_percent": 25.0,
                        "limit_value": None,
                        "remaining_value": None,
                        "unit": None,
                        "window_minutes": 300,
                        "starts_at": None,
                        "resets_at": (now + timedelta(hours=5)).isoformat(),
                    }
                ],
            }
        ]
    }
    not_configured = {
        "accounts": [
            {
                **configured["accounts"][0],
                "snapshot_id": "claude-not-configured",
                "dedup_key": "claude-not-configured",
                "status": "not_configured",
                "windows": [],
                "error_category": "not_configured",
            }
        ]
    }

    service.refresh_host(provider_host, fetch=lambda _: configured)
    service.refresh_host(provider_host, fetch=lambda _: not_configured)

    assert service.latest_accounts() == []
    with duckdb.connect(str(duckdb_path)) as con:
        enabled = con.execute("""
            SELECT enabled FROM provider_connections
            WHERE provider = 'anthropic' AND host_id = 'mac-mini'
            """).fetchone()[0]
    assert enabled is False

    capacity = CockpitService(
        duckdb_path=None,
        provider_usage=service,
        connect=lambda: (_ for _ in ()).throw(RuntimeError("activity unavailable")),
    ).overview(AnalyticsFilters(days=7))["provider_capacity"]
    assert capacity["status"] == "ok"
    assert capacity["data"] == []


def test_login_refresh_needed_keeps_last_known_usage_and_its_age(
    tmp_path, provider_host
):
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    clock = [datetime(2026, 8, 8, 10, 0, tzinfo=timezone.utc)]
    service = ProviderUsageService(duckdb_path, parquet_dir, clock=lambda: clock[0])
    configured = {
        "accounts": [
            {
                "snapshot_id": "claude-good",
                "dedup_key": "claude-good",
                "provider": "anthropic",
                "account_label": "Claude Code",
                "plan_label": "max",
                "host_id": "mac-mini",
                "status": "ok",
                "observed_at": clock[0].isoformat(),
                "source": "claude-oauth-usage",
                "error_category": None,
                "windows": [
                    {
                        "kind": "five_hour",
                        "used_percent": 25.0,
                        "limit_value": None,
                        "remaining_value": None,
                        "unit": None,
                        "window_minutes": 300,
                        "starts_at": None,
                        "resets_at": (clock[0] + timedelta(hours=5)).isoformat(),
                    }
                ],
            }
        ]
    }
    refresh_needed = {
        "accounts": [
            {
                **configured["accounts"][0],
                "snapshot_id": "claude-refresh-needed",
                "dedup_key": "claude-refresh-needed",
                "status": "usage_unavailable",
                "windows": [],
                "error_category": "login_refresh_needed",
            }
        ]
    }

    service.refresh_host(provider_host, fetch=lambda _: configured)
    clock[0] += timedelta(minutes=5)
    service.refresh_host(provider_host, fetch=lambda _: refresh_needed)

    account = service.latest_accounts()[0]
    assert account.status == "stale"
    assert account.error_category == "login_refresh_needed"
    assert account.windows[0].used_percent == 25.0
    assert account.observed_at == datetime(2026, 8, 8, 10, 0, tzinfo=timezone.utc)
    assert account.freshness_age_seconds == 300


def test_authenticated_cursor_quota_unsupported_refresh_is_fresh_and_recovers(
    tmp_path, provider_host
):
    """A supported account can honestly lack a supported quota contract."""
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    clock = [datetime(2026, 11, 22, 15, 50, tzinfo=timezone.utc)]
    service = ProviderUsageService(
        duckdb_path,
        parquet_dir,
        clock=lambda: clock[0],
        freshness_threshold_seconds=300,
    )
    quota_unsupported = {
        "accounts": [
            {
                "snapshot_id": "cursor-account",
                "dedup_key": "cursor-account",
                "provider": "cursor",
                "account_label": "Cursor",
                "plan_label": None,
                "host_id": "mac-mini",
                "status": "usage_unavailable",
                "observed_at": clock[0].isoformat(),
                "source": "cursor-cli",
                "error_category": "quota_unsupported",
                "windows": [],
            }
        ]
    }

    service.refresh_host(provider_host, fetch=lambda _: quota_unsupported)

    account = service.latest_accounts()[0]
    assert account.status == "usage_unavailable"
    assert account.error_category == "quota_unsupported"
    assert account.windows == ()
    capacity = CockpitService(
        duckdb_path=None,
        provider_usage=service,
        connect=lambda: (_ for _ in ()).throw(RuntimeError("activity unavailable")),
    ).overview(AnalyticsFilters(days=7))["provider_capacity"]
    assert capacity["status"] == "ok"
    assert capacity["data"][0]["status"] == "usage_unavailable"
    assert capacity["data"][0]["error_category"] == "quota_unsupported"
    assert capacity["data"][0]["windows"] == ()

    # A restarting API can know the persisted heartbeat before its in-memory
    # relay has reattached. That is neither a provider failure nor evidence
    # that Cursor's documented quota contract changed, so it must leave this
    # truthful unsupported snapshot untouched.
    with pytest.raises(ProviderRefreshDeferred):
        service.refresh_host(
            provider_host,
            fetch=lambda _: (_ for _ in ()).throw(
                ProviderRefreshDeferred("relay_not_attached")
            ),
        )
    deferred = service.latest_accounts()[0]
    assert deferred.status == "usage_unavailable"
    assert deferred.error_category == "quota_unsupported"
    assert deferred.windows == ()

    clock[0] += timedelta(minutes=5)
    service.refresh_host(provider_host, fetch=lambda _: quota_unsupported)
    refreshed = service.latest_accounts()[0]
    assert refreshed.status == "usage_unavailable"
    assert refreshed.error_category == "quota_unsupported"
    assert refreshed.observed_at == clock[0]
    with duckdb.connect(str(duckdb_path)) as con:
        connection = con.execute("""
            SELECT last_attempt_at, last_success_at, error_category
            FROM provider_connections
            WHERE provider = 'cursor' AND account_label = 'Cursor'
              AND host_id = 'mac-mini'
            """).fetchone()
    assert connection == (clock[0], clock[0], None)

    clock[0] += timedelta(minutes=1)
    timeout = {
        "accounts": [
            {
                **quota_unsupported["accounts"][0],
                "snapshot_id": "cursor-timeout",
                "dedup_key": "cursor-timeout",
                "status": "error",
                "observed_at": clock[0].isoformat(),
                "error_category": "timeout",
            }
        ]
    }
    service.refresh_host(provider_host, fetch=lambda _: timeout)
    failed = service.latest_accounts()[0]
    assert failed.status == "stale"
    assert failed.error_category == "timeout"
    with duckdb.connect(str(duckdb_path)) as con:
        connection = con.execute("""
            SELECT last_attempt_at, last_success_at, error_category
            FROM provider_connections
            WHERE provider = 'cursor' AND account_label = 'Cursor'
              AND host_id = 'mac-mini'
            """).fetchone()
    assert connection == (
        clock[0],
        clock[0] - timedelta(minutes=1),
        "timeout",
    )

    clock[0] += timedelta(minutes=1)
    service.refresh_host(provider_host, fetch=lambda _: quota_unsupported)
    recovered = service.latest_accounts()[0]
    assert recovered.status == "usage_unavailable"
    assert recovered.error_category == "quota_unsupported"
    assert recovered.windows == ()


def test_provider_refresh_is_atomic_deduplicated_and_records_every_attempt(
    provider_service, provider_host
):
    provider_service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)
    provider_service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)

    # Snapshots live under a `date=` partition now; the assertion is still
    # that one part was written for the refresh.
    snapshot_dir = provider_service.parquet_dir / "provider_usage_snapshots"
    parts = [
        path
        for path in snapshot_dir.rglob("*.parquet")
        if path.parent.name.startswith("date=")
    ]
    temporary_parts = list(snapshot_dir.rglob("*.tmp"))
    con = duckdb.connect(str(provider_service.duckdb_path))
    try:
        snapshot_count = con.execute(
            "SELECT count(DISTINCT snapshot_id) FROM provider_usage_snapshots"
        ).fetchone()[0]
        connection = con.execute("""
            SELECT last_attempt_at, last_success_at, error_category
            FROM provider_connections
            WHERE provider = 'openai'
              AND account_label = 'person@example.com'
              AND host_id = 'mac-mini'
            """).fetchone()
    finally:
        con.close()

    assert len(parts) == 1
    assert temporary_parts == []
    assert snapshot_count == 1
    assert connection[0] is not None
    assert connection[1] is not None
    assert connection[2] is None


def test_identical_success_advances_effective_freshness_without_new_snapshot(
    tmp_path, provider_host
):
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    clock = [datetime(2026, 8, 8, 10, 1, tzinfo=timezone.utc)]
    service = ProviderUsageService(
        duckdb_path,
        parquet_dir,
        clock=lambda: clock[0],
        freshness_threshold_seconds=300,
    )

    service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)
    clock[0] += timedelta(minutes=2)
    service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)

    account = service.latest_accounts()
    parts = [
        path
        for path in (parquet_dir / "provider_usage_snapshots").rglob("*.parquet")
        if path.parent.name.startswith("date=")
    ]
    with duckdb.connect(str(duckdb_path)) as con:
        snapshot_count = con.execute(
            "SELECT count(DISTINCT snapshot_id) FROM provider_usage_snapshots"
        ).fetchone()[0]

    assert len(account) == 1
    assert account[0].status == "ok"
    assert account[0].observed_at == clock[0]
    assert account[0].provider_observed_at == datetime(
        2026, 8, 8, 10, tzinfo=timezone.utc
    )
    assert account[0].freshness_age_seconds == 0
    assert len(parts) == 1
    assert snapshot_count == 1

    overview = CockpitService(
        duckdb_path=None,
        provider_usage=service,
        connect=lambda: (_ for _ in ()).throw(RuntimeError("activity unavailable")),
    ).overview(AnalyticsFilters(days=7))
    capacity = overview["provider_capacity"]
    assert capacity["status"] == "ok"
    assert capacity["observed_at"] == clock[0]
    assert capacity["data"][0]["provider_observed_at"] == datetime(
        2026, 8, 8, 10, tzinfo=timezone.utc
    )


def test_success_older_than_injected_threshold_is_explicitly_stale(
    tmp_path, provider_host
):
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    clock = [datetime(2026, 8, 8, 10, 1, tzinfo=timezone.utc)]
    service = ProviderUsageService(
        duckdb_path,
        parquet_dir,
        clock=lambda: clock[0],
        freshness_threshold_seconds=300,
    )
    service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)

    clock[0] += timedelta(seconds=301)
    account = service.latest_accounts()[0]

    assert account.status == "stale"
    assert account.error_category == "freshness_expired"
    assert account.freshness_age_seconds == 301


def test_success_within_threshold_is_not_falsely_stale(tmp_path, provider_host):
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    clock = [datetime(2026, 8, 8, 10, 1, tzinfo=timezone.utc)]
    service = ProviderUsageService(
        duckdb_path,
        parquet_dir,
        clock=lambda: clock[0],
        freshness_threshold_seconds=300,
    )
    service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)

    clock[0] += timedelta(seconds=299)
    account = service.latest_accounts()[0]

    assert account.status == "ok"
    assert account.error_category is None
    assert account.freshness_age_seconds == 299


def test_expired_provider_reported_window_marks_account_stale(tmp_path, provider_host):
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    clock = [datetime(2026, 8, 8, 10, 1, tzinfo=timezone.utc)]
    service = ProviderUsageService(
        duckdb_path,
        parquet_dir,
        clock=lambda: clock[0],
        freshness_threshold_seconds=86_400,
    )
    service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)

    clock[0] = datetime(2026, 8, 8, 15, 0, 1, tzinfo=timezone.utc)
    account = service.latest_accounts()[0]

    assert account.status == "stale"
    assert account.error_category == "provider_window_expired"
    assert account.windows[0].resets_at == datetime(2026, 8, 8, 15, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "host_status,category", [("offline", "host_offline"), ("retired", "host_retired")]
)
def test_offline_host_stales_immediately_and_recovery_clears_status(
    tmp_path, provider_host, host_status, category
):
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    service = ProviderUsageService(
        duckdb_path,
        parquet_dir,
        clock=lambda: datetime(2026, 8, 8, 10, 1, tzinfo=timezone.utc),
        freshness_threshold_seconds=300,
    )

    # A real HarnessHost, not a namespace double: the refresh loop calls
    # is_stale() on whatever the registry yields, and the registry only ever
    # yields these. last_seen_at stays fresh so this test isolates status.
    def _host(status):
        return HarnessHost(
            host_id=provider_host.host_id,
            display_name="Mac Mini",
            kind="macos",
            status=status,
            connection_kind="direct",
            local_url=provider_host.local_url,
            tailscale_url=provider_host.tailscale_url,
            last_seen_at=datetime.now(timezone.utc),
        )

    current = [_host("online")]

    class _Registry:
        def list_hosts(self):
            return [current[0]]

    refreshes = []
    monotonic_clock = [0.0]
    loop = ProviderRefreshLoop(
        provider_usage=service,
        registry=_Registry(),
        shutdown_event=threading.Event(),
        interval_seconds=300,
        clock=lambda: monotonic_clock[0],
        fetch=lambda item: refreshes.append(item.host_id) or GOOD_PAYLOAD,
    )

    loop.run_once()
    current[0] = _host(host_status)
    monotonic_clock[0] = 10
    loop.run_once()
    offline = service.latest_accounts()[0]
    current[0] = _host("online")
    monotonic_clock[0] = 20
    loop.run_once()
    recovered = service.latest_accounts()[0]

    assert offline.status == "stale"
    assert offline.error_category == category
    assert recovered.status == "ok"
    assert recovered.error_category is None
    assert refreshes == ["mac-mini", "mac-mini"]


def test_provider_refresh_loop_skips_stale_host(tmp_path):
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=tmp_path / "drover.duckdb")
    service = ProviderUsageService(
        duckdb_path=tmp_path / "drover.duckdb",
        parquet_dir=tmp_path / "parquet",
    )
    now = datetime.now(timezone.utc)
    fresh_host = HarnessHost(
        host_id="gpu-pc",
        display_name="GPU PC",
        kind="linux",
        status="online",
        connection_kind="direct",
        last_seen_at=now,
    )
    stale_host = HarnessHost(
        host_id="gpu-pc",
        display_name="GPU PC",
        kind="linux",
        status="online",
        connection_kind="direct",
        last_seen_at=now - timedelta(seconds=120),
    )
    current_host = [fresh_host]

    class _Registry:
        def list_hosts(self):
            return [current_host[0]]

    refreshes = []
    monotonic_clock = [0.0]
    payload = {
        **GOOD_PAYLOAD,
        "accounts": [
            {
                **GOOD_PAYLOAD["accounts"][0],
                "host_id": "gpu-pc",
                "observed_at": now.isoformat(),
                "windows": [
                    {
                        "window_kind": "primary",
                        "window_label": "5 hours",
                        "reset_at": (now + timedelta(hours=5)).isoformat(),
                        "used_percent": 12.5,
                        "used_tokens": 125,
                        "limit_tokens": 1000,
                    }
                ],
            }
        ],
    }
    loop = ProviderRefreshLoop(
        provider_usage=service,
        registry=_Registry(),
        shutdown_event=threading.Event(),
        interval_seconds=300,
        clock=lambda: monotonic_clock[0],
        fetch=lambda item: refreshes.append(item.host_id) or payload,
    )

    # Initial run when host is fresh - probes and succeeds
    loop.run_once()
    assert refreshes == ["gpu-pc"]
    assert service.latest_accounts()[0].status == "ok"

    # Host becomes stale - refresh loop skips probe and marks offline
    current_host[0] = stale_host
    monotonic_clock[0] = 10.0
    loop.run_once()
    assert refreshes == ["gpu-pc"]  # No second probe!
    accounts = service.latest_accounts()
    assert len(accounts) == 1
    assert accounts[0].status == "stale"
    assert accounts[0].error_category == "host_offline"

    # Host heartbeats again -- probing has to resume on its own. Nothing in the
    # hub clears the skip, so if the fresh last_seen_at did not re-enable the
    # probe the host would stay dark forever with no error anywhere to show it.
    current_host[0] = HarnessHost(
        host_id="gpu-pc",
        display_name="GPU PC",
        kind="linux",
        status="online",
        connection_kind="direct",
        last_seen_at=datetime.now(timezone.utc),
    )
    monotonic_clock[0] = 20.0
    loop.run_once()
    assert refreshes == ["gpu-pc", "gpu-pc"]
    recovered = service.latest_accounts()
    assert len(recovered) == 1
    assert recovered[0].status == "ok"
    assert recovered[0].error_category is None


def _dark_relay_fixture():
    path = (
        Path(__file__).parent / "fixtures" / "providers" / "work-laptop-dark-relay.json"
    )
    return json.loads(path.read_text())


def test_dark_relay_host_is_host_offline_not_its_last_probe_error(tmp_path):
    """The reference hub's work-laptop: relay, probe failed, then went dark.

    Relay hosts used to be exempt from the stale skip, so the loop kept
    probing, every probe failed as `unavailable`, and the 6-day-old reading was
    never tagged `host_offline` -- the one category Home collapsed by age.
    """
    fixture = _dark_relay_fixture()
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=tmp_path / "drover.duckdb")
    clock = [datetime.fromisoformat(fixture["last_success_at"])]
    service = ProviderUsageService(
        tmp_path / "drover.duckdb", tmp_path / "parquet", clock=lambda: clock[0]
    )
    heartbeat_age = [timedelta(0)]

    class _Registry:
        def list_hosts(self):
            # last_seen_at is relative to the wall clock the loop reads.
            return [
                HarnessHost(
                    **fixture["host"],
                    last_seen_at=datetime.now(timezone.utc) - heartbeat_age[0],
                )
            ]

    probes = []
    responses = [fixture["payload"], RuntimeError("unavailable")]

    def _fetch(host):
        probes.append(host.host_id)
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monotonic_clock = [0.0]
    loop = ProviderRefreshLoop(
        provider_usage=service,
        registry=_Registry(),
        shutdown_event=threading.Event(),
        interval_seconds=300,
        clock=lambda: monotonic_clock[0],
        fetch=_fetch,
    )

    loop.run_once()
    clock[0] = datetime.fromisoformat(fixture["last_probe_failure_at"])
    monotonic_clock[0] = 301.0
    loop.run_once()
    failed = service.latest_accounts()[0]
    assert (failed.status, failed.error_category) == ("stale", "unavailable")

    clock[0] = datetime.fromisoformat(fixture["now"])
    heartbeat_age[0] = clock[0] - datetime.fromisoformat(fixture["last_heartbeat_at"])
    monotonic_clock[0] = 602.0
    loop.run_once()
    account = service.latest_accounts()[0]

    assert probes == ["work-laptop", "work-laptop"]  # no probe once dark
    assert account.host_id == "work-laptop"
    assert account.status == "stale"
    assert account.error_category == "host_offline"
    assert account.observed_at == datetime.fromisoformat(fixture["last_success_at"])


def test_relay_host_with_a_fresh_heartbeat_is_still_probed(tmp_path):
    """A relay host that is heartbeating is probed like any other host."""
    fixture = _dark_relay_fixture()
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=tmp_path / "drover.duckdb")
    service = ProviderUsageService(tmp_path / "drover.duckdb", tmp_path / "parquet")

    class _Registry:
        def list_hosts(self):
            return [
                HarnessHost(
                    **fixture["host"],
                    last_seen_at=datetime.now(timezone.utc) - timedelta(seconds=10),
                )
            ]

    probes = []
    loop = ProviderRefreshLoop(
        provider_usage=service,
        registry=_Registry(),
        shutdown_event=threading.Event(),
        interval_seconds=300,
        clock=lambda: 0.0,
        fetch=lambda host: probes.append(host.host_id) or fixture["payload"],
    )
    loop.run_once()

    assert probes == ["work-laptop"]


def test_provider_refresh_retries_after_relay_admission_without_hiding_failures(
    tmp_path,
):
    """Only the typed bridge admission gap is deferred after API restart."""

    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    wall_clock = [datetime(2026, 11, 22, 17, 10, tzinfo=timezone.utc)]
    monotonic_clock = [0.0]
    service = ProviderUsageService(
        duckdb_path, parquet_dir, clock=lambda: wall_clock[0]
    )
    host = HarnessHost(
        host_id="relay-host",
        display_name="Relay host",
        kind="macos",
        status="online",
        connection_kind="relay",
        last_seen_at=datetime.now(timezone.utc),
    )

    class _Registry:
        def list_hosts(self):
            return [host]

    state = {"attached": True, "fail": False}

    def _payload():
        account = {**GOOD_PAYLOAD["accounts"][0], "host_id": host.host_id}
        account["observed_at"] = wall_clock[0].isoformat()
        account["windows"] = [
            {
                **account["windows"][0],
                "resets_at": (wall_clock[0] + timedelta(hours=5)).isoformat(),
            }
        ]
        return {"accounts": [account], "observed_at": wall_clock[0].isoformat()}

    def _fetch(_host):
        if not state["attached"]:
            raise ProviderRefreshDeferred("relay_not_attached")
        if state["fail"]:
            raise RuntimeError("unavailable")
        return _payload()

    loop = ProviderRefreshLoop(
        provider_usage=service,
        registry=_Registry(),
        shutdown_event=threading.Event(),
        interval_seconds=300,
        clock=lambda: monotonic_clock[0],
        fetch=_fetch,
    )

    loop.run_once()
    state["attached"] = False
    wall_clock[0] += timedelta(seconds=1)
    monotonic_clock[0] = 301.0
    loop.run_once()
    deferred = service.latest_accounts()[0]
    assert (deferred.status, deferred.error_category) == ("ok", None)

    state["attached"] = True
    wall_clock[0] += timedelta(seconds=1)
    monotonic_clock[0] = 302.0
    loop.run_once()
    recovered = service.latest_accounts()[0]
    assert (recovered.status, recovered.error_category) == ("ok", None)
    assert recovered.observed_at == wall_clock[0]

    state["fail"] = True
    wall_clock[0] += timedelta(seconds=1)
    monotonic_clock[0] = 603.0
    loop.run_once()
    failed = service.latest_accounts()[0]
    assert (failed.status, failed.error_category) == ("stale", "unavailable")


def test_observed_exhausted_persists_in_latest_accounts_until_reset_passes(tmp_path):
    """An observed_exhausted snapshot remains active until its reset passes."""
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=tmp_path / "drover.duckdb")
    t0 = datetime(2026, 8, 10, 10, 0, 0, tzinfo=timezone.utc)
    current_time = [t0]
    service = ProviderUsageService(
        tmp_path / "drover.duckdb",
        tmp_path / "parquet",
        clock=lambda: current_time[0],
    )
    host = SimpleNamespace(
        host_id="mac-mini", local_url="http://127.0.0.1:7081", tailscale_url=None
    )

    reset_time = t0 + timedelta(hours=2)
    exhausted_payload = {
        "accounts": [
            {
                "snapshot_id": "snap-exhausted",
                "dedup_key": "dedup-exhausted",
                "provider": "google",
                "account_label": "user@example.com",
                "plan_label": None,
                "host_id": "mac-mini",
                "status": "observed_exhausted",
                "observed_at": t0.isoformat(),
                "source": "observed_429",
                "error_category": None,
                "windows": [
                    {
                        "kind": "five_hour_claude_gpt",
                        "used_percent": 100.0,
                        "limit_value": None,
                        "remaining_value": 0.0,
                        "unit": None,
                        "window_minutes": 300,
                        "starts_at": None,
                        "resets_at": reset_time.isoformat(),
                    }
                ],
            }
        ],
        "observed_at": t0.isoformat(),
    }

    service.refresh_host(host, fetch=lambda _: exhausted_payload)

    # 15 minutes later: freshness threshold (300s / 5m) has passed, but reset has not.
    # Status must remain observed_exhausted.
    current_time[0] = t0 + timedelta(minutes=15)
    accounts = service.latest_accounts()
    assert len(accounts) == 1
    assert accounts[0].status == "observed_exhausted"
    assert accounts[0].source == "observed_429"

    # After reset passes: status transitions to stale (provider_window_expired)
    current_time[0] = reset_time + timedelta(minutes=1)
    accounts = service.latest_accounts()
    assert len(accounts) == 1
    assert accounts[0].status == "stale"
    assert accounts[0].error_category == "provider_window_expired"


@pytest.mark.parametrize(
    "failure", ["transport", "protocol", "empty", "provider", "missing_transport"]
)
def test_optional_quota_refresh_preserves_prior_state(
    provider_service, provider_host, failure
):
    from drover.server.harness.registry import HarnessRegistry
    from drover.server.mcp.tools import drover_provider_quota

    now = datetime.fromisoformat(GOOD_PAYLOAD["observed_at"])
    provider_service.clock = lambda: now
    provider_service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)
    HarnessRegistry(provider_service.duckdb_path).register_host(
        host_id=provider_host.host_id,
        display_name="Synthetic host",
        kind="mac",
    )
    before = provider_service.latest_accounts()
    con = duckdb.connect(str(provider_service.duckdb_path))
    connections_before = con.execute("SELECT * FROM provider_connections").fetchall()
    con.close()

    def fetch(host):
        if failure == "transport":
            raise TimeoutError("private diagnostic must not escape")
        if failure == "protocol":
            return {"accounts": "invalid"}
        if failure == "empty":
            return {"accounts": []}
        return CODEX_ERROR_PAYLOAD

    result = drover_provider_quota(
        duckdb_path=provider_service.duckdb_path,
        service=provider_service,
        fresh=True,
        fetch=None if failure == "missing_transport" else fetch,
        now=now,
    )
    category = {
        "transport": "timeout",
        "protocol": "protocol_error",
        "empty": "empty_inventory",
        "provider": "provider_error",
        "missing_transport": "transport_unavailable",
    }[failure]
    assert result["refresh_errors"] == [
        {"host_id": provider_host.host_id, "error_category": category}
    ]
    assert result["accounts"][0]["status"] == "ok"
    assert provider_service.latest_accounts() == before
    con = duckdb.connect(str(provider_service.duckdb_path))
    assert (
        con.execute("SELECT * FROM provider_connections").fetchall()
        == connections_before
    )
    con.close()


def test_optional_quota_refresh_persists_healthy_provider_despite_other_failure(
    provider_service, provider_host
):
    from drover.server.harness.registry import HarnessRegistry
    from drover.server.mcp.tools import drover_provider_quota

    now = datetime.fromisoformat(GOOD_PAYLOAD["observed_at"])
    provider_service.clock = lambda: now
    old_openai = {**GOOD_PAYLOAD["accounts"][0], "account_label": "old-codex"}
    old_claude = {
        **GOOD_PAYLOAD["accounts"][0],
        "snapshot_id": "old-claude",
        "dedup_key": "old-claude",
        "provider": "anthropic",
        "account_label": "claude-person",
    }
    provider_service.refresh_host(
        provider_host, fetch=lambda _: {"accounts": [old_openai, old_claude]}
    )
    HarnessRegistry(provider_service.duckdb_path).register_host(
        host_id=provider_host.host_id, display_name="Synthetic host", kind="mac"
    )
    before = {
        account.provider: account for account in provider_service.latest_accounts()
    }
    con = duckdb.connect(str(provider_service.duckdb_path))
    claude_connection = con.execute(
        "SELECT * FROM provider_connections WHERE provider = 'anthropic'"
    ).fetchall()
    con.close()

    now += timedelta(minutes=1)
    fresh_openai = {
        **GOOD_PAYLOAD["accounts"][0],
        "snapshot_id": "fresh-codex",
        "dedup_key": "fresh-codex",
        "observed_at": now.isoformat(),
        "windows": [{**GOOD_PAYLOAD["accounts"][0]["windows"][0], "used_percent": 23}],
    }
    failed_claude = {
        **CODEX_ERROR_PAYLOAD["accounts"][0],
        "provider": "anthropic",
        "account_label": "Claude Code",
        "error_category": "login_refresh_needed",
    }
    result = drover_provider_quota(
        duckdb_path=provider_service.duckdb_path,
        service=provider_service,
        fresh=True,
        fetch=lambda _: {"accounts": [fresh_openai, failed_claude]},
        now=now,
        timeout_s=20,
    )

    assert result["refresh_errors"] == [
        {"host_id": provider_host.host_id, "error_category": "provider_error"}
    ]
    assert "codex: 23%" in result["routing_hint"]
    after = {
        account.provider: account for account in provider_service.latest_accounts()
    }
    assert after["openai"].snapshot_id == "fresh-codex"
    assert after["openai"].status == "ok"
    assert after["anthropic"].snapshot_id == before["anthropic"].snapshot_id
    assert after["anthropic"].observed_at == before["anthropic"].observed_at
    assert after["anthropic"].windows == before["anthropic"].windows
    con = duckdb.connect(str(provider_service.duckdb_path))
    assert (
        con.execute(
            "SELECT * FROM provider_connections WHERE provider = 'anthropic'"
        ).fetchall()
        == claude_connection
    )
    assert con.execute(
        "SELECT enabled FROM provider_connections WHERE account_label = 'old-codex'"
    ).fetchone() == (False,)
    assert con.execute(
        "SELECT COUNT(*) FROM provider_usage_snapshots WHERE status = 'error'"
    ).fetchone() == (0,)
    con.close()


def test_optional_partial_account_failure_does_not_retire_last_good_identity(
    provider_service, provider_host
):
    now = datetime.fromisoformat(GOOD_PAYLOAD["observed_at"])
    provider_service.clock = lambda: now
    provider_service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)
    another_account = {
        **GOOD_PAYLOAD["accounts"][0],
        "snapshot_id": "second-subscription",
        "dedup_key": "second-subscription",
        "account_label": "second-person",
    }
    with pytest.raises(RuntimeError, match="^provider_error$"):
        provider_service.refresh_host(
            provider_host,
            fetch=lambda _: {
                "accounts": [another_account, *CODEX_ERROR_PAYLOAD["accounts"]]
            },
            record_failures=False,
        )
    assert {
        account.account_label for account in provider_service.latest_accounts()
    } == {
        "person@example.com",
        "second-person",
    }


def test_optional_quota_refresh_background_failure_preserves_prior_state(
    provider_service, provider_host
):
    from drover.server.harness.registry import HarnessRegistry
    from drover.server.mcp.tools import drover_provider_quota

    now = datetime.fromisoformat(GOOD_PAYLOAD["observed_at"])
    provider_service.clock = lambda: now
    provider_service.refresh_host(provider_host, fetch=lambda _: GOOD_PAYLOAD)
    HarnessRegistry(provider_service.duckdb_path).register_host(
        host_id=provider_host.host_id,
        display_name="Synthetic host",
        kind="mac",
    )
    before = provider_service.latest_accounts()
    release = threading.Event()
    finished = threading.Event()
    original = provider_service.refresh_host

    def tracked_refresh(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    provider_service.refresh_host = tracked_refresh

    def fetch(host):
        release.wait(5)
        raise TimeoutError()

    try:
        result = drover_provider_quota(
            duckdb_path=provider_service.duckdb_path,
            service=provider_service,
            fresh=True,
            fetch=fetch,
            timeout_s=0.01,
            now=now,
        )
        assert result["refresh_errors"] == [
            {"host_id": provider_host.host_id, "error_category": "timeout"}
        ]
    finally:
        release.set()
    assert finished.wait(5)
    assert provider_service.latest_accounts() == before


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, 20.0),
        ("35.5", 35.5),
        ("0", 20.0),
        ("-1", 20.0),
        ("nan", 20.0),
        ("inf", 20.0),
        ("invalid", 20.0),
    ],
)
def test_codex_probe_timeout_environment(monkeypatch, raw, expected):
    from drover.server.providers.codex import CODEX_USAGE_TIMEOUT_ENV

    monkeypatch.delenv(CODEX_USAGE_TIMEOUT_ENV, raising=False)
    if raw is not None:
        monkeypatch.setenv(CODEX_USAGE_TIMEOUT_ENV, raw)
    assert CodexUsageProbe().timeout_s == expected
    assert CodexUsageProbe(timeout_s=0.25).timeout_s == 0.25


def test_codex_probe_uses_selected_nvm_node_and_logs_version(
    tmp_path, monkeypatch, caplog
):
    nvm_bin = tmp_path / ".nvm/versions/node/v24.19.0/bin"
    nvm_bin.mkdir(parents=True)
    node = nvm_bin / "node"
    node.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    node.chmod(0o755)
    codex = nvm_bin / "codex"
    codex.write_text("""#!/usr/bin/env node
import json
import sys
if "--version" in sys.argv:
    print("codex-cli 0.160.1")
    sys.exit(0)
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    result = {}
    if request["method"] == "account/read":
        assert request["params"] == {"refreshToken": False}
        result = {"account": {"email": "private@example.invalid", "planType": "plus"}}
    elif request["method"] == "account/rateLimits/read":
        result = {"rateLimits": {"primary": {"usedPercent": 25}}}
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
""")
    codex.chmod(0o755)
    # The daemon has no Node on PATH. The chosen CLI must carry its own runtime.
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    probe = CodexUsageProbe((str(codex), "app-server", "--stdio"))
    with caplog.at_level(logging.INFO):
        assert probe.read().status == "ok"
        assert probe.read().status == "ok"
    assert caplog.text.count("version=0.160.1") == 1
    assert f"executable={codex}" in caplog.text
    for phase in ("startup", "initialize", "account/read", "account/rateLimits/read"):
        assert f"phase={phase}" in caplog.text
    assert "private@example.invalid" not in caplog.text


@pytest.mark.parametrize("timeout_s, expected", [(0.5, "timeout"), (2.0, None)])
def test_codex_probe_timeout_is_one_total_budget(tmp_path, caplog, timeout_s, expected):
    script = tmp_path / "slow.py"
    script.write_text("""import json
import sys
import time
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    time.sleep(0.2)
    result = {"account": {"planType": "plus"}, "rateLimits": {"primary": {"usedPercent": 25}}}
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
""")
    from time import monotonic

    probe = CodexUsageProbe((sys.executable, "-u", str(script)), timeout_s=timeout_s)
    started = monotonic()
    with caplog.at_level(logging.INFO):
        snapshot = probe.read()
    assert monotonic() - started < 2
    assert snapshot.error_category == expected
    if expected:
        assert "status=timeout" in caplog.text
    else:
        assert "phase=account/rateLimits/read" in caplog.text


def test_latest_accounts_filters_historical_unsupported_anthropic_windows(
    provider_service, provider_host
):
    payload = {
        "accounts": [
            {
                **GOOD_PAYLOAD["accounts"][0],
                "provider": "anthropic",
                "windows": [
                    {"kind": "five_hour", "used_percent": 20, "window_minutes": 300},
                    {"kind": "extra_usage", "used_percent": 100},
                    {"kind": "iguana_necktie", "used_percent": 100},
                    {"kind": "nimbus_quill", "used_percent": 100},
                ],
            }
        ]
    }
    provider_service.refresh_host(provider_host, fetch=lambda host: payload)
    account = provider_service.latest_accounts()[0]
    assert {w.kind for w in account.windows} == {"five_hour", "extra_usage"}


def test_latest_accounts_only_fetches_winning_windows_from_history(
    provider_service, monkeypatch
):
    """An arbitrarily long history must not cross into Python on every overview."""
    from drover.server.providers import service

    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    provider_service.clock = lambda: now

    def snapshot(key, minutes, *, host="studio", status="ok"):
        return ProviderAccountSnapshot(
            snapshot_id=key,
            dedup_key=key,
            provider="openai",
            account_label="shared",
            plan_label=None,
            host_id=host,
            status=status,
            observed_at=now - timedelta(minutes=minutes),
            windows=(
                (
                    ProviderUsageWindow("secondary", 35),
                    ProviderUsageWindow("primary", 20),
                )
                if status == "ok"
                else ()
            ),
            source="codex-app-server",
        )

    provider_service._persist_new_snapshots(
        (
            *(snapshot(f"older-{i}", i) for i in range(3, 103)),
            snapshot("b", 2),
            snapshot("a", 2),
            snapshot("newer-error", 1, status="error"),
        ),
        host_id="studio",
    )
    provider_service._persist_new_snapshots(
        (
            snapshot("old-failure", 2, host="laptop", status="error"),
            snapshot("failure", 1, host="laptop", status="error"),
        ),
        host_id="laptop",
    )
    fetched = []
    read_rows = service._rows

    def count_windows(cursor):
        rows = read_rows(cursor)
        fetched.extend(row["snapshot_id"] for row in rows if "window_kind" in row)
        return rows

    monkeypatch.setattr(service, "_rows", count_windows)
    accounts = provider_service.latest_accounts()

    assert [(a.host_id, a.snapshot_id, a.status) for a in accounts] == [
        ("laptop", "failure", "error"),
        ("studio", "a", "ok"),
    ]
    assert [(w.kind, w.used_percent) for w in accounts[1].windows] == [
        ("primary", 20),
        ("secondary", 35),
    ]
    assert sorted(fetched) == ["a", "a", "failure"]
