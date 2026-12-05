"""Bounded ASC processing/compliance/internal distribution; never log API bodies."""

import base64
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://api.appstoreconnect.apple.com"
MAX_PROBE_RESPONSE_BYTES = 64 * 1024
MAX_PROBE_ERROR_BYTES = 16 * 1024
APPLE_ERROR_CATEGORIES = frozenset(
    {"forbidden", "unauthorized", "not-found", "parameter", "rate-limited", "unknown"}
)
APPLE_ERROR_REASONS = frozenset({"agreement-required", "unknown"})
APPLE_ERROR_CODE_REASONS = {
    # Prepared fixed classification only; it is not evidence of a live response.
    # Do not match prefixes: Apple error text stays private and untrusted.
    "FORBIDDEN.REQUIRED_AGREEMENTS": "agreement-required",
}
PROCESSING_STATES = frozenset({"PROCESSING", "FAILED", "INVALID", "VALID"})
BUILD_UPLOAD_STATES = frozenset({"AWAITING_UPLOAD", "PROCESSING", "FAILED", "COMPLETE"})
INTERNAL_BETA_STATES = frozenset(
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


class Rejected(ValueError):
    def __init__(
        self,
        message,
        *,
        diagnostic_category="rejected",
        http_status=None,
        apple_error_category=None,
        apple_error_reason=None,
    ):
        super().__init__(message)
        self.diagnostic_category = diagnostic_category
        self.http_status = http_status
        self.apple_error_category = apple_error_category
        self.apple_error_reason = apple_error_reason


class Retryable(Exception):
    def __init__(
        self, *_private_details, diagnostic_category="temporary", http_status=None
    ):
        super().__init__()
        self.diagnostic_category = diagnostic_category
        self.http_status = http_status


class InventoryFailure(Rejected):
    """A fixed-stage, redaction-safe summary of a GET-only inventory failure."""

    def __init__(self, stage, cause):
        category = getattr(cause, "diagnostic_category", "unknown")
        super().__init__(
            (
                "ASC inventory is temporarily unavailable"
                if category in {"temporary", "network"}
                else "ASC inventory request failed"
            ),
            diagnostic_category=category,
            http_status=getattr(cause, "http_status", None),
            apple_error_category=getattr(cause, "apple_error_category", None),
            apple_error_reason=getattr(cause, "apple_error_reason", None),
        )
        self.inventory_stage = stage


def _apple_error_details(error):
    """Classify a bounded ASC error body without retaining any of its text."""
    try:
        raw = error.read(MAX_PROBE_ERROR_BYTES + 1)
        if not isinstance(raw, bytes) or len(raw) > MAX_PROBE_ERROR_BYTES:
            return "unknown", "unknown"
        payload = json.loads(raw.decode("utf-8"))
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if not isinstance(errors, list) or len(errors) != 1:
            return "unknown", "unknown"
        code = errors[0].get("code") if isinstance(errors[0], dict) else None
        if not isinstance(code, str) or len(code) > 128:
            return "unknown", "unknown"
    except (OSError, UnicodeError, json.JSONDecodeError):
        return "unknown", "unknown"

    normalized = code.upper()
    reason = APPLE_ERROR_CODE_REASONS.get(normalized, "unknown")
    if normalized.startswith("FORBIDDEN"):
        return "forbidden", reason
    if normalized.startswith("UNAUTHORIZED"):
        return "unauthorized", reason
    if normalized.startswith("NOT_FOUND"):
        return "not-found", reason
    if normalized.startswith("PARAMETER"):
        return "parameter", reason
    if normalized.startswith("RATE_LIMIT"):
        return "rate-limited", reason
    return "unknown", reason


def token(key, key_id, issuer, now):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    claims = {
        "iss": issuer,
        "iat": int(now),
        "exp": int(now) + 600,
        "aud": "appstoreconnect-v1",
    }
    payload = b".".join(encode(json.dumps(v).encode()) for v in (header, claims))
    r, s = decode_dss_signature(key.sign(payload, ec.ECDSA(hashes.SHA256())))
    return (
        payload + b"." + encode(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    ).decode()


class Client:
    def __init__(self, key_path, key_id, issuer, *, opener=None, clock=time.monotonic):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        self.key = serialization.load_pem_private_key(
            key_path.read_bytes(), password=None
        )
        if not isinstance(self.key, ec.EllipticCurvePrivateKey) or not isinstance(
            self.key.curve, ec.SECP256R1
        ):
            raise Rejected("ASC requires an ES256 private key")
        self.key_id, self.issuer = key_id, issuer
        self.clock = clock
        self.opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )

    def request(
        self,
        method,
        path,
        *,
        params=None,
        body=None,
        deadline,
        diagnostic_error=False,
        max_response_bytes=2 * 1024 * 1024,
    ):
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise Rejected(
                "Apple processing/distribution timed out; do not re-upload this build"
            )
        url = path if path.startswith(BASE + "/v1/") else BASE + path
        if not url.startswith(BASE + "/v1/"):
            raise Rejected("ASC returned an unsafe pagination URL")
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            url,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "Bearer "
                + token(self.key, self.key_id, self.issuer, time.time()),
                "Content-Type": "application/json",
            },
        )
        try:
            with self.opener.open(request, timeout=min(30, remaining)) as response:
                raw = response.read(max_response_bytes + 1)
            if len(raw) > max_response_bytes:
                raise Rejected("ASC response exceeded size limit")
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            apple_error_category, apple_error_reason = (
                _apple_error_details(error) if diagnostic_error else (None, None)
            )
            if error.code == 429 or 500 <= error.code < 600:
                raise Retryable(http_status=error.code) from None
            raise Rejected(
                f"ASC {method} failed (HTTP {error.code}); check API permissions and export compliance in App Store Connect",
                diagnostic_category="http",
                http_status=error.code,
                apple_error_category=apple_error_category,
                apple_error_reason=apple_error_reason,
            ) from None
        except (urllib.error.URLError, TimeoutError):
            raise Retryable(diagnostic_category="network") from None
        except (json.JSONDecodeError, UnicodeError):
            raise Rejected(
                "ASC returned malformed JSON", diagnostic_category="malformed"
            ) from None

    def collection(
        self,
        path,
        *,
        params=None,
        deadline,
        max_pages=None,
        diagnostic_error=False,
        max_response_bytes=2 * 1024 * 1024,
    ):
        if max_pages is not None and (
            isinstance(max_pages, bool)
            or not isinstance(max_pages, int)
            or max_pages < 1
        ):
            raise Rejected("invalid ASC collection page limit")
        items = []
        pages = 0
        while path:
            if max_pages is not None and pages >= max_pages:
                raise Rejected("ASC collection exceeded page limit")
            page = self.request(
                "GET",
                path,
                params=params,
                deadline=deadline,
                diagnostic_error=diagnostic_error,
                max_response_bytes=max_response_bytes,
            )
            pages += 1
            if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                raise Rejected("ASC returned malformed collection")
            items.extend(page["data"])
            links = page.get("links", {})
            if not isinstance(links, dict):
                raise Rejected("ASC returned malformed collection")
            path = links.get("next")
            if path is not None and (not isinstance(path, str) or not path):
                raise Rejected("ASC returned malformed pagination")
            params = None
        return items


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GetOnlyClient:
    """A narrow facade which cannot issue an ASC mutation request."""

    def __init__(self, client):
        self._client = client

    def get(self, path, *, deadline):
        return self._client.request("GET", path, deadline=deadline)

    def collection(self, path, *, params=None, deadline, max_pages):
        return self._client.collection(
            path, params=params, deadline=deadline, max_pages=max_pages
        )


def _inventory_text(value, field):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 191
        or any(ord(character) < 32 for character in value)
    ):
        raise Rejected(f"ASC inventory {field} is incomplete")
    return value


def _public_text(value, field, *, limit=4096, multiline=False, allow_blank=False):
    if (
        not isinstance(value, str)
        or (not allow_blank and not value.strip())
        or len(value) > limit
        or any(
            ord(character) < 32 and (not multiline or character not in "\n\r\t")
            for character in value
        )
    ):
        raise Rejected(f"ASC public metadata {field} is incomplete")
    return value


def _public_optional_text(attributes, field, *, limit=4096, multiline=False):
    value = attributes.get(field)
    return (
        None
        if value is None
        else _public_text(
            value, field, limit=limit, multiline=multiline, allow_blank=True
        )
    )


def _public_optional(reader, stage, operation):
    """Return a fixed capability state; never retain an ASC error body."""
    try:
        return "available", operation()
    except Rejected as error:
        if error.http_status == 403:
            return "denied", None
        if error.http_status == 404:
            return "not-exposed", None
        raise InventoryFailure(stage, error) from None
    except Retryable as error:
        raise InventoryFailure(stage, error) from None


def public_version_readback(
    reader, bundle_id, *, timeout=60, max_pages=2, max_versions=20, clock=time.monotonic
):
    """Read bounded public App Store metadata through a GET-only facade.

    This deliberately excludes resource IDs, review contacts, demo credentials,
    attachment URLs, asset URLs, and all mutation-capable transport methods.
    """
    if (
        not isinstance(bundle_id, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,190}", bundle_id)
        or not 0 < timeout <= 120
        or isinstance(max_pages, bool)
        or not isinstance(max_pages, int)
        or not 1 <= max_pages <= 2
        or isinstance(max_versions, bool)
        or not isinstance(max_versions, int)
        or not 1 <= max_versions <= 20
    ):
        raise Rejected("invalid ASC public readback bounds")
    deadline = clock() + timeout

    def collect(stage, path, params, *, pages=max_pages):
        try:
            return reader.collection(
                path, params=params, deadline=deadline, max_pages=pages
            )
        except (Rejected, Retryable) as error:
            raise InventoryFailure(stage, error) from None

    apps = collect(
        "public-app", "/v1/apps", {"filter[bundleId]": bundle_id, "limit": 2}, pages=1
    )
    if len(apps) != 1 or not isinstance(apps[0], dict):
        raise Rejected("ASC public app record is missing or ambiguous")
    app_id = _inventory_text(apps[0].get("id"), "app")

    def read(stage, path):
        return _public_optional(
            reader, stage, lambda: reader.get(path, deadline=deadline)
        )

    versions_data = collect(
        "public-versions",
        f"/v1/apps/{app_id}/appStoreVersions",
        {"limit": min(max_versions, 50)},
    )
    if len(versions_data) > max_versions:
        raise Rejected("ASC public readback exceeds version limit")
    versions = []
    for version_data in versions_data:
        if not isinstance(version_data, dict) or not isinstance(
            version_data.get("attributes"), dict
        ):
            raise Rejected("ASC public version metadata is incomplete")
        version_id = _inventory_text(version_data.get("id"), "version")
        attributes = version_data["attributes"]
        version = {
            "version": _public_text(attributes.get("versionString"), "version"),
            "status": _public_text(attributes.get("appStoreState"), "status"),
            "release_type": _public_text(attributes.get("releaseType"), "release type"),
        }
        build_status, build = read(
            "public-build", f"/v1/appStoreVersions/{version_id}/build"
        )
        if build_status == "available":
            if (
                not isinstance(build, dict)
                or "data" not in build
                or set(build) - {"data", "links", "meta"}
            ):
                raise Rejected("ASC public build response is malformed")
            build_data = build.get("data")
        else:
            build_data = None
        if build_status == "available" and build_data is not None:
            if not isinstance(build_data, dict) or not isinstance(
                build_data.get("attributes"), dict
            ):
                raise Rejected("ASC public build metadata is incomplete")
            version["build"] = {
                "status": "available",
                "version": _public_text(
                    build_data["attributes"].get("version"), "build"
                ),
            }
        else:
            version["build"] = {
                "status": "missing" if build_status == "available" else build_status
            }

        review_status, review = read(
            "public-review-detail",
            f"/v1/appStoreVersions/{version_id}/appStoreReviewDetail",
        )
        if review_status == "available":
            if (
                not isinstance(review, dict)
                or "data" not in review
                or set(review) - {"data", "links", "meta"}
            ):
                raise Rejected("ASC public review response is malformed")
            review_data = review.get("data")
        else:
            review_data = None
        if review_status == "available" and review_data is not None:
            if not isinstance(review_data, dict) or not isinstance(
                review_data.get("attributes"), dict
            ):
                raise Rejected("ASC public review metadata is incomplete")
            review_attributes = review_data["attributes"]
            notes = review_attributes.get("notes")
            if notes is not None:
                _public_text(notes, "review notes", multiline=True, allow_blank=True)
            contacts = {
                f"{field}_present": isinstance(review_attributes.get(source), str)
                and bool(review_attributes[source].strip())
                for field, source in (
                    ("contact_first_name", "contactFirstName"),
                    ("contact_last_name", "contactLastName"),
                    ("contact_phone", "contactPhone"),
                    ("contact_email", "contactEmail"),
                )
            }
            required = review_attributes.get("demoAccountRequired")
            if required is not None and not isinstance(required, bool):
                raise Rejected("ASC public review metadata is incomplete")
            version["review"] = {
                "status": "available",
                "notes_present": notes is not None,
                "notes_length": len(notes) if isinstance(notes, str) else 0,
                "notes_sha256": (
                    hashlib.sha256(notes.encode("utf-8")).hexdigest()
                    if isinstance(notes, str)
                    else None
                ),
                **contacts,
                "contact_details_complete": all(contacts.values()),
                "demo_account_required": required,
                "demo_credentials_complete": all(
                    isinstance(review_attributes.get(field), str)
                    and bool(review_attributes[field].strip())
                    for field in ("demoAccountName", "demoAccountPassword")
                ),
            }
        else:
            version["review"] = {
                "status": "missing" if review_status == "available" else review_status
            }

        localizations = collect(
            "public-version-localizations",
            f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations",
            {"limit": 50},
        )
        rendered_localizations = []
        for localization in localizations:
            if not isinstance(localization, dict) or not isinstance(
                localization.get("attributes"), dict
            ):
                raise Rejected("ASC public localization metadata is incomplete")
            localization_id = _inventory_text(localization.get("id"), "localization")
            details = localization["attributes"]
            rendered = {"locale": _public_text(details.get("locale"), "locale")}
            for source, target in (
                ("description", "description"),
                ("keywords", "keywords"),
                ("marketingUrl", "marketing_url"),
                ("supportUrl", "support_url"),
                ("whatsNew", "whats_new"),
            ):
                value = _public_optional_text(
                    details, source, multiline=source in {"description", "whatsNew"}
                )
                if value is not None:
                    rendered[target] = value
            screenshot_status, sets = _public_optional(
                reader,
                "public-screenshot-sets",
                lambda: reader.collection(
                    f"/v1/appStoreVersionLocalizations/{localization_id}/appScreenshotSets",
                    params={"limit": 50},
                    deadline=deadline,
                    max_pages=max_pages,
                ),
            )
            screenshots = []
            if screenshot_status == "available":
                for screenshot_set in sets:
                    if not isinstance(screenshot_set, dict) or not isinstance(
                        screenshot_set.get("attributes"), dict
                    ):
                        raise Rejected("ASC public screenshot set is incomplete")
                    set_id = _inventory_text(screenshot_set.get("id"), "screenshot set")
                    device_class = _public_text(
                        screenshot_set["attributes"].get("screenshotDisplayType"),
                        "device class",
                    )
                    image_status, images = _public_optional(
                        reader,
                        "public-screenshots",
                        lambda: reader.collection(
                            f"/v1/appScreenshotSets/{set_id}/appScreenshots",
                            params={"limit": 50},
                            deadline=deadline,
                            max_pages=max_pages,
                        ),
                    )
                    if image_status != "available":
                        screenshots.append(
                            {"device_class": device_class, "status": image_status}
                        )
                        continue
                    images = [] if images is None else images
                    items = []
                    for image in images:
                        attributes = (
                            image.get("attributes") if isinstance(image, dict) else None
                        )
                        asset = (
                            attributes.get("imageAsset")
                            if isinstance(attributes, dict)
                            else None
                        )
                        state = (
                            attributes.get("assetDeliveryState")
                            if isinstance(attributes, dict)
                            else None
                        )
                        if not isinstance(asset, dict) or not isinstance(state, dict):
                            raise Rejected(
                                "ASC public screenshot metadata is incomplete"
                            )
                        width, height = asset.get("width"), asset.get("height")
                        if not all(
                            isinstance(value, int)
                            and not isinstance(value, bool)
                            and 0 < value <= 20000
                            for value in (width, height)
                        ):
                            raise Rejected(
                                "ASC public screenshot dimensions are incomplete"
                            )
                        items.append(
                            {
                                "filename_present": isinstance(
                                    attributes.get("fileName"), str
                                ),
                                "width": width,
                                "height": height,
                                "upload_state": _public_text(
                                    state.get("state"), "screenshot state"
                                ),
                            }
                        )
                    screenshots.append(
                        {
                            "device_class": device_class,
                            "status": "available",
                            "count": len(items),
                            "images": items,
                        }
                    )
            rendered["screenshots"] = {"status": screenshot_status, "sets": screenshots}
            rendered_localizations.append(rendered)
        version["localizations"] = sorted(
            rendered_localizations, key=lambda row: row["locale"]
        )
        versions.append(version)

    info_status, infos = _public_optional(
        reader,
        "public-app-infos",
        lambda: reader.collection(
            f"/v1/apps/{app_id}/appInfos",
            params={"limit": 2},
            deadline=deadline,
            max_pages=1,
        ),
    )
    app_info = {"status": info_status, "records": []}
    if info_status == "available":
        if not infos:
            app_info["status"] = "missing"
        for info in infos:
            if not isinstance(info, dict) or not isinstance(
                info.get("attributes"), dict
            ):
                raise Rejected("ASC app info record is incomplete")
            info_id = _inventory_text(info.get("id"), "app info")
            info_attributes = info["attributes"]
            record = {
                "localizations": [],
                "age_rating": {
                    "status": "missing",
                    "present": False,
                    "selections_inventoried": False,
                },
            }
            for source, target in (
                ("appStoreState", "app_store_state"),
                ("state", "state"),
            ):
                value = _public_optional_text(info_attributes, source)
                if value is not None:
                    record[target] = value
            info_localizations = collect(
                "public-app-info-localizations",
                f"/v1/appInfos/{info_id}/appInfoLocalizations",
                {"limit": 50},
            )
            for localization in info_localizations:
                attributes = (
                    localization.get("attributes")
                    if isinstance(localization, dict)
                    else None
                )
                if not isinstance(attributes, dict):
                    raise Rejected("ASC app info localization is incomplete")
                row = {
                    "locale": _public_text(attributes.get("locale"), "app info locale")
                }
                for source, target in (
                    ("name", "name"),
                    ("subtitle", "subtitle"),
                    ("privacyPolicyUrl", "privacy_policy_url"),
                ):
                    value = _public_optional_text(attributes, source)
                    if value is not None:
                        row[target] = value
                record["localizations"].append(row)
            record["localizations"].sort(key=lambda row: row["locale"])
            age_status, age = read(
                "public-age-rating", f"/v1/appInfos/{info_id}/ageRatingDeclaration"
            )
            if age_status == "available" and (
                not isinstance(age, dict)
                or "data" not in age
                or set(age) - {"data", "links", "meta"}
            ):
                raise Rejected("ASC public age rating response is malformed")
            record["age_rating"] = {
                "status": age_status,
                "present": bool(isinstance(age, dict) and age.get("data") is not None),
                "selections_inventoried": False,
            }
            app_info["records"].append(record)
    return {
        "bundle_id": bundle_id,
        "versions": versions,
        "app_info": app_info,
    }


def inventory(
    client,
    bundle_id,
    *,
    timeout=60,
    max_pages=2,
    max_versions=20,
    max_builds_per_version=50,
    max_build_uploads=50,
    max_internal_groups=50,
    clock=time.monotonic,
):
    """Return a bounded, GET-only projection of existing iOS TestFlight state.

    The result deliberately contains no ASC resource IDs, account details,
    tokens, diagnostics, or candidate selection.  Callers can inspect existing
    versions/builds/groups but must still choose any later release candidate.
    """
    if (
        not isinstance(bundle_id, str)
        or not bundle_id.strip()
        or len(bundle_id) > 191
        or not 0 < timeout <= 600
        or any(
            isinstance(value, bool) or not isinstance(value, int) or value < 1
            for value in (
                max_pages,
                max_versions,
                max_builds_per_version,
                max_build_uploads,
                max_internal_groups,
            )
        )
    ):
        raise Rejected("invalid ASC inventory bounds")
    deadline = clock() + timeout

    def collect(stage, path, params):
        try:
            return client.collection(
                path, params=params, deadline=deadline, max_pages=max_pages
            )
        except (Rejected, Retryable) as error:
            raise InventoryFailure(stage, error) from None

    apps = collect(
        "apps",
        "/v1/apps",
        {"filter[bundleId]": bundle_id, "limit": min(max_versions, 50)},
    )
    if len(apps) != 1 or not isinstance(apps[0], dict):
        raise Rejected("ASC app record is missing or ambiguous")
    try:
        app_id = _inventory_text(apps[0].get("id"), "app")
    except Rejected:
        raise Rejected("ASC app record is missing or ambiguous") from None

    versions_data = collect(
        "pre-release-versions",
        "/v1/preReleaseVersions",
        {
            "filter[app]": app_id,
            "filter[platform]": "IOS",
            "limit": min(max_versions, 50),
        },
    )
    if len(versions_data) > max_versions:
        raise Rejected("ASC inventory exceeds version limit")
    versions = []
    builds = []
    for version_data in versions_data:
        if not isinstance(version_data, dict) or not isinstance(
            version_data.get("attributes"), dict
        ):
            raise Rejected("ASC inventory version metadata is incomplete")
        version_id = _inventory_text(version_data.get("id"), "version")
        version = _inventory_text(version_data["attributes"].get("version"), "version")
        versions.append({"version": version})
        version_builds = collect(
            "builds",
            f"/v1/preReleaseVersions/{version_id}/builds",
            {"limit": min(max_builds_per_version, 50)},
        )
        if len(version_builds) > max_builds_per_version:
            raise Rejected("ASC inventory exceeds build limit")
        for build_data in version_builds:
            if not isinstance(build_data, dict) or not isinstance(
                build_data.get("attributes"), dict
            ):
                raise Rejected("ASC inventory build metadata is incomplete")
            attributes = build_data["attributes"]
            builds.append(
                {
                    "version": version,
                    "build": _inventory_text(attributes.get("version"), "build"),
                    "processing_state": _inventory_text(
                        attributes.get("processingState"), "processing state"
                    ),
                }
            )

    uploads_data = collect(
        "build-uploads",
        f"/v1/apps/{app_id}/buildUploads",
        {
            "fields[buildUploads]": (
                "cfBundleShortVersionString,cfBundleVersion,platform,state"
            )
        },
    )
    if len(uploads_data) > max_build_uploads:
        raise Rejected("ASC inventory exceeds build upload limit")
    build_uploads = []
    for upload_data in uploads_data:
        if not isinstance(upload_data, dict) or not isinstance(
            upload_data.get("attributes"), dict
        ):
            raise Rejected("ASC inventory build upload metadata is incomplete")
        attributes = upload_data["attributes"]
        upload_state = attributes.get("state")
        if (
            not isinstance(upload_state, dict)
            or set(upload_state) - {"state", "errors", "infos", "warnings"}
            or any(
                field in upload_state and not isinstance(upload_state[field], list)
                for field in ("errors", "infos", "warnings")
            )
            or upload_state.get("state") not in BUILD_UPLOAD_STATES
        ):
            raise Rejected("ASC inventory build upload state is incomplete")
        build_uploads.append(
            {
                "version": _inventory_text(
                    attributes.get("cfBundleShortVersionString"), "build upload version"
                ),
                "build": _inventory_text(
                    attributes.get("cfBundleVersion"), "build upload build"
                ),
                "platform": _inventory_text(
                    attributes.get("platform"), "build upload platform"
                ),
                "state": upload_state["state"],
            }
        )

    groups_data = collect(
        "internal-groups",
        "/v1/betaGroups",
        {
            "filter[app]": app_id,
            "filter[isInternalGroup]": "true",
            "limit": min(max_internal_groups, 50),
        },
    )
    if len(groups_data) > max_internal_groups:
        raise Rejected("ASC inventory exceeds internal group limit")
    groups = []
    for group_data in groups_data:
        if not isinstance(group_data, dict) or not isinstance(
            group_data.get("attributes"), dict
        ):
            raise Rejected("ASC inventory group metadata is incomplete")
        attributes = group_data["attributes"]
        if attributes.get("isInternalGroup") is not True:
            raise Rejected("ASC inventory group metadata is incomplete")
        groups.append({"name": _inventory_text(attributes.get("name"), "group")})

    return {
        "versions": [
            {"version": version}
            for version in sorted({row["version"] for row in versions})
        ],
        "builds": sorted(builds, key=lambda row: (row["version"], row["build"])),
        "build_uploads": sorted(
            build_uploads,
            key=lambda row: (
                row["version"],
                row["build"],
                row["platform"],
                row["state"],
            ),
        ),
        "internal_groups": sorted(groups, key=lambda row: row["name"]),
    }


def candidate_build_availability(
    client,
    bundle_id,
    version,
    build,
    internal_group,
    *,
    timeout=60,
    max_pages=2,
    max_testers=200,
    clock=time.monotonic,
):
    """Read one TestFlight candidate's internal availability without mutation.

    This receipt deliberately proves only ASC's current candidate/group/tester
    relationship. It neither lists testers nor proves a particular person's
    device can install the build.
    """
    if (
        not isinstance(bundle_id, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,190}", bundle_id)
        or not isinstance(version, str)
        or not re.fullmatch(r"\d+(?:\.\d+){0,2}", version)
        or not isinstance(build, str)
        or not re.fullmatch(r"\d{1,18}", build)
        or not isinstance(internal_group, str)
        or not internal_group.strip()
        or len(internal_group) > 191
        or not 0 < timeout <= 120
        or isinstance(max_pages, bool)
        or not isinstance(max_pages, int)
        or not 1 <= max_pages <= 2
        or isinstance(max_testers, bool)
        or not isinstance(max_testers, int)
        or not 1 <= max_testers <= 200
    ):
        raise Rejected("invalid candidate availability bounds")
    deadline = clock() + timeout

    def collect(stage, path, params, *, pages=max_pages):
        try:
            return client.collection(
                path, params=params, deadline=deadline, max_pages=pages
            )
        except (Rejected, Retryable) as error:
            raise InventoryFailure(stage, error) from None

    apps = collect(
        "candidate-app",
        "/v1/apps",
        {"filter[bundleId]": bundle_id, "limit": 1},
        pages=1,
    )
    if len(apps) != 1 or not isinstance(apps[0], dict):
        raise Rejected("ASC candidate app record is missing or ambiguous")
    try:
        app_id = _inventory_text(apps[0].get("id"), "app")
    except Rejected:
        raise Rejected("ASC candidate app record is missing or ambiguous") from None

    builds = collect(
        "candidate-build",
        "/v1/builds",
        {
            "filter[app]": app_id,
            "filter[version]": build,
            "filter[preReleaseVersion.version]": version,
            "filter[preReleaseVersion.platform]": "IOS",
            "limit": 2,
        },
        pages=1,
    )
    if len(builds) != 1 or not isinstance(builds[0], dict):
        raise Rejected("ASC candidate build is missing or ambiguous")
    candidate = builds[0]
    attributes = candidate.get("attributes")
    if not isinstance(attributes, dict):
        raise Rejected("ASC candidate build metadata is incomplete")
    try:
        build_id = _inventory_text(candidate.get("id"), "build")
    except Rejected:
        raise Rejected("ASC candidate build metadata is incomplete") from None
    processing_state = attributes.get("processingState")
    expired = attributes.get("expired")
    if processing_state not in PROCESSING_STATES or not isinstance(expired, bool):
        raise Rejected("ASC candidate build metadata is incomplete")

    try:
        beta_detail = client.request(
            "GET", f"/v1/builds/{build_id}/buildBetaDetail", deadline=deadline
        )
    except (Rejected, Retryable) as error:
        raise InventoryFailure("candidate-beta-detail", error) from None
    detail_data = beta_detail.get("data") if isinstance(beta_detail, dict) else None
    detail_attributes = (
        detail_data.get("attributes") if isinstance(detail_data, dict) else None
    )
    internal_state = (
        detail_attributes.get("internalBuildState")
        if isinstance(detail_attributes, dict)
        else None
    )
    if internal_state not in INTERNAL_BETA_STATES:
        raise Rejected("ASC candidate beta detail is incomplete")

    groups = collect(
        "candidate-group",
        "/v1/betaGroups",
        {
            "filter[app]": app_id,
            "filter[name]": internal_group,
            "filter[isInternalGroup]": "true",
            "limit": 2,
        },
        pages=1,
    )
    groups = [
        row
        for row in groups
        if isinstance(row, dict)
        and isinstance(row.get("attributes"), dict)
        and row["attributes"].get("name") == internal_group
        and row["attributes"].get("isInternalGroup") is True
    ]
    if len(groups) != 1:
        raise Rejected("ASC intended internal group is missing or ambiguous")
    try:
        group_id = _inventory_text(groups[0].get("id"), "group")
    except Rejected:
        raise Rejected("ASC intended internal group is incomplete") from None

    assignments = collect(
        "candidate-group-assignment",
        "/v1/betaGroups",
        {"filter[id]": group_id, "filter[builds]": build_id, "limit": 2},
        pages=1,
    )
    assigned = any(
        isinstance(row, dict) and row.get("id") == group_id for row in assignments
    )
    testers = collect(
        "candidate-testers",
        f"/v1/betaGroups/{group_id}/relationships/betaTesters",
        {"limit": min(max_testers, 100)},
    )
    if len(testers) > max_testers or not all(
        isinstance(row, dict)
        and row.get("type") == "betaTesters"
        and isinstance(row.get("id"), str)
        for row in testers
    ):
        raise Rejected("ASC internal tester relationship is incomplete")

    return {
        "version": version,
        "build": build,
        "processing_state": processing_state,
        "expired": expired,
        "internal_build_state": internal_state,
        "group_assignment": "assigned" if assigned else "not-assigned",
        "tester_count": len(testers),
        "ready_for_internal_testing": (
            processing_state == "VALID"
            and not expired
            and internal_state == "IN_BETA_TESTING"
            and assigned
            and bool(testers)
        ),
    }


def _probe_failure(contract, error):
    result = {
        "contract": contract,
        "result": "rejected",
        "error_category": getattr(error, "diagnostic_category", "unknown"),
    }
    if getattr(error, "http_status", None) is not None:
        result["http_status"] = error.http_status
    if getattr(error, "apple_error_category", None) in APPLE_ERROR_CATEGORIES:
        result["apple_error_category"] = error.apple_error_category
    if getattr(error, "apple_error_reason", None) in APPLE_ERROR_REASONS:
        result["apple_error_reason"] = error.apple_error_reason
    return result


def _probe_collection_page(client, path, *, params, deadline):
    """Read one validated collection page without traversing pagination links."""
    page = client.request(
        "GET",
        path,
        params=params,
        deadline=deadline,
        diagnostic_error=True,
        max_response_bytes=MAX_PROBE_RESPONSE_BYTES,
    )
    if not isinstance(page, dict) or not isinstance(page.get("data"), list):
        raise Rejected("ASC returned malformed collection")
    links = page.get("links")
    if links is not None:
        if not isinstance(links, dict):
            raise Rejected("ASC returned malformed collection")
        next_link = links.get("next")
        if next_link is not None and not isinstance(next_link, str):
            raise Rejected("ASC returned malformed pagination")
    return page["data"]


def prerelease_access_probe(
    client,
    bundle_id,
    *,
    configured_key_id,
    expected_key_id=None,
    timeout=45,
    clock=time.monotonic,
):
    """Compare documented prerelease reads for one resolved app, GET-only."""
    if (
        not isinstance(bundle_id, str)
        or not bundle_id.strip()
        or len(bundle_id) > 191
        or not isinstance(configured_key_id, str)
        or not re.fullmatch(r"[A-Z0-9]{8,20}", configured_key_id)
        or (
            expected_key_id is not None
            and (
                not isinstance(expected_key_id, str)
                or not re.fullmatch(r"[A-Z0-9]{8,20}", expected_key_id)
            )
        )
        or not 0 < timeout <= 60
    ):
        raise Rejected("invalid ASC prerelease access probe bounds")
    deadline = clock() + timeout
    try:
        apps = _probe_collection_page(
            client,
            "/v1/apps",
            params={"filter[bundleId]": bundle_id, "limit": 1},
            deadline=deadline,
        )
    except (Rejected, Retryable) as error:
        raise InventoryFailure("apps", error) from None
    if len(apps) != 1 or not isinstance(apps[0], dict):
        raise Rejected("ASC app record is missing or ambiguous")
    try:
        app_id = _inventory_text(apps[0].get("id"), "app")
    except Rejected:
        raise Rejected("ASC app record is missing or ambiguous") from None

    def compare(contract, path, params):
        try:
            _probe_collection_page(
                client,
                path,
                params=params,
                deadline=deadline,
            )
        except (Rejected, Retryable) as error:
            return _probe_failure(contract, error)
        return {"contract": contract, "result": "ok"}

    return {
        "probe": "pre-release-access",
        "configured_key_identity": (
            "not-compared"
            if expected_key_id is None
            else (
                "matches"
                if hmac.compare_digest(configured_key_id, expected_key_id)
                else "mismatch"
            )
        ),
        "contracts": [
            compare(
                "global-filtered",
                "/v1/preReleaseVersions",
                {"filter[app]": app_id, "filter[platform]": "IOS", "limit": 1},
            ),
            compare(
                "app-scoped",
                f"/v1/apps/{app_id}/preReleaseVersions",
                # Apple documents this app-bound route with `limit`; its current
                # DocC contract does not list filter[platform]. Do not assume it.
                {"limit": 1},
            ),
        ],
    }


def distribute(
    client,
    info,
    version,
    build,
    group="Drover Internal",
    *,
    timeout=2700,
    interval=30,
    clock=time.monotonic,
    sleep=time.sleep,
):
    """Exact app/version/build selection. All requests share one wall deadline."""
    if (
        info.get("CFBundleShortVersionString") != version
        or str(info.get("CFBundleVersion")) != build
    ):
        raise Rejected("candidate version/build does not match Info.plist")
    if not 0 < timeout <= 2700 or interval <= 0 or not group.strip():
        raise Rejected("invalid processing timeout or internal group")
    deadline = clock() + timeout
    app_id = group_id = None
    compliance_submitted = assignment_submitted = False
    last = "build not yet visible"
    while clock() < deadline:
        try:
            if app_id is None:
                apps = client.collection(
                    "/v1/apps",
                    params={"filter[bundleId]": info["CFBundleIdentifier"]},
                    deadline=deadline,
                )
                if len(apps) != 1:
                    raise Rejected(
                        "ASC app record missing or ambiguous for candidate bundle ID"
                    )
                app_id = apps[0]["id"]
            if group_id is None:
                groups = client.collection(
                    "/v1/betaGroups",
                    params={
                        "filter[app]": app_id,
                        "filter[name]": group,
                        "filter[isInternalGroup]": "true",
                    },
                    deadline=deadline,
                )
                groups = [
                    g
                    for g in groups
                    if g["attributes"].get("name") == group
                    and g["attributes"].get("isInternalGroup") is True
                ]
                if len(groups) != 1:
                    raise Rejected(
                        "configured internal beta group does not exist or is ambiguous; create it in App Store Connect"
                    )
                group_id = groups[0]["id"]
            uploads = client.collection(
                f"/v1/apps/{app_id}/buildUploads",
                params={
                    "filter[cfBundleShortVersionString]": version,
                    "filter[cfBundleVersion]": build,
                    "filter[platform]": "IOS",
                },
                deadline=deadline,
            )
            for upload in uploads:
                state = upload["attributes"].get("state", {}).get("state")
                if state in {"FAILED", "INVALID"}:
                    raise Rejected(
                        "Apple build upload FAILED/INVALID; inspect App Store Connect and submit a corrected build"
                    )
            builds = client.collection(
                "/v1/builds",
                params={
                    "filter[app]": app_id,
                    "filter[version]": build,
                    "filter[preReleaseVersion.version]": version,
                    "filter[preReleaseVersion.platform]": "IOS",
                },
                deadline=deadline,
            )
            if len(builds) > 1:
                raise Rejected("ASC candidate build is ambiguous")
            if builds:
                candidate = builds[0]
                attributes = candidate["attributes"]
                state = attributes.get("processingState")
                last = "Apple processing pending"
                if state in {"FAILED", "INVALID"}:
                    raise Rejected(
                        "Apple build processing FAILED/INVALID; inspect App Store Connect and submit a corrected build"
                    )
                if state == "VALID":
                    if attributes.get("expired"):
                        raise Rejected("candidate build is expired")
                    build_id = candidate["id"]
                    if info.get("ITSAppUsesNonExemptEncryption") is False:
                        if attributes.get("usesNonExemptEncryption") is not False:
                            if not compliance_submitted:
                                client.request(
                                    "PATCH",
                                    f"/v1/builds/{build_id}",
                                    body={
                                        "data": {
                                            "type": "builds",
                                            "id": build_id,
                                            "attributes": {
                                                "usesNonExemptEncryption": False
                                            },
                                        }
                                    },
                                    deadline=deadline,
                                )
                                compliance_submitted = True
                            last = "waiting for export compliance to propagate"
                            sleep(min(interval, max(0, deadline - clock())))
                            continue
                    elif attributes.get("usesNonExemptEncryption") is None:
                        raise Rejected(
                            "missing export compliance; Info.plist does not declare ITSAppUsesNonExemptEncryption=NO; resolve in App Store Connect"
                        )
                    detail = client.request(
                        "GET",
                        f"/v1/builds/{build_id}/buildBetaDetail",
                        deadline=deadline,
                    )["data"]["attributes"]
                    if detail.get("internalBuildState") == "MISSING_EXPORT_COMPLIANCE":
                        if info.get("ITSAppUsesNonExemptEncryption") is not False:
                            raise Rejected(
                                "missing export compliance; resolve the encryption declaration in App Store Connect"
                            )
                        last = "waiting for export compliance to propagate"
                        sleep(min(interval, max(0, deadline - clock())))
                        continue
                    assigned = client.collection(
                        "/v1/betaGroups",
                        params={"filter[id]": group_id, "filter[builds]": build_id},
                        deadline=deadline,
                    )
                    if any(g["id"] == group_id for g in assigned):
                        return {
                            "processing_state": "VALID",
                            "internal_group_assigned": True,
                            "build_id": build_id,
                            "internal_group_id": group_id,
                        }
                    if not assignment_submitted:
                        client.request(
                            "POST",
                            f"/v1/betaGroups/{group_id}/relationships/builds",
                            body={"data": [{"type": "builds", "id": build_id}]},
                            deadline=deadline,
                        )
                        assignment_submitted = True
                    last = "waiting for internal group assignment to propagate"
        except Retryable:
            last = "ASC temporarily unavailable or rate limited"
        sleep(min(interval, max(0, deadline - clock())))
    raise Rejected(
        f"Apple processing/distribution timed out: {last}; do not re-upload this build; inspect App Store Connect"
    )
