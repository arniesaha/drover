"""Exercise the public registry: a newly registered read must declare caps."""

import asyncio
import json
import threading
from dataclasses import replace

import pytest

from drover.server.mcp import tools
from drover.server.mcp.contract import READ_CAPS, ReadAdmission, serialized_bytes
from drover.server.mcp.server import build_mcp_server
from drover.server.recall_bundle import RecallBundleService

pytestmark = pytest.mark.usefixtures("authenticated_mcp_builder")


def call(server, name, arguments):
    content = asyncio.run(server.call_tool(name, arguments))
    if isinstance(content, tuple):
        content = content[0]
    assert len(content[0].text.encode("utf-8")) <= READ_CAPS[name].response_bytes
    return json.loads(content[0].text)


def test_every_registered_read_enforces_caps(tmp_path, monkeypatch):
    from drover.server.profile import ProfileActor

    monkeypatch.setattr(
        "drover.server.mcp.server.http_actor", lambda *args: ProfileActor("test")
    )
    seen = {}

    def implementation(name):
        def run(**kwargs):
            seen[name] = kwargs
            return {
                "results": [{"content": "界" * 10000, "metadata": '\\"' * 10000}] * 500,
                "metadata": {str(i): "x" * 10000 for i in range(30)},
            }

        return run

    for name in READ_CAPS:
        if hasattr(tools, name):
            monkeypatch.setattr(tools, name, implementation(name))
    monkeypatch.setattr(
        RecallBundleService,
        "recall_bundle",
        lambda self, **kw: implementation("drover_recall_bundle")(**kw),
    )
    monkeypatch.setattr(
        "drover.server.work_queue.client.control_call",
        lambda url, headers, operation, args: implementation(
            "drover_work_" + operation
        )(**args),
    )
    server = build_mcp_server(duckdb_path=tmp_path / "unused")
    registered = asyncio.run(server.list_tools())
    assert {t.name for t in registered} - {
        "drover_session_close",
        "drover_profile_propose",
        *{
            "drover_work_" + operation
            for operation in (
                "launch",
                "recover",
                "link",
                "bind_existing",
                "update",
                "question",
                "decide",
                "delegate",
                "revoke_delegation",
            )
        },
    } == set(READ_CAPS)
    for tool in registered:
        if tool.name not in READ_CAPS:
            continue
        caps = READ_CAPS[tool.name]
        args = {
            key: (
                1
                if tool.inputSchema["properties"][key].get("type") == "integer"
                else "test"
            )
            for key in tool.inputSchema.get("required", [])
        }
        if "harness_ids" in args:
            args["harness_ids"] = ["test"] * 26
            rejected = call(server, tool.name, args)
            assert rejected["status"] == "error"
            assert "at most 25" in rejected["error"]
            args["harness_ids"] = ["test"] * 25
        oversized = False
        for key in (
            "limit",
            "max_summaries",
            "last_n_turns",
            "max_artifacts",
            "max_projects",
        ):
            if key in tool.inputSchema["properties"]:
                args[key] = 1000000
                oversized = True
        result = call(server, tool.name, args)
        assert result["truncated"] is True
        assert serialized_bytes(result) <= caps.response_bytes

        def check(value):
            if isinstance(value, str):
                assert len(value.encode()) <= caps.text_bytes
            elif isinstance(value, list):
                assert len(value) <= caps.rows
                for child in value:
                    check(child)
            elif isinstance(value, dict):
                for child in value.values():
                    check(child)

        check(result)
        if oversized:
            for key in args.keys() & seen[tool.name].keys():
                if key in {
                    "limit",
                    "max_summaries",
                    "last_n_turns",
                    "max_artifacts",
                    "max_projects",
                }:
                    assert seen[tool.name][key] <= caps.rows


def test_deadline_retains_admission_until_work_finishes(monkeypatch):
    started, finish = threading.Event(), threading.Event()

    def drover_search(query="test", limit=1):
        started.set()
        finish.wait(2)
        return {"results": []}

    monkeypatch.setitem(
        READ_CAPS,
        "drover_search",
        replace(READ_CAPS["drover_search"], deadline_seconds=0.03),
    )
    read = ReadAdmission(concurrency=1).wrap(drover_search)

    async def exercise():
        result = await read()
        assert started.is_set()
        assert result["status"] == "timeout"
        assert result["store"] == "hub"
        assert result["store_authoritative"] is True
        assert result["data_watermark"]["timestamp"] is None
        assert (await read())["status"] == "busy"

    try:
        asyncio.run(exercise())
    finally:
        finish.set()


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_limits_rejected_before_storage(tmp_path, limit):
    with pytest.raises(ValueError, match="positive integer"):
        tools.drover_search(duckdb_path=tmp_path / "unused", query="x", limit=limit)


def test_embedding_errors_even_without_memory(tmp_path):
    with pytest.raises(ValueError, match="dimensions"):
        tools.drover_recall(
            duckdb_path=tmp_path / "unused",
            query_embedding=[1.0],
            embedding_model="hub",
        )
    with pytest.raises(ValueError, match="model"):
        tools.drover_recall(
            duckdb_path=tmp_path / "unused",
            query_embedding=[1.0] * 768,
            embedding_model="hub",
            query_embedding_model="wrong",
        )


def test_fleet_reads_registry_without_analytical_connection(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from drover.server.harness.models import HarnessSession
    from drover.server.harness.registry import HarnessRegistry

    monkeypatch.setattr(tools, "_connect", lambda *a: pytest.fail("analytical read"))
    monkeypatch.setattr(
        HarnessRegistry, "list_hosts", lambda self: [SimpleNamespace(host_id="live")]
    )
    monkeypatch.setattr(
        HarnessRegistry,
        "list_sessions",
        lambda self, **kw: [
            HarnessSession("running", "live", "codex", "codex", "running"),
            HarnessSession("retired", "retired", "codex", "codex", "running"),
            HarnessSession(
                "ended",
                "live",
                "codex",
                "codex",
                "running",
                ended_at=datetime.now(timezone.utc),
            ),
        ],
    )
    for read in (tools.drover_fleet_status, tools.drover_active_sessions):
        result = read(duckdb_path=tmp_path / "unused")
        assert result["authoritative"] is True
        assert result["state_source"] == "control_plane.harness_sessions+harness_hosts"
        assert [s["session_id"] for s in result["active_sessions"]] == ["running"]


def test_public_validation_errors_are_bounded_and_identified(tmp_path):
    server = build_mcp_server(duckdb_path=tmp_path / "unused", embedding_model="hub")
    result = call(
        server,
        "drover_recall",
        {"query_embedding": [1.0] * 768, "query_embedding_model": "x" * 100000},
    )
    assert result["status"] == "error"
    assert result["error_type"] == "EmbeddingMismatch"
    assert result["store"] == "local"
    assert result["store_authoritative"] is False
    assert result["data_watermark"]["timestamp"] is None
    assert result["truncated"] is True


def test_default_deadline_is_five_seconds():
    assert READ_CAPS["drover_search"].deadline_seconds == 5.0
    assert all(caps.deadline_seconds == 5.0 for caps in READ_CAPS.values())


def test_profile_startup_is_one_bounded_general_call(pg_control_path):
    from drover.server.profile import ProfileActor, act_on_proposal, propose_profile

    for tier in ("general", "trusted", "private"):
        proposal = propose_profile(
            pg_control_path,
            dict(layer="user", kind="rule", tier=tier, body=f"{tier} marker"),
        )
        act_on_proposal(
            pg_control_path,
            proposal["proposal_id"],
            "accept",
            actor=ProfileActor("operator", "private", True),
        )
    server = build_mcp_server(duckdb_path=pg_control_path)
    metadata = next(
        t for t in asyncio.run(server.list_tools()) if t.name == "drover_profile"
    )
    assert set(metadata.inputSchema["properties"]) == {"scope"}
    result = call(server, "drover_profile", {"scope": "first_turn"})
    assert "general marker" in result["bundle"]
    assert "trusted marker" not in json.dumps(result)
    assert "private marker" not in json.dumps(result)
    assert result["withheld_count"] == 2
    assert result["token_upper_bound"] == len(result["bundle"].encode()) <= 1500
    assert result["data_watermark"]["basis"] == "rendered_profile_source_at"
    assert result["oldest_item_age_seconds"] >= 0


def test_lake_read_avoids_redundant_precheck_but_canonical_read_fails_closed(
    monkeypatch, tmp_path
):
    from drover.server.lake import serving
    from drover.server.lake.runtime import LakeError
    from drover.server.mcp import tools

    class Selected:
        backend = "ducklake"
        epoch = "test-epoch"

    monkeypatch.setattr(serving, "selected_config", lambda path: Selected())
    calls = []

    def blocked(path):
        calls.append(path)
        raise LakeError("analytics_deadline_exceeded")

    monkeypatch.setattr(serving, "check_selected", blocked)
    assert tools._lake_read(lambda **_: {"status": "ok"})(duckdb_path=tmp_path) == {
        "status": "ok"
    }
    assert calls == []
    assert tools._canonical_read(lambda **_: {"status": "ok"})(
        duckdb_path=tmp_path
    ) == {
        "status": "unavailable",
        "analytics_backend": "ducklake",
        "analytics_epoch": "test-epoch",
        "reason": "analytics_deadline_exceeded",
    }
    assert calls == [tmp_path]
