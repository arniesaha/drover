"""Protect the source-pinned #1051 successor packet."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from drover.server.work_queue.config import GitHubAcceptanceProfile
from drover.server.work_queue.worker_mcp import BoundWorkControl

ROOT = Path(__file__).parents[1]
PACKET = ROOT / "docs/quality-pilots/github-event-successor-1051"
PIN = "b31a59b135d74ea7da61c4a40a30c0610e10c2a7"
MERGE_COMMIT = "7940b8077c8f4a294dcda5073286d93159c34917"
BRIEF_REF = "docs/quality-pilots/github-event-successor-1051/owner-held-live-brief.md"


def _proof(source=PIN):
    return {
        "source": source,
        "passed": True,
        "lock_sha256": "a" * 64,
        "interpreter": "/isolated/venv/bin/python",
        "commands": [
            {
                "id": "structural-boundaries",
                "argv": ["-I", "scripts/quality/boundaries.py"],
                "returncode": 0,
                "log_sha256": "b" * 64,
            },
            {
                "id": "signed-target-recovery",
                "argv": [
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    "tests/test_work_queue_launch_postgres.py::test_exact_github_recovery_retries_signed_sessionless_intent_once",
                    "tests/test_work_queue_launch_postgres.py::test_github_recovery_ignores_unrelated_offline_host",
                    "tests/test_work_queue_launch_postgres.py::test_github_recovery_refuses_legacy_sessionless_peer",
                    "tests/test_work_queue_launch_postgres.py::test_same_key_event_launch_refuses_unbound_target_even_when_session_exists",
                    "--basetemp=/isolated/pytest",
                    "--junitxml=/isolated/results.xml",
                ],
                "returncode": 0,
                "log_sha256": "c" * 64,
            },
            {
                "id": "wrong-source-publisher-rejection",
                "argv": [
                    "-c",
                    "assert proof['source'] == 'wrong_source'",
                    "/trusted/publish-check.py",
                    "/trusted/profile-candidate.json",
                    "/isolated/invalid-proof.json",
                ],
                "returncode": 0,
                "log_sha256": "d" * 64,
            },
        ],
        "counts": {"tests": 5, "skipped": 0, "errors": 0, "failures": 0},
        "invalid_result_rejected": {"case": "wrong_source", "rejected": True},
    }


def _publish(tmp_path, proof):
    evidence = tmp_path / "proof.json"
    evidence.write_text(json.dumps(proof))
    return subprocess.run(
        [
            sys.executable,
            "-I",
            str(PACKET / "publish-check.py"),
            "--profile",
            str(PACKET / "profile-candidate.json"),
            "--proof",
            str(evidence),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )


def _run(script, *args):
    return subprocess.run(
        [sys.executable, "-I", str(PACKET / script), *map(str, args)],
        capture_output=True,
        text=True,
    )


def _baseline(path, p1, policy_path, native_cwd):
    quote = json.dumps
    path.write_text(f"""[work_queue]
enabled = true
shadow_mode = false
workspace_id = "packet-test"
principal_roles = {{ owner = "coordinator" }}
[work_queue.execution]
global_max_workers = 2
[[work_queue.goals]]
goal_id = "quality-cohort-1024"
repo = "arniesaha/drover"
goal_label = "goal:quality-cohort-1024"
[work_queue.goals.credential]
token_env = "DROVER_WORK_QUEUE_GITHUB_TOKEN"
capabilities = ["issues_read", "issues_write", "pulls_read", "checks_read", "actions_read"]
[work_queue.goals.github_acceptance_profiles."1031"]
pull_number = {p1['pull_number']}
criteria = {quote(p1['criteria'])}
instructions = {quote(p1['instructions'])}
behavioral_check = {quote(p1['behavioral_check'])}
app_id = {p1['app_id']}
review_mode = {quote(p1['review_mode'])}
amendment_record = {quote(p1['amendment_record'])}
[[work_queue.goals]]
goal_id = "native-owner-canary-848"
repo = "arniesaha/drover"
goal_label = "goal:native-owner-canary-848"
policy_path = {quote(str(policy_path))}
execution_enabled = true
execution_budget = 9.0
execution_estimated_cost = 2.5
execution_max_workers = 1
brief_ref = "authorized:goal:native-owner-canary-848"
continuity_owner_id = "drover:owner/native-owner-canary-848"
continuity_owner_harness = "codex"
continuity_owner_model = "gpt-5.6-terra"
[work_queue.goals.execution_cwds]
studio = {quote(str(native_cwd))}
[work_queue.goals.credential]
token_env = "DROVER_WORK_QUEUE_GITHUB_TOKEN"
capabilities = ["issues_read", "issues_write", "pulls_read", "checks_read", "actions_read"]
[server]
metrics_host = "127.0.0.1"
""")


def test_1051_profile_marker_publisher_and_workflow_are_source_pinned(tmp_path):
    profile = GitHubAcceptanceProfile.model_validate(
        json.loads((PACKET / "profile-candidate.json").read_text())
    )
    verdict = json.loads((PACKET / "preparation-verdict.json").read_text())
    marker = (PACKET / "pilot-issue-body.md").read_text()
    assert profile.pull_number == verdict["pull_number"] == 1050
    assert verdict["source"] == PIN
    assert verdict["merged_runtime_source"] == MERGE_COMMIT
    assert verdict["profile_revision"] == profile.revision
    assert (
        f"<!-- drover:acceptance -->\n{profile.criteria}\n<!-- /drover:acceptance -->"
        in marker
    )
    for line in (PACKET / "SHA256SUMS").read_text().splitlines():
        expected, name = line.split("  ", maxsplit=1)
        assert hashlib.sha256((PACKET / name).read_bytes()).hexdigest() == expected

    accepted = _publish(tmp_path, _proof())
    assert accepted.returncode == 0, accepted.stderr
    payload = json.loads(accepted.stdout)["payload"]
    assert payload["head_sha"] == PIN and payload["external_id"] == profile.revision
    assert _publish(tmp_path, _proof(MERGE_COMMIT)).returncode != 0
    assert _publish(tmp_path, _proof("0" * 40)).returncode != 0
    wrong_command = _proof()
    wrong_command["commands"][1]["argv"][5] = "tests/test_unreviewed.py::test_anything"
    assert _publish(tmp_path, wrong_command).returncode != 0

    workflow = yaml.load(
        (ROOT / ".github/workflows/github-event-successor-1051.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    proof, publish = workflow["jobs"]["proof"], workflow["jobs"]["publish"]
    assert workflow["permissions"] == {"contents": "read"}
    assert proof["permissions"] == {"contents": "read"}
    assert publish["permissions"] == {"contents": "read", "checks": "write"}
    proof_steps = "\n".join(step.get("run", "") for step in proof["steps"])
    publish_steps = "\n".join(step.get("run", "") for step in publish["steps"])
    assert PIN in proof_steps and "GITHUB_TOKEN" not in proof_steps
    assert "git -C candidate" not in publish_steps
    assert "candidate/.venv" not in publish_steps


def test_1051_projection_preserves_p1_and_requires_committed_brief(tmp_path):
    p1 = json.loads(
        (ROOT / "docs/quality-pilots/p1-runner/profile-candidate.json").read_text()
    )
    baseline = tmp_path / "baseline.toml"
    native_cwd, execution_cwd = tmp_path / "native", tmp_path / "execution"
    native_cwd.mkdir()
    execution_brief = execution_cwd / BRIEF_REF
    execution_brief.parent.mkdir(parents=True)
    execution_brief.write_bytes((PACKET / "owner-held-live-brief.md").read_bytes())
    for command in (
        ["git", "init", "-q", str(execution_cwd)],
        ["git", "-C", str(execution_cwd), "add", BRIEF_REF],
        [
            "git",
            "-C",
            str(execution_cwd),
            "-c",
            "user.name=packet",
            "-c",
            "user.email=packet@example.invalid",
            "commit",
            "-qm",
            "brief",
        ],
    ):
        subprocess.run(command, check=True)
    _baseline(
        baseline,
        p1,
        ROOT / "src/drover/server/work_queue/policy-v1.json",
        native_cwd,
    )
    projection = tmp_path / "projection.json"
    arguments = [
        "--baseline-config",
        baseline,
        "--native-template-goal",
        "native-owner-canary-848",
        "--execution-host",
        "studio",
        "--execution-cwd",
        execution_cwd,
        "--brief-ref",
        BRIEF_REF,
    ]
    prepared = _run(
        "prepare-private-config.py",
        *arguments,
        "--profile",
        PACKET / "profile-candidate.json",
        "--output",
        projection,
    )
    assert prepared.returncode == 0, prepared.stderr
    validated = _run(
        "validate-private-config.py", *arguments, "--projection", projection
    )
    assert validated.returncode == 0, validated.stderr
    record = json.loads(projection.read_text())
    target = next(
        goal
        for goal in record["work_queue"]["goals"]
        if goal["goal_id"] == "github-event-successor-1051"
    )
    assert target["github_existing_session_bindings"] == {}
    assert target["execution_cwds"] == {"studio": str(execution_cwd.resolve())}
    assert target["credential"]["capabilities"] == [
        "issues_read",
        "issues_write",
        "pulls_read",
        "checks_read",
        "actions_read",
    ]

    for mutate in (
        lambda value: value["work_queue"]["principal_roles"].update({"owner": "agent"}),
        lambda value: next(
            goal
            for goal in value["work_queue"]["goals"]
            if goal["goal_id"] == "quality-cohort-1024"
        )["credential"]["capabilities"].append("contents_read"),
        lambda value: next(
            goal
            for goal in value["work_queue"]["goals"]
            if goal["goal_id"] == "github-event-successor-1051"
        ).update({"execution_estimated_cost": 99}),
    ):
        changed = json.loads(json.dumps(record))
        mutate(changed)
        rejected = tmp_path / "rejected.json"
        rejected.write_text(json.dumps(changed))
        assert (
            _run(
                "validate-private-config.py", *arguments, "--projection", rejected
            ).returncode
            != 0
        )

    assert (
        _run(
            "verify-live-brief.py",
            "--execution-cwd",
            execution_cwd,
            "--brief-ref",
            BRIEF_REF,
        ).returncode
        == 0
    )
    execution_brief.write_text("tampered\n")
    assert (
        _run(
            "verify-live-brief.py",
            "--execution-cwd",
            execution_cwd,
            "--brief-ref",
            BRIEF_REF,
        ).returncode
        != 0
    )


def test_1051_brief_requires_distinct_in_turn_updates(monkeypatch):
    calls = []
    monkeypatch.setattr(
        BoundWorkControl,
        "_call",
        lambda _self, operation, arguments: calls.append((operation, arguments))
        or {"outcome": "deferred"},
    )
    work = BoundWorkControl(
        "http://127.0.0.1:8080",
        "paired-host-bearer",
        "signed-work-key",
        "github-event-successor-1051",
        1051,
    )
    assert work.update("complete") == {"outcome": "deferred"}
    assert work.update("verified", evidence_key="check-run:77") == {
        "outcome": "deferred"
    }
    assert calls[0][1]["action"] == "complete"
    assert calls[1][1]["action"] == "verified"
    brief = (PACKET / "owner-held-live-brief.md").read_text()
    assert "distinct bound session and turn" in brief
    assert "The coordinator must not submit" in brief


def test_1051_brief_keeps_packet_provenance_separate_from_pinned_source(tmp_path):
    """The later packet brief cannot be mistaken for the earlier test source."""
    assigned = tmp_path / "assigned-packet"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", ROOT.resolve().as_uri(), str(assigned)],
        check=True,
    )
    # Stage the whole current packet in a clean synthetic commit.  This models
    # a candidate assigned checkout before it lands, while --allow-empty keeps
    # the fixture valid once that exact packet is already committed.
    assigned_packet = assigned / PACKET.relative_to(ROOT)
    shutil.copytree(PACKET, assigned_packet, dirs_exist_ok=True)
    subprocess.run(
        ["git", "-C", str(assigned), "add", str(PACKET.relative_to(ROOT))],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(assigned),
            "-c",
            "user.name=packet",
            "-c",
            "user.email=packet@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "packet brief",
        ],
        check=True,
    )
    assert (
        subprocess.check_output(
            ["git", "-C", str(assigned), "rev-parse", "HEAD"], text=True
        ).strip()
        != PIN
    )
    assert (
        subprocess.check_output(
            ["git", "-C", str(assigned), "rev-parse", "--is-shallow-repository"],
            text=True,
        ).strip()
        == "true"
    )
    assert (
        subprocess.run(
            ["git", "-C", str(assigned), "cat-file", "-e", f"{PIN}^{{commit}}"],
            capture_output=True,
        ).returncode
        != 0
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    source = scratch / "pinned-source"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(
                assigned
                / "docs/quality-pilots/github-event-successor-1051/prepare-live-source-checkout.py"
            ),
            "--assigned-cwd",
            str(assigned),
            "--source-cwd",
            str(source),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(tmp_path)},
    )
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["source_head"] == PIN
    assert receipt["assigned_packet_head"] != PIN
    assert (
        subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
        ).strip()
        == PIN
    )
    assert not (source / BRIEF_REF).exists()
