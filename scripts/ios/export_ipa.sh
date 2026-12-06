#!/usr/bin/env bash
# Export a TestFlight candidate; retain only the IPA and safe evidence.
set +x
set -euo pipefail
umask 077
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
exec python3 - "$SCRIPT_DIR" "$@" <<'PY'
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile

sys.path.insert(0, sys.argv.pop(1))
from verify_archive import (
    ArtifactVerificationError,
    VERSION_PATTERN,
    inspect_signing,
    verify_app,
)


WIDGET_BUNDLE_IDENTIFIER = "com.arnab.drover.widget"
WIDGET_APP_GROUP = "group.com.arnab.drover"
EXPORT_PURPOSES = {
    "internal-testflight": True,
    "app-store": False,
}


class Rejected(ValueError):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Rejected("invalid export arguments; use --help")


def require(condition, message):
    if not condition:
        raise Rejected(message)


def private(path, directory=False):
    require(
        path.is_absolute() and not path.is_symlink(),
        "private export options are unavailable",
    )
    metadata = path.stat()
    require(
        metadata.st_uid == os.getuid() and not metadata.st_mode & 0o077,
        "export options must be owner-only",
    )
    require(
        stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode),
        "private export options are unavailable",
    )


def invoke(command, log, message):
    with log.open("wb") as output:
        completed = subprocess.run(
            command, stdout=output, stderr=subprocess.STDOUT, check=False
        )
    require(completed.returncode == 0, message)


def verified(app, args):
    try:
        return verify_app(
            app,
            expected_version=args.version,
            expected_build=args.build,
            sdk_floor="26.0",
            expected_local_networking=True,
        )
    except ArtifactVerificationError as error:
        raise Rejected("signed artifact verification failed") from error


def profile_reference(bundle, bundle_identifier, scratch, *, app_group=None):
    require(
        bundle.is_dir() and not bundle.is_symlink(),
        "archive widget is unavailable",
    )
    profile_path = bundle / "embedded.mobileprovision"
    profile_log = scratch / f"{bundle_identifier.rsplit('.', 1)[-1]}-profile.plist"
    invoke(
        ["security", "cms", "-D", "-i", str(profile_path)],
        profile_log,
        "archive provisioning metadata is unavailable",
    )
    profile = plistlib.loads(profile_log.read_bytes())
    signing = inspect_signing(bundle)
    team = signing.entitlements.get("com.apple.developer.team-identifier", "")
    profile_id = profile.get("UUID", "")
    require(
        re.fullmatch(r"[A-Z0-9]{10}", team) is not None
        and profile.get("TeamIdentifier") == [team]
        and profile.get("Entitlements", {}).get("application-identifier")
        == f"{team}.{bundle_identifier}"
        and re.fullmatch(
            r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", profile_id
        )
        is not None,
        "archive provisioning metadata does not match signed application",
    )
    if app_group is not None:
        require(
            app_group in signing.entitlements.get(
                "com.apple.security.application-groups", []
            ),
            "signed widget is missing the required app group",
        )
    authority = next(
        (a for a in signing.authorities if a.startswith("Apple Distribution:")),
        None,
    )
    require(authority is not None, "archive signing authority is unavailable")
    return team, profile_id, authority


def export_options(path, archive, identity, scratch, *, purpose):
    internal_only = EXPORT_PURPOSES[purpose]
    private(path.parent, directory=True)
    if path.exists() or path.is_symlink():
        private(path)
        options = plistlib.loads(path.read_bytes())
    else:
        app = next((archive / "Products" / "Applications").glob("*.app"))
        team, profile_id, authority = profile_reference(
            app, identity.bundle_identifier, scratch
        )
        widget_team, widget_profile_id, _ = profile_reference(
            app / "PlugIns" / "DroverWidget.appex",
            WIDGET_BUNDLE_IDENTIFIER,
            scratch,
            app_group=WIDGET_APP_GROUP,
        )
        require(
            widget_team == team,
            "widget signing team does not match the application",
        )
        options = {
            "method": "app-store-connect",
            "destination": "export",
            "signingStyle": "manual",
            "teamID": team,
            "signingCertificate": authority,
            "provisioningProfiles": {
                identity.bundle_identifier: profile_id,
                WIDGET_BUNDLE_IDENTIFIER: widget_profile_id,
            },
            "manageAppVersionAndBuildNumber": False,
            "testFlightInternalTestingOnly": internal_only,
        }
        with path.open("xb") as output:
            plistlib.dump(options, output)
    require(
        isinstance(options, dict)
        and options.get("method") == "app-store-connect"
        and options.get("destination") == "export"
        and options.get("signingStyle") == "manual"
        and options.get("testFlightInternalTestingOnly") is internal_only
        and options.get("manageAppVersionAndBuildNumber") is False,
        "export options do not match the requested purpose or fixed version/build",
    )
    team = options.get("teamID")
    certificate = options.get("signingCertificate")
    profiles = options.get("provisioningProfiles")
    require(
        isinstance(team, str)
        and re.fullmatch(r"[A-Z0-9]{10}", team)
        and isinstance(certificate, str)
        and (
            re.fullmatch(r"[0-9a-fA-F]{40}", certificate)
            or (
                certificate.startswith("Apple Distribution: ")
                and certificate.endswith(f"({team})")
            )
        )
        and isinstance(profiles, dict)
        and isinstance(profiles.get(identity.bundle_identifier), str)
        and isinstance(profiles.get(WIDGET_BUNDLE_IDENTIFIER), str)
        and re.fullmatch(
            r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
            profiles[identity.bundle_identifier],
        )
        and re.fullmatch(
            r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
            profiles[WIDGET_BUNDLE_IDENTIFIER],
        ),
        "export options require explicit team, certificate and provisioning profile references",
    )


def main():
    parser = Parser(
        description="Export and verify a purpose-scoped App Store Connect IPA. A missing export-options file is generated in its existing owner-only signing directory."
    )
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--export-options", type=Path, required=True)
    parser.add_argument("--purpose", default="internal-testflight")
    parser.add_argument("--version", required=True)
    parser.add_argument("--build", required=True)
    args = parser.parse_args()
    require(
        args.purpose in EXPORT_PURPOSES,
        "export purpose must be internal-testflight or app-store",
    )
    require(
        VERSION_PATTERN.fullmatch(args.version)
        and VERSION_PATTERN.fullmatch(args.build),
        "version and build must be expanded numeric values",
    )
    require(args.output.is_absolute(), "output must be an absolute path")
    require(
        not args.output.exists() and not args.output.is_symlink(),
        "output directory already exists",
    )
    require(args.output.parent.is_dir(), "output parent directory does not exist")
    require(
        args.archive.is_absolute()
        and args.archive.is_dir()
        and not args.archive.is_symlink()
        and args.archive.suffix == ".xcarchive",
        "archive is unavailable",
    )
    private(args.export_options.parent, directory=True)
    if args.export_options.exists() or args.export_options.is_symlink():
        private(args.export_options)
    # All raw Xcode output, export sidecars and unpacked signed data stay temporary.
    with tempfile.TemporaryDirectory(
        prefix="drover-ipa-", dir=args.export_options.parent
    ) as temporary:
        scratch = Path(temporary)
        identity = verified(args.archive, args)
        export_options(
            args.export_options,
            args.archive,
            identity,
            scratch,
            purpose=args.purpose,
        )
        exported = scratch / "export"
        exported.mkdir()
        invoke(
            [
                "xcodebuild",
                "-exportArchive",
                "-archivePath",
                str(args.archive),
                "-exportOptionsPlist",
                str(args.export_options),
                "-exportPath",
                str(exported),
            ],
            scratch / "export.log",
            "IPA export failed",
        )
        ipas = list(exported.rglob("*.ipa"))
        require(
            len(ipas) == 1 and ipas[0].is_file() and not ipas[0].is_symlink(),
            "export must contain exactly one IPA",
        )
        unpacked = scratch / "unpacked"
        unpacked.mkdir()
        invoke(
            ["ditto", "-x", "-k", str(ipas[0]), str(unpacked)],
            scratch / "unpack.log",
            "IPA unpacking failed",
        )
        apps = list((unpacked / "Payload").glob("*.app"))
        require(
            len(apps) == 1 and not apps[0].is_symlink(),
            "IPA must contain exactly one application",
        )
        identity = verified(apps[0], args)
        widget_team, _, _ = profile_reference(
            apps[0] / "PlugIns" / "DroverWidget.appex",
            WIDGET_BUNDLE_IDENTIFIER,
            scratch,
            app_group=WIDGET_APP_GROUP,
        )
        require(
            widget_team
            == inspect_signing(apps[0]).entitlements.get(
                "com.apple.developer.team-identifier", ""
            ),
            "widget signing team does not match the application",
        )
        with ipas[0].open("rb") as artifact:
            digest = hashlib.file_digest(artifact, "sha256").hexdigest()
        record = {
            "version": identity.version,
            "build": identity.build,
            "bundle_identifier": identity.bundle_identifier,
            "ipa_sha256": digest,
            "purpose": args.purpose,
            "testflight_internal_testing_only": EXPORT_PURPOSES[args.purpose],
        }
        args.output.mkdir(mode=0o700)
        shutil.copyfile(ipas[0], args.output / "Drover.ipa")
        with (args.output / "export-record.json").open("x") as output:
            output.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
        print(json.dumps(record, sort_keys=True))


try:
    main()
except (Rejected, ArtifactVerificationError) as error:
    print(str(error), file=sys.stderr)
    raise SystemExit(1)
except Exception:
    # Never expose paths, provisioning material, tool output or exception payloads.
    print("IPA export failed; private diagnostics discarded", file=sys.stderr)
    raise SystemExit(1)
PY
