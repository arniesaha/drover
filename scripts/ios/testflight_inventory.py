#!/usr/bin/env python3
"""Write a bounded, sanitized GET-only App Store Connect inventory."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from testflight_api import (
    APPLE_ERROR_CATEGORIES,
    APPLE_ERROR_REASONS,
    BUILD_UPLOAD_STATES,
    Client,
    GetOnlyClient,
    InventoryFailure,
    Rejected,
    candidate_build_availability,
    inventory,
    public_version_readback,
    prerelease_access_probe,
)

DIAGNOSTIC_STAGES = frozenset(
    {
        "arguments",
        "credential",
        "client",
        "inventory",
        "apps",
        "pre-release-versions",
        "builds",
        "build-uploads",
        "internal-groups",
        "candidate-app",
        "candidate-build",
        "candidate-beta-detail",
        "candidate-group",
        "candidate-group-assignment",
        "candidate-testers",
        "public-app",
        "public-versions",
        "public-build",
        "public-review-detail",
        "public-version-localizations",
        "public-screenshot-sets",
        "public-screenshots",
        "public-app-infos",
        "public-app-info-localizations",
        "public-age-rating",
        "output",
    }
)
DIAGNOSTIC_CATEGORIES = frozenset(
    {"http", "malformed", "network", "rejected", "temporary", "unknown"}
)
DIAGNOSTIC_HTTP_STATUSES = frozenset(
    {400, 401, 403, 404, 409, 422, 429, 500, 502, 503, 504}
)
PROBE_CONTRACTS = frozenset({"global-filtered", "app-scoped"})
PROBE_RESULTS = frozenset({"ok", "rejected"})
KEY_IDENTITY_RESULTS = frozenset({"matches", "mismatch", "not-compared"})
CANDIDATE_PROCESSING_STATES = frozenset({"PROCESSING", "FAILED", "INVALID", "VALID"})
CANDIDATE_INTERNAL_STATES = frozenset(
    {
        "PROCESSING",
        "PROCESSING_EXCEPTION",
        "MISSING_EXPORT_COMPLIANCE",
        "READY_FOR_BETA_TESTING",
        "IN_BETA_TESTING",
        "EXPIRED",
        "IN_EXPORT_COMPLIANCE_REVIEW",
    }
)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Rejected("invalid inventory arguments")


def require(condition):
    if not condition:
        raise Rejected("inventory prerequisites are unavailable")


def private_file(path: Path) -> None:
    require(path.is_absolute() and path.is_file() and not path.is_symlink())
    metadata = path.stat()
    require(
        metadata.st_uid == os.getuid()
        and stat.S_ISREG(metadata.st_mode)
        and not metadata.st_mode & 0o077
        and metadata.st_size > 0
    )


def safe_text(value) -> str:
    require(
        isinstance(value, str)
        and value.strip()
        and len(value) <= 191
        and not any(ord(character) < 32 for character in value)
    )
    return value


def allowlisted_record(record: dict) -> dict:
    require(isinstance(record, dict))
    require(set(record) == {"versions", "builds", "build_uploads", "internal_groups"})
    require(all(isinstance(record[field], list) for field in record))
    versions = []
    for row in record["versions"]:
        require(isinstance(row, dict) and set(row) == {"version"})
        versions.append({"version": safe_text(row["version"])})
    builds = []
    for row in record["builds"]:
        require(
            isinstance(row, dict)
            and set(row) == {"version", "build", "processing_state"}
        )
        builds.append(
            {
                "version": safe_text(row["version"]),
                "build": safe_text(row["build"]),
                "processing_state": safe_text(row["processing_state"]),
            }
        )
    build_uploads = []
    for row in record["build_uploads"]:
        require(
            isinstance(row, dict)
            and set(row) == {"version", "build", "platform", "state"}
            and row["state"] in BUILD_UPLOAD_STATES
        )
        build_uploads.append(
            {
                "version": safe_text(row["version"]),
                "build": safe_text(row["build"]),
                "platform": safe_text(row["platform"]),
                "state": row["state"],
            }
        )
    groups = []
    for row in record["internal_groups"]:
        require(isinstance(row, dict) and set(row) == {"name"})
        groups.append({"name": safe_text(row["name"])})
    return {
        "versions": versions,
        "builds": builds,
        "build_uploads": build_uploads,
        "internal_groups": groups,
    }


def write_record(path: Path, record: dict) -> None:
    require(path.is_absolute() and path.parent.is_dir() and not path.exists())
    record = allowlisted_record(record)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(record, output, sort_keys=True, separators=(",", ":"))
        output.write("\n")


def safe_diagnostic(error: Exception, fallback_stage: str) -> dict:
    """Return only fixed diagnostic fields, never exception text or API data."""
    stage = getattr(error, "inventory_stage", fallback_stage)
    category = getattr(error, "diagnostic_category", "unknown")
    status = getattr(error, "http_status", None)
    result = {
        "stage": stage if stage in DIAGNOSTIC_STAGES else "inventory",
        "error_category": (
            category if category in DIAGNOSTIC_CATEGORIES else "unknown"
        ),
    }
    if status in DIAGNOSTIC_HTTP_STATUSES:
        result["http_status"] = status
    apple = getattr(error, "apple_error_category", None)
    if apple in APPLE_ERROR_CATEGORIES:
        result["apple_error_category"] = apple
    reason = getattr(error, "apple_error_reason", None)
    if reason in APPLE_ERROR_REASONS:
        result["apple_error_reason"] = reason
    return result


def write_diagnostic(path: Path, diagnostic: dict) -> None:
    require(path.is_absolute() and path.parent.is_dir() and not path.exists())
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(diagnostic, output, sort_keys=True, separators=(",", ":"))
        output.write("\n")


def allowlisted_probe(record: dict) -> dict:
    require(
        isinstance(record, dict)
        and set(record) == {"probe", "configured_key_identity", "contracts"}
    )
    require(record["probe"] == "pre-release-access")
    require(record["configured_key_identity"] in KEY_IDENTITY_RESULTS)
    require(isinstance(record["contracts"], list) and len(record["contracts"]) == 2)
    contracts = []
    for row in record["contracts"]:
        require(isinstance(row, dict) and row.get("contract") in PROBE_CONTRACTS)
        require(row.get("result") in PROBE_RESULTS)
        allowed = {"contract", "result"}
        if row["result"] == "rejected":
            allowed.add("error_category")
            require(row.get("error_category") in DIAGNOSTIC_CATEGORIES)
            if "http_status" in row:
                allowed.add("http_status")
                require(row["http_status"] in DIAGNOSTIC_HTTP_STATUSES)
            if "apple_error_category" in row:
                allowed.add("apple_error_category")
                require(row["apple_error_category"] in APPLE_ERROR_CATEGORIES)
            if "apple_error_reason" in row:
                allowed.add("apple_error_reason")
                require(row["apple_error_reason"] in APPLE_ERROR_REASONS)
        require(set(row) == allowed)
        contracts.append({key: row[key] for key in sorted(row)})
    require({row["contract"] for row in contracts} == PROBE_CONTRACTS)
    return {
        "probe": "pre-release-access",
        "configured_key_identity": record["configured_key_identity"],
        "contracts": contracts,
    }


def write_probe(path: Path, probe: dict) -> None:
    require(path.is_absolute() and path.parent.is_dir() and not path.exists())
    probe = allowlisted_probe(probe)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(probe, output, sort_keys=True, separators=(",", ":"))
        output.write("\n")


def allowlisted_candidate_availability(record: dict) -> dict:
    require(
        isinstance(record, dict)
        and set(record)
        == {
            "version",
            "build",
            "processing_state",
            "expired",
            "internal_build_state",
            "group_assignment",
            "tester_count",
            "ready_for_internal_testing",
        }
        and re.fullmatch(r"\d+(?:\.\d+){0,2}", record["version"] or "")
        and re.fullmatch(r"\d{1,18}", record["build"] or "")
        and record["processing_state"] in CANDIDATE_PROCESSING_STATES
        and isinstance(record["expired"], bool)
        and record["internal_build_state"] in CANDIDATE_INTERNAL_STATES
        and record["group_assignment"] in {"assigned", "not-assigned"}
        and isinstance(record["tester_count"], int)
        and not isinstance(record["tester_count"], bool)
        and 0 <= record["tester_count"] <= 200
        and isinstance(record["ready_for_internal_testing"], bool)
    )
    return {key: record[key] for key in sorted(record)}


def write_candidate_availability(path: Path, record: dict) -> None:
    require(path.is_absolute() and path.parent.is_dir() and not path.exists())
    record = allowlisted_candidate_availability(record)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(record, output, sort_keys=True, separators=(",", ":"))
        output.write("\n")


PUBLIC_CAPABILITY_STATUSES = frozenset(
    {"available", "missing", "denied", "not-exposed"}
)


def public_text(value, *, limit=4096, multiline=False, allow_blank=False):
    require(
        isinstance(value, str)
        and (allow_blank or value.strip())
        and len(value) <= limit
        and not any(
            ord(character) < 32 and (not multiline or character not in "\n\r\t")
            for character in value
        )
    )
    return value


def allowlisted_public_readback(record: dict) -> dict:
    """Copy only public fields; reject accidental credentials or private fields."""
    require(
        isinstance(record, dict)
        and set(record) == {"bundle_id", "versions", "app_info"}
    )
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,190}", record["bundle_id"] or ""))

    def status(value):
        require(value in PUBLIC_CAPABILITY_STATUSES)
        return value

    def localization(row):
        allowed = {
            "locale",
            "description",
            "keywords",
            "marketing_url",
            "support_url",
            "whats_new",
            "screenshots",
        }
        require(
            isinstance(row, dict)
            and "locale" in row
            and "screenshots" in row
            and set(row) <= allowed
        )
        result = {"locale": public_text(row["locale"], limit=191)}
        for field in allowed - {"locale", "screenshots"}:
            if field in row:
                result[field] = public_text(
                    row[field],
                    multiline=field in {"description", "whats_new"},
                    allow_blank=True,
                )
        shots = row["screenshots"]
        require(isinstance(shots, dict) and set(shots) == {"status", "sets"})
        result["screenshots"] = {"status": status(shots["status"]), "sets": []}
        for item in shots["sets"]:
            require(
                isinstance(item, dict) and "device_class" in item and "status" in item
            )
            base = {
                "device_class": public_text(item["device_class"], limit=191),
                "status": status(item["status"]),
            }
            if base["status"] == "available":
                require(
                    set(item) == {"device_class", "status", "count", "images"}
                    and isinstance(item["count"], int)
                    and not isinstance(item["count"], bool)
                    and item["count"] == len(item["images"])
                )
                images = []
                for image in item["images"]:
                    require(
                        isinstance(image, dict)
                        and set(image)
                        == {"filename_present", "width", "height", "upload_state"}
                    )
                    require(isinstance(image["filename_present"], bool))
                    require(
                        all(
                            isinstance(image[key], int)
                            and not isinstance(image[key], bool)
                            and 0 < image[key] <= 20000
                            for key in ("width", "height")
                        )
                    )
                    images.append(
                        {
                            "filename_present": image["filename_present"],
                            "width": image["width"],
                            "height": image["height"],
                            "upload_state": public_text(
                                image["upload_state"], limit=191
                            ),
                        }
                    )
                base |= {"count": item["count"], "images": images}
            else:
                require(set(item) == {"device_class", "status"})
            result["screenshots"]["sets"].append(base)
        return result

    versions = []
    require(isinstance(record["versions"], list) and len(record["versions"]) <= 20)
    for row in record["versions"]:
        require(
            isinstance(row, dict)
            and set(row)
            == {"version", "status", "release_type", "build", "review", "localizations"}
        )
        build, review = row["build"], row["review"]
        require(
            isinstance(build, dict)
            and "status" in build
            and isinstance(review, dict)
            and "status" in review
        )
        clean_build = {"status": status(build["status"])}
        if clean_build["status"] == "available":
            require(set(build) == {"status", "version"})
            clean_build["version"] = public_text(build["version"], limit=191)
        else:
            require(set(build) == {"status"})
        clean_review = {"status": status(review["status"])}
        if clean_review["status"] == "available":
            require(
                set(review)
                == {
                    "status",
                    "notes_present",
                    "notes_length",
                    "notes_sha256",
                    "contact_first_name_present",
                    "contact_last_name_present",
                    "contact_phone_present",
                    "contact_email_present",
                    "contact_details_complete",
                    "demo_account_required",
                    "demo_credentials_complete",
                }
            )
            require(
                isinstance(review["notes_present"], bool)
                and isinstance(review["notes_length"], int)
                and not isinstance(review["notes_length"], bool)
                and review["notes_length"] >= 0
                and (
                    review["notes_sha256"] is None
                    or re.fullmatch(r"[0-9a-f]{64}", review["notes_sha256"])
                )
                and all(
                    isinstance(review[field], bool)
                    for field in (
                        "contact_first_name_present",
                        "contact_last_name_present",
                        "contact_phone_present",
                        "contact_email_present",
                        "contact_details_complete",
                        "demo_credentials_complete",
                    )
                )
                and (
                    review["demo_account_required"] is None
                    or isinstance(review["demo_account_required"], bool)
                )
            )
            clean_review |= {
                field: review[field] for field in review if field != "status"
            }
        else:
            require(set(review) == {"status"})
        require(
            isinstance(row["localizations"], list) and len(row["localizations"]) <= 100
        )
        versions.append(
            {
                "version": public_text(row["version"], limit=191),
                "status": public_text(row["status"], limit=191),
                "release_type": public_text(row["release_type"], limit=191),
                "build": clean_build,
                "review": clean_review,
                "localizations": [localization(item) for item in row["localizations"]],
            }
        )

    info = record["app_info"]
    require(
        isinstance(info, dict)
        and set(info) == {"status", "records"}
        and isinstance(info["records"], list)
    )
    info_records = []
    for info_record in info["records"]:
        require(
            isinstance(info_record, dict)
            and {"localizations", "age_rating"}
            <= set(info_record)
            <= {"app_store_state", "state", "localizations", "age_rating"}
        )
        clean_record = {"localizations": []}
        for field in ("app_store_state", "state"):
            if field in info_record:
                clean_record[field] = public_text(info_record[field], limit=191)
        for row in info_record["localizations"]:
            allowed = {"locale", "name", "subtitle", "privacy_policy_url"}
            require(isinstance(row, dict) and "locale" in row and set(row) <= allowed)
            clean = {"locale": public_text(row["locale"], limit=191)}
            for field in allowed - {"locale"}:
                if field in row:
                    clean[field] = public_text(row[field])
            clean_record["localizations"].append(clean)
        age = info_record["age_rating"]
        require(
            isinstance(age, dict)
            and set(age) == {"status", "present", "selections_inventoried"}
            and isinstance(age["present"], bool)
            and age["selections_inventoried"] is False
        )
        clean_record["age_rating"] = {
            "status": status(age["status"]),
            "present": age["present"],
            "selections_inventoried": False,
        }
        info_records.append(clean_record)
    return {
        "bundle_id": record["bundle_id"],
        "versions": versions,
        "app_info": {
            "status": status(info["status"]),
            "records": info_records,
        },
    }


def write_public_readback(path: Path, record: dict) -> None:
    require(path.is_absolute() and path.parent.is_dir() and not path.exists())
    record = allowlisted_public_readback(record)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(record, output, sort_keys=True, separators=(",", ":"))
        output.write("\n")


def main(argv=None):
    parser = Parser(
        description="Read existing iOS TestFlight inventory without mutation."
    )
    parser.add_argument("--bundle-id", required=True)
    parser.add_argument("--api-key-id", required=True)
    parser.add_argument("--api-issuer", required=True)
    parser.add_argument("--private-key", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--diagnostic-output", type=Path)
    parser.add_argument("--prerelease-access-probe", action="store_true")
    parser.add_argument("--candidate-build-availability", action="store_true")
    parser.add_argument("--public-version-readback", action="store_true")
    parser.add_argument("--candidate-version")
    parser.add_argument("--candidate-build")
    parser.add_argument("--internal-group")
    parser.add_argument("--expected-key-id")
    parser.add_argument("--expected-key-id-env", action="store_true")
    args = None
    stage = "arguments"
    try:
        args = parser.parse_args(argv)
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,190}", args.bundle_id))
        require(re.fullmatch(r"[A-Z0-9]{8,20}", args.api_key_id))
        require(
            re.fullmatch(
                r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
                args.api_issuer,
            )
        )
        stage = "credential"
        private_file(args.private_key)
        stage = "inventory"
        require(
            sum(
                (
                    args.prerelease_access_probe,
                    args.candidate_build_availability,
                    args.public_version_readback,
                )
            )
            <= 1
        )
        stage = "client"
        client = Client(args.private_key, args.api_key_id, args.api_issuer)
        if args.prerelease_access_probe:
            require(
                not any(
                    (args.candidate_version, args.candidate_build, args.internal_group)
                )
            )
            require(args.diagnostic_output)
            require(not (args.expected_key_id and args.expected_key_id_env))
            expected_key_id = (
                os.environ.get("EXPECTED_KEY_ID")
                if args.expected_key_id_env
                else args.expected_key_id
            ) or None
            if expected_key_id is not None:
                require(re.fullmatch(r"[A-Z0-9]{8,20}", expected_key_id))
            probe = prerelease_access_probe(
                client,
                args.bundle_id,
                configured_key_id=args.api_key_id,
                expected_key_id=expected_key_id,
            )
            stage = "output"
            write_probe(args.diagnostic_output, probe)
            return
        if args.candidate_build_availability:
            require(
                args.candidate_version and args.candidate_build and args.internal_group
            )
            availability = candidate_build_availability(
                client,
                args.bundle_id,
                args.candidate_version,
                args.candidate_build,
                args.internal_group,
            )
            stage = "output"
            write_candidate_availability(args.output, availability)
            return
        if args.public_version_readback:
            require(
                not any(
                    (
                        args.candidate_version,
                        args.candidate_build,
                        args.internal_group,
                        args.expected_key_id,
                        args.expected_key_id_env,
                    )
                )
            )
            readback = public_version_readback(GetOnlyClient(client), args.bundle_id)
            stage = "output"
            write_public_readback(args.output, readback)
            return
        require(
            not any((args.candidate_version, args.candidate_build, args.internal_group))
        )
        record = inventory(client, args.bundle_id)
        stage = "output"
        write_record(args.output, record)
    except Exception as error:
        try:
            if args and args.output.exists() and not args.output.is_symlink():
                args.output.unlink()
        except Exception:
            pass
        diagnostic = safe_diagnostic(error, stage)
        try:
            if args and args.diagnostic_output:
                write_diagnostic(args.diagnostic_output, diagnostic)
        except Exception:
            pass
        details = " ".join(f"{key}={value}" for key, value in diagnostic.items())
        raise SystemExit(
            f"App Store Connect inventory failed ({details}); private diagnostics discarded"
        )


if __name__ == "__main__":
    main()
