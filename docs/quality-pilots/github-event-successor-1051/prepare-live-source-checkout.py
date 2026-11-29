#!/usr/bin/env python3
"""Materialize #1051's pinned behavioral source beside its packet checkout.

The reviewed packet and its owner-held brief live at protected-main HEAD.  The
behavioral source predates that packet, so a worker must not treat its assigned
packet worktree as a substitute for the pinned PR head.  This packet-local
helper fetches only the reviewed, fixed PR head from the assigned checkout's
existing ``origin`` when a shallow checkout lacks that object.  It then uses
Git's detached-worktree facility and never accepts a caller-selected revision
or changes either checkout's contents.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

PACKET = Path(__file__).resolve().parent
sys.path.insert(0, str(PACKET))

from config_contract import BRIEF_REF, PIN, brief_ref  # noqa: E402


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise AssertionError(result.stderr.strip() or "git source checkout failed")
    return result.stdout.strip()


def has_commit(cwd: Path, revision: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(cwd), "cat-file", "-e", f"{revision}^{{commit}}"],
            capture_output=True,
        ).returncode
        == 0
    )


parser = argparse.ArgumentParser()
parser.add_argument("--assigned-cwd", type=Path, required=True)
parser.add_argument("--source-cwd", type=Path, required=True)
args = parser.parse_args()

assigned = args.assigned_cwd.resolve()
source = args.source_cwd.resolve()
scratch = (Path.home() / "scratch").resolve()
assert source.is_relative_to(scratch), "source checkout must be under ~/scratch"
assert not source.exists(), "source checkout already exists"
assert not source.is_relative_to(assigned), "source checkout overlaps assigned worktree"
assert not assigned.is_relative_to(source), "source checkout overlaps assigned worktree"
assert source.parent.is_dir(), "source checkout parent must exist"

# This check binds the packet checkout to the reviewed brief before Git sees
# the candidate commit. The candidate intentionally does not contain it.
reference = brief_ref(assigned, BRIEF_REF)
if not has_commit(assigned, PIN):
    git(assigned, "fetch", "--no-tags", "--depth=1", "origin", PIN)
assert has_commit(assigned, PIN), "pinned behavioral source is unavailable"
git(assigned, "worktree", "add", "--detach", str(source), PIN)
assert git(source, "rev-parse", "HEAD") == PIN, "wrong behavioral source"
assert not git(
    source, "status", "--porcelain", "--untracked-files=no"
), "behavioral source is dirty"
print(
    json.dumps(
        {
            "assigned_packet_head": git(assigned, "rev-parse", "HEAD"),
            "brief_ref": reference,
            "source": str(source),
            "source_head": PIN,
        },
        sort_keys=True,
    )
)
