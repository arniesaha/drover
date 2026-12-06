"""Contracts that keep CI on GitHub-hosted runners and off this fleet."""

from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS_DIR = Path(__file__).parents[1] / ".github" / "workflows"


def test_production_testflight_is_manual_local_networking_and_credential_isolated() -> (
    None
):
    path = WORKFLOWS_DIR / "ios-testflight-production.yml"
    assert path.exists(), "production TestFlight workflow is missing"
    workflow = load_workflow(path.name)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {
        "version",
        "build",
        "purpose",
        "internal_group",
        "upload",
    }
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"archive-upload"}
    upload = workflow["jobs"]["archive-upload"]
    assert upload["if"] == (
        "github.ref == 'refs/heads/main' || "
        "(github.ref == 'refs/heads/ci/testflight-widget-profile' && "
        "inputs.upload == false)"
    )
    assert upload["environment"] == "ios-testflight-upload"
    assert upload["runs-on"] == "macos-26"
    assert (
        upload["env"]["DEVELOPER_DIR"]
        == "/Applications/Xcode_26.6.app/Contents/Developer"
    )
    assert "DROVER_TESTFLIGHT_STAGING_URL" not in upload["env"]
    assert upload["env"]["EXPORT_PURPOSE"] == (
        "${{ inputs.purpose || 'internal-testflight' }}"
    )
    purpose = workflow["on"]["workflow_dispatch"]["inputs"]["purpose"]
    assert purpose == {
        "description": "Export purpose: internal-testflight (default) or app-store; export does not submit or release",
        "required": "false",
        "default": "internal-testflight",
        "type": "choice",
        "options": ["internal-testflight", "app-store"],
    }
    assert "preflight" not in str(workflow).lower()
    commands = "\n".join(step.get("run", "") for step in upload["steps"])
    assert "--channel testflight-production" in commands
    # archive.sh/export_ipa.sh enforce the Store local-networking ATS posture.
    assert "--unrestricted-hubs" not in commands
    assert "--staging-url" not in commands
    for script in (
        "setup_distribution_signing.sh",
        "archive.sh",
        "export_ipa.sh",
        "upload_testflight.sh",
        "cleanup_distribution_signing.sh",
    ):
        assert script in commands
    assert '--purpose "$EXPORT_PURPOSE"' in commands
    cleanup = next(
        s for s in upload["steps"] if s.get("name") == "Remove temporary credentials"
    )
    assert cleanup["if"] == "always()"
    upload_step = next(
        s
        for s in upload["steps"]
        if s.get("name")
        == "Validate, upload, wait for Apple processing and assign internal group"
    )
    assert upload_step["if"] == "${{ inputs.upload }}"


def test_production_testflight_requires_exact_sha_ci_instead_of_repeating_tests():
    workflow = load_workflow("ios-testflight-production.yml")
    job = workflow["jobs"]["archive-upload"]
    assert job["permissions"] == {
        "contents": "read",
        "actions": "read",
        "checks": "read",
    }
    steps = job["steps"]
    assert steps[0]["with"]["ref"] == "${{ github.sha }}"
    gate = steps[1]
    assert gate["name"] == "Require successful iOS CI for dispatch SHA"
    assert gate["run"] == "python3 scripts/ios/require_ios_ci.py"
    assert gate["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}
    assert gate["timeout-minutes"] == "2"
    assert "if" not in gate
    commands = "\n".join(step.get("run", "") for step in steps)
    assert "swift test" not in commands
    assert "simctl" not in commands
    assert "-only-testing:" not in commands
    for name in (
        "Run DroverKit package tests",
        "Run app unit tests",
        "Run deterministic and accessibility UI journeys",
    ):
        assert not any(step.get("name") == name for step in steps)
    ios = load_workflow("ios.yml")
    assert "main" in ios["on"]["push"]["branches"]
    assert set(ios["jobs"]) == {"build-and-test"}
    from ios.require_ios_ci import REQUIRED_CHECKS

    assert REQUIRED_CHECKS == {ios["jobs"]["build-and-test"]["name"]}


def test_app_store_inventory_is_manual_main_only_and_get_only():
    workflow = load_workflow("ios-app-store-inventory.yml")
    assert set(workflow["on"]) == {"workflow_dispatch"}
    dispatch = workflow["on"]["workflow_dispatch"]
    assert dispatch["inputs"]["prerelease_access_probe"]["type"] == "boolean"
    assert dispatch["inputs"]["public_version_readback"] == {
        "description": "Read saved public App Store version metadata with GET-only reads",
        "required": "false",
        "default": "false",
        "type": "boolean",
    }
    assert "expected_key_id" not in dispatch["inputs"]
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"inventory"}
    job = workflow["jobs"]["inventory"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["environment"] == "ios-testflight-upload"
    assert job["runs-on"] == "ubuntu-latest"
    assert job["permissions"] == {"contents": "read"}
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    assert "scripts/ios/testflight_inventory.py" in commands
    assert "--diagnostic-output" in commands
    assert "--prerelease-access-probe" in commands
    assert "--expected-key-id-env" in commands
    assert '"$EXPECTED_KEY_ID"' not in commands
    for forbidden in (
        "archive.sh",
        "export_ipa.sh",
        "setup_distribution_signing.sh",
        "upload_testflight.sh",
        "xcodebuild",
        "keychain",
        "POST",
        "PATCH",
    ):
        assert forbidden not in commands
    query = next(
        step
        for step in job["steps"]
        if step.get("name") == "Query App Store Connect inventory"
    )
    assert set(query["env"]) == {
        "DROVER_APPSTORE_API_KEY_ID",
        "DROVER_APPSTORE_API_ISSUER_ID",
    }
    probe = next(
        step
        for step in job["steps"]
        if step.get("name") == "Diagnose App Store Connect prerelease access"
    )
    assert set(probe["env"]) == {
        "DROVER_APPSTORE_API_KEY_ID",
        "DROVER_APPSTORE_API_ISSUER_ID",
        "EXPECTED_KEY_ID",
    }
    assert probe["env"]["EXPECTED_KEY_ID"] == (
        "${{ secrets.DROVER_APPSTORE_EXPECTED_KEY_ID }}"
    )
    public = next(
        step
        for step in job["steps"]
        if step.get("name") == "Read saved public App Store version metadata"
    )
    assert (
        public["if"]
        == "${{ inputs.public_version_readback && !inputs.prerelease_access_probe && !inputs.candidate_build_availability }}"
    )
    assert "--public-version-readback" in public["run"]
    assert set(public["env"]) == {
        "DROVER_APPSTORE_API_KEY_ID",
        "DROVER_APPSTORE_API_ISSUER_ID",
    }
    upload = next(
        step
        for step in job["steps"]
        if step.get("name") == "Upload sanitized inventory"
    )
    assert "app-store-connect-inventory-diagnostic.json" in upload["with"]["path"]
    assert "app-store-connect-public-version-readback.json" in upload["with"]["path"]
    assert any(
        step.get("name") == "Remove transient ASC credential"
        and step.get("if") == "always()"
        for step in job["steps"]
    )


def _run_production_python_step(name, monkeypatch, tmp_path):
    """Execute the real embedded workflow program; callers stub external tools."""
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    steps = load_workflow("ios-testflight-production.yml")["jobs"]["archive-upload"][
        "steps"
    ]
    program = next(s["run"] for s in steps if s.get("name") == name)
    assert program.startswith("python3 - <<'PY'\n")
    exec(compile(program.split("\n", 1)[1].rsplit("\nPY", 1)[0], name, "exec"), {})


def test_production_cleanup_restores_search_list_and_removes_credentials(
    monkeypatch, tmp_path
):
    import json
    import subprocess

    original = [
        "/private/runner/login.keychain-db",
        "/Library/Keychains/System.keychain",
    ]
    snapshot = tmp_path / "drover-keychain-state"
    snapshot.mkdir()
    (snapshot / "keychain-search-list.json").write_text(json.dumps(original))
    signing = tmp_path / "drover-distribution-signing"
    signing.mkdir()
    (signing / "signing-state").write_text("private state")
    keys = tmp_path / "private_keys"
    keys.mkdir()
    (keys / "AuthKey_EXAMPLE123.p8").write_text("private key")
    commands = []

    def external(command, **kwargs):
        commands.append(command)
        assert kwargs["capture_output"] is True
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", external)
    _run_production_python_step("Remove temporary credentials", monkeypatch, tmp_path)
    assert commands[0] == ["security", "list-keychains", "-d", "user", "-s", *original]
    assert commands[1] == [
        "scripts/ios/cleanup_distribution_signing.sh",
        "--state",
        str(signing / "signing-state"),
    ]
    assert not keys.exists() and not signing.exists() and not snapshot.exists()


def test_production_cleanup_retains_signing_recovery_state_when_cleanup_fails(
    monkeypatch, tmp_path
):
    import json
    import subprocess

    snapshot = tmp_path / "drover-keychain-state"
    snapshot.mkdir()
    (snapshot / "keychain-search-list.json").write_text(
        json.dumps(["/private/runner/login.keychain-db"])
    )
    signing = tmp_path / "drover-distribution-signing"
    signing.mkdir()
    state = signing / "signing-state"
    state.write_text("recovery state")
    keys = tmp_path / "private_keys"
    keys.mkdir()
    (keys / "AuthKey_EXAMPLE123.p8").write_text("private key")

    def external(command, **kwargs):
        if command[0] == "scripts/ios/cleanup_distribution_signing.sh":
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", external)
    with pytest.raises(SystemExit, match="credential cleanup failed"):
        _run_production_python_step(
            "Remove temporary credentials", monkeypatch, tmp_path
        )

    assert signing.is_dir()
    assert state.is_file()
    assert not keys.exists()
    assert not snapshot.exists()


def test_production_cleanup_retains_setup_failure_recovery_state(monkeypatch, tmp_path):
    signing = tmp_path / "drover-distribution-signing"
    signing.mkdir()
    recovery = signing / "cleanup-recovery"
    recovery.write_text("keychain=/private/runner/drover.keychain-db\n")
    keys = tmp_path / "private_keys"
    keys.mkdir()
    (keys / "AuthKey_EXAMPLE123.p8").write_text("private key")

    with pytest.raises(SystemExit, match="credential cleanup failed"):
        _run_production_python_step(
            "Remove temporary credentials", monkeypatch, tmp_path
        )

    assert signing.is_dir()
    assert recovery.is_file()
    assert not keys.exists()


def test_production_apple_key_is_private_and_cleanup_survives_tool_failure(
    monkeypatch, tmp_path
):
    import base64
    import stat
    import subprocess

    material = b"synthetic private Apple key"
    monkeypatch.setenv("CANDIDATE_VERSION", "0.1.0")
    monkeypatch.setenv("CANDIDATE_BUILD", "3")
    monkeypatch.setenv("TESTFLIGHT_INTERNAL_GROUP", "Drover Internal")
    monkeypatch.setenv("DROVER_APPSTORE_API_KEY_ID", "EXAMPLE123")
    monkeypatch.setenv(
        "DROVER_APPSTORE_API_ISSUER_ID", "00000000-0000-0000-0000-000000000000"
    )
    monkeypatch.setenv(
        "DROVER_APPSTORE_API_PRIVATE_KEY_BASE64", base64.b64encode(material).decode()
    )

    def upload_failure(command, **kwargs):
        key = tmp_path / "private_keys/AuthKey_EXAMPLE123.p8"
        assert key.read_bytes() == material
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
        assert stat.S_IMODE(key.parent.stat().st_mode) == 0o700
        assert material.decode() not in str(command)
        assert command[command.index("--version") + 1] == "0.1.0"
        assert command[command.index("--build") + 1] == "3"
        assert command[command.index("--internal-group") + 1] == "Drover Internal"
        assert "--info-plist" in command
        assert "--validate" in command
        assert "DROVER_APPSTORE_API_PRIVATE_KEY_BASE64" not in kwargs["env"]
        raise subprocess.CalledProcessError(1, command, stderr="private diagnostic")

    monkeypatch.setattr(subprocess, "run", upload_failure)
    with pytest.raises(
        SystemExit,
        match="^upload or TestFlight distribution failed; see sanitized diagnostics and upload-record.json$",
    ):
        _run_production_python_step(
            "Validate, upload, wait for Apple processing and assign internal group",
            monkeypatch,
            tmp_path,
        )
    _run_production_python_step("Remove temporary credentials", monkeypatch, tmp_path)
    assert not (tmp_path / "private_keys").exists()


def load_workflow(name: str) -> dict[str, Any]:
    """Load a workflow without YAML 1.1 coercing the ``on`` key."""
    path = WORKFLOWS_DIR / name
    return yaml.load(path.read_text(), Loader=yaml.BaseLoader)


def test_cohort1024_publisher_isolated_from_credential_free_candidate_proof():
    workflow = load_workflow("cohort1024-independent-quota.yml")
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"proof", "publish"}

    proof = workflow["jobs"]["proof"]
    publish = workflow["jobs"]["publish"]
    assert proof["permissions"] == {"contents": "read"}
    assert publish["permissions"] == {"contents": "read", "checks": "write"}
    assert publish["needs"] == "proof"
    assert "github.ref == 'refs/heads/main'" in proof["if"]

    proof_commands = "\n".join(step.get("run", "") for step in proof["steps"])
    publish_commands = "\n".join(step.get("run", "") for step in publish["steps"])
    assert "5202c2359483a58b2916c58acac5f11ee2df20b8" in proof_commands
    assert "GITHUB_TOKEN" not in proof_commands
    assert "git -C candidate" not in publish_commands
    assert "candidate/.venv" not in publish_commands
    assert "publish-check.py" in publish_commands


def test_public_pr_workflows_stay_github_hosted() -> None:
    python_ci = load_workflow("ci.yml")
    ios_ci = load_workflow("ios.yml")

    assert python_ci["permissions"] == {"contents": "read"}
    assert ios_ci["permissions"] == {"contents": "read"}
    assert python_ci["jobs"]["build-and-test"]["runs-on"] == "ubuntu-latest"
    assert ios_ci["jobs"]["build-and-test"]["runs-on"] == "macos-15"
    assert "pull_request" in python_ci["on"]
    assert "pull_request" in ios_ci["on"]
    assert "workflow_dispatch" in python_ci["on"]


def test_ci_provisions_the_fixed_1051_head_for_shallow_packet_checks() -> None:
    steps = load_workflow("ci.yml")["jobs"]["build-and-test"]["steps"]
    provision = next(
        step
        for step in steps
        if step.get("name") == "Provision fixed #1051 source for packet tests"
    )
    pinned_ref = "refs/drover/pinned/github-event-successor-1051"
    pin = "b31a59b135d74ea7da61c4a40a30c0610e10c2a7"
    assert provision["run"] == (
        f"git fetch --no-tags --depth=1 origin {pin}:{pinned_ref}\n"
        f'test "$(git rev-parse {pinned_ref})" = "{pin}"\n'
    )
    assert steps.index(steps[0]) < steps.index(provision)


def test_public_workflows_select_expensive_suites_from_changed_paths() -> None:
    python_ci = load_workflow("ci.yml")
    ios_ci = load_workflow("ios.yml")

    python_steps = python_ci["jobs"]["build-and-test"]["steps"]
    ios_steps = ios_ci["jobs"]["build-and-test"]["steps"]

    for steps in (python_steps, ios_steps):
        checkout = steps[0]
        assert checkout["uses"] == "actions/checkout@v4"
        assert checkout["with"]["fetch-depth"] == "0"
        selectors = [
            step
            for step in steps
            if "scripts/ci/select_test_scope.py" in step.get("run", "")
        ]
        assert len(selectors) == 1
        assert selectors[0]["id"] == "scope"
        assert selectors[0]["env"]["BASE_SHA"] == (
            "${{ github.event.pull_request.base.sha }}"
        )

    python_lightweight = next(
        step for step in python_steps if step.get("name") == "Run lightweight checks"
    )
    assert python_lightweight["env"]["BASE_SHA"] == (
        "${{ github.event.pull_request.base.sha }}"
    )
    assert 'git diff --check "$BASE_SHA"...HEAD' in python_lightweight["run"]
    ios_lightweight = next(
        step for step in ios_steps if step.get("name") == "Run lightweight checks"
    )
    assert ios_lightweight["env"]["BASE_SHA"] == (
        "${{ github.event.pull_request.base.sha }}"
    )
    assert ios_lightweight["run"] == 'git diff --check "$BASE_SHA"...HEAD'

    python_setup = next(
        step for step in python_steps if step.get("name") == "Set up Python"
    )
    # Shell installer fixtures need Python even when an iOS-only diff skips
    # the Python suite, so interpreter setup is unconditional and only the
    # lightweight shell dependency install is scoped to that case.
    assert "if" not in python_setup
    assert python_setup["uses"].startswith("actions/setup-python@")
    assert python_setup["with"]["python-version"] == "3.11"
    shell_deps = next(
        step
        for step in python_steps
        if step.get("name") == "Install shell test dependencies"
    )
    assert shell_deps["if"] == "steps.scope.outputs.python != 'true'"
    assert shell_deps["run"] == 'python -m pip install "pydantic>=2.0"'
    shell_tests = next(
        step for step in python_steps if step.get("name") == "Run installer shell tests"
    )
    assert "if" not in shell_tests
    assert python_steps.index(python_setup) < python_steps.index(shell_deps)
    assert python_steps.index(shell_deps) < python_steps.index(shell_tests)
    for name in (
        "Install dependencies",
        "Check imports with isort",
        "Check formatting with Black",
        "Run tests with pytest",
    ):
        expensive_step = next(step for step in python_steps if step.get("name") == name)
        assert expensive_step["if"] == "steps.scope.outputs.python == 'true'"
    integration_scope = python_ci["jobs"]["integration-changes"]
    assert integration_scope["outputs"]["integration"] == (
        "${{ steps.scope.outputs.integration }}"
    )
    integration_selector = next(
        step
        for step in integration_scope["steps"]
        if step.get("name") == "Select database integration scope"
    )
    assert integration_selector["env"]["BASE_SHA"] == (
        "${{ github.event.pull_request.base.sha }}"
    )
    assert "release:*" in integration_selector["run"]
    for job_name in ("postgres-integration", "pgvector-memory-integration"):
        job = python_ci["jobs"][job_name]
        assert job["needs"] == "integration-changes"
        assert job["if"] == "needs.integration-changes.outputs.integration == 'true'"
    assert python_ci["jobs"]["postgres-integration"]["timeout-minutes"] == "45"
    assert python_ci["jobs"]["pgvector-memory-integration"]["timeout-minutes"] == "30"
    ducklake_acceptance = next(
        step
        for step in python_ci["jobs"]["postgres-integration"]["steps"]
        if step.get("name") == "Run DuckLake v2 acceptance contracts"
    )
    assert ducklake_acceptance["timeout-minutes"] == "35"
    ios_xcode = next(
        step for step in ios_steps if step.get("name") == "Show Xcode version"
    )
    assert ios_xcode["if"] == "steps.scope.outputs.ios == 'true'"


def test_no_workflow_requests_a_self_hosted_runner() -> None:
    """A self-hosted runner on a public repo is a remote shell on the fleet.

    This repository had one: a non-ephemeral runner on the Mac mini that is
    the live hub, holding the DuckDB store, the API token, the APNs keys and
    the fleet config. Nothing exploited it only because the single workflow
    naming it happened to be dispatch-only, which is a configuration accident
    rather than a boundary.

    It is not enough to bar `pull_request` on the trusted workflow, which is
    what the earlier version of this test did. For `pull_request` events the
    workflow definition comes from the merge commit, not the base branch, so
    a fork PR can introduce a job requesting the runner even when no workflow
    on `main` does. The only durable invariant is that the label never
    appears at all.

    ci.yml carries the same check as a shell step so the run fails fast; this
    is the version that fails locally, before a push.
    """
    offenders = []
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        workflow = load_workflow(path.name)
        for job_id, job in workflow["jobs"].items():
            runs_on = job.get("runs-on")
            if isinstance(runs_on, dict):
                offenders.append(f"{path.name}:{job_id} selects a runner group")
                continue
            labels = [runs_on] if isinstance(runs_on, str) else list(runs_on or [])
            if any("self-hosted" in label for label in labels):
                offenders.append(f"{path.name}:{job_id} runs-on {labels}")
    assert not offenders, f"these jobs would run on our own hardware: {offenders}"


def test_macos_verification_never_runs_untrusted_code() -> None:
    """Extra macOS coverage, and the one workflow that is not a merge gate.

    Hosted, so a `pull_request` trigger would no longer reach the fleet, but
    it stays barred anyway: a hosted macOS minute costs ten times a Linux one
    and the required checks already cover PRs. `pull_request_target` is barred
    on its own merits, since it runs with repository secrets.
    """
    workflow = load_workflow("macos.yml")

    assert workflow["permissions"] == {"contents": "read"}
    triggers = set(workflow["on"])
    assert "pull_request" not in triggers
    assert "pull_request_target" not in triggers
    assert triggers <= {"push", "workflow_dispatch"}
    assert triggers, "the workflow must remain runnable somehow"
    if "push" in triggers:
        assert workflow["on"]["push"]["branches"] == ["main"]
    assert "${{ github.ref }}" in workflow["concurrency"]["group"]
    for job in workflow["jobs"].values():
        assert job["runs-on"] == "macos-15"
        assert "if" not in job

    job_names = [job["name"] for job in workflow["jobs"].values()]
    assert len(job_names) == len(set(job_names))
    assert set(job_names) == {"Python on macOS"}


def test_macos_python_uses_the_hosted_setup_action() -> None:
    """The old job built a venv from an interpreter at a fixed $HOME path.

    That only ever existed on the one machine. On a hosted runner the
    interpreter comes from the setup action, which is also what ci.yml uses.
    """
    workflow = load_workflow("macos.yml")
    steps = workflow["jobs"]["python"]["steps"]
    setup = next(step for step in steps if step.get("name") == "Set up Python")

    assert setup["uses"].startswith("actions/setup-python@")
    assert setup["with"]["python-version"] == "3.11"
    assert "run" not in setup


def test_macos_python_runs_each_test_module_in_a_fresh_process() -> None:
    workflow = load_workflow("macos.yml")
    steps = workflow["jobs"]["python"]["steps"]
    test_step = next(
        step for step in steps if step.get("name") == "Run tests with pytest"
    )

    assert test_step["run"] == (
        "python - <<'PY'\n"
        "from pathlib import Path\n"
        "import subprocess\n"
        "import sys\n"
        "\n"
        'test_files = sorted(Path("tests").rglob("test_*.py"))\n'
        "if not test_files:\n"
        '    raise SystemExit("no Python test modules found")\n'
        "for test_file in test_files:\n"
        '    print(f"::group::{test_file}", flush=True)\n'
        "    try:\n"
        "        subprocess.run(\n"
        '            [sys.executable, "-m", "pytest", str(test_file)], check=True\n'
        "        )\n"
        "    finally:\n"
        '        print("::endgroup::", flush=True)\n'
        "PY\n"
    )


def test_distribution_workflow_is_manual_and_uses_the_documented_xcode() -> None:
    workflow_path = WORKFLOWS_DIR / "ios-distribution.yml"
    if not workflow_path.exists():
        pytest.fail(".github/workflows/ios-distribution.yml has not been created")
    workflow = load_workflow("ios-distribution.yml")

    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {
        "version",
        "build",
    }

    job = workflow["jobs"]["archive"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["runs-on"] == "macos-26"
    assert job["environment"] == "ios-distribution"
    assert (
        job["env"]["DEVELOPER_DIR"] == "/Applications/Xcode_26.6.app/Contents/Developer"
    )
    assert "DROVER_IOS_ARTIFACT_ROOT" not in job["env"]
    steps = job["steps"]
    checkout = steps[0]
    assert checkout["uses"] == "actions/checkout@v4"
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    commands = "\n".join(step.get("run", "") for step in steps)
    assert "DEVELOPER_DIR %s" in commands
    assert "xcode-select -p" not in commands
    assert "xcodebuild -version" in commands
    assert "xcrun --sdk iphoneos --show-sdk-version" in commands
    assert "setup_distribution_signing.sh" in commands
    assert "cleanup_distribution_signing.sh" in commands
    assert "scripts/ios/archive.sh" in commands
    assert "upload_testflight.sh" not in commands
    signing_step = next(step for step in steps if step.get("id") == "signing")
    assert (
        signing_step["env"]["DROVER_DISTRIBUTION_IDENTITY_NAME"]
        == "${{ secrets.DROVER_DISTRIBUTION_IDENTITY_NAME }}"
    )
    upload = next(
        step for step in steps if step.get("uses") == "actions/upload-artifact@v4"
    )
    artifact_paths = upload["with"]["path"]
    assert artifact_paths.endswith("/archive-record.json")
    assert "xcarchive" not in artifact_paths


def test_release_workflow_is_tag_triggered_and_publishes_three_artifacts() -> None:
    workflow = load_workflow("release.yml")

    assert set(workflow["on"]) == {"push", "workflow_dispatch"}
    assert workflow["on"]["push"]["tags"] == ["v*"]
    # Publishing a release needs write; nothing else in this repo does.
    assert workflow["permissions"] == {"contents": "write"}
    # A manual run must name the tag: on workflow_dispatch GITHUB_REF_NAME is
    # the branch, so without this the job would publish a release called
    # "main".
    assert "ref" in workflow["on"]["workflow_dispatch"]["inputs"]

    job = workflow["jobs"]["release"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["permissions"] == {"contents": "write", "actions": "read"}
    steps = " ".join(step.get("run", "") for step in job["steps"])
    assert "uv build" in steps
    assert "uv export" in steps
    assert "--extra postgres" in steps
    assert "sha256sum" in steps
    assert "SHA256SUMS.txt" in steps
    # An export that silently drops hashes would make --require-hashes a
    # no-op at install time, so the build must fail rather than ship one.
    assert "--hash=sha256:" in steps


def test_release_workflow_never_runs_on_pull_requests() -> None:
    """A PR that could cut a release would let a fork publish artifacts."""
    workflow = load_workflow("release.yml")
    assert "pull_request" not in workflow["on"]
    assert "pull_request_target" not in workflow["on"]


def test_harnessd_macos_notarization_assesses_the_bare_binary() -> None:
    """A standalone Mach-O needs an open assessment, not an app-bundle one."""
    workflow = load_workflow("harnessd-macos-notarize.yml")
    job = workflow["jobs"]["sign-notarize"]
    # TestFlight uploads retain their reviewer-gated environment; macOS
    # signing/notarization must not wait on that unrelated approval.
    assert job["environment"] == "macos-signing"
    steps = job["steps"]
    verify = next(
        step["run"]
        for step in steps
        if step.get("name") == "Verify signature and Gatekeeper assessment"
    )

    assert "codesign --verify --strict --verbose=2" in verify
    assert "TeamIdentifier=$SIGNING_TEAM_ID" in verify
    assert (
        'spctl -a -vv -t open --context context:primary-signature "$binary"' in verify
    )
    assert "-t execute" not in verify
    assert "grep -q 'accepted'" in verify
    assert "grep -q 'source=Notarized Developer ID'" in verify


def test_harnessd_macos_notarization_dispatch_can_repair_an_existing_release() -> None:
    """Dispatches may attach assets only when an explicit existing tag is given."""
    workflow = load_workflow("harnessd-macos-notarize.yml")
    dispatch_inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    callable_inputs = workflow["on"]["workflow_call"]["inputs"]

    assert set(dispatch_inputs) == {"ref", "release_tag"}
    assert dispatch_inputs["ref"]["required"] == "true"
    assert dispatch_inputs["release_tag"] == {
        "description": "Existing GitHub release to receive signed assets; empty never publishes",
        "required": "false",
        "default": "",
        "type": "string",
    }
    # Keep the reusable release.yml caller contract unchanged.
    assert callable_inputs["release_tag"]["default"] == ""
    attach = next(
        step
        for step in workflow["jobs"]["sign-notarize"]["steps"]
        if step.get("name") == "Attach signed binary to the existing release"
    )
    assert attach["if"] == "inputs.release_tag != ''"
    assert 'gh release upload "$RELEASE_TAG"' in attach["run"]
    assert '--repo "$GITHUB_REPOSITORY"' in attach["run"]


def test_clean_install_uses_configured_address_and_keeps_pairing_private() -> None:
    """The published-artifact smoke must not disturb another runner process.

    A green loopback health probe only proves a listener exists. The installer's
    configured private address and port are the address a paired device uses,
    and pairing output is itself a short-lived credential.
    """
    steps = "\n".join(
        step.get("run", "")
        for step in load_workflow("release.yml")["jobs"]["verify-install"]["steps"]
    )

    assert "install.sh --no-start" in steps
    assert '"http://$HOST:$PORT/healthz"' in steps
    assert "SERVER_PID=$!" in steps
    assert 'kill "$SERVER_PID"' in steps
    assert "/auth/pair" in steps
    assert "/harness/hosts" in steps
    assert "pair-host --name release-local --join-url" in steps
    assert '"connection_kind":"relay"' in steps
    assert "pkill -f 'drover-server run'" not in steps
    assert "set -x" not in steps
    assert 'echo "$PAIR_OUTPUT"' not in steps


def test_clean_install_starts_and_waits_for_its_postgres_service() -> None:
    steps = load_workflow("release.yml")["jobs"]["verify-install"]["steps"]
    provision = next(
        step["run"]
        for step in steps
        if step.get("name") == "Provision an isolated PostgreSQL control store"
    )

    assert "sudo systemctl start postgresql" in provision
    assert "pg_isready -q" in provision
    assert "::add-mask::$DB_PASSWORD" in provision
    assert "::add-mask::$DB_DSN" in provision


def test_clean_install_suppresses_every_network_failure_diagnostic() -> None:
    """A failed curl must not expand a configured private endpoint in CI logs."""
    smoke = next(
        step["run"]
        for step in load_workflow("release.yml")["jobs"]["verify-install"]["steps"]
        if step.get("name") == "The installed server accepts a paired device"
    )

    assert smoke.count("curl -fsS") == 6
    assert smoke.count('2> "$RUNNER_TEMP/drover-health.log"') == 2
    assert smoke.count('2> "$RUNNER_TEMP/drover-pair-redemption.log"') == 1
    assert smoke.count('2> "$RUNNER_TEMP/drover-hosts.log"') == 1
    assert smoke.count('2> "$RUNNER_TEMP/drover-host-pair.log"') == 1
    assert smoke.count('2> "$RUNNER_TEMP/drover-host-registration.log"') == 1


def test_ci_runs_the_shell_tests() -> None:
    """The installer is shell, so pytest alone would leave it unguarded."""
    steps = " ".join(
        step.get("run", "")
        for step in load_workflow("ci.yml")["jobs"]["build-and-test"]["steps"]
    )
    assert "tests/shell" in steps, "installer shell tests must run in CI"
    assert "bash -n install.sh" in steps, "install.sh must at least parse in CI"


def test_ci_stays_github_hosted_after_the_shell_step() -> None:
    """Adding shell tests must not quietly move CI onto the fleet host."""
    workflow = load_workflow("ci.yml")
    assert workflow["jobs"]["build-and-test"]["runs-on"] == "ubuntu-latest"
    assert workflow["permissions"] == {"contents": "read"}


def test_release_refuses_a_wheel_that_does_not_match_the_tag() -> None:
    """pyproject's version names the wheel; the tag names the release.

    When they drift every step still succeeds and the failure lands later, on
    someone else's machine, as a 404 mid-install.
    """
    steps = " ".join(
        step.get("run", "")
        for step in load_workflow("release.yml")["jobs"]["release"]["steps"]
    )
    assert "py3-none-any.whl" in steps
    assert "pyproject.toml to match the tag" in steps


def test_push_triggered_workflows_never_use_the_bare_inputs_context() -> None:
    """`inputs` exists only for workflow_dispatch and workflow_call.

    Referencing it in a workflow that also triggers on push fails the entire
    run at load time with "Unrecognized named-value: 'inputs'": a
    startup_failure with no job and no logs. That is how v0.1.1 came to be
    tagged with no release attached. `github.event.inputs` is always defined
    and is null on a push, so it is the portable spelling.
    """
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        name = path.name
        workflow = load_workflow(name)
        if "push" not in workflow["on"]:
            continue
        raw = (WORKFLOWS_DIR / name).read_text()
        for line in raw.splitlines():
            if "${{" not in line:
                continue
            assert (
                "inputs." not in line or "github.event.inputs." in line
            ), f"{name} references the bare inputs context: {line.strip()}"


def test_workflows_only_use_allowlisted_actions() -> None:
    """This repository restricts Actions to `actions/*`.

    Verified-creator actions are disallowed, so a third-party `uses:` does not
    fail a step: it fails the whole run at load time as a startup_failure with
    no job and no logs. v0.1.1 was tagged twice with no release before this
    was spotted. Confirm the live policy with:

        gh api repos/arniesaha/drover/actions/permissions/selected-actions
    """
    offenders = []
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        for line in path.read_text().splitlines():
            stripped = line.strip()
            if not stripped.startswith("- uses:") and not stripped.startswith("uses:"):
                continue
            ref = stripped.split("uses:", 1)[1].strip()
            if ref.startswith("./") or ref.startswith("docker://"):
                continue
            if not ref.startswith("actions/"):
                offenders.append(f"{path.name}: {ref}")
    assert not offenders, (
        "these actions are outside the repository allowlist and will cause a "
        f"startup_failure: {offenders}"
    )


def test_release_verifies_the_published_artifact_end_to_end() -> None:
    """Unit tests cannot catch an install that refuses itself.

    v0.1.1 passed every suite, published three correct artifacts, and still
    could not install: drover-server had no --version flag and install.sh
    smoke-tests exactly that. Only running the real script against the real
    release finds that class of bug.
    """
    job = load_workflow("release.yml")["jobs"]["verify-install"]
    assert job["needs"] == "release", "nothing to install before publishing"
    assert job["runs-on"] == "ubuntu-latest", "a clean machine, not the fleet"

    steps = " ".join(step.get("run", "") for step in job["steps"])
    assert "bash install.sh" in steps, "must run the real installer"
    assert "--version" in steps, "must assert the smoke gate v0.1.1 failed"
    assert "runtime/current" in steps
    assert "healthz" in steps, "must prove the installed build actually serves"
    assert "/auth/pair" in steps, "must prove pairing works after install"
    assert "/harness/hosts" in steps, "must prove a paired device has control access"
    # Every other assertion in that job runs the binary by absolute path,
    # which is how "installed but not a command" survived: the runtime lives
    # under ~/.drover, which is on nobody's PATH.
    assert (
        ".local/bin/drover-server" in steps
    ), "must prove the CLI is reachable as a command, not just on disk"


def test_release_publishes_only_a_checked_out_commit_with_green_main_ci() -> None:
    steps = load_workflow("release.yml")["jobs"]["release"]["steps"]
    names = [step.get("name") for step in steps]
    gate_index = names.index("Require green main CI for the tagged commit")
    gate = steps[gate_index]

    assert "scripts/require_main_ci.py" in gate["run"]
    assert 'RELEASE_SHA="$(git rev-parse HEAD)"' in gate["run"]
    assert gate["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}
    assert gate["timeout-minutes"] == "50"
    # The gate runs after checkout and before any release build or publication.
    checkout_index = next(
        i
        for i, step in enumerate(steps)
        if str(step.get("uses", "")).startswith("actions/checkout")
    )
    assert checkout_index < gate_index < names.index("Publish the release")
    assert gate_index < next(
        i for i, step in enumerate(steps) if "uv build" in step.get("run", "")
    )


def test_release_notes_lead_with_the_changelog_section() -> None:
    steps = load_workflow("release.yml")["jobs"]["release"]["steps"]
    publish = next(step for step in steps if step.get("name") == "Publish the release")
    run = publish["run"]

    assert 'scripts/changelog_section.py "${RELEASE_TAG}"' in run
    assert '--notes-file "${RUNNER_TEMP}/release-notes.md"' in run
    assert run.index("changelog_section.py") < run.index("gh release create")
