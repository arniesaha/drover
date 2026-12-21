"""Tests for MCP tool query functions in drover.server.mcp.tools."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from memory_helpers import put_summary

from drover.schema import bootstrap
from drover.server.mcp import tools as mcp_tools
from drover.server.mcp.tools import (
    drover_active_sessions,
    drover_files_touched,
    drover_handoff,
    drover_search,
    drover_session_replay,
    drover_session_summary,
    drover_task_status,
)
from drover.server.memory_store import MemoryRepository
from drover.task_id import compute_task_id


def _seed(tmp_path: Path) -> tuple[Path, Path]:
    # The same path `pg_control_path` registers: tests that request that
    # fixture read derived memory from PostgreSQL; the rest run with a DuckDB
    # control store, where there is no derived memory at all.
    parquet_dir = tmp_path / "parquet"
    duckdb_path = tmp_path / "drover.duckdb"
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    return parquet_dir, duckdb_path


def _write_agent_events(parquet_dir: Path, rows: list[dict]) -> None:
    """Write rows directly to the agent_events Parquet partition tree."""
    grouped: dict[tuple, list[dict]] = {}
    for r in rows:
        date = r["timestamp"].strftime("%Y-%m-%d")
        grouped.setdefault((date, r["agent_id"]), []).append(r)

    schema = pa.schema(
        [
            ("id", pa.string()),
            ("session_id", pa.string()),
            ("agent_id", pa.string()),
            ("task_id", pa.string()),
            ("timestamp", pa.timestamp("us", tz="UTC")),
            ("event_type", pa.string()),
            ("role", pa.string()),
            ("content", pa.string()),
            ("repo_owner", pa.string()),
            ("repo_name", pa.string()),
            ("branch", pa.string()),
            ("principal_id", pa.string()),
            ("dedup_key", pa.string()),
            ("raw_data", pa.string()),
        ]
    )
    for (date, agent_id), part_rows in grouped.items():
        d = parquet_dir / "agent_events" / f"date={date}" / f"agent_id={agent_id}"
        d.mkdir(parents=True, exist_ok=True)
        cols = {f.name: [r.get(f.name) for r in part_rows] for f in schema}
        # drop partition columns
        for col in ("date",):
            cols.pop(col, None)
        table = pa.table(
            {k: pa.array(v, type=schema.field(k).type) for k, v in cols.items()},
            schema=schema,
        )
        pq.write_table(table, d / "part-test.parquet", compression="zstd")


def _populate(parquet_dir: Path, duckdb_path: Path) -> dict:
    """Seed two sessions on the same task, with a summary on the older one."""
    now = datetime.now(timezone.utc)
    five_min_ago = now - timedelta(minutes=5)
    two_hours_ago = now - timedelta(hours=2)

    repo_owner, repo_name, branch = "arniesaha", "nexus", "main"
    tid = compute_task_id(None, repo_owner, repo_name, branch)

    rows = [
        # Old session A (closed)
        dict(
            id="ea-1",
            session_id="sess-A",
            agent_id="nas-claude",
            task_id=tid,
            timestamp=two_hours_ago,
            event_type="user_message",
            role="user",
            content="kicked off the lakehouse rewrite",
            repo_owner=repo_owner,
            repo_name=repo_name,
            branch=branch,
            principal_id="arnab",
            dedup_key="ea1",
            raw_data="{}",
        ),
        dict(
            id="ea-2",
            session_id="sess-A",
            agent_id="nas-claude",
            task_id=tid,
            timestamp=two_hours_ago + timedelta(minutes=1),
            event_type="tool_call",
            role="assistant",
            content='{"tool":"Edit","path":"src/foo.py"}',
            repo_owner=repo_owner,
            repo_name=repo_name,
            branch=branch,
            principal_id="arnab",
            dedup_key="ea2",
            raw_data=json.dumps(
                {
                    "tool_use_blocks": [
                        {"name": "Edit", "input": {"file_path": "src/foo.py"}}
                    ]
                }
            ),
        ),
        # Active session B (currently running)
        dict(
            id="eb-1",
            session_id="sess-B",
            agent_id="macmini-claude",
            task_id=tid,
            timestamp=five_min_ago,
            event_type="user_message",
            role="user",
            content="adding the duckdb migration script",
            repo_owner=repo_owner,
            repo_name=repo_name,
            branch=branch,
            principal_id="arnab",
            dedup_key="eb1",
            raw_data="{}",
        ),
    ]
    _write_agent_events(parquet_dir, rows)

    # Bootstrap again so the views see the new partitions
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)

    con = duckdb.connect(str(duckdb_path))
    try:
        # Insert a task row + a summary on session A
        con.execute(
            """INSERT INTO tasks (task_id, repo_owner, repo_name, branch, principal_id,
                                  status, created_at, last_activity_at, session_count, total_cost_usd)
               VALUES (?, ?, ?, ?, 'arnab', 'open', now(), now(), 2, 0.0)""",
            [tid, repo_owner, repo_name, branch],
        )
    finally:
        con.close()
    put_summary(
        duckdb_path,
        "sess-A",
        task_id=tid,
        agent_id="nas-claude",
        project_key=f"{repo_owner}/{repo_name}",
        ended_at=two_hours_ago + timedelta(minutes=1),
        summary_md="Set up the foundation; ported parsers; landed Plan 1.",
        files_touched=("src/foo.py",),
        tools_used={"Edit": 1},
        last_user_prompt="kicked off the lakehouse rewrite",
        last_assistant="ok done",
        next_steps_md="Wire OTLP receiver into nexus-server run.",
        open_questions=("should we keep BigQuery for 30 days?",),
        status="completed",
        generator_model="claude-haiku-4-5-20251001",
    )

    return {
        "task_id": tid,
        "repo_owner": repo_owner,
        "repo_name": repo_name,
        "branch": branch,
    }


def test_handoff_returns_summary_and_active_sessions(
    tmp_path: Path, pg_control_path: Path
) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    ctx = _populate(parquet_dir, duckdb_path)

    out = drover_handoff(
        duckdb_path=duckdb_path,
        repo_owner=ctx["repo_owner"],
        repo_name=ctx["repo_name"],
        branch=ctx["branch"],
    )
    assert out["task_id"] == ctx["task_id"]
    assert any("Plan 1" in s["summary_md"] for s in out["summaries"])
    # session B was emitted within the last 5 minutes — should appear active
    active_ids = {s["session_id"] for s in out["active_sessions"]}
    assert "sess-B" in active_ids
    assert "sess-A" not in active_ids  # has summary → no longer active


def test_handoff_quarantines_unknown_openclaw_active_session(tmp_path: Path) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    now = datetime.now(timezone.utc)
    repo_owner, repo_name, branch = "arniesaha", "openclaw", "main"
    tid = compute_task_id(None, repo_owner, repo_name, branch)
    _write_agent_events(
        parquet_dir,
        [
            dict(
                id="native-openclaw-1",
                session_id="b58fbd05-native-openclaw",
                agent_id="nas-openclaw",
                task_id=tid,
                timestamp=now - timedelta(minutes=2),
                event_type="tool_call",
                role="assistant",
                content="current fixed OpenClaw event",
                repo_owner=repo_owner,
                repo_name=repo_name,
                branch=branch,
                principal_id="arnab",
                dedup_key="native-openclaw-1",
                raw_data=json.dumps(
                    {
                        "harness": "openclaw",
                        "session_uuid": "b58fbd05-native-openclaw",
                        "session_key": "agent:main:main",
                    }
                ),
            ),
            dict(
                id="historical-unknown-openclaw-1",
                session_id="unknown_openclaw",
                agent_id="nas-openclaw",
                task_id=tid,
                timestamp=now - timedelta(minutes=1),
                event_type="tool_call",
                role="assistant",
                content="historical placeholder should not dominate handoff",
                repo_owner=repo_owner,
                repo_name=repo_name,
                branch=branch,
                principal_id="arnab",
                dedup_key="historical-unknown-openclaw-1",
                raw_data='{"type":"message"}',
            ),
        ],
    )
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)

    out = drover_handoff(
        duckdb_path=duckdb_path,
        repo_owner=repo_owner,
        repo_name=repo_name,
        branch=branch,
    )

    active_ids = {s["session_id"] for s in out["active_sessions"]}
    assert "b58fbd05-native-openclaw" in active_ids
    assert "unknown_openclaw" not in active_ids


def test_handoff_spans_branches_when_branch_omitted(
    tmp_path: Path, pg_control_path: Path
) -> None:
    """#53: calling drover_handoff with (repo_owner, repo_name) and no branch
    must return summaries from every branch of that repo, not just the one
    whose task_id happens to match compute_task_id(None, owner, name, None)."""
    parquet_dir, duckdb_path = _seed(tmp_path)
    ctx = _populate(parquet_dir, duckdb_path)

    # Seed a second task on a different branch with its own summary.
    other_tid = compute_task_id(None, ctx["repo_owner"], ctx["repo_name"], "feat/other")
    con = duckdb.connect(str(duckdb_path))
    try:
        con.execute(
            """INSERT INTO tasks (task_id, repo_owner, repo_name, branch, principal_id,
                                  status, created_at, last_activity_at, session_count, total_cost_usd)
               VALUES (?, ?, ?, 'feat/other', 'arnab', 'open', now(), now(), 1, 0.0)""",
            [other_tid, ctx["repo_owner"], ctx["repo_name"]],
        )
    finally:
        con.close()
    put_summary(
        duckdb_path,
        "sess-C",
        task_id=other_tid,
        agent_id="macmini-claude",
        ended_at=datetime.now(timezone.utc),
        summary_md="Worked on feat/other; refactored handler.",
        files_touched=("src/other.py",),
        next_steps_md="continue feature",
        generator_model="test",
    )

    # No-branch query → should see summaries from BOTH branches.
    out = drover_handoff(
        duckdb_path=duckdb_path,
        repo_owner=ctx["repo_owner"],
        repo_name=ctx["repo_name"],
        max_summaries=10,
    )
    session_ids = {s["session_id"] for s in out["summaries"]}
    assert {"sess-A", "sess-C"}.issubset(session_ids)
    assert out["task_id"] is None  # no specific branch → no canonical task hash

    # Branch-scoped query → only that branch's summaries.
    out_main = drover_handoff(
        duckdb_path=duckdb_path,
        repo_owner=ctx["repo_owner"],
        repo_name=ctx["repo_name"],
        branch="main",
        max_summaries=10,
    )
    branch_ids = {s["session_id"] for s in out_main["summaries"]}
    assert "sess-A" in branch_ids
    assert "sess-C" not in branch_ids
    assert out_main["task_id"] == ctx["task_id"]


def test_repo_handoff_batches_task_summary_reads(
    tmp_path: Path, pg_control_path: Path, monkeypatch
) -> None:
    """An unbranched handoff must not make one PG read per repository task."""
    parquet_dir, duckdb_path = _seed(tmp_path)
    ctx = _populate(parquet_dir, duckdb_path)
    con = duckdb.connect(str(duckdb_path))
    try:
        con.executemany(
            """INSERT INTO tasks (task_id, repo_owner, repo_name, branch, principal_id,
                                   status, created_at, last_activity_at, session_count,
                                   total_cost_usd)
               VALUES (?, ?, ?, ?, 'arnab', 'open', now(), now(), 1, 0.0)""",
            [
                (
                    f"task-{index}",
                    ctx["repo_owner"],
                    ctx["repo_name"],
                    f"feature-{index}",
                )
                for index in range(49)
            ],
        )
    finally:
        con.close()

    calls: list[dict] = []
    original = MemoryRepository.recent_summaries

    def counted_recent_summaries(self, **kwargs):
        calls.append(kwargs)
        return original(self, **kwargs)

    monkeypatch.setattr(MemoryRepository, "recent_summaries", counted_recent_summaries)
    out = drover_handoff(
        duckdb_path=duckdb_path,
        repo_owner=ctx["repo_owner"],
        repo_name=ctx["repo_name"],
    )

    assert any("Plan 1" in summary["summary_md"] for summary in out["summaries"])
    assert len(calls) == 2
    assert len(calls[0]["task_ids"]) == 50
    assert calls[1]["project_key"] == f'{ctx["repo_owner"]}/{ctx["repo_name"]}'


def test_handoff_task_id_path_unchanged(tmp_path: Path, pg_control_path: Path) -> None:
    """Direct task_id lookup should bypass the repo JOIN and behave as before."""
    parquet_dir, duckdb_path = _seed(tmp_path)
    ctx = _populate(parquet_dir, duckdb_path)
    out = drover_handoff(duckdb_path=duckdb_path, task_id=ctx["task_id"])
    assert out["task_id"] == ctx["task_id"]
    assert any("Plan 1" in s["summary_md"] for s in out["summaries"])


def test_session_replay_returns_recent_turns(
    tmp_path: Path, pg_control_path: Path
) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    _populate(parquet_dir, duckdb_path)

    out = drover_session_replay(
        duckdb_path=duckdb_path, session_id="sess-A", last_n_turns=10
    )
    assert out["session_id"] == "sess-A"
    assert len(out["events"]) >= 1
    # Latest event first
    assert out["events"][0]["timestamp"] >= out["events"][-1]["timestamp"]


def test_session_replay_filters_empty_metadata_by_default(tmp_path: Path) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    now = datetime.now(timezone.utc)
    tid = compute_task_id(None, "arniesaha", "nexus", "main")
    _write_agent_events(
        parquet_dir,
        [
            dict(
                id="real-user",
                session_id="sess-replay",
                agent_id="macmini-claude",
                task_id=tid,
                timestamp=now - timedelta(minutes=3),
                event_type="user_message",
                role="user",
                content="implement the recall fix",
                repo_owner="arniesaha",
                repo_name="nexus",
                branch="main",
                principal_id="arnab",
                dedup_key="real-user",
                raw_data="{}",
            ),
            dict(
                id="real-assistant",
                session_id="sess-replay",
                agent_id="macmini-claude",
                task_id=tid,
                timestamp=now - timedelta(minutes=2),
                event_type="assistant_message",
                role="assistant",
                content="done with tests and implementation",
                repo_owner="arniesaha",
                repo_name="nexus",
                branch="main",
                principal_id="arnab",
                dedup_key="real-assistant",
                raw_data="{}",
            ),
            dict(
                id="empty-title",
                session_id="sess-replay",
                agent_id="macmini-claude",
                task_id=tid,
                timestamp=now - timedelta(minutes=1),
                event_type="ai-title",
                role=None,
                content="",
                repo_owner="arniesaha",
                repo_name="nexus",
                branch="main",
                principal_id="arnab",
                dedup_key="empty-title",
                raw_data="{}",
            ),
            dict(
                id="empty-last-prompt",
                session_id="sess-replay",
                agent_id="macmini-claude",
                task_id=tid,
                timestamp=now,
                event_type="last-prompt",
                role=None,
                content=None,
                repo_owner="arniesaha",
                repo_name="nexus",
                branch="main",
                principal_id="arnab",
                dedup_key="empty-last-prompt",
                raw_data="{}",
            ),
        ],
    )
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)

    out = drover_session_replay(
        duckdb_path=duckdb_path, session_id="sess-replay", last_n_turns=10
    )

    assert [event["content"] for event in out["events"]] == [
        "done with tests and implementation",
        "implement the recall fix",
    ]


def test_session_replay_can_include_empty_metadata_when_requested(
    tmp_path: Path,
) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    now = datetime.now(timezone.utc)
    _write_agent_events(
        parquet_dir,
        [
            dict(
                id="empty-title",
                session_id="sess-replay-all",
                agent_id="macmini-claude",
                task_id="task",
                timestamp=now,
                event_type="ai-title",
                role=None,
                content="",
                repo_owner="arniesaha",
                repo_name="nexus",
                branch="main",
                principal_id="arnab",
                dedup_key="empty-title-all",
                raw_data="{}",
            )
        ],
    )
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)

    out = drover_session_replay(
        duckdb_path=duckdb_path,
        session_id="sess-replay-all",
        last_n_turns=10,
        include_empty=True,
    )

    assert [event["event_type"] for event in out["events"]] == ["ai-title"]


def test_session_summary_returns_one_row(tmp_path: Path, pg_control_path: Path) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    _populate(parquet_dir, duckdb_path)
    out = drover_session_summary(duckdb_path=duckdb_path, session_id="sess-A")
    assert out is not None
    assert "Plan 1" in out["summary_md"]
    # The legacy session_summaries row shape, plus the memory-store fields.
    assert out["tools_used"] == {"Edit": 1}
    assert out["files_touched"] == ["src/foo.py"]
    assert out["open_questions"] == ["should we keep BigQuery for 30 days?"]
    assert out["project_key"] == "arniesaha/nexus"
    assert isinstance(out["ended_at"], str) and isinstance(out["generated_at"], str)
    json.dumps(out)


def test_session_summary_returns_none_for_unknown(
    tmp_path: Path, pg_control_path: Path
) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    _populate(parquet_dir, duckdb_path)
    assert (
        drover_session_summary(duckdb_path=duckdb_path, session_id="nope")["status"]
        == "unknown"
    )


def test_readers_degrade_without_postgres_memory_store(tmp_path: Path) -> None:
    """A DuckDB control store has no derived memory: empty answers, no errors."""
    parquet_dir, duckdb_path = _seed(tmp_path)
    now = datetime.now(timezone.utc)
    tid = compute_task_id(None, "arniesaha", "drover", "main")
    _write_agent_events(
        parquet_dir,
        [
            dict(
                id="live-1",
                session_id="sess-live",
                agent_id="macmini-claude",
                task_id=tid,
                timestamp=now - timedelta(minutes=2),
                event_type="user_message",
                role="user",
                content="still going",
                repo_owner="arniesaha",
                repo_name="drover",
                branch="main",
                principal_id="arnab",
                dedup_key="live1",
                raw_data="{}",
            )
        ],
    )
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)

    assert (
        drover_session_summary(duckdb_path=duckdb_path, session_id="sess-live")[
            "memory_unavailable"
        ]
        is True
    )
    handoff = drover_handoff(
        duckdb_path=duckdb_path, repo_owner="arniesaha", repo_name="drover"
    )
    assert handoff["summaries"] == []
    assert [s["session_id"] for s in handoff["active_sessions"]] == ["sess-live"]
    assert (
        mcp_tools.drover_recent_sessions(
            duckdb_path=duckdb_path, project_key="arniesaha/drover"
        )["sessions"]
        == []
    )
    assert (
        mcp_tools.drover_project_brief(
            duckdb_path=duckdb_path, project_key="arniesaha/drover"
        )
        is None
    )
    recall = mcp_tools.drover_recall(
        duckdb_path=duckdb_path, query_embedding=[0.1] * 768, query="still"
    )
    assert recall["results"] == []
    assert recall["memory_unavailable"] is True
    assert "PostgreSQL" in recall["reason"]


def test_active_sessions_list(tmp_path: Path, pg_control_path: Path) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    ctx = _populate(parquet_dir, duckdb_path)
    _register_live(duckdb_path, "sess-B", repo_name="nexus")
    out = drover_active_sessions(duckdb_path=duckdb_path, task_id=ctx["task_id"])
    assert any(s["session_id"] == "sess-B" for s in out["active_sessions"])


def test_search_returns_one_row_per_canonical_logical_event(tmp_path: Path) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    now = datetime(2026, 5, 22, 12, tzinfo=timezone.utc)
    rows = [
        dict(
            id="evt-source",
            session_id="sess-identity",
            agent_id="agent-a",
            task_id="task-a",
            timestamp=now,
            event_type="user_message",
            role="user",
            content="needle same logical event",
            repo_owner="arniesaha",
            repo_name="nexus",
            branch="main",
            principal_id="arnab",
            dedup_key="logical-a",
            raw_data="{}",
        ),
        dict(
            id="evt-source",
            session_id="sess-identity",
            agent_id="agent-a",
            task_id="task-a",
            timestamp=now + timedelta(seconds=1),
            event_type="user_message",
            role="user",
            content="needle same logical event normalized",
            repo_owner="arniesaha",
            repo_name="nexus",
            branch="main",
            principal_id="arnab",
            dedup_key="logical-a",
            raw_data="{}",
        ),
        dict(
            id="evt-source",
            session_id="sess-identity",
            agent_id="agent-a",
            task_id="task-a",
            timestamp=now + timedelta(seconds=2),
            event_type="assistant_message",
            role="assistant",
            content="needle distinct logical event sharing source id",
            repo_owner="arniesaha",
            repo_name="nexus",
            branch="main",
            principal_id="arnab",
            dedup_key="logical-b",
            raw_data="{}",
        ),
    ]
    _write_agent_events(parquet_dir, rows)
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)

    out = drover_search(duckdb_path=duckdb_path, query="needle", default_since_days=0)

    assert [row["content"] for row in out["results"]] == [
        "needle distinct logical event sharing source id",
        "needle same logical event normalized",
    ]


def test_search_finds_by_content(tmp_path: Path, pg_control_path: Path) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    _populate(parquet_dir, duckdb_path)
    out = drover_search(duckdb_path=duckdb_path, query="lakehouse rewrite", limit=10)
    assert any("lakehouse rewrite" in r["content"] for r in out["results"])


def test_search_defaults_to_recent_bounded_window_when_unscoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    now = datetime.now(timezone.utc)
    _write_agent_events(
        parquet_dir,
        [
            dict(
                id="old-hit",
                session_id="old-session",
                agent_id="agent-a",
                task_id="task-old",
                timestamp=now - timedelta(days=120),
                event_type="user_message",
                role="user",
                content="needle from stale history",
                repo_owner=None,
                repo_name=None,
                branch=None,
                principal_id="arnab",
                dedup_key="old-hit",
                raw_data="{}",
            ),
            dict(
                id="recent-hit",
                session_id="recent-session",
                agent_id="agent-a",
                task_id="task-recent",
                timestamp=now - timedelta(days=1),
                event_type="user_message",
                role="user",
                content="needle from recent history",
                repo_owner=None,
                repo_name=None,
                branch=None,
                principal_id="arnab",
                dedup_key="recent-hit",
                raw_data="{}",
            ),
        ],
    )
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)

    statements: list[str] = []
    real_connect = mcp_tools._connect

    class _RecordingConnection:
        def __init__(self, inner: duckdb.DuckDBPyConnection) -> None:
            self._inner = inner

        def execute(self, sql: str, *args, **kwargs):
            statements.append(sql)
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    monkeypatch.setattr(
        mcp_tools,
        "_connect",
        lambda path: _RecordingConnection(real_connect(path)),
    )

    out = drover_search(duckdb_path=duckdb_path, query="needle", limit=10)

    assert out["scoped"] is False
    assert out["default_since_days"] == 30
    assert [r["content"] for r in out["results"]] == ["needle from recent history"]
    # Match the search statement by content rather than by position, so an
    # extra query inside drover_search cannot silently shift the index.
    searches = [
        " ".join(s.split()).lower() for s in statements if "candidate_agent_events" in s
    ]
    assert len(searches) == 1
    assert "date >=" in searches[0]
    # The cutoff must be a bound parameter. An expression over now() is not a
    # plan-time constant for the production view, which reads a list of
    # per-partition globs, so it filtered rows but pruned no partitions:
    # measured 43.6s on the live lake either way.
    assert "now()" not in searches[0]
    statements.clear()

    explicit = drover_search(
        duckdb_path=duckdb_path,
        query="needle",
        since=(now - timedelta(days=2)).date().isoformat(),
        limit=10,
    )

    assert [r["content"] for r in explicit["results"]] == ["needle from recent history"]
    searches = [
        " ".join(s.split()).lower() for s in statements if "candidate_agent_events" in s
    ]
    assert len(searches) == 1
    assert "date >=" in searches[0]


def test_files_touched_pulls_from_tool_use_blocks(
    tmp_path: Path, pg_control_path: Path
) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    ctx = _populate(parquet_dir, duckdb_path)
    out = drover_files_touched(duckdb_path=duckdb_path, task_id=ctx["task_id"])
    files = set(out["files"])
    assert "src/foo.py" in files


def test_task_status_aggregates(tmp_path: Path, pg_control_path: Path) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    ctx = _populate(parquet_dir, duckdb_path)
    out = drover_task_status(duckdb_path=duckdb_path, task_id=ctx["task_id"])
    assert out["task_id"] == ctx["task_id"]
    assert out["session_count"] >= 2
    assert out["repo_owner"] == "arniesaha"
    assert out["latest_summary"]["session_id"] == "sess-A"
    assert set(out["latest_summary"]) == {
        "session_id",
        "agent_id",
        "summary_md",
        "ended_at",
        "generated_at",
        "store",
        "store_authoritative",
        "host",
        "data_watermark",
    }


def test_handoff_empty_lakehouse_returns_well_formed(tmp_path: Path) -> None:
    parquet_dir, duckdb_path = _seed(tmp_path)
    out = drover_handoff(
        duckdb_path=duckdb_path,
        repo_owner="nobody",
        repo_name="nothing",
        branch="never",
    )
    assert out["task_id"]  # still computes
    assert out["summaries"] == []
    assert out["active_sessions"] == []


def test_data_quality_returns_structured_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    duckdb_path = tmp_path / "nexus.duckdb"
    incoming_dir = tmp_path / "incoming"
    calls = []

    def fake_quality_snapshot(**kwargs: object) -> dict:
        calls.append(kwargs)
        return {
            "status": "warn",
            "score": 0.8,
            "categories": {
                "freshness": {
                    "status": "warn",
                    "score": 0.5,
                    "details": {"latest_event_age_hours": 7.5},
                    "warnings": ["latest agent_event is stale"],
                }
            },
            "warnings": ["freshness: latest agent_event is stale"],
        }

    monkeypatch.setattr(mcp_tools, "quality_snapshot", fake_quality_snapshot)

    out = mcp_tools.drover_data_quality(
        duckdb_path=duckdb_path, incoming_dir=incoming_dir, hours=12
    )

    assert calls == [
        {
            "duckdb_path": duckdb_path,
            "incoming_dir": incoming_dir,
            "hours": 12,
            "deep": False,
            "spans_enabled": False,
        }
    ]
    assert out["status"] == "warn"
    assert out["score"] == 0.8
    assert "freshness" in out["categories"]
    assert out["warnings"] == ["freshness: latest agent_event is stale"]
    json.dumps(out)


def _seed_summarised_mid_flight(
    tmp_path: Path, *, summary_offset: timedelta
) -> tuple[Path, str]:
    """One session with events either side of its summary's ``ended_at``.

    The summarizer writes ``ended_at`` from the newest event it saw; in the
    PostgreSQL memory store that is a TIMESTAMPTZ. ``summary_offset`` moves
    that receipt relative to the session's newest event: negative means the
    session kept working afterwards.
    """
    parquet_dir, duckdb_path = _seed(tmp_path)
    now = datetime.now(timezone.utc)
    newest = now - timedelta(minutes=2)
    repo_owner, repo_name, branch = "arniesaha", "drover", "main"
    tid = compute_task_id(None, repo_owner, repo_name, branch)
    rows = [
        dict(
            id=f"live-{index}",
            session_id="sess-live",
            agent_id="macmini-claude",
            task_id=tid,
            timestamp=timestamp,
            event_type="user_message",
            role="user",
            content="still going",
            repo_owner=repo_owner,
            repo_name=repo_name,
            branch=branch,
            principal_id="arnab",
            dedup_key=f"live{index}",
            raw_data="{}",
        )
        for index, timestamp in enumerate(
            (now - timedelta(minutes=10), newest), start=1
        )
    ]
    _write_agent_events(parquet_dir, rows)
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)

    con = duckdb.connect(str(duckdb_path))
    try:
        con.execute(
            """INSERT INTO tasks (task_id, repo_owner, repo_name, branch, principal_id,
                                  status, created_at, last_activity_at, session_count,
                                  total_cost_usd)
               VALUES (?, ?, ?, ?, 'arnab', 'open', now(), now(), 1, 0.0)""",
            [tid, repo_owner, repo_name, branch],
        )
    finally:
        con.close()
    put_summary(
        duckdb_path,
        "sess-live",
        task_id=tid,
        agent_id="macmini-claude",
        ended_at=newest + summary_offset,
        summary_md="summarised while the session was still running",
        generator_model="test",
    )
    return duckdb_path, tid


def test_active_sessions_keeps_a_session_summarised_mid_flight(
    tmp_path: Path, pg_control_path: Path
) -> None:
    """A summary is not an ending: the summarizer fires on an idle gap.

    Before this, one mid-session summary removed a live session from every
    handoff for the rest of its life.
    """
    duckdb_path, _ = _seed_summarised_mid_flight(
        tmp_path, summary_offset=-timedelta(minutes=4)
    )
    out = drover_handoff(duckdb_path=duckdb_path, task_id=_)
    assert [s["session_id"] for s in out["active_sessions"]] == ["sess-live"]


def test_active_sessions_drops_a_session_its_summary_already_covers(
    tmp_path: Path, pg_control_path: Path
) -> None:
    """The original intent survives: a finished session stays out."""
    duckdb_path, tid = _seed_summarised_mid_flight(
        tmp_path, summary_offset=timedelta(0)
    )
    out = drover_active_sessions(duckdb_path=duckdb_path)
    assert out["active_sessions"] == []
    # Every reader of active_sessions applies the same rule.
    assert drover_handoff(duckdb_path=duckdb_path, task_id=tid)["active_sessions"] == []
    assert mcp_tools.drover_fleet_status(duckdb_path=duckdb_path)["count"] == 0


def test_active_sessions_compares_instants_across_time_zones(
    tmp_path: Path, pg_control_path: Path
) -> None:
    """ended_at (PostgreSQL TIMESTAMPTZ) and last_event_at (DuckDB) are instants.

    A summary stamped in another zone at the same instant still covers the
    newest event; one a second earlier does not.
    """
    duckdb_path, _ = _seed_summarised_mid_flight(
        tmp_path, summary_offset=-timedelta(seconds=1)
    )
    assert [
        s["session_id"]
        for s in drover_handoff(duckdb_path=duckdb_path, task_id=_)["active_sessions"]
    ] == ["sess-live"]
    summary = mcp_tools.MemoryRepository(duckdb_path).summary("sess-live")
    covering = summary.ended_at + timedelta(seconds=1)
    put_summary(
        duckdb_path,
        "sess-live",
        task_id=summary.task_id,
        ended_at=covering.astimezone(timezone(timedelta(hours=-7))),
    )
    assert drover_handoff(duckdb_path=duckdb_path, task_id=_)["active_sessions"] == []


def _register_live(path, session_id, host_id="macmini-claude", repo_name="drover"):
    from drover.server.harness.registry import HarnessRegistry

    registry = HarnessRegistry(path)
    registry.register_host(host_id=host_id, display_name=host_id, kind="mac")
    registry.create_session(
        session_id=session_id,
        host_id=host_id,
        harness="claude",
        command="claude",
        status="running",
        repo_owner="arniesaha",
        repo_name=repo_name,
        branch="main",
    )


def _seed_active_fleet(tmp_path: Path, *, sessions: int) -> Path:
    """N sessions all active inside the 30-minute window."""
    parquet_dir, duckdb_path = _seed(tmp_path)
    now = datetime.now(timezone.utc)
    rows = []
    for index in range(sessions):
        _register_live(duckdb_path, f"sess-{index}", host_id=f"host-{index}")
        for offset, role, content in (
            (12, "user", f"first ask {index}"),
            (3, "user", f"latest ask {index}"),
        ):
            rows.append(
                dict(
                    id=f"fleet-{index}-{offset}",
                    session_id=f"sess-{index}",
                    agent_id="macmini-claude",
                    task_id=None,
                    timestamp=now - timedelta(minutes=offset),
                    event_type="user_message",
                    role=role,
                    content=content,
                    repo_owner="arniesaha",
                    repo_name="drover",
                    branch="main",
                    principal_id="arnab",
                    dedup_key=f"fleet{index}{offset}",
                    raw_data="{}",
                )
            )
    _write_agent_events(parquet_dir, rows)
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    return duckdb_path


def test_fleet_status_cost_does_not_grow_with_the_fleet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One pass for the snippets, not one whole-history scan per session.

    Each of those per-session scans ranked the entire lakehouse by dedup_key,
    so a busy fleet multiplied the most expensive query in the tool by the
    number of sessions it was reporting on (drover#369).
    """
    duckdb_path = _seed_active_fleet(tmp_path, sessions=3)
    statements: list[str] = []
    real_connect = mcp_tools._connect

    class CountingConnection:
        """Delegates to a real connection, recording each statement."""

        def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
            self._con = con

        def execute(self, sql, *args, **kwargs):
            statements.append(sql)
            return self._con.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(self._con, name)

    monkeypatch.setattr(
        mcp_tools, "_connect", lambda path: CountingConnection(real_connect(path))
    )
    out = mcp_tools.drover_fleet_status(duckdb_path=duckdb_path)

    assert out["count"] == 3
    assert len(statements) == 0, "fleet must not query analytical events"


def test_recent_sessions_attributes_a_repo_without_rescanning_history(
    tmp_path: Path, pg_control_path: Path
) -> None:
    """Repo attribution comes from the day-summary index, not a full scan.

    ``agent_event_day_summary`` already records (date, session, repo) for every
    summarised partition, so the tool no longer ranks every event in the
    lakehouse to learn which sessions belong to a repository.
    """
    parquet_dir, duckdb_path = _seed(tmp_path)
    con = duckdb.connect(str(duckdb_path))
    try:
        con.execute("""INSERT INTO agent_event_day_summary
               (date, session_id, agent_id, repo_owner, repo_name, event_count,
                first_event_at, last_event_at, is_claude_mem_observer,
                summarised_ingested_at)
               VALUES ('2026-09-06', 'sess-unlinked', 'macmini-claude',
                       'arniesaha', 'drover', 12, now(), now(), false, now())""")
    finally:
        con.close()
    # No project_key and no tasks row: only the day-summary index links it.
    put_summary(
        duckdb_path,
        "sess-unlinked",
        task_id="task-not-in-tasks-table",
        agent_id="macmini-claude",
        ended_at=datetime.now(timezone.utc),
        summary_md="unlinked but attributable",
        generator_model="test",
    )
    put_summary(
        duckdb_path,
        "sess-other-repo",
        project_key="arniesaha/other",
        ended_at=datetime.now(timezone.utc),
    )

    out = mcp_tools.drover_recent_sessions(
        duckdb_path=duckdb_path, repo_owner="arniesaha", repo_name="drover"
    )
    assert [s["session_id"] for s in out["sessions"]] == ["sess-unlinked"]


def test_active_sessions_hides_the_unattributed_event_bucket(tmp_path: Path) -> None:
    """`unknown_session` is where parsers.py puts an event with no session id.

    It accumulates across agents, so on a live hub it reported itself as one
    busy participant in the fleet.
    """
    parquet_dir, duckdb_path = _seed(tmp_path)
    now = datetime.now(timezone.utc)
    _write_agent_events(
        parquet_dir,
        [
            dict(
                id="orphan-1",
                session_id="unknown_session",
                agent_id="macmini-claude",
                task_id=None,
                timestamp=now - timedelta(minutes=1),
                event_type="user_message",
                role="user",
                content="no session id on this one",
                repo_owner="arniesaha",
                repo_name="drover",
                branch="main",
                principal_id="arnab",
                dedup_key="orphan1",
                raw_data="{}",
            )
        ],
    )
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)
    out = drover_active_sessions(duckdb_path=duckdb_path)
    assert out["active_sessions"] == []


def _write_legacy_varchar_events(
    parquet_dir: Path, date: str, rows: list[dict]
) -> None:
    """Write an older-style part whose timestamp column is text.

    The reference hub's lake mixes these with timestamp-typed parts. Read
    together with union_by_name, the view's timestamp column becomes VARCHAR,
    which is the condition that turned `timestamp >= ?` into a string compare.
    """
    d = parquet_dir / "agent_events" / f"date={date}" / "agent_id=legacy"
    d.mkdir(parents=True, exist_ok=True)
    names = ["id", "session_id", "agent_id", "timestamp", "event_type", "content"]
    table = pa.table(
        {n: pa.array([r.get(n) for r in rows], type=pa.string()) for n in names}
    )
    pq.write_table(table, d / "part-legacy.parquet")


@pytest.mark.parametrize(
    "since",
    [
        "2026-09-21T22:00:00Z",
        "2026-09-21T15:00:00-07:00",
        "2026-09-22T03:30:00+05:30",
    ],
)
def test_search_since_is_an_instant_not_a_string(tmp_path: Path, since: str) -> None:
    """Every spelling of one instant must return the same events.

    On a lake whose timestamp column is VARCHAR, `timestamp >= ?` compared
    strings, and ' ' sorts before 'T', so ISO-8601 bounds dropped 60 to 100
    percent of matching events on the reference hub. Partitions are UTC dates,
    so a partition bound taken from the literal text of a +05:30 value would
    also skip the UTC day the instant actually falls in.
    """
    parquet_dir, duckdb_path = _seed(tmp_path)
    base = datetime(2026, 9, 21, 22, 0, tzinfo=timezone.utc)

    def row(i: int, ts: datetime) -> dict:
        return {
            "id": f"e-{i}",
            "session_id": "S",
            "agent_id": "agent",
            "timestamp": ts,
            "event_type": "assistant_output",
            "content": f"needle {i}",
            "dedup_key": f"d-{i}",
        }

    _write_agent_events(
        parquet_dir,
        [
            row(0, base - timedelta(minutes=30)),  # before the bound
            row(1, base + timedelta(minutes=30)),  # UTC date 2026-09-21
            row(2, base + timedelta(hours=1, minutes=30)),  # UTC date 2026-09-21
            row(3, base + timedelta(hours=3)),  # UTC date 2026-09-22
        ],
    )
    _write_legacy_varchar_events(
        parquet_dir,
        "2026-09-21",
        [
            {
                "id": "e-legacy",
                "session_id": "S",
                "agent_id": "legacy",
                "timestamp": "2026-09-21 16:45:00-07",  # 23:45Z, after the bound
                "event_type": "assistant_output",
                "content": "needle legacy",
            }
        ],
    )
    bootstrap(parquet_dir=parquet_dir, duckdb_path=duckdb_path)

    out = drover_search(duckdb_path=duckdb_path, query="needle", since=since, limit=50)

    assert sorted(r["content"] for r in out["results"]) == [
        "needle 1",
        "needle 2",
        "needle 3",
        "needle legacy",
    ]


def test_fleet_status_excludes_retired_host_sessions(tmp_path):
    from drover.server.harness.registry import HarnessRegistry

    path = _seed_active_fleet(tmp_path, sessions=3)
    registry = HarnessRegistry(path)
    registry.retire_host("host-0", reason="uninstalled", force=True)
    result = mcp_tools.drover_fleet_status(duckdb_path=path)
    assert result["count"] == 2
    assert "sess-0" not in {
        session["session_id"] for session in result["active_sessions"]
    }


def test_fleet_status_reports_host_liveness_from_heartbeat_age(tmp_path):
    from drover.server.harness.registry import HarnessRegistry

    path = _seed_active_fleet(tmp_path, sessions=2)
    sessions = mcp_tools.drover_fleet_status(duckdb_path=path)["active_sessions"]
    agent_id = sessions[0]["agent_id"]
    registry = HarnessRegistry(path)
    registry.register_host(host_id=agent_id, display_name="H", kind="mac")
    with registry._connect() as con:
        con.execute(
            "UPDATE harness_hosts SET last_seen_at = ? WHERE host_id = ?",
            [datetime.now() - timedelta(days=3), agent_id],
        )
    rows = mcp_tools.drover_fleet_status(duckdb_path=path)["active_sessions"]
    assert {row["host_liveness"] for row in rows if row["agent_id"] == agent_id} == {
        "offline"
    }


def test_provider_quota_empty_database(tmp_path: Path):
    path = tmp_path / "nexus.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=path)
    res = mcp_tools.drover_provider_quota(duckdb_path=path)
    assert res["accounts"] == []
    assert res["routing_hint"] == "no provider accounts configured"
    assert res["updated_at"] is None


def test_provider_quota_groups_hosts_and_formats_windows(tmp_path: Path):
    from drover.server.providers.types import (
        ProviderAccountSnapshot,
        ProviderUsageWindow,
    )

    path = tmp_path / "nexus.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=path)

    t0 = datetime(2026, 8, 10, 10, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 8, 10, 10, 5, 0, tzinfo=timezone.utc)
    reset_5h = t0 + timedelta(hours=3)
    reset_weekly = t0 + timedelta(days=6)

    # Google account on host-1
    snap_google_1 = ProviderAccountSnapshot(
        snapshot_id="snap-g1",
        dedup_key="dedup-g1",
        provider="google",
        account_label="arnab@example.com",
        plan_label="Advanced",
        host_id="host-1",
        status="ok",
        observed_at=t0,
        windows=(
            ProviderUsageWindow(
                kind="five_hour",
                used_percent=25.0,
                remaining_value=None,
                window_minutes=300,
                resets_at=reset_5h,
            ),
        ),
        source="agy-usage",
    )
    # Same Google account on host-2 (newer observation)
    snap_google_2 = ProviderAccountSnapshot(
        snapshot_id="snap-g2",
        dedup_key="dedup-g2",
        provider="google",
        account_label="arnab@example.com",
        plan_label="Advanced",
        host_id="host-2",
        status="ok",
        observed_at=t1,
        windows=(
            ProviderUsageWindow(
                kind="five_hour",
                used_percent=30.0,
                remaining_value=None,
                window_minutes=300,
                resets_at=reset_5h,
            ),
            ProviderUsageWindow(
                kind="seven_day",
                used_percent=10.0,
                remaining_value=None,
                window_minutes=10080,
                resets_at=reset_weekly,
            ),
        ),
        source="agy-usage",
    )
    # OpenAI account on host-1
    snap_openai = ProviderAccountSnapshot(
        snapshot_id="snap-o1",
        dedup_key="dedup-o1",
        provider="openai",
        account_label="Codex",
        plan_label="plus",
        host_id="host-1",
        status="ok",
        observed_at=t0,
        windows=(
            ProviderUsageWindow(
                kind="primary",
                used_percent=57.0,
                remaining_value=None,
                window_minutes=300,
                resets_at=reset_5h,
            ),
        ),
        source="codex-app-server",
    )

    class MockService:
        def latest_accounts(self):
            return [snap_google_1, snap_google_2, snap_openai]

    res = mcp_tools.drover_provider_quota(
        duckdb_path=path,
        service=MockService(),
        now=t1,
    )

    assert len(res["accounts"]) == 2
    # Verify Google account grouping across host-1 and host-2
    google_acc = next(a for a in res["accounts"] if a["provider"] == "google")
    assert google_acc["account_label"] == "a***@example.com"
    assert google_acc["plan"] == "Advanced"
    assert google_acc["hosts"] == ["host-1", "host-2"]
    assert google_acc["status"] == "ok"
    assert len(google_acc["windows"]) == 2
    kinds = {w["kind"]: w for w in google_acc["windows"]}
    assert kinds["five_hour"]["window_minutes"] == 300
    assert kinds["seven_day"]["window_minutes"] == 10080
    assert kinds["five_hour"]["used_percent"] == 30.0
    assert kinds["five_hour"]["status"] == "ok"
    assert kinds["five_hour"]["source"] == "provider_api"
    assert kinds["five_hour"]["resets_at"] == reset_5h.isoformat()
    assert kinds["five_hour"]["updated_at"] == t1.isoformat()

    # Verify OpenAI account
    openai_acc = next(a for a in res["accounts"] if a["provider"] == "openai")
    assert openai_acc["account_label"] == "Codex"
    assert openai_acc["plan"] == "plus"
    assert openai_acc["hosts"] == ["host-1"]
    assert openai_acc["windows"][0]["used_percent"] == 57.0
    assert openai_acc["windows"][0]["status"] == "ok"

    # Routing hint
    assert "gemini: 30%" in res["routing_hint"]
    assert "codex: 57%" in res["routing_hint"]


def test_provider_quota_routing_hint_out_and_observed_exhausted(tmp_path: Path):
    from drover.server.providers.types import (
        ProviderAccountSnapshot,
        ProviderUsageWindow,
    )

    path = tmp_path / "nexus.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=path)

    # now: 2026-08-10 12:00:00Z
    now = datetime(2026, 8, 10, 12, 0, 0, tzinfo=timezone.utc)
    # Gemini reset at 14:59Z on same day
    gemini_reset = datetime(2026, 8, 10, 14, 59, 0, tzinfo=timezone.utc)
    # 3p reset: 7 days away
    claude_reset = datetime(2026, 8, 17, 2, 15, 30, tzinfo=timezone.utc)

    snap_google = ProviderAccountSnapshot(
        snapshot_id="snap-g",
        dedup_key="dedup-g",
        provider="google",
        account_label="arnab@example.com",
        plan_label=None,
        host_id="mac-mini",
        status="observed_exhausted",
        observed_at=now,
        windows=(
            ProviderUsageWindow(
                kind="five_hour",
                used_percent=100.0,
                remaining_value=0.0,
                window_minutes=300,
                resets_at=gemini_reset,
            ),
            ProviderUsageWindow(
                kind="seven_day_claude_gpt",
                used_percent=100.0,
                remaining_value=0.0,
                window_minutes=10080,
                resets_at=claude_reset,
            ),
        ),
        source="observed_429",
    )
    snap_openai = ProviderAccountSnapshot(
        snapshot_id="snap-o",
        dedup_key="dedup-o",
        provider="openai",
        account_label="Codex",
        plan_label="plus",
        host_id="mac-mini",
        status="ok",
        observed_at=now,
        windows=(
            ProviderUsageWindow(
                kind="primary",
                used_percent=57.0,
                remaining_value=None,
                window_minutes=300,
                resets_at=gemini_reset,
            ),
        ),
        source="codex-app-server",
    )

    class MockService:
        def latest_accounts(self):
            return [snap_google, snap_openai]

    res = mcp_tools.drover_provider_quota(
        duckdb_path=path,
        service=MockService(),
        now=now,
    )

    hint = res["routing_hint"]
    assert "agy-claude: observed exhausted until 2026-08-17 02:15Z" in hint
    assert "codex: 57%" in hint


def test_provider_quota_filter_by_provider(tmp_path: Path):
    from drover.server.providers.types import (
        ProviderAccountSnapshot,
        ProviderUsageWindow,
    )

    path = tmp_path / "nexus.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=path)

    t0 = datetime(2026, 8, 10, 10, 0, 0, tzinfo=timezone.utc)
    snap_google = ProviderAccountSnapshot(
        snapshot_id="snap-g",
        dedup_key="dedup-g",
        provider="google",
        account_label="u@g.com",
        plan_label=None,
        host_id="h1",
        status="ok",
        observed_at=t0,
        windows=(),
        source="agy-usage",
    )
    snap_openai = ProviderAccountSnapshot(
        snapshot_id="snap-o",
        dedup_key="dedup-o",
        provider="openai",
        account_label="Codex",
        plan_label=None,
        host_id="h1",
        status="ok",
        observed_at=t0,
        windows=(
            ProviderUsageWindow(
                kind="primary",
                used_percent=42.0,
                remaining_value=None,
                window_minutes=300,
                resets_at=t0 + timedelta(hours=2),
            ),
        ),
        source="codex-app-server",
    )

    class MockService:
        def latest_accounts(self):
            return [snap_google, snap_openai]

    res = mcp_tools.drover_provider_quota(
        duckdb_path=path,
        provider="openai",
        service=MockService(),
        now=t0,
    )
    assert len(res["accounts"]) == 1
    assert res["accounts"][0]["provider"] == "openai"
    assert res["routing_hint"] == "codex: 42%"


def test_provider_quota_fresh_probes_online_hosts(tmp_path: Path):
    from drover.server.harness.registry import HarnessRegistry

    path = tmp_path / "nexus.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=path)

    registry = HarnessRegistry(path)
    registry.register_host(host_id="host-online", display_name="Online", kind="mac")

    refreshed: list[str] = []

    class MockService:
        def refresh_host(self, host, *, fetch, record_failures):
            assert record_failures is False
            refreshed.append(host.host_id)

        def latest_accounts(self):
            return []

    # fresh=False: no refresh
    mcp_tools.drover_provider_quota(
        duckdb_path=path,
        fresh=False,
        service=MockService(),
    )
    assert refreshed == []

    # fresh=True: refreshes online hosts
    mcp_tools.drover_provider_quota(
        duckdb_path=path,
        fresh=True,
        service=MockService(),
        fetch=lambda host: {},
    )
    assert refreshed == ["host-online"]


def test_provider_quota_fresh_returns_within_timeout(tmp_path: Path):
    import time

    from drover.server.harness.registry import HarnessRegistry

    path = tmp_path / "nexus.duckdb"
    bootstrap(parquet_dir=tmp_path / "parquet", duckdb_path=path)
    HarnessRegistry(path).register_host(
        host_id="host-slow", display_name="Slow", kind="mac"
    )

    class SlowService:
        def refresh_host(self, host, *, fetch, record_failures):
            time.sleep(2.0)

        def latest_accounts(self):
            return []

    started = time.monotonic()
    mcp_tools.drover_provider_quota(
        duckdb_path=path,
        fresh=True,
        timeout_s=0.2,
        service=SlowService(),
        fetch=lambda host: {},
    )
    assert time.monotonic() - started < 1.5


@pytest.mark.parametrize("durations", [(10080,), (300, 10080), (None,)])
def test_provider_quota_preserves_native_codex_durations(tmp_path, durations):
    from drover.server.providers.types import (
        ProviderAccountSnapshot,
        ProviderUsageWindow,
    )

    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    snapshot = ProviderAccountSnapshot(
        snapshot_id="duration-test",
        dedup_key="duration-test",
        provider="openai",
        account_label="Test",
        plan_label=None,
        host_id="test-host",
        status="ok",
        observed_at=now,
        source="codex-app-server",
        windows=tuple(
            ProviderUsageWindow(kind=kind, used_percent=9, window_minutes=minutes)
            for kind, minutes in zip(("primary", "secondary"), durations)
        ),
    )
    from types import SimpleNamespace

    service = SimpleNamespace(latest_accounts=lambda: [snapshot])
    result = mcp_tools.drover_provider_quota(
        duckdb_path=tmp_path / "unused.duckdb", service=service, now=now
    )
    windows = result["accounts"][0]["windows"]
    assert [w["window_minutes"] for w in windows] == list(durations)
    assert [w["kind"] for w in windows] == [w.kind for w in snapshot.windows]


def test_provider_quota_excludes_unknown_and_billing_windows_from_routing(tmp_path):
    from drover.server.providers.types import (
        ProviderAccountSnapshot,
        ProviderUsageWindow,
    )

    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    snapshot = ProviderAccountSnapshot(
        snapshot_id="known-test",
        dedup_key="known-test",
        provider="anthropic",
        account_label="Test",
        plan_label=None,
        host_id="test-host",
        status="ok",
        observed_at=now,
        source="claude-oauth-usage",
        windows=tuple(
            ProviderUsageWindow(kind=kind, used_percent=percent)
            for kind, percent in [
                ("five_hour", 20),
                ("extra_usage", 100),
                ("iguana_necktie", 100),
                ("nimbus_quill", 100),
            ]
        ),
    )
    from types import SimpleNamespace

    service = SimpleNamespace(latest_accounts=lambda: [snapshot])
    result = mcp_tools.drover_provider_quota(
        duckdb_path=tmp_path / "unused.duckdb", service=service, now=now
    )
    assert [w["kind"] for w in result["accounts"][0]["windows"]] == [
        "five_hour",
        "extra_usage",
    ]
    assert result["routing_hint"] == "claude: 20%"
