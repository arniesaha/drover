#!/usr/bin/env python3
"""Protected-main publisher for the #1051 source-pinned proof only."""

import argparse
import hashlib
import json
import os
import pathlib
import urllib.request

PIN = "b31a59b135d74ea7da61c4a40a30c0610e10c2a7"
REPO = "arniesaha/drover"
p = argparse.ArgumentParser()
p.add_argument("--profile", type=pathlib.Path, required=True)
p.add_argument("--proof", type=pathlib.Path, required=True)
p.add_argument("--dry-run", action="store_true")
a = p.parse_args()
profile = json.loads(a.profile.read_text())
proof = json.loads(a.proof.read_text())


def is_sha256(value):
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


expected_pytest = [
    "-m",
    "pytest",
    "-q",
    "-p",
    "no:cacheprovider",
    "tests/test_work_queue_launch_postgres.py::test_exact_github_recovery_retries_signed_sessionless_intent_once",
    "tests/test_work_queue_launch_postgres.py::test_github_recovery_ignores_unrelated_offline_host",
    "tests/test_work_queue_launch_postgres.py::test_github_recovery_refuses_legacy_sessionless_peer",
    "tests/test_work_queue_launch_postgres.py::test_same_key_event_launch_refuses_unbound_target_even_when_session_exists",
]


def assert_command_shape(commands):
    assert len(commands) == 3
    assert [command.get("id") for command in commands] == [
        "structural-boundaries",
        "signed-target-recovery",
        "wrong-source-publisher-rejection",
    ]
    assert all(
        command.get("returncode") == 0
        and isinstance(command.get("argv"), list)
        and is_sha256(command.get("log_sha256"))
        for command in commands
    )
    assert commands[0]["argv"] == ["-I", "scripts/quality/boundaries.py"]
    assert commands[1]["argv"][: len(expected_pytest)] == expected_pytest
    assert len(commands[1]["argv"]) == len(expected_pytest) + 2
    assert commands[1]["argv"][-2].startswith("--basetemp=")
    assert commands[1]["argv"][-1].startswith("--junitxml=")
    assert len(commands[2]["argv"]) == 5
    assert commands[2]["argv"][0] == "-c"
    assert "wrong_source" in commands[2]["argv"][1]
    assert pathlib.Path(commands[2]["argv"][2]).name == "publish-check.py"
    assert pathlib.Path(commands[2]["argv"][3]).name == "profile-candidate.json"
    assert pathlib.Path(commands[2]["argv"][4]).name == "invalid-proof.json"


assert profile["pull_number"] == 1050 and profile["app_id"] == 15368
assert profile["review_mode"] == "independent_check"
assert "owner_id" not in profile
assert profile["behavioral_check"] == "github-event-successor-1051-outcome"
assert proof["source"] == PIN and proof["passed"] is True
assert is_sha256(proof["lock_sha256"])
assert isinstance(proof["interpreter"], str) and proof["interpreter"]
assert_command_shape(proof["commands"])
assert proof["counts"] == {"tests": 5, "skipped": 0, "errors": 0, "failures": 0}
assert proof["invalid_result_rejected"] == {"case": "wrong_source", "rejected": True}
revision_profile = dict(profile, owner_id=None)
revision = hashlib.sha256(
    json.dumps(revision_profile, sort_keys=True).encode()
).hexdigest()
summary = (
    "Independent PR1050 signed-target proof retained the original target, "
    "kept unrelated offline hosts out of its inspection set, and rejected an "
    "owner-held invalid proof. Installation and live event-chain acceptance "
    "remain separate."
)
text = json.dumps(proof, sort_keys=True, indent=2)
assert len(text.encode()) < 40000
payload = {
    "name": profile["behavioral_check"],
    "head_sha": PIN,
    "status": "completed",
    "conclusion": "success",
    "external_id": revision,
    "output": {
        "title": "Pinned GitHub event-successor outcome",
        "summary": summary,
        "text": text,
    },
}
if a.dry_run:
    print(json.dumps({"profile_revision": revision, "payload": payload}, indent=2))
    raise SystemExit
token = os.environ["GITHUB_TOKEN"]
base = "https://api.github.com/repos/" + REPO
headers = {
    "Authorization": "Bearer " + token,
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}


def request(method, path, body=None):
    req = urllib.request.Request(
        base + path,
        headers=headers,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
    )
    with urllib.request.urlopen(req, timeout=20) as response:
        return json.load(response)


pull = request("GET", "/pulls/1050")
assert pull["head"]["sha"] == PIN
existing = request("GET", "/commits/" + PIN + "/check-runs?per_page=100")["check_runs"]
matching = [
    check
    for check in existing
    if check["name"] == payload["name"] and check.get("external_id") == revision
]
if matching:
    assert (
        len(matching) == 1
    ), "ambiguous prior publication; inspect, never blindly retry"
    old = request("GET", "/check-runs/" + str(matching[0]["id"]))
    assert all(
        old.get(key) == payload[key]
        for key in ("head_sha", "conclusion", "external_id")
    )
    assert all(
        old["output"][key] == payload["output"][key] for key in ("summary", "text")
    )
    print(json.dumps({"reused_check_id": old["id"]}))
else:
    result = request("POST", "/check-runs", payload)
    print(json.dumps({"created_check_id": result["id"]}))
