#!/usr/bin/env python3
"""Fail closed unless the selected harness runtime parses the #1065 binding."""

import argparse
import json
import subprocess
import sys

GOAL = "github-event-successor-1051-r2"
ISSUE = 1065
REVISION = "c49ec466ff847983395ff32501bdf36f81b73c941cd2f58bf6eb61904b2bb438"


parser = argparse.ArgumentParser()
parser.add_argument(
    "--harness-python",
    required=True,
    help="Python executable used by the selected harnessd process",
)
args = parser.parse_args()

probe = """
import json
from drover.server.harness.work_coordinator import parse_unverified_work_coordinator_continuity

revision = {revision!r}
continuity, _ = parse_unverified_work_coordinator_continuity({{
    "work_coordinator_continuity": {{
        "run_id": "work-" + "a" * 64,
        "owner_id": "drover:owner/{goal}",
        "authority_scope": "implementation",
        "objective": "#1065 GitHub event adoption compatibility probe",
        "goal_id": {goal!r},
        "item_number": {issue},
        "github_event_delivery_profile_revision": revision,
        "delivery_role": "integration_serialized",
        "repository": "arniesaha/drover",
        "serialization_key": {goal!r},
        "binding_signature": "capability-probe-only",
    }}
}})
if continuity is None or continuity.github_event_delivery_profile_revision != revision:
    raise RuntimeError("GitHub delivery binding was not retained")
print(json.dumps({{"github_event_delivery_profile_revision": revision}}))
""".format(goal=GOAL, issue=ISSUE, revision=REVISION)

completed = subprocess.run(
    [args.harness_python, "-I", "-c", probe],
    capture_output=True,
    text=True,
)
if completed.returncode:
    print(
        json.dumps(
            {
                "compatible": False,
                "reason": "selected harness runtime rejects the #1065 GitHub delivery binding",
            }
        )
    )
    raise SystemExit(completed.returncode)
try:
    observed = json.loads(completed.stdout)
except json.JSONDecodeError as exc:
    raise SystemExit("harness compatibility probe returned invalid JSON") from exc
if observed.get("github_event_delivery_profile_revision") != REVISION:
    raise SystemExit("harness compatibility probe did not retain the exact revision")
print(json.dumps({"compatible": True, "profile_revision": REVISION}, indent=2))
